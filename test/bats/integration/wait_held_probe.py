"""一個請求都沒有扣到就放行時，扣住的工具發生什麼（T19、#443），由 `wait_held.bats` 執行。

**不是 pytest 規格**，和 `held_routes_probe.py` 同一種：不在 `test/pytest` 底下，檔名也不合
`test_*.py`，`pytest --collect-only` 收不到它。`test_web.py` 以外掛載入（`-p test_web`），所以
`open_page`、`_hold`、`_hold_why` 都是系統測試真的那一份；外掛模組裡的 `test_*` 不會被收集。

那一則把頁面換成空白頁，兩個工具各掛一次，什麼都不觸發就放行，記下各自花了多久、失敗訊息是什麼。
兩個工具放在同一則：看的是同一件事，也才看得出其中一個沒有等。

結束碼：

  0    兩個工具都失敗，訊息都說明沒有扣到、測試沒有走到要驗的情境
  10   探針自己沒跑成（瀏覽器起不來、匯入失敗、規格或收尾丟例外），看 pytest 的輸出
  11   正對照不成立：頁面送了請求，這時不是「一個都沒有扣到」
  12   有工具放行了空的清單，沒有失敗
  13   都失敗了，但有訊息沒有說明沒有扣到（例如 30 秒逾時）

超過 `_LIMIT` 秒由 SIGALRM 中止（結束碼 142）。
"""

import dataclasses
import pathlib
import signal
import sys
import time

import pytest
from playwright.sync_api import Error as BrowserError

_LIMIT = 120
_PROBE_FAILED = 10
_SOMETHING_SENT = 11
_RELEASED_NOTHING = 12
_NOT_SAID = 13
_TOOLS = ("_hold", "_hold_why")
_NOBODY_ASKS = "**/api/nobody-asks"
_SAID = ("沒有扣到", "測試沒有走到要驗的情境")


@dataclasses.dataclass(frozen=True)
class _Attempt:
    """一個工具的一次放行；`error` 是失敗訊息，沒有失敗是 None。"""

    tool: str
    spent: float
    error: str | None


class _Seen:
    """規格看到的：每個工具放行時發生什麼，與這段期間頁面送了哪些請求。"""

    def __init__(self) -> None:
        self.attempts: list[_Attempt] = []
        self.sent: list[str] = []

    @pytest.fixture
    def seen(self):
        return self


@pytest.fixture(scope="session")
def harness(pytestconfig):
    """以外掛載入的 `test_web`。在這裡另外匯入一次，會拿到沒有改寫過斷言的那一份。"""
    return pytestconfig.pluginmanager.get_plugin("test_web")


@pytest.fixture(scope="session")
def web_coverage(harness):
    """蓋掉 `test_web` 的同名 fixture：一樣真的收集，只是結束時不寫報告檔。"""
    return harness._WebCoverage()


def test_a_release_with_nothing_held(seen, open_page, harness):
    page = open_page()
    page.goto("about:blank")  # 空白頁不送任何請求
    page.on("request", lambda request: seen.sent.append(f"{request.method} {request.url}"))
    releases = (harness._hold(page, _NOBODY_ASKS)[1], harness._hold_why(page)[1])

    for tool, release in zip(_TOOLS, releases, strict=True):
        began = time.monotonic()
        error = None
        try:
            release()
        except (AssertionError, BrowserError) as raised:
            error = str(raised)
        seen.attempts.append(_Attempt(tool, time.monotonic() - began, error))


def _verdict(ran: int, seen: _Seen) -> int:
    if ran != 0 or len(seen.attempts) != len(_TOOLS):
        return _PROBE_FAILED
    if seen.sent:
        return _SOMETHING_SENT
    errors = [attempt.error for attempt in seen.attempts]
    if None in errors:
        return _RELEASED_NOTHING
    if not all(words in error for error in errors for words in _SAID):
        return _NOT_SAID
    return 0


def main() -> int:
    signal.alarm(_LIMIT)
    seen = _Seen()
    spec = str(pathlib.Path(__file__).resolve())
    ran = int(pytest.main(["-q", "-p", "test_web", "-p", "no:cacheprovider", spec], [seen]))
    code = _verdict(ran, seen)
    for attempt in seen.attempts:
        said = "放行了，沒有失敗" if attempt.error is None else f"失敗：{attempt.error}"
        print(f"探針：{attempt.tool} 花了 {attempt.spent:.2f} 秒，{said}")
    for request in seen.sent:
        print(f"探針：頁面送了 {request}")
    print(f"探針：頁面送的請求 {len(seen.sent)} 個、pytest 結束碼 {ran} → 結束碼 {code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
