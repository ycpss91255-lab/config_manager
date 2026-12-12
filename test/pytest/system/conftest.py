"""系統層的共用夾具：一個真的在跑、以真實 HTTP 回話的服務。

同一份規格在三個地方執行（#116、#97、#531）：

1. `./script/test.sh` —— 在工具映像裡就地起服務。**由 pytest 執行**，所以
   `api/routes.py` 與 `api/cli.py` 的執行終於進得了覆蓋率工具的視野。
2. `docker build --target runtime-test` —— 對**建好的映像**跑，`CM_SYSTEM_BASE_URL`
   指向映像內已經起好的服務。那才是 PDF §3.6.1 軸 2 對 System 的定義：
   「整個建好的映像，端到端」。
3. `./script/test.sh --part api-external`、`--part web-external` —— 起服務指令模式：每一個
   後端都照 `CM_SYSTEM_START_COMMAND` 另起一個行程（檔尾那一段），不帶覆蓋率（#531、#537）。

第 1 點現在算得進數字了：覆蓋率的 `source` 是整個 `src/config_manager`（`pyproject.toml`），
`api/` 也在 `script/coverage_gate.sh` 的四層下限（各 85）之內。所以這一層的 `api/routes`
與 `api/cli` 執行**既進得了覆蓋率工具的視野、也真的被擋著**——早先只解掉「規格不由 pytest
執行」的結構障礙、量測範圍還沒接上的那個狀態（#97）已經過去了。

兩者跑的是同一份規格，所以不會分歧；各自補上對方拿不到的東西——一個是數字，一個是
保真度。只在其中一種環境會壞的缺陷，正是跑兩次才抓得到而跑一次抓不到的。
"""

import collections
import contextlib
import gc
import json
import os
import pathlib
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any, NamedTuple
import urllib.error
import urllib.request

import pytest
import uvicorn

from config_manager.api.access_log import access_logged
from config_manager.api.lock import LockBox
from config_manager.api.routes import create_app
from config_manager.core.roles import DEPLOYMENT, DEVELOPMENT


class LoggingApi(NamedTuple):
    """開著 access log 的服務：位址與收到的紀錄行。"""

    url: str
    lines: list[str]


# 共用的設定庫已保存新納管預設主機名稱（#385）：納管要它。沒保存時的行為由 `host_name_service`
# 那一組自己的設定庫觀察。
_MINIMAL_LIST = """\
list_version = 1

[defaults]
hostname = "amr01"

[defaults.permissions]
owner = "root"
group = "root"
mode = "0644"
"""

_ENTRY = """
[[files]]
uid      = "{uid}"
name     = "{name}"
hostname = "amr01"
source   = "files/{name}.yaml"
target   = "{target}"
format   = "yaml"
groups   = []
"""

# 三種狀態各一個樣本。目標與來源的關係決定狀態（CONTEXT.md）：相同→一致、
# 不同→偏離、不存在→未部署。
#
# uid 綁在名字上，不綁在呼叫時的位置：`a@amr01-mfz3k9q1` 這個參照因此不隨
# 「這則規格要了哪幾筆」而變，一則只要 b 的規格也不會把 b 的 uid 變成 1。
_SAMPLES = {
    "a": ("mfz3k9q1", "a: 1\n"),
    "b": ("mfz3k9q2", "b: 2\n"),
    "c": ("mfz3k9q3", None),
}

_STARTUP_TIMEOUT = 10.0
_POLL_INTERVAL = 0.05


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _wait_until_answering(base: str) -> None:
    deadline = time.monotonic() + _STARTUP_TIMEOUT
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"{base}/api/configs", timeout=1)
        except urllib.error.HTTPError:
            return  # 有回應就算起來了，狀態碼不重要
        except OSError:
            time.sleep(_POLL_INTERVAL)
        else:
            return
    raise RuntimeError(f"服務在 {_STARTUP_TIMEOUT} 秒內沒有回應：{base}")


@pytest.fixture(scope="session")
def repo(tmp_path_factory):
    """config-repo。對著建好的映像跑時，用映像裡那一份。"""
    external = os.environ.get("CM_SYSTEM_CONFIG_REPO")
    if external:
        # 映像那份是 entrypoint 種的，還沒保存新納管預設主機名稱；換成與就地那份同一個起點（#385）。
        (pathlib.Path(external) / "config-list.toml").write_text(_MINIMAL_LIST, encoding="utf-8")
        _commit_all(external, "chore: 保存新納管預設主機名稱")
        return external

    path = tmp_path_factory.mktemp("config-repo")
    (path / "config-list.toml").write_text(_MINIMAL_LIST, encoding="utf-8")
    # 納管會 git commit（映像那份由 entrypoint git-init 過），所以就地這份也要是 git repo，
    # 且清單檔要先提交進去——不然 POST /api/configs 的第一步 record 就沒有 HEAD 可接。
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=seed", "-c", "user.email=s@e.x",
         "commit", "-q", "-m", "chore: 種下清單檔"],
        check=True,
    )
    return str(path)


@pytest.fixture(scope="session")
def sources_root(tmp_path_factory):
    """納管與瀏覽的白名單根目錄——測試把候選來源檔放這裡（#185）。

    對著建好的映像跑時用映像裡的 `CM_SYSTEM_SOURCES_ROOT`（Dockerfile 起服務時以
    `CM_ALLOWED_ROOTS` 放行同一個路徑，服務與 pytest 在同一個容器、共用檔案系統）；
    就地跑時是一個 session tmp 目錄，經 `api` 夾具餵給 `create_app` 的 allowed_roots。
    """
    external = os.environ.get("CM_SYSTEM_SOURCES_ROOT")
    if external:
        return external

    return str(tmp_path_factory.mktemp("sources"))


@pytest.fixture
def listing(repo):
    """把共用 config-repo 的清單檔換成指名的那幾筆，並備妥各自的來源與目標。

    **函式範圍，而且是整份覆寫。** `repo` 與 `api` 留在 session 範圍——起一個真的
    uvicorn 不便宜，而對著建好的映像跑時（`CM_SYSTEM_BASE_URL`）那個服務根本不是
    這裡起的，重啟不了。所以貴的東西留在 session 範圍，**真正造成順序相依的東西
    ——磁碟上的清單檔——改成每則規格自己安排**。`/api/configs` 每次請求重新掃描
    （`api/routes.list_configs`），所以換掉檔案就夠了，服務不必重起。

    覆寫而不是附加，一次解掉兩個方向的順序相依：不附加，後面的規格就看不見前面
    留下的條目；覆寫而不是只附加，前面的規格也不必先跑過。**一條在某些執行方式下
    必然為真的斷言不是斷言**（#153），而順序相依讓斷言在檔內順序被改動、`-k` 過濾、
    並行執行這三種情況下無聲地變成那種東西。

    `listing()` 不帶參數就是一份什麼都沒納管的清單——那是「還沒納管任何 config」
    這個合法狀態本身，不是「還沒有人動過這份 repo」。
    """

    def _write(*names: str) -> None:
        root = pathlib.Path(repo)
        (root / "files").mkdir(exist_ok=True)
        (root / "deployed").mkdir(exist_ok=True)

        entries = ""
        for name in names:
            uid, deployed = _SAMPLES[name]
            (root / "files" / f"{name}.yaml").write_text(f"{name}: 1\n", encoding="utf-8")
            target = root / "deployed" / f"{name}.yaml"
            # 未部署要的是目標「不存在」，所以這裡明講要刪掉——狀態由目標與來源的
            # 關係決定，不由執行順序決定。
            #
            # **這一行目前沒有任何突變檢查蓋得到它**：`c` 的目標從來沒有任何一則
            # 規格寫出來過，拿掉它六則照樣全綠（#153 的 M5）。留著是因為它讓這個
            # 夾具的約定是完整的——「排出指名的那個狀態」而不是「排出指名的那個
            # 狀態，只要沒有人先部署過 c」。寫在這裡，是為了它不要被當成已經驗過的
            # 東西（刻意留空：沒有測試介面蓋到、但寫下了理由）。
            if deployed is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(deployed, encoding="utf-8")
            entries += _ENTRY.format(uid=uid, name=name, target=target)

        (root / "config-list.toml").write_text(_MINIMAL_LIST + entries, encoding="utf-8")

    return _write


def _commit_all(repo, message):
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=seed", "-c", "user.email=s@e.x",
         "commit", "-q", "-m", message],
        check=True,
    )


@contextlib.contextmanager
def _serving(app):
    """在背景起 `app`、等它答話，回它的位址；離開時收掉。"""
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_until_answering(base)
        yield base
    finally:
        server.should_exit = True
        thread.join(timeout=_STARTUP_TIMEOUT)


class HostNameService(NamedTuple):
    """#385 的設定 API 規格用的服務：位址、它自己的設定庫與執行期目錄。"""

    url: str
    repo: pathlib.Path
    runtime: pathlib.Path

    def start_id(self) -> str:
        """這個服務這次啟動發布的識別碼。"""
        return (self.runtime / "start-id").read_text(encoding="utf-8").strip()

    def another_start(self):
        """同一份設定庫與執行期目錄上再起一次服務——服務的「下一次啟動」。"""
        if _start_command():
            return _started(self.repo, runtime_dir=self.runtime)
        return _serving(create_app(str(self.repo), runtime_dir=str(self.runtime)))


_SEED_WITHOUT_HOSTNAME = """\
list_version = 1

# 未個別指定時套用的預設權限
[defaults.permissions]
owner = "root"
group = "root"
mode = "0644"
"""


@pytest.fixture
def host_name_service(tmp_path, sources_root):
    """自己的設定庫（還沒保存新納管預設主機名稱）、自己的執行期目錄、自己起的服務（#385）。

    兩個測試環境都就地起（比照 `api_alone`）：規格要在執行期目錄放候選、要改清單檔的
    `[defaults]`、要比較兩次啟動，不能動 session 共用的那一份。設了起服務的指令時照指令
    另起（#531），執行期目錄以 `--runtime-dir` 帶過去。
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "config-list.toml").write_text(_SEED_WITHOUT_HOSTNAME, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    _commit_all(str(repo), "chore: 種下清單檔")
    _seed_allowed_roots(str(repo), sources_root)
    runtime = tmp_path / "run"
    runtime.mkdir(mode=0o700)
    service = HostNameService("", repo, runtime)
    if _start_command():
        with _started(repo, runtime_dir=runtime) as base:
            yield service._replace(url=base)
        return
    with _serving(create_app(str(repo), runtime_dir=str(runtime))) as base:
        yield service._replace(url=base)


def _seed_allowed_roots(repo, root):
    """把 root 種進 <repo>/allowed-roots.toml 並提交（就地起服務用；#202）。"""
    text = (
        "roots_version = 1\n\n[[roots]]\n"
        f'prefix = "{root}"\n'
        'added_by = "seed"\n'
        'added_at = "2026-01-01T00:00:00Z"\n'
    )
    with open(os.path.join(repo, "allowed-roots.toml"), "w", encoding="utf-8") as handle:
        handle.write(text)
    subprocess.run(["git", "-C", repo, "add", "allowed-roots.toml"], check=True)
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=seed", "-c", "user.email=s@e.x",
         "commit", "-q", "-m", "chore: 種下白名單設定檔"],
        check=True,
    )


# 就地起的服務各自的 LockBox，以位址查（#355）。起服務的 fixture 在建 app 前後把物件圖差出來，
# 記下 create_app 剛建的那一個——與 `api_alone` 同一個做法。不從整個行程裡挑「持有中的那一個」：
# 同一個行程裡可能還有別的服務的 LockBox 正處於持有狀態（`test_web.py` 每則起一個自己的服務），
# 挑出來的就不一定是這個服務的（#355 的診斷）。
_LOCK_BOXES: dict[str, LockBox] = {}


def _lock_box_ids() -> set[int]:
    return {id(obj) for obj in gc.get_objects() if isinstance(obj, LockBox)}


def _created_lock_box(before: set[int]) -> LockBox:
    created = [
        obj for obj in gc.get_objects() if isinstance(obj, LockBox) and id(obj) not in before
    ]
    assert len(created) == 1, f"create_app 應該剛好建一個 LockBox，這次差出來 {len(created)} 個"
    return created[0]


@pytest.fixture(scope="session")
def lock_box_of():
    """`lock_box_of(api)`：這個 session 裡就地起的那個服務的 LockBox（`api`、`api_developing`）。

    測逾時要動某一個服務的時鐘與逾時，就要拿到**那個服務的** LockBox。位址不是就地起的（對著映像
    跑），這裡大聲失敗；那些規格在對著映像時本來就跳過。
    """

    def _of(base: str) -> LockBox:
        if base not in _LOCK_BOXES and _start_command():
            pytest.skip(_ANOTHER_PROCESS)
        assert base in _LOCK_BOXES, f"{base} 不是這個 session 就地起的服務，沒有記下它的 LockBox"
        return _LOCK_BOXES[base]

    return _of


@pytest.fixture(scope="session")
def api(repo, sources_root):
    """服務的位址。外部已經有一個就用它，否則就地起一個。"""
    external = os.environ.get("CM_SYSTEM_BASE_URL")
    if external:
        _wait_until_answering(external)
        yield external
        return

    port = _free_port()
    # 白名單以 <repo>/allowed-roots.toml 為準（#202），每次請求從檔讀。就地起服務沒有
    # entrypoint 種它，所以這裡把 sources_root 種進去並提交（映像那份由 entrypoint 從
    # CM_ALLOWED_ROOTS 種）。
    _seed_allowed_roots(repo, sources_root)
    before = _lock_box_ids()
    app = create_app(repo)
    box = _created_lock_box(before)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    _LOCK_BOXES[base] = box
    try:
        _wait_until_answering(base)
        yield base
    finally:
        _LOCK_BOXES.pop(base, None)
        server.should_exit = True
        thread.join(timeout=_STARTUP_TIMEOUT)


@pytest.fixture
def fresh_sources(tmp_path):
    """這一則自己的白名單根目錄（F36，#345），放候選來源檔與目標。

    只設 `CM_SYSTEM_BASE_URL`、沒設起服務的指令時（對著映像跑），另起不了這一則自己的服務，
    在這裡就略過——規格本體一行都不跑。設了指令就照指令另起（`api_fresh`，#531）。"""
    if os.environ.get("CM_SYSTEM_BASE_URL") and not _start_command():
        pytest.skip(_NO_OWN_SERVICE)
    path = tmp_path / "sources"
    path.mkdir()
    return str(path)


@pytest.fixture
def fresh_repo(tmp_path, fresh_sources):
    """這一則自己的 config-repo（F36，#345）：種法同共用的 `repo`（清單檔先提交），白名單只放
    `fresh_sources`。注入的故障（含刻意讓 reset 失敗而留下的紀錄）只會留在這一份，測試結束跟著
    tmp_path 丟掉——不碰共用的設定庫，也就不必「清回」它。"""
    path = tmp_path / "config-repo"
    path.mkdir()
    (path / "config-list.toml").write_text(_MINIMAL_LIST, encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=seed", "-c", "user.email=s@e.x",
         "commit", "-q", "-m", "chore: 種下清單檔"],
        check=True,
    )
    _seed_allowed_roots(str(path), fresh_sources)
    return str(path)


@pytest.fixture
def api_fresh(fresh_repo, request):
    """這一則自己起的一個部署模式服務（F36，#345），掛在這一則自己的設定庫上，回位址。

    「未還原」標示放在服務的記憶體、掛在 app 上，設定庫那一筆又不會自動收起：共用的 `api` 會讓
    標示跨規格殘留。身分、編輯階段、草稿、標示與設定庫都是這一則自己的；唯一共用的是測試端的
    cookie 罐（票沿用、不換），由 `test_api.py` 的 `own_api` 核對。逐則起、逐則收。
    （名字不叫 api_alone：那是 F23 排隊規格已在用的夾具，回 (位址, LockBox)。）

    設了起服務的指令時照指令另起（#531）。收 `monkeypatch` 的規格在測試行程裡替換產品函式，
    另起的行程不受影響，以第 2 類略過。
    """
    if _start_command():
        if "awaiting_534" in request.fixturenames:
            pytest.skip(PENDING_PATCH)
        if "monkeypatch" in request.fixturenames:
            pytest.skip(_PATCHES_THE_SERVER)
        with _started(fresh_repo) as base:
            yield base
        return
    port = _free_port()
    app = create_app(fresh_repo)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    try:
        _wait_until_answering(base)
        yield base
    finally:
        server.should_exit = True
        thread.join(timeout=_STARTUP_TIMEOUT)


@pytest.fixture
def api_developing(repo, sources_root, api):
    """一個**開發模式**的服務（#47）。

    `api` 那個是部署模式（就地起時 `create_app` 的預設；建好的映像裡 entrypoint 沒設 `CM_MODE`，
    也是部署）。角色與模式正交的規格要兩種模式各一個服務對照——這一個永遠就地起，連對著映像
    跑時也是：映像裡只有一個服務、一種模式，第二種只能自己起。同一份 config-repo（白名單每次
    請求從檔讀，兩個服務看到同一份），身分與編輯階段各自獨立（掛在各自的 app 上）。

    逐則起、逐則收（不是 session 範圍）：第二個服務只在用到它的那幾則活著，不陪跑整個 session。
    設了起服務的指令時照指令另起（#531），不記 LockBox。
    """
    del sources_root, api  # 只為了排序：白名單已由 `api` 種好；外部服務時那份是 entrypoint 種的
    if _start_command():
        with _started(repo, mode=DEVELOPMENT) as base:
            yield base
        return
    port = _free_port()
    before = _lock_box_ids()
    app = create_app(repo, mode=DEVELOPMENT)
    box = _created_lock_box(before)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    _LOCK_BOXES[base] = box
    try:
        _wait_until_answering(base)
        yield base
    finally:
        _LOCK_BOXES.pop(base, None)
        server.should_exit = True
        thread.join(timeout=_STARTUP_TIMEOUT)


def _past_the_probe(lines):
    """探路那一筆的紀錄在回應之後才寫：等它進來再清，免得它稍後混進測試的紀錄裡。"""
    until = time.monotonic() + 2
    while not lines and time.monotonic() < until:
        time.sleep(0.02)
    lines.clear()


class _LogFileLines:
    """另起的後端寫進檔的紀錄行（#531），用法同 `api_logging` 就地那份 list：
    `bool`／`len`、逐行讀、`clear`。每次讀都重讀那個檔；`clear` 只記下讀到哪裡。"""

    def __init__(self, path: pathlib.Path) -> None:
        self._path = path
        self._seen = 0

    def _lines(self) -> list[str]:
        if not self._path.exists():
            return []
        return self._path.read_text(encoding="utf-8").splitlines()[self._seen:]

    def __len__(self) -> int:
        return len(self._lines())

    def __iter__(self):
        return iter(self._lines())

    def clear(self) -> None:
        self._seen += len(self._lines())


@pytest.fixture
def api_logging(repo, sources_root, api, tmp_path):
    """一個**掛了 access log** 的服務（F8 決定 C）：逐則起、逐則收，比照 `api_developing`。

    紀錄收進 `lines`（`sink`），測試直接讀；預設的 `api` 沒開，對照用。
    設了起服務的指令時照指令另起（#531），紀錄行寫進 `--access-log` 的檔，
    `lines` 每次讀都重讀那個檔。
    """
    del sources_root, api  # 只為了排序：白名單已由 `api` 種好；外部服務時那份是 entrypoint 種的
    if _start_command():
        log = tmp_path / "access.log"
        with _started(repo, access_log=log) as base:
            lines = _LogFileLines(log)
            _past_the_probe(lines)
            yield LoggingApi(base, lines)
        return
    port = _free_port()
    app = create_app(repo)
    lines: list[str] = []
    app.add_middleware(access_logged, sink=lines.append)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    try:
        _wait_until_answering(base)
        _past_the_probe(lines)
        yield LoggingApi(base, lines)
    finally:
        server.should_exit = True
        thread.join(timeout=_STARTUP_TIMEOUT)


@pytest.fixture
def api_alone(repo, sources_root, api):
    """這一則自己起的一個**部署模式**服務，回 (位址, 它的 LockBox)（F23 的排隊規格用）。

    排隊的規格會讓伺服器那邊的執行緒停在中間；停住時它拿著那一把鎖。逐則起、逐則收：卡住只影響
    這一則，不拖累整個 session 共用的 `api`。LockBox 從建 app 前後的物件差出來，不用
    `lock_box_of`（那支只認 `api`／`api_developing` 起的服務）。收尾時放掉還持有的
    階段、把排隊通知換回去。連對著映像跑時也就地起（比照 `api_developing`）。

    設了起服務的指令時以第 2 類略過、不起服務（#531）：用它的規格都要改回傳的 LockBox
    （時鐘、鎖、排隊通知），另起的行程拿不到。
    """
    del sources_root, api  # 只為了排序：白名單已由 `api` 種好
    if _start_command():
        pytest.skip(_ANOTHER_PROCESS)
    before = {id(obj) for obj in gc.get_objects() if isinstance(obj, LockBox)}
    app = create_app(repo)
    box = next(
        obj for obj in gc.get_objects() if isinstance(obj, LockBox) and id(obj) not in before
    )
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    try:
        _wait_until_answering(base)
        yield base, box
    finally:
        box.guard.on_wait = lambda: None
        if box.lock.current is not None:
            box.lock.release(box.lock.current.token)
        server.should_exit = True
        thread.join(timeout=_STARTUP_TIMEOUT)


@pytest.fixture
def restarted(repo, api):
    """服務重啟之後的樣子：同一份 config-repo 上**重新起**的一個服務（#51、驗證清單 U40）。

    回一個函式，呼叫時才起——規格先在 `api` 上把狀態做出來，再「重啟」，順序寫在規格裡看得見。
    重啟對這個服務的意思是：程序換了一個，掛在舊程序上的東西（草稿、身分、編輯階段）沒了；
    留在 config-repo 裡的東西（清單、來源、白名單、歷史）新程序從檔讀回來。原本那個 `api` 不停
    ——整個 session 的其他規格還要用它，而新起的這個對它一無所知，那正是被觀察的性質。
    """
    del api  # 只為了排序：repo 與白名單由 `api` 那邊備妥
    started = []
    external = contextlib.ExitStack()

    def start():
        if _start_command():
            return external.enter_context(_started(repo))  # 照指令另起（#531）
        port = _free_port()
        server = uvicorn.Server(
            uvicorn.Config(create_app(repo), host="127.0.0.1", port=port, log_level="error")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        started.append((server, thread))
        base = f"http://127.0.0.1:{port}"
        _wait_until_answering(base)
        return base

    yield start

    external.close()
    for server, thread in started:
        server.should_exit = True
        thread.join(timeout=_STARTUP_TIMEOUT)


# ── 起服務指令模式（#531）──────────────────────────────────────
#
# 設了 `CM_SYSTEM_START_COMMAND`，每一個後端都照那個指令另起一個行程，
# 不在測試行程裡起：同一份 `test_api.py` 才能拿去對另一個後端實作跑
# （#334 第 5 步）。指令後面由這裡接上參數：
#
#   --repo <設定庫>  --port <埠，只綁 127.0.0.1>
#   --mode deployment|development
#   [--runtime-dir <執行期目錄>]  [--access-log <每個請求一行的紀錄檔>]
#   [--origin <允許的來源>]...
#
# 允許的來源（CORS）只有 `test_web.py` 帶（頁面所在的來源，#537）；這個檔的夾具
# 都不帶，用後端的預設，和就地起時一樣。
# 白名單根也不帶：和就地起時一樣，由測試端先種進設定庫的
# `allowed-roots.toml` 再起服務。現行 Python 後端的指令是
# `python test/pytest/system/start_backend.py`。
#
# 沒設 `CM_SYSTEM_BASE_URL` 時，共用的 `api` 也在 `pytest_configure`
# 照指令起，再把位址、設定庫、白名單根設成 `CM_SYSTEM_BASE_URL`、
# `CM_SYSTEM_CONFIG_REPO`、`CM_SYSTEM_SOURCES_ROOT`——之後就和對著映像跑
# （`runtime-test`）走同一條外部分支，既有的略過條件不必改。`repo`、
# `sources_root` 因此在兩種外部模式下都是服務那一份設定庫與白名單根，路徑
# 字面相同；直接讀寫它們的規格照跑，不略過（#536）。
#
# 這個模式另外記下每一則略過的規格與理由、在測試行程裡起服務
# （`uvicorn.Server.run`）的規格，印在結尾；有 `CM_SYSTEM_SKIP_REPORT`
# 就寫成 JSON 給 `check_external_mode.py` 判。沒設指令時這一段不動作。

_START_COMMAND = "CM_SYSTEM_START_COMMAND"
_SKIP_REPORT = "CM_SYSTEM_SKIP_REPORT"
_SHARED_ENV = ("CM_SYSTEM_BASE_URL", "CM_SYSTEM_CONFIG_REPO", "CM_SYSTEM_SOURCES_ROOT")

# 略過理由的類別（#531）。`check_external_mode.py` 用同樣的字判，
# 改這裡要一起改那裡。
#
# `PENDING_534`（#535）：外部做不到、等 #534 由維護者決定處置的那幾則。檢查不把它算紅，
# 結尾的摘要照樣逐則列出、印數量；仍以 `SERVER_SIDE` 略過的就紅。
#
# `REPO_ON_DISK`（#536）：已經沒有規格以這一類略過。前綴留著，之後有人又加回
# 這類略過，會分到這一類、被檢查以類別 3 擋下，比「未分類」清楚。
OWN_SERVICE = "類別 1：每則自己的服務"
SERVER_SIDE = "類別 2：在測試行程裡改動服務端"
PENDING_534 = "類別 2（等維護者決定，#534）"
REPO_ON_DISK = "類別 3：測試端直接讀寫設定庫"
AS_ROOT = "以 root 執行"
UNCLASSIFIED = "未分類"

# 照略過訊息的開頭分類；先比對到的先算。訊息改了而這裡沒跟上，
# 會落到「未分類」、被檢查擋下。
_SKIP_CATEGORIES = (
    ("等維護者決定（#534）", PENDING_534),
    ("需每則自己起一個服務與設定庫", OWN_SERVICE),
    ("需在測試行程裡改動服務端", SERVER_SIDE),
    ("需就地 monkeypatch", SERVER_SIDE),
    ("需就地注入時鐘", SERVER_SIDE),
    ("需就地寫 config-repo", REPO_ON_DISK),
    ("需就地改 config-repo", REPO_ON_DISK),
    ("需就地讀 config-repo", REPO_ON_DISK),
    ("需在白名單根的上一層", REPO_ON_DISK),
    ("root ", AS_ROOT),
)

# 這張新加的略過訊息（#531）。
_NO_OWN_SERVICE = (
    "需每則自己起一個服務與設定庫；只設 CM_SYSTEM_BASE_URL、"
    "沒設 CM_SYSTEM_START_COMMAND 時另起不了"
)
_PATCHES_THE_SERVER = (
    "需在測試行程裡改動服務端：這一則以 monkeypatch 替換產品函式，另起的行程不受影響"
)
_ANOTHER_PROCESS = (
    "等維護者決定（#534）：要改這個服務的 LockBox（時鐘、暫停、排隊通知），"
    "照指令另起的行程拿不到"
)
# 收 `monkeypatch`、外部做不到的規格（#535 的逐則表）：參數列最前面放 `awaiting_534`。
PENDING_PATCH = (
    "等維護者決定（#534）：這一則要在測試行程裡替換產品函式，外部注入造不出同一種失敗"
)

_SHARED: dict[str, Any] = {}
_REPORT: dict[str, list[Any]] = {"skipped": [], "in_process": []}
_CURRENT: list[str] = []


def _start_command() -> list[str]:
    """起一個後端的指令（`CM_SYSTEM_START_COMMAND`，以 shlex 切開）；沒設是空的。"""
    return shlex.split(os.environ.get(_START_COMMAND, ""))


@contextlib.contextmanager
def _started(repo, *, mode=DEPLOYMENT, runtime_dir=None, access_log=None, origins=()):
    """照指令另起一個後端、等它答話，回它的位址；離開時收掉那個行程。"""
    port = _free_port()
    argv = [*_start_command(), "--repo", str(repo), "--port", str(port), "--mode", mode]
    if runtime_dir is not None:
        argv += ["--runtime-dir", str(runtime_dir)]
    if access_log is not None:
        argv += ["--access-log", str(access_log)]
    for origin in origins:
        argv += ["--origin", origin]
    process = subprocess.Popen(argv)
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_until_answering(base)
        yield base
    finally:
        process.terminate()
        try:
            process.wait(timeout=_STARTUP_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@pytest.fixture
def started_backend(request):
    """`test_web.py` 的 `api` 用（#537）。

    沒設起服務的指令是 `None`（就地起），設了是 `_started`。
    設了指令而規格收 `monkeypatch`，在這裡以第 2 類略過、
    不起服務：那些規格在測試行程裡替換產品函式，另起的行程
    不受影響（比照 `api_fresh`）。略過訊息與判斷都留在這個檔，
    `skip_category` 照舊認得。
    """
    if not _start_command():
        return None
    if "awaiting_534" in request.fixturenames:
        pytest.skip(PENDING_PATCH)
    if "monkeypatch" in request.fixturenames:
        pytest.skip(_PATCHES_THE_SERVER)
    return _started


@pytest.fixture
def awaiting_534():
    """外部做不到、等 #534 決定處置的規格（#535）。

    設了起服務的指令就以「等維護者決定（#534）」略過。`api_fresh`、`started_backend`
    也認這個夾具名；放在參數列最前面，在它們之前略過。沒設指令時什麼都不做，
    規格照舊就地跑。
    """
    if _start_command():
        pytest.skip(PENDING_PATCH)


@pytest.fixture
def in_process_backend_needed():
    """規格要在測試行程裡改後端的 LockBox（時鐘、逾時）。

    設了起服務的指令就以第 2 類略過（#537）。
    """
    if _start_command():
        pytest.skip(_ANOTHER_PROCESS)


def skip_category(reason: str) -> str:
    """略過理由屬於哪一類（#531）。"""
    return next(
        (category for prefix, category in _SKIP_CATEGORIES if reason.startswith(prefix)),
        UNCLASSIFIED,
    )


def _recording_in_process(run):
    """包住 `uvicorn.Server.run`：記下是哪一則規格在測試行程裡起了服務。"""

    def recorded(self, *args, **kwargs):
        _REPORT["in_process"].append(_CURRENT[0] if _CURRENT else "（不在任何一則規格裡）")
        return run(self, *args, **kwargs)

    return recorded


def _start_shared_backend() -> None:
    """照指令起共用的後端。種法同映像那一份（entrypoint）：清單檔先提交、
    白名單根種進設定庫。清單檔還沒保存新納管預設主機名稱，由 `repo` 保存（#385）。"""
    root = pathlib.Path(tempfile.mkdtemp(prefix="cm-system-"))
    repo = root / "config-repo"
    sources = root / "sources"
    repo.mkdir()
    sources.mkdir()
    (repo / "config-list.toml").write_text(_SEED_WITHOUT_HOSTNAME, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    _commit_all(str(repo), "chore: 種下清單檔")
    _seed_allowed_roots(str(repo), str(sources))
    stack = contextlib.ExitStack()
    _SHARED.update(root=root, stack=stack)
    base = stack.enter_context(_started(repo))
    os.environ.update(dict(zip(_SHARED_ENV, (base, str(repo), str(sources)), strict=True)))


def pytest_configure(config):
    del config
    if not _start_command():
        return
    _SHARED["run"] = uvicorn.Server.run
    uvicorn.Server.run = _recording_in_process(uvicorn.Server.run)
    if not os.environ.get("CM_SYSTEM_BASE_URL"):
        _start_shared_backend()


def pytest_unconfigure(config):
    del config
    if "run" in _SHARED:
        uvicorn.Server.run = _SHARED.pop("run")
    if "stack" in _SHARED:
        _SHARED.pop("stack").close()
        for name in _SHARED_ENV:
            os.environ.pop(name, None)
        shutil.rmtree(_SHARED.pop("root"), ignore_errors=True)


def pytest_runtest_logstart(nodeid, location):
    del location
    _CURRENT[:] = [nodeid]


def pytest_runtest_logfinish(nodeid, location):
    del nodeid, location
    _CURRENT.clear()


def pytest_runtest_logreport(report):
    if not _start_command() or not report.skipped or hasattr(report, "wasxfail"):
        return
    longrepr = report.longrepr
    reason = longrepr[2] if isinstance(longrepr, tuple) else str(longrepr)
    reason = reason.removeprefix("Skipped: ")
    _REPORT["skipped"].append(
        {"nodeid": report.nodeid, "reason": reason, "category": skip_category(reason)}
    )


def _in_process() -> list[str]:
    return list(dict.fromkeys(_REPORT["in_process"]))


def pytest_terminal_summary(terminalreporter):
    if not _start_command():
        return
    write = terminalreporter.write_line
    skipped = _REPORT["skipped"]
    counts = collections.Counter(row["category"] for row in skipped)
    write(
        f"起服務指令模式：略過 {len(skipped)} 則（"
        + "、".join(f"{category} {count}" for category, count in sorted(counts.items()))
        + "）"
    )
    for row in skipped:
        write(f"  略過［{row['category']}］{row['nodeid']}：{row['reason']}")
    write(f"起服務指令模式：在測試行程裡起服務的規格 {len(_in_process())} 則")
    for nodeid in _in_process():
        write(f"  就地起服務：{nodeid}")


def pytest_sessionfinish(session, exitstatus):
    del session, exitstatus
    path = os.environ.get(_SKIP_REPORT)
    if not _start_command() or not path:
        return
    pathlib.Path(path).write_text(
        json.dumps(
            {"skipped": _REPORT["skipped"], "in_process": _in_process()},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
