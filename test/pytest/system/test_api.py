"""T9 — HTTP 端點、T10 — CLI。以真實 HTTP 對一個真的在跑的服務測。

PDF §3.6.1 軸 2 的層級只有 Unit／Integration／System／Acceptance。先前這些規格放在
`test/bats/runtime/`——`runtime` 不是層級，是我發明的（#116）。而且測的是 Python，
依「測試工具對應被測的語言」該用 pytest 不是 bats。

搬到這裡解掉的是結構障礙：先前 `api/routes.py` 與 `api/cli.py` 在覆蓋率報告上是 0%，
不是沒測，是測它們的規格不由 pytest 執行（#97）。覆蓋率的 `source` 是整個
`src/config_manager`，就地起服務那一段的執行算進 `api/` 的下限（#531 改正先前
「只有 `core/`」的寫法）。外部服務模式與起服務指令模式見 `doc/TEST-PLAN.md` T9。
"""

import contextlib
import datetime
import grp
import http.server
import http.cookiejar
import json
import os
import pathlib
import pwd
import re
import shlex
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

import config_manager
import external_faults as faults
from config_manager.api import drafts as drafts_api
from config_manager.core.allowed_roots import load as load_allowed_roots
from config_manager.core.config_list import load as load_config_list
from config_manager.core.errors import UidHorizonReached
from config_manager.io import promote as promote_io
from config_manager.io.errors import TargetNotWritable

_TIMEOUT = 5
# 422：輸入的形狀對、值不合法。端點刻意不用 400——那會把「你送錯格式」與
# 「你送的值不行」折成同一個回覆。
_UNPROCESSABLE = 422
# 409：與目前狀態相牴觸（已有同一 target 的條目、或尚未設定身分）。
_CONFLICT = 409
# 403：身分設了、但角色不夠（白名單維護僅開發者，#202）。
_FORBIDDEN = 403
# 500：伺服器層的錯（如 CM_HOSTNAME 部署誤設）——帶可行動訊息，不是裸 500。
_SERVER_ERROR = 500
# 404：要移除的白名單前綴不在檔裡（#15）——定位不到，不是衝突也不是輸入格式錯。
_NOT_FOUND = 404
# 410：續期的編輯階段已失效（逾時被回收或已釋放）——不是找不到資源，是曾經有、現在沒了（#33）。
_GONE = 410


# 這份檔案裡的請求都來自同一個「瀏覽器」：身分綁在後端發的瀏覽器票（cookie）上（#288），沒有
# cookie 罐的 urlopen 每一發都是「還沒說自己是誰」。要扮第二個瀏覽器的規格自己再開一罐
# （`_another_browser`）。


def _another_browser():
    """另一個瀏覽器：自己的 cookie 罐，後端會發它自己的票。"""
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
    )


_browser = _another_browser()


def _get(api, path):
    with _browser.open(f"{api}{path}", timeout=_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


# 寫入只接受持有編輯權的那個分頁（F23）：輔助函式寫入時自己「取得 → 帶標頭送出 → 釋放」。不寫入的
# POST（身分、編輯階段本身、偵測）不帶。取不到編輯權（沒身分、別人正持有）就照樣送、不帶識別碼——
# 讓後端自己說為什麼擋（尚未設定身分、沒有編輯權）。
_EDITING_HEADER = "X-CM-Editing-Token"
_NOT_A_WRITE = ("/api/session", "/api/inspect")
_ACQUIRE = object()  # 預設：寫入時自己取得；測試要自帶（或刻意不帶）識別碼時傳字串或 None


def _writes(method, path):
    return method != "GET" and not path.startswith(_NOT_A_WRITE)


def _open_json(opener, url, method, payload, *, token=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"content-type": "application/json"}
    if token:
        headers[_EDITING_HEADER] = token
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with opener.open(request, timeout=_TIMEOUT) as response:
        body = response.read().decode("utf-8")
        return (json.loads(body) if body else None), response.headers


@contextlib.contextmanager
def _holding(opener, api):
    """這個瀏覽器取得編輯權、交出識別碼，做完就釋放；取不到交出 None（不吞掉寫入本身的錯）。"""
    try:
        held, _ = _open_json(opener, f"{api}/api/session/lock", "POST", None)
    except urllib.error.HTTPError:
        held = None
    try:
        yield held and held["token"]
    finally:
        if held:
            _open_json(opener, f"{api}/api/session/lock", "DELETE", {"token": held["token"]})


def _send(api, method, path, payload=None, *, token=_ACQUIRE):
    """這個瀏覽器（`_browser`）送一個請求、回解析後的 body；HTTP 錯誤照樣丟 HTTPError。寫入預設自己
    取得編輯權；測試要自帶識別碼（或刻意不帶：None）時傳 `token`。"""
    url = f"{api}{path}"
    if token is _ACQUIRE and _writes(method, path):
        with _holding(_browser, api) as held:
            return _open_json(_browser, url, method, payload, token=held)[0]
    return _open_json(_browser, url, method, payload, token=None if token is _ACQUIRE else token)[0]


def _post(api, path, payload, token=_ACQUIRE):
    return _send(api, "POST", path, payload, token=token)


def _delete(api, path, payload, token=_ACQUIRE):
    return _send(api, "DELETE", path, payload, token=token)


def _detail(error):
    # 422／409 的 body 是 {"detail": "..."}。斷言原因文字，才分得出「白名單外」與
    # 「不是目錄」——只斷言狀態碼的話，任何一種 422 都會讓規格過（資安審查 #185）。
    return json.loads(error.read().decode("utf-8"))["detail"]


# CLI 不是瀏覽器，納管的作者要在命令列明寫（#288）。
_AUTHOR_FLAGS = ("--name", "陳小明", "--email", "ming@example.com")


def _cli(*args):
    # 外部模式可以把 CLI 換成別的指令（#531）：`CM_SYSTEM_CLI_COMMAND`，
    # 以 shlex 切開。照它叫、環境照傳，PYTHONPATH 由設指令的那一方負責。
    #
    # 沒設時叫這份 Python 的 CLI。子行程不繼承 pytest 的 pythonpath 設定
    # （那只作用在測試行程本身），所以自己供應 PYTHONPATH——與 runtime 映像的
    # ENV 是同一個值（Dockerfile 的 APP_ROOT/src）。這裡從套件的實際位置推導，
    # 才不會在兩種執行環境下各自寫死一份。
    command = shlex.split(os.environ.get("CM_SYSTEM_CLI_COMMAND", ""))
    environment = dict(os.environ)
    if not command:
        command = [sys.executable, "-m", "config_manager.api.cli"]
        package = pathlib.Path(config_manager.__file__).parent.parent
        environment.setdefault("PYTHONPATH", str(package))
    return subprocess.run(
        [*command, *args],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )


def test_configs_on_a_fresh_repo_is_an_empty_list(api, listing):
    # 什麼都還沒納管是合法狀態：回空清單，不是回錯誤，也不是起不來。
    # 空清單自己排出來，不靠「這則排在會寫入的那則前面」——後者在檔內順序被改動、
    # `-k` 過濾、或並行執行時，會把這條斷言變成一條不驗任何東西的規格。
    listing()

    assert _get(api, "/api/configs") == []


def test_session_records_the_identity_and_reads_it_back(api):
    # 這不是登入：沒有密碼、不驗證、角色是自我宣告（ADR-00000020）。
    # git_author 是它存在的理由——變更紀錄的作者。
    posted = _post(
        api,
        "/api/session",
        {"name": "陳小明", "email": "ming@example.com", "role": "developer"},
    )

    assert posted["git_author"] == "陳小明 <ming@example.com>"
    assert _get(api, "/api/session")["name"] == "陳小明"


def test_identity_that_would_break_the_author_string_is_refused(api):
    # 悄悄清洗會讓紀錄上的名字與輸入的不同，而紀錄的用途正是追溯到人。
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(
            api,
            "/api/session",
            {"name": "陳小明 <admin@example.com>", "email": "ming@example.com", "role": "user"},
        )

    assert exc.value.code == _UNPROCESSABLE


def test_configs_carries_the_state_of_every_entry(api, listing):
    # 三種狀態各一筆，走真實 HTTP 看端點吐出來的形狀。判定本身由 T21 逐條測過；
    # 這裡證明的是「端點真的把它接上了」，不是回一個寫死的欄位。
    listing("a", "b", "c")

    rows = _get(api, "/api/configs")

    assert [row["state"] for row in rows] == ["in_sync", "drift", "missing"]
    assert rows[0]["ref"] == "a@amr01-mfz3k9q1"


def test_configs_surfaces_a_pathological_target_as_a_row_error_not_a_bare_500(api, repo):
    # #214 Q3(ii)：某筆目標被換成 FIFO（digest 加固後會拒絕、不掛住）。GET /api/configs 不裸
    # 500，該列帶 error（state 為 null）、其餘列照常帶 state——一筆比不了不弄垮整份清單。
    root = pathlib.Path(repo)
    (root / "files").mkdir(exist_ok=True)
    (root / "deployed").mkdir(exist_ok=True)
    (root / "files" / "ok.yaml").write_text("ok: 1\n", encoding="utf-8")
    ok_target = root / "deployed" / "ok.yaml"
    ok_target.write_text("ok: 1\n", encoding="utf-8")
    (root / "files" / "bad.yaml").write_text("bad: 1\n", encoding="utf-8")
    fifo_target = root / "deployed" / "bad.pipe"
    fifo_target.unlink(missing_ok=True)
    os.mkfifo(fifo_target)
    header = (
        'list_version = 1\n\n[defaults]\nhostname = "amr01"\n\n[defaults.permissions]\n'
        'owner = "root"\ngroup = "root"\nmode = "0644"\n'
    )
    entry = (
        '\n[[files]]\nuid = "{uid}"\nname = "{name}"\nhostname = "amr01"\n'
        'source = "files/{name}.yaml"\ntarget = "{target}"\nformat = "yaml"\ngroups = []\n'
    )
    (root / "config-list.toml").write_text(
        header
        + entry.format(uid="aaaaaaaa", name="ok", target=ok_target)
        + entry.format(uid="bbbbbbbb", name="bad", target=fifo_target),
        encoding="utf-8",
    )

    rows = _get(api, "/api/configs")

    by_name = {row["name"]: row for row in rows}
    assert by_name["ok"]["state"] == "in_sync"
    assert by_name["ok"]["error"] is None
    assert by_name["bad"]["state"] is None
    assert str(fifo_target) in by_name["bad"]["error"]


def test_a_runtime_unparsable_config_list_is_a_structured_500_not_a_bare_500(api, repo):
    # #209 Q1／Q4：服務起來後清單檔被改壞（掛載漂移／手改）。GET /api/configs 回帶檔名與
    # 下一步的結構化 500，不是不指名檔、不可行動的裸 500（不變式 2）。
    root = pathlib.Path(repo)
    list_path = root / "config-list.toml"
    original = list_path.read_text(encoding="utf-8")
    list_path.write_text("this is not valid toml {[\n", encoding="utf-8")
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _get(api, "/api/configs")
        assert exc.value.code == _SERVER_ERROR
        detail = json.loads(exc.value.read().decode("utf-8"))["detail"]
        assert str(list_path) in detail["file"]  # 結構化：機器可讀的檔名欄位
        assert "下一步" in detail["message"]  # 帶可行動訊息
    finally:
        list_path.write_text(original, encoding="utf-8")


def test_a_runtime_unparsable_allowed_roots_is_a_structured_500_not_a_bare_500(api, repo):
    # #209：白名單設定檔在執行期被改壞，走 root_prefixes 的端點（browse）回結構化 500。
    root = pathlib.Path(repo)
    roots_path = root / "allowed-roots.toml"
    original = roots_path.read_text(encoding="utf-8")
    roots_path.write_text("not valid toml {[\n", encoding="utf-8")
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _get(api, "/api/browse?path=/tmp")
        assert exc.value.code == _SERVER_ERROR
        detail = json.loads(exc.value.read().decode("utf-8"))["detail"]
        assert str(roots_path) in detail["file"]
        assert "下一步" in detail["message"]
    finally:
        roots_path.write_text(original, encoding="utf-8")


def test_cli_list_goes_through_the_same_endpoint_as_the_page(api, listing):
    # ADR-00000009：不存在「CLI 能做但介面不能」或反之，因為根本是同一組端點。
    # 把關的不是輸出比對而是 --api：自己讀清單檔的實作根本用不到那個位址。
    #
    # 這三筆自己排。先前它讀的是同檔前一則寫進共用 repo 的清單，於是單獨執行時
    # 清單是空的、迴圈裡的斷言一條都不成立（#153）。
    listing("a", "b", "c")

    result = _cli("list", "--api", api)

    assert result.returncode == 0
    for state in ("一致", "偏離", "未部署"):
        assert state in result.stdout
    assert "a@amr01-mfz3k9q1" in result.stdout


def test_cli_list_marks_a_pathological_target_as_an_error_row(api, repo):
    # #214 Q3(ii)：病態目標那一列在 CLI 標「錯誤」並帶原因，不印一個偽裝的狀態，也不讓
    # 整個 list 崩掉——與 GET /api/configs 同一份資料。
    root = pathlib.Path(repo)
    (root / "files").mkdir(exist_ok=True)
    (root / "deployed").mkdir(exist_ok=True)
    (root / "files" / "bad.yaml").write_text("bad: 1\n", encoding="utf-8")
    fifo_target = root / "deployed" / "bad2.pipe"
    fifo_target.unlink(missing_ok=True)
    os.mkfifo(fifo_target)
    header = (
        'list_version = 1\n\n[defaults]\nhostname = "amr01"\n\n[defaults.permissions]\n'
        'owner = "root"\ngroup = "root"\nmode = "0644"\n'
    )
    entry = (
        '\n[[files]]\nuid = "cccccccc"\nname = "bad"\nhostname = "amr01"\n'
        f'source = "files/bad.yaml"\ntarget = "{fifo_target}"\nformat = "yaml"\ngroups = []\n'
    )
    (root / "config-list.toml").write_text(header + entry, encoding="utf-8")

    result = _cli("list", "--api", api)

    assert result.returncode == 0
    assert "錯誤" in result.stdout
    assert str(fifo_target) in result.stdout


def test_cli_fails_loudly_when_the_backend_is_not_up():
    # 「服務沒起來」與「什麼都還沒納管」看起來都是沒有東西，該做的處置卻完全不同。
    result = _cli("list", "--api", "http://127.0.0.1:9")

    assert result.returncode != 0
    assert "讀不到" in result.stderr


# ── POST /api/configs 納管、GET /api/browse（#185）──────────────────────────


def _set_session(api):
    # 納管要有作者。每則規格自己設，不靠「別則先設過」——那是順序相依（#153）。
    _post(api, "/api/session", {"name": "陳小明", "email": "ming@example.com", "role": "developer"})


def _write_source(sources_root, name, content=b"max_vel: 0.8\n"):
    # 白名單內的一份來源檔。名字各則不同，避免共用 session repo 時互相撞到 target。
    path = pathlib.Path(sources_root) / name
    path.write_bytes(content)
    return str(path)


_CONFIG_LIST_HEADER = """\
list_version = 1

[defaults]
hostname = "amr01"

[defaults.permissions]
owner = "root"
group = "root"
mode = "0644"
"""


def _write_config_list(repo, *entries):
    # 就地寫一份指名 target 的清單檔（比照 listing 夾具的整份覆寫），供受影響計算的測試安排
    # 「落在某前綴底下／不落在」的條目。entries：一串 (uid, name, target)。target 可任意絕對
    # 路徑（受影響計算的 read_config_list 不驗來源存在），但同時備妥來源檔——scan（/api/configs）
    # 對缺失來源會失敗，驗「條目仍在」時要讀得到。
    root = pathlib.Path(repo)
    (root / "files").mkdir(exist_ok=True)
    body = _CONFIG_LIST_HEADER
    for uid, name, target in entries:
        (root / "files" / f"{name}.yaml").write_text(f"{name}: 1\n", encoding="utf-8")
        body += (
            f'\n[[files]]\nuid = "{uid}"\nname = "{name}"\nhostname = "amr01"\n'
            f'source = "files/{name}.yaml"\ntarget = "{target}"\nformat = "yaml"\ngroups = []\n'
        )
    (root / "config-list.toml").write_text(body, encoding="utf-8")


def test_import_onboards_a_file_and_it_shows_in_configs(api, sources_root):
    _set_session(api)
    source = _write_source(sources_root, "happy_nav2.yaml")

    entry = _post(api, "/api/configs", {"source_path": source, "format": "yaml"})

    # 回傳剛建立的條目：target 是原始磁碟位置，source 是 repo 內的複本。
    assert entry["target"] == source
    assert entry["format"] == "yaml"
    assert entry["source"].startswith(f"files/{entry['hostname']}/")
    # 隨後重新 GET /api/configs 就看得到它（走的是同一份掃描）。
    refs = [row["ref"] for row in _get(api, "/api/configs")]
    assert entry["ref"] in refs


def test_the_import_commit_author_is_the_session_identity(api, sources_root, repo):
    # #114（#6 的第四條驗收條件）：輸入的身分成為變更紀錄的作者，不只是畫面右上角那行字。
    # 就地讀 config-repo 的 git log，驗這次納管產生的 commit 作者＝當前 session 身分（端到端
    # 接線：session → identity.git_author → onboard → io.git.record → commit）。
    _post(api, "/api/session", {"name": "林巡檢", "email": "lin@example.com", "role": "developer"})
    source = _write_source(sources_root, "authored_by_lin.yaml")

    _post(api, "/api/configs", {"source_path": source, "format": "yaml"})

    author = subprocess.run(
        ["git", "-C", repo, "log", "-1", "--format=%an <%ae>"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert author == "林巡檢 <lin@example.com>"


def test_import_a_source_outside_the_whitelist_is_refused(api, tmp_path):
    _set_session(api)
    # tmp_path 不在 sources_root（白名單）底下。
    outside = tmp_path / "secret.yaml"
    outside.write_bytes(b"stolen\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/configs", {"source_path": str(outside), "format": "yaml"})

    assert exc.value.code == _UNPROCESSABLE
    assert "白名單之外" in _detail(exc.value)  # 被拒的原因是白名單，不是別種 422


@pytest.mark.parametrize("where", ["browse", "inspect", "onboard"])
def test_a_plain_dotdot_path_out_of_the_whitelist_is_refused(api, sources_root, where):
    # v0.2.0 檢查點 4「以 ../ 嘗試逃逸白名單被攔截」的納管／瀏覽路徑那一半（#353）：路徑字面上
    # 從白名單根出發、用 `..` 走出去。其餘系統規格裡的 `..` 都夾在連結迴圈裡（F18）；單純的
    # `../` 只在核心層（T4）驗過。檔案真的存在，被拒的原因才會是白名單，不是找不到。
    outside = pathlib.Path(sources_root).parent / f"dotdot_escape_{where}.yaml"
    outside.write_bytes(b"secret: 1\n")
    path = f"{sources_root}/../{outside.name}"
    _set_session(api)
    calls = {
        "browse": lambda: _get(api, f"/api/browse?{urllib.parse.urlencode({'path': path})}"),
        "inspect": lambda: _post(api, "/api/inspect", {"source_path": path, "format": "yaml"}),
        "onboard": lambda: _post(api, "/api/configs", {"source_path": path, "format": "yaml"}),
    }

    with pytest.raises(urllib.error.HTTPError) as exc:
        calls[where]()

    detail = json.dumps(_detail(exc.value), ensure_ascii=False)
    assert (exc.value.code, "白名單之外" in detail) == (_UNPROCESSABLE, True)


def test_import_with_an_unknown_format_is_refused_as_a_bad_value(api, sources_root):
    # format 不是允許值是「送錯值」（422），不是「與既有狀態衝突」（409）——InvalidFormat
    # 雖屬 ConfigListError，端點特別先接它映 422（#175 的資安審查）。
    _set_session(api)
    source = _write_source(sources_root, "badfmt.yaml")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/configs", {"source_path": source, "format": "notaformat"})

    assert exc.value.code == _UNPROCESSABLE
    assert "format" in _detail(exc.value)


def test_importing_the_same_target_twice_is_refused(api, sources_root):
    _set_session(api)
    source = _write_source(sources_root, "dup.yaml")
    _post(api, "/api/configs", {"source_path": source, "format": "yaml"})

    # 同一個 target 再納管一次：與既有條目衝突（409），不是輸入值不合法（422）。
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/configs", {"source_path": source, "format": "yaml"})

    assert exc.value.code == _CONFLICT


@pytest.mark.skipif(
    os.getuid() == 0,
    reason="root 讀得穿 chmod 000；這條在非 root 的 test-tools 映像（uid 501）跑得到，"
    "映像系統測試以 root 執行故無法佈置這個前提",
)
def test_import_an_unreadable_source_is_refused_not_500(api, sources_root):
    # #175 AC4：檔案在、也到得了，但內容讀不出來（ContentUnreadable，不屬 SourceError 家族）
    # 早先漏接成 500。應回可行動的 422。
    _set_session(api)
    unreadable = pathlib.Path(sources_root) / "unreadable.yaml"
    unreadable.write_bytes(b"secret: 1\n")
    unreadable.chmod(0o000)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(api, "/api/configs", {"source_path": str(unreadable), "format": "yaml"})
        assert exc.value.code == _UNPROCESSABLE  # 422，不是 500
        assert "讀不出來" in _detail(exc.value)
    finally:
        unreadable.chmod(0o644)  # 讓 tmp 目錄清理得掉


def test_cli_import_goes_through_the_same_endpoint_as_the_page(api, sources_root):
    # ADR-00000009：CLI 納管走的是與畫面相同的 POST /api/configs。
    _set_session(api)
    source = _write_source(sources_root, "cli_import.yaml")

    result = _cli("import", "--api", api, "--source", source, "--format", "yaml", *_AUTHOR_FLAGS)

    assert result.returncode == 0
    assert "已納管" in result.stdout
    # 真的納管了：它的 target 出現在清單裡（走同一支端點，不是 CLI 自己讀清單檔）。
    targets = [row["target"] for row in _get(api, "/api/configs")]
    assert source in targets


def test_cli_import_is_refused_while_someone_edits_even_the_same_person(api, sources_root):
    # F23：一次只有一個編輯階段——同一個人在頁面上編輯時，CLI 也不繞過它寫進去；說出是誰。
    _set_session(api)
    held = _lock(api)
    source = _write_source(sources_root, "cli_held.yaml")
    try:
        result = _cli(
            "import", "--api", api, "--source", source, "--format", "yaml", *_AUTHOR_FLAGS
        )
    finally:
        _lock(api, "DELETE", payload={"token": held["token"]})

    targets = [row["target"] for row in _get(api, "/api/configs")]
    assert (result.returncode, "陳小明" in result.stderr, source in targets) == (1, True, False)


def test_browse_lists_a_directory_within_the_whitelist(api, sources_root):
    # 自己的子目錄，內容各則不同——不去列共用的 sources_root（別則也往那寫，會相依）。
    base = pathlib.Path(sources_root) / "browse_here"
    base.mkdir(exist_ok=True)
    (base / "sub").mkdir(exist_ok=True)
    (base / "conf.yaml").write_bytes(b"a: 1\n")

    query = urllib.parse.urlencode({"path": str(base)})
    listing = _get(api, f"/api/browse?{query}")

    names = [entry["name"] for entry in listing["entries"]]
    kinds = {entry["name"]: entry["kind"] for entry in listing["entries"]}
    assert kinds["sub"] == "dir"
    assert kinds["conf.yaml"] == "file"
    assert names == sorted(names)  # 依名字排序是契約——dict 比對驗不到，明確斷言順序


def test_browse_a_path_outside_the_whitelist_is_refused(api, tmp_path):
    # tmp_path 不在 sources_root（白名單）底下。
    query = urllib.parse.urlencode({"path": str(tmp_path)})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(api, f"/api/browse?{query}")

    assert exc.value.code == _UNPROCESSABLE
    # detail 帶機器可讀的 kind，讓前端依原因＋角色分流（不靠比對中文字串，#13）。
    detail = _detail(exc.value)
    assert detail["kind"] == "outside_roots"
    assert "白名單之外" in detail["message"]
    # 也帶解析後路徑與建議加入的目錄前綴（tmp_path 是目錄 → suggested 即其 realpath），
    # 讓前端「加入白名單」預填解析後的目錄、而非使用者打的原字串。
    assert detail["resolved"] == os.path.realpath(str(tmp_path))
    assert detail["suggested"] == os.path.realpath(str(tmp_path))


def test_browse_a_symlink_that_escapes_the_whitelist_is_refused(api, sources_root, tmp_path):
    # io/browse 的整條 realpath 防線就是為了擋這個：白名單內放一個指向外面的符號連結，
    # 解析後落在白名單外→拒絕。沒有這條，一個把 realpath 拿掉的迴歸會靜靜地放行（#185）。
    escape = pathlib.Path(sources_root) / "escape"
    escape.mkdir(exist_ok=True)
    link = escape / "leak"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(tmp_path)  # tmp_path 在白名單（sources_root）之外
    query = urllib.parse.urlencode({"path": str(link)})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(api, f"/api/browse?{query}")

    assert exc.value.code == _UNPROCESSABLE
    detail = _detail(exc.value)
    assert detail["kind"] == "outside_roots"
    assert "白名單之外" in detail["message"]


def test_browse_a_file_directly_in_a_whitelist_root_lists_the_root_and_selects_it(
    api, sources_root
):
    # 原本這一則斷言「指向檔案→not_a_directory」；F1（人工驗收 U05）起改成列它所在的目錄並選它。
    # 這裡是檔案就在白名單根底下的那一種：上層目錄就是根本身，仍在白名單內。
    a_file = pathlib.Path(sources_root) / "not_a_dir.yaml"
    a_file.write_bytes(b"x\n")
    query = urllib.parse.urlencode({"path": str(a_file)})

    listing = _get(api, f"/api/browse?{query}")

    assert (listing["path"], listing["selected"]) == (
        os.path.realpath(sources_root), os.path.realpath(a_file),
    )


# ── 瀏覽指向檔案（F1，人工驗收 U05、U10）────────────────────────────────────
# 貼一個檔案的完整路徑就找到它：回它所在目錄的清單，並標出那一個。白名單的檢查照舊在解析後的
# 真正路徑上做，上層目錄也要在白名單內；白名單外不透露檔案在不在。


def _browse_refused(api, path) -> dict:
    """瀏覽 `path` 預期被拒，回 detail。"""
    query = urllib.parse.urlencode({"path": str(path)})
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(api, f"/api/browse?{query}")
    assert exc.value.code == _UNPROCESSABLE
    return _detail(exc.value)


def test_browsing_a_file_within_the_whitelist_lists_its_directory_and_selects_it(
    api, sources_root
):
    base = pathlib.Path(sources_root) / "browse_file"
    base.mkdir(exist_ok=True)
    (base / "picked.yaml").write_bytes(b"a: 1\n")
    (base / "other.yaml").write_bytes(b"b: 2\n")
    query = urllib.parse.urlencode({"path": str(base / "picked.yaml")})

    listing = _get(api, f"/api/browse?{query}")

    assert (listing["path"], listing.get("selected")) == (
        os.path.realpath(base), os.path.realpath(base / "picked.yaml"),
    )


def test_browsing_a_directory_selects_nothing(api, sources_root):
    # 只有指向檔案時才標「已選」；一般的目錄瀏覽仍是 null，不是缺這個欄位。
    base = pathlib.Path(sources_root) / "browse_dir_selects_nothing"
    base.mkdir(exist_ok=True)
    query = urllib.parse.urlencode({"path": str(base)})

    listing = _get(api, f"/api/browse?{query}")

    assert ("selected" in listing, listing.get("selected")) == (True, None)


def test_browsing_a_path_that_does_not_exist_is_not_found(api, sources_root):
    detail = _browse_refused(api, pathlib.Path(sources_root) / "no_such_file.yaml")

    assert detail["kind"] == "not_found"


def test_a_missing_path_says_to_check_it_rather_than_to_onboard_it(api, sources_root):
    # 人工驗收 U10 的觀察：不存在的路徑要說檢查路徑或確認檔案存在，不該建議直接納管。
    missing = pathlib.Path(sources_root) / "no_such_file.yaml"

    message = _browse_refused(api, missing)["message"]

    assert (str(missing) in message, "檢查" in message, "納管" in message) == (True, True, False)


def test_browsing_through_a_file_as_if_it_were_a_directory_is_not_found(api, sources_root):
    # 路徑中間一段是檔案（plain.yaml/inner）——開檔得到的也是「不是目錄」，但那不是「它是檔案」，
    # 不能拿 plain.yaml 去選。
    plain = pathlib.Path(sources_root) / "plain_middle.yaml"
    plain.write_bytes(b"x: 1\n")

    detail = _browse_refused(api, plain / "inner")

    assert detail["kind"] == "not_found"


def test_a_symlink_to_a_file_elsewhere_in_the_whitelist_selects_the_real_file(api, sources_root):
    # 連結解析後的真正路徑才是要選的那一個——納管記下的也是它。
    real = pathlib.Path(sources_root) / "browse_real"
    links = pathlib.Path(sources_root) / "browse_links"
    real.mkdir(exist_ok=True)
    links.mkdir(exist_ok=True)
    (real / "target.yaml").write_bytes(b"t: 1\n")
    alias = links / "alias.yaml"
    if alias.is_symlink() or alias.exists():
        alias.unlink()
    alias.symlink_to(real / "target.yaml")
    query = urllib.parse.urlencode({"path": str(alias)})

    listing = _get(api, f"/api/browse?{query}")

    assert (listing["path"], listing.get("selected")) == (
        os.path.realpath(real), os.path.realpath(real / "target.yaml"),
    )


def test_a_file_outside_the_whitelist_and_a_missing_one_there_are_refused_alike(api, tmp_path):
    # 白名單外不透露檔案在不在：有檔與沒檔，回的種類、建議加入的目錄都一樣，也都不選。
    (tmp_path / "exists.yaml").write_bytes(b"a: 1\n")

    names = ("exists.yaml", "missing.yaml")
    seen = [
        {key: str(value).replace(name, "<名字>") for key, value in _browse_refused(
            api, tmp_path / name
        ).items()}
        for name in names
    ]

    assert (seen[0], seen[0]["kind"]) == (seen[1], "outside_roots")


def test_a_whitelisted_symlink_to_a_file_outside_is_refused(api, sources_root, tmp_path):
    # 連結本身在白名單內，解析後的檔在外面——照白名單外拒絕，不選它。
    secret = tmp_path / "secret.yaml"
    secret.write_bytes(b"s: 1\n")
    escape = pathlib.Path(sources_root) / "escape_file"
    escape.mkdir(exist_ok=True)
    link = escape / "leak.yaml"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(secret)

    detail = _browse_refused(api, link)

    assert detail["kind"] == "outside_roots"


def test_a_whitelist_root_that_is_a_file_does_not_list_its_parent(api, repo, tmp_path):
    # 白名單的根本身是一個檔案（API 加不進去，但設定檔可以被手改）：它的上層目錄不在白名單內，
    # 不能因為「跳到檔案所在的目錄」就把它列出來。
    lone = tmp_path / "lone_root.yaml"
    lone.write_bytes(b"l: 1\n")
    (tmp_path / "neighbour.yaml").write_bytes(b"n: 1\n")
    roots_path = pathlib.Path(repo) / "allowed-roots.toml"
    original = roots_path.read_text(encoding="utf-8")
    roots_path.write_text(
        original + f'\n[[roots]]\nprefix = "{lone}"\nadded_by = "test"\n'
        'added_at = "2026-01-01T00:00:00Z"\n',
        encoding="utf-8",
    )
    try:
        detail = _browse_refused(api, lone)
    finally:
        roots_path.write_text(original, encoding="utf-8")

    assert detail["kind"] == "not_a_directory"


def test_a_symlink_to_a_whitelist_root_that_is_a_file_does_not_list_its_parent(
    api, repo, sources_root, tmp_path
):
    # 同上，但經過連結：上層目錄要以**解析後的真正路徑**的上層判定——不是貼進來那條路徑的上層。
    lone = tmp_path / "lone_root_linked.yaml"
    lone.write_bytes(b"l: 1\n")
    link = pathlib.Path(sources_root) / "to_lone_root.yaml"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(lone)
    roots_path = pathlib.Path(repo) / "allowed-roots.toml"
    original = roots_path.read_text(encoding="utf-8")
    roots_path.write_text(
        original + f'\n[[roots]]\nprefix = "{lone}"\nadded_by = "test"\n'
        'added_at = "2026-01-01T00:00:00Z"\n',
        encoding="utf-8",
    )
    try:
        detail = _browse_refused(api, link)
    finally:
        roots_path.write_text(original, encoding="utf-8")

    assert detail["kind"] == "not_a_directory"


def _behind_a_loop(sources_root, tmp_path) -> pathlib.Path:
    """白名單內放一個連結迴圈，旁邊一個指向白名單外目錄的連結；外面那個目錄有 sub/secret.yaml。"""
    base = pathlib.Path(sources_root) / "browse_unstable"
    base.mkdir(exist_ok=True)
    (tmp_path / "outdir" / "sub").mkdir(parents=True, exist_ok=True)
    (tmp_path / "outdir" / "sub" / "secret.yaml").write_bytes(b"s: 1\n")
    for name, to in (("loop", base / "loop"), ("link_out", tmp_path / "outdir")):
        link = base / name
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(to)
    return base


def test_a_directory_hidden_behind_a_symlink_loop_and_an_outside_link_is_not_listed(
    api, sources_root, tmp_path
):
    # Python 3.11 的 realpath 遇到迴圈就不再解析後面那幾段：`loop/..` 讓字串看起來回到白名單內，
    # `link_out` 卻沒被解析——白名單判定看的是字串，核心開的卻是外面的目錄。不可以列出來。
    base = _behind_a_loop(sources_root, tmp_path)

    detail = _browse_refused(api, f"{base}/loop/../link_out/sub")

    assert "secret.yaml" not in json.dumps(detail, ensure_ascii=False)


def test_a_file_hidden_behind_a_symlink_loop_and_an_outside_link_is_not_selected(
    api, sources_root, tmp_path
):
    # 同上，指向外面的檔案：不可以因為「跳到檔案所在的目錄」而列出外面的目錄、選到外面的檔。
    base = _behind_a_loop(sources_root, tmp_path)

    detail = _browse_refused(api, f"{base}/loop/../link_out/sub/secret.yaml")

    assert "selected" not in detail


@pytest.mark.skipif(
    os.getuid() == 0,
    reason="root 讀得穿權限；這條在非 root 的 test-tools 映像跑得到",
)
def test_a_directory_on_the_way_that_cannot_be_entered_is_named(api, sources_root):
    # 路上某一層進不去（有 r 沒有 x）：指名擋住的那一層，不把整條路徑說成「目錄讀不出來」。
    closed = pathlib.Path(sources_root) / "browse_no_traverse"
    closed.mkdir(exist_ok=True)
    (closed / "inside.yaml").write_bytes(b"i: 1\n")
    closed.chmod(0o600)
    try:
        detail = _browse_refused(api, closed / "inside.yaml")
    finally:
        closed.chmod(0o755)

    assert f"擋住的是 {os.path.realpath(closed)}（" in detail["message"]


def test_a_named_pipe_is_refused_saying_only_regular_files_can_be_picked(api, sources_root):
    # 只有一般檔案能靠貼路徑選取；具名管道照樣拒絕，並說明為什麼。
    fifo = pathlib.Path(sources_root) / "browse_pipe"
    if fifo.exists() or fifo.is_symlink():
        fifo.unlink()
    os.mkfifo(fifo)

    detail = _browse_refused(api, fifo)

    assert (detail["kind"], "一般檔案" in detail["message"]) == ("not_a_directory", True)


def test_a_symlink_loop_is_refused_not_selected(api, sources_root):
    # 連結迴圈解析不到任何檔案。Linux 上以 O_NOFOLLOW|O_DIRECTORY 開它得到的是 ENOTDIR，
    # 「不是目錄就去上層找」的寫法會誤選這個連結——它不是一般檔案，不能選。
    loop = pathlib.Path(sources_root) / "browse_loop"
    if loop.is_symlink() or loop.exists():
        loop.unlink()
    loop.symlink_to(loop)

    detail = _browse_refused(api, loop)

    assert detail["kind"] == "not_a_directory"


@pytest.mark.skipif(
    os.getuid() == 0,
    reason="root 讀得穿權限；這條在非 root 的 test-tools 映像跑得到",
)
def test_a_file_in_a_directory_that_can_be_entered_but_not_listed_names_that_directory(
    api, sources_root
):
    # 上層目錄只有 x（進得去、列不出來）：不硬選，回「讀不出來」並指名是哪個目錄。
    blind = pathlib.Path(sources_root) / "browse_blind"
    blind.mkdir(exist_ok=True)
    (blind / "hidden.yaml").write_bytes(b"h: 1\n")
    blind.chmod(0o111)
    try:
        detail = _browse_refused(api, blind / "hidden.yaml")
    finally:
        blind.chmod(0o755)

    assert (detail["kind"], detail.get("resolved")) == ("unreadable", os.path.realpath(blind))


def test_cli_browse_goes_through_the_same_endpoint_as_the_page(api, sources_root):
    base = pathlib.Path(sources_root) / "cli_browse"
    base.mkdir(exist_ok=True)
    (base / "picked.yaml").write_bytes(b"a: 1\n")

    result = _cli("browse", "--api", api, "--path", str(base))

    assert result.returncode == 0
    assert "picked.yaml" in result.stdout


def test_cli_browse_of_a_file_lists_its_directory_and_says_which_one_is_picked(api, sources_root):
    # F1：與畫面同一支端點——指向檔案時印出所在目錄的清單，並寫出已選的那一個。
    base = pathlib.Path(sources_root) / "cli_browse_file"
    base.mkdir(exist_ok=True)
    (base / "picked.yaml").write_bytes(b"a: 1\n")

    result = _cli("browse", "--api", api, "--path", str(base / "picked.yaml"))

    assert f"已選：{os.path.realpath(base / 'picked.yaml')}" in result.stdout


# ── POST /api/inspect 偵測（#195）──────────────────────────────────────────


def test_inspect_returns_format_ambiguities_and_summary(api, sources_root):
    source = _write_source(sources_root, "detect.yaml", b"enabled: no\nmax_vel: 0.8\n")

    result = _post(api, "/api/inspect", {"source_path": source, "format": "yaml"})

    assert result["format"] == "yaml"
    assert result["field_count"] == len(result["types"])
    assert "max_vel" in result["types"]
    # 「no」是 YAML 的歧義寫法：列出、指名行號與原樣的值（不自動修正）。
    lines = {a["value"]: a["line"] for a in result["ambiguities"]}
    assert lines["no"] == 1
    assert result["ambiguities"][0]["readings"]  # 有給可能的讀法
    # 原始權限一併帶回（§5.1 一行摘要的第三項）。
    assert result["permissions"]["mode"]


def test_a_file_with_ambiguous_values_is_onboarded_and_listed(api, sources_root):
    # v0.2.0 檢查點 2「含歧義值的檔案能列出警告清單且不阻擋匯入」的後一半（#353）：偵測時列出
    # 歧義，納管照樣成功、條目出現在清單裡。歧義只在別的規格的前置步驟裡被納管過，沒有一則
    # 明文斷言它。
    _set_session(api)
    source = _write_source(sources_root, "ambiguous_onboard.yaml", b"enabled: no\nmax_vel: 0.8\n")
    found = _post(api, "/api/inspect", {"source_path": source, "format": "yaml"})["ambiguities"]
    assert [a["value"] for a in found] == ["no"]

    entry = _post(
        api, "/api/configs",
        {"source_path": source, "format": "yaml", "ambiguity_note": "enabled 的 no 是 false"},
    )

    assert entry["uid"] in [listed["uid"] for listed in _get(api, "/api/configs")]


def test_inspect_previews_the_saved_default_hostname_onboarding_will_use(api, sources_root):
    # 確認畫面要在納管前預覽 hostname（AC5：核對機器身分）。#385 起它是清單檔的
    # [defaults] hostname——共用的設定庫保存的是 amr01（conftest 的 _MINIMAL_LIST）。
    source = _write_source(sources_root, "hostname_preview.yaml", b"a: 1\n")

    result = _post(api, "/api/inspect", {"source_path": source, "format": "yaml"})

    assert result["hostname"] == "amr01"


# ── 新納管預設主機名稱（#385）：查看、候選的判定、確認或修改、沒保存時納管被拒 ──────────────
# 每一則都在 `host_name_service` 自己的設定庫與執行期目錄上：還沒保存名稱，服務剛起來。


def _host_name(service):
    return _get(service.url, "/api/host-name")


def _put_host_name(service, hostname, token=_ACQUIRE):
    return _send(service.url, "PUT", "/api/host-name", {"hostname": hostname}, token=token)


def _as(service, role):
    identity = {"name": "陳小明", "email": "ming@example.com", "role": role}
    _post(service.url, "/api/session", identity)


def _record_candidate(service, record):
    (service.runtime / "host-candidate.json").write_text(json.dumps(record), encoding="utf-8")


def _saved_default(service):
    text = (service.repo / "config-list.toml").read_text(encoding="utf-8")
    return load_config_list(text).defaults.hostname


def _head(repo):
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _with_entries(service, *hostnames):
    """在那份設定庫裡放幾筆既有條目（各自的 hostname），並提交。"""
    root = service.repo
    (root / "files").mkdir(exist_ok=True)
    body = (root / "config-list.toml").read_text(encoding="utf-8")
    for index, hostname in enumerate(hostnames):
        name = f"e{index}"
        (root / "files" / f"{name}.yaml").write_text("x: 1\n", encoding="utf-8")
        body += (
            f'\n[[files]]\nuid = "mfz3k9e{index}"\nname = "{name}"\nhostname = "{hostname}"\n'
            f'source = "files/{name}.yaml"\ntarget = "/opt/robot/config/{name}.yaml"\n'
            'format = "yaml"\ngroups = []\n'
        )
    (root / "config-list.toml").write_text(body, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=seed", "-c", "user.email=s@e.x",
         "commit", "-q", "-m", "chore: 既有條目"],
        check=True,
    )


def test_viewing_the_default_hostname_needs_neither_the_edit_right_nor_the_developer_role(
    host_name_service,
):
    # 維護者 11/17：查看不需要編輯權，確認與修改才需要；一般使用者只能查看。
    _as(host_name_service, "user")

    assert _host_name(host_name_service)["saved"] is None


def test_a_candidate_recorded_for_this_start_is_offered_as_this_starts_candidate(
    host_name_service,
):
    _record_candidate(
        host_name_service, {"start_id": host_name_service.start_id(), "hostname": "amr07"}
    )

    view = _host_name(host_name_service)

    assert (view["candidate"], view["unconfirmed"]) == ("amr07", None)


def test_a_candidate_from_another_start_is_not_used(host_name_service):
    _record_candidate(host_name_service, {"start_id": "b" * 32, "hostname": "amr07"})

    view = _host_name(host_name_service)

    assert (view["candidate"], "沒有收到本次啟動" in view["unconfirmed"]) == (None, True)


def test_without_a_candidate_the_reason_points_to_the_launch_tool_output(host_name_service):
    # exec 根本進不去時，服務無從得知原因——不猜，指向啟動工具的輸出（維護者 11/17）。
    view = _host_name(host_name_service)

    assert (view["candidate"], "啟動工具的輸出" in view["unconfirmed"]) == (None, True)


def test_an_unavailable_record_shows_the_reason_the_launch_tool_recorded(host_name_service):
    _record_candidate(
        host_name_service,
        {"start_id": host_name_service.start_id(), "unavailable": "hostname: command not found"},
    )

    view = _host_name(host_name_service)

    assert (view["candidate"], "hostname: command not found" in view["unconfirmed"]) == (
        None,
        True,
    )


def test_a_malformed_candidate_says_it_is_not_valid(host_name_service):
    (host_name_service.runtime / "host-candidate.json").write_bytes(b"{nope")

    view = _host_name(host_name_service)

    assert (view["candidate"], "不合法" in view["unconfirmed"]) == (None, True)


def test_a_left_behind_temporary_file_is_not_taken_as_a_candidate(host_name_service):
    leftover = host_name_service.runtime / ".config_manager-abc.tmp"
    leftover.write_text(
        json.dumps({"start_id": host_name_service.start_id(), "hostname": "amr07"}),
        encoding="utf-8",
    )

    assert _host_name(host_name_service)["candidate"] is None


def test_replacing_the_published_start_id_file_does_not_change_the_judgement(
    host_name_service,
):
    # 服務用自己記憶體裡的識別碼判定，不重讀執行期目錄裡那一份。
    _record_candidate(
        host_name_service, {"start_id": host_name_service.start_id(), "hostname": "amr07"}
    )
    (host_name_service.runtime / "start-id").write_text("c" * 32 + "\n", encoding="utf-8")

    assert _host_name(host_name_service)["candidate"] == "amr07"


def test_the_next_start_does_not_use_the_previous_starts_candidate(host_name_service):
    _record_candidate(
        host_name_service, {"start_id": host_name_service.start_id(), "hostname": "amr07"}
    )

    with host_name_service.another_start() as restarted:
        view = _get(restarted, "/api/host-name")

    assert view["candidate"] is None


def test_entries_and_candidate_that_disagree_are_both_listed_and_nothing_is_prefilled(
    host_name_service,
):
    # 候選來源不一致時不默默選一個：列出每個來源與它的值，由開發者確認（維護者 11/17）。
    _with_entries(host_name_service, "amr01", "amr01")
    _record_candidate(
        host_name_service, {"start_id": host_name_service.start_id(), "hostname": "amr07"}
    )

    view = _host_name(host_name_service)

    assert (
        sorted((source["kind"], source["hostname"]) for source in view["sources"]),
        view["prefill"],
    ) == ([("candidate", "amr07"), ("entries", "amr01")], None)


def test_a_single_source_is_prefilled_but_not_saved(host_name_service):
    _with_entries(host_name_service, "amr01", "amr01")

    view = _host_name(host_name_service)

    assert (view["prefill"], view["saved"]) == ("amr01", None)


def test_entries_with_different_hostnames_are_not_a_source(host_name_service):
    # 遷移只認「既有條目的 hostname 全部相同」（維護者 11/17）。
    _with_entries(host_name_service, "amr01", "amr02")

    assert _host_name(host_name_service)["sources"] == []


def test_a_developer_holding_the_edit_right_saves_the_default_hostname(host_name_service):
    _as(host_name_service, "developer")

    _put_host_name(host_name_service, "amr07")

    assert (_host_name(host_name_service)["saved"], _saved_default(host_name_service)) == (
        "amr07",
        "amr07",
    )


def test_each_save_is_recorded_with_the_values_before_and_after_and_the_operator(
    host_name_service,
):
    _as(host_name_service, "developer")
    _put_host_name(host_name_service, "amr07")

    _put_host_name(host_name_service, "amr08")

    log = subprocess.run(
        ["git", "-C", str(host_name_service.repo), "log", "-1", "--format=%an%n%s"],
        capture_output=True, text=True, check=True,
    ).stdout
    author, subject = log.splitlines()
    assert (author, "amr07" in subject, "amr08" in subject) == ("陳小明", True, True)


def test_saving_the_default_leaves_existing_entries_unchanged(host_name_service):
    _with_entries(host_name_service, "amr01")
    before = load_config_list(
        (host_name_service.repo / "config-list.toml").read_text(encoding="utf-8")
    ).files
    _as(host_name_service, "developer")

    _put_host_name(host_name_service, "amr07")

    after = load_config_list(
        (host_name_service.repo / "config-list.toml").read_text(encoding="utf-8")
    ).files
    assert after == before


def test_the_user_role_cannot_save_the_default_hostname(host_name_service):
    _as(host_name_service, "user")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _put_host_name(host_name_service, "amr07")

    assert (exc.value.code, _saved_default(host_name_service)) == (_FORBIDDEN, None)


def test_saving_without_the_edit_right_is_refused_and_writes_nothing(host_name_service):
    _as(host_name_service, "developer")
    head = _head(host_name_service.repo)

    with pytest.raises(urllib.error.HTTPError):
        _put_host_name(host_name_service, "amr07", token=None)

    assert (_head(host_name_service.repo), _saved_default(host_name_service)) == (head, None)


def test_an_unsafe_default_hostname_is_refused_as_a_bad_value(host_name_service):
    _as(host_name_service, "developer")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _put_host_name(host_name_service, "amr/07")

    assert (exc.value.code, _saved_default(host_name_service)) == (_UNPROCESSABLE, None)


def test_onboarding_without_a_saved_default_hostname_is_refused_and_writes_nothing(
    host_name_service, sources_root
):
    # 還沒設定時只擋需要名稱的納管，後端也擋（API 直接送納管同樣被拒，維護者 11/17）。
    _as(host_name_service, "developer")
    source = _write_source(sources_root, "no_default_host.yaml", b"a: 1\n")
    head = _head(host_name_service.repo)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(host_name_service.url, "/api/configs", {"source_path": source, "format": "yaml"})

    assert (
        exc.value.code,
        "新納管預設主機名稱" in _detail(exc.value),
        _head(host_name_service.repo),
    ) == (_CONFLICT, True, head)


def test_without_a_saved_default_hostname_existing_configs_are_still_listed(host_name_service):
    # 還沒設定時只擋需要名稱的納管：既有資料照常（維護者 11/17）。
    _with_entries(host_name_service, "amr01")

    rows = _get(host_name_service.url, "/api/configs")

    assert [row["uid"] for row in rows] == ["mfz3k9e0"]


def test_inspect_reports_a_missing_default_hostname(host_name_service, sources_root):
    source = _write_source(sources_root, "inspect_no_default.yaml", b"a: 1\n")

    result = _post(
        host_name_service.url, "/api/inspect", {"source_path": source, "format": "yaml"}
    )

    assert (result["hostname"], "新納管預設主機名稱" in result["hostname_problem"]) == (None, True)


def test_onboarding_after_saving_writes_the_saved_hostname_into_the_new_entry(
    host_name_service, sources_root
):
    _as(host_name_service, "developer")
    _put_host_name(host_name_service, "amr07")
    source = _write_source(sources_root, "after_default_host.yaml", b"a: 1\n")

    entry = _post(
        host_name_service.url, "/api/configs", {"source_path": source, "format": "yaml"}
    )

    assert entry["hostname"] == "amr07"


def test_changing_the_default_after_onboarding_leaves_that_entry_unchanged(
    host_name_service, sources_root
):
    _as(host_name_service, "developer")
    _put_host_name(host_name_service, "amr07")
    source = _write_source(sources_root, "before_rename_host.yaml", b"a: 1\n")
    uid = _post(
        host_name_service.url, "/api/configs", {"source_path": source, "format": "yaml"}
    )["uid"]

    _put_host_name(host_name_service, "amr08")

    files = load_config_list(
        (host_name_service.repo / "config-list.toml").read_text(encoding="utf-8")
    ).files
    assert next(entry.hostname for entry in files if entry.uid == uid) == "amr07"


def test_onboard_strips_control_chars_from_the_ambiguity_note(api, sources_root, repo):
    # ambiguity_note 進 commit 內文，io/git.history 以 \x1e/\x1f 當分隔符解析——含這些字元會把整庫
    # 變更紀錄切壞。端點在寫入前去掉控制字元（保留內容），#14 審查的縱深防禦。就地讀 git log 驗。
    _set_session(api)
    source = _write_source(sources_root, "note_clean.yaml", b"enabled: no\n")

    _post(api, "/api/configs",
          {"source_path": source, "format": "yaml", "ambiguity_note": "a\x1eb\x1fc"})

    body = subprocess.run(
        ["git", "-C", repo, "log", "-1", "--format=%B"],
        capture_output=True, text=True, check=True,
    ).stdout
    assert "\x1e" not in body and "\x1f" not in body  # 分隔控制字元被去掉
    assert "abc" in body  # 內容保留、只去掉控制字元


def test_inspect_json_has_no_ambiguities_but_real_field_types(api, sources_root):
    # find_ambiguous 只有 yaml 會回非空；json 一律空。但型別／欄位數仍要是真的——json 的
    # Parsed.document 是原文（round-trip），若直接餵 infer_types 會一律回 0（#195 資安審查）。
    source = _write_source(sources_root, "detect.json", b'{"a": 1, "b": "x"}\n')

    result = _post(api, "/api/inspect", {"source_path": source, "format": "json"})

    assert result["ambiguities"] == []
    assert result["types"]["a"] == "int"
    assert result["types"]["b"] == "string"
    # 欄位數是真的（json 不再一律回 0）：與 types 一致，而 types 至少有 a、b 兩個欄位。
    assert result["field_count"] == len(result["types"])
    assert {"a", "b"} <= set(result["types"])


def test_inspect_a_pathologically_nested_file_is_refused_not_500(api, sources_root):
    # 刻意的深層巢狀會讓 parse／infer_types 遞迴爆掉 → 結構化 422，不是裸 500（#195 資安審查）。
    depth = 5000
    source = _write_source(sources_root, "deep.json", b"[" * depth + b"]" * depth)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/inspect", {"source_path": source, "format": "json"})

    assert exc.value.code == _UNPROCESSABLE


def test_inspect_a_syntax_error_is_a_structured_422_with_a_line(api, sources_root):
    # 語法錯誤直接拒絕，結構化 422 帶 file 與 line（供編輯器就地標示，§3.5.3）。
    source = _write_source(sources_root, "broken.yaml", b"a: [1, 2\nb: 3\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/inspect", {"source_path": source, "format": "yaml"})

    assert exc.value.code == _UNPROCESSABLE
    detail = _detail(exc.value)
    assert detail["file"] == source
    assert isinstance(detail["line"], int)


def test_inspect_a_source_outside_the_whitelist_is_refused(api, tmp_path):
    outside = tmp_path / "secret.yaml"
    outside.write_bytes(b"a: 1\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/inspect", {"source_path": str(outside), "format": "yaml"})

    assert exc.value.code == _UNPROCESSABLE
    assert "白名單之外" in _detail(exc.value)["message"]


def _hidden_behind_a_loop(sources_root, tmp_path) -> str:
    """白名單內一個連結迴圈＋一個指向白名單外目錄的連結；回一條藏住後者的路徑（F18）。"""
    base = pathlib.Path(sources_root) / "source_unstable"
    base.mkdir(exist_ok=True)
    (tmp_path / "outdir" / "sub").mkdir(parents=True, exist_ok=True)
    (tmp_path / "outdir" / "sub" / "secret.yaml").write_bytes(b"leaked_secret_key: 1\n")
    for name, to in (("loop", base / "loop"), ("link_out", tmp_path / "outdir")):
        link = base / name
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(to)
    return f"{base}/loop/../link_out/sub/secret.yaml"


def test_inspect_does_not_read_a_file_hidden_behind_a_symlink_loop(api, sources_root, tmp_path):
    # F18（安全）：偵測不需身分。藏在迴圈後面的白名單外檔案，不可以被讀進來、欄位也不可以回出來。
    path = _hidden_behind_a_loop(sources_root, tmp_path)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/inspect", {"source_path": path, "format": "yaml"})

    assert (exc.value.code, "leaked_secret_key" in exc.value.read().decode("utf-8")) == (
        _UNPROCESSABLE, False,
    )


def test_inspect_a_non_utf8_source_is_refused(api, sources_root):
    # 二進位／非 UTF-8 的檔案不是文字，無法以文字格式解析 → 結構化 422（不是 500）。
    source = _write_source(sources_root, "binary.yaml", b"\xff\xfe\x00 not utf-8\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/inspect", {"source_path": source, "format": "yaml"})

    assert exc.value.code == _UNPROCESSABLE
    assert "UTF-8" in _detail(exc.value)["message"]


def test_inspect_an_unknown_format_is_refused(api, sources_root):
    source = _write_source(sources_root, "inspect_badfmt.yaml", b"a: 1\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/inspect", {"source_path": source, "format": "notaformat"})

    assert exc.value.code == _UNPROCESSABLE


def test_cli_inspect_goes_through_the_same_endpoint_as_the_page(api, sources_root):
    source = _write_source(sources_root, "cli_inspect.yaml", b"enabled: no\n")

    result = _cli("inspect", "--api", api, "--source", source, "--format", "yaml")

    assert result.returncode == 0
    assert "format：yaml" in result.stdout
    assert "no" in result.stdout  # 歧義列出來了


# ── POST /api/allowed-roots 白名單維護（#202）──────────────────────────────────


def test_get_allowed_roots_lists_the_whitelist_prefixes(api, sources_root):
    # 讀白名單根：browse 的起點、與一般使用者「檢視允許範圍」都靠它。唯讀、無角色門檻。
    result = _get(api, "/api/allowed-roots")

    assert isinstance(result["prefixes"], list)
    assert sources_root in result["prefixes"]  # api 夾具種進去的那個根


def test_a_developer_can_add_a_root_to_the_whitelist(api, tmp_path):
    # 開發者把一個真實可見的目錄加進白名單，回傳更新後的前綴清單、含剛加的那個。
    _set_session(api)  # developer
    new_root = tmp_path / "added_root"
    new_root.mkdir()

    result = _post(api, "/api/allowed-roots", {"prefix": str(new_root)})

    assert str(new_root) in result["prefixes"]


def test_adding_a_root_records_the_session_identity_and_a_server_timestamp(api, repo, tmp_path):
    # 是誰加的取自 session 身分（不由請求自報，否則紀錄可造假）、何時加的由伺服器蓋時間。
    # 端點只回前綴清單，who／when 記在設定檔裡，故讀回檔案驗證（用 core.load，不自己解析）。
    _post(api, "/api/session", {"name": "林工程", "email": "lin@example.com", "role": "developer"})
    recorded = tmp_path / "recorded_root"
    recorded.mkdir()

    _post(api, "/api/allowed-roots", {"prefix": str(recorded)})

    text = pathlib.Path(repo, "allowed-roots.toml").read_text(encoding="utf-8")
    added = next(r for r in load_allowed_roots(text).roots if r.prefix == str(recorded))
    assert added.added_by == "林工程 <lin@example.com>"
    assert added.added_at  # 伺服器蓋了時間戳，非空


def test_adding_a_root_already_in_the_whitelist_is_a_conflict(api, tmp_path):
    # 重複新增（存的是 realpath，尾斜線／symlink 都會解析到同一個）→ 與現狀衝突 409，
    # 不是裸 500。core 的訊息已可行動（指出是哪兩筆）。
    _set_session(api)  # developer
    dup = tmp_path / "dup_root"
    dup.mkdir()
    _post(api, "/api/allowed-roots", {"prefix": str(dup)})  # 第一次成功

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/allowed-roots", {"prefix": str(dup)})  # 第二次衝突

    assert exc.value.code == _CONFLICT


def test_a_normal_user_cannot_add_a_root(api, tmp_path):
    # 白名單維護僅開發者可用（§7.9、W2）：一般使用者被拒，角色不夠是 403。
    _post(api, "/api/session", {"name": "王小美", "email": "mei@example.com", "role": "user"})
    new_root = tmp_path / "user_root"
    new_root.mkdir()

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/allowed-roots", {"prefix": str(new_root)})

    assert exc.value.code == _FORBIDDEN


def test_a_root_added_through_the_api_takes_effect_immediately(api, tmp_path):
    # AC9 的核心：新增的根不必重啟就生效——加之前瀏覽被拒，加之後同一個服務就瀏覽得進去。
    _set_session(api)  # developer
    fresh = tmp_path / "fresh_root"
    fresh.mkdir()
    (fresh / "a_file.yaml").write_text("k: 1\n", encoding="utf-8")
    query = urllib.parse.urlencode({"path": str(fresh)})

    # 加之前：白名單外 → 422。
    with pytest.raises(urllib.error.HTTPError) as before:
        _get(api, f"/api/browse?{query}")
    assert before.value.code == _UNPROCESSABLE

    _post(api, "/api/allowed-roots", {"prefix": str(fresh)})

    # 加之後：同一個服務、不重啟，就瀏覽得進去了。
    listing = _get(api, f"/api/browse?{query}")
    assert [entry["name"] for entry in listing["entries"]] == ["a_file.yaml"]


def test_adding_a_root_that_is_not_there_is_a_structured_422(api, tmp_path):
    # 指向不存在的目錄 → 422（AllowedRootUnreachable），不是 500。
    _set_session(api)  # developer
    ghost = tmp_path / "does-not-exist"

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/allowed-roots", {"prefix": str(ghost)})

    assert exc.value.code == _UNPROCESSABLE
    # 只斷言狀態碼分不出「到不了」與別種 422（本檔自訂標準）——斷言被拒原因。
    assert "到不了" in _detail(exc.value)


# ── GET 檢視擴充 + DELETE /api/allowed-roots 白名單維護（#15）──────────────────


def test_get_allowed_roots_also_lists_who_and_when_per_root(api, sources_root):
    # #15 檢視面板要顯示每個根是誰、何時加的。GET 加法式擴充：保留 prefixes（不破壞 #13 的
    # browse 消費），新增 roots——每筆帶原樣 prefix（移除用識別碼）、resolved（realpath，顯示
    # 用）、added_by、added_at。
    result = _get(api, "/api/allowed-roots")

    assert "prefixes" in result  # #13 的欄位還在（加法式，不破壞既有消費）
    seed = next(root for root in result["roots"] if root["resolved"] == sources_root)
    # 誰／何時都被列出且非空——不寫死值：本機夾具種 "seed"／固定時間，映像由 entrypoint 種
    # "部署設定 (CM_ALLOWED_ROOTS)"／蓋當下時間（`CM_SYSTEM_BASE_URL` 對外部映像跑時）。
    assert seed["added_by"] and seed["added_at"]


def test_a_developer_removes_a_root_after_confirming(api, tmp_path):
    # 帶 confirmed 才真刪；刪後回更新的清單、不再含它。
    _set_session(api)  # developer
    doomed = tmp_path / "doomed_root"
    doomed.mkdir()
    _post(api, "/api/allowed-roots", {"prefix": str(doomed)})

    result = _delete(api, "/api/allowed-roots", {"prefix": str(doomed), "confirmed": True})

    assert str(doomed) not in result["prefixes"]


def test_removing_a_root_unconfirmed_lists_the_affected_items_and_conflicts(api, repo, listing):
    # AC3：移除時若有受影響的納管項目，列出並要求確認、不靜默移除。未帶 confirmed → 回受影響
    # 清單 + 409。受影響＝清單檔中 target（realpath）落在被移除前綴（realpath）底下的條目。
    listing("a")  # 納管項目 a，target 在 <repo>/deployed/a.yaml
    _set_session(api)  # developer
    deployed = str(pathlib.Path(repo) / "deployed")
    _post(api, "/api/allowed-roots", {"prefix": deployed})  # 把 <repo>/deployed 加成一個根

    with pytest.raises(urllib.error.HTTPError) as exc:
        _delete(api, "/api/allowed-roots", {"prefix": deployed, "confirmed": False})

    assert exc.value.code == _CONFLICT
    affected = _detail(exc.value)["affected"]
    assert any("a.yaml" in item["target"] for item in affected)
    assert any(item["ref"].startswith("a@") for item in affected)


def test_a_normal_user_cannot_remove_a_root(api, tmp_path):
    # 白名單維護僅開發者可用（§7.9、W2）：一般使用者被拒，角色不夠是 403。
    _set_session(api)  # developer 先加一個根
    protected = tmp_path / "protected_root"
    protected.mkdir()
    _post(api, "/api/allowed-roots", {"prefix": str(protected)})
    _post(api, "/api/session", {"name": "王小美", "email": "mei@example.com", "role": "user"})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _delete(api, "/api/allowed-roots", {"prefix": str(protected), "confirmed": True})

    assert exc.value.code == _FORBIDDEN


def test_removing_a_prefix_that_is_not_in_the_whitelist_is_not_found(api):
    # 以檔案原樣 prefix 定位；定位不到就 404（不是衝突、不是輸入格式錯），不靜默成 no-op。
    _set_session(api)  # developer

    with pytest.raises(urllib.error.HTTPError) as exc:
        _delete(api, "/api/allowed-roots", {"prefix": "/opt/nowhere-root", "confirmed": True})

    assert exc.value.code == _NOT_FOUND


def test_removing_an_unknown_prefix_unconfirmed_is_404_not_a_confirm_dialog(api):
    # 未確認 + 不存在的前綴：要 404，不是回一個「0 個受影響、請確認」的誤導對話框
    # （拼錯的前綴看起來像真的要刪某個東西）。以檔案原樣 prefix 定位，定位不到就大聲失敗。
    _set_session(api)  # developer

    with pytest.raises(urllib.error.HTTPError) as exc:
        _delete(api, "/api/allowed-roots", {"prefix": "/opt/typo-root", "confirmed": False})

    assert exc.value.code == _NOT_FOUND


def test_confirmed_removal_deletes_despite_affected_items_which_stay_onboarded(api, repo, tmp_path):
    # AC3 的另一半：受影響清單是資訊性、不連動解除納管。帶 confirmed 就算底下有納管項目也照樣
    # 移除，且那些項目仍在（target 是絕對路徑、apply 不靠白名單）。少了這條，把「資訊性」誤讀成
    # 「阻擋性」（有受影響就一律 409）的回歸會靜默通過。
    root = tmp_path / "confirm_root"
    root.mkdir()
    _write_config_list(repo, ("mfz3k9qd", "underroot", str(root / "deployed.yaml")))
    _set_session(api)  # developer
    _post(api, "/api/allowed-roots", {"prefix": str(root)})

    # 未確認：先回受影響清單（含 underroot）＋409，不靜默移除。
    with pytest.raises(urllib.error.HTTPError) as exc:
        _delete(api, "/api/allowed-roots", {"prefix": str(root), "confirmed": False})
    assert exc.value.code == _CONFLICT
    assert any(item["ref"].startswith("underroot@") for item in _detail(exc.value)["affected"])

    # 帶 confirmed：儘管底下有受影響項目仍真刪。
    result = _delete(api, "/api/allowed-roots", {"prefix": str(root), "confirmed": True})
    assert str(root) not in result["prefixes"]
    # 受影響的納管項目仍在——移除白名單根不連動解除納管。
    assert any(row["name"] == "underroot" for row in _get(api, "/api/configs"))


def test_affected_list_excludes_entries_outside_the_removed_prefix(api, repo, tmp_path):
    # 受影響＝target 落在被移除前綴底下的條目。單看「有沒有含到該筆」不夠——decide 過度涵蓋
    # （漏掉前綴比對、回傳全部）也會讓 any 斷言通過。放一筆落在前綴外的條目，釘住它不被誤列。
    scope_root = tmp_path / "scope_root"
    scope_root.mkdir()
    _write_config_list(
        repo,
        ("mfz3k9qi", "inside", str(scope_root / "in.yaml")),
        ("mfz3k9qo", "outside", str(tmp_path / "outside.yaml")),
    )
    _set_session(api)  # developer
    _post(api, "/api/allowed-roots", {"prefix": str(scope_root)})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _delete(api, "/api/allowed-roots", {"prefix": str(scope_root), "confirmed": False})

    refs = [item["ref"] for item in _detail(exc.value)["affected"]]
    assert any(ref.startswith("inside@") for ref in refs)  # 前綴內的被列出
    assert not any(ref.startswith("outside@") for ref in refs)  # 前綴外的不被誤列


def test_get_roots_resolves_symlink_prefixes_for_display_keeping_the_stored_prefix(
    api, repo, tmp_path
):
    # resolved 是 realpath（顯示用）、prefix 是檔案原樣（移除識別碼）。對一個以 symlink 字面值存入
    # 的根，兩者不同：交換它們（忘了 realpath、或 prefix 誤存 realpath）會讓 symlink 根顯示錯誤、
    # 或識別碼變 realpath 而對不回檔案原樣、刪不掉。現有測試的 prefix 與 resolved 恆等，抓不到對調。
    real = tmp_path / "real_target"
    real.mkdir()
    link = tmp_path / "link_alias"
    link.symlink_to(real)
    roots_path = pathlib.Path(repo, "allowed-roots.toml")
    original = roots_path.read_text(encoding="utf-8")
    roots_path.write_text(
        original + f'\n[[roots]]\nprefix = "{link}"\n'
        'added_by = "seed"\nadded_at = "2026-01-01T00:00:00Z"\n',
        encoding="utf-8",
    )
    try:
        roots = _get(api, "/api/allowed-roots")["roots"]
        entry = next(r for r in roots if r["prefix"] == str(link))
        assert entry["resolved"] == str(real)  # realpath 解析後（顯示用）
        assert entry["prefix"] == str(link)  # 檔案原樣（移除識別碼），與 resolved 不同
    finally:
        roots_path.write_text(original, encoding="utf-8")  # 還原共享 session repo 的白名單


# ── GET /api/candidate-count（候選檔案數預覽，#206）─────────────────────────


def test_a_developer_gets_a_candidate_count_for_a_prefix_outside_the_whitelist(api, tmp_path):
    # 候選數預覽走白名單外——那正是新增流程的重點（要數的前綴此刻還沒加進白名單）。tmp_path
    # 不在 sources_root（白名單）底下，仍數得到；數的是遞迴的一般檔（含子目錄），不讀內容。
    _set_session(api)  # developer
    prefix = tmp_path / "candidates"
    prefix.mkdir()
    (prefix / "a.yaml").write_text("x")
    (prefix / "b.conf").write_text("y")
    (prefix / "sub").mkdir()
    (prefix / "sub" / "c.ini").write_text("z")

    query = urllib.parse.urlencode({"prefix": str(prefix)})
    result = _get(api, f"/api/candidate-count?{query}")

    assert result == {"count": 3, "capped": False}


def test_a_normal_user_cannot_get_a_candidate_count(api, tmp_path):
    # 走白名單外、探測主機目錄 metadata——套與白名單維護一致的開發者門檻，角色不夠是 403（#206）。
    _post(api, "/api/session", {"name": "王小美", "email": "mei@example.com", "role": "user"})
    prefix = tmp_path / "user_prefix"
    prefix.mkdir()

    query = urllib.parse.urlencode({"prefix": str(prefix)})
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(api, f"/api/candidate-count?{query}")

    assert exc.value.code == _FORBIDDEN


def test_a_candidate_count_prefix_with_a_literal_dotdot_is_unprocessable(api, tmp_path):
    # 字面 .. 是輸入的值不合法（可逃逸）→ 422，比照 browse 的 io 錯誤映射。
    _set_session(api)  # developer
    query = urllib.parse.urlencode({"prefix": str(tmp_path / "sub" / ".." / "x")})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(api, f"/api/candidate-count?{query}")

    assert exc.value.code == _UNPROCESSABLE


def test_a_candidate_count_for_a_nonexistent_prefix_is_unprocessable(api, tmp_path):
    # 不存在／不是目錄 → 422（具名結果，不回 0——0 會把打錯路徑誤報成沒有可納管檔）。
    _set_session(api)  # developer
    query = urllib.parse.urlencode({"prefix": str(tmp_path / "does-not-exist")})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(api, f"/api/candidate-count?{query}")

    assert exc.value.code == _UNPROCESSABLE


# ── T9／T17：開發／部署模式（GET /api/mode，#47）────────────────────────────────
# 模式由後端依 `CM_MODE` 判定、回報給前端；沒有改它的端點。角色（能做什麼）與模式（階段行為）
# 正交：同一張權限表在兩種模式下給同一個答案。

_METHOD_NOT_ALLOWED = 405


def test_the_backend_reports_the_mode_and_defaults_to_deployment(api):
    # 就地起的服務沒給 mode、映像裡的 entrypoint 沒設 CM_MODE——兩邊都該落在較嚴的部署模式。
    assert _get(api, "/api/mode") == {"mode": "deployment"}


def test_a_development_mode_server_reports_development(api_developing):
    assert _get(api_developing, "/api/mode") == {"mode": "development"}


def test_the_mode_cannot_be_changed_over_http(api):
    # 前端（或任何 client）改不了模式：沒有寫入端點，POST 是 405 而不是 404——路徑存在、只是不收。
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/mode", {"mode": "development"})

    assert exc.value.code == _METHOD_NOT_ALLOWED
    assert _get(api, "/api/mode") == {"mode": "deployment"}


@pytest.mark.parametrize("server", ["api", "api_developing"])
def test_a_developer_may_maintain_the_whitelist_in_either_mode(server, request, tmp_path):
    # 部署環境下仍可能需要開發者調整白名單（#47）：候選數預覽走開發者門檻，兩種模式都放行。
    base = request.getfixturevalue(server)
    _set_session(base)  # developer
    prefix = tmp_path / "either_mode"
    prefix.mkdir()
    (prefix / "a.yaml").write_text("x")

    query = urllib.parse.urlencode({"prefix": str(prefix)})

    assert _get(base, f"/api/candidate-count?{query}") == {"count": 1, "capped": False}


@pytest.mark.parametrize("server", ["api", "api_developing"])
def test_a_normal_user_may_not_maintain_the_whitelist_in_either_mode(server, request, tmp_path):
    # 反過來也一樣：開發模式不會順手放寬角色——一般使用者在兩種模式下都是 403。
    base = request.getfixturevalue(server)
    _post(base, "/api/session", {"name": "王小美", "email": "mei@example.com", "role": "user"})
    prefix = tmp_path / "either_mode_user"
    prefix.mkdir()

    query = urllib.parse.urlencode({"prefix": str(prefix)})
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(base, f"/api/candidate-count?{query}")

    assert exc.value.code == _FORBIDDEN
    _set_session(base)


# ── #222：onboard／inspect 的例外映射缺口（與 #209 同類）─────────────────────


def test_onboard_write_path_failure_is_a_structured_500_not_a_bare_500(api, sources_root, repo):
    # 案1：寫入/回滾路徑失敗——這裡以 .git/index.lock 讓 git 動不了（回滾的 unstage 也失敗
    # → OnboardLeftBehind）。應映成帶可行動訊息（指名殘留、下一步）的 500，不是丟掉訊息的裸 500。
    _set_session(api)  # 納管要有作者
    src = _write_source(sources_root, "wf_fail.yaml")
    lock = pathlib.Path(repo) / ".git" / "index.lock"
    lock.write_text("", encoding="utf-8")
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(api, "/api/configs", {"source_path": src, "format": "yaml"})
        assert exc.value.code == _SERVER_ERROR
        assert "下一步" in exc.value.read().decode("utf-8")  # 帶可行動訊息，非裸 500
    finally:
        lock.unlink()


def test_a_source_path_with_a_nul_byte_is_refused_not_a_bare_500(api):
    # 案2：NUL 字元讓 realpath 拋 ValueError（非 OSError），不接住會漏成裸 500。應回結構化 422。
    _set_session(api)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/configs", {"source_path": "/tmp/a\x00b.yaml", "format": "yaml"})

    assert exc.value.code == _UNPROCESSABLE


def test_an_oversized_ambiguity_note_is_refused_not_a_bare_500(api, sources_root):
    # 案3：ambiguity_note 無上限時過大會讓 git commit 以 E2BIG 失敗→裸 500。設上限→422。
    _set_session(api)
    src = _write_source(sources_root, "bignote.yaml")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/configs",
              {"source_path": src, "format": "yaml", "ambiguity_note": "x" * 20_000})

    assert exc.value.code == _UNPROCESSABLE


def test_add_root_write_failure_is_a_structured_500_not_a_bare_500(api, repo, tmp_path):
    # #248：寫入/commit/回滾失敗（.git/index.lock → git 動不了、回滾 unstage 也失敗
    # → AllowedRootLeftBehind）應映成帶可行動訊息的 500，不裸 500（比照 #222 onboard）。
    _set_session(api)  # developer
    new_root = tmp_path / "wf_add_root"
    new_root.mkdir()
    lock = pathlib.Path(repo) / ".git" / "index.lock"
    lock.write_text("", encoding="utf-8")
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(api, "/api/allowed-roots", {"prefix": str(new_root)})
        assert exc.value.code == _SERVER_ERROR
        assert "下一步" in exc.value.read().decode("utf-8")
    finally:
        lock.unlink()
        # 回滾失敗留下的擴張還原給後續 spec（session 共用 repo）。
        subprocess.run(["git", "-C", str(repo), "reset", "--hard", "-q", "HEAD"], check=False)


def test_a_source_with_a_control_char_in_its_path_is_refused_not_a_bare_500(api, sources_root):
    # #248：來源 realpath 最後兩段含控制字元 → derive_name → record → RecordFieldUnsafe
    # （ChangeError）。onboard 的 rollback 已還原 repo（無殘留），但錯誤映射漏 ChangeError
    # → 裸 500。分隔符守衛正確觸發、應回 422，不是被誤報成 Internal Server Error。
    _set_session(api)
    weird_dir = pathlib.Path(sources_root) / "ctl\x1fdir"
    weird_dir.mkdir()
    (weird_dir / "cfg.yaml").write_text("a: 1\n", encoding="utf-8")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/configs", {"source_path": str(weird_dir / "cfg.yaml"), "format": "yaml"})

    assert exc.value.code == _UNPROCESSABLE


def test_remove_root_write_failure_is_a_structured_500_not_a_bare_500(api, repo, tmp_path):
    # #248：移除路徑的寫入/commit/回滾失敗也映成 500，不裸 500（與 add 對稱）。
    _set_session(api)  # developer
    doomed = tmp_path / "doomed_root"
    doomed.mkdir()
    _post(api, "/api/allowed-roots", {"prefix": str(doomed)})  # 先加（committed）才刪得到
    lock = pathlib.Path(repo) / ".git" / "index.lock"
    lock.write_text("", encoding="utf-8")
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _delete(api, "/api/allowed-roots", {"prefix": str(doomed), "confirmed": True})
        assert exc.value.code == _SERVER_ERROR
    finally:
        lock.unlink()
        subprocess.run(["git", "-C", str(repo), "reset", "--hard", "-q", "HEAD"], check=False)


# ── #250：CLI（api/cli.py）錯誤呈現——裸 traceback／傾印，違反 T10 ────────────


@contextlib.contextmanager
def _foreign_server(body):
    """一個回 200＋指定 body 的假服務——模擬 --api 指到別的服務／代理落地頁。"""

    class Handler(http.server.BaseHTTPRequestHandler):
        def _reply(self):
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        do_GET = _reply
        do_POST = _reply

        def log_message(self, *_args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


def test_cli_against_a_nonnumeric_port_is_a_readable_error_not_a_traceback():
    # #250：http://localhost:abc → http.client.InvalidURL（非 OSError／ValueError）先前逃出成
    # 裸 traceback。應回退成可讀訊息＋非零退出（T10）。
    result = _cli("list", "--api", "http://localhost:abc")

    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "config_manager:" in result.stderr


def test_cli_against_a_foreign_200_service_is_a_readable_error_not_a_traceback():
    # #250：外來服務回 200＋合法但異形 JSON → 成功路徑欄位存取（在 try 外）拋 KeyError/TypeError
    # → 裸 traceback。應回退成「非預期的回應」＋非零退出。
    with _foreign_server('[{"wrong": "shape"}]') as foreign:
        result = _cli("list", "--api", foreign)

    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "非預期的回應" in result.stderr


def test_cli_import_validation_error_is_readable_not_echoed_input(api, sources_root):
    # #250：FastAPI 的 request-validation 錯誤 detail 是 list 形；先前 _http_detail 直接 str() →
    # 把使用者送的超長 note 原樣回吐。應接每筆 msg 成可讀一行、不回吐 input。
    _set_session(api)
    src = _write_source(sources_root, "cli_note.yaml")
    huge = "x" * 20_000

    result = _cli(
        "import", "--api", api, "--source", src, "--format", "yaml", "--note", huge, *_AUTHOR_FLAGS
    )

    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert ("x" * 1000) not in result.stderr  # 沒有把超長輸入原樣回吐


def test_cli_serve_out_of_range_port_is_a_readable_error(monkeypatch, tmp_path):
    # #250：--port 99999 → uvicorn 綁 socket 時 OverflowError（非 OSError）裸 traceback。
    # serve_plan 應在計畫階段具名擋下 → 可讀訊息＋退出碼 2，不啟動也不崩。
    monkeypatch.setenv("CM_CONFIG_REPO", str(tmp_path))
    config_exit = 2  # 啟動接線錯（比照 ConfigRepoMissing 的退出碼）

    result = _cli("serve", "--port", "99999")

    assert result.returncode == config_exit
    assert "Traceback" not in result.stderr
    assert "65535" in result.stderr


def test_onboard_after_the_uid_horizon_is_a_500_with_a_message(api, sources_root, monkeypatch):
    # #257/#231：uid 的 8 碼 base36 空間用盡（2059 之後）→ new_uid 丟 UidHorizonReached。它直接
    # 繼承 Exception、不屬 _onboard_config 上面任何族，先前漏接成裸 500。應映成帶可行動訊息的 500。
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip("等維護者決定（#534）：uid 用盡要替換 new_uid，外部造不出")

    def _horizon(_now):
        raise UidHorizonReached("uid 空間用盡（horizon 2059）。下一步：見 ADR-00000012／#231")

    monkeypatch.setattr("config_manager.io.onboard.new_uid", _horizon)
    _set_session(api)
    source = _write_source(sources_root, "onboard_horizon.yaml", b"a: 1\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/configs", {"source_path": source, "format": "yaml"})

    assert exc.value.code == _SERVER_ERROR
    assert "2059" in _detail(exc.value)  # identity 的可行動訊息保住，不是裸 500


# ── T9：草稿與進版（#19；T18 移出的批次原子性在此）──────────────────────────


def _clear_drafts(api):
    # 階段掛在 app 上、跨規格存活；每則自己清，不靠「前一則有清」（#153）。捨棄也要編輯權（F23），
    # 取得要有身分：這個瀏覽器還沒說自己是誰才設——不改掉前一則刻意設的角色。
    if _get(api, "/api/session") is None:
        _set_session(api)
    _delete(api, "/api/drafts", {})


def _onboard(api, sources_root, name, content=b"max_vel: 0.8\n", note=""):
    _set_session(api)
    source = _write_source(sources_root, name, content)
    payload = {"source_path": source, "format": "yaml", "ambiguity_note": note}
    return _post(api, "/api/configs", payload)


def _head(repo):
    return subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def test_saving_a_draft_lists_it_and_leaves_the_target_untouched(api, sources_root):
    # 儲存草稿不寫到目標位置：草稿只存在編輯階段（T18）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "draft_keep.yaml")

    saved = _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"max_vel": 1.2}})

    assert [d["uid"] for d in saved["drafts"]] == [entry["uid"]]
    assert _get(api, "/api/drafts")["count"] == 1
    assert pathlib.Path(entry["target"]).read_bytes() == b"max_vel: 0.8\n"


def test_saving_a_draft_records_no_change(api, sources_root, repo):
    # 儲存草稿不產生變更紀錄（T18）——就地比 HEAD。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "draft_norecord.yaml")
    before = _head(repo)

    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"max_vel": 1.2}})

    assert _head(repo) == before


def test_a_draft_failing_layer_one_is_a_structured_422_and_is_not_kept(api, sources_root):
    # 納管時確認過的歧義值（`no`）仍在來源複本裡；改別的參數存草稿時第 1 層擋下、逐條回
    # 行號／訊息／建議（結構化，不是純字串），且階段不變。
    _clear_drafts(api)
    entry = _onboard(
        api, sources_root, "draft_bad.yaml", b"enabled: no\nmax_vel: 0.8\n", note="no 讀作 false"
    )

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"max_vel": 1.2}})

    detail = _detail(exc.value)
    assert exc.value.code == _UNPROCESSABLE
    assert (detail["uid"], detail["problems"][0]["line"]) == (entry["uid"], 1)
    assert detail["problems"][0]["suggestion"]
    assert _get(api, "/api/drafts")["count"] == 0


def test_saving_a_draft_with_an_unknown_path_is_unprocessable(api, sources_root):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "draft_path.yaml")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"nope": 1}})

    assert exc.value.code == _UNPROCESSABLE
    assert "nope" in _detail(exc.value)


def test_saving_a_draft_for_an_unknown_uid_is_not_found(api):
    _set_session(api)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/drafts", {"uid": "zzzzzzz9", "edits": {"a": 1}})

    assert exc.value.code == _NOT_FOUND


def test_discarding_one_draft_leaves_the_other_and_an_unknown_uid_is_not_found(api, sources_root):
    _clear_drafts(api)
    first = _onboard(api, sources_root, "discard_a.yaml")
    second = _onboard(api, sources_root, "discard_b.yaml")
    _post(api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(api, "/api/drafts", {"uid": second["uid"], "edits": {"max_vel": 1.5}})

    left = _delete(api, f"/api/drafts/{first['uid']}", {})

    assert [d["uid"] for d in left["drafts"]] == [second["uid"]]
    with pytest.raises(urllib.error.HTTPError) as exc:
        _delete(api, f"/api/drafts/{first['uid']}", {})
    assert exc.value.code == _NOT_FOUND


def test_promote_writes_every_target_and_clears_the_drafts(api, sources_root):
    # 進版是全域動作：兩份草稿一起送出、各自的目標改變、進版後草稿清空（T18）。
    _clear_drafts(api)
    first = _onboard(api, sources_root, "promote_a.yaml")
    second = _onboard(api, sources_root, "promote_b.yaml", b"speed: 1\n")
    _post(api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 2}})

    result = _post(api, "/api/promote", {})

    assert result["promoted"] == [first["uid"], second["uid"]]
    assert pathlib.Path(first["target"]).read_bytes() == b"max_vel: 1.2\n"
    assert pathlib.Path(second["target"]).read_bytes() == b"speed: 2\n"
    assert _get(api, "/api/drafts")["count"] == 0


def test_promote_records_one_cfg_change_per_config_authored_by_the_session(api, sources_root, repo):
    # 每份 config 各一筆變更紀錄、同一次操作、作者＝進版者（T18）。就地讀 git log 驗。
    _clear_drafts(api)
    first = _onboard(api, sources_root, "record_a.yaml")
    second = _onboard(api, sources_root, "record_b.yaml")
    _post(api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(api, "/api/drafts", {"uid": second["uid"], "edits": {"max_vel": 1.5}})

    _post(api, "/api/promote", {})

    log = subprocess.run(
        ["git", "-C", repo, "log", "-2", "--format=%s|%an <%ae>"],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    assert log == [
        f"cfg({second['uid']}): 修改參數（{second['name']}@{second['hostname']}）"
        "|陳小明 <ming@example.com>",
        f"cfg({first['uid']}): 修改參數（{first['name']}@{first['hostname']}）"
        "|陳小明 <ming@example.com>",
    ]


def test_promoting_writes_the_target_with_the_permissions_in_the_config_list(api, sources_root):
    # v0.3.0 檢查點 5「寫出後目標的權限符合清單檔」（#353）：先把目標改成與清單檔不同的 mode，
    # 進版寫出之後，目標的 mode／owner／group 是清單檔記的那一份。不先改的話，目標從納管起就是
    # 那個權限，斷言分不出寫出時有沒有套用。owner／group 名字查得到就是名字、查不到就是數字。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "promote_permissions.yaml", b"count: 1\n")
    wanted = _get(api, f"/api/configs/{entry['uid']}")["permissions"]
    target = pathlib.Path(entry["target"])
    target.chmod(0o600 if wanted["mode"] != "0600" else 0o640)

    _promote_value(api, entry["uid"], "count", 2)

    info = target.stat()
    owner, group = wanted["owner"], wanted["group"]
    owner_id = int(owner) if owner.isdigit() else pwd.getpwnam(owner).pw_uid
    group_id = int(group) if group.isdigit() else grp.getgrnam(group).gr_gid
    written = (f"{stat.S_IMODE(info.st_mode):04o}", info.st_uid, info.st_gid)
    assert written == (wanted["mode"], owner_id, group_id)


def test_promote_with_a_draft_whose_entry_left_the_list_writes_nothing(api, sources_root, listing):
    # 驗證失敗（草稿的條目已不在清單檔）→ 整批不進版：不寫出、不記錄，錯誤指名那一份。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "promote_gone.yaml")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"max_vel": 1.2}})
    listing()  # 清單檔換成空的：該 uid 不再受管

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/promote", {})

    assert exc.value.code == _UNPROCESSABLE
    assert _detail(exc.value)["uid"] == entry["uid"]
    assert pathlib.Path(entry["target"]).read_bytes() == b"max_vel: 0.8\n"


def test_promote_without_drafts_is_a_conflict(api):
    _clear_drafts(api)
    _set_session(api)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/promote", {})

    assert exc.value.code == _CONFLICT



def test_promote_kth_write_failure_restores_targets_and_withdraws_records(
    api, sources_root, repo
):
    # T9：寫出 N 份、第 k 份失敗 → 前 k−1 份目標還原為進版前內容、已產生的紀錄一併撤銷，
    # 最終狀態與進版前逐位元組相同；回帶訊息的 500、草稿保留供重試。
    # 第 k 份（k=2）的目標放在自己的子目錄，從服務行程外面設成不可寫（#535）。
    faults.skip_as_root()
    _clear_drafts(api)
    first = _onboard(api, sources_root, "rollback_a.yaml")
    second_dir = faults.own_dir(sources_root, "rollback_b")
    second = _onboard(api, sources_root, f"{second_dir}/rollback_b.yaml", b"speed: 1\n")
    _post(api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 2}})
    before = _head(repo)
    failing_call = 2  # 第 k 份（k=2）：第 1 份已寫出、已記錄，回滾才有東西可還原

    with (
        faults.read_only(faults.real_dir(second["target"])),
        pytest.raises(urllib.error.HTTPError) as exc,
    ):
        _post(api, "/api/promote", {})

    assert exc.value.code == _SERVER_ERROR
    # 產品對「第 2 份的目錄寫不進去」的說法，指名那個目錄（#535：換掉比對注入自帶的字）
    assert f"目標目錄無法寫入：{faults.real_dir(second['target'])}" in _detail(exc.value)
    assert pathlib.Path(first["target"]).read_bytes() == b"max_vel: 0.8\n"  # 第 1 份已寫出→還原
    assert pathlib.Path(second["target"]).read_bytes() == b"speed: 1\n"
    assert _head(repo) == before  # 第 1 份的紀錄撤銷
    assert _get(api, "/api/drafts")["count"] == failing_call  # 兩份草稿都保留，修好後可重試



_SECOND_WRITE = 2  # 第 k 份（k=2）：第 1 份已寫出、已記錄，回滾才有東西可還原
_MODE_BEFORE_PROMOTE = 0o640  # 和暫存檔的 0600 不同，還原有沒有回復 mode 才看得出來
_TWO_DRAFTS = 2


def _inject_second_write_failure(monkeypatch):
    """第 2 份寫出失敗；回被呼叫的目標清單。"""
    real_write = promote_io.write
    calls = []

    def _second_write_fails(target, content, permissions, roots):
        calls.append(target)
        if len(calls) == _SECOND_WRITE:
            raise TargetNotWritable(f"注入：{target} 寫不進去。下一步：無")
        real_write(target, content, permissions, roots)

    monkeypatch.setattr(promote_io, "write", _second_write_fails)
    return calls


def _temporaries_in(directory):
    names = (p.name for p in pathlib.Path(directory).iterdir())
    return sorted(name for name in names if name.startswith(".config_manager-"))


def _repo_state(repo):
    porcelain = subprocess.run(
        ["git", "-C", repo, "status", "--porcelain"], capture_output=True, text=True, check=True
    ).stdout
    count = subprocess.run(
        ["git", "-C", repo, "rev-list", "--count", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return _head(repo), count, porcelain


def test_promote_rollback_restores_mode_and_owner_and_leaves_no_temporary_file(
    api, sources_root, repo
):
    # T9（F29）：回到進版前不只是位元組——mode、owner／group 也要回來；目錄不留暫存檔；repo 乾淨、
    # 筆數不變。進版前先把第 1 份目標設成 0640（和暫存檔的 0600 不同），差異才看得出來。
    faults.skip_as_root()
    _clear_drafts(api)
    first = _onboard(api, sources_root, "rollback_mode_a.yaml")
    second_dir = faults.own_dir(sources_root, "rollback_mode_b")
    second = _onboard(api, sources_root, f"{second_dir}/rollback_mode_b.yaml", b"speed: 1\n")
    os.chmod(first["target"], _MODE_BEFORE_PROMOTE)
    before_stat = os.stat(first["target"])
    _post(api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 2}})
    before_repo = _repo_state(repo)

    with (
        faults.read_only(faults.real_dir(second["target"])),
        pytest.raises(urllib.error.HTTPError) as exc,
    ):
        _post(api, "/api/promote", {})

    assert exc.value.code == _SERVER_ERROR
    after_stat = os.stat(first["target"])
    assert pathlib.Path(first["target"]).read_bytes() == b"max_vel: 0.8\n"
    assert stat.S_IMODE(after_stat.st_mode) == _MODE_BEFORE_PROMOTE  # 不是暫存檔留下的 0600
    assert (after_stat.st_uid, after_stat.st_gid) == (before_stat.st_uid, before_stat.st_gid)
    assert _temporaries_in(pathlib.Path(first["target"]).parent) == []
    assert _repo_state(repo) == before_repo  # HEAD、筆數、乾淨


def test_promote_rollback_does_not_touch_the_config_whose_write_failed(
    api, sources_root, repo
):
    # T9（F29）：寫出失敗的那一份目標從沒被動過（write 原子、失敗＝沒動），回滾不該再去重寫它——
    # 位元組、mode、inode、修改時間都和進版前相同。否則 root 擁有的目標會被換成服務帳號的檔。
    # 目錄設成不可寫不動目標檔本身：位元組、inode、修改時間、mode 都不受影響（#535）。
    faults.skip_as_root()
    _clear_drafts(api)
    first = _onboard(api, sources_root, "rollback_untouched_a.yaml")
    second_dir = faults.own_dir(sources_root, "rollback_untouched_b")
    second = _onboard(
        api, sources_root, f"{second_dir}/rollback_untouched_b.yaml", b"speed: 1\n"
    )
    os.chmod(second["target"], _MODE_BEFORE_PROMOTE)
    before = os.stat(second["target"])
    _post(api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 2}})

    with (
        faults.read_only(faults.real_dir(second["target"])),
        pytest.raises(urllib.error.HTTPError) as exc,
    ):
        _post(api, "/api/promote", {})

    assert exc.value.code == _SERVER_ERROR
    after = os.stat(second["target"])
    assert pathlib.Path(second["target"]).read_bytes() == b"speed: 1\n"
    assert (after.st_ino, after.st_mtime_ns, stat.S_IMODE(after.st_mode)) == (
        before.st_ino, before.st_mtime_ns, _MODE_BEFORE_PROMOTE,
    )


def test_a_rollback_that_cannot_restore_a_target_names_it_and_leaves_it_as_new_content(
    api, sources_root, repo
):
    # T9（U24 第 2 輪）：第 2 份寫出失敗、回滾還原第 1 份時原子替換也失敗 → 500 的訊息同時列出
    # 殘留的目標路徑、原本的失敗與下一步；被列出的目標此刻**真的是新內容**（不是基準）；
    # 沒列的那份維持基準；HEAD 回到進版前；草稿保留。
    # 兩份放在同一個子目錄，第 2 筆 commit 時從服務行程外面把它設成不可寫（#535）：第 2 份寫不進去、
    # 還原第 1 份時也寫不回去。依賴後端執行 git hooks。
    faults.skip_as_root()
    _clear_drafts(api)
    shared = faults.own_dir(sources_root, "rollback_stuck")
    first = _onboard(api, sources_root, f"{shared}/rollback_stuck_a.yaml")
    second = _onboard(api, sources_root, f"{shared}/rollback_stuck_b.yaml", b"speed: 1\n")
    _post(api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 2}})
    before = _head(repo)

    with (
        faults.read_only_at_second_commit(repo, pathlib.Path(sources_root) / shared),
        pytest.raises(urllib.error.HTTPError) as exc,
    ):
        _post(api, "/api/promote", {})

    assert exc.value.code == _SERVER_ERROR
    # 回滾錯誤的 detail 是物件（#345）：可讀的那一整段在 message（規格變更，不是放寬）。
    detail = _message_of(_detail(exc.value))
    # 產品對「還原第 1 份時寫回失敗」與「第 2 份寫出失敗」的說法（#535：換掉比對注入自帶的字）
    assert f"{first['target']}——寫回操作前的內容時失敗" in detail
    assert "原本的失敗：目標目錄無法寫入" in detail
    assert "下一步" in detail
    assert pathlib.Path(first["target"]).read_bytes() == b"max_vel: 1.2\n"  # 列出的殘留是真的
    assert pathlib.Path(second["target"]).read_bytes() == b"speed: 1\n"
    assert _head(repo) == before
    assert _get(api, "/api/drafts")["count"] == _TWO_DRAFTS


def test_a_rollback_whose_chown_fails_names_the_target_as_left_behind(
    api, sources_root, repo, monkeypatch
):
    # T9（F29）：還原時 owner 設不回去（例如原本 root 擁有、服務帳號設不回 root）→ 誠實列為殘留，
    # 不靜默留成服務帳號的檔。原子替換：設不回去就不換上去，目標維持新內容。
    # 服務不以 root 跑，CI 測不到真的設回 root；以注入 PermissionError 觀察「設不回去時怎麼說」。
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_CHOWN_PENDING)
    _clear_drafts(api)
    first = _onboard(api, sources_root, "rollback_chown_a.yaml")
    second = _onboard(api, sources_root, "rollback_chown_b.yaml", b"speed: 1\n")
    _post(api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 2}})
    before = _head(repo)
    _inject_second_write_failure(monkeypatch)
    real_chown = os.chown
    chowns = []

    def _restore_chown_fails(path, uid, gid, **kwargs):
        # 第 1 次是第 1 份寫出時設擁有者（成功）；之後的是回滾還原時設回去（注入失敗）。
        chowns.append(path)
        if len(chowns) >= _SECOND_WRITE:
            raise PermissionError(1, "Operation not permitted")
        real_chown(path, uid, gid, **kwargs)

    monkeypatch.setattr(os, "chown", _restore_chown_fails)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/promote", {})

    assert exc.value.code == _SERVER_ERROR
    # 回滾錯誤的 detail 是物件（#345）：可讀的那一整段在 message（規格變更，不是放寬）。
    detail = _message_of(_detail(exc.value))
    assert first["target"] in detail and "Operation not permitted" in detail
    assert "原本的失敗" in detail
    assert len(chowns) >= _SECOND_WRITE  # 回滾真的試著把擁有者設回去
    assert pathlib.Path(first["target"]).read_bytes() == b"max_vel: 1.2\n"
    assert _head(repo) == before


# ── T9：內容和來源相同的草稿與沒有東西可記的寫入（#517）──────────────────────────
# 存草稿時寫出後和來源複本逐字相同 → 不存（同一份原本的草稿也拿掉），
# 回應明說。進版時遇到這種草稿（存下之後來源才變得一樣，例如「將現況
# 納入來源」）→ 具名的 409。退版到內容和目前相同的版本、已人工指定的
# 欄位再指定同一個型別也一樣。修之前都交給 git 的 commit 去失敗：回 500、
# 本文是整串 git 指令，帶作者的 name、email 與設定庫的絕對路徑。

# 整份回應本文不該出現的：git 指令、作者的 name 與 email（系統規格的身分）。
_GIT_LEAKS = (
    "Command '[",
    "returned non-zero exit status",
    "陳小明",
    "ming@example.com",
)


def _answered(call):
    """送一次寫入，回 (狀態碼, 整份回應本文)。

    本文讀一次原文、解析後以不跳脫中文的 JSON 文字回：比的是整份本文
    （`_detail` 回 dict 時 `in` 只比鍵）。
    """
    try:
        body = call()
    except urllib.error.HTTPError as error:
        raw = json.loads(error.read().decode("utf-8"))
        return error.code, json.dumps(raw, ensure_ascii=False)
    return 200, json.dumps(body, ensure_ascii=False)


def _leaks(text, repo):
    """本文裡出現的 git 指令、作者資料與設定庫的絕對路徑。"""
    return [word for word in (*_GIT_LEAKS, str(repo)) if word in text]


def _draft_uids(api):
    return [draft["uid"] for draft in _get(api, "/api/drafts")["drafts"]]


def _says_not_saved(text):
    """存草稿的回應有沒有說「內容和來源相同」「沒有存草稿」。"""
    return ("內容和來源相同" in text, "沒有存草稿" in text)


def _same_as_source_after_adopt(api, entry):
    """存草稿 0.9 → 在介面外把目標改成 0.9 → 將現況納入來源。

    之後這份草稿就和新的來源逐字相同。
    """
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"max_vel": 0.9}})
    pathlib.Path(entry["target"]).write_bytes(b"max_vel: 0.9\n")
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})


@pytest.mark.parametrize(
    ("case", "given"),
    [
        ("same-value", (b"max_vel: 0.8\n", "yaml", {"max_vel": 0.8})),
        ("empty-edits", (b"max_vel: 0.8\n", "yaml", {})),
        ("toml", (b"a = 1\n", "toml", {"a": 1})),
    ],
)
def test_saving_content_the_same_as_the_source_stores_no_draft_and_says_so(
    api, sources_root, case, given
):
    # 送和來源相同的值、空的改動、toml 一樣：寫出後和來源相同，不存草稿，
    # 回應說內容和來源相同、沒有存草稿。修之前存下了、草稿的 sha 等於來源
    # （量過，run 47735500738）。`given` 是（來源內容, 格式, 送的改動）。
    _clear_drafts(api)
    content, fmt, edits = given
    name = f"unchanged_save_{case}.{fmt}"
    entry = _onboard_as(api, sources_root, name, content, fmt)
    payload = {"uid": entry["uid"], "edits": edits}

    code, text = _answered(lambda: _post(api, "/api/drafts", payload))

    kept = entry["uid"] in _draft_uids(api)
    assert (code, *_says_not_saved(text), kept) == (200, True, True, False)


def test_saving_a_draft_back_to_the_source_value_drops_the_earlier_draft(
    api, sources_root
):
    # 先存 0.9（有草稿），再存回來源的 0.8：先前那份 0.9 的草稿也不在了。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "unchanged_save_back.yaml")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"max_vel": 0.9}})
    assert _draft_uids(api) == [entry["uid"]]
    payload = {"uid": entry["uid"], "edits": {"max_vel": 0.8}}

    code, text = _answered(lambda: _post(api, "/api/drafts", payload))

    kept = entry["uid"] in _draft_uids(api)
    assert (code, *_says_not_saved(text), kept) == (200, True, True, False)


def test_a_draft_that_became_the_same_as_its_source_is_refused_by_name_at_promote(
    api, sources_root, repo
):
    # 草稿存下之後，「將現況納入來源」讓來源變得和它一樣 → 進版沒有東西
    # 可記：具名的 409，指出這一份、下一步只捨棄這一份；不帶 git 指令與
    # 作者資料。草稿還在、目標與 HEAD 不變。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "unchanged_promote.yaml")
    _same_as_source_after_adopt(api, entry)
    before = _head(repo)
    try:
        code, text = _answered(lambda: _post(api, "/api/promote", {}))
        after = (
            _draft_uids(api),
            pathlib.Path(entry["target"]).read_bytes(),
            _head(repo) == before,
        )
    finally:
        _clear_drafts(api)

    assert (
        code,
        entry["uid"] in text,
        "捨棄" in text,
        "下一步：" in text,
        _leaks(text, repo),
    ) == (_CONFLICT, True, True, True, [])
    assert after == ([entry["uid"]], b"max_vel: 0.9\n", True)


@pytest.mark.parametrize("order", ["edited-first", "same-first"])
def test_a_batch_with_a_draft_the_same_as_its_source_names_only_that_one(
    api, sources_root, repo, order
):
    # 一份真的改了、一份和來源相同，一起進版 → 整批不進版，只指出相同的
    # 那一份；改了的那一份目標不變、HEAD 不變、兩份草稿都在。兩種存草稿的
    # 先後各一則（進版照存草稿的先後處理）。
    _clear_drafts(api)
    edited = _onboard(api, sources_root, f"unchanged_batch_edited_{order}.yaml")
    same = _onboard(api, sources_root, f"unchanged_batch_same_{order}.yaml")
    edit = {"uid": edited["uid"], "edits": {"max_vel": 0.9}}
    if order == "edited-first":
        _post(api, "/api/drafts", edit)
        _same_as_source_after_adopt(api, same)
    else:
        _same_as_source_after_adopt(api, same)
        _post(api, "/api/drafts", edit)
    before = _head(repo)
    both = sorted([edited["uid"], same["uid"]])
    try:
        code, text = _answered(lambda: _post(api, "/api/promote", {}))
        after = (
            pathlib.Path(edited["target"]).read_bytes(),
            _head(repo) == before,
            sorted(_draft_uids(api)) == both,
        )
    finally:
        _clear_drafts(api)

    assert (
        code,
        same["uid"] in text,
        edited["uid"] in text,
        edited["name"] in text,
        _leaks(text, repo),
    ) == (_CONFLICT, True, False, False, [])
    assert after == (b"max_vel: 0.8\n", True, True)


# ── 有第 1 層問題的那一行，送回等值的值就寫成合規寫法（#551）──────────────────────
# 等值的值一律取納管後 GET 給的那個值原樣送回，不在規格裡自己換算。存草稿與進版都用
# `_answered` 拿（狀態碼, 本文），回應裡的欄位用 `.get` 取：main 上紅在斷言。
_NO_FIELD = "（回應裡沒有這個欄位）"


def _value_at(values, path):
    for part in path.split("."):
        values = values[part]
    return values


def _problem_lines(body):
    """422 本文 `detail.problems[].line`；不是那種形狀（例如存成了）回空清單。"""
    detail = json.loads(body).get("detail")
    problems = (detail.get("problems") or []) if isinstance(detail, dict) else []
    return [problem.get("line") for problem in problems]


def _send_back(api, entry, paths, changed=None):
    """把 GET 給的 `paths` 那幾個值原樣送回（`changed` 另外改的值一起送），存草稿。"""
    given = _get(api, f"/api/configs/{entry['uid']}")["values"]
    edits = {path: _value_at(given, path) for path in paths} | (changed or {})
    return _answered(lambda: _post(api, "/api/drafts", {"uid": entry["uid"], "edits": edits}))


def _sent_back_and_promoted(api, sources_root, name, given):
    """納管 → 送回 → 進版；回（存草稿狀態碼, unchanged, 進版狀態碼, 目標檔全文）。

    `given` 是（來源內容, 格式, 送回的路徑）。"""
    content, fmt, paths = given
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, content, fmt)
    try:
        saved, body = _send_back(api, entry, paths)
        promoted, _ = _answered(lambda: _post(api, "/api/promote", {}))
        written = pathlib.Path(entry["target"]).read_text(encoding="utf-8")
    finally:
        _clear_drafts(api)
    return saved, json.loads(body).get("unchanged", _NO_FIELD), promoted, written


@pytest.mark.parametrize(
    ("case", "given", "expected"),
    [
        ("C2", (b"i: 1_000\nn: 1\n", "yaml", ["i"]), "i: 1000\nn: 1\n"),
        ("B3", (b"o: 010\nn: 1\n", "yaml", ["o"]), "o: 10\nn: 1\n"),
        ("B4", (b"h: 0x1F\nn: 1\n", "yaml", ["h"]), "h: 31\nn: 1\n"),
        ("B5", (b"p: +5\nn: 1\n", "yaml", ["p"]), "p: 5\nn: 1\n"),
        ("B6", (b"e: 1e3\nn: 1\n", "yaml", ["e"]), "e: 1000.0\nn: 1\n"),
        ("B7", (b"z: ~\nn: 1\n", "yaml", ["z"]), "z: null\nn: 1\n"),
        ("B10", (b"a: 1 \nn: 1\n", "yaml", ["a"]), "a: 1\nn: 1\n"),
        ("B12", (b"a = 1 \nn = 1\n", "toml", ["a"]), "a = 1\nn = 1\n"),
        ("B13", (b'{\n  "a": 1, \n  "n": 1\n}\n', "json", ["a"]), '{\n  "a": 1,\n  "n": 1\n}\n'),
        ("both", (b"i: 1_000\nh: 0x1F\nn: 1\n", "yaml", ["i", "h"]), "i: 1000\nh: 31\nn: 1\n"),
        # 護欄：ini 改值本來就換掉整個值（含行尾空白），main 上推論是綠
        ("B15", (b"[s]\na = 1 \nn = 1\n", "ini", ["s.a"]), "[s]\na = 1\nn = 1\n"),
    ],
)
def test_sending_back_the_same_value_on_a_layer_one_line_writes_that_line_canonically(
    api, sources_root, case, given, expected
):
    # 有第 1 層問題的那一行，送回 GET 給的等值的值：算修改，那一行寫成合規寫法（型別不變），
    # 存得成、進得了版。C2 量過 main 上進版 409（run 49101530422）；其餘推論。
    fmt = given[1]
    result = _sent_back_and_promoted(api, sources_root, f"fix_line_{case}.{fmt}", given)

    assert result == (200, False, 200, expected)


def test_sending_back_a_yes_string_writes_it_quoted(api, sources_root):
    # B2：`yes` 照 YAML 1.2 是字串（納管時確認過讀法）；不改型別的寫法只有加引號。
    given = (b"b: yes\nn: 1\n", "yaml", ["b"])
    saved, unchanged, promoted, written = _sent_back_and_promoted(
        api, sources_root, "fix_line_B2.yaml", given
    )

    quoted = written in ("b: 'yes'\nn: 1\n", 'b: "yes"\nn: 1\n')
    assert (saved, unchanged, promoted, quoted) == (200, False, 200, True)


def test_fixing_one_line_still_refuses_the_other_layer_one_line(api, sources_root):
    # 只送回第 1 行：第 1 行寫成合規，第 2 行沒送、照原文，整份照擋（不順手改正，N-2）。
    _clear_drafts(api)
    content = b"i: 1_000\nh: 0x1F\nn: 1\n"
    entry = _onboard_as(api, sources_root, "fix_line_only_one.yaml", content, "yaml")
    try:
        saved, body = _send_back(api, entry, ["i"])
    finally:
        _clear_drafts(api)

    assert (saved, _problem_lines(body)) == (422, [2])


def test_sending_back_a_clean_line_in_a_file_with_problems_changes_nothing(
    api, sources_root, repo
):
    # 護欄：沒問題的那一行送回等值的值，照舊算沒改（#517），不觸發整份改正。
    _clear_drafts(api)
    content = b"i: 1_000\na: 1\nn: 1\n"
    entry = _onboard_as(api, sources_root, "fix_line_clean.yaml", content, "yaml")
    try:
        saved, body = _send_back(api, entry, ["a"])
        kept = entry["uid"] in _draft_uids(api)
        source = (pathlib.Path(repo) / entry["source"]).read_bytes()
    finally:
        _clear_drafts(api)

    unchanged = json.loads(body).get("unchanged", _NO_FIELD)
    assert (saved, unchanged, kept, source) == (200, True, False, content)


@pytest.mark.parametrize(
    ("case", "given", "lines"),
    [
        # 維護者 12/13 定 A：改別的值時，別行的第 1 層問題照擋（量過 422）
        ("B1", (b"i: 1_000\nn: 1\n", "yaml"), [1]),
        # toml 多行字串裡的行尾空白是字串內容：拿掉就改了值，那一行照原文、照擋（寫的人補的護欄）
        ("multiline", (b'a = """x \ny"""\nn = 1\n', "toml"), [1]),
    ],
)
def test_changing_another_value_keeps_refusing_a_layer_one_line(
    api, sources_root, case, given, lines
):
    # 護欄：`multiline` 那則連 `a` 一起送回，那一行改不成合規寫法又不改值，就不改。
    content, fmt = given
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, f"fix_line_keep_{case}.{fmt}", content, fmt)
    paths = ["a"] if case == "multiline" else []
    try:
        saved, body = _send_back(api, entry, paths, changed={"n": 2})
    finally:
        _clear_drafts(api)

    assert (saved, _problem_lines(body)) == (422, lines)


def test_sending_back_a_duplicated_json_key_neither_fails_nor_corrupts_the_file(
    api, sources_root, repo
):
    # B14（json 重複 key）：修好要刪掉一個 key，留下哪一個要由人決定，#551 不自行決定（交維護者）。
    # 這則只守：送回等值的值，存草稿與進版都不回 500，目標檔與來源複本的位元組、讀回的值都不變。
    _clear_drafts(api)
    content = b'{"a": 1, "a": 2, "n": 1}\n'
    entry = _onboard_as(api, sources_root, "fix_line_B14.json", content, "json")
    try:
        before = _get(api, f"/api/configs/{entry['uid']}")["values"]
        saved, _ = _send_back(api, entry, ["a"])
        promoted, _ = _answered(lambda: _post(api, "/api/promote", {}))
        after = _get(api, f"/api/configs/{entry['uid']}")["values"]
        written = (
            pathlib.Path(entry["target"]).read_bytes(),
            (pathlib.Path(repo) / entry["source"]).read_bytes(),
        )
    finally:
        _clear_drafts(api)

    assert (saved != _SERVER_ERROR, promoted != _SERVER_ERROR, written, after == before) == (
        True, True, (content, content), True
    )


def _lint_fix_fields(api, uid):
    detail = _get(api, f"/api/configs/{uid}")
    return detail.get("lint_fixable") or [], detail.get("draft_lint_fixed") or []


def test_the_detail_lists_the_fields_whose_layer_one_line_can_be_fixed(api, sources_root):
    # 單筆內容帶出「送回等值的值就修得好」的欄位：頁面據此讓那一列動過就能存。
    # `m.k` 那一行的問題是縮排，換寫法修不好，不列；`n` 沒問題，不列。
    _clear_drafts(api)
    content = b"i: 1_000\nm:\n   k: 1\nn: 1\n"
    entry = _onboard_as(api, sources_root, "fix_line_fixable.yaml", content, "yaml")

    assert _lint_fix_fields(api, entry["uid"]) == (["i"], [])


def test_the_detail_does_not_list_a_line_that_only_a_value_change_would_fix(api, sources_root):
    # toml 多行字串裡的行尾空白是字串內容：拿掉就改了值，那一行不算修得好，不列（突變 M9 找到的
    # 缺口：存草稿時送回的值會照原本的引號寫回去，看不出差別，只有單筆內容看得出來）。
    _clear_drafts(api)
    content = b'a = """x \ny"""\nn = 1\n'
    entry = _onboard_as(api, sources_root, "fix_line_not_fixable.toml", content, "toml")

    assert _lint_fix_fields(api, entry["uid"]) == ([], [])


def test_the_detail_lists_the_fields_fixed_in_the_draft(api, sources_root):
    # 修好的那一行存進草稿之後，單筆內容說它在草稿裡已經修好：頁面之後每次存草稿都照送。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "fix_line_drafted.yaml", b"i: 1_000\nn: 1\n", "yaml")
    try:
        _send_back(api, entry, ["i"])
        fields = _lint_fix_fields(api, entry["uid"])
    finally:
        _clear_drafts(api)

    assert fields == (["i"], ["i"])


# 其他寫法（協調工作階段 2026-12-07 定）：每則先斷言「不回 500、本文不含
# git 指令與作者資料」（A），main 上紅在 A＝屬實；再斷言具名的 409 與
# 下一步（B）。


def _revert(api, uid, version):
    return _post(api, f"/api/configs/{uid}/revert", {"version": version})


def test_reverting_to_the_latest_version_with_nothing_to_record_is_refused_plainly(
    api, sources_root, repo
):
    # 只納管、退回最新那一筆（納管那一筆）：內容就是目前的內容、schema
    # 也沒變，沒有東西可退。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "unchanged_revert_latest.yaml")
    records = _history(api, entry["uid"], _EVERY_KIND)
    latest = records[0]["sha"]

    code, text = _answered(lambda: _revert(api, entry["uid"], latest))

    assert (code == _SERVER_ERROR, _leaks(text, repo)) == (False, []), (
        f"{code} {text}"
    )
    assert (
        code,
        "沒有東西可退" in text,
        "下一步：" in text,
        len(_history(api, entry["uid"], _EVERY_KIND)) == len(records),
        pathlib.Path(entry["target"]).read_bytes(),
    ) == (_CONFLICT, True, True, True, b"max_vel: 0.8\n")


def test_reverting_to_an_older_version_with_the_same_content_is_refused_plainly(
    api, sources_root, repo
):
    # 納管 0.8 → 進版 0.9 → 進版 0.8，再退回納管那一筆：不是最新那一筆，
    # 但內容和目前相同。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "unchanged_revert_older.yaml")
    _promote_value(api, entry["uid"], "max_vel", 0.9)
    _promote_value(api, entry["uid"], "max_vel", 0.8)
    imported = _history(api, entry["uid"], "import")[0]["sha"]
    count = len(_history(api, entry["uid"], _EVERY_KIND))

    code, text = _answered(lambda: _revert(api, entry["uid"], imported))

    assert (code == _SERVER_ERROR, _leaks(text, repo)) == (False, []), (
        f"{code} {text}"
    )
    assert (
        code,
        "沒有東西可退" in text,
        "下一步：" in text,
        len(_history(api, entry["uid"], _EVERY_KIND)) == count,
        pathlib.Path(entry["target"]).read_bytes(),
    ) == (_CONFLICT, True, True, True, b"max_vel: 0.8\n")


def test_reverting_to_the_same_content_before_the_schema_still_removes_the_schema(
    api, sources_root
):
    # 護欄：內容相同、schema 不同（納管之後才產生骨架）→ 照現行退版成功、
    # 拿掉 schema。擋「只比內容、不看 schema」的錯修法。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "unchanged_revert_schema.yaml")
    imported = _history(api, entry["uid"], "import")[0]["sha"]
    _post(api, f"/api/configs/{entry['uid']}/schema", {})

    code, text = _answered(lambda: _revert(api, entry["uid"], imported))

    effect = json.loads(text).get("schema_effect")
    assert (code, effect) == (200, "remove"), text


def test_specifying_the_same_manual_type_again_is_refused_plainly(
    api, sources_root, repo
):
    # 已經人工指定成 double 的欄位，再指定一次 double：schema 不變，
    # 沒有東西可記。
    entry = _onboard(api, sources_root, "unchanged_types.yaml", b"timeout: 5\n")
    _specify(api, entry["uid"], "timeout", "float")
    count = len(_history(api, entry["uid"], "meta"))

    code, text = _answered(lambda: _specify(api, entry["uid"], "timeout", "float"))

    assert (code == _SERVER_ERROR, _leaks(text, repo)) == (False, []), (
        f"{code} {text}"
    )
    assert (
        code,
        "已經是" in text,
        "下一步：" in text,
        len(_history(api, entry["uid"], "meta")) == count,
    ) == (_CONFLICT, True, True, True)


def test_saving_the_same_default_hostname_again_answers_without_the_git_command(
    host_name_service,
):
    # 讀碼：和現在保存的相同就什麼都不做、不 commit（推論 200）。修之前若
    # 回 500、本文是 git 指令，就和上面幾則同一個原因。
    service = host_name_service
    _as(service, "developer")
    _put_host_name(service, "amr07")
    before = _head(service.repo)

    code, text = _answered(lambda: _put_host_name(service, "amr07"))

    assert (code == _SERVER_ERROR, _leaks(text, service.repo)) == (False, []), (
        f"{code} {text}"
    )
    assert (code, _head(service.repo) == before) == (200, True)


def test_a_real_edit_is_still_saved_and_promoted(api, sources_root):
    # 護欄：真的改了的照舊存草稿、進版。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "unchanged_guard_edit.yaml")
    payload = {"uid": entry["uid"], "edits": {"max_vel": 0.9}}

    saved, _ = _answered(lambda: _post(api, "/api/drafts", payload))
    kept = _draft_uids(api)
    promoted, _ = _answered(lambda: _post(api, "/api/promote", {}))

    target = pathlib.Path(entry["target"]).read_bytes()
    assert (saved, kept, promoted, target) == (
        200, [entry["uid"]], 200, b"max_vel: 0.9\n",
    )


def test_a_real_edit_whose_commit_fails_for_another_reason_is_not_called_unchanged(
    api, sources_root, repo
):
    # 護欄：真的改了的草稿、進版時 commit 因別的原因失敗（結束碼 1，和
    # 沒東西可記時一樣）→ 照現行回 500、草稿還在，不說成和來源相同。
    # commit 由設定庫的 commit-msg hook 以結束碼 1 拒絕，git 指令照真的跑（#535）：錯修法寫在
    # `_git`、`_do_commit`、`record` 或 `write_failures` 都擋得到。依賴後端執行 git hooks。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "unchanged_guard_commit.yaml")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"max_vel": 0.9}})

    try:
        with faults.commit_refused(repo):
            code, text = _answered(lambda: _post(api, "/api/promote", {}))
        kept = _draft_uids(api)
    finally:
        _clear_drafts(api)

    said = "內容和來源相同" in text
    assert (code, said, kept) == (_SERVER_ERROR, False, [entry["uid"]])


# ── T9：回滾未竟的訊息與恢復指引（F37，11/9 U24 第 2 輪）──────────────────────────────────
# 照實際會出現的失敗注入（11/5 U24 第 2 輪那段原文）：第 2 份寫出時設擁有者被拒——writer 自己組出帶
# 「下一步：…。」的原本失敗；回滾還原第 1 份時設擁有者也被拒——PermissionError 帶當時的暫存檔名。
# 期望字句來自 11/9 定稿的恢復指引（cm-verify fix-plan-F36-F38-20261109 第三、十節），
# 不是從程式抄來的。

# 還原時設擁有者被拒（#535 的逐則表）：要目標屬於別的帳號，外部造不出同一種失敗。
_CHOWN_PENDING = (
    "等維護者決定（#534）：還原時設擁有者被拒要目標屬於別的帳號，"
    "外部造不出同一種失敗"
)


def _realistic_chown_refusals(monkeypatch):
    """第 1 次設擁有者（第 1 份寫出）照常；之後每一次（第 2 份寫出、回滾還原第 1 份）都被拒，
    錯誤帶當時的路徑。"""
    real_chown = os.chown
    calls = []

    def _chown(path, uid, gid, **kwargs):
        calls.append(path)
        if len(calls) >= _SECOND_WRITE:
            raise PermissionError(1, "Operation not permitted", path)
        real_chown(path, uid, gid, **kwargs)

    monkeypatch.setattr(os, "chown", _chown)
    return calls


def _message_of(detail):
    """回滾未竟的可讀訊息：現在 detail 是字串；之後若改成帶 message 的物件（#345）也讀得到。"""
    return detail["message"] if isinstance(detail, dict) else detail


def _promote_left_behind(api, sources_root, repo, monkeypatch, name):
    """兩份草稿、照實際的失敗進版 → 回 (第 1 份, 第 2 份, 進版前 HEAD, 訊息)。"""
    _clear_drafts(api)
    first = _onboard(api, sources_root, f"{name}_a.yaml")
    second = _onboard(api, sources_root, f"{name}_b.yaml", b"speed: 1\n")
    _post(api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 2}})
    before = _head(repo)
    _realistic_chown_refusals(monkeypatch)
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/promote", {})
    return first, second, before, (exc.value.code, _message_of(_detail(exc.value)))


def _promote_left_behind_from_outside(api, sources_root, repo, name):
    """同 `_promote_left_behind`，失敗從服務行程外面造（#535）：兩份放同一個子目錄，
    第 2 筆 commit 時設成不可寫——第 2 份寫不進去、還原第 1 份時也寫不回去。
    依賴後端執行 git hooks。"""
    faults.skip_as_root()
    _clear_drafts(api)
    shared = faults.own_dir(sources_root, name)
    first = _onboard(api, sources_root, f"{shared}/{name}_a.yaml")
    second = _onboard(api, sources_root, f"{shared}/{name}_b.yaml", b"speed: 1\n")
    _post(api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 2}})
    before = _head(repo)
    with (
        faults.read_only_at_second_commit(repo, pathlib.Path(sources_root) / shared),
        pytest.raises(urllib.error.HTTPError) as exc,
    ):
        _post(api, "/api/promote", {})
    return first, second, before, (exc.value.code, _message_of(_detail(exc.value)))


def test_a_left_behind_message_has_one_next_step_no_doubled_full_stop_and_no_temporary_file(
    api, sources_root, repo, monkeypatch
):
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_CHOWN_PENDING)
    *_, (code, message) = _promote_left_behind(api, sources_root, repo, monkeypatch, "f37_format")

    assert (code, message.count("下一步："), "。。" in message, ".config_manager-" in message) == (
        _SERVER_ERROR, 1, False, False,
    )


def test_a_left_behind_message_names_the_target_the_failed_step_and_the_original_failure(
    api, sources_root, repo, monkeypatch
):
    # 只說「可能留下部分變更」——沒有讀回核對，不斷言目標就是這次要寫入的內容；
    # 原本的失敗自帶的建議照留，但標明是給維護者參考。
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_CHOWN_PENDING)
    first, second, _, (_, message) = _promote_left_behind(
        api, sources_root, repo, monkeypatch, "f37_names"
    )

    assert (
        f"未還原：{first['target']}" in message,
        "把擁有者改回" in message,
        "Operation not permitted" in message,
        f"原本的失敗：沒有權限把 {second['target']}" in message,
        "原本的失敗附的建議（給維護者參考）：這份 config 若真的需要別的擁有者" in message,
        "可能留下部分變更，內容、擁有者與權限需要重新核對" in message,
        "現在是這次要進版的內容" in message,
    ) == (True, True, True, True, True, True, False)


def test_a_left_behind_message_asks_to_save_the_current_state_before_the_original_failure(
    api, sources_root, repo
):
    # 先保存現況（維護者備份目標檔與擁有者、權限到指定位置，保存錯誤與差異），
    # 再把原本的失敗交維護者判斷；不引導新人為了通過而直接改擁有者。
    *_, (_, message) = _promote_left_behind_from_outside(api, sources_root, repo, "f37_order")
    save = message.find("先保存現況")
    hand_over = message.find("原本的失敗交給維護者判斷")

    assert (
        0 <= save < hand_over,
        "備份到指定的位置" in message,
        "只記下畫面上的值不能代替完整備份" in message,
        "不要為了讓進版通過而直接改擁有者或權限" in message,
    ) == (True, True, True, True)


def test_when_the_repo_is_fully_restored_the_message_offers_overwrite_or_adopt_then_a_recheck(
    api, sources_root, repo
):
    # 設定庫已完整退回（附帶檔案全還原、reset 成功、HEAD 等於進版前、工作樹與索引乾淨）這一支，
    # 才提供以來源覆蓋／納入來源、才把來源稱為進版前的內容；最後是重新核對再決定，
    # 不寫「可以再按進版」；還沒有的「未還原」標示（#345）不在這段訊息裡。
    _, _, before, (_, message) = _promote_left_behind_from_outside(
        api, sources_root, repo, "f37_restored"
    )

    assert (
        f"設定庫：已退回進版前（HEAD 回到 {before[:7]}" in message,
        "確定要恢復來源（進版前）的內容：按「以來源覆蓋目標」" in message,
        "要保留目標現在的內容：按「將目標現況納入來源」" in message,
        "不保證回到進版前的擁有者與權限" in message,
        "重新核對目前的來源、目標及全部草稿，再決定是否進版" in message,
        "可以再按" in message,
        "「未還原」" in message,
    ) == (True, True, True, True, True, False, False)


@contextlib.contextmanager
def _restoring_shared_repo(repo):
    """reset 被注入失敗時，共用的設定庫（整個測試階段只有一份）會留下一筆沒完成的紀錄。這裡在
    結束時（斷言之後；斷言失敗也一樣）用真的 git 退回開始前的 HEAD，再核對 HEAD、筆數與工作區都和
    開始前相同——各自比對 HEAD 不足以證明不影響後面的案例，要把現場清回來並驗過。

    清回用的是 `reset --hard`，它會連別人留下、還沒提交的變更一起清掉：開始前工作樹或索引有已追蹤
    檔案的變更就不動手（11/10 外部映像那一輪，清回把映像設定庫裡沒提交的清單修改清掉了）。

    共用設定庫不在預期的狀態（開始前就不乾淨，或清回後對不上）時，**停掉整個測試階段**
    （`pytest.exit`）：只讓這一則失敗的話，後面的規格會在被動過的設定庫上繼續跑。F36 的規格不用
    這個，改用每則自己的設定庫（`fresh_repo`）。"""
    before = _repo_state(repo)
    uncommitted = [line for line in before[2].splitlines() if not line.startswith("??")]
    if uncommitted:
        pytest.exit(
            f"共用設定庫開始前就有未提交的變更，清回會一起清掉，停掉測試階段：{uncommitted}",
            returncode=1,
        )
    try:
        yield
    finally:
        subprocess.run(["git", "-C", repo, "reset", "-q", "--hard", before[0]], check=True)
        after = _repo_state(repo)
        if after != before:
            pytest.exit(f"共用設定庫沒有清回開始前，停掉測試階段：{before} → {after}",
                        returncode=1)


def test_a_left_behind_adopt_names_adopting_and_says_the_drafts_did_not_change(
    api, sources_root, repo
):
    # 將目標現況納入來源走同一套寫出與回滾：第一行寫這個操作，不寫「進版」；草稿說明是這個操作的；
    # 設定庫沒能退回 → 不提供覆蓋／納入，先由維護者確認設定庫。
    # 目標寫不進去、reset 失敗都從服務行程外面造（#535）；依賴後端執行 git hooks。
    faults.skip_as_root()
    name = f"{faults.own_dir(sources_root, 'f37_adopt')}/f37_adopt.yaml"
    entry = _drifted(api, sources_root, name)
    with _restoring_shared_repo(repo):
        with (
            faults.write_and_reset_refused(repo, entry["target"]),
            pytest.raises(urllib.error.HTTPError) as exc,
        ):
            _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})
        message = _message_of(_detail(exc.value))

        assert (
            message.startswith("將目標現況納入來源沒有完成"),
            "設定庫：沒能完整退回" in message,
            "先由維護者確認設定庫內容與歷史" in message,
            "目前先不要進版、覆蓋或納入" in message,
            "草稿沒有因為這次失敗而改變" in message,
            "按「以來源覆蓋目標」" in message,
        ) == (True, True, True, True, True, False)


def test_a_left_behind_revert_names_reverting_and_says_there_were_no_drafts(
    api, sources_root, repo
):
    # 目標寫不進去、reset 失敗都從服務行程外面造（#535）；依賴後端執行 git hooks。
    faults.skip_as_root()
    _clear_drafts(api)
    name = f"{faults.own_dir(sources_root, 'f37_revert')}/f37_revert.yaml"
    entry = _onboard(api, sources_root, name, b"count: 1\n")
    _promote_value(api, entry["uid"], "count", 2)
    _promote_value(api, entry["uid"], "count", 3)
    first_cfg = _history(api, entry["uid"])[-1]["sha"]
    with _restoring_shared_repo(repo):
        with (
            faults.write_and_reset_refused(repo, entry["target"]),
            pytest.raises(urllib.error.HTTPError) as exc,
        ):
            _post(api, f"/api/configs/{entry['uid']}/revert", {"version": first_cfg})
        message = _message_of(_detail(exc.value))

        assert (
            message.startswith("退版沒有完成"),
            "設定庫：沒能完整退回" in message,
            "這一份在退版前本來就沒有草稿，這次失敗也沒有產生草稿" in message,
        ) == (True, True, True)


# ── T9：「未還原」標示（F36，#345）────────────────────────────────────────────────────
# 規格：cm-verify fix-plan-F36-20261110（第四版）；issue #345 的驗收條件。
# 每則用 `own_api`：自己起一個服務，掛在**自己的設定庫**（`fresh_repo`）與來源目錄
# （`fresh_sources`）上——標示在記憶體、掛在 app 上，設定庫那一筆又不會自動收起；注入的故障
# （含刻意讓 reset 失敗而留下的紀錄）只留在這一份，不碰共用的設定庫。產品的回滾該讓設定庫回到
# 基準的，包 `_unchanged_repo` 核對；刻意讓 reset 失敗的，預期殘留由 `_expected_residue` 另外核對，
# 和收尾（tmp 目錄丟掉）分開。唯一共用的是測試端的 cookie 罐與共用的 `api`：`own_api` 前後核對，
# 被動到就停掉整個測試階段。
# 在目前已核對的程式路徑與故障注入下，目標的「未還原」來自一次進版兩份以上的批次——將目標現況
# 納入來源、退版一次一份，寫出目標是最後一步，回滾失敗落在設定庫。這不是產品保證（單筆寫出途中的
# 部分變更等路徑沒有排除）。

_REWRITE_SUMMARY = "以來源重新寫出目標（照清單重設擁有者與權限）"
_TWO_EVENTS = 2


_PRIVATE_MODE = 0o600
_OTHER_MODE = 0o640


def _refuse_every_write(target, content, permissions, roots):
    del content, permissions, roots
    raise TargetNotWritable(f"注入：{target} 寫不進去。下一步：無")


def _jar():
    return next(
        handler.cookiejar for handler in _browser.handlers
        if isinstance(handler, urllib.request.HTTPCookieProcessor)
    )


def _shared_state(api, repo):
    """共用的那一份：這個瀏覽器的 cookie、共用服務上的身分與編輯權持有者、共用設定庫的 HEAD、筆數、
    工作樹與索引。"""
    cookies = sorted((c.name, c.value, c.domain, c.path) for c in _jar())
    return cookies, _get(api, "/api/session"), _get(api, "/api/session/lock"), _repo_state(repo)


@pytest.fixture
def own_api(api_fresh, api, repo):
    """`api_fresh`（這一則自己的服務與設定庫）加上隔離核對（`repo` 是**共用的**設定庫）。

    開始前先讓這個瀏覽器在共用服務上有票（`_set_session`，每則本來就自己設）：沒有票時，這一則
    自己的服務會發新票、換掉 cookie。結束時共用的那一份要與開始前完全相同——不同就**停掉整個測試
    階段**（`pytest.exit`），不讓後面的規格在被動過的共用狀態上繼續跑。"""
    _set_session(api)
    before = _shared_state(api, repo)
    yield api_fresh
    after = _shared_state(api, repo)
    if after != before:
        pytest.exit(f"F36 規格動到了共用的狀態，停掉整個測試階段：{before} → {after}", returncode=1)


@contextlib.contextmanager
def _unchanged_repo(fresh_repo):
    """注入失敗、但 reset 照常：產品的回滾該讓（這一則自己的）設定庫回到失敗前的基準——HEAD、筆數、
    工作樹與索引都相同。沒回到就停下這一則：那是產品的回滾有問題，或注入方式不對，後面的斷言驗的
    就不是預定的情境。"""
    before = _repo_state(fresh_repo)
    yield
    after = _repo_state(fresh_repo)
    if after != before:
        raise AssertionError(f"注入失敗後設定庫沒有回到基準：{before} → {after}")


def _tracked_changes(fresh_repo):
    return subprocess.run(
        ["git", "-C", fresh_repo, "status", "--porcelain", "--untracked-files=no"],
        capture_output=True, text=True, check=True,
    ).stdout


@contextlib.contextmanager
def _expected_residue(fresh_repo, commits):
    """刻意讓 reset 失敗：預期殘留是這一段裡的操作各留下一筆紀錄（`commits` 筆），工作樹與索引沒有
    未提交的變更——殘留和收尾分開記：這裡核對殘留是不是預期的那樣，收尾是 tmp 目錄跟著丟掉、不清回。
    殘留不符就停下這一則（情境不是預定的那個）。"""
    head_before = _head(fresh_repo)
    yield
    added = subprocess.run(
        ["git", "-C", fresh_repo, "rev-list", "--count", f"{head_before}..HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    if (added, _tracked_changes(fresh_repo)) != (str(commits), ""):
        raise AssertionError(
            f"reset 失敗的預期殘留不符：多了 {added} 筆紀錄（預期 {commits}）、"
            f"未提交的變更 {_tracked_changes(fresh_repo)!r}"
        )


def _refused_with(call):
    """呼叫 `call`，回 (狀態碼, 回應 body)；沒被擋就停下。"""
    with pytest.raises(urllib.error.HTTPError) as exc:
        call()
    return exc.value.code, json.loads(exc.value.read().decode("utf-8"))


def _row(api, uid):
    return next(row for row in _get(api, "/api/configs") if row["uid"] == uid)


def _marks(api):
    return _get(api, "/api/left-behind")


def _two_drafts(api, fresh_sources, name):
    _clear_drafts(api)
    first = _onboard(api, fresh_sources, f"{name}_a.yaml")
    second = _onboard(api, fresh_sources, f"{name}_b.yaml", b"speed: 1\n")
    _post(api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 2}})
    return first, second


def _marked(api, fresh_sources, fresh_repo, name):
    """兩份草稿進版：第 2 筆 commit 時從服務行程外面把來源目錄（兩份的目標都在這裡）設成不可寫——
    第 2 份寫不進去、回滾還原第 1 份時也寫不回去 → 第 1 份帶「未還原」（#535）。只在這一段有效。
    依賴後端執行 git hooks。回 (第 1 份, 第 2 份, 回滾錯誤的 detail)。"""
    faults.skip_as_root()
    first, second = _two_drafts(api, fresh_sources, name)
    failing = faults.read_only_at_second_commit(fresh_repo, fresh_sources)
    with _unchanged_repo(fresh_repo), failing, pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/promote", {})
    return first, second, _detail(exc.value)


def _marked_by_patch(api, fresh_sources, fresh_repo, monkeypatch, name):
    """同 `_marked`，失敗照 U24 第 2 輪的實際情況在測試行程裡注入：第 2 份寫出時設擁有者被拒、
    回滾還原第 1 份時也被拒。外部造不出（要目標屬於別的帳號），
    用它的規格等 #534（#535 的逐則表）。"""
    first, second = _two_drafts(api, fresh_sources, name)
    with _unchanged_repo(fresh_repo), monkeypatch.context() as patch:
        _realistic_chown_refusals(patch)
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(api, "/api/promote", {})
    return first, second, _detail(exc.value)


def _repo_check_fails(patch):
    """reset 之後核對工作樹與索引時 `git status` 跑不起來：設定庫只核對到 HEAD
    （回滾結果無法確認）。回呼叫紀錄（注入真的觸發了才有）。"""
    calls = []

    def _status_fails(fresh_repo):
        calls.append(fresh_repo)
        raise subprocess.CalledProcessError(128, ["git", "-C", fresh_repo, "status"], stderr="注入")

    patch.setattr(promote_io, "tracked_clean", _status_fails)
    return calls


def _refusing_writes(patch, module):
    """`module.write` 每次都被拒；回呼叫紀錄（注入真的觸發了才有）。"""
    calls = []

    def _refused(target, content, permissions, roots):
        calls.append(target)
        _refuse_every_write(target, content, permissions, roots)

    patch.setattr(module, "write", _refused)
    return calls


def _promote_one_with_reset_failing(api, fresh_sources, fresh_repo, name):
    """一份草稿進版、目標寫出失敗、回滾時 reset 也失敗 → 設定庫沒能完整退回。預期殘留：這一則自己的
    設定庫多一筆沒完成的紀錄（`_expected_residue` 核對）。兩個失敗都從服務行程外面造（#535），
    依賴後端執行 git hooks。回那一份。"""
    faults.skip_as_root()
    _clear_drafts(api)
    entry = _onboard(api, fresh_sources, f"{name}.yaml", b"count: 1\n")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})
    failing = faults.write_and_reset_refused(fresh_repo, entry["target"])
    with _expected_residue(fresh_repo, 1), failing, pytest.raises(urllib.error.HTTPError):
        _post(api, "/api/promote", {})
    return entry


def _back_in_sync(entry, mode=None):
    """在介面外把目標改回來源的內容（還原步驟失敗的那一份，目標留著這次要寫入的值）。"""
    target = pathlib.Path(entry["target"])
    target.write_bytes(b"max_vel: 0.8\n")
    if mode is not None:
        target.chmod(mode)


def test_a_target_whose_restore_failed_is_marked_and_its_state_still_comes_from_the_content(
    awaiting_534, own_api, fresh_sources, fresh_repo, monkeypatch
):
    first, second, _ = _marked_by_patch(
        own_api, fresh_sources, fresh_repo, monkeypatch, "f36_mark"
    )
    row, untouched = _row(own_api, first["uid"]), _row(own_api, second["uid"])
    event = row["left_behind"]["events"][0]

    assert (
        row["state"],
        row["left_behind"]["path"] == first["target"],
        len(row["left_behind"]["events"]),
        event["operation"],
        "把擁有者改回" in event["step"],
        "Operation not permitted" in event["reason"],
        f"沒有權限把 {second['target']}" in event["original"],
        untouched["left_behind"],
    ) == ("drift", True, 1, "進版", True, True, True, None)


def test_a_rollback_error_answers_an_object_with_the_outcome_and_each_item(
    awaiting_534, own_api, fresh_sources, fresh_repo, monkeypatch
):
    first, _, detail = _marked_by_patch(
        own_api, fresh_sources, fresh_repo, monkeypatch, "f36_object"
    )

    assert (
        detail["kind"],
        detail["outcome"],
        detail["operation"],
        [(item["uid"], item["path"]) for item in detail["left_behind"]],
        "把擁有者改回" in detail["left_behind"][0]["step"],
        detail["repo"],
        detail["message"].startswith("進版沒有完成，而且回滾沒有完全還原。"),
        "沒有權限把" in detail["original"],
    ) == (
        "rollback", "not_restored", "進版", [(first["uid"], first["target"])], True, None, True,
        True,
    )


def test_targets_all_restored_with_an_unverifiable_repo_mark_no_target_but_an_unconfirmed_repo(
    awaiting_534, own_api, fresh_sources, fresh_repo, monkeypatch
):
    # 還原步驟都沒有失敗：不把還原成功的目標標成「未還原」；只有設定庫那一筆，而且是無法確認。
    _clear_drafts(own_api)
    first = _onboard(own_api, fresh_sources, "f36_unconfirmed_a.yaml")
    second = _onboard(own_api, fresh_sources, "f36_unconfirmed_b.yaml", b"speed: 1\n")
    _post(own_api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(own_api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 2}})
    with _unchanged_repo(fresh_repo), monkeypatch.context() as patch:
        _inject_second_write_failure(patch)
        _repo_check_fails(patch)
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(own_api, "/api/promote", {})
    detail, marks = _detail(exc.value), _marks(own_api)

    assert (
        detail["outcome"],
        detail["left_behind"],
        detail["repo"]["state"],
        _row(own_api, first["uid"])["left_behind"],
        _row(own_api, second["uid"])["left_behind"],
        marks["targets"],
        marks["repo"]["state"],
    ) == ("unconfirmed", [], "unconfirmed", None, None, [], "unconfirmed")


def test_a_failed_reset_marks_the_repo_as_not_restored(
    own_api, fresh_sources, fresh_repo
):
    entry = _promote_one_with_reset_failing(
        own_api, fresh_sources, fresh_repo, "f36_reset"
    )
    marks = _marks(own_api)

    assert (
        marks["repo"]["state"],
        [event["state"] for event in marks["repo"]["events"]],
        entry["uid"] in marks["repo"]["events"][0]["uids"],
        "reset" in marks["repo"]["events"][0]["detail"],
        marks["targets"],
    ) == ("not_restored", ["not_restored"], True, True, [])


def test_a_target_failure_with_an_unverifiable_repo_keeps_both_results_apart(
    awaiting_534, own_api, fresh_sources, fresh_repo, monkeypatch
):
    # 兩種同時有：整體 outcome 是 not_restored，但目標那一項與設定庫那一項（無法確認）各自保留。
    _clear_drafts(own_api)
    first = _onboard(own_api, fresh_sources, "f36_both_a.yaml")
    second = _onboard(own_api, fresh_sources, "f36_both_b.yaml", b"speed: 1\n")
    _post(own_api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.2}})
    _post(own_api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 2}})
    with _unchanged_repo(fresh_repo), monkeypatch.context() as patch:
        _realistic_chown_refusals(patch)
        _repo_check_fails(patch)
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(own_api, "/api/promote", {})
    detail, marks = _detail(exc.value), _marks(own_api)

    assert (
        detail["outcome"],
        [item["uid"] for item in detail["left_behind"]],
        detail["repo"]["state"],
        [target["uid"] for target in marks["targets"]],
        marks["repo"]["state"],
    ) == ("not_restored", [first["uid"]], "unconfirmed", [first["uid"]], "unconfirmed")


def test_a_later_unconfirmed_rollback_does_not_overwrite_an_earlier_known_repo_failure(
    awaiting_534, own_api, fresh_sources, fresh_repo, monkeypatch
):
    _promote_one_with_reset_failing(
        own_api, fresh_sources, fresh_repo, "f36_known_first"
    )
    known = _marks(own_api)["repo"]["events"][0]
    _clear_drafts(own_api)
    later = _onboard(own_api, fresh_sources, "f36_known_first_later.yaml", b"count: 1\n")
    _post(own_api, "/api/drafts", {"uid": later["uid"], "edits": {"count": 2}})
    with _unchanged_repo(fresh_repo), monkeypatch.context() as patch:
        checked = _repo_check_fails(patch)
        refused = _refusing_writes(patch, promote_io)
        with pytest.raises(urllib.error.HTTPError):
            _post(own_api, "/api/promote", {})
    repo_mark = _marks(own_api)["repo"]

    assert (
        repo_mark["state"],
        [event["state"] for event in repo_mark["events"]],
        repo_mark["events"][0] == known,
        (len(refused), bool(checked)),  # 第二次失敗真的發生：寫出被拒一次、核對被注入失敗
    ) == ("not_restored", ["not_restored", "unconfirmed"], True, (1, True))


def test_a_later_known_repo_failure_makes_the_whole_repo_mark_not_restored(
    awaiting_534, own_api, fresh_sources, fresh_repo, monkeypatch
):
    _clear_drafts(own_api)
    early = _onboard(own_api, fresh_sources, "f36_unconfirmed_first.yaml", b"count: 1\n")
    _post(own_api, "/api/drafts", {"uid": early["uid"], "edits": {"count": 2}})
    with _unchanged_repo(fresh_repo), monkeypatch.context() as patch:
        checked = _repo_check_fails(patch)
        refused = _refusing_writes(patch, promote_io)
        with pytest.raises(urllib.error.HTTPError):
            _post(own_api, "/api/promote", {})
    first_event = _marks(own_api)["repo"]["events"][0]
    # 第二段的 reset 失敗由 _promote_one_with_reset_failing 的預期殘留核對佐證（多 1 筆只有 reset
    # 真的失敗才會留下）。
    _promote_one_with_reset_failing(
        own_api, fresh_sources, fresh_repo, "f36_known_later"
    )
    repo_mark = _marks(own_api)["repo"]

    assert (
        repo_mark["state"],
        [event["state"] for event in repo_mark["events"]],
        repo_mark["events"][0] == first_event,
        (len(refused), bool(checked)),  # 第一段的注入真的觸發
    ) == ("not_restored", ["unconfirmed", "not_restored"], True, (1, True))


def test_the_first_and_the_latest_event_each_keep_their_own_time_and_reason(
    awaiting_534, own_api, fresh_sources, fresh_repo, monkeypatch
):
    # 同一份兩次都沒還原：第一次（還原時設擁有者被拒）與最近一次（還原時寫回被拒、空間不足）
    # 各自成對，不把最近一次的原因接在第一次的時刻後面。
    first, _, _ = _marked_by_patch(
        own_api, fresh_sources, fresh_repo, monkeypatch, "f36_events"
    )
    third = _onboard(own_api, fresh_sources, "f36_events_c.yaml", b"speed: 1\n")
    _clear_drafts(own_api)
    _post(own_api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.5}})
    _post(own_api, "/api/drafts", {"uid": third["uid"], "edits": {"speed": 3}})

    no_space = []
    real_replace = promote_io.replace_atomically

    def _no_space(target, content, **kwargs):
        # 只在「還原第 1 份的目標」那一步失敗：io/promote 寫來源複本也用同一個函式，全擋的話第一步就
        # 失敗、走不到還原（11/10 補紀錄時發現）。
        if target != first["target"]:
            return real_replace(target, content, **kwargs)
        no_space.append(target)
        raise OSError(28, "No space left on device", target)

    with _unchanged_repo(fresh_repo), monkeypatch.context() as patch:
        writes = _inject_second_write_failure(patch)
        patch.setattr(promote_io, "replace_atomically", _no_space)
        with pytest.raises(urllib.error.HTTPError):
            _post(own_api, "/api/promote", {})
    events = _row(own_api, first["uid"])["left_behind"]["events"]

    assert (
        len(events),
        "Operation not permitted" in events[0]["reason"],
        "沒有權限把" in events[0]["original"],
        "No space left on device" in events[-1]["reason"],
        "注入" in events[-1]["original"],
        events[0]["at"] <= events[-1]["at"],
        # 第二次失敗真的發生：第 2 份寫出被拒、還原第 1 份時寫回被拒
        (len(writes), no_space),
    ) == (_TWO_EVENTS, True, True, True, True, True, (_TWO_EVENTS, [first["target"]]))


def test_a_mark_stays_through_rereading_the_content_coming_back_and_other_writes(
    own_api, fresh_sources, fresh_repo
):
    # 不收：重讀清單、內容在介面外改回一致、別份的進版成功、只動設定庫的操作（屬性）。
    first, _, _ = _marked(own_api, fresh_sources, fresh_repo, "f36_stays")
    before = _row(own_api, first["uid"])["left_behind"]
    _get(own_api, "/api/configs")
    _back_in_sync(first)
    other = _onboard(own_api, fresh_sources, "f36_stays_other.yaml", b"count: 1\n")
    _clear_drafts(own_api)
    _promote_value(own_api, other["uid"], "count", 2)
    _attributes(own_api, first["uid"], description="F36：只動設定庫")
    row = _row(own_api, first["uid"])

    assert (row["state"], row["left_behind"] == before) == ("in_sync", True)


def test_a_batch_that_writes_the_marked_target_and_then_rolls_back_keeps_the_mark(
    own_api, fresh_sources, fresh_repo
):
    # 批次中途寫出這一份、後面另一份失敗又整批回滾：還原回去的正是未還原時的樣子，不收。
    first, _, _ = _marked(own_api, fresh_sources, fresh_repo, "f36_batch")
    before = _row(own_api, first["uid"])["left_behind"]
    third_dir = faults.own_dir(fresh_sources, "f36_batch_c")
    third = _onboard(own_api, fresh_sources, f"{third_dir}/f36_batch_c.yaml", b"speed: 1\n")
    _clear_drafts(own_api)
    _post(own_api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.5}})
    _post(own_api, "/api/drafts", {"uid": third["uid"], "edits": {"speed": 3}})
    first_ctime = pathlib.Path(first["target"]).stat().st_ctime_ns
    with _unchanged_repo(fresh_repo), faults.read_only(faults.real_dir(third["target"])):
        _, body = _refused_with(lambda: _post(own_api, "/api/promote", {}))

    assert (
        # 這一份寫出了（只有寫出過的才會被還原，還原換上新檔，ctime 一定變），第 2 份寫出時失敗
        # （產品對那個目錄寫不進去的說法）——#535：換掉比對注入的呼叫紀錄
        pathlib.Path(first["target"]).stat().st_ctime_ns > first_ctime,
        f"目標目錄無法寫入：{faults.real_dir(third['target'])}" in body["detail"],
        _row(own_api, first["uid"])["left_behind"] == before,
        "left_behind_cleared" in body,
    ) == (True, True, True, False)


def test_overwriting_the_marked_target_clears_the_mark(
    own_api, fresh_sources, fresh_repo
):
    first, _, _ = _marked(own_api, fresh_sources, fresh_repo, "f36_overwrite")
    _clear_drafts(own_api)

    result = _post(own_api, f"/api/configs/{first['uid']}/resolve", {"action": "overwrite"})

    assert (result["left_behind_cleared"], _row(own_api, first["uid"])["left_behind"]) == (
        [first["uid"]], None,
    )


def test_a_batch_promote_reports_only_the_marks_it_actually_cleared(
    own_api, fresh_sources, fresh_repo
):
    # 批次的格式：這次確實收起的 uid 依進版順序列出；沒有標示的那一份不列。
    first, second, _ = _marked(own_api, fresh_sources, fresh_repo, "f36_cleared_batch")
    _clear_drafts(own_api)
    _post(own_api, "/api/drafts", {"uid": first["uid"], "edits": {"max_vel": 1.5}})
    _post(own_api, "/api/drafts", {"uid": second["uid"], "edits": {"speed": 3}})

    promoted = _post(own_api, "/api/promote", {})

    assert (promoted["left_behind_cleared"], _row(own_api, first["uid"])["left_behind"]) == (
        [first["uid"]], None,
    )


def test_a_write_that_clears_no_mark_reports_an_empty_list(own_api, fresh_sources, fresh_repo):
    # 單筆的格式：沒有標示可收時是空的，不是省略也不是列出這一份。
    drifted = _drifted(own_api, fresh_sources, "f36_cleared_none.yaml")

    result = _post(own_api, f"/api/configs/{drifted['uid']}/resolve", {"action": "overwrite"})

    assert result["left_behind_cleared"] == []


def test_unmanaging_the_marked_config_stops_tracking_it(
    own_api, fresh_sources, fresh_repo
):
    first, _, _ = _marked(own_api, fresh_sources, fresh_repo, "f36_unmanage")
    _clear_drafts(own_api)

    removed = _send(own_api, "DELETE", f"/api/configs/{first['uid']}")

    assert (
        removed["left_behind_untracked"],
        "left_behind_cleared" in removed,
        [target["uid"] for target in _marks(own_api)["targets"]],
        pathlib.Path(first["target"]).exists(),
    ) == ([first["uid"]], False, [], True)


def test_no_successful_write_or_unmanage_clears_the_repo_mark(
    own_api, fresh_sources, fresh_repo
):
    _promote_one_with_reset_failing(
        own_api, fresh_sources, fresh_repo, "f36_repo_stays"
    )
    before = _marks(own_api)["repo"]
    drifted = _drifted(own_api, fresh_sources, "f36_repo_stays_drift.yaml")
    _post(own_api, f"/api/configs/{drifted['uid']}/resolve", {"action": "overwrite"})
    gone = _onboard(own_api, fresh_sources, "f36_repo_stays_gone.yaml", b"count: 1\n")
    _send(own_api, "DELETE", f"/api/configs/{gone['uid']}")

    assert _marks(own_api)["repo"] == before


def test_a_left_behind_adopt_or_revert_adds_a_repo_event_with_its_own_operation(
    own_api, fresh_sources, fresh_repo
):
    # 納入來源、退版一次一份：回滾失敗只會在設定庫，事件的操作名稱是各自的那一個。
    adopted = _drifted(own_api, fresh_sources, "f36_op_adopt.yaml")
    reverted = _onboard(own_api, fresh_sources, "f36_op_revert.yaml", b"count: 1\n")
    _promote_value(own_api, reverted["uid"], "count", 2)
    _promote_value(own_api, reverted["uid"], "count", 3)
    first_cfg = _history(own_api, reverted["uid"])[-1]["sha"]
    faults.skip_as_root()
    with _expected_residue(fresh_repo, 2):
        for entry, path, body in (
            (adopted, f"/api/configs/{adopted['uid']}/resolve", {"action": "adopt"}),
            (reverted, f"/api/configs/{reverted['uid']}/revert", {"version": first_cfg}),
        ):
            # 每次請求各自造：上一次留下的 index.lock 要先拿掉，這一次的 stage 才跑得動（#535）
            with (
                faults.write_and_reset_refused(fresh_repo, entry["target"]),
                pytest.raises(urllib.error.HTTPError),
            ):
                _post(own_api, path, body)
    # 讀標示放在殘留核對之後、區塊外：區塊內只有預期會失敗而被接住的請求，殘留核對（多出 2 筆
    # 紀錄、工作樹與索引沒有未提交的變更）一定先執行；讀標示失敗不會讓它被跳過（11/10 紅燈那一輪
    # 就是這樣跳過的）。
    marks = _marks(own_api)

    assert (
        [event["operation"] for event in marks["repo"]["events"]],
        [event["uids"] for event in marks["repo"]["events"]],
        marks["targets"],
    ) == (["將目標現況納入來源", "退版"], [[adopted["uid"]], [reverted["uid"]]], [])


def test_other_server_errors_keep_a_plain_string_detail(
    own_api, fresh_sources, fresh_repo
):
    # 回歸（預期一開始就綠）：寫出前就失敗、回滾完整——不是回滾錯誤，detail 照舊是字串。
    _clear_drafts(own_api)
    entry = _onboard(own_api, fresh_sources, "f36_plain.yaml", b"count: 1\n")
    _post(own_api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})
    faults.skip_as_root()
    with (
        _unchanged_repo(fresh_repo),
        faults.read_only(faults.real_dir(entry["target"])),
        pytest.raises(urllib.error.HTTPError) as exc,
    ):
        _post(own_api, "/api/promote", {})

    assert (exc.value.code, isinstance(_detail(exc.value), str)) == (_SERVER_ERROR, True)


# ── 以來源重新寫出（`resolve` 的 `rewrite`）──


def _marked_in_sync(api, fresh_sources, fresh_repo, name):
    """帶「未還原」、內容在介面外改回與來源一致、mode 也和清單的不同。回 (那一份, 清單的 mode)。"""
    first, _, _ = _marked(api, fresh_sources, fresh_repo, name)
    _clear_drafts(api)
    wanted = int(_get(api, f"/api/configs/{first['uid']}")["permissions"]["mode"], 8)
    _back_in_sync(first, _OTHER_MODE if wanted == _PRIVATE_MODE else _PRIVATE_MODE)
    return first, wanted


def _rewrite(api, uid, token=_ACQUIRE):
    return _post(api, f"/api/configs/{uid}/resolve", {"action": "rewrite"}, token=token)


def _refusal_code(call):
    with pytest.raises(urllib.error.HTTPError) as exc:
        call()
    return exc.value.code


def test_rewriting_a_marked_in_sync_target_applies_the_list_mode_and_clears_the_mark(
    own_api, fresh_sources, fresh_repo
):
    first, wanted = _marked_in_sync(own_api, fresh_sources, fresh_repo, "f36_rewrite")

    result = _rewrite(own_api, first["uid"])

    assert (
        stat.S_IMODE(pathlib.Path(first["target"]).stat().st_mode) == wanted,
        pathlib.Path(first["target"]).read_bytes(),
        result["left_behind_cleared"],
        _row(own_api, first["uid"])["left_behind"],
    ) == (True, b"max_vel: 0.8\n", [first["uid"]], None)


def test_a_rewrite_leaves_its_own_record_even_though_the_content_did_not_change(
    own_api, fresh_sources, fresh_repo
):
    first, _ = _marked_in_sync(own_api, fresh_sources, fresh_repo, "f36_rewrite_record")
    before = len(_history(own_api, first["uid"]))

    _rewrite(own_api, first["uid"])
    changes = _history(own_api, first["uid"])

    assert (len(changes) - before, changes[0]["kind"], changes[0]["summary"],
            changes[0]["author"]) == (1, "cfg", _REWRITE_SUMMARY, "陳小明 <ming@example.com>")


def test_an_unmarked_in_sync_target_is_still_refused_by_overwrite_and_rewrite(
    own_api, fresh_sources, fresh_repo
):
    _clear_drafts(own_api)
    entry = _onboard(own_api, fresh_sources, "f36_unmarked.yaml", b"count: 1\n")
    before = len(_history(own_api, entry["uid"]))
    path = f"/api/configs/{entry['uid']}/resolve"

    codes = (
        _refusal_code(lambda: _post(own_api, path, {"action": "overwrite"})),
        _refusal_code(lambda: _rewrite(own_api, entry["uid"])),
    )

    assert (codes, len(_history(own_api, entry["uid"])) == before) == (
        (_CONFLICT, _CONFLICT), True,
    )


def _move_target_in_the_list(fresh_repo, old, new):
    """在介面外把（這一則自己的）清單檔裡這一份的目標路徑改掉並提交。找不到那一行就停下（沒搬成
    的話，後面的斷言驗的不是「路徑不同」）。"""
    listing = pathlib.Path(fresh_repo) / "config-list.toml"
    text = listing.read_text(encoding="utf-8")
    line = f'target = "{old}"'
    if text.count(line) != 1:
        raise AssertionError(f"清單檔裡找不到唯一的一行 {line}，沒辦法搬目標")
    listing.write_text(text.replace(line, f'target = "{new}"'), encoding="utf-8")
    subprocess.run(
        ["git", "-C", fresh_repo, "-c", "user.name=seed", "-c", "user.email=s@e.x",
         "commit", "-qam", "chore: 搬目標（F36 測試）"],
        check=True,
    )


def test_a_rewrite_is_refused_when_the_mark_names_another_target_path(
    own_api, fresh_sources, fresh_repo
):
    first, _ = _marked_in_sync(own_api, fresh_sources, fresh_repo, "f36_rewrite_path")
    before = _row(own_api, first["uid"])["left_behind"]
    moved = pathlib.Path(fresh_sources) / "f36_rewrite_path_moved.yaml"
    moved.write_bytes(b"max_vel: 0.8\n")
    _move_target_in_the_list(fresh_repo, first["target"], moved)
    code = _refusal_code(lambda: _rewrite(own_api, first["uid"]))
    after = _row(own_api, first["uid"])["left_behind"]

    assert (code, after == before, moved.read_bytes()) == (_CONFLICT, True, b"max_vel: 0.8\n")


def test_a_rewrite_is_refused_while_there_is_a_repo_mark(
    own_api, fresh_sources, fresh_repo
):
    first, _ = _marked_in_sync(own_api, fresh_sources, fresh_repo, "f36_rewrite_repo")
    _promote_one_with_reset_failing(
        own_api, fresh_sources, fresh_repo, "f36_rewrite_repo_c"
    )
    before = _row(own_api, first["uid"])["left_behind"]

    code = _refusal_code(lambda: _rewrite(own_api, first["uid"]))

    assert (code, _row(own_api, first["uid"])["left_behind"] == before) == (_CONFLICT, True)


def test_a_rewrite_is_refused_when_the_marked_target_no_longer_matches_the_source(
    own_api, fresh_sources, fresh_repo
):
    first, _, _ = _marked(own_api, fresh_sources, fresh_repo, "f36_rewrite_drift")
    _clear_drafts(own_api)
    before = pathlib.Path(first["target"]).read_bytes()

    code = _refusal_code(lambda: _rewrite(own_api, first["uid"]))

    assert (code, pathlib.Path(first["target"]).read_bytes() == before) == (_CONFLICT, True)


def test_a_rewrite_that_cannot_write_keeps_the_mark(
    own_api, fresh_sources, fresh_repo
):
    first, _ = _marked_in_sync(own_api, fresh_sources, fresh_repo, "f36_rewrite_write")
    before = _row(own_api, first["uid"])["left_behind"]
    with _unchanged_repo(fresh_repo), faults.read_only(faults.real_dir(first["target"])):
        code, body = _refused_with(lambda: _rewrite(own_api, first["uid"]))

    assert (
        code, _row(own_api, first["uid"])["left_behind"] == before, "left_behind_cleared" in body,
        # 寫出真的失敗、不是在條件那一關就被擋：產品對那個目錄寫不進去的說法（#535：換掉呼叫紀錄）
        f"目標目錄無法寫入：{faults.real_dir(first['target'])}" in body["detail"],
    ) == (_SERVER_ERROR, True, False, True)


def test_a_rewrite_whose_record_fails_keeps_the_mark_and_leaves_no_record(
    own_api, fresh_sources, fresh_repo
):
    first, _ = _marked_in_sync(own_api, fresh_sources, fresh_repo, "f36_rewrite_rec")
    before = (_row(own_api, first["uid"])["left_behind"], len(_history(own_api, first["uid"])))

    with _unchanged_repo(fresh_repo), faults.commit_refused(fresh_repo) as refused:
        code, body = _refused_with(lambda: _rewrite(own_api, first["uid"]))
    after = (_row(own_api, first["uid"])["left_behind"], len(_history(own_api, first["uid"])))
    # 寫出之後、記錄時真的失敗：git 試著提交這一份的紀錄一次、被 commit-msg 拒絕
    # （#535：換掉呼叫紀錄）
    recorded = [subject.startswith(f"cfg({first['uid']}):") for subject in refused]

    assert (code, after == before, "left_behind_cleared" in body, recorded) == (
        _SERVER_ERROR, True, False, [True],
    )


def test_a_rewrite_whose_record_and_putting_the_bytes_back_both_fail_keeps_the_mark(
    own_api, fresh_sources, fresh_repo
):
    first, _ = _marked_in_sync(own_api, fresh_sources, fresh_repo, "f36_rewrite_back")
    before = _row(own_api, first["uid"])["left_behind"]

    # commit-msg 先把目標所在的目錄設成不可寫、再拒絕這筆紀錄：記錄失敗，
    # 接著放回位元組也失敗（#535）
    failing = faults.commit_refused(fresh_repo, fresh_sources)
    with _unchanged_repo(fresh_repo), failing as refused:
        code, body = _refused_with(lambda: _rewrite(own_api, first["uid"]))
    put_back = f"目標目錄無法寫入：{os.path.dirname(first['target'])}"

    assert (
        code, _row(own_api, first["uid"])["left_behind"] == before, "left_behind_cleared" in body,
        # 記錄失敗、接著放回位元組也失敗：git 試著提交一次這一份的紀錄被拒，回應的是放回那一步的失敗
        # （#535：換掉兩個注入的呼叫紀錄）
        [subject.startswith(f"cfg({first['uid']}):") for subject in refused],
        put_back in body["detail"],
    ) == (_SERVER_ERROR, True, False, [True], True)


def test_a_rewrite_with_an_identity_but_no_editing_token_is_refused_as_editing_missing(
    own_api, fresh_sources, fresh_repo
):
    # 編輯權的保護照舊，`rewrite` 不另開後門：已有身分、沒帶編輯識別碼 → 410 editing_missing，
    # 同既有契約（有身分、沒帶識別碼那一則）。原本誤寫成 403（11/10 維護者同意改，不改產品去迎合）。
    # 只驗這一道門檻；它不證明沒有寫入——標示保留由寫出、記錄失敗那幾則驗。
    first, _ = _marked_in_sync(own_api, fresh_sources, fresh_repo, "f36_rewrite_token")

    refused = _refusal(lambda: _rewrite(own_api, first["uid"], token=None))

    assert refused == (_GONE, "editing_missing")


# ── T9：單筆內容（GET /api/configs/{uid}，#20）────────────────────────────────


def test_config_detail_returns_the_types_and_values_of_the_source_copy(api, sources_root):
    # 欄位表據 types（路徑→型別）＋values（值樹）渲染；兩者都來自來源複本、不由前端猜。
    entry = _onboard(
        api, sources_root, "detail.yaml", b"max_vel: 0.8\nenabled: true\nnested:\n  n: 1\n"
    )

    detail = _get(api, f"/api/configs/{entry['uid']}")

    assert detail["types"] == {
        "max_vel": "float", "enabled": "bool", "nested": "dict", "nested.n": "int",
    }
    assert detail["values"] == {"max_vel": 0.8, "enabled": True, "nested": {"n": 1}}
    assert (detail["target"], detail["format"]) == (entry["target"], "yaml")
    assert detail["permissions"]["mode"]  # 條目自己的權限（納管時的快照）


def test_config_detail_for_an_unknown_uid_is_not_found(api):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(api, "/api/configs/zzzzzzz9")

    assert exc.value.code == _NOT_FOUND


def test_config_detail_of_a_raw_config_has_no_fields_rather_than_zero_fields(api, sources_root):
    # raw 不解析：types 空、values 為 null——介面顯示「未結構化」，不假裝有 0 個欄位（§7.5.4）。
    _set_session(api)
    source = _write_source(sources_root, "detail_raw.conf", b"whatever: [not parsed\n")
    entry = _post(api, "/api/configs", {"source_path": source, "format": "raw"})

    detail = _get(api, f"/api/configs/{entry['uid']}")

    assert (detail["types"], detail["values"]) == ({}, None)


def test_config_detail_carries_the_saved_draft_beside_the_source_values(api, sources_root):
    # #21：有草稿時 draft_values 是草稿的值樹、values 仍是來源值——介面據此並列「目前值／來源值」。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "detail_draft.yaml", b"count: 3\n")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 4}})

    detail = _get(api, f"/api/configs/{entry['uid']}")

    assert (detail["values"], detail["draft_values"]) == ({"count": 3}, {"count": 4})


def test_a_double_edited_through_json_still_promotes_with_a_decimal_point(api, sources_root):
    # JSON 分不出 5 與 5.0：介面送 5.0 到後端已是 int。型別由原值決定——原值是 double，寫出仍是
    # 5.0（ADR-00000013 的招牌保證，端到端釘住，#21）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "double_json.yaml", b"max_vel: 0.8\n")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"max_vel": 5}})

    _post(api, "/api/promote", {})

    assert pathlib.Path(entry["target"]).read_bytes() == b"max_vel: 5.0\n"


# ── T9：變更歷史（GET /api/configs/{uid}/history，#23）─────────────────────


def _history(api, uid, prefix=None):
    query = f"?prefix={prefix}" if prefix else ""
    return _get(api, f"/api/configs/{uid}/history{query}")


def test_history_defaults_to_content_changes_only_newest_first(api, sources_root):
    # 預設只看內容變更（cfg＋adopt）：納管的 import 不出現；兩次進版各一筆、最新在前、帶作者與時間。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "hist.yaml", b"count: 1\n")
    for value in (2, 3):
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": value}})
        _post(api, "/api/promote", {})

    changes = _history(api, entry["uid"])

    assert [change["kind"] for change in changes] == ["cfg", "cfg"]
    assert changes[0]["author"] == "陳小明 <ming@example.com>"
    assert changes[0]["at"] >= changes[1]["at"]  # ISO 8601 可直接比大小
    assert changes[0]["summary"].startswith("修改參數")


def test_a_multiline_string_where_the_type_is_unknown_reads_back_the_same_after_promotion(
    api, sources_root
):
    # #383 的後端與寫出：型別未知的位置（型別混雜清單的元素）收到含換行的字串，進版後讀回
    # 一個換行都不少。被改那個值在檔案裡怎麼寫由函式庫決定（T6），這裡只比讀回的值。
    _clear_drafts(api)
    entry = _onboard(
        api, sources_root, "unknown_multiline.yaml",
        b"notes:\n  - 1\n  - |\n    line one\n    line two\ncount: 3\n",
    )
    edits = {"notes[1]": "line one\nline three\n"}
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": edits})
    _post(api, "/api/promote", {})

    read_back = _get(api, f"/api/configs/{entry['uid']}")["values"]["notes"]

    assert read_back == [1, "line one\nline three\n"]


def test_history_prefix_picks_the_kinds_to_show(api, sources_root):
    # ?prefix=import,cfg 把納管那筆也列出來（「全部」就是六種都給）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "hist_prefix.yaml", b"count: 1\n")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})
    _post(api, "/api/promote", {})

    kinds = [change["kind"] for change in _history(api, entry["uid"], "import,cfg")]

    assert kinds == ["cfg", "import"]
    assert [c["kind"] for c in _history(api, entry["uid"], "import")] == ["import"]


def test_history_with_an_unknown_prefix_is_unprocessable_not_unfiltered(api, sources_root):
    entry = _onboard(api, sources_root, "hist_bad.yaml", b"count: 1\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _history(api, entry["uid"], "cfg,bogus")

    assert exc.value.code == _UNPROCESSABLE
    assert "bogus" in _detail(exc.value)


def test_history_for_an_unknown_uid_is_not_found(api):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _history(api, "zzzzzzz9")

    assert exc.value.code == _NOT_FOUND


# ── T9：歷史列表每筆帶改到的參數（#560）──────────────────────────────────────────
# 列表上就看得出每一筆改了哪個參數（§7.6 圖 13、§7.6.2）：比法和點進去後右邊的差異相同。


def _changed_params(api, uid, prefix=None):
    return [change["changed_params"] for change in _history(api, uid, prefix)]


def _adopted(api, sources_root, name, before: bytes, after: bytes) -> dict:
    """納管 `before`、目標改成 `after`、將目標現況納入來源；回納管的條目。"""
    _clear_drafts(api)
    entry = _onboard(api, sources_root, name, before)
    pathlib.Path(entry["target"]).write_bytes(after)
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})
    return entry


def test_history_lists_the_parameter_each_change_touched(api, sources_root):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "touched.yaml", b"a: 1\nb: 1\n")
    for path in ("a", "b"):
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {path: 2}})
        _post(api, "/api/promote", {})

    assert _changed_params(api, entry["uid"]) == [["b"], ["a"]]


def test_history_lists_an_added_parameter(api, sources_root):
    entry = _adopted(api, sources_root, "added.yaml", b"a: 1\n", b"a: 1\nc: 1\n")

    assert _changed_params(api, entry["uid"]) == [["c"]]


def test_history_lists_a_removed_parameter(api, sources_root):
    entry = _adopted(api, sources_root, "removed.yaml", b"a: 1\nc: 1\n", b"a: 1\n")

    assert _changed_params(api, entry["uid"]) == [["c"]]


def test_history_lists_a_parameter_whose_type_alone_changed(api, sources_root):
    # 1 → 1.0：值相等、型別從 int 變成 float，和右邊的差異一樣算改了。
    entry = _adopted(api, sources_root, "retyped.yaml", b"a: 1\nb: 2\n", b"a: 1.0\nb: 2\n")

    assert _changed_params(api, entry["uid"]) == [["a"]]


def test_the_onboarding_record_has_no_changed_parameters_to_list(api, sources_root):
    # 納入管理是起點，沒有前一版可比：null（不知道），不是空清單（沒改）。
    # 先確認鍵在，免得取不到也算過。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "onboarded.yaml", b"a: 1\n")

    assert ("changed_params", None) in _history(api, entry["uid"], "import")[0].items()


def test_overwriting_the_target_lists_no_changed_parameters(api, sources_root):
    # 以來源覆蓋目標記一筆空的「修改參數」：設定庫的內容沒變，所以是空清單。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "overwritten.yaml", b"a: 1\n")
    pathlib.Path(entry["target"]).write_bytes(b"a: 2\n")
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "overwrite"})

    assert _changed_params(api, entry["uid"]) == [[]]


def test_an_unreadable_previous_version_leaves_the_changed_parameters_unknown(
    api, sources_root, repo
):
    # 前一版讀不到（有人繞過工具把來源改壞）：那一筆是 null，列表照樣回，不因為一筆壞了整個失敗。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "broken_before.yaml", b"count: 1\n")
    source = _get(api, f"/api/configs/{entry['uid']}")["source"]
    (pathlib.Path(repo) / source).write_text("count: [1\n", encoding="utf-8")
    subprocess.run(["git", "-C", repo, "add", "--", source], check=True)
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=dev", "-c", "user.email=d@e.x", "commit", "-q",
         "-m", "手動改壞來源（不是本工具的紀錄）"],
        check=True,
    )
    pathlib.Path(entry["target"]).write_bytes(b"count: 7\n")
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})

    assert ("changed_params", None) in _history(api, entry["uid"])[0].items()


def test_a_top_level_scalar_change_lists_the_whole_content(api, sources_root):
    # 頂層是單一值：整份算一個參數，路徑是空字串（右邊差異的那一列「頂層（整份內容）」）。
    entry = _adopted(api, sources_root, "scalar.yaml", b"42\n", b"43\n")

    assert _changed_params(api, entry["uid"]) == [[""]]


# ── T9：退版（POST /api/configs/{uid}/revert，#24）────────────────────────────


def _promote_value(api, uid, path, value):
    _post(api, "/api/drafts", {"uid": uid, "edits": {path: value}})
    _post(api, "/api/promote", {})


def test_revert_writes_the_old_content_back_as_a_new_record_without_rewriting_history(
    api, sources_root
):
    # ADR-00000005：退版是反向變更——目標內容回到那一版、歷史多一筆 revert（rollback to <sha>），
    # 先前的紀錄全部都在（未截斷）；預設的「只看內容變更」也列出這筆 revert（F11，10/31 定案 E1）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "revert.yaml", b"count: 1\n")
    _promote_value(api, entry["uid"], "count", 2)
    _promote_value(api, entry["uid"], "count", 3)
    first_cfg = _history(api, entry["uid"])[-1]["sha"]

    result = _post(api, f"/api/configs/{entry['uid']}/revert", {"version": first_cfg})

    assert pathlib.Path(entry["target"]).read_bytes() == b"count: 2\n"
    assert result["record"]["summary"] == f"rollback to {first_cfg[:7]}"
    everything = _history(api, entry["uid"], "import,cfg,revert,adopt,meta,unmanage")
    assert [c["kind"] for c in everything] == ["revert", "cfg", "cfg", "import"]
    assert [c["kind"] for c in _history(api, entry["uid"])] == ["revert", "cfg", "cfg"]


_EVERY_KIND = "import,cfg,revert,adopt,meta,unmanage"


def _changed_three_times_then_reverted(api, sources_root, name, back_to):
    """納管 `count: 1` 後連續改成 2、3、4，再退回 `back_to` 那一版：`"onboarded"` 是納管那一筆，
    `"first change"` 是第一次修改那一筆（cfg 裡最舊的）。回條目。"""
    _clear_drafts(api)
    entry = _onboard(api, sources_root, name, b"count: 1\n")
    for value in (2, 3, 4):
        _promote_value(api, entry["uid"], "count", value)
    kind = {"onboarded": "import", "first change": "cfg"}[back_to]
    version = _history(api, entry["uid"], kind)[-1]["sha"]
    _post(api, f"/api/configs/{entry['uid']}/revert", {"version": version})
    return entry


@pytest.mark.parametrize(
    ("back_to", "content"), [("onboarded", b"count: 1\n"), ("first change", b"count: 2\n")]
)
def test_after_three_changes_a_revert_restores_that_version_and_keeps_every_earlier_record(
    api, sources_root, back_to, content
):
    # v0.4.0 檢查點 1「連續修改同一 config 三次後可退回第一版；退版後歷史仍可見全部四筆紀錄，
    # 歷史未被截斷；目標內容確實回到第一版」（#353）。「第一版」原文沒有定義：納管那一版與第一次
    # 修改那一版（U26「選第一次修改的版本」）各驗一次，不互相代替。四筆＝納管＋三次修改，退版後
    # 一筆都不少，另多一筆退版。上面那一則只改兩次。
    name = f"revert_three_{back_to.replace(' ', '_')}.yaml"
    entry = _changed_three_times_then_reverted(api, sources_root, name, back_to)

    kinds = [c["kind"] for c in _history(api, entry["uid"], _EVERY_KIND)]
    written = pathlib.Path(entry["target"]).read_bytes()

    assert (kinds, written) == (["revert", "cfg", "cfg", "cfg", "import"], content)


def test_filtering_the_history_by_the_cfg_kind_leaves_the_revert_out(api, sources_root):
    # v0.4.0 檢查點 1「以 cfg 類型過濾時退版紀錄不出現」（#353）：歷史的 cfg 類型篩選
    # （`?prefix=cfg`，T7 那一列）只列 cfg。頁面的「只看內容變更」是另一個篩選，依 10/31 定案 E1
    # 會列出退版，不在這一條裡。
    entry = _changed_three_times_then_reverted(api, sources_root, "revert_filter.yaml", "onboarded")

    kinds = [c["kind"] for c in _history(api, entry["uid"], "cfg")]

    assert kinds == ["cfg", "cfg", "cfg"]


def test_revert_to_a_version_outside_this_configs_history_is_refused(api, sources_root):
    # 拿別份 config 的 sha 會把別人的內容寫進來——擋成 422、什麼都不動。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "revert_a.yaml", b"count: 1\n")
    other = _onboard(api, sources_root, "revert_b.yaml", b"speed: 1\n")
    foreign = _history(api, other["uid"], "import")[0]["sha"]

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/revert", {"version": foreign})

    assert exc.value.code == _UNPROCESSABLE
    assert pathlib.Path(entry["target"]).read_bytes() == b"count: 1\n"


def test_revert_while_a_draft_is_pending_is_a_conflict(api, sources_root):
    # 草稿以退版前的來源為底；退了就對不上——先進版或捨棄（預設落向安全）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "revert_draft.yaml", b"count: 1\n")
    version = _history(api, entry["uid"], "import")[0]["sha"]
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 9}})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/revert", {"version": version})

    assert exc.value.code == _CONFLICT
    _clear_drafts(api)


def test_revert_of_an_unknown_uid_is_not_found(api):
    _set_session(api)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/configs/zzzzzzz9/revert", {"version": "0123456"})

    assert exc.value.code == _NOT_FOUND


# ── T9：單一版本內容（GET /api/configs/{uid}/history/{sha}，#26）────────────


def test_version_detail_returns_the_values_of_that_version(api, sources_root):
    # 歷史檢視據此算參數層級差異：那一版的 values／types，形狀同單筆內容端點。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "version.yaml", b"count: 1\n")
    _promote_value(api, entry["uid"], "count", 2)
    import_sha = _history(api, entry["uid"], "import")[0]["sha"]

    version = _get(api, f"/api/configs/{entry['uid']}/history/{import_sha[:7]}")

    assert (version["sha"], version["values"], version["types"]) == (
        import_sha, {"count": 1}, {"count": "int"},
    )
    assert _get(api, f"/api/configs/{entry['uid']}")["values"] == {"count": 2}  # 目前版本另讀


def test_version_detail_of_another_configs_sha_is_refused(api, sources_root):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "version_a.yaml", b"count: 1\n")
    other = _onboard(api, sources_root, "version_b.yaml", b"speed: 1\n")
    foreign = _history(api, other["uid"], "import")[0]["sha"]

    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(api, f"/api/configs/{entry['uid']}/history/{foreign}")

    assert exc.value.code == _UNPROCESSABLE


# ── T9：一筆紀錄改了什麼（人工驗收 U25 的回歸，F10）──────────────────────────
# 點一筆要看的是「那一次改了什麼」：版本內容另帶這一筆寫入之前（previous）、目前來源（current）、
# 緊鄰的前一筆紀錄（preceding）。


def _version(api, uid, sha):
    return _get(api, f"/api/configs/{uid}/history/{sha}")


def test_the_newest_change_carries_the_values_it_started_from(api, sources_root):
    # 1 → 2 → 3：最新那一筆（→3）寫入之前是 2——不是「和目前比」那樣什麼都沒有。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f10_newest.yaml", b"count: 1\n")
    _promote_value(api, entry["uid"], "count", 2)
    _promote_value(api, entry["uid"], "count", 3)
    newest = _history(api, entry["uid"])[0]["sha"]

    version = _version(api, entry["uid"], newest)

    assert (version["previous"]["values"], version["values"]) == ({"count": 2}, {"count": 3})


def test_onboarding_has_no_earlier_version_and_no_preceding_record(api, sources_root):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f10_first.yaml", b"count: 1\n")
    imported = _history(api, entry["uid"], "import")[0]["sha"]

    version = _version(api, entry["uid"], imported)

    assert (version["previous"], version["previous_error"], version["preceding"]) == (
        None, None, None,
    )


def test_the_value_before_a_change_is_what_came_just_before_even_a_revert(api, sources_root):
    # 1 → 2 → 3 → 退回到 2 → 5：→5 那一筆寫入之前是退版後的 2，不是跳過退版、拿 3 來比；
    # 緊鄰的前一筆紀錄就是那筆退版。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f10_after_revert.yaml", b"count: 1\n")
    _promote_value(api, entry["uid"], "count", 2)
    second = _history(api, entry["uid"])[0]["sha"]
    _promote_value(api, entry["uid"], "count", 3)
    _post(api, f"/api/configs/{entry['uid']}/revert", {"version": second})
    _promote_value(api, entry["uid"], "count", 5)
    newest = _history(api, entry["uid"])[0]["sha"]

    version = _version(api, entry["uid"], newest)

    assert (version["previous"]["values"], version["preceding"]["kind"]) == ({"count": 2}, "revert")


def test_an_overwrite_record_has_the_same_values_before_and_after(api, sources_root):
    # 以來源覆蓋目標只留一筆空的修改參數紀錄：設定庫的內容沒變，前後相同。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f10_overwrite.yaml", b"count: 1\n")
    pathlib.Path(entry["target"]).write_bytes(b"count: 9\n")
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "overwrite"})
    overwrite = _history(api, entry["uid"])[0]["sha"]

    version = _version(api, entry["uid"], overwrite)

    assert version["previous"]["values"] == version["values"] == {"count": 1}


def test_a_manual_type_does_not_change_the_types_versions_are_compared_with(api, sources_root):
    # 人工指定只影響欄位表：720 指定成 double 之後，目前來源比較用的型別仍從內容推斷（int），
    # 和那一版同一套規則——否則會出現 720 → 720.0 這種假差異。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f10_manual.yaml", b"height: 720\n")
    _specify(api, entry["uid"], "height", "float")
    imported = _history(api, entry["uid"], "import")[0]["sha"]

    version = _version(api, entry["uid"], imported)

    assert (version["current"]["types"], version["types"]) == ({"height": "int"}, {"height": "int"})


def test_an_integer_turned_decimal_in_the_content_is_a_type_change(api, sources_root):
    # 內容裡的型別真的變了（目標被改成 720.0、再納入來源）：前後的型別不同，照樣算改了。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f10_decimal.yaml", b"height: 720\n")
    pathlib.Path(entry["target"]).write_bytes(b"height: 720.0\n")
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})
    adopted = _history(api, entry["uid"])[0]["sha"]

    version = _version(api, entry["uid"], adopted)

    assert (version["previous"]["types"], version["types"]) == (
        {"height": "int"}, {"height": "float"},
    )


def test_a_number_turned_string_in_the_content_is_a_type_change(api, sources_root):
    # 5 → "5"：顯示出來的字一樣，前後的型別不同（int 對 string），照樣算改了。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f10_string.yaml", b"count: 5\n")
    pathlib.Path(entry["target"]).write_bytes(b'count: "5"\n')
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})
    adopted = _history(api, entry["uid"])[0]["sha"]

    version = _version(api, entry["uid"], adopted)

    assert (version["previous"]["types"], version["types"]) == (
        {"count": "int"}, {"count": "string"},
    )


def test_only_the_literal_changed_is_the_same_value_and_type(api, sources_root):
    # TOML 的 1_000 與 1000 都是整數 1000：只有字面寫法不同，值與型別都相同
    # （字面寫法是 F9 那一類，不算參數差異）。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "f10_literal.toml", b"n = 1_000\n", "toml")
    pathlib.Path(entry["target"]).write_bytes(b"n = 1000\n")
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})
    adopted = _history(api, entry["uid"])[0]["sha"]

    version = _version(api, entry["uid"], adopted)

    assert (version["previous"]["values"], version["previous"]["types"]) == (
        version["values"], version["types"],
    )


def test_each_list_element_carries_its_own_type(api, sources_root):
    # 清單元素在 types 裡整條共用一個合併後的型別（w[]）；leaf_types 每一格各自算：
    # [1, 2.5] 的第 0 格是 int，改成 [1.0, 2.5] 後是 float——逐格比才看得出這一格真的改了。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f10_leaves.yaml", b"w: [1, 2.5]\n")
    pathlib.Path(entry["target"]).write_bytes(b"w: [1.0, 2.5]\n")
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})
    adopted = _history(api, entry["uid"])[0]["sha"]

    version = _version(api, entry["uid"], adopted)

    assert (version["previous"]["leaf_types"], version["leaf_types"]) == (
        {"w": "list", "w[0]": "int", "w[1]": "float"},
        {"w": "list", "w[0]": "float", "w[1]": "float"},
    )

def test_an_unreadable_previous_version_is_reported_not_called_the_first(api, sources_root, repo):
    # 前一版讀不到或解析不了（有人繞過工具把來源改壞）：這一版照常回，previous 為 null 並說原因與
    # 下一步——不能說成「這是第一筆」。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f10_broken.yaml", b"count: 1\n")
    source = _get(api, f"/api/configs/{entry['uid']}")["source"]
    (pathlib.Path(repo) / source).write_text("count: [1\n", encoding="utf-8")
    subprocess.run(["git", "-C", repo, "add", "--", source], check=True)
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=dev", "-c", "user.email=d@e.x", "commit", "-q",
         "-m", "手動改壞來源（不是本工具的紀錄）"],
        check=True,
    )
    pathlib.Path(entry["target"]).write_bytes(b"count: 7\n")
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})
    adopted = _history(api, entry["uid"])[0]["sha"]

    version = _version(api, entry["uid"], adopted)

    assert version["previous"] is None
    assert "下一步" in version["previous_error"] and version["values"] == {"count": 7}


# ── T9：解除納管（DELETE /api/configs/{uid}，#28）──────────────────────────────


def test_unmanaging_removes_the_config_from_the_list_and_keeps_the_target_file(api, sources_root):
    # §5.5：解除納管回到未納管、不刪 target；回被解除的條目，清單不再列它。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "unmanage.yaml", b"count: 1\n")

    removed = _send(api, "DELETE", f"/api/configs/{entry['uid']}")

    assert removed["uid"] == entry["uid"]
    assert entry["uid"] not in [row["uid"] for row in _get(api, "/api/configs")]
    assert pathlib.Path(entry["target"]).read_bytes() == b"count: 1\n"


def test_unmanaging_records_an_unmanage_change_by_the_session_identity(api, sources_root, repo):
    # 解除納管本身留紀錄、作者＝身分。條目已不在清單、歷史端點以 404 擋，故就地讀 git log。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "unmanage_rec.yaml", b"count: 1\n")

    _send(api, "DELETE", f"/api/configs/{entry['uid']}")

    latest = subprocess.run(
        ["git", "-C", repo, "log", "-1", "--format=%s|%an <%ae>"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    subject = f"unmanage({entry['uid']}): 解除管理（{entry['name']}@{entry['hostname']}）"
    assert latest == f"{subject}|陳小明 <ming@example.com>"


def test_unmanaging_with_a_pending_draft_is_a_conflict(api, sources_root):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "unmanage_draft.yaml", b"count: 1\n")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _send(api, "DELETE", f"/api/configs/{entry['uid']}")

    assert exc.value.code == _CONFLICT
    _clear_drafts(api)


def test_unmanaging_an_unknown_uid_is_not_found(api):
    _set_session(api)
    with pytest.raises(urllib.error.HTTPError) as exc:
        _send(api, "DELETE", "/api/configs/zzzzzzz9")

    assert exc.value.code == _NOT_FOUND


# ── T9：偏離處置與寫出修復（POST /api/configs/{uid}/resolve、/apply，#29）──────


def _drifted(api, sources_root, name, content=b"count: 1\n", edited=b"count: 7\n"):
    """納管後在介面外改 target → 偏離。回條目。"""
    _clear_drafts(api)
    entry = _onboard(api, sources_root, name, content)
    pathlib.Path(entry["target"]).write_bytes(edited)
    return entry


def _state_of(api, uid):
    return next(row["state"] for row in _get(api, "/api/configs") if row["uid"] == uid)


def test_overwrite_puts_the_source_back_on_the_target_and_records_the_decision(api, sources_root):
    # 以來源覆蓋目標：目標內容回到來源、狀態回到一致；repo 沒變但記一筆（誰決定丟掉現場修改）。
    entry = _drifted(api, sources_root, "drift_overwrite.yaml")
    assert _state_of(api, entry["uid"]) == "drift"

    result = _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "overwrite"})

    assert pathlib.Path(entry["target"]).read_bytes() == b"count: 1\n"
    assert _state_of(api, entry["uid"]) == "in_sync"
    assert result["record"]["kind"] == "cfg" and "覆蓋" in result["record"]["summary"]
    assert [c["kind"] for c in _history(api, entry["uid"])] == ["cfg"]


def test_adopt_makes_the_target_content_the_source_with_an_adopt_record(api, sources_root):
    # 將目標現況納入來源：走完整驗證 → adopt 紀錄 → 寫出；來源複本現在等於現場內容、狀態一致。
    entry = _drifted(api, sources_root, "drift_adopt.yaml")

    result = _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})

    assert _get(api, f"/api/configs/{entry['uid']}")["values"] == {"count": 7}
    assert _state_of(api, entry["uid"]) == "in_sync"
    assert result["record"]["kind"] == "adopt"
    assert [c["kind"] for c in _history(api, entry["uid"])] == ["adopt"]


def test_adopt_of_an_invalid_target_is_refused_with_the_line_and_nothing_changes(api, sources_root):
    # 含非法值則被拒並說明原因（A3）：壞內容不進來源、沒有 adopt 紀錄、狀態仍是偏離。
    entry = _drifted(api, sources_root, "drift_bad.yaml", edited=b"enabled: yes\ncount: 7\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})

    detail = _detail(exc.value)
    assert exc.value.code == _UNPROCESSABLE
    assert detail["problems"][0]["line"] == 1 and "先納入、待修正" in detail["message"]
    assert _get(api, f"/api/configs/{entry['uid']}")["values"] == {"count": 1}
    assert _history(api, entry["uid"], "adopt") == []
    assert _state_of(api, entry["uid"]) == "drift"


@pytest.mark.parametrize(
    ("name", "edited", "expected"),
    [
        ("drift_tab.yaml", b"count: 7\nnested:\n\tb: 1\n", ("line", 3)),
        ("drift_trailing.yaml", b"count: 7\nspeed: 1.5   \n", ("line", 2)),
        # 重複 key 要列出所有出現的行號，在 `lines`；其餘問題只有一個行號，在 `line`。
        ("drift_duplicate.yaml", b"count: 7\nspeed: 1.5\ncount: 8\n", ("lines", [1, 3])),
    ],
)
def test_a_target_with_a_text_level_violation_is_refused_at_adoption_naming_the_lines(
    api, sources_root, name, edited, expected
):
    # v0.3.0 檢查點 4「在文字層面注入 Tab 縮排、尾隨空白、重複 key 皆被攔截並指出行號（重複 key
    # 須列出所有出現行號）」（#353）：納入目標現況是文字進到來源的入口；這三種在核心層驗過，
    # 這裡在寫入點實際注入，而且都不在第一行。yes 那一種由上一則驗。
    entry = _drifted(api, sources_root, name, edited=edited)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})

    field, where = expected
    assert (exc.value.code, _detail(exc.value)["problems"][0][field]) == (_UNPROCESSABLE, where)


def test_adopt_draft_loads_the_target_into_a_draft_and_warns_instead_of_refusing(api, sources_root):
    # 先納入、待修正：壞內容不進來源、也不靜默丟棄——載入草稿並回警告，來源與目標都不動。
    entry = _drifted(
        api, sources_root, "drift_adopt_draft.yaml", edited=b"enabled: yes\ncount: 7\n"
    )

    result = _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt_draft"})

    assert result["warnings"][0]["line"] == 1 and result["warnings"][0]["suggestion"]
    assert [d["uid"] for d in result["drafts"]] == [entry["uid"]]
    detail = _get(api, f"/api/configs/{entry['uid']}")
    assert (detail["values"], detail["draft_values"]) == (
        {"count": 1}, {"enabled": "yes", "count": 7},
    )
    assert _state_of(api, entry["uid"]) == "drift"
    _clear_drafts(api)


# ── T9：解析不了的目標現況不能先納入（#459）─────────────────────────────────────
# 先納入照載的是解析得過的內容：解析不了就讀不出參數，欄位表沒有東西可以修，載入了也打不開。
# 語法壞掉那一則和 `test_inspect_a_broken_file_names_the_parser_reason_without_a_format_suggestion`
# 同一個形狀，解析器那一句有既有規格釘過；重複 key 是驗收第 2 條那三行（`duplicate_key` 預設）。

_UNPARSABLE_TARGETS = [
    pytest.param("syntax", b"count: [1, 2\nb: 3\n", id="syntax"),
    pytest.param("duplicate", b"count: 7\nspeed: 1.5\ncount: 8\n", id="duplicate"),
]
_PARSER_SAYS = {"syntax": "expected ',' or ']'", "duplicate": "duplicate key"}


def _resolved(api, uid, action):
    """送一次偏離處置，回 (狀態碼, 訊息, 問題清單)；成功時訊息是空字串、清單是空的。不用
    pytest.raises：修之前照樣成功，紅在斷言，不是紅成 DID NOT RAISE。"""
    try:
        _post(api, f"/api/configs/{uid}/resolve", {"action": action})
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8")
        try:
            detail = json.loads(body)["detail"]
        except (ValueError, KeyError, TypeError):
            return error.code, body, []
        if isinstance(detail, dict):
            return error.code, str(detail.get("message", "")), list(detail.get("problems", []))
        return error.code, str(detail), []
    return 200, "", []


@pytest.mark.parametrize(("stem", "edited"), _UNPARSABLE_TARGETS)
def test_adopting_an_unparsable_target_as_a_draft_is_refused_and_nothing_changes(
    api, sources_root, stem, edited
):
    # 422：訊息帶解析器那一句、行號與介面裡做得到的下一步；草稿份數、來源與目標都不變。
    entry = _drifted(api, sources_root, f"adopt_draft_{stem}.yaml", edited=edited)
    before = _get(api, "/api/drafts")["count"]

    code, said, problems = _resolved(api, entry["uid"], "adopt_draft")

    added = _get(api, "/api/drafts")["count"] - before
    # 修之前會留下一份打不開的草稿：先清掉，單筆內容才讀得出來源（清草稿不動來源）。
    _clear_drafts(api)
    line = problems[0].get("line") if problems else None
    assert (
        code,
        _PARSER_SAYS[stem] in said,
        isinstance(line, int),
        "以來源覆蓋目標" in said,
        added,
        _get(api, f"/api/configs/{entry['uid']}")["values"],
        pathlib.Path(entry["target"]).read_bytes(),
    ) == (_UNPROCESSABLE, True, True, True, 0, {"count": 1}, edited)


@pytest.mark.parametrize(("stem", "edited"), _UNPARSABLE_TARGETS)
def test_adopting_an_unparsable_target_does_not_point_to_the_draft_route(
    api, sources_root, stem, edited
):
    # 將目標現況納入來源：照舊 422、來源不變；解析不了，走到先納入也會被擋，所以不建議它，
    # 下一步是介面裡做得到的以來源覆蓋目標。解析得過的非法值照舊建議先納入（上面那幾則）。
    entry = _drifted(api, sources_root, f"adopt_unparsable_{stem}.yaml", edited=edited)

    code, said, _ = _resolved(api, entry["uid"], "adopt")

    assert (
        code,
        "先納入、待修正" in said,
        "以來源覆蓋目標" in said,
        _get(api, f"/api/configs/{entry['uid']}")["values"],
    ) == (_UNPROCESSABLE, False, True, {"count": 1})


def test_adopting_a_json_target_with_a_duplicate_key_as_a_draft_still_loads_it(api, sources_root):
    # 護欄（修之前就綠）：json.loads 對重複 key 取後者、解析得過，先納入照舊載入；擋的只有
    # 解析不了的（來源頂層是物件時；頂層不是物件的另見 #465 那一節）。
    _clear_drafts(api)
    entry = _onboard_as(
        api, sources_root, "adopt_draft_duplicate.json", b'{"count": 1}\n', "json"
    )
    pathlib.Path(entry["target"]).write_bytes(b'{"count": 7, "count": 8}\n')

    code, _, _ = _resolved(api, entry["uid"], "adopt_draft")

    loaded = _get(api, f"/api/configs/{entry['uid']}")["draft_values"]
    _clear_drafts(api)
    assert (code, loaded) == (200, {"count": 8})


def test_resolving_a_config_that_is_not_drifted_is_a_conflict(api, sources_root):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "no_drift.yaml", b"count: 1\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "overwrite"})

    assert exc.value.code == _CONFLICT


def test_apply_repairs_a_missing_target_from_the_source_without_a_record(api, sources_root):
    # 未部署（目標被刪）→ 一鍵寫出修復：目標回來、狀態一致；repo 沒變、不留紀錄。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "missing.yaml", b"count: 1\n")
    pathlib.Path(entry["target"]).unlink()
    assert _state_of(api, entry["uid"]) == "missing"
    every = "import,cfg,revert,adopt,meta,unmanage"
    before = [c["sha"] for c in _history(api, entry["uid"], every)]

    _post(api, f"/api/configs/{entry['uid']}/apply", {})

    assert pathlib.Path(entry["target"]).read_bytes() == b"count: 1\n"
    assert _state_of(api, entry["uid"]) == "in_sync"
    assert [c["sha"] for c in _history(api, entry["uid"], every)] == before


def test_apply_refuses_a_target_that_exists_and_differs_and_leaves_it_alone(api, sources_root):
    # 寫出修復不留紀錄，所以它不能覆蓋任何既有內容：目標在、而且跟來源不同（偏離）時直接打這支
    # 端點，原本會無紀錄地把現場內容蓋掉。現在 409，檔案一個位元組都沒動。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "apply_drift.yaml", b"count: 1\n")
    target = pathlib.Path(entry["target"])
    target.write_bytes(b"count: 9  # changed on site\n")
    before = target.stat()
    every = "import,cfg,revert,adopt,meta,unmanage"
    history = [c["sha"] for c in _history(api, entry["uid"], every)]

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/apply", {})

    assert exc.value.code == _CONFLICT
    detail = _detail(exc.value)
    assert str(target) in detail and "以來源覆蓋目標" in detail and "下一步：" in detail
    assert target.read_bytes() == b"count: 9  # changed on site\n"
    after = target.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert _state_of(api, entry["uid"]) == "drift"
    assert [c["sha"] for c in _history(api, entry["uid"], every)] == history


def test_apply_refuses_a_target_that_exists_even_when_it_matches_the_source(api, sources_root):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "apply_in_sync.yaml", b"count: 1\n")
    target = pathlib.Path(entry["target"])
    before = target.stat()

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/apply", {})

    assert exc.value.code == _CONFLICT
    after = target.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert _state_of(api, entry["uid"]) == "in_sync"


def test_overwriting_an_existing_target_goes_through_resolve_and_leaves_a_record(
    api, sources_root
):
    # 被寫出修復拒絕之後，正路還在：以來源覆蓋目標——要身分、留一筆有作者的紀錄。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "apply_then_overwrite.yaml", b"count: 1\n")
    target = pathlib.Path(entry["target"])
    target.write_bytes(b"count: 9\n")
    every = "import,cfg,revert,adopt,meta,unmanage"
    before = len(_history(api, entry["uid"], every))
    with pytest.raises(urllib.error.HTTPError):
        _post(api, f"/api/configs/{entry['uid']}/apply", {})

    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "overwrite"})

    assert target.read_bytes() == b"count: 1\n"
    records = _history(api, entry["uid"], every)
    assert len(records) == before + 1
    assert records[0]["author"] == "陳小明 <ming@example.com>"


def test_resolving_a_missing_target_points_to_apply_instead(api, sources_root):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "missing_resolve.yaml", b"count: 1\n")
    pathlib.Path(entry["target"]).unlink()

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})

    assert exc.value.code == _CONFLICT
    assert "apply" in _detail(exc.value)


# ── T9：單筆內容帶目標現況（target_values，#30）──────────────────────────────


def test_config_detail_carries_the_target_values_when_the_target_drifted(api, sources_root):
    # 差異檢視據此把來源與現況以參數為單位並排；target 不存在→null、壞掉→null＋原因。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "detail_target.yaml", b"count: 1\n")
    pathlib.Path(entry["target"]).write_bytes(b"count: 9\nextra: 1\n")

    detail = _get(api, f"/api/configs/{entry['uid']}")

    assert (detail["values"], detail["target_values"]) == ({"count": 1}, {"count": 9, "extra": 1})
    assert detail["target_error"] is None


def test_config_detail_reports_a_missing_or_broken_target_without_failing(api, sources_root):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "detail_target_bad.yaml", b"count: 1\n")
    pathlib.Path(entry["target"]).write_bytes(b"count: [1, 2\n")  # 語法壞掉

    broken = _get(api, f"/api/configs/{entry['uid']}")
    pathlib.Path(entry["target"]).unlink()
    missing = _get(api, f"/api/configs/{entry['uid']}")

    assert broken["target_values"] is None and "解析" in broken["target_error"]
    assert (missing["target_values"], missing["target_error"]) == (None, None)


# ── T9：單筆內容帶兩邊每個值各自的型別（#469）──────────────────────────────────
# 差異檢視、納入確認框、退版看現況據此比：來源與目標每個值各自的型別（leaf_types、
# target_leaf_types，清單元素不合併）與目標的合併型別（target_types，決定往下走的結構），都由後端
# 從各自的內容推斷、不套人工指定。頁面拿到 JSON 之後分不出 1.0 和 1，只能由後端給。用 .get() 讀：
# 修之前沒有這幾個欄位，紅在斷言、不是 KeyError；沒有目標時要的是 {}，寫成 not 會讓 null 假綠。


def test_config_detail_carries_each_value_s_own_type_on_both_sides(api, sources_root):
    _clear_drafts(api)
    source = b"count: 1\nspeed: 1\nw: [1, [3]]\n"
    entry = _onboard(api, sources_root, "detail_leaf_types.yaml", source)
    pathlib.Path(entry["target"]).write_bytes(b"count: 9\nspeed: 1.0\nw: [1, [2]]\n")

    detail = _get(api, f"/api/configs/{entry['uid']}")

    each = {"w": "list", "w[0]": "int", "w[1]": "list", "w[1][0]": "int"}
    assert (
        detail.get("target_types"),
        detail.get("target_leaf_types"),
        detail.get("leaf_types"),
    ) == (
        {"count": "int", "speed": "float", "w": "list", "w[]": "unknown", "w[][]": "int"},
        {"count": "int", "speed": "float", **each},
        {"count": "int", "speed": "int", **each},
    )


def test_config_detail_has_no_target_types_when_the_target_is_broken_or_missing(
    api, sources_root
):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "detail_types_bad.yaml", b"count: 1\n")
    pathlib.Path(entry["target"]).write_bytes(b"count: [1, 2\n")  # 語法壞掉

    broken = _get(api, f"/api/configs/{entry['uid']}")
    pathlib.Path(entry["target"]).unlink()
    missing = _get(api, f"/api/configs/{entry['uid']}")

    assert (
        broken.get("target_types"),
        broken.get("target_leaf_types"),
        missing.get("target_types"),
        missing.get("target_leaf_types"),
    ) == ({}, {}, {}, {})


def test_config_detail_has_no_target_types_when_the_target_cannot_be_read(api, sources_root):
    entry, target = _onboarded_with_fifo_target(api, sources_root, "detail_types_fifo.yaml")

    try:
        detail = _get(api, f"/api/configs/{entry['uid']}")
    finally:
        _release_fifo_reader(str(target))

    assert (detail.get("target_types"), detail.get("target_leaf_types")) == ({}, {})


def test_config_detail_of_a_raw_config_has_no_types_for_either_side(api, sources_root):
    # raw 不解析：兩邊都沒有型別可給（和 types 空、values 為 null 同一個理由，§7.5.4）。
    raw = b"whatever: [not parsed\n"
    entry = _onboard_as(api, sources_root, "detail_types_raw.conf", raw, "raw")

    detail = _get(api, f"/api/configs/{entry['uid']}")

    assert (
        detail.get("leaf_types"),
        detail.get("target_types"),
        detail.get("target_leaf_types"),
    ) == ({}, {}, {})


def test_the_types_compared_with_the_target_ignore_a_manual_type(api, sources_root):
    # 人工指定只蓋欄位表用的 types；比較用的三種型別都照內容推斷（比照 F10：W4 兩邊都不套）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "detail_types_manual.yaml", b"height: 720\n")
    _specify(api, entry["uid"], "height", "float")

    detail = _get(api, f"/api/configs/{entry['uid']}")

    inferred = {"height": "int"}
    assert (
        detail["types"]["height"],
        detail.get("leaf_types"),
        detail.get("target_types"),
        detail.get("target_leaf_types"),
    ) == ("float", inferred, inferred, inferred)


# ── T9：搜尋（GET /api/search，#32）─────────────────────────────────────────────


def _search(api, query, scope=None):
    params = {"q": query} | ({"scope": scope} if scope else {})
    return _get(api, f"/api/search?{urllib.parse.urlencode(params)}")


def test_search_all_is_the_union_of_the_four_scopes(api, sources_root):
    # 搜尋 giraffe 在「全部」下同時命中 config 名稱／目標路徑（giraffe.yaml：名字由目標路徑推導，
    # 兩者都含這個字）與另一份的參數名稱（giraffe_fps）。
    _clear_drafts(api)
    cam = _onboard(api, sources_root, "giraffe.yaml", b"exposure: 0.4242\n")
    nav = _onboard(api, sources_root, "nav.yaml", b"giraffe_fps: 30\nmax_vel: 0.8\n")

    hits = {hit["uid"]: hit for hit in _search(api, "giraffe")["hits"]}

    assert set(hits[cam["uid"]]["matched"]) == {"config 名稱", "目標路徑"}
    assert hits[nav["uid"]]["matched"] == ["參數名稱"]
    assert hits[nav["uid"]]["params"] == [{"path": "giraffe_fps", "value": 30}]


def test_search_scope_limits_hits_to_that_scope(api, sources_root):
    _clear_drafts(api)
    cam = _onboard(api, sources_root, "zebra.yaml", b"exposure: 0.5577\n")
    _onboard(api, sources_root, "nav2.yaml", b"zebra_fps: 30\n")

    by_name = _search(api, "zebra", "config 名稱")["hits"]
    by_value = _search(api, "0.5577", "參數值")["hits"]
    by_target = _search(api, str(sources_root), "目標路徑")["hits"]

    assert [hit["uid"] for hit in by_name] == [cam["uid"]]
    assert by_value[0]["uid"] == cam["uid"] and by_value[0]["params"][0]["path"] == "exposure"
    assert cam["uid"] in [hit["uid"] for hit in by_target]


def test_search_reflects_promoted_changes_and_unmanaged_configs(api, sources_root):
    # 最容易忘記的兩處：修改後舊值不再命中、新值命中；解除納管後索引移除。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "search_changes.yaml", b"speed: 111\n")
    assert [h["uid"] for h in _search(api, "111", "參數值")["hits"]] == [entry["uid"]]

    _promote_value(api, entry["uid"], "speed", 222)
    assert _search(api, "111", "參數值")["hits"] == []
    assert [h["uid"] for h in _search(api, "222", "參數值")["hits"]] == [entry["uid"]]

    _send(api, "DELETE", f"/api/configs/{entry['uid']}")
    assert _search(api, "222", "參數值")["hits"] == []


def test_search_with_an_unknown_scope_is_unprocessable_not_empty(api):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _search(api, "x", "主機")

    assert exc.value.code == _UNPROCESSABLE
    assert "config 名稱／目標路徑／參數名稱／參數值／全部" in _detail(exc.value)


# ── T9：身分屬於各自的瀏覽器（#288）────────────────────────────────────────────
# 身分綁在後端發給該瀏覽器的票（cookie）上；另一個瀏覽器（另一罐 cookie）看不到、也沿用不到。


def _request_as(opener, api, path, payload=None, method="POST"):
    """以 `opener` 這個瀏覽器送；寫入時它自己取得編輯權（F23：識別碼只對取得它的瀏覽器有效）。"""
    if _writes(method, path):
        with _holding(opener, api) as held:
            return _open_json(opener, f"{api}{path}", method, payload, token=held)
    return _open_json(opener, f"{api}{path}", method, payload)


def test_an_identity_belongs_to_the_browser_that_entered_it(api):
    _set_session(api)  # 這一罐：陳小明
    other = _another_browser()

    mine, _ = _request_as(_browser, api, "/api/session", method="GET")
    theirs, _ = _request_as(other, api, "/api/session", method="GET")

    assert mine["name"] == "陳小明"
    assert theirs is None  # 另一個瀏覽器一律從「還沒說自己是誰」開始


def test_a_browser_without_an_identity_cannot_act_in_someone_elses_name(api, sources_root):
    entry = _onboard(api, sources_root, "other_browser.yaml", b"count: 1\n")
    other = _another_browser()

    with pytest.raises(urllib.error.HTTPError) as exc:
        _request_as(other, api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})

    assert exc.value.code == _CONFLICT
    assert "尚未設定身分" in _detail(exc.value)


def test_each_change_is_authored_by_the_browser_that_sent_it(api, sources_root):
    # 兩個瀏覽器各自納管一份：紀錄上的作者各是自己，不是「最後一個輸入身分的人」。
    _set_session(api)
    other = _another_browser()
    _request_as(other, api, "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
    mine = _write_source(sources_root, "authored_by_me.yaml")
    theirs = _write_source(sources_root, "authored_by_them.yaml")

    mine_entry = _post(api, "/api/configs", {"source_path": mine, "format": "yaml"})
    theirs_entry, _ = _request_as(
        other, api, "/api/configs", {"source_path": theirs, "format": "yaml"}
    )

    assert _history(api, mine_entry["uid"], "import")[0]["author"] == "陳小明 <ming@example.com>"
    assert _history(api, theirs_entry["uid"], "import")[0]["author"] == "林巡檢 <lin@example.com>"


def test_the_ticket_is_a_session_cookie_the_page_cannot_read(api):
    # HttpOnly：頁面的 JS 讀不到票；沒有 Max-Age／Expires：關閉瀏覽器即失效（記住裝置另外做，
    # 不靠它）。
    fresh = _another_browser()

    _, headers = _request_as(
        fresh, api, "/api/session", {"name": "王小美", "email": "mei@example.com"}
    )

    cookie = headers["set-cookie"]
    assert cookie.startswith("cm_browser=")
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "Max-Age" not in cookie and "Expires" not in cookie


def test_a_malformed_ticket_is_replaced_not_trusted(api):
    # cookie 裡的任意內容不會變成後端字典的鍵：形狀不合就當沒帶、重新發一張。
    request = urllib.request.Request(
        f"{api}/api/session",
        data=json.dumps({"name": "王小美", "email": "mei@example.com"}).encode("utf-8"),
        headers={"content-type": "application/json", "cookie": "cm_browser=../../etc/passwd"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
        issued = response.headers["set-cookie"]

    ticket = issued.split(";")[0].removeprefix("cm_browser=")
    assert re.fullmatch(r"[A-Za-z0-9_-]{16,64}", ticket), ticket  # api/browser 收票的形狀
    # 身分記在新發的票上：拿它再問，得到的是剛宣告的人。
    follow_up = urllib.request.Request(
        f"{api}/api/session", headers={"cookie": issued.split(";")[0]}
    )
    with urllib.request.urlopen(follow_up, timeout=_TIMEOUT) as response:
        assert json.loads(response.read())["name"] == "王小美"


# ── T9／T13：編輯階段（POST /api/session/lock…，#33）───────────────────────────


def _lock(api, method="POST", path="/api/session/lock", payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"{api}{path}", data=data, headers={"content-type": "application/json"}, method=method
    )
    with _browser.open(request, timeout=_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


# ── 服務重啟（#51；驗證清單 U40）────────────────────────────────────────────
#
# 已進版的東西住在 config-repo，重啟後從檔讀回來；草稿、身分、編輯階段掛在程序上，重啟就沒了。
# 「重啟」＝同一份 config-repo 上重新起一個服務（conftest 的 `restarted`）。


def test_a_restarted_service_still_has_the_promoted_value_and_its_history(
    api, sources_root, restarted
):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "restart_promoted.yaml")
    _promote_value(api, entry["uid"], "max_vel", 1.2)

    after = restarted()

    values = _get(after, f"/api/configs/{entry['uid']}")["values"]
    kinds = [change["kind"] for change in _history(after, entry["uid"])]
    assert (values, kinds) == ({"max_vel": 1.2}, ["cfg"])


def test_a_restarted_service_lists_the_managed_configs_with_their_state_compared_again(
    api, sources_root, restarted
):
    kept = _onboard(api, sources_root, "restart_listed.yaml")
    drifted = _drifted(api, sources_root, "restart_drifted.yaml")

    after = restarted()

    states = {row["uid"]: row["state"] for row in _get(after, "/api/configs")}
    assert (states[kept["uid"]], states[drifted["uid"]]) == ("in_sync", "drift")


def test_a_restarted_service_still_has_the_roots_added_to_the_whitelist(api, restarted, tmp_path):
    _set_session(api)  # developer
    root = tmp_path / "restart_root"
    root.mkdir()
    _post(api, "/api/allowed-roots", {"prefix": str(root)})

    after = restarted()

    assert str(root) in _get(after, "/api/allowed-roots")["prefixes"]


def test_a_restarted_service_has_no_drafts(api, sources_root, restarted):
    # 草稿只存在編輯階段（T18），而階段掛在程序上：重啟後未進版的草稿不在了，來源仍是原值。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "restart_draft.yaml")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"max_vel": 1.2}})
    try:
        after = restarted()

        assert _get(after, "/api/drafts") == {"count": 0, "drafts": []}
    finally:
        _clear_drafts(api)


def test_a_restarted_service_knows_no_identity_and_holds_no_editing_session(api, restarted):
    # 同一個瀏覽器（同一張票）回來，重啟後的服務不認得它：要重新輸入身分，階段也沒有人持有。
    _set_session(api)
    held = _lock(api)
    try:
        after = restarted()

        assert (_get(after, "/api/session"), _lock(after, "GET")["held"]) == (None, False)
    finally:
        _lock(api, "DELETE", payload={"token": held["token"]})


def test_the_editing_session_can_be_acquired_once_and_names_the_holder_to_the_second(api):
    # 已被占用 → 409，含持有者姓名、email、開始時間；不提供強制接管。
    _set_session(api)
    first = _lock(api)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _lock(api)
        detail = _detail(exc.value)
        assert exc.value.code == _CONFLICT
        assert detail["holder"] == {"name": "陳小明", "email": "ming@example.com"}
        assert detail["started_at"] == first["started_at"]
        assert _lock(api, "GET")["held"] is True
    finally:
        _lock(api, "DELETE", payload={"token": first["token"]})
        _set_session(api)


def test_setting_another_identity_while_someone_holds_the_session_is_refused(api):
    # 換身分會把持有者接下來的變更紀錄掛到別人頭上 → 409 帶持有者資訊，前端轉唯讀。
    _set_session(api)
    session = _lock(api)
    try:
        other = {"name": "林巡檢", "email": "lin@example.com", "role": "user"}
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(api, "/api/session", other)
        assert exc.value.code == _CONFLICT and _detail(exc.value)["kind"] == "held"
        assert _get(api, "/api/session")["name"] == "陳小明"  # 身分沒被換掉
    finally:
        _lock(api, "DELETE", payload={"token": session["token"]})
        _set_session(api)


def test_after_release_someone_else_can_set_an_identity_and_acquire(api):
    _set_session(api)
    session = _lock(api)

    assert _lock(api, "DELETE", payload={"token": session["token"]}) == {"released": True}

    assert _get(api, "/api/session")["name"] == "陳小明"  # 身分留著：重新整理也會觸發釋放
    _post(api, "/api/session", {"name": "林巡檢", "email": "lin@example.com", "role": "user"})
    second = _lock(api)
    assert second["holder"]["name"] == "林巡檢"
    _lock(api, "DELETE", payload={"token": second["token"]})
    _set_session(api)


def test_renewing_with_a_stale_token_is_gone_not_a_silent_reacquire(api):
    _set_session(api)
    session = _lock(api)
    _lock(api, "DELETE", payload={"token": session["token"]})
    _set_session(api)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _lock(api, path="/api/session/lock/renew", payload={"token": session["token"]})

    assert exc.value.code == _GONE
    assert _lock(api, "GET")["held"] is False


def test_a_renew_timeout_recycles_the_session_but_keeps_the_drafts_for_the_next_holder(
    api, sources_root, lock_box_of
):
    # ADR-00000032（F7）：續期逾時只回收階段，草稿保留；另一個瀏覽器身分取得時被告知接手了誰的幾份
    # （cleared_drafts 是 0），同一個身分重新取得則 kept_drafts 為空。回應不含票值。時鐘與逾時就地
    # 注入（T13）。
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_IN_PLACE_ONLY)
    entry = _onboard(api, sources_root, "lock_drafts_kept.yaml", b"count: 1\n")
    _clear_drafts(api)
    box = lock_box_of(api)
    session = _lock(api)
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"])
    real_clock, real_timeout = box.clock, box.lock.timeout
    other = _another_browser()
    try:
        # 過了續期逾時、還沒到閒置逾時（部署模式 10 分鐘）——後者會清草稿，這裡要看的是前者。
        box.lock.timeout = datetime.timedelta(minutes=2)
        box.clock = lambda: real_clock() + datetime.timedelta(minutes=3)
        with pytest.raises(urllib.error.HTTPError) as exc:
            _lock(api, path="/api/session/lock/renew", payload={"token": session["token"]})
        assert exc.value.code == _GONE
        assert _get(api, "/api/drafts")["count"] == 1  # 草稿留著

        _request_as(other, api, "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
        theirs, _ = _open_json(other, f"{api}/api/session/lock", "POST", None)
        kept = theirs["kept_drafts"]
        _open_json(other, f"{api}/api/session/lock", "DELETE", {"token": theirs["token"]})

        mine = _lock(api)
        _lock(api, "DELETE", payload={"token": mine["token"]})
    finally:
        box.clock, box.lock.timeout = real_clock, real_timeout
        _clear_drafts(api)
        _set_session(api)

    assert theirs["cleared_drafts"] == 0
    assert [(k["uid"], k["saved_by"]["name"], k["saved_by"]["mine"]) for k in kept] == [
        (entry["uid"], "陳小明", False)
    ]
    assert "ticket" not in json.dumps(theirs) and "cm_browser" not in json.dumps(theirs)
    assert (mine["cleared_drafts"], mine["kept_drafts"]) == (0, [])


def test_an_abandoned_session_is_released_once_its_renewals_stop(api, lock_box_of):
    # U38 的回歸：持有分頁異常中斷（沒走到釋放）→ 心跳停了，預設的續期逾時就回收，下一個人能取得；
    # 不必設定任何逾時、也不必重啟服務。時鐘就地注入。
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_IN_PLACE_ONLY)
    box = lock_box_of(api)
    _set_session(api)
    _lock(api)  # 取得後就再也不續期、也不釋放
    real_clock = box.clock
    try:
        box.clock = lambda: real_clock() + datetime.timedelta(minutes=10)
        other = {"name": "林巡檢", "email": "lin@example.com", "role": "user"}
        _post(api, "/api/session", other)  # 階段已回收：換身分不再被擋
        acquired = _lock(api)
        assert acquired["holder"]["name"] == "林巡檢"
        _lock(api, "DELETE", payload={"token": acquired["token"]})
    finally:
        box.clock = real_clock
        _set_session(api)


def test_the_page_can_release_its_session_with_a_plain_text_beacon(api):
    # 頁面關閉時用 sendBeacon 釋放：只能 POST、為免跨來源預檢用 text/plain——後端自己解析 body。
    _set_session(api)
    session = _lock(api)
    request = urllib.request.Request(
        f"{api}/api/session/lock/release",
        data=json.dumps({"token": session["token"]}).encode("utf-8"),
        headers={"content-type": "text/plain;charset=UTF-8"},
        method="POST",
    )

    with _browser.open(request, timeout=_TIMEOUT) as response:
        released = json.loads(response.read().decode("utf-8"))

    assert released == {"released": True}
    assert _lock(api, "GET")["held"] is False


# ── T9：寫入只接受持有編輯權的那個分頁（F23）─────────────────────────────────────
# 會寫入的 14 條路由要在 X-CM-Editing-Token 帶目前編輯階段的識別碼，而且送請求的瀏覽器就是取得
# 它的那一個。payload 挑「舊後端會因為別的原因拒絕、不留副作用」的值（不存在的 uid／路徑）。

_WRITES = [
    ("POST", "/api/configs", {"source_path": "/nonexistent/f23.yaml", "format": "yaml"}),
    ("DELETE", "/api/configs/zzzzzzz9", None),
    ("POST", "/api/allowed-roots", {"prefix": "/nonexistent/f23"}),
    ("DELETE", "/api/allowed-roots", {"prefix": "/nonexistent/f23"}),
    ("POST", "/api/drafts", {"uid": "zzzzzzz9", "edits": {}}),
    ("DELETE", "/api/drafts", None),
    ("DELETE", "/api/drafts/zzzzzzz9", None),
    ("POST", "/api/promote", {}),
    ("POST", "/api/configs/zzzzzzz9/revert", {"version": "0123456"}),
    ("POST", "/api/configs/zzzzzzz9/resolve", {"action": "overwrite"}),
    ("POST", "/api/configs/zzzzzzz9/apply", None),
    ("POST", "/api/configs/zzzzzzz9/schema", None),
    ("POST", "/api/configs/zzzzzzz9/types", {"path": "x", "type": "int"}),
    ("POST", "/api/configs/zzzzzzz9/attributes", {"name": "x", "hostname": "h"}),
    ("PUT", "/api/host-name", {"hostname": "amr09"}),
]
_WRITE_ROUTES = {
    ("POST", "/api/configs"), ("DELETE", "/api/configs/{uid}"),
    ("POST", "/api/allowed-roots"), ("DELETE", "/api/allowed-roots"),
    ("POST", "/api/drafts"), ("DELETE", "/api/drafts"), ("DELETE", "/api/drafts/{uid}"),
    ("POST", "/api/promote"), ("POST", "/api/configs/{uid}/revert"),
    ("POST", "/api/configs/{uid}/resolve"), ("POST", "/api/configs/{uid}/apply"),
    ("POST", "/api/configs/{uid}/schema"), ("POST", "/api/configs/{uid}/types"),
    ("POST", "/api/configs/{uid}/attributes"), ("PUT", "/api/host-name"),
}
# 不寫入的 POST、編輯階段自己的端點：不看識別碼。
_NOT_WRITE_ROUTES = {
    ("POST", "/api/inspect"), ("POST", "/api/session"), ("DELETE", "/api/session"),
    ("POST", "/api/session/activity"),
    ("POST", "/api/session/lock"), ("DELETE", "/api/session/lock"),
    ("POST", "/api/session/lock/renew"), ("POST", "/api/session/lock/release"),
}


def _refusal(call):
    """呼叫 `call`，回 (狀態碼, detail 的 kind)；沒被擋回 (200, None)。"""
    try:
        call()
    except urllib.error.HTTPError as error:
        detail = _detail(error)
        return error.code, detail.get("kind") if isinstance(detail, dict) else None
    return 200, None


def test_every_route_that_changes_something_is_a_write_or_explicitly_not_one(api):
    # 護欄：之後新增一條會寫入的路由卻沒歸類，這一則會紅（不分修正前後，一直成立）。
    paths = _get(api, "/api/openapi.json")["paths"]
    changing = {
        (method.upper(), path)
        for path, operations in paths.items() for method in operations if method != "get"
    }

    assert changing == _WRITE_ROUTES | _NOT_WRITE_ROUTES


@pytest.mark.parametrize(("method", "path", "payload"), _WRITES)
def test_a_write_without_the_editing_token_is_refused(api, method, path, payload):
    # 有身分、沒帶識別碼（唯讀分頁、還沒取得）：410 editing_missing，這次沒有寫進去。
    _clear_drafts(api)
    _set_session(api)

    refused = _refusal(lambda: _send(api, method, path, payload, token=None))

    assert refused == (_GONE, "editing_missing")


def test_a_released_token_cannot_write_and_nothing_changes(api, sources_root):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f23_released.yaml", b"count: 1\n")
    session = _lock(api)
    _lock(api, "DELETE", payload={"token": session["token"]})

    refused = _refusal(lambda: _post(
        api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"]
    ))

    assert (refused, _get(api, "/api/drafts")["count"]) == ((_GONE, "editing_lost"), 0)


def test_after_a_takeover_the_old_token_cannot_write_into_the_new_holders_session(
    api, sources_root
):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f23_takeover.yaml", b"count: 1\n")
    session = _lock(api)
    _lock(api, "DELETE", payload={"token": session["token"]})
    other = _another_browser()
    _request_as(other, api, "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
    theirs, _ = _open_json(other, f"{api}/api/session/lock", "POST", None)
    try:
        refused = _refusal(lambda: _post(
            api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"]
        ))
        in_their_session = _get(api, "/api/drafts")["count"]
    finally:
        _open_json(other, f"{api}/api/session/lock", "DELETE", {"token": theirs["token"]})
        _set_session(api)

    assert (refused, in_their_session) == ((_GONE, "editing_lost"), 0)


def test_another_browser_carrying_the_holders_token_cannot_write(api, sources_root):
    # 識別碼綁瀏覽器：另一個（有身分的）瀏覽器拿到持有者的識別碼來送，一樣擋——擋下的原因是票不對，
    # 不是沒身分。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f23_borrowed.yaml", b"count: 1\n")
    other = _another_browser()
    _request_as(other, api, "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
    session = _lock(api)
    try:
        refused = _refusal(lambda: _open_json(
            other, f"{api}/api/drafts", "POST", {"uid": entry["uid"], "edits": {"count": 2}},
            token=session["token"],
        ))
        drafts = _get(api, "/api/drafts")["count"]
    finally:
        _lock(api, "DELETE", payload={"token": session["token"]})

    assert (refused, drafts) == ((_GONE, "editing_lost"), 0)


@pytest.mark.parametrize("resume", [False, True])
def test_another_browser_cannot_renew_or_resume_the_holders_session(api, resume):
    _set_session(api)
    other = _another_browser()
    _request_as(other, api, "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
    session = _lock(api)
    current = session["token"]  # 收尾要放掉的是「現在有效」的那一個
    try:
        try:
            theirs, _ = _open_json(
                other, f"{api}/api/session/lock/renew", "POST",
                {"token": current, "resume": resume},
            )
            # 沒擋的話，別的瀏覽器接續會換掉識別碼：收尾用新的那一個——否則這一則的失敗會留下一個
            # 沒人放的編輯階段，把之後的規格一起拖下水。
            current = theirs["token"]
            refused = 200
        except urllib.error.HTTPError as error:
            refused = error.code
        still = _refusal(lambda: _lock(
            api, path="/api/session/lock/renew", payload={"token": session["token"]}
        ))
    finally:
        _lock(api, "DELETE", payload={"token": current})

    assert (refused, still) == (_GONE, (200, None))


@pytest.mark.parametrize("beacon", [False, True])
def test_another_browser_cannot_release_the_holders_session(api, beacon):
    _set_session(api)
    other = _another_browser()
    _request_as(other, api, "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
    session = _lock(api)
    body = json.dumps({"token": session["token"]}).encode("utf-8")
    request = (
        urllib.request.Request(
            f"{api}/api/session/lock/release", data=body,
            headers={"content-type": "text/plain;charset=UTF-8"}, method="POST",
        )
        if beacon else
        urllib.request.Request(
            f"{api}/api/session/lock", data=body,
            headers={"content-type": "application/json"}, method="DELETE",
        )
    )
    try:
        with other.open(request, timeout=_TIMEOUT) as response:
            released = json.loads(response.read().decode("utf-8"))
        held = _lock(api, "GET")["held"]
    finally:
        _lock(api, "DELETE", payload={"token": session["token"]})

    assert (released, held) == ({"released": False}, True)


def test_after_an_idle_timeout_the_old_token_is_refused_as_lost_editing(
    api, sources_root, lock_box_of
):
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_IN_PLACE_ONLY)
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f23_idle.yaml", b"count: 1\n")
    with _later(api, lock_box_of(api)) as (session, ahead):
        ahead(10)

        refused = _refusal(lambda: _post(
            api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"]
        ))

    assert refused == (_GONE, "editing_lost")


def test_after_a_renew_timeout_the_old_token_cannot_write(api, sources_root, lock_box_of):
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_IN_PLACE_ONLY)
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f23_renew_timeout.yaml", b"count: 1\n")
    box = lock_box_of(api)
    session = _lock(api)
    real_clock = box.clock
    try:
        # 過了續期逾時（150 秒）、還沒到閒置逾時（10 分鐘）：收回的是續期逾時這一條。
        box.clock = lambda: real_clock() + datetime.timedelta(minutes=3)
        refused = _refusal(lambda: _post(
            api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"]
        ))
        drafts = _get(api, "/api/drafts")["count"]
    finally:
        box.clock = real_clock
        if box.lock.current is not None:
            box.lock.release(box.lock.current.token)
        _set_session(api)

    assert (refused, drafts) == ((_GONE, "editing_lost"), 0)


# ── T9：退出（DELETE /api/session，F3）─────────────────────────────────────────────
# 只影響送請求的這個瀏覽器；持有編輯權時當場釋放並清掉目前全部共用草稿；有東西會丟先確認。
# 每則收尾都把 `_browser` 的身分設回來（之後的規格要用）。


def _exit(api, opener=None, **body):
    """以 `opener`（預設 `_browser`）退出；回 (狀態碼, 回應或 detail)。"""
    request = urllib.request.Request(
        f"{api}/api/session", data=json.dumps(body).encode("utf-8"),
        headers={"content-type": "application/json"}, method="DELETE",
    )
    try:
        with (opener or _browser).open(request, timeout=_TIMEOUT) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return error.code, _detail(error)


def test_exiting_ends_this_browsers_identity(api):
    _set_session(api)
    try:
        _exit(api)
        after = (_get(api, "/api/session"), _get(api, "/api/session/idle").get("left"))
    finally:
        _set_session(api)

    assert after == (None, True)


def test_exiting_while_holding_releases_and_clears_the_drafts_without_telling_the_next(
    api, sources_root
):
    # 暫行規則：持有者確認退出 → 釋放、清掉目前全部共用草稿；下一個取得的人不被告知清了幾份
    # （那句話只用在逾時）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f3_exit_holding.yaml", b"count: 1\n")
    session = _lock(api)
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"])
    try:
        code, left = _exit(api, confirmed=True, token=session["token"])
        state = (_lock(api, "GET")["held"], _get(api, "/api/drafts")["count"])
        # 下一個取得的人緊接著取得：中間不經過會先取得編輯權的輔助函式（它們會把待回報的份數領走）。
        _set_session(api)
        taken = _lock(api)
        _lock(api, "DELETE", payload={"token": taken["token"]})
    finally:
        # 修正前退出什麼都沒做：收尾把階段與草稿放掉，不留給之後的規格。
        _lock(api, "DELETE", payload={"token": session["token"]})
        _set_session(api)
        _clear_drafts(api)

    assert (code, left, state, taken["cleared_drafts"]) == (
        200,
        {
            "left": True, "released": True, "cleared_drafts": 1, "distinct": 1,
            "by_owner": [{
                "name": "陳小明", "email": "ming@example.com",
                "mine": True, "another_browser": False, "count": 1,
            }],
        },
        (False, 0), 0,
    )


@pytest.mark.parametrize("risk", ["drafts", "unsaved", "other_tab"])
def test_exiting_with_something_to_lose_asks_first_and_changes_nothing(
    api, sources_root, risk
):
    # 有東西會丟而沒帶 confirmed：持有時有草稿、區塊裡有沒存的改動、或持有的是同一個瀏覽器的另一個
    # 分頁（這個分頁沒有識別碼）→ 409 confirm_required，身分、編輯權、草稿都沒動。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, f"f3_exit_risk_{risk}.yaml", b"count: 1\n")
    session = _lock(api)
    body = {"token": session["token"]}
    if risk == "drafts":
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"])
    elif risk == "unsaved":
        body["unsaved"] = True
    else:
        body = {}
    try:
        code, detail = _exit(api, **body)
        kept = (
            _get(api, "/api/session") is not None,
            _lock(api, "GET")["held"],
            _get(api, "/api/drafts")["count"],
        )
    finally:
        _lock(api, "DELETE", payload={"token": session["token"]})
        _set_session(api)
        _clear_drafts(api)

    asked = isinstance(detail, dict) and detail.get("kind") == "confirm_required" and bool(
        detail.get(risk)
    )
    assert (code, asked, kept) == (_CONFLICT, True, (True, True, 1 if risk == "drafts" else 0))


def test_exiting_does_not_touch_another_browsers_editing_session(api, sources_root):
    # 只影響送請求的瀏覽器：另一個瀏覽器持有時，它的識別碼仍有效、草稿份數不變。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f3_exit_other.yaml", b"count: 1\n")
    other = _another_browser()
    _request_as(other, api, "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
    theirs, _ = _open_json(other, f"{api}/api/session/lock", "POST", None)
    _open_json(
        other, f"{api}/api/drafts", "POST", {"uid": entry["uid"], "edits": {"count": 2}},
        token=theirs["token"],
    )
    try:
        code, left = _exit(api, confirmed=True)
        renewed = _refusal(lambda: _open_json(
            other, f"{api}/api/session/lock/renew", "POST", {"token": theirs["token"]}
        ))
        drafts = _get(api, "/api/drafts")["count"]
    finally:
        _open_json(other, f"{api}/api/drafts", "DELETE", None, token=theirs["token"])
        _open_json(other, f"{api}/api/session/lock", "DELETE", {"token": theirs["token"]})
        _set_session(api)

    released = left.get("released") if isinstance(left, dict) else left
    assert (code, released, renewed, drafts) == (200, False, (200, None), 1)


def test_exiting_without_an_identity_still_succeeds(api):
    fresh = _another_browser()

    code, left = _exit(api, fresh)

    assert (code, left) == (
        200, {"left": True, "released": False, "cleared_drafts": 0, "distinct": 0, "by_owner": []}
    )


def test_after_exiting_another_identity_takes_the_session_at_once(api):
    # 換人換角色：退出 → 以另一個身分進入 → 立刻取得編輯權，不必等、不必換瀏覽器。
    _set_session(api)
    session = _lock(api)
    try:
        _exit(api, confirmed=True, token=session["token"])
        _post(api, "/api/session", {"name": "林巡檢", "email": "lin@example.com", "role": "user"})
        taken = _lock(api)
        _lock(api, "DELETE", payload={"token": taken["token"]})
    finally:
        _lock(api, "DELETE", payload={"token": session["token"]})  # 修正前退出沒放掉
        _set_session(api)

    assert taken["holder"]["name"] == "林巡檢"


def test_the_idle_status_tells_an_exit_from_an_unknown_ticket(api):
    # 已退出（left）與「後端沒有這張票的紀錄」（例如服務重啟過）分得開；都不是閒置逾時。
    exited, unknown = _another_browser(), _another_browser()
    _request_as(exited, api, "/api/session", {"name": "王小美", "email": "mei@example.com"})
    _exit(api, exited)

    seen = [
        _request_as(browser, api, "/api/session/idle", method="GET")[0]
        for browser in (exited, unknown)
    ]

    assert [(view.get("left"), view["timed_out"]) for view in seen] == [
        (True, False), (False, False),
    ]


def _draft_write(api, entry, token):
    """以 `token` 存一份草稿；回 (狀態碼, kind)，沒被擋是 (200, None)。"""
    return _refusal(
        lambda: _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, token)
    )


def test_after_exiting_a_write_without_a_token_is_refused_for_lack_of_an_identity(
    api, sources_root
):
    # 票留著，但它上面已經沒有身分：需要作者的寫入被擋在「先設身分」。
    entry = _onboard(api, sources_root, "f3_exit_no_identity.yaml", b"count: 1\n")
    try:
        _exit(api)
        refused = _draft_write(api, entry, None)
    finally:
        _set_session(api)

    assert refused == (_CONFLICT, None)


def test_after_exiting_the_old_tabs_token_can_no_longer_write(api, sources_root):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f3_exit_old_token.yaml", b"count: 1\n")
    session = _lock(api)
    try:
        _exit(api, confirmed=True, token=session["token"])
        refused = _draft_write(api, entry, session["token"])
        drafts = _get(api, "/api/drafts")["count"]
    finally:
        _lock(api, "DELETE", payload={"token": session["token"]})
        _set_session(api)
        _clear_drafts(api)

    assert (refused, drafts) == ((_GONE, "editing_lost"), 0)


def test_entering_again_in_the_same_browser_does_not_revive_the_old_tabs_token(
    api, sources_root
):
    # 同一個瀏覽器的分頁共用一張票：重新進入之後，舊分頁不會因此恢復寫入（新的識別碼才行）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f3_exit_reenter.yaml", b"count: 1\n")
    old = _lock(api)
    try:
        _exit(api, confirmed=True, token=old["token"])
        _set_session(api)
        new = _lock(api)
        try:
            outcome = tuple(_draft_write(api, entry, held["token"]) for held in (old, new))
        finally:
            _lock(api, "DELETE", payload={"token": new["token"]})
    finally:
        _lock(api, "DELETE", payload={"token": old["token"]})  # 修正前退出沒放掉
        _set_session(api)
        _clear_drafts(api)

    assert outcome == ((_GONE, "editing_lost"), (200, None))


def test_exiting_while_nobody_holds_the_session_leaves_the_drafts_alone(api, sources_root):
    # 草稿只有一份共用的、不記是誰存的：編輯權空著時退出不清、也不必確認（使用者 10/20 定案 b）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f3_exit_free.yaml", b"count: 1\n")
    session = _lock(api)
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"])
    _lock(api, "DELETE", payload={"token": session["token"]})  # 正常釋放：草稿留著
    try:
        code, left = _exit(api)
        drafts = _get(api, "/api/drafts")["count"]
    finally:
        _set_session(api)
        _clear_drafts(api)

    assert (code, left, drafts) == (
        200,
        {"left": True, "released": False, "cleared_drafts": 0, "distinct": 0, "by_owner": []},
        1,
    )


def test_exiting_after_the_idle_timeout_says_it_timed_out(api, sources_root, lock_box_of):
    # 這個瀏覽器其實已經閒置逾時（例如筆電睡過頭、頁面還沒問到）才按退出：逾時那一刻已釋放並清掉
    # 草稿（照逾時的規則）。退出照實說是逾時——不說成「原本沒有編輯權」，也不記成已退出。
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_IN_PLACE_ONLY)
    entry = _onboard(api, sources_root, "f3_exit_timed_out.yaml", b"count: 1\n")
    _clear_drafts(api)
    with _later(api, lock_box_of(api)) as (session, ahead):
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"])
        ahead(10)

        code, left = _exit(api, token=session["token"])
        idle = _get(api, "/api/session/idle")
    taken = _lock(api)  # 逾時清掉的份數照規則留給下一個取得的人；領走，不留給之後的規格
    _lock(api, "DELETE", payload={"token": taken["token"]})

    assert (code, left, (idle["timed_out"], idle.get("left"))) == (
        200, {"left": True, "released": False, "cleared_drafts": 0, "timed_out": True},
        (True, False),
    )


# ── T9：檢查編輯權與寫入是一段，和釋放、接手排隊；時間不倒退（F23）──────────────────────
# 每則自己起服務（`api_alone`）：伺服器那邊的執行緒會停在中間。停住的是「真正動手的那個函式」；
# 「有請求開始排隊」用鎖上的 on_wait 觀察（只觀察、不影響誰先誰後）。每個等待都有上限，finally 一律
# 放行。

_WAIT = 5


def _in_background(call):
    """在另一個執行緒裡送請求；回 (執行緒, 結果)。結果是 {"value": …}、{"refused": (碼, detail)}
    或 {"failed": 說明}。"""
    outcome = {}

    def run():
        try:
            outcome["value"] = call()
        except urllib.error.HTTPError as error:
            outcome["refused"] = (error.code, _detail(error))
        except (urllib.error.URLError, OSError, ValueError) as error:
            outcome["failed"] = repr(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def _first(event, thread):
    """等到 `event` 發生或 `thread` 做完，先到先算，最多 `_WAIT` 秒。"""
    deadline = time.monotonic() + _WAIT
    while time.monotonic() < deadline and not event.is_set() and thread.is_alive():
        time.sleep(0.01)


def _outcome(result):
    """背景請求的結果寫成 (狀態碼, kind)：成功是 (200, None)。"""
    if "refused" in result:
        code, detail = result["refused"]
        return code, detail.get("kind") if isinstance(detail, dict) else None
    return (200, None) if "value" in result else (None, result.get("failed"))


def _pause(original):
    """`original` 的一個「先停在閘門前」的版本：回 (換上的函式, 進到閘門的事件, 閘門)。"""
    entered, gate = threading.Event(), threading.Event()

    def paused(*args, **kwargs):
        entered.set()
        gate.wait(_WAIT)
        return original(*args, **kwargs)

    return paused, entered, gate


def _ready(base, sources_root, name):
    """在這個服務上設身分、納管一份 count: 1、取得編輯權；回 (條目, 取得的回應)。"""
    _set_session(base)
    entry = _onboard(base, sources_root, name, b"count: 1\n")
    return entry, _lock(base)


def _beacon(base, token):
    request = urllib.request.Request(
        f"{base}/api/session/lock/release", data=json.dumps({"token": token}).encode("utf-8"),
        headers={"content-type": "text/plain;charset=UTF-8"}, method="POST",
    )
    with _browser.open(request, timeout=_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def _renew(base, token):
    return _lock(base, path="/api/session/lock/renew", payload={"token": token})


@pytest.mark.parametrize(("method", "path", "payload"), _WRITES)
def test_a_release_that_gets_the_lock_first_turns_the_queued_write_away(
    api_alone, sources_root, method, path, payload
):
    # ①釋放先到：DELETE 釋放停在真正動手之前（拿著鎖），寫入在排隊 → 放行後寫入 410、草稿份數不變。
    # 14 條寫入都一樣。
    base, box = api_alone
    name = f"f23_first_release_{method}_{path.strip('/').replace('/', '_')}.yaml"
    _, session = _ready(base, sources_root, name)
    token = session["token"]
    paused, entered, gate = _pause(box.lock.release)
    box.lock.release = paused
    queued = threading.Event()
    box.guard.on_wait = queued.set
    try:
        releasing, _ = _in_background(lambda: _lock(base, "DELETE", payload={"token": token}))
        entered.wait(_WAIT)
        writing, wrote = _in_background(lambda: _send(base, method, path, payload, token=token))
        _first(queued, writing)
    finally:
        gate.set()
        releasing.join(_WAIT)
        writing.join(_WAIT)
        del box.lock.release

    assert (_outcome(wrote), _get(base, "/api/drafts")["count"]) == ((_GONE, "editing_lost"), 0)


def test_a_release_that_arrives_during_a_write_waits_for_it(api_alone, sources_root, monkeypatch):
    # ②寫入先到：寫入停在檢查之後、寫入之前（拿著鎖），DELETE 釋放要排隊 → 放行後寫入 200、釋放
    # released:true；之後舊識別碼寫入 410、草稿份數不變。
    base, box = api_alone
    entry, session = _ready(base, sources_root, "f23_release_waits.yaml")
    token = session["token"]
    paused, entered, gate = _pause(drafts_api.save_draft)
    monkeypatch.setattr(drafts_api, "save_draft", paused)
    queued = threading.Event()
    box.guard.on_wait = queued.set
    try:
        writing, wrote = _in_background(lambda: _post(
            base, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, token
        ))
        entered.wait(_WAIT)
        releasing, released = _in_background(
            lambda: _lock(base, "DELETE", payload={"token": token})
        )
        _first(queued, releasing)
        waited = releasing.is_alive()
    finally:
        gate.set()
        writing.join(_WAIT)
        releasing.join(_WAIT)

    later = _refusal(lambda: _post(
        base, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 3}}, token
    ))
    drafts = _get(base, "/api/drafts")["count"]
    assert (waited, _outcome(wrote), released.get("value"), later, drafts) == (
        True, (200, None), {"released": True}, (_GONE, "editing_lost"), 1,
    )


def test_with_the_default_on_wait_a_queued_release_still_waits_for_the_write(
    api_alone, sources_root, monkeypatch
):
    # ②的同一個情境，但**不換掉** `on_wait`（預設的那一個，什麼都不做）：
    # 排隊沒有人觀察時，照樣依到達順序處理——寫入 200、排在後面的釋放
    # released:true。「釋放已拿到號碼牌、正要排隊」從服務的時鐘看：拿號碼牌的
    # 同一刻，在鎖裡讀一次時鐘（`LockBox.locked`）。其餘排隊規格都換掉了
    # on_wait，預設那一個原本只在 web 規格碰巧競爭時才被執行到，覆蓋率因此
    # 時有時無（#378）。
    base, box = api_alone
    entry, session = _ready(base, sources_root, "f23_default_on_wait.yaml")
    token = session["token"]
    paused, entered, gate = _pause(drafts_api.save_draft)
    monkeypatch.setattr(drafts_api, "save_draft", paused)
    real_clock = box.clock
    arrived = threading.Event()

    def stamped():
        arrived.set()
        return real_clock()

    try:
        writing, wrote = _in_background(lambda: _post(
            base, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, token
        ))
        entered.wait(_WAIT)
        box.clock = stamped
        releasing, released = _in_background(
            lambda: _lock(base, "DELETE", payload={"token": token})
        )
        _first(arrived, releasing)
    finally:
        gate.set()
        writing.join(_WAIT)
        releasing.join(_WAIT)
        box.clock = real_clock

    assert (_outcome(wrote), released.get("value")) == ((200, None), {"released": True})


def test_a_takeover_that_arrives_during_a_write_waits_and_is_told_of_the_draft(
    api_alone, sources_root, monkeypatch
):
    # ③寫入先到、逾時接手排隊：時鐘撥過續期逾時、另一個瀏覽器取得要排隊 → 放行後寫入 200。
    # ADR-00000032 之後續期逾時不清草稿：接手者被告知接手了那 1 份（kept_drafts 標示是前一位存的）、
    # cleared_drafts 是 0、階段裡 1 份——草稿不是悄悄進到接手者的階段，是帶著主人進去。
    base, box = api_alone
    other = _another_browser()
    _request_as(other, base, "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
    entry, session = _ready(base, sources_root, "f23_takeover_waits.yaml")
    paused, entered, gate = _pause(drafts_api.save_draft)
    monkeypatch.setattr(drafts_api, "save_draft", paused)
    queued = threading.Event()
    box.guard.on_wait = queued.set
    real_clock = box.clock
    try:
        writing, wrote = _in_background(lambda: _post(
            base, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"]
        ))
        entered.wait(_WAIT)
        # 過了續期逾時（150 秒）、還沒到閒置逾時（10 分鐘）。
        box.clock = lambda: real_clock() + datetime.timedelta(minutes=3)
        taking, taken = _in_background(
            lambda: _open_json(other, f"{base}/api/session/lock", "POST", None)[0]
        )
        _first(queued, taking)
    finally:
        gate.set()
        writing.join(_WAIT)
        taking.join(_WAIT)
        box.clock = real_clock

    drafts = _get(base, "/api/drafts")["count"]
    kept = [
        (k["uid"], k["saved_by"]["mine"]) for k in taken.get("value", {}).get("kept_drafts", [])
    ]
    assert (_outcome(wrote), taken.get("value", {}).get("cleared_drafts"), drafts, kept) == (
        (200, None), 0, 1, [(entry["uid"], False)],
    )


def test_a_queued_beacon_release_does_not_stall_other_requests(
    api_alone, sources_root, monkeypatch
):
    # 護欄：beacon 釋放在排隊時，事件迴圈沒被它卡住——寫入還拿著鎖的時候，其他請求就照常回應
    # （async 端點裡拿鎖就會卡住整個服務）。
    base, box = api_alone
    entry, session = _ready(base, sources_root, "f23_beacon_queued.yaml")
    paused, entered, gate = _pause(drafts_api.save_draft)
    monkeypatch.setattr(drafts_api, "save_draft", paused)
    queued = threading.Event()
    box.guard.on_wait = queued.set
    try:
        writing, _ = _in_background(lambda: _post(
            base, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"]
        ))
        entered.wait(_WAIT)
        releasing, _ = _in_background(lambda: _beacon(base, session["token"]))
        _first(queued, releasing)
        with _browser.open(f"{base}/api/mode", timeout=1) as response:
            answered = json.loads(response.read().decode("utf-8"))
        still_held = writing.is_alive() and not gate.is_set()
    finally:
        gate.set()
        writing.join(_WAIT)
        releasing.join(_WAIT)

    assert ("mode" in answered, still_held) == (True, True)


def test_a_renew_never_moves_the_last_renewal_back(api_alone, sources_root):
    # 時間不倒退：最後續期時間只增不減——系統時間被調回去，晚一點的續期也不把它寫回過去。
    base, box = api_alone
    _, session = _ready(base, sources_root, "f23_renewal_forward.yaml")
    real_clock = box.clock
    try:
        box.clock = lambda: real_clock() + datetime.timedelta(seconds=60)
        ahead = datetime.datetime.fromisoformat(_renew(base, session["token"])["renewed_at"])
        box.clock = lambda: real_clock() + datetime.timedelta(seconds=30)
        later = datetime.datetime.fromisoformat(_renew(base, session["token"])["renewed_at"])
    finally:
        box.clock = real_clock

    assert later >= ahead


def test_queued_requests_run_in_the_order_they_arrived(api_alone, sources_root, monkeypatch):
    # 護欄（先到先處理）：長寫入期間排了兩發續期（第 30 秒、第 170 秒到）。照到達順序執行，兩發都
    # 成立；較晚到的那發若先執行，170 秒沒續期就被當成逾時、兩發都 410。
    base, box = api_alone
    entry, session = _ready(base, sources_root, "f23_fifo.yaml")
    paused, entered, gate = _pause(drafts_api.save_draft)
    monkeypatch.setattr(drafts_api, "save_draft", paused)
    waiting = threading.Event()
    box.guard.on_wait = waiting.set
    real_clock = box.clock
    try:
        writing, _ = _in_background(lambda: _post(
            base, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"]
        ))
        entered.wait(_WAIT)
        renewals = []
        for seconds in (30, 170):
            box.clock = lambda later=seconds: real_clock() + datetime.timedelta(seconds=later)
            waiting.clear()
            renewing, renewed = _in_background(lambda: _renew(base, session["token"]))
            _first(waiting, renewing)
            renewals.append((renewing, renewed))
    finally:
        gate.set()
        writing.join(_WAIT)
        for renewing, _ in renewals:
            renewing.join(_WAIT)
        box.clock = real_clock

    assert [_outcome(renewed) for _, renewed in renewals] == [(200, None), (200, None)]


def test_a_session_already_taken_back_is_not_revived_by_an_earlier_time(api_alone, sources_root):
    # 護欄：已經被續期逾時收回的階段，之後的舊續期（時間較早也一樣）是 410，不會復活——收回是狀態。
    base, box = api_alone
    _, session = _ready(base, sources_root, "f23_not_revived.yaml")
    real_clock = box.clock
    try:
        box.clock = lambda: real_clock() + datetime.timedelta(minutes=3)
        _lock(base, "GET")  # 問一次就回收（續期逾時）
        box.clock = lambda: real_clock() + datetime.timedelta(minutes=2)
        refused = _refusal(lambda: _renew(base, session["token"]))
    finally:
        box.clock = real_clock

    assert refused[0] == _GONE


def test_the_holders_renew_queued_behind_its_own_long_write_is_not_counted_against_it(
    api_alone, sources_root, monkeypatch
):
    # 護欄：持有者的續期排在自己的長寫入後面，排隊等的時間不算進去——用的是它到達時的時間，不是
    # 拿到鎖時的時間，否則持有者會被自己的寫入收掉。
    base, box = api_alone
    entry, session = _ready(base, sources_root, "f23_queued_renew.yaml")
    paused, entered, gate = _pause(drafts_api.save_draft)
    monkeypatch.setattr(drafts_api, "save_draft", paused)
    queued = threading.Event()
    box.guard.on_wait = queued.set
    real_clock = box.clock
    try:
        writing, _ = _in_background(lambda: _post(
            base, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"]
        ))
        entered.wait(_WAIT)
        box.clock = lambda: real_clock() + datetime.timedelta(seconds=100)
        renewing, renewed = _in_background(lambda: _renew(base, session["token"]))
        _first(queued, renewing)
        box.clock = lambda: real_clock() + datetime.timedelta(seconds=200)
    finally:
        gate.set()
        writing.join(_WAIT)
        renewing.join(_WAIT)
        box.clock = real_clock

    assert _outcome(renewed) == (200, None)


# ── T9／T13：閒置逾時（GET /api/session/idle、POST /api/session/activity，#48）──────
# 部署模式：一個瀏覽器的人 10 分鐘沒操作就退出（身分清掉）、它持有的編輯階段釋放、草稿清除並回報。
# 逾時前 1 分鐘起介面提示，可延長。開發模式不逾時。判定在後端、時鐘就地注入（T13）。

_IN_PLACE_ONLY = "等維護者決定（#534）：要注入服務的時鐘，外部造不出"
_TEN_MINUTES = 600
_HALF_MINUTE = 30


@contextlib.contextmanager
def _later(api, box):
    """持有編輯階段、並把這個服務的時鐘往後撥：`ahead(分鐘)` 之後的請求都發生在那個時刻。

    `box` 是這個服務的 LockBox（`lock_box_of(api)`），在取得階段之前就拿到，不從物件圖裡挑。

    續期逾時（分頁還在不在，兩種模式都有）在這裡調到一年：這幾則要看的是**閒置**逾時，不讓另一種
    逾時先把階段收走而看不出是誰收的。

    失敗也收尾（#355）：取得階段之後的每一步都在 try 裡。進來時這一則取得得到階段，代表那時沒有
    別人持有，所以收尾時鎖上的階段是這一則留下的，放掉它；收尾自己出錯時不蓋掉原本的錯誤（附在它
    的 note 上）。
    """
    _set_session(api)
    session = _lock(api)
    real_clock, real_timeout = box.clock, box.lock.timeout
    failure = None
    try:
        box.lock.timeout = datetime.timedelta(days=365)

        def ahead(minutes):
            box.clock = lambda: real_clock() + datetime.timedelta(minutes=minutes)

        yield session, ahead
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            box.clock, box.lock.timeout = real_clock, real_timeout
            # 階段不留給下一則：識別碼可能已被續期換過，直接從鎖上拿現在的那一個來釋放。
            if box.lock.current is not None:
                box.lock.release(box.lock.current.token)
        except Exception as cleanup_error:
            if failure is None:
                raise
            failure.add_note(f"_later 的收尾也失敗了：{cleanup_error!r}")
        _set_session(api)


def test_the_idle_status_says_how_long_is_left_and_when_the_warning_starts(api, lock_box_of):
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_IN_PLACE_ONLY)
    with _later(api, lock_box_of(api)) as (_session, ahead):
        ahead(9.5)

        status = _get(api, "/api/session/idle")

    assert (status["timeout_seconds"], status["warn_seconds"]) == (_TEN_MINUTES, 60)
    assert _HALF_MINUTE - 5 <= status["remaining_seconds"] <= _HALF_MINUTE  # 9.5 分鐘後
    assert status["timed_out"] is False


def test_ten_idle_minutes_end_the_identity_and_release_the_session(api, sources_root, lock_box_of):
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_IN_PLACE_ONLY)
    entry = _onboard(api, sources_root, "idle_drafts.yaml", b"count: 1\n")
    _clear_drafts(api)
    with _later(api, lock_box_of(api)) as (session, ahead):
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"])
        ahead(10)

        assert _get(api, "/api/session") is None  # 自動退出：這個瀏覽器不再有身分
        assert _get(api, "/api/session/idle")["timed_out"] is True
        assert _lock(api, "GET")["held"] is False  # 編輯階段同時釋放
        assert _get(api, "/api/drafts")["count"] == 0  # 草稿不留給下一個人
        _set_session(api)
        assert _lock(api)["cleared_drafts"] == 1  # 回報清了幾份，不靜默丟棄


def test_the_heartbeat_of_an_open_page_does_not_count_as_activity(api, lock_box_of):
    # 頁面開著就每 30 秒續期一次；那不是人在操作——算進去的話，開著頁面就永遠不逾時。
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_IN_PLACE_ONLY)
    with _later(api, lock_box_of(api)) as (session, ahead):
        token = session["token"]
        for minutes in (2, 4, 6, 8):
            ahead(minutes)
            token = _lock(api, path="/api/session/lock/renew", payload={"token": token})["token"]
        ahead(10)

        with pytest.raises(urllib.error.HTTPError) as exc:
            _lock(api, path="/api/session/lock/renew", payload={"token": token})

    assert exc.value.code == _GONE


def test_activity_extends_the_identity_and_the_session(api, lock_box_of):
    # 提示出現後按「繼續使用」（或單純有在操作）：重新起算 10 分鐘。
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_IN_PLACE_ONLY)
    with _later(api, lock_box_of(api)) as (_session, ahead):
        ahead(9.5)
        extended = _post(api, "/api/session/activity", {})
        ahead(15)

        assert _TEN_MINUTES - 1 <= extended["remaining_seconds"] <= _TEN_MINUTES  # 重新起算
        assert _get(api, "/api/session")["name"] == "陳小明"
        assert _lock(api, "GET")["held"] is True


def test_activity_after_the_timeout_does_not_bring_the_identity_back(api, lock_box_of):
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_IN_PLACE_ONLY)
    with _later(api, lock_box_of(api)) as (_session, ahead):
        ahead(11)

        late = _post(api, "/api/session/activity", {})

        assert late["timed_out"] is True and late["remaining_seconds"] is None
        assert _get(api, "/api/session") is None


def test_someone_elses_idleness_does_not_end_my_identity(api, lock_box_of):
    # 閒置是每個瀏覽器各算各的：另一個瀏覽器一直沒動，不會把有在操作的這一個踢出去。
    if os.environ.get("CM_SYSTEM_BASE_URL"):
        pytest.skip(_IN_PLACE_ONLY)
    other = _another_browser()
    _request_as(other, api, "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
    with _later(api, lock_box_of(api)) as (_session, ahead):
        ahead(9)
        _post(api, "/api/session/activity", {})
        ahead(12)

        mine = _get(api, "/api/session")
        theirs, _ = _request_as(other, api, "/api/session", method="GET")
        held = _lock(api, "GET")

    assert mine["name"] == "陳小明"
    assert theirs is None
    # 退出的是沒在操作的那一個；編輯階段是我持有的，不因別人逾時而被釋放。
    assert held["held"] is True and held["holder"]["name"] == "陳小明"


def test_development_mode_never_idles_out(api_developing, lock_box_of):
    # 開發模式不逾時：過了一個月身分還在、階段還在，閒置狀態說「不逾時」。
    with _later(api_developing, lock_box_of(api_developing)) as (session, ahead):
        token = session["token"]
        ahead(60 * 24 * 30)

        status = _get(api_developing, "/api/session/idle")
        still = _get(api_developing, "/api/session")
        renewed = _lock(api_developing, path="/api/session/lock/renew", payload={"token": token})

    assert status == dict.fromkeys(("timeout_seconds", "warn_seconds", "remaining_seconds")) | {
        "timed_out": False, "left": False,
    }
    assert still["name"] == "陳小明"
    assert renewed["holder"]["name"] == "陳小明"


def test_a_browser_that_never_said_who_it_is_has_nothing_to_time_out(api):
    fresh = _another_browser()

    status, _ = _request_as(fresh, api, "/api/session/idle", method="GET")

    assert status["remaining_seconds"] is None and status["timed_out"] is False


# ── T9：產生 schema 骨架（POST /api/configs/{uid}/schema，#38）─────────────────


def test_a_developer_drafts_a_schema_skeleton_for_a_managed_config(api, sources_root):
    # 骨架存進 config-repo 的 `.schemas/`、條目記下路徑；記一筆 meta、作者＝身分。
    entry = _onboard(api, sources_root, "schema_ok.yaml", b"max_vel: 0.8\nretries: 3\n")
    assert _get(api, f"/api/configs/{entry['uid']}")["schema"] is None

    drafted = _post(api, f"/api/configs/{entry['uid']}/schema", {})

    assert drafted == {"uid": entry["uid"], "schema": f".schemas/{entry['uid']}.json"}
    assert _get(api, f"/api/configs/{entry['uid']}")["schema"] == drafted["schema"]
    latest = _history(api, entry["uid"], "meta")[0]
    assert (latest["kind"], latest["summary"]) == ("meta", "產生 schema 骨架")
    assert latest["author"] == "陳小明 <ming@example.com>"


def test_drafting_a_schema_is_for_developers_only(api, sources_root):
    # 骨架一產生就會擋人（#39 的硬擋依它檢查），所以由開發者決定要不要開（ADR-00000020）。
    entry = _onboard(api, sources_root, "schema_role.yaml", b"count: 1\n")
    _post(api, "/api/session", {"name": "王小美", "email": "mei@example.com", "role": "user"})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/schema", {})

    assert exc.value.code == _FORBIDDEN
    assert _get(api, f"/api/configs/{entry['uid']}")["schema"] is None
    _set_session(api)


def test_drafting_twice_does_not_overwrite_the_existing_schema(api, sources_root):
    entry = _onboard(api, sources_root, "schema_twice.yaml", b"count: 1\n")
    _post(api, f"/api/configs/{entry['uid']}/schema", {})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/schema", {})

    assert exc.value.code == _CONFLICT
    assert f".schemas/{entry['uid']}.json" in json.loads(exc.value.read())["detail"]


def test_a_raw_config_cannot_get_a_schema(api, sources_root):
    # raw 不解析：沒有結構可推導，說出原因（422），不產生一份空的假裝有把關。
    _set_session(api)
    source = _write_source(sources_root, "schema_raw.bin", b"\x00\x01\x02")
    entry = _post(api, "/api/configs", {"source_path": source, "format": "raw",
                                        "ambiguity_note": ""})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/schema", {})

    assert exc.value.code == _UNPROCESSABLE
    assert "raw" in json.loads(exc.value.read())["detail"]


def test_drafting_a_schema_for_an_unknown_uid_is_not_found(api):
    _set_session(api)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/configs/zzzzzzz9/schema", {})

    assert exc.value.code == _NOT_FOUND


# ── T9：第 2 層驗證接在儲存、進版與納入現況上（#39）────────────────────────────


def _with_schema(api, sources_root, name, content=b"count: 3\n"):
    """納管一份並替它產生 schema 骨架，回條目（含 `schema` 路徑）。"""
    entry = _onboard(api, sources_root, name, content)
    drafted = _post(api, f"/api/configs/{entry['uid']}/schema", {})
    return {**entry, "schema": drafted["schema"]}


def test_saving_a_value_of_the_wrong_type_is_refused_naming_the_field(api, sources_root):
    # 第 2 層硬擋：型別不符 schema 的改動存不成草稿；問題帶欄位路徑、行號、建議。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "layer2_type.yaml")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": "many"}})

    assert exc.value.code == _UNPROCESSABLE
    detail = json.loads(exc.value.read())["detail"]
    problem = detail["problems"][0]
    # 結構化的四個要素：檔案（repo 內的來源複本）、行號、欄位、修正建議。
    assert detail["file"] == entry["source"]
    assert (problem["path"], problem["line"]) == ("count", 1)
    assert problem["suggestion"] and "count" in problem["message"]
    assert _get(api, "/api/drafts")["count"] == 0


def test_a_value_that_fits_the_schema_still_saves(api, sources_root):
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "layer2_ok.yaml")

    saved = _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 4}})

    assert [draft["uid"] for draft in saved["drafts"]] == [entry["uid"]]
    _clear_drafts(api)


def test_promoting_rechecks_against_the_schema_as_it_is_now(api, sources_root, repo):
    # 草稿存下之後 schema 被收緊：進版時依此刻的 schema 重驗、整批不進版，目標不動。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "layer2_promote.yaml")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 9}})
    schema_file = pathlib.Path(repo) / entry["schema"]
    schema = json.loads(schema_file.read_text(encoding="utf-8"))
    schema["properties"]["count"]["maximum"] = 5
    schema_file.write_text(json.dumps(schema), encoding="utf-8")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/promote", {})

    assert exc.value.code == _UNPROCESSABLE
    detail = json.loads(exc.value.read())["detail"]
    assert (detail["uid"], detail["problems"][0]["path"]) == (entry["uid"], "count")
    assert detail["file"] == entry["source"]
    assert pathlib.Path(entry["target"]).read_bytes() == b"count: 3\n"
    _clear_drafts(api)


def test_one_draft_failing_at_promotion_leaves_the_other_target_and_the_records_as_they_were(
    api, sources_root, repo
):
    # v0.3.0 檢查點 1「任一份驗證失敗時整批不進版」（#353）：兩份草稿、其中一份的參數在進版時
    # 沒過驗證 → 另一份的目標沒有寫出，也沒有產生任何變更紀錄（HEAD 不動）。上一則只有一份草稿、
    # 只看目標。
    _clear_drafts(api)
    failing = _with_schema(api, sources_root, "layer2_batch_fail.yaml")
    passing = _onboard(api, sources_root, "layer2_batch_pass.yaml", b"speed: 1.5\n")
    _post(api, "/api/drafts", {"uid": passing["uid"], "edits": {"speed": 2.5}})
    _post(api, "/api/drafts", {"uid": failing["uid"], "edits": {"count": 9}})
    schema_file = pathlib.Path(repo) / failing["schema"]
    schema = json.loads(schema_file.read_text(encoding="utf-8"))
    schema["properties"]["count"]["maximum"] = 5
    schema_file.write_text(json.dumps(schema), encoding="utf-8")
    before = _head(repo)

    with pytest.raises(urllib.error.HTTPError):
        _post(api, "/api/promote", {})

    assert (_head(repo), pathlib.Path(passing["target"]).read_bytes()) == (before, b"speed: 1.5\n")
    _clear_drafts(api)


def test_adopting_a_target_that_breaks_the_schema_is_refused(api, sources_root):
    # 「將目標現況納入來源」走完整驗證：現場把整數改成文字，不符 schema → 拒絕並指名欄位。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "layer2_adopt.yaml")
    pathlib.Path(entry["target"]).write_bytes(b"count: many\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})

    assert exc.value.code == _UNPROCESSABLE
    detail = json.loads(exc.value.read())["detail"]
    # 驗的是目標現況，所以「檔案」是目標路徑——要改的是那一份。
    assert (detail["file"], detail["problems"][0]["path"]) == (entry["target"], "count")


def test_adopting_as_a_draft_lists_the_schema_problems_as_warnings(api, sources_root):
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "layer2_adopt_draft.yaml")
    pathlib.Path(entry["target"]).write_bytes(b"count: many\n")

    loaded = _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt_draft"})

    assert [warning["path"] for warning in loaded["warnings"]] == ["count"]
    _clear_drafts(api)


def test_a_broken_schema_file_blocks_saving_and_names_the_file(api, sources_root, repo):
    # schema 檔被改壞：不當成「沒有 schema」放行，回結構化的 500、指名那份檔案（不變式 2／4）。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "layer2_broken.yaml")
    schema_file = pathlib.Path(repo) / entry["schema"]
    schema_file.write_text("{ not json", encoding="utf-8")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 4}})

    assert exc.value.code == _SERVER_ERROR
    detail = json.loads(exc.value.read())["detail"]
    assert detail["file"] == str(schema_file) and "下一步" in detail["message"]
    assert _get(api, "/api/drafts")["count"] == 0


# ── T9：schema 的 multipleOf 照十進位精確判斷（#527）─────────────────────────────────
# 小數的倍數用浮點除法判，0.07 配 0.01、0.3 配 0.1 這類真的是倍數的值被擋；
# 商在 2^52 以上時浮點商一定是整數，照十進位不是倍數的反而放行。
# 真的不是倍數的照舊擋、訊息照舊。每則存完清掉草稿。


def _with_steps(api, sources_root, repo, name, fields):
    """`fields` 是欄位→（舊值的寫法, multipleOf）。依 `name` 的副檔名納管成 yaml 或 json、
    產生 schema 骨架，再就地把每個欄位的 schema 換成 number 加那個倍數。"""
    if name.endswith(".json"):
        text = json.dumps({key: json.loads(old) for key, (old, _) in fields.items()}) + "\n"
        entry = _onboard_as(api, sources_root, name, text.encode(), "json")
        drafted = _post(api, f"/api/configs/{entry['uid']}/schema", {})
        entry = {**entry, "schema": drafted["schema"]}
    else:
        content = "".join(f"{key}: {old}\n" for key, (old, _) in fields.items()).encode()
        entry = _with_schema(api, sources_root, name, content)
    schema_file = pathlib.Path(repo) / entry["schema"]
    schema = json.loads(schema_file.read_text(encoding="utf-8"))
    for key, (_, step) in fields.items():
        schema["properties"][key] = {"type": "number", "multipleOf": step}
    schema_file.write_text(json.dumps(schema), encoding="utf-8")
    return entry


_DECIMAL_STEPS = {"v": ("0.5", 0.01), "w": ("0.5", 0.1)}


@pytest.mark.parametrize(
    "edits",
    [
        {"v": 0.07}, {"w": 0.3}, {"v": 1234567.89}, {"v": 1234567890.12},  # main 上被擋
        {"w": 1.1}, {"v": 1}, {"w": 2},  # 護欄：main 上也存得成
    ],
    ids=str,
)
def test_a_value_that_is_a_decimal_multiple_saves(api, sources_root, repo, edits):
    _clear_drafts(api)
    entry = _with_steps(
        api, sources_root, repo,
        f"multiple_ok_{next(iter(edits.values()))}.yaml", _DECIMAL_STEPS,
    )
    try:
        status, _ = _saved_or_refused(api, entry["uid"], edits)
        saved = [draft["uid"] for draft in _get(api, "/api/drafts")["drafts"]]
        assert (status, saved) == (200, [entry["uid"]])
    finally:
        _clear_drafts(api)


@pytest.mark.parametrize(
    "edits",
    [{"v": 0.075}, {"w": 0.35}, {"w": 1.15}, {"v": 0.070000000001}],
    ids=str,
)
def test_a_value_that_is_not_a_decimal_multiple_is_still_refused(api, sources_root, repo, edits):
    # 護欄：前三個的商離整數約 0.5（擋「一律放行小數」「捨入到倍數的位數」）；
    # 0.070000000001 離整數約 1e-10（擋「以容許誤差判」）。
    _clear_drafts(api)
    entry = _with_steps(
        api, sources_root, repo,
        f"multiple_off_{next(iter(edits.values()))}.yaml", _DECIMAL_STEPS,
    )
    try:
        status, detail = _saved_or_refused(api, entry["uid"], edits)
        said = [problem.get("message", "") for problem in detail.get("problems", [])]
        assert (status, _problem_paths(detail), ["multipleOf 規則" in text for text in said]) == (
            _UNPROCESSABLE, list(edits), [True],
        )
    finally:
        _clear_drafts(api)


@pytest.mark.parametrize(
    ("value", "status"),
    [
        (12345678901234567, _UNPROCESSABLE),  # main 上放行（浮點商剛好是整數）
        (1500000000000000.2, _UNPROCESSABLE),  # 商很大的小數，main 上放行
        (12345678901234566, 200),
        (12345678901234569, 200),  # 讀成雙精度是 …568：擋「先轉 float 再判」
    ],
    ids=str,
)
def test_a_large_quotient_is_judged_in_exact_decimal_too(api, sources_root, repo, value, status):
    # 行為改變（#527 方向 5）：值除以小數倍數的商在 2^52 以上，照十進位不是倍數的修好後會被擋。
    _clear_drafts(api)
    entry = _with_steps(
        api, sources_root, repo, f"multiple_large_{value}.yaml", {"n": ("3", 0.3)},
    )
    try:
        got, detail = _saved_or_refused(api, entry["uid"], {"n": value})
        paths = ["n"] if status == _UNPROCESSABLE else []
        assert (got, _problem_paths(detail)) == (status, paths)
    finally:
        _clear_drafts(api)


@pytest.mark.parametrize(
    "name",
    ["multiple_beyond_double.json", "multiple_beyond_double.yaml"],
    ids=["json", "yaml"],
)
def test_an_integer_beyond_double_is_judged_without_a_server_error(
    api, sources_root, repo, name
):
    # 方向 7（讀碼推論，動工先量）：main 上 `10**309 / 0.1` 丟 OverflowError、
    # 回裸 500（本文是純文字，不解析）。舊值是整數的欄位，才不會在套改動時先被
    # keep_double 轉成 float。照十進位 10**309 ÷ (1/10) = 10**310 是整數，是倍數，存得成。
    # #527 先只用 json：yaml 寫出 310 位數的那一行被換行、留下行尾空白，被第 1 層擋成 422。
    # yaml 版是 #532 修好那個換行後補的。被擋時印出回應本文，條件仍只要求 200。
    _clear_drafts(api)
    entry = _with_steps(api, sources_root, repo, name, {"count": ("3", 0.1)})
    try:
        try:
            _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 10**309}})
            status, said = _OK, ""
        except urllib.error.HTTPError as error:
            status, said = error.code, error.read().decode("utf-8", "replace")
        assert status == _OK, said
    finally:
        _clear_drafts(api)


# ── T9：超出 double 範圍的整數存進 double 欄位，具名拒絕（#530）──────────────────

_BEYOND_DOUBLE_SAID = "超出小數（double）能表示的範圍"
_SHRINK_TO_DOUBLE = "下一步：把值改小到小數（double）能表示的範圍（約 ±1.8e308）以內"


def _raw_saved(api, uid, edits):
    """存草稿，回 (狀態碼, 本文原文)；先取狀態碼、不先解析——main 上是純文字的裸 500。"""
    try:
        _post(api, "/api/drafts", {"uid": uid, "edits": edits})
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    return _OK, ""


def _refused_beyond_double(api, uid, edits, field):
    """存草稿被具名拒絕：422、`problems` 指那個欄位、訊息帶引號的欄位名、說超出範圍與下一步，
    之後 `GET /api/drafts` 沒有這一份。回 (是否都對, 本文原文)，斷言時印出本文。"""
    status, said = _raw_saved(api, uid, edits)
    if status != _UNPROCESSABLE:
        return (status, None), said
    detail = json.loads(said)["detail"]
    message = str(detail.get("message", "")) if isinstance(detail, dict) else str(detail)
    kept = [draft["uid"] for draft in _get(api, "/api/drafts")["drafts"]]
    named = (
        _problem_paths(detail) == [field],
        f"「{field}」" in message,
        _BEYOND_DOUBLE_SAID in message,
        _SHRINK_TO_DOUBLE in message,
        uid not in kept,
    )
    return (status, named), said


_BEYOND_DOUBLE_NAMED = (_UNPROCESSABLE, (True, True, True, True, True))


@pytest.mark.parametrize(
    "case",
    [
        ("beyond_double.yaml", b"v: 0.5\n", "yaml", {"v": 10**309}, "v"),
        ("beyond_double.json", b'{"v": 0.5}\n', "json", {"v": 10**309}, "v"),
        ("beyond_double_list.yaml", b"vs: [0.5]\n", "yaml", {"vs": [10**309]}, "vs"),
        ("beyond_double.toml", b"v = 0.5\n", "toml", {"v": 10**309}, "v"),
        ("beyond_double_negative.yaml", b"v: 0.5\n", "yaml", {"v": -(10**309)}, "v"),
        ("beyond_double_list.json", b'{"vs": [0.5]}\n', "json", {"vs": [10**309]}, "vs"),
    ],
    ids=["yaml", "json", "yaml-list", "toml", "yaml-negative", "json-list"],
)
def test_an_integer_beyond_double_into_a_double_field_is_refused_by_name(
    api, sources_root, case
):
    # #530：現值是小數的欄位，整數要先轉成 float 才寫得出小數點（keep_double）；超出 double
    # 能表示的範圍（約 ±1.8e308）轉不了。main 上 OverflowError → 裸 500（yaml、json、yaml 清單
    # 量過，其餘讀碼推論）。修好後在寫出之前就擋，撞不到 #532 的換行。
    name, content, fmt, edits, field = case
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, content, fmt)
    try:
        got, said = _refused_beyond_double(api, entry["uid"], edits, field)
        assert got == _BEYOND_DOUBLE_NAMED, said
    finally:
        _clear_drafts(api)


@pytest.mark.parametrize(
    ("name", "content", "fmt"),
    [
        ("beyond_double_specified.yaml", b"count: 3\n", "yaml"),
        ("beyond_double_specified.json", b'{"count": 3}\n', "json"),
    ],
    ids=["yaml", "json"],
)
def test_an_integer_beyond_double_into_a_field_specified_as_double_is_refused_by_name(
    api, sources_root, name, content, fmt
):
    # #530：人工指定成 double 的欄位，整數由 as_specified 轉成 float；超出範圍同樣具名拒絕。
    # main 上 yaml 裸 500（量過）；json 讀碼推論相同（as_specified 在套改動之前）。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, content, fmt)
    try:
        _specify(api, entry["uid"], "count", "float")
        got, said = _refused_beyond_double(api, entry["uid"], {"count": 10**309}, "count")
        assert got == _BEYOND_DOUBLE_NAMED, said
    finally:
        _clear_drafts(api)


@pytest.mark.parametrize(
    "case",
    [
        ("double_in_range.yaml", b"v: 0.5\n", False, "v"),
        ("double_in_range_specified.yaml", b"count: 3\n", True, "count"),
    ],
    ids=["double-field", "specified-double"],
)
def test_an_integer_in_double_range_is_still_written_as_a_double(
    api, sources_root, case
):
    # 護欄（#530）：範圍內的整數照舊轉成小數。Python 裡 2 == 2.0，要比型別。
    name, content, specify, field = case
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, content, "yaml")
    try:
        if specify:
            _specify(api, entry["uid"], field, "float")
        status, said = _raw_saved(api, entry["uid"], {field: 2})
        assert status == _OK, said
        written = _get(api, f"/api/configs/{entry['uid']}")["draft_values"][field]
        assert (type(written), written) == (float, 2.0)
    finally:
        _clear_drafts(api)


def test_an_integer_field_does_not_get_the_beyond_double_refusal(api, sources_root):
    # 護欄（#530）：整數欄位不轉 float，不該套這張的錯誤（擋「整數欄位也套」的錯修法）。
    # 狀態碼是 #532 修好 yaml 長值換行後補斷言的（之前是 422「行尾空白」）。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "beyond_double_int.yaml", b"count: 3\n", "yaml")
    try:
        status, detail = _saved_or_refused(api, entry["uid"], {"count": 10**309})
        assert (status, _BEYOND_DOUBLE_SAID in _said(detail)) == (_OK, False), detail
    finally:
        _clear_drafts(api)


# ── T9：yaml 寫出的長值不換行（#532）─────────────────────────────────────
# main 上 ruamel 照預設行寬拆行，冒號後的空白留在行尾，存草稿被第 1 層擋成 422「行尾空白」。

_DIGITS_74 = "1234567890" * 7 + "1234"
_SPACED_60 = " ".join(["ab"] * 60)


def _promoted_and_read(api, entry, edits):
    """存草稿，存成就進版；回 (狀態碼, 目標檔文字, 讀回的值, detail)。

    存不成時不進版，文字與值是 None。"""
    status, detail = _saved_or_refused(api, entry["uid"], edits)
    if status != _OK:
        return status, None, None, detail
    _post(api, "/api/promote", {})
    text = pathlib.Path(entry["target"]).read_text(encoding="utf-8")
    return status, text, _get(api, f"/api/configs/{entry['uid']}")["values"], detail


def _has_trailing_space(text):
    return any(line != line.rstrip(" \t") for line in (text or "").split("\n"))


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("long_int74.yaml", f"count: {_DIGITS_74}\nother: 1\n"),
        ("long_str78.yaml", f"s: {'x' * 78}\nother: 1\n"),
        ("long_str120.yaml", f"note: {'x' * 120}\nother: 1\n"),
        ("long_str1000.yaml", f"note: {'x' * 1000}\nother: 1\n"),
        ("long_spaced.yaml", f"note: {_SPACED_60}\nother: 1\n"),
    ],
    ids=["int74", "str78", "str120", "str1000", "spaced"],
)
def test_a_long_value_that_was_not_changed_stays_as_it_was(api, sources_root, name, content):
    # 只改 `other`：長值那一行和原文逐字相同，只有 `other` 那一行變。
    # str1000 擋「只把寫出行寬調大一點」；spaced 推論 main 上折成兩行、紅在逐字比對。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, content.encode(), "yaml")
    try:
        status, text, _, detail = _promoted_and_read(api, entry, {"other": 2})
        assert (status, text) == (_OK, content.replace("other: 1\n", "other: 2\n")), detail
    finally:
        _clear_drafts(api)


@pytest.mark.parametrize(
    "case",
    [
        ("long_changed_int74.yaml", b"count: 1\n", "count", int(_DIGITS_74)),
        ("long_changed_str78.yaml", b"s: a\n", "s", "x" * 78),
    ],
    ids=["int74", "str78"],
)
def test_a_long_value_that_was_changed_is_written_on_one_line(api, sources_root, case):
    # 改的整數、沒有空白的字串寫成一行、沒有行尾空白，讀回和送的相同。
    name, content, field, value = case
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, content, "yaml")
    try:
        status, text, values, detail = _promoted_and_read(api, entry, {field: value})
        assert (status, text, values) == (_OK, f"{field}: {value}\n", {field: value}), detail
    finally:
        _clear_drafts(api)


def test_a_long_flow_list_is_written_on_one_line(api, sources_root):
    # 原本寫成一行的清單換成 0～39 仍是一行（TEST-PLAN T6）；不寫死排版，只看行數。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "long_flow.yaml", b"xs: [1, 2]\n", "yaml")
    try:
        sent = list(range(40))
        status, text, values, detail = _promoted_and_read(api, entry, {"xs": sent})
        got = (status, len((text or "").splitlines()), _has_trailing_space(text), values)
        assert got == (_OK, 1, False, {"xs": sent}), detail
    finally:
        _clear_drafts(api)


def test_a_long_spaced_string_that_was_changed_saves_and_reads_back(api, sources_root):
    # 護欄（main 上量過是綠）：改的值是有空白的長字串時折不折行是例行選擇，不斷言行數。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "long_changed_spaced.yaml", b"s: a\n", "yaml")
    try:
        sent = " ".join(["ab"] * 40)
        status, text, values, detail = _promoted_and_read(api, entry, {"s": sent})
        got = (status, _has_trailing_space(text), values)
        assert got == (_OK, False, {"s": sent}), detail
    finally:
        _clear_drafts(api)


def test_a_long_block_list_item_is_written_on_one_line(api, sources_root):
    # 護欄（main 上量過是綠，寫出 124 欄單行）。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "long_block_item.yaml", b"ys:\n  - a\n", "yaml")
    try:
        sent = ["x" * 120]
        status, text, values, detail = _promoted_and_read(api, entry, {"ys": sent})
        expected = (_OK, f"ys:\n  - {sent[0]}\n", {"ys": sent})
        assert (status, text, values) == expected, detail
    finally:
        _clear_drafts(api)


@pytest.mark.parametrize(
    "case",
    [
        ("long_s.json", b'{"s": "a"}\n', "json", {"s": "x" * 200}, {"s": "x" * 200}),
        (
            "long_n.json", b'{"n": 1}\n', "json",
            {"n": int("1234567890" * 20)}, {"n": int("1234567890" * 20)},
        ),
        ("long_s.toml", b's = "a"\n', "toml", {"s": "x" * 200}, {"s": "x" * 200}),
        (
            "long_xs.toml", b"xs = [1, 2]\n", "toml",
            {"xs": list(range(40))}, {"xs": list(range(40))},
        ),
        (
            "long_s.ini", b"[main]\ns = a\n", "ini",
            {"main.s": "x" * 200}, {"main": {"s": "x" * 200}},
        ),
    ],
    ids=["json-string", "json-int", "toml-string", "toml-array", "ini"],
)
def test_a_long_value_in_json_toml_or_ini_is_written_on_one_line(api, sources_root, case):
    # 護欄（main 上量過是綠）：原文每個值各一行，換行了行數就變。
    name, content, fmt, edits, read = case
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, content, fmt)
    try:
        status, text, values, detail = _promoted_and_read(api, entry, edits)
        lines = len((text or "").splitlines())
        got = (status, lines, _has_trailing_space(text), values)
        assert got == (_OK, len(content.splitlines()), False, read), detail
    finally:
        _clear_drafts(api)


# ── T9：yaml 改了值以後，沒改的行照原文寫出（#548）─────────────────────────
# main 上整份交給 ruamel 重寫，沒改的行也被改寫
# （run 49083245891 就地起服務那一段量到）。

_KEPT_Y6 = "c: &C { x: 1, y: 2 }\nm:\n  << : *C\n  r: 10\nn: 1\n"
_KEPT_Y7 = "maps:\n- # 明確寫出\n  x: 1\n- # 第二個\n  x: 2\nn: 1\n"
_KEPT_SPELLINGS = {
    "Y1": "a: 0b101\nb: 1_000.5\nc: 2001-12-14\nn: 1\n",
    "Y3": "---\nname: a\nn: 1\n",
    "Y4": "p: { x: 1, y: 2 }\nn: 1\n",
    "Y5": "q: [ 1, 2 ]\nn: 1\n",
    "Y6": _KEPT_Y6,
    "Y7": _KEPT_Y7,
}


@pytest.mark.parametrize("code", list(_KEPT_SPELLINGS))
def test_lines_that_were_not_changed_are_promoted_as_they_were(api, sources_root, code):
    # 只改 `n`：目標檔只差 `n` 那一行。
    content = _KEPT_SPELLINGS[code]
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, f"kept_{code}.yaml", content.encode(), "yaml")
    try:
        status, text, _, detail = _promoted_and_read(api, entry, {"n": 2})
        assert (status, text) == (_OK, content.replace("n: 1\n", "n: 2\n")), detail
    finally:
        _clear_drafts(api)


@pytest.mark.parametrize("code", list(_KEPT_SPELLINGS))
def test_lines_promoted_as_they_were_read_back_the_same_values(api, sources_root, code):
    # 只比值（JSON 裡日期和字串分不出來）。
    # 期望取存草稿前 GET 的值、把 `n` 換成 2，不手寫。
    content = _KEPT_SPELLINGS[code]
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, f"kept_values_{code}.yaml", content.encode(), "yaml")
    try:
        expected = {**_get(api, f"/api/configs/{entry['uid']}")["values"], "n": 2}
        status, _, values, detail = _promoted_and_read(api, entry, {"n": 2})
        assert (status, values) == (_OK, expected), detail
    finally:
        _clear_drafts(api)


# ── T9：toml 一行寫法的陣列在最前面加元素（#549）──────────────────────────────
# main 上新元素和原本第一格之間沒有空白（`xs = [0,1, 2]`），其他行照原文。

_FRONT_TOML = "# 標題\nname = \"a\"   # 行內註解\nxs = [1, 2]\n\n[t]\nk = 'v'\n"


def test_an_element_added_at_the_front_of_a_toml_array_keeps_the_separator_after_promotion(
    api, sources_root
):
    # 第 3 行的新元素後面照原陣列的分隔寫，其他 5 行和原文逐字相同，讀回和送的相同。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "front_added.toml", _FRONT_TOML.encode(), "toml")
    try:
        status, text, values, detail = _promoted_and_read(api, entry, {"xs": [0, 1, 2]})
        expected = (_OK, _FRONT_TOML.replace("xs = [1, 2]", "xs = [0, 1, 2]"), [0, 1, 2])
        assert (status, text, (values or {}).get("xs")) == expected, detail
    finally:
        _clear_drafts(api)


# ── T9：退版時 schema 跟著回到那一版（#39 的定案，ADR-00000021）────────────────


def test_reverting_to_a_version_from_before_the_schema_removes_the_schema(api, sources_root):
    # 那一版當時還沒有 schema：退回去之後這份就沒有 schema。版本內容端點先說會這樣（確認框要用）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "revert_schema_gone.yaml", b"count: 3\n")
    imported = _history(api, entry["uid"], "import")[0]["sha"]
    _promote_value(api, entry["uid"], "count", 4)
    _post(api, f"/api/configs/{entry['uid']}/schema", {})
    before = _get(api, f"/api/configs/{entry['uid']}/history/{imported}")

    reverted = _post(api, f"/api/configs/{entry['uid']}/revert", {"version": imported})

    assert (before["schema_effect"], reverted["schema_effect"]) == ("remove", "remove")
    assert _get(api, f"/api/configs/{entry['uid']}")["schema"] is None
    # 沒有 schema 了，原本會被擋的值（整數欄位填文字）現在只過第 1 層。
    saved = _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": "many"}})
    assert [draft["uid"] for draft in saved["drafts"]] == [entry["uid"]]
    _clear_drafts(api)


def test_reverting_restores_the_schema_of_that_version_not_todays(api, sources_root, repo):
    # 開發者後來收緊了 schema（上限 5）；退回收緊之前的版本，schema 也回到當時——不拿今天的擋舊內容。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "revert_schema_back.yaml", b"count: 9\n")
    _promote_value(api, entry["uid"], "count", 8)
    older = _history(api, entry["uid"])[0]["sha"]
    schema_file = pathlib.Path(repo) / entry["schema"]
    schema = json.loads(schema_file.read_text(encoding="utf-8"))
    schema["properties"]["count"]["maximum"] = 5
    schema_file.write_text(json.dumps(schema), encoding="utf-8")
    subprocess.run(["git", "-C", repo, "add", "--", entry["schema"]], check=True)
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=dev", "-c", "user.email=d@e.x", "commit", "-q",
         "-m", f"meta({entry['uid']}): 收緊 count 的上限"],
        check=True,
    )
    _promote_value(api, entry["uid"], "count", 4)

    reverted = _post(api, f"/api/configs/{entry['uid']}/revert", {"version": older})

    assert reverted["schema_effect"] == "restore"
    restored = json.loads(schema_file.read_text(encoding="utf-8"))
    assert "maximum" not in restored["properties"]["count"]
    # 8 超過今天的上限 5，照樣退得回去。
    assert pathlib.Path(entry["target"]).read_bytes() == b"count: 8\n"


def test_a_revert_that_does_not_touch_the_schema_says_so(api, sources_root):
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "revert_schema_same.yaml", b"count: 3\n")
    _promote_value(api, entry["uid"], "count", 4)
    older = _history(api, entry["uid"])[0]["sha"]
    _promote_value(api, entry["uid"], "count", 5)

    reverted = _post(api, f"/api/configs/{entry['uid']}/revert", {"version": older})

    assert reverted["schema_effect"] is None
    assert _get(api, f"/api/configs/{entry['uid']}")["schema"] == entry["schema"]


# ── T9：單筆內容帶 schema 的欄位提示（constraints，#40）────────────────────────


def test_the_detail_carries_the_schema_hints_for_each_field(api, sources_root, repo):
    # 欄位表據此設輸入框的範圍與選項。只鎖型別的骨架沒有東西要提示；收緊之後才有。
    entry = _with_schema(api, sources_root, "hints.yaml")
    assert _get(api, f"/api/configs/{entry['uid']}")["constraints"] == {}
    schema_file = pathlib.Path(repo) / entry["schema"]
    schema = json.loads(schema_file.read_text(encoding="utf-8"))
    schema["properties"]["count"].update({"minimum": 1, "maximum": 5, "description": "重試次數"})
    schema_file.write_text(json.dumps(schema), encoding="utf-8")

    detail = _get(api, f"/api/configs/{entry['uid']}")

    assert detail["constraints"] == {
        "count": {"minimum": 1, "maximum": 5, "description": "重試次數"}
    }
    assert detail["schema_error"] is None


def test_the_detail_carries_the_string_length_hints_of_a_field(api, sources_root, repo):
    # F6（人工驗收 U34）：字串的長度限制也帶給介面——清空不能空白的欄位才能在輸入當下就標示。
    entry = _with_schema(api, sources_root, "hints_length.yaml", b"name: amr01\n")
    schema_file = pathlib.Path(repo) / entry["schema"]
    schema = json.loads(schema_file.read_text(encoding="utf-8"))
    schema["properties"]["name"].update({"minLength": 1, "maxLength": 20})
    schema_file.write_text(json.dumps(schema), encoding="utf-8")

    detail = _get(api, f"/api/configs/{entry['uid']}")

    assert detail["constraints"] == {"name": {"minLength": 1, "maxLength": 20}}


def test_a_broken_schema_still_shows_the_values_and_says_what_is_wrong(api, sources_root, repo):
    # schema 壞了不讓整份內容跟著讀不到——值要看得到才能退版或解除納管；錯誤以文字帶回。
    entry = _with_schema(api, sources_root, "hints_broken.yaml")
    (pathlib.Path(repo) / entry["schema"]).write_text("{ not json", encoding="utf-8")

    detail = _get(api, f"/api/configs/{entry['uid']}")

    assert detail["values"] == {"count": 3}
    assert detail["constraints"] == {}
    assert entry["schema"] in detail["schema_error"] and "下一步" in detail["schema_error"]


# ── T9：schema 裡指向外部的 `$ref` 在 schema 檢查時就擋，不連網、不讀檔（#525）──────
# 驗證時能用的只有那一份 schema 本身（需求檔 §3.3.5、§2.2）。遠端的參照由測試自己起的伺服器
# 回應、記下每個請求；伺服器的對照那 1 個之外，整則不該再收到任何請求。

_NUM = {"type": "integer", "maximum": 1}


@contextlib.contextmanager
def _ref_server():
    """回 (位址, 收到的請求路徑)；`/num.json` 與 `/s/num.json` 回 `_NUM`，其他 404。

    在自己的執行緒回應，收到請求先記下再回應——回應送出時那一筆一定已經記了。進來先從
    測試自己連一次，確定記得到。"""
    hits = []
    body = json.dumps(_NUM).encode("utf-8")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            found = self.path in ("/num.json", "/s/num.json")
            self.send_response(_OK if found else _NOT_FOUND)
            self.send_header("content-type", "application/json")
            self.end_headers()
            if found:
                self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base}/num.json", timeout=_TIMEOUT) as reply:
            reply.read()
        assert hits == ["/num.json"], f"對照的那一次沒有記到：{hits}"
        yield base, hits
    finally:
        server.shutdown()
        server.server_close()


def _count_is(node, top=None):
    """把骨架裡 `count` 的 schema 換成 `node`；`top` 另加在頂層（`$id`、`$defs`）。"""

    def change(schema):
        return {**schema, **(top or {}), "properties": {**schema["properties"], "count": node}}

    return change


@contextlib.contextmanager
def _swapped_schema(api, repo, entry, change):
    """就地把設定庫裡的 schema 檔換成 `change(骨架)`；結束時清草稿、寫回原本的位元組、解除納管。"""
    schema_file = pathlib.Path(repo) / entry["schema"]
    original = schema_file.read_bytes()
    schema_file.write_text(json.dumps(change(json.loads(original))), encoding="utf-8")
    try:
        yield schema_file
    finally:
        _clear_drafts(api)
        schema_file.write_bytes(original)
        _send(api, "DELETE", f"/api/configs/{entry['uid']}")


def _answer(call):
    """呼叫一次端點，回 (狀態碼, 回應或 detail)；不是 JSON 的錯誤本文照原文回。"""
    try:
        return _OK, call()
    except urllib.error.HTTPError as error:
        text = error.read().decode("utf-8")
        try:
            return error.code, json.loads(text).get("detail", text)
        except ValueError:
            return error.code, text


def _save_count(api, uid, value):
    return _answer(lambda: _post(api, "/api/drafts", {"uid": uid, "edits": {"count": value}}))


def _names_ref(text, ref, where="count"):
    """訊息指出那個參照：它的值、在 schema 裡的位置、下一步（放進同一份 schema 的 `$defs`）。"""
    # 比「#/$defs/」不比「$defs」：參照放在 `$defs` 底下時，位置本身就含「$defs」。
    wanted = (ref, where, "#/$defs/", "下一步：")
    return isinstance(text, str) and all(part in text for part in wanted)


def _refused_naming(outcome, schema_file, ref, where="count"):
    """(狀態碼, 是不是結構化的 `{message, file}`、file 是那份 schema、message 指出那個參照)。"""
    status, detail = outcome
    named = (
        isinstance(detail, dict)
        and detail.get("file") == str(schema_file)
        and _names_ref(detail.get("message"), ref, where)
    )
    return status, named


def test_a_remote_ref_is_refused_at_the_schema_check_and_never_fetched(api, sources_root, repo):
    # 修之前：GET 的 schema_error 是 null，存 5 被抓回來的上限 1 擋成 422、存 1 通過（量過）。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_remote.yaml")
    uid = entry["uid"]
    with _ref_server() as (base, hits):
        ref = f"{base}/num.json"
        with _swapped_schema(api, repo, entry, _count_is({"$ref": ref})) as schema_file:
            error = _get(api, f"/api/configs/{uid}")["schema_error"]
            saves = [_save_count(api, uid, value) for value in (5, 1)]
            drafted = uid in _draft_uids(api)

    assert (
        _names_ref(error, ref),
        [_refused_naming(saved, schema_file, ref) for saved in saves],
        drafted,
        len(hits),
    ) == (True, [(_SERVER_ERROR, True), (_SERVER_ERROR, True)], False, 1)


def test_with_a_draft_neither_the_detail_nor_promotion_fetches_a_remote_ref(
    api, sources_root, repo
):
    # 草稿是在骨架 schema 時存的，之後 schema 才換成遠端參照。有草稿時 GET 會跑驗證：這裡只看
    # 它不抓，狀態碼與本文不在這張（#525「限定」）。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_remote_draft.yaml")
    uid = entry["uid"]
    _post(api, "/api/drafts", {"uid": uid, "edits": {"count": 1}})
    with _ref_server() as (base, hits):
        ref = f"{base}/num.json"
        with _swapped_schema(api, repo, entry, _count_is({"$ref": ref})) as schema_file:
            _answer(lambda: _get(api, f"/api/configs/{uid}"))
            on_detail = len(hits) - 1
            promoted = _answer(lambda: _post(api, "/api/promote", {}))
            kept = uid in _draft_uids(api)
            target = pathlib.Path(entry["target"]).read_bytes()

    assert (
        on_detail, _refused_naming(promoted, schema_file, ref), kept, target, len(hits)
    ) == (0, (_SERVER_ERROR, True), True, b"count: 3\n", 1)


def test_specifying_a_type_does_not_fetch_a_remote_ref(api, sources_root, repo):
    # 內容要有 `name`：沒有的話指定型別在檢查之前就回 422，走不到驗證。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_remote_type.yaml", b"count: 3\nname: a\n")
    with _ref_server() as (base, hits):
        ref = f"{base}/num.json"
        change = _count_is({"$ref": ref})

        def with_name(schema):
            changed = change(schema)
            return {**changed, "properties": {**changed["properties"], "name": {"type": "string"}}}

        with _swapped_schema(api, repo, entry, with_name) as schema_file:
            specified = _answer(lambda: _specify(api, entry["uid"], "name", "string"))

    assert (_refused_naming(specified, schema_file, ref), len(hits)) == ((_SERVER_ERROR, True), 1)


@pytest.mark.parametrize("action", ["adopt", "adopt_draft"])
def test_adopting_the_target_does_not_fetch_a_remote_ref(api, sources_root, repo, action):
    # 目標在介面外改成 1（偏離），再把 schema 換成遠端參照。來源複本、目標都不動，也不載入草稿。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, f"ref_remote_{action}.yaml")
    target = pathlib.Path(entry["target"])
    target.write_bytes(b"count: 1\n")
    source = pathlib.Path(repo) / entry["source"]
    before = source.read_bytes()
    with _ref_server() as (base, hits):
        ref = f"{base}/num.json"
        with _swapped_schema(api, repo, entry, _count_is({"$ref": ref})) as schema_file:
            path = f"/api/configs/{entry['uid']}/resolve"
            adopted = _answer(lambda: _post(api, path, {"action": action}))
            after = (source.read_bytes(), target.read_bytes(), entry["uid"] in _draft_uids(api))

    assert (_refused_naming(adopted, schema_file, ref), after, len(hits)) == (
        (_SERVER_ERROR, True), (before, b"count: 1\n", False), 1
    )


# 其他指向外部的寫法：(換 schema 的方式, 訊息裡要有的值, 位置)。`file` 是本機暫存檔的 file: URI。
_EXTERNAL = {
    "file": lambda base, file: (_count_is({"$ref": file}), file, "count"),
    "relative": lambda base, file: (_count_is({"$ref": "num.json"}), "num.json", "count"),
    "dynamic": lambda base, file: (
        _count_is({"$dynamicRef": f"{base}/num.json"}), f"{base}/num.json", "count"
    ),
    # 頂層 `$id` 讓相對的 `num.json` 解析成 `<伺服器>/s/num.json`：看解析後的 URI，不看寫法。
    "id-relative": lambda base, file: (
        _count_is({"$ref": "num.json"}, {"$id": f"{base}/s/"}), "num.json", "count"
    ),
    # 沒有被任何欄位用到、驗證時不會去抓的也擋（方向 1 不分會不會抓）。
    "unused-defs": lambda base, file: (
        _count_is({"type": "integer"}, {"$defs": {"remote_num": {"$ref": f"{base}/num.json"}}}),
        f"{base}/num.json",
        "remote_num",
    ),
}


@pytest.mark.parametrize("case", list(_EXTERNAL))
def test_other_external_refs_are_refused_the_same_way(api, sources_root, repo, tmp_path, case):
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, f"ref_external_{case}.yaml")
    num = tmp_path / "num.json"
    num.write_text(json.dumps(_NUM), encoding="utf-8")
    with _ref_server() as (base, hits):
        change, ref, where = _EXTERNAL[case](base, num.as_uri())
        with _swapped_schema(api, repo, entry, change) as schema_file:
            error = _get(api, f"/api/configs/{entry['uid']}")["schema_error"]
            saved = _save_count(api, entry["uid"], 5)

    assert (
        _names_ref(error, ref, where), _refused_naming(saved, schema_file, ref, where), len(hits)
    ) == (True, (_SERVER_ERROR, True), 1)


# 同一份 schema 文件裡就解得到的參照照舊可用（方向 3）：(換 schema 的方式)。伺服器沒有
# `/n.json`、`/s/n.json` 這兩個路徑，有人去抓就會記到。
_INTERNAL = {
    "pointer": lambda base: _count_is({"$ref": "#/$defs/n"}, {"$defs": {"n": _NUM}}),
    "anchor": lambda base: _count_is({"$ref": "#n"}, {"$defs": {"n": {**_NUM, "$anchor": "n"}}}),
    "embedded-id": lambda base: _count_is(
        {"$ref": f"{base}/n.json"}, {"$defs": {"n": {**_NUM, "$id": f"{base}/n.json"}}}
    ),
    "relative-id": lambda base: _count_is(
        {"$ref": "n.json"}, {"$id": f"{base}/s/", "$defs": {"n": {**_NUM, "$id": "n.json"}}}
    ),
}


@pytest.mark.parametrize("case", list(_INTERNAL))
def test_refs_that_resolve_inside_the_same_schema_still_work(api, sources_root, repo, case):
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, f"ref_internal_{case}.yaml")
    with (
        _ref_server() as (base, hits),
        _swapped_schema(api, repo, entry, _INTERNAL[case](base)),
    ):
        error = _get(api, f"/api/configs/{entry['uid']}")["schema_error"]
        over, within = (_save_count(api, entry["uid"], value) for value in (5, 1))

    assert (
        error,
        (over[0], "大於上限 1" in json.dumps(over[1], ensure_ascii=False)),
        within[0],
        len(hits),
    ) == (None, (_UNPROCESSABLE, True), _OK, 1)


# ── T9：schema 裡指不到的內部 `$ref` 在 schema 檢查時就擋，具名說出是哪一個（#526）──────
# 斷掉的參照就是壞的 schema（不變式 2）：`schema_error` 說出來，存草稿、指定型別、進版、將現況
# 納入來源回結構化的 500，不回本文只有 `Internal Server Error` 的 500（§0.4）。位置比「properties／
# count」這段路徑：referencing 的錯誤訊息本來就帶出整份 schema（含 'count' 與那個值）。

_COUNT_PATH = "properties／count"
_MISSING = "#/$defs/missing"
_COUNT_AND_NAME = b"count: 3\nname: a\n"
_BARE_500 = "Internal Server Error"


def _names_nowhere(text, ref, where=_COUNT_PATH):
    """訊息指出那個指不到的參照：它的值、在 schema 裡的位置、下一步（補上或刪掉它）。"""
    # 比「或刪掉這個參照」不只比「下一步：」：讀不出來的 schema 包裝時固定接一句「下一步：」。
    wanted = (ref, where, "或刪掉這個參照", "下一步：")
    return isinstance(text, str) and all(part in text for part in wanted)


def _refused_nowhere(outcome, schema_file, ref, where=_COUNT_PATH):
    """(狀態碼, 是不是結構化的 `{message, file}`、file 是那份 schema、message 指出那個參照)。"""
    status, detail = outcome
    named = (
        isinstance(detail, dict)
        and detail.get("file") == str(schema_file)
        and _names_nowhere(detail.get("message"), ref, where)
    )
    return status, named


def test_a_ref_to_nowhere_is_named_at_the_schema_check_and_saving_is_refused(
    api, sources_root, repo
):
    # 修之前（量過）：`schema_error` 是 null，存草稿回本文只有 Internal Server Error 的 500。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_nowhere.yaml", _COUNT_AND_NAME)
    uid = entry["uid"]
    with _swapped_schema(api, repo, entry, _count_is({"$ref": _MISSING})) as schema_file:
        error = _get(api, f"/api/configs/{uid}")["schema_error"]
        saved = _save_count(api, uid, 4)
        drafted = uid in _draft_uids(api)

    assert (
        _names_nowhere(error, _MISSING), _refused_nowhere(saved, schema_file, _MISSING), drafted
    ) == (True, (_SERVER_ERROR, True), False)


def test_specifying_a_type_names_a_ref_to_nowhere(api, sources_root, repo):
    # 修之前（量過）：本文只有 Internal Server Error 的 500。設定庫的 schema 檔不動。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_nowhere_type.yaml", _COUNT_AND_NAME)
    with _swapped_schema(api, repo, entry, _count_is({"$ref": _MISSING})) as schema_file:
        before = schema_file.read_bytes()
        specified = _answer(lambda: _specify(api, entry["uid"], "name", "string"))
        after = schema_file.read_bytes()

    assert (_refused_nowhere(specified, schema_file, _MISSING), after) == (
        (_SERVER_ERROR, True), before
    )


def test_promoting_names_a_ref_to_nowhere_and_keeps_the_draft(api, sources_root, repo):
    # 草稿是在骨架 schema 時存的，之後 schema 才換成指不到的參照。草稿還在、目標不變。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_nowhere_promote.yaml", _COUNT_AND_NAME)
    uid = entry["uid"]
    _post(api, "/api/drafts", {"uid": uid, "edits": {"count": 4}})
    with _swapped_schema(api, repo, entry, _count_is({"$ref": _MISSING})) as schema_file:
        promoted = _answer(lambda: _post(api, "/api/promote", {}))
        kept = uid in _draft_uids(api)
        target = pathlib.Path(entry["target"]).read_bytes()

    assert (_refused_nowhere(promoted, schema_file, _MISSING), kept, target) == (
        (_SERVER_ERROR, True), True, _COUNT_AND_NAME
    )


def test_with_a_draft_the_detail_is_not_a_bare_500_for_a_ref_to_nowhere(
    api, sources_root, repo
):
    # 只斷言不是本文只有 Internal Server Error 的 500；狀態碼與本文內容不在這張（#526「限定」）。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_nowhere_draft.yaml", _COUNT_AND_NAME)
    uid = entry["uid"]
    _post(api, "/api/drafts", {"uid": uid, "edits": {"count": 4}})
    with _swapped_schema(api, repo, entry, _count_is({"$ref": _MISSING})):
        _status, detail = _answer(lambda: _get(api, f"/api/configs/{uid}"))

    assert detail != _BARE_500


@pytest.mark.parametrize("action", ["adopt", "adopt_draft"])
def test_adopting_names_a_ref_to_nowhere(api, sources_root, repo, action):
    # 目標在介面外改成 count: 5（偏離），再換 schema。來源複本、目標都不動，也不載入草稿。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, f"ref_nowhere_{action}.yaml", _COUNT_AND_NAME)
    target = pathlib.Path(entry["target"])
    target.write_bytes(b"count: 5\nname: a\n")
    source = pathlib.Path(repo) / entry["source"]
    before = source.read_bytes()
    with _swapped_schema(api, repo, entry, _count_is({"$ref": _MISSING})) as schema_file:
        path = f"/api/configs/{entry['uid']}/resolve"
        adopted = _answer(lambda: _post(api, path, {"action": action}))
        after = (source.read_bytes(), target.read_bytes(), entry["uid"] in _draft_uids(api))

    assert (_refused_nowhere(adopted, schema_file, _MISSING), after) == (
        (_SERVER_ERROR, True), (before, b"count: 5\nname: a\n", False)
    )


# 其他指不到的寫法：(換 schema 的方式, 訊息裡要有的值, 位置)。
_NOWHERE = {
    "anchor": (_count_is({"$ref": "#foo"}), "#foo", _COUNT_PATH),
    # 鍵照字面就叫 `x~0y`／`x~1y`：解開跳脫後是 `x~y`／`x/y`，指不到。
    "escaped-tilde": (
        _count_is({"$ref": "#/$defs/x~0y"}, {"$defs": {"x~0y": {"type": "integer"}}}),
        "#/$defs/x~0y",
        _COUNT_PATH,
    ),
    "escaped-slash": (
        _count_is({"$ref": "#/$defs/x~1y"}, {"$defs": {"x~1y": {"type": "integer"}}}),
        "#/$defs/x~1y",
        _COUNT_PATH,
    ),
    # 走進字串：referencing 丟 ValueError；走進數字：丟 TypeError（都不是參照錯誤）。
    "into-string": (_count_is({"$ref": "#/type/x"}), "#/type/x", _COUNT_PATH),
    "into-number": (
        _count_is({"type": "integer", "minimum": 0, "$ref": "#/properties/count/minimum/x"}),
        "#/properties/count/minimum/x",
        _COUNT_PATH,
    ),
    "dynamic": (_count_is({"$dynamicRef": "#missing"}), "#missing", _COUNT_PATH),
    # 等於嵌入 `$id` 的 URI 屬於同一份文件（#525 的界線），片段指不到。
    "embedded-id-fragment": (
        _count_is(
            {"$ref": "https://example.com/n.json#/missing"},
            {"$defs": {"n": {"$id": "https://example.com/n.json", "type": "integer"}}},
        ),
        "https://example.com/n.json#/missing",
        _COUNT_PATH,
    ),
    # 沒有被任何欄位用到、驗證時走不到的也擋（修之前存得成）。
    "unused-defs": (
        _count_is({"type": "integer"}, {"$defs": {"broken": {"$ref": _MISSING}}}),
        _MISSING,
        "$defs／broken",
    ),
}


@pytest.mark.parametrize("case", list(_NOWHERE))
def test_other_refs_to_nowhere_are_named_the_same_way(api, sources_root, repo, case):
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, f"ref_nowhere_{case}.yaml", _COUNT_AND_NAME)
    change, ref, where = _NOWHERE[case]
    with _swapped_schema(api, repo, entry, change) as schema_file:
        error = _get(api, f"/api/configs/{entry['uid']}")["schema_error"]
        saved = _save_count(api, entry["uid"], 4)

    assert (
        _names_nowhere(error, ref, where), _refused_nowhere(saved, schema_file, ref, where)
    ) == (True, (_SERVER_ERROR, True))


# 外部抓不到的（檔不在、本機埠沒人聽）：#525 先合併，同一則輸入在 schema 檢查就擋、不去抓，
# 驗 #525 的具名錯誤（#526「限定」：A 先合併時當護欄）。
_UNRETRIEVABLE = {
    "file-missing": lambda tmp: (tmp / "missing.json").as_uri(),
    "port-9": lambda tmp: "http://127.0.0.1:9/num.json",
}


@pytest.mark.parametrize("case", list(_UNRETRIEVABLE))
def test_an_unretrievable_external_ref_is_refused_by_the_external_check(
    api, sources_root, repo, tmp_path, case
):
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, f"ref_unretrievable_{case}.yaml")
    ref = _UNRETRIEVABLE[case](tmp_path)
    with _swapped_schema(api, repo, entry, _count_is({"$ref": ref})) as schema_file:
        saved = _save_count(api, entry["uid"], 5)

    assert _refused_naming(saved, schema_file, ref) == (_SERVER_ERROR, True)


# ── T9：schema 的參照在同一個值上繞成迴圈時，schema 檢查就擋、具名說出迴圈（#528）──────
# 修之前 schema 檢查放行，驗證時一路遞迴到 RecursionError：存草稿、進版是本文只有
# `Internal Server Error` 的 500，有草稿的 `GET` 與指定型別說成「來源複本讀不到」（量過）。
# 回應一律經 `_answer` 取狀態碼與本文、不先解析：純文字本文照原文回，修之前紅在斷言。
# 「打斷這個迴圈」要比：讀不出來的 schema 包裝時固定接一句「下一步：」，只比它擋不下錯修法。

_DEFS_A, _DEFS_B = "#/$defs/a", "#/$defs/b"
_SOURCE_UNREADABLE = "來源複本讀不到或解析不了"


def _ref_loop(**defs):
    """`count` 指向 `#/$defs/a`，`$defs` 放 `defs`；`name` 照骨架。"""
    return _count_is({"$ref": _DEFS_A}, {"$defs": defs})


# 「現象」那一份：a→b→a。
_MUTUAL_LOOP = _ref_loop(a={"$ref": _DEFS_B}, b={"$ref": _DEFS_A})


def _names_loop(text, refs=(_DEFS_A, _DEFS_B)):
    """訊息指出那個迴圈：迴圈上每個參照的值、下一步（打斷這個迴圈）。"""
    wanted = (*refs, "打斷這個迴圈", "下一步：")
    return isinstance(text, str) and all(part in text for part in wanted)


def _refused_loop(outcome, schema_file, refs=(_DEFS_A, _DEFS_B)):
    """(狀態碼, 是不是結構化的 `{message, file}`、file 是那份 schema、message 指出那個迴圈)。"""
    status, detail = outcome
    named = (
        isinstance(detail, dict)
        and detail.get("file") == str(schema_file)
        and _names_loop(detail.get("message"), refs)
    )
    return status, named


def test_a_ref_loop_is_named_in_the_schema_error_and_the_values_still_show(
    api, sources_root, repo
):
    # 修之前（量過）：`schema_error` 是 null，值照回。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_loop_get.yaml", _COUNT_AND_NAME)
    with _swapped_schema(api, repo, entry, _MUTUAL_LOOP):
        detail = _get(api, f"/api/configs/{entry['uid']}")

    assert (_names_loop(detail["schema_error"]), detail["values"]) == (
        True, {"count": 3, "name": "a"}
    )


def test_saving_under_a_ref_loop_is_refused_naming_the_loop(api, sources_root, repo):
    # 修之前（量過）：本文只有 Internal Server Error 的 500。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_loop_save.yaml", _COUNT_AND_NAME)
    uid = entry["uid"]
    with _swapped_schema(api, repo, entry, _MUTUAL_LOOP) as schema_file:
        saved = _save_count(api, uid, 5)
        drafted = uid in _draft_uids(api)

    assert (_refused_loop(saved, schema_file), drafted) == ((_SERVER_ERROR, True), False)


def test_promoting_under_a_ref_loop_names_it_and_keeps_the_draft(api, sources_root, repo):
    # 草稿是在骨架 schema 時存的，之後 schema 才換成迴圈。修之前（量過）：本文只有
    # Internal Server Error 的 500。草稿還在、目標不變。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_loop_promote.yaml", _COUNT_AND_NAME)
    uid = entry["uid"]
    _post(api, "/api/drafts", {"uid": uid, "edits": {"count": 4}})
    with _swapped_schema(api, repo, entry, _MUTUAL_LOOP) as schema_file:
        promoted = _answer(lambda: _post(api, "/api/promote", {}))
        kept = uid in _draft_uids(api)
        target = pathlib.Path(entry["target"]).read_bytes()

    assert (_refused_loop(promoted, schema_file), kept, target) == (
        (_SERVER_ERROR, True), True, _COUNT_AND_NAME
    )


def test_specifying_a_type_under_a_ref_loop_names_the_loop_not_the_source(
    api, sources_root, repo
):
    # 修之前（量過）：500，字串 detail 說成「來源複本讀不到或解析不了」。設定庫的 schema 檔不動。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_loop_type.yaml", _COUNT_AND_NAME)
    with _swapped_schema(api, repo, entry, _MUTUAL_LOOP) as schema_file:
        before = schema_file.read_bytes()
        specified = _answer(lambda: _specify(api, entry["uid"], "name", "string"))
        after = schema_file.read_bytes()

    blames_source = _SOURCE_UNREADABLE in json.dumps(specified[1], ensure_ascii=False)
    assert (_refused_loop(specified, schema_file), blames_source, after) == (
        (_SERVER_ERROR, True), False, before
    )


def test_with_a_draft_a_ref_loop_is_not_a_bare_500_nor_blamed_on_the_source(
    api, sources_root, repo
):
    # 只斷言不是本文只有 Internal Server Error 的 500、不說成來源複本；狀態碼與其餘內容不在這張
    # （#528「限定」）。修之前（量過）：500，說成「來源複本讀不到或解析不了」。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "ref_loop_draft.yaml", _COUNT_AND_NAME)
    uid = entry["uid"]
    _post(api, "/api/drafts", {"uid": uid, "edits": {"count": 4}})
    with _swapped_schema(api, repo, entry, _MUTUAL_LOOP):
        _status, detail = _answer(lambda: _get(api, f"/api/configs/{uid}"))

    blames_source = _SOURCE_UNREADABLE in json.dumps(detail, ensure_ascii=False)
    assert (detail != _BARE_500, blames_source) == (True, False)


@pytest.mark.parametrize("action", ["adopt", "adopt_draft"])
def test_adopting_under_a_ref_loop_names_the_loop(api, sources_root, repo, action):
    # 目標在介面外改成 count: 5（偏離），再換 schema。來源複本、目標都不動，也不載入草稿。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, f"ref_loop_{action}.yaml", _COUNT_AND_NAME)
    target = pathlib.Path(entry["target"])
    target.write_bytes(b"count: 5\nname: a\n")
    source = pathlib.Path(repo) / entry["source"]
    before = source.read_bytes()
    with _swapped_schema(api, repo, entry, _MUTUAL_LOOP) as schema_file:
        path = f"/api/configs/{entry['uid']}/resolve"
        adopted = _answer(lambda: _post(api, path, {"action": action}))
        after = (source.read_bytes(), target.read_bytes(), entry["uid"] in _draft_uids(api))

    assert (_refused_loop(adopted, schema_file), after) == (
        (_SERVER_ERROR, True), (before, b"count: 5\nname: a\n", False)
    )


# 其他繞成迴圈的寫法：(換 schema 的方式, 迴圈上每個參照的值)。
_OTHER_LOOPS = {
    "self": (_ref_loop(a={"$ref": _DEFS_A}), (_DEFS_A,)),
    "three": (
        _ref_loop(a={"$ref": _DEFS_B}, b={"$ref": "#/$defs/c"}, c={"$ref": _DEFS_A}),
        (_DEFS_A, _DEFS_B, "#/$defs/c"),
    ),
    # 迴圈上的 schema 另帶關鍵字也擋。
    "with-type": (
        _ref_loop(a={"$ref": _DEFS_B, "type": "integer"}, b={"$ref": _DEFS_A}),
        (_DEFS_A, _DEFS_B),
    ),
    "all-of": (
        _ref_loop(a={"allOf": [{"$ref": _DEFS_B}]}, b={"$ref": _DEFS_A}), (_DEFS_A, _DEFS_B)
    ),
    # 沒有被任何欄位用到、驗證時走不到的也擋（修之前存得成）。
    "unused-defs": (
        _count_is(
            {"type": "integer"}, {"$defs": {"a": {"$ref": _DEFS_B}, "b": {"$ref": _DEFS_A}}}
        ),
        (_DEFS_A, _DEFS_B),
    ),
    # 經 `$dynamicRef` 繞回：只看 `$ref` 的偵測會漏。
    "dynamic": (_ref_loop(a={"$dynamicAnchor": "a", "$dynamicRef": "#a"}), ("#a",)),
}


@pytest.mark.parametrize("case", list(_OTHER_LOOPS))
def test_other_ref_loops_are_named_the_same_way(api, sources_root, repo, case):
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, f"ref_loop_{case}.yaml", _COUNT_AND_NAME)
    change, refs = _OTHER_LOOPS[case]
    with _swapped_schema(api, repo, entry, change) as schema_file:
        error = _get(api, f"/api/configs/{entry['uid']}")["schema_error"]
        saved = _save_count(api, entry["uid"], 5)

    assert (_names_loop(error, refs), _refused_loop(saved, schema_file, refs)) == (
        True, (_SERVER_ERROR, True)
    )


def _tree_is(schema):
    """`tree` 是樹狀結構：每個節點的 `children` 是節點的清單，經 `items` 往下一層再繞回來。"""
    node = {
        "type": "object",
        "properties": {"children": {"type": "array", "items": {"$ref": "#/$defs/node"}}},
    }
    return {
        **schema,
        "$defs": {"node": node},
        "properties": {**schema["properties"], "tree": {"$ref": "#/$defs/node"}},
    }


def test_a_tree_shaped_recursive_schema_still_checks_values(api, sources_root, repo):
    # 護欄：至少一步往下一層的遞迴是合法的，照舊可用。
    _clear_drafts(api)
    content = b"count: 3\nname: a\ntree:\n  children:\n  - children: []\n"
    entry = _with_schema(api, sources_root, "ref_loop_tree.yaml", content)
    uid = entry["uid"]
    deeper = {"children": [{"children": [{"children": []}]}]}
    with _swapped_schema(api, repo, entry, _tree_is):
        error = _get(api, f"/api/configs/{uid}")["schema_error"]
        saved = _answer(
            lambda: _post(api, "/api/drafts", {"uid": uid, "edits": {"tree": deeper}})
        )
        _clear_drafts(api)
        wrong = _answer(
            lambda: _post(api, "/api/drafts", {"uid": uid, "edits": {"tree": {"children": 5}}})
        )

    problems = wrong[1].get("problems", []) if isinstance(wrong[1], dict) else []
    paths = [problem.get("path") for problem in problems]
    assert (error, saved[0], wrong[0], "tree.children" in paths) == (
        None, _OK, _UNPROCESSABLE, True
    )


# ── T9：有草稿時 schema 讀不出來，單筆內容同沒有草稿時（#529）────────────────────────
# 值與草稿照回、`schema_error` 說原因與下一步，不回 500。存草稿、進版照舊擋（護欄那一則）。


def _symlink_outside(schema_file, elsewhere):
    # 換成符號連結、指到 `.schemas/` 以外一份合法的 schema：`read_schema` 以 realpath 判斷，不讀。
    outside = elsewhere / "outside_schema.json"
    outside.write_text('{"type": "object"}', encoding="utf-8")
    schema_file.unlink()
    schema_file.symlink_to(outside)


_BREAK_SCHEMA = {
    "not_json": lambda path, _: path.write_text("{ not json", encoding="utf-8"),
    "missing": lambda path, _: path.unlink(),
    "not_a_schema": lambda path, _: path.write_text('{"type": 5}', encoding="utf-8"),
    "top_level_true": lambda path, _: path.write_text("true", encoding="utf-8"),
    "symlink_outside": _symlink_outside,
}


@pytest.mark.parametrize("how", list(_BREAK_SCHEMA))
def test_a_broken_schema_with_a_draft_still_shows_the_values_and_the_draft(
    api, sources_root, repo, tmp_path, how
):
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, f"draft_schema_{how}.yaml")
    try:
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 4}})
        _BREAK_SCHEMA[how](pathlib.Path(repo) / entry["schema"], tmp_path)

        detail = _detail_or_status(api, f"/api/configs/{entry['uid']}")

        said = "" if isinstance(detail, int) else detail["schema_error"] or ""
        explained = entry["schema"] in said and "下一步：" in said
        assert (_picked(detail, "values", "draft_values"), explained) == (
            ({"count": 3}, {"count": 4}), True,
        )
    finally:
        _clear_drafts(api)


def _write_refused(api, path, payload):
    """寫入被擋時的（狀態碼, `file`）；沒被擋回 "accepted"。"""
    try:
        _post(api, path, payload)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())["detail"]["file"]
    return "accepted"


def test_saving_and_promoting_with_a_broken_schema_stay_refused_and_keep_the_draft(
    api, sources_root, repo
):
    # 護欄：單筆內容照回值，不是讓寫入把讀不出來的 schema 當成沒有——存草稿、進版照舊結構化 500、
    # 指名 schema 檔；改壞之前存的草稿還在、目標不變。
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "draft_schema_writes.yaml")
    schema_file = pathlib.Path(repo) / entry["schema"]
    try:
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 4}})
        before = pathlib.Path(entry["target"]).read_bytes()
        schema_file.write_text("{ not json", encoding="utf-8")

        refused = [
            _write_refused(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 5}}),
            _write_refused(api, "/api/promote", {}),
        ]

        kept = [draft["uid"] for draft in _get(api, "/api/drafts")["drafts"]]
        after = pathlib.Path(entry["target"]).read_bytes()
        assert (refused, kept, after) == (
            [(_SERVER_ERROR, str(schema_file))] * 2, [entry["uid"]], before,
        )
    finally:
        _clear_drafts(api)


# ── T9：人工指定型別（POST /api/configs/{uid}/types，#285、ADR-00000021）───────


def _specify(api, uid, path, type_name):
    return _post(api, f"/api/configs/{uid}/types", {"path": path, "type": type_name})


def test_a_developer_specifies_a_type_and_the_detail_shows_it_over_the_inferred_one(
    api, sources_root
):
    # `timeout: 5` 被推斷成整數；指定成 double 後單筆內容回報的型別以指定為準、標出哪幾個是人工
    # 指定，記一筆 meta、作者＝身分。還沒有 schema 的 config，指定會建立只含這個欄位的 schema。
    entry = _onboard(api, sources_root, "types_ok.yaml", b"timeout: 5\nname: amr01\n")
    assert _get(api, f"/api/configs/{entry['uid']}")["types"]["timeout"] == "int"

    done = _specify(api, entry["uid"], "timeout", "float")

    assert done == {
        "uid": entry["uid"], "path": "timeout", "type": "float",
        "schema": f".schemas/{entry['uid']}.json",
    }
    detail = _get(api, f"/api/configs/{entry['uid']}")
    assert detail["types"] == {"timeout": "float", "name": "string"}
    assert detail["manual_types"] == {"timeout": "float"}
    latest = _history(api, entry["uid"], "meta")[0]
    assert latest["summary"] == "指定「timeout」的型別為 double"
    assert latest["author"] == "陳小明 <ming@example.com>"


def test_a_field_specified_as_double_is_written_with_a_decimal_point(api, sources_root):
    # 指定 double 的目的：之後改成整數樣子的值，寫出去仍是 `6.0` 不是 `6`（ROS 的 1 vs 1.0）；
    # 而 5.5 這種原本會被「推斷是整數」擋下的值現在存得成。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "types_double.yaml", b"timeout: 5\n")
    _specify(api, entry["uid"], "timeout", "float")

    _promote_value(api, entry["uid"], "timeout", 6)
    assert pathlib.Path(entry["target"]).read_bytes() == b"timeout: 6.0\n"

    _promote_value(api, entry["uid"], "timeout", 5.5)
    assert pathlib.Path(entry["target"]).read_bytes() == b"timeout: 5.5\n"


def test_clearing_one_specification_keeps_the_other_and_the_type_falls_back(api, sources_root):
    # 逐欄位清除：只影響那一欄，型別回到推斷值（不是清成空的）；清除也記一筆 meta。
    entry = _onboard(api, sources_root, "types_clear.yaml", b"timeout: 5\nretries: 3\n")
    _specify(api, entry["uid"], "timeout", "float")
    _specify(api, entry["uid"], "retries", "float")

    cleared = _specify(api, entry["uid"], "timeout", None)

    detail = _get(api, f"/api/configs/{entry['uid']}")
    assert cleared["type"] is None
    assert detail["types"] == {"timeout": "int", "retries": "float"}
    assert detail["manual_types"] == {"retries": "float"}
    assert _history(api, entry["uid"], "meta")[0]["summary"] == "清除「timeout」的型別指定"


def test_specifying_and_clearing_are_for_developers_only(api, sources_root):
    # 改錯型別的後果是靜默的（直到 node 啟動失敗才發現），所以不放給一般使用者（ADR-00000020）。
    entry = _onboard(api, sources_root, "types_role.yaml", b"timeout: 5\n")
    _specify(api, entry["uid"], "timeout", "float")
    _post(api, "/api/session", {"name": "王小美", "email": "mei@example.com", "role": "user"})

    for type_name in ("int", None):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _specify(api, entry["uid"], "timeout", type_name)
        assert exc.value.code == _FORBIDDEN

    assert _get(api, f"/api/configs/{entry['uid']}")["manual_types"] == {"timeout": "float"}
    _set_session(api)


def test_a_type_the_current_value_does_not_fit_is_refused_with_the_reason(api, sources_root):
    entry = _onboard(api, sources_root, "types_bad.yaml", b"name: amr01\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _specify(api, entry["uid"], "name", "int")

    assert exc.value.code == _UNPROCESSABLE
    detail = json.loads(exc.value.read())["detail"]
    assert "name" in detail and "下一步" in detail
    assert _get(api, f"/api/configs/{entry['uid']}")["schema"] is None


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({"path": "timeout", "type": "decimal"}, _UNPROCESSABLE),  # 不認得的型別
        ({"path": "nope", "type": "int"}, _UNPROCESSABLE),  # 這份沒有的參數
        ({"path": "timeout", "type": None}, _CONFLICT),  # 沒指定過，沒有東西可清
    ],
)
def test_requests_that_cannot_be_carried_out_say_why(api, sources_root, payload, status):
    _set_session(api)
    name = f"types_refuse_{payload['path']}_{payload['type']}.yaml"
    entry = _onboard(api, sources_root, name, b"timeout: 5\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, f"/api/configs/{entry['uid']}/types", payload)

    assert exc.value.code == status
    assert "下一步" in json.loads(exc.value.read())["detail"]


def test_specifying_for_an_unknown_uid_is_not_found(api):
    _set_session(api)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _specify(api, "zzzzzzz9", "timeout", "int")

    assert exc.value.code == _NOT_FOUND


# ── T9：修改 config 屬性（POST /api/configs/{uid}/attributes，#286）───────────


def _attributes(api, uid, **changes):
    detail = _get(api, f"/api/configs/{uid}")
    payload = {key: detail[key] for key in ("name", "hostname", "groups", "description")}
    return _post(api, f"/api/configs/{uid}/attributes", {**payload, **changes})


def test_a_developer_changes_the_attributes_and_the_list_shows_them(api, sources_root):
    # 名稱、群組、主機、說明都改得了；清單列（樹的資料來源）與單筆內容都看得到新的值。
    entry = _onboard(api, sources_root, "attr_ok.yaml", b"count: 1\n")

    updated = _attributes(
        api, entry["uid"], name="navigation", hostname="site-a",
        groups=["navigation", "safety"], description="Nav2 導航參數",
    )

    assert updated == {
        "uid": entry["uid"], "name": "navigation", "hostname": "site-a",
        "ref": f"navigation@site-a-{entry['uid']}",
        "groups": ["navigation", "safety"], "description": "Nav2 導航參數",
    }
    row = next(row for row in _get(api, "/api/configs") if row["uid"] == entry["uid"])
    assert (row["name"], row["hostname"], row["groups"], row["description"]) == (
        "navigation", "site-a", ["navigation", "safety"], "Nav2 導航參數",
    )
    assert _get(api, f"/api/configs/{entry['uid']}")["description"] == "Nav2 導航參數"


def test_renaming_keeps_the_history_the_draft_and_the_search_on_the_same_config(
    api, sources_root
):
    # 改名不影響 uid 與任何關聯：歷史還在同一份底下、存過的草稿還在、以新名稱搜得到同一個 uid。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "attr_rename.yaml", b"count: 1\n")
    _promote_value(api, entry["uid"], "count", 2)
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 3}})

    _attributes(api, entry["uid"], name="giraffe-renamed")

    assert [change["kind"] for change in _history(api, entry["uid"])] == ["cfg"]
    assert [draft["uid"] for draft in _get(api, "/api/drafts")["drafts"]] == [entry["uid"]]
    hits = _search(api, "giraffe-renamed", "config 名稱")["hits"]
    assert [hit["uid"] for hit in hits] == [entry["uid"]]
    assert pathlib.Path(entry["target"]).read_bytes() == b"count: 2\n"  # 目標沒被動到
    _clear_drafts(api)


def test_an_attribute_change_is_a_meta_record_outside_the_default_history(api, sources_root):
    # 屬性變更與內容變更分開記：預設的歷史（只看內容變更）不出現它，點名 meta 才看得到。
    entry = _onboard(api, sources_root, "attr_meta.yaml", b"count: 1\n")

    _attributes(api, entry["uid"], groups=["perception"])

    assert _history(api, entry["uid"]) == []
    latest = _history(api, entry["uid"], "meta")[0]
    assert (latest["kind"], latest["summary"]) == ("meta", "群組改為 perception")
    assert latest["author"] == "陳小明 <ming@example.com>"


def test_changing_attributes_is_for_developers_only(api, sources_root):
    entry = _onboard(api, sources_root, "attr_role.yaml", b"count: 1\n")
    _post(api, "/api/session", {"name": "王小美", "email": "mei@example.com", "role": "user"})

    with pytest.raises(urllib.error.HTTPError) as exc:
        _attributes(api, entry["uid"], name="hijacked")

    assert exc.value.code == _FORBIDDEN
    assert _get(api, f"/api/configs/{entry['uid']}")["name"] == entry["name"]
    _set_session(api)


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"name": "   "}, "name"),
        ({"hostname": "amr 01"}, "hostname"),
        ({"groups": ["nav", "nav"]}, "groups"),
        ({"description": "第一行\n第二行"}, "description"),
    ],
)
def test_an_invalid_attribute_is_refused_naming_the_field_and_nothing_changes(
    api, sources_root, changes, field
):
    entry = _onboard(api, sources_root, f"attr_bad_{field}.yaml", b"count: 1\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _attributes(api, entry["uid"], **changes)

    assert exc.value.code == _UNPROCESSABLE
    detail = json.loads(exc.value.read())["detail"]
    assert detail["field"] == field and "下一步" in detail["message"]
    assert _history(api, entry["uid"], "meta") == []


def test_saving_unchanged_attributes_is_a_conflict_not_an_empty_record(api, sources_root):
    entry = _onboard(api, sources_root, "attr_same.yaml", b"count: 1\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _attributes(api, entry["uid"])

    assert exc.value.code == _CONFLICT
    assert _history(api, entry["uid"], "meta") == []


def test_changing_the_attributes_of_an_unknown_uid_is_not_found(api):
    _set_session(api)
    payload = {"name": "x", "hostname": "amr01", "groups": [], "description": None}

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/configs/zzzzzzz9/attributes", payload)

    assert exc.value.code == _NOT_FOUND


# ── 人工驗證 U06／U07：INI 分號註解、raw 的二進位檔 ────────────────────────────

_FIRMWARE = b"\x7fCMRAW\x00\x01\x02\xff\xfe binary-ish payload\n"  # 不是 UTF-8
_LEGACY_INI = "; 舊式 INI 設定（驗證用範例）\n[motion]\nmax_vel = 0.55\n".encode()


def _onboard_as(api, sources_root, name, content, fmt):
    _set_session(api)
    source = _write_source(sources_root, name, content)
    return _post(api, "/api/configs", {"source_path": source, "format": fmt, "ambiguity_note": ""})


def test_an_ini_file_with_a_semicolon_comment_can_be_previewed_and_onboarded(api, sources_root):
    # `;` 開頭的整行註解是合法的 INI：預覽不報語法錯誤、納管後來源複本逐位元組相同。
    source = _write_source(sources_root, "legacy.ini", _LEGACY_INI)

    preview = _post(api, "/api/inspect", {"source_path": source, "format": "ini"})
    entry = _onboard_as(api, sources_root, "legacy.ini", _LEGACY_INI, "ini")

    assert preview["types"] == {"motion": "dict", "motion.max_vel": "string"}
    detail = _get(api, f"/api/configs/{entry['uid']}")
    assert detail["values"] == {"motion": {"max_vel": "0.55"}}
    assert pathlib.Path(entry["target"]).read_bytes() == _LEGACY_INI


def test_a_binary_file_can_be_previewed_and_onboarded_as_raw(api, sources_root, repo):
    # raw＝只版控、不解析：內容是不是文字都不該擋。預覽沒有欄位；納管後來源複本逐位元組相同、
    # 狀態一致、單筆內容開得起來（沒有欄位表）。
    source = _write_source(sources_root, "firmware.bin", _FIRMWARE)

    preview = _post(api, "/api/inspect", {"source_path": source, "format": "raw"})
    entry = _onboard_as(api, sources_root, "firmware.bin", _FIRMWARE, "raw")

    assert (preview["format"], preview["field_count"], preview["ambiguities"]) == ("raw", 0, [])
    assert _state_of(api, entry["uid"]) == "in_sync"
    assert _get(api, f"/api/configs/{entry['uid']}")["values"] is None
    assert (pathlib.Path(repo) / entry["source"]).read_bytes() == _FIRMWARE
    assert _search(api, "binary")["query"] == "binary"  # 搜尋不被這份二進位檔弄壞


def test_a_binary_file_previewed_as_a_text_format_is_told_to_use_raw(api, sources_root):
    # 選了要解析的格式而內容不是文字：拒絕，下一步指去 raw（此時這個建議才成立）。
    source = _write_source(sources_root, "firmware_as_yaml.bin", _FIRMWARE)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/inspect", {"source_path": source, "format": "yaml"})

    detail = json.loads(exc.value.read())["detail"]
    assert exc.value.code == _UNPROCESSABLE
    assert "yaml" in detail["message"] and "raw" in detail["message"]


def test_a_binary_raw_config_survives_drift_handling_and_revert_byte_for_byte(api, sources_root):
    # raw 的內容整塊搬、不經解碼：以來源覆蓋、納入現況、寫出修復、退版，位元組都不能走樣。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "firmware_ops.bin", _FIRMWARE, "raw")
    target = pathlib.Path(entry["target"])
    changed = b"\x00\xfe\xff changed on site \x80\n"

    target.write_bytes(changed)
    assert _state_of(api, entry["uid"]) == "drift"
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "overwrite"})
    assert target.read_bytes() == _FIRMWARE

    target.write_bytes(changed)
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})
    assert (target.read_bytes(), _state_of(api, entry["uid"])) == (changed, "in_sync")

    target.unlink()
    _post(api, f"/api/configs/{entry['uid']}/apply", {})
    assert target.read_bytes() == changed

    imported = _history(api, entry["uid"], "import")[0]["sha"]
    _post(api, f"/api/configs/{entry['uid']}/revert", {"version": imported})
    assert (target.read_bytes(), _state_of(api, entry["uid"])) == (_FIRMWARE, "in_sync")


# ── 人工驗證 U10／U13／U15：被拒絕時的文案要說「這次沒做什麼」，不是叫人去改既有的東西 ──


def test_onboarding_a_target_that_is_already_managed_points_to_the_existing_config(
    api, sources_root
):
    # 先前的說法叫人「改掉其中一筆的目標位置——寫出順序會決定最終內容」，容易誤導。
    # 實情是：這個檔案已經納管了，這次沒有再納管；該做的是去看既有的那一份。
    entry = _onboard(api, sources_root, "already_managed.yaml", b"count: 1\n")
    payload = {"source_path": entry["target"], "format": "yaml", "ambiguity_note": ""}

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/configs", payload)

    detail = json.loads(exc.value.read())["detail"]
    assert exc.value.code == _CONFLICT
    assert "已經納管" in detail and entry["ref"] in detail and "沒有" in detail
    assert "寫出順序" not in detail and "改掉" not in detail


def test_adding_a_root_that_is_already_whitelisted_says_nothing_was_added(api, sources_root):
    # 先前的說法是「第 2 筆與第 3 筆重複，刪掉其中一筆」——但清單其實沒有多一筆，沒有東西要刪。
    _set_session(api)

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/allowed-roots", {"prefix": str(sources_root)})

    detail = json.loads(exc.value.read())["detail"]
    assert exc.value.code == _CONFLICT
    assert "已經在白名單" in detail and "沒有加入" in detail
    assert "刪掉" not in detail and "第 " not in detail


def test_the_removal_confirmation_is_worded_for_a_person_not_for_the_api(api, sources_root):
    _set_session(api)
    with pytest.raises(urllib.error.HTTPError) as missing:
        _delete(api, "/api/allowed-roots", {"prefix": "/nonexistent/never-added"})
    assert missing.value.code == _NOT_FOUND

    stored = _get(api, "/api/allowed-roots")["roots"][0]["prefix"]
    with pytest.raises(urllib.error.HTTPError) as exc:
        _delete(api, "/api/allowed-roots", {"prefix": stored, "confirmed": False})

    detail = json.loads(exc.value.read())["detail"]
    assert detail["kind"] == "confirm_required"
    assert "confirmed" not in detail["message"] and "確認移除" in detail["message"]


# ── T9：第 3 層規則與略過的理由（#41／#42）────────────────────────────────────


def _write_rules(repo, uid, rules):
    """替一份 config 寫規則檔（`.rules/<uid>.toml`，開發者手寫、這裡就地寫進 config-repo）。"""
    directory = pathlib.Path(repo) / ".rules"
    directory.mkdir(exist_ok=True)
    (directory / f"{uid}.toml").write_text(rules, encoding="utf-8")


def _with_rules(api, sources_root, repo, name, rules):
    """納管一份內容為 `lo: 1`／`hi: 5` 的 config，並替它寫規則檔。"""
    entry = _onboard(api, sources_root, name, b"lo: 1\nhi: 5\n")
    _write_rules(repo, entry["uid"], rules)
    return entry


_LO_BELOW_HI = '[[rules]]\nid = "lo-below-hi"\nleft = "lo"\nop = "<"\nright = "hi"\n'


def _refused(api, path, payload):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, path, payload)
    return exc.value.code, json.loads(exc.value.read())["detail"]


def test_breaking_a_rule_holds_the_save_back_until_a_reason_is_given(api, sources_root, repo):
    # 第 3 層不硬擋：違反規則時儲存先停下來（409、kind 說明是要理由）、指名規則與欄位；
    # 帶了理由再送就存得成，回應列出這份內容的警告。
    _clear_drafts(api)
    entry = _with_rules(api, sources_root, repo, "rule_hold.yaml", _LO_BELOW_HI)
    request = {"uid": entry["uid"], "edits": {"lo": 9}}

    status, detail = _refused(api, "/api/drafts", request)

    assert (status, detail["kind"]) == (_CONFLICT, "override_required")
    problem = detail["problems"][0]
    assert (problem["rule"], problem["path"]) == ("lo-below-hi", "lo")
    assert problem["severity"] == "warning"
    assert _get(api, "/api/drafts")["count"] == 0

    saved = _post(api, "/api/drafts", {**request, "overrides": {"lo-below-hi": "現場測試低速模式"}})

    assert [draft["uid"] for draft in saved["drafts"]] == [entry["uid"]]
    assert [warning["rule"] for warning in saved["warnings"]] == ["lo-below-hi"]
    assert _get(api, f"/api/configs/{entry['uid']}")["draft_overrides"] == {
        "lo-below-hi": "現場測試低速模式"
    }
    _clear_drafts(api)


def test_the_reason_is_written_into_the_change_record(api, sources_root, repo):
    # 理由記入變更紀錄：主旨照舊，內文一行 `override(<規則>): <理由>`；歷史另以結構化欄位回報。
    _clear_drafts(api)
    entry = _with_rules(api, sources_root, repo, "rule_rec.yaml", _LO_BELOW_HI)
    _post(api, "/api/drafts", {
        "uid": entry["uid"], "edits": {"lo": 9}, "overrides": {"lo-below-hi": "現場測試低速模式"},
    })

    _post(api, "/api/promote", {})

    latest = _history(api, entry["uid"])[0]
    assert latest["summary"] == f"修改參數（{entry['name']}@{entry['hostname']}）"
    assert latest["body"].strip() == "override(lo-below-hi): 現場測試低速模式"
    assert latest["overrides"] == [{"rule": "lo-below-hi", "reason": "現場測試低速模式"}]
    assert pathlib.Path(entry["target"]).read_bytes() == b"lo: 9\nhi: 5\n"


def test_content_that_satisfies_the_rules_saves_without_any_reason(api, sources_root, repo):
    _clear_drafts(api)
    entry = _with_rules(api, sources_root, repo, "rule_ok.yaml", _LO_BELOW_HI)

    saved = _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"lo": 2}})

    assert saved["warnings"] == []
    _post(api, "/api/promote", {})
    assert _history(api, entry["uid"])[0]["overrides"] == []


def test_a_reason_does_not_get_past_a_hard_error(api, sources_root, repo):
    # override 後的修改仍走完整驗證：理由只略過第 3 層的警告，第 2 層（schema）照擋。
    _clear_drafts(api)
    entry = _with_rules(api, sources_root, repo, "rule_hard.yaml", _LO_BELOW_HI)
    _post(api, f"/api/configs/{entry['uid']}/schema", {})

    status, detail = _refused(api, "/api/drafts", {
        "uid": entry["uid"], "edits": {"lo": 9, "hi": "many"},
        "overrides": {"lo-below-hi": "理由"},
    })

    assert status == _UNPROCESSABLE and detail["problems"][0]["path"] == "hi"
    assert _get(api, "/api/drafts")["count"] == 0


def test_a_rule_added_after_saving_blocks_promotion_until_a_reason_is_given(
    api, sources_root, repo
):
    # 進版時重驗：草稿存下時還沒有規則。規則加上後進版被擋、指名那份與那條規則；回去帶理由
    # 重存就進得了版。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "rule_late.yaml", b"lo: 1\nhi: 5\n")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"lo": 9}})
    _write_rules(repo, entry["uid"], _LO_BELOW_HI)

    status, detail = _refused(api, "/api/promote", {})

    assert status == _UNPROCESSABLE
    assert (detail["uid"], detail["problems"][0]["rule"]) == (entry["uid"], "lo-below-hi")
    assert pathlib.Path(entry["target"]).read_bytes() == b"lo: 1\nhi: 5\n"

    _post(api, "/api/drafts", {
        "uid": entry["uid"], "edits": {"lo": 9}, "overrides": {"lo-below-hi": "確認過"},
    })
    _post(api, "/api/promote", {})
    assert pathlib.Path(entry["target"]).read_bytes() == b"lo: 9\nhi: 5\n"


def _reverted_to_a_rule_breaking_version(api, sources_root, repo, name):
    """一份 config 先進版成違反 lo < hi 的內容、再改回來，之後才加上規則，再退回違反的那一版。"""
    entry = _onboard(api, sources_root, name, b"lo: 1\nhi: 5\n")
    _promote_value(api, entry["uid"], "lo", 9)
    breaking = _history(api, entry["uid"])[0]["sha"]
    _promote_value(api, entry["uid"], "lo", 2)
    _write_rules(repo, entry["uid"], _LO_BELOW_HI)
    _post(api, f"/api/configs/{entry['uid']}/revert", {"version": breaking})
    return entry


def test_reverting_to_a_version_that_breaks_todays_rule_is_not_held_back(api, sources_root, repo):
    # v0.8.0 第 1 條（#355 定案 (a)）：規則是整個 config-repo 的政策，不隨單一 config 退版。退版本身
    # 不驗證（與 schema 同一個定案，#39）：退到違反今天規則的那一版照樣退得回去，不要理由。
    _clear_drafts(api)

    entry = _reverted_to_a_rule_breaking_version(api, sources_root, repo, "rule_revert.yaml")

    assert pathlib.Path(entry["target"]).read_bytes() == b"lo: 9\nhi: 5\n"


def test_after_a_revert_todays_rule_still_holds_the_next_save_back(api, sources_root, repo):
    # 規則沒有跟著退回那一版：退版之後的下一次儲存照今天的規則判，違反就停下來要理由。
    _clear_drafts(api)
    entry = _reverted_to_a_rule_breaking_version(api, sources_root, repo, "rule_revert_next.yaml")

    status, detail = _refused(api, "/api/drafts", {"uid": entry["uid"], "edits": {"hi": 6}})

    assert (status, detail["kind"]) == (_CONFLICT, "override_required")


def test_a_value_missing_from_the_referenced_config_is_a_warning(api, sources_root, repo):
    # 外部一致性＝跨 config 對照：這份用到的 frame 必須是另一份定義過的。
    _clear_drafts(api)
    robot = _onboard(api, sources_root, "rule_robot.yaml", b"frames: [base_link, odom]\n")
    rules = (
        '[[rules]]\nid = "frame-is-defined"\nleft = "frame"\n'
        f'in = {{ config = "{robot["uid"]}", field = "frames" }}\n'
    )
    nav = _onboard(api, sources_root, "rule_nav.yaml", b"frame: odom\n")
    _write_rules(repo, nav["uid"], rules)

    status, detail = _refused(api, "/api/drafts", {"uid": nav["uid"], "edits": {"frame": "odm"}})

    assert (status, detail["problems"][0]["rule"]) == (_CONFLICT, "frame-is-defined")
    assert "base_link" in detail["problems"][0]["suggestion"]


def test_a_broken_rules_file_is_a_warning_to_override_not_a_dead_end(api, sources_root, repo):
    # 規則檔寫壞：不讓存檔整個失敗（那會成為路障），也不默默當成沒有規則——要填理由才略得過，
    # 留下紀錄讓開發者看得到。
    _clear_drafts(api)
    broken = '[[rules]]\nid = "r"\nleft = "lo"\nop = "<<"\nvalue = 1\n'
    entry = _with_rules(api, sources_root, repo, "rule_broken.yaml", broken)
    request = {"uid": entry["uid"], "edits": {"lo": 2}}

    status, detail = _refused(api, "/api/drafts", request)

    assert (status, detail["problems"][0]["rule"]) == (_CONFLICT, "rules-file")
    assert "<<" in detail["problems"][0]["message"]
    saved = _post(api, "/api/drafts", {**request, "overrides": {"rules-file": "規則檔待修"}})
    assert [draft["uid"] for draft in saved["drafts"]] == [entry["uid"]]
    _clear_drafts(api)


def test_adopting_a_target_that_breaks_a_rule_points_to_the_draft_route(api, sources_root, repo):
    # 「將目標現況納入來源」不另開填理由的入口：指去走「先納入、待修正」，在草稿上填。
    _clear_drafts(api)
    entry = _with_rules(api, sources_root, repo, "rule_adopt.yaml", _LO_BELOW_HI)
    pathlib.Path(entry["target"]).write_bytes(b"lo: 9\nhi: 5\n")

    status, detail = _refused(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})

    assert (status, detail["kind"]) == (_CONFLICT, "override_required")
    assert "先納入、待修正" in detail["message"]
    loaded = _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt_draft"})
    assert [warning["rule"] for warning in loaded["warnings"]] == ["lo-below-hi"]
    _clear_drafts(api)


# ── T9：第 1 層規則可配置（.lintrc.toml，#43）──────────────────────────────────


def _write_lintrc(repo, text):
    (pathlib.Path(repo) / ".lintrc.toml").write_text(text, encoding="utf-8")


def test_the_lintrc_in_the_repo_changes_what_the_first_layer_accepts(api, sources_root, repo):
    # 規則檔的修改實際改變驗證行為：預設擋 `yes`；設定檔放寬布林寫法後同一份內容存得成。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "lintrc_bool.yaml", b"enabled: yes\ncount: 1\n",
                     note="第 1 行「yes」已確認")
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})
        assert exc.value.code == _UNPROCESSABLE

        _write_lintrc(repo, '[yaml]\nboolean_literals = ["true", "false", "yes", "no"]\n')

        saved = _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})
        assert [draft["uid"] for draft in saved["drafts"]] == [entry["uid"]]
    finally:
        (pathlib.Path(repo) / ".lintrc.toml").unlink(missing_ok=True)
        _clear_drafts(api)


def test_an_unusable_lintrc_blocks_saving_with_a_structured_error_naming_it(
    api, sources_root, repo
):
    # 它管的是硬擋的第 1 層：壞了不能當成預設值放行——結構化 500、指名那份檔。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "lintrc_broken.yaml", b"count: 1\n")
    _write_lintrc(repo, '[yaml]\nduplicate_key = "ignore"\n')
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})

        detail = json.loads(exc.value.read())["detail"]
        assert exc.value.code == _SERVER_ERROR
        assert detail["file"].endswith(".lintrc.toml") and "ignore" in detail["message"]
    finally:
        (pathlib.Path(repo) / ".lintrc.toml").unlink(missing_ok=True)


def _lintrc_named(detail):
    """頂層 `warnings` 有沒有一則指名 `.lintrc.toml`、帶下一步；回應是狀態碼時回 False。"""
    if isinstance(detail, int):
        return False
    return any(
        ".lintrc.toml" in problem["message"] and problem["suggestion"]
        for problem in detail["warnings"]
    )


def test_an_unusable_lintrc_with_a_draft_still_shows_the_values_and_names_it(
    api, sources_root, repo
):
    # 有草稿時（#529）：第 1 層的設定讀不出來，值與草稿照回、不回 500；這份草稿的檢查沒跑成，
    # 頂層 `warnings` 指名那份檔、說下一步，不靜默略過。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "lintrc_draft.yaml", b"count: 3\n")
    try:
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 4}})
        _write_lintrc(repo, "[yaml")

        detail = _detail_or_status(api, f"/api/configs/{entry['uid']}")

        assert (_picked(detail, "values", "draft_values"), _lintrc_named(detail)) == (
            ({"count": 3}, {"count": 4}), True,
        )
    finally:
        (pathlib.Path(repo) / ".lintrc.toml").unlink(missing_ok=True)
        _clear_drafts(api)


def test_an_unusable_lintrc_without_a_draft_leaves_the_detail_as_it_was(
    api, sources_root, repo
):
    # 對照（#529）：沒有草稿時單筆內容不跑檢查、不讀 `.lintrc.toml`——值照回，也不提它。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "lintrc_no_draft.yaml", b"count: 3\n")
    try:
        _write_lintrc(repo, "[yaml")

        detail = _detail_or_status(api, f"/api/configs/{entry['uid']}")

        assert (_picked(detail, "values", "draft_values"), _lintrc_named(detail)) == (
            ({"count": 3}, None), False,
        )
    finally:
        (pathlib.Path(repo) / ".lintrc.toml").unlink(missing_ok=True)


# ── T9：duplicate_key 設成 warn 時，解析器讀不了的重複 key 不納入來源（#460）────────────
# warn 只降解析得過的重複 key（json 取後者）；yaml／toml／ini 的解析器讀不了重複 key，內容本身解析
# 不了，納入照樣被擋。每則用自己的服務與設定庫（`own_api`）：修之前納入會成功，把讀不了的來源寫進
# 設定庫——那份只留在這一則自己的 tmp 目錄，不跟著共用的 `api` 跑到後面的規格。

# 每格：(格式, (來源, 改過的目標), 重複的 key, 全部行號, 來源的值)。
_WARNED_DUPLICATES = [
    pytest.param(
        ("yaml", (b"count: 1\n", b"count: 7\nspeed: 1.5\ncount: 8\n"), "count", [1, 3],
         {"count": 1}),
        id="yaml",
    ),
    pytest.param(("toml", (b"a = 1\n", b"a = 1\na = 2\n"), "a", [1, 2], {"a": 1}), id="toml"),
    pytest.param(
        ("ini", (b"[main]\na = 1\n", b"[main]\na = 1\na = 2\n"), "a", [2, 3],
         {"main": {"a": "1"}}),
        id="ini",
    ),
]


def _drifted_under_warn(api, sources, repo, fmt, texts):
    """納管一份（`texts` 是 (來源, 改過的目標)），這一則自己的設定庫把 `[<fmt>]` 的 duplicate_key
    設成 warn，再在介面外改目標。"""
    content, edited = texts
    entry = _onboard_as(api, sources, f"dupkey_warn.{fmt}", content, fmt)
    _write_lintrc(repo, f'[{fmt}]\nduplicate_key = "warn"\n')
    pathlib.Path(entry["target"]).write_bytes(edited)
    return entry


def _refusal_detail(api, uid, action):
    """送一次偏離處置，回 (狀態碼, detail)；成功時 detail 是空的 dict。不用 pytest.raises：修之前
    照樣成功，紅在斷言（同 `_resolved`，這裡另要 `file`）。"""
    try:
        _post(api, f"/api/configs/{uid}/resolve", {"action": action})
    except urllib.error.HTTPError as error:
        return error.code, _detail(error)
    return 200, {}


def _values_or_status(api, uid):
    """單筆內容的 `values`；讀不了時回狀態碼（修之前納入成功、來源讀不了就是 500）。"""
    try:
        return _get(api, f"/api/configs/{uid}")["values"]
    except urllib.error.HTTPError as error:
        return error.code


@pytest.mark.parametrize("case", _WARNED_DUPLICATES)
def test_a_duplicate_key_the_parser_cannot_read_is_not_adopted_even_under_warn(
    own_api, fresh_sources, fresh_repo, case
):
    # 422：訊息說出 key、`problems` 列出全部行號、`file` 是那一份的目標，下一步不指去先納入（解析
    # 不了，#459 的字）；來源複本一個位元組都沒變、沒有 adopt 紀錄、單筆內容照常回來源的值。
    fmt, texts, key, lines, values = case
    entry = _drifted_under_warn(own_api, fresh_sources, fresh_repo, fmt, texts)

    code, detail = _refusal_detail(own_api, entry["uid"], "adopt")

    message = str(detail.get("message", ""))
    problem = (detail.get("problems") or [{}])[0]
    assert (
        code,
        f"「{key}」" in message,
        problem.get("lines"),
        detail.get("file"),
        "先納入、待修正" in message,
        (pathlib.Path(fresh_repo) / entry["source"]).read_bytes(),
        _history(own_api, entry["uid"], "adopt"),
        _values_or_status(own_api, entry["uid"]),
    ) == (_UNPROCESSABLE, True, lines, entry["target"], False, texts[0], [], values)


def test_a_duplicate_key_target_is_not_loaded_into_a_draft_even_under_warn(
    own_api, fresh_sources, fresh_repo
):
    # 護欄（修之前就綠，#459 擋的）：要把重複 key 放進階段只有先納入這條路（儲存草稿以來源複本為底
    # 套改動，做不出重複 key），而它在 warn 時也被擋——所以這種內容到不了進版。
    content, edited = b"count: 1\n", b"count: 7\nspeed: 1.5\ncount: 8\n"
    entry = _drifted_under_warn(own_api, fresh_sources, fresh_repo, "yaml", (content, edited))
    before = _get(own_api, "/api/drafts")["count"]

    code, _, _ = _resolved(own_api, entry["uid"], "adopt_draft")

    assert (
        code,
        _get(own_api, "/api/drafts")["count"] - before,
        (pathlib.Path(fresh_repo) / entry["source"]).read_bytes(),
    ) == (_UNPROCESSABLE, 0, content)


def test_a_json_duplicate_key_is_still_adopted_under_warn(own_api, fresh_sources, fresh_repo):
    # 護欄（修之前就綠）：json.loads 取後者、解析得過，warn 照舊只是警告，納入照樣成功。
    entry = _drifted_under_warn(
        own_api, fresh_sources, fresh_repo, "json", (b'{"a": 1}\n', b'{"a": 1, "a": 2}\n')
    )

    code, _ = _refusal_detail(own_api, entry["uid"], "adopt")

    assert (
        code,
        [change["kind"] for change in _history(own_api, entry["uid"], "adopt")],
        _get(own_api, f"/api/configs/{entry['uid']}")["values"],
    ) == (200, ["adopt"], {"a": 2})


# ── T9：TOML 表格陣列每筆條目底下的同名子表格不是重複 key（#514）──────────────────────────────────
# 每一筆 `[[cam]]` 條目各有一個 `[cam.lens]`、各有一個 `mm`：合法的 TOML（兩個 `mm` 分屬兩筆條目）。
# 存草稿、偏離處置、進版都不該把它當成重複 key 擋下。動作的回應先收下再斷言：修之前存草稿、納入、
# 進版回 422，紅在斷言、不是紅在動作那一步。

_AOT_SUB = (
    "title = 'a'\n\n[[cam]]\nname = \"front\"\n[cam.lens]\nmm = 50  # 標準\n\n"
    "[[cam]]\nname = 'rear'\n[cam.lens]\nmm = 0x23\n"
).encode()
_AOT_SUB_DRIFTED = _AOT_SUB.replace(b"title = 'a'", b"title = 'b'")


def _aot_drifted(api, sources_root, name):
    """納管 SUB 後在介面外把目標的 title 改成 'b'（偏離）。不用 `_drifted`（寫死 yaml），也不用
    `_drifted_under_warn`（會把 duplicate_key 設成 warn：修之前納入與進版也成功，紅不起來）。"""
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, _AOT_SUB, "toml")
    pathlib.Path(entry["target"]).write_bytes(_AOT_SUB_DRIFTED)
    return entry


def _saved_warnings(api, uid, edits):
    """存草稿，回 (狀態碼, 回應頂層的 warnings)；存不成時第二格是 detail（`_saved_or_refused` 存成
    時不回本文，看不到 warnings）。"""
    try:
        saved = _post(api, "/api/drafts", {"uid": uid, "edits": edits})
    except urllib.error.HTTPError as error:
        return error.code, _detail(error)
    return 200, saved.get("warnings")


def _adopted_warnings(api, uid):
    """按一次「先納入、待修正」，回 (狀態碼, 回應的 warnings)；被拒時第二格是 detail。"""
    try:
        adopted = _post(api, f"/api/configs/{uid}/resolve", {"action": "adopt_draft"})
    except urllib.error.HTTPError as error:
        return error.code, _detail(error)
    return 200, adopted.get("warnings")


def test_a_toml_config_with_a_subtable_in_each_array_entry_saves_a_draft_without_warnings(
    api, sources_root
):
    # 只改表格陣列以外的 title：修之前 422「key「mm」重複出現於第 6、11 行」。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "aot_sub_title.toml", _AOT_SUB, "toml")
    try:
        saved = _saved_warnings(api, entry["uid"], {"title": "b"})
    finally:
        _clear_drafts(api)

    assert saved == (200, [])


def test_a_toml_array_with_a_subtable_in_each_entry_sent_back_whole_is_saved(api, sources_root):
    # 照頁面的送法：改第一筆的 name，整個 cam 送回。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "aot_sub_whole.toml", _AOT_SUB, "toml")
    sent = _get(api, f"/api/configs/{entry['uid']}")["values"]["cam"]
    sent[0]["name"] = "F"
    try:
        saved = _saved_or_refused(api, entry["uid"], {"cam": sent})
    finally:
        _clear_drafts(api)

    assert saved == (200, {})


def test_a_drifted_toml_config_with_a_subtable_in_each_entry_is_adopted_into_the_source(
    api, sources_root, repo
):
    entry = _aot_drifted(api, sources_root, "aot_sub_adopt.toml")

    code, said, _ = _resolved(api, entry["uid"], "adopt")

    assert (code, said, _source_copy(repo, entry)) == (200, "", _AOT_SUB_DRIFTED)


def test_a_drifted_toml_config_with_a_subtable_in_each_entry_is_loaded_and_promoted(
    api, sources_root
):
    # 「先納入、待修正」：修之前載得進草稿，但回應的 warnings 有那則 error 級的「重複」，進版 422。
    entry = _aot_drifted(api, sources_root, "aot_sub_adopt_draft.toml")
    try:
        adopted = _adopted_warnings(api, entry["uid"])
        promoted = _promoted(api)
    finally:
        _clear_drafts(api)

    assert (adopted, promoted) == ((200, []), (200, "", []))


def test_under_warn_a_toml_config_with_a_subtable_in_each_entry_has_no_duplicate_warning(
    own_api, fresh_sources, fresh_repo
):
    # duplicate_key = "warn" 時修之前存得成，但存草稿的 warnings 與重開面板的 draft_warnings 一直
    # 掛著不實的「重複」警告。用這一則自己的服務與設定庫（`own_api`，同 #460）：.lintrc.toml 不會
    # 留在共用的設定庫。
    entry = _onboard_as(own_api, fresh_sources, "aot_sub_warn.toml", _AOT_SUB, "toml")
    _write_lintrc(fresh_repo, '[toml]\nduplicate_key = "warn"\n')

    saved = _saved_warnings(own_api, entry["uid"], {"title": "b"})
    shown = _get(own_api, f"/api/configs/{entry['uid']}").get("draft_warnings")

    assert (saved, shown) == ((200, []), [])


# ── T9：頂層不是物件的設定檔，先納入有錯不載入（#465）────────────────────────────────
# 來源整份是一個陣列或單一值（yaml／json）時，區塊沒有欄位表、頁面上改不了：目標有第 1、2 層的 error
# 就不載入草稿（看的是來源，不是目標）；帶 `rule` 的照載（第 3 層只警告）。被拒與進版被擋時的下一步
# 只寫介面裡做得到的（以來源覆蓋目標、只捨棄這一份），不叫人去儲存、填理由。後面幾則護欄：頂層是
# 物件的字、後端的 `problems`、解析不了時的訊息照舊。改清單檔、schema、規則或 .lintrc.toml 的幾則在
# 外部模式下也照跑，直接寫服務那一份設定庫（#536）。

_LIST_SOURCE = b"- a\n- b\n"
# 第 1 行結尾一個空白：預設 trailing_whitespace = "error"。
_LIST_WITH_A_TRAILING_SPACE = b"- a \n- b\n"
_ABSENT_FIELD_SUGGESTION = "請開發者修正規則檔，或補上這個欄位；要照樣儲存就填寫理由"


def _adopted_as_a_draft(api, uid):
    """按一次「先納入、待修正」，回 (狀態碼, 訊息, 草稿份數的增加)。修之前會載入一份，量完
    就清掉。"""
    before = _get(api, "/api/drafts")["count"]
    code, said, _ = _resolved(api, uid, "adopt_draft")
    added = _get(api, "/api/drafts")["count"] - before
    _clear_drafts(api)
    return code, said, added


def _promoted(api):
    """進版一次，回 (狀態碼, 訊息, 問題清單)；成功時訊息是空字串、清單是空的（不用 pytest.raises，
    紅在斷言）。"""
    try:
        _post(api, "/api/promote", {})
    except urllib.error.HTTPError as error:
        detail = _detail(error)
        if isinstance(detail, dict):
            return error.code, str(detail.get("message", "")), list(detail.get("problems", []))
        return error.code, str(detail), []
    return 200, "", []


def _list_breaking_a_rule(api, sources_root, repo, name):
    """納管一份陣列、替它寫規則——規則用到的欄位陣列裡沒有（`_absent()` 那一種），目標改成沒有第 1 層
    問題的 `- a`／`- c`（有 error 時納入回的是 422，不是 409）。"""
    entry = _drifted(api, sources_root, name, _LIST_SOURCE, b"- a\n- c\n")
    _write_rules(repo, entry["uid"], _LO_BELOW_HI)
    return entry


def test_adopting_a_top_level_list_with_an_error_as_a_draft_is_refused_and_nothing_changes(
    api, sources_root
):
    # 422：訊息說出問題本身、這份在頁面上改不了，與介面裡做得到的下一步；草稿份數、來源與目標
    # 都不變。
    entry = _drifted(
        api, sources_root, "nonobject_trailing.yaml", _LIST_SOURCE, _LIST_WITH_A_TRAILING_SPACE
    )

    code, said, added = _adopted_as_a_draft(api, entry["uid"])

    assert (
        code,
        "結尾有多餘的空白" in said,
        "改不了" in said,
        "以來源覆蓋目標" in said,
        added,
        _get(api, f"/api/configs/{entry['uid']}")["values"],
        pathlib.Path(entry["target"]).read_bytes(),
    ) == (_UNPROCESSABLE, True, True, True, 0, ["a", "b"], _LIST_WITH_A_TRAILING_SPACE)


def test_adopting_a_single_json_value_with_an_error_as_a_draft_is_refused(api, sources_root):
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "nonobject_value.json", b"1\n", "json")
    pathlib.Path(entry["target"]).write_bytes(b"1 \n")

    code, _, added = _adopted_as_a_draft(api, entry["uid"])

    assert (code, added) == (_UNPROCESSABLE, 0)


def test_whether_adopting_as_a_draft_is_refused_follows_the_source(api, sources_root):
    # 來源是陣列、目標是物件（行尾一個空白）：區塊畫不畫欄位表看的是來源，擋不擋也看來源。
    entry = _drifted(api, sources_root, "nonobject_to_mapping.yaml", _LIST_SOURCE, b"a: 1 \n")

    code, _, added = _adopted_as_a_draft(api, entry["uid"])

    assert (code, added) == (_UNPROCESSABLE, 0)


def test_adopting_a_top_level_list_that_breaks_its_schema_as_a_draft_is_refused(
    api, sources_root, repo
):
    # 第 2 層：schema 要求元素是整數，目標沒有第 1 層的問題、只是不符 schema。「產生 schema」
    # 對頂層不是物件的會拒（422），所以清單檔與 schema 檔直接寫進設定庫（前例：改清單檔再還原、
    # 直接改寫 schema 檔），結束時還原。
    entry = _drifted(api, sources_root, "nonobject_schema.yaml", b"- 1\n- 2\n", b"- a\n- b\n")
    uid = entry["uid"]
    root = pathlib.Path(repo)
    listing = root / "config-list.toml"
    original = listing.read_text(encoding="utf-8")
    schema = root / ".schemas" / f"{uid}.json"
    schema.parent.mkdir(exist_ok=True)
    schema.write_text(json.dumps({"type": "array", "items": {"type": "integer"}}), encoding="utf-8")
    pointed, found = re.subn(
        rf'(\buid\s*=\s*"{uid}"\n)', rf'\1schema = ".schemas/{uid}.json"\n', original
    )
    try:
        if found != 1:
            pytest.fail(f"清單檔裡找不到 uid {uid} 那一筆，掛不上 schema")
        listing.write_text(pointed, encoding="utf-8")
        code, _, added = _adopted_as_a_draft(api, uid)
    finally:
        listing.write_text(original, encoding="utf-8")
        schema.unlink(missing_ok=True)

    assert (code, added) == (_UNPROCESSABLE, 0)


def test_adopting_a_top_level_list_with_an_error_does_not_point_to_the_draft_route(
    api, sources_root
):
    # 將目標現況納入來源：照舊 422；先納入對這種內容的 error 也擋，所以不再建議它。
    entry = _drifted(
        api, sources_root, "nonobject_adopt.yaml", _LIST_SOURCE, _LIST_WITH_A_TRAILING_SPACE
    )

    code, said, _ = _resolved(api, entry["uid"], "adopt")

    assert (code, "先納入、待修正" in said) == (_UNPROCESSABLE, False)


def test_adopting_a_top_level_list_that_breaks_a_rule_says_no_reason_can_be_given_on_the_page(
    api, sources_root, repo
):
    # 409：這種區塊沒有理由欄，不說「在儲存時填寫略過的理由」。
    entry = _list_breaking_a_rule(api, sources_root, repo, "nonobject_rule_adopt.yaml")

    code, said, _ = _resolved(api, entry["uid"], "adopt")

    assert (code, "儲存" in said, "填不了理由" in said) == (_CONFLICT, False, True)


def test_promoting_a_top_level_list_held_back_by_a_rule_points_to_discarding_it_alone(
    api, sources_root, repo
):
    # 帶 `rule` 的照載；進版被擋時，下一步不是「在儲存時填寫理由」，是只捨棄這一份。
    entry = _list_breaking_a_rule(api, sources_root, repo, "nonobject_rule_promote.yaml")
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt_draft"})

    _, said, _ = _promoted(api)

    _clear_drafts(api)
    assert ("儲存" in said, "只捨棄這一份" in said) == (False, True)


def test_promoting_a_top_level_list_with_an_error_points_to_discarding_it_alone(
    api, sources_root, repo
):
    # 先納入時 .lintrc.toml 把尾隨空白降成警告（照載）；之後拿掉這個檔、預設又是 error，進版被擋在
    # 第 1 層。這一份頁面上改不了，下一步不是「修正後再進版」。
    entry = _drifted(
        api, sources_root, "nonobject_lintrc.yaml", _LIST_SOURCE, _LIST_WITH_A_TRAILING_SPACE
    )
    lintrc = pathlib.Path(repo) / ".lintrc.toml"
    _write_lintrc(repo, '[yaml]\ntrailing_whitespace = "warn"\n')
    try:
        _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt_draft"})
        lintrc.unlink()
        _, said, _ = _promoted(api)
    finally:
        lintrc.unlink(missing_ok=True)
        _clear_drafts(api)

    assert ("修正後再進版" in said, "只捨棄這一份" in said) == (False, True)


def test_adopting_a_json_duplicate_key_into_a_single_value_as_a_draft_is_refused(api, sources_root):
    # json.loads 取後者、解析得過，但 duplicate_key 預設是 error：這種內容的 error 一樣不載入——
    # 訊息是這一節那一種（問題本身＋頁面上改不了），不是 #459 的解析不了。
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "nonobject_duplicate.json", b"1\n", "json")
    pathlib.Path(entry["target"]).write_bytes(b'{"a": 1, "a": 2}\n')

    code, _, added = _adopted_as_a_draft(api, entry["uid"])

    assert (code, added) == (_UNPROCESSABLE, 0)


def test_an_unparsable_target_gets_the_same_refusal_whatever_the_shape_of_the_source(
    api, sources_root
):
    # 護欄（修之前就綠）：解析不了的照 #459 擋，訊息只有一種——不因來源是陣列換另一種說法。
    refusals = []
    for name, content in (
        ("nonobject_unparsable_mapping.yaml", b"count: 1\n"),
        ("nonobject_unparsable_list.yaml", _LIST_SOURCE),
    ):
        entry = _drifted(api, sources_root, name, content, b"- [a\n")
        code, said, _ = _adopted_as_a_draft(api, entry["uid"])
        refusals.append((code, said))

    assert (refusals[0][0], refusals[1] == refusals[0]) == (_UNPROCESSABLE, True)


def test_promoting_a_top_level_list_held_back_by_a_rule_is_refused(api, sources_root, repo):
    # 護欄（修之前就綠）：帶 `rule` 的照載，但頁面上填不了理由，進版照舊被擋。
    entry = _list_breaking_a_rule(api, sources_root, repo, "nonobject_rule_held.yaml")
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt_draft"})

    code, _, _ = _promoted(api)

    _clear_drafts(api)
    assert code == _UNPROCESSABLE


def _label(api, uid):
    detail = _get(api, f"/api/configs/{uid}")
    return f"「{detail['name']}@{detail['hostname']}」（{uid}）"


def _adopt_refused_for_a_rule(api, sources_root, repo):
    _clear_drafts(api)
    entry = _with_rules(api, sources_root, repo, "table_rule_adopt.yaml", _LO_BELOW_HI)
    pathlib.Path(entry["target"]).write_bytes(b"lo: 9\nhi: 5\n")
    _, said, problems = _resolved(api, entry["uid"], "adopt")
    broken = problems[0]["message"] if problems else ""
    return said, (
        f"目標現況違反了規則 lo-below-hi（{broken}），不直接納入來源。"
        "下一步：改走「先納入、待修正」把現況載入草稿，調整數值或在儲存時填寫略過的理由，再進版"
    )


def _promote_refused_for_an_error(api, sources_root, repo):
    entry = _drifted(api, sources_root, "table_error_promote.yaml", b"count: 1\n", b"count: 7 \n")
    lintrc = pathlib.Path(repo) / ".lintrc.toml"
    _write_lintrc(repo, '[yaml]\ntrailing_whitespace = "warn"\n')
    try:
        _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt_draft"})
        lintrc.unlink()
        _, said, _ = _promoted(api)
    finally:
        lintrc.unlink(missing_ok=True)
        _clear_drafts(api)
    return said, (
        f"{_label(api, entry['uid'])}第 1 行沒通過驗證：第 1 行結尾有多餘的空白，整批不進版。"
        "下一步：刪掉行尾的空白或 Tab；修正後再進版"
    )


def _promote_refused_for_a_rule(api, sources_root, repo):
    _clear_drafts(api)
    entry = _with_rules(api, sources_root, repo, "table_rule_promote.yaml", _LO_BELOW_HI)
    pathlib.Path(entry["target"]).write_bytes(b"lo: 9\nhi: 5\n")
    _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt_draft"})
    _, said, _ = _promoted(api)
    _clear_drafts(api)
    return said, (
        f"{_label(api, entry['uid'])}違反了規則 lo-below-hi，而這份草稿沒有略過它的理由，"
        "整批不進版。"
        "下一步：開啟那份 config，調整數值或在儲存時填寫理由，再進版"
    )


@pytest.mark.parametrize(
    "refused",
    [
        pytest.param(_adopt_refused_for_a_rule, id="adopt-rule"),
        pytest.param(_promote_refused_for_an_error, id="promote-error"),
        pytest.param(_promote_refused_for_a_rule, id="promote-rule"),
    ],
)
def test_a_config_with_a_table_keeps_the_words_of_its_refusals(api, sources_root, repo, refused):
    # 護欄（修之前就綠）：頂層是物件的 409 與進版被擋的兩句照舊（修正要求 8），字以 main 2e7275c
    # 為準。
    said, expected = refused(api, sources_root, repo)

    assert said == expected


@pytest.mark.parametrize("action", ["adopt", "promote"])
def test_the_suggestions_for_a_top_level_list_stay_as_the_backend_wrote_them(
    api, sources_root, repo, action
):
    # 護欄（修之前就綠）：帶 `rule` 的建議換成實話是頁面的事，後端的 `problems` 不變（`_absent()`
    # 的字）。
    entry = _list_breaking_a_rule(api, sources_root, repo, f"nonobject_rule_said_{action}.yaml")
    if action == "adopt":
        _, _, problems = _resolved(api, entry["uid"], "adopt")
    else:
        _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt_draft"})
        _, _, problems = _promoted(api)
        _clear_drafts(api)

    assert [problem.get("suggestion") for problem in problems] == [_ABSENT_FIELD_SUGGESTION]


# ── T9：整個清單替換（陣列編輯的後端，#46）────────────────────────────────────


def test_a_draft_can_replace_a_whole_list_and_keeps_the_rest_byte_for_byte(api, sources_root):
    # 介面的增刪調序送的是整個清單；其餘內容（註解、別的鍵）原樣不動，double 清單的新元素帶小數點。
    _clear_drafts(api)
    content = b"# nav\nrecovery:  # order matters\n  - spin\n  - wait\ngains: [0.5]\nspeed: 1\n"
    entry = _onboard(api, sources_root, "list_edit.yaml", content)

    _post(api, "/api/drafts", {
        "uid": entry["uid"], "edits": {"recovery": ["wait", "spin", "pause"], "gains": [0.5, 1]},
    })
    _post(api, "/api/promote", {})

    assert pathlib.Path(entry["target"]).read_bytes() == (
        b"# nav\nrecovery:  # order matters\n  - wait\n  - spin\n  - pause\n"
        b"gains: [0.5, 1.0]\nspeed: 1\n"
    )


# ── T9：改了別的值，目標檔裡沒動過的時間戳照原文寫回（#401）──────────────────────────────

# #334 的 spike 在實際 API 上量到的寫法：帶小數秒的兩種時間戳（小寫 `t`；空白分隔加 `-5`），其中一個
# 在清單裡；另有三種沒被改寫的寫法（`Z`、沒有時區、日期）與一個整數。
_TIMESTAMPS_YAML = (
    b"ts: 2001-12-14t21:59:43.10-05:00\n"
    b"sp: 2001-12-14 21:59:43.10 -5\n"
    b"utc: 2001-12-14T21:59:43Z\n"
    b"naive: 2001-12-14 21:59:43\n"
    b"d: 2001-12-14\n"
    b"n: 1\n"
    b"l: [2001-12-14t21:59:43.10-05:00, 2001-12-14, 1]\n"
)


def _lines_other_than(content, key):
    return [line for line in content.splitlines(keepends=True) if not line.startswith(key + b":")]


@pytest.mark.parametrize(
    ("path", "value"),
    [("n", 2), ("ts", "2001-12-15T00:00:00Z")],
    ids=["change-n", "change-ts-to-a-string"],
)
def test_promoting_another_value_keeps_untouched_timestamps_in_the_target_as_written(
    api, sources_root, path, value
):
    # 流程 A 只改 n、流程 C 把 ts 改成字串：存草稿、進版後讀目標檔。被改那一行怎麼寫由函式庫決定
    # （T6），其餘每一行逐位元組不動——包括 `sp` 與沒有送出的清單 `l` 裡的時間戳。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, f"untouched_timestamps_{path}.yaml", _TIMESTAMPS_YAML)

    _promote_value(api, entry["uid"], path, value)

    written = pathlib.Path(entry["target"]).read_bytes()
    key = path.encode()
    assert _lines_other_than(written, key) == _lines_other_than(_TIMESTAMPS_YAML, key)


# ── F15／F16：送進來的字串值進版後讀回相同；無法無損表示 → 422、草稿與來源不動 ──────────


def _onboard_ini(api, sources_root, name, content):
    _set_session(api)
    source = _write_source(sources_root, name, content)
    payload = {"source_path": source, "format": "ini", "ambiguity_note": ""}
    return _post(api, "/api/configs", payload)


def test_a_multiline_string_saved_as_a_draft_is_read_back_unchanged_after_promote(
    api, sources_root
):
    # F15：含換行的字串從 API 進去、進版、再讀回來要一字不差；目標檔裡兩行都在。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f15_multiline.yaml", b"notes: v\ncount: 1\n")

    _promote_value(api, entry["uid"], "notes", "第一行\n第二行")

    detail = _get(api, f"/api/configs/{entry['uid']}")
    target = pathlib.Path(entry["target"]).read_text(encoding="utf-8")
    assert (detail["values"]["notes"], "第二行" in target) == ("第一行\n第二行", True)


def test_an_ini_string_with_a_hash_and_a_comma_is_read_back_unchanged_after_promote(
    api, sources_root
):
    # F16：`#` 不是註解、逗號不是清單——讀回的值與型別都要是寫進去的那個字串。
    _clear_drafts(api)
    entry = _onboard_ini(api, sources_root, "f16_hash_comma.ini", b"[s]\nname = v\n")

    _promote_value(api, entry["uid"], "s.name", "a, b #c")

    read = _get(api, f"/api/configs/{entry['uid']}")["values"]["s"]["name"]
    assert (read, isinstance(read, str)) == ("a, b #c", True)


def test_an_ini_draft_with_a_newline_is_refused_and_the_other_drafts_stay(api, sources_root):
    # B1：ini 不支援多行值 → 422 說明欄位與下一步；既有草稿原樣、來源複本不變。
    _clear_drafts(api)
    other = _onboard(api, sources_root, "f16_other.yaml")
    _post(api, "/api/drafts", {"uid": other["uid"], "edits": {"max_vel": 1.2}})
    entry = _onboard_ini(api, sources_root, "f16_newline.ini", b"[s]\nname = v\n")
    before = _get(api, "/api/drafts")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"s.name": "a\nb"}})

    after = _get(api, "/api/drafts")
    value = _get(api, f"/api/configs/{entry['uid']}")["values"]["s"]["name"]
    assert (exc.value.code, after, value) == (_UNPROCESSABLE, before, "v")
    problem = _detail(exc.value)["problems"][0]
    assert (problem["path"], "多行" in problem["message"]) == ("s.name", True)


# ── F19：白名單維護拒絕解析不出唯一位置的前綴 ───────────────────────────────────────────


def test_adding_a_prefix_hidden_behind_a_symlink_loop_is_refused(api, tmp_path):
    # F19-3：前綴字串乾淨（沒有 `..`），`..` 藏在連結 `esc → loop/../link_out` 的內容裡 → 要 422，
    # 不是 200 把外面的目錄放進白名單；prefixes 不變。
    _set_session(api)  # developer
    inside = tmp_path / "f19_inside"
    outside = tmp_path / "f19_outside"
    inside.mkdir()
    outside.mkdir()
    (inside / "loop").symlink_to(inside / "loop")
    (inside / "link_out").symlink_to(outside)
    (inside / "esc").symlink_to("loop/../link_out")
    before = _get(api, "/api/allowed-roots")["prefixes"]

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/allowed-roots", {"prefix": str(inside / "esc")})

    after = _get(api, "/api/allowed-roots")["prefixes"]
    assert (exc.value.code, after) == (_UNPROCESSABLE, before)


def test_get_roots_marks_a_root_that_cannot_be_resolved_instead_of_showing_a_fake_path(
    api, repo, tmp_path
):
    # F19-5：手寫一筆經過連結迴圈的根 → `resolved` 為 null、`problem` 說原因；
    # 正常的根照舊、problem 為 null。
    inside = tmp_path / "f19v_inside"
    outside = tmp_path / "f19v_outside"
    inside.mkdir()
    outside.mkdir()
    (inside / "loop").symlink_to(inside / "loop")
    (inside / "link_out").symlink_to(outside)
    (inside / "esc").symlink_to("loop/../link_out")
    roots_path = pathlib.Path(repo, "allowed-roots.toml")
    original = roots_path.read_text(encoding="utf-8")
    roots_path.write_text(
        original + f'\n[[roots]]\nprefix = "{inside / "esc"}"\n'
        'added_by = "seed"\nadded_at = "2026-01-01T00:00:00Z"\n',
        encoding="utf-8",
    )
    try:
        roots = _get(api, "/api/allowed-roots")["roots"]
        unstable = next(r for r in roots if r["prefix"] == str(inside / "esc"))
        normal = next(r for r in roots if r["prefix"] != str(inside / "esc"))
        assert (unstable["resolved"], "解析不出唯一" in unstable["problem"]) == (None, True)
        assert (normal["problem"], normal["resolved"] is not None) == (None, True)
    finally:
        roots_path.write_text(original, encoding="utf-8")


# ── F14：讀目標現況要有和 digest 同一套守門（不卡、不吃記憶體、不跟連結）─────────────────────


def _release_fifo_reader(fifo):
    """修正前 server 的 open(FIFO) 會卡住等寫端：以非阻塞方式開寫端再關，讓讀端拿到 EOF 回來
    （收尾用，免得一個 worker 永遠卡著）。修正後沒有讀端在等，開寫端會 ENXIO，忽略。"""
    with contextlib.suppress(OSError):
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))


def _onboarded_with_fifo_target(api, sources_root, name):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, name, b"count: 1\n")
    target = pathlib.Path(entry["target"])
    target.unlink()
    os.mkfifo(target)
    return entry, target


def test_a_fifo_target_does_not_hang_the_detail_endpoint_and_is_named(api, sources_root):
    # F14-1：目標被換成具名管道 → 時限內回應、target_values 為 null、target_error 指名具名管道。
    entry, target = _onboarded_with_fifo_target(api, sources_root, "f14_fifo.yaml")

    try:
        detail = _get(api, f"/api/configs/{entry['uid']}")
    finally:
        _release_fifo_reader(str(target))

    assert (detail["target_values"], "具名管道" in (detail["target_error"] or "")) == (None, True)


def test_an_oversized_target_is_named_not_parsed(api, sources_root):
    # F14-2：超過上限的目標不讀進解析器——target_error 指名太大、target_values 為 null。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f14_big.yaml", b"count: 1\n")
    pathlib.Path(entry["target"]).write_bytes(b"a" * (10 * 1024 * 1024 + 1))

    detail = _get(api, f"/api/configs/{entry['uid']}")

    assert (detail["target_values"], "太大" in (detail["target_error"] or "")) == (None, True)


def test_a_symlinked_target_is_reported_the_same_way_in_the_detail_and_the_list(api, sources_root):
    # F14-3：列上的掃描拒絕連結（digest）；欄位表不可以跟著連結把別的檔的值顯示出來——兩邊要一致。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f14_link.yaml", b"count: 1\n")
    real = pathlib.Path(_write_source(sources_root, "f14_link_real.yaml", b"count: 7\n"))
    target = pathlib.Path(entry["target"])
    target.unlink()
    target.symlink_to(real)

    detail = _get(api, f"/api/configs/{entry['uid']}")
    row = next(r for r in _get(api, "/api/configs") if r["uid"] == entry["uid"])

    assert (detail["target_values"], "符號連結" in (detail["target_error"] or "")) == (None, True)
    assert row["state"] is None and "符號連結" in row["error"]


def test_adopting_a_fifo_target_is_refused_by_name_and_does_not_hang(api, sources_root):
    # F14-4：「將目標現況納入來源」遇到具名管道 → 422 指名，不卡住。
    entry, target = _onboarded_with_fifo_target(api, sources_root, "f14_adopt.yaml")

    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})
    finally:
        _release_fifo_reader(str(target))

    assert (exc.value.code, "具名管道" in _detail(exc.value)) == (_UNPROCESSABLE, True)


def test_a_missing_target_still_gives_two_nulls(api, sources_root):
    # F14-6（守門）：不存在是合法狀態（未部署），不是錯。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f14_missing.yaml", b"count: 1\n")
    pathlib.Path(entry["target"]).unlink()

    detail = _get(api, f"/api/configs/{entry['uid']}")

    assert (detail["target_values"], detail["target_error"]) == (None, None)


def test_overwriting_a_fifo_target_is_refused_by_name_and_the_fifo_stays(api, sources_root):
    # 定案 1：以來源覆蓋遇到具名管道 → 422 指名、管道沒被換掉、不卡住。
    entry, target = _onboarded_with_fifo_target(api, sources_root, "f14_overwrite.yaml")

    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "overwrite"})
    finally:
        _release_fifo_reader(str(target))

    still_fifo = stat.S_ISFIFO(os.lstat(target).st_mode)
    named = "具名管道" in _detail(exc.value)
    assert (exc.value.code, named, still_fifo) == (_UNPROCESSABLE, True, True)


def test_an_unreadable_target_is_named_as_unreadable_not_missing(api, sources_root):
    # 定案 4：權限不足不能混成「不存在」——target_error 指名讀不出來、target_values 為 null。
    if os.geteuid() == 0:
        pytest.skip("root 不受權限限制，驗不到")
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "f14_unreadable.yaml", b"count: 1\n")
    target = pathlib.Path(entry["target"])
    target.chmod(0)
    try:
        detail = _get(api, f"/api/configs/{entry['uid']}")
    finally:
        target.chmod(0o644)

    assert (detail["target_values"], "讀不出來" in (detail["target_error"] or "")) == (None, True)


# ── 草稿有主人（ADR-00000032，第 5 批 F22）────────────────────────────────────────


def test_drafts_say_who_saved_them_and_whether_that_is_this_browser(api, sources_root):
    # saved_by／touched_by 跟著每份草稿回來；mine 依送請求的瀏覽器身分判；同名同 email 的另一罐
    # cookie 是另一個瀏覽器身分（another_browser），票值不出現在回應裡。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "owners.yaml", b"count: 1\n")
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})
    twin = _another_browser()
    _request_as(twin, api, "/api/session", {"name": "陳小明", "email": "ming@example.com"})
    _request_as(twin, api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 3}})

    seen_by_me = _get(api, "/api/drafts")["drafts"][0]
    seen_by_twin, _ = _open_json(twin, f"{api}/api/drafts", "GET", None)
    detail = _get(api, f"/api/configs/{entry['uid']}")
    _clear_drafts(api)

    assert (seen_by_me["saved_by"]["name"], seen_by_me["saved_by"]["mine"],
            seen_by_me["saved_by"]["another_browser"]) == ("陳小明", False, True)
    assert [(p["mine"], p["another_browser"]) for p in seen_by_me["touched_by"]] == [
        (True, False), (False, True)
    ]
    assert seen_by_twin["drafts"][0]["saved_by"]["mine"] is True
    assert detail["draft_saved_by"]["name"] == "陳小明"
    assert [p["name"] for p in detail["draft_touched_by"]] == ["陳小明", "陳小明"]
    assert "ticket" not in json.dumps(seen_by_me) and "cm_browser" not in json.dumps(detail)


def test_exiting_lists_the_drafts_per_participant_and_still_clears_them_all(api, sources_root):
    # 退出仍清掉目前全部共用草稿（含別人參與的）；未確認的 409 逐人列（同一份多人參與各計一次），
    # 另給不重複總數。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "exit_owners.yaml", b"count: 1\n")
    other = _another_browser()
    _request_as(other, api, "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
    _request_as(other, api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})
    session = _lock(api)
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 3}}, session["token"])
    try:
        code, detail = _exit(api, token=session["token"])
        confirmed_code, left = _exit(api, confirmed=True, token=session["token"])
        remaining = _get(api, "/api/drafts")["count"]
    finally:
        if _lock(api, "GET")["held"]:
            _lock(api, "DELETE", payload={"token": session["token"]})
        _set_session(api)
        _clear_drafts(api)

    by_owner = [(o["name"], o["mine"], o["count"]) for o in detail["by_owner"]]
    assert (code, detail["kind"], detail["drafts"], detail["distinct"]) == (
        _CONFLICT, "confirm_required", 1, 1
    )
    assert by_owner == [("林巡檢", False, 1), ("陳小明", True, 1)]
    assert (confirmed_code, left["cleared_drafts"], remaining) == (200, 1, 0)


def test_promoting_with_a_stale_signature_is_refused_and_changes_nothing(api, sources_root, repo):
    # 確認期間草稿變了：帶著確認當下的簽章進版 → 409 drafts_changed，HEAD、目標、草稿都不變；
    # 簽章相符 → 200；不帶 expected 照舊。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "signature.yaml", b"count: 1\n")
    session = _lock(api)
    _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}}, session["token"])
    stale = [{"uid": entry["uid"], "sha": "0" * 64}]
    head_before = _head(repo)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(api, "/api/promote", {"expected": stale}, session["token"])
        refused = (exc.value.code, _detail(exc.value)["kind"], _head(repo) == head_before,
                   pathlib.Path(entry["target"]).read_bytes(), _get(api, "/api/drafts")["count"])
        current = _get(api, "/api/drafts")["drafts"][0]["sha"]
        promoted = _post(api, "/api/promote",
                         {"expected": [{"uid": entry["uid"], "sha": current}]}, session["token"])
    finally:
        _lock(api, "DELETE", payload={"token": session["token"]})
        _set_session(api)
        _clear_drafts(api)

    assert refused == (_CONFLICT, "drafts_changed", True, b"count: 1\n", 1)
    assert promoted["promoted"] == [entry["uid"]]


def test_history_shows_the_promoter_as_author_and_the_drafters_in_the_body(api, sources_root):
    # 別人存的草稿由我進版：紀錄 author 是我，drafted_by 列出那個人；同名另一個瀏覽器身分標出來，
    # 票值不出現。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "drafted_by.yaml", b"count: 1\n")
    other = _another_browser()
    _request_as(other, api, "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
    _request_as(other, api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})
    twin = _another_browser()
    _request_as(twin, api, "/api/session", {"name": "陳小明", "email": "ming@example.com"})
    _request_as(twin, api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 3}})

    _post(api, "/api/promote", {})
    newest = _get(api, f"/api/configs/{entry['uid']}/history")[0]

    assert newest["author"] == "陳小明 <ming@example.com>"
    assert [(d["name"], d["another_browser"]) for d in newest["drafted_by"]] == [
        ("林巡檢", False), ("陳小明", True)
    ]
    assert "drafted-by: 林巡檢 <lin@example.com>" in newest["body"]
    assert "ticket" not in json.dumps(newest) and "cm_browser" not in newest["body"]


# ── T9：可選的 access log（F8 決定 C）─────────────────────────────────────────
# 每個請求在 stderr 記一行、就六欄；路徑去掉 query string、控制字元跳脫；cookie／token／header／body
# 一律不進紀錄。預設沒開就一行都沒有。
_ACCESS_LINE = re.compile(
    r"^access \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z (\S+) (\S+) (\d{3}) (\d+)ms$"
)


def _access_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith("access ")]


def _wait_lines(lines: list[str], deadline_s: float = 3.0) -> list[str]:
    """紀錄是在回應送出**之後**才寫的：客戶端收到回應時那一行可能還沒進來，等它出現。"""
    end = time.monotonic() + deadline_s
    while not lines and time.monotonic() < end:
        time.sleep(0.05)
    return list(lines)


def _fields(line: str) -> tuple[str, str, str]:
    match = _ACCESS_LINE.match(line)
    assert match, line
    return match.group(1), match.group(2), match.group(3)


def test_the_access_log_writes_one_line_per_request_and_keeps_the_secrets_out(api_logging):
    request = urllib.request.Request(
        f"{api_logging.url}/api/session/lock?token=QUERY_SECRET",
        headers={"Cookie": "cm_browser=COOKIE_SECRET", _EDITING_HEADER: "HEADER_SECRET"},
    )
    with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
        response.read()

    lines = _wait_lines(api_logging.lines)
    err = "\n".join(lines)
    secrets = ("QUERY_SECRET", "COOKIE_SECRET", "HEADER_SECRET", "token=", "cm_browser")
    leaked = [secret for secret in secrets if secret in err]
    assert ([_fields(line) for line in lines], leaked) == (
        [("GET", "/api/session/lock", "200")], []
    )


def test_without_the_access_log_no_request_is_recorded(api, capfd):
    capfd.readouterr()
    _get(api, "/api/session/lock")
    time.sleep(0.3)  # 給「晚一點才寫」的紀錄機會出現——沒開就不該有

    assert _access_lines(capfd.readouterr().err) == []


def test_the_access_log_escapes_control_characters_in_the_path(api_logging):
    # 路徑裡的換行不能變成第二行（偽造紀錄）：跳脫成 \x0a，仍是一行。
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(api_logging.url, "/api/configs/a%0Ab")

    lines = _wait_lines(api_logging.lines)
    err = "\n".join(lines)
    assert (len(lines), "a\nb" in err) == (1, False)
    assert _fields(lines[0]) == ("GET", "/api/configs/a\\x0ab", str(exc.value.code))


def test_the_access_log_records_a_structured_500_once(api_logging, repo):
    list_path = pathlib.Path(repo) / "config-list.toml"
    original = list_path.read_text(encoding="utf-8")
    list_path.write_text("this is not valid toml {[\n", encoding="utf-8")
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _get(api_logging.url, "/api/configs")
    finally:
        list_path.write_text(original, encoding="utf-8")

    lines = _wait_lines(api_logging.lines)
    assert (exc.value.code, [_fields(line) for line in lines]) == (
        _SERVER_ERROR, [("GET", "/api/configs", "500")]
    )


# ── T9：候選數預覽與加入同一判準（第 6 批 F30／F4）───────────────────────────
# 預覽先過與加入同一條 check_prefix（相對路徑在任何解析之前就拒絕），再以 stable_realpath 解析；
# 解析不出唯一位置只引用輸入的前綴，不印沒解析完的假路徑。


def _candidate_refused(api, prefix) -> dict:
    """候選數預覽 `prefix` 預期被拒，回結構化 detail。"""
    query = urllib.parse.urlencode({"prefix": str(prefix)})
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(api, f"/api/candidate-count?{query}")
    assert exc.value.code == _UNPROCESSABLE
    return _detail(exc.value)


def _unstable_prefix(tmp_path) -> pathlib.Path:
    """F19-3 的樣板：`esc → loop/../link_out`，字面乾淨、解析不出唯一位置。"""
    inside = tmp_path / "f30_inside"
    outside = tmp_path / "f30_outside"
    inside.mkdir()
    outside.mkdir()
    (inside / "loop").symlink_to(inside / "loop")
    (inside / "link_out").symlink_to(outside)
    (inside / "esc").symlink_to("loop/../link_out")
    return inside / "esc"


def test_a_candidate_count_for_an_unstable_prefix_names_only_what_was_typed(api, tmp_path):
    _set_session(api)  # developer
    prefix = _unstable_prefix(tmp_path)

    detail = _candidate_refused(api, prefix)

    message = detail["message"]
    assert (detail["kind"], str(prefix) in message, "link_out" in message, "→" in message) == (
        "unstable", True, False, False
    )


def test_preview_and_add_refuse_an_unstable_prefix_for_the_same_reason(api, tmp_path):
    _set_session(api)  # developer
    prefix = _unstable_prefix(tmp_path)
    preview = _candidate_refused(api, prefix)["message"]

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/allowed-roots", {"prefix": str(prefix)})

    added = _detail(exc.value)
    reason = "解析不出唯一的真正位置"
    assert (exc.value.code, reason in preview, reason in added) == (_UNPROCESSABLE, True, True)


def test_a_relative_candidate_prefix_is_refused_before_any_resolving(api):
    # F4：相對路徑不能先接上服務的工作目錄再說「不存在」——直接說要絕對路徑。
    _set_session(api)  # developer

    detail = _candidate_refused(api, "srv/cm")

    message = detail["message"]
    assert (
        detail["kind"],
        "以 / 開頭的絕對路徑" in message,
        "/opt/config_manager" in message,
        "→" in message,
    ) == ("invalid_prefix", True, False, False)


def test_a_candidate_prefix_with_nul_is_refused_with_a_readable_escape(api):
    _set_session(api)  # developer

    detail = _candidate_refused(api, "/srv/x\x00y")

    assert (detail["kind"], "\\x00" in detail["message"], "\x00" in detail["message"]) == (
        "invalid_prefix", True, False
    )


def test_a_candidate_prefix_that_is_a_symlink_to_a_real_directory_is_counted(api, tmp_path):
    # 「正常絕對路徑不受影響」：前綴本身是指向真目錄的連結（解析穩定）照數。
    _set_session(api)  # developer
    real = tmp_path / "f4_real"
    real.mkdir()
    (real / "a.yaml").write_text("x", encoding="utf-8")
    link = tmp_path / "f4_link"
    link.symlink_to(real)

    query = urllib.parse.urlencode({"prefix": str(link)})
    result = _get(api, f"/api/candidate-count?{query}")

    assert result == {"count": 1, "capped": False}


# ── T9：偵測的語法錯誤說原因、格式選錯列候選（第 7 批 F2）────────────────────


def test_inspect_with_the_wrong_format_lists_the_formats_that_parse(api, sources_root):
    source = _write_source(sources_root, "f2_actually.toml", b'name = "x"\ncount = 3\n')

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/inspect", {"source_path": source, "format": "json"})

    detail = _detail(exc.value)
    message = detail["message"]
    assert (
        exc.value.code,
        detail["line"],
        "內容也可解析為 toml" in message,
        "請確認是否應改選" in message,
        message.count("（第"),
    ) == (_UNPROCESSABLE, 1, True, True, 1)


def test_inspect_a_broken_file_names_the_parser_reason_without_a_format_suggestion(
    api, sources_root
):
    source = _write_source(sources_root, "f2_broken.yaml", b"a: [1, 2\nb: 3\n")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/inspect", {"source_path": source, "format": "yaml"})

    message = _detail(exc.value)["message"]
    assert ("expected ',' or ']'" in message, "改選" in message) == (True, False)


# ── T9：JSON 的 NaN、Infinity、-Infinity 具名拒絕（#515）─────────────────────────────
# 修之前偵測回 200（run 47732066823）、存草稿存下（讀碼推論）。偵測的建議是改值那一句，不換成
# 格式候選句（F2 的例外）；存草稿的 422 指名那個欄位。


def _inspected(api, source, fmt):
    """偵測，回 (狀態碼, 回應或 detail)：修之前回 200，紅在斷言而不是 DID NOT RAISE。"""
    try:
        return 200, _post(api, "/api/inspect", {"source_path": source, "format": fmt})
    except urllib.error.HTTPError as error:
        return error.code, _detail(error)


def test_inspect_a_json_with_nan_names_it_and_suggests_changing_the_value(api, sources_root):
    source = _write_source(sources_root, "nan_515.json", b'{"a": NaN, "b": 1}\n')

    code, detail = _inspected(api, source, "json")

    message = str(detail.get("message", ""))
    assert (
        code,
        detail.get("line"),
        "「NaN」" in message,
        "改成數字、字串或 null" in message,
        "改選" in message,
        message.count("（第"),
    ) == (_UNPROCESSABLE, 1, True, True, False, 1)


@pytest.mark.parametrize("written", ["NaN", "Infinity", "-Infinity"])
def test_a_draft_with_a_literal_nan_or_infinity_is_refused_naming_the_field(
    api, sources_root, repo, written
):
    # 經 API 寫（協調工作階段 12/7 定）：測試端的 json.dumps 把 float 的 nan、inf 寫成字面的
    # NaN、Infinity、-Infinity。修之前存得下，開頭與 finally 都清草稿，不留給下一則。
    content = b'{"a": 1.5}\n'
    _clear_drafts(api)
    try:
        entry = _onboard_as(api, sources_root, f"draft_515_{written}.json", content, "json")
        before = _get(api, "/api/drafts")
        code, detail = _saved_or_refused(api, entry["uid"], {"a": float(written)})
        after = _get(api, "/api/drafts")
    finally:
        _clear_drafts(api)

    assert (code, _problem_paths(detail), after == before, _source_copy(repo, entry)) == (
        _UNPROCESSABLE,
        ["a"],
        True,
        content,
    )


# ── T9：YAML 1.2 是字串的 `=`、`<<`、`!!str` 讀成字串（#473）──────────────────────
# 需求檔 §6.3「明確指定 YAML 1.2」：1.2 的 core schema 沒有 value、merge 兩種型別，裸 `=`、`<<`
# 是字串；`!!str 0x1F` 明寫成字串。ruamel（typ='rt'）照 1.1 讀成帶標籤的物件，轉不了 JSON，單筆
# 內容回裸 500。這幾則用這一則自己的服務：修之前這幾份若放進共用的設定庫，別則的搜尋命中它們
# 時也會 500（讀碼推論），紅燈就不只出在這幾則。

_YAML12_ONE_EACH = [
    pytest.param(b"eq: =\n", "eq", "=", id="value"),
    pytest.param(b"mg: <<\n", "mg", "<<", id="merge"),
    pytest.param(b"s: !!str 0x1F\n", "s", "0x1F", id="str"),
]
_YAML12_ALL = b"eq: =\nmg: <<\ns: !!str 0x1F\n"
_YAML12_READ = {"eq": "=", "mg": "<<", "s": "0x1F"}
_YAML12_TYPES = {"eq": "string", "mg": "string", "s": "string"}


def _detail_or_status(api, path):
    """GET 的回應；讀不了時回狀態碼（修之前轉不了 JSON，是 500）。不丟例外，紅在斷言。"""
    try:
        return _get(api, path)
    except urllib.error.HTTPError as error:
        return error.code


def _picked(detail, *paths):
    """回應裡這幾個欄位（`a.b` 是巢狀的）；回應是狀態碼時原樣回它。"""
    if isinstance(detail, int):
        return detail
    picked = []
    for path in paths:
        value = detail
        for key in path.split("."):
            value = value[key]
        picked.append(value)
    return tuple(picked)


@pytest.mark.parametrize(("content", "key", "read"), _YAML12_ONE_EACH)
def test_a_value_that_is_a_string_in_yaml_1_2_reads_back_as_a_string(
    own_api, fresh_sources, content, key, read
):
    # 三份檔各一個值：單筆內容回 200，值是字串、型別是 string。
    entry = _onboard_as(own_api, fresh_sources, f"yaml12_{key}.yaml", content, "yaml")

    detail = _detail_or_status(own_api, f"/api/configs/{entry['uid']}")

    assert _picked(detail, "values", "types") == ({key: read}, {key: "string"})


def test_a_target_edited_to_yaml_1_2_strings_reads_back_as_strings(own_api, fresh_sources):
    # 來源沒有、目標在介面外被改成含這三個值：目標現況的值是字串、型別是 string。
    entry = _drifted(own_api, fresh_sources, "yaml12_target.yaml", edited=_YAML12_ALL)

    detail = _detail_or_status(own_api, f"/api/configs/{entry['uid']}")

    assert _picked(detail, "target_values", "target_types") == (_YAML12_READ, _YAML12_TYPES)


def test_the_imported_version_reads_yaml_1_2_strings_as_strings(own_api, fresh_sources):
    # 歷史的一版（納管那一版）：那一版與現況（current）的值都是字串、型別是 string。
    entry = _onboard_as(own_api, fresh_sources, "yaml12_history.yaml", _YAML12_ALL, "yaml")
    sha = _history(own_api, entry["uid"], "import")[0]["sha"]

    version = _detail_or_status(own_api, f"/api/configs/{entry['uid']}/history/{sha}")

    assert _picked(version, "values", "types", "current.values", "current.types") == (
        _YAML12_READ, _YAML12_TYPES, _YAML12_READ, _YAML12_TYPES,
    )


@pytest.mark.parametrize(
    ("query", "key", "read"),
    [
        pytest.param("eq", "eq", "=", id="name-value"),
        pytest.param("mg", "mg", "<<", id="name-merge"),
        pytest.param("0x1F", "s", "0x1F", id="value-str"),
    ],
)
def test_searching_a_yaml_1_2_string_parameter_returns_its_value_as_a_string(
    own_api, fresh_sources, query, key, read
):
    # 以參數名稱（eq、mg）或參數值（0x1F）命中：回 200，命中的參數值是字串。
    entry = _onboard_as(own_api, fresh_sources, "yaml12_search.yaml", _YAML12_ALL, "yaml")

    result = _detail_or_status(own_api, f"/api/search?{urllib.parse.urlencode({'q': query})}")

    params = result if isinstance(result, int) else [
        hit["params"] for hit in result["hits"] if hit["uid"] == entry["uid"]
    ]
    assert params == [[{"path": key, "value": read}]]


def test_a_draft_reads_yaml_1_2_strings_back_as_strings(own_api, fresh_sources):
    # 存了草稿（只改 n）：draft_values 裡這三個值是字串。
    content = _YAML12_ALL + b"n: 1\n"
    entry = _onboard_as(own_api, fresh_sources, "yaml12_draft.yaml", content, "yaml")
    _post(own_api, "/api/drafts", {"uid": entry["uid"], "edits": {"n": 2}})

    detail = _detail_or_status(own_api, f"/api/configs/{entry['uid']}")

    assert _picked(detail, "draft_values") == ({**_YAML12_READ, "n": 2},)


def test_inspect_types_yaml_1_2_strings_as_string(own_api, fresh_sources):
    # 納管預覽的型別和單筆內容一致（§6.3「納管時顯示每個值的解析型別供使用者確認」）。
    _set_session(own_api)
    source = _write_source(fresh_sources, "yaml12_inspect.yaml", _YAML12_ALL)

    preview = _post(own_api, "/api/inspect", {"source_path": source, "format": "yaml"})

    assert preview["types"] == _YAML12_TYPES


# ── T9：清單整份送回時，目標檔裡沒改的日期、時間戳照原文寫回（#475）───────────────────────
# 照頁面的規則送：取 `GET` 回應的 `values.l`、只換第三個元素，整份經 `POST /api/drafts` 送回（沒改的
# 日期、時間戳送回的是 GET 給的字串，#383 的 currentValue），存草稿、進版後讀目標檔。


@pytest.mark.parametrize(
    ("fmt", "content", "expected"),
    [
        pytest.param(
            "yaml",
            b"l: [2001-12-14t21:59:43.10-05:00, 2001-12-14, 1]\n",
            b"l: [2001-12-14t21:59:43.10-05:00, 2001-12-14, 2]\n",
            id="yaml",
        ),
        pytest.param(
            "toml",
            b"l = [1979-05-27T07:32:00-08:00, 1979-05-27, 1]\n",
            b"l = [1979-05-27T07:32:00-08:00, 1979-05-27, 2]\n",
            id="toml",
        ),
    ],
)
def test_promoting_a_list_sent_back_whole_keeps_its_untouched_dates_in_the_target_as_written(
    api, sources_root, fmt, content, expected
):
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, f"dates_in_a_list.{fmt}", content, fmt)
    sent = _get(api, f"/api/configs/{entry['uid']}")["values"]["l"]
    sent[2] = 2

    _promote_value(api, entry["uid"], "l", sent)

    assert pathlib.Path(entry["target"]).read_bytes() == expected


# ── T9：TOML 陣列整份送回時，目標檔裡沒改的格、分行、註解與行內表格照原文寫回（#480）─────────────
# 照頁面的規則送：取 `GET` 回應的 `values.l`、只改第二格，整份經 `POST /api/drafts` 送回，
# 存草稿、進版後讀目標檔。


def test_promoting_a_multiline_toml_array_keeps_its_lines_and_comments_in_the_target(
    api, sources_root
):
    _clear_drafts(api)
    content = b"l = [\n  1,  # one\n  2,  # two\n]\n"
    entry = _onboard_as(api, sources_root, "commented_array.toml", content, "toml")
    sent = _get(api, f"/api/configs/{entry['uid']}")["values"]["l"]
    sent[1] = 3

    _promote_value(api, entry["uid"], "l", sent)

    assert pathlib.Path(entry["target"]).read_bytes() == b"l = [\n  1,  # one\n  3,  # two\n]\n"


def test_promoting_a_toml_array_of_inline_tables_keeps_it_inline_in_the_target(api, sources_root):
    _clear_drafts(api)
    content = b"l = [{a = 1}, {a = 2}]\n"
    entry = _onboard_as(api, sources_root, "inline_tables.toml", content, "toml")
    sent = _get(api, f"/api/configs/{entry['uid']}")["values"]["l"]
    sent[1]["a"] = 3

    _promote_value(api, entry["uid"], "l", sent)

    assert pathlib.Path(entry["target"]).read_bytes() == b"l = [{a = 1}, {a = 3}]\n"


# ── T9：TOML 的 `[[表格陣列]]` 整份送回時，目標檔裡沒改的條目照原文（#518）────
# 照頁面的規則送：取 `GET` 回應的 `values.cam` 照案例改，整份經
# `POST /api/drafts` 送回。原樣送回照 #517 的回應驗（內容和來源相同、
# 沒有存草稿）；其餘進版後讀目標檔。修之前整段重建：`# 前`、`'rear'`、
# `0x1E`、`[other]` 前的空行都不見（run 47729886264）。

_CAMS_TOML = (
    "# 攝影機\n\n"
    '[[cam]]\nname = "front"  # 前\nfps = 30\nsince = 2001-12-14\n\n'
    "[[cam]]\nname = 'rear'\nfps = 0x1E\n\n"
    "[other]\nx = 1\n"
)
# 條目裡的子表格（`_AOT_SUB` 是 #514 的，多一行 title）
_CAM_LENSES = (
    '[[cam]]\nname = "front"\n[cam.lens]\nmm = 50  # 標準\n\n'
    "[[cam]]\nname = 'rear'\n[cam.lens]\nmm = 0x23\n"
)


def _onboarded_cams(api, sources_root, name, content):
    """納管 toml 的 `content`，回 (納管條目, `GET` 給的 `values.cam`)。"""
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, content.encode(), "toml")
    return entry, _get(api, f"/api/configs/{entry['uid']}")["values"]["cam"]


@pytest.mark.parametrize(
    ("name", "content"),
    [
        pytest.param("aot_same_comments.toml", _CAMS_TOML, id="comments"),
        pytest.param("aot_same_subtables.toml", _CAM_LENSES, id="subtables"),
    ],
)
def test_a_toml_array_of_tables_sent_back_unchanged_stores_no_draft(
    api, sources_root, name, content
):
    # 寫出和來源逐字相同 → #517 的回應：200、說內容和來源相同、沒有存草稿。
    # 修之前寫成改寫過的文字、存得下草稿（推論：main 上存下的就是探測量到的
    # 改寫文字）。
    entry, sent = _onboarded_cams(api, sources_root, name, content)
    payload = {"uid": entry["uid"], "edits": {"cam": sent}}

    code, text = _answered(lambda: _post(api, "/api/drafts", payload))

    kept = entry["uid"] in _draft_uids(api)
    assert (code, *_says_not_saved(text), kept) == (200, True, True, False)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        pytest.param(
            ("aot_changed.toml", _CAMS_TOML, lambda cams: [{**cams[0], "fps": 60}, cams[1]]),
            _CAMS_TOML.replace("fps = 30", "fps = 60"),
            id="one-value-changed",
        ),
        pytest.param(
            ("aot_reordered.toml", _CAMS_TOML, lambda cams: [cams[1], cams[0]]),
            "# 攝影機\n\n[[cam]]\nname = 'rear'\nfps = 0x1E\n\n"
            '[[cam]]\nname = "front"  # 前\nfps = 30\nsince = 2001-12-14\n\n'
            "[other]\nx = 1\n",
            id="reordered",
        ),
        pytest.param(
            ("aot_first_removed.toml", _CAMS_TOML, lambda cams: [cams[1]]),
            "# 攝影機\n\n[[cam]]\nname = 'rear'\nfps = 0x1E\n\n[other]\nx = 1\n",
            id="first-removed",
        ),
        pytest.param(
            (
                "aot_subtable_changed.toml",
                _CAM_LENSES,
                lambda cams: [cams[0], {**cams[1], "lens": {"mm": 24}}],
            ),
            _CAM_LENSES.replace("mm = 0x23", "mm = 24"),
            id="subtable-changed",
        ),
    ],
)
def test_promoting_a_toml_array_of_tables_keeps_its_untouched_entries_in_the_target(
    api, sources_root, given, expected
):
    # `given` 是（來源檔名, 來源內容, 怎麼改 GET 給的 cam）。
    name, content, change = given
    entry, sent = _onboarded_cams(api, sources_root, name, content)

    _promote_value(api, entry["uid"], "cam", change(sent))

    assert pathlib.Path(entry["target"]).read_text(encoding="utf-8") == expected


def test_promoting_a_toml_array_of_tables_with_an_appended_entry_keeps_the_existing_lines(
    api, sources_root
):
    # 新增的條目怎麼寫不規定：只比原文每一行依序都在目標檔裡，與進版後
    # 讀回的 cam。
    entry, sent = _onboarded_cams(api, sources_root, "aot_appended.toml", _CAMS_TOML)
    sent.append({"name": "side", "fps": 10})

    _promote_value(api, entry["uid"], "cam", sent)

    rest = iter(pathlib.Path(entry["target"]).read_text(encoding="utf-8").splitlines())
    kept = all(line in rest for line in _CAMS_TOML.splitlines())
    read = _get(api, f"/api/configs/{entry['uid']}")["values"]["cam"]
    assert (kept, read) == (True, sent)


# ── T9：TOML 改一個字串值，目標檔照原本的引號寫（#483）──────────────────────────────────────
# 照頁面改一格純量的送法：經 `POST /api/drafts` 只送那個鍵，存草稿、進版後讀目標檔。單引號的路徑
# 不跳脫反斜線（值是 `C:\dir`，一個反斜線）。


@pytest.mark.parametrize(
    ("content", "change", "expected"),
    [
        pytest.param(b"s = 'a'\n", ("s", "b"), b"s = 'b'\n", id="string"),
        pytest.param(b"p = 'C:\\dir'\n", ("p", "C:\\other"), b"p = 'C:\\other'\n", id="path"),
    ],
)
def test_promoting_a_changed_single_quoted_toml_string_keeps_its_quotes_in_the_target(
    api, sources_root, content, change, expected
):
    _clear_drafts(api)
    key, value = change
    entry = _onboard_as(api, sources_root, f"quoted_{key}.toml", content, "toml")

    _promote_value(api, entry["uid"], key, value)

    assert pathlib.Path(entry["target"]).read_bytes() == expected


# ── T9：送回的物件少了只經 merge 繼承的鍵 → 422、草稿與來源不動（#477）──────────────────────────
# 直接呼叫 API 的用戶端送得出這種請求，後端仍要守住（需求檔 N-3「保證來自後端，介面只是入口」）。

_MISSING_INHERITED = b"base: &b\n  k: 1\nder:\n  <<: *b\n  m: null\n"


def test_a_draft_sending_back_an_object_without_its_inherited_key_is_refused_and_not_stored(
    api, sources_root
):
    # 第 1 例：`der` 送回少了 k → 422，指名這份的檔案、那筆改動的路徑、鍵與下一步；草稿沒有存下、
    # 來源複本不變（存草稿本來就不寫來源複本，這一項是護欄）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "missing_inherited.yaml", _MISSING_INHERITED)
    before = _get(api, "/api/drafts")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"der": {"m": None}}})

    detail = _detail(exc.value)
    problem = detail["problems"][0]
    kept = (_get(api, "/api/drafts"), _get(api, f"/api/configs/{entry['uid']}")["values"]["der"])
    named = (detail["file"], problem["path"], "「k」" in problem["message"])
    assert (exc.value.code, kept, named, "下一步：" in detail["message"]) == (
        _UNPROCESSABLE,
        (before, {"m": None, "k": 1}),
        (entry["source"], "der", True),
        True,
    )


# ── T9：INI 的逗號清單改一格，進版後目標檔照 configobj 的寫法、讀回仍是清單（#484）────────────────
# 照頁面的規則送：取 `GET` 回應的 `values.s.a`、只改第二格，整份經 `POST /api/drafts` 送回，存草稿、
# 進版後讀目標檔與 `GET` 的讀回。


def test_promoting_an_ini_comma_list_with_one_element_changed_keeps_it_a_list(api, sources_root):
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "comma_list.ini", b"[s]\na = 1, 2\n", "ini")
    sent = _get(api, f"/api/configs/{entry['uid']}")["values"]["s"]["a"]
    sent[1] = "3"

    _promote_value(api, entry["uid"], "s.a", sent)

    read = _get(api, f"/api/configs/{entry['uid']}")["values"]["s"]["a"]
    assert (pathlib.Path(entry["target"]).read_bytes(), read) == (b"[s]\na = 1, 3\n", ["1", "3"])


# ── T9：INI 的單一值送物件 → 422、草稿不存、來源複本不變（#485）──────────────────────────────
# 直接呼叫 API 的用戶端送得出（頁面照讀到的型別給文字框）。比照 F15／F16「無法無損表示 → 422」。


def test_an_ini_draft_sending_an_object_to_a_value_is_refused_and_not_stored(api, sources_root):
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, "object_value.ini", b"[s]\na = 1\n", "ini")
    before = _get(api, "/api/drafts")

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"s.a": {"k": "1"}}})

    paths = [problem["path"] for problem in _detail(exc.value)["problems"]]
    value = _get(api, f"/api/configs/{entry['uid']}")["values"]["s"]["a"]
    assert (exc.value.code, "s.a" in paths, _get(api, "/api/drafts"), value) == (
        _UNPROCESSABLE,
        True,
        before,
        "1",
    )


# ── T9：INI 改一個單一值，進版後目標檔照原本的引號寫（#486）──────────────────────────────────
# 照頁面改一格純量的送法：經 `POST /api/drafts` 只送那個鍵，存草稿、進版後讀目標檔（含結尾換行）。


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        pytest.param("kept_single.ini", b"[s]\nname = 'x'\n", b"[s]\nname = 'y'\n", id="single"),
        pytest.param("kept_double.ini", b'[s]\nname = "x"\n', b'[s]\nname = "y"\n', id="double"),
    ],
)
def test_promoting_a_changed_quoted_ini_value_keeps_its_quotes_in_the_target(
    api, sources_root, name, content, expected
):
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, content, "ini")

    _promote_value(api, entry["uid"], "s.name", "y")

    assert pathlib.Path(entry["target"]).read_bytes() == expected


# ── T9：YAML 物件的鍵是日期或時間戳，改它底下的值、清單整份送回，進版後目標檔照原文（#488）──
# 第 1 例照欄位表改一格的送法（路徑照 `types` 給的寫法）；第 2、3 例照頁面改清單的送法：取
# `GET` 的 `values.l`、只把 `n` 改成 2，整份經 `POST /api/drafts` 送回。存草稿、進版後讀目標檔
# （含結尾換行）。


def test_promoting_a_value_under_a_date_key_writes_it_in_the_target(api, sources_root):
    _clear_drafts(api)
    content = b"m: {2001-12-14: a, 2001-12-14t21:59:43.10-05:00: b, n: 1}\n"
    entry = _onboard(api, sources_root, "date_key.yaml", content)

    _promote_value(api, entry["uid"], "m.2001-12-14", "c")

    expected = b"m: {2001-12-14: c, 2001-12-14t21:59:43.10-05:00: b, n: 1}\n"
    assert pathlib.Path(entry["target"]).read_bytes() == expected


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        pytest.param(
            "date_key_in_a_list.yaml",
            b"l: [{2001-12-14: a, n: 1}]\n",
            b"l: [{2001-12-14: a, n: 2}]\n",
            id="date",
        ),
        pytest.param(
            "timestamp_key_in_a_list.yaml",
            b"l: [{2001-12-14t21:59:43.10-05:00: a, n: 1}]\n",
            b"l: [{2001-12-14t21:59:43.10-05:00: a, n: 2}]\n",
            id="timestamp",
        ),
    ],
)
def test_promoting_a_list_with_a_date_or_timestamp_key_sent_back_whole_keeps_the_key_in_the_target(
    api, sources_root, name, content, expected
):
    _clear_drafts(api)
    entry = _onboard(api, sources_root, name, content)
    sent = _get(api, f"/api/configs/{entry['uid']}")["values"]["l"]
    sent[0]["n"] = 2

    _promote_value(api, entry["uid"], "l", sent)

    assert pathlib.Path(entry["target"]).read_bytes() == expected


# ── T9：同一個 YAML 對照表裡兩個鍵在 GET 的寫法相同 → 附具名警告，改寫它的寫入具名拒絕（#507）──
# 日期鍵 `2001-12-14` 與字串鍵 `'2001-12-14'` 在 GET 的 JSON 裡寫成同一個鍵，只給得出一個；
# 頁面改清單整份送回時另一個會被刪掉（不變式 2）。警告用 `.get` 取、存草稿不用 `pytest.raises`：
# 修之前沒有警告、存草稿回 200，紅在斷言。來源複本直接讀檔比：JSON 裡兩個鍵會併成一個，
# `values` 比不出來。

_SAME_SPELLED = b"m:\n  2001-12-14: a\n  '2001-12-14': b\n  n: 1\nother: 1\n"
_SAME_SPELLED_IN_A_LIST = b"l:\n- 2001-12-14: a\n  '2001-12-14': b\n  n: 1\n"
_SAME_SPELLED_MERGED = b"base: &b\n  2001-12-14: a\nder:\n  <<: *b\n  '2001-12-14': b\n"


def _first_warning(response):
    """回應頂層 `warnings` 的第一則；沒有就是空的 dict（修之前沒有這個鍵）。"""
    return (response.get("warnings") or [{}])[0]


def _saved_or_refused(api, uid, edits):
    """存草稿，回 (狀態碼, detail)；存成時 detail 是空的 dict。"""
    try:
        _post(api, "/api/drafts", {"uid": uid, "edits": edits})
    except urllib.error.HTTPError as error:
        return error.code, _detail(error)
    return 200, {}


def _said(detail):
    """422 的訊息：`_apply_edits` 那條路是 dict 的 `message`，其餘是字串。"""
    return str(detail.get("message", "")) if isinstance(detail, dict) else str(detail)


def _problem_paths(detail):
    problems = detail.get("problems", []) if isinstance(detail, dict) else []
    return [problem.get("path") for problem in problems]


def _source_copy(repo, entry):
    return (pathlib.Path(repo) / entry["source"]).read_bytes()


def _names_the_keys(text, where, quoted="'2001-12-14'", lines=(2, 3)):
    """訊息指名對照表的路徑（帶「」比）、加引號那個鍵的原文寫法、兩個鍵的行號。"""
    return (
        f"「{where}」" in text,
        quoted in text,
        *(f"第 {line} 行" in text for line in lines),
    )


_NAMED = (True, True, True, True)


def test_a_map_with_keys_the_api_spells_alike_comes_with_a_named_warning(api, sources_root):
    # 定案 1：GET 照常給，附一則具名警告——指名對照表 `m`、兩個鍵的原文寫法與行號、下一步。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "same_spelled_get.yaml", _SAME_SPELLED)

    detail = _get(api, f"/api/configs/{entry['uid']}")

    warning = _first_warning(detail)
    message = str(warning.get("message", ""))
    assert (
        warning.get("path"),
        warning.get("lines"),
        _names_the_keys(message, "m"),
        bool(warning.get("suggestion")),
        detail["values"]["other"],
    ) == ("m", [2, 3], _NAMED, True, 1)


@pytest.mark.parametrize(
    ("name", "edits"),
    [
        pytest.param("same_spelled_key.yaml", {"m.2001-12-14": "c"}, id="the-key"),
        pytest.param("same_spelled_through.yaml", {"m.n": 2}, id="through-it"),
    ],
)
def test_an_edit_through_such_a_map_is_refused_by_name(api, sources_root, repo, name, edits):
    # 定案 2：路徑經過那個對照表的存草稿 → 422，訊息指名路徑、兩個鍵與行號、下一步；草稿不存、
    # 來源複本不變。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, name, _SAME_SPELLED)
    before = _get(api, "/api/drafts")

    code, detail = _saved_or_refused(api, entry["uid"], edits)

    said = _said(detail)
    assert (
        code,
        _names_the_keys(said, "m"),
        "下一步：" in said,
        _problem_paths(detail),
        _get(api, "/api/drafts"),
        _source_copy(repo, entry),
    ) == (_UNPROCESSABLE, _NAMED, True, list(edits), before, _SAME_SPELLED)


def test_a_list_sent_back_whole_with_such_a_map_is_refused_by_name(api, sources_root, repo):
    # 定案 2「整份清單送回時含它」：照頁面改清單的送法整份送回 → 422；修之前存得成，進版後日期鍵
    # 那一行被刪掉。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "same_spelled_list.yaml", _SAME_SPELLED_IN_A_LIST)
    before = _get(api, "/api/drafts")
    edits = {"l": [{"2001-12-14": "b", "n": 2}]}

    code, detail = _saved_or_refused(api, entry["uid"], edits)

    said = _said(detail)
    assert (
        code,
        _names_the_keys(said, "l[0]"),
        "下一步：" in said,
        _problem_paths(detail),
        _get(api, "/api/drafts"),
        _source_copy(repo, entry),
    ) == (_UNPROCESSABLE, _NAMED, True, ["l"], before, _SAME_SPELLED_IN_A_LIST)


def test_onboarding_such_a_map_succeeds_with_the_same_named_warning(api, sources_root):
    # 定案 4：納管不拒絕（內容照原文收、讀得了），回應附同一則具名警告，提早讓人看到。
    _clear_drafts(api)

    entry = _onboard(api, sources_root, "same_spelled_onboard.yaml", _SAME_SPELLED)

    warning = _first_warning(entry)
    message = str(warning.get("message", ""))
    assert (
        entry["format"],
        warning.get("path"),
        warning.get("lines"),
        _names_the_keys(message, "m"),
        bool(warning.get("suggestion")),
    ) == ("yaml", "m", [2, 3], _NAMED, True)


def test_an_edit_that_does_not_touch_such_a_map_is_saved_and_promoted_as_usual(api, sources_root):
    # 護欄（定案 3）：不碰那個對照表的寫入照常；進版後只有 `other` 那一行變了，`m` 底下三行
    # 逐字不變。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "same_spelled_other.yaml", _SAME_SPELLED)

    _promote_value(api, entry["uid"], "other", 2)

    expected = _SAME_SPELLED.replace(b"other: 1\n", b"other: 2\n")
    assert pathlib.Path(entry["target"]).read_bytes() == expected


def test_the_refusal_is_not_lowered_by_duplicate_key_warn_in_the_lintrc(api, sources_root, repo):
    # 定案 5：這兩個鍵不是文字上的重複鍵，`duplicate_key` 設成什麼都一樣（#460 修正要求 1、4 的
    # 精神）。寫在共用的設定庫、結束一定刪掉；不加 CM_SYSTEM_BASE_URL 的略過，映像環境也要跑。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "same_spelled_lintrc.yaml", _SAME_SPELLED)
    _write_lintrc(repo, '[yaml]\nduplicate_key = "warn"\n')
    try:
        code, detail = _saved_or_refused(api, entry["uid"], {"m.2001-12-14": "c"})
    finally:
        (pathlib.Path(repo) / ".lintrc.toml").unlink(missing_ok=True)
        _clear_drafts(api)

    assert (code, _names_the_keys(_said(detail), "m")) == (_UNPROCESSABLE, _NAMED)


@pytest.mark.parametrize(
    ("name", "content"),
    [
        pytest.param("only_date_key.yaml", b"m:\n  2001-12-14: a\n  n: 1\n", id="date"),
        pytest.param("only_string_key.yaml", b"m:\n  '2001-12-14': b\n  n: 1\n", id="string"),
    ],
)
def test_a_map_with_only_one_of_the_two_spellings_works_as_before(
    api, sources_root, name, content
):
    # 護欄：只有日期鍵、或只有字串鍵的對照表照現行——GET 沒有警告，用路徑改存得成（#488）。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, name, content)

    detail = _get(api, f"/api/configs/{entry['uid']}")
    code, _ = _saved_or_refused(api, entry["uid"], {"m.2001-12-14": "c"})
    _clear_drafts(api)

    assert (not detail.get("warnings"), code) == (True, 200)


def test_adopting_such_content_as_a_draft_and_promoting_it_keeps_both_keys(
    api, sources_root, repo
):
    # 護欄（讀碼推論，這一則就是量測）：經「先納入、待修正」放進草稿、再進版，不經值的樹改寫那個
    # 對照表——目標檔與來源複本都逐位元組等於原文、兩個鍵都在，狀態回到一致。
    entry = _drifted(api, sources_root, "same_spelled_adopted.yaml", b"other: 1\n", _SAME_SPELLED)
    try:
        _post(api, f"/api/configs/{entry['uid']}/resolve", {"action": "adopt_draft"})
        _post(api, "/api/promote", {})
    finally:
        _clear_drafts(api)

    assert (
        pathlib.Path(entry["target"]).read_bytes(),
        _source_copy(repo, entry),
        _state_of(api, entry["uid"]),
    ) == (_SAME_SPELLED, _SAME_SPELLED, "in_sync")


def test_keys_alike_only_across_two_maps_are_not_warned_or_refused(api, sources_root):
    # 護欄：兩個不同的對照表各有同名的鍵，不算——擋「在整份 JSON 文字裡找重複鍵」的修法。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "same_name_two_maps.yaml", b"a:\n  k: 1\nb:\n  k: 2\n")

    detail = _get(api, f"/api/configs/{entry['uid']}")
    code, _ = _saved_or_refused(api, entry["uid"], {"a.k": 3})
    _clear_drafts(api)

    assert (not detail.get("warnings"), code) == (True, 200)


def test_an_edit_through_a_map_with_a_tagged_key_is_saved_and_promoted(api, sources_root):
    # 護欄：路徑經過有帶標籤鍵的對照表，存草稿、進版都成功，不是 500——擋「偵測時把每個鍵交給 GET
    # 的序列化器、序列化不了就丟錯」的修法。不讀 GET：#507 當時這份 GET 回 500，GET 由 #508 那段量。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "tagged_key.yaml", b"m:\n  !!str 5: a\n  n: 1\n")

    _promote_value(api, entry["uid"], "m.n", 2)

    assert b"n: 2" in pathlib.Path(entry["target"]).read_bytes()


# 其他寫法（讀碼推論，沒量）。每格：
# (檔名, 原文, 改它的一筆改動, 對照表路徑, 加引號那個鍵, 兩個行號)。
_OTHER_SPELLINGS_ALIKE = [
    pytest.param(
        ("same_spelled_int.yaml", b"m:\n  1: a\n  '1': b\n", {"m.1": "c"}, "m", "'1'", [2, 3]),
        id="int",
    ),
    pytest.param(
        ("same_spelled_bool.yaml", b"m:\n  true: a\n  'true': b\n", {"m.true": "c"}, "m",
         "'true'", [2, 3]),
        id="bool",
    ),
    pytest.param(
        ("same_spelled_nested.yaml", b"top:\n  m:\n    2001-12-14: a\n    '2001-12-14': b\n",
         {"top.m.2001-12-14": "c"}, "top.m", "'2001-12-14'", [3, 4]),
        id="nested",
    ),
    pytest.param(
        ("same_spelled_whole.yaml", _SAME_SPELLED, {"m": {"2001-12-14": "b", "n": 2}}, "m",
         "'2001-12-14'", [2, 3]),
        id="whole-object",
    ),
    pytest.param(
        ("same_spelled_index.yaml", _SAME_SPELLED_IN_A_LIST, {"l[0].n": 2}, "l[0]",
         "'2001-12-14'", [2, 3]),
        id="list-index",
    ),
    pytest.param(
        ("same_spelled_merged.yaml", _SAME_SPELLED_MERGED, {"der.2001-12-14": "c"}, "der",
         "'2001-12-14'", [2, 5]),
        id="merge",
    ),
]


@pytest.mark.parametrize("case", _OTHER_SPELLINGS_ALIKE)
def test_other_spellings_of_keys_alike_are_warned_and_refused(api, sources_root, repo, case):
    # 同一個原因、同一種修法的其他寫法：GET 附警告（指名那個對照表），改它具名拒絕、來源複本不變。
    # merge：日期鍵經 `<<` 繼承來、字串鍵寫在本地，`der` 的 JSON 裡同一個鍵出現兩次（擋只看本地鍵的
    # 修法）。
    name, content, edits, where, quoted, lines = case
    _clear_drafts(api)
    entry = _onboard(api, sources_root, name, content)

    warning = _first_warning(_get(api, f"/api/configs/{entry['uid']}"))
    code, detail = _saved_or_refused(api, entry["uid"], edits)
    _clear_drafts(api)

    message = str(warning.get("message", ""))
    assert (
        warning.get("path"),
        warning.get("lines"),
        quoted in message,
        code,
        _names_the_keys(_said(detail), where, quoted, lines),
        _source_copy(repo, entry),
    ) == (where, lines, True, _UNPROCESSABLE, _NAMED, content)


# ── T9：YAML 物件的鍵不是字串，照 GET 給的寫法改值、進版；型別的路徑和 values 同一種寫法（#508）──
# GET 把整數、浮點、布林、`~` 鍵寫成 JSON 的字串鍵，帶標籤的鍵（`!!str 5`）照 YAML 1.2 是字串
# `5`。照欄位表改一格的送法（路徑照 GET 給的寫法）存草稿、進版，讀目標檔（含結尾換行）。GET 用
# `_detail_or_status`、存草稿不用 `pytest.raises`：修之前是 500、422，紅在斷言。

_OK = 200


def _promoted_or_refused(api, uid, edits):
    """存草稿，存成就進版；回存草稿的狀態碼（存不成就不進版）。"""
    code, _ = _saved_or_refused(api, uid, edits)
    if code == _OK:
        _post(api, "/api/promote", {})
    return code


def test_a_tagged_key_is_given_by_get_and_a_value_under_it_is_promoted(api, sources_root):
    # 驗收（帶標籤的鍵）：GET 回 200、`m` 有 `5` 這個鍵；用路徑 `m.5` 改值、進版，標籤照原文。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "tagged_key_get.yaml", b"m:\n  !!str 5: a\n  n: 1\n")

    read = _picked(_detail_or_status(api, f"/api/configs/{entry['uid']}"), "values.m")
    code = _promoted_or_refused(api, entry["uid"], {"m.5": "c"})
    _clear_drafts(api)

    assert (read, code, pathlib.Path(entry["target"]).read_bytes()) == (
        ({"5": "a", "n": 1},), _OK, b"m:\n  !!str 5: c\n  n: 1\n"
    )


def test_a_bool_key_is_spelled_the_same_in_values_and_in_every_type_map(api, sources_root):
    # 驗收（布林鍵）：`values` 的鍵是 `true`，`types`、`leaf_types`、`target_types` 的路徑也是
    # `m.true`、不是 `m.True`——欄位表才對得到那一列的型別。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "bool_key.yaml", b"m:\n  true: a\n  n: 1\n")

    detail = _get(api, f"/api/configs/{entry['uid']}")

    maps = [detail["types"], detail["leaf_types"], detail["target_types"]]
    assert (
        "true" in detail["values"]["m"],
        [("m.true" in found, "m.True" in found) for found in maps],
    ) == (True, [(True, False)] * 3)


def test_promoting_a_value_under_an_int_key_by_its_path_writes_it_in_the_target(
    api, sources_root
):
    # 驗收（第 1 例經 API）：送 `{"m.1": "c"}` 存草稿、進版，目標檔只改那個值，鍵照原文。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "int_key.yaml", b"m:\n  1: a\n  n: 1\n")

    code = _promoted_or_refused(api, entry["uid"], {"m.1": "c"})
    _clear_drafts(api)

    assert (code, pathlib.Path(entry["target"]).read_bytes()) == (_OK, b"m:\n  1: c\n  n: 1\n")


def test_a_tagged_key_alike_a_quoted_one_comes_with_the_named_warning_and_is_refused(
    api, sources_root, repo
):
    # 本文限定（和 #507 的分界）：`!!str 5` 照 YAML 1.2 是字串 `5`，和 `'5'` 在 GET 的寫法相同。
    # GET 給得出之後（修之前 500）附 #507 的具名警告；改寫這個對照表的存草稿具名拒絕，來源複本
    # 不變。
    content = b"m:\n  !!str 5: a\n  '5': b\n  n: 1\n"
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "tagged_key_alike.yaml", content)

    detail = _detail_or_status(api, f"/api/configs/{entry['uid']}")
    code, _ = _saved_or_refused(api, entry["uid"], {"m.n": 2})
    _clear_drafts(api)

    warned = detail if isinstance(detail, int) else _first_warning(detail).get("path")
    assert (warned, code, _source_copy(repo, entry)) == ("m", _UNPROCESSABLE, content)


# ── T9：INI 有兩個以上的語法錯誤時，偵測報第一個錯的行（#513）──────────────────────
# 沒閉合的多行值後面還有一行解析不了：修之前 `detail.line` 是 null
# （run 47732066823）。只偵測、不納管，不留條目。


def test_inspect_an_ini_with_an_unclosed_multiline_value_points_at_the_line_it_starts_on(
    api, sources_root
):
    source = _write_source(sources_root, "ini_513_unclosed.ini", b'a = """x\ny\n')

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(api, "/api/inspect", {"source_path": source, "format": "ini"})

    assert (exc.value.code, _detail(exc.value)["line"]) == (_UNPROCESSABLE, 1)


# ── T9：不是 UTF-8 的錯誤帶行與欄（#516）──────────────────────────
# 照舊拒絕、狀態碼與下一步不改。訊息加「（第 N 行）」與「欄 M」：
# 「（第」只出現一次（同 JSON 語法錯誤），欄以字元計、從 1 起。
# 修之前偵測的 `line` 是 null，其餘只有位元組位移（run 47732066823）。
# 直接納管壞來源的規格：開頭與結束清草稿、結束時解除納管。

_NOT_UTF8_JSON = b'{"a": 1,\n "b": "\xff"}\n'


def _names_line_and_column(text, line, column):
    """訊息帶「（第 N 行）」（只出現一次）與「欄 M」。"""
    has_column = re.search(rf"欄 {column}(?!\d)", text) is not None
    return (f"（第 {line} 行）" in text, has_column, text.count("（第")) == (True, True, 1)


@contextlib.contextmanager
def _onboarded_516(api, sources_root, name, content, fmt):
    """直接納管（不經偵測，修之前也成功）；結束時清草稿、解除納管。"""
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, content, fmt)
    try:
        yield entry
    finally:
        _clear_drafts(api)
        _send(api, "DELETE", f"/api/configs/{entry['uid']}")


def _detail_refusal(api, uid):
    """取單筆內容被拒時的訊息；沒被拒回空字串（紅在斷言）。
    不斷言狀態碼：500 不在這張。"""
    try:
        _get(api, f"/api/configs/{uid}")
    except urllib.error.HTTPError as error:
        return str(_detail(error))
    return ""


def test_inspect_a_non_utf8_json_points_at_the_line_and_column_of_the_bad_byte(
    api, sources_root
):
    source = _write_source(sources_root, "utf8_516_inspect.json", _NOT_UTF8_JSON)

    code, detail = _inspected(api, source, "json")

    message = str(detail.get("message", ""))
    assert (
        code,
        detail.get("line"),
        _names_line_and_column(message, 2, 8),
        "改用 raw 格式" in message,
    ) == (_UNPROCESSABLE, 2, True, True)


def test_config_detail_of_a_non_utf8_source_points_at_the_line_and_column(api, sources_root):
    name = "utf8_516_detail.json"
    with _onboarded_516(api, sources_root, name, _NOT_UTF8_JSON, "json") as entry:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _get(api, f"/api/configs/{entry['uid']}")
        message = str(_detail(exc.value))

    assert _names_line_and_column(message, 2, 8)


# (名稱, 格式, 內容, 行, 欄)：其他格式、第 1 行、
# 欄以字元計（以位元組算會是 10）、CRLF 的行。
_NOT_UTF8_ELSEWHERE = [
    pytest.param(("yaml", "yaml", b'a: 1\nb: "\xff"\n', 2, 5), id="yaml"),
    pytest.param(("toml", "toml", b'a = 1\nb = "\xff"\n', 2, 6), id="toml"),
    pytest.param(("ini", "ini", b"a = 1\nb = \xff\n", 2, 5), id="ini"),
    pytest.param(("line1", "json", b'{"name": "caf\xe9"}\n', 1, 14), id="first-line"),
    pytest.param(
        ("wide", "json", '{"a": 1,\n "名": "'.encode() + b'\xff"}\n', 2, 8),
        id="column-in-characters",
    ),
    pytest.param(("crlf", "json", b'{"a": 1,\r\n "b": "\xff"}\r\n', 2, 8), id="crlf"),
]


@pytest.mark.parametrize("case", _NOT_UTF8_ELSEWHERE)
def test_a_non_utf8_source_points_at_its_line_and_column_in_inspect_and_detail(
    api, sources_root, case
):
    name, fmt, content, line, column = case
    source = _write_source(sources_root, f"utf8_516_{name}_inspect.{fmt}", content)

    code, inspected = _inspected(api, source, fmt)
    with _onboarded_516(api, sources_root, f"utf8_516_{name}.{fmt}", content, fmt) as entry:
        refused = _detail_refusal(api, entry["uid"])

    said = str(inspected.get("message", ""))
    assert (
        code,
        inspected.get("line"),
        _names_line_and_column(said, line, column),
        _names_line_and_column(refused, line, column),
    ) == (_UNPROCESSABLE, line, True, True)


@contextlib.contextmanager
def _target_not_utf8(api, sources_root, name):
    """納管合法的 yaml，再把目標改成第 2 行欄 8 有一個 0xff；結束時清草稿、解除納管。"""
    _clear_drafts(api)
    entry = _onboard(api, sources_root, name, b"count: 1\n")
    pathlib.Path(entry["target"]).write_bytes(b'count: 1\nname: "\xff"\n')
    try:
        yield entry
    finally:
        _clear_drafts(api)
        _send(api, "DELETE", f"/api/configs/{entry['uid']}")


def test_config_detail_names_the_line_and_column_of_a_non_utf8_target(api, sources_root):
    with _target_not_utf8(api, sources_root, "utf8_516_target.yaml") as entry:
        shown = _get(api, f"/api/configs/{entry['uid']}")

    assert _names_line_and_column(str(shown.get("target_error")), 2, 8)


def test_adopting_a_non_utf8_target_names_its_line_and_column(api, sources_root):
    with _target_not_utf8(api, sources_root, "utf8_516_resolve.yaml") as entry:
        code, said, _ = _resolved(api, entry["uid"], "adopt")

    assert (code, _names_line_and_column(said, 2, 8)) == (_UNPROCESSABLE, True)


# 壞位元組在 json 的字串裡：那一版經 git 讀得過（surrogateescape），
# 才走到讀目前的來源複本。
_NOT_UTF8_IN_STRING = b'{"a": "\xff"}\n'


def test_a_version_names_the_line_and_column_of_a_non_utf8_current_source(api, sources_root):
    with _onboarded_516(
        api, sources_root, "utf8_516_history.json", _NOT_UTF8_IN_STRING, "json"
    ) as entry:
        sha = _history(api, entry["uid"], "import")[0]["sha"]
        with pytest.raises(urllib.error.HTTPError) as exc:
            _get(api, f"/api/configs/{entry['uid']}/history/{sha}")
        message = str(_detail(exc.value))

    assert _names_line_and_column(message, 1, 8)


@pytest.mark.parametrize(
    ("endpoint", "payload"),
    [("schema", {}), ("types", {"path": "a", "type": "int"})],
)
def test_drafting_a_schema_or_a_type_names_the_line_and_column_of_a_non_utf8_source(
    api, sources_root, endpoint, payload
):
    name = f"utf8_516_{endpoint}.json"
    with _onboarded_516(api, sources_root, name, _NOT_UTF8_IN_STRING, "json") as entry:
        status, detail = _refused(api, f"/api/configs/{entry['uid']}/{endpoint}", payload)

    assert (status, _names_line_and_column(str(detail), 1, 8)) == (_SERVER_ERROR, True)


def test_search_says_where_a_non_utf8_source_cannot_be_read(api, sources_root):
    with _onboarded_516(
        api, sources_root, "utf8_516_search.json", _NOT_UTF8_IN_STRING, "json"
    ) as entry:
        found = _get(api, "/api/search?q=utf8_516")

    reasons = [item["reason"] for item in found["unindexed"] if item["uid"] == entry["uid"]]
    assert [_names_line_and_column(reason, 1, 8) for reason in reasons] == [True]


def test_a_rule_referencing_a_non_utf8_config_names_its_line_and_column(
    api, sources_root, repo
):
    robot_bytes = b'frames:\n  - "\xff"\n'
    with _onboarded_516(api, sources_root, "utf8_516_robot.yaml", robot_bytes, "yaml") as robot:
        nav = _onboard(api, sources_root, "utf8_516_nav.yaml", b"frame: odom\n")
        rules = (
            '[[rules]]\nid = "frame-is-defined"\nleft = "frame"\n'
            f'in = {{ config = "{robot["uid"]}", field = "frames" }}\n'
        )
        _write_rules(repo, nav["uid"], rules)
        try:
            request = {"uid": nav["uid"], "edits": {"frame": "odm"}}
            status, detail = _refused(api, "/api/drafts", request)
        finally:
            _clear_drafts(api)
            _send(api, "DELETE", f"/api/configs/{nav['uid']}")

    said = " ".join(
        str(problem.get("message")) for problem in detail.get("problems", [])
        if problem.get("rule") == "rules-file"
    )
    assert (status, _names_line_and_column(said, 2, 6)) == (_CONFLICT, True)


# ── 系統設定檔不是 UTF-8（#516）──────────────────────────
# 清單檔（經 load_list）、schema 檔、主機名稱候選檔。


def test_inspect_names_the_line_and_column_of_a_non_utf8_config_list(
    own_api, fresh_sources, fresh_repo
):
    # 偵測先經 `load_list` 讀清單檔（routes 807）。
    # 用這一則自己的設定庫，不動共用的清單檔。
    source = _write_source(fresh_sources, "utf8_516_list.yaml", b"a: 1\n")
    list_path = pathlib.Path(fresh_repo) / "config-list.toml"
    list_path.write_bytes(b"list_version = 1\nx = \xff\xfe\n")

    code, detail = _inspected(own_api, source, "yaml")

    said = str(detail.get("message", ""))
    assert (code, "清單檔無法解析" in said, _names_line_and_column(said, 2, 5)) == (
        _SERVER_ERROR,
        True,
        True,
    )


def test_a_non_utf8_schema_file_names_its_line_and_column(api, sources_root, repo):
    _clear_drafts(api)
    entry = _with_schema(api, sources_root, "utf8_516_schema.yaml")
    schema_file = pathlib.Path(repo) / entry["schema"]
    original = schema_file.read_bytes()
    schema_file.write_bytes(b'{"type": "\xff"}')
    try:
        request = {"uid": entry["uid"], "edits": {"count": 4}}
        status, detail = _refused(api, "/api/drafts", request)
    finally:
        schema_file.write_bytes(original)
        _clear_drafts(api)

    said = str(detail.get("message", ""))
    assert (status, detail.get("file"), _names_line_and_column(said, 1, 11)) == (
        _SERVER_ERROR,
        str(schema_file),
        True,
    )


def test_a_non_utf8_candidate_names_its_line_and_column(host_name_service):
    (host_name_service.runtime / "host-candidate.json").write_bytes(b'{"hostname": "\xff"}')

    view = _host_name(host_name_service)

    said = str(view["unconfirmed"])
    assert (view["candidate"], _names_line_and_column(said, 1, 15)) == (None, True)


# ── 護欄（#516）──────────────────────────
# raw、合法的 UTF-8、讀不了照舊回 True／空清單的兩處：修之前就是這樣。


def test_a_raw_source_that_is_not_utf8_is_still_carried_byte_for_byte(api, sources_root, repo):
    content = b"\x00\xff\xfe raw\n"
    source = _write_source(sources_root, "utf8_516_raw_inspect.bin", content)

    code, inspected = _inspected(api, source, "raw")
    with _onboarded_516(api, sources_root, "utf8_516_raw.bin", content, "raw") as entry:
        shown = _get(api, f"/api/configs/{entry['uid']}")
        copied = _source_copy(repo, entry)

    assert (code, inspected.get("format"), shown.get("values"), copied) == (
        _OK,
        "raw",
        None,
        content,
    )


def test_inspect_a_valid_utf8_json_with_wide_characters_still_reads_it(api, sources_root):
    source = _write_source(sources_root, "utf8_516_valid.json", '{"名": "值"}\n'.encode())

    code, inspected = _inspected(api, source, "json")

    assert (code, inspected.get("types")) == (_OK, {"名": "string"})


def test_onboarding_a_non_utf8_source_still_answers_with_no_warnings(api, sources_root):
    # `checks.source_warnings`（納管的回應）讀不了時照舊回空清單，不變成 500。
    with _onboarded_516(
        api, sources_root, "utf8_516_onboard.json", _NOT_UTF8_JSON, "json"
    ) as entry:
        warnings = entry.get("warnings")

    assert warnings == []


def test_promoting_over_a_source_copy_that_became_non_utf8_still_succeeds(
    api, sources_root, repo
):
    # `checks.source_has_table`（進版）讀不了時照舊回 True，不變成 500。
    _clear_drafts(api)
    entry = _onboard(api, sources_root, "utf8_516_promote.yaml", b"count: 1\n")
    try:
        _post(api, "/api/drafts", {"uid": entry["uid"], "edits": {"count": 2}})
        (pathlib.Path(repo) / entry["source"]).write_bytes(b'count: "\xff"\n')
        promoted = _promoted(api)
    finally:
        _clear_drafts(api)
        _send(api, "DELETE", f"/api/configs/{entry['uid']}")

    assert promoted == (_OK, "", [])


# ── T9：納管時列出第 1 層會擋的寫法（#550）─────────────────────────────────────────
# 設計 §6.3「既有檔案的過渡處理」：納管階段標示為警告並列出清單，記錄於 commit message；
# 不擋納管、不改檔（§5.1）。預覽回 `lint_problems`，納管的 `warnings` 接上同一份清單，
# import 那一筆紀錄的內文一則一行。新欄位修之前不存在：一律 `.get(...) or []` 取，
# 紅在斷言而不是取值。每則來源另有一行 `n`。

_LINT_550 = [
    pytest.param(
        "yaml", b"i: 1_000\nn: 1\n", 1, "第 1 行的值「1_000」：整數不接受底線分隔", id="B1"
    ),
    pytest.param(
        "yaml", b"b: yes\nn: 1\n", 1, "第 1 行的值「yes」：布林只接受 false／true", id="B2"
    ),
    pytest.param(
        "yaml",
        b"o: 010\nn: 1\n",
        1,
        "第 1 行的值「010」：整數不接受前導零（會被讀成八進位或十進位而各家不同）",
        id="B3",
    ),
    pytest.param(
        "yaml", b"h: 0x1F\nn: 1\n", 1, "第 1 行的值「0x1F」：整數不接受十六進位寫法", id="B4"
    ),
    pytest.param(
        "yaml", b"p: +5\nn: 1\n", 1, "第 1 行的值「+5」：整數不接受前置的加號", id="B5"
    ),
    pytest.param(
        "yaml", b"e: 1e3\nn: 1\n", 1, "第 1 行的值「1e3」：浮點數不接受科學記號", id="B6"
    ),
    pytest.param("yaml", b"z: ~\nn: 1\n", 1, "第 1 行的值「~」：null 只接受小寫的 null", id="B7"),
    pytest.param(
        "yaml",
        b"v: 1.10\nn: 1\n",
        1,
        "第 1 行的值「1.10」：尾隨零的小數（如 1.10）解析後尾數會退掉，易與版本號字串混淆",
        id="B8",
    ),
    pytest.param("yaml", b"a: 1 \nn: 1\n", 1, "第 1 行結尾有多餘的空白", id="B10"),
    pytest.param("toml", b"a = 1 \nn = 1\n", 1, "第 1 行結尾有多餘的空白", id="B12"),
    pytest.param(
        "json", b'{\n  "a": 1, \n  "n": 1\n}\n', 2, "第 2 行結尾有多餘的空白", id="B13"
    ),
    pytest.param(
        "json", b'{"a": 1, "a": 2, "n": 1}\n', 1, "key「a」重複出現於第 1、1 行", id="B14"
    ),
    pytest.param("ini", b"[s]\na = 1 \nn = 1\n", 2, "第 2 行結尾有多餘的空白", id="B15"),
]
# 規格收一個 `case`（格式, 內容, 行號, 訊息）：四個值分開收，參數會超過 ruff 的上限。
_LINT_CASES_550 = [pytest.param(tuple(p.values), id=p.id) for p in _LINT_550]

# 第 1 層沒有東西可列的（B9 縮排 4 是 2 的倍數、B11 toml 沒有白名單、C1 沒有問題）。
_NOTHING_TO_LIST_550 = [
    pytest.param("yaml", b"m:\n    k: 1\nn: 1\n", id="B9"),
    pytest.param("toml", b"i = 1_000\nn = 1\n", id="B11"),
    pytest.param("yaml", b"a: 1\nn: 1\n", id="C1"),
]


def _lint_550_name(request, fmt):
    """這一則的來源檔名：各則不同，避免共用的設定庫裡 target 撞在一起。"""
    case = re.sub(r"[^0-9A-Za-z]+", "_", request.node.name)
    return f"lint550_{case}.{fmt}"


@contextlib.contextmanager
def _onboarded_550(api, sources_root, name, content, fmt):
    """直接納管（修之前也成功）；結束時解除納管，不留條目。"""
    _clear_drafts(api)
    entry = _onboard_as(api, sources_root, name, content, fmt)
    try:
        yield entry
    finally:
        _send(api, "DELETE", f"/api/configs/{entry['uid']}")


def _listed(problems):
    """問題清單的 (行號, 訊息)。"""
    return [(problem.get("line"), problem.get("message")) for problem in problems]


def _sorted_listed(problems):
    """`_listed` 依行號排序，沒有行號的排最後。

    多出一則沒有行號的問題時，紅在斷言，不是排序本身出錯。"""
    pairs = _listed(problems)
    return sorted(pairs, key=lambda pair: (pair[0] is None, pair[0] or 0, str(pair[1])))


def _import_body(api, uid):
    """import 那一筆紀錄的內文；不是恰好一筆時回筆數（紅在斷言）。"""
    imports = _history(api, uid, "import")
    return imports[0]["body"] if len(imports) == 1 else len(imports)


@pytest.mark.parametrize("case", _LINT_CASES_550)
def test_inspect_lists_each_rejected_form_with_its_line(api, sources_root, request, case):
    fmt, content, line, message = case
    source = _write_source(sources_root, _lint_550_name(request, fmt), content)

    code, inspected = _inspected(api, source, fmt)

    listed = inspected.get("lint_problems") or []
    severities = [p.get("severity") for p in listed if p.get("line") == line]
    expected = "warning" if "1.10" in message else "error"
    assert (code, (line, message) in _listed(listed), expected in severities) == (
        _OK,
        True,
        True,
    )


@pytest.mark.parametrize("case", _LINT_CASES_550)
def test_onboarding_answers_each_rejected_form_in_its_warnings(api, sources_root, request, case):
    fmt, content, line, message = case
    name = _lint_550_name(request, fmt)
    with _onboarded_550(api, sources_root, name, content, fmt) as entry:
        warnings = entry.get("warnings") or []

    assert (line, message) in _listed(warnings)


@pytest.mark.parametrize("case", _LINT_CASES_550)
def test_the_import_record_lists_each_rejected_form(api, sources_root, request, case):
    # `ambiguity_note` 是空字串：清單由後端自己記，不靠頁面塞進 note。
    fmt, content, _, message = case
    name = _lint_550_name(request, fmt)
    with _onboarded_550(api, sources_root, name, content, fmt) as entry:
        body = _import_body(api, entry["uid"])

    assert message in str(body)


_THREE_FORMS_550 = b"i: 1_000\nh: 0x1F\na: 1 \nn: 1\n"
_THREE_LISTED_550 = [
    (1, "第 1 行的值「1_000」：整數不接受底線分隔"),
    (2, "第 2 行的值「0x1F」：整數不接受十六進位寫法"),
    (3, "第 3 行結尾有多餘的空白"),
]


def test_a_file_with_three_rejected_forms_lists_all_three_everywhere(api, sources_root):
    # 擋「只列第一則」與「另外加一則總結」：三處都正好這三則。
    name = "lint550_three.yaml"
    source = _write_source(sources_root, name, _THREE_FORMS_550)
    _, inspected = _inspected(api, source, "yaml")
    with _onboarded_550(api, sources_root, name, _THREE_FORMS_550, "yaml") as entry:
        warnings = entry.get("warnings") or []
        body = str(_import_body(api, entry["uid"]))

    lines = [text for text in body.split("\n") if text.strip()]
    assert (
        _sorted_listed(inspected.get("lint_problems") or []),
        _sorted_listed(warnings),
        len(lines),
        all(message in body for _, message in _THREE_LISTED_550),
    ) == (_THREE_LISTED_550, _THREE_LISTED_550, 3, True)


def test_an_indent_of_three_is_listed(api, sources_root):
    # 擋「只列值的寫法、漏了縮排」：§6.3 白名單表的縮排列也是表列的拒絕形式。
    content = b"m:\n   k: 1\nn: 1\n"
    name = "lint550_indent3.yaml"
    source = _write_source(sources_root, name, content)
    _, inspected = _inspected(api, source, "yaml")
    with _onboarded_550(api, sources_root, name, content, "yaml") as entry:
        warnings = entry.get("warnings") or []
        body = str(_import_body(api, entry["uid"]))

    indent = (2, "第 2 行縮排 3 個空白，不是 2 的倍數")
    assert (
        _listed(inspected.get("lint_problems") or []),
        _listed(warnings),
        indent[1] in body,
    ) == ([indent], [indent], True)


def test_the_import_record_keeps_the_ambiguity_note_and_adds_the_list(api, sources_root):
    # 擋「清單蓋掉 note」與「有 note 就不寫清單」：兩者都在內文。
    note = "第 1 行「yes」已確認"
    entry = _onboard(api, sources_root, "lint550_note.yaml", b"b: yes\nn: 1\n", note=note)
    try:
        body = str(_import_body(api, entry["uid"]))
    finally:
        _send(api, "DELETE", f"/api/configs/{entry['uid']}")

    assert (note in body, "第 1 行的值「yes」：布林只接受 false／true" in body) == (True, True)


def _names_lintrc(problem):
    return ".lintrc.toml" in str((problem or {}).get("message", ""))


def test_a_broken_lintrc_does_not_stop_preview_or_onboarding(api, sources_root, repo):
    # `.lintrc.toml` 讀不出來：不擋預覽、不擋納管，清單空著、紀錄不加行，另放一則指名那份檔。
    content = b"i: 1_000\nn: 1\n"
    name = "lint550_broken_lintrc.yaml"
    source = _write_source(sources_root, name, content)
    _write_lintrc(repo, "[yaml")
    try:
        code, inspected = _inspected(api, source, "yaml")
        with _onboarded_550(api, sources_root, name, content, "yaml") as entry:
            warnings = entry.get("warnings") or []
            body = _import_body(api, entry["uid"])
    finally:
        (pathlib.Path(repo) / ".lintrc.toml").unlink(missing_ok=True)

    assert (
        code,
        inspected.get("lint_problems") or [],
        _names_lintrc(inspected.get("lint_error")),
        any(_names_lintrc(warning) for warning in warnings),
        body,
    ) == (_OK, [], True, True, "")


@pytest.mark.parametrize("fmt, content", _NOTHING_TO_LIST_550)
def test_files_without_rejected_forms_list_nothing(api, sources_root, request, fmt, content):
    # 護欄：擋「每份都列一句、不看內容」。
    name = _lint_550_name(request, fmt)
    source = _write_source(sources_root, name, content)
    _, inspected = _inspected(api, source, fmt)
    with _onboarded_550(api, sources_root, name, content, fmt) as entry:
        warnings = entry.get("warnings")
        body = _import_body(api, entry["uid"])

    assert (inspected.get("lint_problems") or [], warnings, body) == ([], [], "")


def test_the_detail_of_an_onboarded_file_still_has_no_warnings(api, sources_root):
    # 護欄：清單只在納管階段，單筆內容（沒有草稿）照舊不列。
    content = b"i: 1_000\nn: 1\n"
    with _onboarded_550(api, sources_root, "lint550_detail.yaml", content, "yaml") as entry:
        detail = _get(api, f"/api/configs/{entry['uid']}")

    assert detail.get("warnings") == []


@pytest.mark.parametrize("case", _LINT_CASES_550)
def test_onboarding_keeps_the_bytes_of_each_rejected_form(
    api, sources_root, repo, request, case
):
    # 護欄（§5.1 不改變檔案內容）：擋「納管時順手把寫法改正」。
    fmt, content, _, _ = case
    name = _lint_550_name(request, fmt)
    with _onboarded_550(api, sources_root, name, content, fmt) as entry:
        copy = (pathlib.Path(repo) / entry["source"]).read_bytes()
        target = pathlib.Path(entry["target"]).read_bytes()

    assert (copy, target) == (content, content)


@pytest.mark.parametrize(
    "content, ambiguities",
    [
        pytest.param(b"b: yes\nn: 1\n", [(1, "yes")], id="B2"),
        pytest.param(b"o: 010\nn: 1\n", [(1, "010")], id="B3"),
        pytest.param(b"v: 1.10\nn: 1\n", [(1, "1.10")], id="B8"),
        pytest.param(b"i: 1_000\nn: 1\n", [], id="B1"),
    ],
)
def test_ambiguities_stay_as_they_were(api, sources_root, request, content, ambiguities):
    # 護欄（#10）：擋「把第 1 層清單塞進 `ambiguities`」。
    source = _write_source(sources_root, _lint_550_name(request, "yaml"), content)

    _, inspected = _inspected(api, source, "yaml")

    found = [(a["line"], a["value"]) for a in inspected.get("ambiguities", [])]
    assert found == ambiguities
