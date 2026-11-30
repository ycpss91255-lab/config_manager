"""刻意扣住的請求：登記、等到真的扣住（#443），以及 `open_page` 的收尾（#371）。

**不是 spec，是 `test_web.py` 用的輔助模組**（與 `v8_coverage.py` 相同）。

系統測試扣住請求、不回應，模擬「後端沒回應」。Playwright 替每個被攔截的請求開一個
`Page._on_route` 工作，它要等那個請求被處理（放行、回應、中止）才結束。規格結束時沒處理，
工作就一直等到之後某一則規格時被回收，asyncio 在那裡印出「Task was destroyed but it is
pending!」——印在哪一則和誰造成的無關，而且綠燈時看不到。

## 登記與收尾

扣住請求的輔助工具一律呼叫 `hold_back(route)`，由它登記；規格本體原本會回應或放行的照舊。
規格結束之後（失敗也一樣）由 `HeldRoutes.finish` 統一收尾，步驟與順序固定：

1. 規格本體結束。
2. 取 web 覆蓋率。在處理任何扣住的請求**之前**：中止會讓頁面跑錯誤處理，那不是被測到的執行。
3. 進入收尾模式：之後的新請求一律立即中止並記下，不到後端，也不再被扣住。這一步**結束**時才
   生效：步驟進行中送出的仍可能到後端。context 開始關閉之後才到的由關閉終止（見 `_fate`）。
4. 中止還沒處理的扣住請求，不放行到後端。
5. 等這一則所有頁面的 route 處理工作結束，不只登記過的。
6. 關閉 context。

每一步各有上限；任何一步失敗或逾時，後面的照樣執行，錯誤都留著（見 `in_order`）。

## 等到真的扣住

頁面是先標進行中、再送請求：看到「…中」不表示請求已經到攔截器手上。放行、取走或數扣住的請求之前，
一律經 `wait_until_held` 等到至少 1 個；取走（放行也是先取走）用 `take_held`，它自己會等。

## 用到 Playwright 的內部

`_impl_obj`、`_sync`、`_loop`、`_on_route` 的名稱與它的區域變數都不是公開 API，讀的是 1.63.0 的
原始碼。全部集中在這個檔；升級 Playwright 時要重新核對。`_unseen` 那一道檢查讓改名大聲失敗，
不會靜靜變成「沒有未完成的工作」。

上限用 `asyncio.wait(timeout=…)`，不用 `asyncio.wait_for`：後者逾時會取消並等取消完成，而
Playwright 的呼叫被取消時會等伺服器回覆，那就不是上限了。
"""

import asyncio
import dataclasses
import functools
import time

from playwright.sync_api import Error as BrowserError

_HOLD_LIMIT = 5.0
_LOOK_EVERY_MS = 20

_COVERAGE_LIMIT = 30.0
_ENTER_LIMIT = 10.0
_ABORT_LIMIT = 10.0
_WORK_LIMIT = 10.0
_CLOSE_LIMIT = 30.0
_AFTER_CLOSE_LIMIT = 5.0

_EVERY_REQUEST = "**/*"
# 頁面攔截的請求與 context 攔截的請求，Playwright 各用一個工作處理。
_ROUTE_WORK = ("Page._on_route", "BrowserContext._on_route")
_ALREADY_HANDLED = "Route is already handled!"


class EndingFailed(AssertionError):
    """`open_page` 的收尾沒有做完：某一步逾時，或有 route 處理工作沒結束。"""


@dataclasses.dataclass(frozen=True)
class _Held:
    """一個扣住的請求，和等它被處理的那個工作。"""

    route: object
    request: object
    work: asyncio.Task


# 這個 context 的請求登記在哪一本。由 `HeldRoutes.watch` 登記、收尾的最後移除。
_BOOKS: dict = {}


def in_order(*steps) -> None:
    """依序跑完每一步；前一步丟例外，後面照樣執行。

    用真的 `finally`，不用 `contextlib.ExitStack`：後一步又丟例外時，先前的例外要接在它的
    `__context__` 上、一起印出來，而 `ExitStack` 在進去時沒有例外的情況下不會接，先前的就不見了。
    """
    if steps:
        try:
            steps[0]()
        finally:
            in_order(*steps[1:])


def hold_back(route) -> bool:
    """扣住這個請求並登記，回 True；已經在收尾就立即中止、記下，回 False。

    只在 route 的 handler 裡呼叫：登記的是當下這個 handler 所在的處理工作。
    """
    return _BOOKS[route.request.frame.page.context].take(route)


def wait_until_held(page, held: list) -> None:
    """等到至少扣住 1 個請求；`_HOLD_LIMIT` 秒內沒有就失敗，不讓規格拿著空的清單走下去。"""
    deadline = time.monotonic() + _HOLD_LIMIT
    while not held:
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"等了 {_HOLD_LIMIT:g} 秒，沒有扣到任何請求：測試沒有走到要驗的情境。"
                "下一步：核對攔截的樣式與方法，和觸發請求的那個動作"
            )
        page.wait_for_timeout(_LOOK_EVERY_MS)  # 讓 Playwright 有機會呼叫攔截的 handler


def take_held(page, held: list) -> list:
    """等到至少扣住 1 個請求，把扣住的全部取走（`held` 清空）。"""
    wait_until_held(page, held)
    taken, held[:] = list(held), []
    return taken


class HeldRoutes:
    """一個 `open_page` 的登記簿：它開的 context、扣住的請求，以及收尾。"""

    def __init__(self, node, browser) -> None:
        self._node = node
        self._browser = browser
        self._contexts: list = []
        self._held: list[_Held] = []
        self._ending = False
        self._entered = 0.0  # 進入收尾模式、開始關 context 的時刻
        self._closing = 0.0
        self._refused: list = []
        self._sent: list[tuple[float, object]] = []

    def watch(self, context) -> None:
        self._contexts.append(context)
        _BOOKS[context] = self

    def take(self, route) -> bool:
        if self._ending:
            self._refuse(route)
            return False
        self._held.append(_Held(route, route.request, asyncio.current_task()))
        return True

    def finish(self, take_coverage) -> None:
        """收尾的步驟；`take_coverage(timed)` 取覆蓋率，`timed(cdp)` 是有期限的 CDP。"""
        in_order(
            functools.partial(self._take_coverage, take_coverage),
            self._enter_ending,
            self._abort_held,
            self._wait_for_work,
            self._close_contexts,
            self._forget,
        )

    # ── 各步 ────────────────────────────────────────────────────────────────

    def _take_coverage(self, take_coverage) -> None:
        deadline = time.monotonic() + _COVERAGE_LIMIT
        take_coverage(lambda cdp: _TimedCdp(cdp, deadline))

    def _enter_ending(self) -> None:
        """之後的新請求一律立即中止。頁面層的 handler 先於 context 層，後掛的先於先掛的，所以每一頁
        各掛一個，蓋過規格自己掛的；context 層那一個管收尾期間才開的頁面。
        """
        self._ending = True
        self._entered = time.monotonic()
        jobs = []
        for context in self._contexts:
            context.on("request", self._note)
            jobs += [("context", self._route_everything(context))]
            jobs += [(f"頁面 {page.url}", self._route_everything(page)) for page in context.pages]
        _raise_all("進入收尾模式", self._run_all("進入收尾模式", _ENTER_LIMIT, jobs))

    def _abort_held(self) -> None:
        """中止還沒處理的扣住請求。每一個都會嘗試；只容許「已經被處理過」這一種錯誤，它是不是真的
        完成了由下一步看它的工作有沒有結束。
        """
        waiting = [held for held in self._held if not held.work.done()]
        unseen = self._unseen(waiting)
        failed = self._run_all(
            "中止扣住的請求", _ABORT_LIMIT,
            [(_named(held.request), held.route._impl_obj.abort()) for held in waiting],
        )
        failed = [error for error in failed if not _already_handled(error)]
        _raise_all("中止扣住的請求", unseen + failed)

    def _wait_for_work(self) -> None:
        self._settle("收尾時", _WORK_LIMIT)

    def _close_contexts(self) -> None:
        self._closing = time.monotonic()
        jobs = [("context", context._impl_obj.close()) for context in self._contexts]
        try:
            _raise_all("關閉 context", self._run_all("關閉 context", _CLOSE_LIMIT, jobs))
        finally:
            self._settle("關閉 context 之後", _AFTER_CLOSE_LIMIT)

    def _forget(self) -> None:
        for context in self._contexts:
            _BOOKS.pop(context, None)
        if self._sent:
            lines = [self._node.nodeid]
            lines += [f"+{at - self._entered:.3f} 秒 {self._fate(at, request)}：{_named(request)}"
                      for at, request in self._sent]
            self._node.add_report_section("teardown", "進入收尾模式之後的請求", "\n".join(lines))

    # ── 內部 ────────────────────────────────────────────────────────────────

    def _note(self, request) -> None:
        """記下進入收尾模式之後看到的每一個請求與時刻（事件分派的時刻，可能晚於送出）。"""
        self._sent.append((time.monotonic(), request))

    def _fate(self, at: float, request) -> str:
        """context 開始關閉之後才到的請求，Playwright 直接停住、不交給 handler：不到後端，也不留下
        處理工作，由關閉 context 終止。看的是事件分派的時刻，而收尾模式在第 3 步結束時才生效，
        所以更早送出、晚分派的，和第 3 步進行中送出的，分不出來，都歸在最後一類。
        """
        if request in self._refused:
            return "收尾模式中止"
        return "關閉時停住" if self._closing and at >= self._closing else "更早送出，或沒有攔到"

    def _refuse(self, route) -> None:
        self._refused.append(route.request)
        route.abort()

    def _route_everything(self, owner):
        def refuse(route):
            self._refuse(route)

        return owner._impl_obj.route(_EVERY_REQUEST, owner._wrap_handler(refuse))

    def _running(self) -> set[asyncio.Task]:
        """這些 context 的頁面裡，Playwright 還沒結束的 route 處理工作，不論有沒有登記。"""
        ours = {context._impl_obj for context in self._contexts}
        running = set()
        for task in asyncio.all_tasks(self._browser._loop):
            coroutine = task.get_coro()
            if coroutine.__qualname__ not in _ROUTE_WORK:
                continue
            owner = coroutine.cr_frame.f_locals["self"]
            if getattr(owner, "context", owner) in ours:
                running.add(task)
        return running

    def _work(self) -> set[asyncio.Task]:
        return self._running() | {held.work for held in self._held if not held.work.done()}

    def _unseen(self, waiting: list[_Held]) -> list[Exception]:
        """扣住的請求一定有一個正在等的處理工作；列舉看不到它，就是 Playwright 的內部改了，這時
        「沒有未完成的工作」不能相信。
        """
        seen = self._running()
        return [
            EndingFailed(
                f"扣住的 {_named(held.request)} 看不到它的處理工作：{held.work}。"
                "下一步：核對 Playwright 的版本與 held_routes.py 用到的內部"
            )
            for held in waiting if held.work not in seen
        ]

    def _settle(self, when: str, limit: float) -> None:
        async def settle() -> set[asyncio.Task]:
            deadline = time.monotonic() + limit
            while work := self._work():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                await asyncio.wait(work, timeout=left)
            return work

        left = self._browser._sync(settle())
        if left:
            raise EndingFailed(
                f"{self._node.nodeid}：{when}等了 {limit:g} 秒，"
                f"還有 {len(left)} 個 route 處理工作沒結束："
                + "、".join(sorted(self._described(task) for task in left))
                + "。下一步：扣住請求的 handler 要經 held_routes.hold_back 登記"
            )

    def _described(self, task: asyncio.Task) -> str:
        for held in self._held:
            if held.work is task:
                return _named(held.request) + "（已登記）"
        frame = task.get_coro().cr_frame
        if frame is None:
            return repr(task)
        return _named(frame.f_locals["route"].request) + "（沒有登記）"

    def _run_all(self, what: str, limit: float, jobs: list) -> list[Exception]:
        """同時跑這幾個（標籤、coroutine），最多等 `limit` 秒；每一個都會嘗試，回它們的錯誤。"""
        async def run() -> list[asyncio.Task]:
            tasks = [asyncio.ensure_future(coroutine) for _, coroutine in jobs]
            if tasks:
                await asyncio.wait(tasks, timeout=limit)
            return tasks

        errors: list[Exception] = []
        for (label, _), task in zip(jobs, self._browser._sync(run()), strict=True):
            if not task.done():
                task.cancel()
                errors.append(EndingFailed(
                    f"{self._node.nodeid}：{what}超過 {limit:g} 秒沒有完成：{label}"
                ))
            elif task.cancelled():  # 對它問 exception() 會丟 CancelledError，其餘的錯誤就收不到
                errors.append(EndingFailed(f"{self._node.nodeid}：{what}被取消：{label}"))
            elif task.exception() is not None:
                errors.append(task.exception())
        return errors


class _TimedCdp:
    """取覆蓋率用的 CDP：整步共用一個期限，超過就失敗，不會無限等下去。"""

    def __init__(self, cdp, deadline: float) -> None:
        self._cdp = cdp
        self._deadline = deadline

    def send(self, method: str, params: dict | None = None):
        async def run() -> asyncio.Task:
            task = asyncio.ensure_future(self._cdp._impl_obj.send(method, params))
            await asyncio.wait({task}, timeout=max(0.0, self._deadline - time.monotonic()))
            return task

        task = self._cdp._sync(run())
        if not task.done():
            task.cancel()
            raise EndingFailed(
                f"取 web 覆蓋率超過 {_COVERAGE_LIMIT:g} 秒沒有完成，停在 {method}"
            )
        return task.result()


def _named(request) -> str:
    return f"{request.method} {request.url}"


def _already_handled(error: Exception) -> bool:
    return isinstance(error, BrowserError) and error.message == _ALREADY_HANDLED


def _raise_all(what: str, errors: list[Exception]) -> None:
    """一個就原樣丟出，好幾個就一起丟，每一個都留著。"""
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise ExceptionGroup(f"{what}有 {len(errors)} 個失敗", errors)
