"""core/parse — T6 格式解析與原樣寫回.

`parse(text, fmt)` 把一份被管理的 config 解析成 `Parsed`；`dump(parsed)` 把它寫回
文字。核心保證：**未改動任何值時，dump 的輸出與 parse 的輸入逐位元組相同**
（T6、ADR-00000029）。

解析器由 `format` 欄位決定，**不由副檔名推斷**——`.yml`、`.param` 等變體不可靠（#8）。
yaml→ruamel.yaml、toml→tomlkit 用成熟的 lossless round-trip 函式庫（ADR-00000029），
document 即其 round-trip 物件；ruamel 重新寫出時有些寫法不照原文，所以 yaml 沒被改過時
dump 回原文（#400，見 `_dump_yaml`）。**json 與 ini 沒有保位元組的編輯器**（json 標準庫正規化；
configobj 補尾換行、去引號、壓 CRLF、吃尾隨空白，#217），故兩者**存原文**達到逐位元組往返，
只拿標準庫／configobj 驗語法與取值（`values()`）。改動一個值走 `set_value`（#17）：yaml／toml
直接改 round-trip 物件；json 與 ini 都原地文字替換——只換被改的那個值的原文（#17 的 D2、F9）。
`raw` 不解析，原文通過。需要走訪值（型別推斷）時一律經 `values()`。

核心層不做 I/O：`text` 由呼叫端讀好傳進來（CLAUDE.md 分層）。
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

import tomlkit
from configobj import ConfigObj, ConfigObjError
from tomlkit import TOMLDocument
from tomlkit.exceptions import TOMLKitError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq, merge_attrib
from ruamel.yaml.error import YAMLError
from ruamel.yaml.scalarstring import ScalarString
from ruamel.yaml.nodes import MappingNode, ScalarNode, SequenceNode
from ruamel.yaml.representer import RoundTripRepresenter

from config_manager.core.errors import (
    ParseError,
    SyntaxParse,
    UnknownPath,
    UnrepresentableValue,
    UnsupportedFormat,
)
from config_manager.core.ini_edit import ini_line_with, ini_rendered
from config_manager.core.key_spelling import refuse_same_spelled
from config_manager.core.toml_edit import toml_item
from config_manager.core.value_match import keep_double, keyed_like, matched_key, same, twins
from config_manager.core.yaml_copy import detached
from config_manager.core.yaml_constructor import LocatingConstructor, yaml12_values
from config_manager.core.yaml_merge import (
    carry_attributes,
    is_inherited,
    merged_keys,
    owned,
    put,
    refuse_missing_inherited,
)


@dataclass
class Parsed:
    """T6 的（資料，原樣資訊）。

    `document` 是格式專屬的 round-trip 物件（或 `raw`／json／ini 的原文字串）：dump 靠它重建
    原文，而型別判定（#9）、歧義值偵測（#10）也在它上面讀值與行號。`fmt` 記住是哪
    一種格式，dump 才知道用哪一支序列化器。

    不設 frozen：`set_value` 就地編輯它——yaml／toml 改的是可變的 round-trip 物件，json／ini
    存的是原文字串、改值後要換成新文字（#17）。

    `yaml_indent` 是 parse 時從原文量出的清單縮排風格 `(sequence, offset)`：ruamel 不記住每個
    檔案的清單縮排、dump 一律用引擎設定，所以要量出來、dump 時套回，改值後巢狀清單的縮排才不會
    被重排（#17）。沒有清單或非 yaml 為 None（用引擎預設）。

    `yaml_text` 是 parse 時的 yaml 原文：ruamel 把 `null` 與空白都讀成 None、寫回一律空白，
    `notes: null` 會變成 `notes:`（F9）。dump 時拿原文對出哪些空值原本寫成 `null`，照原寫法寫回
    （見 `_yaml_nulls`）；文件沒被改過時，dump 直接回這份原文（見 `_dump_yaml`，#400）。非 yaml 為
    空字串。
    """

    fmt: str
    document: object
    yaml_indent: tuple[int, int] | None = None
    yaml_text: str = ""


def parse(text: str, fmt: str) -> Parsed:
    """以 `fmt` 解析 `text`。解析不過時（`SyntaxParse`）順便看看其餘格式讀不讀得過：讀得過就把
    建議改成候選句——格式選錯該改的是格式選擇，不是檔案（第 7 批 F2）。"""
    try:
        return _parse_as(text, fmt)
    except SyntaxParse as error:
        candidates = other_formats_that_parse(text, fmt)
        if candidates:
            error.suggestion = f"內容也可解析為 {'、'.join(candidates)}，請確認是否應改選"
        raise


def other_formats_that_parse(text: str, fmt: str) -> tuple[str, ...]:
    """`fmt` 以外哪些格式解析得過**而且**頂層是對應表（依 json、toml、ini、yaml 的順序）。

    只是候選、不挑一個：toml 的 `key = value` 行也是合法的 ini，兩個都列。json 解析得過就不列
    yaml——JSON 是 YAML 的子集，列 yaml 只會誤導。不走 `parse`（它失敗時會再來問一次）。
    """
    found: list[str] = []
    for other in ("json", "toml", "ini", "yaml"):
        if other == fmt:
            continue
        try:
            parsed = _parse_as(text, other)
        except ParseError:
            continue
        if isinstance(values(parsed), Mapping):
            found.append(other)
    if "json" in found:
        found = [other for other in found if other != "yaml"]
    return tuple(found)


def _parse_as(text: str, fmt: str) -> Parsed:
    match fmt:
        case "raw":
            return Parsed(fmt="raw", document=text)
        case "yaml":
            return Parsed(
                fmt="yaml",
                document=_parse_yaml(text),
                yaml_indent=_yaml_indent_style(text),
                yaml_text=text,
            )
        case "toml":
            return Parsed(fmt="toml", document=_parse_toml(text))
        case "json":
            return Parsed(fmt="json", document=_parse_json(text))
        case "ini":
            return Parsed(fmt="ini", document=_parse_ini(text))
        case _:
            raise UnsupportedFormat(_unsupported(fmt))


# ── 語法錯誤怎麼說（第 7 批 F2）────────────────────────────────────────────────
# 解析器自己說得出原因（少逗號、縮排、沒冒號…），留原文；再依說法分類給一句中文建議。認不出的
# 說法用通用句。控制字元跳脫成 \xNN：解析器回顯壞掉那一行時，不讓它偽造換行。
_SUGGESTIONS: tuple[tuple[str, str, str], ...] = (
    ("json", "Expecting ',' delimiter", "前一個值後面少了逗號"),
    ("json", "Expecting property name enclosed in double quotes",
     "鍵名要用雙引號包起來（json 不接受單引號、沒有引號的鍵，也不接受尾隨逗號）"),
    ("json", "Expecting ':' delimiter", "鍵名後面少了冒號"),
    ("json", "Expecting value", "冒號或逗號後面少了值，或多了一個尾隨逗號"),
    ("json", "Unterminated string", "字串少了結尾的雙引號"),
    ("yaml", "mapping values are not allowed here",
     "這一行的縮排或冒號位置不對（常見：上一行的值後面多了冒號，或這一行縮排比上一行深）"),
    ("yaml", "could not find expected ':'", "這一行像是鍵卻沒有冒號"),
    ("yaml", "expected ',' or ']'", "流式清單沒有閉合，或少了逗號"),
    ("yaml", "expected ',' or '}'", "流式物件沒有閉合，或少了逗號"),
    ("yaml", "found character '\\t'", "不能用 Tab 縮排，改用空白"),
    ("yaml", "expected <block end>", "縮排不一致"),
    ("toml", "Unexpected character", "這一行不是 toml 的 key = value 或 [table] 寫法"),
    ("toml", "Empty key", "等號前沒有鍵名"),
    ("toml", "Empty table name", "方括號裡沒有表名"),
    ("ini", "Parse error in value", "值的寫法不對（引號沒閉合或多餘的引號）"),
    ("ini", "matched as neither section nor keyword", "這一行既不是 [section] 也不是 key = value"),
)


# 控制字元：C0（U+0000–U+001F）與 DEL（U+007F）。
_CONTROL_CHARS = frozenset(chr(code) for code in range(0x20)) | {"\x7f"}


def _escape_reason(reason: str) -> str:
    return "".join(f"\\x{ord(char):02x}" if char in _CONTROL_CHARS else char for char in reason)


def _syntax_error(fmt: str, reason: str, line: int | None) -> SyntaxParse:
    reason = _escape_reason(reason.strip())
    loc = f"（第 {line} 行）" if line is not None else ""
    suggestion = next(
        (hint for hint_fmt, said, hint in _SUGGESTIONS if hint_fmt == fmt and said in reason), ""
    )
    return SyntaxParse(f"{fmt} 語法錯誤，解析不下去{loc}：{reason}", line, reason, suggestion)


def dump(parsed: Parsed) -> str:
    match parsed.fmt:
        case "raw":
            return _as_text(parsed.document)
        case "yaml":
            return _dump_yaml(parsed.document, parsed.yaml_indent, parsed.yaml_text)
        case "toml":
            return _dump_toml(parsed.document)
        case "json" | "ini":
            # json／ini 都存原文（configobj／json 不保位元組），dump 回原文即逐位元組相同。
            return _as_text(parsed.document)
        case _:
            raise UnsupportedFormat(_unsupported(parsed.fmt))


# ── yaml：ruamel.yaml 的 round-trip 模式，明確 1.2 以避開 1.1 的布林值陷阱 ──


def _yaml(indent: tuple[int, int] | None = None) -> YAML:
    # typ='rt' 就是「明確指定 YAML 1.2」的方式（#8）：它保留註解、引號樣式、鍵順序、
    # 結構，且把 `yes`／`no`／`on` 這些 1.1 會當成布林的裸字保持為字串——1.1 的布林陷阱
    # 因此不成立。preserve_quotes 保住引號樣式。不設 `version`：一設它就會在輸出頂端印出
    # `%YAML 1.2` 指令，破壞逐位元組往返，而 rt 本身已經給了 1.2 的取值語意。
    engine = YAML(typ="rt")
    engine.preserve_quotes = True
    # 讀不成數字或日期的值（`0b_`、`2001-02-30`）丟帶位置的 YAMLError，不是裸 ValueError（#402）。
    engine.Constructor = LocatingConstructor
    if indent is not None:
        # dump 用：套回 parse 時從原文量出的清單縮排風格（見 _yaml_indent_style）。
        sequence, offset = indent
        engine.indent(mapping=2, sequence=sequence, offset=offset)
    return engine


def _parse_yaml(text: str) -> object:
    try:
        return _yaml().load(text)
    except YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark is not None else None
        problem = getattr(exc, "problem", None)
        context = getattr(exc, "context", None)
        # 只拿解析器那一句（problem＋context），不拿 str(exc)——那會回顯檔案內容的片段。
        reason = str(problem) if problem else str(exc).splitlines()[0]
        if context:
            reason = f"{reason}（{context}）"
        raise _syntax_error("yaml", reason, line) from exc


def _dump_yaml(document: object, indent: tuple[int, int] | None = None, text: str = "") -> str:
    """寫出 yaml；文件沒被改過時回 parse 時的原文（T6：未改動任何值時逐位元組相同）。

    ruamel 從文件重新寫出時，有些寫法不照原文（#400 量到：浮點的底線 `1_000.5` 寫成
    `01000.5`；開頭的 `---` 不見、流式對照表 `{ x: 1 }` 裡的空白與 `<< :` 被改、註解換位置）。
    所以照常寫出之後，再把原文重新讀一份、用同一套設定寫出：兩份一字不差，就是文件沒被改過
    （或改了也等於沒改），回原文。不一樣就是有改，照 ruamel 寫出的——改了值之後這些寫法怎麼
    寫回，不在 #400 的範圍；只有沒動過的時間戳照原文寫（#401，見 `_yaml_timestamps`；鍵見
    `_yaml_key_spellings`，#488，空值鍵同理，#508）。
    """
    fresh = _parse_yaml(text)
    written = _write_yaml(document, indent, text, fresh)
    if written == _write_yaml(fresh, indent, text, fresh):
        return text
    return written


def _write_yaml(
    document: object, indent: tuple[int, int] | None, text: str, fresh: object
) -> str:
    """`fresh` 是原文重新讀出的文件：拿來核對時間戳有沒有被改過（`_yaml_timestamps`）。"""
    engine = _yaml(indent)
    # 只換這一個引擎的 Representer（core/locate 等處各自建的 YAML() 不受影響）。
    engine.Representer = _SpellingKeepingRepresenter
    engine.representer.nulls = _yaml_nulls(text, document)
    engine.representer.timestamps = _yaml_timestamps(text, document, fresh)
    engine.representer.key_spellings = _yaml_key_spellings(text, document, fresh)
    buffer = io.StringIO()
    engine.dump(document, buffer)
    return buffer.getvalue()


# 清單縮排風格的偵測：找第一個緊接在「鍵:」之後的 `- ` 項目，量破折號相對該鍵的縮排。
_YAML_KEY_ONLY = re.compile(r"^(\s*)[^\s#-][^#]*:\s*(#.*)?$")
_YAML_DASH = re.compile(r"^(\s*)- ")


def _yaml_indent_style(text: str) -> tuple[int, int] | None:
    """從原文量出 ruamel 的 `(sequence, offset)`；沒有清單就回 None（引擎預設）。

    ruamel 不記住每個檔案的清單縮排，dump 一律用引擎設定——改值後巢狀清單會被重排成預設
    形狀（`    - 1` 變 `  - 1`）。先量再套，未改動的清單才逐位元組不動。只看第一組，一份
    config 通常只用一種風格。
    """
    key_indent: int | None = None
    for line in text.split("\n"):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        dash = _YAML_DASH.match(line)
        if dash is not None and key_indent is not None:
            offset = len(dash.group(1)) - key_indent
            return (offset + 2, offset) if offset >= 0 else None
        key = _YAML_KEY_ONLY.match(line)
        key_indent = len(key.group(1)) if key is not None else None
    return None


# ── yaml 空值的寫法（F9）：`null` 照寫 `null`、空白照寫空白 ──


def _yaml_nulls(text: str, document: object) -> frozenset[tuple[int, object]]:
    """原文寫成 `null`、現在仍是 None 的那幾項，回 `(id(容器), 鍵或索引)`。

    load 出來的值只剩 None，分不出原本寫 `null` 還是空白；組成（compose）階段的節點還留著原文，
    而 load 出來的容器記得每一項在原文的起始行列（ruamel 公開的 `lc`，set_value 改值不會動它）。
    兩邊用位置對起來就知道是哪幾個。整清單替換時沿用的舊元素、搬了屬性的容器帶著原本的位置（見
    `_yaml_item`），照樣認得；全新的元素沒有原文位置，照 ruamel 原樣寫。只在 dump
    時做：讀值的路徑（型別推斷、驗證）不必多付一次組成。只認裸字小寫 `null`：`~`、`Null` 等寫法
    不在 F9 範圍，照舊寫成空白。
    """
    if "null" not in text:  # 多數檔案沒有寫出來的 null：不必再組成一次
        return frozenset()
    written = {_at(node) for node in _plain_values(_yaml().compose(text)) if node.value == "null"}
    return frozenset(
        (id(container), key)
        for container, key, value in _yaml_items(document)
        if value is None and _start(container, key) in written
    )


# ── yaml 時間戳的寫法（#401）：沒動過的照原文寫 ──

_TIMESTAMP_TAG = "tag:yaml.org,2002:timestamp"
# 照原文寫的鍵的標籤（#488、#508）；tuple 逐一用 `==` 比，和下面比值的標籤同一種比法。
_KEPT_KEY_TAGS = (_TIMESTAMP_TAG, "tag:yaml.org,2002:null")
# 帶時刻的時間戳（日期之後接 `T`／`t` 或空白，再接時）：多數檔案沒有，不必再組成一次。
_YAML_DATETIME = re.compile(r"\d{4}-\d\d?-\d\d?(?:[Tt]|[ \t]+)\d")


def _yaml_timestamps(text: str, document: object, fresh: object) -> dict[tuple[int, object], str]:
    """沒動過的時間戳 → 原文的寫法，鍵是 `(id(容器), 鍵或索引)`。

    ruamel 寫時間戳一律用 isoformat、不照原文（#401 量到：`…t21:59:43.10-05:00` 寫成
    `…T21:59:43.100000-05:00`、`… 21:59:43.10 -5` 寫成 `… 21:59:43.100000-5`）。原文的寫法在組成
    階段的節點上；`fresh` 是原文重新讀出的文件，同一個起始行列上是原本的值（位置的對法同
    `_yaml_nulls`）。現在的值和它相同（`_same_moment`）就是沒動過，照原文寫；改過的（介面送來的是
    字串）、新的元素沒有對得上的原值，照 ruamel 寫。
    """
    if _YAML_DATETIME.search(text) is None:
        return {}
    written: dict[object, str] = {
        _at(node): node.value
        for node in _plain_values(_yaml().compose(text))
        if node.tag == _TIMESTAMP_TAG
    }
    original = {_start(container, key): value for container, key, value in _yaml_items(fresh)}
    return {
        (id(container), key): written[position]
        for container, key, value in _yaml_items(document)
        if isinstance(value, datetime)
        and (position := _start(container, key)) in written
        and _same_moment(value, original.get(position))
    }


def _yaml_key_spellings(
    text: str, document: object, fresh: object
) -> dict[tuple[int, object], str]:
    """沒動過的時間戳**鍵**與空值**鍵** → 原文的寫法（#488、#508；值那一半見 `_yaml_timestamps`，
    對法相同，位置用鍵的起始行列）。空值鍵讀進來只剩 None，`~`、`null` 的寫法只在原文。頁面沒有
    改鍵名的控制項；新鍵與換成複本的鍵沒有原文位置，照 ruamel 寫。"""
    kept = [
        (container, key)
        for container, key, _ in _yaml_items(document)
        if key is None or isinstance(key, datetime)
    ]
    if not kept:
        return {}
    written = {
        _at(node): node.value
        for node in _plain_keys(_yaml().compose(text))
        if node.tag in _KEPT_KEY_TAGS
    }
    original = {_key_start(container, key): key for container, key, _ in _yaml_items(fresh)}
    return {
        (id(container), key): written[position]
        for container, key in kept
        if (position := _key_start(container, key)) in written
        and position in original
        and (original[position] is None if key is None else _same_moment(key, original[position]))
    }


def _same_moment(value: datetime, old: object) -> bool:
    """種類、時刻、時區位移都相同。帶時區的 datetime 用 `==` 只比時刻（`-05:00` 與 `Z` 的同一刻
    也相等），位移要另外比。"""
    return isinstance(old, datetime) and same(value, old) and value.utcoffset() == old.utcoffset()


def _yaml_items(document: object) -> Iterator[tuple[Any, Any, object]]:
    """文件裡每個對照表、清單的每一項 `(容器, 鍵或索引, 值)`。"""
    stack: list[object] = [document]
    seen: set[int] = set()
    while stack:
        container = stack.pop()
        if not isinstance(container, (CommentedMap, CommentedSeq)) or id(container) in seen:
            continue
        seen.add(id(container))  # 錨點／別名會讓同一個容器出現不只一次
        keys = list(container) if isinstance(container, CommentedMap) else range(len(container))
        for key in keys:
            stack.append(container[key])
            yield container, key, container[key]


def _plain_values(root: Any) -> Iterator[Any]:
    """compose 出的節點樹裡，沒加引號的**值**純量節點。

    只收 mapping 的值與清單元素、不收鍵：寫成空白的值，`lc` 位置指向下一個記號（常是下一個鍵的
    開頭），鍵名剛好叫 `null` 時才不會被誤認成「這個空值寫了 null」。
    """
    stack: list[Any] = [root]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if node is None or id(node) in seen:  # 空文件 compose 回 None
            continue
        seen.add(id(node))
        if isinstance(node, MappingNode):
            stack.extend(value for _key, value in node.value)
        elif isinstance(node, SequenceNode):
            stack.extend(node.value)
        elif node.style is None:
            yield node


def _plain_keys(root: Any) -> Iterator[Any]:
    """compose 出的節點樹裡，沒加引號的**鍵**純量節點（#488；值見 `_plain_values`）。"""
    stack: list[Any] = [root]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if id(node) in seen or not isinstance(node, (MappingNode, SequenceNode)):
            continue
        seen.add(id(node))
        mapping = isinstance(node, MappingNode)
        pairs = node.value if mapping else [(None, item) for item in node.value]
        for key, value in pairs:
            stack.append(value)
            if isinstance(key, ScalarNode) and key.style is None:
                yield key


def _at(node: Any) -> tuple[int, int]:
    """節點在原文的起始行列，和 `_start` 讀到的同一種寫法。"""
    return node.start_mark.line, node.start_mark.column


def _start(container: CommentedMap | CommentedSeq, key: Any) -> object:
    """這一項在原文的起始行列；merge（`<<`）併進來的鍵在這個容器沒有自己的位置，回 None。"""
    try:
        if isinstance(container, CommentedMap):
            return container.lc.value(key)
        return container.lc.item(key)
    except KeyError:
        return None


def _key_start(container: object, key: object) -> object:
    """鍵在原文的起始行列；不是對照表的鍵、沒有原文位置（新鍵、換成複本的鍵）回 None。"""
    try:
        return container.lc.key(key) if isinstance(container, CommentedMap) else None
    except KeyError:
        return None


_MERGE_TAG = "tag:yaml.org,2002:merge"


class _SpellingKeepingRepresenter(RoundTripRepresenter):
    """把 `_yaml_nulls` 找出的空值寫成 `null`、`_yaml_timestamps` 找出的時間戳照原文寫，其餘照
    ruamel 原樣。

    ruamel 的 represent_none、represent_datetime 只拿到值、不知道自己是哪個容器的哪一項，只能一律
    寫空白、一律寫 isoformat；容器這一層才知道。所以讓 ruamel 照常建好節點，再把那幾個值節點的字
    改掉——版面邏輯不重寫。
    """

    # (id(容器), 鍵或索引)；_dump_yaml 每次 dump 前設定，那時容器都在 document 裡活著，id 不會撞。
    nulls: frozenset[tuple[int, object]] = frozenset()
    timestamps: Mapping[tuple[int, object], str] = {}  # 同上，值是原文的寫法
    key_spellings: Mapping[tuple[int, object], str] = {}  # 同上，時間戳鍵、空值鍵（#488、#508）

    def represent_mapping(self, tag: Any, mapping: Any, flow_style: Any = None) -> Any:
        node = super().represent_mapping(tag, mapping, flow_style)
        # 有 merge（`<<`）時 ruamel 只寫本地的鍵、另插一個 `<<`：去掉 `<<` 再與本地的鍵對齊。
        own = (
            [key for key, _ in mapping.non_merged_items()]
            if isinstance(mapping, CommentedMap)
            else list(mapping)
        )
        pairs = [(key, value) for key, value in node.value if key.tag != _MERGE_TAG]
        if len(pairs) == len(own):
            self._respell(mapping, own, [value for _key, value in pairs])
            for key, (key_node, _value) in zip(own, pairs, strict=True):
                spelled = self.key_spellings.get((id(mapping), key))
                if spelled is not None:
                    key_node.value = spelled
        return node


    def represent_sequence(self, tag: Any, sequence: Any, flow_style: Any = None) -> Any:
        node = super().represent_sequence(tag, sequence, flow_style)
        self._respell(sequence, range(len(sequence)), node.value)
        return node

    def _respell(self, container: Any, keys: Sequence[object], nodes: list[Any]) -> None:
        for key, value_node in zip(keys, nodes, strict=True):
            if (id(container), key) in self.nulls and container[key] is None:
                value_node.value = "null"
            elif (id(container), key) in self.timestamps:
                value_node.value = self.timestamps[(id(container), key)]


# ── toml：tomlkit 已在 T1 通過逐位元組往返（ADR-00000029）──


def _parse_toml(text: str) -> object:
    try:
        return tomlkit.parse(text)
    except TOMLKitError as exc:
        line = getattr(exc, "line", None)
        raise _syntax_error("toml", str(exc), line) from exc


def _dump_toml(document: object) -> str:
    return tomlkit.dumps(cast(TOMLDocument, document))


# ── json：沒有成熟的 lossless 編輯函式庫，存原文保逐位元組往返 ──
# 未改動時 dump 回原文即逐位元組相同；改值時只替換那個值的原文（`_json_with`，F9）。


def _parse_json(text: str) -> str:
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        # 欄位置另寫成「欄 N」：「（第」只能出現一次（行號那次），頁面與測試都靠它辨識行號。
        raise _syntax_error("json", f"{exc.msg}（欄 {exc.colno}）", exc.lineno) from exc
    return text


# ── ini：configobj，ADR-00000029 指名的 INI lossless 選項 ──
# 讀寫都走記憶體內的 bytes 緩衝，不碰檔案系統（核心層不做 I/O）。


def _parse_ini(text: str) -> str:
    """驗語法後**存原文**（比照 json）。

    configobj 是設定讀寫器、不是保位元組的編輯器：它 dump 時會補尾換行、去引號、把 CRLF
    壓成 LF、吃掉尾隨空白（#217）——值語意有保、位元組不同，違反「未改動時逐位元組相同」。
    所以只拿它當語法檢查器，document 存原文；未改動時 dump 回原文即逐位元組相同。改動一個值
    走 `_ini_with` 原地替換那一行（#17 的 D2）。
    """
    _ini_document(text)  # 只為驗語法；失敗丟具名 SyntaxParse
    return text


# `;` 開頭的整行註解。INI 沒有單一標準，但這是最常見的註解寫法（Windows 的 .ini、多數工具的
# 預設）；configobj 預設只認 `#`，遇到 `;` 開頭的行會當成語法錯誤。
_INI_SEMICOLON_COMMENT = re.compile(r"^([ \t]*);", re.MULTILINE)


def _ini_document(text: str) -> object:
    """把 ini 原文解析成 configobj 的結構（供驗語法與取值，非往返）。

    交給 configobj 之前，把 `;` 開頭的整行註解換成它認得的 `#`。**只換給解析器看的那一份**：
    `document` 存的仍是原文（`_parse_ini`），`;` 不會被改寫；一行換一行，行號不變。寫在值後面的
    `;` 不動——那可能是值的一部分（例如以分號分隔的清單）。

    不做 `%(name)s` 插值（F16，ADR-00000029）：這裡要的是字面值——型別推斷、欄位表顯示、改值後
    讀回比對，都要「寫進去什麼就讀回什麼」；插值開著時 `%(x)s` 會讀成另一個鍵的值。
    """
    readable = _INI_SEMICOLON_COMMENT.sub(r"\1#", text)
    try:
        payload = io.BytesIO(readable.encode("utf-8"))
        return ConfigObj(payload, encoding="utf-8", interpolation=False)
    except ConfigObjError as exc:
        line = getattr(exc, "line_number", None)
        raise _syntax_error("ini", str(exc), line or None) from exc


def values(parsed: Parsed) -> object:
    """回傳可供型別推斷／走訪的值結構（dict／list／純量）。

    yaml／toml 的 `document` 本身就是可走訪的 round-trip 結構；json／ini 的 `document` 是
    **原文字串**（為逐位元組往返而存，#217／ADR-00000029），需要值時在這裡再 parse 一次。
    raw 不解析，`document` 是原文字串、沒有結構化值（呼叫端不對 raw 做型別推斷）。
    yaml 照 1.2 讀：值位置的裸 `=`、`<<` 與 `!!str` 標的純量給字串（#473，`yaml12_values`）。
    """
    match parsed.fmt:
        case "json":
            return json.loads(cast(str, parsed.document))
        case "ini":
            return _ini_document(cast(str, parsed.document))
        case "yaml":
            return yaml12_values(parsed.document, parsed.yaml_text)
        case _:
            return parsed.document


# ── 改動一個值後原樣寫回（T6 第二列，#17）──────────────────────────────────
# 路徑文法與 core/inference 的欄位路徑一致：`.` 相接、鍵內字面的點寫成 `\.`；清單元素以
# `[索引]` 指定（inference 用無索引的 `[]` 表「元素型別」，編輯要指到哪一個）。

_SEGMENT = re.compile(r"^([^\[]*)((?:\[\d+\])*)$")
_INDEX = re.compile(r"\[(\d+)\]")
_INI_HEADER = re.compile(r"^\s*\[([^\]]+)\]")
_INI_MAX_DEPTH = 2  # ini 的路徑最多「區段.鍵」兩段


def set_value(parsed: Parsed, path: str, value: object) -> None:
    """把 `path` 指到的值改成 `value`，其餘原封不動；路徑找不到丟 `UnknownPath`。

    yaml／toml 直接改 round-trip 物件（ruamel／tomlkit 保註解、引號、順序；toml 的新項由
    `core/toml_edit` 建：沒改的沿用舊項，改過的陣列、行內表格只動改過的格與值，#480）。json
    原地替換那個值的原文，其餘逐位元組不動（F9）；
    ini 原地文字替換（configobj 寫回會毀格式，#217）——#17 的 D2。
    改 double 一定寫出小數點：Python float 序列化本就帶 `.0`（ADR-00000013）。yaml 改寫到同寫法的鍵
    （GET 只給得出其中一個）具名拒絕（`refuse_same_spelled`，#507）。
    """
    if parsed.fmt == "raw":
        raise UnsupportedFormat(
            f"raw 格式不解析、沒有結構，改不了路徑「{path}」指的值。"
            "下一步：以 yaml／json／toml／ini 之一納管，或整檔替換"
        )
    segments = _segments(path)
    match parsed.fmt:
        case "json":
            parsed.document = _json_with(cast(str, parsed.document), segments, value, path)
        case "ini":
            parsed.document = _ini_with(cast(str, parsed.document), segments, value, path)
        case "toml":
            _assign(parsed.document, segments, value, path, lambda new, old, _: toml_item(new, old))
        case _:
            refuse_same_spelled(parsed.document, segments, value, parsed.yaml_text)
            _assign(
                parsed.document,
                segments,
                value,
                path,
                lambda new, old, inherited: _yaml_item(new, old, path, inherited),
            )


def _segments(path: str) -> list[str | int]:
    r"""`a.b\.c[2].d` → ["a", "b.c", 2, "d"]。"""
    segments: list[str | int] = []
    for piece in re.split(r"(?<!\\)\.", path):
        match = _SEGMENT.match(piece)
        if match is None or (not match.group(1) and not match.group(2)):
            raise UnknownPath(
                f"路徑「{path}」的「{piece}」這一段寫法不合（鍵名後只能接 [索引]）。"
                "下一步：依「鍵.子鍵[索引]」的形式改寫，鍵內字面的點寫成 \\."
            )
        if match.group(1):
            segments.append(match.group(1).replace("\\.", "."))
        segments.extend(int(index) for index in _INDEX.findall(match.group(2)))
    return segments


def _child(node: Any, segment: object, path: str) -> Any:
    try:
        return node[segment]
    except (KeyError, IndexError, TypeError) as error:
        raise UnknownPath(
            f"路徑「{path}」在「{segment}」這一段找不到對應的值。"
            "下一步：對照這份 config 的實際結構修正路徑，或先確認該鍵存在"
        ) from error


# 沿路第一個只經 `<<` 繼承的值：（容器, 鍵, 往下剩的路徑）
_Owner = tuple[Any, object, list[str | int]]


def _assign(
    root: object,
    segments: list[str | int],
    value: object,
    path: str,
    make: Callable[[object, object, bool], object],
) -> None:
    """把 `segments` 指到的值換成 `make` 建的新值。`make` 收三個值：新值、舊值、舊值是不是只經
    `<<` 繼承來的。"""
    node: Any = root
    owner: _Owner | None = None  # 沿路第一個只經 `<<` 繼承的值
    for depth, segment in enumerate(segments[:-1]):
        key = matched_key(segment, node)  # 不是字串的鍵照 GET 給的寫法對（#488、#508）
        if owner is None and is_inherited(node, key):
            owner = (node, key, segments[depth + 1 :])
        node = _child(node, key, path)
    last = matched_key(segments[-1], node)
    old = _child(node, last, path)
    inherited = owner is not None or is_inherited(node, last)
    new = make(keep_double(value, old), old, inherited)
    # 只經 `<<` 繼承（或在這種值底下）、值沒變：不賦值，照舊經 `<<` 繼承，不多寫本地行（#474、#481）
    if new is old and inherited:
        return
    if owner is not None:
        _assign_own(owner, value, path, make)
        return
    put(node, last, new)


def _assign_own(
    owner: _Owner, value: object, path: str, make: Callable[[object, object, bool], object]
) -> None:
    """沿路的值只經 `<<` 繼承，就是 anchor 那一份：就地改會連帶改到來源與其他繼承者。改在這個物件
    自己的值複本上、寫成它的本地鍵（#481）；複本裡沒有 `<<`，往下不會再碰到繼承。"""
    holder, key, rest = owner
    own = detached(holder[key])
    _assign(own, rest, value, path, make)
    put(holder, key, own)


def _yaml_item(value: object, old: object, where: str, inherited: bool = False) -> object:
    """yaml 的新值：沒改的部分沿用舊節點，逐行不動（#46、F9）。

    介面改清單裡任何一處，送來的都是最外層的**整個**清單，而且是純 dict／list；寫法（一行的
    `[a, b]`、註解、引號、`1.0`）全記在舊節點身上，直接賦值就全丟了（U36：沒改的
    `ports: [8301]` 被拆成分行）。所以逐層比：值沒變就放回舊節點本身；變了的清單／對照表建新的
    round-trip 物件、搬舊節點的屬性（一行或分行、註解），裡面再逐項往下比。內容與順序照新值。
    `keep_double` 每一層都套，巢狀的 double 改成整數樣子也帶小數點。以 `<<` 繼承、值沒變的鍵不寫成
    本地一行，照舊經 `<<` 繼承（#474；單一路徑那一半在 `_assign`）。送回的物件少了只經 `<<` 繼承的鍵
    → 具名拒絕（#477）。`where` 是這一層的欄位路徑，只用在錯誤訊息。`inherited`：舊值只經 `<<`
    繼承來、留在 anchor 那裡，沒改的部分換成值複本，不和 anchor 共用（#481）；被換掉的這一層不帶
    它的註解，註解屬於 anchor 那一份（#482）。
    """
    if same(value, old):
        return old
    value = keep_double(value, old)
    if isinstance(value, dict) and isinstance(old, CommentedMap):
        value = keyed_like(value, old)  # 不是字串的鍵照 GET 給的寫法對到舊鍵（#488、#508）
        refuse_missing_inherited(value, old, where)  # 空物件也查：不然 `<<` 被拿掉（#477）
    # 清成空的不借寫法：空清單寫不成分行，帶著舊註解會寫出不合法的 yaml，照引擎預設寫 `[]`／`{}`。
    if value and isinstance(value, dict) and isinstance(old, CommentedMap):
        # 鍵照原本的順序：介面經 JS 物件送回，`"10"` 這類數字樣子的鍵會被排到前面，不能跟著它排。
        keys = [key for key in old if key in value] + [key for key in value if key not in old]
        merged = merged_keys(old)
        items = {
            key: _yaml_item(value[key], old[key], _key_path(where, key), inherited or key in merged)
            if key in old
            else value[key]
            for key in keys
        }
        # 以 `<<` 繼承、值沒變的鍵不寫成本地一行，照舊經 `<<` 繼承（#474）；沿用 anchor 的鍵物件
        # 也換成複本，日期這類鍵才不會寫成 `&id001`（#488）
        kept_map = CommentedMap(
            (owned(key, key, inherited or key in merged), owned(item, old.get(key), inherited))
            for key, item in items.items()
            if key not in merged or item is not old[key]
        )
        if merged:
            # 和 ruamel 讀檔時一樣經 add_yaml_merge 併進繼承來的鍵：讀得到、但不算本地鍵
            kept_map.add_yaml_merge(getattr(old, merge_attrib))
        # 對照表的註解以鍵為索引，搬過去就各歸各位；刪掉的鍵留下的註解不會被寫出。
        carry_attributes(old, kept_map, inherited)
        return kept_map
    if value and isinstance(value, list) and isinstance(old, CommentedSeq):
        matched = twins(value, old)
        kept_seq = CommentedSeq(
            item
            if twin is None
            else owned(
                _yaml_item(item, old[twin], f"{where}[{index}]", inherited), old[twin], inherited
            )
            for index, (item, twin) in enumerate(zip(value, matched, strict=True))
        )
        # 清單的註解與原文行列（lc）都以**位置**為索引，調序、增刪後要跟著元素走。memo 讓搬過來
        # 的是一份複本，重排的是複本，舊節點不動。
        carry_attributes(old, kept_seq, inherited, memo={})
        for table in (kept_seq.ca.items, kept_seq.lc.data or {}):
            moved = {index: table[twin] for index, twin in enumerate(matched) if twin in table}
            table.clear()
            table.update(moved)
        return kept_seq
    if isinstance(value, str) and isinstance(old, ScalarString):
        # 改過的字串沿用原本的引號（ruamel 對既有的鍵賦值也這麼做）：`'on'` 改成 `off` 若寫成
        # 裸字，用 YAML 1.1 讀的 ROS 會當成布林。
        return type(old)(value)
    return value


def _key_path(where: str, key: object) -> str:
    r"""`where` 底下鍵 `key` 的欄位路徑：鍵內字面的點寫成 `\.`（同 `_segments` 的文法）。"""
    escaped = str(key).replace(".", "\\.")
    return f"{where}.{escaped}"


# json 的原地替換（F9）：整份 json.dumps 重寫會把沒改的一行陣列拆成一項一行、把空白與跳脫
# 正規化——違反「未改動的行逐位元組不動」。所以沿路徑在原文裡找出那個值的起訖，只換那一段。
# 值在哪裡結束交給標準庫的 raw_decode（解完一個值就回報停在哪），字串跳脫、數字寫法不自己解。
_JSON = json.JSONDecoder()


def _json_with(text: str, segments: list[str | int], value: object, path: str) -> str:
    start, end = _json_skip(text, 0), len(text)
    for segment in segments:  # 至少一段（_segments 保證），起訖必被路徑指到的那個值覆寫
        start, end = _child(_json_members(text, start), segment, path)
    return text[:start] + _json_splice(text, start, end, value) + text[end:]


def _json_members(text: str, start: int) -> dict[str | int, tuple[int, int]]:
    """`text[start]` 起的那個值的直接成員：鍵（物件）或索引（陣列）→ 成員值原文的（起, 訖）。

    純量沒有成員、回空——路徑再往下就是找不到（`_child` 丟 UnknownPath，與 yaml／toml 同一句）。
    重複的鍵後者蓋前者：json.loads 也取後者，改到的才是 values() 看得到的那一個。原文已在 parse
    驗過語法，這裡不再檢查逗號、冒號。
    """
    members: dict[str | int, tuple[int, int]] = {}
    closing = {"{": "}", "[": "]"}.get(text[start])
    index = _json_skip(text, start + 1)
    while closing is not None and text[index] != closing:
        key: str | int = len(members)
        if closing == "}":
            key, index = _JSON.raw_decode(text, index)
            index = _json_skip(text, _json_skip(text, index) + 1)  # 跳過 `:`
        end = _JSON.raw_decode(text, index)[1]
        members[key] = (index, end)
        index = _json_skip(text, end)
        if text[index] == ",":
            index = _json_skip(text, index + 1)
    return members


def _json_splice(text: str, start: int, end: int, value: object) -> str:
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
        members = _json_members(text, start)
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
        pieces += [text[cursor:begin], _json_splice(text, begin, finish, new)]
        cursor = finish
    return "".join(pieces) + text[cursor:end]


def _json_relist(text: str, start: int, end: int, value: list[Any], old: list[Any]) -> str:
    """清單：新舊元素按值配對（與 yaml 同一套 `twins`），配到的從它自己的原文往下換——調序、
    刪一項又改另一項時，沒改的那一項連 `2.50`、跳脫都留著。沒配到的新元素照第一項的樣子寫（一行
    或分行），double 依整個清單的規則（有一項是 double 就把整數轉成小數）。

    元素之間的分隔照位置沿用原文（第 i 個縫用原本的第 i 個，不夠就用最後一個）；原本只有一項時，
    從 `[` 到第一項之間的空白看出是一行還是分行。
    """
    spans = list(_json_members(text, start).values())
    fresh = cast(list[Any], keep_double(value, old))
    pieces = [
        _json_dumps(fresh[index], text, _json_margin(text, *spans[0]))
        if twin is None
        else _json_splice(text, *spans[twin], value[index])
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


def _json_skip(text: str, index: int) -> int:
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


def _ini_with(text: str, segments: list[str | int], value: object, path: str) -> str:
    """原地替換：只改那一行 `鍵 = 值` 的值文字，區段／註解／其餘行逐位元組不動。

    值的寫法照 configobj 讀的規則（F16）：含 `#`、`,`、`;`、兩端空白、引號或空字串就加引號，
    清單寫成逗號分隔（#484）；被改的單一值原本加了引號時照原本的引號寫，新值含那種引號的字元
    才照這個規則換（#486），見 `core/ini_edit`；行內註解只認「空白後的 `#`」
    ——`a;b` 整個是值，不是 `a` 加註解；原本加了引號的值（清單的每一格也是）整個算值（引號裡的
    ` #` 不是註解）。寫完立刻用 configobj 讀回：這個鍵的值與型別、以及**其他所有鍵**都要和
    預期一樣，不一樣就丟 `UnrepresentableValue`、文件不變。
    """
    section, key = _ini_target(segments, path)
    plain, rendered = ini_rendered(value, path)
    lines = text.split("\n")
    current: str | None = None
    for index, line in enumerate(lines):
        header = _INI_HEADER.match(line)
        if header:
            current = header.group(1).strip()
        elif current == section and (
            edited := ini_line_with(line, key, plain, rendered)
        ) is not None:
            lines[index] = edited
            _ini_reads_back(text, "\n".join(lines), (section, key), plain, path)
            return "\n".join(lines)
    raise UnknownPath(
        f"路徑「{path}」在這份 ini 裡找不到對應的鍵。"
        "下一步：確認區段名與鍵名，或先在該區段加上這個鍵"
    )


def _ini_target(segments: list[str | int], path: str) -> tuple[str | None, str]:
    """ini 的路徑只能是「區段.鍵」或「鍵」→ (區段或 None, 鍵)。"""
    names = [segment for segment in segments if isinstance(segment, str)]
    if len(names) != len(segments) or not 0 < len(names) <= _INI_MAX_DEPTH:
        raise UnknownPath(
            f"ini 的路徑只能是「區段.鍵」或「鍵」，「{path}」不合。下一步：改成那兩種形式之一"
        )
    return (names[0] if len(names) == _INI_MAX_DEPTH else None), names[-1]


def _ini_reads_back(
    before: str, after: str, target: tuple[str | None, str], expected: str | list[str], path: str
) -> None:
    """寫完就讀回比對（F16 的防守線）：改的那個鍵要是 `expected`（字串；清單是每一格的字串）；
    其他鍵一個都不能變。不一樣就是「寫得出、讀不回」，丟 `UnrepresentableValue`，呼叫端不會把
    `after` 存下。
    """
    try:
        document = cast(Any, _ini_document(after)).dict()
    except SyntaxParse as error:
        raise UnrepresentableValue(
            f"「{path}」的新值寫進 ini 之後整份解析不了（{error}）。下一步：改用別的寫法或格式"
        ) from error
    wanted = cast(Any, _ini_document(before)).dict()
    section, key = target
    (wanted[section] if section is not None else wanted)[key] = expected
    if document != wanted:
        raise UnrepresentableValue(
            f"「{path}」的新值寫進 ini 之後讀回來不一樣（寫入「{expected}」）。"
            "下一步：避免 ini 讀取器會另解讀的寫法，或改用 yaml／toml 納管這份設定"
        )


def _unsupported(fmt: str) -> str:
    return (
        f"format「{fmt}」不是支援的格式；只接受 yaml／json／toml／ini／raw 五種。"
        "下一步：把清單檔該筆的 format 改成這五種之一"
    )


def _as_text(document: object) -> str:
    # raw／json 的 document 恆為原文字串（由 parse 建立）——cast 而非 isinstance 檢查，
    # 因為那個「不是字串」的情況只可能來自內部誤用，不是外部輸入（信任內部程式碼）。
    return cast(str, document)
