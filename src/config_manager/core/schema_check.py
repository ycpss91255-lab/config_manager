"""core/schema_check — T3 第 2 層：依 schema 檢查解析後的資料（#39）。硬擋。

JSON Schema 描述的是**解析後的資料結構**，所以同一份 schema 驗 yaml／toml／json／ini 的等價
內容，結果一致（設計 §3.4）。檢查交給 `jsonschema`（不重寫、也不測它的驗證邏輯，T3「不測」）；
這裡做的是把它的每個錯誤轉成 `Problem`：**欄位路徑**（介面據此標示那一列）、**行號**（由
`core/locate` 從原文找）、中文的原因與**修正建議**。

**整數比 JSON Schema 的預設嚴**：標準把 `3.0` 當整數，這裡不當。ROS 區分 `1` 與 `1.0`，整數
參數寫成浮點會讓 node 啟動失敗——那正是這一層要擋的型別錯誤（T12 的同一條理由）。反過來
`number` 仍收整數（標準語意）。

核心層不做 I/O：原文與 schema 都由呼叫端傳進來；schema 檔的讀取與合法性在 `io/schema`。
"""

from __future__ import annotations

import difflib
import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, cast
from urllib.parse import urldefrag, urljoin

from jsonschema import Draft202012Validator, validators
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012, Schema, SchemaRegistry

from config_manager.core.errors import SchemaInvalid
from config_manager.core.locate import Parts, locator
from config_manager.core.parse import parse, values
from config_manager.core.problem import Problem

# 一個錯誤轉出來的（欄位路徑, 原因, 建議）；一個 jsonschema 錯誤可能對應好幾個欄位。
_Found = tuple[Parts, str, str]


def _is_integer(_checker: object, value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _exact(number: int | float) -> Fraction | None:
    """數的十進位精確值，無限大與 NaN 回 None。

    整數照原值；浮點數照讀進來的數的最短十進位寫法：
    `0.07` 就是 7/100，不是它的二進位近似。
    用 `float.__repr__` 不用 `repr`：toml、yaml 讀進來的數是 float 的子類別
    （tomlkit `Float`、ruamel `ScalarFloat`），不讓子類別自己的寫法混進來。
    精度照解析後的數，不照原文（#527）。
    """
    if isinstance(number, int):
        return Fraction(number)
    if not math.isfinite(number):
        return None
    return Fraction(float.__repr__(number))


def _multiple_of(
    validator: Any, step: int | float, instance: object, _schema: object
) -> Iterator[ValidationError]:
    """`multipleOf` 照十進位精確判斷（#527）。

    jsonschema 內建的判法對小數倍數用浮點除法：
    - `0.07 / 0.01` 是 `7.000000000000001`，真的是倍數的值被擋；
    - 商在 2^52 以上時浮點商一定是整數，照十進位不是倍數的反而放行；
    - 超過浮點上限的整數丟 `OverflowError`。
    這裡兩邊都換成十進位精確的分數再求餘數，大整數不經浮點。
    不用 `Decimal`：預設精度下商超過 28 位會丟例外。
    無限大與 NaN 判不了，落向安全、判成不是倍數（不變式 4）。
    訊息和 jsonschema 的逐字相同。
    """
    if not validator.is_type(instance, "number"):  # 布林不算數字（jsonschema 的 is_number）
        return
    value, unit = _exact(cast(int | float, instance)), _exact(step)
    if value is None or unit is None or value % unit != 0:
        yield ValidationError(f"{instance!r} is not a multiple of {step}")


_Validator = validators.extend(  # type: ignore[no-untyped-call]  # stub 沒標這個函式
    Draft202012Validator,
    validators={"multipleOf": _multiple_of},
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("integer", _is_integer),
)


def ensure_valid_schema(schema: object) -> None:
    """`schema` 不是一份合法的 JSON Schema 就丟 `SchemaInvalid`。

    壞掉的 schema 不能拿來驗——驗出「沒問題」會是假的（不變式 4：無法判定時落向安全）。
    """
    try:
        _Validator.check_schema(schema)
    except SchemaError as error:
        where = "／".join(str(part) for part in error.absolute_path) or "頂層"
        reason = f"{where}：{error.message}"
        raise SchemaInvalid(
            f"schema 本身不合法（{reason}）。"
            "下一步：請開發者依訊息修正 schema 檔，修好之前這份 config 不能修改",
            reason,
        ) from error
    _refuse_outside_refs(schema)
    _refuse_nowhere_refs(schema)
    _refuse_ref_loops(schema)


# ── 參照（`$ref`／`$dynamicRef`，#525）──────────────────────────────
# 驗證時能用的只有傳進來的那一份 schema：核心層不連網、不讀檔
# （需求檔 §3.3.5、N-4），schema 也要跟著設定庫退版（§2.2）。所以解析後
# 不屬於同一份文件的參照，在 schema 檢查時就擋，不等到驗證時才去抓
# （不變式 2）。界線看解析後的 URI、不看寫法：同一份文件指的是根與
# 嵌入的 `$id`。
#
# 只沿著 2020-12 放子 schema 的位置往下走，和 referencing 的 DRAFT202012
# 同一組關鍵字（jsonschema 用它解析參照）；base URI 跟著 `$id` 換，參照
# 的解析也照它的寫法。`const`、`default` 這類資料位置，以及 `properties`
# 底下的欄位名字，都不是參照。

_ONE_SCHEMA = frozenset({
    "additionalProperties", "contains", "contentSchema", "else", "if", "items", "not",
    "propertyNames", "then", "unevaluatedItems", "unevaluatedProperties",
})
_SCHEMA_LIST = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_SCHEMA_MAP = frozenset({
    "$defs", "definitions", "dependentSchemas", "patternProperties", "properties",
})
_REF_KEYWORDS = ("$ref", "$dynamicRef")

_Where = tuple[str | int, ...]


@dataclass(frozen=True)
class SchemaRef:
    """schema 裡的一個參照：位置、原本的寫法、解析後指向的文件（不含片段）。"""

    where: _Where
    value: str
    document: str


@dataclass(frozen=True)
class SchemaRefs:
    """一份 schema 裡的全部參照，以及這份文件自己的資源。

    資源是根與每個嵌入的 `$id`，都是解析後的 URI。
    """

    documents: frozenset[str]
    refs: tuple[SchemaRef, ...]

    @classmethod
    def of(cls, schema: object) -> SchemaRefs:
        documents: set[str] = set()
        refs: list[SchemaRef] = []
        pending: list[tuple[object, str, _Where]] = [(schema, "", ())]
        while pending:
            node, base, where = pending.pop()
            if not isinstance(node, Mapping):
                continue
            own = node.get("$id")
            if isinstance(own, str):
                base = urljoin(base, own.rstrip("#"))
            documents.add(base)
            refs += [
                SchemaRef((*where, keyword), node[keyword], _document_of(base, node[keyword]))
                for keyword in _REF_KEYWORDS
                if isinstance(node.get(keyword), str)
            ]
            pending += [(child, base, (*where, *key)) for key, child in _subschemas(node)]
        return cls(frozenset(documents), tuple(sorted(refs, key=lambda ref: str(ref.where))))

    def outside(self) -> list[SchemaRef]:
        """解析後不屬於這份文件的參照——要抓別的東西才解得到。"""
        return [ref for ref in self.refs if ref.document not in self.documents]


def _document_of(base: str, ref: str) -> str:
    if ref.startswith("#"):
        return base
    return urldefrag(urljoin(base, ref)).url


def _subschemas(node: Mapping[str, object]) -> list[tuple[_Where, object]]:
    found: list[tuple[_Where, object]] = []
    for key, value in node.items():
        if key in _ONE_SCHEMA:
            found.append(((key,), value))
        elif key in _SCHEMA_LIST and isinstance(value, list):
            found += [((key, index), child) for index, child in enumerate(value)]
        elif key in _SCHEMA_MAP and isinstance(value, Mapping):
            found += [((key, str(name)), child) for name, child in value.items()]
    return found


def _refuse_outside_refs(schema: object) -> None:
    outside = SchemaRefs.of(schema).outside()
    if not outside:
        return
    named = "、".join(
        "／".join(str(part) for part in ref.where)
        + f"「{ref.value}」"
        + ("" if ref.document == ref.value else f"（解析後是 {ref.document}）")
        for ref in outside
    )
    reason = (
        f"{named} 指向這份 schema 以外；"
        "驗證時不連網、不讀檔，只用這一份 schema。"
        "要用就把被參照的內容放進同一份 schema 的 $defs，"
        "改成「#/$defs/<名字>」的參照"
    )
    raise SchemaInvalid(
        f"schema 本身不能用（{reason}）。"
        f"下一步：把 {outside[0].value} 的內容"
        "放進同一份 schema 的 $defs，改用 #/$defs/ 開頭的參照",
        reason,
    )


# ── 指不到的內部參照（#526）──────────────────────────────────────
# 屬於同一份文件、卻指不到任何地方的參照，是壞的 schema（不變式 2）：在 schema 檢查時就說出
# 是哪一個，不等驗證時才從 jsonschema 冒出參照錯誤變成裸 500。沒有被任何欄位用到的也擋。
#
# 用 referencing 解析——jsonschema 驗證時就是用它解析參照，查的結果和驗證時一致（跳脫、嵌入的
# `$id`、錨點與 `$dynamicAnchor` 都同一套）。它預設的取用只會丟 `NoSuchResource`，不連網、不讀檔；
# 外部參照在這之前已經被 `_refuse_outside_refs` 擋下。只解這一層、不追著參照往下走：只有
# `$ref` 的互指迴圈指得到，由下一段擋（#528）。指標走進陣列或字串時它丟 `ValueError`，走進數字、
# 布林或 null 時丟 `TypeError`，都不是參照錯誤，一樣算指不到。


def _refuse_nowhere_refs(schema: object) -> None:
    refs = SchemaRefs.of(schema)
    inside = [ref for ref in refs.refs if ref.document in refs.documents]
    if not inside:
        return
    root = DRAFT202012.create_resource(cast(Schema, schema))
    registry: SchemaRegistry = Registry()
    resolver = registry.resolver_with_root(root)
    nowhere: list[SchemaRef] = []
    for ref in inside:
        try:
            resolver.lookup(f"{ref.document}#{urldefrag(ref.value).fragment}")
        except (Unresolvable, ValueError, TypeError):
            nowhere.append(ref)
    if not nowhere:
        return
    named = "、".join(
        "／".join(str(part) for part in ref.where) + f"「{ref.value}」" for ref in nowhere
    )
    reason = (
        f"{named} 在這份 schema 裡指不到；"
        "把它指的地方補進這份 schema，或刪掉這個參照"
    )
    raise SchemaInvalid(
        f"schema 本身不能用（{reason}）。"
        f"下一步：補上 {nowhere[0].value} 指的地方，或刪掉這個參照",
        reason,
    )


# ── 在同一個值上繞成迴圈的參照（#528）────────────────────────────────
# 驗證時 `$ref`／`$dynamicRef` 拿同一個值去驗指到的 schema（jsonschema 的 `_validate_reference`：
# `lookup` 之後 `descend` 同一個 instance）；`allOf`／`anyOf`／`oneOf`／`not`、
# `if`／`then`／`else`、`dependentSchemas` 也是。一路都停在同一個值上又繞回來，驗證就停不下來，
# 最後是 `RecursionError` 變成裸 500。這是 schema 本身的錯（不變式 2）：在 schema 檢查時就說出
# 迴圈上的參照。
#
# 做法：每個子 schema 是一個點，停在同一個值上的那幾種關鍵字是邊，找有向迴圈（強連通分量）。
# 往下一層的（`properties`、`items`、`contains` 等）不是邊：至少經過一步往下一層的遞迴，資料
# 有多深就走多深，是合法的樹狀結構，照收。不看迴圈上的 schema 有沒有別的關鍵字；`$defs` 裡沒被
# 用到的也擋。參照照 jsonschema 驗證時的方式解析（同一個 referencing、`in_subresource` 換 base）；
# 參照指進 `const` 這類資料位置時，驗證會把它當 schema，所以也補成點。迴圈的找法不遞迴，不會自己
# 撞上 `RecursionError`。

_IN_PLACE_ONE = frozenset({"not", "if", "then", "else"})
_IN_PLACE_LIST = frozenset({"allOf", "anyOf", "oneOf"})
_IN_PLACE_MAP = frozenset({"dependentSchemas"})

# 點：(那份子 schema, 位置, 解析參照用的 resolver)。referencing 沒有公開 `Resolver` 型別，標 Any。
_Located = tuple[Mapping[str, object], _Where, Any]
# 一條邊：(指到的點, 經參照時是 (位置, 原值)，經其他關鍵字是 None)。
_Step = tuple[int, tuple[_Where, str] | None]


def _refuse_ref_loops(schema: object) -> None:
    looped = _looped_refs(schema)
    if not looped:
        return
    named = "、".join(_ref_text(where, value) for where, value in looped)
    reason = (
        f"{named} 繞成迴圈：驗證時會在同一個值上一直繞回來、停不下來。"
        "打斷這個迴圈：把其中一個參照改指別處或刪掉，"
        "或讓迴圈經過 properties、items 這類往下一層的關鍵字"
    )
    raise SchemaInvalid(
        f"schema 本身不能用（{reason}）。"
        f"下一步：打斷這個迴圈，例如改掉或刪掉 {_ref_text(*looped[0])}",
        reason,
    )


def _ref_text(where: _Where, value: str) -> str:
    return "／".join(str(part) for part in where) + f"「{value}」"


def _looped_refs(schema: object) -> list[tuple[_Where, str]]:
    """迴圈上的參照（位置, 原值），依位置排序；沒有迴圈回空。"""
    steps = _in_place_steps(schema)
    found: set[tuple[_Where, str]] = set()
    for group in _Components(steps).found():
        members = set(group)
        found |= {
            ref for node in group for target, ref in steps[node] if target in members and ref
        }
    return sorted(found, key=lambda ref: str(ref[0]))


def _in_place_steps(schema: object) -> dict[int, list[_Step]]:
    if not isinstance(schema, Mapping):
        return {}
    registry: SchemaRegistry = Registry()
    resolver = registry.resolver_with_root(DRAFT202012.create_resource(cast(Schema, schema)))
    nodes: dict[int, _Located] = {}
    pending = _walk(schema, (), resolver, nodes)
    steps: dict[int, list[_Step]] = {}
    while pending:
        key = pending.pop()
        node, where, here = nodes[key]
        found: list[_Step] = [(id(child), None) for child in _in_place_children(node)]
        for keyword in _REF_KEYWORDS:
            value = node.get(keyword)
            if not isinstance(value, str):
                continue
            try:
                resolved = here.lookup(value)
            except (Unresolvable, ValueError, TypeError):
                continue  # 指不到的已由 #526 擋；這裡只是不加邊
            if not isinstance(resolved.contents, Mapping):
                continue
            pending += _walk(resolved.contents, (value,), resolved.resolver, nodes)
            found.append((id(resolved.contents), ((*where, keyword), value)))
        steps[key] = found
    return steps


def _walk(
    start: object, where: _Where, resolver: Any, nodes: dict[int, _Located]
) -> list[int]:
    """把 `start` 與它底下還沒記過的子 schema 記成點，回新記的點。"""
    added: list[int] = []
    pending: list[tuple[object, _Where, Any]] = [(start, where, resolver)]
    while pending:
        node, at, here = pending.pop()
        if not isinstance(node, Mapping) or id(node) in nodes:
            continue
        nodes[id(node)] = (node, at, here)
        added.append(id(node))
        pending += [
            (child, (*at, *key), here.in_subresource(DRAFT202012.create_resource(child)))
            for key, child in _subschemas(node)
            if isinstance(child, Mapping)
        ]
    return added


def _in_place_children(node: Mapping[str, object]) -> list[Mapping[str, object]]:
    """停在同一個值上的子 schema（不含參照）。"""
    found: list[object] = []
    for key, value in node.items():
        if key in _IN_PLACE_ONE:
            found.append(value)
        elif key in _IN_PLACE_LIST and isinstance(value, list):
            found += value
        elif key in _IN_PLACE_MAP and isinstance(value, Mapping):
            found += value.values()
    return [child for child in found if isinstance(child, Mapping)]


@dataclass
class _Components:
    """Tarjan 的強連通分量，不遞迴（schema 再深也不會撞上遞迴上限）。"""

    steps: Mapping[int, list[_Step]]
    index: dict[int, int] = field(default_factory=dict)
    low: dict[int, int] = field(default_factory=dict)
    stack: list[int] = field(default_factory=list)
    on_stack: set[int] = field(default_factory=set)
    groups: list[list[int]] = field(default_factory=list)

    def found(self) -> list[list[int]]:
        for start in self.steps:
            if start not in self.index:
                self._from(start)
        return self.groups

    def _from(self, start: int) -> None:
        work = [(start, 0)]
        while work:
            node, position = work.pop()
            if position == 0:
                self.index[node] = self.low[node] = len(self.index)
                self.stack.append(node)
                self.on_stack.add(node)
            targets = self.steps[node]
            if position < len(targets):
                work.append((node, position + 1))
                target = targets[position][0]
                if target not in self.index:
                    work.append((target, 0))
                elif target in self.on_stack:
                    self.low[node] = min(self.low[node], self.index[target])
                continue
            if self.low[node] == self.index[node]:
                self.groups.append(self._pop_group(node))
            if work:
                parent = work[-1][0]
                self.low[parent] = min(self.low[parent], self.low[node])

    def _pop_group(self, node: int) -> list[int]:
        """從堆疊上取出以 `node` 為根的那一個分量。"""
        group: list[int] = []
        while not group or group[-1] != node:
            group.append(self.stack.pop())
            self.on_stack.discard(group[-1])
        return group


def check_schema(text: str, fmt: str, schema: Mapping[str, object]) -> list[Problem]:
    """依 `schema` 檢查 `text` 解析後的資料，回問題清單。`text` 必須已經解析得過（第 1 層）。"""
    line_of = locator(text, fmt)
    problems: list[Problem] = []
    for error in _Validator(schema).iter_errors(values(parse(text, fmt))):
        broken = _Broken.of(error)
        for parts, message, suggestion in _HANDLERS.get(broken.keyword, _other)(broken):
            problems.append(Problem(line_of(parts), message, suggestion, path=path_text(parts)))
    # `required` 每缺一個欄位回報一次、每次都列得出全部缺的——去掉重複，順序不變。
    return list(dict.fromkeys(problems))


# 介面用得上的 schema 關鍵字：範圍、步進、列舉選項、說明（#40），字串長度（F6）。
# `required` 不在這裡：它只要求鍵在，空字串照樣過；當成「不能空白」介面就比後端嚴了。
_HINT_KEYS = (
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "enum",
    "minLength", "maxLength", "description",
)


def field_hints(schema: Mapping[str, object]) -> dict[str, dict[str, object]]:
    """schema 裡每個欄位給介面的提示（範圍、步進、列舉選項、字串長度、說明），沒有提示的欄位不列。

    鍵是欄位路徑，與 `infer_types` 同一套文法（`.` 相接、`[]` 標清單元素、key 內的字面點跳脫成
    `\\.`），欄位表才對得到那一列。這只是**提示**：讓介面在輸入當下就說得出問題；保證在
    `check_schema`，介面不擋的後端照擋（設計原則 N-3）。只跟著 `properties` 與 `items` 往下走；
    有 `prefixItems` 的清單不掛 `items` 的提示（第 7 批 F17）。
    """
    found: dict[str, dict[str, object]] = {}
    _collect_hints(schema, "", found)
    return found


def _collect_hints(node: object, path: str, found: dict[str, dict[str, object]]) -> None:
    if not isinstance(node, Mapping):
        return
    hints = {key: node[key] for key in _HINT_KEYS if key in node}
    if path and hints:
        found[path] = hints
    properties = node.get("properties")
    if isinstance(properties, Mapping):
        for key, child in properties.items():
            escaped = str(key).replace(".", "\\.")
            _collect_hints(child, f"{path}.{escaped}" if path else escaped, found)
    # `prefixItems`（2020-12）：前幾個元素各自的 schema，`items` 只管剩下的——掛到 `[]` 會套到
    # 每個元素、把合法的前幾個標錯（第 7 批 F17）。逐索引提示沒有路徑文法，也不掛；驗證仍在
    # check_schema。
    if "items" in node and "prefixItems" not in node:
        _collect_hints(node["items"], f"{path}[]", found)


@dataclass(frozen=True)
class _Broken:
    """一條沒過的規則，從 jsonschema 的錯誤取出這裡用得到的欄位。

    在邊界上轉一次：jsonschema 的錯誤物件欄位型別很寬（多數可能是「未設定」），轉成這個之後
    下面各個說法只面對確定存在的值。
    """

    keyword: str  # 沒過的是哪一種規則（type、required、minimum…）
    parts: Parts  # 出問題的值在資料裡的路徑
    rule: Any  # schema 裡那條規則的設定值（要求的型別、必填清單、界限…）
    value: Any  # 資料裡實際的值
    around: Mapping[str, Any]  # 那條規則所在的那段 schema
    said: str  # 驗證器自己的說法（原文）

    @classmethod
    def of(cls, error: ValidationError) -> _Broken:
        around = error.schema if isinstance(error.schema, Mapping) else {}
        return cls(
            keyword=str(error.validator),
            parts=tuple(error.absolute_path),
            rule=cast(Any, error.validator_value),
            value=cast(Any, error.instance),
            around=around,
            said=error.message,
        )


def path_text(parts: Sequence[str | int]) -> str:
    """欄位路徑的文字寫法，與欄位表的參數列、`set_value` 同一套文法。頂層是空字串。"""
    text = ""
    for part in parts:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += ("." if text else "") + str(part).replace(".", "\\.")
    return text


def _named(parts: Parts) -> str:
    return f"「{path_text(parts)}」" if parts else "頂層"


_TYPE_TEXT = {
    "integer": "整數",
    "number": "數字",
    "string": "字串",
    "boolean": "布林",
    "array": "清單",
    "object": "物件",
    "null": "空值",
}
_TYPE_HINT = {
    "integer": "改成整數，不帶小數點（例如 3）",
    "number": "改成數字（例如 0.5）",
    "string": "改成字串；純數字或 true／false 要加引號",
    "boolean": "改成 true 或 false",
}
# 比對順序有意義：bool 是 int 的子類別，要排在前面（同 core/inference）。
_ACTUAL: tuple[tuple[type, str], ...] = (
    (bool, "布林"),
    (int, "整數"),
    (float, "浮點數"),
    (str, "字串"),
    (Mapping, "物件"),
    (Sequence, "清單"),
)


def _actual(value: object) -> str:
    if value is None:
        return "空值"
    return next((name for kind, name in _ACTUAL if isinstance(value, kind)), "其他型別")


def _shown(value: object) -> str:
    """訊息裡引用的值：純量照寫，容器不展開（訊息會被它淹沒）。"""
    if isinstance(value, (Mapping, list, tuple)):
        return ""
    return f"（{value}）"


def _type(broken: _Broken) -> list[_Found]:
    kinds = [broken.rule] if isinstance(broken.rule, str) else list(broken.rule)
    names = "或".join(_TYPE_TEXT.get(kind, kind) for kind in kinds)
    hint = _TYPE_HINT.get(kinds[0], f"改成{names}") if len(kinds) == 1 else f"改成{names}"
    actual = f"{_actual(broken.value)}{_shown(broken.value)}"
    return [(broken.parts, f"{_named(broken.parts)}應為{names}，現在是{actual}", hint)]


def _required(broken: _Broken) -> list[_Found]:
    return [
        (
            (*broken.parts, key),
            f"缺少必填欄位{_named((*broken.parts, key))}",
            f"在{_named(broken.parts)}底下補上「{key}」",
        )
        for key in broken.rule
        if key not in broken.value
    ]


def _additional(broken: _Broken) -> list[_Found]:
    known = [str(name) for name in broken.around.get("properties", {})]
    patterns = list(broken.around.get("patternProperties", {}))
    found: list[_Found] = []
    for key in broken.value:
        if str(key) in known or any(re.search(pattern, str(key)) for pattern in patterns):
            continue
        close = difflib.get_close_matches(str(key), known, n=1)
        guess = f"是不是「{close[0]}」？否則" if close else ""
        found.append((
            (*broken.parts, key),
            f"{_named((*broken.parts, key))}不在 schema 允許的欄位裡",
            f"{guess}移除它，或請開發者把它加進 schema",
        ))
    return found


_LIMITS = {
    "minimum": ("小於下限", "不小於"),
    "maximum": ("大於上限", "不大於"),
    "exclusiveMinimum": ("沒有大於", "大於"),
    "exclusiveMaximum": ("沒有小於", "小於"),
}


def _limit(broken: _Broken) -> list[_Found]:
    wrong, right = _LIMITS[broken.keyword]
    return [(
        broken.parts,
        f"{_named(broken.parts)}的值 {broken.value} 超出範圍：{wrong} {broken.rule}",
        f"改成{right} {broken.rule} 的值",
    )]


def _enum(broken: _Broken) -> list[_Found]:
    allowed = "、".join(str(value) for value in broken.rule)
    return [(
        broken.parts,
        f"{_named(broken.parts)}的值 {broken.value} 不在允許的值裡",
        f"改成其中之一：{allowed}",
    )]


def _other(broken: _Broken) -> list[_Found]:
    """沒有專屬說法的規則：照樣回報、指名是哪一條規則，附上驗證器的原文。不靜默放行。"""
    return [(
        broken.parts,
        f"{_named(broken.parts)}不符合 schema 的 {broken.keyword} 規則（{broken.said}）",
        "依 schema 對這個欄位的規定修正；規定不合理就請開發者調整 schema",
    )]


_HANDLERS: dict[str, Callable[[_Broken], list[_Found]]] = {
    "type": _type,
    "required": _required,
    "additionalProperties": _additional,
    "enum": _enum,
    **{keyword: _limit for keyword in _LIMITS},
}
