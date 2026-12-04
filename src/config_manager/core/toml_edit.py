"""core/toml_edit — `set_value` 改 TOML 的值時，新值怎麼建、沿用舊項的哪些寫法（T6）。

tomlkit 賦值會重建項目，丟掉行內註解與縮排；這裡把舊項的 trivia 搬到新項，並把新值裡沒改的日期類
換回照原文寫的項（#475）。從 `core/parse.py` 原樣搬出來（#480），因為那支已經貼近 pylint 的 1000 行
上限。
"""

from __future__ import annotations

from datetime import date, time

import tomlkit
from tomlkit.items import Item

from config_manager.core.value_match import same, twins


def toml_item(value: object, old: object) -> object:
    """tomlkit 賦值會重建項目、丟掉行內註解與縮排；把舊項的 trivia 搬到新項才保得住。"""
    item = tomlkit.item(_toml_dates_kept(value, old))
    if isinstance(old, Item):
        item.trivia.indent = old.trivia.indent
        item.trivia.comment_ws = old.trivia.comment_ws
        item.trivia.comment = old.trivia.comment
        item.trivia.trail = old.trivia.trail
    return item


def _toml_dates_kept(value: object, old: object) -> object:
    """新值裡沒改的日期類換回照原文寫的項（#475）：送來的是 API 給的字串，直接重建就寫成了字串。

    換成的是用舊項的原文重新讀出的新項（`tomlkit.value`），不是舊項本身：舊項帶著它在原本位置的
    空白——`l = [{ d = 1979-05-27 , n = 1 }]` 只改 n，沿用舊項寫成 `d = 1979-05-27 `（多一個結尾
    空白），新項不會（#475 的突變紀錄量到）。和 yaml 的 `_unshared` 同一個原則：不沿用屬於別處位置的
    物件。清單照 `twins` 配對（調序後也跟著元素走）、對照表逐鍵往下。只換日期類：其他沒改的純量
    （`0x1F`、單引號字串）與陣列本身怎麼重建照現行，那是 #480 的範圍。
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
