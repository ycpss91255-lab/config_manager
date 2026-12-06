"""core/key_spelling — 同一個 yaml 對照表裡，在 API 給的寫法相同的鍵（#507）.

`GET /api/configs/{uid}` 把值樹寫成 JSON，而 JSON 的鍵只能是字串：日期鍵 `2001-12-14` 與字串鍵
`'2001-12-14'`（整數 `1` 與 `'1'`、布林 `true` 與 `'true'` 同理）寫成同一個鍵，API 與欄位表只給
得出其中一個。這裡把它們找出來：GET 與納管附一則具名警告（`same_spelled_warnings`），會改寫那個
對照表的寫入具名拒絕、文件不動（`refuse_same_spelled`，不變式 2）。

`core/parse` 的 `set_value` 改 yaml 之前呼叫；`core/parse.py` 貼近 pylint 的 1000 行上限，所以
獨立成一個模組。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from pydantic import TypeAdapter
from pydantic_core import PydanticSerializationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq, TaggedScalar, merge_attrib
from ruamel.yaml.nodes import MappingNode, ScalarNode, SequenceNode

from config_manager.core.errors import SameSpelledKeys
from config_manager.core.problem import WARNING, Problem
from config_manager.core.value_match import api_spelling, matched_key, same

# GET 的值怎麼寫成 JSON：和 `core/value_match` 的 `_API_JSON` 同一個序列化器
# （`TypeAdapter(object)`，FastAPI 照執行時的型別寫出），算出來的鍵才和頁面拿到的相同。
_API_JSON: TypeAdapter[object] = TypeAdapter(object)

_TOP = "最上層"
_NEXT_STEP = (
    "在機器上的檔案裡把其中一個鍵改名、讓它們的寫法都不同，再用「將目標現況納入來源」收進來"
)

# 一組寫法相同的鍵：（對照表的欄位路徑, 對照表, 那幾個鍵）
_Alike = tuple[str, CommentedMap, list[Any]]


def key_spelling(key: object) -> str | None:
    """`key` 在 `GET /api/configs/{uid}` 的 JSON 裡寫成的字串；算不出來回 None。

    字串鍵就是它自己。帶標籤的鍵（`!!str 5`）GET 序列化不了（整份回 500），照 YAML 1.2 的讀法算
    （`api_spelling`，得 `5`）：#508 讓 GET 給得出它之後，它和 `5`、`'5'` 就是這裡說的情況，不必回頭
    改。其他（日期、時間戳、數字、布林、`~`）交給 GET 同一個序列化器直接寫成 JSON 文字、再讀回那個
    鍵；序列化不了的（複合鍵這類）回 None，不算進任何一組。
    """
    if isinstance(key, str):
        return key
    if isinstance(key, TaggedScalar):
        return api_spelling(key)
    try:
        written = _API_JSON.dump_json({key: None})
    except (PydanticSerializationError, TypeError, ValueError):
        return None
    return next((spelled for spelled in json.loads(written) if isinstance(spelled, str)), None)


def _alike_groups(mapping: CommentedMap) -> list[list[Any]]:
    """`mapping` 裡寫法相同的鍵，每組兩個以上。含經 `<<` 併進來的鍵：它們在 GET 裡和本地的鍵並列。
    鍵全是字串時一定互不相同（解析器不收重複的鍵），不必另外算。"""
    if all(isinstance(key, str) for key in mapping):
        return []
    groups: dict[str, list[Any]] = {}
    for key in mapping:
        spelled = key_spelling(key)
        if spelled is not None:
            groups.setdefault(spelled, []).append(key)
    return [keys for keys in groups.values() if len(keys) > 1]


def _key_path(where: str, key: object) -> str:
    r"""`where` 底下鍵 `key` 的欄位路徑，和欄位表同一套文法：`.` 相接、鍵裡的點寫成 `\.`；鍵不是
    字串時用它在 GET 的寫法。"""
    segment = (key_spelling(key) or str(key)).replace(".", "\\.")
    return f"{where}.{segment}" if where else segment


def _index_path(where: str, index: object) -> str:
    return f"{where}[{index}]"


def _alike_under(root: object, where: str) -> Iterator[_Alike]:
    """`root` 與它底下每個有同寫法鍵的對照表，照原文順序；錨點共用的對照表只走第一次。"""
    stack: list[tuple[str, object]] = [(where, root)]
    seen: set[int] = set()
    while stack:
        path, node = stack.pop()
        if not isinstance(node, (CommentedMap, CommentedSeq)) or id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, CommentedMap):
            yield from ((path, node, keys) for keys in _alike_groups(node))
            children = [(_key_path(path, key), item) for key, item in node.items()]
        else:
            children = [(_index_path(path, index), item) for index, item in enumerate(node)]
        stack.extend(reversed(children))


def same_spelled_warnings(document: object, text: str) -> list[Problem]:
    """文件裡每一組同寫法的鍵一則警告：指名對照表的路徑、每個鍵的原文寫法與行號、下一步。

    `document` 是 `parse` 出來的文件、`text` 是它的原文；不是 yaml 的文件沒有 `CommentedMap`，
    回空的。
    """
    found = list(_alike_under(document, ""))
    if not found:
        return []
    spelled_at = _key_texts(text)
    problems: list[Problem] = []
    for where, mapping, keys in found:
        listed = _listed(mapping, keys, spelled_at)
        tail = "改這幾個鍵的寫入會被拒絕" if not where else "改寫這個對照表的寫入會被拒絕"
        problems.append(
            Problem(
                listed[0][0],
                f"{_described(where, keys, listed)}。API 與欄位表只給得出其中一個，{tail}",
                _NEXT_STEP,
                severity=WARNING,
                lines=tuple(line for line, _ in listed if line is not None),
                path=where or None,
            )
        )
    return problems


def refuse_same_spelled(
    document: object, segments: list[str | int], value: object, text: str
) -> None:
    """`set_value` 照 `segments` 把值換成 `value` 會改寫有同寫法鍵的對照表 → `SameSpelledKeys`。

    兩種都算改寫：路徑沿途被拿來取值的對照表（含最後一段所在的那一個）有同寫法的鍵；路徑指到的舊值
    底下有這種對照表、而送來的值和舊值不同（整個物件、整份清單送回，或清單刪掉含它的元素）。GET
    給的形狀永遠少一個鍵，所以照 GET 送回的值一定不同。例外是最上層的對照表：只擋第一段是那幾個鍵
    的路徑，其他最上層的鍵照常改——擋了它們等於整份 config 不能改（§7.1 原則 5，協調工作階段定）。
    路徑在中途指不到值就不管，交給 `set_value` 照舊丟 `UnknownPath`。
    """
    node: Any = document
    where = ""
    for depth, segment in enumerate(segments):
        key = matched_key(segment, node)
        keys = _in_the_way(node, key, depth)
        if keys is not None:
            raise _refusal((where, node, keys), text)
        step = _key_path if isinstance(node, CommentedMap) else _index_path
        try:
            node = node[key]
        except (KeyError, IndexError, TypeError):
            return
        where = step(where, key)
    alike = next(_alike_under(node, where), None)
    if alike is not None and not same(value, node):
        raise _refusal(alike, text)


def _in_the_way(node: object, key: object, depth: int) -> list[Any] | None:
    """路徑經過 `node` 取 `key` 時擋路的那一組同寫法的鍵；最上層（`depth` 0）只在 `key` 是其中
    之一時擋。"""
    if not isinstance(node, CommentedMap):
        return None
    return next((keys for keys in _alike_groups(node) if depth or key in keys), None)


def _refusal(alike: _Alike, text: str) -> SameSpelledKeys:
    where, mapping, keys = alike
    listed = _listed(mapping, keys, _key_texts(text))
    return SameSpelledKeys(
        f"{_described(where, keys, listed)}。API 與欄位表只給得出其中一個，照送來的寫可能改到"
        f"看不到的那一個或悄悄丟掉它，所以沒有改。下一步：{_NEXT_STEP}"
    )


def _described(where: str, keys: list[Any], listed: list[tuple[int | None, str]]) -> str:
    spelled = key_spelling(keys[0])
    each = "、".join(said for _, said in listed)
    named = f"「{where or _TOP}」裡有 {len(keys)} 個鍵在 API 給的寫法相同"
    return f"{named}（都是「{spelled}」）：{each}"


def _listed(
    mapping: CommentedMap, keys: list[Any], spelled_at: dict[tuple[int, int], str]
) -> list[tuple[int | None, str]]:
    """每個鍵的（行號, 「第 N 行的 <原文寫法>」），照行號排；行號給不出的排最後。"""
    listed: list[tuple[int | None, str]] = []
    for key in keys:
        position, inherited = _key_position(mapping, key)
        written = spelled_at.get(position) if position is not None else None
        spelled = written or key_spelling(key) or str(key)
        line = None if position is None else position[0] + 1
        at = "行號不明" if line is None else f"第 {line} 行"
        listed.append((line, f"{at}的 {spelled}{'（經 << 繼承）' if inherited else ''}"))
    return sorted(listed, key=lambda item: (item[0] is None, item[0] or 0))


def _key_position(mapping: CommentedMap, key: object) -> tuple[tuple[int, int] | None, bool]:
    """鍵在原文的（行, 列）（0 起算），與它是不是只經 `<<` 繼承來的：繼承的鍵在這個對照表沒有自己
    的位置，到 merge 的來源找。"""
    try:
        found = mapping.lc.key(key)
    except KeyError:
        found = None
    if found is not None:
        return (found[0], found[1]), False
    for source in _merge_sources(mapping):
        position, _ = _key_position(source, key)
        if position is not None:
            return position, True
    return None, False


def _merge_sources(mapping: CommentedMap) -> list[CommentedMap]:
    """`<<` 併進來的那幾個對照表。ruamel 0.17 存成（位置, 對照表），CI 的 0.19.1 直接存對照表
    （#507 FULL 那一輪量到：當成配對解包會丟 ValueError），兩種都認。"""
    sources = getattr(mapping, merge_attrib, [])
    return [item[1] if isinstance(item, tuple) else item for item in sources]


def _key_texts(text: str) -> dict[tuple[int, int], str]:
    """原文裡每個純量鍵的（行, 列）→ 原文那一段（加引號的連引號）；位置和 `lc.key` 同一種寫法。"""
    found: dict[tuple[int, int], str] = {}
    for key in _key_nodes(YAML(typ="rt").compose(text)):
        start, end = key.start_mark, key.end_mark
        found[(start.line, start.column)] = text[start.index : end.index]
    return found


def _key_nodes(root: Any) -> Iterator[Any]:
    """compose 出的節點樹裡每個純量鍵；別名指回的同一個節點只走一次。"""
    pending: list[Any] = [root]
    visited: set[int] = set()
    while pending:
        node = pending.pop()
        if id(node) in visited:
            continue
        visited.add(id(node))
        if isinstance(node, SequenceNode):
            pending.extend(node.value)
        elif isinstance(node, MappingNode):
            pending.extend(item for _, item in node.value)
            yield from (key for key, _ in node.value if isinstance(key, ScalarNode))
