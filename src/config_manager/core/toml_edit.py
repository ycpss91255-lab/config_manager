"""core/toml_edit — `set_value` 改 TOML 的值時，新值怎麼建、沿用舊項的哪些寫法（T6）。

介面改清單裡任何一處都送出最外層的整個清單（#46）。沒改的沿用舊項（`same`）；改過的陣列與
行內表格照舊項的寫法往下比（#480）：陣列的格照 `twins` 配對，沒改的格、分行、行尾註解照原文，
只有改的那一格不同；行內表格只換被改的值。其餘（`[[表格陣列]]`、`[表格]`、純量、換了種類的值）
建新項，把舊項的 trivia（縮排、行內註解、結尾）搬過去——tomlkit 賦值會丟掉它們——並把新值裡
沒改的日期類換回照原文寫的項（#475）。改過的字串照舊項的引號寫（`_quoted`，#483）：單引號與
三個引號的多行寫法照原文，新值寫不進原本的引號才照 tomlkit 的預設寫成雙引號。

從 `core/parse.py` 搬出來（#480），因為那支已經貼近 pylint 的 1000 行上限。
"""

from __future__ import annotations

import copy
from datetime import date, time
from typing import Any

import tomlkit
from tomlkit.exceptions import InvalidStringError
from tomlkit.items import Array, InlineTable, Item, Null, String

from config_manager.core.value_match import keep_double, same, twins


def toml_item(value: object, old: object) -> object:
    """`set_value` 的 toml 那一支：改過的陣列、行內表格照舊項的寫法重建（`_reused`）；其餘建新項，
    搬舊項的 trivia——tomlkit 賦值會重建項目、丟掉行內註解與縮排。

    頁面只送改過的欄位（清單有改才整份送），所以這一層不另判「沒改」：整份原樣送回的陣列在
    `_relisted` 裡每一格都沿用舊項，寫出一樣；其他種類照現行建新項（#480 不改）。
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
    """改過的陣列、行內表格：在舊項的複本上只動改過的部分（#480）；其餘回 None。

    清成空的陣列不借寫法（同 yaml 的 `_yaml_item`），舊陣列是空的也沒有寫法可借，都照預設寫。
    """
    if value and isinstance(value, list) and isinstance(old, Array) and old:
        return _relisted(value, old)
    if isinstance(value, dict) and isinstance(old, InlineTable):
        return _retabled(value, old)
    return None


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
    return array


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

    只有整個重建的那一支用到（`[[表格陣列]]`、`[表格]`；行內的陣列與行內表格沿用舊項，#480）。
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
