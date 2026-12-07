"""core/json_edit — `set_value` 改 json 的值時，在原文裡找到那個值的起訖、只換那一段（T6）。

json 的原地替換（F9）：整份 json.dumps 重寫會把沒改的一行陣列拆成一項一行、把空白與跳脫
正規化——違反「未改動的行逐位元組不動」。所以沿路徑在原文裡找出那個值的起訖，只換那一段。
值在哪裡結束交給標準庫的 raw_decode（解完一個值就回報停在哪），字串跳脫、數字寫法不自己解。
照路徑一段一段往下找留在 `core/parse` 的 `_json_with`：找不到時經 `core/parse` 的 `_child` 丟
`UnknownPath`（和 yaml／toml 同一句），一起搬過來就要反過來 import `core/parse`。

從 `core/parse.py` 原樣搬出（#513），因為那支已經貼近 pylint 的 1000 行上限。新值有 nan、inf 時
具名拒絕（`refuse_non_finite`，#515），`_json_with` 找到位置後呼叫。
"""

from __future__ import annotations

import json
import math
from typing import Any, cast

from config_manager.core.errors import UnrepresentableValue
from config_manager.core.value_match import keep_double, same, twins

_JSON = json.JSONDecoder()


def json_members(text: str, start: int) -> dict[str | int, tuple[int, int]]:
    """`text[start]` 起的那個值的直接成員：鍵（物件）或索引（陣列）→ 成員值原文的（起, 訖）。

    純量沒有成員、回空——路徑再往下就是找不到（`_child` 丟 UnknownPath，與 yaml／toml 同一句）。
    重複的鍵後者蓋前者：json.loads 也取後者，改到的才是 values() 看得到的那一個。原文已在 parse
    驗過語法，這裡不再檢查逗號、冒號。
    """
    members: dict[str | int, tuple[int, int]] = {}
    closing = {"{": "}", "[": "]"}.get(text[start])
    index = json_skip(text, start + 1)
    while closing is not None and text[index] != closing:
        key: str | int = len(members)
        if closing == "}":
            key, index = _JSON.raw_decode(text, index)
            index = json_skip(text, json_skip(text, index) + 1)  # 跳過 `:`
        end = _JSON.raw_decode(text, index)[1]
        members[key] = (index, end)
        index = json_skip(text, end)
        if text[index] == ",":
            index = json_skip(text, index + 1)
    return members


def refuse_non_finite(value: object, path: str) -> None:
    """新值（清單、物件裡的也算）有 nan、inf、-inf → `UnrepresentableValue`，文件不動（#515）。

    寫出去就是 `NaN`、`Infinity`、`-Infinity`：RFC 8259 沒有這三個字，別的解析器讀不了，`core/parse`
    也不收。擋整個送來的值、不只擋真的會寫出的那幾處：送來的值含這三個字就拒絕（協調工作階段
    12/7 定），訊息也才說得出路徑——寫新值的 `_json_dumps` 不知道路徑。
    """
    if _has_non_finite(value):
        raise UnrepresentableValue(
            f"「{path}」的新值有 NaN 或 Infinity，JSON 沒有這種值、寫出去別的解析器讀不了。"
            "下一步：改成數字、字串或 null"
        )


def _has_non_finite(value: object) -> bool:
    if isinstance(value, dict):
        return any(map(_has_non_finite, value.values()))
    if isinstance(value, list):
        return any(map(_has_non_finite, value))
    return isinstance(value, float) and not math.isfinite(value)


def json_splice(text: str, start: int, end: int, value: object) -> str:
    """`text[start:end]` 那個值換成 `value` 後的原文——沒變的部分逐字留著。

    介面改清單裡任何一處都送出最外層的整個清單（#46），所以不能「有送就重寫」：值沒變→原文
    照抄（`1.50`、`1e3`、unicode 跳脫這類寫法也不動）；物件的鍵沒變→照原文的鍵順序逐個成員往下
    比（介面經 JS 物件送回，數字樣子的鍵會被排到前面，不能當成改了）；清單→按值配對新舊元素
    （`_json_relist`）；其餘（換了鍵、換了型別）才把這一個值整個重寫。double 的規則每一層都套
    （`keep_double`），沒改的 double 不因介面把 1.0 送成 1 而降成 int。
    """
    old = json.loads(text[start:end])
    if not isinstance(value, list):
        value = keep_double(value, old)
    if same(value, old):  # 種類也要相同：1、1.0、true 寫出來各不相同
        return text[start:end]
    if isinstance(value, dict) and isinstance(old, dict) and value.keys() == old.keys():
        members = json_members(text, start)
        return _json_patch(text, start, end, [(members[key], value[key]) for key in old])
    if isinstance(value, list) and isinstance(old, list) and value and old:
        return _json_relist(text, start, end, value, old)
    return _json_dumps(keep_double(value, old), text, _json_margin(text, start, end))


def _json_patch(
    text: str, start: int, end: int, pairs: list[tuple[tuple[int, int], object]]
) -> str:
    """逐個成員往下換：成員之間的逗號、空白、換行都是原文。依原文位置拼回去——有重複鍵時，
    被改的「後者」可能排在別的鍵後面。"""
    pieces: list[str] = []
    cursor = start
    for (begin, finish), new in sorted(pairs, key=lambda pair: pair[0]):
        pieces += [text[cursor:begin], json_splice(text, begin, finish, new)]
        cursor = finish
    return "".join(pieces) + text[cursor:end]


def _json_relist(text: str, start: int, end: int, value: list[Any], old: list[Any]) -> str:
    """清單：新舊元素按值配對（與 yaml 同一套 `twins`），配到的從它自己的原文往下換——調序、
    刪一項又改另一項時，沒改的那一項連 `2.50`、跳脫都留著。沒配到的新元素照第一項的樣子寫（一行
    或分行），double 依整個清單的規則（有一項是 double 就把整數轉成小數）。

    元素之間的分隔照位置沿用原文（第 i 個縫用原本的第 i 個，不夠就用最後一個）；原本只有一項時，
    從 `[` 到第一項之間的空白看出是一行還是分行。
    """
    spans = list(json_members(text, start).values())
    fresh = cast(list[Any], keep_double(value, old))
    pieces = [
        _json_dumps(fresh[index], text, _json_margin(text, *spans[0]))
        if twin is None
        else json_splice(text, *spans[twin], value[index])
        for index, twin in enumerate(twins(value, old))
    ]
    gaps = [text[left[1] : right[0]] for left, right in zip(spans, spans[1:], strict=False)]
    if not gaps:
        lead = text[start + 1 : spans[0][0]]
        gaps = ["," + lead if "\n" in lead else ", "]
    joined = pieces[0] + "".join(
        gaps[min(index, len(gaps) - 1)] + piece for index, piece in enumerate(pieces[1:])
    )
    return text[start : spans[0][0]] + joined + text[spans[-1][1] : end]


def _json_margin(text: str, start: int, end: int) -> str | None:
    """`text[start:end]` 寫成一行回 None；分行的回它起頭那一行的縮排——新寫的值照這個樣子。"""
    if "\n" not in text[start:end]:
        return None
    lead = text[text.rfind("\n", 0, start) + 1 : start]
    return lead[: len(lead) - len(lead.lstrip(" \t"))]


def _json_dumps(value: object, text: str, margin: str | None) -> str:
    """寫出一個新值：margin 為 None 寫成一行；否則一項一行，縮排單位取原檔，接續行前綴 margin
    （收尾括號與起頭那一行同欄），換行照原檔（CRLF 的檔不混進 LF）。"""
    if margin is None:
        return json.dumps(value, ensure_ascii=False)
    newline = "\r\n" if "\r\n" in text else "\n"
    rendered = json.dumps(value, indent=_json_indent(text), ensure_ascii=False)
    return rendered.replace("\n", newline + margin)  # 字串裡的換行 dumps 已跳脫，只換到結構換行


def json_skip(text: str, index: int) -> int:
    """跳過 json 的空白（RFC 8259 只認這四種），回傳下一個非空白字元的位置。"""
    while index < len(text) and text[index] in " \t\n\r":
        index += 1
    return index


def _json_indent(text: str) -> str | None:
    """原檔第一個縮排行的縮排（空白或 tab 照抄）；單行／緊湊寫法回 None（json.dumps 即輸出單行）。

    回字串而不是寬度：tab 縮排的檔，新寫的值也用 tab，不會變成空白或擠成一行。
    """
    for line in text.split("\n")[1:]:
        stripped = line.lstrip(" \t")
        if stripped and stripped != line:
            return line[: len(line) - len(stripped)]
    return None
