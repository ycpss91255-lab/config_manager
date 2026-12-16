"""T11 — 瀏覽器端到端行為，並順帶量出 `web/index.html` 的行覆蓋率。

T11 先前**沒有執行通路**：頁面裡的 `data-testid` 是給未來的測試準備的，沒有測試在用
它們（TEST-PLAN「已知的量測缺口」、#99）。這個檔案就是那條通路。

## 為什麼是 Playwright 的 V8 覆蓋率

行內 JS 不由 Python 執行，pytest-cov 看不到它。而 PDF §3.3 說前端「不需框架也不需
打包流程」，所以 c8／nyc 那條 npm 路線是被排除的——為了量一個數字而引進一整套 Node
工具鏈，代價比量到的東西貴。Chromium 自己會算：CDP 的 `Profiler` 領域直接給得出來，
翻成行的部分在 `v8_coverage.py`。

## 量的是真的在瀏覽器裡跑的那一份

不是靜態分析，也不是 jsdom 之類的模擬：一個真的 Chromium 打開真的 `index.html`，
對一個真的在跑的 FastAPI 服務發真的 fetch，前端與 backend 在兩個 port 上（設計文件
§3.1），所以跨來源這件事在測試裡沒有消失。這份數字說的是「使用者按下去時會執行的
那些行」，而不是「某個 JS 直譯器可以剖析的那些行」。

## 版面與 DOM 不在斷言裡

選取一律以語意屬性（`data-testid`、`aria-pressed`）為準，不以 CSS class 或 DOM 路徑
（ADR-00000019、`doc/UI-ELEMENTS.md`）。改樣式不該讓這些規格轉紅。

## 每則規格一個服務

身分記在 app 上（一次只有一個編輯階段，ADR-00000014），所以共用一個服務會讓「還沒
輸入身分」這件事取決於執行順序。一則一個，順序就不是變數。
"""

import contextlib
import datetime
import functools
import gc
import http.server
import json
import os
import pathlib
import re
import socket
import subprocess
import threading
import time
import tomllib
import http.cookiejar
import urllib.error
import urllib.request

import pytest
import uvicorn
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright
import external_faults as faults
from held_routes import HeldRoutes, hold_back, in_order, take_held, wait_until_held
from v8_coverage import line_coverage

from config_manager.api.lock import LockBox
from config_manager.api.routes import create_app
from config_manager.core.config_list import load as load_config_list
from config_manager.core import parse as core_parse
from config_manager.io import promote as promote_io
from config_manager.io.errors import TargetNotWritable

_ROOT = pathlib.Path(__file__).resolve().parents[3]
_WEB_DIR = _ROOT / "src" / "config_manager" / "web"
_REPORT = _ROOT / ".coverage-web.json"

_STARTUP_TIMEOUT = 10.0
_POLL_INTERVAL = 0.05
_NAME = "陳小明"
_EMAIL = "ming@example.com"

_LIST_HEADER = """\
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
groups   = [{groups}]
"""

# 目標與來源的關係決定狀態（CONTEXT.md）：相同→一致，不同→偏離，不存在→未部署。
_DEPLOYED = {"a": "a: 1\n", "b": "b: 2\n", "c": None}


# ── 被測的東西：真的頁面、真的服務 ──────────────────────────────────────────


@pytest.fixture(scope="session")
def site():
    """供應 index.html 的靜態伺服器。

    與 backend 分屬兩個 port，因為部署起來就是兩個容器（設計文件 §3.1）。用同一個
    port 會讓跨來源這件事在測試裡消失，而 CORS 設錯正是使用者真的會撞到的失敗。
    """
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(_WEB_DIR))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def browse_root(tmp_path):
    """白名單根（目標檔案系統的一段），與 config-repo 分開。browse 測試在這底下建目錄樹。"""
    root = tmp_path / "targets"
    root.mkdir()
    return root


@pytest.fixture
def repo(tmp_path, browse_root):
    """一份 config-repo（git repo），白名單種了 browse_root。條目由 `listing` 逐則寫進去。

    比照系統測試與 entrypoint：白名單以 `<repo>/allowed-roots.toml` 為準（#202），就地起
    服務沒有 entrypoint 種它，故這裡種好；git init＋提交，讓 browse 的「加入白名單」
    （會 commit）與任何寫入操作有 HEAD 可接。
    """
    (tmp_path / "files").mkdir()
    (tmp_path / "deployed").mkdir()
    (tmp_path / "config-list.toml").write_text(_LIST_HEADER, encoding="utf-8")
    (tmp_path / "allowed-roots.toml").write_text(
        "roots_version = 1\n\n[[roots]]\n"
        f'prefix = "{browse_root}"\n'
        'added_by = "seed"\nadded_at = "2026-01-01T00:00:00Z"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "-c", "user.name=seed", "-c", "user.email=s@e.x",
         "commit", "-q", "-m", "chore: 種子"],
        check=True,
    )
    return tmp_path


@pytest.fixture
def listing(repo):
    """把清單檔換成指名的那幾筆條目，並準備各自的來源與目標檔案。"""

    def _write(*names: str) -> None:
        entries = ""
        for index, name in enumerate(names, start=1):
            (repo / "files" / f"{name}.yaml").write_text(f"{name}: 1\n", encoding="utf-8")
            target = repo / "deployed" / f"{name}.yaml"
            deployed = _DEPLOYED[name]
            if deployed is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(deployed, encoding="utf-8")
            entries += _ENTRY.format(
                uid=f"mfz3k9q{index}",
                name=name,
                target=target,
                groups='"navigation"' if name == "a" else "",
            )
        (repo / "config-list.toml").write_text(_LIST_HEADER + entries, encoding="utf-8")

    return _write


@pytest.fixture
def runtime(tmp_path):
    """服務的執行期目錄（#385）：啟動識別碼與主機名稱候選放在這裡。"""
    path = tmp_path / "run"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def api(repo, site, runtime, request):
    """真的 FastAPI 服務，只放行頁面所在的那個來源。

    設了起服務的指令時照指令另起（#537）：帶進設定庫、
    頁面所在的來源與執行期目錄（規格直接讀寫那個目錄裡的
    `start-id`、`host-candidate.json`）。收 `monkeypatch`
    的規格由 conftest 的 `started_backend` 以第 2 類略過。
    沒設時就地起。

    只在設了指令時才向 conftest 要 `started_backend`：
    `test/bats/integration/` 的探針以 `-p test_web` 把這個檔
    當外掛載入，載不到 system 的 conftest。判斷與略過訊息
    仍在 conftest，這裡只看指令有沒有設。
    """
    if os.environ.get("CM_SYSTEM_START_COMMAND"):
        started_backend = request.getfixturevalue("started_backend")
        with started_backend(repo, origins=(site,), runtime_dir=runtime) as base:
            yield base
        return
    port = _free_port()
    config = uvicorn.Config(
        create_app(str(repo), (site,), runtime_dir=str(runtime)),
        host="127.0.0.1", port=port, log_level="error",
    )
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


# ── 覆蓋率的收集 ────────────────────────────────────────────────────────────


class _WebCoverage:
    """把每個頁面執行到的行聯集起來。

    一則規格一個頁面，同一份 script 於是被載入很多次。合併的正確做法是聯集
    「執行過的行」——先各自算成百分比再平均，得到的是一個沒有意義的數字。
    """

    def __init__(self) -> None:
        self.covered: set[int] = set()
        self.code: set[int] = set()

    def absorb(self, cdp, page_url: str) -> None:
        for entry in cdp.send("Profiler.takePreciseCoverage")["result"]:
            if entry.get("url") != page_url:
                continue
            try:
                fetched = cdp.send("Debugger.getScriptSource", {"scriptId": entry["scriptId"]})
            except BrowserError:
                # 頁面重新整理過：舊文件那份 script 已被回收、原始碼取不到，只剩它的計數。跳過它
                # ——同一份 index.html 的新副本仍在，行號對得回同一個檔案；漏掉的只有重載前那段
                # 執行（#33 起 pagehide 會送釋放請求，重載時舊文件多活一下，這種情況才出現）。
                continue
            source = fetched["scriptSource"]
            covered, code = line_coverage(source, entry["functions"])
            # 報告上的行號指 index.html，不指行內 script 自己的第幾行：讀報告的人
            # 打開的是那個檔案，換算的那一步不該留給他做。
            offset = _html_line_offset(source)
            self.covered |= {number + offset for number in covered}
            self.code |= {number + offset for number in code}

    def write(self, path: pathlib.Path) -> None:
        # 一行都沒量到時仍然寫檔，而且寫 0：閘門讀不到檔會說「報告不見了」，讀到 0
        # 會說「這一層是 0%」。兩者都要擋，但它們是不同的失敗，訊息不該一樣。
        total = len(self.code)
        path.write_text(
            json.dumps(
                {
                    "area": "web",
                    "file": "src/config_manager/web/index.html",
                    "covered_lines": len(self.covered),
                    "code_lines": total,
                    "percent": round(100 * len(self.covered) / total, 2) if total else 0.0,
                    "uncovered_lines": sorted(self.code - self.covered),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )


@pytest.fixture(scope="session")
def web_coverage():
    report = _WebCoverage()
    yield report
    report.write(_REPORT)


@pytest.fixture(scope="session")
def browser():
    """Chromium。缺瀏覽器要大聲失敗而不是跳過——跳過的檢查不是檢查。"""
    with sync_playwright() as driver:
        try:
            launched = driver.chromium.launch(
                channel="chromium-headless-shell", args=["--no-sandbox"]
            )
        except BrowserError as error:
            raise RuntimeError(
                "起不了 Chromium，web/index.html 的覆蓋率量不到。"
                "下一步：改用 ./script/test.sh（docker/Dockerfile.test-tools 已經帶了它），"
                "或在這台主機上跑 `playwright install chromium-headless-shell`"
            ) from error
        yield launched
        launched.close()


@pytest.fixture
def open_page(request, browser, site, api, web_coverage):
    """開一個頁面，離開時把它執行到的行併進 web 的覆蓋率，並收掉規格扣住的請求（`held_routes`）。"""
    opened = []
    held = HeldRoutes(request.node, browser)

    def _open(
        unreachable: str | None = None,
        identity: dict | None = None,
        same_browser_as=None,
        mode: str | None = None,
        prepare=None,
    ):
        """`unreachable` 是一個端點樣式，配到的請求一律失敗——連載入時那一發也算。

        在 `goto` 之前就掛上，因為頁面一載入就會打 `/api/session`：載入後才掛的
        攔截放過了那一發，於是「backend 從頭到尾都不在」這件事根本沒被測到。

        每次呼叫預設是**另一個瀏覽器**（新 context＝新的 cookie 罐，身分各自，#288）；
        `same_browser_as=<page>` 則是同一個瀏覽器的另一個分頁（共用 cookie，身分也共用）。
        `identity` 在開頁前先以這個瀏覽器的 cookie 罐走端點記下身分——觀察「已經輸入過之後」的樣子。
        `mode` 把 `GET /api/mode` 的回應換成指定的模式（就地起的服務是部署模式；開發模式那一邊的
        介面行為以攔截回應驗）。
        `prepare(page)` 在開頁之前跑：裝假時鐘、扣住載入時那幾發請求，都要在 `goto` 之前。
        """
        if same_browser_as is not None:
            context = same_browser_as.context
        else:
            context = browser.new_context()
            held.watch(context)
        if identity is not None:
            # context.request 與頁面共用 cookie 罐：這裡設的身分就是這個瀏覽器的。
            context.request.post(f"{api}/api/session", data=identity)
        page = context.new_page()
        page.add_init_script(f"window.CM_API_BASE = {json.dumps(api)};")
        if unreachable:
            page.route(unreachable, lambda route: route.abort())
        if mode:
            page.route(
                "**/api/mode",
                lambda route: route.fulfill(
                    status=200, content_type="application/json", body=json.dumps({"mode": mode})
                ),
            )
        if prepare is not None:
            prepare(page)

        cdp = context.new_cdp_session(page)
        cdp.send("Debugger.enable")
        cdp.send("Profiler.enable")
        cdp.send("Profiler.startPreciseCoverage", {"callCount": True, "detailed": True})

        url = f"{site}/index.html"
        opened.append((page, cdp, url))
        page.goto(url)
        return page

    def _take_coverage(timed) -> None:
        # 規格自己真的關掉的分頁（v0.6.0 檢查點 2 的「持有者關閉分頁」，#353）跳過：CDP 跟著分頁一起
        # 沒了，讀不到它的覆蓋率；它跑過的行由同一則規格的其他頁面與其餘規格補上。
        in_order(*(  # 一頁取不到，其餘照樣取
            functools.partial(web_coverage.absorb, timed(cdp), url)
            for page, cdp, url in opened if not page.is_closed()
        ))

    try:
        yield _open
    finally:
        held.finish(_take_coverage)


# ── T11 規格 ────────────────────────────────────────────────────────────────


def test_the_identity_form_is_what_you_see_before_you_have_said_who_you_are(open_page):
    # 這不是登入（ADR-00000020、CONTEXT.md「避免使用的說法」）。它是入口，因為
    # 變更紀錄要追溯得到人。
    page = open_page()

    # 等它出現，不是開頁後立刻看：頁面要先問完模式與身分（兩個請求）才決定顯示身分輸入頁，而
    # `goto` 在那之前就回來了。立刻斷言量到的是「請求跑得夠不夠快」，在 CI 上偶爾不夠快。
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert page.is_visible("[data-testid='identity-form']")


def test_the_role_choice_is_visible_rather_than_hidden_in_a_menu(open_page):
    # 角色是兩個並排的選項按鈕，明顯可見（ADR-00000020、UI-ELEMENTS W1）。
    page = open_page()

    page.click("[data-testid='role-toggle'] button[data-role='developer']")

    assert page.get_attribute("[data-role='developer']", "aria-pressed") == "true"


def test_clicking_beside_the_role_buttons_changes_nothing(open_page):
    # 點在兩顆按鈕之間的空隙上不該改變宣告的角色。
    page = open_page()

    page.click("[data-testid='role-toggle']", position={"x": 1, "y": 1})

    assert page.get_attribute("[data-role='user']", "aria-pressed") == "true"


def test_the_list_appears_once_an_identity_has_been_entered(open_page, listing):
    listing("a")
    page = _enter_identity(open_page())

    assert page.is_visible("[data-testid='tree-item-mfz3k9q1']")


def test_every_entry_carries_the_state_the_backend_reported(open_page, listing):
    # 一致／偏離／未部署各一筆。判定本身由 T21 逐條測過；這裡證明頁面顯示了它。
    listing("a", "b", "c")
    page = _enter_identity(open_page())

    states = page.eval_on_selector_all(
        "[data-testid='status-dot']", "nodes => nodes.map(node => node.dataset.state)"
    )

    assert states == ["in_sync", "drift", "missing"]


def test_each_state_is_shown_in_a_colour_of_its_own(open_page, listing):
    # v0.5.0 檢查點 2「三種狀態在左側樹上以色點正確彙總」的「色點」（#353）：上一則讀的是
    # data-state；這裡讀畫出來的顏色——一致、偏離、未部署三個點的背景色各不相同。只比顏色彼此
    # 不同，不比是哪一個色碼（顏色由 CSS 變數決定，換主題不該讓規格轉紅）。
    listing("a", "b", "c")
    page = _enter_identity(open_page())

    colours = page.eval_on_selector_all(
        "[data-testid='status-dot']",
        "nodes => nodes.map(node => getComputedStyle(node).backgroundColor)",
    )

    assert len(set(colours)) == len(colours) == len(_DEPLOYED)  # 三份各一個點，顏色互不相同


def test_each_state_is_spelled_the_way_context_spells_it(open_page, listing):
    # 介面與 CLI 用同一組字：頁面說別的，等於憑介面決定術語（CONTEXT.md）。
    listing("a", "b", "c")
    page = _enter_identity(open_page())

    words = page.eval_on_selector_all(".state", "nodes => nodes.map(node => node.textContent)")

    assert words == ["一致", "偏離", "未部署"]


def test_a_pathological_target_shows_an_error_row_not_a_fake_state(open_page, repo):
    # #214 Q3(ii)：目標是 FIFO（判不出狀態）那一列標「錯誤」、原因也放進 title，不畫一個
    # 偽裝的狀態點——把「比不了」講成某個狀態就是靜默失敗（不變式 2）。原因另外直接寫在畫面上（F5）。
    (repo / "files").mkdir(exist_ok=True)
    (repo / "deployed").mkdir(exist_ok=True)
    (repo / "files" / "bad.yaml").write_text("bad: 1\n", encoding="utf-8")
    fifo = repo / "deployed" / "bad.pipe"
    fifo.unlink(missing_ok=True)
    os.mkfifo(fifo)
    entry = _ENTRY.format(uid="mfz3k9q1", name="bad", target=str(fifo), groups="")
    (repo / "config-list.toml").write_text(_LIST_HEADER + entry, encoding="utf-8")
    page = _enter_identity(open_page())

    page.wait_for_selector("[data-testid='tree-item-mfz3k9q1']")
    assert page.get_attribute("[data-testid='status-dot']", "data-state") == "error"
    assert page.inner_text("[data-testid='row-error']") == "錯誤"
    assert str(fifo) in page.get_attribute("[data-testid='row-error']", "title")


# F5（人工驗收 U18）：判不出狀態的原因與下一步要直接寫在畫面上——那一列、展開的區塊都看得到，
# 不只在滑鼠提示裡。`inner_text` 只拿畫面上會畫出來的字、不含 title，所以量得出「不是只在提示裡」
# （量不出被裁切的字；版面另有一則）。後端的那一句以 `row-error` 的 title 為準（#214 起就放在
# 那裡），畫面上要逐字出現同一句——不是頁面自己另寫的原因或下一步。

_ROOT_READS_THROUGH = pytest.mark.skipif(
    os.getuid() == 0,
    reason="root 讀得穿 chmod 000；CI 的 checks 以非 root 跑 test_web.py"
    "（映像系統測試以 root 跑、不含這個檔）",
)


@_ROOT_READS_THROUGH
def test_an_unreadable_target_shows_the_reason_and_next_step_on_its_row(open_page, repo):
    _listing_with(repo, "count: 3\n")
    target = repo / "deployed" / "p.yaml"
    target.chmod(0o000)
    try:
        page = _enter_identity(open_page())
        page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'][data-state='error']")
        reason = page.get_attribute("[data-testid='row-error']", "title")
        shown = page.inner_text(f"[data-testid='tree-item-{_PARAM_UID}']")
    finally:
        target.chmod(0o644)

    assert ("Permission denied" in reason, reason in shown) == (True, True)


@_ROOT_READS_THROUGH
def test_an_unreadable_target_panel_says_why_it_cannot_be_compared(open_page, repo):
    # 區塊裡要是列表給的那一句（帶下一步）；單筆內容另有一句讀目標的錯誤，只有 errno、沒有下一步。
    _listing_with(repo, "count: 3\n")
    target = repo / "deployed" / "p.yaml"
    target.chmod(0o000)
    try:
        page = _open_panel(open_page())
        reason = page.get_attribute("[data-testid='row-error']", "title")
        shown = page.inner_text(f"[data-testid='panel-{_PARAM_UID}']")
    finally:
        target.chmod(0o644)

    assert ("Permission denied" in reason, reason in shown) == (True, True)


def test_a_target_that_is_not_a_regular_file_shows_why_on_its_row(open_page, repo):
    # 另一種判不出：目標是具名管道。這一則 root 也跑得到。
    (repo / "files").mkdir(exist_ok=True)
    (repo / "deployed").mkdir(exist_ok=True)
    (repo / "files" / "bad.yaml").write_text("bad: 1\n", encoding="utf-8")
    fifo = repo / "deployed" / "bad.pipe"
    fifo.unlink(missing_ok=True)
    os.mkfifo(fifo)
    entry = _ENTRY.format(uid="mfz3k9q1", name="bad", target=str(fifo), groups="")
    (repo / "config-list.toml").write_text(_LIST_HEADER + entry, encoding="utf-8")
    page = _enter_identity(open_page())

    page.wait_for_selector("[data-testid='tree-item-mfz3k9q1'][data-state='error']")
    reason = page.get_attribute("[data-testid='row-error']", "title")
    shown = page.inner_text("[data-testid='tree-item-mfz3k9q1']")

    assert ("不是一般檔案" in reason, reason in shown) == (True, True)


def test_an_error_row_keeps_the_error_word_on_the_same_line_as_its_name(open_page, repo):
    # 原因另起一行，但「錯誤」要留在名稱那一行——路徑很長時不可以把整列拆散（測試的暫存路徑夠長）。
    (repo / "files").mkdir(exist_ok=True)
    (repo / "deployed").mkdir(exist_ok=True)
    (repo / "files" / "bad.yaml").write_text("bad: 1\n", encoding="utf-8")
    fifo = repo / "deployed" / "bad.pipe"
    fifo.unlink(missing_ok=True)
    os.mkfifo(fifo)
    entry = _ENTRY.format(uid="mfz3k9q1", name="bad", target=str(fifo), groups="")
    (repo / "config-list.toml").write_text(_LIST_HEADER + entry, encoding="utf-8")
    page = _enter_identity(open_page())
    page.wait_for_selector("[data-testid='tree-item-mfz3k9q1'][data-state='error']")

    same_line = page.eval_on_selector(
        "[data-testid='tree-item-mfz3k9q1']",
        """li => {
          const name = li.querySelector('.name').getBoundingClientRect();
          const word = li.querySelector("[data-testid='row-error']").getBoundingClientRect();
          return word.top < name.bottom && word.bottom > name.top;
        }""",
    )

    assert same_line


def test_an_entry_in_no_group_lands_under_the_ungrouped_heading(open_page, listing):
    listing("a", "b")
    page = _enter_identity(open_page())

    assert page.inner_text("[data-testid='tree-group-ungrouped'] h2") == "未分群"


def test_a_grouped_entry_lands_under_its_own_group(open_page, listing):
    listing("a", "b")
    page = _enter_identity(open_page())

    assert page.inner_text("[data-testid='tree-group-navigation'] h2") == "navigation"


def test_search_keeps_only_the_entries_that_match(open_page, listing):
    listing("a", "b", "c")
    page = _enter_identity(open_page())

    page.select_option("[data-testid='search-scope']", "config 名稱")
    page.fill("[data-testid='search-input']", "b")

    page.wait_for_function(
        "() => document.querySelectorAll(\"[data-testid='status-dot']\").length === 1"
    )
    assert page.is_visible("[data-testid='tree-item-mfz3k9q2']")


def test_search_says_so_when_nothing_matches(open_page, listing):
    # 一片空白會被讀成「壞了」。而且要與「還沒有納管任何 config」分開說——那兩件事
    # 該做的處置不同。
    listing("a")
    page = _enter_identity(open_page())

    page.fill("[data-testid='search-input']", "沒有這個東西")

    page.wait_for_selector("[data-testid='no-matches']")
    said = page.inner_text("[data-testid='no-matches']")
    # #50：說出在哪個範圍找什麼、接下來可以怎麼做——不只一句「沒有符合」。
    assert "在「全部」範圍內找不到含「沒有這個東西」的 config" in said
    assert "下一步：換個關鍵字，或清空搜尋框看全部。" in said


def test_an_empty_config_list_is_a_legal_state_not_an_error(open_page):
    page = _enter_identity(open_page())

    said = page.inner_text("[data-testid='empty-state']")
    assert said.startswith("還沒有納管任何 config。")
    assert "下一步：按上方的「納管」" in said  # #50：空狀態說得出接下來做什麼
    assert "納管第一份 config 之後" in page.inner_text("[data-testid='workspace-empty']")


def test_rescanning_shows_a_target_that_was_changed_behind_the_interface(open_page, listing, repo):
    # 偏離代表有人繞過介面直接修改（CONTEXT.md）。按下「檢查差異」要看得到。
    listing("a")
    page = _enter_identity(open_page())
    page.wait_for_selector("[data-testid='status-dot'][data-state='in_sync']")

    (repo / "deployed" / "a.yaml").write_text("a: 999\n", encoding="utf-8")
    page.click("[data-testid='rescan']")

    page.wait_for_selector("[data-testid='status-dot'][data-state='drift']")


def test_the_page_says_it_cannot_read_the_list_instead_of_showing_an_empty_one(open_page, api):
    # 空清單與「讀不到清單」看起來一樣，該做的處置卻完全不同（不變式 2）。
    page = open_page(unreachable="**/api/configs", identity=_REMEMBERED)

    page.wait_for_selector("[data-testid='load-error']")


def test_typing_in_search_does_not_silently_clear_the_load_error(open_page, api):
    # render() 綁在搜尋輸入上、每次無條件從 rows 重畫。載入失敗時 rows 仍是空／過期的，
    # 一在錯誤態打字就會把 load-error 蓋成空清單或舊清單——把「讀不到」靜默改寫成「沒有」
    # 或「這是現況」（不變式 2）。錯誤要黏住。
    page = open_page(unreachable="**/api/configs", identity=_REMEMBERED)
    page.wait_for_selector("[data-testid='load-error']")

    page.fill("[data-testid='search-input']", "x")

    page.wait_for_selector("[data-testid='load-error']")  # 仍在，沒被 render 清掉
    assert page.query_selector("[data-testid='empty-state']") is None


def test_the_identity_page_is_still_there_when_the_backend_never_answers(open_page):
    # backend 連不上時仍顯示身分輸入頁：那是使用者唯一能操作的東西。載入時那一發
    # 打不出去也一樣——不是空白，也不是一個轉不完的圈。
    page = open_page(unreachable="**/api/session")

    # 同上：等它出現。這一則要說的是「最後看得到身分輸入頁」，不是「載入的那一瞬間就看得到」。
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert page.is_visible("[data-testid='identity-form']")


def test_an_identity_that_cannot_be_sent_says_so_instead_of_looking_accepted(open_page):
    # 送出時的錯誤會說明真正的問題。
    page = open_page(unreachable="**/api/session")

    _fill_identity(page)

    assert "送不出去" in _identity_error(page)


def test_an_identity_that_would_break_the_author_string_is_shown_the_reason(open_page):
    # 端點的訊息已經寫成可行動的樣子（欄位＋原因＋下一步），原樣顯示，不在頁面上
    # 改寫成一句籠統的「輸入無效」（不變式 2）。
    page = open_page()

    _fill_identity(page, name=f"{_NAME} <admin@example.com>")

    assert "下一步：" in _identity_error(page)


def test_an_identity_already_entered_does_not_have_to_be_entered_again(open_page, listing, api):
    # 重新整理不必再填一次身分。
    listing("a")
    page = open_page(identity=_REMEMBERED)

    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    assert page.is_hidden("[data-testid='identity-form']")


def test_the_header_says_who_is_looking_and_in_which_role(open_page, api):
    page = open_page(identity=_REMEMBERED)

    page.wait_for_selector("[data-testid='current-role']:not(:empty)")
    assert page.inner_text("[data-testid='current-role']") == f"{_NAME}・一般使用者"


# ── 身分屬於各自的瀏覽器、記住此裝置（#288）─────────────────────────────────────
# 身分綁在後端發給該瀏覽器的票上；另一個瀏覽器開頁一律先看到身分輸入頁。「記住此裝置」只記姓名
# 與 Email、只存在這個瀏覽器、只在開發模式提供；角色每次重選。

_REMEMBER = "[data-testid='remember-device']"


def test_a_fresh_browser_is_asked_who_it_is_even_after_someone_else_entered(open_page, listing):
    listing("a")
    _enter_identity(open_page())

    other = open_page()

    other.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert other.is_hidden("[data-testid='config-tree']")


def test_refreshing_keeps_the_identity_whether_or_not_it_is_remembered(open_page, listing):
    # 部署模式（沒有記住此裝置可勾）也一樣：重新整理不掉身分，票在 cookie 裡。
    listing("a")
    page = _enter_identity(open_page())

    page.reload()

    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    assert page.is_hidden("[data-testid='identity-form']")
    assert page.inner_text("[data-testid='current-role']").startswith(_NAME)


def test_remember_device_is_offered_in_development_mode_only(open_page):
    deployed = open_page()
    deployed.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert deployed.is_hidden(_REMEMBER)

    developing = open_page(mode="development")
    developing.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert developing.is_visible(_REMEMBER)
    assert not developing.is_checked(f"{_REMEMBER} input")  # 預設不勾


def test_a_remembered_device_prefills_name_and_email_but_asks_the_role_again(open_page, listing):
    listing("a")
    page = open_page(mode="development")
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    page.check(f"{_REMEMBER} input")
    page.click("[data-testid='role-toggle'] button[data-role='developer']")
    _enter_identity(page)

    page.context.clear_cookies()  # 關閉瀏覽器＝票沒了；localStorage 還在
    page.reload()

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert page.input_value("[data-testid='identity-name']") == _NAME
    assert page.input_value("[data-testid='identity-email']") == _EMAIL
    assert page.is_checked(f"{_REMEMBER} input")
    role = "[data-testid='role-toggle'] button[data-role='user']"
    assert page.get_attribute(role, "aria-pressed") == "true"  # 角色沒被記住：回到預設


def test_without_remember_the_next_session_starts_blank(open_page, listing):
    listing("a")
    page = open_page(mode="development")
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    _enter_identity(page)  # 沒勾

    page.context.clear_cookies()
    page.reload()

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert page.input_value("[data-testid='identity-name']") == ""
    assert page.input_value("[data-testid='identity-email']") == ""


def test_unticking_remember_forgets_the_device(open_page, listing):
    listing("a")
    page = open_page(mode="development")
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    page.check(f"{_REMEMBER} input")
    _enter_identity(page)
    page.context.clear_cookies()
    page.reload()
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert page.input_value("[data-testid='identity-name']") == _NAME

    page.uncheck(f"{_REMEMBER} input")
    _enter_identity(page)
    page.context.clear_cookies()
    page.reload()

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert page.input_value("[data-testid='identity-name']") == ""


# ── 閒置逾時的提示與退出（#48）──────────────────────────────────────────────────
# 判定在後端；頁面只回報操作、照後端說的剩餘時間顯示提示、後端說逾時就回身分輸入頁。這裡把後端的
# 回答換成指定的（後端真的數 10 分鐘的行為在 T9／T13 以注入時鐘驗）。

_IDLE_WARNING = "[data-testid='idle-warning']"
_TIMEOUT_NOTICE = "[data-testid='session-timeout']"


def _idle_answers(page, **overrides):
    """把閒置狀態兩支端點的回答換成指定的；回一個清單，記下頁面回報了幾次操作。"""
    view = {
        "timeout_seconds": 600, "warn_seconds": 60, "remaining_seconds": 600, "timed_out": False,
    }
    view.update(overrides)
    reported = []

    def answer(route):
        if route.request.method == "POST":
            reported.append(route.request.url)
        route.fulfill(status=200, content_type="application/json", body=json.dumps(view))

    page.route("**/api/session/idle", answer)
    page.route("**/api/session/activity", answer)
    return reported


def _entered(open_page, listing):
    listing("a")
    page = _enter_identity(open_page())
    page.wait_for_selector("[data-testid='promote-all']", state="visible")
    return page


def test_no_warning_while_there_is_plenty_of_time_left(open_page, listing):
    page = _entered(open_page, listing)
    _idle_answers(page, remaining_seconds=300)

    page.evaluate("idleTick(false)")

    page.wait_for_timeout(200)
    assert page.is_hidden(_IDLE_WARNING)


def test_a_minute_before_the_timeout_a_warning_says_what_will_happen(open_page, listing):
    page = _entered(open_page, listing)
    _idle_answers(page, remaining_seconds=45)

    page.evaluate("idleTick(false)")

    page.wait_for_selector(_IDLE_WARNING, state="visible")
    text = page.inner_text("[data-testid='idle-warning-text']")
    assert "約 45 秒後將自動退出並釋放編輯階段" in text
    assert page.is_visible("[data-testid='idle-extend']")


def test_the_warning_counts_the_drafts_that_would_be_lost(open_page, listing, api):
    page = _entered(open_page, listing)
    page.evaluate("setDrafts(['mfz3k9q1'])")
    _idle_answers(page, remaining_seconds=30)

    page.evaluate("idleTick(false)")

    page.wait_for_selector(_IDLE_WARNING, state="visible")
    assert "1 份未進版的草稿會被清除" in page.inner_text("[data-testid='idle-warning-text']")


def test_continuing_reports_activity_and_dismisses_the_warning(open_page, listing):
    page = _entered(open_page, listing)
    _idle_answers(page, remaining_seconds=45)
    page.evaluate("idleTick(false)")
    page.wait_for_selector(_IDLE_WARNING, state="visible")
    page.unroute("**/api/session/idle")
    page.unroute("**/api/session/activity")
    reported = _idle_answers(page, remaining_seconds=600)
    # 剛回報過操作（節流期間內）：按鈕仍要立刻回報、立刻收掉提示，不等下一輪。
    page.evaluate("lastActivityAt = Date.now()")

    page.click("[data-testid='idle-extend']")

    page.wait_for_selector(_IDLE_WARNING, state="hidden")
    assert any(url.endswith("/api/session/activity") for url in reported)


def test_using_the_page_reports_activity_without_being_asked(open_page, listing):
    # 人回來動了一下：立刻回報，不必等提示出現、也不必按任何按鈕。
    page = _entered(open_page, listing)
    reported = _idle_answers(page)

    with page.expect_request("**/api/session/activity"):
        page.mouse.move(200, 200)
        page.keyboard.press("Shift")

    assert reported


def test_when_the_backend_says_timed_out_the_page_returns_to_the_identity_form(open_page, listing):
    page = _entered(open_page, listing)
    _idle_answers(page, remaining_seconds=None, timed_out=True)

    page.evaluate("idleTick(false)")

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert "閒置超過 10 分鐘" in page.inner_text(_TIMEOUT_NOTICE)
    assert "編輯階段已釋放" in page.inner_text(_TIMEOUT_NOTICE)
    assert page.is_hidden("[data-testid='config-tree']")
    # 下一個坐下來的可能是別人：不留上一個人的姓名與 Email。
    assert page.input_value("[data-testid='identity-name']") == ""
    assert page.input_value("[data-testid='identity-email']") == ""


def test_after_timing_out_entering_an_identity_again_clears_the_notice(open_page, listing):
    page = _entered(open_page, listing)
    token = page.evaluate("sessionToken")
    _idle_answers(page, remaining_seconds=None, timed_out=True)
    page.evaluate("idleTick(false)")
    page.wait_for_selector(_TIMEOUT_NOTICE, state="visible")
    page.unroute("**/api/session/idle")
    page.unroute("**/api/session/activity")
    # 這裡的「逾時」是換掉回答演出來的；真的逾時時後端已釋放階段——補上那一步，重新進入才取得到。
    page.evaluate(
        "token => apiFetch(`${API_BASE}/api/session/lock`, {method: 'DELETE',"
        " headers: {'content-type': 'application/json'}, body: JSON.stringify({token})})",
        token,
    )

    _enter_identity(page)

    assert page.is_hidden(_TIMEOUT_NOTICE)
    page.wait_for_selector("[data-testid='promote-all']", state="visible")


def test_development_mode_starts_no_idle_watch(open_page, listing):
    # 後端說「不逾時」（開發模式）：頁面不監看、動了也不回報。
    listing("a")
    page = open_page()
    reported = _idle_answers(page, timeout_seconds=None, warn_seconds=None, remaining_seconds=None)
    _enter_identity(page)
    page.wait_for_selector("[data-testid='promote-all']", state="visible")

    page.mouse.move(200, 200)
    page.wait_for_timeout(300)

    assert reported == []
    assert page.evaluate("idleTimer") is None


def test_ten_idle_minutes_on_the_real_backend_end_the_page_session(
    open_page, listing, in_process_backend_needed
):
    # 不換回答、真的把後端的時鐘撥過 10 分鐘：頁面下一次問就被退出；重新整理仍說明原因；重新輸入
    # 身分後取得得到編輯階段（後端已釋放）。
    page = _entered(open_page, listing)
    # 這個頁面的服務的那一個 LockBox：每則規格各起一個服務，先前的還留在物件圖裡，所以用「持有
    # 階段的是這個瀏覽器的票」來認。
    (ticket,) = [c["value"] for c in page.context.cookies() if c["name"] == "cm_browser"]
    (box,) = [
        found for found in gc.get_objects()
        if isinstance(found, LockBox) and found.holder_ticket == ticket
    ]
    real_clock = box.clock
    box.clock = lambda: real_clock() + datetime.timedelta(minutes=11)
    try:
        page.evaluate("idleTick(false)")
        page.wait_for_selector("[data-testid='identity-form']", state="visible")
        assert "閒置超過 10 分鐘" in page.inner_text(_TIMEOUT_NOTICE)

        page.reload()
        page.wait_for_selector(_TIMEOUT_NOTICE, state="visible")

        _enter_identity(page)
        page.wait_for_selector("[data-testid='promote-all']", state="visible")
        assert page.is_hidden(_TIMEOUT_NOTICE)
    finally:
        box.clock = real_clock


# ── 錯誤訊息的三要素（#50）─────────────────────────────────────────────────────
# 每則失敗訊息都要說得出發生什麼、在哪裡、該怎麼改。後端的訊息由 lint_messages 擋；這裡是頁面
# 自己產生的那一類——請求根本沒送到後端時，瀏覽器只給一句「Failed to fetch」。


def _failure_helper_source() -> tuple[str, str]:
    """index.html 切成（failureText 這個函式本身、其餘全部）。"""
    html = (_WEB_DIR / "index.html").read_text(encoding="utf-8")
    start = html.index("function failureText(")
    end = html.index("\n}\n", start) + len("\n}\n")
    return html[start:end], html[:start] + html[end:]


def test_every_failure_message_is_built_by_the_one_helper():
    # 各處自己拼一句「送不出去：Failed to fetch」正是這張 issue 要收掉的東西：錯誤物件的訊息只在
    # failureText 裡被讀，別處一律交給它。這一則擋的是之後新增的動作又繞過去。
    helper, rest = _failure_helper_source()

    code = "\n".join(line for line in rest.splitlines() if not line.lstrip().startswith("//"))
    assert "下一步：" in helper
    assert "error.message" not in code
    assert "送不出去" not in code


_PROMOTE_ERROR = "[data-testid='promote-error']"
_CONFIRM_OK_CLICK = "document.querySelector(\"[data-testid='confirm-ok']\").click()"
# (被擋掉的端點, 觸發動作的指令, 訊息出現的地方, 訊息裡該指名的動作)
_UNREACHABLE = [
    ("**/api/promote", "promoteAll()", _PROMOTE_ERROR, "進版"),
    # 捨棄變更先過確認對話框：觸發後在同一個指令裡按下確認。
    (
        "**/api/drafts", f"(discardDrafts(null, null), {_CONFIRM_OK_CLICK})",
        _PROMOTE_ERROR, "捨棄變更",
    ),
    ("**/api/session/lock", "acquireSession()", "[data-testid='readonly-banner']", "取得編輯階段"),
]


@pytest.mark.parametrize("case", _UNREACHABLE, ids=[case[3] for case in _UNREACHABLE])
def test_an_unreachable_backend_names_the_action_and_the_next_step(open_page, listing, case):
    endpoint, trigger, shown, action = case
    listing("a")
    page = _enter_identity(open_page())
    page.wait_for_selector("[data-testid='promote-all']", state="visible")
    page.evaluate("rememberToken(null)")  # 取得編輯階段那一則：不走「接續」那條路
    page.route(endpoint, lambda route: route.abort())

    page.evaluate(f"() => {{ {trigger}; }}")

    page.wait_for_selector(f"{shown}:not([hidden])")
    text = page.inner_text(shown)
    assert f"「{action}」送不出去" in text
    assert "這個動作沒有完成" in text
    assert "下一步：確認後端服務在執行" in text


def test_a_refusal_from_the_backend_is_shown_as_the_backend_wrote_it(open_page, listing):
    # 後端回絕時訊息它已經寫好（含下一步）：原樣顯示，不套上「送不出去」那一套。
    listing("a")
    page = open_page(identity=_REMEMBERED)
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.route(
        "**/api/configs",
        lambda route: route.fulfill(
            status=500, content_type="application/json",
            body=json.dumps({"detail": "清單檔解析失敗。下一步：修正 config-list.toml 第 3 行"}),
        ),
    )

    page.click("[data-testid='rescan']")

    page.wait_for_selector("[data-testid='load-error']")
    text = page.inner_text("[data-testid='load-error']")
    assert "清單檔解析失敗。下一步：修正 config-list.toml 第 3 行" in text
    assert "送不出去" not in text


def test_an_error_without_a_reason_still_says_where_to_look(open_page, listing):
    # 回應不是後端寫的形狀（中間的代理、或後端崩了）：不只丟一個「502 Bad Gateway」。
    listing("a")
    page = open_page(identity=_REMEMBERED)
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.route(
        "**/api/configs",
        lambda route: route.fulfill(
            status=502, content_type="text/html", body="<h1>Bad Gateway</h1>"
        ),
    )

    page.click("[data-testid='rescan']")

    page.wait_for_selector("[data-testid='load-error']")
    text = page.inner_text("[data-testid='load-error']")
    assert "後端回了 502" in text
    assert "下一步：查看後端服務的紀錄" in text



# ── 搜尋失敗之後（F26、F27；人工驗收 U04 的觀察）────────────────────────────────────
# 停機中搜尋失敗、清空搜尋框不能把停機前的清單畫回來充數；後端恢復後重新載入成功要重跑搜尋。

_SEARCH = "[data-testid='search-input']"
_SEARCH_ERROR = "[data-testid='search-error']"
_ANY_SEARCH = "**/api/search*"
_ONE_DOT = "() => document.querySelectorAll(\"[data-testid='status-dot']\").length === 1"
_TWO_DOTS = "() => document.querySelectorAll(\"[data-testid='status-dot']\").length === 2"


def _two_entries(open_page, repo):
    _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n"})
    page = _enter_identity(open_page())
    page.wait_for_function(_TWO_DOTS)
    page.select_option("[data-testid='search-scope']", "config 名稱")
    return page


def _search_fails(page, query: str = "b") -> None:
    page.route(_ANY_SEARCH, lambda route: route.abort())
    page.fill(_SEARCH, query)
    page.wait_for_selector(_SEARCH_ERROR)


def _hold_search(held: list, holding: dict):
    # holding["now"] 為真時先不回（之後由規格自己決定何時、回什麼，模擬晚到的回應）；否則放行。
    # 不用 unroute 切換：unroute 會把還握著的 route 收掉，之後就不能再 fulfill。
    def _keep(route):
        if not holding["now"]:
            route.continue_()
        elif hold_back(route):
            held.append(route)
    return _keep


def _hits(*uids: str) -> str:
    return json.dumps({
        "query": "x", "scope": "全部", "scopes": ["全部"], "unindexed": [],
        "hits": [{"uid": uid, "name": uid, "target": "/t", "matched": ["config 名稱"], "params": []}
                 for uid in uids],
    })


def test_clearing_the_search_after_it_failed_rereads_the_list_and_says_it_cannot(open_page, repo):
    # F26：搜尋失敗後清空搜尋框 → 重新讀清單；讀不到就是黏性的「讀不到」，不是停機前那兩份。
    page = _two_entries(open_page, repo)
    _search_fails(page)
    page.route("**/api/configs", lambda route: route.abort())

    page.fill(_SEARCH, "")

    page.wait_for_selector("[data-testid='load-error']")
    assert page.query_selector(f"[data-testid='tree-item-{_PARAM_UID}']") is None
    assert page.query_selector("[data-testid='empty-state']") is None


def test_clearing_the_search_after_it_failed_shows_the_list_as_it_is_now(open_page, repo):
    # F26：讀得到 → 顯示現況（磁碟上 b 已不在清單），不是記憶體裡停機前的舊清單。
    page = _two_entries(open_page, repo)
    _search_fails(page)
    _listing_many(repo, {"a": "count: 3\n"})

    page.fill(_SEARCH, "")

    # 紅框那段期間樹上本來就沒有任何條目，所以要等的是「現況」出現：a 回來、b 沒有。
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}']", state="visible")
    assert page.query_selector(f"[data-testid='tree-item-{_SECOND_UID}']") is None
    assert page.query_selector(_SEARCH_ERROR) is None


def test_a_failed_search_marks_the_summary_as_not_reconfirmed(open_page, repo):
    # F26：摘要列不能和紅框並排寫著「檢查完成」；寫成尚未重新確認、帶這一次的原因。
    page = _two_entries(open_page, repo)
    page.click("[data-testid='rescan']")
    _scan_says(page, "全部一致")

    _search_fails(page)

    _scan_says(page, "尚未重新確認")
    said = page.inner_text(_SCAN)
    assert "檢查完成" not in said
    assert "搜尋" in said and "送不出去" in said  # 原因原樣帶進來，不寫死斷線


def test_a_late_search_answer_does_not_overwrite_a_newer_query_or_a_cleared_box(open_page, repo):
    # 較舊的回應晚到：不蓋掉較新的關鍵字，也不蓋掉清空後的完整清單。
    page = _two_entries(open_page, repo)
    held, holding = [], {"now": True}
    page.route(_ANY_SEARCH, _hold_search(held, holding))
    page.fill(_SEARCH, "a")
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(100)
    holding["now"] = False

    page.fill(_SEARCH, "b")
    page.wait_for_function(_ONE_DOT)
    held.pop().fulfill(status=200, content_type="application/json", body=_hits(_PARAM_UID))
    page.wait_for_timeout(300)

    assert page.is_visible(f"[data-testid='tree-item-{_SECOND_UID}']")
    assert page.query_selector(f"[data-testid='tree-item-{_PARAM_UID}']") is None

    holding["now"] = True
    page.fill(_SEARCH, "a")
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(100)
    holding["now"] = False
    page.fill(_SEARCH, "")
    page.wait_for_function(_TWO_DOTS)
    held.pop().fulfill(status=200, content_type="application/json", body=_hits(_PARAM_UID))
    page.wait_for_timeout(300)

    page.wait_for_function(_TWO_DOTS)


def test_clearing_a_successful_search_does_not_reread_the_list(open_page, repo):
    # 沒失敗過就只是取消過濾：完整清單回來，不另打 /api/configs。
    page = _two_entries(open_page, repo)
    seen = []

    def _count(route):
        seen.append(route.request.url)
        route.continue_()

    page.route("**/api/configs", _count)
    page.fill(_SEARCH, "b")
    page.wait_for_function(_ONE_DOT)

    page.fill(_SEARCH, "")

    page.wait_for_function(_TWO_DOTS)
    assert seen == []


def test_a_successful_reload_reruns_the_search_and_drops_the_old_failure(open_page, repo):
    # F27：後端恢復後按「檢查差異」→ 清單與搜尋一起是現在的：紅框消失、只剩命中那份、摘要檢查完成。
    page = _two_entries(open_page, repo)
    _search_fails(page)
    page.unroute(_ANY_SEARCH)

    page.click("[data-testid='rescan']")

    page.wait_for_selector(_SEARCH_ERROR, state="detached")
    page.wait_for_function(_ONE_DOT)
    assert page.is_visible(f"[data-testid='tree-item-{_SECOND_UID}']")
    _scan_says(page, "全部一致")


def test_a_successful_reload_uses_fresh_hits_not_the_old_ones(open_page, repo):
    # F27：載入成功重跑搜尋，命中是現在的（後端這次說命中 a），不是上一次留下的 b。
    page = _two_entries(open_page, repo)
    page.fill(_SEARCH, "b")
    page.wait_for_function(_ONE_DOT)
    page.route(
        _ANY_SEARCH,
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=_hits(_PARAM_UID)
        ),
    )

    page.click("[data-testid='rescan']")

    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='tree-item-{_SECOND_UID}']", state="detached")


def test_a_reload_whose_rerun_search_still_fails_keeps_the_error_and_does_not_claim_success(
    open_page, repo
):
    # F27：清單讀到了、重跑搜尋仍失敗 → 紅框留著（這一次的原因），摘要不寫成「檢查完成」。
    page = _two_entries(open_page, repo)
    _search_fails(page)

    page.click("[data-testid='rescan']")

    page.wait_for_function(
        "() => !document.querySelector(\"[data-testid='scan-status']\")"
        ".textContent.includes('檢查中')"
    )
    page.wait_for_selector(_SEARCH_ERROR)
    said = page.inner_text(_SCAN)
    assert "檢查完成" not in said
    assert "搜尋失敗" in said


# ── 操作後的回饋與位置保持（#50）────────────────────────────────────────────────
# 做完一個動作：說一聲成了，而且人剛才的位置（折疊了什麼、捲到哪、焦點在哪）要留著。

_NESTED = "robot:\n  name: amr\n  speed: 1.5\ncamera:\n  fps: 30\n" + "".join(
    f"filler_{index}: {index}\n" for index in range(40)
)


def _collapsed(page, uid) -> list:
    return page.evaluate(
        "uid => [...document.querySelectorAll(`[data-testid='panel-${uid}']"
        " li[data-container='true'][data-collapsed='true']`)].map(node => node.dataset.name)",
        uid,
    )


def _open_nested(open_page, repo):
    _listing_many(repo, {"a": _NESTED})
    page = _enter_identity(open_page())
    page.set_viewport_size({"width": 1200, "height": 500})
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    return page


def test_saving_a_draft_says_it_was_saved_and_is_not_yet_promoted(open_page, repo):
    page = _open_nested(open_page, repo)
    page.fill(f"{_row('camera.fps')} input", "60")

    _save(page, _PARAM_UID)

    note = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-note']"
    page.wait_for_selector(note, state="visible")
    assert page.inner_text(note).startswith("已存為草稿——還沒進版")


def test_saving_a_draft_says_it_does_not_survive_a_service_restart(open_page, repo):
    # 草稿掛在服務的程序上（#51、驗證清單 U40）：重啟後就沒了。存下去的那一刻就說，不要等人
    # 隔天回來才發現——那時候已經沒有東西可以救。
    page = _open_nested(open_page, repo)
    page.fill(f"{_row('camera.fps')} input", "60")

    _save(page, _PARAM_UID)

    note = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-note']"
    page.wait_for_selector(note, state="visible")
    assert "服務重啟後，沒進版的草稿不會留著" in page.inner_text(note)


def test_the_saved_note_goes_away_once_the_field_is_edited_again(open_page, repo):
    # 那句話說的是上一次儲存；又動了欄位還留著，就變成在描述一個已經不成立的狀態。
    page = _open_nested(open_page, repo)
    page.fill(f"{_row('camera.fps')} input", "60")
    _save(page, _PARAM_UID)
    note = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-note']"
    page.wait_for_selector(note, state="visible")

    page.fill(f"{_row('camera.fps')} input", "90")

    page.wait_for_selector(note, state="hidden")


def _row_top(page, path) -> float:
    """那一列離視窗頂端多遠——「人眼前的東西有沒有動」看的是這個，不是 scrollY。"""
    return page.evaluate(
        "name => [...document.querySelectorAll('li[data-name]')]"
        ".find(node => node.dataset.name === name).getBoundingClientRect().top",
        path,
    )


def _scrolled_to_an_edit_far_down(open_page, repo):
    """折疊 robot、改最底下附近的一格、把那一列放在視窗中段——接下來的動作不該把它移走。"""
    page = _open_nested(open_page, repo)
    page.click(f"{_row('robot')} .param-name")  # 折疊 robot
    page.fill(f"{_row('filler_35')} input", "350")
    page.evaluate(
        "name => { const row = [...document.querySelectorAll('li[data-name]')]"
        ".find(node => node.dataset.name === name);"
        " window.scrollBy(0, row.getBoundingClientRect().top - 200); }",
        "filler_35",
    )
    assert page.evaluate("window.scrollY") > 0
    return page


def test_saving_keeps_what_was_collapsed_and_where_the_page_was_scrolled(open_page, repo):
    page = _scrolled_to_an_edit_far_down(open_page, repo)
    before = _row_top(page, "filler_35")

    page.keyboard.press("Control+s")  # 焦點在剛改的那一格；用鍵盤存，不讓點擊自己去捲頁面
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="attached")

    assert _collapsed(page, _PARAM_UID) == ["robot"]
    assert abs(_row_top(page, "filler_35") - before) <= 1


def test_promoting_keeps_what_was_collapsed_and_where_the_page_was_scrolled(open_page, repo):
    # 進版後打開的區塊整個重畫（來源變了），上方還多出一條結果橫幅：眼前那一列不能因此跳走、
    # 折疊的不能全部展開。
    page = _scrolled_to_an_edit_far_down(open_page, repo)
    page.keyboard.press("Control+s")
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="attached")
    before = _row_top(page, "filler_35")

    page.evaluate("() => { promoteAll(); }")  # 按鈕在頁面頂端；直接觸發，不讓點擊把頁面捲回去
    page.wait_for_selector("[data-testid='promote-done']:not([hidden])", state="attached")
    page.wait_for_function(
        "uid => !document.querySelector(`[data-testid='panel-draft-${uid}']:not([hidden])`)"
        " && document.querySelector(`[data-testid='panel-${uid}'] li[data-name='filler_35']"
        " .param-source`).textContent.includes('350')",
        arg=_PARAM_UID,
    )

    assert _collapsed(page, _PARAM_UID) == ["robot"]
    assert abs(_row_top(page, "filler_35") - before) <= 1


def test_discarding_one_draft_keeps_the_focus_inside_that_panel(open_page, repo):
    page = _open_nested(open_page, repo)
    page.fill(f"{_row('camera.fps')} input", "60")
    _save(page, _PARAM_UID)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.focus(f"{_row('camera.fps')} input")

    # 不回傳那個 promise：它要等確認對話框被回答，而回答在下一行——回傳的話 evaluate 會一直等。
    page.evaluate("uid => { discardDrafts(uid, 'a', null); }", _PARAM_UID)
    page.click("[data-testid='confirm-ok']")
    page.wait_for_function(
        "uid => document.querySelector("
        "`[data-testid='panel-${uid}'] li[data-name='camera.fps'] input`).value === '30'",
        arg=_PARAM_UID,
    )

    assert "已捨棄「a」的草稿" in page.inner_text("[data-testid='promote-done']")
    focused = page.evaluate("document.activeElement.closest('li[data-name]')?.dataset.name")
    assert focused == "camera.fps"


def test_onboarding_says_it_worked_and_selects_the_new_config(open_page, browse_root):
    (browse_root / "fresh.yaml").write_text("count: 1\n", encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, "fresh.yaml")
    page.get_by_role("button", name="確認寫入").click()

    page.wait_for_selector("[data-testid='promote-done']:not([hidden])")
    said = page.inner_text("[data-testid='promote-done']")
    assert f"已納管「{browse_root.name}-fresh@" in said and "fresh.yaml" in said
    page.wait_for_selector("#tree li[aria-selected='true']")
    assert "fresh" in page.inner_text("#tree li[aria-selected='true']")


# ── 空狀態（#50）───────────────────────────────────────────────────────────────
# 每一種「這裡沒有東西」都說出是哪一種、接下來可以做什麼。


def test_a_narrowed_search_with_no_match_suggests_widening_the_scope(open_page, listing):
    listing("a")
    page = _enter_identity(open_page())
    page.select_option("[data-testid='search-scope']", "參數值")

    page.fill("[data-testid='search-input']", "zzz")

    page.wait_for_selector("[data-testid='no-matches']")
    said = page.inner_text("[data-testid='no-matches']")
    assert "在「參數值」範圍內找不到含「zzz」的 config" in said
    assert "把搜尋範圍改成「全部」" in said


def test_the_empty_list_does_not_point_a_read_only_viewer_at_a_button_they_lack(open_page):
    # 唯讀的人沒有「納管」可按：空狀態不叫他去按一顆不存在的按鈕。
    holder = _enter_identity(open_page())
    holder.wait_for_selector("[data-testid='promote-all']", state="visible")
    viewer = open_page(same_browser_as=holder)
    viewer.wait_for_selector("[data-testid='readonly-banner']", state="visible")

    viewer.evaluate("render()")

    assert viewer.inner_text("[data-testid='empty-state']") == "還沒有納管任何 config。"


def test_a_config_never_edited_explains_its_empty_history(open_page, browse_root, api):
    # 剛納管、還沒改過：預設（只看內容變更）是空的——說明原因與去哪裡看，不留一片空白。
    entry = _history_via_api(api, browse_root, ["count: 1\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"], expect_entries=False)

    page.wait_for_selector("[data-testid='history-empty']")

    said = page.inner_text("[data-testid='history-empty']")
    assert "納管後還沒有改過內容" in said and "下一步：切到「全部」" in said


def test_a_history_with_a_single_record_says_there_is_nothing_to_compare_yet(
    open_page, browse_root, api
):
    entry = _history_via_api(api, browse_root, ["count: 1\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"], expect_entries=False)

    page.click("[data-testid='history-filter'] button[data-filter='all']")

    page.wait_for_selector("[data-testid='history-single']")
    assert "還沒有更早的版本可以比較或退回" in page.inner_text("[data-testid='history-single']")


def test_a_history_with_several_records_has_no_single_record_note(open_page, browse_root, api):
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    page.click("[data-testid='history-filter'] button[data-filter='all']")

    page.wait_for_selector("[data-testid^='history-entry-']")
    page.wait_for_timeout(200)
    assert page.query_selector("[data-testid='history-single']") is None


def test_an_empty_directory_says_so_while_browsing(open_page, browse_root):
    (browse_root / "nothing_here").mkdir()
    page = _enter_identity(open_page())
    page.click("[data-testid='open-browse']")
    page.wait_for_selector(f"[data-testid='browse-root-{browse_root}']")
    page.click(f"[data-testid='browse-root-{browse_root}']")
    page.wait_for_selector("[data-testid='browse-entry-nothing_here']")

    page.click("[data-testid='browse-entry-nothing_here']")

    page.wait_for_selector("[data-testid='browse-empty']")
    assert "這個目錄是空的" in page.inner_text("[data-testid='browse-empty']")


# ── 鍵盤操作（#50、§7.10）──────────────────────────────────────────────────────
# 樹：↑／↓ 移動（Home／End 到頭尾）、Enter 展開、Esc 收合；Ctrl+S 儲存目前區塊。

_TREE_ITEMS = "[...document.querySelectorAll('#tree li[data-uid]')]"


def _tree_order(page) -> list:
    return page.evaluate(f"{_TREE_ITEMS}.map(node => node.dataset.uid)")


def _selected(page):
    return page.evaluate(
        "(document.querySelector(\"#tree li[aria-selected='true']\") || {dataset: {}}).dataset.uid"
    )


def _focused_uid(page):
    return page.evaluate("document.activeElement.dataset.uid")


def _three_configs(open_page, repo):
    _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n", "c": "gain: 2\n"})
    page = _enter_identity(open_page())
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}']")
    return page


def test_arrow_keys_move_through_the_tree_in_the_order_shown(open_page, repo):
    page = _three_configs(open_page, repo)
    first, second, third = _tree_order(page)
    page.click(f"[data-testid='tree-item-{first}']")

    page.keyboard.press("ArrowDown")
    after_down = (_selected(page), _focused_uid(page))
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowDown")  # 已經在最後一個：停住，不繞回開頭
    at_end = _selected(page)
    page.keyboard.press("ArrowUp")

    assert after_down == (second, second)
    assert at_end == third
    assert _selected(page) == second


def test_home_and_end_jump_to_the_first_and_last_config(open_page, repo):
    page = _three_configs(open_page, repo)
    first, _second, third = _tree_order(page)
    page.click(f"[data-testid='tree-item-{first}']")

    page.keyboard.press("End")
    at_end = _selected(page)
    page.keyboard.press("Home")

    assert (at_end, _selected(page)) == (third, first)


def test_the_tree_is_one_tab_stop(open_page, repo):
    # Tab 只停在一個節點上、節點之間用方向鍵：不必 Tab 過整棵樹才到得了工作區。
    page = _three_configs(open_page, repo)

    stops = page.evaluate(f"{_TREE_ITEMS}.filter(node => node.tabIndex === 0).length")

    assert stops == 1


def test_enter_expands_the_selected_config_and_escape_collapses_it(open_page, repo):
    page = _three_configs(open_page, repo)
    page.click(f"[data-testid='tree-item-{_PARAM_UID}']")

    page.keyboard.press("Enter")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    page.keyboard.press("Escape")

    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="detached")
    assert _focused_uid(page) == _PARAM_UID  # 焦點還在樹上，可以繼續用方向鍵


def test_the_selection_and_focus_survive_a_rescan(open_page, repo):
    # 樹重畫時整棵換掉；選取與焦點要留著，否則方向鍵走到一半就掉回開頭。
    page = _three_configs(open_page, repo)
    _first, second, _third = _tree_order(page)
    page.click(f"[data-testid='tree-item-{second}']")

    page.evaluate("load()")
    page.wait_for_timeout(300)
    page.keyboard.press("ArrowDown")

    assert _selected(page) == _tree_order(page)[2]


def test_escape_inside_a_panel_collapses_it_and_returns_focus_to_the_tree(open_page, repo):
    page = _three_configs(open_page, repo)
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    page.focus(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-history']")

    page.keyboard.press("Escape")

    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="detached")
    assert _focused_uid(page) == _PARAM_UID


def test_escape_while_typing_in_a_field_does_not_collapse_the_panel(open_page, repo):
    page = _three_configs(open_page, repo)
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    page.fill(f"{_row('count')} input", "4")

    page.keyboard.press("Escape")

    page.wait_for_timeout(200)
    assert page.is_visible(f"[data-testid='panel-{_PARAM_UID}']")
    assert page.input_value(f"{_row('count')} input") == "4"
    assert page.is_hidden(_CONFIRM)  # 連「要不要關」都不該問：這個 Esc 不是在收合


def test_collapsing_a_panel_with_unsaved_edits_asks_first(open_page, repo):
    # 關掉就沒了：先問。取消→區塊與改動都還在；確認→才收合。× 與 Esc 走同一條路。
    page = _three_configs(open_page, repo)
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    page.fill(f"{_row('count')} input", "4")
    close = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-close']"

    page.click(close)
    page.wait_for_selector(f"{_CONFIRM}[open]")
    asked = page.inner_text("[data-testid='confirm-body']")
    label = page.inner_text("[data-testid='confirm-ok']")
    page.click("[data-testid='confirm-cancel']")
    kept = page.input_value(f"{_row('count')} input")
    page.click(close)
    page.click("[data-testid='confirm-ok']")

    assert "有還沒儲存的改動" in asked and label == "關閉並丟掉改動"
    assert kept == "4"
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="detached")


def test_collapsing_a_panel_without_edits_does_not_ask(open_page, repo):
    page = _three_configs(open_page, repo)
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")

    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-close']")

    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="detached")
    assert page.is_hidden(_CONFIRM)


def test_ctrl_s_saves_the_panel_being_edited(open_page, repo):
    page = _three_configs(open_page, repo)
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    page.fill(f"{_row('count')} input", "4")

    page.keyboard.press("Control+s")

    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    assert page.inner_text("[data-testid='promote-all']") == "進版 (1)"


def test_ctrl_s_saves_only_the_panel_that_has_the_focus(open_page, repo):
    page = _three_configs(open_page, repo)
    for uid in (_PARAM_UID, _SECOND_UID):
        page.dblclick(f"[data-testid='tree-item-{uid}']")
        page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")
    page.fill(f"[data-testid='panel-{_PARAM_UID}'] li[data-name='count'] input", "4")
    page.fill(f"[data-testid='panel-{_SECOND_UID}'] li[data-name='speed'] input", "2.5")

    page.keyboard.press("Control+s")  # 焦點在第二份（剛填的那一格）

    page.wait_for_selector(_draft_dot(_SECOND_UID), state="visible")
    assert page.inner_text("[data-testid='promote-all']") == "進版 (1)"
    assert page.query_selector(_draft_dot(_PARAM_UID)) is None


def test_ctrl_s_from_the_tree_saves_the_selected_config(open_page, repo):
    page = _three_configs(open_page, repo)
    for uid in (_PARAM_UID, _SECOND_UID):
        page.dblclick(f"[data-testid='tree-item-{uid}']")
        page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")
    page.fill(f"[data-testid='panel-{_PARAM_UID}'] li[data-name='count'] input", "4")
    page.click(f"[data-testid='tree-item-{_PARAM_UID}']")

    page.keyboard.press("Control+s")

    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")


def test_ctrl_s_with_nothing_to_save_says_so(open_page, repo):
    # 按了卻什麼都沒發生最讓人困惑：說出為什麼沒存。
    page = _three_configs(open_page, repo)
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    page.focus(f"{_row('count')} input")

    page.keyboard.press("Control+s")

    note = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-note']"
    page.wait_for_selector(note, state="visible")
    assert page.inner_text(note) == "沒有還沒儲存的改動。"


# ── 確認對話框的一致性（#50）───────────────────────────────────────────────────
# 所有要先確認的動作共用一個對話框：確認鈕寫的是動作本身、開啟時焦點在取消、Esc 是取消。

_CONFIRM = "[data-testid='confirm-dialog']"


def _with_a_draft(open_page, repo):
    _listing_many(repo, {"a": "count: 3\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    return page


def test_the_confirm_button_names_the_action_instead_of_a_generic_confirm(open_page, repo):
    page = _with_a_draft(open_page, repo)

    page.click("[data-testid='discard-all']")
    page.wait_for_selector(f"{_CONFIRM}[open]")
    discard = page.inner_text("[data-testid='confirm-ok']")
    page.click("[data-testid='confirm-cancel']")
    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-unmanage']")
    page.wait_for_selector(f"{_CONFIRM}[open]")
    unmanage = page.inner_text("[data-testid='confirm-ok']")

    assert (discard, unmanage) == ("捨棄變更", "解除納管")


def test_the_confirm_dialog_opens_with_focus_on_cancel(open_page, repo):
    # 手滑按到 Enter 不會把東西丟掉：預設落在安全的那一邊。
    page = _with_a_draft(open_page, repo)
    page.click("[data-testid='discard-all']")
    page.wait_for_selector(f"{_CONFIRM}[open]")

    focused = page.evaluate("document.activeElement.dataset.testid")
    page.keyboard.press("Enter")

    assert focused == "confirm-cancel"
    page.wait_for_selector(f"{_CONFIRM}:not([open])", state="attached")
    assert page.inner_text("[data-testid='promote-all']") == "進版 (1)"  # 草稿還在


def test_escape_cancels_the_confirm_dialog(open_page, repo):
    page = _with_a_draft(open_page, repo)
    page.click("[data-testid='discard-all']")
    page.wait_for_selector(f"{_CONFIRM}[open]")

    page.keyboard.press("Escape")

    page.wait_for_selector(f"{_CONFIRM}:not([open])", state="attached")
    assert page.inner_text("[data-testid='promote-all']") == "進版 (1)"


def test_escape_answers_the_confirmation_with_a_no(open_page, repo):
    # Esc 不只是把對話框關掉——等著答案的那個動作要真的收到「取消」。不然它一直掛著，下一次別的
    # 確認按下「確認」時，這個沒收尾的動作會跟著一起執行。
    page = _with_a_draft(open_page, repo)
    page.evaluate(
        "() => { window.answer = 'pending';"
        " confirmAction('要嗎？', '…').then((answer) => { window.answer = answer; }); }"
    )
    page.wait_for_selector(f"{_CONFIRM}[open]")

    page.keyboard.press("Escape")

    page.wait_for_function("window.answer !== 'pending'")
    assert page.evaluate("window.answer") is False


def test_a_confirmation_opened_right_after_another_is_not_cancelled_by_the_first(open_page, repo):
    # 對話框關閉的事件晚一拍才到：上一個確認剛按下、下一個緊接著開，不能被那個晚到的事件當成取消。
    page = _with_a_draft(open_page, repo)
    page.evaluate(
        """() => {
          window.answers = [];
          confirmAction("第一個？", "…").then((answer) => {
            window.answers.push(answer);
            confirmAction("第二個？", "…").then((second) => window.answers.push(second));
          });
          document.querySelector("[data-testid='confirm-ok']").click();
        }"""
    )

    page.wait_for_timeout(300)

    assert page.evaluate("window.answers") == [True]  # 第二個還在等人回答
    assert page.inner_text("[data-testid='confirm-title']") == "第二個？"
    page.click("[data-testid='confirm-ok']")
    page.wait_for_function("window.answers.length === 2")
    assert page.evaluate("window.answers") == [True, True]


def test_a_confirmation_without_listed_items_shows_no_empty_list(open_page, repo):
    page = _with_a_draft(open_page, repo)

    page.click("[data-testid='discard-all']")
    page.wait_for_selector(f"{_CONFIRM}[open]")

    assert page.is_hidden("[data-testid='confirm-items']")


def test_removing_a_root_lists_the_affected_configs_in_the_same_dialog(open_page, browse_root):
    # 移除白名單的確認也走共用的對話框，受影響的納管項目列在裡面（資訊性：它們不會被解除納管）。
    page = _open_whitelist_as_developer(open_page())
    page.wait_for_selector(f"[data-testid='whitelist-root-{browse_root}']")
    affected = [{"ref": "nav@amr01-abc", "target": f"{browse_root}/nav.yaml"}]

    def answer(route):
        if route.request.method != "DELETE":
            route.continue_()
            return
        detail = {"kind": "confirm_required", "message": "需要確認", "affected": affected}
        route.fulfill(
            status=409, content_type="application/json", body=json.dumps({"detail": detail})
        )

    page.route("**/api/allowed-roots", answer)

    page.locator(
        f"[data-testid='whitelist-root-{browse_root}'] [data-testid='whitelist-remove']"
    ).click()

    page.wait_for_selector(f"{_CONFIRM}[open]")
    listed = page.inner_text("[data-testid='confirm-items']")
    assert listed == f"nav@amr01-abc：{browse_root}/nav.yaml"
    assert "以下 1 份已納管的設定" in page.inner_text("[data-testid='confirm-body']")
    assert "不受影響" in page.inner_text("[data-testid='confirm-body']")


# ── 進行中的指示（#50）─────────────────────────────────────────────────────────
# 會寫入或要等一下的動作：按下後按鈕標成進行中（aria-busy、文字「…中」），做完還原；進行中再按
# 不會送出第二次。這裡把請求扣住不放，看那段期間的畫面。


def _hold(page, pattern, method="POST", late=0.0):
    """把符合的請求扣住不回；回 (被扣住的清單, 放行函式)。其他方法照常放行。

    放行之前先等到真的扣住（`take_held`）。`late` 見 `_note_held`。
    """
    held = []

    def handler(route):
        if route.request.method != method:
            route.continue_()
        elif hold_back(route):
            _note_held(held, route, late)

    page.route(pattern, handler)

    def release():
        for route in take_held(page, held):
            route.continue_()
        page.unroute(pattern)

    return held, release


def _busy(page, selector) -> bool:
    return page.get_attribute(selector, "aria-busy") == "true"


# ── 請求晚到（#499）──────────────────────────────────────────────────────────
# 頁面先標進行中、再送請求：看到「…中」時，請求不一定已經到攔截器手上。晚到的版本把那個請求延後
# _LATE_MS 毫秒（真實時間），比「從按下到數」長、比等到扣住的上限短（held_routes._HOLD_LIMIT，
# 5 秒）。

_LATE_MS = 2_500
# 方法與網址結尾都相符的請求，先等 late.ms 毫秒才交給原本的 fetch；其餘照常。apiFetch 每次呼叫時才取
# 全域的 fetch（同 `_track_requests`），所以開頁前包住就攔得到。
_LATE_FETCH = """late => {
  const fetch_ = window.fetch;
  window.fetch = (url, init = {}) => {
    if ((init.method || "GET") !== late.method || !String(url).endsWith(late.path)) {
      return fetch_(url, init);
    }
    const wait = new Promise((resolve) => { setTimeout(resolve, late.ms); });
    return wait.then(() => fetch_(url, init));
  };
}"""


def _sent_late(open_page, method: str, path: str):
    """開頁前包住頁面 fetch 的 `open_page`：方法是 `method`、網址以 `path` 結尾的請求，在頁面裡延後
    `_LATE_MS` 毫秒才送出。用頁面自己的 `setTimeout`，所以只給沒有裝假時鐘的規格用。"""
    late = json.dumps({"method": method, "path": path, "ms": _LATE_MS})
    script = f"({_LATE_FETCH})({late});"
    return functools.partial(open_page, prepare=lambda page: page.add_init_script(script))


def _note_held(held: list, route, late: float) -> None:
    """把扣住的請求記進清單；`late` 秒不是 0 時，真實時間晚那麼久才記（請求晚到的版本，#499）。

    給頁面時鐘被停住的規格用：頁面的計時器只有快轉推得動，在頁面裡延後會被快轉一起推過去。
    計時器另起一條執行緒，只做 `list.append`、不呼叫 Playwright，所以不受頁面的假時鐘控制，
    也不會卡住規格本身。

    限制：和 `release()` 同時用時，記進來的那一刻若落在 `take_held` 複製清單與清空之間，
    那一個會被清掉、不放行；用到 `late` 的規格不呼叫 `release()`。
    """
    if not late:
        held.append(route)
        return
    timer = threading.Timer(late, held.append, (route,))
    timer.daemon = True
    timer.start()


def _promote_and_press_again(open_page, repo):
    _listing_many(repo, {"a": "count: 3\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    held, release = _hold(page, "**/api/promote")
    button = "[data-testid='promote-all']"

    page.click(button)
    page.wait_for_selector(f"{button}[aria-busy='true']")
    assert page.inner_text(button) == "進版中…"
    page.evaluate("document.querySelector(\"[data-testid='promote-all']\").click()")  # 再按一下
    page.wait_for_timeout(200)
    wait_until_held(page, held)  # 數之前等到扣住（#499）；上面的固定等待留給誤送的第二次
    assert len(held) == 1  # 沒有送出第二次

    release()

    page.wait_for_selector("[data-testid='promote-done']:not([hidden])")
    # 結果先寫出來；按鈕等重掃、打開的區塊重畫完才還原（F12），等它放開再看
    page.wait_for_selector(f"{button}:not([aria-busy='true'])")
    assert page.inner_text(button) == "進版 (0)"
    assert not _busy(page, button)


def test_promote_shows_it_is_running_and_cannot_be_sent_twice(open_page, repo):
    _promote_and_press_again(open_page, repo)


def test_promote_cannot_be_sent_twice_even_when_the_request_arrives_late(open_page, repo):
    _promote_and_press_again(_sent_late(open_page, "POST", "/api/promote"), repo)


def test_saving_a_draft_shows_it_is_running(open_page, repo):
    _listing_many(repo, {"a": "count: 3\n"})
    page = _enter_identity(open_page())
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    page.fill(f"{_row('count')} input", "4")
    _held, release = _hold(page, "**/api/drafts")
    save = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save']"

    page.click(save)

    page.wait_for_selector(f"{save}[aria-busy='true']")
    assert page.inner_text(save) == "儲存中…"
    release()
    page.wait_for_selector(f"[data-testid='panel-draft-{_PARAM_UID}']")


def test_a_confirmed_action_is_busy_only_after_the_confirmation(open_page, repo):
    # 確認對話框還開著時動作還沒開始：按鈕不該已經寫著「捨棄中…」。
    _listing_many(repo, {"a": "count: 3\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    held, release = _hold(page, "**/api/drafts", method="DELETE")
    button = "[data-testid='discard-all']"

    page.click(button)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    assert not _busy(page, button) and page.inner_text(button) == "捨棄變更"
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector(f"{button}[aria-busy='true']")
    assert page.inner_text(button) == "捨棄中…"
    wait_until_held(page, held)
    assert len(held) == 1
    release()
    page.wait_for_function("document.querySelector(\"[data-testid='discard-all']\").disabled")
    assert page.inner_text(button) == "捨棄變更"


def _enter_and_press_enter_again(open_page):
    page = open_page()
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    held, release = _hold(page, "**/api/session")

    _fill_identity(page)

    page.wait_for_selector("#identity button.enter[aria-busy='true']")
    assert page.inner_text("#identity button.enter") == "進入中…"
    # 等的時候在欄位裡再按一次 Enter：表單會再送出一次，但不會多打一發請求。
    page.press("[data-testid='identity-name']", "Enter")
    page.wait_for_timeout(200)
    wait_until_held(page, held)  # 數之前等到扣住（#499）；上面的固定等待留給誤送的第二次
    assert len(held) == 1
    release()
    page.wait_for_selector("[data-testid='config-tree']", state="visible")


def test_entering_the_identity_shows_it_is_running(open_page):
    _enter_and_press_enter_again(open_page)


def test_entering_the_identity_shows_it_is_running_even_when_the_request_arrives_late(
    open_page,
):
    _enter_and_press_enter_again(_sent_late(open_page, "POST", "/api/session"))


def _discard_and_trigger_again(open_page, repo):
    # 捨棄中又被觸發一次：不再跳一次確認對話框、也不多送一發。
    _listing_many(repo, {"a": "count: 3\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    held, release = _hold(page, "**/api/drafts", method="DELETE")
    page.click("[data-testid='discard-all']")
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector("[data-testid='discard-all'][aria-busy='true']")

    page.evaluate("() => { discardDrafts(null, null); }")
    page.wait_for_timeout(200)

    assert page.is_hidden("[data-testid='confirm-dialog']")
    wait_until_held(page, held)  # 數之前等到扣住（#499）；上面的固定等待留給誤送的第二次
    assert len(held) == 1
    release()
    page.wait_for_function("document.querySelector(\"[data-testid='discard-all']\").disabled")


def test_a_running_action_does_not_reopen_its_confirmation(open_page, repo):
    _discard_and_trigger_again(open_page, repo)


def test_a_running_action_does_not_reopen_its_confirmation_even_when_the_request_arrives_late(
    open_page, repo
):
    _discard_and_trigger_again(_sent_late(open_page, "DELETE", "/api/drafts"), repo)


def test_checking_for_differences_marks_the_button_busy(open_page, listing):
    listing("a")
    page = _enter_identity(open_page())
    page.wait_for_selector("[data-testid='tree-item-mfz3k9q1']")
    _held, release = _hold(page, "**/api/configs", method="GET")

    page.click("[data-testid='rescan']")

    page.wait_for_selector("[data-testid='rescan'][aria-busy='true']")
    assert page.inner_text("[data-testid='rescan']") == "檢查中…"
    release()
    page.wait_for_selector("[data-testid='scan-status'][data-state='done']")
    assert page.inner_text("[data-testid='rescan']") == "檢查差異"


# ── 開發／部署模式徽章（#47）──────────────────────────────────────────────────
# 模式由後端判定、前端只顯示（ADR-00000020：讓使用者清楚知道自己處於哪個模式，而非阻擋）。


def test_the_header_says_which_mode_the_backend_is_running_in(open_page, api):
    page = open_page(identity=_REMEMBERED)

    page.wait_for_selector("[data-testid='current-mode']:not(:empty)")
    assert page.inner_text("[data-testid='current-mode']") == "部署模式"
    assert page.get_attribute("body", "data-mode") == "deployment"


def test_a_development_mode_answer_shows_as_development(open_page, api):
    # 就地起的服務是部署模式；開發模式那一邊以攔截回應驗——文案對照表兩格都要真的走到。
    page = open_page(identity=_REMEMBERED)
    page.wait_for_selector("[data-testid='current-mode']:not(:empty)")
    page.route(
        "**/api/mode",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps({"mode": "development"})
        ),
    )

    page.evaluate("loadMode()")

    page.wait_for_selector("[data-testid='current-mode']:has-text('開發模式')")
    assert page.get_attribute("body", "data-mode") == "development"


def test_an_unknown_mode_is_shown_as_unknown_not_assumed(open_page, api):
    # 問不到模式時不假設任何一種：假設成開發模式會讓依模式開關的行為在部署機上開錯邊（不變式 4）。
    page = open_page(unreachable="**/api/mode", identity=_REMEMBERED)

    page.wait_for_selector("[data-testid='current-mode']:has-text('模式未知')")
    assert page.get_attribute("body", "data-mode") is None


# ── W7 檔案瀏覽（#13）────────────────────────────────────────────────────────


def test_opening_the_browser_lists_the_whitelist_roots(open_page, browse_root):
    page = _open_browser(open_page())

    # 根清單由 GET /api/allowed-roots 非同步填入——等它出現再讀，不然讀到空的。
    page.wait_for_selector("[data-testid^='browse-root-']")
    roots = page.eval_on_selector_all(
        "[data-testid='browse-roots'] [data-testid^='browse-root-']",
        "ns => ns.map(n => n.dataset.path)",
    )
    assert str(browse_root) in roots


def test_picking_a_root_lists_its_directory_contents(open_page, browse_root):
    (browse_root / "params").mkdir()
    (browse_root / "nav.yaml").write_text("a: 1\n", encoding="utf-8")
    page = _open_browser(open_page())

    page.click(f"[data-testid='browse-root-{browse_root}']")
    page.wait_for_selector("[data-testid='browse-list']")

    # list（非 dict）比對，順序即後端排序：nav.yaml 在 params 之前。
    assert _browse_entries(page) == [["nav.yaml", "file"], ["params", "dir"]]


def test_clicking_a_folder_descends_and_updates_the_breadcrumb(open_page, browse_root):
    (browse_root / "params").mkdir()
    (browse_root / "params" / "deep.yaml").write_text("d: 1\n", encoding="utf-8")
    page = _open_browser(open_page())
    page.click(f"[data-testid='browse-root-{browse_root}']")
    page.wait_for_selector("[data-testid='browse-entry-params']")

    page.click("[data-testid='browse-entry-params']")
    page.wait_for_selector("[data-testid='browse-entry-deep.yaml']")

    # 下鑽到 params 的內容，麵包屑多了 params 這一段。
    assert _browse_entries(page) == [["deep.yaml", "file"]]
    segments = page.eval_on_selector_all(
        "[data-testid='breadcrumb'] [data-path]", "ns => ns.map(n => n.dataset.path)"
    )
    # 夾在白名單根為界：第一段就是根本身，且沒有任何段是根的嚴格上層（不讓人點到根之上）。
    assert segments[0] == str(browse_root)
    assert str(browse_root / "params") in segments
    assert all(seg == str(browse_root) or seg.startswith(f"{browse_root}/") for seg in segments)


def test_clicking_a_breadcrumb_segment_goes_back_up(open_page, browse_root):
    (browse_root / "params").mkdir()
    (browse_root / "params" / "deep.yaml").write_text("d: 1\n", encoding="utf-8")
    (browse_root / "nav.yaml").write_text("a: 1\n", encoding="utf-8")
    page = _open_browser(open_page())
    page.click(f"[data-testid='browse-root-{browse_root}']")
    page.wait_for_selector("[data-testid='browse-entry-params']")
    page.click("[data-testid='browse-entry-params']")
    page.wait_for_selector("[data-testid='browse-entry-deep.yaml']")

    # 點麵包屑上的根那一段 → 回到根的內容。
    page.click(f"[data-testid='breadcrumb'] [data-path='{browse_root}']")
    page.wait_for_selector("[data-testid='browse-entry-nav.yaml']")

    assert _browse_entries(page) == [["nav.yaml", "file"], ["params", "dir"]]


def test_a_manual_absolute_path_browses_that_directory(open_page, browse_root):
    (browse_root / "params").mkdir()
    (browse_root / "params" / "deep.yaml").write_text("d: 1\n", encoding="utf-8")
    page = _open_browser(open_page())

    page.fill("[data-testid='browse-path-input']", str(browse_root / "params"))
    page.click("text=前往")
    page.wait_for_selector("[data-testid='browse-entry-deep.yaml']")

    assert _browse_entries(page) == [["deep.yaml", "file"]]


def test_clicking_a_file_selects_it(open_page, browse_root):
    (browse_root / "nav.yaml").write_text("a: 1\n", encoding="utf-8")
    page = _open_browser(open_page())
    page.click(f"[data-testid='browse-root-{browse_root}']")
    page.wait_for_selector("[data-testid='browse-entry-nav.yaml']")

    page.click("[data-testid='browse-entry-nav.yaml']")
    page.wait_for_selector("[data-testid='browse-selection']")

    assert str(browse_root / "nav.yaml") in page.inner_text("[data-testid='browse-selection']")


def test_a_general_user_sees_the_reason_and_the_allowed_range_not_an_add_entry(
    open_page, browse_root, tmp_path
):
    # 一般使用者手動打一個白名單外的路徑 → 看到原因與唯讀允許範圍，但沒有加入白名單入口。
    outside = tmp_path / "outside"
    outside.mkdir()
    page = _open_browser(open_page())  # 一般使用者

    page.fill("[data-testid='browse-path-input']", str(outside))
    page.get_by_role("button", name="前往").click()
    page.wait_for_selector("[data-testid='browse-rejected']")

    rejected = page.locator("[data-testid='browse-rejected']")
    assert rejected.get_attribute("data-kind") == "outside_roots"
    assert "白名單之外" in page.inner_text("[data-testid='browse-rejected']")
    assert page.get_by_role("button", name="加入白名單").count() == 0
    assert page.is_visible("[data-testid='allowed-range']")


def test_a_developer_sees_an_add_to_whitelist_entry_prefilled_with_the_rejected_path(
    open_page, browse_root, tmp_path
):
    outside = tmp_path / "outside_dev"
    outside.mkdir()
    page = _open_browser_as_developer(open_page())

    page.fill("[data-testid='browse-path-input']", str(outside))
    page.get_by_role("button", name="前往").click()
    page.wait_for_selector("[data-testid='whitelist-prefix-input']")

    assert page.get_by_role("button", name="加入白名單").count() == 1
    assert page.input_value("[data-testid='whitelist-prefix-input']") == str(outside)


def test_a_developer_adds_the_rejected_path_then_browsing_it_succeeds(
    open_page, browse_root, tmp_path
):
    # AC2 的完整迴路：白名單外被拒 → 開發者加入 → 同一畫面重跑瀏覽、現在列得出內容。
    outside = tmp_path / "onboarded"
    outside.mkdir()
    (outside / "cfg.yaml").write_text("a: 1\n", encoding="utf-8")
    page = _open_browser_as_developer(open_page())
    page.fill("[data-testid='browse-path-input']", str(outside))
    page.get_by_role("button", name="前往").click()
    page.wait_for_selector("[data-testid='whitelist-prefix-input']")

    page.get_by_role("button", name="加入白名單").click()
    # 人工驗證 U13：這個入口原本一按就生效。現在與白名單維護同一套流程——先說即將開放的範圍與
    # 底下有幾個可納管檔，確認了才加入；取消什麼都不變。
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    said = page.inner_text("[data-testid='confirm-body']")
    assert str(outside) in said and "1 個可納管檔" in said
    page.click("[data-testid='confirm-cancel']")
    assert page.is_visible("[data-testid='whitelist-prefix-input']")
    assert page.query_selector("[data-testid='browse-entry-cfg.yaml']") is None

    page.get_by_role("button", name="加入白名單").click()
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector("[data-testid='browse-entry-cfg.yaml']")
    assert _browse_entries(page) == [["cfg.yaml", "file"]]


def test_a_not_found_rejection_offers_no_add_entry_even_to_a_developer(open_page, browse_root):
    # 白名單內、但不存在 → not_found；加白名單無濟於事，即使開發者也沒有入口。原本這一則用的是
    # 「指向檔案」，F1（人工驗收 U05）起那會跳到它的目錄並選好它，不再是拒絕。
    page = _open_browser_as_developer(open_page())

    page.fill("[data-testid='browse-path-input']", str(browse_root / "nope.yaml"))
    page.get_by_role("button", name="前往").click()
    page.wait_for_selector("[data-testid='browse-rejected']")

    rejected = page.locator("[data-testid='browse-rejected']")
    assert rejected.get_attribute("data-kind") == "not_found"
    assert page.get_by_role("button", name="加入白名單").count() == 0


def test_a_not_a_directory_rejection_offers_no_add_entry_even_to_a_developer(
    open_page, browse_root
):
    # 白名單內、但不是可選的一般檔案（具名管道）→ not_a_directory；同樣沒有加入白名單的入口。
    os.mkfifo(browse_root / "pipe")
    page = _open_browser_as_developer(open_page())

    page.fill("[data-testid='browse-path-input']", str(browse_root / "pipe"))
    page.get_by_role("button", name="前往").click()
    page.wait_for_selector("[data-testid='browse-rejected']")

    shown = (
        page.locator("[data-testid='browse-rejected']").get_attribute("data-kind"),
        page.get_by_role("button", name="加入白名單").count(),
    )
    assert shown == ("not_a_directory", 0)


# 貼檔案的完整路徑（F1，人工驗收 U05）：跳到它所在的目錄、選好它，和逐層點進去再點它一樣；
# 不自動納管。不存在的路徑說找不到（U10）。


def _go_to(page, path) -> None:
    """在路徑欄貼上 `path` 按「前往」，等結果出來（清單或拒絕，哪一種都行——由規格自己判斷）。"""
    page.fill("[data-testid='browse-path-input']", str(path))
    page.get_by_role("button", name="前往").click()
    page.wait_for_selector(
        "[data-testid='browse-selection']:visible, [data-testid='browse-rejected']:visible"
    )


def test_pasting_a_file_path_selects_that_file_and_offers_to_onboard_it(open_page, browse_root):
    (browse_root / "params").mkdir()
    picked = browse_root / "params" / "deep.yaml"
    picked.write_text("d: 1\n", encoding="utf-8")
    page = _open_browser(open_page())

    _go_to(page, picked)

    shown = (
        page.inner_text("[data-testid='browse-selection']")
        if page.is_visible("[data-testid='browse-selection']") else "",
        page.get_by_role("button", name="檢視並納管").is_visible(),
    )
    assert shown == (f"已選：{os.path.realpath(picked)}", True)


def test_pasting_a_file_path_shows_the_files_of_its_directory(open_page, browse_root):
    (browse_root / "params").mkdir()
    (browse_root / "params" / "deep.yaml").write_text("d: 1\n", encoding="utf-8")
    (browse_root / "params" / "other.yaml").write_text("o: 1\n", encoding="utf-8")
    page = _open_browser(open_page())

    _go_to(page, browse_root / "params" / "deep.yaml")

    assert _browse_entries(page) == [["deep.yaml", "file"], ["other.yaml", "file"]]


def test_a_missing_path_says_to_check_it_and_not_to_onboard_it(open_page, browse_root):
    # 人工驗收 U10 的觀察：畫面上原樣顯示後端那一句——說檢查路徑，不建議納管。
    page = _open_browser(open_page())

    _go_to(page, browse_root / "nope.yaml")

    shown = page.inner_text("[data-testid='browse-rejected']")
    assert ("檢查" in shown, "納管" in shown) == (True, False)


def test_pasting_a_link_to_a_file_selects_the_real_file(open_page, browse_root):
    # 「已選」顯示的是後端解析後的真正路徑（納管記下的也是它），不是貼進來的那條連結。
    (browse_root / "params").mkdir()
    real = browse_root / "params" / "deep.yaml"
    real.write_text("d: 1\n", encoding="utf-8")
    (browse_root / "alias.yaml").symlink_to(real)
    page = _open_browser(open_page())

    _go_to(page, browse_root / "alias.yaml")

    assert page.inner_text("[data-testid='browse-selection']") == f"已選：{os.path.realpath(real)}"


def test_the_add_entry_prefills_the_parent_directory_for_a_rejected_file(
    open_page, browse_root, tmp_path
):
    # 開發者手動打一個白名單外的**檔案**路徑 → 加入白名單入口預填該檔的父目錄，不是檔案本身
    # （白名單根必須是目錄；填檔案會被後端擋）。驗 suggested「檔案則取父目錄」這條契約。
    outside_file = tmp_path / "loose.yaml"
    outside_file.write_text("a: 1\n", encoding="utf-8")
    page = _open_browser_as_developer(open_page())

    page.fill("[data-testid='browse-path-input']", str(outside_file))
    page.get_by_role("button", name="前往").click()
    page.wait_for_selector("[data-testid='whitelist-prefix-input']")

    assert page.input_value("[data-testid='whitelist-prefix-input']") == str(tmp_path)


def test_navigating_to_another_directory_clears_a_previous_file_selection(open_page, browse_root):
    # 選取屬於某個目錄；離開它之後那個「已選」殘留會與目前位置不一致（#13 審查）。
    (browse_root / "params").mkdir()
    (browse_root / "params" / "inner.yaml").write_text("i: 1\n", encoding="utf-8")
    (browse_root / "nav.yaml").write_text("a: 1\n", encoding="utf-8")
    page = _open_browser(open_page())
    page.click(f"[data-testid='browse-root-{browse_root}']")
    page.wait_for_selector("[data-testid='browse-entry-nav.yaml']")
    page.click("[data-testid='browse-entry-nav.yaml']")
    page.wait_for_selector("[data-testid='browse-selection']")

    page.click("[data-testid='browse-entry-params']")
    page.wait_for_selector("[data-testid='browse-entry-inner.yaml']")

    assert page.is_hidden("[data-testid='browse-selection']")


def test_returning_from_the_browser_shows_the_list_again(open_page):
    # W7「返回：關閉瀏覽、回到清單」——往返的另一半，不能只驗開啟。
    page = _open_browser(open_page())

    page.get_by_role("button", name="返回").click()
    page.wait_for_selector("[data-testid='config-tree']", state="visible")

    assert page.is_hidden("[data-testid='browse']")


# 再進入檔案瀏覽時的路徑欄（#445）：從標題列「納管」或納管確認的「取消」進來，欄裡都是空的；
# 停在同一次瀏覽期間不清。再開用 `open-browse` 選，不用名稱「納管」：納管成功之後畫面上可能
# 有「解除納管」，名稱比對是部分相符。

_PATH_FIELD = "[data-testid='browse-path-input']"


def _go_to_directory(page, directory, entry: str) -> None:
    """在路徑欄貼上目錄按「前往」，等它的 `entry` 出現在清單上。"""
    page.fill(_PATH_FIELD, str(directory))
    page.get_by_role("button", name="前往").click()
    page.wait_for_selector(f"[data-testid='browse-entry-{entry}']")


def _back_to_the_list(page) -> None:
    page.get_by_role("button", name="返回").click()
    page.wait_for_selector("[data-testid='config-tree']", state="visible")


def _open_browse_again(page) -> None:
    page.click("[data-testid='open-browse']")
    page.wait_for_selector("[data-testid='browse']", state="visible")


def test_opening_the_browser_again_after_reaching_a_directory_starts_with_an_empty_path_field(
    open_page, browse_root
):
    (browse_root / "params").mkdir()
    (browse_root / "params" / "deep.yaml").write_text("d: 1\n", encoding="utf-8")
    page = _open_browser(open_page())
    _go_to_directory(page, browse_root / "params", "deep.yaml")
    _back_to_the_list(page)

    _open_browse_again(page)

    assert page.input_value(_PATH_FIELD) == ""


def test_opening_the_browser_again_after_a_refused_path_starts_with_an_empty_path_field(
    open_page, browse_root
):
    page = _open_browser(open_page())
    _go_to(page, browse_root / "nope.yaml")
    _back_to_the_list(page)

    _open_browse_again(page)

    assert page.input_value(_PATH_FIELD) == ""


def test_opening_the_browser_again_after_onboarding_a_pasted_file_starts_with_an_empty_path_field(
    open_page, browse_root
):
    picked = browse_root / "fresh.yaml"
    picked.write_text("count: 1\n", encoding="utf-8")
    page = _open_browser(open_page())
    _go_to(page, picked)
    page.get_by_role("button", name="檢視並納管").click()
    page.wait_for_selector("text=將以 hostname")
    page.get_by_role("button", name="確認寫入").click()
    page.wait_for_selector("[data-testid='promote-done']:not([hidden])")

    _open_browse_again(page)

    assert page.input_value(_PATH_FIELD) == ""


def test_cancelling_the_confirmation_of_a_pasted_file_returns_to_an_empty_path_field(
    open_page, browse_root
):
    picked = browse_root / "cancel.yaml"
    picked.write_text("a: 1\n", encoding="utf-8")
    page = _open_browser(open_page())
    _go_to(page, picked)
    page.get_by_role("button", name="檢視並納管").click()
    page.wait_for_selector("text=將以 hostname")

    page.get_by_role("button", name="取消").click()
    page.wait_for_selector("[data-testid='browse']", state="visible")

    assert page.input_value(_PATH_FIELD) == ""


def test_the_next_person_in_the_same_tab_starts_with_an_empty_path_field(open_page, browse_root):
    # 同一個分頁退出、換人進入，不重新載入頁面。「退出」在標題列，瀏覽時看不到，所以先返回。
    page = _open_browser(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    _go_to(page, browse_root / "nope.yaml")
    _back_to_the_list(page)
    page.click(_EXIT)
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    _fill_identity(page, "王小華")
    page.wait_for_selector("[data-testid='config-tree']", state="visible")

    _open_browse_again(page)

    assert page.input_value(_PATH_FIELD) == ""


def test_a_path_typed_key_by_key_after_opening_the_browser_again_is_the_one_reached(
    open_page, browse_root
):
    # 不用 `fill`：它會先清掉欄位，看不到「新打的接在舊路徑後面或插進中間」。
    for name, held in (("first", "one.yaml"), ("second", "two.yaml")):
        (browse_root / name).mkdir()
        (browse_root / name / held).write_text("a: 1\n", encoding="utf-8")
    page = _open_browser(open_page())
    _go_to_directory(page, browse_root / "first", "one.yaml")
    _back_to_the_list(page)
    _open_browse_again(page)
    # 等檔案瀏覽載入完再打字：回到上次的目錄（#560）或根清單，哪一個先出現都可以。
    page.wait_for_selector(_BROWSED_OR_ROOTS)

    page.click(_PATH_FIELD)
    page.keyboard.type(str(browse_root / "second"))
    page.get_by_role("button", name="前往").click()
    # 等新目錄的檔或被拒面板：上次的目錄（#560）的檔已經在清單上，
    # 等「任何一個檔」會先等到它。
    page.wait_for_selector(
        "[data-testid='browse-entry-two.yaml'], "
        "[data-testid='browse-rejected']:visible"
    )

    assert _browse_entries(page) == [["two.yaml", "file"]]


def test_a_refused_path_stays_in_the_path_field(open_page, browse_root):
    # 被拒絕之後停在同一個畫面：剛才輸入的路徑留著，讓人改錯字。
    page = _open_browser(open_page())

    _go_to(page, browse_root / "nope.yaml")

    assert page.input_value(_PATH_FIELD) == str(browse_root / "nope.yaml")


def test_a_path_that_reached_a_directory_stays_in_the_path_field(open_page, browse_root):
    (browse_root / "params").mkdir()
    (browse_root / "params" / "deep.yaml").write_text("d: 1\n", encoding="utf-8")
    page = _open_browser(open_page())

    _go_to_directory(page, browse_root / "params", "deep.yaml")

    assert page.input_value(_PATH_FIELD) == str(browse_root / "params")


# ── 檔案瀏覽記住上次的目錄（#560）─────────────────────────────────────────────
# 同一個目錄裡的檔一份一份納管，每次都要從白名單根重新點進去（U42 預演）：再開檔案瀏覽時回到上次
# 成功瀏覽的目錄（§7.10 的位置保持）。只記在這次開啟的頁面裡：退出、重新整理後回到根。

_BROWSED_OR_ROOTS = (
    "[data-testid='browse-list'] [data-testid^='browse-entry-']:visible, "
    "[data-testid='browse-roots'] [data-testid^='browse-root-']:visible"
)


def _last_breadcrumb(page):
    """等目錄清單或根清單出現，回麵包屑最後一段的路徑；沒有麵包屑（停在根清單）回 None。"""
    page.wait_for_selector(_BROWSED_OR_ROOTS)
    segments = page.eval_on_selector_all(
        "[data-testid='breadcrumb'] [data-path]", "ns => ns.map(n => n.dataset.path)"
    )
    return segments[-1] if segments else None


def _into_u42(page, browse_root):
    """在 browse_root 底下建 u42/robot.yaml，從根點進 u42。回 u42 的路徑。"""
    directory = browse_root / "u42"
    directory.mkdir()
    (directory / "robot.yaml").write_text("max_speed: 1.2\n", encoding="utf-8")
    page.click(f"[data-testid='browse-root-{browse_root}']")
    page.wait_for_selector("[data-testid='browse-entry-u42']")
    page.click("[data-testid='browse-entry-u42']")
    page.wait_for_selector("[data-testid='browse-entry-robot.yaml']")
    return directory


def _confirm_robot(page) -> None:
    page.click("[data-testid='browse-entry-robot.yaml']")
    page.get_by_role("button", name="檢視並納管").click()
    page.wait_for_selector("text=將以 hostname")


def _reopen_after_removing_u42(page, browse_root):
    """點進 u42、回清單、刪掉 u42，再開檔案瀏覽，等根清單出現。回被刪的路徑。"""
    directory = _into_u42(page, browse_root)
    _back_to_the_list(page)
    (directory / "robot.yaml").unlink()
    directory.rmdir()
    _open_browse_again(page)
    page.wait_for_selector(f"[data-testid='browse-root-{browse_root}']")
    return directory


def test_opening_the_browser_after_onboarding_returns_to_the_directory_browsed_last(
    open_page, browse_root
):
    page = _open_browser(open_page())
    directory = _into_u42(page, browse_root)
    _confirm_robot(page)
    page.get_by_role("button", name="確認寫入").click()
    page.wait_for_selector("[data-testid='promote-done']:not([hidden])")

    _open_browse_again(page)

    assert _last_breadcrumb(page) == str(directory)


def test_cancelling_the_confirmation_returns_to_the_directory_browsed_last(open_page, browse_root):
    page = _open_browser(open_page())
    directory = _into_u42(page, browse_root)
    _confirm_robot(page)

    page.get_by_role("button", name="取消").click()

    assert _last_breadcrumb(page) == str(directory)


def test_a_remembered_directory_that_is_gone_says_so_when_the_browser_opens_again(
    open_page, browse_root
):
    page = _open_browser(open_page())

    gone = _reopen_after_removing_u42(page, browse_root)

    assert str(gone) in page.inner_text("[data-testid='browse-hint']")


def test_a_remembered_directory_that_is_gone_falls_back_to_the_roots_without_the_refusal_panel(
    open_page, browse_root
):
    page = _open_browser(open_page())

    _reopen_after_removing_u42(page, browse_root)

    assert (
        page.is_visible(f"[data-testid='browse-root-{browse_root}']"),
        page.is_hidden("[data-testid='browse-rejected']"),
    ) == (True, True)


def test_leaving_and_coming_back_opens_the_browser_at_the_roots(open_page, browse_root):
    # 同一個分頁退出、換人進入（不重新載入）：上一個人瀏覽到哪裡不留給下一個人。
    page = _open_browser(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    _into_u42(page, browse_root)
    _back_to_the_list(page)
    page.click(_EXIT)
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    _fill_identity(page, "王小華")
    page.wait_for_selector("[data-testid='config-tree']", state="visible")

    _open_browse_again(page)

    assert _last_breadcrumb(page) is None


def test_reloading_the_page_opens_the_browser_at_the_roots(open_page, browse_root):
    # 記住的目錄只在這次開啟的頁面裡，不存進瀏覽器。
    page = _open_browser(open_page())
    _into_u42(page, browse_root)
    page.reload()
    page.wait_for_selector("[data-testid='config-tree']", state="visible")

    _open_browse_again(page)

    assert _last_breadcrumb(page) is None


# ── W8 納管確認（#14）────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name, content, fmt",
    [
        ("nav.yaml", "max_vel_x: 0.8\n", "yaml"),
        ("conf.json", '{"a": 1}\n', "json"),
        ("app.toml", "k = 1\n", "toml"),
        ("s.ini", "[sec]\nk = 1\n", "ini"),
    ],
)
def test_onboarding_a_config_of_each_format_shows_it_in_the_list(
    open_page, browse_root, name, content, fmt
):
    # AC1：從介面納管至少三種格式的真實 config，納管後出現在左側樹。
    (browse_root / name).write_text(content, encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, name)

    assert page.input_value("[data-testid='onboard-format']") == fmt  # 副檔名預填的建議
    page.get_by_role("button", name="確認寫入").click()

    stem = name.rsplit(".", 1)[0]
    # 納管後回清單、新條目出現在左側樹（名字由目標路徑推導：<根名>-<檔名>）。
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.wait_for_selector(f"text={browse_root.name}-{stem}")


def test_the_confirm_screen_shows_each_value_type(open_page, browse_root):
    # AC3：顯示每個值的解析型別供確認（可折疊樹，葉節點帶正確 data-type）。
    (browse_root / "types.json").write_text('{"a": 1, "b": "x"}\n', encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, "types.json")

    assert page.get_attribute("[data-testid='onboard-type-a']", "data-type") == "int"
    assert page.get_attribute("[data-testid='onboard-type-b']", "data-type") == "string"


def test_nested_types_render_as_a_collapsible_tree(open_page, browse_root):
    # AC3 的可折疊樹：巢狀 config 的容器節點帶 data-container，子節點型別正確，點容器折疊子節點。
    (browse_root / "nested.json").write_text(
        '{"outer": {"inner": 1}, "arr": [2]}\n', encoding="utf-8"
    )
    page = _open_confirm(open_page(), browse_root, "nested.json")

    assert page.get_attribute("[data-testid='onboard-type-outer']", "data-container") == "true"
    assert page.get_attribute("[data-testid='onboard-type-outer.inner']", "data-type") == "int"
    # 點容器折疊 → 子節點被標為折疊而隱藏（is-collapsed-child → display:none）。
    page.click("[data-testid='onboard-type-outer']")
    page.wait_for_selector("[data-testid='onboard-type-outer.inner']", state="hidden")


def test_a_key_with_a_dot_renders_without_colliding_with_a_nested_field(open_page, browse_root):
    # #219：key 含 . 與巢狀路徑撞號會靜默遺失型別；跳脫後兩者都在，含點 key 的葉名顯示為
    # 原樣 a.b（還原跳脫）、巢狀的顯示為 b（不被切半、不算錯層）。
    (browse_root / "dotkey.json").write_text(
        '{"a.b": "hello", "a": {"b": 123}}\n', encoding="utf-8"
    )
    page = _open_confirm(open_page(), browse_root, "dotkey.json")

    nodes = page.eval_on_selector_all(
        "[data-testid^='onboard-type-']",
        "els => els.map(e => ({name: e.dataset.name, type: e.dataset.type, "
        "leaf: e.querySelector('span').textContent.trim()}))",
    )
    by_name = {n["name"]: n for n in nodes}

    assert by_name["a\\.b"]["type"] == "string"  # 含點 key 的欄位還在
    assert by_name["a.b"]["type"] == "int"  # 巢狀欄位也還在（沒撞號遺失）
    assert by_name["a"]["type"] == "dict"
    assert by_name["a\\.b"]["leaf"] == "a.b"  # 葉名還原成 a.b，不是 a\.b 或被切成 b
    assert by_name["a.b"]["leaf"] == "b"


def test_ambiguous_yaml_gates_the_submit_until_each_is_acked(open_page, browse_root):
    # AC4：歧義以清單呈現（指名值與行號），逐條確認後才可寫入。
    (browse_root / "amb.yaml").write_text("enabled: no\nmode: 08\n", encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, "amb.yaml")
    submit = page.get_by_role("button", name="確認寫入")

    assert submit.is_disabled()  # 有未確認的歧義
    assert "no" in page.inner_text("[data-testid='onboard-ambiguity-1']")  # 指名值與行號
    page.check("[data-testid='onboard-ambiguity-ack-1']")
    assert submit.is_disabled()  # 還有一個未勾
    page.check("[data-testid='onboard-ambiguity-ack-2']")
    # #550：`no` 與 `08` 也是第 1 層會擋的寫法，和歧義同一個閘門，兩則也要勾（協調工作階段
    # 2026-12-14 定：方向 4 和這一則原本的最後一句衝突，只加這兩行）。
    page.check("[data-testid='onboard-lint-ack-1']")
    page.check("[data-testid='onboard-lint-ack-2']")
    assert submit.is_enabled()  # 全部確認後才解鎖


def test_a_rejected_form_gates_the_submit_until_it_is_acked(open_page, browse_root):
    # #550（設計 §6.3）：第 1 層會擋的寫法在確認畫面列出，勾了才能以現況納管。
    (browse_root / "lint550.yaml").write_text("i: 1_000\nn: 1\n", encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, "lint550.yaml")
    submit = page.get_by_role("button", name="確認寫入")

    assert submit.is_disabled()  # 修之前 B1 沒有歧義，偵測完就可按
    item = page.locator("[data-testid='onboard-lint-1']")
    assert item.count() == 1
    assert "第 1 行的值「1_000」：整數不接受底線分隔" in item.inner_text()
    page.check("[data-testid='onboard-lint-ack-1']")
    assert submit.is_enabled()
    submit.click()
    page.wait_for_selector("[data-testid='promote-done']", state="visible")


def test_an_ambiguity_and_a_rejected_form_on_one_line_each_need_their_own_ack(
    open_page, browse_root
):
    # #550：`yes` 同時是歧義與第 1 層的問題；兩種勾選框各自要勾，勾一個不算兩個。
    (browse_root / "lint550_both.yaml").write_text("b: yes\nn: 1\n", encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, "lint550_both.yaml")
    submit = page.get_by_role("button", name="確認寫入")

    page.check("[data-testid='onboard-ambiguity-ack-1']")
    assert submit.is_disabled()  # 修之前只勾歧義就可按
    page.uncheck("[data-testid='onboard-ambiguity-ack-1']")
    page.check("[data-testid='onboard-lint-ack-1']")
    assert submit.is_disabled()
    page.check("[data-testid='onboard-ambiguity-ack-1']")
    assert submit.is_enabled()


def test_the_confirm_screen_previews_the_hostname_and_permissions(open_page, browse_root):
    # AC5：納管前預覽 hostname（核對機器身分），並顯示原始權限（§5.1 一行摘要的第三項）。
    (browse_root / "h.yaml").write_text("a: 1\n", encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, "h.yaml")

    # 斷言「值」非空——_open_confirm 已 wait「將以 hostname」，只斷言該子字串會恆為真；
    # 空 hostname 也會產出「將以 hostname＝ 納管」，所以斷言它不等於那個空值形狀（#14 審查）。
    hostname_text = page.inner_text("[data-testid='onboard-hostname']")
    assert hostname_text.strip() not in ("將以 hostname＝ 納管", "將以 hostname= 納管")
    assert page.inner_text("[data-testid='onboard-permissions']").strip()  # 權限有顯示


# ── W10 設定：新納管預設主機名稱（#385）────────────────────────────────────────────


def _open_settings_page(page):
    page.get_by_role("button", name="設定").click()
    page.wait_for_selector("[data-testid='settings']", state="visible")
    page.wait_for_selector("[data-testid='host-name-saved']:not(:empty)")
    return page


def _record_this_starts_candidate(runtime, hostname):
    start_id = (runtime / "start-id").read_text(encoding="utf-8").strip()
    (runtime / "host-candidate.json").write_text(
        json.dumps({"start_id": start_id, "hostname": hostname}), encoding="utf-8"
    )


def _text(page, testid):
    return page.inner_text(f"[data-testid='{testid}']")


def test_the_settings_page_shows_the_saved_default_hostname_and_that_it_renames_nothing(
    open_page,
):
    page = _open_settings_page(_enter_identity(open_page()))

    assert (
        "保存的納管預設名稱：amr01" in _text(page, "host-name-saved"),
        "不修改已納管項目的 hostname" in _text(page, "host-name-scope"),
        "開發者角色是自我宣告" in _text(page, "host-name-role-note"),
    ) == (True, True, True)


def test_the_settings_page_offers_this_starts_candidate_without_calling_it_the_live_hostname(
    open_page, runtime
):
    _record_this_starts_candidate(runtime, "amr07")

    page = _open_settings_page(_enter_identity(open_page()))

    text = _text(page, "host-name-candidate")
    assert ("本次啟動取得的候選：amr07" in text, "不保證是即時的主機名稱" in text) == (True, True)


def test_the_settings_page_says_the_hostname_is_not_confirmed_and_why(open_page):
    page = _open_settings_page(_enter_identity(open_page()))

    text = _text(page, "host-name-unconfirmed")
    assert ("目前主機名稱尚未確認" in text, "啟動工具的輸出" in text) == (True, True)


def test_the_settings_page_lists_both_disagreeing_sources_without_prefilling(
    open_page, runtime, listing
):
    listing("a")
    _record_this_starts_candidate(runtime, "amr07")

    page = _open_settings_page(_enter_identity(open_page()))

    assert (
        _text(page, "host-name-source-candidate"),
        _text(page, "host-name-source-entries"),
        page.input_value("[data-testid='host-name-input']"),
    ) == ("本次啟動取得的候選：amr07", "既有條目都使用：amr01", "amr01")


def test_on_the_settings_page_a_user_can_only_view_the_default_hostname(open_page):
    page = _open_settings_page(_enter_identity(open_page()))

    assert (
        page.is_visible("[data-testid='host-name-save']"),
        page.is_disabled("[data-testid='host-name-input']"),
        page.is_visible("[data-testid='host-name-readonly']"),
    ) == (False, True, True)


def test_on_the_settings_page_a_developer_saves_a_default_hostname_that_survives_a_reload(
    open_page, runtime, listing, repo
):
    listing("a")
    _record_this_starts_candidate(runtime, "amr07")
    page = open_page()
    page.click("[data-testid='role-toggle'] button[data-role='developer']")
    _open_settings_page(_enter_identity(page))
    page.fill("[data-testid='host-name-input']", "amr07")
    page.click("[data-testid='host-name-save']")
    page.wait_for_selector("[data-testid='host-name-done']", state="visible")

    page.reload()
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    _open_settings_page(page)

    entry = load_config_list((repo / "config-list.toml").read_text(encoding="utf-8")).files[0]
    assert ("保存的納管預設名稱：amr07" in _text(page, "host-name-saved"), entry.hostname) == (
        True,
        "amr01",
    )


def _without_a_saved_default_hostname(repo):
    text = (repo / "config-list.toml").read_text(encoding="utf-8")
    (repo / "config-list.toml").write_text(
        text.replace('[defaults]\nhostname = "amr01"\n\n', ""), encoding="utf-8"
    )


def _open_confirm_without_default_hostname(page, browse_root, name):
    (browse_root / name).write_text("a: 1\n", encoding="utf-8")
    _open_browser(page)
    page.click(f"[data-testid='browse-root-{browse_root}']")
    page.click(f"[data-testid='browse-entry-{name}']")
    page.get_by_role("button", name="檢視並納管").click()
    page.wait_for_selector("[data-testid='onboard-hostname'][data-missing='true']")
    return page


def test_without_a_saved_default_hostname_the_onboard_confirmation_cannot_be_written(
    open_page, repo, browse_root
):
    _without_a_saved_default_hostname(repo)

    page = _open_confirm_without_default_hostname(open_page(), browse_root, "nohost.yaml")

    assert (
        "新納管預設主機名稱" in _text(page, "onboard-hostname"),
        page.is_visible("[data-testid='onboard-hostname-settings']"),
        page.is_disabled("[data-testid='onboard-submit']"),
    ) == (True, True, True)


def test_without_a_saved_default_hostname_the_settings_entry_opens_the_settings_page(
    open_page, repo, browse_root
):
    _without_a_saved_default_hostname(repo)
    page = _open_confirm_without_default_hostname(open_page(), browse_root, "nohost2.yaml")

    page.click("[data-testid='onboard-hostname-settings']")

    assert page.is_visible("[data-testid='host-name']")


def test_an_onboarded_entry_survives_a_reload(open_page, browse_root):
    # 納管後條目落盤：fresh page 重抓、伺服器每請求重掃 config-list.toml，reload 後仍在。
    # （hostname 本身「重開不因環境改變而變動」的凍結由 T22／test_api 的 API 測試守，不在這裡。）
    (browse_root / "persist.yaml").write_text("a: 1\n", encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, "persist.yaml")
    page.get_by_role("button", name="確認寫入").click()
    page.wait_for_selector(f"text={browse_root.name}-persist")

    page.reload()

    page.wait_for_selector(f"text={browse_root.name}-persist")


def test_raw_format_shows_version_only_not_zero_fields(open_page, browse_root):
    # raw 不解析——確認畫面說「只版控、不解析」，不顯示「0 個欄位」假訊號。
    (browse_root / "blob.raw").write_text("anything\n", encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, "blob.raw")

    assert page.input_value("[data-testid='onboard-format']") == "raw"
    assert "只版控" in page.inner_text("[data-testid='onboard-summary']")


def test_changing_the_format_re_inspects(open_page, browse_root):
    # 契約：格式改則重新偵測（不變式 8：副檔名不是持續權威）。有歧義的 yaml 改成 raw →
    # 歧義清空、摘要變「只版控」。
    (browse_root / "reinspect.yaml").write_text("enabled: no\n", encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, "reinspect.yaml")
    page.wait_for_selector("[data-testid='onboard-ambiguity-1']")  # yaml 先有歧義

    page.select_option("[data-testid='onboard-format']", "raw")

    page.wait_for_selector("text=只版控")  # 重新偵測後 summary 變 raw 說明
    assert page.locator("[data-testid^='onboard-ambiguity-']").count() == 0  # 歧義清空


def test_an_inspect_error_is_shown_in_the_confirm_screen(open_page, browse_root):
    # inspect 的語法錯誤（帶行號）在確認畫面原樣顯示，行號只出現一次（後端訊息已內嵌，#14 審查）。
    (browse_root / "broken.json").write_text("{not: valid\n", encoding="utf-8")
    page = _open_browser(open_page())
    page.click(f"[data-testid='browse-root-{browse_root}']")
    page.wait_for_selector("[data-testid='browse-entry-broken.json']")
    page.click("[data-testid='browse-entry-broken.json']")
    page.get_by_role("button", name="檢視並納管").click()

    page.wait_for_selector("[data-testid='onboard-error']:not([hidden])")
    error_text = page.inner_text("[data-testid='onboard-error']")
    assert error_text.strip()
    assert error_text.count("（第") == 1  # 行號標記只出現一次（後端已內嵌，前端不再補）
    assert page.get_by_role("button", name="確認寫入").is_disabled()  # 出錯時不能寫入


def test_a_failed_inspect_clears_the_previous_files_ambiguities(open_page, browse_root):
    # 偵測失敗不清舊結果 → W8 殘留前一檔的歧義勾選框，勾滿就把「確認寫入」重新解鎖，於是對
    # 偵測失敗的檔案送出納管、還帶著另一檔的歧義確認，繞過 AC4 的確認閘門。清場後不殘留。
    (browse_root / "ambiguous.yaml").write_text("flag: yes\n", encoding="utf-8")
    (browse_root / "broken.json").write_text("{not: valid\n", encoding="utf-8")
    page = _open_browser(open_page())
    page.click(f"[data-testid='browse-root-{browse_root}']")

    # 檔案 A（有歧義）：偵測成功，歧義框出現。
    page.wait_for_selector("[data-testid='browse-entry-ambiguous.yaml']")
    page.click("[data-testid='browse-entry-ambiguous.yaml']")
    page.get_by_role("button", name="檢視並納管").click()
    page.wait_for_selector("[data-testid='onboard-ambiguity-1']")

    # 取消回到檔案瀏覽（回到上次的目錄，#560），用路徑欄到根的目錄，改選檔案 B。
    page.get_by_role("button", name="取消").click()
    _go_to_directory(page, browse_root, "broken.json")
    page.click("[data-testid='browse-entry-broken.json']")
    page.get_by_role("button", name="檢視並納管").click()
    page.wait_for_selector("[data-testid='onboard-error']:not([hidden])")

    # A 的歧義框不再殘留，且「確認寫入」停用（無法對失敗的 B 送出）。
    assert page.query_selector("[data-testid='onboard-ambiguity-1']") is None
    assert page.get_by_role("button", name="確認寫入").is_disabled()


def test_cancelling_returns_to_browse_and_writes_nothing(open_page, browse_root):
    # W8「取消：回到 W7 瀏覽（不寫入）」，且確認 view 要藏起（不殘留兩個 view 疊著，#14 審查）。
    (browse_root / "cancel.yaml").write_text("a: 1\n", encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, "cancel.yaml")

    page.get_by_role("button", name="取消").click()

    page.wait_for_selector("[data-testid='browse']", state="visible")
    assert page.is_hidden("[data-testid='onboard-confirm']")  # 確認 view 藏起，沒疊著
    # 回到清單看：沒有任何新條目被寫入（取消不寫入）。
    page.get_by_role("button", name="返回").click()
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    assert page.locator("[data-testid^='tree-item-']").count() == 0


# ── 小工具 ──────────────────────────────────────────────────────────────────


def _open_browser(page):
    """進入身分（一般使用者足以瀏覽）→ 點「納管」開檔案瀏覽 view。

    以角色＋名稱選按鈕，不用 `text=納管`：空清單提示「還沒有納管任何 config」也含「納管」，
    子字串選取會撞到兩個元素（strict mode）。
    """
    _fill_identity(page)
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.get_by_role("button", name="納管").click()
    page.wait_for_selector("[data-testid='browse']", state="visible")
    return page


def _open_browser_as_developer(page):
    """以開發者身分進入再開瀏覽（拒絕情境要驗開發者的加入白名單入口）。"""
    page.click("[data-testid='role-toggle'] button[data-role='developer']")
    return _open_browser(page)


def _open_confirm(page, browse_root, name):
    """開瀏覽 → 選 browse_root 底下的 name 檔 → 「檢視並納管」→ 到 W8 確認畫面。"""
    _open_browser(page)
    page.click(f"[data-testid='browse-root-{browse_root}']")
    page.wait_for_selector(f"[data-testid='browse-entry-{name}']")
    page.click(f"[data-testid='browse-entry-{name}']")
    page.get_by_role("button", name="檢視並納管").click()
    page.wait_for_selector("[data-testid='onboard-confirm']", state="visible")
    # 等 inspect 非同步回來、確認畫面填好——hostname 一定會被填（成功時），是「偵測完成」的訊號；
    # 不等的話讀 hostname／summary 會讀到還沒填的空字串。
    page.wait_for_selector("text=將以 hostname")
    return page


def _browse_entries(page) -> list:
    """目前目錄清單的 [[名字, 種類], …]，**依 DOM 順序**——後端依名字排序，回 list（不是
    dict）才驗得到排序這條契約（dict 比對忽略順序）。"""
    return page.eval_on_selector_all(
        "[data-testid='browse-list'] [data-testid^='browse-entry-']",
        "ns => ns.map(n => [n.dataset.name, n.dataset.kind])",
    )


def _fill_identity(page, name: str = _NAME) -> None:
    page.fill("[data-testid='identity-name']", name)
    page.fill("[data-testid='identity-email']", _EMAIL)
    page.click("#identity button[type='submit']")


def _enter_identity(page):
    _fill_identity(page)
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    return page


def _identity_error(page) -> str:
    page.wait_for_selector("[data-testid='identity-error']:not([hidden])")
    return page.inner_text("[data-testid='identity-error']")


# 「已經輸入過身分」的瀏覽器：交給 `open_page(identity=…)`，以該瀏覽器自己的 cookie 罐走端點記下。
_REMEMBERED = {"name": _NAME, "email": _EMAIL}


def _html_line_offset(script_source: str) -> int:
    """行內 script 的第 1 行在 index.html 裡是第幾行，減一。

    以 script 的內容在檔案裡定位，不以 `<script>` 的行號——後者要再假設「內容從
    標籤的下一行開始」，而那個假設在 script 標籤與內容同一行時就錯了。
    """
    html = (_WEB_DIR / "index.html").read_text(encoding="utf-8")
    start = html.index(script_source)
    return html.count("\n", 0, start)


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
            return
        except OSError:
            time.sleep(_POLL_INTERVAL)
        else:
            return
    raise RuntimeError(
        f"服務在 {_STARTUP_TIMEOUT} 秒內沒有回應：{base}。"
        f"下一步：看 uvicorn 的輸出，確認 create_app 起得來"
    )


# ── W9 白名單維護（#15）──────────────────────────────────────────────────────


def _open_whitelist_as_developer(page):
    """以開發者身分進入 → 點「白名單」開維護面板（面板開發者專屬）。"""
    page.click("[data-testid='role-toggle'] button[data-role='developer']")
    _fill_identity(page)
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.get_by_role("button", name="白名單").click()
    page.wait_for_selector("[data-testid='whitelist']", state="visible")
    return page


def test_the_whitelist_button_is_absent_for_a_normal_user(open_page):
    # 白名單維護開發者專屬：一般使用者連按鈕都不存在於 DOM（角色表、ADR-00000020），非停用。
    page = _enter_identity(open_page())  # 預設一般使用者

    assert page.get_by_role("button", name="白名單").count() == 0


def test_a_developer_can_open_the_whitelist_panel(open_page):
    page = _open_whitelist_as_developer(open_page())

    assert page.is_visible("[data-testid='whitelist']")


def test_the_whitelist_lists_each_root_with_who_and_when(open_page, browse_root):
    # AC2：檢視時列出目前允許的根，以及各是誰、何時加入的（種子根 added_by=seed）。
    page = _open_whitelist_as_developer(open_page())

    page.wait_for_selector(f"[data-testid='whitelist-root-{browse_root}']")
    row = page.text_content(f"[data-testid='whitelist-root-{browse_root}']")
    assert "seed" in row and "2026-01-01" in row


def test_previewing_a_prefix_shows_its_candidate_file_count(open_page, tmp_path):
    # §7.9：加根前顯示「此路徑下有 N 個可納管檔」（GET /api/candidate-count，#206）。
    prefix = tmp_path / "preview_me"
    prefix.mkdir()
    (prefix / "a.yaml").write_text("x", encoding="utf-8")
    (prefix / "b.conf").write_text("y", encoding="utf-8")
    page = _open_whitelist_as_developer(open_page())

    page.fill("[data-testid='whitelist-add-input']", str(prefix))
    page.get_by_role("button", name="預覽").click()
    page.wait_for_selector("[data-testid='whitelist-preview']", state="visible")

    assert "2" in page.text_content("[data-testid='whitelist-preview']")


def test_previewing_an_invalid_prefix_shows_the_reason_not_a_count(open_page, tmp_path):
    # 前綴含 .. → 後端 422，預覽處顯示原樣錯誤、不顯示假的數字。
    page = _open_whitelist_as_developer(open_page())

    page.fill("[data-testid='whitelist-add-input']", str(tmp_path / "sub" / ".." / "x"))
    page.get_by_role("button", name="預覽").click()

    page.wait_for_selector("[data-testid='whitelist-error']", state="visible")


def test_adding_a_prefix_appends_it_to_the_whitelist(open_page, tmp_path):
    # AC1：可從介面新增路徑前綴。
    prefix = tmp_path / "to_add"
    prefix.mkdir()
    page = _open_whitelist_as_developer(open_page())

    (prefix / "a.yaml").write_text("x", encoding="utf-8")
    page.fill("[data-testid='whitelist-add-input']", str(prefix))
    page.get_by_role("button", name="加入白名單").click()
    # 加入前先確認：寫明即將開放的路徑與底下有幾個可納管檔（§7.9）。
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    said = page.inner_text("[data-testid='confirm-body']")
    assert str(prefix) in said and "1 個可納管檔" in said
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector(f"[data-testid='whitelist-root-{prefix}']")


def test_adding_a_root_that_is_already_whitelisted_is_refused_before_the_confirmation(
    open_page, browse_root
):
    # 複驗回饋：已存在的路徑原本先跳確認框、按確認才被告知已存在。顯示確認框前先比對目前的
    # 白名單，直接說已存在、沒有加入；後端送出時的重複檢查仍保留。
    page = _open_whitelist_as_developer(open_page())
    page.wait_for_selector(f"[data-testid='whitelist-root-{browse_root}']")

    page.fill("[data-testid='whitelist-add-input']", str(browse_root))
    page.get_by_role("button", name="加入白名單").click()

    page.wait_for_selector("[data-testid='whitelist-error']", state="visible")
    assert "已經在白名單" in page.inner_text("[data-testid='whitelist-error']")
    assert page.query_selector("[data-testid='confirm-dialog'][open]") is None
    assert page.locator("[data-testid^='whitelist-root-']").count() == 1


def test_cancelling_the_add_confirmation_leaves_the_whitelist_unchanged(open_page, tmp_path):
    prefix = tmp_path / "not_added"
    prefix.mkdir()
    page = _open_whitelist_as_developer(open_page())

    page.fill("[data-testid='whitelist-add-input']", str(prefix))
    page.get_by_role("button", name="加入白名單").click()
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-cancel']")

    assert page.query_selector(f"[data-testid='whitelist-root-{prefix}']") is None
    assert page.input_value("[data-testid='whitelist-add-input']") == str(prefix)  # 輸入還在


def test_a_stale_preview_is_cleared_when_the_path_changes(open_page, tmp_path):
    # 人工驗證 U13：預覽某個路徑後把輸入改成別的，舊的「N 個可納管檔」還留著，會被誤認為是
    # 目前路徑的結果。路徑一改就清掉；按加入被拒時也不留著。
    prefix = tmp_path / "preview_then_change"
    prefix.mkdir()
    (prefix / "a.yaml").write_text("x", encoding="utf-8")
    page = _open_whitelist_as_developer(open_page())
    page.fill("[data-testid='whitelist-add-input']", str(prefix))
    page.get_by_role("button", name="預覽").click()
    page.wait_for_selector("[data-testid='whitelist-preview']", state="visible")

    page.fill("[data-testid='whitelist-add-input']", "relative/path")
    assert page.is_hidden("[data-testid='whitelist-preview']")

    page.get_by_role("button", name="加入白名單").click()
    page.wait_for_selector("[data-testid='whitelist-error']", state="visible")
    assert page.is_hidden("[data-testid='whitelist-preview']")


def test_adding_a_prefix_with_dotdot_is_rejected_with_the_reason_shown(open_page, tmp_path):
    # AC5：以 ../ 嘗試逃逸被攔截（後端 422），前端原樣呈現，不靜默加入。
    page = _open_whitelist_as_developer(open_page())

    page.fill("[data-testid='whitelist-add-input']", str(tmp_path / "sub" / ".." / "escape"))
    page.get_by_role("button", name="加入白名單").click()

    page.wait_for_selector("[data-testid='whitelist-error']", state="visible")


def test_a_prefix_with_dotdot_is_not_added_to_the_whitelist(open_page, tmp_path):
    # v0.2.0 檢查點 4 的加入白名單前綴那一半（#353）：上一則只等錯誤出現；TEST-PLAN 那一列另要求
    # 「不靜默加入」——寫的那串與正規化之後的那串，清單裡都沒有。兩個目錄都先建好：被拒的原因只能
    # 是 `..`，不會是「目錄不存在」（突變檢查抓到的：沒建目錄時，拿掉 `..` 的檢查這一則照樣綠）。
    (tmp_path / "sub").mkdir()
    (tmp_path / "escape").mkdir()
    page = _open_whitelist_as_developer(open_page())
    typed = str(tmp_path / "sub" / ".." / "escape")

    page.fill("[data-testid='whitelist-add-input']", typed)
    page.get_by_role("button", name="加入白名單").click()
    page.wait_for_selector("[data-testid='whitelist-error']", state="visible")

    reason = page.inner_text("[data-testid='whitelist-error']")
    listed = [
        page.query_selector(f"[data-testid='whitelist-root-{prefix}']")
        for prefix in (typed, str(tmp_path / "escape"))
    ]
    assert (".." in reason, listed) == (True, [None, None])


def test_removing_a_root_asks_for_confirmation_then_removes(open_page, browse_root):
    # AC3：移除前先要求確認（不靜默移除），確認後才真移除。
    page = _open_whitelist_as_developer(open_page())
    page.wait_for_selector(f"[data-testid='whitelist-root-{browse_root}']")

    page.locator(
        f"[data-testid='whitelist-root-{browse_root}'] [data-testid='whitelist-remove']"
    ).click()
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    # 人工驗證 U15：確認區是寫給按按鈕的人看的——說要移除哪一個、會怎樣，不出現 API 的參數名。
    said = page.inner_text("[data-testid='confirm-dialog']")
    assert str(browse_root) in said and "不能再瀏覽或納管" in said and "confirmed" not in said
    assert page.inner_text("[data-testid='confirm-ok']") == "從白名單移除"
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector(f"[data-testid='whitelist-root-{browse_root}']", state="detached")


def test_cancelling_a_removal_keeps_the_root(open_page, browse_root):
    # 取消確認 → 不移除，根還在。
    page = _open_whitelist_as_developer(open_page())
    page.wait_for_selector(f"[data-testid='whitelist-root-{browse_root}']")

    page.locator(
        f"[data-testid='whitelist-root-{browse_root}'] [data-testid='whitelist-remove']"
    ).click()
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-cancel']")

    page.wait_for_selector("[data-testid='confirm-dialog']:not([open])", state="attached")
    assert page.is_visible(f"[data-testid='whitelist-root-{browse_root}']")


def test_returning_from_the_whitelist_panel_hides_it_rather_than_stacking_on_the_list(open_page):
    # #252 發現1：離開白名單面板的唯一出口是 showList，而它從不隱藏 whitelistView——返回後
    # 白名單面板與 config 清單會同時堆疊顯示。這裡驗「返回」後白名單面板確實收起、只剩清單。
    page = _open_whitelist_as_developer(open_page())

    page.click("[data-testid='whitelist-back']")
    page.wait_for_selector("[data-testid='config-tree']", state="visible")

    assert page.is_hidden("[data-testid='whitelist']")


def test_the_removal_confirmation_blocks_everything_else_until_answered(open_page, browse_root):
    # #252 發現1 的那個洞：舊的確認區是頁面裡的一塊，開著它按「返回」，那顆「確認移除」會跟著殘留
    # 在看似清單的畫面上。現在確認走共用的對話框（#50），是 modal——沒回答之前按不到後面的東西。
    page = _open_whitelist_as_developer(open_page())
    page.wait_for_selector(f"[data-testid='whitelist-root-{browse_root}']")
    page.locator(
        f"[data-testid='whitelist-root-{browse_root}'] [data-testid='whitelist-remove']"
    ).click()
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    covered = page.evaluate(
        """() => {
          const back = document.querySelector("[data-testid='whitelist-back']");
          const box = back.getBoundingClientRect();
          const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
          return hit !== back && !back.contains(hit);
        }"""
    )

    assert covered  # 「返回」被對話框擋著，點不到
    page.keyboard.press("Escape")
    page.wait_for_selector("[data-testid='confirm-dialog']:not([open])", state="attached")
    assert page.is_visible(f"[data-testid='whitelist-root-{browse_root}']")  # Esc＝取消，根還在


def test_a_structured_load_error_shows_the_backend_message_not_a_bare_status(open_page):
    # #252 發現3：後端把清單檔執行期讀不了包成 {detail:{message,file}}，指名壞掉的檔與下一步
    # （不變式 2）。前端要原樣呈現該訊息，不能丟掉只顯示籠統的「500」。
    page = open_page()
    page.route(
        "**/api/configs",
        lambda route: route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps(
                {
                    "detail": {
                        "message": "清單檔解析失敗。下一步：修正該檔",
                        "file": "/repo/config-list.toml",
                    }
                }
            ),
        ),
    )
    _fill_identity(page)
    page.wait_for_selector("[data-testid='load-error']:not([hidden])")

    assert "下一步" in page.inner_text("[data-testid='load-error']")


# ── W3 參數欄位表（#20）──────────────────────────────────────────────────────
# 不是線上 YAML 編輯器（ADR-00000013）：一列一個參數，依型別給控制項。單擊左側樹節點開啟
# （#20 的 D1；雙擊與多開是 #35／#36）。型別與值來自 GET /api/configs/{uid}，前端不猜。

_PARAM_UID = "mfz3k9q1"


def _listing_with(repo, content: str, fmt: str = "yaml") -> None:
    """一筆條目、內容由規格自己給（`listing` 夾具的內容太簡單，驗不到型別）。目標＝來源→一致。"""
    suffix = "conf" if fmt == "raw" else fmt
    (repo / "files" / f"p.{suffix}").write_text(content, encoding="utf-8")
    target = repo / "deployed" / f"p.{suffix}"
    target.write_text(content, encoding="utf-8")
    entry = (
        f'\n[[files]]\nuid = "{_PARAM_UID}"\nname = "p"\nhostname = "amr01"\n'
        f'source = "files/p.{suffix}"\ntarget = "{target}"\nformat = "{fmt}"\ngroups = []\n'
    )
    (repo / "config-list.toml").write_text(_LIST_HEADER + entry, encoding="utf-8")


def _open_panel(page, developer: bool = False):
    """輸入身分 → 雙擊樹上那筆 → 等右側欄位表出現（單擊只是選取，#35）。"""
    if developer:
        page.click("[data-testid='role-toggle'] button[data-role='developer']")
    _enter_identity(page)
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    return page


def _param_value(path: str) -> str:
    return f"[data-testid='param-{path}'] [data-testid='param-value']"


def test_clicking_a_config_opens_a_table_with_one_row_per_parameter(open_page, repo):
    # AC1：一列一個參數——參數名、型別標示、輸入控制項、來源值、驗證狀態都在同一列。
    _listing_with(repo, "max_vel: 0.8\nenabled: true\nname: amr\ncount: 3\n")
    page = _open_panel(open_page())

    labels = page.eval_on_selector_all(
        "[data-testid='param-table'] li[data-name]",
        "els => Object.fromEntries(els.map(e => [e.dataset.name,"
        " e.querySelector('[data-testid=\"param-type\"]').textContent]))",
    )
    assert labels == {"max_vel": "double", "enabled": "bool", "name": "string", "count": "int"}
    assert page.inner_text("[data-testid='param-count'] [data-testid='param-source-value']") == "3"
    # 驗證狀態欄一開始就在（空的，因為值合法），該列標為合法。
    assert page.inner_text("[data-testid='param-count'] [data-testid='param-validation']") == ""
    assert page.get_attribute("[data-testid='param-count']", "data-valid") == "true"


def test_nested_parameters_render_as_a_collapsible_block_not_a_dotted_name(open_page, repo):
    # AC1：巢狀以可折疊區塊表示——子列以縮排呈現、顯示名是 inner 不是 outer.inner；點區塊折疊。
    _listing_with(repo, "outer:\n  inner: 1\n")
    page = _open_panel(open_page())

    assert page.get_attribute("[data-testid='param-outer']", "data-container") == "true"
    assert page.get_attribute("[data-testid='param-outer.inner']", "data-type") == "int"
    leaf = page.inner_text("[data-testid='param-outer.inner'] .param-name").strip()
    assert leaf == "inner"
    page.click("[data-testid='param-outer']")
    page.wait_for_selector("[data-testid='param-outer.inner']", state="hidden")


def test_a_nested_parameter_is_drawn_indented_under_its_parent(open_page, repo):
    # v0.8.0 檢查點 2「縮排由系統產生」的畫面那一半（#353）：TEST-PLAN 那一列寫「子列縮排」。
    # 量的是畫出來的位置——子列名稱第一個看得到的字，畫在父列名稱第一個字的右邊；`data-depth`
    # 只說深度的資料對，不證明畫面真的有縮排。名稱欄本身的外框不會動（縮排在欄內），所以量字、
    # 不量欄。寫出檔的縮排由下一則驗。
    _listing_with(repo, "outer:\n  inner: 1\n")
    page = _open_panel(open_page())

    parent, child = (
        page.locator(f"{_row(path)} .param-name").first.evaluate(_FIRST_VISIBLE_GLYPH_LEFT)
        for path in ("outer", "outer.inner")
    )

    assert child > parent


def test_editing_a_nested_parameter_writes_the_file_with_the_systems_indentation(open_page, repo):
    # v0.8.0 檢查點 2「縮排由系統產生」的寫出檔那一半（#353）：使用者只改值、不碰縮排，寫出的
    # 巢狀物件照原本的兩格縮排，沒改的兄弟欄位逐位元組不變。清單的寫出由清單那幾則驗。
    targets = _listing_many(repo, {"p": "outer:\n  inner: 1\n  keep: 2\n"})
    page = _open_panel(open_page())

    page.fill(_param_value("outer.inner"), "5")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    assert targets["p"].read_text(encoding="utf-8") == "outer:\n  inner: 5\n  keep: 2\n"


def test_a_bool_parameter_is_a_checkbox_reflecting_its_value(open_page, repo):
    # AC2：核取方塊——結構上輸入不了非布林值。
    _listing_with(repo, "enabled: true\nverbose: false\n")
    page = _open_panel(open_page())

    assert page.get_attribute(_param_value("enabled"), "type") == "checkbox"
    assert page.is_checked(_param_value("enabled"))
    assert not page.is_checked(_param_value("verbose"))


def test_toggling_a_bool_checkbox_writes_a_boolean(open_page, repo):
    # v0.3.0 檢查點 3「bool 欄位是核取方塊，結構上無法輸入非布林值」（#353）：上一則只看控制項是
    # 核取方塊；這裡真的切換它、存草稿、進版，寫出去的是布林值 false，不是字串或別的寫法。
    targets = _listing_many(repo, {"p": "enabled: true\ncount: 1\n"})
    page = _open_panel(open_page())

    page.uncheck(_param_value("enabled"))
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    assert targets["p"].read_text(encoding="utf-8") == "enabled: false\ncount: 1\n"


def test_an_int_parameter_rejects_a_decimal_and_says_why(open_page, repo):
    # AC3：整數步進的數字框；打小數→該列標錯並說原因，打整數→恢復。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())

    assert page.get_attribute(_param_value("count"), "step") == "1"
    page.fill(_param_value("count"), "1.5")
    assert page.get_attribute("[data-testid='param-count']", "data-valid") == "false"
    assert "整數" in page.inner_text("[data-testid='param-count'] [data-testid='param-validation']")
    page.fill(_param_value("count"), "4")
    assert page.get_attribute("[data-testid='param-count']", "data-valid") == "true"


def test_a_double_parameter_always_shows_a_decimal_point(open_page, repo):
    # AC4：允許小數的數字框；來源 `1.0` 顯示 1.0（不是 1），打 `5` 離開欄位後顯示 5.0。
    _listing_with(repo, "ratio: 1.0\nmax_vel: 0.8\n")
    page = _open_panel(open_page())

    assert page.get_attribute(_param_value("max_vel"), "step") == "any"
    assert page.input_value(_param_value("ratio")) == "1.0"
    page.fill(_param_value("max_vel"), "5")
    page.dispatch_event(_param_value("max_vel"), "change")
    assert page.input_value(_param_value("max_vel")) == "5.0"


def test_a_string_parameter_is_a_text_input_and_quotes_are_the_systems_business(open_page, repo):
    # AC6：文字框顯示的是值本身，來源檔的引號不出現在框裡。
    _listing_with(repo, 'name: "amr01"\n')
    page = _open_panel(open_page())

    assert page.get_attribute(_param_value("name"), "type") == "text"
    assert page.input_value(_param_value("name")) == "amr01"


def test_the_type_column_is_plain_text_for_a_normal_user(open_page, repo):
    # AC7（#20）＋#285：一般使用者看得到型別、改不了——欄位是純文字，選單根本不在 DOM 裡。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())

    tag = page.eval_on_selector(
        "[data-testid='param-count'] [data-testid='param-type']", "e => e.tagName"
    )
    assert tag == "SPAN"
    assert page.query_selector("[data-testid='param-count'] select") is None


def test_editing_a_value_keeps_the_source_value_beside_it_and_marks_the_change(open_page, repo):
    # §7.5.1：已修改未儲存時目前值與來源值並列，改動一眼可見。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())

    page.fill(_param_value("count"), "4")

    assert page.inner_text("[data-testid='param-count'] [data-testid='param-source-value']") == "3"
    assert page.get_attribute("[data-testid='param-count']", "data-changed") == "true"


def test_list_elements_are_editable_rows(open_page, repo):
    # #46：清單的元素是可編輯的列（先前唯讀，D3）；順序本身就是資料，所以每列有 ↑↓ 與移除。
    _listing_with(repo, "items:\n  - spin\n  - backup\n")
    page = _open_panel(open_page())

    assert page.get_attribute("[data-testid='param-items']", "data-type") == "list"
    assert page.input_value(_param_value("items[1]")) == "backup"
    assert page.get_attribute(_param_value("items[1]"), "readonly") is None
    assert page.is_visible("[data-testid='param-items[1]'] [data-testid='list-up']")


def test_a_raw_config_shows_an_unstructured_notice_not_an_empty_table(open_page, repo):
    # §7.5.4：沒有結構就明說「未結構化」，不假裝有 0 個欄位。
    _listing_with(repo, "whatever: [not parsed\n", fmt="raw")
    page = _open_panel(open_page())

    assert page.is_visible("[data-testid='panel-unstructured']")
    assert page.query_selector("[data-testid='param-table']") is None


# ── W3 陣列與巢狀編輯（#46，§7.5.2）────────────────────────────────────────
# 順序本身就是資料：只給新增／移除的話，要把第三項移到第一位得刪掉重打，重打會遺失原值。

_LIST_YAML = "recovery:\n  - spin\n  - backup\n  - wait\nspeed: 0.5\n"


def _list_values(page, path: str, count: int) -> list:
    return [page.input_value(_param_value(f"{path}[{index}]")) for index in range(count)]


def test_list_elements_can_be_reordered_edited_added_and_removed_then_saved(open_page, repo):
    targets = _listing_many(repo, {"p": _LIST_YAML})
    page = _open_panel(open_page())

    page.click(f"{_row('recovery[2]')} [data-testid='list-up']")  # wait 往上
    page.click(f"{_row('recovery[1]')} [data-testid='list-up']")  # 再往上到第一位
    assert _list_values(page, "recovery", 3) == ["wait", "spin", "backup"]
    page.fill(_param_value("recovery[2]"), "retreat")
    page.click(f"{_row('recovery')} [data-testid='list-add']")
    page.fill(_param_value("recovery[3]"), "pause")
    page.click(f"{_row('recovery[1]')} [data-testid='list-remove']")  # 移除 spin
    assert _list_values(page, "recovery", 3) == ["wait", "retreat", "pause"]
    assert page.get_attribute(_row("recovery"), "data-dirty") == "true"

    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    assert targets["p"].read_text(encoding="utf-8") == (
        "recovery:\n  - wait\n  - retreat\n  - pause\nspeed: 0.5\n"
    )


# ── 「來源值」跟著元素走（人工驗證 U36 的回歸）─────────────────────────────────
# 來源值欄說的是「這個元素在設定庫裡原本的值」。調序、移除、新增之後整段重畫，重畫不能把還沒
# 儲存的編輯值、也不能把別的元素的值，當成它的來源值。

# 人工驗證用的那份：beta 在前、alpha 在後，各有一個內層的 ports 清單。
_NESTED_LISTS = (
    "services:\n"
    "  - name: beta\n"
    "    ports:\n"
    "      - 9001\n"
    "  - name: alpha\n"
    "    ports:\n"
    "      - 8101\n"
    "      - 8002\n"
)


def _source_of(page, path: str) -> str:
    return page.inner_text(f"{_row(path)} [data-testid='param-source-value']")


def _value_of(page, path: str) -> str:
    return page.input_value(_param_value(path))


def test_moving_an_edited_object_keeps_its_inner_source_values(open_page, repo):
    # U36 回報的步驟：alpha 第一個 port 8101→8201（不儲存），把 alpha 上移。內層的來源值原本變成
    # 8201——重畫時把工作副本（含編輯值）當成了來源。
    _listing_many(repo, {"p": _NESTED_LISTS})
    page = _open_panel(open_page())
    page.fill(_param_value("services[1].ports[0]"), "8201")
    assert _source_of(page, "services[1].ports[0]") == "8101"

    page.click(f"{_row('services[1]')} [data-testid='list-up']")

    assert _value_of(page, "services[0].ports[0]") == "8201"
    assert _source_of(page, "services[0].ports[0]") == "8101"  # 不是 8201（編輯值）
    assert _source_of(page, "services[0].ports[1]") == "8002"
    assert _source_of(page, "services[0].name") == "alpha"
    assert _source_of(page, "services[1].ports[0]") == "9001"  # beta 的來源值跟著 beta 到第二位
    assert _source_of(page, "services[1].name") == "beta"


def test_moving_an_edited_element_keeps_its_own_source_value(open_page, repo):
    _listing_many(repo, {"p": _LIST_YAML})
    page = _open_panel(open_page())
    page.fill(_param_value("recovery[1]"), "retreat")  # backup → retreat

    page.click(f"{_row('recovery[1]')} [data-testid='list-up']")

    moved = (_value_of(page, "recovery[0]"), _source_of(page, "recovery[0]"))
    assert moved == ("retreat", "backup")
    assert (_value_of(page, "recovery[1]"), _source_of(page, "recovery[1]")) == ("spin", "spin")
    # 改過的那一項仍標著已改動、沒改的不標——不因換了位置而顛倒。
    assert page.get_attribute(_row("recovery[0]"), "data-changed") == "true"
    assert page.get_attribute(_row("recovery[1]"), "data-changed") == "false"


def test_removing_an_element_does_not_shift_the_others_source_values(open_page, repo):
    _listing_many(repo, {"p": _LIST_YAML})
    page = _open_panel(open_page())

    page.click(f"{_row('recovery[0]')} [data-testid='list-remove']")  # 移除 spin

    assert _list_values(page, "recovery", 2) == ["backup", "wait"]
    assert [_source_of(page, f"recovery[{index}]") for index in range(2)] == ["backup", "wait"]
    assert page.get_attribute(_row("recovery[0]"), "data-changed") == "false"


def test_a_new_element_has_no_source_value_even_after_moving(open_page, repo):
    _listing_many(repo, {"p": _LIST_YAML})
    page = _open_panel(open_page())
    page.click(f"{_row('recovery')} [data-testid='list-add']")
    page.fill(_param_value("recovery[3]"), "pause")

    page.click(f"{_row('recovery[3]')} [data-testid='list-up']")

    assert (_value_of(page, "recovery[2]"), _source_of(page, "recovery[2]")) == ("pause", "—")
    assert (_value_of(page, "recovery[3]"), _source_of(page, "recovery[3]")) == ("wait", "wait")


def test_reordering_never_changes_what_the_source_column_says_overall(open_page, repo):
    # 不管怎麼調序，來源值欄列出的仍是設定庫裡的那幾個值（只是跟著元素換位置）——沒有任何
    # 編輯值混進去。
    _listing_many(repo, {"p": _LIST_YAML})
    page = _open_panel(open_page())
    for index, text in enumerate(("x", "y", "z")):
        page.fill(_param_value(f"recovery[{index}]"), text)

    page.click(f"{_row('recovery[2]')} [data-testid='list-up']")
    page.click(f"{_row('recovery[1]')} [data-testid='list-up']")
    page.click(f"{_row('recovery[0]')} [data-testid='list-down']")

    sources = sorted(_source_of(page, f"recovery[{index}]") for index in range(3))
    assert sources == ["backup", "spin", "wait"]


# ── 清單裡的清單也能增刪調序（U36 的核對：#46 的「list → 可增刪的列＋↑↓」沒有排除內層）──────


def test_a_list_inside_a_list_element_can_be_reordered_added_to_and_removed_from(open_page, repo):
    targets = _listing_many(repo, {"p": _NESTED_LISTS})
    page = _open_panel(open_page())
    ports = "services[1].ports"  # alpha 的：8101、8002

    page.click(f"{_row(f'{ports}[1]')} [data-testid='list-up']")  # → 8002、8101
    page.click(f"{_row(ports)} [data-testid='list-add']")  # → 8002、8101、（新的）
    page.fill(_param_value(f"{ports}[2]"), "8300")
    page.click(f"{_row(f'{ports}[1]')} [data-testid='list-remove']")  # 移除 8101 → 8002、8300

    assert [_value_of(page, f"{ports}[{index}]") for index in range(2)] == ["8002", "8300"]
    assert [_source_of(page, f"{ports}[{index}]") for index in range(2)] == ["8002", "—"]
    assert _value_of(page, "services[0].ports[0]") == "9001"  # beta 的那一份沒被碰到
    assert page.query_selector(_row(f"{ports}[2]")) is None

    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    assert targets["p"].read_text(encoding="utf-8") == _NESTED_LISTS.replace(
        "      - 8101\n      - 8002\n", "      - 8002\n      - 8300\n"
    )


def test_inner_list_controls_respect_the_ends_of_their_own_list(open_page, repo):
    _listing_many(repo, {"p": _NESTED_LISTS})
    page = _open_panel(open_page())

    alpha = "services[1].ports"
    assert page.is_disabled(f"{_row(f'{alpha}[0]')} [data-testid='list-up']")
    assert page.is_enabled(f"{_row(f'{alpha}[0]')} [data-testid='list-down']")
    assert page.is_disabled(f"{_row(f'{alpha}[1]')} [data-testid='list-down']")
    # beta 只有一個 port：上下都不能動（邊界看的是自己那一層，不是外層有幾個物件）。
    only = _row("services[0].ports[0]")
    assert page.is_disabled(f"{only} [data-testid='list-up']")
    assert page.is_disabled(f"{only} [data-testid='list-down']")


def test_moving_the_outer_object_carries_its_reordered_inner_list(open_page, repo):
    _listing_many(repo, {"p": _NESTED_LISTS})
    page = _open_panel(open_page())
    page.click(f"{_row('services[1].ports[1]')} [data-testid='list-up']")  # alpha：8002、8101

    page.click(f"{_row('services[1]')} [data-testid='list-up']")  # alpha 整個上移

    assert [_value_of(page, f"services[0].ports[{i}]") for i in range(2)] == ["8002", "8101"]
    assert [_source_of(page, f"services[0].ports[{i}]") for i in range(2)] == ["8002", "8101"]
    assert _value_of(page, "services[1].ports[0]") == "9001"


def test_an_inner_list_emptied_can_be_filled_again(open_page, repo):
    _listing_many(repo, {"p": _NESTED_LISTS})
    page = _open_panel(open_page())
    beta = "services[0].ports"

    page.click(f"{_row(f'{beta}[0]')} [data-testid='list-remove']")
    assert page.query_selector(_row(f"{beta}[0]")) is None
    page.click(f"{_row(beta)} [data-testid='list-add']")

    assert _value_of(page, f"{beta}[0]") == "0"  # 元素型別是整數：給 0，不是空字串
    assert _source_of(page, f"{beta}[0]") == "—"


def test_the_first_element_cannot_move_up_and_the_last_cannot_move_down(open_page, repo):
    _listing_many(repo, {"p": _LIST_YAML})
    page = _open_panel(open_page())

    assert page.is_disabled(f"{_row('recovery[0]')} [data-testid='list-up']")
    assert page.is_disabled(f"{_row('recovery[2]')} [data-testid='list-down']")
    assert page.is_enabled(f"{_row('recovery[1]')} [data-testid='list-up']")


def test_moving_back_to_the_original_order_is_not_a_change(open_page, repo):
    _listing_many(repo, {"p": _LIST_YAML})
    page = _open_panel(open_page())

    page.click(f"{_row('recovery[0]')} [data-testid='list-down']")
    assert page.get_attribute(_row("recovery"), "data-dirty") == "true"
    page.click(f"{_row('recovery[1]')} [data-testid='list-up']")

    assert page.get_attribute(_row("recovery"), "data-dirty") == "false"
    assert page.is_disabled(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save']")


def test_a_list_of_objects_can_be_reordered_and_its_fields_edited(open_page, repo):
    # 元素是物件的清單：整塊一起搬（物件的欄位在它底下、可折疊），搬完欄位照樣可以改。
    targets = _listing_many(
        repo, {"p": "servers:\n  - host: a\n    port: 80\n  - host: b\n    port: 81\n"}
    )
    page = _open_panel(open_page())

    page.click(f"{_row('servers[1]')} [data-testid='list-up']")
    assert page.input_value(_param_value("servers[0].host")) == "b"
    page.fill(_param_value("servers[0].port"), "8080")
    page.click(f"{_row('servers')} [data-testid='list-add']")  # 以最後一項為樣板
    assert page.input_value(_param_value("servers[2].host")) == "a"
    page.fill(_param_value("servers[2].host"), "c")

    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    assert targets["p"].read_text(encoding="utf-8") == (
        "servers:\n  - host: b\n    port: 8080\n  - host: a\n    port: 80\n"
        "  - host: c\n    port: 80\n"
    )


def test_a_typed_list_keeps_its_element_type_when_edited(open_page, repo):
    # 元素型別一致：整數清單新增的是整數欄、double 清單寫出帶小數點。
    targets = _listing_many(repo, {"p": "ids:\n  - 1\n  - 2\ngains:\n  - 0.5\n"})
    page = _open_panel(open_page())

    page.click(f"{_row('ids')} [data-testid='list-add']")
    assert page.get_attribute(_param_value("ids[2]"), "type") == "number"
    page.fill(_param_value("ids[2]"), "3")
    page.click(f"{_row('gains')} [data-testid='list-add']")
    page.fill(_param_value("gains[1]"), "1")
    page.dispatch_event(_param_value("gains[1]"), "change")

    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    assert targets["p"].read_text(encoding="utf-8") == (
        "ids:\n  - 1\n  - 2\n  - 3\ngains:\n  - 0.5\n  - 1.0\n"
    )


def test_a_value_without_a_type_is_editable_as_text_and_marked_unstructured(open_page, repo):
    # 型別未知（null、空清單的元素）退回文字編輯，並明確標示未結構化、建議補 schema（§7.5.4）。
    targets = _listing_many(repo, {"p": "note: null\ncount: 3\n"})
    page = _open_panel(open_page())

    badge = f"{_row('note')} [data-testid='param-unstructured']"
    assert "未結構化" in page.inner_text(badge) and "schema" in page.get_attribute(badge, "title")
    assert page.query_selector(f"{_row('count')} [data-testid='param-unstructured']") is None
    page.fill(_param_value("note"), "filled in by hand")

    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    assert targets["p"].read_text(encoding="utf-8") == "note: filled in by hand\ncount: 3\n"


# 型別未知的值含換行（#383）：`notes` 的元素型別不一致，`notes[1]` 是型別未知、內容兩行。
_UNKNOWN_MULTILINE = "notes:\n  - 1\n  - |\n    line one\n    line two\ncount: 3\n"


def test_a_multiline_value_without_a_type_opens_with_its_line_breaks(open_page, repo):
    # #383：打開就是兩行，而且仍標「未結構化編輯」。單行輸入框保不住換行（F15 在字串上修過）。
    _listing_many(repo, {"p": _UNKNOWN_MULTILINE})
    page = _open_panel(open_page())

    badge = f"{_row('notes[1]')} [data-testid='param-unstructured']"
    shown = (page.input_value(_param_value("notes[1]")), "未結構化" in page.inner_text(badge))
    assert shown == ("line one\nline two\n", True)


def test_saving_another_field_leaves_a_multiline_value_without_a_type_as_it_was(open_page, repo):
    # #383：沒碰這個值、只改 count 儲存並進版——寫出檔裡它所在的行逐位元組不變。
    targets = _listing_many(repo, {"p": _UNKNOWN_MULTILINE})
    page = _open_panel(open_page())

    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    expected = _UNKNOWN_MULTILINE.replace("count: 3", "count: 4")
    assert targets["p"].read_text(encoding="utf-8") == expected


def test_saving_another_field_leaves_a_mixed_list_without_line_breaks_as_it_was(open_page, repo):
    # #383：與換行無關的同一個問題——混型清單 `[1, two]` 的元素是型別未知，控制項裡只有文字；
    # 沒動過的值要送回原本的值，數字 1 不能因為存了別的欄位就變成字串。
    original = "mixed:\n  - 1\n  - two\ncount: 3\n"
    targets = _listing_many(repo, {"p": original})
    page = _open_panel(open_page())

    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    assert targets["p"].read_text(encoding="utf-8") == original.replace("count: 3", "count: 4")


def test_changing_one_line_of_a_multiline_value_without_a_type_keeps_the_other_line_breaks(
    open_page, repo
):
    # #383：改第二行、第一行與換行照舊。語意與檔案分開看：重新解析寫出檔，值是改過的兩行；
    # 被改那個值在檔案裡怎麼寫由函式庫決定（T6），不逐字要求，但它前後沒改的行逐位元組不變。
    targets = _listing_many(repo, {"p": _UNKNOWN_MULTILINE})
    page = _open_panel(open_page())

    page.fill(_param_value("notes[1]"), "line one\nline three\n")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    written = targets["p"].read_text(encoding="utf-8")
    meaning = core_parse.values(core_parse.parse(written, "yaml"))
    untouched = (written.startswith("notes:\n  - 1\n"), written.endswith("count: 3\n"))
    expected = {"notes": [1, "line one\nline three\n"], "count": 3}
    assert (meaning, untouched) == (expected, (True, True))


def test_a_saved_multiline_value_without_a_type_comes_back_the_same_after_reopening(
    open_page, repo
):
    # #383：存成草稿、重新整理、重新展開——顯示的仍是含換行的那個值。
    _listing_many(repo, {"p": _UNKNOWN_MULTILINE})
    page = _open_panel(open_page())

    page.fill(_param_value("notes[1]"), "line one\nline three\n")
    _save_and_wait(page)
    page.reload()
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")

    assert page.input_value(_param_value("notes[1]")) == "line one\nline three\n"


def test_an_element_added_to_an_empty_list_is_edited_as_text_and_marked_unstructured(
    open_page, repo
):
    # v0.8.0 檢查點 3「型別未知的項目退回文字區塊並明確標示為未結構化編輯」（#353）：型別未知
    # 是 null 與空清單的元素（UI-ELEMENTS）；上一則只驗了 null。空清單按 ＋ 新增的元素沒有型別
    # 可依：控制項是文字框，那一列標「未結構化編輯」。
    _listing_many(repo, {"p": "tags: []\ncount: 3\n"})
    page = _open_panel(open_page())

    page.click(f"{_row('tags')} [data-testid='list-add']")
    badge = f"{_row('tags[0]')} [data-testid='param-unstructured']"
    page.wait_for_selector(badge)

    control = page.get_attribute(_param_value("tags[0]"), "type")
    assert ("未結構化" in page.inner_text(badge), control) == (True, "text")


@pytest.mark.parametrize(
    ("content", "path"),
    [("mixed:\n  - 1\n  - two\ncount: 3\n", "mixed[1]"), ("when: 2026-11-17\ncount: 3\n", "when")],
    ids=["mixed-list-element", "date"],
)
def test_other_values_without_a_type_are_edited_as_text_and_marked_unstructured(
    open_page, repo, content, path
):
    # v0.8.0 檢查點 3 的「型別未知」要涵蓋 T12 列出的種類（#353）：上兩則是 null 與空清單的元素；
    # T12 另把型別混雜的清單元素標成未知，骨架那一列另列日期。兩種也退回文字並標未結構化。
    _listing_many(repo, {"p": content})
    page = _open_panel(open_page())

    badge = f"{_row(path)} [data-testid='param-unstructured']"
    page.wait_for_selector(badge)

    control = page.get_attribute(_param_value(path), "type")
    assert ("未結構化" in page.inner_text(badge), control) == (True, "text")


def test_list_controls_are_absent_while_read_only(open_page, repo):
    # 唯讀分頁：增刪調序鈕都是會寫入的控制項，不出現。
    _listing_many(repo, {"p": _LIST_YAML})
    holder = _enter_identity(open_page())
    holder.wait_for_selector("[data-testid='promote-all']", state="visible")
    second = open_page(same_browser_as=holder)
    second.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    second.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    second.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")

    assert second.is_hidden(f"{_row('recovery')} [data-testid='list-add']")
    assert second.is_hidden(f"{_row('recovery[0]')} [data-testid='list-up']")
    assert holder.is_visible("[data-testid='promote-all']")


# ── W3 schema 骨架（#38）─────────────────────────────────────────────────────
# 骨架由開發者手動產生（納管時不自動產生）：推斷只看得到當下的值，由人看過再開啟把關。

_SCHEMA_DRAFT = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-schema-draft']"
_SCHEMA_BADGE = f"[data-testid='panel-schema-{_PARAM_UID}']"


def test_a_developer_drafts_a_schema_after_confirming_what_it_does(open_page, repo):
    # 先說後果再做：取消什麼都不變；確認後骨架存進 `.schemas/`、標頭標示已有 schema、按鈕消失。
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page(), developer=True)
    stored = repo / ".schemas" / f"{_PARAM_UID}.json"

    page.click(_SCHEMA_DRAFT)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    assert "型別" in page.inner_text("[data-testid='confirm-body']")
    page.click("[data-testid='confirm-cancel']")
    assert not stored.exists()

    page.click(_SCHEMA_DRAFT)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector(_SCHEMA_BADGE, state="visible")
    assert page.query_selector(_SCHEMA_DRAFT) is None
    assert f".schemas/{_PARAM_UID}.json" in page.inner_text("[data-testid='schema-drafted-notice']")
    assert json.loads(stored.read_text(encoding="utf-8"))["properties"] == {
        "count": {"type": "integer"}
    }


def test_a_config_that_already_has_a_schema_shows_the_badge_and_no_draft_button(open_page, repo):
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page(), developer=True)
    page.click(_SCHEMA_DRAFT)
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector(_SCHEMA_BADGE, state="visible")

    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-close']")
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")

    assert page.is_visible(_SCHEMA_BADGE)
    assert page.query_selector(_SCHEMA_DRAFT) is None


def test_drafting_a_schema_keeps_the_edits_not_yet_saved(open_page, repo):
    # 產生 schema 不重畫欄位表：還沒儲存的改動不能因此悄悄消失（不變式 2）。
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page(), developer=True)
    page.fill(_param_value("count"), "4")

    page.click(_SCHEMA_DRAFT)
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector(_SCHEMA_BADGE, state="visible")

    assert page.input_value(_param_value("count")) == "4"
    assert page.get_attribute("[data-testid='param-count']", "data-changed") == "true"


def test_the_draft_schema_button_is_absent_for_a_normal_user(open_page, repo):
    # 僅開發者（ADR-00000020）：一般使用者模式下按鈕不存在於 DOM，不是停用。
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page())

    assert page.query_selector("[data-testid='panel-schema-draft']") is None
    assert page.query_selector(_SCHEMA_BADGE) is None


def test_a_refused_schema_draft_shows_the_reason_in_the_panel(open_page, repo):
    # 面板開著的期間清單檔被別處加上了 schema：後端擋下（不覆寫），原因原樣顯示、不靜默。
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page(), developer=True)
    listing = repo / "config-list.toml"
    listing.write_text(
        listing.read_text(encoding="utf-8").replace(
            # 只對條目那一行：[defaults] 也有一行 hostname（#385），後面接的是空行不是 source。
            'hostname = "amr01"\nsource',
            'hostname = "amr01"\nschema = ".schemas/elsewhere.json"\nsource',
        ),
        encoding="utf-8",
    )

    page.click(_SCHEMA_DRAFT)
    page.click("[data-testid='confirm-ok']")

    error = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-error']"
    page.wait_for_selector(error, state="visible")
    assert ".schemas/elsewhere.json" in page.inner_text(error)
    assert page.query_selector(_SCHEMA_BADGE) is None


def test_a_raw_config_is_marked_unvalidated_and_offers_no_schema(open_page, repo):
    # raw 是唯一不受把關的格式——介面明確標示「未驗證」，使用者看得到自己放棄了什麼（§3.4）。
    _listing_with(repo, "whatever: [not parsed\n", fmt="raw")
    page = _open_panel(open_page(), developer=True)

    assert page.inner_text(f"[data-testid='panel-unvalidated-{_PARAM_UID}']") == "未驗證"
    assert page.query_selector("[data-testid='panel-schema-draft']") is None


def test_a_value_the_schema_rejects_is_refused_with_the_reason_in_the_panel(open_page, repo):
    # 第 2 層硬擋（#39）：schema 不收的值存不成草稿，面板說出原因（哪一行、哪個欄位、怎麼改）。
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page(), developer=True)
    page.click(_SCHEMA_DRAFT)
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector(_SCHEMA_BADGE, state="visible")
    schema_file = repo / ".schemas" / f"{_PARAM_UID}.json"
    schema = json.loads(schema_file.read_text(encoding="utf-8"))
    schema["properties"]["count"]["maximum"] = 5
    schema_file.write_text(json.dumps(schema), encoding="utf-8")

    page.fill(_param_value("count"), "9")
    _save(page)

    error = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-error']"
    page.wait_for_selector(error, state="visible")
    shown = page.inner_text(error)
    assert "第 1 行" in shown and "count" in shown and "超出範圍" in shown
    assert not page.is_visible(_draft_dot(_PARAM_UID))


# ── W3 欄位表套用 schema（#40）───────────────────────────────────────────────
# 範圍、步進、列舉選項、字串長度（F6）、說明都來自 schema。前端的即時回饋是體驗，不是保證——
# 保證在後端（N-3）；所以這裡也驗「介面沒擋到、後端擋下」時原因標在那一列。


def _listing_with_schema(
    repo, content: str, properties: dict, required: list | None = None
) -> None:
    """一筆條目（uid＝_PARAM_UID）加上一份手寫的 schema：`properties` 是各欄位的規則，
    `required` 是根節點必須有的鍵（不給就不寫）。"""
    _listing_many(repo, {"p": content})
    listing = repo / "config-list.toml"
    listing.write_text(
        listing.read_text(encoding="utf-8").replace(
            # 只對條目那一行：[defaults] 也有一行 hostname（#385），後面接的是空行不是 source。
            'hostname = "amr01"\nsource',
            f'hostname = "amr01"\nschema = ".schemas/{_PARAM_UID}.json"\nsource',
        ),
        encoding="utf-8",
    )
    (repo / ".schemas").mkdir(exist_ok=True)
    schema: dict = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    (repo / ".schemas" / f"{_PARAM_UID}.json").write_text(json.dumps(schema), encoding="utf-8")


# 元素裡第一個不是空白的字，畫在畫面上的左邊界（像素）。量的是畫出來的字，不管縮排是用
# padding、margin 還是前導空白做的。
_FIRST_VISIBLE_GLYPH_LEFT = """node => {
  const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
  for (let text = walker.nextNode(); text; text = walker.nextNode()) {
    const index = text.textContent.search(/\\S/);
    if (index < 0) continue;
    const range = document.createRange();
    range.setStart(text, index);
    range.setEnd(text, index + 1);
    return range.getBoundingClientRect().left;
  }
  return null;
}"""


def _row(path: str) -> str:
    return f"[data-testid='param-{path}']"


def _validation(page, path: str) -> str:
    return page.inner_text(f"{_row(path)} [data-testid='param-validation']")


def test_a_number_with_a_range_gets_min_max_and_flags_a_value_outside_it(open_page, repo):
    # AC1：輸入框套用 min／max／step；超出範圍在輸入當下就標示，儲存停用；改回範圍內恢復。
    _listing_with_schema(repo, "max_vel: 0.8\n", {
        "max_vel": {"type": "number", "minimum": 0, "maximum": 2, "multipleOf": 0.1},
    })
    page = _open_panel(open_page())
    control = _param_value("max_vel")

    attributes = [page.get_attribute(control, name) for name in ("min", "max", "step")]
    assert attributes == ["0", "2", "0.1"]

    page.fill(control, "2.5")
    assert "不可大於 2" in _validation(page, "max_vel")
    assert page.get_attribute(_row("max_vel"), "data-valid") == "false"
    assert page.is_disabled(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save']")

    page.fill(control, "0.25")
    assert "0.1 的倍數" in _validation(page, "max_vel")

    page.fill(control, "0.3")
    assert _validation(page, "max_vel") == ""
    assert page.get_attribute(_row("max_vel"), "data-valid") == "true"


# #527：頁面對 multipleOf 照十進位精確判，和後端一致（不留 1e-9 的容許誤差）。
# 值照 `Number()` 讀進來的數判、不照輸入框原文：`0.07000000000000001` 讀進來就是 0.07，
# 後端也照 0.07 收下。
_DECIMAL_MULTIPLE_SAVE = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save']"


@pytest.mark.parametrize(
    ("typed", "multiple"),
    [
        ("1234567.89", True),  # main 上比值和最近整數差約 1.5e-8，被標
        ("1234567890.12", True),  # 差約 1.5e-5：擋「只把容許誤差放大」
        ("0.070000000001", False),  # 差約 1e-10，main 上不標：擋「以容許誤差判」
        ("0.07", True),  # 護欄
        ("0.07000000000000001", True),  # 護欄：擋「照輸入框原文判」
    ],
)
def test_a_decimal_multiple_is_judged_exactly_on_the_page(open_page, repo, typed, multiple):
    _listing_with_schema(repo, "v: 0.5\n", {"v": {"type": "number", "multipleOf": 0.01}})
    page = _open_panel(open_page())

    page.fill(_param_value("v"), typed)

    flagged = "0.01 的倍數" in _validation(page, "v")
    valid = page.get_attribute(_row("v"), "data-valid")
    disabled = page.is_disabled(_DECIMAL_MULTIPLE_SAVE)
    assert (flagged, valid, disabled) == (not multiple, str(multiple).lower(), not multiple)


def test_an_integer_typed_into_a_double_field_stays_a_double(open_page, repo):
    # AC2：把 double 參數改成整數樣子的值，在輸入當下就被擋回 double——離開欄位即補上小數點，
    # 寫出去的是 `2.0` 不是 `2`（ROS 的 1 vs 1.0）。
    targets = _listing_many(repo, {"p": "max_vel: 0.8\n"})
    _listing_with_schema(repo, "max_vel: 0.8\n", {"max_vel": {"type": "number"}})
    page = _open_panel(open_page())

    page.fill(_param_value("max_vel"), "2")
    page.dispatch_event(_param_value("max_vel"), "change")
    assert page.input_value(_param_value("max_vel")) == "2.0"

    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")
    assert targets["p"].read_text(encoding="utf-8") == "max_vel: 2.0\n"


def test_changing_a_double_keeps_the_comments_and_the_untouched_fields_as_they_were(
    open_page, repo
):
    # v0.3.0 檢查點 2「從介面修改一個 double 參數後進版，寫出的值帶小數點；註解與未修改欄位的格式
    # 完全保留」（#353）：上一則的檔只有一個欄位、沒有註解。新值寫得下原本的位置，所以被改的那一行
    # 註解也留在原欄位，整份只有那個值變了。（新值長到碰到註解時，註解前退成一個空白——T6 記下的
    # 唯一正規化，由 test_parse 的規格驗。）
    original = "# nav2 的速度上限\nmax_vel: 0.8  # m/s\nname: 'amr'  # 引號要留著\nretries: 3\n"
    targets = _listing_many(repo, {"p": original})
    page = _open_panel(open_page())

    page.fill(_param_value("max_vel"), "2")
    page.dispatch_event(_param_value("max_vel"), "change")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    assert targets["p"].read_text(encoding="utf-8") == (
        "# nav2 的速度上限\nmax_vel: 2.0  # m/s\nname: 'amr'  # 引號要留著\nretries: 3\n"
    )


def test_an_enum_field_offers_only_the_choices_from_the_schema(open_page, repo):
    # AC3：選項來自 schema，結構上選不到不存在的值；選了之後存得成草稿、型別不變（整數仍是整數）。
    _listing_with_schema(repo, "mode: auto\nlevel: 1\n", {
        "mode": {"enum": ["auto", "manual", "off"]},
        "level": {"type": "integer", "enum": [1, 2, 3]},
    })
    page = _open_panel(open_page())

    options = page.eval_on_selector_all(
        f"{_param_value('mode')} option", "els => els.map(e => e.textContent)"
    )
    assert options == ["auto", "manual", "off"]
    assert page.inner_text(f"{_row('mode')} [data-testid='param-type']") == "enum"

    page.select_option(_param_value("mode"), label="manual")
    page.select_option(_param_value("level"), label="3")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")

    assert (repo / "files" / "p.yaml").read_text(encoding="utf-8") == "mode: auto\nlevel: 1\n"
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")
    assert (repo / "files" / "p.yaml").read_text(encoding="utf-8") == "mode: manual\nlevel: 3\n"


def test_a_current_value_outside_the_enum_is_shown_and_flagged_not_silently_replaced(
    open_page, repo
):
    # schema 是後來才收緊的：目前的值不在選項裡。照實顯示並標成有問題，不悄悄換成第一個選項。
    _listing_with_schema(repo, "mode: turbo\n", {"mode": {"enum": ["auto", "manual"]}})
    page = _open_panel(open_page())

    shown = page.eval_on_selector(_param_value("mode"), "e => e.selectedOptions[0].textContent")
    assert shown.startswith("turbo") and "不在允許的值裡" in shown
    assert page.get_attribute(_row("mode"), "data-valid") == "false"

    page.select_option(_param_value("mode"), label="auto")
    assert page.get_attribute(_row("mode"), "data-valid") == "true"


# 字串長度（F6，人工驗收 U34）：schema 定了 minLength／maxLength 的字串，清空或太長在輸入當下
# 就標示、儲存停用——和範圍、列舉一樣，不必等按儲存才由後端擋下。
# 長度以字元計，與後端（Python 的 len）相同。

_NAME_AND_COUNT = "name: amr01\ncount: 3\n"
_NAME_CANNOT_BE_BLANK = {"name": {"type": "string", "minLength": 1}}


_PANEL_SAVE = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save']"


def test_clearing_a_string_that_cannot_be_blank_is_flagged_as_you_type(open_page, repo):
    _listing_with_schema(repo, _NAME_AND_COUNT, _NAME_CANNOT_BE_BLANK)
    page = _open_panel(open_page())

    page.fill(_param_value("name"), "")

    assert page.get_attribute(_row("name"), "data-valid") == "false"


def test_clearing_a_string_that_cannot_be_blank_says_so_on_its_row(open_page, repo):
    _listing_with_schema(repo, _NAME_AND_COUNT, _NAME_CANNOT_BE_BLANK)
    page = _open_panel(open_page())

    page.fill(_param_value("name"), "")

    assert "不可空白" in _validation(page, "name")


def test_clearing_a_string_that_cannot_be_blank_disables_save(open_page, repo):
    _listing_with_schema(repo, _NAME_AND_COUNT, _NAME_CANNOT_BE_BLANK)
    page = _open_panel(open_page())

    page.fill(_param_value("name"), "")

    assert page.is_disabled(_PANEL_SAVE)


def test_filling_a_cleared_string_again_clears_the_flag(open_page, repo):
    _listing_with_schema(repo, _NAME_AND_COUNT, _NAME_CANNOT_BE_BLANK)
    page = _open_panel(open_page())
    page.fill(_param_value("name"), "")
    page.wait_for_selector(f"{_row('name')}[data-valid='false']")

    page.fill(_param_value("name"), "amr02")

    flagged = (page.get_attribute(_row("name"), "data-valid"), _validation(page, "name"))
    assert flagged == ("true", "")


def test_a_string_shorter_than_its_minimum_length_names_the_minimum(open_page, repo):
    _listing_with_schema(repo, "code: abcd\n", {"code": {"type": "string", "minLength": 3}})
    page = _open_panel(open_page())

    page.fill(_param_value("code"), "ab")

    assert "至少要 3 個字" in _validation(page, "code")


def test_a_string_longer_than_its_maximum_length_names_the_maximum(open_page, repo):
    _listing_with_schema(repo, "name: amr01\n", {"name": {"type": "string", "maxLength": 5}})
    page = _open_panel(open_page())

    page.fill(_param_value("name"), "amr0123")

    assert "最多 5 個字" in _validation(page, "name")


def test_an_emoji_counts_as_one_character_like_the_backend(open_page, repo):
    # 後端以 Python 的 len 算字元，一個 emoji 是 1。用 JavaScript 的 .length 會算成 2（UTF-16），
    # 那麼這裡就會被當成夠長而放行——介面與後端的說法不一致。
    _listing_with_schema(repo, "code: abc\n", {"code": {"type": "string", "minLength": 2}})
    page = _open_panel(open_page())

    page.fill(_param_value("code"), "😀")

    assert page.get_attribute(_row("code"), "data-valid") == "false"


def test_two_emoji_fit_a_maximum_of_two_characters(open_page, repo):
    # 同上的另一面：兩個 emoji 是 2 個字，不超過 2——以 UTF-16 算會是 4、被誤判成太長。
    _listing_with_schema(repo, "code: ab\n", {"code": {"type": "string", "maxLength": 2}})
    page = _open_panel(open_page())

    page.fill(_param_value("code"), "😀😀")

    assert page.get_attribute(_row("code"), "data-valid") == "true"


def test_a_string_exactly_at_its_minimum_length_is_accepted(open_page, repo):
    # 剛好等於下限是合法的（後端是 len < minLength 才擋）——比較不可寫成「小於等於」。
    _listing_with_schema(repo, "code: abcd\n", {"code": {"type": "string", "minLength": 3}})
    page = _open_panel(open_page())

    page.fill(_param_value("code"), "abc")

    assert page.get_attribute(_row("code"), "data-valid") == "true"


def test_spaces_count_as_characters_like_the_backend(open_page, repo):
    # 後端不去頭尾空白就數長度，三個空格是 3 個字、不算空白——介面不可以先 trim 再數。
    _listing_with_schema(repo, _NAME_AND_COUNT, _NAME_CANNOT_BE_BLANK)
    page = _open_panel(open_page())

    page.fill(_param_value("name"), "   ")

    assert page.get_attribute(_row("name"), "data-valid") == "true"


def test_an_emoji_with_a_skin_tone_counts_as_two_characters_like_the_backend(open_page, repo):
    # 👍🏽 看起來是一個字，但它是兩個 code point，後端的 len 算 2——夠 minLength 2。
    # 以「看起來幾個字」（字素）去數會算成 1、誤判太短。
    _listing_with_schema(repo, "code: abc\n", {"code": {"type": "string", "minLength": 2}})
    page = _open_panel(open_page())

    page.fill(_param_value("code"), "\U0001F44D\U0001F3FD")

    assert page.get_attribute(_row("code"), "data-valid") == "true"


def test_a_required_string_without_a_minimum_length_can_still_be_saved_blank(open_page, repo):
    # required 只要求鍵在，空字串後端照收；介面不可以比後端嚴（N-3）——清空之後照樣存得成草稿。
    # 欄位另有 maxLength：有提示，長度檢查才真的跑到空字串上（沒有提示時檢查一開頭就返回，量不到）。
    _listing_with_schema(
        repo, _NAME_AND_COUNT, {"name": {"type": "string", "maxLength": 20}}, required=["name"]
    )
    page = _open_panel(open_page())

    page.fill(_param_value("name"), "")
    _save(page)

    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")


def test_the_schema_description_is_shown_beside_the_field(open_page, repo):
    # AC4：schema 的 description 顯示在欄位旁，滑鼠停留看得到全文。沒有說明的欄位沒有這個標記。
    _listing_with_schema(repo, "max_vel: 0.8\nretries: 3\n", {
        "max_vel": {"type": "number", "description": "最大線速度（m/s）"},
        "retries": {"type": "integer"},
    })
    page = _open_panel(open_page())

    marker = f"{_row('max_vel')} [data-testid='param-description']"
    assert page.get_attribute(marker, "title") == "最大線速度（m/s）"
    assert page.query_selector(f"{_row('retries')} [data-testid='param-description']") is None


def test_a_problem_the_backend_finds_is_marked_on_that_row_with_the_fix(open_page, repo):
    # AC5：介面沒擋到、後端擋下的（這裡是 schema 的 pattern）——那一列標紅並寫出原因與修正建議；
    # 再改動那一列時標記清掉。
    _listing_with_schema(repo, "name: amr01\ncount: 3\n", {
        "name": {"type": "string", "pattern": "^amr"},
    })
    page = _open_panel(open_page())

    page.fill(_param_value("name"), "robot7")
    _save(page)

    page.wait_for_selector(f"{_row('name')}[data-valid='false']")
    assert "pattern" in _validation(page, "name") and "建議" in _validation(page, "name")
    assert page.get_attribute(_row("count"), "data-valid") == "true"  # 別列不受牽連
    assert not page.is_visible(_draft_dot(_PARAM_UID))

    page.fill(_param_value("name"), "amr02")
    assert page.get_attribute(_row("name"), "data-valid") == "true"
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")


def test_a_broken_schema_is_announced_in_the_panel_while_the_values_stay_visible(open_page, repo):
    # schema 讀不出來：值照樣看得到，面板明說修好之前存不了、指名那份檔案。
    _listing_with_schema(repo, "count: 3\n", {"count": {"type": "integer"}})
    (repo / ".schemas" / f"{_PARAM_UID}.json").write_text("{ not json", encoding="utf-8")
    page = _open_panel(open_page())

    banner = page.inner_text(
        f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-schema-error']"
    )
    assert "存不了" in banner and f".schemas/{_PARAM_UID}.json" in banner
    assert page.input_value(_param_value("count")) == "3"


def test_a_broken_schema_with_a_draft_is_announced_while_the_draft_value_stays_visible(
    open_page, repo
):
    # 有草稿時也一樣（#529）：重開面板明說存不了、指名那份檔案，看得到的是草稿的值。
    _listing_with_schema(repo, "count: 3\n", {"count": {"type": "integer"}})
    page = _open_panel(open_page())
    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    (repo / ".schemas" / f"{_PARAM_UID}.json").write_text("{ not json", encoding="utf-8")
    page.reload()
    page.wait_for_selector("[data-testid='config-tree']", state="visible")

    _opened(page, _PARAM_UID)

    failed = page.is_visible(f"[data-testid='panel-error-{_PARAM_UID}']")
    banner = "" if failed else page.inner_text(
        f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-schema-error']"
    )
    value = None if failed else page.input_value(_param_value("count"))
    assert (failed, "存不了" in banner, f".schemas/{_PARAM_UID}.json" in banner, value) == (
        False, True, True, "4",
    )


# ── W3 人工指定型別（#285、ADR-00000021）──────────────────────────────────────
# 推斷只看得到當下的值；開發者在型別欄把它改對。指定寫進 schema，逐欄位清除。

_TYPE = "[data-testid='param-type']"


def test_a_developer_specifies_a_type_and_the_row_is_marked_specified(open_page, repo):
    # `timeout: 5` 推斷成 int；開發者選 double → 那一列換成 double 的輸入框、標「已指定」、
    # 有「清除」；指定寫進 schema 並留一筆紀錄。別列不受影響。
    _listing_many(repo, {"p": "timeout: 5\nretries: 3\n"})
    _commit_listing(repo)
    page = _open_panel(open_page(), developer=True)
    assert page.eval_on_selector(f"{_row('timeout')} {_TYPE}", "e => e.value") == "int"

    page.select_option(f"{_row('timeout')} {_TYPE}", "float")

    page.wait_for_selector(f"{_row('timeout')} [data-testid='type-overridden']")
    assert page.inner_text(f"{_row('timeout')} [data-testid='type-overridden']") == "已指定"
    assert page.is_visible(f"{_row('timeout')} [data-testid='type-clear']")
    assert page.input_value(_param_value("timeout")) == "5.0"  # double 的顯示帶小數點
    assert page.query_selector(f"{_row('retries')} [data-testid='type-overridden']") is None
    assert "double" in page.inner_text("[data-testid='type-specified-notice']")
    stored = json.loads((repo / ".schemas" / f"{_PARAM_UID}.json").read_text(encoding="utf-8"))
    assert stored["properties"]["timeout"]["type"] == "number"
    assert _git_log(repo, 1) == [f"meta({_PARAM_UID}): 指定「timeout」的型別為 double|陳小明"]


def test_clearing_one_field_returns_it_to_the_inferred_type_and_leaves_the_other(open_page, repo):
    # 逐欄位清除，不是全部重設：兩欄都指定過，清掉一欄，另一欄的指定還在。
    _listing_many(repo, {"p": "timeout: 5\nretries: 3\n"})
    _commit_listing(repo)
    page = _open_panel(open_page(), developer=True)
    for name in ("timeout", "retries"):
        page.select_option(f"{_row(name)} {_TYPE}", "float")
        page.wait_for_selector(f"{_row(name)} [data-testid='type-overridden']")

    page.click(f"{_row('timeout')} [data-testid='type-clear']")

    page.wait_for_selector(f"{_row('timeout')} [data-testid='type-overridden']", state="detached")
    assert page.eval_on_selector(f"{_row('timeout')} {_TYPE}", "e => e.value") == "int"
    assert page.input_value(_param_value("timeout")) == "5"
    assert page.is_visible(f"{_row('retries')} [data-testid='type-overridden']")


def test_a_normal_user_sees_the_specified_mark_but_cannot_change_or_clear(open_page, repo, api):
    # 僅開發者可改：一般使用者模式下選單與「清除」都不在 DOM 裡（不是停用）；標記看得到。
    _listing_many(repo, {"p": "timeout: 5\n"})
    _commit_listing(repo)
    _api_json(api, "POST", "/api/session", {"name": _NAME, "email": _EMAIL, "role": "developer"})
    _api_json(api, "POST", f"/api/configs/{_PARAM_UID}/types", {"path": "timeout", "type": "float"})
    # 頁面的瀏覽器以一般使用者身分開啟，直接進清單。
    page = open_page(identity={"name": _NAME, "email": _EMAIL, "role": "user"})
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")

    assert page.inner_text(f"{_row('timeout')} {_TYPE}") == "double"
    assert page.is_visible(f"{_row('timeout')} [data-testid='type-overridden']")
    assert page.query_selector(f"{_row('timeout')} select") is None
    assert page.query_selector("[data-testid='type-clear']") is None


def test_a_type_the_value_does_not_fit_is_refused_and_the_selector_goes_back(open_page, repo):
    # 把文字指定成 int：後端擋下，原因顯示在這一塊，選單回到原本的型別、沒有標成已指定。
    _listing_many(repo, {"p": "name: amr01\n"})
    _commit_listing(repo)
    page = _open_panel(open_page(), developer=True)

    page.select_option(f"{_row('name')} {_TYPE}", "int")

    error = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-error']"
    page.wait_for_selector(error, state="visible")
    assert "name" in page.inner_text(error) and "下一步" in page.inner_text(error)
    assert page.eval_on_selector(f"{_row('name')} {_TYPE}", "e => e.value") == "string"
    assert page.query_selector("[data-testid='type-overridden']") is None


def test_changing_a_type_with_unsaved_edits_is_held_back_so_they_are_not_lost(open_page, repo):
    # 改型別會重畫這張表；有還沒儲存的改動時先擋下、說清楚，不悄悄丟掉（不變式 2）。
    _listing_many(repo, {"p": "timeout: 5\nretries: 3\n"})
    _commit_listing(repo)
    page = _open_panel(open_page(), developer=True)
    page.fill(_param_value("retries"), "4")

    page.select_option(f"{_row('timeout')} {_TYPE}", "float")

    error = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-error']"
    page.wait_for_selector(error, state="visible")
    assert "還沒儲存" in page.inner_text(error)
    assert page.input_value(_param_value("retries")) == "4"
    assert page.eval_on_selector(f"{_row('timeout')} {_TYPE}", "e => e.value") == "int"
    assert not (repo / ".schemas" / f"{_PARAM_UID}.json").exists()


def test_list_elements_and_containers_have_no_type_selector(open_page, repo):
    _listing_many(repo, {"p": "frames:\n  - base\n  - odom\nrobot:\n  name: amr01\n"})
    page = _open_panel(open_page(), developer=True)

    assert page.query_selector(f"{_row('frames')} select") is None
    assert page.eval_on_selector(f"{_row('frames[0]')} {_TYPE}", "e => e.tagName") == "SPAN"
    assert page.query_selector(f"{_row('robot')} select") is None
    assert page.eval_on_selector(f"{_row('robot.name')} {_TYPE}", "e => e.tagName") == "SELECT"


def test_the_type_selector_is_hidden_while_read_only(open_page, repo):
    # 沒拿到編輯階段的分頁（即使身分是開發者）：選單不出現，型別以純文字顯示。
    _listing_many(repo, {"p": "timeout: 5\n"})
    holder = open_page()
    holder.click("[data-testid='role-toggle'] button[data-role='developer']")
    _enter_identity(holder)
    holder.wait_for_selector("[data-testid='promote-all']", state="visible")
    second = open_page(same_browser_as=holder)
    second.wait_for_selector("[data-testid='readonly-banner']", state="visible")

    second.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    second.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")

    assert second.is_hidden(f"{_row('timeout')} select")
    assert second.query_selector(f"{_row('timeout')} [data-testid='type-clear']") is None


# ── W3／W4 第 3 層規則的警告與略過理由（#44／#45）────────────────────────────
# 警告與硬擋在視覺上要分得開：硬擋阻止送出；警告允許帶理由通過，理由出現在變更紀錄。

_RULE_WARNINGS = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='rule-warnings']"
_LO_BELOW_HI = (
    '[[rules]]\nid = "lo-below-hi"\nleft = "lo"\nop = "<"\nright = "hi"\n'
    'message = "最小不能超過最大"\n'
)


def _listing_with_rules(repo, content: str, rules: str) -> dict:
    targets = _listing_many(repo, {"p": content})
    (repo / ".rules").mkdir(exist_ok=True)
    (repo / ".rules" / f"{_PARAM_UID}.toml").write_text(rules, encoding="utf-8")
    return targets


def test_breaking_a_rule_shows_a_warning_distinct_from_errors_and_asks_for_a_reason(
    open_page, repo
):
    # AC（#44）：警告不是紅色的硬擋——有自己的區塊、那一列標成警告；儲存停在那裡等理由。
    _listing_with_rules(repo, "lo: 1\nhi: 5\n", _LO_BELOW_HI)
    page = _open_panel(open_page())
    page.fill(_param_value("lo"), "9")

    _save(page)

    page.wait_for_selector(_RULE_WARNINGS, state="visible")
    said = page.inner_text(_RULE_WARNINGS)
    assert "lo-below-hi" in said and "最小不能超過最大" in said and "理由" in said
    assert page.get_attribute(_row("lo"), "data-warning") == "true"
    assert page.get_attribute(_row("lo"), "data-valid") == "true"  # 不是錯誤
    assert page.is_hidden(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-error']")
    assert not page.is_visible(_draft_dot(_PARAM_UID))  # 還沒存下


def test_a_reason_lets_the_draft_save_and_shows_in_the_history(open_page, repo):
    # AC（#45）：填了理由才能送出；理由出現在變更紀錄中。
    targets = _listing_with_rules(repo, "lo: 1\nhi: 5\n", _LO_BELOW_HI)
    page = _open_panel(open_page())
    page.fill(_param_value("lo"), "9")
    _save(page)
    page.wait_for_selector(_RULE_WARNINGS, state="visible")

    page.click("[data-testid='save-with-overrides']")  # 沒填理由
    page.wait_for_selector("[data-testid='rule-warnings'] [data-testid='override-error']")
    assert not page.is_visible(_draft_dot(_PARAM_UID))

    page.fill("[data-testid='override-reason-lo-below-hi']", "現場測試低速模式")
    page.click("[data-testid='save-with-overrides']")

    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    assert "已略過" in page.inner_text(_RULE_WARNINGS)
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")
    assert targets["p"].read_text(encoding="utf-8") == "lo: 9\nhi: 5\n"

    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-history']")
    page.wait_for_selector("[data-testid='history-overrides']")
    assert "lo-below-hi" in page.inner_text("[data-testid='history-overrides']")
    assert "現場測試低速模式" in page.inner_text("[data-testid='history-overrides']")


def test_a_hard_error_stays_red_even_with_a_reason(open_page, repo):
    # override 後的修改仍走完整驗證：理由只略過警告，第 1 層的硬擋照樣是紅色錯誤。
    _listing_with_rules(repo, "lo: 1\nhi: 5\nflag: true\n", _LO_BELOW_HI)
    page = _open_panel(open_page())
    page.fill(_param_value("lo"), "9")
    _save(page)
    page.wait_for_selector(_RULE_WARNINGS, state="visible")
    page.fill("[data-testid='override-reason-lo-below-hi']", "理由")
    page.fill(_param_value("hi"), "")  # 空值是硬擋

    page.click("[data-testid='save-with-overrides']")

    page.wait_for_selector(f"{_row('hi')}[data-valid='false']")
    assert not page.is_visible(_draft_dot(_PARAM_UID))


def test_a_draft_adopted_with_a_rule_warning_asks_for_the_reason_when_reopened(
    open_page, repo, api
):
    # 「先納入、待修正」載入的草稿違反規則：重開面板就看到警告與理由欄，不必改值也能填理由儲存。
    _listing_with_rules(repo, "lo: 1\nhi: 5\n", _LO_BELOW_HI)
    _commit_listing(repo)
    (repo / "targets" / "p.yaml").write_text("lo: 9\nhi: 5\n", encoding="utf-8")
    _api_json(api, "POST", "/api/session", {"name": _NAME, "email": _EMAIL, "role": "user"})
    _api_json(api, "POST", f"/api/configs/{_PARAM_UID}/resolve", {"action": "adopt_draft"})
    page = open_page(identity={"name": _NAME, "email": _EMAIL, "role": "user"})
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(_RULE_WARNINGS, state="visible")

    page.fill("[data-testid='override-reason-lo-below-hi']", "現場就是這樣設的")
    page.click("[data-testid='save-with-overrides']")

    page.wait_for_function(
        "document.querySelector(\"[data-testid='rule-warnings']\").textContent.includes('已略過')"
    )
    # 這份草稿先由另一個瀏覽器身分存過（上面 API 那一段），這個頁面接手後再存：參與者累加，
    # 這批含別人存的草稿，進版先經確認（ADR-00000032）。原本這裡只等結果橫幅出現，被畫面上舊的
    # 「接手了…」訊息滿足，從沒走到進版（F38 讓存草稿收起舊訊息後才露出）：核對確認框、按確認，
    # 並明確等「已進版」。收起接手訊息不能清掉參與者：確認框照樣列出兩位。
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    asked = (page.inner_text("[data-testid='confirm-title']"),
             page.inner_text("[data-testid='confirm-items']"))
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector("[data-testid='promote-done']:has-text('已進版')")

    assert (
        "這批含別人存的草稿" in asked[0],
        f"{_NAME}（另一個瀏覽器身分）：參與 1 份" in asked[1],
        "你：參與 1 份" in asked[1],
    ) == (True, True, True)


# ── W3 儲存草稿（#21）────────────────────────────────────────────────────────
# 三段式：編輯 → 儲存（草稿）→ 進版。「儲存」只存為草稿：不記錄、不寫到目標（§7.4.3、T18）。

_SECOND_UID = "mfz3k9q2"


def _listing_many(repo, contents: dict, fmt: str = "yaml") -> dict:
    """多筆條目（name → 內容，格式都是 `fmt`，預設 yaml），uid 依序 mfz3k9q1、mfz3k9q2…；
    目標＝來源→一致。回 name → 目標路徑。"""
    # 目標放在白名單根（repo 夾具種的 `targets/`）底下、權限用目前的 uid／gid：進版會真的寫出到
    # 目標（白名單逃逸檢查＋chown），`deployed/`＋root:root 的樣本只夠比狀態、寫不出去。
    header = _LIST_HEADER.replace('owner = "root"', f'owner = "{os.getuid()}"').replace(
        'group = "root"', f'group = "{os.getgid()}"'
    )
    entries, targets = "", {}
    for index, (name, content) in enumerate(contents.items(), start=1):
        (repo / "files" / f"{name}.{fmt}").write_text(content, encoding="utf-8")
        target = repo / "targets" / f"{name}.{fmt}"
        target.write_text(content, encoding="utf-8")
        entry = _ENTRY.format(uid=f"mfz3k9q{index}", name=name, target=target, groups="")
        entries += entry.replace(f'"files/{name}.yaml"', f'"files/{name}.{fmt}"').replace(
            'format   = "yaml"', f'format   = "{fmt}"'
        )
        targets[name] = target
    (repo / "config-list.toml").write_text(header + entries, encoding="utf-8")
    return targets


def _save(page, uid: str = _PARAM_UID):
    # 多份可同時展開（#36），儲存要指名哪一塊——各區塊各自儲存。
    page.click(f"[data-testid='panel-{uid}'] [data-testid='panel-save']")


def _draft_dot(uid: str) -> str:
    return f"[data-testid='tree-item-{uid}'] [data-testid='draft-dot']"


def test_saving_stores_a_draft_marks_the_tree_and_leaves_the_target_alone(open_page, repo):
    # AC1／AC3／AC4：儲存 → 樹節點右側出現草稿標記（與左側狀態色點分開、狀態仍一致），目標檔未變。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.fill(_param_value("count"), "4")

    _save(page)

    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    assert page.get_attribute(
        f"[data-testid='tree-item-{_PARAM_UID}'] [data-testid='status-dot']", "data-state"
    ) == "in_sync"
    assert page.is_visible(f"[data-testid='panel-draft-{_PARAM_UID}']")
    assert (repo / "deployed" / "p.yaml").read_text(encoding="utf-8") == "count: 3\n"


def test_saving_a_value_changed_back_to_the_source_stores_no_draft_and_says_so(
    open_page, repo
):
    # #517：存過草稿之後把值改回來源的值再按儲存 → 送出的是空的改動、寫出後
    # 和來源相同：面板說內容和來源相同、沒有存草稿，不說「已存為草稿」；樹上與
    # 面板標頭的草稿標記都收起。修之前存下了（量過：送出空的 edits、回 200）。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    panel = f"[data-testid='panel-{_PARAM_UID}']"
    idle = f"{panel} [data-testid='panel-save']:not([aria-busy='true'])"
    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.wait_for_selector(idle)
    page.fill(_param_value("count"), "3")

    with page.expect_response(
        lambda response: response.request.method == "POST"
        and response.url.endswith("/api/drafts")
    ):
        _save(page)
    # 只等回應的話，畫面可能還沒更新完：等這一塊的儲存鍵收起進行中再看。
    page.wait_for_selector(idle)

    note = page.inner_text(f"{panel} [data-testid='panel-save-note']")
    assert (
        "內容和來源相同" in note,
        "沒有存草稿" in note,
        "已存為草稿" in note,
        page.is_visible(_draft_dot(_PARAM_UID)),
        page.is_visible(f"[data-testid='panel-draft-{_PARAM_UID}']"),
    ) == (True, True, False, False, False)


def test_two_configs_saved_as_drafts_leave_both_targets_unchanged(open_page, repo):
    # AC3：修改兩份 config 各存為草稿後，兩個目標檔案都沒改變；兩份都帶草稿標記。
    targets = _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n"})
    page = _enter_identity(open_page())
    for uid, path, value in ((_PARAM_UID, "count", "4"), (_SECOND_UID, "speed", "2.5")):
        page.dblclick(f"[data-testid='tree-item-{uid}']")
        page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")
        page.fill(_param_value(path), value)
        _save(page, uid)
        page.wait_for_selector(_draft_dot(uid), state="visible")

    assert targets["a"].read_text(encoding="utf-8") == "count: 3\n"
    assert targets["b"].read_text(encoding="utf-8") == "speed: 1.5\n"


def test_a_draft_that_fails_layer_one_is_refused_with_the_line_and_the_fix(open_page, repo):
    # AC2：第 1 層驗證繞不過——來源裡納管時確認過的 `yes` 還在，存草稿時被擋、指出行號與建議，
    # 樹上不出現草稿標記。
    _listing_with(repo, "enabled: yes\ncount: 3\n")
    page = _open_panel(open_page())
    page.fill(_param_value("count"), "4")

    _save(page)

    page.wait_for_selector("[data-testid='panel-save-error']", state="visible")
    text = page.inner_text("[data-testid='panel-save-error']")
    assert "第 1 行" in text and "建議" in text
    assert page.query_selector(_draft_dot(_PARAM_UID)) is None


def test_save_is_disabled_until_something_valid_changed(open_page, repo):
    # W3：驗證未過時「儲存」停用；沒有改動也停用；改成合法值才啟用。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())

    assert page.is_disabled("[data-testid='panel-save']")
    page.fill(_param_value("count"), "1.5")
    assert page.is_disabled("[data-testid='panel-save']")
    page.fill(_param_value("count"), "4")
    assert page.is_enabled("[data-testid='panel-save']")


# ── 有第 1 層問題的那一列，打一樣的值就修得好（#551）──────────────────────────────
# 探測沒走頁面：main 上的結果都是讀碼推論。存草稿等回應與儲存鍵閒下來；有草稿才按進版
# （沒有草稿時進版鍵停用，按了會卡到逾時），main 上因此紅在斷言。`_PANEL_SAVE`、`_SAVE_ERROR`
# 沿用本檔既有的常數。


def _save_and_settle(page):
    with page.expect_response(
        lambda response: response.request.method == "POST"
        and response.url.endswith("/api/drafts")
    ):
        _save(page)
    page.wait_for_selector(f"{_PANEL_SAVE}:not([aria-busy='true'])")


def _promote_if_drafted(page):
    """有草稿才按進版，等進版完成或進版錯誤其中之一出現；回進版錯誤的文字（沒有錯誤、沒按是空字串）。"""
    if not page.is_visible(_draft_dot(_PARAM_UID)):
        return ""
    page.click("[data-testid='promote-all']")
    page.wait_for_selector(
        f"[data-testid='promote-done']:not([hidden]), {_PROMOTE_ERROR}:not([hidden])"
    )
    return page.inner_text(_PROMOTE_ERROR) if page.is_visible(_PROMOTE_ERROR) else ""


def _target_text(repo):
    # 要真的進版寫出，來源用 `_listing_many`（目標在白名單根 `targets/`、權限是目前的使用者）；
    # `_listing_with` 的 `deployed/`＋root:root 只夠比狀態、寫不出去。
    return (repo / "targets" / "p.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("given", "shown", "expected"),
    [
        (("i: 1_000\nn: 1\n", "i", "1000"), "int", ("i: 1000\nn: 2\n",)),
        (("b: yes\nn: 1\n", "b", "yes"), "string", ("b: 'yes'\nn: 2\n", 'b: "yes"\nn: 2\n')),
        (("e: 1e3\nn: 1\n", "e", "1000.0"), "double", ("e: 1000.0\nn: 2\n",)),
    ],
    ids=["int", "string", "double"],
)
def test_typing_the_same_value_on_a_refused_line_writes_it_canonically(
    open_page, repo, given, shown, expected
):
    # 改 `n` 被第 1 行擋下；`n` 的改動留著，在那一列打一樣的值再存：存得成、進得了版，
    # 那一行寫成合規寫法。字串那則另核對那一列標成 string（型別由系統決定，§7.5.1）。
    # `given` 是（來源內容, 那一列的路徑, 打進去的值）。
    content, path, typed = given
    _listing_many(repo, {"p": content})
    page = _open_panel(open_page())
    page.fill(_param_value("n"), "2")
    _save_and_settle(page)
    page.wait_for_selector(_SAVE_ERROR, state="visible")

    page.fill(_param_value(path), typed)
    _save_and_settle(page)
    refused = page.is_visible(_SAVE_ERROR)
    label = page.inner_text(f"[data-testid='param-{path}'] [data-testid='param-type']")
    promoted = _promote_if_drafted(page)

    assert (refused, label, promoted, _target_text(repo) in expected) == (False, shown, "", True)


def test_typing_the_same_value_on_a_refused_line_alone_can_be_saved(open_page, repo):
    # 沒有別的改動、只在有問題的那一列打一樣的值：儲存可按，存得成、進得了版。
    _listing_many(repo, {"p": "i: 1_000\nn: 1\n"})
    page = _open_panel(open_page())
    page.fill(_param_value("i"), "1000")
    enabled = page.is_enabled(_PANEL_SAVE)
    if enabled:
        _save_and_settle(page)
    refused = page.is_visible(_SAVE_ERROR)
    promoted = _promote_if_drafted(page)

    assert (enabled, refused, promoted, _target_text(repo)) == (True, False, "", "i: 1000\nn: 1\n")


@pytest.mark.parametrize("reopen", [False, True], ids=["same-panel", "reopened"])
def test_a_fixed_line_stays_fixed_when_another_value_is_saved_later(open_page, repo, reopen):
    # 先修好那一行存成草稿，再改別的值存：草稿以來源為底重建，修正照樣送出、還在。
    # `reopened` 在兩次之間重開這份 config（修正是否在草稿裡由單筆內容說）。
    _listing_many(repo, {"p": "i: 1_000\nn: 1\n"})
    page = _open_panel(open_page())
    page.fill(_param_value("i"), "1000")
    if page.is_enabled(_PANEL_SAVE):
        _save_and_settle(page)
    if reopen:
        # 重開會換掉整塊：等舊的那一格離開畫面再找新的，不然會填到正要被換掉的那一格。
        before = page.query_selector(_param_value("n"))
        page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
        before.wait_for_element_state("hidden")
        page.wait_for_selector(_param_value("n"))

    page.fill(_param_value("n"), "2")
    _save_and_settle(page)
    refused = page.is_visible(_SAVE_ERROR)
    promoted = _promote_if_drafted(page)

    assert (refused, promoted, _target_text(repo)) == (False, "", "i: 1000\nn: 2\n")


def test_reopening_a_config_shows_its_saved_draft_beside_the_source_value(open_page, repo):
    # 重開這份 config 看到的是存過的草稿（目前值 4），來源值仍是 3、該列標示已改動。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")

    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(_param_value("count"))

    assert page.input_value(_param_value("count")) == "4"
    assert page.inner_text("[data-testid='param-count'] [data-testid='param-source-value']") == "3"
    assert page.get_attribute("[data-testid='param-count']", "data-changed") == "true"


def test_the_draft_marker_survives_a_reload(open_page, repo):
    # 草稿掛在 app 的階段上，不在瀏覽器：重新整理後樹上的標記還在（ADR-00000014）。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")

    page.reload()

    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")


# ── 進版與捨棄變更（#22）─────────────────────────────────────────────────────
# 三段式的第三段：工具列「進版 (N)」把全部草稿一次驗證、記錄、寫出（整批原子）；「捨棄變更」清草稿、
# 回到來源內容（全域／單一），經確認對話框。


def _save_draft_for(page, uid: str, path: str, value: str) -> None:
    page.dblclick(f"[data-testid='tree-item-{uid}']")
    page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")
    page.fill(_param_value(path), value)
    _save(page, uid)
    page.wait_for_selector(_draft_dot(uid), state="visible")


def _git_log(repo, count: int) -> list:
    return subprocess.run(
        ["git", "-C", str(repo), "log", f"-{count}", "--format=%s|%an"],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()


def test_the_promote_button_shows_the_pending_draft_count(open_page, repo):
    # AC1：工具列全域按鈕顯示待進版草稿數；無草稿時停用。
    _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n"})
    page = _enter_identity(open_page())

    assert page.inner_text("[data-testid='promote-all']") == "進版 (0)"
    assert page.is_disabled("[data-testid='promote-all']")
    _save_draft_for(page, _PARAM_UID, "count", "4")
    _save_draft_for(page, _SECOND_UID, "speed", "2.5")

    assert page.inner_text("[data-testid='promote-all']") == "進版 (2)"
    assert page.is_enabled("[data-testid='promote-all']")


def test_pressing_promote_sends_every_draft_at_once_and_records_one_change_each(open_page, repo):
    # AC2：按一次兩份一起送出——兩個目標都改變、各一筆變更紀錄（作者＝身分）、草稿清空。
    targets = _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    _save_draft_for(page, _SECOND_UID, "speed", "2.5")

    page.click("[data-testid='promote-all']")

    page.wait_for_selector("[data-testid='promote-done']", state="visible")
    assert page.inner_text("[data-testid='promote-all']") == "進版 (0)"
    assert page.query_selector(_draft_dot(_PARAM_UID)) is None
    assert targets["a"].read_text(encoding="utf-8") == "count: 4\n"
    assert targets["b"].read_text(encoding="utf-8") == "speed: 2.5\n"
    assert _git_log(repo, 2) == [
        f"cfg({_SECOND_UID}): 修改參數（b@amr01）|{_NAME}",
        f"cfg({_PARAM_UID}): 修改參數（a@amr01）|{_NAME}",
    ]


def test_a_promote_that_fails_names_the_config_and_writes_nothing(open_page, repo):
    # AC3：任一份沒過整批不進版，橫幅指名是哪一份（這裡：進版期間該 config 已被解除管理——後端
    # 唯一能在儲存後才變壞的路徑；參數層級的指名走同一個橫幅、同一種結構化錯誤形），
    # 目標不變、草稿保留。
    targets = _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    _save_draft_for(page, _SECOND_UID, "speed", "2.5")
    _listing_many(repo, {"a": "count: 3\n"})  # b 不再受管

    page.click("[data-testid='promote-all']")

    page.wait_for_selector("[data-testid='promote-error']", state="visible")
    assert _SECOND_UID in page.inner_text("[data-testid='promote-error']")
    assert targets["a"].read_text(encoding="utf-8") == "count: 3\n"  # 沒過的那份擋住了全部
    assert page.inner_text("[data-testid='promote-all']") == "進版 (2)"



def test_a_promote_that_fails_midway_shows_the_leftover_message_verbatim(open_page, repo):
    # F29／U24：後端回 500 的字串（進版中途失敗、回滾未竟列出殘留）→ 橫幅原樣顯示那段字（含目標
    # 路徑與下一步），草稿標記與「進版 (2)」保留，不出現成功訊息。
    _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    _save_draft_for(page, _SECOND_UID, "speed", "2.5")
    left_behind = (
        "進版中途失敗後回滾未竟，未還原：/srv/cm/targets/a.yaml（還原時寫不進去）。"
        "原本的失敗：目標目錄無法寫入。"
        "下一步：先照原本的失敗處理，再手動把上列目標還原成進版前內容並核對 git 歷史"
    )
    page.route(
        "**/api/promote",
        lambda route: route.fulfill(
            status=500, content_type="application/json", body=json.dumps({"detail": left_behind})
        ),
    )

    page.click("[data-testid='promote-all']")

    page.wait_for_selector("[data-testid='promote-error']", state="visible")
    shown = page.inner_text("[data-testid='promote-error']")
    assert "/srv/cm/targets/a.yaml" in shown and "下一步" in shown and "原本的失敗" in shown
    assert page.inner_text("[data-testid='promote-all']") == "進版 (2)"
    assert page.query_selector(_draft_dot(_PARAM_UID)) is not None
    assert page.query_selector(_draft_dot(_SECOND_UID)) is not None
    assert page.is_hidden("[data-testid='promote-done']")


def test_discarding_all_drafts_asks_first_then_clears_them_leaving_the_target(open_page, repo):
    # AC4（全域）：捨棄變更先確認；取消什麼都不變，確認後草稿消失、來源與目標皆未改變。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")

    page.click("[data-testid='discard-all']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-cancel']")
    assert page.is_visible(_draft_dot(_PARAM_UID))

    page.click("[data-testid='discard-all']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector(_draft_dot(_PARAM_UID), state="detached")
    assert page.inner_text("[data-testid='promote-all']") == "進版 (0)"
    assert (repo / "files" / "p.yaml").read_text(encoding="utf-8") == "count: 3\n"
    assert (repo / "deployed" / "p.yaml").read_text(encoding="utf-8") == "count: 3\n"


def test_discarding_one_config_leaves_the_other_draft_and_shows_the_source_again(open_page, repo):
    # AC4（單一）：面板的「捨棄變更」只清這份；另一份的草稿還在；畫面回到來源內容。
    _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _SECOND_UID, "speed", "2.5")
    _save_draft_for(page, _PARAM_UID, "count", "4")

    page.click("[data-testid='panel-discard']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector(_draft_dot(_PARAM_UID), state="detached")
    assert page.is_visible(_draft_dot(_SECOND_UID))
    page.wait_for_function(
        "() => document.querySelector(\"[data-testid='param-count'] [data-testid='param-value']\")"
        "?.value === '3'"
    )
    assert page.inner_text("[data-testid='promote-all']") == "進版 (1)"


# ── W4 歷史（#25／#26）──────────────────────────────────────────────────────
# 使用者看到的是行為，不是代號（§7.6.1）；差異以參數為單位（§7.6.2）。歷史用真的納管＋進版造出來
# （走端點、不經頁面——這幾則要觀察的是歷史檢視，不是納管與進版的畫面）。


# 以端點種資料用的「瀏覽器」：自己一罐 cookie，與頁面的瀏覽器各自有身分（#288）。
_API_BROWSER = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
)


def _api_request(api, method, path, payload=None, token=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"content-type": "application/json"}
    if token:
        headers["X-CM-Editing-Token"] = token
    request = urllib.request.Request(f"{api}{path}", data=data, headers=headers, method=method)
    with _API_BROWSER.open(request, timeout=_STARTUP_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def _api_json(api, method, path, payload=None):
    """以另一個瀏覽器（`_API_BROWSER`）直接打 API 準備資料。寫入只接受持有編輯權的分頁（F23）：
    寫入時自己「取得 → 帶標頭送 → 釋放」，所以要在頁面取得編輯權**之前**做；取不到就照樣送、
    讓後端說原因。"""
    if method == "GET" or path.startswith(("/api/session", "/api/inspect")):
        return _api_request(api, method, path, payload)
    try:
        held = _api_request(api, "POST", "/api/session/lock")
    except urllib.error.HTTPError:
        return _api_request(api, method, path, payload)
    try:
        return _api_request(api, method, path, payload, held["token"])
    finally:
        _api_request(api, "DELETE", "/api/session/lock", {"token": held["token"]})


def _history_via_api(api, browse_root, contents: list) -> dict:
    """納管 `contents[0]`、再依序把每個後續內容以草稿→進版寫進歷史；回納管的條目。"""
    _api_json(api, "POST", "/api/session", {"name": _NAME, "email": _EMAIL, "role": "developer"})
    source = browse_root / "hist.yaml"
    source.write_text(contents[0], encoding="utf-8")
    entry = _api_json(api, "POST", "/api/configs", {"source_path": str(source), "format": "yaml"})
    for content in contents[1:]:
        pairs = [line.split(":") for line in content.strip().split("\n")]
        edits = {key: int(value) for key, value in pairs}
        _api_json(api, "POST", "/api/drafts", {"uid": entry["uid"], "edits": edits})
        _api_json(api, "POST", "/api/promote", {})
    return entry


def _open_history(page, uid: str, expect_entries: bool = True):
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.dblclick(f"[data-testid='tree-item-{uid}']")
    page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")
    page.get_by_role("button", name="歷史").click()
    page.wait_for_selector(f"[data-testid='history-{uid}']", state="visible")
    if expect_entries:  # 剛納管、沒改過的那一份，預設檢視是空的（見空狀態的規格）
        page.wait_for_selector("[data-testid^='history-entry-']")
    return page


def test_history_lists_each_change_as_a_behaviour_with_author_and_time(open_page, browse_root, api):
    # #25：每筆顯示行為描述（修改參數）、作者與時間；列表上不出現 cfg／revert／import 這些代號。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n", "count: 3\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    entries = page.eval_on_selector_all(
        "[data-testid^='history-entry-']",
        "els => els.map(e => ({kind: e.querySelector('.history-kind').textContent,"
        " author: e.querySelector('[data-testid=\"history-author\"]').textContent,"
        " time: e.querySelector('[data-testid=\"history-time\"]').textContent}))",
    )
    # 預設只看內容變更，納管那筆不列。
    assert [e["kind"] for e in entries] == ["修改參數", "修改參數"]
    assert all(e["author"] == _NAME and e["time"] for e in entries)
    text = page.inner_text("[data-testid='history-list']")
    assert not any(code in text for code in ("cfg", "revert", "import", "adopt", "meta"))


def test_history_filter_all_shows_onboarding_as_a_behaviour(open_page, browse_root, api):
    # #25：篩選器以行為描述呈現：「全部」列出納入管理那筆，仍不出現代號。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    page.click("[data-testid='history-filter'] button[data-filter='all']")
    page.wait_for_selector("text=納入管理")

    kinds = page.eval_on_selector_all(
        "[data-testid^='history-entry-'] .history-kind", "els => els.map(e => e.textContent)"
    )
    assert kinds == ["修改參數", "納入管理"]
    assert "import" not in page.inner_text("[data-testid='history-list']")


# ── 歷史列表寫出每一筆改了哪些參數（#560）─────────────────────────────────────
# 同一份 config 每次進版，紀錄的說明都是「修改參數（名稱@主機）」，要點進去才知道改了什麼
# （U42 預演）。
# 列表上照 §7.6 圖 13 寫出參數，比法和點進去後右邊的差異相同。


def _newest_entry_params(page):
    """最新那一筆的「改了…」那一行；沒有那一行回 None。"""
    return page.eval_on_selector(
        "[data-testid^='history-entry-']",
        "e => { const line = e.querySelector('[data-testid=\"history-params\"]');"
        " return line && line.textContent; }",
    )


def _nested_change_history(page_factory, api, browse_root):
    """將目標現況納入來源：一筆改了巢狀物件裡的值、清單裡的一格、名字含點的鍵。

    開這份的歷史、點那一筆，等右邊的差異出來。
    """
    entry = _history_via_api(
        api, browse_root, ["outer:\n  inner: 1\n  keep: 1\nw: [1, 2]\n'a.b': 1\n"]
    )
    pathlib.Path(entry["target"]).write_text(
        "outer:\n  inner: 2\n  keep: 1\nw: [1, 3]\n'a.b': 2\n", encoding="utf-8"
    )
    _api_json(api, "POST", f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})
    page = _open_history(page_factory(identity=_REMEMBERED), entry["uid"])
    page.click("[data-testid^='history-entry-']")
    page.wait_for_selector("[data-testid='history-diff-summary']")
    return page


def test_each_history_entry_names_the_parameter_it_changed(open_page, browse_root, api):
    entry = _history_via_api(
        api, browse_root, ["max_speed: 1\nretry_count: 3\n", "max_speed: 2\nretry_count: 3\n"]
    )
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    assert _newest_entry_params(page) == "改了 max_speed"


def test_a_history_entry_that_changed_many_parameters_names_three_and_counts_them_all(
    open_page, browse_root, api
):
    entry = _history_via_api(
        api, browse_root, ["a: 1\nb: 1\nc: 1\nd: 1\n", "a: 2\nb: 2\nc: 2\nd: 2\n"]
    )
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    assert _newest_entry_params(page) == "改了 a、b、c 等 4 個參數"


def test_the_parameters_named_in_the_list_are_the_ones_the_diff_marks_changed(
    open_page, browse_root, api
):
    page = _nested_change_history(open_page, api, browse_root)
    marked = page.eval_on_selector_all(
        "[data-testid='history-diff'] .diff-row:not([data-change='same']) .diff-name",
        "ns => ns.map(n => n.textContent)",
    )

    assert _newest_entry_params(page) == "改了 " + "、".join(marked)


def test_the_number_of_parameters_in_the_list_matches_the_diff_summary(
    open_page, browse_root, api
):
    page = _nested_change_history(open_page, api, browse_root)
    summary = page.inner_text("[data-testid='history-diff-summary']")
    named = _newest_entry_params(page) or ""

    assert len(named.removeprefix("改了 ").split("、")) == int(re.search(r"\d+", summary)[0])


# ── 「只看內容變更」的列表最後一列指向「全部」（#560）─────────────────────────────
# 預設篩選照 §7.6.1 不變；退回到納管時那一版要先切到「全部」，列表上要說得出來（U42 預演）。

_ONBOARDING_KIND = "[data-testid='history-list'] .history-kind:text-is('納入管理')"


def _content_only_history(page_factory, api, browse_root):
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n", "count: 3\n"])
    return _open_history(page_factory(identity=_REMEMBERED), entry["uid"])


def test_the_content_only_history_ends_with_a_way_to_show_everything(open_page, browse_root, api):
    page = _content_only_history(open_page, api, browse_root)

    last = page.eval_on_selector(
        "[data-testid='history-list']", "list => list.lastElementChild.dataset.testid"
    )
    assert last == "history-filter-note"


def test_the_show_all_button_presses_the_all_filter(open_page, browse_root, api):
    page = _content_only_history(open_page, api, browse_root)

    page.click("[data-testid='history-show-all']")

    pressed = "[data-testid='history-filter'] button[data-filter='all']"
    assert page.get_attribute(pressed, "aria-pressed") == "true"


def test_the_show_all_button_lists_the_onboarding_record(open_page, browse_root, api):
    page = _content_only_history(open_page, api, browse_root)

    page.click("[data-testid='history-show-all']")
    page.wait_for_selector(_ONBOARDING_KIND)

    kinds = page.eval_on_selector_all(
        "[data-testid^='history-entry-'] .history-kind", "els => els.map(e => e.textContent)"
    )
    assert kinds == ["修改參數", "修改參數", "納入管理"]


def test_the_show_all_button_leaves_no_note_behind(open_page, browse_root, api):
    page = _content_only_history(open_page, api, browse_root)

    page.click("[data-testid='history-show-all']")
    page.wait_for_selector(_ONBOARDING_KIND)

    assert page.query_selector("[data-testid='history-filter-note']") is None


def test_the_all_filter_has_no_show_all_note(open_page, browse_root, api):
    page = _content_only_history(open_page, api, browse_root)

    page.click("[data-testid='history-filter'] button[data-filter='all']")
    page.wait_for_selector(_ONBOARDING_KIND)

    assert page.query_selector("[data-testid='history-filter-note']") is None


def _entries(page) -> list:
    """目前列表上每一筆的 testid，最新在前。"""
    return page.eval_on_selector_all(
        "[data-testid^='history-entry-']", "els => els.map(e => e.dataset.testid)"
    )


def _select(page, testid: str, wait_for: str = "[data-testid='history-diff-summary']"):
    """點一筆、等它被選取，再等差異區的 `wait_for`——點下去時差異區就同步換成「載入中」，
    等到的一定是這一筆的內容。"""
    page.click(f"[data-testid='{testid}']")
    page.wait_for_selector(f"[data-testid='{testid}'][aria-selected='true']")
    page.wait_for_selector(wait_for)


def _diff_cells(page, path: str) -> tuple:
    row = f"[data-testid='diff-row-{path}']"
    return (
        page.get_attribute(row, "data-change"),
        page.inner_text(f"{row} [data-testid='diff-from']"),
        page.inner_text(f"{row} [data-testid='diff-to']"),
    )


def test_selecting_a_change_shows_what_that_change_did(open_page, browse_root, api):
    # #26；人工驗收 U25 的回歸（F10）：點一筆＝那一次改了什麼——count 從改之前的 1 變成 2，
    # 不是「那一版 → 目前」（那樣會是 2 → 3，看不出這一次做了什麼）；沒變的標相同。
    entry = _history_via_api(
        api, browse_root, ["count: 1\nspeed: 5\n", "count: 2\nspeed: 5\n", "count: 3\nspeed: 5\n"]
    )
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select(page, _entries(page)[-1])

    assert _diff_cells(page, "count") == ("changed", "1", "2")
    assert _diff_cells(page, "speed")[0] == "same"
    assert "改了 1 個參數" in page.inner_text("[data-testid='history-diff-summary']")


def test_the_newest_change_shows_its_own_change(open_page, browse_root, api):
    # 和目前比的話，最新那一筆永遠「沒有不同」——剛進版改了什麼，在歷史裡反而點不到（F10）。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n", "count: 3\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select(page, _entries(page)[0])

    assert _diff_cells(page, "count") == ("changed", "2", "3")
    # 前一筆（→2）就在列表上：不提示「前一筆被篩掉」。
    assert page.query_selector("[data-testid='history-hidden-preceding']") is None


def test_a_change_shows_the_same_before_and_after_under_either_filter(open_page, browse_root, api):
    # 「改之前」是這一筆寫入之前，和篩選無關：切到「全部」再點同一筆，前後值一樣。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n", "count: 3\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    older = _entries(page)[-1]
    _select(page, older)
    under_content = _diff_cells(page, "count")

    page.click("[data-testid='history-filter'] button[data-filter='all']")
    page.wait_for_selector("text=納入管理")
    _select(page, older)

    assert _diff_cells(page, "count") == under_content == ("changed", "1", "2")


def test_onboarding_says_there_is_no_earlier_version_but_can_still_be_reverted_to(
    open_page, browse_root, api
):
    # 納入管理是第一筆：沒有更早的版本可比，照實說；退回到這一版仍然可以（#27）。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select_first_version(page)

    assert "沒有更早的版本" in page.inner_text("[data-testid='history-diff-note']")
    assert page.is_visible("[data-testid='history-revert']")


def test_a_settings_change_says_no_parameter_value_changed(open_page, browse_root, api):
    # 調整設定（這裡是產生 schema）不改參數值：照實說，不讓人以為壞掉或什麼都沒做。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n"])
    _api_json(api, "POST", f"/api/configs/{entry['uid']}/schema")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    page.click("[data-testid='history-filter'] button[data-filter='all']")
    page.wait_for_selector("text=調整設定")

    _select(page, _entries(page)[0], "[data-testid='history-diff-note']")

    note = page.inner_text("[data-testid='history-diff-note']")
    assert "參數值沒變" in note and "schema" in note


def test_an_overwrite_record_says_the_source_did_not_change(open_page, browse_root, api):
    # 以來源覆蓋目標只留一筆空的「修改參數」：設定庫的內容沒變、目標被改回來源，
    # 被蓋掉的現場值沒有紀錄。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n"])
    pathlib.Path(entry["target"]).write_text("count: 9\n", encoding="utf-8")
    _api_json(api, "POST", f"/api/configs/{entry['uid']}/resolve", {"action": "overwrite"})
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select(page, _entries(page)[0], "[data-testid='history-diff-note']")

    note = page.inner_text("[data-testid='history-diff-note']")
    assert "設定庫的內容沒變" in note and "沒有紀錄" in note


def test_a_revert_is_listed_under_content_changes_so_the_values_chain_up(
    open_page, browse_root, api
):
    # F11（10/31 定案 E1）：1 → 2 → 3 → 退回到 2 → 4。退版確實改了內容，所以「只看內容變更」也列它
    # （顯示為「退回舊版本」）；→4 那一筆的「改之前」（2）和列表上下一筆（退回舊版本）的
    # 「改之後」（2）接得起來，不需要「前一筆被藏」的提示。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n", "count: 3\n"])
    content = _api_json(api, "GET", f"/api/configs/{entry['uid']}/history")
    _api_json(api, "POST", f"/api/configs/{entry['uid']}/revert", {"version": content[-1]["sha"]})
    _api_json(api, "POST", "/api/drafts", {"uid": entry["uid"], "edits": {"count": 4}})
    _api_json(api, "POST", "/api/promote", {})
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    entries = _entries(page)
    _select(page, entries[0])

    second = page.inner_text(f"[data-testid='{entries[1]}']")
    hidden = page.query_selector("[data-testid='history-hidden-preceding']")
    assert ("退回舊版本" in second, hidden) == (True, None)


def test_only_a_manual_type_is_not_a_change_and_leaves_nothing_to_revert(
    open_page, browse_root, api
):
    # 720 只是被人工指定成 double、內容沒變：兩邊都用從內容推斷的型別比，不出現 720 → 720.0 的
    # 假差異；退回這一版沒有東西可退（按鈕停用、原因寫在看得到的地方）。
    entry = _history_via_api(api, browse_root, ["height: 720\n"])
    specify = {"path": "height", "type": "float"}
    _api_json(api, "POST", f"/api/configs/{entry['uid']}/types", specify)
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"], expect_entries=False)

    _select_first_version(page)

    assert "沒有東西可退" in page.inner_text("[data-testid='history-revert-effect']")
    assert page.is_disabled("[data-testid='history-revert']")


def test_the_revert_effect_is_visible_and_the_confirmation_lists_each_change(
    open_page, browse_root, api
):
    # 退回會改什麼：差異區一行看得到的字說幾個參數，確認框逐項列「目前 → 退回後」（§7.1 原則 2）。
    entry = _history_via_api(api, browse_root, ["count: 1\nspeed: 5\n", "count: 3\nspeed: 5\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select_first_version(page)
    assert "1 個參數" in page.inner_text("[data-testid='history-revert-effect']")
    # 按鈕旁寫明退回＝回到這一筆完成後的內容，不是撤銷這一筆。
    assert "完成後" in page.inner_text(".revert-section .hint")

    page.click("[data-testid='history-revert']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    items = page.inner_text("[data-testid='confirm-items']")
    assert "count" in items and "目前 3" in items and "退回後 1" in items and "speed" not in items
    page.click("[data-testid='confirm-cancel']")


def test_a_read_only_viewer_also_sees_what_reverting_would_change(open_page, browse_root, api):
    # 「退回此版本」只在編輯中出現；退回會改什麼的那一行字不是——唯讀的人也看得到這一版和現在差多少。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 3\n"])
    holder = open_page(identity=_REMEMBERED)
    holder.wait_for_selector("[data-testid='promote-all']", state="visible")
    viewer = open_page(same_browser_as=holder)
    viewer.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    page = _open_history(viewer, entry["uid"])

    _select(page, _entries(page)[0], "[data-testid='history-revert-effect']")

    assert page.is_visible("[data-testid='history-revert-effect']")
    assert page.is_hidden("[data-testid='history-revert']")


def _adopt(api, entry, target_text: str) -> None:
    """目標在介面外被改成 `target_text`，再「將目標現況納入來源」——留一筆採納現場調整。"""
    pathlib.Path(entry["target"]).write_text(target_text, encoding="utf-8")
    _api_json(api, "POST", f"/api/configs/{entry['uid']}/resolve", {"action": "adopt"})


def test_a_number_turned_string_is_a_change_shown_with_both_types(open_page, browse_root, api):
    # 5 → "5"：顯示出來的字一樣，不比型別就看不出來（定案第 6 點③）；值後面標出型別。
    entry = _history_via_api(api, browse_root, ["count: 5\n"])
    _adopt(api, entry, 'count: "5"\n')
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select(page, _entries(page)[0])

    change, before, after = _diff_cells(page, "count")
    assert (change, "（int）" in before, "（string）" in after) == ("changed", True, True)


def test_an_integer_turned_decimal_is_a_change(open_page, browse_root, api):
    # 720 → 720.0：內容裡的型別真的變了（定案第 6 點②），照樣算改了。
    entry = _history_via_api(api, browse_root, ["height: 720\n"])
    _adopt(api, entry, "height: 720.0\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select(page, _entries(page)[0])

    assert _diff_cells(page, "height")[0] == "changed"


def test_an_untouched_list_element_stays_the_same_when_another_changes_type(
    open_page, browse_root, api
):
    # [1, 2] → [1, 2.5]：清單元素整條共用的型別變成小數，但第 0 格沒動——仍是相同，只改了 1 個。
    entry = _history_via_api(api, browse_root, ["w: [1, 2]\n"])
    _adopt(api, entry, "w: [1, 2.5]\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select(page, _entries(page)[0])

    assert (_diff_cells(page, "w[0]")[0], _diff_cells(page, "w[1]")[0]) == ("same", "changed")


def test_a_list_element_turned_decimal_is_a_change_and_leaves_something_to_revert(
    open_page, browse_root, api
):
    # [1, 2.5] → [1.0, 2.5]：第 0 格從整數變小數，是真的改了；退回納入管理那一版也就有東西可退。
    entry = _history_via_api(api, browse_root, ["w: [1, 2.5]\n"])
    _adopt(api, entry, "w: [1.0, 2.5]\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select(page, _entries(page)[0])
    assert _diff_cells(page, "w[0]")[0] == "changed"

    _select_first_version(page)

    assert page.is_enabled("[data-testid='history-revert']")


def test_the_confirmation_says_none_for_a_parameter_the_version_does_not_have(
    open_page, browse_root, api
):
    # 目前比納入管理那一版多一個參數：退回後那個參數就沒有了，確認框寫「（無）」。
    entry = _history_via_api(api, browse_root, ["count: 1\n"])
    _adopt(api, entry, "count: 1\nextra: 2\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select_first_version(page)

    page.click("[data-testid='history-revert']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    items = page.inner_text("[data-testid='confirm-items']")
    assert "extra" in items and "退回後 （無）" in items
    page.click("[data-testid='confirm-cancel']")


def test_an_unreadable_previous_version_shows_the_reason_and_is_not_called_the_first(
    open_page, browse_root, api, repo
):
    # 有人繞過工具把來源複本改壞並提交：之後那一筆算不出改了什麼——原樣說原因與下一步，不說成第一筆。
    entry = _history_via_api(api, browse_root, ["count: 1\n"])
    source = _api_json(api, "GET", f"/api/configs/{entry['uid']}")["source"]
    (repo / source).write_text("count: [1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", source], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=dev", "-c", "user.email=d@e.x", "commit", "-q",
         "-m", "手動改壞來源（不是本工具的紀錄）"],
        check=True,
    )
    _adopt(api, entry, "count: 7\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select(page, _entries(page)[0], "[data-testid='history-diff-note']")

    note = page.inner_text("[data-testid='history-diff-note']")
    assert ("前一版讀不到" in note, "下一步" in note, "第一筆" in note) == (True, True, False)


def test_switching_the_filter_clears_a_hint_written_for_the_old_filter(open_page, browse_root, api):
    # 「前一筆被篩掉」是照當時的篩選寫的：切到「全部」後那一筆就看得到了，差異區回到初始說明。
    # 被藏的那一筆用「調整設定」（meta）：10/31 定案 E1 之後退版算內容變更，不再是被藏的例子。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n"])
    _api_json(api, "POST", f"/api/configs/{entry['uid']}/attributes", {
        "name": entry["name"], "hostname": entry["hostname"],
        "groups": [], "description": "改過說明",
    })
    _api_json(api, "POST", "/api/drafts", {"uid": entry["uid"], "edits": {"count": 3}})
    _api_json(api, "POST", "/api/promote", {})
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select(page, _entries(page)[0], "[data-testid='history-hidden-preceding']")

    page.click("[data-testid='history-filter'] button[data-filter='all']")
    page.wait_for_selector("[data-testid='history-list'] .history-kind:text-is('調整設定')")

    assert page.query_selector("[data-testid='history-hidden-preceding']") is None


def test_returning_from_history_shows_the_parameter_table_again(open_page, browse_root, api):
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    page.get_by_role("button", name="返回欄位表").click()

    page.wait_for_selector(f"[data-testid='panel-{entry['uid']}']", state="visible")
    assert page.query_selector(f"[data-testid='history-{entry['uid']}']") is None


# ── 退版按鈕（#27）───────────────────────────────────────────────────────────
# 列出歷史 → 選版本 → 看差異 → 「退回此版本」→ 確認對話框 → 執行（§5.3 圖 7）。


def _select_first_version(page):
    """切到「全部」、點最舊那筆（納入管理＝第一版）、等差異出現。"""
    page.click("[data-testid='history-filter'] button[data-filter='all']")
    page.wait_for_selector("text=納入管理")
    oldest = page.eval_on_selector_all(
        "[data-testid^='history-entry-']", "els => els[els.length - 1].dataset.testid"
    )
    page.click(f"[data-testid='{oldest}']")
    page.wait_for_selector("[data-testid='history-revert']")


def test_reverting_from_history_puts_the_target_back_to_the_onboarded_version(
    open_page, browse_root, api
):
    # AC2／AC3：連續修改三次後可退回第一版，目標內容確實回到第一版；歷史多一筆「退回舊版本」。
    # 這一則退回的是納管那一版（「全部」裡最舊的一筆）；第一次修改那一版由下一則驗（#353 改名，
    # 兩種「第一版」分開命名、不互相代替）。
    versions = ["count: 1\n", "count: 2\n", "count: 3\n", "count: 4\n"]
    entry = _history_via_api(api, browse_root, versions)
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select_first_version(page)

    page.click("[data-testid='history-revert']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector("[data-testid='history-notice']:not([hidden])")
    assert pathlib.Path(entry["target"]).read_text(encoding="utf-8") == "count: 1\n"
    page.click("[data-testid='history-filter'] button[data-filter='all']")
    page.wait_for_selector("text=退回舊版本")
    assert "退回到版本" in page.inner_text("[data-testid='history-list']")


def test_reverting_from_history_puts_the_target_back_to_the_first_change(
    open_page, browse_root, api
):
    # v0.4.0 檢查點 1 的另一種「第一版」：U26「選第一次修改的版本退版」（#353）。預設的「只看內容
    # 變更」裡最舊的一筆就是第一次修改；退回後目標是那一次改完的樣子，三次修改都還在。
    versions = ["count: 1\n", "count: 2\n", "count: 3\n", "count: 4\n"]
    entry = _history_via_api(api, browse_root, versions)
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    oldest = page.eval_on_selector_all(
        "[data-testid^='history-entry-']", "els => els[els.length - 1].dataset.testid"
    )
    page.click(f"[data-testid='{oldest}']")
    page.wait_for_selector("[data-testid='history-revert']")

    page.click("[data-testid='history-revert']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector("[data-testid='history-notice']:not([hidden])")
    page.wait_for_selector("[data-testid^='history-entry-']:has-text('退回舊版本')")  # 列表已重讀

    changes = page.locator("[data-testid^='history-entry-']:has-text('修改參數')").count()
    written = pathlib.Path(entry["target"]).read_text(encoding="utf-8")
    assert (written, changes) == ("count: 2\n", 3)


def test_cancelling_the_revert_confirmation_changes_nothing(open_page, browse_root, api):
    # AC4：破壞性操作二次確認——取消什麼都不變（與捨棄變更共用同一個對話框）。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select_first_version(page)

    page.click("[data-testid='history-revert']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    assert "退回此版本" in page.inner_text("[data-testid='confirm-title']")
    page.click("[data-testid='confirm-cancel']")

    assert pathlib.Path(entry["target"]).read_text(encoding="utf-8") == "count: 2\n"
    assert page.query_selector("[data-testid='history-notice']:not([hidden])") is None


def test_reverting_while_a_draft_is_pending_shows_the_reason(open_page, browse_root, api):
    # 後端擋（409：草稿以退版前的來源為底）→ 原樣顯示原因與下一步，目標不動。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n"])
    _api_json(api, "POST", "/api/drafts", {"uid": entry["uid"], "edits": {"count": 9}})
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select_first_version(page)

    page.click("[data-testid='history-revert']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector("[data-testid='history-revert-error']")
    assert "草稿" in page.inner_text("[data-testid='history-revert-error']")
    assert pathlib.Path(entry["target"]).read_text(encoding="utf-8") == "count: 2\n"


def test_reverting_says_the_schema_goes_back_too_before_doing_it(open_page, browse_root, api):
    # #39 的定案：退版時 schema 跟著回到那一版。這會動到開發者設的限制，所以確認框先說、不悄悄發生。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n"])
    _api_json(api, "POST", f"/api/configs/{entry['uid']}/schema")
    _api_json(api, "POST", "/api/drafts", {"uid": entry["uid"], "edits": {"count": 3}})
    _api_json(api, "POST", "/api/promote", {})
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    # 最舊的那一筆內容變更（count: 2）是在產生 schema 之前——那一版當時還沒有 schema。
    # 最後一筆變更列；不用 :last-child：「只看內容變更」的列表最後是指向「全部」的那一列（#560）。
    page.locator("[data-testid='history-list'] li[data-testid^='history-entry-']").last.click()
    page.wait_for_selector("[data-testid='history-revert']")

    page.click("[data-testid='history-revert']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    assert "不再有 schema" in page.inner_text("[data-testid='confirm-body']")
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector("[data-testid='history-notice']:not([hidden])")
    assert "沒有 schema" in page.inner_text("[data-testid='history-notice']")
    assert _api_json(api, "GET", f"/api/configs/{entry['uid']}")["schema"] is None


def test_a_revert_that_leaves_the_schema_alone_does_not_mention_it(open_page, browse_root, api):
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n", "count: 3\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select_first_version(page)

    page.click("[data-testid='history-revert']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    assert "schema" not in page.inner_text("[data-testid='confirm-body']")
    page.click("[data-testid='confirm-cancel']")


# ── W5 差異檢視（#30）────────────────────────────────────────────────────────
# 只在偏離時出現：橫幅說明目標被介面外修改、沒有紀錄與作者；來源與目標以參數為單位並排。


def _drift(repo, source: str, target: str) -> None:
    """一筆條目：來源複本是 source、目標檔在介面外被改成 target → 偏離。"""
    _listing_with(repo, source)
    (repo / "deployed" / "p.yaml").write_text(target, encoding="utf-8")


def test_a_drifted_config_shows_a_neutral_banner_that_does_not_guess_the_cause(open_page, repo):
    # AC1（F36／#345 改，維護者 11/10 定的字句——規格變更，不是放寬）：偏離不一定是介面外修改，回滾
    # 沒能還原時也會偏離；橫幅只說內容不同、僅憑差異無法判定原因，不斷言未經介面或沒有紀錄與作者。
    _drift(repo, "count: 3\n", "count: 9\n")
    page = _open_panel(open_page())

    banner = page.inner_text("[data-testid='panel-mfz3k9q1'] [data-testid='drift-banner']")
    neutral = "目標內容與來源不同；僅憑差異無法判定原因，請比對兩邊及相關紀錄，再決定保留哪一邊。"
    assert (
        neutral in banner,
        "未經介面" in banner,
        "作者資訊" in banner,
    ) == (True, False, False)


def test_an_in_sync_config_has_no_drift_banner(open_page, repo):
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())

    assert page.query_selector("[data-testid='drift-banner']") is None


# ── 未部署的寫出修復（#306；後端 #29）─────────────────────────────────────────
# 目標檔案不在了：區塊說明是哪個路徑、給「寫出到目標」入口。偏離走上面的差異檢視，不走這裡。

_MISSING = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='missing-banner']"
_APPLY = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-apply']"


def _missing(repo, content: str = "count: 3\n"):
    """一筆納管的 config，目標檔案被拿走 → 未部署。回目標路徑。"""
    target = _listing_many(repo, {"p": content})["p"]
    target.chmod(0o640)
    target.unlink()
    return target


def _open_missing(open_page):
    page = _enter_identity(open_page())
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    return page


def test_a_missing_config_says_where_the_file_should_be_and_offers_to_write_it(open_page, repo):
    target = _missing(repo)
    page = _open_missing(open_page)

    banner = page.inner_text(_MISSING)

    assert "未部署" in banner and str(target) in banner
    assert "不會多一筆變更紀錄" in banner  # 按之前就知道這個動作不留紀錄
    assert page.inner_text(_APPLY) == "寫出到目標"


def test_writing_out_restores_the_target_and_leaves_the_repo_alone(open_page, repo):
    target = _missing(repo, "count: 3\nname: amr\n")
    _commit_listing(repo)
    before = _git_log(repo, 1)
    page = _open_missing(open_page)

    page.click(_APPLY)

    page.wait_for_selector("[data-testid='promote-done']:not([hidden])")
    assert target.read_text(encoding="utf-8") == "count: 3\nname: amr\n"
    assert oct(target.stat().st_mode & 0o777) == "0o644"  # 清單記下的權限，不是被刪前碰巧的那個
    said = page.inner_text("[data-testid='promote-done']")
    assert str(target) in said and "沒有變更紀錄" in said
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] [data-state='in_sync']")
    page.wait_for_selector(f"[data-testid='panel-status-{_PARAM_UID}']:has-text('一致')")
    assert page.query_selector(_MISSING) is None  # 修好了，入口跟著消失
    assert _git_log(repo, 1) == before  # 設定庫不變、不留紀錄


def test_in_sync_and_drifted_configs_have_no_write_out_entry(open_page, repo):
    # 偏離時目標「在、但不一樣」：那要人判斷哪一邊對（差異檢視的三個處置），不是一鍵蓋掉。
    targets = _listing_many(repo, {"p": "count: 3\n", "q": "count: 5\n"})
    targets["q"].write_text("count: 9\n", encoding="utf-8")
    page = _enter_identity(open_page())
    for uid in (_PARAM_UID, _SECOND_UID):
        page.dblclick(f"[data-testid='tree-item-{uid}']")
        page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")

    assert page.query_selector("[data-testid='panel-apply']") is None
    assert page.query_selector("[data-testid='missing-banner']") is None
    assert page.is_visible(f"[data-testid='panel-{_SECOND_UID}'] [data-testid='drift-banner']")


def test_the_write_out_entry_is_absent_while_read_only(open_page, repo):
    _missing(repo)
    holder = _enter_identity(open_page())
    holder.wait_for_selector("[data-testid='promote-all']", state="visible")
    viewer = open_page(same_browser_as=holder)
    viewer.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    viewer.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    viewer.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")

    assert "未部署" in viewer.inner_text(_MISSING)  # 說明看得到
    assert viewer.is_hidden(_APPLY)  # 會寫入的入口不出現


def test_writing_out_is_refused_when_the_target_has_appeared_meanwhile(open_page, repo):
    # 畫面上還寫著未部署，但這段時間有人把檔案放回去了（內容還不一樣）：不能照舊按一下就蓋掉——
    # 那等於不留紀錄地覆蓋現場的內容。先重新比對，狀態變了就不寫、說明原因、顯示現況。
    target = _missing(repo)
    page = _open_missing(open_page)
    target.write_text("count: 9\n", encoding="utf-8")

    page.click(_APPLY)

    error = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='apply-error']"
    page.wait_for_selector(error, state="visible")
    assert "目標檔案已經存在" in page.inner_text(error)
    assert "下一步：" in page.inner_text(error)
    assert target.read_text(encoding="utf-8") == "count: 9\n"  # 沒被蓋掉
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] [data-state='drift']")


def test_the_backend_refuses_even_when_the_page_still_believes_the_target_is_missing(
    open_page, repo
):
    # 頁面的重新比對不是防線：比對之後、寫出之前目標才出現（這裡讓比對拿到舊的答案來演），
    # 真的服務仍然拒絕、檔案沒被蓋掉，原因顯示在畫面上。
    target = _missing(repo)
    page = _open_missing(open_page)
    stale = page.evaluate("apiFetch(`${API_BASE}/api/configs`).then((r) => r.text())")
    target.write_text("count: 9\n", encoding="utf-8")
    page.route(
        "**/api/configs",
        lambda route: route.fulfill(status=200, content_type="application/json", body=stale),
    )

    page.click(_APPLY)

    error = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='apply-error']"
    page.wait_for_selector(error, state="visible")
    said = page.inner_text(error)
    assert "目標檔案已經存在" in said and "以來源覆蓋目標" in said
    assert target.read_text(encoding="utf-8") == "count: 9\n"
    assert page.is_hidden("[data-testid='promote-done']")


def test_a_refused_write_out_shows_the_backend_reason(open_page, repo):
    _missing(repo)
    page = _open_missing(open_page)
    page.route(
        "**/apply",
        lambda route: route.fulfill(
            status=500, content_type="application/json",
            body=json.dumps({"detail": "目標目錄不可寫入。下一步：檢查 /srv 的權限"}),
        ),
    )

    page.click(_APPLY)

    error = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='apply-error']"
    page.wait_for_selector(error, state="visible")
    assert "目標目錄不可寫入。下一步：檢查 /srv 的權限" in page.inner_text(error)
    assert page.is_hidden("[data-testid='promote-done']")


def _write_out_and_press_again(open_page, repo):
    _missing(repo)
    page = _open_missing(open_page)
    held, release = _hold(page, "**/apply")

    page.click(_APPLY)
    page.wait_for_selector(f"{_APPLY}[aria-busy='true']")
    assert page.inner_text(_APPLY) == "寫出中…"
    page.evaluate("selector => document.querySelector(selector).click()", _APPLY)
    page.wait_for_timeout(200)
    wait_until_held(page, held)  # 數之前等到扣住（#499）；上面的固定等待留給誤送的第二次
    assert len(held) == 1

    release()
    page.wait_for_selector("[data-testid='promote-done']:not([hidden])")


def test_writing_out_shows_it_is_running_and_cannot_be_sent_twice(open_page, repo):
    _write_out_and_press_again(open_page, repo)


def test_writing_out_cannot_be_sent_twice_even_when_the_request_arrives_late(open_page, repo):
    _write_out_and_press_again(_sent_late(open_page, "POST", "/apply"), repo)


def test_an_unreachable_backend_while_writing_out_names_the_action(open_page, repo):
    target = _missing(repo)
    page = _open_missing(open_page)
    page.route("**/apply", lambda route: route.abort())

    page.click(_APPLY)

    error = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='apply-error']"
    page.wait_for_selector(error, state="visible")
    assert "「寫出到目標」送不出去" in page.inner_text(error)
    assert not target.exists()


def test_the_diff_view_compares_source_and_target_side_by_side_per_parameter(open_page, repo):
    # AC2／AC3／AC4：左來源、右目標，逐參數一列；沒變的標 same、改了的標 changed、目標多出的標
    # added——與 W4 歷史差異同一套 data-change 與顏色語言。
    _drift(repo, "count: 3\nspeed: 1.5\n", "count: 9\nspeed: 1.5\nextra: 1\n")
    page = _open_panel(open_page())

    page.click("[data-testid='panel-diff']")
    page.wait_for_selector("[data-testid='diff-mfz3k9q1']", state="visible")

    assert page.is_visible("[data-testid='diff-source']")
    assert page.is_visible("[data-testid='diff-target']")
    count = "[data-testid='diff-row-count']"
    assert page.get_attribute(count, "data-change") == "changed"
    assert page.inner_text(f"{count} [data-testid='diff-source-value']") == "3"
    assert page.inner_text(f"{count} [data-testid='diff-target-value']") == "9"
    assert page.get_attribute("[data-testid='diff-row-speed']", "data-change") == "same"
    assert page.get_attribute("[data-testid='diff-row-extra']", "data-change") == "added"
    assert "2 個參數不同" in page.inner_text("[data-testid='diff-summary']")
    assert page.is_visible("[data-testid='diff-mfz3k9q1'] [data-testid='drift-banner']")


def test_returning_from_the_diff_view_shows_the_parameter_table(open_page, repo):
    _drift(repo, "count: 3\n", "count: 9\n")
    page = _open_panel(open_page())
    page.click("[data-testid='panel-diff']")
    page.wait_for_selector("[data-testid='diff-mfz3k9q1']", state="visible")

    page.get_by_role("button", name="返回欄位表").click()

    page.wait_for_selector("[data-testid='panel-mfz3k9q1']", state="visible")
    assert page.query_selector("[data-testid='diff-mfz3k9q1']") is None


# ── W5 三種處置（#31）────────────────────────────────────────────────────────
# 偏離不自動處置：三個出口由人選、後果先說；覆蓋後回到一致、納入後來源更新且有採納紀錄、先納入
# 載成草稿並警告。目標放在白名單根底下、權限用目前 uid／gid（寫出要過得了白名單與 chown）。


def _drift_in_root(repo, source: str, target_text: str):
    """一筆條目（uid mfz3k9q1，目標在白名單根 targets/ 底下）；目標在介面外被改成 target_text。"""
    targets = _listing_many(repo, {"a": source})
    targets["a"].write_text(target_text, encoding="utf-8")
    return targets["a"]


def _adopt_and_confirm(page):
    """按「將目標現況納入來源」→ 等 W6 確認框 → 按確認（F13，10/31 定案 D1）。"""
    page.click("[data-testid='resolve-adopt']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")


def _open_diff(page):
    _open_panel(page)
    page.click("[data-testid='panel-diff']")
    page.wait_for_selector(f"[data-testid='diff-{_PARAM_UID}']", state="visible")
    return page


def test_the_three_outlets_state_their_consequences_before_being_pressed(open_page, repo):
    # A3：三個選項的後果在按下之前就說明清楚。
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())

    text = page.inner_text(".resolve-actions")
    assert "以來源覆蓋目標" in text and "捨棄現場修改" in text
    assert "將目標現況納入來源" in text and "含非法值會被拒" in text
    assert "先納入、待修正" in text and "進版前須改正" in text


def test_overwrite_from_the_diff_view_puts_the_source_back_and_returns_to_in_sync(open_page, repo):
    # AC1／AC5：以來源覆蓋目標（經確認）→ 目標回到來源、樹上狀態回到一致。
    target = _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())

    page.click("[data-testid='resolve-overwrite']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector("[data-testid='promote-done']", state="visible")
    assert target.read_text(encoding="utf-8") == "count: 3\n"
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] [data-state='in_sync']")


def test_adopt_from_the_diff_view_updates_the_source_and_records_an_adoption(open_page, repo):
    # AC2／AC5：將目標現況納入來源 → 來源複本更新、狀態一致、歷史多一筆「採納現場調整」。
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())

    _adopt_and_confirm(page)

    page.wait_for_selector("[data-testid='promote-done']", state="visible")
    assert (repo / "files" / "a.yaml").read_text(encoding="utf-8") == "count: 9\n"
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] [data-state='in_sync']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    page.get_by_role("button", name="歷史").click()
    page.wait_for_selector("[data-testid^='history-entry-']:has-text('採納現場調整')")


def test_adopting_an_invalid_target_is_refused_with_the_reason(open_page, repo):
    # AC2：含非法值則被拒並說明原因（行號＋建議＋改走先納入待修正）；來源不動。
    _drift_in_root(repo, "count: 3\n", "enabled: yes\ncount: 9\n")
    page = _open_diff(open_page())

    _adopt_and_confirm(page)

    page.wait_for_selector("[data-testid='resolve-error']", state="visible")
    text = page.inner_text("[data-testid='resolve-error']")
    assert "第 1 行" in text and "先納入、待修正" in text
    assert (repo / "files" / "a.yaml").read_text(encoding="utf-8") == "count: 3\n"


def test_adopt_draft_loads_the_target_as_a_draft_and_warns(open_page, repo):
    # AC3：先納入、待修正 → 目標現況成為草稿（樹上有標記、欄位表顯示現況值）、警告列出問題。
    _drift_in_root(repo, "count: 3\n", "enabled: yes\ncount: 9\n")
    page = _open_diff(open_page())

    page.click("[data-testid='resolve-adopt-draft']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector("[data-testid='adopt-draft-notice']", state="visible")
    assert "進版前須改正" in page.inner_text("[data-testid='adopt-draft-notice']")
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    assert page.input_value(_param_value("count")) == "9"
    assert (repo / "files" / "a.yaml").read_text(encoding="utf-8") == "count: 3\n"


# ── W5：目標現況解析不了時的先納入（#459）──────────────────────────────────────
# 解析不了就讀不出參數、欄位表沒有東西可以修：先納入在差異檢視被擋下、說原因，不能存成一份打不開
# 的草稿、再被說成來源複本壞了。確認框在按下之前就說解析不了的不會載入（修正要求 4）。

_UNPARSABLE_ON_SITE = "count: [1, 2\nb: 3\n"


def test_adopting_an_unparsable_target_as_a_draft_says_why_in_the_diff_view(open_page, repo):
    _drift_in_root(repo, "count: 3\n", _UNPARSABLE_ON_SITE)
    page = _open_diff(open_page())

    page.click("[data-testid='resolve-adopt-draft']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")
    # 修之前整塊換成讀不到內容的那一塊；兩種結局都等得到，紅在斷言、不是逾時。
    page.wait_for_selector(
        f"[data-testid='resolve-error']:visible, [data-testid='panel-error-{_PARAM_UID}']"
    )

    shown = page.locator("[data-testid='resolve-error']:visible")
    said = shown.inner_text() if shown.count() else ""
    body = page.inner_text("body")
    assert (
        "解析不了" in said,
        "expected ',' or ']'" in said,
        "讀不到這份 config 的內容" in body,
        "來源複本" in body,
        page.locator(_draft_dot(_PARAM_UID)).count(),
    ) == (True, True, False, False, 0)


def test_the_adopt_draft_confirmation_says_unparsable_content_is_not_loaded(open_page, repo):
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())

    page.click("[data-testid='resolve-adopt-draft']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    body = page.inner_text("[data-testid='confirm-body']")
    assert ("解析不了" in body, "不會載入" in body, "不要了可以捨棄這份草稿" in body) == (
        True,
        True,
        True,
    )


# ── W5：格式是 raw 的那一份偏離（#455）─────────────────────────────────────────
# raw 不解析，兩邊都沒有參數：差異檢視不能寫「0 個參數不同」（上面的橫幅正寫著不同），納入的確認框
# 也要說為什麼沒有逐項列出。後三則是護欄：別的格式的摘要、欄首與確認框的內文、項目逐字不變，
# 目標解析不了時照舊顯示原因。

_DIFF = f"[data-testid='diff-{_PARAM_UID}']"
_RAW_SOURCE = "a: [1\n"
_RAW_ON_SITE = "a: [1, 2\n"


def _open_raw_diff(open_page, repo) -> tuple:
    """一份 raw（內容是語法壞掉的 yaml，#447 的情境）在介面外被改過 → 打開差異檢視。
    回（頁面, 目標）。"""
    target = _drift_in_root(repo, _RAW_SOURCE, _RAW_ON_SITE)
    listing = repo / "config-list.toml"
    listing.write_text(
        listing.read_text(encoding="utf-8").replace('"yaml"', '"raw"'), encoding="utf-8"
    )
    page = _open_panel(open_page())
    # 標著「未驗證」＝真的是 raw；不是的話，後面的「沒有列」會因為別的原因成立。
    page.wait_for_selector(f"[data-testid='panel-unvalidated-{_PARAM_UID}']", state="visible")
    page.click("[data-testid='panel-diff']")
    page.wait_for_selector(_DIFF, state="visible")
    return page, target


def _said_in_the_diff(page, testid: str) -> str:
    """差異檢視裡那個元素的文字；沒有那個元素就是空字串——紅在斷言，不是等到逾時。"""
    return "\n".join(page.locator(f"{_DIFF} [data-testid='{testid}']").all_inner_texts())


def test_the_diff_view_of_a_raw_config_says_there_are_no_parameters_to_compare(open_page, repo):
    # 只看這一句：整塊裡有目標路徑，路徑帶著規格名稱（tmp_path）的「raw」，整塊找會空過。
    page, _ = _open_raw_diff(open_page, repo)

    said = _said_in_the_diff(page, "diff-summary")
    assert ("raw" in said, "不解析" in said, "沒有參數可以比對" in said) == (True, True, True)


def test_the_diff_view_of_a_raw_config_draws_no_count_list_or_headings(open_page, repo):
    page, _ = _open_raw_diff(open_page, repo)

    view = page.locator(_DIFF)
    assert (
        "個參數不同" in view.inner_text(),
        view.locator("[data-testid^='diff-row-']").count(),
        view.locator("[data-testid='diff-source'], [data-testid='diff-target']").count(),
        view.get_by_role("list").count(),
    ) == (False, 0, 0, 0)


def test_the_diff_view_of_a_raw_config_keeps_the_banner_and_the_three_outlets(open_page, repo):
    page, _ = _open_raw_diff(open_page, repo)

    assert [
        page.is_visible(f"{_DIFF} [data-testid='{name}']")
        for name in ("drift-banner", "resolve-overwrite", "resolve-adopt", "resolve-adopt-draft")
    ] == [True, True, True, True]


def test_adopting_a_raw_config_says_the_changes_cannot_be_listed(open_page, repo):
    page, _ = _open_raw_diff(open_page, repo)

    page.click("[data-testid='resolve-adopt']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    body = page.inner_text("[data-testid='confirm-body']")
    said = ("raw" in body, "不能逐項列出差異" in body, "整份目標內容" in body)
    kept = ("這份目前沒有未進版草稿。" in body, page.is_hidden("[data-testid='confirm-items']"))
    assert (said, kept) == ((True, True, True), (True, True))


def test_cancelling_the_raw_adopt_confirmation_changes_nothing(open_page, repo):
    page, target = _open_raw_diff(open_page, repo)
    posted = []

    def note(request):
        if request.url.endswith("/resolve"):
            posted.append(request.url)

    page.on("request", note)

    page.click("[data-testid='resolve-adopt']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-cancel']")
    page.wait_for_selector("[data-testid='confirm-dialog']:not([open])", state="attached")
    _rescan(page)  # 等一個來回：取消之後若還是送了，那一發這時已經記到

    source = (repo / "files" / "a.yaml").read_text(encoding="utf-8")
    assert (posted, source, target.read_text(encoding="utf-8")) == ([], _RAW_SOURCE, _RAW_ON_SITE)
    assert page.is_hidden("[data-testid='promote-done']")


def test_adopting_a_raw_config_takes_the_whole_target_into_the_source(open_page, repo):
    page, target = _open_raw_diff(open_page, repo)

    _adopt_and_confirm(page)

    page.wait_for_selector("[data-testid='promote-done']", state="visible")
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] [data-state='in_sync']")
    source = (repo / "files" / "a.yaml").read_text(encoding="utf-8")
    assert (source, target.read_text(encoding="utf-8")) == (_RAW_ON_SITE, _RAW_ON_SITE)


def test_the_diff_view_of_a_parsed_config_keeps_its_summary_and_headings(open_page, repo):
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())

    assert [
        _said_in_the_diff(page, name) for name in ("diff-summary", "diff-source", "diff-target")
    ] == [
        "1 個參數不同（左邊是 repo 的來源，右邊是目標的磁碟現況）",
        "repo（唯一真實來源）",
        "target（磁碟現況）",
    ]


def test_the_adopt_confirmation_of_a_parsed_config_keeps_its_words(open_page, repo):
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())

    page.click("[data-testid='resolve-adopt']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    assert (
        page.inner_text("[data-testid='confirm-body']"),
        page.inner_text("[data-testid='confirm-items']"),
    ) == (
        "設定庫的來源會被改成目標現況：repo 會多一筆「採納現場調整」紀錄、作者是你；"
        "目標檔本身不變。這份目前沒有未進版草稿。",
        "count：來源 3 → 現況 9",
    )


def test_a_target_that_cannot_be_parsed_keeps_its_reason_in_the_diff_view(open_page, repo):
    _drift_in_root(repo, "count: 3\n", "a: [1\n")
    page = _open_diff(open_page())

    reason = _said_in_the_diff(page, "diff-target-error")
    assert (
        "目標現況無法比對。" in reason,
        "目標現況讀不到或解析不了" in reason,
        _said_in_the_diff(page, "diff-summary"),
    ) == (True, True, "")


# ── W5：目標現況解析不了時的納入確認框（#456）──────────────────────────────────
# 語法壞掉、不是 UTF-8 的目標沒有值可以比：確認框不能把來源的每個參數列成「現況 （無）」
# （像是現場刪光了），改說列不出來與原因。後五則是護欄：後端擋下、取消、解析得了的與 raw 的
# 確認框、另外兩個處置的確認框。

_BROKEN_ON_SITE = "count: [1, 2\n"
_OPEN_CONFIRM = "[data-testid='confirm-dialog'][open]"
_CLOSED_CONFIRM = "[data-testid='confirm-dialog']:not([open])"


def _asked(page, outlet: str) -> dict:
    """按下那個處置 → 確認框的內文、警告段、項目；沒顯示的那一段是空字串。"""
    page.click(f"[data-testid='{outlet}']")
    page.wait_for_selector(_OPEN_CONFIRM)
    shown = {}
    for name in ("body", "warning", "items"):
        part = page.locator(f"[data-testid='confirm-{name}']")
        shown[name] = part.inner_text() if part.is_visible() else ""
    return shown


def _cancel_the_confirmation(page) -> None:
    page.click("[data-testid='confirm-cancel']")
    page.wait_for_selector(_CLOSED_CONFIRM, state="attached")


def _reason_in_the_diff(page) -> str:
    return page.inner_text(f"{_DIFF} [data-testid='diff-target-error'] pre")


def test_adopting_an_unparsable_target_does_not_list_the_parameters_as_missing(open_page, repo):
    _drift_in_root(repo, "count: 3\n", _BROKEN_ON_SITE)
    page = _open_diff(open_page())

    asked = _asked(page, "resolve-adopt")

    assert (asked["items"], "（無）" in asked["body"] + asked["warning"]) == ("", False)


def test_adopting_an_unparsable_target_gives_the_same_reason_as_the_diff_view(open_page, repo):
    # 原因裡有解析器的「<stream end>」：整句照字面顯示，不會被當成 HTML 吃掉。
    _drift_in_root(repo, "count: 3\n", _BROKEN_ON_SITE)
    page = _open_diff(open_page())
    reason = _reason_in_the_diff(page)

    warning = _asked(page, "resolve-adopt")["warning"]

    assert (
        "讀不到或解析不了" in reason and "<stream end>" in reason,  # 空的原因不算
        "無法列出差異" in warning,
        reason in warning,
    ) == (True, True, True)


def test_adopting_an_unparsable_target_says_it_only_comes_in_after_validation(open_page, repo):
    # 只說一直成立的：不說一定會被拒絕（到按確認之間目標可能被修好），也不建議改走先納入。
    _drift_in_root(repo, "count: 3\n", _BROKEN_ON_SITE)
    page = _open_diff(open_page())

    asked = _asked(page, "resolve-adopt")

    body = asked["body"]
    said = (
        "內容要通過後端的驗證才收得進來" in body,
        "沒通過就不納入，來源不變" in body,
        "收進來的話，設定庫的來源會被改成目標現況" in body,
        "這份目前沒有未進版草稿。" in body,
    )
    unwanted = [word for word in ("拒絕", "先納入") if word in body + asked["warning"]]
    assert (said, unwanted) == ((True, True, True, True), [])


def test_adopting_a_target_that_is_not_utf8_gives_the_reason_not_missing_values(open_page, repo):
    target = _drift_in_root(repo, "count: 3\n", "")
    target.write_bytes(b"count: \xff\xfe\n")
    page = _open_diff(open_page())
    reason = _reason_in_the_diff(page)

    asked = _asked(page, "resolve-adopt")

    # 原因帶第一個解不開的位元組在哪一行、哪一欄（#516）。
    # 先前比的是 Python 的「'utf-8' codec」。
    located = ("（第 1 行）" in reason, re.search(r"欄 8(?!\d)", reason) is not None)
    assert (located, asked["items"], reason in asked["warning"]) == ((True, True), "", True)


def test_confirming_the_adoption_of_an_unparsable_target_is_refused_and_keeps_the_source(
    open_page, repo
):
    target = _drift_in_root(repo, "count: 3\n", _BROKEN_ON_SITE)
    page = _open_diff(open_page())

    _adopt_and_confirm(page)

    page.wait_for_selector("[data-testid='resolve-error']", state="visible")
    error = page.inner_text("[data-testid='resolve-error']")
    source = (repo / "files" / "a.yaml").read_text(encoding="utf-8")
    assert (
        "沒通過驗證" in error and "語法錯誤" in error,
        page.is_hidden("[data-testid='promote-done']"),
        (source, target.read_text(encoding="utf-8")),
    ) == (True, True, ("count: 3\n", _BROKEN_ON_SITE))


def test_cancelling_the_adoption_of_an_unparsable_target_changes_nothing(open_page, repo):
    target = _drift_in_root(repo, "count: 3\n", _BROKEN_ON_SITE)
    page = _open_diff(open_page())
    posted = []

    def note(request):
        if request.url.endswith("/resolve"):
            posted.append(request.url)

    page.on("request", note)

    _asked(page, "resolve-adopt")
    _cancel_the_confirmation(page)
    _rescan(page)  # 等一個來回：取消之後若還是送了，那一發這時已經記到

    source = (repo / "files" / "a.yaml").read_text(encoding="utf-8")
    assert (posted, source, target.read_text(encoding="utf-8")) == (
        [], "count: 3\n", _BROKEN_ON_SITE,
    )
    assert page.is_hidden("[data-testid='promote-done']")


def test_the_adopt_confirmation_of_a_parsed_config_shows_no_warning(open_page, repo):
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())

    assert _asked(page, "resolve-adopt")["warning"] == ""


def test_the_adopt_confirmation_of_a_raw_config_keeps_its_words(open_page, repo):
    page, _ = _open_raw_diff(open_page, repo)

    assert _asked(page, "resolve-adopt") == {
        "body": "設定庫的來源會被改成目標現況：repo 會多一筆「採納現場調整」紀錄、作者是你；"
        "目標檔本身不變。這份是 raw：系統不解析內容，不能逐項列出差異；會把整份目標內容收進來。"
        "這份目前沒有未進版草稿。",
        "warning": "",
        "items": "",
    }


def test_the_other_two_outlets_keep_their_words_for_an_unparsable_target(open_page, repo):
    # 先開過納入的確認框再取消：它的警告段不能留在接著開的確認框裡。
    _drift_in_root(repo, "count: 3\n", _BROKEN_ON_SITE)
    page = _open_diff(open_page())
    _asked(page, "resolve-adopt")
    _cancel_the_confirmation(page)

    asked = []
    for outlet in ("resolve-overwrite", "resolve-adopt-draft"):
        asked.append(_asked(page, outlet))
        _cancel_the_confirmation(page)

    quiet = {"warning": "", "items": ""}
    assert asked == [
        {
            "body": "目標檔案會被 repo 的來源覆蓋，現場的修改全部丟掉，無法復原；"
            "會記一筆變更紀錄。",
            **quiet,
        },
        # 先納入那一格：#459 修正要求 4 在中間加了「解析不了的不會載入」那一句。
        {
            "body": "目標現況會載入為這份 config 的草稿（覆蓋既有草稿），非法值以警告標示，"
            "進版前須改正。內容解析不了的（語法壞掉；yaml、toml、ini 有重複的 key）不會載入，"
            "會說原因。來源與目標都先不動；不要了可以捨棄這份草稿。",
            **quiet,
        },
    ]


# ── W5：格式是 raw 的那一份，處置的說明、先納入與返回鈕（#461）─────────────────────
# raw 不經任何檢查，區塊沒有欄位表、沒有「儲存」：處置的字不能說會驗證、可以修正、可以儲存（§3.4
# 「使用者看得到自己放棄了什麼，而不是以為有在把關」）。只看 `.why`：按鈕本身的字「先納入、待修正」
# 就有「修正」。前四則修之前紅；後五則是護欄——raw 的草稿進得了版、工具列捨棄得掉（新字的依據；
# 區塊裡只捨棄這一份的按鈕是 #465 補的，見下一節），別的格式的字逐字不變。「別的格式」用的是頂層是
# 物件的內容（`count: 3`）；最後兩則也當 #465 的新護欄：頂層是物件時，先納入的確認框與沒有問題時的
# 提示逐字不變。

_NOT_PROMISED = ("完整驗證", "非法值", "修正", "改正")


def _why(page, outlet: str) -> str:
    """差異檢視裡那個處置按鈕底下的說明；沒有就是空字串——紅在斷言，不是等到逾時。"""
    option = f"{_DIFF} .resolve-option:has([data-testid='{outlet}']) .why"
    return "\n".join(page.locator(option).all_inner_texts())


def _adopt_as_a_draft(page) -> str:
    """按「先納入、待修正」並確認 → 等 `adopt-draft-notice` → 回它的字。"""
    page.click("[data-testid='resolve-adopt-draft']")
    page.wait_for_selector(_OPEN_CONFIRM)
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector("[data-testid='adopt-draft-notice']", state="visible")
    return page.inner_text("[data-testid='adopt-draft-notice']")


def test_the_outlets_of_a_raw_config_do_not_promise_validation_or_fixing(open_page, repo):
    page, _ = _open_raw_diff(open_page, repo)

    said = [
        (*(word in why for word in _NOT_PROMISED), "raw" in why)
        for why in (_why(page, "resolve-adopt"), _why(page, "resolve-adopt-draft"))
    ]
    assert said == [(False, False, False, False, True)] * 2


def test_adopting_a_raw_config_as_a_draft_does_not_ask_for_saving(open_page, repo):
    page, target = _open_raw_diff(open_page, repo)

    notice = _adopt_as_a_draft(page)

    source = (repo / "files" / "a.yaml").read_text(encoding="utf-8")
    assert (
        ("儲存" in notice, "沒有發現問題" in notice),
        ("raw" in notice, "進版" in notice, "捨棄變更" in notice),
        page.is_visible(_draft_dot(_PARAM_UID)),
        source,
        target.read_text(encoding="utf-8"),
    ) == ((False, False), (True, True, True), True, _RAW_SOURCE, _RAW_ON_SITE)


def test_the_adopt_draft_confirmation_of_a_raw_config_says_it_cannot_be_fixed_here(
    open_page, repo
):
    page, _ = _open_raw_diff(open_page, repo)

    body = _asked(page, "resolve-adopt-draft")["body"]
    assert (
        ("非法值" in body, "改正" in body, "可以捨棄這份草稿" in body, "解析不了" in body),
        ("raw" in body, "進版" in body, "捨棄變更" in body, "全部" in body),
        ("覆蓋既有草稿" in body, "來源與目標都先不動" in body),
    ) == ((False, False, False, False), (True, True, True, True), (True, True))


def test_the_diff_view_of_a_raw_config_does_not_go_back_to_a_table(open_page, repo):
    page, _ = _open_raw_diff(open_page, repo)

    back = _said_in_the_diff(page, "diff-back")
    page.click(f"{_DIFF} [data-testid='diff-back']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    returned = page.is_visible("[data-testid='panel-unstructured']")
    assert ("欄位表" in back, "返回" in back, returned) == (False, True, True)


def test_a_raw_draft_adopted_from_the_target_is_promoted_whole(open_page, repo):
    page, target = _open_raw_diff(open_page, repo)
    _adopt_as_a_draft(page)

    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")

    source = (repo / "files" / "a.yaml").read_text(encoding="utf-8")
    assert (source, target.read_text(encoding="utf-8")) == (_RAW_ON_SITE, _RAW_ON_SITE)


def test_a_raw_draft_can_also_be_discarded_from_the_toolbar(open_page, repo):
    # 工具列的「捨棄變更」清得掉（清的是全部草稿）。#461 時區塊沒有只捨棄這一份的按鈕，這一則原名
    # `..._can_only_be_discarded_from_the_toolbar`、另斷言區塊裡 `panel-discard` 有 0 個；#465 補了
    # 那顆按鈕（需求檔 §7.4.3「全域或單一 config」），區塊裡有 1 個改由
    # `test_discarding_a_raw_config_alone_leaves_the_other_draft` 斷言，這一則只留工具列那一半。
    page, _ = _open_raw_diff(open_page, repo)
    _adopt_as_a_draft(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")

    page.click("[data-testid='discard-all']")
    page.wait_for_selector(_OPEN_CONFIRM)
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="detached")

    assert page.query_selector(_draft_dot(_PARAM_UID)) is None


def test_the_resolve_texts_of_a_parsed_config_keep_their_words(open_page, repo):
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())

    assert [
        _said_in_the_diff(page, "diff-back"),
        _why(page, "resolve-adopt"),
        _why(page, "resolve-adopt-draft"),
    ] == [
        "返回欄位表",
        "現場改動是有效的調整：走完整驗證後成為來源、記一筆採納紀錄；含非法值會被拒。",
        "現場改動含非法值但不該丟：載入草稿供修正，進版前須改正；來源與目標都先不動。",
    ]


def test_the_adopt_draft_confirmation_of_a_parsed_config_keeps_its_words(open_page, repo):
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())

    assert _asked(page, "resolve-adopt-draft") == {
        "body": "目標現況會載入為這份 config 的草稿（覆蓋既有草稿），非法值以警告標示，"
        "進版前須改正。內容解析不了的（語法壞掉；yaml、toml、ini 有重複的 key）不會載入，"
        "會說原因。來源與目標都先不動；不要了可以捨棄這份草稿。",
        "warning": "",
        "items": "",
    }


def test_adopting_a_parsed_config_without_problems_as_a_draft_keeps_its_notice(
    open_page, repo
):
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())

    notice = _adopt_as_a_draft(page)

    assert notice == "目標現況已載入為草稿，沒有發現問題；儲存或進版即可。"


# ── W5：頂層不是物件的先納入、只捨棄這一份（#465）────────────────────────────────
# 來源整份是一個陣列或單一值（yaml／json）時，區塊沒有欄位表、頁面上改不了：先納入有錯不載入、
# 在差異檢視說原因；載入之後的提示與兩個錯誤區不叫人「儲存」，說出改不了、進版會不會被擋、
# 可以只捨棄這一份；按鈕說明、確認框、返回鈕不說做不到的事。沒有欄位表的區塊（這種內容與 raw）
# 有草稿時，區塊裡有只捨棄這一份的「捨棄變更」。前面幾則修之前紅，紅在斷言（按鈕先數、兩種結局
# 都等得到）；最後幾則是護欄——這種內容進得了版、頂層是物件的照舊。頂層是物件時先納入的確認框與
# 沒有問題時的提示逐字不變，由上面 #461 的最後兩則看（同一個情境：`count: 3` → `count: 9`，
# 逐字比 main 2e7275c 的字）。

_LIST_SOURCE = "- a\n- b\n"
_LIST_CLEAN = "- a\n- c\n"  # 沒有第 1 層的問題
_PANEL_DISCARD = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-discard']"


def _list_drift(repo, target_text: str, rules: str = ""):
    """一份 yaml 陣列（uid mfz3k9q1，目標在白名單根 targets/ 底下）在介面外被改成 target_text；給了
    rules 就替它寫規則檔。回目標路徑。"""
    target = _drift_in_root(repo, _LIST_SOURCE, target_text)
    if rules:
        (repo / ".rules").mkdir(exist_ok=True)
        (repo / ".rules" / f"{_PARAM_UID}.toml").write_text(rules, encoding="utf-8")
    return target


def _offered(page) -> tuple:
    """區塊裡只捨棄這一份的「捨棄變更」：(個數, 看不看得到)。沒有就是 (0, False)，不等。"""
    found = page.locator(_PANEL_DISCARD)
    count = found.count()
    return count, count == 1 and found.is_visible()


def _discard_this_one_alone(page, api) -> tuple:
    """按區塊裡的「捨棄變更」並確認，等它看不到（重開區塊沒有被等），回 (按之前的 `_offered`, 剩下
    的草稿 uid)。按鈕不是剛好一個、看得到就不按——紅在斷言，不是按一顆藏起來的按鈕等到逾時。"""
    offered = _offered(page)
    if offered == (1, True):
        page.click(_PANEL_DISCARD)
        page.wait_for_selector(_OPEN_CONFIRM)
        page.click("[data-testid='confirm-ok']")
        page.wait_for_selector(_PANEL_DISCARD, state="hidden")
    return offered, [draft["uid"] for draft in _api_json(api, "GET", "/api/drafts")["drafts"]]


def _adopt_the_first_of_two(page) -> None:
    """兩份（a 偏離、b 一致）：b 經頁面存成草稿，a 打開差異檢視先納入。"""
    _save_draft_for(page, _SECOND_UID, "count", "4")
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-diff']")
    page.wait_for_selector(_DIFF, state="visible")
    _adopt_as_a_draft(page)


def test_adopting_a_top_level_list_with_an_error_as_a_draft_says_why_in_the_diff_view(
    open_page, repo
):
    _list_drift(repo, "- a \n- b\n")  # 第 1 行結尾一個空白
    page = _open_diff(open_page())

    page.click("[data-testid='resolve-adopt-draft']")
    page.wait_for_selector(_OPEN_CONFIRM)
    page.click("[data-testid='confirm-ok']")
    # 修之前出現的是先納入的提示；兩種結局都等得到，紅在斷言、不是逾時。
    page.wait_for_selector(
        "[data-testid='resolve-error']:visible, [data-testid='adopt-draft-notice']"
    )

    shown = page.locator("[data-testid='resolve-error']:visible")
    said = shown.inner_text() if shown.count() else ""
    assert (
        "結尾有多餘的空白" in said,
        "改不了" in said,
        page.locator(_draft_dot(_PARAM_UID)).count(),
    ) == (True, True, 0)


def test_adopting_a_clean_top_level_list_as_a_draft_does_not_ask_for_saving(open_page, repo):
    _list_drift(repo, _LIST_CLEAN)
    page = _open_diff(open_page())

    notice = _adopt_as_a_draft(page)

    assert (
        "儲存" in notice,
        "頁面上改不了" in notice,
        "進版不會被擋" in notice,
        "只捨棄這一份" in notice,
    ) == (False, True, True, True)


def test_adopting_a_top_level_list_with_only_warnings_does_not_say_promotion_is_blocked(
    open_page, repo
):
    # `1.10` 是不帶 `rule` 的警告，進版不擋；後端那一條的字照舊列出。
    _list_drift(repo, "- 1.10\n- b\n")
    page = _open_diff(open_page())

    notice = _adopt_as_a_draft(page)

    assert (
        "整批進版會被擋" in notice,
        "頁面上改不了" in notice,
        "進版不會被擋" in notice,
        "只捨棄這一份" in notice,
        "尾隨零的小數" in notice,
    ) == (False, True, True, True, True)


def test_adopting_a_top_level_list_that_breaks_a_rule_says_it_can_only_be_discarded(
    open_page, repo
):
    # 規則用到的欄位陣列裡沒有（`_absent()` 那一種）：照載，但頁面上填不了理由、進版會被擋。
    _list_drift(repo, _LIST_CLEAN, _LO_BELOW_HI)
    page = _open_diff(open_page())

    notice = _adopt_as_a_draft(page)

    assert (
        "儲存" in notice,
        "頁面上改不了" in notice,
        "填不了理由" in notice,
        "擋住整批進版" in notice,
        "只捨棄這一份" in notice,
    ) == (False, True, True, True, True)


def test_refusing_to_adopt_a_top_level_list_for_a_rule_does_not_ask_for_saving(open_page, repo):
    _list_drift(repo, _LIST_CLEAN, _LO_BELOW_HI)
    page = _open_diff(open_page())

    _adopt_and_confirm(page)

    page.wait_for_selector("[data-testid='resolve-error']", state="visible")
    said = page.inner_text("[data-testid='resolve-error']")
    assert ("儲存" in said, "lo-below-hi" in said) == (False, True)


def _promote_a_list_breaking_a_rule(open_page, repo, close_first: bool) -> str:
    """一份陣列違反規則、先納入（照載），再按工具列的「進版」（只有自己的草稿，不經確認框）→
    `promote-error` 的字。`close_first` 時先把區塊關掉。"""
    _list_drift(repo, _LIST_CLEAN, _LO_BELOW_HI)
    page = _open_diff(open_page())
    _adopt_as_a_draft(page)
    if close_first:
        page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-close']")
        page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="detached")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-error']", state="visible")
    return page.inner_text("[data-testid='promote-error']")


def test_promoting_a_top_level_list_held_back_by_a_rule_does_not_ask_for_saving(open_page, repo):
    said = _promote_a_list_breaking_a_rule(open_page, repo, close_first=False)

    assert ("儲存" in said, "lo-below-hi" in said) == (False, True)


def test_promoting_a_top_level_list_with_its_panel_closed_does_not_ask_for_saving(
    open_page, repo
):
    said = _promote_a_list_breaking_a_rule(open_page, repo, close_first=True)

    assert ("儲存" in said, "lo-below-hi" in said) == (False, True)


def test_a_top_level_list_adopted_as_a_draft_can_be_discarded_alone(open_page, repo):
    _list_drift(repo, _LIST_CLEAN)
    page = _open_diff(open_page())

    _adopt_as_a_draft(page)

    assert _offered(page) == (1, True)


def test_a_single_json_value_adopted_as_a_draft_can_be_discarded_alone(open_page, repo):
    # 草稿的值是 0（假值）：有沒有草稿看草稿清單，不看 `draft_values`。
    _listing_with(repo, "1", fmt="json")
    (repo / "deployed" / "p.json").write_text("0", encoding="utf-8")
    page = _open_diff(open_page())

    _adopt_as_a_draft(page)

    assert _offered(page) == (1, True)


def test_the_discard_button_of_a_top_level_list_follows_the_drafts_after_a_reload(
    open_page, repo
):
    # 開頁時草稿清單沒有被等：區塊可能比草稿清單先回來，按鈕要跟著草稿清單出現。把重新整理之後的
    # 草稿清單扣住，等區塊開好才放行——固定「區塊先回來」這個順序，不靠機器快慢。
    _list_drift(repo, _LIST_CLEAN)
    page = _open_diff(open_page())
    _adopt_as_a_draft(page)
    _, release = _hold(page, "**/api/drafts", method="GET")

    page.reload()
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    release()
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")

    assert _offered(page) == (1, True)


def test_discarding_a_top_level_list_alone_leaves_the_other_draft(open_page, repo, api):
    targets = _listing_many(repo, {"a": _LIST_SOURCE, "b": "count: 3\n"})
    targets["a"].write_text(_LIST_CLEAN, encoding="utf-8")
    page = _enter_identity(open_page())
    _adopt_the_first_of_two(page)

    offered, left = _discard_this_one_alone(page, api)

    assert (offered, left) == ((1, True), [_SECOND_UID])


def test_discarding_a_raw_config_alone_leaves_the_other_draft(open_page, repo, api):
    # 只把第一份換成 raw（`_LIST_HEADER` 沒有 "yaml"，第一個出現的就是 a 那一筆）。
    targets = _listing_many(repo, {"a": _RAW_SOURCE, "b": "count: 3\n"})
    listing = repo / "config-list.toml"
    listing.write_text(
        listing.read_text(encoding="utf-8").replace('"yaml"', '"raw"', 1), encoding="utf-8"
    )
    targets["a"].write_text(_RAW_ON_SITE, encoding="utf-8")
    page = _enter_identity(open_page())
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-unvalidated-{_PARAM_UID}']", state="visible")
    _adopt_the_first_of_two(page)

    offered, left = _discard_this_one_alone(page, api)

    assert (offered, left) == ((1, True), [_SECOND_UID])


def test_the_adopt_draft_outlet_of_a_top_level_list_says_it_cannot_be_fixed_on_the_page(
    open_page, repo
):
    _list_drift(repo, _LIST_CLEAN)
    page = _open_diff(open_page())

    said = page.inner_text(_DIFF)

    assert (
        "含非法值但不該丟" in said,
        "供修正" in said,
        "進版前須改正" in said,
        "改不了" in said,
        "有錯不會載入" in said,
    ) == (False, False, False, True, True)


def test_the_adopt_draft_confirmation_of_a_top_level_list_drops_the_promise_of_fixing(
    open_page, repo
):
    _list_drift(repo, _LIST_CLEAN)
    page = _open_diff(open_page())

    body = _asked(page, "resolve-adopt-draft")["body"]

    assert (
        "非法值以警告標示" in body,
        "進版前須改正" in body,
        "不要了可以捨棄這份草稿" in body,
    ) == (False, False, True)


def test_the_diff_view_of_a_top_level_list_does_not_go_back_to_a_table(open_page, repo):
    _list_drift(repo, _LIST_CLEAN)
    page = _open_diff(open_page())

    back = page.locator(f"{_DIFF} [data-testid='diff-back']")

    assert (back.count(), "欄位表" in "\n".join(back.all_inner_texts())) == (1, False)


def test_the_adopt_draft_texts_of_a_raw_config_say_it_can_be_discarded_alone(open_page, repo):
    # #461 寫的是不要了只能按工具列的「捨棄變更」（清全部）；區塊有了只捨棄這一份的按鈕，三處都
    # 說得出。
    page, _ = _open_raw_diff(open_page, repo)
    why = _why(page, "resolve-adopt-draft")

    body = _asked(page, "resolve-adopt-draft")["body"]
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector("[data-testid='adopt-draft-notice']", state="visible")
    notice = page.inner_text("[data-testid='adopt-draft-notice']")

    assert ["只捨棄這一份" in text for text in (why, body, notice)] == [True] * 3


@pytest.mark.parametrize(
    ("content", "fmt"),
    [
        pytest.param("whatever: [not parsed\n", "raw", id="raw"),
        pytest.param(_LIST_SOURCE, "yaml", id="list"),
        pytest.param("1", "json", id="value"),
    ],
)
def test_a_config_without_a_table_and_without_a_draft_offers_no_discard(
    open_page, repo, content, fmt
):
    _listing_with(repo, content, fmt=fmt)
    page = _open_panel(open_page())
    page.wait_for_selector("[data-testid='panel-unstructured']", state="visible")

    assert not page.locator(_PANEL_DISCARD).is_visible()


def _promote_adopted(page) -> None:
    page.click("[data-testid='promote-all']")
    # 只等橫幅出現會被畫面上的舊訊息滿足（見 4379 起的註解）：明確等「已進版」。
    page.wait_for_selector("[data-testid='promote-done']:has-text('已進版')")


def test_a_clean_top_level_list_adopted_as_a_draft_is_promoted_as_it_is(open_page, repo):
    target = _list_drift(repo, _LIST_CLEAN)
    page = _open_diff(open_page())
    _adopt_as_a_draft(page)

    _promote_adopted(page)

    source = (repo / "files" / "a.yaml").read_text(encoding="utf-8")
    assert (source, target.read_text(encoding="utf-8")) == (_LIST_CLEAN, _LIST_CLEAN)


def test_a_top_level_list_with_only_warnings_adopted_as_a_draft_is_promoted(open_page, repo):
    # 不帶 `rule` 的警告不擋進版——提示說「進版不會被擋」的依據。
    _list_drift(repo, "- 1.10\n- b\n")
    page = _open_diff(open_page())
    _adopt_as_a_draft(page)

    _promote_adopted(page)

    assert (repo / "files" / "a.yaml").read_text(encoding="utf-8") == "- 1.10\n- b\n"


def _a_table_breaking_a_comparison_rule(open_page, repo):
    """頂層是物件、比較型規則（`lo` 大於 `hi`）：建議是「…填寫理由後儲存」。打開差異檢視。"""
    _listing_with_rules(repo, "lo: 1\nhi: 5\n", _LO_BELOW_HI)
    (repo / "targets" / "p.yaml").write_text("lo: 9\nhi: 5\n", encoding="utf-8")
    return _open_diff(open_page())


def test_a_draft_adopted_into_a_table_keeps_the_backend_suggestion_for_a_rule(open_page, repo):
    page = _a_table_breaking_a_comparison_rule(open_page, repo)

    notice = _adopt_as_a_draft(page)

    assert "填寫理由後儲存" in notice


def test_refusing_to_adopt_into_a_table_for_a_rule_keeps_the_backend_suggestion(open_page, repo):
    page = _a_table_breaking_a_comparison_rule(open_page, repo)

    _adopt_and_confirm(page)

    page.wait_for_selector("[data-testid='resolve-error']", state="visible")
    assert "填寫理由後儲存" in page.inner_text("[data-testid='resolve-error']")


def test_promoting_a_table_held_back_by_a_rule_keeps_the_backend_suggestion(open_page, repo):
    page = _a_table_breaking_a_comparison_rule(open_page, repo)
    _adopt_as_a_draft(page)

    page.click("[data-testid='promote-all']")

    page.wait_for_selector("[data-testid='promote-error']", state="visible")
    assert "填寫理由後儲存" in page.inner_text("[data-testid='promote-error']")


# ── W5／W4：頂層不是物件時看得到兩邊的值（#466）──────────────────────────────────
# yaml／json 整份是一個陣列或單一值、或兩邊頂層的形狀不同時，差異檢視、「將目標現況納入來源」的
# 確認框、歷史（W4）與退版確認框都要看得到兩邊實際的值：單一值整份是一列（標「頂層（整份內容）」），
# 不拆字；陣列照欄位路徑列元素（`[0]`、`[0].k`）；形狀不同時整份比成一列，不說成每個參數刪了或
# 新增了；摘要的數字和列出來的一致。數字與字串照頂層是物件時的比法：差異檢視、納入確認框、退版看
# 現況只比顯示出來的字，W4 與退版清單也比型別。前面幾則修之前紅，紅在斷言：等的都是修之前也會出現
# 的元素，差異列與項目用計數與 all_inner_texts 讀、不等。倒數第二、三則是驗收以外加的（形狀不同就是
# 不同；陣列元素照型別顯示小數點），最後一則是護欄——頂層是物件的清單元素照舊。

_WHOLE = "頂層（整份內容）"  # 頂層那一列與那一項的名稱（main 的差異列與確認框項目裡沒有「頂層」）
_DIFF_ROWS = f"{_DIFF} [data-testid^='diff-row-']"
_HISTORY_ROWS = "[data-testid='history-diff'] [data-testid^='diff-row-']"
# 歷史選一筆之後等這個：摘要只在這一筆有改時才出現，等它等的是要驗的結果本身（改壞時會等到逾時）；
# 「退回會改什麼」那一行一定在。
_SELECTED = "[data-testid='history-revert-effect']"


def _diff_row(path: str) -> str:
    return f"{_DIFF} [data-testid='diff-row-{path}']"


def _diff_values(page, side: str, rows: str = _DIFF_ROWS) -> list:
    """差異檢視裡那些列的來源值（side 是 source）或目標值（target）；沒有就是空清單，不等。"""
    return page.locator(f"{rows} [data-testid='diff-{side}-value']").all_inner_texts()


def _numbers(text: str) -> set:
    """一段字裡出現的數字：摘要只核數字，不釘句子。"""
    return set(re.findall(r"\d+", text))


def _confirm_items(page) -> list:
    """開著的確認框逐項列的每一項；沒有列就是空清單。"""
    return page.locator("[data-testid='confirm-items']").get_by_role("listitem").all_inner_texts()


def _in_history(page, testid: str) -> list:
    """歷史差異區裡那個 testid 每一個元素的字；沒有就是空清單。"""
    return page.locator(f"[data-testid='history-diff'] [data-testid='{testid}']").all_inner_texts()


def _asked_to_revert(page) -> dict:
    """按「退回此版本」、等確認框開好再讀（`_revert_confirmation` 不會自己等），讀完取消。按鈕停用
    就不按、回空的內容——紅在斷言，不是等到逾時。"""
    if not page.is_enabled("[data-testid='history-revert']"):
        return {"items": [], "warning": "", "warning_visible": False}
    page.click("[data-testid='history-revert']")
    page.wait_for_selector(_OPEN_CONFIRM)
    asked = {**_revert_confirmation(page), "items": _confirm_items(page)}
    page.click("[data-testid='confirm-cancel']")
    return asked


def test_the_diff_view_of_a_single_number_lists_both_values_as_the_whole_content(open_page, repo):
    _drift_in_root(repo, "5\n", "6\n")
    page = _open_diff(open_page())

    summary = _said_in_the_diff(page, "diff-summary")
    assert (
        "0 個參數不同" in summary,
        _numbers(summary) <= {"1"},
        page.locator(_DIFF_ROWS).count(),
        _diff_values(page, "source"),
        _diff_values(page, "target"),
        _WHOLE in "\n".join(page.locator(_DIFF_ROWS).all_inner_texts()),
    ) == (False, True, 1, ["5"], ["6"], True)


def test_the_diff_view_of_a_single_boolean_lists_both_values_as_the_whole_content(open_page, repo):
    _drift_in_root(repo, "true\n", "false\n")
    page = _open_diff(open_page())

    summary = _said_in_the_diff(page, "diff-summary")
    assert (
        "0 個參數不同" in summary,
        _numbers(summary) <= {"1"},
        page.locator(_DIFF_ROWS).count(),
        _diff_values(page, "source"),
        _diff_values(page, "target"),
        _WHOLE in "\n".join(page.locator(_DIFF_ROWS).all_inner_texts()),
    ) == (False, True, 1, ["true"], ["false"], True)


def test_the_diff_view_of_a_single_string_is_one_row_not_one_per_character(open_page, repo):
    _drift_in_root(repo, "ab\n", "ac\n")
    page = _open_diff(open_page())

    assert (
        page.locator(_DIFF_ROWS).count(),
        _diff_values(page, "source"),
        _diff_values(page, "target"),
        page.locator(_diff_row("0")).count() + page.locator(_diff_row("1")).count(),
    ) == (1, ["ab"], ["ac"], 0)


def test_the_diff_view_of_a_top_level_list_names_elements_like_the_parameter_table(open_page, repo):
    # 不斷言 `[0]`：列不列出相同的值是 §7.7.1 的事。
    _list_drift(repo, _LIST_CLEAN)
    page = _open_diff(open_page())

    assert (
        page.locator(_diff_row("[1]") + "[data-change='changed']").count(),
        page.locator(_diff_row("0")).count() + page.locator(_diff_row("1")).count(),
    ) == (1, 0)


def test_the_diff_view_of_objects_in_a_top_level_list_names_their_keys(open_page, repo):
    _drift_in_root(repo, "- k: 1\n", "- k: 2\n")
    page = _open_diff(open_page())

    row = _diff_row("[0].k")
    assert (
        page.locator(row + "[data-change='changed']").count(),
        _diff_values(page, "source", row),
        _diff_values(page, "target", row),
        page.locator(_diff_row("0")).count(),
    ) == (1, ["1"], ["2"], 0)


def test_adopting_a_single_number_lists_it_once_as_the_whole_content(open_page, repo):
    _drift_in_root(repo, "5\n", "6\n")
    page = _open_diff(open_page())

    _asked(page, "resolve-adopt")

    items = _confirm_items(page)
    item = items[0] if items else ""
    assert (len(items), "5" in item and "6" in item, _WHOLE in item) == (1, True, True)


def test_adopting_a_top_level_list_lists_the_element_by_its_path(open_page, repo):
    _list_drift(repo, _LIST_CLEAN)
    page = _open_diff(open_page())

    _asked(page, "resolve-adopt")

    assert _confirm_items(page) == ["[1]：來源 b → 現況 c"]


def test_a_config_turned_into_a_single_value_shows_both_whole_contents(open_page, repo):
    _drift_in_root(repo, "count: 3\n", "5\n")
    page = _open_diff(open_page())
    sources, targets = _diff_values(page, "source"), _diff_values(page, "target")

    items = _asked(page, "resolve-adopt")["items"]

    assert (
        "現況 （無）" in items,
        "5" in items,
        "（無）" in targets,
        "5" in targets,
        any("3" in value for value in sources),
    ) == (False, True, False, True, True)


def test_a_single_value_turned_into_a_config_shows_both_whole_contents(open_page, repo):
    _drift_in_root(repo, "5\n", "count: 3\n")
    page = _open_diff(open_page())
    sources = _diff_values(page, "source")

    items = _asked(page, "resolve-adopt")["items"]

    assert ("來源 （無）" in items, "5" in items, "（無）" in sources, "5" in sources) == (
        False, True, False, True,
    )


def test_a_top_level_list_turned_into_a_single_value_shows_both_whole_contents(open_page, repo):
    _list_drift(repo, "5\n")
    page = _open_diff(open_page())
    targets = _diff_values(page, "target")

    items = _asked(page, "resolve-adopt")["items"]

    assert ("現況 （無）" in items, "5" in items, "（無）" in targets, "5" in targets) == (
        False, True, False, True,
    )


def test_a_single_number_turned_string_is_the_same_in_the_diff_view_and_the_adopt_confirmation(
    open_page, repo
):
    # 照頂層是物件時的比法：差異檢視與納入確認框只比顯示出來的字（修正要求 5）。
    _drift_in_root(repo, "5\n", '"5"\n')
    page = _open_diff(open_page())
    summary = _said_in_the_diff(page, "diff-summary")
    seen = (
        _numbers(summary) <= {"0"},
        page.locator(_diff_row("0")).count(),
        page.locator(_DIFF_ROWS + "[data-change='same']").count(),
    )

    _asked(page, "resolve-adopt")

    assert (*seen, len(_confirm_items(page))) == (True, 0, 1, 0)


def test_a_single_number_turned_string_is_a_change_shown_with_both_types_in_the_history(
    open_page, browse_root, api
):
    # 照頂層是物件時的比法：W4 也比型別，值後面標型別（4943 的寫法）。最後收進物件，區塊才有
    # 「歷史」鈕。
    entry = _history_via_api(api, browse_root, ["5\n"])
    _adopt(api, entry, '"5"\n')
    _adopt(api, entry, "count: 1\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select(page, _entries(page)[-1], _SELECTED)  # 內容是 "5" 的那一筆採納現場調整

    assert (
        page.locator("[data-testid='history-diff'] [data-change='changed']").count(),
        "（int）" in "\n".join(_in_history(page, "diff-from")),
        "（string）" in "\n".join(_in_history(page, "diff-to")),
    ) == (1, True, True)


def test_reverting_a_single_number_to_a_string_lists_both_types_without_a_drift_warning(
    open_page, browse_root, api
):
    # 先退回納入管理那一版（5），重開的歷史裡目前的來源就是 5；目標再改成 "5"：退版看現況只比字、
    # 不出警告，退版清單比型別、兩邊標型別。
    entry = _history_via_api(api, browse_root, ["5\n"])
    _adopt(api, entry, '"5"\n')
    _adopt(api, entry, "count: 1\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select_first_version(page)
    page.click("[data-testid='history-revert']")
    page.wait_for_selector(_OPEN_CONFIRM)
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector("[data-testid='history-notice']:not([hidden])")
    page.wait_for_selector("[data-testid^='history-entry-']:has-text('退回舊版本')")  # 列表已重讀
    pathlib.Path(entry["target"]).write_text('"5"\n', encoding="utf-8")
    _select(page, _entries(page)[-1], "[data-testid='history-revert']")  # 內容是 "5" 的那一筆

    asked = _asked_to_revert(page)

    items = "\n".join(asked["items"])
    assert ("（int）" in items, "（string）" in items, asked["warning_visible"]) == (
        True, True, False,
    )


def test_revert_confirmation_warns_when_an_empty_config_became_a_single_value_on_the_machine(
    open_page, browse_root, api
):
    entry = _history_via_api(api, browse_root, ["count: 0\n", "count: 1\n"])
    _adopt(api, entry, "{}\n")
    pathlib.Path(entry["target"]).write_text("5\n", encoding="utf-8")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select(page, _entries(page)[-1], _SELECTED)  # 內容是 count: 1 的那一筆

    asked = _asked_to_revert(page)

    said = asked["warning"] + "\n" + "\n".join(asked["items"])
    assert ("機器上這份檔目前和來源不同" in asked["warning"], "5" in said) == (True, True)


def test_revert_confirmation_shows_the_single_value_on_the_machine_instead_of_a_missing_one(
    open_page, browse_root, api
):
    entry = _history_via_api(api, browse_root, ["count: 0\n", "count: 1\n", "count: 3\n"])
    pathlib.Path(entry["target"]).write_text("5\n", encoding="utf-8")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select(page, _entries(page)[-1], _SELECTED)  # 內容是 count: 1 的那一筆

    asked = _asked_to_revert(page)

    items = "\n".join(asked["items"])
    assert ("5" in asked["warning"] + "\n" + items, "現況 （無）" in items) == (True, False)


def test_reverting_to_a_single_value_lists_it_as_the_whole_content(open_page, browse_root, api):
    entry = _history_via_api(api, browse_root, ["count: 1\n"])
    _adopt(api, entry, "5\n")
    _adopt(api, entry, "count: 3\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select(page, _entries(page)[-1], _SELECTED)  # 內容是 5 的那一筆採納現場調整

    items = _asked_to_revert(page)["items"]

    with_five = [item for item in items if "5" in item]
    assert (
        bool(with_five),
        "退回後 （無）" in "\n".join(items),
        bool(with_five) and all(_WHOLE in item for item in with_five),
    ) == (True, False, True)


def test_a_change_from_a_single_value_to_a_config_shows_both_whole_contents_in_the_history(
    open_page, browse_root, api
):
    entry = _history_via_api(api, browse_root, ["5\n"])
    _adopt(api, entry, "count: 3\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select(page, _entries(page)[0], _SELECTED)

    before = _in_history(page, "diff-from")
    with_five = [row for row in page.locator(_HISTORY_ROWS).all_inner_texts() if "5" in row]
    differing = page.locator(_HISTORY_ROWS + ":not([data-change='same'])").count()
    added_count = "[data-testid='history-diff'] [data-testid='diff-row-count'][data-change='added']"
    assert (
        any("5" in value for value in before),
        "（無）" in before,
        page.locator(added_count).count(),
        _numbers(" ".join(_in_history(page, "history-diff-summary"))) == {str(differing)},
        bool(with_five) and all(_WHOLE in row for row in with_five),
    ) == (True, False, 0, True, True)


def test_a_change_from_a_single_value_to_an_empty_config_is_not_called_unchanged(
    open_page, browse_root, api
):
    entry = _history_via_api(api, browse_root, ["5\n"])
    _adopt(api, entry, "{}\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    # 不等摘要：修之前這一筆只有 history-diff-note，等摘要會逾時。
    _select(page, _entries(page)[0], _SELECTED)

    unchanged = (
        "[data-testid='history-diff'] [data-testid='history-diff-note']:has-text('參數值沒變')"
    )
    assert (
        page.locator(unchanged).count(),
        any("5" in value for value in _in_history(page, "diff-from")),
    ) == (0, True)


def test_reverting_an_empty_config_to_a_single_value_has_something_to_revert(
    open_page, browse_root, api
):
    entry = _history_via_api(api, browse_root, ["5\n"])
    _adopt(api, entry, "{}\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select_first_version(page)  # 納入管理那一筆，內容是 5

    assert (
        "沒有東西可退" in page.inner_text("[data-testid='history-revert-effect']"),
        page.is_enabled("[data-testid='history-revert']"),
    ) == (False, True)


def test_a_string_that_reads_like_an_empty_config_still_differs_from_one(open_page, repo):
    # 驗收以外（釘住修正要求 4）：形狀不同就是不同，即使兩邊顯示出來的字都是 {}。
    _drift_in_root(repo, '"{}"\n', "{}\n")
    page = _open_diff(open_page())
    seen = (
        _numbers(_said_in_the_diff(page, "diff-summary")) <= {"1"},
        page.locator(_DIFF_ROWS + "[data-change='changed']").count(),
    )

    _asked(page, "resolve-adopt")

    assert (*seen, len(_confirm_items(page))) == (True, 1, 1)


def test_the_diff_view_of_a_top_level_list_shows_doubles_with_a_decimal_point(open_page, repo):
    # 驗收以外（釘住修正要求 3 的顯示）：元素照型別表顯示，double 帶小數點（§7.5.2），和欄位表一樣。
    _drift_in_root(repo, "- 1.0\n- 2.5\n", "- 1.0\n- 3.5\n")
    page = _open_diff(open_page())

    row = _diff_row("[0]")
    assert (
        page.locator(row + "[data-change='same']").count(),
        _diff_values(page, "source", row),
    ) == (1, ["1.0"])


def test_a_list_inside_a_config_keeps_its_element_paths_in_the_diff_view(open_page, repo):
    _drift_in_root(repo, "w: [a, b]\n", "w: [a, c]\n")
    page = _open_diff(open_page())

    assert page.locator(_diff_row("w[1]") + "[data-change='changed']").count() == 1


# ── W5：差異檢視、納入確認框、退版看現況照後端給的每個值各自的型別比（#469）─────────────────
# 三處拿來源和目標現況比時，兩邊的型別都由後端從各自的內容推斷（單筆內容的 leaf_types、
# target_types、target_leaf_types），不由頁面從 JSON 值猜、也不套人工指定；仍只比顯示出來的字。
# 修之前目標那一邊是頁面猜的（清單取最後一個元素的型別、1.0 讀進來就是 1），來源那一邊又套人工
# 指定：混合型別的清單讓比對丟例外或列錯，兩邊都是 1.0 卻顯示 1.0｜1。前 18 則修之前紅，紅在斷言：
# 等的都是修之前也會出現的元素（差異檢視或 panel-diff-error、確認框或 history-revert-error），差異列
# 用計數與 all_inner_texts 讀、不等。最後 5 則是護欄（修之前就綠）：真的 1 ↔ 1.0 要看得出來，
# 仍只比字。

_SHOWN_DIFF_ERROR = "[data-testid='panel-diff-error']:not([hidden])"
_REVERT_ERROR = "[data-testid='history-revert-error']"
_W_NOT_SAME = f"{_DIFF} [data-testid^='diff-row-w'][data-change]:not([data-change='same'])"


def _diff_or_error(page):
    """打開區塊、按「檢視差異」，等差異檢視或 panel-diff-error 其中一個出現——修之前比對丟例外時
    差異檢視不會出現，只等它會等到逾時。"""
    _open_panel(page)
    page.click("[data-testid='panel-diff']")
    page.wait_for_selector(f"{_DIFF}, {_SHOWN_DIFF_ERROR}")
    return page


def _revert_or_error(page) -> tuple:
    """選「納入管理」那一版、按「退回此版本」，等確認框或 history-revert-error 其中一個出現——
    修之前比對丟例外時確認框不會開。回（開著的確認框數, history-revert-error 數, 確認框的內容），
    確認框開著就取消。"""
    _select_first_version(page)
    page.click("[data-testid='history-revert']")
    page.wait_for_selector(f"{_OPEN_CONFIRM}, {_REVERT_ERROR}")
    opened = page.locator(_OPEN_CONFIRM).count()
    asked = _revert_confirmation(page)
    if opened:
        page.click("[data-testid='confirm-cancel']")
    return opened, page.locator(_REVERT_ERROR).count(), asked


def _manual_double(api, browse_root, contents: list) -> dict:
    """依序寫進歷史之後，把 height 人工指定成 double（比照只改人工指定的那則 W4 規格）。"""
    entry = _history_via_api(api, browse_root, contents)
    specify = {"path": "height", "type": "float"}
    _api_json(api, "POST", f"/api/configs/{entry['uid']}/types", specify)
    return entry


def _height_in_the_diff(page, uid: str) -> str:
    """不是 _PARAM_UID 的那一份：雙擊樹上那筆、等區塊，再開差異檢視；回 height 那一列的選取器。"""
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.dblclick(f"[data-testid='tree-item-{uid}']")
    page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")
    _diff_of(page, uid)
    return f"[data-testid='diff-{uid}'] [data-testid='diff-row-height']"


def test_the_diff_view_opens_when_a_list_ends_with_a_list(open_page, repo):
    _drift_in_root(repo, "count: 3\nw: [1, [3]]\n", "count: 9\nw: [1, [2]]\n")
    page = _diff_or_error(open_page())

    row = _diff_row("w[1]")
    assert (
        page.locator(_DIFF).count(),
        page.locator(_SHOWN_DIFF_ERROR).count(),
        page.locator(row + "[data-change='changed']").count(),
        _diff_values(page, "source", row),
        _diff_values(page, "target", row),
    ) == (1, 0, 1, ["[3]"], ["[2]"])


def test_reverting_a_config_whose_list_ends_with_a_list_opens_the_confirmation_in_sync(
    open_page, browse_root, api
):
    # 第二版只改 count（_history_via_api 只寫「鍵: 整數」），w 照舊；目標與來源一致。
    entry = _history_via_api(api, browse_root, ["count: 1\nw: [1, [2]]\n", "count: 2\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    opened, failed, asked = _revert_or_error(page)

    assert (opened, failed, asked["warning_visible"]) == (1, 0, False)


def test_reverting_a_config_whose_list_ends_with_a_list_warns_about_the_change_on_the_machine(
    open_page, browse_root, api
):
    entry = _history_via_api(api, browse_root, ["count: 1\nw: [1, [2]]\n", "count: 2\n"])
    pathlib.Path(entry["target"]).write_text("count: 2\nw: [1, [3]]\n", encoding="utf-8")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    opened, failed, asked = _revert_or_error(page)

    assert (opened, failed, "有 1 個參數的現場修改" in asked["warning"]) == (1, 0, True)


def test_the_diff_view_lays_out_the_target_by_its_own_structure(open_page, repo):
    # 擋的是右邊照來源的 types 往下走的寫法：那樣目標 w[0] 的 2 會被當成清單。
    _drift_in_root(repo, "count: 3\nw: [[1], [2]]\n", "count: 3\nw: [2, [2]]\n")
    page = _diff_or_error(open_page())

    assert (
        page.locator(_DIFF).count(),
        page.locator(_SHOWN_DIFF_ERROR).count(),
        _diff_values(page, "target", _diff_row("w[0]")),
    ) == (1, 0, ["2"])


def test_an_unchanged_list_ending_with_an_object_is_not_listed_as_changed(open_page, repo):
    _drift_in_root(repo, "count: 3\nw: [1, {a: 1}]\n", "count: 9\nw: [1, {a: 1}]\n")
    page = _open_diff(open_page())
    seen = (
        "1 個參數不同" in _said_in_the_diff(page, "diff-summary"),
        page.locator(_W_NOT_SAME).count(),
    )

    _asked(page, "resolve-adopt")

    assert (*seen, len(_confirm_items(page))) == (True, 0, 1)


def test_an_unchanged_list_starting_with_a_falsy_value_is_not_listed_as_changed(open_page, repo):
    _drift_in_root(repo, "count: 3\nw: [0, [2]]\n", "count: 9\nw: [0, [2]]\n")
    page = _open_diff(open_page())

    assert (
        page.locator(_W_NOT_SAME).count(),
        page.locator(_diff_row("w[0]") + "[data-change='same']").count(),
        page.locator(_diff_row("w[1]") + "[data-change='same']").count(),
    ) == (0, 1, 1)


def test_a_decimal_written_like_an_integer_is_the_same_on_both_sides(open_page, repo):
    _drift_in_root(repo, "count: 3\nspeed: 1.0\n", "count: 9\nspeed: 1.0\n")
    page = _open_diff(open_page())
    seen = (
        page.locator(_diff_row("speed") + "[data-change='same']").count(),
        "1 個參數不同" in _said_in_the_diff(page, "diff-summary"),
    )

    _asked(page, "resolve-adopt")

    assert (*seen, _confirm_items(page)) == (1, True, ["count：來源 3 → 現況 9"])


def test_revert_confirmation_has_no_drift_warning_for_a_decimal_written_like_an_integer(
    open_page, browse_root, api
):
    entry = _history_via_api(api, browse_root, ["count: 1\nspeed: 1.0\n", "count: 2\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    asked = _open_first_version_revert(page)
    page.click("[data-testid='confirm-cancel']")

    said = (asked["warning_visible"], "現場修改" in (asked["warning"] or ""))
    assert said == (False, False)


def test_a_list_element_written_like_an_integer_decimal_is_the_same_on_both_sides(
    open_page, repo
):
    _drift_in_root(repo, "count: 3\nw: [0.5, 1.0]\n", "count: 9\nw: [0.5, 1.0]\n")
    page = _open_diff(open_page())

    assert page.locator(_diff_row("w[1]") + "[data-change='same']").count() == 1


def test_an_integer_in_a_list_with_decimals_is_the_same_on_both_sides(open_page, repo):
    _drift_in_root(repo, "count: 3\nw: [0.5, 2]\n", "count: 9\nw: [0.5, 2]\n")
    page = _open_diff(open_page())

    assert page.locator(_diff_row("w[1]") + "[data-change='same']").count() == 1


def test_an_untouched_list_element_is_not_listed_when_another_changes(open_page, repo):
    # 擋的是只把頁面猜的型別換成目標的合併型別、或兩邊都用合併型別顯示的修法：w[] 合併成 double，
    # 沒動的 w[0] 會變成 1｜1.0。
    _drift_in_root(repo, "count: 3\nw: [1, 2]\n", "count: 3\nw: [1, 2.5]\n")
    page = _open_diff(open_page())
    untouched = page.locator(_diff_row("w[0]") + "[data-change='same']").count()

    _asked(page, "resolve-adopt")

    assert (untouched, _confirm_items(page)) == (1, ["w[1]：來源 2 → 現況 2.5"])


def test_revert_confirmation_counts_only_the_list_element_changed_on_the_machine(
    open_page, browse_root, api
):
    entry = _history_via_api(api, browse_root, ["count: 1\nw: [1, 2]\n", "count: 2\n"])
    pathlib.Path(entry["target"]).write_text("count: 2\nw: [1, 2.5]\n", encoding="utf-8")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    asked = _open_first_version_revert(page)
    page.click("[data-testid='confirm-cancel']")

    assert "有 1 個參數的現場修改" in asked["warning"]


def test_an_integer_turned_decimal_on_the_machine_is_a_change_in_the_diff_view(open_page, repo):
    _drift_in_root(repo, "count: 3\nspeed: 1\n", "count: 3\nspeed: 1.0\n")
    page = _open_diff(open_page())

    assert page.locator(_diff_row("speed") + "[data-change='changed']").count() == 1


def test_a_list_element_turned_decimal_on_the_machine_is_a_change_in_the_diff_view(
    open_page, repo
):
    _drift_in_root(repo, "count: 3\nw: [1, 2]\n", "count: 3\nw: [1, 2.0]\n")
    page = _open_diff(open_page())

    assert page.locator(_diff_row("w[1]") + "[data-change='changed']").count() == 1


def test_a_manual_double_is_not_a_difference_when_both_sides_hold_the_same_integer(
    open_page, browse_root, api
):
    entry = _manual_double(api, browse_root, ["count: 3\nheight: 720\n"])
    pathlib.Path(entry["target"]).write_text("count: 9\nheight: 720\n", encoding="utf-8")
    page = open_page(identity=_REMEMBERED)
    row = _height_in_the_diff(page, entry["uid"])

    assert (
        page.locator(row + "[data-change='same']").count(),
        _diff_values(page, "source", row),
        _diff_values(page, "target", row),
    ) == (1, ["720"], ["720"])


def test_a_manual_double_shows_which_side_turned_decimal(open_page, browse_root, api):
    entry = _manual_double(api, browse_root, ["count: 3\nheight: 720\n"])
    pathlib.Path(entry["target"]).write_text("count: 9\nheight: 720.0\n", encoding="utf-8")
    page = open_page(identity=_REMEMBERED)
    row = _height_in_the_diff(page, entry["uid"])

    assert (
        page.locator(row + "[data-change='changed']").count(),
        _diff_values(page, "source", row),
        _diff_values(page, "target", row),
    ) == (1, ["720"], ["720.0"])


def test_revert_confirmation_has_no_drift_warning_for_a_manual_double_in_sync(
    open_page, browse_root, api
):
    entry = _manual_double(api, browse_root, ["count: 3\nheight: 720\n", "count: 4\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    asked = _open_first_version_revert(page)
    page.click("[data-testid='confirm-cancel']")

    assert asked["warning_visible"] is False


def test_the_diff_view_of_a_top_level_list_compares_each_element_by_its_own_type(
    open_page, repo
):
    _drift_in_root(repo, "- 0.5\n- 1.0\n- 3\n", "- 0.5\n- 1.0\n- 4\n")
    page = _open_diff(open_page())

    last = _diff_row("[2]")
    assert (
        page.locator(_diff_row("[1]") + "[data-change='same']").count(),
        _diff_values(page, "source", last),
        _diff_values(page, "target", last),
    ) == (1, ["3"], ["4"])


def test_a_decimal_turned_integer_on_the_machine_is_still_a_change(open_page, repo):
    # 護欄：真的 1.0 → 1 要看得出來（§7.5.2）；擋的是借來源的型別表顯示目標的修法。
    _drift_in_root(repo, "count: 3\nspeed: 1.0\n", "count: 3\nspeed: 1\n")
    page = _open_diff(open_page())

    row = _diff_row("speed")
    assert (
        page.locator(row + "[data-change='changed']").count(),
        _diff_values(page, "source", row),
        _diff_values(page, "target", row),
    ) == (1, ["1.0"], ["1"])


def test_a_list_element_turned_integer_on_the_machine_is_still_a_change(open_page, repo):
    # 護欄：擋的是兩邊都用合併型別顯示的修法（w[] 是 double，兩邊都會顯示 1.0）。
    _drift_in_root(repo, "count: 3\nw: [0.5, 1.0]\n", "count: 3\nw: [0.5, 1]\n")
    page = _open_diff(open_page())

    row = _diff_row("w[1]")
    assert (
        page.locator(row + "[data-change='changed']").count(),
        _diff_values(page, "source", row),
        _diff_values(page, "target", row),
    ) == (1, ["1.0"], ["1"])


def test_turning_one_list_element_decimal_leaves_the_other_the_same(open_page, repo):
    # 護欄：照合併型別顯示的話，沒動的 w[0] 會變成 1｜1.0 的假差異。
    _drift_in_root(repo, "count: 3\nw: [1, 2]\n", "count: 3\nw: [1, 2.0]\n")
    page = _open_diff(open_page())

    assert page.locator(_diff_row("w[0]") + "[data-change='same']").count() == 1


def test_the_diff_view_still_compares_only_the_shown_text(open_page, repo):
    # 護欄：W5 只比顯示出來的字（5 與 "5" 相同、不標型別）；擋的是沿用 W4 也比型別的寫法。
    _drift(repo, "count: 5\n", 'count: "5"\n')
    page = _open_diff(open_page())

    row = _diff_row("count")
    assert (
        page.locator(row + "[data-change='same']").count(),
        _diff_values(page, "source", row),
        _diff_values(page, "target", row),
    ) == (1, ["5"], ["5"])


def test_revert_confirmation_still_compares_only_the_shown_text(open_page, browse_root, api):
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 5\n"])
    pathlib.Path(entry["target"]).write_text('count: "5"\n', encoding="utf-8")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    asked = _open_first_version_revert(page)
    page.click("[data-testid='confirm-cancel']")

    assert asked["warning_visible"] is False


# ── 超過 2^53 的整數照位數顯示、送回、比對與檢查（#476）─────────────────────────────────
# JSON 的數字在頁面上一律是雙精度：9007199254740993 讀進來變成 …992，30 位數的整數變成浮點。欄位表
# 顯示的不是檔案裡的值，清單整份送回時沒改的元素也被寫成別的數（§5.2、§0.6 P1）。修在頁面讀值、送值
# 與驗證那一層，API 的表示不變（§3.5.1）。前面幾則修之前紅，紅在斷言：等的元素修之前也會出現
# （歷史等那一列、不等摘要；列舉等存草稿的回應、不等草稿標記）。最後兩則是護欄，修之前就綠：沒改的
# 清單不送；改成雙精度下相等的另一個數照打的寫出（擋「雙精度下相等就當成沒改」那種修法）。

_BIG = 9007199254740993  # 2**53 + 1：雙精度存不下的最小正整數
_NEAR = 9007199254740992  # 2**53：_BIG 讀成雙精度之後的值
_HUGE = 123456789012345678901234567890  # 超過 64 位元


def _save_and_promote(page) -> str:
    """存草稿（記下頁面送出的本文）→ 等草稿標記 → 進版 → 等完成；回那份本文，只放進斷言訊息。"""
    with page.expect_request(
        lambda request: request.method == "POST" and request.url.endswith("/api/drafts")
    ) as sent:
        _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']", state="visible")
    return sent.value.post_data or ""


def _open_panel_or_say_why(page):
    """照 `_open_panel` 開欄位表；讀不到這份 config 時停在這裡、說出頁面上的原因，不等到逾時。
    JSON、TOML 收不收 30 位數的整數是動工時才量的（讀不進時本文說那一例不適用）。兩個元素各自
    確認看得到再判斷：開之前兩個都不在 DOM 裡，載入中是另一個元素。"""
    _enter_identity(page)
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    table = page.locator(f"[data-testid='panel-{_PARAM_UID}']")
    error = page.locator(f"[data-testid='panel-error-{_PARAM_UID}']")
    table.or_(error).first.wait_for(state="visible")
    if error.is_visible():
        pytest.fail(f"讀不到這份 config：{error.inner_text()}")
    table.wait_for(state="visible")
    return page


def _written_after_editing(open_page, repo, content: str, edits: dict, fmt: str = "yaml") -> tuple:
    """一份 config 照 `edits`（欄位路徑 → 打的字）改值、存草稿、進版。
    回（目標檔全文, 送出的本文）。"""
    target = _listing_many(repo, {"p": content}, fmt)["p"]
    page = _open_panel_or_say_why(open_page())
    for path, typed in edits.items():
        page.fill(_param_value(path), typed)
    sent = _save_and_promote(page)
    return target.read_text(encoding="utf-8"), sent


def test_a_big_integer_is_shown_with_all_its_digits(open_page, repo):
    # 第 1 例：「來源值」和輸入框顯示的是檔案裡的值，不是雙精度的近似值。
    _listing_many(repo, {"p": f"n: {_BIG}\n"})
    page = _open_panel(open_page())

    assert (_source_of(page, "n"), _value_of(page, "n")) == (str(_BIG), str(_BIG))


def test_a_big_integer_survives_editing_another_list_element(open_page, repo):
    # 第 2 例：清單有改就整份送回；沒改的大整數照原位數寫出。
    written, sent = _written_after_editing(open_page, repo, f"l: [{_BIG}, 1]\n", {"l[1]": "2"})

    assert written == f"l: [{_BIG}, 2]\n", sent


def test_an_integer_beyond_64_bits_survives_editing_another_list_element(open_page, repo):
    # 第 3 例：整數照原樣寫出——不是浮點、沒有引號、位數沒掉。
    written, sent = _written_after_editing(open_page, repo, f"big: [{_HUGE}, 1]\n", {"big[1]": "2"})

    assert written == f"big: [{_HUGE}, 2]\n", sent


def test_a_big_integer_in_a_json_list_survives_editing_another_element(open_page, repo):
    content = f'{{"l": [{_BIG}, 1]}}\n'
    written, sent = _written_after_editing(open_page, repo, content, {"l[1]": "2"}, "json")

    assert written == f'{{"l": [{_BIG}, 2]}}\n', sent


def test_an_integer_beyond_64_bits_in_a_json_list_survives_editing_another_element(
    open_page, repo
):
    content = f'{{"big": [{_HUGE}, 1]}}\n'
    written, sent = _written_after_editing(open_page, repo, content, {"big[1]": "2"}, "json")

    assert written == f'{{"big": [{_HUGE}, 2]}}\n', sent


def test_a_big_integer_in_a_toml_array_survives_editing_another_element(open_page, repo):
    content = f"l = [{_BIG}, 1]\n"
    written, sent = _written_after_editing(open_page, repo, content, {"l[1]": "2"}, "toml")

    assert written == f"l = [{_BIG}, 2]\n", sent


def test_an_integer_beyond_64_bits_in_a_toml_array_survives_editing_another_element(
    open_page, repo
):
    content = f"big = [{_HUGE}, 1]\n"
    written, sent = _written_after_editing(open_page, repo, content, {"big[1]": "2"}, "toml")

    assert written == f"big = [{_HUGE}, 2]\n", sent


def test_a_big_integer_in_an_object_in_a_list_survives_editing_a_sibling(open_page, repo):
    content = f"l: [{{a: {_BIG}, b: 1}}]\n"
    written, sent = _written_after_editing(open_page, repo, content, {"l[0].b": "2"})

    assert written == f"l: [{{a: {_BIG}, b: 2}}]\n", sent


def test_a_big_integer_typed_into_an_integer_field_is_written_as_typed(open_page, repo):
    # 改純量：寫錯的是使用者自己改的值（§0.6 P1）。…995 雙精度存不下；…994 存得下、…992 等於
    # 讀進來的近似值（會被當成沒改），都驗不到。
    typed = "9007199254740995"
    written, sent = _written_after_editing(open_page, repo, f"n: {_BIG}\n", {"n": typed})

    assert written == f"n: {typed}\n", sent


def test_history_marks_a_change_that_differs_only_beyond_double_precision(
    open_page, browse_root, api
):
    # 歷史（W4）：只差在雙精度存不下的位數也是改了，兩邊顯示檔案裡的值。等那一列、不等摘要（修之前
    # 算出改了 0 個，只有「參數值沒變」那句）。
    entry = _history_via_api(api, browse_root, [f"n: {_BIG}\n", f"n: {_NEAR}\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select(page, _entries(page)[0], "[data-testid='history-diff'] [data-testid='diff-row-n']")

    assert _diff_cells(page, "n") == ("changed", str(_BIG), str(_NEAR))


def test_history_of_a_single_big_integer_shows_its_digits_and_type(open_page, browse_root, api):
    # 頂層是單一值時頁面照值判斷型別（#466）：大整數仍是 int，不標成型別改變。最後收進物件，區塊才有
    # 「歷史」鈕（同 #466 的前例）。
    entry = _history_via_api(api, browse_root, ["5\n"])
    _adopt(api, entry, f"{_BIG}\n")
    _adopt(api, entry, "count: 1\n")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select(page, _entries(page)[-1], _SELECTED)  # 5 → 大整數的那一筆採納現場調整

    assert (
        page.locator("[data-testid='history-diff'] [data-change='changed']").count(),
        _in_history(page, "diff-from"),
        _in_history(page, "diff-to"),
    ) == (1, ["5"], [str(_BIG)])


def test_reverting_to_a_version_differing_only_beyond_double_precision_is_possible(
    open_page, browse_root, api
):
    # 退回會改什麼（F10）：目前 …992、那一版 …993，修之前算成沒有東西可退、按鈕停用。
    entry = _history_via_api(api, browse_root, [f"n: {_BIG}\n", f"n: {_NEAR}\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    _select_first_version(page)

    assert (
        "1 個參數" in page.inner_text("[data-testid='history-revert-effect']"),
        page.is_disabled("[data-testid='history-revert']"),
    ) == (True, False)


def test_revert_confirmation_warns_about_an_on_site_change_beyond_double_precision(
    open_page, browse_root, api
):
    # 退版看現況（F21）：機器上的目標只差在雙精度存不下的位數，也是現場修改，要說會被蓋掉。
    entry = _history_via_api(api, browse_root, ["n: 1\n", f"n: {_NEAR}\n"])
    pathlib.Path(entry["target"]).write_text(f"n: {_BIG}\n", encoding="utf-8")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    asked = _open_first_version_revert(page)
    page.click("[data-testid='confirm-cancel']")

    assert (
        "有 1 個參數的現場修改" in (asked["warning"] or ""),
        f"現況 {_BIG}" in (asked["items"] or ""),
    ) == (True, True)


def test_the_diff_view_marks_a_big_integer_that_differs_beyond_double_precision(open_page, repo):
    _drift_in_root(repo, f"n: {_BIG}\n", f"n: {_NEAR}\n")
    page = _open_diff(open_page())

    row = _diff_row("n")
    assert (
        page.locator(row + "[data-change='changed']").count(),
        _diff_values(page, "source", row),
        _diff_values(page, "target", row),
        "1 個參數不同" in _said_in_the_diff(page, "diff-summary"),
    ) == (1, [str(_BIG)], [str(_NEAR)], True)


def test_the_diff_view_compares_a_big_integer_inside_an_untyped_list_element(open_page, repo):
    # 型別不一的清單，元素整格一列、顯示成 JSON 的字（#469 的已知限制）：裡面的大整數也照位數比。
    _drift_in_root(repo, f"l: [1, {{a: {_BIG}}}]\n", f"l: [1, {{a: {_NEAR}}}]\n")
    page = _open_diff(open_page())

    row = _diff_row("l[1]")
    assert (
        page.locator(row + "[data-change='changed']").count(),
        _diff_values(page, "source", row),
        _diff_values(page, "target", row),
    ) == (1, [f'{{"a":{_BIG}}}'], [f'{{"a":{_NEAR}}}'])


def test_adopt_confirmation_lists_a_big_integer_that_differs_beyond_double_precision(
    open_page, repo
):
    _drift_in_root(repo, f"n: {_BIG}\n", f"n: {_NEAR}\n")
    page = _open_diff(open_page())

    _asked(page, "resolve-adopt")

    assert _confirm_items(page) == [f"n：來源 {_BIG} → 現況 {_NEAR}"]


def test_an_enum_of_big_integers_offers_and_sends_them_with_all_digits(open_page, repo):
    # 選項來自 schema（§7.5.2）：顯示與送出的都是 schema 裡寫的大整數。修之前選到的是近似值，後端
    # 的 schema 驗證擋下（422）——所以等的是存草稿的回應，不等草稿標記。
    _listing_with_schema(repo, "k: 1\n", {"k": {"type": "integer", "enum": [1, _BIG]}})
    page = _open_panel(open_page())
    options = page.eval_on_selector_all(
        f"{_param_value('k')} option", "els => els.map(e => e.textContent)"
    )

    page.select_option(_param_value("k"), index=1)
    with page.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith("/api/drafts")
    ) as answered:
        _save(page)

    sent = json.loads(answered.value.request.post_data or "{}")
    assert (options, sent.get("edits"), answered.value.status) == (
        ["1", str(_BIG)], {"k": _BIG}, 200,
    )


def test_a_range_bound_that_is_a_big_integer_is_checked_exactly(open_page, repo):
    # 界限是大整數：…993 大於 …992，後端也這樣判；修之前兩邊都讀成 …992，判成不在範圍內。
    _listing_with_schema(
        repo, f"k: {_BIG}\n", {"k": {"type": "integer", "exclusiveMinimum": _NEAR}}
    )
    page = _open_panel(open_page())

    assert (
        page.get_attribute(_param_value("k"), "min"),
        _validation(page, "k"),
        page.get_attribute(_row("k"), "data-valid"),
    ) == (str(_NEAR), "", "true")


def test_a_big_integer_value_is_checked_against_a_multiple_exactly(open_page, repo):
    # 界限不大、值是大整數：…993 是 3 的倍數，後端（jsonschema 求餘數）也這樣判；修之前值讀成 …992。
    _listing_with_schema(repo, f"k: {_BIG}\n", {"k": {"type": "integer", "multipleOf": 3}})
    page = _open_panel(open_page())

    assert (
        page.get_attribute(_param_value("k"), "step"),
        _validation(page, "k"),
        page.get_attribute(_row("k"), "data-valid"),
    ) == ("3", "", "true")


def _draft_via_api(repo, api, content: str, edits: dict, overrides: dict | None = None) -> None:
    """另一個瀏覽器身分（API）先存一份和來源不同的草稿；要在頁面取得編輯權之前做（`_api_json`）。
    `overrides`：違反第 3 層規則時帶的略過理由（規則代號 → 理由，#493），給了才送。"""
    _listing_many(repo, {"p": content})
    _commit_listing(repo)
    _api_json(api, "POST", "/api/session", {"name": _NAME, "email": _EMAIL, "role": "user"})
    body: dict = {"uid": _PARAM_UID, "edits": edits}
    if overrides:
        body["overrides"] = overrides
    _api_json(api, "POST", "/api/drafts", body)


def _draft_after_saving_another_field(open_page, api) -> dict:
    """頁面只改 `k` 再存一次；回存完之後單筆內容的 `draft_values`（API 讀，位數完整）。"""
    page = _open_panel(open_page())
    page.fill(_param_value("k"), "2")
    _save_and_wait(page)
    return _api_json(api, "GET", f"/api/configs/{_PARAM_UID}")["draft_values"]


def test_an_untouched_list_in_a_draft_keeps_its_big_integer_when_saving_another_field(
    open_page, repo, api
):
    # 已有草稿：清單的工作副本從草稿值複製，和來源不同就整份送回——送回的要是草稿裡的位數。
    _draft_via_api(repo, api, f"l: [{_BIG}, 1]\nk: 1\n", {"l": [_BIG, 5]})

    assert _draft_after_saving_another_field(open_page, api)["l"] == [_BIG, 5]


def test_an_untouched_scalar_in_a_draft_keeps_its_big_integer_when_saving_another_field(
    open_page, repo, api
):
    # 已有草稿：沒碰的欄位原樣送回草稿值（row.baseline）。
    _draft_via_api(repo, api, "n: 1\nk: 1\n", {"n": _BIG})

    assert _draft_after_saving_another_field(open_page, api)["n"] == _BIG


def test_an_untouched_list_with_a_big_integer_is_not_sent(open_page, repo):
    # 護欄（第 4 例，修之前就綠）：清單沒改就不送，大整數那一行逐位元組不變。
    written, sent = _written_after_editing(open_page, repo, f"l: [{_BIG}, 1]\nk: 1\n", {"k": "2"})

    assert ('"l"' in sent, written) == (False, f"l: [{_BIG}, 1]\nk: 2\n")


def test_a_big_integer_changed_to_its_double_neighbour_is_written_as_typed(open_page, repo):
    # 護欄（修之前就綠）：把 l[0] 改成 …992——雙精度下和 …993 相等，但它是使用者打的另一個數，照寫。
    # 要同時改 l[1]：只改 l[0] 時修之前整列不算改過、儲存停用。
    content = f"l: [{_BIG}, 1]\n"
    written, sent = _written_after_editing(
        open_page, repo, content, {"l[0]": str(_NEAR), "l[1]": "2"}
    )

    assert written == f"l: [{_NEAR}, 2]\n", sent


# ── 只經 merge 繼承的鍵沒改，進版後不多一行本地覆蓋（#474）─────────────────────────────────
# 清單元素是帶 `<<` 的物件時，元素底下的列由最外層清單擁有：改了元素裡任何一個鍵就整份清單送出，
# 繼承來的鍵也在裡面（`web/index.html` 的 `collectRows`）。使用者沒改那個鍵，目標檔就不該多一行
# 本地覆蓋（需求檔 §5.2「僅改動使用者實際修改的部分」）。


def test_editing_a_sibling_in_a_merged_list_element_adds_no_local_line(open_page, repo):
    # 第 3 例：只把 items[0].m 改成 2；目標檔只有 m 那一行變。
    content = "base: &b\n  k: 1\nitems:\n  - <<: *b\n    m: 1\n"
    written, sent = _written_after_editing(open_page, repo, content, {"items[0].m": "2"})

    assert written == content.replace("    m: 1\n", "    m: 2\n"), sent


# ── 在只經 merge 繼承的物件裡改一個欄位，進版後 anchor 與其他繼承者不動（#481）────────────────────
# 物件不在清單裡時，欄位表每一格各自一列，改了只送那一格的路徑（`der.k.a`）。`k` 只經 `<<: *b`
# 繼承，使用者改的是 `der` 那一格：`base` 與 `other` 不是他改的，不能跟著變（需求檔 §5.2「僅改動
# 使用者實際修改的部分」）。


def test_editing_a_field_inside_an_inherited_object_leaves_the_anchor_alone(open_page, repo):
    # 第 5 條：只把 der 底下的 k.a 改成 2；base 那幾行逐字不變，other 讀回不變。
    content = "base: &b\n  k:\n    a: 1\nder:\n  <<: *b\n  m: 1\nother:\n  <<: *b\n"
    written, sent = _written_after_editing(open_page, repo, content, {"der.k.a": "2"})
    read = core_parse.values(core_parse.parse(written, "yaml"))

    assert (
        written.startswith("base: &b\n  k:\n    a: 1\nder:\n"),
        written.endswith("other:\n  <<: *b\n"),
        read["der"]["k"]["a"],
        read["other"]["k"]["a"],
    ) == (True, True, 2, 1), sent


# ── 頁面改清單裡帶 `<<` 的物件，進版後來源物件的註解只寫一次（#482）──────────────────────────
# 清單元素底下的列由最外層清單擁有：改了 `items[0].k.a` 就整份清單送出，繼承來的 `k` 也在裡面（#474
# 那段）。註解屬於 `base` 那份（需求檔 §5.2「保留原檔的註解……僅改動使用者實際修改的部分」），不能在
# `items[0]` 底下再寫一次。


def test_editing_an_inherited_object_in_a_list_writes_its_comment_once(open_page, repo):
    # 第 3 條：只把 items[0].k.a 改成 2；`# 原值` 只出現一次、base 那幾行逐字不變、讀回新值。
    content = "base: &b\n  k:\n    a: 1  # 原值\nitems:\n- <<: *b\n  m: 1\n"
    written, sent = _written_after_editing(open_page, repo, content, {"items[0].k.a": "2"})
    read = core_parse.values(core_parse.parse(written, "yaml"))

    assert (
        written.count("# 原值"),
        written.startswith("base: &b\n  k:\n    a: 1  # 原值\n"),
        read["items"][0]["k"]["a"],
    ) == (1, True, 2), sent


# ── 頁面改 INI 逗號清單的一格，進版後仍是清單（#484）──────────────────────────────────────────
# configobj 把 `a = 1, 2` 讀成清單，欄位表每一格一列；改了任何一格就整份清單送出。寫回照
# configobj 的清單寫法（需求檔 §5.2「僅改動使用者實際修改的部分」、§7.5.1 型別由系統決定）。


def test_editing_one_element_of_an_ini_comma_list_keeps_it_a_list(open_page, repo):
    # 只把 s.a[1] 改成 3；目標檔只有那一格變（修之前寫成 `a = "['1', '3']"`）。
    written, sent = _written_after_editing(
        open_page, repo, "[s]\na = 1, 2\n", {"s.a[1]": "3"}, "ini"
    )

    assert written == "[s]\na = 1, 3\n", sent


# ── 處置與進版後回到的欄位表跟著回到一致（人工驗收 U27、U28 的回歸，F12）────────────
# 成功之後頁面同時要清單（樹）與這一份的內容（回到的欄位表）。欄位表標頭的狀態與偏離橫幅讀的是
# 清單；清單比內容晚回來時，欄位表照舊的清單畫成「偏離」，之後樹重畫也帶不到它。驗收環境份數多、
# 清單重掃慢，每次都中；這裡把「清單最後才回來」固定下來，不靠機器快慢。


def _track_requests(page) -> None:
    """之後頁面每發一次 fetch 都記下網址（__asked）；清單以外還沒回來、或內容還沒讀完的件數記在
    __pending。只記，請求照常送出（apiFetch 每次呼叫時才取全域的 fetch）。"""
    page.evaluate(
        """() => {
          window.__asked = [];
          window.__pending = 0;
          const settle = (promise) => {
            window.__pending += 1;
            return promise.finally(() => { window.__pending -= 1; });
          };
          const fetch_ = window.fetch;
          window.fetch = (url, init) => {
            window.__asked.push(String(url));
            const answer = fetch_(url, init);
            return String(url).endsWith("/api/configs") ? answer : settle(answer);
          };
          const json = Response.prototype.json;
          Response.prototype.json = function () { return settle(json.call(this)); };
        }"""
    )


def _list_answers_last(page, held, release) -> None:
    """清單（`GET /api/configs`，已由 `_hold` 扣住）等頁面別的請求都回來、讀完才放。

    頁面同時要了清單與這一份的內容 → 內容先回來、欄位表先畫上去，清單最後到。頁面若等清單回來才去
    要內容，那時路上沒有別的，清單立刻放行——不會互等。不靠時間：JS 一段跑完才輪到下一段，件數
    歸零時，讀完內容接著做的事（畫欄位表）也已經做完了。最後等清單那一發真的到了 `_hold` 手上再放。
    """
    page.wait_for_function(
        "() => window.__asked.some((url) => url.endsWith('/api/configs')) && window.__pending === 0"
    )
    for _ in range(500):
        if held:
            break
        page.wait_for_timeout(10)
    # 扣不到就放行的話，「清單最後才回來」悄悄不成立，舊寫法也可能剛好綠——寧可紅。
    assert held, "清單（GET /api/configs）5 秒內沒有被 _hold 扣住，驗不到「清單最後才回來」"
    release()


_PANEL_DRIFT_BANNER = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='drift-banner']"


def _wait_for_the_panel_to_say_in_sync(page) -> None:
    """樹先回到一致，再等回到的欄位表標頭也寫「一致」。進版前欄位表就開著，只讀一次會讀到重畫前的
    舊區塊，所以要等；畫成舊狀態的話它永遠不會變，等到逾時就是紅燈。"""
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] [data-state='in_sync']")
    page.wait_for_selector(
        f"[data-testid='panel-status-{_PARAM_UID}']:has-text('一致')", timeout=15_000
    )


def test_overwrite_returns_the_open_panel_to_in_sync_even_when_the_list_answers_last(
    open_page, repo
):
    # U27：樹與結果橫幅寫一致，回到的欄位表卻仍寫「偏離」、留著偏離橫幅與「檢視差異」。
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())
    _track_requests(page)
    held, release = _hold(page, "**/api/configs", method="GET")

    page.click("[data-testid='resolve-overwrite']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")
    _list_answers_last(page, held, release)

    _wait_for_the_panel_to_say_in_sync(page)
    assert page.query_selector(_PANEL_DRIFT_BANNER) is None  # 「檢視差異」在橫幅裡，一起沒了


def test_adopt_returns_the_open_panel_to_in_sync_even_when_the_list_answers_last(open_page, repo):
    # U28：同上，處置換成「將目標現況納入來源」（先 W6 確認，F13）。
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())
    _track_requests(page)
    held, release = _hold(page, "**/api/configs", method="GET")

    _adopt_and_confirm(page)
    _list_answers_last(page, held, release)

    _wait_for_the_panel_to_say_in_sync(page)
    assert page.query_selector(_PANEL_DRIFT_BANNER) is None  # 「檢視差異」在橫幅裡，一起沒了


def test_promoting_a_drifted_config_returns_its_open_panel_to_in_sync_when_the_list_answers_last(
    open_page, repo
):
    # 進版會把目標寫成來源（U29 的路：偏離 → 改正 → 進版），回到的欄位表也要跟著寫一致。
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_panel(open_page())
    page.fill(f"{_row('count')} input", "5")
    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save']")
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    _track_requests(page)
    held, release = _hold(page, "**/api/configs", method="GET")

    page.click("[data-testid='promote-all']")
    _list_answers_last(page, held, release)

    _wait_for_the_panel_to_say_in_sync(page)
    assert page.query_selector(_PANEL_DRIFT_BANNER) is None  # 「檢視差異」在橫幅裡，一起沒了


def test_editing_a_target_behind_the_interface_shows_the_right_diff(open_page, repo):
    # AC4：以 vim 直接改目標檔 → 「檢查差異」後判定為偏離，且差異內容正確。
    targets = _listing_many(repo, {"a": "count: 3\n"})
    page = _open_panel(open_page())
    assert page.query_selector("[data-testid='drift-banner']") is None

    targets["a"].write_text("count: 4\n", encoding="utf-8")  # 介面外的修改
    page.get_by_role("button", name="檢查差異").click()

    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] [data-state='drift']")
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector("[data-testid='panel-diff']")
    page.click("[data-testid='panel-diff']")
    page.wait_for_selector("[data-testid='diff-row-count']")
    target_value = "[data-testid='diff-row-count'] [data-testid='diff-target-value']"
    assert page.inner_text(target_value) == "4"


def test_editing_a_target_with_vim_shows_the_right_diff(open_page, repo):
    # v0.5.0 檢查點 1 原文寫「以 vim 直接修改」（#353）：用真的 vim（測試映像裡的 vim.tiny，不讀
    # 任何設定檔）在介面外改目標檔，不以直接寫檔代替；改完按「檢查差異」→ 偏離，目標側是 4。
    targets = _listing_many(repo, {"a": "count: 3\n"})
    page = _open_panel(open_page())
    assert page.query_selector("[data-testid='drift-banner']") is None

    subprocess.run(
        ["vim.tiny", "-u", "NONE", "-e", "-s", "-c", "%s/count: 3/count: 4/", "-c", "wq",
         str(targets["a"])],
        stdin=subprocess.DEVNULL, check=True, timeout=30,
    )
    page.get_by_role("button", name="檢查差異").click()

    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] [data-state='drift']")
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector("[data-testid='panel-diff']")
    page.click("[data-testid='panel-diff']")
    page.wait_for_selector("[data-testid='diff-row-count']")
    target_value = "[data-testid='diff-row-count'] [data-testid='diff-target-value']"
    assert page.inner_text(target_value) == "4"


def test_group_nodes_roll_up_the_most_severe_state_of_their_children(open_page, listing):
    # AC6：父節點彙總子節點最嚴重的狀態（偏離 > 未部署 > 一致）：navigation 只有 a（一致）→ 一致；
    # 未分群有 b（偏離）與 c（未部署）→ 偏離。
    listing("a", "b", "c")
    page = _enter_identity(open_page())

    dot = "[data-testid='group-status-dot']"
    nav = page.get_attribute(f"[data-testid='tree-group-navigation'] {dot}", "data-state")
    ungrouped = page.get_attribute(f"[data-testid='tree-group-ungrouped'] {dot}", "data-state")
    assert (nav, ungrouped) == ("in_sync", "drift")


def test_a_group_with_a_missing_child_rolls_up_to_missing_not_in_sync(open_page, listing, repo):
    # 上一則驗了「偏離 > 未部署」；「未部署 > 一致」沒有同一個父節點驗過（v0.5.0 檢查點 2、
    # v0.6.0 檢查點 1，#353）：navigation 群組裡放 a（一致）與 c（未部署）→ 群組是未部署。
    listing("a", "c")
    listed = repo / "config-list.toml"
    listed.write_text(
        listed.read_text(encoding="utf-8").replace("groups   = []", 'groups   = ["navigation"]'),
        encoding="utf-8",
    )
    page = _enter_identity(open_page())

    state = page.get_attribute(
        "[data-testid='tree-group-navigation'] [data-testid='group-status-dot']", "data-state"
    )

    assert state == "missing"


def test_a_host_node_rolls_up_the_most_severe_state_of_its_configs(open_page, listing):
    # 依主機排列時，主機節點也彙總最嚴重的狀態（v0.6.0 檢查點 1「父節點彙總最嚴重狀態」，#353）：
    # amr01 底下有一致、偏離、未部署各一份 → 主機節點是偏離。原本只驗了全部一致的主機。
    listing("a", "b", "c")
    page = _enter_identity(open_page())
    page.select_option("[data-testid='tree-layout']", "host")
    page.wait_for_selector("[data-testid='tree-host-amr01']")

    state = page.get_attribute(
        "[data-testid='tree-host-amr01'] > h2 [data-testid='group-status-dot']", "data-state"
    )

    assert state == "drift"


# ── W6 單一編輯階段（#33）────────────────────────────────────────────────────
# 一次只允許一個編輯階段（§7.2.2、ADR-00000014）：第二個分頁唯讀、指名持有者與開始時間；會寫入的
# 控制項不出現（不是停用）；不提供強制接管。


def test_a_second_tab_is_read_only_and_names_the_holder(open_page, listing):
    # 同一個人開第二個分頁：第一個持有編輯階段，第二個唯讀、橫幅指名持有者與開始時間。
    listing("a")
    holder = _enter_identity(open_page())
    holder.wait_for_selector("[data-testid='promote-all']", state="visible")

    second = open_page(same_browser_as=holder)  # 同一瀏覽器的分頁：有身分 → 進清單 → 取階段被拒
    second.wait_for_selector("[data-testid='readonly-banner']", state="visible")

    banner = second.inner_text("[data-testid='readonly-banner']")
    assert "陳小明" in banner and "ming@example.com" in banner and "起編輯中" in banner
    assert second.is_hidden("[data-testid='promote-all']")
    second.dblclick("[data-testid='tree-item-mfz3k9q1']")
    second.wait_for_selector("[data-testid='panel-mfz3k9q1']", state="visible")
    assert second.is_hidden("[data-testid='panel-save']")
    assert holder.is_visible("[data-testid='promote-all']")  # 持有者不受影響


def test_the_read_only_banner_shows_when_the_holder_started_editing(open_page, listing):
    # v0.6.0 檢查點 2「指名持有者與開始時間」的開始時間（#353）：上一則只看「起編輯中」幾個字，
    # 時間是空的或錯的照樣會過。期望值不照頁面的格式化再算一次（那會跟著頁面一起錯）：橫幅上的
    # 時間要落在持有者打開頁面之前、讀到橫幅之後這段之間。
    listing("a")
    before = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    holder = _enter_identity(open_page())
    holder.wait_for_selector("[data-testid='promote-all']", state="visible")
    second = open_page(same_browser_as=holder)
    second.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    banner = second.inner_text("[data-testid='readonly-banner']")
    after = datetime.datetime.now(datetime.UTC)

    shown = re.search(r"自 (\d{4})/(\d{1,2})/(\d{1,2}) (\d{1,2}):(\d{2}):(\d{2}) 起編輯中", banner)
    year, month, day, hour, minute, second_of = (int(part) for part in shown.groups())
    # hour12: false 在有的瀏覽器把午夜寫成 24 點（同一天），取 24 的餘數。
    local = datetime.datetime(year, month, day, hour % 24, minute, second_of, tzinfo=datetime.UTC)
    offset = second.evaluate("new Date().getTimezoneOffset()")  # 分鐘，UTC 減瀏覽器所在時區
    started = local + datetime.timedelta(minutes=offset)
    assert before <= started <= after


def test_entering_another_identity_while_someone_holds_the_session_is_read_only(open_page, listing):
    # 另一個瀏覽器（另一個人）在有人持有階段時進來：先看到身分輸入頁（身分不沿用別人的，#288），
    # 填了自己的身分後後端擋下進入編輯（409），前端以唯讀進清單並說明是誰；重新整理仍回身分表單。
    listing("a")
    _enter_identity(open_page())
    second = open_page()
    second.wait_for_selector("[data-testid='identity-form']", state="visible")
    _fill_identity(second, "林巡檢")

    second.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    assert "陳小明" in second.inner_text("[data-testid='readonly-banner']")
    assert second.inner_text("[data-testid='current-role']") == "唯讀"
    assert second.is_hidden("[data-testid='promote-all']")

    second.reload()
    second.wait_for_selector("[data-testid='identity-form']", state="visible")


def test_when_the_holder_leaves_the_next_person_can_edit(open_page, listing):
    # 正常關閉頁面主動釋放（pagehide）→ 下一個人重新整理、填自己的身分即可取得編輯階段。
    listing("a")
    holder = _enter_identity(open_page())
    holder.wait_for_selector("[data-testid='promote-all']", state="visible")
    second = open_page()
    second.wait_for_selector("[data-testid='identity-form']", state="visible")
    _fill_identity(second, "林巡檢")
    second.wait_for_selector("[data-testid='readonly-banner']", state="visible")

    holder.evaluate("window.dispatchEvent(new Event('pagehide'))")
    second.wait_for_timeout(300)
    second.reload()

    second.wait_for_selector("[data-testid='identity-form']", state="visible")
    _fill_identity(second, "林巡檢")
    second.wait_for_selector("[data-testid='config-tree']", state="visible")
    second.wait_for_selector("[data-testid='promote-all']", state="visible")
    assert second.is_hidden("[data-testid='readonly-banner']")
    assert second.inner_text("[data-testid='current-role']").startswith("林巡檢")


def test_when_the_holder_closes_the_tab_the_next_person_can_edit(open_page, listing):
    # v0.6.0 檢查點 2「持有者關閉分頁後第二個分頁可取得編輯權」（#353）：上一則是對持有者頁面送出
    # pagehide 事件，頁面其實沒有關。這一則真的關掉持有者的分頁，看另一個分頁重新整理後能不能取得。
    listing("a")
    holder = _enter_identity(open_page())
    holder.wait_for_selector("[data-testid='promote-all']", state="visible")
    second = open_page()
    second.wait_for_selector("[data-testid='identity-form']", state="visible")
    _fill_identity(second, "林巡檢")
    second.wait_for_selector("[data-testid='readonly-banner']", state="visible")

    holder.close()
    second.wait_for_timeout(300)
    second.reload()
    second.wait_for_selector("[data-testid='identity-form']", state="visible")
    _fill_identity(second, "林巡檢")
    second.wait_for_selector("[data-testid='config-tree']", state="visible")

    second.wait_for_selector("[data-testid='promote-all']", state="visible")
    assert second.is_hidden("[data-testid='readonly-banner']")


def _holder_and_viewer(open_page, repo) -> tuple:
    """（持有編輯權、有一份草稿的頁面, 另一個瀏覽器裡以自己的身分唯讀的頁面）。"""
    _listing_many(repo, {"a": "count: 3\n"})
    holder = _holding_page(open_page)
    _save_draft_for(holder, _PARAM_UID, "count", "4")
    viewer = open_page()
    viewer.wait_for_selector("[data-testid='identity-form']", state="visible")
    _fill_identity(viewer, "林巡檢")
    viewer.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    return holder, viewer


def _after_reloading(viewer) -> tuple:
    """另一個瀏覽器重新整理、填自己的身分之後：（橫幅說目前由持有者編輯中, 看得到進版鈕）。"""
    banner, promote = "[data-testid='readonly-banner']", "[data-testid='promote-all']"
    viewer.reload()
    viewer.wait_for_selector("[data-testid='identity-form']", state="visible")
    _fill_identity(viewer, "林巡檢")
    viewer.wait_for_selector(f"{banner}:visible, {promote}:visible")
    return f"目前由 {_NAME}" in viewer.inner_text(banner), viewer.is_visible(promote)


def test_after_the_holder_promotes_another_browser_is_still_read_only(open_page, repo):
    # 說明頁「進版之後對方仍持有編輯權」的依據（#446）：進版成功不放出編輯權。
    holder, viewer = _holder_and_viewer(open_page, repo)

    holder.click("[data-testid='promote-all']")
    holder.wait_for_selector("[data-testid='promote-done']:has-text('已進版')")

    assert _after_reloading(viewer) == (True, False)


def test_after_the_holder_discards_every_draft_another_browser_is_still_read_only(open_page, repo):
    # 說明頁「捨棄之後對方仍持有編輯權」的依據（#446）：捨棄全部草稿不放出編輯權。
    holder, viewer = _holder_and_viewer(open_page, repo)

    holder.click("[data-testid='discard-all']")
    holder.wait_for_selector("[data-testid='confirm-dialog'][open]")
    holder.click("[data-testid='confirm-ok']")
    holder.wait_for_selector("[data-testid='promote-done']:has-text('已捨棄全部草稿')")

    assert _after_reloading(viewer) == (True, False)


# ── W2 解除納管的介面入口（#287）────────────────────────────────────────────
# 後端端點是 #28；這裡是介面上的入口。不可逆操作先二次確認、寫出實際會發生的事（設計原則 2）。

_UNMANAGE = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-unmanage']"


def _commit_listing(repo) -> None:
    """把夾具直接寫進 repo 的清單與來源複本提交進 git——真實流程裡納管一定有這一筆，
    解除納管要從索引拿掉來源複本，沒被追蹤的檔案拿不掉。"""
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=seed", "-c", "user.email=s@e.x",
         "commit", "-q", "-m", "chore: 種下夾具"],
        check=True,
    )


def test_unmanaging_asks_first_then_removes_the_config_and_keeps_the_target(open_page, repo):
    targets = _listing_many(repo, {"p": "count: 3\n", "q": "count: 5\n"})
    _commit_listing(repo)
    page = _open_panel(open_page())

    page.click(_UNMANAGE)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    said = page.inner_text("[data-testid='confirm-body']")
    assert "目標檔案" in said and "保留" in said and "歷史" in said
    page.click("[data-testid='confirm-cancel']")
    assert page.is_visible(f"[data-testid='tree-item-{_PARAM_UID}']")

    page.click(_UNMANAGE)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}']", state="detached")
    assert page.query_selector(f"[data-testid='panel-{_PARAM_UID}']") is None
    assert page.is_visible(f"[data-testid='tree-item-{_SECOND_UID}']")  # 另一份不受影響
    assert str(targets["p"]) in page.inner_text("[data-testid='promote-done']")
    assert targets["p"].read_text(encoding="utf-8") == "count: 3\n"  # 目標一個位元組都不動
    assert _PARAM_UID not in (repo / "config-list.toml").read_text(encoding="utf-8")
    assert _git_log(repo, 1) == [f"unmanage({_PARAM_UID}): 解除管理（p@amr01）|陳小明"]


def test_unmanaging_a_config_with_a_pending_draft_is_refused_with_the_reason(open_page, repo):
    # 有未進版的草稿時擋下、說明要先進版或捨棄；項目仍在樹上。
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page())
    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")

    page.click(_UNMANAGE)
    page.click("[data-testid='confirm-ok']")

    page.wait_for_selector("[data-testid='promote-error']", state="visible")
    assert "草稿" in page.inner_text("[data-testid='promote-error']")
    assert page.is_visible(f"[data-testid='tree-item-{_PARAM_UID}']")
    assert _PARAM_UID in (repo / "config-list.toml").read_text(encoding="utf-8")


def test_a_raw_config_can_be_unmanaged_too(open_page, repo):
    # 入口在區塊標頭：沒有欄位表的 raw 也拿得到。
    _listing_with(repo, "whatever: [not parsed\n", fmt="raw")
    page = _open_panel(open_page())

    assert page.is_visible(_UNMANAGE)


def test_the_unmanage_entry_is_absent_while_read_only(open_page, listing):
    # 沒拿到編輯階段的分頁是唯讀：會寫入的控制項不出現（不是停用）。
    listing("a")
    holder = _enter_identity(open_page())
    holder.wait_for_selector("[data-testid='promote-all']", state="visible")
    second = open_page(same_browser_as=holder)
    second.wait_for_selector("[data-testid='readonly-banner']", state="visible")

    second.dblclick("[data-testid='tree-item-mfz3k9q1']")
    second.wait_for_selector("[data-testid='panel-mfz3k9q1']", state="visible")

    assert second.is_hidden("[data-testid='panel-mfz3k9q1'] [data-testid='panel-unmanage']")
    assert holder.is_hidden("[data-testid='readonly-banner']")


def test_reloading_the_holders_own_tab_keeps_editing_and_shows_who_it_is(open_page, listing):
    # 人工驗證 U38：重新整理時舊頁面先釋放、新頁面再取回。取回後標頭要是身分與角色、不是「唯讀」，
    # 沒有唯讀橫幅，會寫入的入口還在。再重新整理一次也一樣。
    listing("a")
    page = open_page()
    page.click("[data-testid='role-toggle'] button[data-role='developer']")
    _enter_identity(page)
    page.wait_for_selector("[data-testid='promote-all']", state="visible")

    for _ in range(2):
        page.evaluate("window.dispatchEvent(new Event('pagehide'))")  # 卸載時的釋放先送達
        page.wait_for_timeout(300)
        page.reload()
        page.wait_for_selector("[data-testid='config-tree']", state="visible")
        page.wait_for_selector("[data-testid='promote-all']", state="visible")

        assert page.inner_text("[data-testid='current-role']") == f"{_NAME}・開發者"
        assert page.is_hidden("[data-testid='readonly-banner']")
        assert page.get_attribute("body", "data-readonly") == "false"
        assert page.is_visible("[data-testid='open-whitelist']")


def test_getting_the_session_back_puts_the_identity_back_in_the_header(open_page, listing):
    # 轉唯讀時標頭改成「唯讀」；之後只要又拿到編輯階段，標頭就要改回身分——否則畫面說唯讀、
    # 實際上卻可以編輯（人工驗證 U38 看到的就是這個）。
    listing("a")
    page = _enter_identity(open_page())
    page.wait_for_selector("[data-testid='promote-all']", state="visible")

    page.evaluate("setReadonly(null, null, '暫時取不到')")
    assert page.inner_text("[data-testid='current-role']") == "唯讀"
    page.evaluate("setEditing()")

    assert page.inner_text("[data-testid='current-role']") == f"{_NAME}・一般使用者"
    assert page.is_hidden("[data-testid='readonly-banner']")


def test_a_release_that_arrives_after_the_reload_does_not_take_the_session_away(
    open_page, listing, api
):
    # 釋放晚到的那一種順序：新頁面先拿存著的識別碼接續成功，舊頁面的釋放才到。接續時識別碼已換新，
    # 晚到的釋放帶的是舊的——階段還在，這個分頁繼續可以編輯。
    listing("a")
    page = _enter_identity(open_page())
    page.wait_for_selector("[data-testid='promote-all']", state="visible")
    old_token = page.evaluate("sessionStorage.getItem('cm.session.token')")
    # 讓卸載時的釋放「還在路上」：頁面不送（記憶體裡的識別碼清掉，存著的那份還在），稍後由
    # 這裡代它送出——等於它晚到。
    page.evaluate("sessionToken = null")

    page.reload()
    # 等新頁面**接續完成**（存著的識別碼換成新的）再讓釋放「到」：進版鈕在接續的回應回來之前就
    # 看得到，只等它的話，讀識別碼時頁面可能還沒收到新的那一個（CI 上實際撞到過）。
    page.wait_for_function(
        "old => sessionStorage.getItem('cm.session.token') !== old", arg=old_token
    )
    # 由這個分頁自己的瀏覽器送（同一張票）：釋放只對取得階段的那個瀏覽器有效（F23），從別的瀏覽器
    # 送的話擋下的原因是票不對，量不到「晚到的釋放帶的是舊識別碼」。
    late = page.evaluate(
        """token => apiFetch(`${API_BASE}/api/session/lock/release`, {
          method: "POST", headers: { "content-type": "text/plain;charset=UTF-8" },
          body: JSON.stringify({ token }),
        }).then((response) => response.json())""",
        old_token,
    )

    assert late == {"released": False}
    assert _api_json(api, "GET", "/api/session/lock")["held"] is True
    assert page.evaluate("sessionStorage.getItem('cm.session.token')") != old_token
    assert page.evaluate("renewSession(sessionToken)") is True
    assert page.get_attribute("body", "data-readonly") == "false"


# ── 寫入只接受持有編輯權的那個分頁（F23）───────────────────────────────────────


def test_a_tab_that_lost_its_editing_session_is_refused_on_save_and_turns_read_only(
    open_page, repo, api
):
    # 持有分頁不知情時失去編輯權（被釋放後另一個瀏覽器接手）→ 再按儲存：後端擋下，這個分頁轉唯讀、
    # 唯讀橫幅原樣寫出原因；草稿沒存下。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")  # 取得完成（進版鈕在取得之前就看得到）
    # 釋放但不讓頁面知道：記憶體裡的識別碼留著，像是被別處釋放了。
    page.evaluate("""() => apiFetch(`${API_BASE}/api/session/lock`, {
      method: "DELETE", headers: { "content-type": "application/json" },
      body: JSON.stringify({ token: sessionToken }),
    })""")
    other = _enter_identity(open_page())
    other.wait_for_function("() => Boolean(sessionToken)")  # 另一個瀏覽器接手了

    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(f"{_draft_dot(_PARAM_UID)}, [data-testid='readonly-banner']:visible")

    banner = page.inner_text("[data-testid='readonly-banner']")
    drafts = _api_json(api, "GET", "/api/drafts")["count"]
    assert ("編輯權已失效" in banner, page.get_attribute("body", "data-readonly"), drafts) == (
        True, "true", 0,
    )


def test_returning_to_the_list_while_holding_keeps_the_editing_token(open_page, repo):
    # 回到清單不重新接續：接續會換識別碼，還帶著舊識別碼、正在路上的寫入就會被擋。
    _listing_with(repo, "count: 3\n")
    page = _enter_identity(open_page())
    page.wait_for_selector("[data-testid='promote-all']", state="visible")
    page.wait_for_function("() => Boolean(sessionToken)")
    before = page.evaluate("sessionToken")
    resumes = []

    def note_resume(request):
        if request.url.endswith("/api/session/lock/renew") and '"resume":true' in (
            request.post_data or ""
        ):
            resumes.append(request.url)

    page.on("request", note_resume)
    page.get_by_role("button", name="納管").click()
    page.wait_for_selector("[data-testid='browse']", state="visible")

    with page.expect_response(
        lambda response: response.url.endswith("/api/configs") and response.request.method == "GET"
    ):
        page.get_by_role("button", name="返回").click()

    assert (resumes, page.evaluate("sessionToken")) == ([], before)


def test_a_late_refusal_for_an_older_token_does_not_turn_the_tab_read_only(open_page, repo):
    # 護欄：送出時用的識別碼已經不是這個分頁現在的那一個（例如回應晚到），它被擋不代表這個分頁
    # 失去編輯權——不轉唯讀、不清掉現在的識別碼。
    _listing_with(repo, "count: 3\n")
    page = _enter_identity(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    page.route("**/api/drafts", lambda route: route.fulfill(
        status=410, content_type="application/json",
        body=json.dumps({"detail": {"kind": "editing_lost", "message": "這個分頁的編輯權已失效"}}),
    ))

    readonly = page.evaluate("""async () => {
      const current = sessionToken;
      sessionToken = "an-older-token-0000";
      const pending = editFetch(`${API_BASE}/api/drafts`, { method: "DELETE" });
      sessionToken = current;
      await pending;
      return document.body.dataset.readonly;
    }""")

    assert readonly == "false"


def test_after_returning_to_the_list_the_tab_can_still_save(open_page, repo):
    # 回到清單之後識別碼還是這個分頁有效的那一個：照樣存得了草稿。
    _listing_with(repo, "count: 3\n")
    page = _enter_identity(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    page.get_by_role("button", name="納管").click()
    page.wait_for_selector("[data-testid='browse']", state="visible")
    page.get_by_role("button", name="返回").click()
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")

    page.fill(_param_value("count"), "4")
    _save(page)

    page.wait_for_selector(f"{_draft_dot(_PARAM_UID)}, [data-testid='readonly-banner']:visible")
    assert page.is_visible(_draft_dot(_PARAM_UID))


def test_a_late_refusal_of_an_older_renew_does_not_clear_the_current_token(open_page, repo):
    # 晚到的舊續期（這段時間已經換了識別碼）被擋，不代表現在的識別碼失效：不清掉、不轉唯讀。
    _listing_with(repo, "count: 3\n")
    page = _enter_identity(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    before = page.evaluate("sessionToken")

    page.evaluate("renewSession('an-older-token-0000')")

    assert (page.get_attribute("body", "data-readonly"), page.evaluate("sessionToken")) == (
        "false", before,
    )


# ── 退出（F3）──────────────────────────────────────────────────────────────────────
_EXIT = "[data-testid='exit']"
_LEFT_NOTICE = "[data-testid='session-left']"


def _holding_page(open_page, **options):
    """一個持有編輯權的頁面（取得完成；進版鈕在取得之前就看得到，不能只等它）。"""
    page = _enter_identity(open_page(**options))
    page.wait_for_function("() => Boolean(sessionToken)")
    return page


def _exit_and_confirm(page):
    page.click(_EXIT)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")


def _cannot_announce(page):
    """讓這一頁存不進 localStorage（例如私密視窗）：它退出時通知送不出去，其他分頁走退回的那條路
    ——下一次跟後端溝通時才知道。只換這一頁自己的 setItem，其他分頁照常。"""
    page.evaluate(
        "() => { Storage.prototype.setItem = () => { throw new Error('QuotaExceededError'); }; }"
    )



# ── F24：退出鈕的進行中分兩段 ─────────────────────────────────────────────────────
# 先問後端要不要確認（「確認退出條件中…」）；確認框開著時退出鈕還原「退出」；真正退出才「退出中…」。

_EXIT_HELD = "**/api/session"


def _page_with_a_draft(open_page, repo):
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    return page


def test_the_exit_button_says_exit_while_the_confirm_dialog_waits(open_page, repo):
    # F24：確認框開著、人還沒選，退出鈕不能寫「退出中…」——那看起來像已經在退出。
    page = _page_with_a_draft(open_page, repo)

    page.click(_EXIT)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    assert page.inner_text(_EXIT) == "退出"
    assert not _busy(page, _EXIT)
    page.click("[data-testid='confirm-cancel']")


def test_cancelling_the_exit_leaves_the_button_usable(open_page, repo):
    page = _page_with_a_draft(open_page, repo)
    page.click(_EXIT)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    page.click("[data-testid='confirm-cancel']")

    page.wait_for_selector("[data-testid='confirm-dialog']:not([open])", state="attached")
    assert (page.inner_text(_EXIT), _busy(page, _EXIT)) == ("退出", False)
    page.click(_EXIT)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")  # 可以再按
    page.click("[data-testid='confirm-cancel']")


def test_the_exit_button_is_busy_only_while_the_confirmed_exit_is_being_sent(open_page, repo):
    # 第一發（問要不要確認）寫「確認退出條件中…」；確認之後真正送出那一發才「退出中…」。
    page = _page_with_a_draft(open_page, repo)
    held, release = _hold(page, _EXIT_HELD, method="DELETE")

    page.click(_EXIT)
    page.wait_for_selector(f"{_EXIT}[aria-busy='true']")
    assert page.inner_text(_EXIT) == "確認退出條件中…"
    release()
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    assert (page.inner_text(_EXIT), _busy(page, _EXIT)) == ("退出", False)

    held, release = _hold(page, _EXIT_HELD, method="DELETE")
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector(f"{_EXIT}[aria-busy='true']")
    assert page.inner_text(_EXIT) == "退出中…"
    release()

    page.wait_for_selector("[data-testid='identity-form']", state="visible")


def test_exiting_with_nothing_to_lose_does_not_open_a_dialog_and_shows_the_probe_text(
    open_page, listing
):
    # 不需確認：第一發期間寫「確認退出條件中…」，沒有確認框，直接回身分輸入頁。
    listing("a")
    page = _holding_page(open_page)
    held, release = _hold(page, _EXIT_HELD, method="DELETE")

    page.click(_EXIT)
    page.wait_for_selector(f"{_EXIT}[aria-busy='true']")
    assert page.inner_text(_EXIT) == "確認退出條件中…"
    release()

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert page.is_hidden("[data-testid='confirm-dialog']")


def test_a_failed_exit_probe_restores_the_button_so_it_can_be_pressed_again(open_page, listing):
    listing("a")
    page = _holding_page(open_page)
    page.route(
        _EXIT_HELD,
        lambda route: route.abort() if route.request.method == "DELETE" else route.continue_(),
    )

    page.click(_EXIT)

    page.wait_for_selector("[data-testid='exit-error']:not([hidden])")
    assert "「退出」送不出去" in page.inner_text("[data-testid='exit-error']")
    assert (page.inner_text(_EXIT), _busy(page, _EXIT)) == ("退出", False)
    assert page.is_visible("[data-testid='config-tree']")
    page.unroute(_EXIT_HELD)
    page.click(_EXIT)  # 可以再按：這次送得出去
    page.wait_for_selector("[data-testid='identity-form']", state="visible")


# ── F25：身分輸入頁問不到後端 ─────────────────────────────────────────────────────

_UNREACHABLE_NOTICE = "[data-testid='backend-unreachable']"
_RETRY = "[data-testid='backend-retry']"


def test_the_identity_page_says_it_cannot_reach_the_backend_and_offers_retry(open_page):
    # F25：載入時問模式與身分都送不出去 → 表單上方提示（不寫「離線」）＋「重試」；
    # 送出錯誤那一條仍藏著。
    page = open_page(unreachable="**/api/{mode,session}")

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    page.wait_for_selector(f"{_UNREACHABLE_NOTICE}:not([hidden])")
    said = page.inner_text(_UNREACHABLE_NOTICE)
    assert "送不出去" in said and "重試" in said
    assert "離線" not in said
    assert page.is_visible(_RETRY)
    assert page.is_hidden("[data-testid='identity-error']")


def test_a_backend_that_answers_but_is_broken_is_reported_by_its_status(open_page):
    page = open_page()
    page.route(
        "**/api/mode",
        lambda route: route.fulfill(
            status=502, content_type="text/html", body="<h1>Bad Gateway</h1>"
        ),
    )

    page.reload()

    page.wait_for_selector(f"{_UNREACHABLE_NOTICE}:not([hidden])")
    said = page.inner_text(_UNREACHABLE_NOTICE)
    assert "後端回了 502" in said and "查看後端服務的紀錄" in said
    assert "送不出去" not in said


def test_retry_asks_the_backend_again_and_clears_the_notice(open_page, api):
    # 提示出現 → 後端回來 → 按「重試」→ 提示消失、模式徽章也重問到了。
    page = open_page(unreachable="**/api/{mode,session}")
    page.wait_for_selector(f"{_UNREACHABLE_NOTICE}:not([hidden])")
    page.unroute("**/api/{mode,session}")

    page.click(_RETRY)

    page.wait_for_selector(f"{_UNREACHABLE_NOTICE}[hidden]", state="attached")
    assert page.get_attribute("body", "data-mode") is not None
    assert page.is_visible("[data-testid='identity-form']")  # 沒有身分：仍留在表單，不自動進清單


def test_retry_with_a_remembered_identity_goes_to_the_list(open_page, api):
    page = open_page(unreachable="**/api/{mode,session}", identity=_REMEMBERED)
    page.wait_for_selector(f"{_UNREACHABLE_NOTICE}:not([hidden])")
    page.unroute("**/api/{mode,session}")

    page.click(_RETRY)

    page.wait_for_selector("[data-testid='config-tree']", state="visible")


def test_retry_shows_it_is_running_and_reports_the_new_failure(open_page):
    page = open_page(unreachable="**/api/{mode,session}")
    page.wait_for_selector(f"{_UNREACHABLE_NOTICE}:not([hidden])")
    held, release = _hold(page, "**/api/mode", method="GET")

    page.click(_RETRY)

    page.wait_for_selector(f"{_RETRY}[aria-busy='true']")
    assert page.inner_text(_RETRY) == "重試中…"
    release()
    page.wait_for_selector(f"{_RETRY}:not([aria-busy])")
    page.wait_for_selector(f"{_UNREACHABLE_NOTICE}:not([hidden])")  # 身分那一發仍送不出去：提示還在
    assert page.is_visible("[data-testid='identity-form']")


def test_retry_keeps_what_was_typed_into_the_form(open_page):
    page = open_page(unreachable="**/api/{mode,session}")
    page.wait_for_selector(f"{_UNREACHABLE_NOTICE}:not([hidden])")
    page.fill("[data-testid='identity-name']", "王測試")
    page.fill("[data-testid='identity-email']", "wang@example.com")
    page.click("[data-testid='role-toggle'] button[data-role='developer']")

    page.click(_RETRY)
    page.wait_for_selector(f"{_RETRY}:not([aria-busy])")

    assert page.input_value("[data-testid='identity-name']") == "王測試"
    assert page.input_value("[data-testid='identity-email']") == "wang@example.com"
    developer = "[data-testid='role-toggle'] button[data-role='developer']"
    assert page.get_attribute(developer, "aria-pressed") == "true"


def test_only_the_request_that_failed_is_reported(open_page):
    # 模式問不到、身分問得到：提示只寫模式那一項；反過來只寫身分那一項。
    page = open_page(unreachable="**/api/mode")
    page.wait_for_selector(f"{_UNREACHABLE_NOTICE}:not([hidden])")
    said = page.inner_text(_UNREACHABLE_NOTICE)
    assert "模式" in said and "身分" not in said

    other = open_page(unreachable="**/api/session")
    other.wait_for_selector(f"{_UNREACHABLE_NOTICE}:not([hidden])")
    said = other.inner_text(_UNREACHABLE_NOTICE)
    assert "身分" in said and "模式" not in said


# ── F28：續期或寫入被 410 擋下時的唯讀原因 ─────────────────────────────────────
# 收到 410 先立刻唯讀、寫中性字；再問既有端點決定要不要換字。清 cookie 只是模擬「後端沒有這個瀏覽器
# 的紀錄」的回應，不算測過服務重啟；真實重啟留給人工重驗。

_NEUTRAL = "編輯階段已失效，這個分頁現在是唯讀。重新整理頁面以重新取得。"
_WHY_PATTERNS = ("**/api/session", "**/api/session/idle", "**/api/session/lock")


def _hold_why(page):
    """把「問原因」的三個 GET 握住不回；回 (握住的清單, 放行函式)。放行之前先等到真的握住
    （`take_held`）；放行後之後的查詢照常通過。

    `release(answer_later=True)`：握住的那幾個不放行，交回給規格自己決定何時、回什麼。
    """
    held, holding = [], {"now": True}

    def handler(route):
        if route.request.method != "GET" or not holding["now"]:
            route.continue_()
        elif hold_back(route):
            held.append(route)

    for pattern in _WHY_PATTERNS:
        page.route(pattern, handler)

    def release(answer_later: bool = False):
        waiting = take_held(page, held)
        holding["now"] = False
        if not answer_later:
            for route in waiting:
                route.continue_()
        return waiting

    return held, release


def _why_unreachable(page):
    def handler(route):
        if route.request.method == "GET":
            route.abort()
        else:
            route.continue_()

    for pattern in _WHY_PATTERNS:
        page.route(pattern, handler)


def _renew_refused(page):
    page.route(
        "**/api/session/lock/renew",
        lambda route: route.fulfill(
            status=410, content_type="application/json", body=json.dumps({"detail": "舊識別碼"})
        ),
    )


def test_a_refused_renew_turns_read_only_at_once_with_a_neutral_reason(open_page, listing):
    # 原因查詢全部握住不回：畫面不能等它們——立刻唯讀，字是中性的。
    listing("a")
    page = _holding_page(open_page)
    _renew_refused(page)
    held, release = _hold_why(page)

    page.evaluate("renewSession(sessionToken)")

    page.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    said = page.inner_text("[data-testid='readonly-banner']")
    assert _NEUTRAL in said
    for word in ("逾時", "釋放", "重啟"):
        assert word not in said
    release()


def test_a_refused_renew_whose_cause_cannot_be_asked_stays_read_only(open_page, listing):
    listing("a")
    page = _holding_page(open_page)
    _renew_refused(page)
    _why_unreachable(page)

    page.evaluate("renewSession(sessionToken)")

    page.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    page.wait_for_timeout(500)
    assert _NEUTRAL in page.inner_text("[data-testid='readonly-banner']")
    assert page.is_visible("[data-testid='config-tree']")


def test_when_the_service_no_longer_knows_the_browser_the_page_says_the_identity_is_gone(
    open_page, listing
):
    # 開發模式也要分得出來：後端回「沒有這個瀏覽器的紀錄」→ 回身分輸入頁說身分已失效，不寫逾時。
    listing("a")
    page = _holding_page(open_page, mode="development")
    page.context.clear_cookies()  # 模擬後端已沒有這張票的紀錄（不是真的重啟）

    page.evaluate("renewSession(sessionToken)")

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    told = page.inner_text(_LEFT_NOTICE)
    assert "身分已失效" in told and "逾時被回收" not in told


def test_when_someone_else_took_over_the_banner_names_them(open_page, listing):
    # 身分還在、後端說現在是別人持有 → 指名持有者與開始時間（已知的資訊），不寫逾時。
    listing("a")
    page = _holding_page(open_page)
    _renew_refused(page)
    page.route(
        "**/api/session/lock",
        lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({
                "held": True, "holder": {"name": "王測試", "email": "wang@example.com"},
                "started_at": "2026-10-28T01:00:00+00:00", "timeout_seconds": 150,
            }),
        ) if route.request.method == "GET" else route.continue_(),
    )

    page.evaluate("renewSession(sessionToken)")

    page.wait_for_selector("[data-testid='readonly-banner']:has-text('目前由')")
    said = page.inner_text("[data-testid='readonly-banner']")
    assert "王測試" in said and "起編輯中" in said
    assert "逾時被回收" not in said  # 不猜原因；持有者那句本來就說「等對方離開或逾時釋放」


def test_a_refused_renew_with_nobody_holding_keeps_the_neutral_reason(open_page, listing):
    # 身分在、沒人持有：不知道為什麼沒了，就不說原因。
    listing("a")
    page = _holding_page(open_page)
    _renew_refused(page)
    page.route(
        "**/api/session/lock",
        lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"held": False, "timeout_seconds": 150}),
        ) if route.request.method == "GET" else route.continue_(),
    )

    page.evaluate("renewSession(sessionToken)")

    page.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    page.wait_for_timeout(500)
    said = page.inner_text("[data-testid='readonly-banner']")
    assert _NEUTRAL in said
    assert "逾時" not in said and "釋放" not in said


def test_a_write_refused_as_editing_lost_follows_the_same_path(open_page, repo):
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    page.route(
        "**/api/drafts",
        lambda route: route.fulfill(
            status=410, content_type="application/json",
            body=json.dumps({
                "detail": {"kind": "editing_lost", "message": "識別碼已失效。下一步：重新整理"},
            }),
        ) if route.request.method == "POST" else route.continue_(),
    )
    held, release = _hold_why(page)
    page.fill(_param_value("count"), "4")

    _save(page)

    page.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    said = page.inner_text("[data-testid='readonly-banner']")
    assert "識別碼已失效" in said  # 後端的原因原樣在
    for word in ("逾時", "重啟"):
        assert word not in said
    release()


def test_a_late_answer_about_an_old_session_does_not_overwrite_a_new_one(open_page, listing):
    # 原因查詢握住 → 重新進入（新世代）→ 放行舊查詢 → 新狀態不被蓋掉。
    listing("a")
    page = _holding_page(open_page, mode="development")
    _renew_refused(page)
    held, release = _hold_why(page)
    token = page.evaluate("sessionToken")
    page.evaluate("renewSession(sessionToken)")
    page.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    page.unroute("**/api/session/lock/renew")
    # 410 是攔截出來的，後端其實還記著這個分頁持有：真的放掉，
    # 退出才不會被當成「另一個分頁正在編輯」而要確認。
    page.evaluate("""token => apiFetch(`${API_BASE}/api/session/lock`, {
      method: "DELETE", headers: { "content-type": "application/json" },
      body: JSON.stringify({ token }),
    })""", token)

    page.click(_EXIT)
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    late = release(answer_later=True)  # 之後的查詢照常；握住的那幾個，下面重新進入之後才回
    _enter_identity(page)
    page.wait_for_function("() => Boolean(sessionToken)")
    for route in late:
        route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"held": True, "holder": {"name": "舊", "email": "old@x"},
                             "started_at": "2026-01-01T00:00:00+00:00", "timeout_seconds": 150}),
        )
    page.wait_for_timeout(500)

    assert page.is_hidden("[data-testid='readonly-banner']")
    assert page.get_attribute("body", "data-readonly") == "false"


def test_the_exit_button_is_in_the_header_even_while_read_only(open_page, listing):
    listing("a")
    holder = _holding_page(open_page)
    viewer = open_page(same_browser_as=holder)
    viewer.wait_for_selector("[data-testid='readonly-banner']", state="visible")

    assert (holder.is_visible(_EXIT), viewer.is_visible(_EXIT)) == (True, True)


def test_exiting_with_nothing_to_lose_goes_straight_to_the_identity_page(open_page, listing, api):
    listing("a")
    page = _holding_page(open_page)

    page.click(_EXIT)

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    notice = page.inner_text(_LEFT_NOTICE)
    assert ("已退出" in notice, _api_json(api, "GET", "/api/session/lock")["held"]) == (True, False)


def test_exiting_with_a_draft_asks_first_and_cancelling_changes_nothing(open_page, repo):
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")

    page.click(_EXIT)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    body = page.inner_text("[data-testid='confirm-body']")
    page.click("[data-testid='confirm-cancel']")

    assert ("1 份" in body, page.is_visible("[data-testid='config-tree']")) == (True, True)
    assert page.inner_text("[data-testid='promote-all']") == "進版 (1)"


def test_exiting_with_only_unsaved_edits_says_those_will_be_lost(open_page, repo):
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    page.fill(_param_value("count"), "4")  # 沒有按儲存

    page.click(_EXIT)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    body = page.inner_text("[data-testid='confirm-body']")
    assert ("還沒儲存的改動將遺失" in body, "0 份" in body) == (True, False)
    page.click("[data-testid='confirm-cancel']")


def test_exiting_from_a_read_only_tab_warns_about_the_tab_that_is_editing(open_page, listing):
    listing("a")
    holder = _holding_page(open_page)
    viewer = open_page(same_browser_as=holder)
    viewer.wait_for_selector("[data-testid='readonly-banner']", state="visible")

    viewer.click(_EXIT)
    viewer.wait_for_selector("[data-testid='confirm-dialog'][open]")

    assert "另一個分頁正在編輯" in viewer.inner_text("[data-testid='confirm-body']")
    viewer.click("[data-testid='confirm-cancel']")


def test_confirming_the_exit_clears_the_drafts_and_says_how_many(open_page, repo, api):
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")

    _exit_and_confirm(page)

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    notice = page.inner_text(_LEFT_NOTICE)
    assert ("清除了 1 份" in notice, _api_json(api, "GET", "/api/drafts")["count"]) == (True, 0)


def test_after_exiting_in_development_mode_only_the_role_is_asked_again(open_page, listing):
    # 開發模式：姓名、Email 留在表單上，只要重選角色（換角色不必重打身分，§7.8.1）。
    listing("a")
    page = _holding_page(open_page, mode="development")

    page.click(_EXIT)

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    filled = (page.input_value("[data-testid='identity-name']"),
              page.input_value("[data-testid='identity-email']"))
    assert filled == (_NAME, _EMAIL)


def test_after_exiting_in_deployment_mode_the_form_is_blank(open_page, listing):
    # 部署模式：現場多人共用——退出後不留上一個人的姓名與 Email。
    listing("a")
    page = _holding_page(open_page)

    page.click(_EXIT)

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    filled = (page.input_value("[data-testid='identity-name']"),
              page.input_value("[data-testid='identity-email']"))
    assert filled == ("", "")


def test_after_exiting_the_workspace_is_empty_and_a_developer_can_edit_at_once(
    open_page, repo
):
    # 換角色：退出 → 以開發者進入 → 立刻能編輯；舊角色打開的區塊不留著。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    page.click(_EXIT)
    page.wait_for_selector("[data-testid='identity-form']", state="visible")

    page.click("[data-testid='role-toggle'] button[data-role='developer']")
    _enter_identity(page)
    page.wait_for_function("() => Boolean(sessionToken)")

    editing = page.get_attribute("body", "data-readonly")
    whitelist = page.is_visible("[data-testid='open-whitelist']")
    assert page.query_selector(f"[data-testid='panel-{_PARAM_UID}']") is None
    assert (editing, whitelist) == ("false", True)


def test_a_failed_exit_stays_on_the_main_page_with_the_reason(open_page, listing):
    listing("a")
    page = _holding_page(open_page)
    page.route("**/api/session", lambda route: route.fulfill(
        status=500, content_type="application/json",
        body=json.dumps({"detail": "服務暫時出錯。下一步：稍後再試"}),
    ) if route.request.method == "DELETE" else route.continue_())

    page.click(_EXIT)
    page.wait_for_selector("[data-testid='exit-error']", state="visible")

    assert ("服務暫時出錯" in page.inner_text("[data-testid='exit-error']"),
            page.is_visible("[data-testid='config-tree']")) == (True, True)


def test_another_tab_of_the_same_browser_learns_this_browser_has_exited(open_page, listing):
    # 持有的分頁沒收到另一個分頁的退出通知：下一次跟後端溝通（這裡直接叫續期）就回到身分輸入頁，
    # 說明是退出，不是閒置逾時。
    listing("a")
    holder = _holding_page(open_page)
    viewer = open_page(same_browser_as=holder)
    viewer.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    _cannot_announce(viewer)
    _exit_and_confirm(viewer)
    viewer.wait_for_selector("[data-testid='identity-form']", state="visible")

    holder.evaluate("renewSession(sessionToken)")

    holder.wait_for_selector("[data-testid='identity-form']", state="visible")
    told = "已退出" in holder.inner_text(_LEFT_NOTICE)
    assert (told, holder.is_hidden("[data-testid='session-timeout']")) == (True, True)


def test_the_other_tabs_of_this_browser_leave_at_once_when_one_exits(open_page, listing):
    # 一個分頁按了退出，同一個瀏覽器的其他分頁立刻一起回到身分輸入頁（使用者 10/21 選定），不等續期
    # 或閒置輪詢。唯讀分頁沒有識別碼、不續期；它的閒置輪詢也停掉（開發模式本來就沒有）。
    listing("a")
    holder = _holding_page(open_page)
    viewer = open_page(same_browser_as=holder)
    viewer.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    viewer.wait_for_function("() => idleTimer !== null")
    viewer.evaluate("stopIdleWatch()")

    holder.click(_EXIT)

    viewer.wait_for_selector("[data-testid='identity-form']", state="visible", timeout=5000)
    assert "已退出" in viewer.inner_text(_LEFT_NOTICE)


def test_a_ticket_the_service_no_longer_knows_is_not_reported_as_an_idle_timeout(
    open_page, listing
):
    # 部署模式：後端沒有這張票的紀錄（例如服務重新啟動過）——說身分已失效，不說成閒置逾時。
    listing("a")
    page = _holding_page(open_page)
    page.wait_for_function("() => idleTimer !== null")  # 部署模式的閒置監看已經開始
    page.context.clear_cookies()

    page.evaluate("idleTick(false)")

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    told = "身分已失效" in page.inner_text(_LEFT_NOTICE)
    assert (told, page.is_hidden("[data-testid='session-timeout']")) == (True, True)


def test_after_exiting_in_development_mode_an_identity_from_an_earlier_load_is_kept(
    open_page, listing
):
    # 這一頁載入時身分就是現成的（重新整理過、或第二個分頁）：表單上沒打過字，也留著姓名與 Email。
    listing("a")
    page = open_page(identity=_REMEMBERED, mode="development")
    page.wait_for_function("() => Boolean(sessionToken)")

    page.click(_EXIT)

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    filled = (page.input_value("[data-testid='identity-name']"),
              page.input_value("[data-testid='identity-email']"))
    assert filled == (_NAME, _EMAIL)


def test_the_exit_button_cannot_be_pressed_while_an_action_is_running(open_page, repo):
    # 進版跑到一半就退出，會釋放它正在用的編輯權、清掉它正在進版的草稿。
    _listing_many(repo, {"a": "count: 3\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    _held, release = _hold(page, "**/api/promote")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-all'][aria-busy='true']")
    while_running = page.is_disabled(_EXIT)

    release()

    page.wait_for_selector("[data-testid='promote-all']:not([aria-busy='true'])")
    assert (while_running, page.is_disabled(_EXIT)) == (True, False)


def test_a_panel_that_arrives_after_exiting_is_not_put_back_into_the_workspace(open_page, repo):
    # 區塊的內容還在路上就退出：晚到的回應不能把上一個身分的區塊放回工作區。
    _listing_with(repo, "count: 3\n")
    page = _holding_page(open_page)
    _held, release = _hold(page, f"**/api/configs/{_PARAM_UID}", method="GET")
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector("[data-testid='panel-loading']")
    page.click(_EXIT)
    page.wait_for_selector("[data-testid='identity-form']", state="visible")

    release()
    page.wait_for_timeout(500)

    assert page.query_selector("[data-testid='workspace'] [data-uid]") is None


def test_an_open_confirmation_closes_when_the_page_returns_to_the_identity_form(open_page, repo):
    # 確認框還開著，同一個瀏覽器的另一個分頁先退出了（通知到了這一頁）：回到身分輸入頁時確認框一起
    # 關掉——留著的話，之後按下去會以「已確認」送出，釋放之後才進來的人的編輯權、清掉他的草稿。
    _listing_with(repo, "count: 3\n")
    holder = _open_panel(open_page())
    holder.wait_for_function("() => Boolean(sessionToken)")
    holder.fill(_param_value("count"), "4")
    _save(holder)
    holder.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    viewer = open_page(same_browser_as=holder)
    viewer.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    holder.click(_EXIT)
    holder.wait_for_selector("[data-testid='confirm-dialog'][open]")

    _exit_and_confirm(viewer)

    holder.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert holder.is_hidden("[data-testid='confirm-dialog']")


def test_a_write_refused_after_another_tab_exited_says_it_was_not_written(open_page, repo, api):
    # 另一個分頁退出了、這個分頁沒收到通知就按儲存：後端擋下（F23），回到身分輸入頁時說是退出，
    # 也說剛才的改動沒有寫進去。這個分頁的續期與閒置輪詢先停掉，讓它只從這次寫入得知。
    _listing_with(repo, "count: 3\n")
    holder = _open_panel(open_page())
    holder.wait_for_function("() => Boolean(sessionToken)")
    holder.evaluate("() => { stopIdleWatch(); clearInterval(renewTimer); renewTimer = null; }")
    viewer = open_page(same_browser_as=holder)
    viewer.wait_for_selector("[data-testid='readonly-banner']", state="visible")
    _cannot_announce(viewer)
    _exit_and_confirm(viewer)
    viewer.wait_for_selector("[data-testid='identity-form']", state="visible")

    holder.fill(_param_value("count"), "4")
    _save(holder)

    holder.wait_for_selector("[data-testid='identity-form']", state="visible")
    notice = holder.inner_text(_LEFT_NOTICE)
    drafts = _api_json(api, "GET", "/api/drafts")["count"]
    assert ("已退出" in notice, "沒有寫進去" in notice, drafts) == (True, True, 0)


def test_when_the_exit_finds_an_idle_timeout_the_page_says_it_timed_out(open_page, listing):
    # 後端說按下退出時其實已閒置逾時（例如筆電睡過頭）：照閒置逾時說，不說成「已退出、沒有編輯權」。
    listing("a")
    page = _holding_page(open_page)

    def timed_out(route):
        if route.request.method != "DELETE":
            route.continue_()
            return
        answer = route.fetch()  # 真的退出（放掉編輯權），只把回答換成「其實已逾時」
        route.fulfill(response=answer, json={**answer.json(), "timed_out": True})

    page.route("**/api/session", timed_out)

    page.click(_EXIT)

    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    assert (page.is_visible("[data-testid='session-timeout']"), page.is_hidden(_LEFT_NOTICE)) == (
        True, True,
    )


# ── 人工驗證：檢查差異的回饋、窄視窗排版 ─────────────────────────────────────

_NARROW = 390  # 手機直立的寬度；工具列在這個寬度下不該拆字、不該讓頁面左右捲


def test_checking_for_differences_says_when_it_ran_and_what_it_found(open_page, repo):
    # 全部一致時按「檢查差異」原本什麼都沒變，看不出有沒有執行。現在說出檢查了幾份、結果如何。
    targets = _listing_many(repo, {"p": "count: 3\n", "q": "count: 5\n"})
    page = _enter_identity(open_page())
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}']")

    page.click("[data-testid='rescan']")
    page.wait_for_selector("[data-testid='scan-status'][data-state='done']")
    said = page.inner_text("[data-testid='scan-status']")
    assert "2 份" in said and "全部一致" in said

    targets["p"].write_text("count: 9\n", encoding="utf-8")
    targets["q"].unlink()
    page.click("[data-testid='rescan']")
    page.wait_for_function(
        "document.querySelector(\"[data-testid='scan-status']\").textContent.includes('偏離')"
    )
    said = page.inner_text("[data-testid='scan-status']")
    assert "1 份偏離" in said and "1 份未部署" in said and "全部一致" not in said


# ── 檢查結果的摘要跟著清單走（人工驗證 U30 的回報）─────────────────────────────
# 摘要原本只在按「檢查差異」時寫一次。之後任何動作重新載入清單（寫出修復、進版、處置偏離、解除
# 納管…），樹已經是新的狀態、摘要卻還停在上一次——畫面上同時寫著「一致」與「1 份未部署」。

_SCAN = "[data-testid='scan-status']"


def _scan_says(page, text: str) -> None:
    page.wait_for_function(
        "text => document.querySelector(\"[data-testid='scan-status']\")"
        ".textContent.includes(text)",
        arg=text,
    )


def test_the_summary_is_updated_after_a_missing_target_is_written_out(open_page, repo):
    # 回報的步驟：檢查差異 →「1 份未部署」→ 寫出到目標成功 → 清單回到一致，摘要也要跟著。
    _missing(repo)
    page = _open_missing(open_page)
    page.click("[data-testid='rescan']")
    _scan_says(page, "1 份未部署")

    page.click(_APPLY)
    page.wait_for_selector("[data-testid='promote-done']:not([hidden])")
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] [data-state='in_sync']")

    said = page.inner_text(_SCAN)
    assert "未部署" not in said
    assert "共 1 份" in said and "全部一致" in said
    assert page.get_attribute(_SCAN, "data-state") == "done"


def test_the_summary_follows_any_action_that_reloads_the_list(open_page, repo):
    # 不只寫出修復：解除納管那份未部署的之後，摘要的份數與結果都要是現在的。
    targets = _listing_many(repo, {"p": "count: 3\n", "q": "count: 5\n"})
    _commit_listing(repo)
    targets["q"].unlink()
    page = _enter_identity(open_page())
    page.wait_for_selector(f"[data-testid='tree-item-{_SECOND_UID}']")
    page.click("[data-testid='rescan']")
    _scan_says(page, "共 2 份：1 份未部署")
    page.dblclick(f"[data-testid='tree-item-{_SECOND_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_SECOND_UID}']", state="visible")

    page.click(f"[data-testid='panel-{_SECOND_UID}'] [data-testid='panel-unmanage']")
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector(f"[data-testid='tree-item-{_SECOND_UID}']", state="detached")

    _scan_says(page, "共 1 份：全部一致")


def test_the_summary_also_picks_up_a_change_made_outside(open_page, repo):
    # 摘要說的就是樹上現在的樣子：別的動作讓清單重新載入時發現目標被改了，摘要一起變。
    targets = _listing_many(repo, {"p": "count: 3\n"})
    page = _enter_identity(open_page())
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.click("[data-testid='rescan']")
    _scan_says(page, "全部一致")
    targets["p"].write_text("count: 9\n", encoding="utf-8")

    page.evaluate("() => { load(); }")  # 任何會重新載入清單的動作都走這裡

    _scan_says(page, "1 份偏離")
    assert "全部一致" not in page.inner_text(_SCAN)


def test_no_summary_appears_until_a_check_has_been_asked_for(open_page, repo):
    # 沒按過「檢查差異」就不出現摘要（開頁面的自動載入、其他動作的重新載入都不該憑空多出一行）。
    _missing(repo)
    page = _open_missing(open_page)

    page.click(_APPLY)
    page.wait_for_selector("[data-testid='promote-done']:not([hidden])")
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] [data-state='in_sync']")

    assert page.is_hidden(_SCAN)


def test_a_reload_that_fails_does_not_leave_the_old_summary_standing(open_page, repo):
    # 摘要寫著「全部一致」，之後重新載入失敗（讀不到清單）：不能還留著那句已經無法確認的話。
    _listing_many(repo, {"p": "count: 3\n"})
    page = _enter_identity(open_page())
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.click("[data-testid='rescan']")
    _scan_says(page, "全部一致")
    page.route("**/api/configs", lambda route: route.abort())

    page.evaluate("() => { load(); }")

    page.wait_for_selector(f"{_SCAN}[data-state='failed']")
    assert "全部一致" not in page.inner_text(_SCAN)


def test_a_failed_check_says_it_failed_instead_of_looking_finished(open_page, repo):
    _listing_many(repo, {"p": "count: 3\n"})
    page = _enter_identity(open_page())
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.route("**/api/configs", lambda route: route.abort())

    page.click("[data-testid='rescan']")

    page.wait_for_selector("[data-testid='scan-status'][data-state='failed']")
    assert "失敗" in page.inner_text("[data-testid='scan-status']")


def test_the_toolbar_fits_a_narrow_window_without_sideways_scrolling(open_page, repo):
    # 窄視窗下工具列原本逐字換行、按鈕超出畫面要橫向捲動。現在整列換行、按鈕文字不拆字、
    # 頁面不必左右捲。
    _listing_many(repo, {"p": "count: 3\n"})
    page = open_page()
    page.set_viewport_size({"width": _NARROW, "height": 800})
    page.click("[data-testid='role-toggle'] button[data-role='developer']")
    _enter_identity(page)
    page.wait_for_selector("[data-testid='promote-all']", state="visible")

    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    heights = page.eval_on_selector_all(
        "header button", "els => els.filter(e => e.offsetParent).map(e => e.offsetHeight)"
    )
    right_edges = page.eval_on_selector_all(
        "header button",
        "els => els.filter(e => e.offsetParent).map(e => e.getBoundingClientRect().right)",
    )

    assert overflow <= 0
    assert len(set(heights)) == 1  # 每顆按鈕都是一行高：文字沒有被拆成好幾行
    assert max(right_edges) <= _NARROW


# ── W2 屬性面板（#286，§7.4.4）──────────────────────────────────────────────
# 群組不是自動產生的，要有地方改。面板從區塊標頭展開，僅開發者；儲存後樹立即依新屬性重建。

_ATTRIBUTES = f"[data-testid='attributes-{_PARAM_UID}']"


def _open_attributes(page):
    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-attributes']")
    page.wait_for_selector(_ATTRIBUTES, state="visible")
    return page.locator(_ATTRIBUTES)


def _grouped(group: str, uid: str = _PARAM_UID) -> str:
    return f"[data-testid='tree-group-{group}'] [data-testid='tree-item-{uid}']"


def _in_group(page, group: str, uid: str = _PARAM_UID):
    return page.query_selector(_grouped(group, uid))


def test_a_developer_regroups_a_config_and_the_tree_rebuilds_at_once(open_page, repo):
    # AC1／AC2／AC4：改群組（可多個）→ 樹立即依新群組重建，那份出現在每個群組底下；留一筆 meta。
    _listing_many(repo, {"p": "count: 3\n", "q": "count: 5\n"})
    page = _open_panel(open_page(), developer=True)
    assert _in_group(page, "navigation") is None
    form = _open_attributes(page)

    form.get_by_label("群組").fill("navigation, safety")
    page.click("[data-testid='attributes-save']")

    page.wait_for_selector(_grouped("navigation"))
    assert _in_group(page, "safety") is not None
    assert _in_group(page, "navigation", _SECOND_UID) is None  # 另一份沒被動到
    assert page.is_visible("[data-testid='attributes-saved-notice']")
    listed = tomllib.loads((repo / "config-list.toml").read_text(encoding="utf-8"))["files"]
    assert [entry["groups"] for entry in listed] == [["navigation", "safety"], []]
    assert _git_log(repo, 1) == [f"meta({_PARAM_UID}): 群組改為 navigation、safety|陳小明"]


def test_renaming_shows_the_new_name_in_the_tree_and_the_panel_under_the_same_uid(open_page, repo):
    # AC3：改名不影響 uid——同一個樹節點、同一個區塊，只是名字換了。
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page(), developer=True)
    form = _open_attributes(page)

    form.get_by_label("名稱").fill("navigation-params")
    form.get_by_label("主機").fill("site-a")
    page.click("[data-testid='attributes-save']")

    page.wait_for_selector("[data-testid='attributes-saved-notice']")
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] >> text=navigation-params")
    assert "navigation-params" in page.inner_text(
        f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-head']"
    )


def test_the_description_shows_when_hovering_the_tree_node(open_page, repo):
    # AC5：說明於樹節點滑鼠停留時顯示（title）。沒有說明的節點沒有這個提示。
    _listing_many(repo, {"p": "count: 3\n", "q": "count: 5\n"})
    page = _open_panel(open_page(), developer=True)
    form = _open_attributes(page)

    form.get_by_label("說明").fill("Nav2 導航參數")
    page.click("[data-testid='attributes-save']")

    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'][title='Nav2 導航參數']")
    assert page.get_attribute(f"[data-testid='tree-item-{_SECOND_UID}']", "title") is None


def test_the_attributes_button_is_absent_for_a_normal_user(open_page, repo):
    # AC6：僅開發者——一般使用者模式下按鈕不存在於 DOM，不是停用。
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page())

    assert page.query_selector("[data-testid='panel-attributes']") is None


def test_an_invalid_attribute_is_marked_on_its_input_and_nothing_is_saved(open_page, repo):
    # AC7：重複的群組被擋下——原因與下一步顯示在面板、標在那個輸入框；清單檔沒被改。
    _listing_many(repo, {"p": "count: 3\n"})
    before = (repo / "config-list.toml").read_text(encoding="utf-8")
    page = _open_panel(open_page(), developer=True)
    form = _open_attributes(page)

    form.get_by_label("群組").fill("nav, nav")
    page.click("[data-testid='attributes-save']")

    page.wait_for_selector("[data-testid='attributes-error']", state="visible")
    assert "重複" in page.inner_text("[data-testid='attributes-error']")
    assert form.get_by_label("群組").get_attribute("aria-invalid") == "true"
    assert form.get_by_label("名稱").get_attribute("aria-invalid") is None
    assert (repo / "config-list.toml").read_text(encoding="utf-8") == before


def test_saving_attributes_with_unsaved_parameter_edits_is_held_back(open_page, repo):
    # 儲存屬性會重畫這一塊；有還沒儲存的參數改動時先擋下，不悄悄丟掉（不變式 2）。
    _listing_many(repo, {"p": "count: 3\n"})
    before = (repo / "config-list.toml").read_text(encoding="utf-8")
    page = _open_panel(open_page(), developer=True)
    page.fill(_param_value("count"), "4")
    form = _open_attributes(page)

    form.get_by_label("名稱").fill("renamed")
    page.click("[data-testid='attributes-save']")

    page.wait_for_selector("[data-testid='attributes-error']", state="visible")
    assert "還沒儲存" in page.inner_text("[data-testid='attributes-error']")
    assert page.input_value(_param_value("count")) == "4"
    assert (repo / "config-list.toml").read_text(encoding="utf-8") == before


def test_cancelling_closes_the_attributes_panel_without_changing_anything(open_page, repo):
    _listing_many(repo, {"p": "count: 3\n"})
    before = (repo / "config-list.toml").read_text(encoding="utf-8")
    page = _open_panel(open_page(), developer=True)
    form = _open_attributes(page)

    form.get_by_label("名稱").fill("renamed")
    page.click("[data-testid='attributes-cancel']")

    assert page.query_selector(_ATTRIBUTES) is None
    assert (repo / "config-list.toml").read_text(encoding="utf-8") == before


def test_a_raw_config_has_the_attributes_panel_too(open_page, repo):
    # 入口在區塊標頭：沒有欄位表的 raw 也分得了群組。
    _listing_with(repo, "whatever: [not parsed\n", fmt="raw")
    page = _open_panel(open_page(), developer=True)
    form = _open_attributes(page)

    form.get_by_label("群組").fill("firmware")
    page.click("[data-testid='attributes-save']")

    page.wait_for_selector(_grouped("firmware"))


# ── W2 左側樹依主機分層（#34）───────────────────────────────────────────────


def _listing_two_hosts(repo) -> None:
    """兩台主機各一份：a@amr01（navigation）、b@amr02（未分群），目標＝來源→一致。"""
    entries = ""
    hosts = (("mfz3k9q1", "a", "amr01", '"navigation"'), ("mfz3k9q2", "b", "amr02", ""))
    for uid, name, hostname, groups in hosts:
        (repo / "files" / f"{name}.yaml").write_text(f"{name}: 1\n", encoding="utf-8")
        target = repo / "deployed" / f"{name}.yaml"
        target.write_text(f"{name}: 1\n", encoding="utf-8")
        entries += (
            f'\n[[files]]\nuid = "{uid}"\nname = "{name}"\nhostname = "{hostname}"\n'
            f'source = "files/{name}.yaml"\ntarget = "{target}"\nformat = "yaml"\n'
            f"groups = [{groups}]\n"
        )
    (repo / "config-list.toml").write_text(_LIST_HEADER + entries, encoding="utf-8")


def test_the_tree_is_grouped_by_default_with_no_host_layer(open_page, repo):
    # 預設依群組：階層來自 groups，不是機器（§7.4.1）。
    _listing_two_hosts(repo)
    page = _enter_identity(open_page())

    assert page.input_value("[data-testid='tree-layout']") == "group"
    assert page.query_selector("[data-testid^='tree-host-']") is None
    nav_a = "[data-testid='tree-group-navigation'] [data-testid='tree-item-mfz3k9q1']"
    assert page.is_visible(nav_a)


def test_switching_to_host_layout_puts_hostname_first_then_groups(open_page, repo):
    # 依主機：第一層 hostname、第二層群組；每份 config 落在自己主機底下的群組節點。
    _listing_two_hosts(repo)
    page = _enter_identity(open_page())

    page.select_option("[data-testid='tree-layout']", "host")

    page.wait_for_selector("[data-testid='tree-host-amr01']")
    host1 = "[data-testid='tree-host-amr01']"
    host2 = "[data-testid='tree-host-amr02']"
    nav_a = "[data-testid='tree-group-navigation'] [data-testid='tree-item-mfz3k9q1']"
    ungrouped_b = "[data-testid='tree-group-ungrouped'] [data-testid='tree-item-mfz3k9q2']"
    assert page.is_visible(f"{host1} {nav_a}")
    assert page.is_visible(f"{host2} {ungrouped_b}")
    hosts = page.eval_on_selector_all(
        "[data-testid^='tree-host-']", "els => els.map(e => e.dataset.testid)"
    )
    assert hosts == ["tree-host-amr01", "tree-host-amr02"]
    assert page.get_attribute(
        "[data-testid='tree-host-amr01'] > h2 [data-testid='group-status-dot']", "data-state"
    ) == "in_sync"


def test_switching_back_to_group_layout_removes_the_host_layer(open_page, repo):
    _listing_two_hosts(repo)
    page = _enter_identity(open_page())
    page.select_option("[data-testid='tree-layout']", "host")
    page.wait_for_selector("[data-testid='tree-host-amr01']")

    page.select_option("[data-testid='tree-layout']", "group")

    page.wait_for_selector("[data-testid^='tree-host-']", state="detached")
    ungrouped_b = "[data-testid='tree-group-ungrouped'] [data-testid='tree-item-mfz3k9q2']"
    assert page.is_visible(ungrouped_b)


# ── W2 雙擊展開與多開堆疊（#35／#36）─────────────────────────────────────────
# 單擊＝選取（高亮），雙擊＝展開到右側；右側可同時堆疊多份、各自儲存／捨棄；折疊與關閉逐塊。


def test_a_single_click_selects_and_only_a_double_click_expands(open_page, listing):
    listing("a", "b")
    page = _enter_identity(open_page())

    page.click("[data-testid='tree-item-mfz3k9q1']")

    assert page.get_attribute("[data-testid='tree-item-mfz3k9q1']", "aria-selected") == "true"
    assert page.query_selector("[data-testid='panel-mfz3k9q1']") is None
    page.dblclick("[data-testid='tree-item-mfz3k9q1']")
    page.wait_for_selector("[data-testid='panel-mfz3k9q1']", state="visible")


def test_three_configs_can_be_expanded_at_once_and_saved_independently(open_page, repo):
    # #36：三份以上同時展開、各自儲存；新開的在最上面。
    _listing_many(repo, {"a": "count: 1\n", "b": "speed: 2\n", "c": "ratio: 0.5\n"})
    page = _enter_identity(open_page())
    for uid in ("mfz3k9q1", "mfz3k9q2", "mfz3k9q3"):
        page.dblclick(f"[data-testid='tree-item-{uid}']")
        page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")

    order = page.eval_on_selector_all(
        "[data-testid^='panel-mfz']", "els => els.map(e => e.dataset.uid)"
    )
    assert order == ["mfz3k9q3", "mfz3k9q2", "mfz3k9q1"]

    speed = "[data-testid='panel-mfz3k9q2'] [data-testid='param-speed'] [data-testid='param-value']"
    page.fill(speed, "3")
    page.click("[data-testid='panel-mfz3k9q2'] [data-testid='panel-save']")
    page.wait_for_selector(_draft_dot("mfz3k9q2"), state="visible")

    assert page.query_selector(_draft_dot("mfz3k9q1")) is None  # 其他區塊不受影響
    assert page.is_visible("[data-testid='panel-mfz3k9q1']")
    assert page.is_visible("[data-testid='panel-mfz3k9q3']")


def test_saving_one_expanded_config_leaves_another_edited_one_unsaved(open_page, repo):
    # v0.6.0 檢查點 1「各自儲存」（#353）：上一則只改了一塊，另外兩塊本來就沒有改動，分不出是
    # 逐塊儲存還是一次存全部。這裡兩塊都改、只存一塊：另一塊沒有草稿，改到一半的值還在。
    _listing_many(repo, {"a": "count: 1\n", "b": "speed: 2\n"})
    page = _enter_identity(open_page())
    for uid in ("mfz3k9q1", "mfz3k9q2"):
        page.dblclick(f"[data-testid='tree-item-{uid}']")
        page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")
    count = "[data-testid='panel-mfz3k9q1'] [data-testid='param-count'] [data-testid='param-value']"
    speed = "[data-testid='panel-mfz3k9q2'] [data-testid='param-speed'] [data-testid='param-value']"
    page.fill(count, "5")
    page.fill(speed, "3")

    _save(page, "mfz3k9q2")
    page.wait_for_selector(_draft_dot("mfz3k9q2"), state="visible")

    assert (page.query_selector(_draft_dot("mfz3k9q1")), page.input_value(count)) == (None, "5")


def test_a_panel_collapses_on_its_header_and_can_be_closed(open_page, listing):
    listing("a", "b")
    page = _enter_identity(open_page())
    for uid in ("mfz3k9q1", "mfz3k9q2"):
        page.dblclick(f"[data-testid='tree-item-{uid}']")
        page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")

    page.click("[data-testid='panel-mfz3k9q1'] [data-testid='panel-head']")
    assert page.get_attribute("[data-testid='panel-mfz3k9q1']", "data-collapsed") == "true"
    assert page.is_hidden("[data-testid='panel-mfz3k9q1'] [data-testid='param-table']")
    assert page.is_visible("[data-testid='panel-mfz3k9q2'] [data-testid='param-table']")

    page.click("[data-testid='panel-mfz3k9q2'] [data-testid='panel-close']")
    page.wait_for_selector("[data-testid='panel-mfz3k9q2']", state="detached")
    assert page.is_visible("[data-testid='panel-mfz3k9q1']")


def test_returning_from_history_keeps_the_other_expanded_panels(open_page, listing):
    # #35：返回時保留已展開的區塊——歷史只換自己那一槽。
    listing("a", "b")
    page = _enter_identity(open_page())
    for uid in ("mfz3k9q1", "mfz3k9q2"):
        page.dblclick(f"[data-testid='tree-item-{uid}']")
        page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")

    page.click("[data-testid='panel-mfz3k9q1'] [data-testid='panel-history']")
    page.wait_for_selector("[data-testid='history-mfz3k9q1']", state="visible")
    assert page.is_visible("[data-testid='panel-mfz3k9q2']")

    page.get_by_role("button", name="返回欄位表").click()

    page.wait_for_selector("[data-testid='panel-mfz3k9q1']", state="visible")
    assert page.is_visible("[data-testid='panel-mfz3k9q2']")
    assert page.query_selector("[data-testid='history-mfz3k9q1']") is None


# ── W2 參數層級搜尋（#37）───────────────────────────────────────────────────
# 搜尋框左側有範圍下拉，預設「全部」（四種範圍的聯集），指定範圍是為了降噪（§7.4.2）。
# 走 GET /api/search（#32）：命中的 config 留在樹上，命中的參數在展開時標示並定位。


def _search_three(repo):
    return _listing_many(repo, {
        "nav2": "max_vel: 0.8\nrate: 10\n",
        "camera": "exposure: 0.55\nnav2_topic: x\n",
        "plain": "count: 1\n",
    })


def test_searching_a_parameter_name_lists_the_configs_that_have_it_and_locates_the_row(
    open_page, repo
):
    # AC1：搜尋 max_vel 列出含該參數的 config，展開時定位到那一列（標示 data-hit）。
    _search_three(repo)
    page = _enter_identity(open_page())

    page.fill("[data-testid='search-input']", "max_vel")

    page.wait_for_selector("[data-testid='tree-item-mfz3k9q2']", state="detached")
    assert page.is_visible("[data-testid='tree-item-mfz3k9q1']")
    page.dblclick("[data-testid='tree-item-mfz3k9q1']")
    page.wait_for_selector("[data-testid='param-max_vel'][data-hit='true']")
    assert page.get_attribute("[data-testid='param-rate']", "data-hit") is None


def test_searching_a_parameter_name_lists_every_config_that_has_it(open_page, repo):
    # v0.6.0 檢查點 1「搜尋 max_vel 能列出**所有**含該參數的 config」（#353）：上一則的樣本只有
    # 一份含 max_vel。這裡兩份都有、第三份沒有：兩份都留著，第三份被濾掉。
    _listing_many(repo, {
        "nav2": "max_vel: 0.8\nrate: 10\n",
        "nav2_backup": "max_vel: 1.2\n",
        "plain": "count: 1\n",
    })
    page = _enter_identity(open_page())

    page.fill("[data-testid='search-input']", "max_vel")
    page.wait_for_selector("[data-testid='tree-item-mfz3k9q3']", state="detached")

    item = "[data-testid='tree-item-{}']"
    assert [page.is_visible(item.format(uid)) for uid in ("mfz3k9q1", "mfz3k9q2")] == [True, True]


def test_expanding_a_search_hit_brings_the_matching_row_into_view(open_page, repo):
    # v0.6.0 檢查點 1「在展開時定位到該列」（#353）：只有標示不夠，那一列要真的進入可見範圍。
    # 一份 80 個參數、max_vel 在最後的長 config，展開時它遠在第一屏之外。
    long_one = "".join(f"p{index:02d}: {index}\n" for index in range(80)) + "max_vel: 0.8\n"
    _listing_many(repo, {"long": long_one, "other": "count: 1\n"})
    page = _enter_identity(open_page())

    page.fill("[data-testid='search-input']", "max_vel")
    page.wait_for_selector("[data-testid='tree-item-mfz3k9q2']", state="detached")
    page.dblclick("[data-testid='tree-item-mfz3k9q1']")
    page.wait_for_selector("[data-testid='param-max_vel'][data-hit='true']")
    page.wait_for_timeout(500)  # 捲動是平滑的：讓它停下來再量

    box = page.locator("[data-testid='param-max_vel']").bounding_box()
    height = page.viewport_size["height"]
    assert box["y"] >= 0 and box["y"] + box["height"] <= height


def test_searching_a_value_finds_the_parameter_holding_it(open_page, repo):
    # AC2：搜尋 0.55 找到值符合的參數（camera 的 exposure）。
    _search_three(repo)
    page = _enter_identity(open_page())

    page.fill("[data-testid='search-input']", "0.55")

    page.wait_for_selector("[data-testid='tree-item-mfz3k9q1']", state="detached")
    assert page.is_visible("[data-testid='tree-item-mfz3k9q2']")
    assert page.query_selector("[data-testid='tree-item-mfz3k9q3']") is None


def test_the_config_name_scope_only_hits_names(open_page, repo):
    # AC3：nav2 在「全部」同時命中 nav2（名稱）與 camera（參數 nav2_topic）；指定「config 名稱」
    # 只剩 nav2。
    _search_three(repo)
    page = _enter_identity(open_page())
    page.fill("[data-testid='search-input']", "nav2")
    page.wait_for_selector("[data-testid='tree-item-mfz3k9q3']", state="detached")
    assert page.is_visible("[data-testid='tree-item-mfz3k9q2']")

    page.select_option("[data-testid='search-scope']", "config 名稱")

    page.wait_for_selector("[data-testid='tree-item-mfz3k9q2']", state="detached")
    assert page.is_visible("[data-testid='tree-item-mfz3k9q1']")


def test_the_target_path_scope_only_hits_paths(open_page, repo):
    # AC4：「目標路徑」範圍以路徑命中——搜檔名只剩那一份；同一個字在「config 名稱」範圍下不中。
    _search_three(repo)
    page = _enter_identity(open_page())

    page.select_option("[data-testid='search-scope']", "目標路徑")
    page.fill("[data-testid='search-input']", "plain.yaml")

    page.wait_for_selector("[data-testid='tree-item-mfz3k9q1']", state="detached")
    assert page.is_visible("[data-testid='tree-item-mfz3k9q3']")
    page.select_option("[data-testid='search-scope']", "config 名稱")
    page.wait_for_selector("[data-testid='no-matches']")


def test_search_with_no_hits_shows_the_empty_state(open_page, repo):
    # AC5：搜尋無結果有明確提示，不是一片空白。
    _search_three(repo)
    page = _enter_identity(open_page())

    page.fill("[data-testid='search-input']", "zzz-nothing")

    page.wait_for_selector("[data-testid='no-matches']")
    assert "沒有符合" in page.inner_text("[data-testid='no-matches']")


# ── 說明文件入口（#54）───────────────────────────────────────────────────────
#
# 說明頁是同一個前端服務供應的一頁靜態網頁（`help.html`，與 index.html 同一個目錄、隨映像發布），
# 不連外部網路。頁面右上角的「說明」開新分頁——不把人從改到一半的畫面帶走。

# 說明頁的段落，依「我要做某件事」排（維護者 2026-10-13 定案 2）。
_HELP_SECTIONS = [
    "納管一份設定檔",
    "修改參數並進版",
    "退版",
    "處置偏離",
    "目標檔不見了：寫出到目標",
    "角色與模式",
    "常見問題",
    "備份與還原",
    "名詞對照",
]


def _help_page(open_page, site, seen: list | None = None):
    """直接開說明頁（另一個分頁）。`seen` 給了就記下它發出的每一個請求的網址。"""
    page = open_page().context.new_page()
    if seen is not None:
        page.on("request", lambda request: seen.append(request.url))
    response = page.goto(f"{site}/help.html")
    # 頁面要真的供應得出來。不在的時候拿到的是 404 那一頁——它沒有連結、也不發別的請求，
    # 「不連外」那兩則會因此空過（第一輪 CI 就是這樣：實作還不存在，它們卻是綠的）。
    assert response is not None and response.ok, "help.html 沒有供應出來"
    return page


def test_the_identity_page_already_offers_the_help_link(open_page):
    # 還沒輸入身分的人也找得到說明——那正是最需要它的時候。
    page = open_page()
    page.wait_for_selector("[data-testid='identity-form']", state="visible")

    link = "[data-testid='identity-help-link']"
    assert (page.is_visible(link), page.get_attribute(link, "href"), page.inner_text(link)) == (
        True, "help.html", "說明",
    )


def test_the_help_link_in_the_header_opens_the_help_page_in_a_new_tab(open_page):
    page = _enter_identity(open_page())

    with page.expect_popup() as opened:
        page.click("[data-testid='help-link']")
    help_page = opened.value
    help_page.wait_for_load_state()

    assert help_page.url.endswith("/help.html")
    assert "說明" in help_page.title()


def test_opening_the_help_page_leaves_the_work_in_progress_where_it_was(open_page, repo):
    # 開新分頁，不是在原地換頁：改到一半的欄位還在。
    page = _open_nested(open_page, repo)
    page.fill(f"{_row('camera.fps')} input", "60")

    with page.expect_popup():
        page.click("[data-testid='help-link']")

    assert page.input_value(f"{_row('camera.fps')} input") == "60"


# 「說明」連結看不看得見（#448）：兩個連結 × 深色、淺色，算畫出來的字色和它所在的底色。只算對比、
# 不比是哪一個色碼——換主題不該讓規格轉紅。已造訪的真實顏色瀏覽器不讓規格讀（一律回未造訪的），
# 由樣式核對。

_HELP_LINKS = {
    "header": "[data-testid='help-link']",
    "identity": "[data-testid='identity-help-link']",
}

# WCAG 2 的 1.4.3（AA）：一般大小的文字要 4.5:1。只用在這兩個連結，不是全站規則（#448）。
_WCAG_TEXT_CONTRAST = 4.5

_BLACK = (0, 0, 0)
_WHITE = (255, 255, 255)
# WCAG 相對亮度的定義：sRGB 的一個分量（0～1）在這個值以下是線性的一段。
_SRGB_LINEAR_LIMIT = 0.04045


def _luminance(colour) -> float:
    shares = [channel / 255 for channel in colour]
    red, green, blue = (
        share / 12.92 if share <= _SRGB_LINEAR_LIMIT else ((share + 0.055) / 1.055) ** 2.4
        for share in shares
    )
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(one, other) -> float:
    darker, lighter = sorted((_luminance(one), _luminance(other)))
    return (lighter + 0.05) / (darker + 0.05)


def _opaque(computed: str):
    """`rgb(r, g, b)` 的三個分量；透明、半透明與別的寫法是 None——沒有辦法直接算對比。"""
    found = re.fullmatch(r"rgb\((\d+), (\d+), (\d+)\)", computed)
    return tuple(int(part) for part in found.groups()) if found else None


def _page_with_the_help_link(open_page, place, scheme):
    page = open_page(prepare=lambda page: page.emulate_media(color_scheme=scheme))
    if place == "header":
        _enter_identity(page)
    page.wait_for_selector(_HELP_LINKS[place], state="visible")
    return page


def _help_link_colours(page, place, scheme):
    """連結的字色，與從連結往上第一個不透明的底色。"""
    text, *layers = page.eval_on_selector(
        _HELP_LINKS[place],
        """link => {
          const seen = [getComputedStyle(link).color];
          for (let at = link; at; at = at.parentElement) {
            seen.push(getComputedStyle(at).backgroundColor);
          }
          return seen;
        }""",
    )
    opaque = [colour for colour in map(_opaque, layers) if colour]
    assert _opaque(text) and opaque, f"算不出對比：字色 {text}，往上的底色 {layers}"
    # 真的是要模擬的那一種外觀才算數：模擬沒有生效，或深色的變數整段不見，量到的會是另一種外觀，
    # 而那一種本來就過得了。
    looks_dark = _contrast(opaque[0], _WHITE) > _contrast(opaque[0], _BLACK)
    assert looks_dark == (scheme == "dark"), f"模擬的是 {scheme}，底色卻是 {opaque[0]}"
    return _opaque(text), opaque[0]


@pytest.mark.parametrize("scheme", ["dark", "light"])
@pytest.mark.parametrize("place", list(_HELP_LINKS))
def test_the_help_link_is_legible_against_what_is_behind_it(open_page, place, scheme):
    page = _page_with_the_help_link(open_page, place, scheme)

    text, background = _help_link_colours(page, place, scheme)

    assert _contrast(text, background) >= _WCAG_TEXT_CONTRAST, f"字 {text}、底 {background}"


@pytest.mark.parametrize("place", list(_HELP_LINKS))
def test_the_help_link_is_still_underlined(open_page, place):
    # 字色和旁邊的字相同之後，看得出它是連結的只剩底線。
    page = _page_with_the_help_link(open_page, place, "light")

    assert page.eval_on_selector(
        _HELP_LINKS[place], "link => getComputedStyle(link).textDecorationLine"
    ) == "underline"


def test_the_help_page_is_organised_by_what_the_reader_sets_out_to_do(open_page, site):
    help_page = _help_page(open_page, site)

    assert [h.inner_text() for h in help_page.query_selector_all("main h2")] == _HELP_SECTIONS


def test_the_help_page_fetches_nothing_from_outside_this_service(open_page, site):
    # 不依賴外部網路或 CDN（定案 1）：現場的機器不一定連得出去。
    seen: list[str] = []
    help_page = _help_page(open_page, site, seen)
    help_page.wait_for_load_state("networkidle")

    assert seen and all(url.startswith(site) for url in seen)


def test_the_help_page_links_point_nowhere_outside_this_service(open_page, site):
    help_page = _help_page(open_page, site)

    targets = help_page.eval_on_selector_all(
        "[href], [src]", "nodes => nodes.map(n => n.getAttribute('href') || n.getAttribute('src'))"
    )
    assert targets and [t for t in targets if "//" in t] == []


def test_every_button_the_help_page_names_exists_on_the_page_it_describes(open_page, site):
    # 說明頁把介面上的字（按鈕、狀態）標成 `.ui`。它們要真的出現在 index.html 裡——介面改了字而說明
    # 沒跟上，讀的人會去找一顆不存在的按鈕。
    help_page = _help_page(open_page, site)
    source = (_WEB_DIR / "index.html").read_text(encoding="utf-8")

    named = sorted({node.inner_text() for node in help_page.query_selector_all(".ui")})
    assert named and [label for label in named if label not in source] == []


def test_the_help_page_explains_what_an_error_row_means(open_page, site):
    # F5：名詞對照要有「錯誤」這一列，說它是判不出狀態、不是另一種狀態（與 CONTEXT.md 一致；
    # 介面的字改了，說明要跟上，#54）。只是在別列順帶提到「錯誤」不算。
    help_page = _help_page(open_page, site)
    rows = help_page.eval_on_selector_all(
        "#glossary tr", "rows => rows.map(r => [...r.cells].map(c => c.innerText))"
    )
    why = next((cells[-1] for cells in rows if cells[:1] == ["錯誤"]), "")

    assert ("判不出" in why, "不是另一種狀態" in why) == (True, True)


def test_the_help_page_says_write_out_only_fills_in_a_missing_file_and_never_overwrites(
    open_page, site
):
    help_page = _help_page(open_page, site)

    text = help_page.inner_text("#write-out")
    assert ("不會覆蓋" in text, "以來源覆蓋目標" in text) == (True, True)


def test_the_help_page_answers_the_four_things_people_get_stuck_on(open_page, site):
    # 唯讀與編輯鎖、身分要重新輸入、草稿還沒進版、重啟後草稿不保留（定案 2）。
    help_page = _help_page(open_page, site)

    questions = [q.inner_text() for q in help_page.query_selector_all("#faq h3")]
    assert [
        any(word in q for q in questions) for word in ("唯讀", "重新輸入身分", "還沒進版", "重啟")
    ] == [True, True, True, True]


def _help_answer(help_page, word: str) -> tuple:
    """常見問題裡標題含 `word` 的那一題：（整段答案, 逐項列出的那幾項）。"""
    return tuple(help_page.evaluate(
        """word => {
             const asked = [...document.querySelectorAll('#faq h3')]
               .find(h => h.innerText.includes(word));
             const parts = [];
             for (let n = asked.nextElementSibling; n && n.tagName !== 'H3';
                  n = n.nextElementSibling) parts.push(n);
             return [parts.map(n => n.innerText).join('\\n'),
                     parts.flatMap(n => [...n.querySelectorAll('li')].map(i => i.innerText))];
           }""",
        word,
    ))


def _promote_cases(help_page) -> list:
    """「修改參數並進版」步驟底下分情況寫的那幾項。"""
    return help_page.eval_on_selector_all("#edit ol ul li", "ns => ns.map(n => n.innerText)")


def test_the_help_page_says_your_own_drafts_are_promoted_without_asking(open_page, site):
    # 全是自己存的草稿不先確認（ADR-00000032 決定 4）；說明頁原本寫「確認之後…」，讀起來像一定會問。
    help_page = _help_page(open_page, site)
    own = next((case for case in _promote_cases(help_page) if "自己存" in case), "")

    always_asks = "確認之後，所有草稿一次驗證" in help_page.inner_text("#edit")
    assert (always_asks, "直接進版" in own, "確認框" in own) == (False, True, False)


def test_the_help_page_says_drafts_saved_by_others_are_confirmed_before_promoting(open_page, site):
    help_page = _help_page(open_page, site)
    others = next((case for case in _promote_cases(help_page) if "別人存" in case), "")

    assert ("先跳確認框" in others, "誰參與了幾份" in others) == (True, True)


def test_the_help_page_lists_the_four_ways_the_holder_lets_go_of_editing(open_page, site):
    # 「自動退出」也含「退出」兩個字，所以認「按 退出」；閒置逾時只有部署模式才有。
    _, ways = _help_answer(_help_page(open_page, site), "唯讀")

    assert [
        any(all(word in way for word in words) for way in ways)
        for words in (["關掉頁面"], ["按 退出"], ["部署模式", "沒有操作"], ["自動收回"])
    ] == [True, True, True, True]


def test_the_help_page_says_promoting_or_discarding_does_not_let_go_of_editing(open_page, site):
    # 答案裡每一句提到進版或捨棄的，都要是在說對方「仍然持有編輯權」。
    answer, _ = _help_answer(_help_page(open_page, site), "唯讀")
    naming = [s for s in re.split(r"[。\n]", answer) if "進版" in s or "捨棄" in s]

    named = ["進版" in "".join(naming), "捨棄" in "".join(naming)]
    assert (named, [s for s in naming if "仍然持有編輯權" not in s]) == ([True, True], [])


def test_the_help_page_gives_the_backup_commands_and_says_it_is_not_a_whole_machine_backup(
    open_page, site
):
    help_page = _help_page(open_page, site)

    text = help_page.inner_text("#backup")
    assert [
        phrase in text for phrase in ("just docker backup", "just docker restore", "不是整機備份")
    ] == [True, True, True]


# 說明頁：納管時的語法錯誤、raw 與「未驗證」（#447）。


def _help_part(help_page, part: str) -> str:
    """說明頁裡 id 是 `part` 的那一塊的文字；沒有那一塊就是空字串——紅在斷言，不是等到逾時。"""
    node = help_page.query_selector(f"#{part}")
    return node.inner_text() if node else ""


def test_the_help_page_says_the_detected_format_can_be_changed(open_page, site):
    help_page = _help_page(open_page, site)

    steps = help_page.eval_on_selector_all(
        "#onboard > ol > li", "items => items.map(item => item.innerText)"
    )
    assert any("格式" in s and "可以換" in s and "重新偵測" in s for s in steps)


def test_the_help_page_says_what_a_syntax_error_looks_like_when_onboarding(open_page, site):
    text = _help_part(_help_page(open_page, site), "syntax-error")

    assert [
        phrase in text
        for phrase in ("語法錯誤，解析不下去", "按不下去", "不會顯示檔案的內容", "不能在這裡改")
    ] == [True, True, True, True]


def test_the_help_page_says_what_can_be_done_in_the_page_about_a_syntax_error(open_page, site):
    text = _help_part(_help_page(open_page, site), "syntax-error")

    assert [
        phrase in text for phrase in ("內容也可解析為", "只要版控", "不會被納管")
    ] == [True, True, True]


def test_the_help_page_says_choosing_raw_does_not_fix_the_syntax(open_page, site):
    # 說明頁做完不代表「修正入口」已經解決（#447 的決定）：改選 raw 只是不解析。
    assert "不是把語法修好" in _help_part(_help_page(open_page, site), "syntax-error")


def test_the_help_page_says_what_choosing_raw_gives_up(open_page, site):
    text = _help_part(_help_page(open_page, site), "raw")

    assert [
        phrase in text
        for phrase in ("不檢查內容", "未驗證", "沒有參數欄位", "看不到內容", "也不能退版")
    ] == [True, True, True, True, True]


def test_the_help_page_gives_the_steps_back_from_raw_to_a_parsed_format(open_page, site):
    help_page = _help_page(open_page, site)

    steps = help_page.eval_on_selector_all(
        "#raw ol > li", "items => items.map(item => item.innerText)"
    )
    assert [("解除納管" in s, "格式" in s) for s in steps] == [(True, False), (False, True)]


def test_the_help_page_glossary_explains_the_unvalidated_mark(open_page, site):
    # 與「錯誤」那一列同一個作法：要有「未驗證」自己那一列，只在別列順帶提到不算。
    help_page = _help_page(open_page, site)
    rows = help_page.eval_on_selector_all(
        "#glossary tr", "rows => rows.map(r => [...r.cells].map(c => c.innerText))"
    )
    why = next((cells[-1] for cells in rows if cells[:1] == ["未驗證"]), "")

    assert ("raw" in why, "不經任何檢查" in why, "不是狀態" in why) == (True, True, True)


def test_the_help_page_says_editing_parameters_does_not_apply_to_raw(open_page, site):
    text = _help_part(_help_page(open_page, site), "edit")

    assert ("raw" in text, "沒有參數欄位表" in text) == (True, True)


def test_the_help_page_says_reverting_does_not_apply_to_raw(open_page, site):
    text = _help_part(_help_page(open_page, site), "revert")

    assert ("raw" in text, "沒有它的 歷史，不能退版" in text) == (True, True)


# 上面那幾句的依據（#447）：raw 的區塊真的沒有這些入口，說明頁教的兩條路真的走得通。


def test_a_raw_config_offers_neither_saving_nor_history(open_page, repo):
    _listing_with(repo, "whatever: [not parsed\n", fmt="raw")
    page = _open_panel(open_page())

    assert (
        page.is_visible("[data-testid='panel-unstructured']"),
        page.query_selector("[data-testid='panel-save']"),
        page.query_selector("[data-testid='panel-history']"),
    ) == (True, None, None)


def _inspect_file(page, browse_root, name: str) -> None:
    """在已經進入身分的分頁：納管 → 選 browse_root 底下的 `name` → 檢視並納管。"""
    _open_browse_again(page)
    # 同一頁先前瀏覽過時會回到上次的目錄（#560），不一定有根清單可點：用路徑欄到根的目錄。
    _go_to_directory(page, browse_root, name)
    page.click(f"[data-testid='browse-entry-{name}']")
    page.get_by_role("button", name="檢視並納管").click()


def _onboard_as_raw(page) -> str:
    """在納管確認畫面把「格式」改選 raw、確認寫入；回納管成功那一句。"""
    page.select_option("[data-testid='onboard-format']", "raw")
    page.wait_for_selector("text=只版控")  # 重新偵測完成
    page.get_by_role("button", name="確認寫入").click()
    page.wait_for_selector("[data-testid='promote-done']", state="visible")
    return page.inner_text("[data-testid='promote-done']")


def test_a_file_with_a_syntax_error_can_be_onboarded_after_choosing_raw(open_page, browse_root):
    # 內容一個字都不變：改選 raw 是不解析，不是把語法修好。
    broken = browse_root / "stuck.yaml"
    broken.write_text("a: [1\nb: 2\n", encoding="utf-8")
    page = _enter_identity(open_page())
    _inspect_file(page, browse_root, "stuck.yaml")
    page.wait_for_selector("[data-testid='onboard-error']:not([hidden])")

    said = _onboard_as_raw(page)

    assert (
        f"{browse_root.name}-stuck" in said, broken.read_text(encoding="utf-8")
    ) == (True, "a: [1\nb: 2\n")


def test_an_unmanaged_raw_config_can_be_onboarded_again_in_a_parsed_format(open_page, browse_root):
    (browse_root / "again.yaml").write_text("count: 3\n", encoding="utf-8")
    page = _enter_identity(open_page())
    _inspect_file(page, browse_root, "again.yaml")
    page.wait_for_selector("text=將以 hostname")
    _onboard_as_raw(page)
    item = page.locator("[data-testid^='tree-item-']").filter(has_text=f"{browse_root.name}-again")
    item.dblclick()
    page.wait_for_selector("[data-testid^='panel-unvalidated-']", state="visible")

    page.click("[data-testid='panel-unmanage']")
    page.click("[data-testid='confirm-ok']")
    item.wait_for(state="detached")
    _inspect_file(page, browse_root, "again.yaml")
    page.wait_for_selector("text=將以 hostname")
    page.get_by_role("button", name="確認寫入").click()
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    item.dblclick()
    page.wait_for_selector("[data-testid='param-table']", state="visible")

    assert page.query_selector("[data-testid^='panel-unvalidated-']") is None


# 說明頁「處置偏離」的先納入那一項：解析不了的不能先納入（#459）。


def test_the_help_page_says_an_unparsable_target_cannot_be_adopted_as_a_draft(open_page, site):
    help_page = _help_page(open_page, site)

    choices = help_page.eval_on_selector_all(
        "#drift > ol ul > li", "items => items.map(item => item.innerText)"
    )
    draft = next((c for c in choices if c.startswith("先納入、待修正")), "")
    assert ("解析不了" in draft, "不能先納入" in draft, "以來源覆蓋目標" in draft) == (
        True,
        True,
        True,
    )


# 說明頁「處置偏離」對 raw 的說明（#455）。


def test_the_help_page_says_the_diff_view_cannot_compare_a_raw_config(open_page, site):
    help_page = _help_page(open_page, site)

    steps = help_page.eval_on_selector_all(
        "#drift > ol > li", "items => items.map(item => item.innerText)"
    )
    step = next((s for s in steps if "檢視差異" in s), "")
    assert (
        "raw" in step, "不能逐項比對" in step, "沒有參數可以比對" in step
    ) == (True, True, True)


def test_the_help_page_says_adopting_a_raw_config_lists_no_changes(open_page, site):
    help_page = _help_page(open_page, site)

    choices = help_page.eval_on_selector_all(
        "#drift > ol ul > li", "items => items.map(item => item.innerText)"
    )
    adopt = next((c for c in choices if c.startswith("將目標現況納入來源")), "")
    assert (
        "raw" in adopt, "不能逐項列" in adopt, "整份目標內容" in adopt
    ) == (True, True, True)


def test_the_help_page_says_adopting_an_unparsable_target_gives_the_reason_instead(
    open_page, site
):
    # #456：只在括號裡加半句；那一項其他的字（含 raw 那半句）一字不變，所以整句比。
    help_page = _help_page(open_page, site)

    choices = help_page.eval_on_selector_all(
        "#drift > ol ul > li", "items => items.map(item => item.innerText)"
    )
    adopt = next((c for c in choices if c.startswith("將目標現況納入來源")), "")
    assert adopt == (
        "將目標現況納入來源：現場的修改是對的，把它收進系統。會先跳確認框：說明設定庫的來源會被"
        "改成現況、逐項列出差異（格式是 raw 的不能逐項列，改說會把整份目標內容收進來；"
        "目標現況解析不了的也不能逐項列，改說原因）、告訴你這份有沒有未進版草稿；"
        # 句尾：#461 加了 raw 的半句（不經驗證，整份收進來）；前面的字不動。
        "確認後內容要通過驗證才收得進來（格式是 raw 的不經驗證，整份收進來）。"
    )


# 說明頁「處置偏離」的納入與先納入對 raw 怎麼說（#461）。


def test_the_help_page_says_adopting_a_raw_config_skips_validation(open_page, site):
    help_page = _help_page(open_page, site)

    choices = help_page.eval_on_selector_all(
        "#drift > ol ul > li", "items => items.map(item => item.innerText)"
    )
    adopt = next((c for c in choices if c.startswith("將目標現況納入來源")), "")
    assert ("不經驗證" in adopt, "整份收進來" in adopt) == (True, True)


def test_the_help_page_says_a_raw_draft_can_only_be_promoted_or_discarded(open_page, site):
    help_page = _help_page(open_page, site)

    choices = help_page.eval_on_selector_all(
        "#drift > ol ul > li", "items => items.map(item => item.innerText)"
    )
    draft = next((c for c in choices if c.startswith("先納入、待修正")), "")
    said = ("raw" in draft, "改不了" in draft, "進版" in draft, "捨棄變更" in draft)
    assert (said, "全部" in draft) == ((True, True, True, True), True)

# 176、177 原有的字逐字還在：raw 的句子是另加的，不是改寫原句（#461 修正要求 3）。原句以
# main 3d51ca8 為準（176 含 #455、#456 加的半句，177 含 #459 加的那一句）；
# 176 的句號移到 raw 那半句後面。
_ADOPT_ITEM_BEFORE = (
    "將目標現況納入來源：現場的修改是對的，把它收進系統。會先跳確認框：說明設定庫的來源會被"
    "改成現況、逐項列出差異（格式是 raw 的不能逐項列，改說會把整份目標內容收進來；"
    "目標現況解析不了的也不能逐項列，改說原因）、告訴你這份有沒有未進版草稿；"
    "確認後內容要通過驗證才收得進來"
)
_DRAFT_ITEM_BEFORE = (
    "先納入、待修正：現場的內容有不合規定的值，但想先收進來再慢慢修。它會變成一份草稿，"
    "修好之後再進版。現場的內容解析不了（語法壞掉；yaml、toml、ini 有重複的 key）時不能先納入："
    "系統讀不出參數，就沒有東西可以修，會說原因、不建立草稿；要讓目標回到來源的內容，"
    "改用 以來源覆蓋目標。"
)


def test_the_help_page_keeps_the_existing_words_of_both_adopting_items(open_page, site):
    help_page = _help_page(open_page, site)

    choices = help_page.eval_on_selector_all(
        "#drift > ol ul > li", "items => items.map(item => item.innerText)"
    )
    adopt = next((c for c in choices if c.startswith("將目標現況納入來源")), "")
    draft = next((c for c in choices if c.startswith("先納入、待修正")), "")
    kept = (adopt.startswith(_ADOPT_ITEM_BEFORE), draft.startswith(_DRAFT_ITEM_BEFORE))
    assert kept == (True, True)


# 說明頁「處置偏離」的先納入那一項：頂層不是物件的那一份依結果怎樣、raw 的草稿可以只捨棄這一份
# （#465）。


def test_the_help_page_says_what_adopting_a_top_level_list_as_a_draft_leads_to(open_page, site):
    help_page = _help_page(open_page, site)

    choices = help_page.eval_on_selector_all(
        "#drift > ol ul > li", "items => items.map(item => item.innerText)"
    )
    draft = next((c for c in choices if c.startswith("先納入、待修正")), "")
    assert (
        "頂層不是物件" in draft,
        "有錯的不能先納入" in draft,
        "可以進版或只捨棄這一份" in draft,
        "只能捨棄這一份" in draft,
    ) == (True, True, True, True)


def test_the_help_page_says_a_raw_draft_can_be_discarded_alone(open_page, site):
    help_page = _help_page(open_page, site)

    choices = help_page.eval_on_selector_all(
        "#drift > ol ul > li", "items => items.map(item => item.innerText)"
    )
    draft = next((c for c in choices if c.startswith("先納入、待修正")), "")
    # raw 的句子在那一項最後（原句之後）：只看「格式是 raw」之後那一段。
    assert "只捨棄這一份" in draft.partition("格式是 raw")[2]


# ── 開發者專屬操作的記號（#54）───────────────────────────────────────────────
#
# 四類開發者專屬操作（屬性、型別指定、產生 schema、白名單）對一般使用者是**不在畫面上**——既有的
# 規格各自釘住了。這裡釘的是另一半：開發者看得出哪些是只有自己才有的，而且記號帶著字，不只靠圖示。

_DEV_MARK = "[data-testid='dev-mark']"
_DEV_ONLY_ENTRIES = [
    "[data-testid='open-whitelist']",
    "[data-testid='panel-attributes']",
    "[data-testid='panel-schema-draft']",
    "[data-testid='param-type-head']",
]


@pytest.mark.parametrize("entry", _DEV_ONLY_ENTRIES)
def test_a_developer_only_entry_is_marked_in_words_not_just_with_the_icon(open_page, repo, entry):
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page(), developer=True)

    assert page.inner_text(f"{entry} {_DEV_MARK}") == "🔧 開發者"


def test_the_mark_explains_that_ordinary_users_do_not_see_the_entry(open_page, repo):
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page(), developer=True)

    assert "一般使用者看不到" in page.get_attribute(
        f"[data-testid='panel-attributes'] {_DEV_MARK}", "title"
    )


def test_a_marked_entry_still_says_what_it_does(open_page, repo):
    # 記號是加上去的，不是取代：按鈕自己的字還在。
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page(), developer=True)

    assert [
        page.inner_text(entry).split("🔧")[0].strip()
        for entry in _DEV_ONLY_ENTRIES
    ] == ["白名單", "屬性", "產生 schema", "型別"]


def test_an_ordinary_user_sees_no_developer_mark_anywhere(open_page, repo):
    _listing_many(repo, {"p": "count: 3\n"})
    page = _open_panel(open_page())

    assert page.query_selector_all(_DEV_MARK) == []


# ── F15：多行字串不被壓成一行、沒碰的欄位不被送出 ──────────────────────────────────
# 人工驗收後讀程式發現：字串列是 `<input type=text>`，瀏覽器會拿掉值裡的換行；儲存又把所有
# 「現值≠來源值」的欄位都送出去——沒碰過的多行值一打開就算改、存同區塊任何欄位就被寫成一行。

_MULTILINE_YAML = "notes: |-\n  第一行\n  第二行\ncount: 1\n"


def _save_button() -> str:
    return f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save']"


def _save_and_wait(page) -> None:
    page.click(_save_button())
    page.wait_for_selector(
        f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-note']", state="visible"
    )


def _draft_bodies(page) -> list:
    bodies: list = []

    def note(request):
        if request.url.endswith("/api/drafts") and request.method == "POST":
            bodies.append(json.loads(request.post_data or "{}"))

    page.on("request", note)
    return bodies


def _multiline_toggle(path: str) -> str:
    return f"[data-testid='param-{path}'] [data-testid='param-multiline']"


def test_a_multiline_string_opens_unchanged_with_its_line_breaks(open_page, repo):
    # F15-1：兩行的值打開就是兩行，列不標已改、儲存停用——人什麼都沒碰。
    _listing_with(repo, _MULTILINE_YAML)
    page = _open_panel(open_page())

    assert (
        page.input_value(_param_value("notes")),
        page.get_attribute("[data-testid='param-notes']", "data-changed"),
        page.is_disabled(_save_button()),
    ) == ("第一行\n第二行", "false", True)


def test_saving_another_field_does_not_send_an_untouched_multiline_string(open_page, repo):
    # F15-2：只改 count，送出的 edits 只有 count；沒碰的多行值不在裡面、不會被壓成一行。
    _listing_with(repo, _MULTILINE_YAML)
    page = _open_panel(open_page())
    bodies = _draft_bodies(page)

    page.fill(_param_value("count"), "2")
    _save_and_wait(page)

    assert [body["edits"] for body in bodies] == [{"count": 2}]


def test_a_string_can_be_changed_to_several_lines_and_comes_back_the_same(open_page, repo):
    # 單行值切成多行、填兩行、儲存、重新整理：顯示的仍是那兩行（草稿讀回相同）。
    _listing_with(repo, "notes: v\ncount: 1\n")
    page = _open_panel(open_page())

    page.click(_multiline_toggle("notes"))
    page.fill(_param_value("notes"), "a\nb")
    _save_and_wait(page)
    page.reload()
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")

    assert page.input_value(_param_value("notes")) == "a\nb"


def test_switching_a_string_between_one_line_and_several_does_not_change_it(open_page, repo):
    # D1：切換控制項不是編輯——值不變、不標已改、儲存仍停用；切回去也一樣。
    _listing_with(repo, "notes: v\n")
    page = _open_panel(open_page())

    page.click(_multiline_toggle("notes"))
    once = (page.input_value(_param_value("notes")), page.is_disabled(_save_button()))
    page.click(_multiline_toggle("notes"))
    twice = (page.input_value(_param_value("notes")), page.is_disabled(_save_button()))

    assert (once, twice) == (("v", True), ("v", True))


def test_saving_a_second_field_keeps_the_first_fields_draft_value(open_page, repo):
    # D1 的前提：改成只送人動過的欄位之後，先前存的草稿值不能因此丟掉。
    _listing_with(repo, "a: 1\nb: 2\n")
    page = _open_panel(open_page())

    page.fill(_param_value("a"), "10")
    _save_and_wait(page)
    page.fill(_param_value("b"), "20")
    _save_and_wait(page)
    page.reload()
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")

    shown = (page.input_value(_param_value("a")), page.input_value(_param_value("b")))
    assert shown == ("10", "20")


def test_an_ini_string_row_has_no_multiline_toggle_and_stays_a_single_line_input(open_page, repo):
    # B1：ini 不支援多行值——字串列沒有「多行」切換、維持單行輸入框（422 那一半在 T9）。
    _listing_with(repo, "[s]\nname = v\n", fmt="ini")
    page = _open_panel(open_page())

    assert (
        page.query_selector(_multiline_toggle("s.name")),
        page.get_attribute(_param_value("s.name"), "type"),
    ) == (None, "text")


# ── F19：白名單維護頁對解析不出唯一位置的根顯示原因 ──────────────────────────────────


def test_the_whitelist_shows_why_a_root_cannot_be_resolved_instead_of_a_fake_path(
    open_page, repo, browse_root, tmp_path
):
    # 手寫一筆經過連結迴圈的根：那一列顯示 problem 的字（不是看似在裡面的假路徑）；正常的根照舊。
    inside = tmp_path / "inside"
    outside = tmp_path / "outside"
    inside.mkdir()
    outside.mkdir()
    (inside / "loop").symlink_to(inside / "loop")
    (inside / "link_out").symlink_to(outside)
    (inside / "esc").symlink_to("loop/../link_out")
    roots_path = repo / "allowed-roots.toml"
    roots_path.write_text(
        roots_path.read_text(encoding="utf-8")
        + f'\n[[roots]]\nprefix = "{inside / "esc"}"\n'
        'added_by = "seed"\nadded_at = "2026-01-01T00:00:00Z"\n',
        encoding="utf-8",
    )
    page = _open_whitelist_as_developer(open_page())

    esc = inside / "esc"
    unstable = f"[data-testid='whitelist-root-{esc}']"
    page.wait_for_selector(unstable)
    assert "解析不出唯一" in page.text_content(f"{unstable} [data-testid='whitelist-problem']")
    normal = page.text_content(f"[data-testid='whitelist-root-{browse_root}']")
    assert (str(browse_root) in normal, "解析不出唯一" in normal) == (True, False)


# ── F13：採納先 W6 確認 ───────────────────────────────────────────────────────────


def test_adopt_asks_first_and_says_what_changes_in_the_repo(open_page, repo):
    # D1：按下先開確認框——內文說設定庫來源會改、記採納紀錄；項目列「來源 → 現況」；
    # 沒草稿時說沒有草稿。
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())

    page.click("[data-testid='resolve-adopt']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    body = page.inner_text("[data-testid='confirm-body']")
    items = page.inner_text("[data-testid='confirm-items']")
    said = ("設定庫" in body, "採納現場調整" in body, "沒有未進版草稿" in body)
    assert said == (True, True, True)
    assert "count" in items and "來源 3" in items and "現況 9" in items
    page.click("[data-testid='confirm-cancel']")


def test_cancelling_the_adopt_confirmation_changes_nothing(open_page, repo):
    # D1：取消 → 不送請求、來源不變、歷史沒有新紀錄、沒有 promote-done。
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_diff(open_page())
    posted = []

    def note(request):
        if request.url.endswith("/resolve"):
            posted.append(request.url)

    page.on("request", note)

    page.click("[data-testid='resolve-adopt']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-cancel']")
    page.wait_for_selector("[data-testid='confirm-dialog']:not([open])", state="attached")

    assert ((repo / "files" / "a.yaml").read_text(encoding="utf-8"), posted) == ("count: 3\n", [])
    assert page.query_selector("[data-testid='promote-done']:not([hidden])") is None


def test_adopt_confirmation_mentions_a_pending_draft(open_page, repo):
    # D1：這份有未進版草稿 → 確認框說草稿留著、比對的來源值會換成現況。
    _drift_in_root(repo, "count: 3\n", "count: 9\n")
    page = _open_panel(open_page())
    page.fill(_param_value("count"), "5")
    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save']")
    page.wait_for_selector(
        f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-note']", state="visible"
    )
    page.click("[data-testid='panel-diff']")
    page.wait_for_selector(f"[data-testid='diff-{_PARAM_UID}']", state="visible")

    page.click("[data-testid='resolve-adopt']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    assert "1 份未進版草稿" in page.inner_text("[data-testid='confirm-body']")
    page.click("[data-testid='confirm-cancel']")


# ── F21：退版確認框看目標現況 ──────────────────────────────────────────────────────


def _open_first_version_revert(page):
    _select_first_version(page)
    page.click("[data-testid='history-revert']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    return _revert_confirmation(page)


def _revert_confirmation(page) -> dict:
    """開著的退版確認框：內文、項目、警告段（`confirm-warning`）的文字與可見性，
    以及警告與內文的顏色。警告的紅用 `--drift`（和清單上「偏離」同一個紅），
    拿一個暫時元素把那個變數算成實際顏色來比。"""
    return page.evaluate(
        """() => {
          const text = (sel) => document.querySelector(sel)?.innerText ?? null;
          const warning = document.querySelector("[data-testid='confirm-warning']");
          const probe = document.createElement("span");
          probe.style.color = "var(--drift)";
          document.body.appendChild(probe);
          const drift = getComputedStyle(probe).color;
          probe.remove();
          return {
            body: text("[data-testid='confirm-body']"),
            items: text("[data-testid='confirm-items']"),
            warning: warning ? warning.innerText : null,
            warning_visible: !!warning && !warning.hidden
              && getComputedStyle(warning).display !== "none",
            warning_color: warning ? getComputedStyle(warning).color : null,
            body_color: getComputedStyle(
              document.querySelector("[data-testid='confirm-body']")).color,
            drift_color: drift,
          };
        }"""
    )


def test_revert_confirmation_warns_when_the_target_was_changed_on_the_machine(
    open_page, browse_root, api
):
    # C1：目標在介面外被改過 → 紅字提醒現場修改會被蓋掉，項目多一欄「現況」；取消 → 目標不變。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 3\n"])
    target = pathlib.Path(entry["target"])
    target.write_text("count: 9\n", encoding="utf-8")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    asked = _open_first_version_revert(page)
    page.click("[data-testid='confirm-cancel']")

    said = (
        "機器上這份檔目前和來源不同" in asked["warning"],
        "現況 9" in asked["items"],
        "當下的快照" in asked["body"],
    )
    assert said == (True, True, True)
    assert target.read_text(encoding="utf-8") == "count: 9\n"


def test_the_drift_warning_is_a_separate_red_paragraph(open_page, browse_root, api):
    # 第 4 批重驗（10/31）：警告接在內文裡、灰白字，看不出是警告。
    # 改成獨立段落、用偏離的紅、和內文不同色。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 3\n"])
    pathlib.Path(entry["target"]).write_text("count: 9\n", encoding="utf-8")
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    asked = _open_first_version_revert(page)
    page.click("[data-testid='confirm-cancel']")

    looks = (
        asked["warning_visible"],
        asked["warning_color"] == asked["drift_color"],
        asked["warning_color"] != asked["body_color"],
        "機器上這份檔目前和來源不同" in asked["body"],
    )
    assert looks == (True, True, True, False)


def test_revert_confirmation_says_it_cannot_tell_when_the_target_is_unreadable(
    open_page, browse_root, api
):
    # C1：目標讀不到（具名管道）→ 明說無法確認現況，不當成沒有偏離；F14 之後不會卡住。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 3\n"])
    target = pathlib.Path(entry["target"])
    target.unlink()
    os.mkfifo(target)
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    asked = _open_first_version_revert(page)
    page.click("[data-testid='confirm-cancel']")

    said = (
        "無法確認機器上的現況" in asked["warning"],
        "機器上這份檔目前和來源不同" in asked["warning"],
    )
    assert said == (True, False)


def test_the_cannot_tell_warning_is_the_same_red_paragraph(open_page, browse_root, api):
    # 第 4 批重驗（10/31）：「無法確認機器上的現況」也要是那個獨立的紅色段落，不只是內文裡的一句。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 3\n"])
    target = pathlib.Path(entry["target"])
    target.unlink()
    os.mkfifo(target)
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    asked = _open_first_version_revert(page)
    page.click("[data-testid='confirm-cancel']")

    looks = (
        asked["warning_visible"],
        asked["warning_color"] == asked["drift_color"],
        asked["warning_color"] != asked["body_color"],
        "無法確認" in asked["body"],
    )
    assert looks == (True, True, True, False)


def test_revert_confirmation_says_the_target_is_missing(open_page, browse_root, api):
    # C1：目標不存在（未部署）→ 說退版會把它寫出。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 3\n"])
    pathlib.Path(entry["target"]).unlink()
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    asked = _open_first_version_revert(page)
    page.click("[data-testid='confirm-cancel']")

    # 未部署不是警告：留在內文、紅色段落不出現。
    assert ("未部署" in asked["body"], asked["warning_visible"]) == (True, False)


def test_revert_confirmation_has_no_drift_warning_when_in_sync(open_page, browse_root, api):
    # C1：一致 → 沒有偏離／無法確認的段，但一律註明是當下快照。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 3\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    asked = _open_first_version_revert(page)
    page.click("[data-testid='confirm-cancel']")

    said = ("現場修改" in asked["body"], "無法確認" in asked["body"], "當下的快照" in asked["body"])
    assert (said, asked["warning_visible"]) == ((False, False, True), False)


def test_revert_confirmation_rereads_the_target_when_opened(open_page, browse_root, api):
    # C1：判定用的是按下當下重讀的現況——歷史開著之後才在介面外改目標，確認框仍看得到。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 3\n"])
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])
    _select_first_version(page)
    pathlib.Path(entry["target"]).write_text("count: 7\n", encoding="utf-8")

    page.click("[data-testid='history-revert']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    asked = _revert_confirmation(page)
    page.click("[data-testid='confirm-cancel']")

    seen = ("機器上這份檔目前和來源不同" in asked["warning"], "現況 7" in asked["items"])
    assert seen == (True, True)


# ── F11：退版算內容變更 ───────────────────────────────────────────────────────────


def test_a_revert_is_listed_as_a_content_change_with_its_behaviour_name(
    open_page, browse_root, api
):
    # E1：退版後「只看內容變更」（預設）列出那一筆，行為描述仍是「退回舊版本」、帶作者與時間。
    # 三版：預設的歷史不含匯入那筆，content[-1] 是 →2 那版
    # （兩版時它會是現在這版，退回到自己不成立）。
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n", "count: 3\n"])
    content = _api_json(api, "GET", f"/api/configs/{entry['uid']}/history")
    _api_json(api, "POST", f"/api/configs/{entry['uid']}/revert", {"version": content[-1]["sha"]})
    page = _open_history(open_page(identity=_REMEMBERED), entry["uid"])

    newest = page.inner_text(f"[data-testid='{_entries(page)[0]}']")

    assert ("退回舊版本" in newest, "修改參數" in newest, _NAME in newest) == (True, False, True)


# ── 草稿有主人（ADR-00000032，第 5 批 F22／F7）──────────────────────────────────


def _handed_over_draft(open_page, api, repo):
    """甲存了一份草稿後釋放編輯權；回 (乙的頁面, 甲的名字)。
    乙是另一個瀏覽器（新 context＝新票）。"""
    _listing_many(repo, {"a": "count: 3\n"})
    first = open_page(identity=None)
    _fill_identity(first, "甲編輯")
    first.wait_for_selector("[data-testid='config-tree']", state="visible")
    _save_draft_for(first, _PARAM_UID, "count", "4")
    token = first.evaluate("sessionToken")
    first.context.request.delete(f"{api}/api/session/lock", data={"token": token})
    # 不關這個頁面：覆蓋率收尾要透過 CDP 讀它（關掉會在 teardown 失敗）。它會在下一次續期時轉唯讀。
    second = open_page(identity={"name": "乙進版", "email": "yi@example.com", "role": "user"})
    second.wait_for_selector("[data-testid='config-tree']", state="visible")
    return second, "甲編輯"


def test_the_draft_marks_say_who_saved_it_and_the_full_list_opens_by_keyboard(open_page, api, repo):
    # 草稿點的 title 與區塊的草稿指示寫最後儲存者；完整參與者名單用可聚焦的按鈕開，不只靠 title。
    page, drafter = _handed_over_draft(open_page, api, repo)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-draft-{_PARAM_UID}']", state="visible")

    page.focus(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='draft-owners']")
    page.keyboard.press("Enter")
    page.wait_for_selector("[data-testid='draft-owners-list']", state="visible")

    marks = (
        page.get_attribute(_draft_dot(_PARAM_UID), "title"),
        page.inner_text(f"[data-testid='panel-draft-{_PARAM_UID}']"),
        page.inner_text("[data-testid='draft-owners-list']"),
    )
    assert all(drafter in mark for mark in marks)


def test_saving_in_a_panel_opened_before_the_draft_shows_who_saved_it(open_page, repo):
    # 區塊在儲存前就開著（還沒有草稿）：儲存成功後草稿指示要寫「你」、參與者按鈕要出現
    # ——不是只把「● 草稿」取消隱藏（第 5 批重驗 A2：開著的區塊只見「● 草稿」、沒有按鈕）。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.fill(_param_value("count"), "4")

    _save(page)

    page.wait_for_selector(f"[data-testid='panel-draft-{_PARAM_UID}']", state="visible")
    assert (
        page.inner_text(f"[data-testid='panel-draft-{_PARAM_UID}']"),
        page.is_visible(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='draft-owners']"),
    ) == ("● 草稿（你）", True)


def test_taking_over_someone_elses_drafts_is_announced_and_promoting_asks_first(
    open_page, api, repo
):
    # 接手橫幅說接手了誰的幾份；這批含別人的草稿 → 進版先經確認：取消不送請求、歷史不變；
    # 確認後 author 是進版者、歷史列另寫「含〈甲〉存的草稿」。
    page, drafter = _handed_over_draft(open_page, api, repo)
    page.wait_for_selector("[data-testid='promote-done']:not([hidden])", state="attached")
    announced = page.inner_text("[data-testid='promote-done']")
    before = _api_json(api, "GET", f"/api/configs/{_PARAM_UID}/history")

    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    asked = (page.inner_text("[data-testid='confirm-title']"),
             page.inner_text("[data-testid='confirm-items']"))
    page.click("[data-testid='confirm-cancel']")
    unchanged = _api_json(api, "GET", f"/api/configs/{_PARAM_UID}/history") == before

    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector("[data-testid='promote-done']:has-text('已進版')")
    page.dblclick(f"[data-testid='tree-item-{_PARAM_UID}']")
    page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}']", state="visible")
    page.get_by_role("button", name="歷史").click()
    page.wait_for_selector("[data-testid^='history-entry-']", state="visible")
    newest = _entries(page)[0]
    row = page.inner_text(f"[data-testid='{newest}']")

    assert f"接手了{drafter}" in announced.replace("〈", "").replace("〉", "")
    said = ("別人存的草稿" in asked[0], drafter in asked[1], "不重複" in asked[1])
    assert said == (True, True, True)
    assert unchanged
    assert ("乙進版" in row, drafter in page.inner_text(
        f"[data-testid='{newest}'] [data-testid='history-drafted-by']"
    )) == (True, True)


def test_promoting_only_your_own_drafts_does_not_ask(open_page, repo):
    # 全是自己存的：維持直接進版，沒有確認框。
    _listing_many(repo, {"a": "count: 3\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")

    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='promote-done']:has-text('已進版')")

    assert page.query_selector("[data-testid='confirm-dialog'][open]") is None


def test_after_a_renew_timeout_the_banner_says_whether_the_drafts_are_still_there(
    open_page, api, repo, in_process_backend_needed
):
    # F7：續期逾時轉唯讀時，橫幅依實際狀態說草稿還在不在——還在：「會接回」；被別人清掉：「已不在」。
    _listing_many(repo, {"a": "count: 3\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    (ticket,) = [c["value"] for c in page.context.cookies() if c["name"] == "cm_browser"]
    (box,) = [
        found for found in gc.get_objects()
        if isinstance(found, LockBox) and found.holder_ticket == ticket
    ]
    real_clock, real_timeout = box.clock, box.lock.timeout
    try:
        # 過續期逾時、不到閒置逾時（部署模式 10 分鐘，會把人退出並清草稿）——看的是前者。
        box.lock.timeout = datetime.timedelta(minutes=2)
        box.clock = lambda: real_clock() + datetime.timedelta(minutes=3)
        page.evaluate("renewSession(sessionToken)")
        page.wait_for_selector("[data-testid='readonly-banner']", state="visible")
        # 草稿那句是問過後端才補上的（非同步）：等它出現再讀，不讀到半張橫幅。
        page.wait_for_selector("[data-testid='readonly-drafts']", state="visible")
        still_there = page.inner_text("[data-testid='readonly-banner']")

        _api_json(api, "POST", "/api/session", {"name": "林巡檢", "email": "lin@example.com"})
        _api_json(api, "DELETE", "/api/drafts", {})  # 別人取得後清掉
        page.evaluate("askWhyEditingEnded(false, EDITING_ENDED_TEXT)")
        page.wait_for_selector("[data-testid='readonly-banner']:has-text('已不在')")
        gone = page.inner_text("[data-testid='readonly-banner']")
    finally:
        box.clock, box.lock.timeout = real_clock, real_timeout

    assert ("草稿（1 份）還在" in still_there, "會接回" in still_there) == (True, True)
    assert "已不在" in gone and "會接回" not in gone


def test_the_exit_confirmation_lists_drafts_per_participant(open_page, api, repo):
    # 退出確認框逐人列參與份數、另給不重複總數；確認後 session-left 同樣逐人。
    page, drafter = _handed_over_draft(open_page, api, repo)
    _save_draft_for(page, _PARAM_UID, "count", "5")  # 同一份：甲與我都參與

    page.click("[data-testid='exit']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    asked = page.inner_text("[data-testid='confirm-body']")
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector("[data-testid='session-left']", state="visible")
    left = page.inner_text("[data-testid='session-left']")

    listed = (drafter in asked, "你參與 1 份" in asked, "不重複的草稿共 1 份" in asked)
    assert listed == (True, True, True)
    assert drafter in left


def test_a_draft_changed_while_the_promote_confirmation_was_open_is_refused(open_page, api, repo):
    # 確認期間草稿變了（這裡以頁面自己的識別碣再存一份模擬）→ 確認後被拒、沒有新紀錄、重開確認。
    page, _drafter = _handed_over_draft(open_page, api, repo)
    before = _api_json(api, "GET", f"/api/configs/{_PARAM_UID}/history")

    page.click("[data-testid='promote-all']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.evaluate(
        """uid => editFetch(`${API_BASE}/api/drafts`, {method: "POST",
             headers: {"content-type": "application/json"},
             body: JSON.stringify({uid, edits: {count: 9}})})""",
        _PARAM_UID,
    )
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open] :text('草稿已變')")
    page.click("[data-testid='confirm-cancel']")

    assert _api_json(api, "GET", f"/api/configs/{_PARAM_UID}/history") == before


# ── T11：開著的區塊跟著清單走（第 6 批 F31）──────────────────────────────────
# 區塊標頭的狀態與橫幅原本只在開區塊那一刻算一次；「檢查差異」只重畫左側樹。清單重載後，
# 開著的區塊要跟著變：標籤逐字同左側那一列，判不出／未部署橫幅掛上或移除，欄位表不重畫。
_WAIT_SHORT = 5000


def _rescan_done(page):
    page.click("[data-testid='rescan']")
    page.wait_for_selector("[data-testid='scan-status'][data-state='done']")


def _swap_target_for_a_fifo(target) -> None:
    target.unlink()
    os.mkfifo(target)


def _restore_target(target, content: str = "count: 3\n") -> None:
    target.unlink()
    target.write_text(content, encoding="utf-8")


def test_an_open_panel_follows_the_list_into_cannot_tell_with_the_reason(open_page, repo):
    # 區塊先開（一致）再檢查差異：標籤變「錯誤」，橫幅寫那一列的原因與下一步。
    _listing_with(repo, "count: 3\n")
    target = repo / "deployed" / "p.yaml"
    page = _open_panel(open_page())
    page.wait_for_selector(f"[data-testid='panel-status-{_PARAM_UID}']:has-text('一致')")
    _swap_target_for_a_fifo(target)
    try:
        _rescan_done(page)
        banner = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='error-banner']"
        page.wait_for_selector(banner, timeout=_WAIT_SHORT)
        reason = page.get_attribute("[data-testid='row-error']", "title")
        shown = page.inner_text(banner)
        status = page.inner_text(f"[data-testid='panel-status-{_PARAM_UID}']")
    finally:
        _restore_target(target)

    assert (status, reason in shown) == ("錯誤", True)


def test_an_open_panel_clears_the_old_error_after_the_target_is_restored(open_page, repo):
    # 區塊在「錯誤」時開的：目標修好再檢查差異，標籤回「一致」、橫幅消失。
    _listing_with(repo, "count: 3\n")
    target = repo / "deployed" / "p.yaml"
    _swap_target_for_a_fifo(target)
    try:
        page = _open_panel(open_page())
        page.wait_for_selector(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='error-banner']")
    finally:
        _restore_target(target)

    _rescan_done(page)

    page.wait_for_selector("[data-testid='status-dot'][data-state='in_sync']")
    page.wait_for_selector(
        f"[data-testid='panel-status-{_PARAM_UID}']:has-text('一致')", timeout=_WAIT_SHORT
    )
    banner = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='error-banner']"
    assert page.query_selector(banner) is None


def test_an_open_panels_status_label_follows_the_list_into_drift_and_keeps_typing(open_page, repo):
    # 非錯誤的狀態也要同步；欄位表不重畫——還沒儲存的輸入留著。
    _listing_with(repo, "count: 3\n")
    target = repo / "deployed" / "p.yaml"
    page = _open_panel(open_page())
    page.fill(_param_value("count"), "7")
    target.write_text("count: 99\n", encoding="utf-8")

    _rescan_done(page)

    page.wait_for_selector("[data-testid='status-dot'][data-state='drift']")
    page.wait_for_selector(
        f"[data-testid='panel-status-{_PARAM_UID}']:has-text('偏離')", timeout=_WAIT_SHORT
    )
    assert page.input_value(_param_value("count")) == "7"


def test_an_open_panel_follows_the_list_into_missing_and_back_after_writing_out(open_page, repo):
    # 目標被刪 → 檢查差異 → 開著的區塊出現未部署橫幅與「寫出到目標」；寫回後橫幅移除。
    # 目標放在白名單內（寫出修復只寫白名單內的位置），比照 `_missing`。
    target = _listing_many(repo, {"p": "count: 3\n"})["p"]
    target.chmod(0o640)
    _commit_listing(repo)
    page = _open_panel(open_page())
    target.unlink()

    _rescan_done(page)

    page.wait_for_selector("[data-testid='status-dot'][data-state='missing']")
    page.wait_for_selector(_MISSING, timeout=_WAIT_SHORT)
    page.click(_APPLY)
    page.wait_for_selector("[data-testid='promote-done']:not([hidden])")
    page.wait_for_selector(f"[data-testid='panel-status-{_PARAM_UID}']:has-text('一致')")
    assert page.query_selector(_MISSING) is None


# ── T11：白名單頁的預覽與加入同一判準（第 6 批 F30／F4）─────────────────────────


def _unstable_prefix_on_disk(tmp_path):
    inside = tmp_path / "f30_inside"
    outside = tmp_path / "f30_outside"
    inside.mkdir()
    outside.mkdir()
    (inside / "loop").symlink_to(inside / "loop")
    (inside / "link_out").symlink_to(outside)
    (inside / "esc").symlink_to("loop/../link_out")
    return inside / "esc"


def test_previewing_a_relative_prefix_says_to_use_an_absolute_path(open_page):
    page = _open_whitelist_as_developer(open_page())

    page.fill("[data-testid='whitelist-add-input']", "srv/cm")
    page.get_by_role("button", name="預覽").click()

    page.wait_for_selector("[data-testid='whitelist-error']", state="visible")
    said = page.inner_text("[data-testid='whitelist-error']")
    assert (
        "以 / 開頭的絕對路徑" in said,
        "/opt/config_manager" in said,
        page.is_visible("[data-testid='whitelist-preview']"),
    ) == (True, False, False)


def test_previewing_an_unstable_prefix_names_only_what_was_typed(open_page, tmp_path):
    prefix = _unstable_prefix_on_disk(tmp_path)
    page = _open_whitelist_as_developer(open_page())

    page.fill("[data-testid='whitelist-add-input']", str(prefix))
    page.get_by_role("button", name="預覽").click()

    page.wait_for_selector("[data-testid='whitelist-error']", state="visible")
    said = page.inner_text("[data-testid='whitelist-error']")
    assert (str(prefix) in said, "link_out" in said) == (True, False)


def test_adding_a_relative_prefix_is_refused_with_the_same_sentence_and_no_confirmation(open_page):
    page = _open_whitelist_as_developer(open_page())

    page.fill("[data-testid='whitelist-add-input']", "srv/cm")
    page.get_by_role("button", name="加入白名單").click()

    page.wait_for_selector("[data-testid='whitelist-error']", state="visible")
    said = page.inner_text("[data-testid='whitelist-error']")
    assert (
        "以 / 開頭的絕對路徑" in said,
        page.query_selector("[data-testid='confirm-dialog'][open]") is None,
        page.query_selector("[data-testid='whitelist-root-srv/cm']") is None,
    ) == (True, True, True)


# ── T11：確認畫面的語法錯誤說原因、格式選錯列候選（第 7 批 F2；U06 的 3b／3c 回歸）────


def test_a_wrong_format_choice_suggests_the_formats_that_parse(open_page, browse_root):
    (browse_root / "actually.toml").write_text('name = "x"\ncount = 3\n', encoding="utf-8")
    page = _open_confirm(open_page(), browse_root, "actually.toml")  # 副檔名建議 toml，偵測成功

    page.select_option("[data-testid='onboard-format']", "json")

    page.wait_for_selector("[data-testid='onboard-error']:not([hidden])")
    said = page.inner_text("[data-testid='onboard-error']")
    assert (
        "內容也可解析為 toml" in said,
        said.count("（第"),
        page.get_by_role("button", name="確認寫入").is_disabled(),
    ) == (True, 1, True)

    page.select_option("[data-testid='onboard-format']", "toml")  # 改回去：重新偵測、錯誤消失

    page.wait_for_selector("text=將以 hostname")
    assert page.is_hidden("[data-testid='onboard-error']")


# ── T11：區塊開著時變偏離，差異與採納確認比的是現在的目標（F32，11/4 整合走查）────────
# 區塊在「一致」時打開，之後目標在介面外被改：清單重載後標頭會變偏離（F31），差異表與採納確認框
# 也要是 5 → 9，不能只看偏離標籤。


def _drift_while_the_panel_is_open(open_page, repo):
    target = _listing_many(repo, {"a": "count: 5\n"})["a"]
    page = _open_panel(open_page())
    page.wait_for_selector(f"[data-testid='panel-status-{_PARAM_UID}']:has-text('一致')")
    target.write_text("count: 9\n", encoding="utf-8")
    page.click("[data-testid='rescan']")
    page.wait_for_selector(f"[data-testid='panel-status-{_PARAM_UID}']:has-text('偏離')")
    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-diff']")
    page.wait_for_selector(f"[data-testid='diff-{_PARAM_UID}']", state="visible")
    return page


def test_a_drift_found_while_the_panel_is_open_shows_the_current_target_in_the_diff(
    open_page, repo
):
    page = _drift_while_the_panel_is_open(open_page, repo)

    count = "[data-testid='diff-row-count']"
    assert (
        page.inner_text(f"{count} [data-testid='diff-source-value']"),
        page.inner_text(f"{count} [data-testid='diff-target-value']"),
        "1 個參數不同" in page.inner_text("[data-testid='diff-summary']"),
    ) == ("5", "9", True)


def test_a_drift_found_while_the_panel_is_open_lists_the_current_change_before_adopting(
    open_page, repo
):
    page = _drift_while_the_panel_is_open(open_page, repo)

    page.click("[data-testid='resolve-adopt']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")

    assert "count：來源 5 → 現況 9" in page.inner_text("[data-testid='confirm-items']")


# ── T11：讀取卡住時 15 秒內停止等待並說明（F33、F34、F35；11/9 U04「卡住」補驗）────────
# 後端卡住＝連線收下、不回應：這裡扣住請求不回來模擬（補驗那次是暫停後端容器）。
# 時間用 Playwright 的假時鐘推進，量的是正式的 15 秒：期限前還在等、期限後已說明。
# 期望值來自規格 fix-plan-F33-F35-20261109（使用者 11/9 定案），不是從頁面程式抄來的。
# 寫入不套這個期限（規格第五節）：最後一則確認進版照舊等下去。

_DEADLINE_TEXT = "等了 15 秒沒有收到回應"
_BEFORE_DEADLINE_MS = 14_000
_PAST_DEADLINE_MS = 15_500
_SETTLE_MS = 5_000  # 時間推過期限後，畫面換成說明最多等多久（真實時間）
_SEARCH_PENDING = "[data-testid='search-pending']"
_SEARCH_RETRY = "[data-testid='search-retry']"
_STARTUP_PENDING = "[data-testid='startup-pending']"
_LOAD_ERROR = "[data-testid='load-error']"
_RESCAN = "[data-testid='rescan']"
_TREE = "[data-testid='config-tree']"
_MODE_BADGE = "[data-testid='current-mode']"
_IDENTITY_FORM = "[data-testid='identity-form']"


def _with_clock(open_page):
    """開頁之前裝上假時鐘的 open_page。裝上之後時間照常走，要量期限時再用 `_freeze` 停住。"""
    return functools.partial(open_page, prepare=lambda page: page.clock.install())


def _freeze(page) -> None:
    """停住頁面的時鐘：之後只有 `run_for` 讓時間前進，期限前後的兩個時刻才量得準。"""
    page.clock.pause_at(page.evaluate("() => Date.now()") + 1_000)


class _Held:
    """扣住符合的 GET 請求不回（後端卡住）；`holding` 關掉之後，新的請求照常放行。

    放行或回應一個扣住的請求時，頁面可能已經因為逾時把它中止了——那就沒有東西可送，略過。
    """

    def __init__(self, page, pattern: str) -> None:
        self.routes: list = []
        self.holding = True
        page.route(pattern, self._handle)

    def _handle(self, route) -> None:
        if route.request.method != "GET" or not self.holding:
            route.continue_()
        elif hold_back(route):
            self.routes.append(route)

    def wait_for(self, page, count: int) -> None:
        """等到扣住第 `count` 個請求：確認測試真的走到「請求送出、沒有回應」那一步。"""
        for _ in range(100):
            if len(self.routes) >= count:
                return
            page.wait_for_timeout(50)
        raise AssertionError(f"沒有扣到第 {count} 個請求：測試沒有走到卡住的情境")

    def answer(self, index: int, **response) -> None:
        with contextlib.suppress(BrowserError):
            self.routes[index].fulfill(**response)

    def let_through(self, index: int) -> None:
        with contextlib.suppress(BrowserError):
            self.routes[index].continue_()


@pytest.fixture
def stalled_body():
    """回了標頭、內容送到一半就停住的服務：標頭到了，內容卻一直讀不完。

    `page.route` 只能一次回完整個回應，做不出這種情況，所以另起一個；頁面的請求用
    `route.continue_(url=…)` 轉過來，頁面看到的網址不變。跨來源照真的來，回 CORS 標頭。
    """
    release = threading.Event()
    reached = threading.Event()

    class _Stall(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            reached.set()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "4096")
            self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin", "*"))
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.end_headers()
            self.wfile.write(b'{"query": ')
            self.wfile.flush()
            release.wait(timeout=60)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stall)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", reached
    release.set()
    server.shutdown()
    server.server_close()


def _searched(open_page, repo):
    """兩份 config、範圍「config 名稱」、已經搜過「a」（樹上只剩 a）；時鐘裝好、照常走。"""
    page = _two_entries(_with_clock(open_page), repo)
    page.fill(_SEARCH, "a")
    page.wait_for_function(_ONE_DOT)
    return page


def _search_times_out(page) -> _Held:
    """（時鐘已停）輸入「b」、搜尋扣住不回，時間推過期限，等到搜尋失敗出現。"""
    held = _Held(page, _ANY_SEARCH)
    page.fill(_SEARCH, "b")
    page.clock.run_for(200)  # 打字後 150ms 才送出
    held.wait_for(page, 1)
    page.clock.run_for(_PAST_DEADLINE_MS)
    page.wait_for_selector(_SEARCH_ERROR, timeout=_SETTLE_MS)
    return held


def test_a_waiting_search_says_the_tree_still_shows_the_previous_query(open_page, repo):
    # F33：等待中的舊結果要標明是舊的——寫出這次的字與上一次的字，樹標成進行中。
    page = _searched(open_page, repo)
    held = _Held(page, _ANY_SEARCH)

    page.fill(_SEARCH, "b")
    held.wait_for(page, 1)

    page.wait_for_selector(_SEARCH_PENDING, state="visible", timeout=_SETTLE_MS)
    said = page.inner_text(_SEARCH_PENDING)
    assert (
        "正在搜尋「b」" in said,
        "「a」的結果" in said,
        "還不是這次" in said,
        page.get_attribute(_TREE, "aria-busy"),
    ) == (True, True, True, "true")


def test_a_waiting_search_from_the_full_list_says_the_full_list_is_still_shown(open_page, repo):
    page = _two_entries(open_page, repo)
    held = _Held(page, _ANY_SEARCH)

    page.fill(_SEARCH, "b")
    held.wait_for(page, 1)

    page.wait_for_selector(_SEARCH_PENDING, state="visible", timeout=_SETTLE_MS)
    said = page.inner_text(_SEARCH_PENDING)
    assert ("正在搜尋「b」" in said, "完整清單" in said) == (True, True)


def test_a_search_with_no_answer_stops_waiting_after_15_seconds(open_page, repo):
    # F33：期限前還在等；期限後是搜尋失敗、說等了 15 秒，舊結果不在樹上，摘要尚未重新確認。
    page = _searched(open_page, repo)
    page.click(_RESCAN)
    _scan_says(page, "全部一致")
    _freeze(page)
    held = _Held(page, _ANY_SEARCH)
    page.fill(_SEARCH, "b")
    page.clock.run_for(200)
    held.wait_for(page, 1)
    page.clock.run_for(_BEFORE_DEADLINE_MS - 200)
    page.wait_for_timeout(300)
    waiting = page.query_selector(_SEARCH_ERROR) is None

    page.clock.run_for(_PAST_DEADLINE_MS - _BEFORE_DEADLINE_MS)

    page.wait_for_selector(_SEARCH_ERROR, timeout=_SETTLE_MS)
    assert (
        waiting,
        _DEADLINE_TEXT in page.inner_text(_SEARCH_ERROR),
        page.query_selector(f"[data-testid='tree-item-{_PARAM_UID}']") is None,
        page.is_hidden(_SEARCH_PENDING),
        "尚未重新確認" in page.inner_text(_SCAN),
    ) == (True, True, True, True, True)


def test_search_retry_after_a_timeout_shows_the_current_result(open_page, repo):
    page = _searched(open_page, repo)
    _freeze(page)
    held = _search_times_out(page)
    held.holding = False

    page.click(_SEARCH_RETRY, timeout=_SETTLE_MS)
    page.clock.run_for(200)

    page.wait_for_selector(
        f"[data-testid='tree-item-{_SECOND_UID}']", state="visible", timeout=_SETTLE_MS
    )
    assert (
        page.query_selector(f"[data-testid='tree-item-{_PARAM_UID}']") is None,
        page.query_selector(_SEARCH_ERROR) is None,
    ) == (True, True)


def test_a_search_answer_after_the_timeout_does_not_replace_the_explanation(open_page, repo):
    # 逾時之後才到的成功：畫面仍是「等了 15 秒」，不自己跳成那一次的結果（要看現況就重試）。
    page = _searched(open_page, repo)
    _freeze(page)
    held = _search_times_out(page)

    held.answer(0, status=200, content_type="application/json", body=_hits(_SECOND_UID))
    page.wait_for_timeout(500)

    assert (
        page.is_visible(_SEARCH_ERROR),
        page.query_selector(f"[data-testid='tree-item-{_SECOND_UID}']") is None,
    ) == (True, True)


def test_late_answers_to_a_timed_out_search_do_not_overwrite_the_next_one(open_page, repo):
    # 逾時的那一次晚到一個錯誤：不蓋掉之後那一次（還在等的「a」），也不顯示那個錯誤。
    page = _searched(open_page, repo)
    _freeze(page)
    held = _search_times_out(page)
    page.fill(_SEARCH, "a")
    page.clock.run_for(200)
    held.wait_for(page, 2)

    held.answer(0, status=500, content_type="text/plain", body="late")
    page.wait_for_timeout(500)
    pending = page.inner_text(_SEARCH_PENDING)
    late_error_shown = "後端回了 500" in page.inner_text(_TREE)
    held.answer(1, status=200, content_type="application/json", body=_hits(_PARAM_UID))

    page.wait_for_selector(
        f"[data-testid='tree-item-{_PARAM_UID}']", state="visible", timeout=_SETTLE_MS
    )
    assert (
        "正在搜尋「a」" in pending,
        late_error_shown,
        page.query_selector(_SEARCH_ERROR) is None,
    ) == (True, False, True)


def test_a_search_whose_answer_never_finishes_arriving_also_stops_at_15_seconds(
    open_page, repo, api, stalled_body
):
    # 期限涵蓋讀完並解析回應，不只等到標頭：標頭到了、內容停住，15 秒後一樣說明。
    stall, reached = stalled_body
    page = _searched(open_page, repo)
    page.route(
        _ANY_SEARCH, lambda route: route.continue_(url=route.request.url.replace(api, stall))
    )
    _freeze(page)

    page.fill(_SEARCH, "b")
    page.clock.run_for(200)
    for _ in range(100):
        if reached.is_set():
            break
        page.wait_for_timeout(50)
    page.clock.run_for(_PAST_DEADLINE_MS)

    page.wait_for_selector(_SEARCH_ERROR, timeout=_SETTLE_MS)
    assert (reached.is_set(), _DEADLINE_TEXT in page.inner_text(_SEARCH_ERROR)) == (True, True)


def _listed(open_page, repo):
    """兩份 config 都在樹上；時鐘裝好、照常走。"""
    _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n"})
    page = _enter_identity(_with_clock(open_page)())
    page.wait_for_selector(f"[data-testid='tree-item-{_SECOND_UID}']", state="visible")
    return page


def test_rescan_with_no_answer_ends_after_15_seconds_and_lets_you_act_again(open_page, repo):
    # F34：期限前仍檢查中、退出停用（F3 照舊）；期限後按鈕可再按、讀不到清單、檢查失敗、退出恢復。
    page = _listed(open_page, repo)
    _freeze(page)
    held = _Held(page, "**/api/configs")
    page.click(_RESCAN)
    held.wait_for(page, 1)
    page.clock.run_for(_BEFORE_DEADLINE_MS)
    page.wait_for_timeout(300)
    still_checking = (_busy(page, _RESCAN), page.is_disabled(_EXIT))

    page.clock.run_for(_PAST_DEADLINE_MS - _BEFORE_DEADLINE_MS)

    page.wait_for_selector(f"{_RESCAN}:not([aria-busy='true'])", timeout=_SETTLE_MS)
    assert (
        still_checking,
        page.inner_text(_RESCAN),
        page.is_enabled(_RESCAN),
        _DEADLINE_TEXT in page.inner_text(_LOAD_ERROR),
        "檢查失敗" in page.inner_text(_SCAN),
        page.is_enabled(_EXIT),
    ) == ((True, True), "檢查差異", True, True, True, True)


def test_rescan_and_its_search_rerun_share_one_15_second_deadline(open_page, repo):
    # 搜尋框有字：清單第 10 秒才讀到、重跑的搜尋不回 → 從按下起第 15 秒就結束，不是第 25 秒。
    page = _searched(open_page, repo)
    _freeze(page)
    configs = _Held(page, "**/api/configs")
    searches = _Held(page, _ANY_SEARCH)
    page.click(_RESCAN)
    configs.wait_for(page, 1)
    page.clock.run_for(10_000)
    configs.let_through(0)
    searches.wait_for(page, 1)  # 清單讀到了，接著重跑搜尋（F27）——這一發也扣住
    page.clock.run_for(_BEFORE_DEADLINE_MS - 10_000)
    page.wait_for_timeout(300)
    still_checking = _busy(page, _RESCAN)

    page.clock.run_for(_PAST_DEADLINE_MS - _BEFORE_DEADLINE_MS)

    page.wait_for_selector(f"{_RESCAN}:not([aria-busy='true'])", timeout=_SETTLE_MS)
    said = page.inner_text(_SCAN)
    assert (still_checking, "清單已重新讀到" in said, _DEADLINE_TEXT in said) == (True, True, True)


def test_a_late_answer_to_a_timed_out_rescan_does_not_overwrite_the_next_one(open_page, repo):
    # 第一次逾時、第二次還在等時，第一次晚到一份空清單：不蓋掉畫面；第二次回來才是現況。
    page = _listed(open_page, repo)
    _freeze(page)
    held = _Held(page, "**/api/configs")
    page.click(_RESCAN)
    held.wait_for(page, 1)
    page.clock.run_for(_PAST_DEADLINE_MS)
    page.wait_for_selector(_LOAD_ERROR, timeout=_SETTLE_MS)
    page.click(_RESCAN)
    held.wait_for(page, 2)

    held.answer(0, status=200, content_type="application/json", body="[]")
    page.wait_for_timeout(500)
    meanwhile = (_busy(page, _RESCAN), page.query_selector("[data-testid='empty-state']") is None)
    held.let_through(1)

    page.wait_for_selector(
        f"[data-testid='tree-item-{_SECOND_UID}']", state="visible", timeout=_SETTLE_MS
    )
    assert (meanwhile, "全部一致" in page.inner_text(_SCAN)) == ((True, True), True)


def _promote_with_no_answer(open_page, repo, late=0.0):
    # 寫入不套讀取期限：進版送出後 20 秒沒有回應，仍是進行中、「退出」仍停用（F3 照舊）。
    _listing_many(repo, {"a": "count: 3\n"})
    page = _enter_identity(_with_clock(open_page)())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    _freeze(page)
    held, _release = _hold(page, "**/api/promote", late=late)
    button = "[data-testid='promote-all']"

    page.click(button)
    page.wait_for_selector(f"{button}[aria-busy='true']")
    wait_until_held(page, held)  # 快轉之前等到扣住（#499）；下面的固定等待留給頁面對快轉作出反應
    page.clock.run_for(20_000)
    page.wait_for_timeout(300)

    assert (len(held), _busy(page, button), page.is_disabled(_EXIT)) == (1, True, True)


def test_a_promote_with_no_answer_is_not_cut_off_by_the_read_deadline(open_page, repo):
    _promote_with_no_answer(open_page, repo)


def test_a_promote_with_no_answer_is_not_cut_off_even_when_the_request_arrives_late(
    open_page, repo
):
    # 頁面的時鐘停住了，所以不在頁面延後，改由規格這邊晚 _LATE_MS 毫秒才記進扣住的清單。
    _promote_with_no_answer(open_page, repo, late=_LATE_MS / 1000)


def _startup_held(open_page, **options):
    """開頁時問模式與身分的請求都扣住不回（後端卡住時重新載入）。

    時鐘在開頁**之前**就停住：開頁時的期限是頁面一開始跑就起的，開頁後才停的話，它起在時間照常走
    的那一段，實測（CI run 42560061147）比停住那一刻早到十幾秒，量不出期限前的樣子。開頁前停住，
    期限就從停住的那一刻算，和其他期限測試（觸發前先停）一樣。
    """
    holders = {}

    def prepare(page):
        page.clock.install()
        page.clock.pause_at(int(time.time() * 1000) + 1_000)
        holders["held"] = _Held(page, "**/api/{mode,session}")

    page = open_page(prepare=prepare, **options)
    holders["held"].wait_for(page, 1)
    return page, holders["held"]


def _startup_times_out(page) -> None:
    page.clock.run_for(_PAST_DEADLINE_MS)
    page.wait_for_selector(f"{_UNREACHABLE_NOTICE}:not([hidden])", timeout=_SETTLE_MS)


def test_the_page_says_it_is_asking_the_backend_while_mode_and_identity_are_pending(open_page):
    # F35：後端卡住時重新載入，不是整頁空白——一打開就看得到正在詢問後端。
    page, _held = _startup_held(open_page)

    page.wait_for_selector(_STARTUP_PENDING, state="visible", timeout=_SETTLE_MS)
    assert "正在向後端詢問模式與身分" in page.inner_text(_STARTUP_PENDING)


def test_a_startup_with_no_answer_shows_an_unconfirmed_identity_page_within_15_seconds(
    open_page,
):
    # F35：模式與身分同時問、共用 15 秒（先後問要 30 秒）；身分頁寫明兩項都尚未確認，
    # 不讓人以為已確認沒有身分或可以編輯：徽章模式未知、不提供「記住我」。
    page, _held = _startup_held(open_page)
    page.clock.run_for(_BEFORE_DEADLINE_MS)
    page.wait_for_timeout(300)
    waiting = page.is_hidden(_IDENTITY_FORM)

    page.clock.run_for(_PAST_DEADLINE_MS - _BEFORE_DEADLINE_MS)

    page.wait_for_selector(f"{_UNREACHABLE_NOTICE}:not([hidden])", timeout=_SETTLE_MS)
    said = page.inner_text(_UNREACHABLE_NOTICE).strip()
    assert (
        waiting,
        page.is_visible(_IDENTITY_FORM),
        said.startswith("模式與身分尚未確認。"),
        said.count(_DEADLINE_TEXT),
        page.is_visible(_RETRY),
        page.text_content(_MODE_BADGE),
        page.is_hidden("[data-testid='remember-device']"),
        page.is_hidden(_STARTUP_PENDING),
    ) == (True, True, True, 2, True, "模式未知", True, True)


def test_answers_after_a_startup_timeout_do_not_move_the_page_on_their_own(open_page):
    # 逾時之後後端才回：頁面不自己跳到清單（有記住的身分也一樣），按「重試」才進清單。
    page, held = _startup_held(open_page, identity=_REMEMBERED)
    _startup_times_out(page)
    held.holding = False
    for index in range(len(held.routes)):
        held.let_through(index)
    page.wait_for_timeout(500)
    stayed = (page.is_visible(_IDENTITY_FORM), page.is_visible(_UNREACHABLE_NOTICE))

    page.click(_RETRY)

    page.wait_for_selector(_TREE, state="visible", timeout=_SETTLE_MS)
    assert stayed == (True, True)


def test_retry_during_a_stuck_backend_also_stops_after_15_seconds(open_page):
    page, _held = _startup_held(open_page)
    _startup_times_out(page)
    page.click(_RETRY)
    page.wait_for_selector(f"{_RETRY}[aria-busy='true']")

    page.clock.run_for(_PAST_DEADLINE_MS)

    page.wait_for_selector(f"{_RETRY}:not([aria-busy])", timeout=_SETTLE_MS)
    assert _DEADLINE_TEXT in page.inner_text(_UNREACHABLE_NOTICE)


def test_late_startup_answers_do_not_overwrite_a_retry_in_progress(open_page):
    # 重試還在等時，逾時那一次晚到的成功（模式＝開發）不改徽章、不結束重試；重試逾時後照樣說明。
    page, held = _startup_held(open_page)
    _startup_times_out(page)
    first = len(held.routes)
    page.click(_RETRY)
    held.wait_for(page, first + 1)

    for index in range(first):
        body = '{"mode": "development"}' if held.routes[index].request.url.endswith(
            "/api/mode") else "null"
        held.answer(index, status=200, content_type="application/json", body=body)
    page.wait_for_timeout(500)
    meanwhile = (_busy(page, _RETRY), page.text_content(_MODE_BADGE))
    page.clock.run_for(_PAST_DEADLINE_MS)

    page.wait_for_selector(f"{_RETRY}:not([aria-busy])", timeout=_SETTLE_MS)
    assert (meanwhile, _DEADLINE_TEXT in page.inner_text(_UNREACHABLE_NOTICE)) == (
        (True, "模式未知"), True)


# ── T11：上一個動作的結果訊息在送出下一個寫入時收起（F38，11/9）──────────────────────────────
# 10/31 第 4 批、11/4 走查兩次看到：以來源覆蓋之後再退版，上方還留著「已以來源覆蓋…」，
# 退版的結果卻在歷史區。規則（使用者 11/9 定案）：確認之後、實際送出寫入的那一刻
# 收起上一筆普通結果訊息；開確認框、取消、檢查差異這類不寫入的動作不收。

_PROMOTE_DONE = "[data-testid='promote-done']"


def _overwritten_with_history(open_page, browse_root, api):
    """兩版歷史、目標在介面外改過 → 開頁、以來源覆蓋成功（上方是「已以來源覆蓋…」）。"""
    entry = _history_via_api(api, browse_root, ["count: 1\n", "count: 2\n"])
    pathlib.Path(entry["target"]).write_text("count: 9\n", encoding="utf-8")
    uid = entry["uid"]
    page = open_page(identity=_REMEMBERED)
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.dblclick(f"[data-testid='tree-item-{uid}']")
    page.wait_for_selector(f"[data-testid='panel-{uid}']", state="visible")
    page.click(f"[data-testid='panel-{uid}'] [data-testid='panel-diff']")
    page.wait_for_selector(f"[data-testid='diff-{uid}']", state="visible")
    page.click("[data-testid='resolve-overwrite']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")
    page.wait_for_selector(f"{_PROMOTE_DONE}:has-text('已以來源覆蓋')")
    page.get_by_role("button", name="歷史").click()
    page.wait_for_selector(f"[data-testid='history-{uid}']", state="visible")
    _select_first_version(page)
    return page


def _confirm_revert(page):
    page.click("[data-testid='history-revert']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")


def test_reverting_after_an_overwrite_does_not_leave_the_overwrite_message_on_top(
    open_page, browse_root, api
):
    page = _overwritten_with_history(open_page, browse_root, api)

    _confirm_revert(page)

    page.wait_for_selector("[data-testid='history-notice']:not([hidden])")
    assert page.is_hidden(_PROMOTE_DONE)


def test_a_revert_that_fails_after_an_overwrite_does_not_keep_the_overwrite_message_either(
    open_page, browse_root, api
):
    page = _overwritten_with_history(open_page, browse_root, api)
    page.route(
        "**/api/configs/*/revert",
        lambda route: route.fulfill(
            status=500, content_type="application/json",
            body=json.dumps({"detail": "注入：退版失敗。下一步：無"}),
        ),
    )

    _confirm_revert(page)

    page.wait_for_selector("[data-testid='history-revert-error']")
    assert page.is_hidden(_PROMOTE_DONE)


def _promoted_then_drifted(open_page, repo):
    """一份 config 進版成功（上方「已進版…」）→ 介面外改目標 → 檢查差異 → 打開差異檢視。"""
    target = _listing_many(repo, {"a": "count: 3\n"})["a"]
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector(f"{_PROMOTE_DONE}:has-text('已進版')")
    target.write_text("count: 9\n", encoding="utf-8")
    page.click("[data-testid='rescan']")
    page.wait_for_selector(f"[data-testid='panel-status-{_PARAM_UID}']:has-text('偏離')")
    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-diff']")
    page.wait_for_selector(f"[data-testid='diff-{_PARAM_UID}']", state="visible")
    return page


def _resolve_requests(page):
    """記下頁面實際送出的處置請求（方法＋網址）；沒走到預期路徑時放進斷言訊息，不必猜。"""
    seen = []
    page.on("request", lambda request: seen.append(f"{request.method} {request.url}")
            if "/resolve" in request.url else None)
    return seen


def _overwrite_confirmed(page):
    page.click("[data-testid='resolve-overwrite']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-ok']")


def test_cancelling_a_confirmation_keeps_the_previous_result(open_page, repo):
    # 「取消不清除」：開確認框再取消，沒有送出任何寫入，上方「已進版…」照舊。現在就是這樣——
    # 這則預期一開始就綠，是防止修過頭（確認框一開就收）的回歸測試。
    page = _promoted_then_drifted(open_page, repo)
    seen = _resolve_requests(page)

    page.click("[data-testid='resolve-overwrite']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-cancel']")

    page.wait_for_selector("[data-testid='confirm-dialog'][open]", state="detached")
    assert (page.is_visible(_PROMOTE_DONE), "已進版" in page.inner_text(_PROMOTE_DONE), seen) == (
        True, True, [],
    )


def test_the_previous_result_goes_as_soon_as_the_write_is_sent_before_the_answer(
    open_page, repo
):
    # 「送出後、回應前清除」：確認送出後，回應還沒回來（請求扣住、處置鈕仍是進行中）時，上方的
    # 「已進版…」已經收起——不是等成功才收。11/9 第一輪以「**/api/configs/*/resolve」扣住時 CI 上
    # 扣到 0 次（原因未定），這裡改用「**/resolve」並把實際送出的處置請求放進斷言訊息。
    page = _promoted_then_drifted(open_page, repo)
    seen = _resolve_requests(page)
    held, _release = _hold(page, "**/resolve")

    _overwrite_confirmed(page)
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(100)
    pending = page.get_attribute("[data-testid='resolve-overwrite']", "aria-busy")
    gone_before_answer = page.is_hidden(_PROMOTE_DONE)
    for route in held:
        route.continue_()
    page.unroute("**/resolve")

    assert (len(held), pending, gone_before_answer) == (1, "true", True), seen


def test_a_failed_write_does_not_bring_the_previous_result_back(open_page, repo):
    # 「500 後不殘留」：送出的處置回 500——修正前舊的「已進版…」要等成功才收，失敗時會留著；
    # 修正後送出當下已收，失敗也不會再出現。只證明失敗之後沒有殘留，不證明送出當下的時機
    # （那是上一則）。
    page = _promoted_then_drifted(open_page, repo)
    seen = _resolve_requests(page)
    refused = []

    def _refuse(route):
        if route.request.method == "POST":
            refused.append(route.request.url)
            route.fulfill(status=500, content_type="application/json",
                          body=json.dumps({"detail": "注入：處置失敗。下一步：無"}))
        else:
            route.continue_()

    page.route("**/resolve", _refuse)

    _overwrite_confirmed(page)

    page.wait_for_selector("[data-testid='resolve-error']", state="visible")
    assert (len(refused), page.is_hidden(_PROMOTE_DONE)) == (1, True), seen


def test_saving_a_draft_after_a_promote_removes_the_promote_message(open_page, repo):
    _listing_many(repo, {"a": "count: 3\n"})
    page = _enter_identity(open_page())
    _save_draft_for(page, _PARAM_UID, "count", "4")
    page.click("[data-testid='promote-all']")
    page.wait_for_selector(f"{_PROMOTE_DONE}:has-text('已進版')")
    # 進版成功的訊息先出現，區塊稍後才依新的清單重畫（F12）；重畫會換掉區塊，等它完成（來源值變成剛
    # 進版的 4）再改值——否則改到的是要被換掉的那一塊（#345 讓重讀多一個請求後露出的時序競爭）。
    page.wait_for_selector(
        f"[data-testid='panel-{_PARAM_UID}'] [data-testid='param-count'] "
        "[data-testid='param-source-value']:text-is('4')"
    )

    page.fill(_param_value("count"), "5")
    _save(page, _PARAM_UID)

    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")
    assert page.is_hidden(_PROMOTE_DONE)


# ── T11：「未還原」的畫面（F36，#345）────────────────────────────────────────────────
# 規格：cm-verify fix-plan-F36-20261110（第三版）；issue #345。每則自己有一份設定庫與一個服務，
# 標示不跨規格殘留。進版回滾的失敗從服務行程外面造（#535，`external_faults`）：第 2 筆 commit 時
# 把 targets/ 設成不可寫——b 寫不進去、回滾還原 a 時也寫不回去，依賴後端執行 git hooks。
# 外部造不出的（還原時設擁有者被拒、reset 之後核對做不完）照 U24 第 2 輪的實際失敗在測試行程裡注入，
# 那幾則等 #534（參數列最前面的 `awaiting_534`）。
# 清單與來源複本先提交：回滾會 `git reset --hard`，沒提交的清單會被退掉。目標在設定庫目錄底下的
# targets/，**不提交**——提交了，reset 會連目標也「還原」，重現不了沒還原的那一份。

_WARNING = "[data-testid='left-behind-warning']"
_DEVELOPER = {"name": _NAME, "email": _EMAIL, "role": "developer"}
_REWRITE = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='left-behind-rewrite']"
_SECOND_CALL = 2
_ROLLBACK_DETAIL = {
    "kind": "rollback",
    "outcome": "not_restored",
    "message": "進版沒有完成，而且回滾沒有完全還原。\n下一步：\n1. 先保存現況。",
    "operation": "進版",
    "left_behind": [],
    "repo": None,
    "original": "注入：寫不進去",
}


def _row_mark(uid: str = _PARAM_UID) -> str:
    return f"[data-testid='tree-item-{uid}'] [data-testid='row-left-behind']"


def _panel_mark(uid: str = _PARAM_UID) -> str:
    return f"[data-testid='panel-{uid}'] [data-testid='left-behind-banner']"


def _status_of(page, uid: str) -> str:
    return page.get_attribute(
        f"[data-testid='tree-item-{uid}'] [data-testid='status-dot']", "data-state"
    )


def _commit_list_and_sources(repo) -> None:
    """只提交清單檔與來源複本（targets/ 不提交，見本段開頭）。"""
    subprocess.run(["git", "-C", str(repo), "add", "config-list.toml", "files"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=seed", "-c", "user.email=s@e.x",
         "commit", "-q", "-m", "chore: 種下清單與來源（F36）"],
        check=True,
    )


def _chown_refused_from_the_second(patch) -> None:
    real_chown = os.chown
    calls = []

    def _chown(path, uid, gid, **kwargs):
        calls.append(path)
        if len(calls) >= _SECOND_CALL:
            raise PermissionError(1, "Operation not permitted", path)
        real_chown(path, uid, gid, **kwargs)

    patch.setattr(os, "chown", _chown)


def _second_write_refused(patch) -> None:
    real_write = promote_io.write
    calls = []

    def _write(target, content, permissions, roots):
        calls.append(target)
        if len(calls) == _SECOND_CALL:
            raise TargetNotWritable(f"注入：{target} 寫不進去。下一步：無")
        real_write(target, content, permissions, roots)

    patch.setattr(promote_io, "write", _write)


def _repo_check_refused(patch) -> None:
    def _status_fails(repo):
        raise subprocess.CalledProcessError(128, ["git", "-C", repo, "status"], stderr="注入")

    patch.setattr(promote_io, "tracked_clean", _status_fails)


def _left_behind_page(open_page, repo):
    """a、b 兩份草稿進版失敗，a 的還原步驟失敗（帶「未還原」）。失敗從服務行程外面造（#535）：
    第 2 筆 commit 時 targets/ 變成不可寫，只在這次進版有效。回 (頁面, 目標)；a、b 的區塊都開著。"""
    faults.skip_as_root()
    targets = _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n"})
    _commit_list_and_sources(repo)
    page = open_page(identity=_DEVELOPER)
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    _save_draft_for(page, _PARAM_UID, "count", "4")
    _save_draft_for(page, _SECOND_UID, "speed", "2.5")
    with faults.read_only_at_second_commit(repo, pathlib.Path(targets["a"]).parent):
        page.click("[data-testid='promote-all']")
        page.wait_for_selector(_PROMOTE_ERROR, state="visible")
    return page, targets


def _left_behind_page_by_patch(
    open_page, repo, monkeypatch, *, restore_fails=True, repo_check_fails=False
):
    """a、b 兩份草稿進版失敗。預設 a 的還原步驟失敗（帶「未還原」）；`restore_fails=False` 時
    還原都成功。
    `repo_check_fails` 讓 reset 之後的核對做不完（設定庫回滾結果無法確認）。注入只在這次進版有效。
    回 (頁面, 目標)；a、b 的區塊都開著。"""
    targets = _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n"})
    _commit_list_and_sources(repo)
    page = open_page(identity=_DEVELOPER)
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    _save_draft_for(page, _PARAM_UID, "count", "4")
    _save_draft_for(page, _SECOND_UID, "speed", "2.5")
    with monkeypatch.context() as patch:
        if restore_fails:
            _chown_refused_from_the_second(patch)
        else:
            _second_write_refused(patch)
        if repo_check_fails:
            _repo_check_refused(patch)
        page.click("[data-testid='promote-all']")
        page.wait_for_selector(_PROMOTE_ERROR, state="visible")
    return page, targets


def _answered(page, method: str, path_end: str, act) -> None:
    """做 `act`，等這一次的 `method …path_end` 請求回來且成功才往下（以這次請求完成佐證，不看畫面上
    可能是舊的提示）；沒成功就停下。"""
    with page.expect_response(
        lambda response: response.request.method == method and response.url.endswith(path_end)
    ) as answer:
        act()
    if not answer.value.ok:
        raise AssertionError(f"{method} {path_end} 沒有成功：{answer.value.status}")


def _saved_draft(page, uid: str) -> None:
    """存草稿：等這次 POST /api/drafts 成功，再等這一塊的存檔提示出現——欄位一改提示就收起，所以
    出現的是這次存檔的提示，表示頁面已處理完這次回應。"""
    _answered(page, "POST", "/api/drafts", lambda: _save(page, uid))
    page.wait_for_selector(
        f"[data-testid='panel-{uid}'] [data-testid='panel-save-note']", state="visible"
    )


def _rescan(page) -> None:
    """檢查差異：等這次重讀清單（GET /api/configs，`rescan` → `load`）成功，再等按鈕結束「檢查中」。
    不等 GET /api/left-behind：那是還沒實作的請求，等它會讓紅燈紅在「請求沒觸發」，不是重現。"""
    _answered(page, "GET", "/api/configs", lambda: page.click("[data-testid='rescan']"))
    page.wait_for_selector("[data-testid='rescan']:not([aria-busy='true'])")


def _back_in_sync(page, targets) -> None:
    """在介面外把 a 的目標改回來源的內容，檢查差異後等 a 回到一致。"""
    targets["a"].write_text("count: 3\n", encoding="utf-8")
    _rescan(page)
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}'] [data-state='in_sync']")


def _diff_of(page, uid: str) -> None:
    page.click(f"[data-testid='panel-{uid}'] [data-testid='panel-diff']")
    page.wait_for_selector(f"[data-testid='diff-{uid}']", state="visible")


def _b_drifted_with_its_diff_open(page, targets) -> None:
    targets["b"].write_text("speed: 9\n", encoding="utf-8")
    _rescan(page)
    page.wait_for_selector(f"[data-testid='panel-status-{_SECOND_UID}']:has-text('偏離')")
    _diff_of(page, _SECOND_UID)


def _confirm(page) -> str:
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    body = page.inner_text("[data-testid='confirm-dialog']")
    page.click("[data-testid='confirm-ok']")
    return body


def _rewrite_sent(page):
    """按確認框的「重新寫出」，回這次實際送出的處置請求：(回應狀態, 送出的 action)——以請求佐證真的
    走到重新寫出，不只看畫面。"""
    with page.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith("/resolve")
    ) as answer:
        _confirm(page)
    return answer.value.status, json.loads(answer.value.request.post_data or "{}").get("action")


def _warning_names_a(page, targets) -> bool:
    """上方警示還在、還列著 a。要驗的是「沒被收起」，所以先讓頁面把手上還沒跑完的處理跑完再讀——
    剛收到回應就讀，可能讀到處理前的舊畫面而假通過。"""
    page.wait_for_timeout(300)
    return page.is_visible(_WARNING) and str(targets["a"]) in page.inner_text(_WARNING)


def test_a_left_behind_promote_marks_the_tree_with_the_rechecked_state_without_a_rescan(
    open_page, repo
):
    # 不按檢查差異：a 的目標留著這次要寫入的值、來源退回去了 → 重新比對後是偏離，加「未還原」；
    # 不會留著失敗前的「一致」又沒有標示。草稿點與進版計數保留。
    page, _ = _left_behind_page(open_page, repo)

    page.wait_for_selector(_row_mark(), state="visible")
    assert (
        _status_of(page, _PARAM_UID),
        page.is_visible(_draft_dot(_PARAM_UID)),
        page.is_visible(_draft_dot(_SECOND_UID)),
        page.inner_text("[data-testid='promote-all']"),
    ) == ("drift", True, True, "進版 (2)")


def test_a_marked_target_that_matches_the_source_again_shows_in_sync_with_the_mark(
    open_page, repo
):
    page, targets = _left_behind_page(open_page, repo)

    _back_in_sync(page, targets)

    page.wait_for_timeout(300)  # 要驗的是「還在」：讓頁面處理完這次重讀再看
    assert page.is_visible(_row_mark())


def test_with_only_an_unconfirmed_repo_nothing_is_marked_and_the_warning_says_unconfirmed(
    awaiting_534, open_page, repo, monkeypatch
):
    # 還原步驟都成功、設定庫只核對到 HEAD：樹上不標「未還原」，涉及的區塊有補充說明。
    page, _ = _left_behind_page_by_patch(open_page, repo, monkeypatch, restore_fails=False,
                                repo_check_fails=True)

    page.wait_for_selector(_WARNING, state="visible")
    page.wait_for_selector(
        f"[data-testid='panel-{_PARAM_UID}'] [data-testid='left-behind-repo-note']",
        state="visible",
    )
    warning = page.inner_text(_WARNING)
    assert (
        page.query_selector(_row_mark(_PARAM_UID)),
        page.query_selector(_row_mark(_SECOND_UID)),
        "回滾結果無法確認" in warning,
        "沒能完整退回" in warning,
    ) == (None, None, True, False)


def test_when_rereading_the_list_after_a_failed_write_fails_the_page_says_it_is_not_updated(
    open_page, repo
):
    _listing_many(repo, {"a": "count: 3\n", "b": "speed: 1.5\n"})
    _commit_list_and_sources(repo)
    page = open_page(identity=_DEVELOPER)
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    _save_draft_for(page, _PARAM_UID, "count", "4")
    promoted, failed_reads = [], []

    def _promote(route):
        promoted.append(route.request.method)
        route.fulfill(status=500, content_type="application/json",
                      body=json.dumps({"detail": _ROLLBACK_DETAIL}))

    def _listing(route):
        if promoted and route.request.method == "GET":
            failed_reads.append(route.request.url)  # 寫入失敗之後的重讀真的發出、被注入失敗
            route.fulfill(status=500, content_type="application/json",
                          body=json.dumps({"detail": "注入：讀不到清單。下一步：無"}))
        else:
            route.continue_()

    page.route("**/api/promote", _promote)
    page.route("**/api/configs", _listing)
    page.click("[data-testid='promote-all']")

    page.wait_for_selector("[data-testid='status-not-updated']", state="visible")
    assert ("尚未更新" in page.inner_text("[data-testid='status-not-updated']"),
            len(promoted), bool(failed_reads)) == (True, 1, True)


def test_when_the_marks_cannot_be_read_the_page_says_no_mark_is_no_proof(open_page, repo):
    _listing_many(repo, {"a": "count: 3\n"})
    page = open_page(identity=_DEVELOPER)
    refused = []

    def _unreadable(route):
        refused.append(route.request.url)  # 讀標示的請求真的發出、被注入失敗
        route.fulfill(status=500, content_type="application/json",
                      body=json.dumps({"detail": "注入：讀不到。下一步：無"}))

    page.route("**/api/left-behind", _unreadable)

    page.reload()

    page.wait_for_selector("[data-testid='left-behind-unreadable']", state="visible")
    assert ("不代表沒有未還原的目標" in page.inner_text("[data-testid='left-behind-unreadable']"),
            bool(refused)) == (True, True)


def test_the_marked_panel_names_the_failed_step_the_reason_and_the_original_failure(
    awaiting_534, open_page, repo, monkeypatch
):
    page, _ = _left_behind_page_by_patch(open_page, repo, monkeypatch)

    page.wait_for_selector(_panel_mark(), state="visible")
    banner = page.inner_text(_panel_mark())
    # 防誤導的要求：要說「可能留下部分變更、不代表都沒還原、一致也不代表擁有者與權限已恢復」
    # 那一整句（定稿），而且畫面上沒有任何成功提示。原本用「全文不得含『已恢復』」，會把定稿的
    # 否定句誤判成宣稱已恢復（11/10 維護者同意改）。
    warned = (
        "還原步驟失敗表示目標可能留下部分變更，不代表所有內容都沒還原；"
        "內容、擁有者與權限需要重新核對。"
        "上面的狀態只比對內容；顯示「一致」也不代表擁有者與權限已恢復。"
    )
    assert (
        "未還原：之前的寫入沒有完成，這份目標的還原步驟失敗。" in banner,
        "發生在" in banner,
        "把擁有者改回" in banner,
        "Operation not permitted" in banner,
        "原本的失敗：沒有權限把" in banner,
        warned in banner,
        "按「以來源覆蓋目標」" in banner,
        page.is_hidden(_PROMOTE_DONE),
    ) == (True, True, True, True, True, True, True, True)


def test_the_warning_stays_after_another_config_promotes(open_page, repo):
    page, targets = _left_behind_page(open_page, repo)
    page.wait_for_selector(_WARNING, state="visible")
    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-discard']")
    _confirm(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="detached")

    page.click("[data-testid='promote-all']")

    page.wait_for_selector(f"{_PROMOTE_DONE}:has-text('已進版')")
    assert _warning_names_a(page, targets)


def test_the_warning_stays_after_another_write_fails(open_page, repo):
    page, targets = _left_behind_page(open_page, repo)
    page.wait_for_selector(_WARNING, state="visible")
    _b_drifted_with_its_diff_open(page, targets)
    page.route(
        "**/resolve",
        lambda route: route.fulfill(status=500, content_type="application/json",
                                    body=json.dumps({"detail": "注入：處置失敗。下一步：無"})),
    )

    _overwrite_confirmed(page)

    page.wait_for_selector("[data-testid='resolve-error']", state="visible")
    assert _warning_names_a(page, targets)


def test_the_warning_stays_through_a_cancelled_and_a_confirmed_confirmation(
    open_page, repo
):
    page, targets = _left_behind_page(open_page, repo)
    page.wait_for_selector(_WARNING, state="visible")
    _b_drifted_with_its_diff_open(page, targets)

    page.click("[data-testid='resolve-overwrite']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    page.click("[data-testid='confirm-cancel']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]", state="detached")
    after_cancel = _warning_names_a(page, targets)
    _overwrite_confirmed(page)
    page.wait_for_selector(f"{_PROMOTE_DONE}:has-text('已以來源覆蓋')")

    assert (after_cancel, _warning_names_a(page, targets)) == (True, True)


def test_the_warning_stays_after_draft_attribute_and_schema_writes(open_page, repo):
    page, targets = _left_behind_page(open_page, repo)
    page.wait_for_selector(_WARNING, state="visible")
    panel = f"[data-testid='panel-{_SECOND_UID}']"
    stayed = []

    page.fill(f"{panel} {_param_value('speed')}", "3.5")
    _saved_draft(page, _SECOND_UID)
    stayed.append(_warning_names_a(page, targets))
    page.click(f"{panel} [data-testid='panel-discard']")
    _confirm(page)
    page.wait_for_selector(_draft_dot(_SECOND_UID), state="detached")
    stayed.append(_warning_names_a(page, targets))
    page.click(f"{panel} [data-testid='panel-attributes']")
    page.locator(f"[data-testid='attributes-{_SECOND_UID}']").get_by_label("說明").fill("F36")
    _answered(page, "POST", f"/api/configs/{_SECOND_UID}/attributes",
              lambda: page.click("[data-testid='attributes-save']"))
    page.wait_for_selector("[data-testid='attributes-saved-notice']", state="visible")
    stayed.append(_warning_names_a(page, targets))
    page.click(f"{panel} [data-testid='panel-schema-draft']")
    _confirm(page)
    page.wait_for_selector(f"[data-testid='panel-schema-{_SECOND_UID}']", state="visible")
    stayed.append(_warning_names_a(page, targets))

    assert stayed == [True, True, True, True]


def test_the_warning_stays_through_rescans_searches_reloads_and_reentry(
    open_page, repo
):
    page, targets = _left_behind_page(open_page, repo)
    page.wait_for_selector(_WARNING, state="visible")
    stayed = []

    _rescan(page)
    stayed.append(_warning_names_a(page, targets))
    page.fill("[data-testid='search-input']", "a")
    page.wait_for_selector(f"[data-testid='tree-item-{_PARAM_UID}']", state="visible")
    stayed.append(_warning_names_a(page, targets))
    page.fill("[data-testid='search-input']", "")
    page.reload()
    page.wait_for_selector(_WARNING, state="visible")
    stayed.append(_warning_names_a(page, targets))
    page.click("[data-testid='exit']")
    _confirm(page)
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    _enter_identity(page)
    page.wait_for_selector(_WARNING, state="visible")
    stayed.append(_warning_names_a(page, targets))

    assert stayed == [True, True, True, True]


def test_the_panel_banner_and_the_tree_mark_stay_when_the_panel_is_redrawn(
    open_page, repo
):
    page, _ = _left_behind_page(open_page, repo)
    page.wait_for_selector(_panel_mark(), state="visible")

    page.fill(f"[data-testid='panel-{_PARAM_UID}'] {_param_value('count')}", "5")
    _saved_draft(page, _PARAM_UID)
    _rescan(page)

    page.wait_for_timeout(300)  # 要驗的是「還在」：讓頁面處理完這次重讀再看
    assert (page.is_visible(_panel_mark()), page.is_visible(_row_mark())) == (True, True)


def test_overwriting_the_marked_target_removes_its_mark_and_says_so_without_claiming_a_restore(
    open_page, repo
):
    page, _ = _left_behind_page(open_page, repo)
    page.wait_for_selector(_WARNING, state="visible")
    _diff_of(page, _PARAM_UID)

    _overwrite_confirmed(page)

    page.wait_for_selector(f"{_PROMOTE_DONE}:has-text('已以來源覆蓋')")
    page.wait_for_selector(_row_mark(), state="detached")
    page.wait_for_selector(_WARNING, state="hidden")
    done = page.inner_text(_PROMOTE_DONE)
    assert (
        page.query_selector(_row_mark()),
        page.is_hidden(_WARNING),
        "上次的「未還原」標示已收起" in done,
        "已恢復" in done,
        "已還原" in done,
    ) == (None, True, True, False, False)


def test_unmanaging_the_marked_config_says_it_only_stops_tracking(open_page, repo):
    page, _ = _left_behind_page(open_page, repo)
    page.wait_for_selector(_WARNING, state="visible")
    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-discard']")
    _confirm(page)
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="detached")

    page.click(f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-unmanage']")
    asked = _confirm(page)

    page.wait_for_selector(f"{_PROMOTE_DONE}:has-text('已解除')")
    page.wait_for_selector(_WARNING, state="hidden")
    done = page.inner_text(_PROMOTE_DONE)
    assert (
        "停止追蹤" in asked,
        "目標沒有被還原" in asked,
        "停止追蹤" in done,
        page.is_hidden(_WARNING),
    ) == (True, True, True, True)


def test_a_marked_in_sync_panel_offers_a_rewrite_whose_confirmation_says_it_rewrites_anyway(
    open_page, repo
):
    page, targets = _left_behind_page(open_page, repo)
    _back_in_sync(page, targets)
    page.wait_for_selector(_REWRITE, state="visible")
    seen = _resolve_requests(page)

    page.click(_REWRITE)
    page.wait_for_selector("[data-testid='confirm-dialog'][open]")
    asked = page.inner_text("[data-testid='confirm-dialog']")
    page.click("[data-testid='confirm-cancel']")
    page.wait_for_selector("[data-testid='confirm-dialog'][open]", state="detached")

    page.wait_for_timeout(300)  # 取消後不該有請求出去：留一點時間讓誤送的請求現形
    assert (
        "內容目前一致，此操作仍會重新寫出並套用清單的擁有者與權限" in asked,
        seen,
        page.is_visible(_panel_mark()),
    ) == (True, [], True)


def test_with_a_repo_mark_the_rewrite_is_not_offered_and_the_steps_hold_off(
    awaiting_534, open_page, repo, monkeypatch
):
    page, targets = _left_behind_page_by_patch(
        open_page, repo, monkeypatch, repo_check_fails=True
    )
    _back_in_sync(page, targets)

    page.wait_for_selector(_panel_mark(), state="visible")
    assert (
        page.query_selector(_REWRITE),
        "先由維護者確認設定庫內容與歷史" in page.inner_text(_panel_mark()),
    ) == (None, True)


def test_a_rewrite_whose_record_fails_shows_no_success_and_keeps_the_warning(
    open_page, repo
):
    page, targets = _left_behind_page(open_page, repo)
    _back_in_sync(page, targets)
    page.wait_for_selector(_REWRITE, state="visible")

    # 記錄由設定庫的 commit-msg hook 以結束碼 1 拒絕（#535），依賴後端執行 git hooks
    with faults.commit_refused(repo) as refused:
        page.click(_REWRITE)
        sent = _rewrite_sent(page)
        page.wait_for_selector(
            f"[data-testid='panel-{_PARAM_UID}'] [data-testid='left-behind-rewrite-error']",
            state="visible",
        )

    page.wait_for_timeout(300)  # 要驗的是「沒宣稱成功、標示還在」：讓頁面處理完這次回應再看
    assert (
        page.is_hidden(_PROMOTE_DONE),
        _warning_names_a(page, targets),
        page.is_visible(_row_mark()),
        # 寫出之後、記錄時真的失敗：git 試著提交 a 的紀錄一次、被拒（#535：換掉呼叫紀錄）
        [subject.startswith(f"cfg({_PARAM_UID}):") for subject in refused],
        sent,  # 真的送出了重新寫出、後端在記錄那一步失敗而回 500
    ) == (True, True, True, [True], (500, "rewrite"))


def test_the_history_says_a_rewrite_reset_the_owner_and_mode_from_the_list(
    open_page, repo
):
    page, targets = _left_behind_page(open_page, repo)
    _back_in_sync(page, targets)
    page.wait_for_selector(_REWRITE, state="visible")
    page.click(_REWRITE)
    sent = _rewrite_sent(page)
    page.wait_for_selector(f"{_PROMOTE_DONE}:has-text('已以來源重新寫出')")

    page.locator(f"[data-testid='panel-{_PARAM_UID}']").get_by_role("button", name="歷史").click()
    page.wait_for_selector(f"[data-testid='history-{_PARAM_UID}']", state="visible")
    # 清單載入完才拿最新一筆
    page.wait_for_selector("[data-testid^='history-entry-']", state="visible")
    _select(page, _entries(page)[0], wait_for="[data-testid='history-diff-note']")

    note = page.inner_text("[data-testid='history-diff-note']")
    assert (sent, "照清單重新寫出" in note, "不代表回到進版前的擁有者與權限" in note) == (
        (200, "rewrite"), True, True,
    )


# ── T11：YAML 1.2 是字串的 `=`、`<<`、`!!str`：面板打得開、三列是字串（#473）──────────────


def _opened(page, uid: str) -> None:
    """雙擊開這一筆，等這一次的 GET /api/configs/{uid} 結束（有回應或失敗），再依結果等面板或
    錯誤那一個出現。不只等面板：修之前出現的是錯誤，只等面板會紅在逾時。也不等回應事件：修之前
    那個 500 是在 CORS 那一層之外產生的、沒有跨來源標頭，瀏覽器當成請求失敗，回應事件不會來。"""
    with page.expect_request(
        lambda request: request.method == "GET" and request.url.endswith(f"/api/configs/{uid}")
    ) as sent:
        page.dblclick(f"[data-testid='tree-item-{uid}']")
    answer = sent.value.response()  # 請求失敗時是 None
    shown = "panel" if answer is not None and answer.ok else "panel-error"
    page.wait_for_selector(f"[data-testid='{shown}-{uid}']", state="visible")


def _value_and_type(page, path: str) -> tuple[str, str]:
    kind = page.inner_text(f"{_row(path)} [data-testid='param-type']")
    return page.input_value(_param_value(path)), kind


def test_a_config_with_yaml_1_2_strings_opens_with_string_rows(open_page, repo):
    # 需求檔 §6.3「明確指定 YAML 1.2」：裸 `=`、`<<` 與 `!!str 0x1F` 是字串，面板照常顯示。
    _listing_with(repo, "eq: =\nmg: <<\ns: !!str 0x1F\n")
    page = _enter_identity(open_page())

    _opened(page, _PARAM_UID)

    failed = page.is_visible(f"[data-testid='panel-error-{_PARAM_UID}']")
    rows = {} if failed else {path: _value_and_type(page, path) for path in ("eq", "mg", "s")}
    assert (failed, rows) == (
        False, {"eq": ("=", "string"), "mg": ("<<", "string"), "s": ("0x1F", "string")},
    )


# ── T11：清單那一列收到後端的問題或規則的警告（#493）──────────────────────────────────
# 後端回的問題（422）或規則的警告（409、重開的草稿、帶理由存成）指到清單時，頁面照後端的訊息顯示、
# 標在清單那一列，不說成後端沒有回應。斷言一次比一組：pytest 只印第一個不成立的斷言。那一列的字
# 讀整列：修之前清單那一列沒有驗證欄，讀驗證欄會等到逾時，紅不在斷言。

_ITEMS_AND_COUNT = "items: [1, 2]\ncount: 3\n"
_ITEMS_AT_LEAST_TWO = {"items": {"type": "array", "minItems": 2}}
# 清單和數字比不了：一律回報成警告，不當成通過（`core/rules.py`）。
_ITEMS_BELOW_5 = '[[rules]]\nid = "items-below-5"\nleft = "items"\nop = "<"\nvalue = 5\n'
_SAVE_ERROR = f"[data-testid='panel-{_PARAM_UID}'] [data-testid='panel-save-error']"
_ITEMS_REASON = "[data-testid='override-reason-items-below-5']"


def _a_list_refused_by_the_schema(open_page, repo, case: tuple):
    """移除清單的第二項再存：schema 要至少兩項，後端回 422。等儲存錯誤出現。"""
    content, schema, path = case
    _listing_with_schema(repo, content, schema)
    page = _open_panel(open_page())
    page.click(f"{_row(f'{path}[1]')} [data-testid='list-remove']")
    _save(page)
    page.wait_for_selector(_SAVE_ERROR, state="visible")
    return page


def _a_rule_warning_on_a_list(open_page, repo):
    """改 `count` 再存：規則的 `left` 是清單，後端回 409。等警告區或儲存錯誤其中一個出現——儲存錯誤
    平常就在 DOM 裡、只是隱藏，所以要排除隱藏的那個。"""
    _listing_with_rules(repo, _ITEMS_AND_COUNT, _ITEMS_BELOW_5)
    page = _open_panel(open_page())
    page.fill(_param_value("count"), "4")
    _save(page)
    page.wait_for_selector(f"{_RULE_WARNINGS}, {_SAVE_ERROR}:not([hidden])")
    return page


def _warned(page) -> tuple:
    """警告區列出這條規則、有它的理由欄；清單那一列標成警告、字裡有那則警告的原因。"""
    warnings = page.locator(_RULE_WARNINGS)
    return (
        warnings.count() == 1 and "items-below-5" in warnings.inner_text(),
        page.locator(_ITEMS_REASON).count(),
        page.get_attribute(_row("items"), "data-warning"),
        "比不了" in page.inner_text(_row("items")),
    )


_REFUSED_LISTS = {
    "top-level": (_ITEMS_AND_COUNT, _ITEMS_AT_LEAST_TWO, "items"),
    "inside-an-object": (
        "a:\n  items: [1, 2]\n",
        {"a": {"type": "object", "properties": _ITEMS_AT_LEAST_TWO}},
        "a.items",
    ),
}


@pytest.mark.parametrize("case", list(_REFUSED_LISTS.values()), ids=list(_REFUSED_LISTS))
def test_a_list_the_schema_refuses_shows_the_backend_reason_in_the_save_error(
    open_page, repo, case
):
    # 驗收 1、其他寫法（物件裡的清單）：面板的儲存錯誤是後端那一則（欄位與規則），
    # 不是「後端沒有回應」。
    page = _a_list_refused_by_the_schema(open_page, repo, case)

    said = page.inner_text(_SAVE_ERROR)
    assert (
        case[2] in said, "minItems" in said, "後端沒有回應" in said,
    ) == (True, True, False), said


def test_a_list_the_schema_refuses_is_marked_on_its_row_with_the_fix(open_page, repo):
    # 驗收 2：清單那一列標紅、寫出原因與建議（比照 T11 的 #40「標在那一列」）。元素的列和它是兄弟、
    # 不在它裡面，所以讀到的只有清單那一列自己的字；建議比後端那一句，不只比「建議」兩個字。
    page = _a_list_refused_by_the_schema(open_page, repo, _REFUSED_LISTS["top-level"])

    shown = page.inner_text(_row("items"))
    assert (
        page.get_attribute(_row("items"), "data-valid"), "minItems" in shown,
        "依 schema 對這個欄位的規定修正" in shown,
    ) == ("false", True, True), shown


def test_changing_a_refused_list_again_clears_its_mark_and_allows_saving(open_page, repo):
    # 驗收 3（護欄）：再改清單，那一列的標記與原因清掉、儲存按得下去（比照 #40「再改動即清掉」）。
    page = _a_list_refused_by_the_schema(open_page, repo, _REFUSED_LISTS["top-level"])

    page.fill(_param_value("items[0]"), "7")

    shown = page.inner_text(_row("items"))
    assert (
        page.get_attribute(_row("items"), "data-valid"), "minItems" in shown,
        page.is_enabled(_save_button()),
    ) == ("true", False, True), shown


def test_a_rule_warning_on_a_list_shows_the_warnings_and_marks_the_list_row(open_page, repo):
    # 其他寫法（規則的 `left` 指到清單）：警告區與理由欄畫得出來，面板不說後端沒有回應。
    page = _a_rule_warning_on_a_list(open_page, repo)

    shown = (*_warned(page), "後端沒有回應" in (page.text_content(_SAVE_ERROR) or ""))
    assert shown == (True, 1, "true", True, False), shown


def test_reopening_a_draft_with_a_rule_warning_on_a_list_opens_its_table(open_page, repo, api):
    # 其他寫法（重開帶這種警告的草稿）：區塊打得開，警告區、理由欄與清單那一列的警告都在。
    _listing_with_rules(repo, _ITEMS_AND_COUNT, _ITEMS_BELOW_5)
    _draft_via_api(
        repo, api, _ITEMS_AND_COUNT, {"count": 4}, {"items-below-5": "清單和數字本來就比不了"}
    )
    page = _open_panel_or_say_why(open_page())
    page.wait_for_selector(_RULE_WARNINGS, state="visible")

    shown = _warned(page)
    assert shown == (True, 1, "true", True), shown


def test_saving_a_rule_warning_on_a_list_with_a_reason_saves_the_draft(open_page, repo):
    # 護欄：填了理由存得成、警告區改為「已略過」（比照 #45）。修好之前走不到這一步：警告區畫不出來，
    # 沒有理由欄可填。
    page = _a_rule_warning_on_a_list(open_page, repo)

    page.fill(_ITEMS_REASON, "清單和數字本來就比不了")
    page.click("[data-testid='save-with-overrides']")
    page.wait_for_selector(_draft_dot(_PARAM_UID), state="visible")

    said = (page.inner_text(_RULE_WARNINGS), page.text_content(_SAVE_ERROR) or "")
    assert ("已略過" in said[0], "後端沒有回應" in said[1]) == (True, False), said


def test_changing_a_list_with_a_rule_warning_clears_the_warning_on_its_row(open_page, repo):
    # 清單那一列的警告：再改清單即清掉，由下一次儲存重標（比照 #44「值一改即清除」）。
    page = _a_rule_warning_on_a_list(open_page, repo)

    page.fill(_param_value("items[0]"), "7")

    shown = page.inner_text(_row("items"))
    assert (
        page.get_attribute(_row("items"), "data-warning") is None, "比不了" in shown,
    ) == (True, False), shown


# ── T11：失敗的分類（#509）───────────────────────────────────────────────────────
# 只有 fetch 自己失敗（沒拿到回應）才說「送不出去…後端沒有回應」。後端有回應、本文卻讀不懂的，說後端
# 回了什麼；頁面自己的程式出錯的，說是頁面處理時出錯，不說這個動作沒有完成（後端可能已經做完）。
# 斷言一次比一組：pytest 只印第一個不成立的斷言。

_BAD_GATEWAY = {"status": 502, "content_type": "text/html", "body": "<h1>Bad Gateway</h1>"}
# 回 200、本文不是 JSON。本文不含「200」：Chromium 的 SyntaxError 訊息會帶一段本文，
# 狀態碼要從頁面自己的字句來。
_NOT_JSON = {"status": 200, "content_type": "text/html", "body": "<p>維護中</p>"}
_PAGE_BUG = "畫草稿標記時出錯"
# 不是哪個瀏覽器的字句，也不含 fetch 這個字：只比對字句的分類（例如 /fetch/i）認不出它。
_NOT_THE_BROWSERS_WORDS = "連線在送出前就斷了"
# 網址以 reject.path 結尾的請求非同步失敗（和真的 fetch 一樣），其餘照常。
_REJECT_ONE_PATH = """reject => {
  const fetch_ = window.fetch;
  window.fetch = (url, init) => (String(url).endsWith(reject.path)
    ? Promise.reject(new TypeError(reject.why))
    : fetch_(url, init));
}"""
_BODY_READ = re.compile(r"\.(?:json|text|blob|arrayBuffer|formData|bytes)\(")


def _one_action_fails(open_page, listing, case, answer) -> str:
    """974 那則的準備，但先等第一次取得編輯階段完成再清掉識別碼——還在路上時 acquireSession 拿那一次
    的 promise、不發新請求。`answer(page, endpoint)` 裝好那個請求的下場，再觸發動作；回訊息的字。"""
    endpoint, trigger, shown, _action = case
    listing("a")
    page = _enter_identity(open_page())
    page.wait_for_selector("[data-testid='promote-all']", state="visible")
    page.wait_for_function("() => Boolean(sessionToken)")
    page.evaluate("rememberToken(null)")
    answer(page, endpoint)

    page.evaluate(f"() => {{ {trigger}; }}")

    page.wait_for_selector(f"{shown}:not([hidden])")
    return page.inner_text(shown)


def _bad_gateway(page, endpoint: str) -> None:
    page.route(endpoint, lambda route: route.fulfill(**_BAD_GATEWAY))


def _rejected(page, endpoint: str) -> None:
    """開頁後換掉頁面的 fetch（apiFetch 每次呼叫時才取全域的 fetch，同 `_track_requests`）。"""
    reject = {"path": endpoint.removeprefix("**"), "why": _NOT_THE_BROWSERS_WORDS}
    page.evaluate(_REJECT_ONE_PATH, reject)


def _body_reader_source() -> tuple[str, str]:
    """index.html 切成（readBody 這個函式本身、其餘全部）。找不到 readBody 時本身是空字串。"""
    html = (_WEB_DIR / "index.html").read_text(encoding="utf-8")
    start = html.find("async function readBody(")
    if start < 0:
        return "", html
    end = html.index("\n}\n", start) + len("\n}\n")
    return html[start:end], html[:start] + html[end:]


def test_a_save_answered_by_an_unreadable_error_page_says_what_the_backend_answered(
    open_page, repo
):
    # 驗收 1：存草稿先解析本文、再看狀態碼。代理回了 502 的錯誤頁（不是 JSON）：說後端回了 502、
    # 去看紀錄，不說後端沒有回應。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.route(
        "**/api/drafts",
        lambda route: (
            route.fulfill(**_BAD_GATEWAY) if route.request.method == "POST" else route.continue_()
        ),
    )
    page.fill(_param_value("count"), "4")

    _save(page)

    page.wait_for_selector(f"{_SAVE_ERROR}:not([hidden])")
    said = page.inner_text(_SAVE_ERROR)
    assert (
        "後端回了 502" in said, "沒有附原因" in said, "下一步：查看後端服務的紀錄" in said,
        "後端沒有回應" in said,
    ) == (True, True, True, False), said


def test_a_read_answered_with_200_but_unreadable_says_the_backend_answered(open_page, listing):
    # 驗收 2：讀取回 200、本文不是 JSON（比照 1012 那則：樹出現後才攔）。後端有回應：說它回了 200、
    # 內容讀不懂、去看紀錄，不說後端沒有回應。
    listing("a")
    page = open_page(identity=_REMEMBERED)
    page.wait_for_selector("[data-testid='config-tree']", state="visible")
    page.route("**/api/configs", lambda route: route.fulfill(**_NOT_JSON))

    page.click("[data-testid='rescan']")

    page.wait_for_selector("[data-testid='load-error']")
    said = page.inner_text("[data-testid='load-error']")
    assert (
        "後端回了 200" in said, "讀不懂" in said, "下一步：查看後端服務的紀錄" in said,
        "後端沒有回應" in said,
    ) == (True, True, True, False), said


def test_a_page_error_after_a_successful_save_is_not_blamed_on_the_backend(open_page, repo, api):
    # 驗收 3：後端照常回 200、草稿存下，頁面處理回應時自己出錯：說是頁面處理時出錯、帶出例外的訊息，
    # 不說後端沒有回應，也不說這個動作沒有完成。applyDraftsView 是頂層的函式宣告，開頁前換會被宣告
    # 蓋回去，所以開頁後才換；換掉之後樹上的草稿標記靠不住，草稿有沒有存下問 API。
    _listing_with(repo, "count: 3\n")
    page = _open_panel(open_page())
    page.wait_for_function("() => Boolean(sessionToken)")
    page.evaluate("why => { applyDraftsView = () => { throw new TypeError(why); }; }", _PAGE_BUG)
    page.fill(_param_value("count"), "4")

    _save(page)

    page.wait_for_selector(f"{_SAVE_ERROR}:not([hidden])")
    said = page.inner_text(_SAVE_ERROR)
    saved = [draft["uid"] for draft in _api_json(api, "GET", "/api/drafts")["drafts"]]
    assert (
        "頁面處理時出錯" in said, _PAGE_BUG in said, "下一步：" in said,
        "後端沒有回應" in said, "這個動作沒有完成" in said, saved,
    ) == (True, True, True, False, False, [_PARAM_UID]), said


@pytest.mark.parametrize("case", _UNREACHABLE, ids=[case[3] for case in _UNREACHABLE])
def test_an_unreadable_error_page_is_reported_by_its_status(open_page, listing, case):
    # 其他寫法的代表規格：進版、捨棄變更、取得編輯階段也都先解析本文、再看狀態碼。代理回了 502 的
    # 錯誤頁：說後端回了 502、去看紀錄，不說後端沒有回應。
    said = _one_action_fails(open_page, listing, case, _bad_gateway)

    assert (
        "後端回了 502" in said, "沒有附原因" in said, "下一步：查看後端服務的紀錄" in said,
        "後端沒有回應" in said,
    ) == (True, True, True, False), said


def test_every_response_body_is_read_by_the_one_reader():
    # 結構護欄：讀回應的本文一律經 readBody，由它在讀不懂時說出後端回了什麼。共用函式以外直接讀本文
    # 的（先解析再看狀態碼、ok 才解析、自己接住的）一處都不留。只讓 apiFetch 回傳包過的回應、各處
    # 原文不動的改法，原文的 .json( 還在，這裡紅。
    reader, rest = _body_reader_source()

    code = [line for line in rest.splitlines() if not line.lstrip().startswith("//")]
    direct = [line.strip() for line in code if _BODY_READ.search(line)]
    assert (bool(reader), direct) == (True, []), direct


@pytest.mark.parametrize("case", _UNREACHABLE, ids=[case[3] for case in _UNREACHABLE])
def test_an_unreachable_backend_is_told_apart_without_the_browsers_wording(
    open_page, listing, case
):
    # 護欄：連不到後端看的是 fetch 自己失敗，不看瀏覽器給的字句——各瀏覽器說法不同，CI 只跑
    # Chromium。fetch 丟的訊息不是「Failed to fetch」，仍說送不出去、這個動作沒有完成。
    said = _one_action_fails(open_page, listing, case, _rejected)

    assert (
        f"「{case[3]}」送不出去（{_NOT_THE_BROWSERS_WORDS}）" in said,
        "這個動作沒有完成" in said, "下一步：確認後端服務在執行" in said,
    ) == (True, True, True), said


# ── T11：同一個 YAML 對照表裡兩個鍵在 GET 的寫法相同，區塊上看得到具名警告（#507）──────────────
# 欄位表只列得出其中一個（GET 的 JSON 裡同一個鍵出現兩次，後面那個蓋掉前面那個）。先等欄位表畫好
# 再讀警告那一塊，不「等警告出現」：修之前沒有那一塊，紅在斷言、不是逾時。

_KEY_WARNINGS = "[data-testid='panel-key-warnings']"


def test_the_panel_shows_the_named_warning_for_keys_spelled_alike(open_page, repo):
    _listing_with(repo, "m:\n  2001-12-14: a\n  '2001-12-14': b\n  n: 1\nother: 1\n")
    page = _open_panel(open_page())

    shown = " ".join(page.locator(_KEY_WARNINGS).all_inner_texts())
    named = ("「m」" in shown, "'2001-12-14'" in shown, "第 2 行" in shown, "第 3 行" in shown)
    assert (named, page.locator(_row("other")).count()) == ((True, True, True, True), 1), shown


# ── T11：TOML 表格陣列每筆條目各有同名子表格時，改值存草稿成功（#514）────────────────────────────
# 兩個 `mm` 分屬兩筆條目各自的 `[cam.lens]`，不是重複 key。先收這次存草稿的回應再斷言，不等草稿
# 標記：修之前回 422、面板顯示「key「mm」重複…」，紅在斷言、不是逾時。

_AOT_SUB = (
    "title = 'a'\n\n[[cam]]\nname = \"front\"\n[cam.lens]\nmm = 50  # 標準\n\n"
    "[[cam]]\nname = 'rear'\n[cam.lens]\nmm = 0x23\n"
)


def test_editing_a_toml_config_with_a_subtable_in_each_array_entry_is_saved(open_page, repo):
    _listing_with(repo, _AOT_SUB, "toml")
    page = _open_panel(open_page())

    page.fill(_param_value("title"), "b")
    with page.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith("/api/drafts")
    ) as answer:
        _save(page)

    assert (answer.value.status, page.locator(_SAVE_ERROR).is_visible()) == (200, False)


# ── T11：布林鍵那一列照值顯示型別，改值存草稿成功（#508）──────────────────────────────────────
# 列的路徑來自 `values` 的鍵（`m.true`），型別查 `types` 的同一個路徑。先收那一列的型別與這次存草稿
# 的回應狀態，再一起斷言；不等「存好」的元素：修之前型別是 unknown、存草稿回 422，紅在斷言、不是
# 逾時。


def test_a_bool_key_row_shows_the_type_of_its_value_and_its_edit_is_saved(open_page, repo):
    _listing_with(repo, "m:\n  true: a\n  n: 1\n")
    page = _open_panel(open_page())

    kind = page.inner_text(f"{_row('m.true')} [data-testid='param-type']")
    page.fill(_param_value("m.true"), "c")
    with page.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith("/api/drafts")
    ) as answer:
        _save(page)

    assert (kind, answer.value.status) == ("string", 200)
