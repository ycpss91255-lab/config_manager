"""core/yaml_merge — yaml 的 merge（`<<`）繼承：哪些鍵只經繼承、少了繼承鍵的拒絕、沿用值的複本、
繼承來的舊值換掉時不帶註解、只經繼承的鍵寫成本地時換成鍵的複本.

`core/parse` 的 `set_value` 改 yaml 的值時用（`_assign`、`_yaml_item`），行為由 T6 的規格觀察。從
`core/parse` 原樣搬出（#482）：`core/parse.py` 貼近 pylint 的 1000 行上限，這一帶接著還要改。
"""

from __future__ import annotations

from typing import Any

from ruamel.yaml.comments import Comment, CommentedMap, CommentedSeq

from config_manager.core.errors import MissingInheritedKey
from config_manager.core.yaml_copy import detached


def is_inherited(node: object, key: object) -> bool:
    """`node[key]` 只經 `<<` 繼承：鍵不是 `node` 自己寫出的（#474、#481）。"""
    return isinstance(node, CommentedMap) and key in merged_keys(node)


def owned(item: object, old: object, inherited: bool) -> object:
    """沿用的舊值屬於 anchor（`inherited`）時換成值複本：同一個物件出現兩次，ruamel 寫成
    `&id001`／`*id001`，連 anchor 那幾行都改了（#481）。"""
    return detached(item) if inherited and item is old else item


def put(node: Any, key: object, value: object) -> None:
    """`node[key] = value`。鍵只經 `<<` 繼承時，鍵物件是 anchor 那一份：日期這類會被 ruamel 加別名
    的鍵照原物件放（相等的鍵賦值會留下原本的鍵物件），會寫成 `&id001`／`*id001`、改到 anchor 那幾
    行；所以先拿掉那一格，再放回鍵的複本（#488）。"""
    own = detached(key)
    if own is not key and is_inherited(node, key):
        del node[key]
        key = own
    node[key] = value


def merged_keys(node: CommentedMap) -> set[object]:
    """以 `<<` 繼承來、不是這個對照表自己寫出的鍵（#474）。"""
    own = {key for key, _ in node.non_merged_items()}
    return {key for key in node if key not in own}


def refuse_missing_inherited(value: dict[Any, Any], old: CommentedMap, where: str) -> None:
    """送回的物件少了只經 `<<` 繼承的鍵 → 具名拒絕，文件不動（#477）。

    照寫的話少的鍵照舊經 `<<` 繼承、讀回仍在，和送出的不同；要照送出的寫，得切斷這個物件的繼承
    或改 anchor（連帶改到其他繼承者），分不出要哪一個，不猜（不變式 2）。本來就寫在這個物件裡的
    鍵少了，照現行刪掉那一行，不在這裡。
    """
    merged = merged_keys(old)
    missing = "、".join(f"「{key}」" for key in old if key in merged and key not in value)
    if missing:
        raise MissingInheritedKey(
            f"「{where}」送回的物件少了只經 merge（<<）繼承的鍵{missing}，照寫的話讀回還會有；"
            "要照送出的寫，得切斷這個物件的繼承或改 anchor（會連帶改到其他繼承者），"
            f"分不出是哪一個，所以沒有改。下一步：送回時帶上{missing}、值照舊；要改值就送新的值"
            "（寫成這個物件自己的一行），要所有繼承者一起改就改 anchor 那一份"
        )


def carry_attributes(
    old: CommentedMap | CommentedSeq,
    new: CommentedMap | CommentedSeq,
    inherited: bool,
    memo: dict[int, Any] | None = None,
) -> None:
    """新節點照舊節點的屬性寫（ruamel 的 `copy_attributes`：一行或分行、註解、原文行列等）；舊值只經
    `<<` 繼承（`inherited`）時不帶註解：註解屬於 anchor 那一份，搬過來就寫兩次（#482）。

    拿掉的是新節點身上的註解屬性，不清註解物件本身：沒給 `memo` 時兩邊共用同一個，清了連 anchor
    那一份也沒了。其他屬性照搬：一行寫法照舊，原文行列讓沒改的時間戳照原文寫（`_yaml_timestamps`
    靠位置）。
    """
    old.copy_attributes(new, memo=memo)
    if inherited and hasattr(new, Comment.attrib):
        delattr(new, Comment.attrib)
