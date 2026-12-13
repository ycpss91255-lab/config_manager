"""core/toml_edit — `set_value` 改 TOML 的值時，新值怎麼建、沿用舊項的哪些寫法（T6）。

介面改清單裡任何一處都送出最外層的整個清單（#46）。沒改的沿用舊項（`same`）；改過的陣列與
行內表格照舊項的寫法往下比（#480）：陣列的格照 `twins` 配對，沒改的格、分行、行尾註解照原文，
只有改的那一格不同；行內表格只換被改的值。`[[表格陣列]]` 與 `[表格]` 也一樣（#518）：在舊項的
複本上只動改過的值，表格陣列的條目照 `twins` 配對、帶著自己的原文跟著走，條目之間的分隔照位置，
緊貼表頭上方的註解跟著下面的條目。其餘（純量、換了種類的值）建新項，把舊項的 trivia（縮排、
行內註解、結尾）搬過去——tomlkit 賦值會丟掉它們——並把新值裡沒改的日期類換回照原文寫的項
（#475）。改過的字串照舊項的引號寫（`_quoted`，#483）：單引號與
三個引號的多行寫法照原文，新值寫不進原本的引號才照 tomlkit 的預設寫成雙引號。一行寫法的陣列
在最前面加元素時，新加的格後面照原陣列第一格與第二格之間的分隔寫（`_front_spaced`，#549）。

從 `core/parse.py` 搬出來（#480），因為那支已經貼近 pylint 的 1000 行上限。
"""

from __future__ import annotations

import copy
from datetime import date, time
from typing import Any, TypeGuard, cast

import tomlkit
from tomlkit.container import Container
from tomlkit.exceptions import InvalidStringError
from tomlkit.items import AoT, Array, Comment, InlineTable, Item, Null, String, Table, Whitespace

from config_manager.core.value_match import keep_double, same, twins


def toml_item(value: object, old: object) -> object:
    """`set_value` 的 toml 那一支：改過的陣列、行內表格、表格陣列、表格照舊項的寫法重建
    （`_reused`）；其餘建新項，搬舊項的 trivia——tomlkit 賦值會重建項目、丟掉行內註解
    與縮排。

    頁面只送改過的欄位（清單有改才整份送），所以這一層不另判「沒改」：整份原樣送回的陣列、
    表格陣列與表格在複本上每一處都沿用舊項，寫出一樣（#480、#518）。
    """
    item = _reused(value, old)
    if item is None:
        item = _quoted(_toml_dates_kept(value, old), old)
    if isinstance(old, Item):
        item.trivia.indent = old.trivia.indent
        item.trivia.comment_ws = old.trivia.comment_ws
        item.trivia.comment = old.trivia.comment
        item.trivia.trail = old.trivia.trail
    return item


def _reused(value: object, old: object) -> Item | None:
    """改過的陣列、行內表格（#480）、表格陣列、表格（#518）：在舊項的複本上只動改過的部分；
    其餘回 None。

    清成空的陣列不借寫法（同 yaml 的 `_yaml_item`），舊陣列是空的也沒有寫法可借，都照預設寫。
    表格陣列清成空的、換成不是物件的清單是種類改變，也照預設寫。
    """
    if value and isinstance(value, list) and isinstance(old, Array) and old:
        return _relisted(value, old)
    if isinstance(value, dict) and isinstance(old, InlineTable):
        return _retabled(value, old)
    if _entries(value) and isinstance(old, AoT) and old:
        return _reentered(value, old)
    if isinstance(value, dict) and isinstance(old, Table):
        return _refilled(value, copy.deepcopy(old))
    return None


def _entries(value: object) -> TypeGuard[list[Any]]:
    """非空、每一項都是物件的清單：表格陣列送回來的樣子。"""
    return bool(value) and isinstance(value, list) and all(isinstance(v, dict) for v in value)


def _reentered(value: list[Any], old: AoT) -> AoT:
    """表格陣列（#518）：條目照 `twins` 配對，沒改的條目整塊照原文，改過的只換被改的值。

    tomlkit 把條目內容之後、下一個表頭之前的空行與整行註解讀進那一筆條目裡（`_tail_holder`）。
    在每一筆的複本上先切下這一段（`_cut_tail`），結尾緊貼下一個表頭的整行註解屬於下一筆、跟著它
    走，其餘是位置之間的分隔、照位置留著；最後一筆之後的整段照位置留在最後（協調工作階段
    2026-12-07 依需求檔 §5.2 定）。第一筆上方的註解在上一層，不屬於任何條目、照原位。新增的條目
    照 tomlkit 的預設寫，前面給一個空行。
    """
    tables = [copy.deepcopy(table) for table in old.body]
    separators = _separators([_cut_tail(table) for table in tables])
    matched = twins(value, old)
    entries = [
        cast(Table, tomlkit.item(item)) if twin is None else _filled(item, tables[twin])
        for item, twin in zip(value, matched, strict=True)
    ]
    for position, entry in enumerate(entries):
        holder = _tail_holder(entry)
        for item in _after(position, entries, matched, separators):
            holder.append(None, item)
    first = matched[0]
    if first is not None and separators[1][first]:
        # 排到第一個位置、前面沒有條目可接：註解寫在表頭之前（`[[` 前面照 indent 寫出）
        lead = "".join(item.as_string() for item in separators[1][first])
        entries[0].trivia.indent = lead + entries[0].trivia.indent
    return AoT(entries, name=old.name, parsed=True)


_Separators = tuple[list[list[Item]], list[list[Item]], list[Item]]


def _after(
    position: int, entries: list[Table], matched: list[int | None], separators: _Separators
) -> list[Item]:
    """位置 `position` 的條目後面接什麼：最後一個位置接原本最後一筆之後的整段；其餘接這個位置
    原本的分隔（新增而超出原本筆數的位置給一個空行），再接下一個位置那一筆的前置註解。"""
    gaps, leads, end = separators
    if position == len(entries) - 1:
        return end
    gap = gaps[position] if position < len(gaps) else [Whitespace("\n")]
    upcoming = matched[position + 1]
    after = gap + (leads[upcoming] if upcoming is not None else [])
    # 原本沒有結尾換行的最後一筆被移到前面：補一個換行，下一個表頭才會在新的一行
    return after if _ends_line(entries[position], after) else [Whitespace("\n"), *after]


def _separators(tails: list[list[Item]]) -> _Separators:
    """每一筆條目切下的尾段 → （位置 i 之後的分隔, 第 i 筆的前置註解, 最後一筆之後的整段）。

    第 i 筆（不是最後一筆）的尾段＝分隔＋第 i+1 筆的前置註解：結尾連續的整行註解
    （緊貼下一個表頭、中間沒有空行）。第一筆沒有前置註解（在上一層）。
    """
    gaps: list[list[Item]] = []
    leads: list[list[Item]] = [[]]
    for tail in tails[:-1]:
        cut = len(tail)
        while cut and isinstance(tail[cut - 1], Comment):
            cut -= 1
        gaps.append(tail[:cut])
        leads.append(tail[cut:])
    return gaps, leads, tails[-1]


def _ends_line(entry: Table, after: list[Item]) -> bool:
    """條目加上後面要接的東西，結尾是換行（或什麼都沒有）：下一個表頭才會在新的一行。"""
    text = entry.as_string() + "".join(item.as_string() for item in after)
    return not text or text.endswith("\n")


def _refilled(value: dict[str, Any], table: Table) -> Table:
    """表格（#518）：在複本上只動改過的值。結尾的空行與註解先切下、改完再接回，新鍵才不會寫到
    空行後面。"""
    tail = _cut_tail(table)
    _fill(value, table)
    holder = _tail_holder(table)
    for item in tail:
        holder.append(None, item)
    return table


def _filled(value: dict[str, Any], table: Table) -> Table:
    _fill(value, table)
    return table


def _fill(value: dict[str, Any], table: Table) -> None:
    """在表格（的複本）裡就地只動改過的值：不在的鍵刪掉、新鍵接上、沒改的不碰（#518）。

    子表格往下就地改，不整個換掉：換掉的話 tomlkit 會在它前面補空行。其餘改過的值交給
    `toml_item`（陣列、行內表格、表格陣列照舊項的寫法；純量照原本的引號），賦值時 tomlkit 搬
    舊項的 trivia，行內註解留著。新鍵怎麼寫不規定。
    """
    for key in [key for key in table if key not in value]:
        del table[key]
    for key, item in value.items():
        if key not in table:
            table[key] = item
            continue
        previous = table[key]
        if same(item, previous):
            continue
        if isinstance(item, dict) and isinstance(previous, Table):
            _fill(item, previous)
        else:
            table[key] = toml_item(keep_double(item, previous), previous)


def _tail_holder(table: Table) -> Container:
    """條目（表格）結尾的空行與整行註解所在的那一層：最後一項是子表格或子表格陣列時，
    在它最裡面（tomlkit 的解析器把子表頭當成這一筆的子項往下讀）。不進點號鍵
    （`a.b = 1` 寫在行內）。"""
    holder = table.value
    while (inner := _last_table(holder)) is not None:
        holder = inner.value
    return holder


def _last_table(container: Container) -> Table | None:
    filled = [(key, item) for key, item in container.body if not isinstance(item, Null)]
    if not filled:
        return None
    key, last = filled[-1]
    if key is None or key.is_dotted():
        return None
    if isinstance(last, AoT) and last.body:
        last = last.body[-1]
    return last if isinstance(last, Table) else None


def _cut_tail(table: Table) -> list[Item]:
    """從表格切下結尾連續的空行與整行註解（刪鍵留下的空格一併拿掉），回切下的那幾項。

    改的是 `Container.body` 這個 list 結尾沒有鍵的幾格：tomlkit 的 `_map` 只記有鍵的格的位置，
    都在它們前面，不受影響。
    """
    body = _tail_holder(table).body
    cut = len(body)
    while cut and body[cut - 1][0] is None:
        cut -= 1
    tail = [item for _, item in body[cut:] if not isinstance(item, Null)]
    del body[cut:]
    return tail


def _relisted(value: list[Any], old: Array) -> Array:
    """陣列：新舊元素照 `twins` 配對，調序、增刪之後沒改的格也跟著元素走。

    在舊陣列的複本上：先刪掉沒配到的舊格；再把配到的格排成新的順序——值往下比（`_child`），
    行尾註解跟著元素走，縮排與逗號照位置留著；最後在新格的位置插入。刪與插交給 tomlkit，逗號與
    換行由它補（尾逗號、逗號寫在前面、獨立一行的註解都照它的規則）。排序只搬值與行尾註解，
    分隔的寫法不動，所以不會寫出不合法的 TOML。
    """
    array = copy.deepcopy(old)
    elements = list(array)
    matched = twins(value, old)
    notes = [group.comment for group in _groups(array)]
    for index in sorted(set(range(len(old))).difference(matched), reverse=True):
        del array[index]
    kept = [(item, twin) for item, twin in zip(value, matched, strict=True) if twin is not None]
    for slot, ((item, twin), group) in enumerate(zip(kept, _groups(array), strict=True)):
        array[slot] = _child(item, elements[twin])
        group.comment = notes[twin]
    for position, item in enumerate(value):
        if matched[position] is None:
            array.insert(position, item)
    _front_spaced(array, old, matched)
    return array


def _front_spaced(array: Array, old: Array, matched: list[int | None]) -> None:
    """一行寫法的陣列在最前面加了元素（#549）：新加的每一格後面照原陣列的分隔寫。

    tomlkit 把 `[1, 2]` 的 `, ` 拆成前一格的逗號與後一格的縮排；插在最前面的新格抄原本第一格的
    縮排（沒有），原本第一格前面也還是沒有，寫成 `[0,1, 2]`。最前面的新格＝第一個配到舊格的元素
    之前的那幾格；新格彼此之間、最後一個新格和那個舊格之間，都換成原陣列（`old`，改之前、刪格
    之前）第一格與第二格之間的分隔：前一格的逗號（`,`、` ,`）＋後一格的縮排。第一格自己的縮排
    （`[` 後面的空白）照 tomlkit 的寫法。

    不處理（照 tomlkit 的寫法）：最前面沒有新格、沒有配到任何舊格；原陣列不到兩格，沒有分隔可照
    （#549 不規定）；分行的陣列（`old` 的寫法有換行），換行與縮排本來就照位置抄得對。一行寫法裡
    第一格後面一定有逗號：tomlkit 的 `_parse_array` 把逗號併進它前面的空白，分組時歸到前一格的
    comma（逗號寫在下一格前面的寫法只出現在分行的陣列）。
    """
    front = next((position for position, twin in enumerate(matched) if twin is not None), 0)
    original = _groups(old)
    if not front or len(original) < 2 or "\n" in old.as_string():
        return
    comma, indent = original[0].comma, original[1].indent
    groups = _groups(array)
    for slot in range(front):
        # 換成新的物件：tomlkit 插入時兩格可能共用同一個縮排物件
        groups[slot].comma = Whitespace(comma.s)
        groups[slot + 1].indent = Whitespace(indent.s) if indent is not None else None


def _retabled(value: dict[str, Any], old: InlineTable) -> InlineTable:
    """行內表格：在舊表格的複本裡只換改過的值、刪掉不在的鍵、新鍵接在後面（#480）。

    整格換成新的表格的話，空白與逗號照新表格的寫法：`{ a = 1 , b = 2 }` 的空白會不見。
    """
    table = copy.deepcopy(old)
    for key, previous in old.items():
        if key not in value:
            del table[key]
        elif (kept := _child(value[key], previous)) is not previous:
            table[key] = kept
    for key, item in value.items():
        if key not in old:
            table[key] = item
    return table


def _child(value: object, old: object) -> object:
    """陣列的一格、行內表格的一個值：沒改回舊項；改過的陣列、行內表格往下比（`_reused`）。

    換了種類的物件、清單回原值，交給所在的容器建：tomlkit 以容器為 parent 才建成行內表格，
    `tomlkit.item` 會建成 `[表格]`，放進陣列或行內表格寫不出合法的 TOML。純量建新項，字串照
    那一格原本的引號寫（`_quoted`，#483）。
    """
    if same(value, old):
        return old
    value = keep_double(value, old)
    reused = _reused(value, old)
    if reused is not None:
        return reused
    return value if isinstance(value, (dict, list)) else _quoted(value, old)


def _quoted(value: object, old: object) -> Item:
    """純量建新項；改過的字串照舊項的引號寫（#483，需求檔 §5.2「保留原檔的…引號樣式」）。

    引號的種類讀舊項 `as_string()` 的開頭：單引號開頭是字面字串，三個引號開頭是多行。新值寫不進
    原本的引號時（單引號沒有跳脫、裝不下 `'` 與換行，`'''` 裝不下連續三個 `'`，TOML 1.0.0），由
    tomlkit 自己檢查、丟 `InvalidStringError`，就照它的預設寫成雙引號的基本字串：基本字串什麼值都
    寫得出（§7.5.2「引號由系統處理」，以值正確為先）。寫的和檢查的是同一個函式庫，不會判斷寫得進
    卻寫出不合法的 TOML。

    不用 `String.type`（tomlkit 0.14.0 才有，requirements 的下限是 0.11.2），也不讀私有的
    `String._t`：`String.as_string()` 與 `tomlkit.string()` 從 0.11.2 到 0.15.3 每一版都相同（#483
    逐版讀過原始碼）。
    """
    if isinstance(value, str) and isinstance(old, String):
        written = old.as_string()
        try:
            return tomlkit.string(
                value, literal=written.startswith("'"), multiline=written.startswith(("'''", '"""'))
            )
        except InvalidStringError:
            return tomlkit.string(value)  # 寫不進原本的引號：雙引號的基本字串，什麼值都寫得出
    return tomlkit.item(value)


def _groups(array: Array) -> list[Any]:
    """陣列每一格的（縮排, 值, 逗號, 行尾註解）一組，照元素的順序；獨立一行的註解不算一格。

    讀的是 tomlkit 的私有屬性 `Array._value`，只在這一行放寬 pylint 的 protected-access：
    tomlkit 0.15.3 沒有公開讀寫一格行尾註解的方法，`Array.sort` 也只照位置換值，調序時要讓
    註解跟著元素走只能從這裡搬。這個結構從 0.11.2 到 0.15.3 每一版都相同（#480 逐版讀過
    原始碼），所以 requirements 的下限是 0.11.2；CI 只在 0.15.3 驗過。過濾的條件和 tomlkit
    自己的 `Array._reindex` 相同：值是 None（收尾的空白）或 Null（獨立一行的註解）不算一格。
    """
    groups = array._value  # pylint: disable=protected-access
    return [
        group for group in groups if group.value is not None and not isinstance(group.value, Null)
    ]


def _toml_dates_kept(value: object, old: object) -> object:
    """新值裡沒改的日期類換回照原文寫的項（#475）：送來的是 API 給的字串，直接重建就寫成了字串。

    只有建新項的那一支用到（純量、換了種類的值；陣列、行內表格、表格陣列與表格沿用舊項，#480、
    #518）。
    換成的是用舊項的原文重新讀出的新項（`tomlkit.value`），不是舊項本身：舊項帶著它在原本位置的
    空白，搬到重建的項裡會多出結尾空白（#475 的突變紀錄量到）。和 yaml 的 `_unshared` 同一個
    原則：不沿用屬於別處位置的物件。清單照 `twins` 配對（調序後也跟著元素走）、對照表逐鍵往下。
    """
    if isinstance(value, list) and isinstance(old, list):
        return [
            item if twin is None else _toml_dates_kept(item, old[twin])
            for item, twin in zip(value, twins(value, old), strict=True)
        ]
    if isinstance(value, dict) and isinstance(old, dict):
        return {
            key: _toml_dates_kept(item, old[key]) if key in old else item
            for key, item in value.items()
        }
    if isinstance(old, Item) and isinstance(old, (date, time)) and same(value, old):
        return tomlkit.value(old.as_string())
    return value
