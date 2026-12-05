"""core/yaml_copy — yaml 的值複本：只複製值，不和原來那一份共用任何物件（#481）。

物件以 `<<: *b` 繼承 anchor 的值，在繼承者那裡改它裡面的一格時，要改的是繼承者自己的一份：
anchor 那一份就地改，會連帶改到來源與其他繼承者（需求檔 §5.2「僅改動使用者實際修改的部分」）。
自己的一份只複製值（協調工作階段 2026-12-03 依 §5.2 定的）：註解屬於原來那一份，不帶；也不能和
原來那一份共用物件——ruamel 遇到同一個物件出現兩次，會寫成 `&id001`／`*id001`，連 anchor 那幾行
都改了。

獨立成一支模組，是因為 `core/parse.py` 已經貼近 pylint 的 1000 行上限。
"""

from __future__ import annotations

import copy
from datetime import date

from ruamel.yaml.comments import CommentedMap, CommentedSeq, TaggedScalar


def detached(node: object) -> object:
    """`node` 的值複本：對照表、清單逐層新建，`<<` 併進來的鍵寫成本地的；一行或分行照舊，註解、
    anchor 與原文行列不帶。字串、數字、布林沿用原物件（ruamel 不替它們加別名，引號照舊）；日期類與
    帶標籤的純量會被加別名，換成等值的新物件，ruamel 記寫法的屬性（時間戳的 `_yaml`、標籤）一起帶。
    """
    if isinstance(node, (date, TaggedScalar)):
        twin = copy.copy(node)
        if hasattr(node, "__dict__"):
            vars(twin).update(vars(node))
        return twin
    if isinstance(node, CommentedMap):
        # 鍵也複製：日期這類鍵和原來那一份共用，ruamel 一樣寫成 `&id001`（#488）
        copied: CommentedMap | CommentedSeq = type(node)(
            (detached(key), detached(item)) for key, item in node.items()
        )
    elif isinstance(node, CommentedSeq):
        copied = type(node)(detached(item) for item in node)
    else:
        return node
    if node.fa.flow_style():
        copied.fa.set_flow_style()
    return copied
