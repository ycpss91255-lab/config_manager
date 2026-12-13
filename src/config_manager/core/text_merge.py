"""core/text_merge — 三方合併：把「底 → 對方」的改動套到「我方」上（T6）。

yaml 改了值以後（#548）：
- 底：原文重讀後由 ruamel 寫出的。
- 我方：原文。
- 對方：改過的文件由 ruamel 寫出的。

原文和底不同的地方，是 ruamel 自己的寫法差（`---`、`{ x: 1 }`、`1_000.5`、註解位置）；
底和對方不同的地方，是這次改的值。兩邊不重疊就各取各的，沒改到的部分因此照原文。

先以行合併。同一段行兩邊都動到，只對那一段以字元合併：同一行裡沒改到的部分照原文，
例如改 `p.x` 寫成 `p: { x: 3, y: 2 }`。字元也重疊，或那一段長過 `CHARS_AT_MOST`，
就丟 `Unmerged` 帶原因，由呼叫端整份照對方寫並記下原因。上限的理由：字元比對是平方成本；
CRLF 的檔每一行都和 LF 的底不同，整份會成一段。

差異用標準庫 difflib，不看語意：合併出來的值對不對，由呼叫端重讀核對
（`core/parse` 的 `_dump_yaml`）。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

FALLBACK_CONFLICT = "被改的值和 ruamel 改寫的寫法在同一處，合併不了"
FALLBACK_TOO_LONG = "兩邊都改到的那一段超過逐字合併的上限"
# 兩邊都改到的一段，逐字合併的上限（字元）：超過就不合併，整份照 ruamel 寫。
CHARS_AT_MOST = 4096

_Resolve = Callable[[list[str], list[str], list[str]], list[str]]


class Unmerged(Exception):
    """合併不了；`str(error)` 是原因（`FALLBACK_CONFLICT` 或 `FALLBACK_TOO_LONG`）。"""


@dataclass(frozen=True)
class _Hunk:
    """一邊對底的一處改動：底的 `[start, end)` 換成 `text`；`ours` 標是哪一邊的。"""

    start: int
    end: int
    text: Sequence[str]
    ours: bool


def merge_lines(base: str, ours: str, theirs: str) -> str:
    """以行合併，衝突的那一段改以字元合併；合併不了丟 `Unmerged`。

    行照 `\\n` 切、照 `\\n` 接回，所以 CRLF 的 `\\r`、檔尾有沒有換行都跟著各自那一邊。
    """
    lines = _merged(base.split("\n"), ours.split("\n"), theirs.split("\n"), _by_chars)
    return "\n".join(lines)


def _by_chars(base: list[str], ours: list[str], theirs: list[str]) -> list[str]:
    """行的衝突段改以字元合併。

    有一邊是空的（整段刪掉或從無到有）就沒有同一行可對，算衝突。
    """
    if not (base and ours and theirs):
        raise Unmerged(FALLBACK_CONFLICT)
    old, mine, yours = ("\n".join(part) for part in (base, ours, theirs))
    if max(len(old), len(mine), len(yours)) > CHARS_AT_MOST:
        raise Unmerged(FALLBACK_TOO_LONG)
    chars = _merged(list(old), list(mine), list(yours), _conflict)
    return "".join(chars).split("\n")


def _conflict(base: list[str], ours: list[str], theirs: list[str]) -> list[str]:
    del base, ours, theirs
    raise Unmerged(FALLBACK_CONFLICT)


def _merged(
    base: list[str], ours: list[str], theirs: list[str], resolve: _Resolve
) -> list[str]:
    hunks = sorted(
        _hunks(base, ours, mine=True) + _hunks(base, theirs, mine=False),
        key=lambda hunk: (hunk.start, hunk.end),
    )
    out: list[str] = []
    at = 0
    for group in _groups(hunks):
        start, end = group[0].start, max(hunk.end for hunk in group)
        out.extend(base[at:start])
        out.extend(_resolved(base[start:end], group, start, resolve))
        at = end
    out.extend(base[at:])
    return out


def _hunks(base: list[str], side: list[str], mine: bool) -> list[_Hunk]:
    # autojunk 關掉：重複很多次的行（空行、同樣的 `label:`）不能當成雜訊略過，否則對不齊。
    opcodes = SequenceMatcher(None, base, side, autojunk=False).get_opcodes()
    return [
        _Hunk(start, end, side[low:high], mine)
        for tag, start, end, low, high in opcodes
        if tag != "equal"
    ]


def _groups(hunks: list[_Hunk]) -> list[list[_Hunk]]:
    """重疊的改動併成一組。

    只有範圍真的交疊、或兩邊在同一點插入才算重疊。插在另一邊改動的緊鄰處，順序是確定的，
    不算衝突：例如原文在 `[` 後補空白、對方改緊接的 `1`。
    """
    groups: list[list[_Hunk]] = []
    for hunk in hunks:
        if groups and _overlaps(groups[-1], hunk):
            groups[-1].append(hunk)
        else:
            groups.append([hunk])
    return groups


def _overlaps(group: list[_Hunk], hunk: _Hunk) -> bool:
    start, end = group[0].start, max(other.end for other in group)
    return hunk.start < end or hunk.start == hunk.end == start == end


def _resolved(
    base: list[str], group: list[_Hunk], start: int, resolve: _Resolve
) -> list[str]:
    """一組改動在底的那一段 `base` 換成什麼。

    只有一邊動了取那一邊；兩邊改得一樣取其一；否則交給 `resolve`。
    """
    ours = _applied(base, group, start, mine=True)
    theirs = _applied(base, group, start, mine=False)
    if ours in (base, theirs):
        return theirs
    if theirs == base:
        return ours
    return resolve(base, ours, theirs)


def _applied(base: list[str], group: list[_Hunk], start: int, mine: bool) -> list[str]:
    """把一組裡某一邊的改動套到底的那一段上；`start` 是那一段在整個底的起點。"""
    out: list[str] = []
    at = 0
    for hunk in group:
        if hunk.ours is mine:
            out.extend(base[at : hunk.start - start])
            out.extend(hunk.text)
            at = hunk.end - start
    out.extend(base[at:])
    return out
