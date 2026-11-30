"""`open_page` 收尾的探針（T19、#371），由 `held_routes.bats` 執行。

**不是 pytest 規格**：不在 `test/pytest` 底下，檔名也不合 `test_*.py`，`pytest --collect-only`
收不到它。它以 pytest 跑底下那一則，`test_web.py` 以外掛載入（`-p test_web`），所以 `open_page`
與它用到的 fixture 都是系統測試真的那一份；外掛模組裡的 `test_*` 不會被收集。

那一則扣住一個請求、不放行就結束。量的是收尾前後 Playwright 還沒結束的 `Page._on_route` 工作
各有幾個。收尾前留下那些工作的強參照，量到的數字不受它們何時被回收影響。

結束碼：

  0    收尾前看得到 1 個，收尾後 0 個
  10   探針自己沒跑成（瀏覽器起不來、匯入失敗、規格或收尾丟例外），看 pytest 的輸出
  11   正對照不成立：收尾前看到的不是 1 個，這時「收尾後 0 個」沒有意義
  12   收尾後仍有未完成的 route 處理工作

超過 `_LIMIT` 秒由 SIGALRM 中止（結束碼 142）。
"""

import asyncio
import pathlib
import signal
import sys

import pytest

_LIMIT = 180
_PROBE_FAILED = 10
_NOTHING_TO_SEE = 11
_LEFT_BEHIND = 12
_HELD = "**/api/session"


class _Unfinished:
    """收尾前後，還沒結束的 `Page._on_route` 工作。"""

    def __init__(self) -> None:
        self.before: set[asyncio.Task] = set()
        self.after: list[str] | None = None  # 量測當下的樣子；之後瀏覽器關掉，狀態會變

    @pytest.fixture
    def unfinished(self, browser):
        """比 `open_page` 先建立，所以比它晚收尾：收尾完成之後才量第二次。"""

        def look() -> set[asyncio.Task]:
            return {
                task for task in asyncio.all_tasks(browser._loop)
                if task.get_coro().__qualname__ == "Page._on_route"
            }

        def before() -> None:
            self.before = look()

        yield before
        self.after = [repr(task) for task in self.before | look() if not task.done()]


@pytest.fixture(scope="session")
def harness(pytestconfig):
    """以外掛載入的 `test_web`。在這裡另外匯入一次，會拿到沒有改寫過斷言的那一份。"""
    return pytestconfig.pluginmanager.get_plugin("test_web")


@pytest.fixture(scope="session")
def web_coverage(harness):
    """蓋掉 `test_web` 的同名 fixture：一樣真的收集，只是結束時不寫報告檔。"""
    return harness._WebCoverage()


def test_a_held_request_is_left_for_the_teardown(unfinished, open_page, harness):
    page = open_page()
    page.wait_for_selector("[data-testid='identity-form']", state="visible")
    held, _release = harness._hold(page, _HELD, method="GET")

    page.evaluate("() => { fetch(`${window.CM_API_BASE}/api/session`).catch(() => {}); }")
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)

    unfinished()
    assert len(held) == 1, "沒有扣到請求：探針沒有走到要量的情境"


def main() -> int:
    signal.alarm(_LIMIT)
    count = _Unfinished()
    spec = str(pathlib.Path(__file__).resolve())
    ran = int(pytest.main(["-q", "-p", "test_web", "-p", "no:cacheprovider", spec], [count]))
    if ran != 0 or count.after is None:
        code = _PROBE_FAILED
    elif len(count.before) != 1:
        code = _NOTHING_TO_SEE
    elif count.after:
        code = _LEFT_BEHIND
    else:
        code = 0
    for task in count.after or ():
        print(f"探針：收尾後未完成（量測當下）：{task}")
    left = "沒有量到" if count.after is None else f"{len(count.after)} 個"
    print(
        f"探針：收尾前未完成的 route 處理工作 {len(count.before)} 個、收尾後 {left}、"
        f"pytest 結束碼 {ran} → 結束碼 {code}"
    )
    return code


if __name__ == "__main__":
    sys.exit(main())
