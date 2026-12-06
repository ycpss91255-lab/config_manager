"""core/yaml_constructor — yaml 讀取：讀不成的值指出位置（#402）、讀值照 YAML 1.2（#473）。

ruamel 依寫法把一個純量認成整數、浮點或時間戳，建構時才轉換：`0b_`、`._` 認得出是數字、
`2001-02-30` 認得出是日期，轉換卻失敗，拋出的是裸 IndexError／ValueError，沒有位置（#334 的
spike 量到 9 個字樣）。這裡在建構每個節點時接住這兩種，換成 ruamel 自己的 `ConstructorError`，
帶上那個節點在原文的起始位置——`core/parse` 的 `_parse_yaml` 本來就把 `YAMLError` 換成帶行號的
`SyntaxParse`，不另開一條錯誤的路。

讀值照 YAML 1.2（`yaml12_values`，#473）：需求檔 §6.3「明確指定 YAML 1.2」。1.2 的 core schema
沒有 value、merge 兩種型別，值位置的裸 `=`、`<<` 是字串，`!!str` 明寫成字串；ruamel 的 rt 模式
卻照 1.1 把它們讀成 `TaggedScalar`，轉不了 JSON、推斷成 unknown。`core/parse.values()` 經這裡
換成字串，round-trip 文件不動。鍵也照這樣換：`!!str 5` 這種鍵留著 `TaggedScalar` 的話，GET
整份序列化不了（#508）。

獨立成一支模組，是因為 `core/parse.py` 已經貼近 pylint 的 1000 行上限。
"""

from __future__ import annotations

from typing import Any

from ruamel.yaml.comments import TaggedScalar
from ruamel.yaml.constructor import ConstructorError, RoundTripConstructor

# 原因裡的型別用 ruamel 的說法（標籤的最後一段）；認不出的標籤統稱 value。
_KINDS = (
    ("tag:yaml.org,2002:int", "int"),
    ("tag:yaml.org,2002:float", "float"),
    ("tag:yaml.org,2002:timestamp", "timestamp"),
)


class LocatingConstructor(RoundTripConstructor):
    """round-trip 建構器，只多一件事：建構一個節點拋出 IndexError／ValueError 時，
    改丟帶那個節點位置的 `ConstructorError`。

    接在 `construct_object`：鍵、值、清單元素、merge（`<<`）併進來的值都經過它。
    最裡層的純量先接到；換成的 `ConstructorError` 不是 ValueError，外層的節點不會再包
    一次，位置也不會被換成外層的。只接 #402 量到的這兩種，其餘照 ruamel 原樣拋出。
    """

    def construct_object(self, node: Any, deep: bool = False) -> Any:
        try:
            return super().construct_object(node, deep)
        except (IndexError, ValueError) as exc:
            # 只轉述、不加自己的話：這段會成為 `SyntaxParse` 的 `reason`，T6 定的是解析器原文
            # （ruamel 認出的型別＋轉換時的訊息）。中文的那一句與「下一步：」由 `_syntax_error`
            # 組，這裡再寫一次會重複。
            kind = next((name for tag, name in _KINDS if node.tag == tag), "value")
            raise ConstructorError(problem=f"{kind}: {exc}", problem_mark=node.start_mark) from exc


# ── 讀值照 YAML 1.2（#473）────────────────────────────────────────────────────

_STR_TAG = "tag:yaml.org,2002:str"
# 1.1 才有的兩種型別：裸 `=`、`<<` 被 ruamel 隱含解析成它們。
_YAML11_ONLY_TAGS = frozenset({"tag:yaml.org,2002:value", "tag:yaml.org,2002:merge"})
# 原文沒有這幾個字就不會有要換的值：多數檔案不必再走一次（同 `core/parse` 的 `_yaml_nulls`）。
_YAML12_MARKS = ("=", "<<", "!!str")


def yaml12_values(document: object, text: str) -> object:
    """`document` 照 YAML 1.2 讀的值：值位置的裸 `=`、裸 `<<` 與 `!!str` 標的純量換成字串（#473）。

    回複本、不就地改：round-trip 文件留給寫回，就地換掉的話，之後同一份再寫出就不是原本的寫法。
    只重建往下有換到鍵或值的容器（成為一般的 dict、list，順序與 merge 併進來的鍵照 `items()`），
    其餘沿用原物件；沒有要換的就回 `document` 本身。帶標籤的鍵照同一套換（#508）；其他標籤
    （自訂標籤、明寫的 `!!value`）照原樣。
    """
    if not any(mark in text for mark in _YAML12_MARKS):
        return document
    return _read(document, {}, set())


def _read(node: object, done: dict[int, object], busy: set[int]) -> object:
    """`done`：處理過的容器（錨點共用的子樹只轉一次）；`busy`：正在處理的容器（遞迴參照沿用
    原物件，之後的推斷照舊丟 RecursionError、由呼叫端接住）。"""
    if isinstance(node, TaggedScalar):
        return yaml12_scalar(node)
    if not isinstance(node, (dict, list)) or id(node) in busy:
        return node
    if id(node) not in done:
        busy.add(id(node))
        done[id(node)] = _rebuilt(node, done, busy)
        busy.discard(id(node))
    return done[id(node)]


def _rebuilt(
    node: dict[Any, Any] | list[Any], done: dict[int, object], busy: set[int]
) -> object:
    if isinstance(node, dict):
        pairs = [
            (key, _read(key, done, busy), old, _read(old, done, busy))
            for key, old in node.items()
        ]
        if all(read is key and new is old for key, read, old, new in pairs):
            return node
        return {read: new for _key, read, _old, new in pairs}
    items = [(old, _read(old, done, busy)) for old in node]
    if all(new is old for old, new in items):
        return node
    return [new for _old, new in items]


def yaml12_scalar(scalar: TaggedScalar) -> object:
    """一個帶標籤的純量照 YAML 1.2 讀的值：`=`、`<<`、`!!str` 換成字串，其餘照原樣（#473）。

    `values()`（經 `yaml12_values`）與改值時產生 API 給的寫法（`core/value_match.api_spelling`，
    #475）用的是這同一段：比對的寫法和 API 給的不會分岔。
    """
    return str(scalar.value) if _yaml12_string(scalar) else scalar


def _yaml12_string(scalar: TaggedScalar) -> bool:
    """`!!str` 一律是字串；value、merge 只換隱含解析出的（裸字，ruamel 的 `Tag` 沒有 handle），
    明寫的 `!!value =` 是另一種標籤寫法，不在 #473。"""
    tag: Any = scalar.tag
    if str(tag) == _STR_TAG:
        return True
    return str(tag) in _YAML11_ONLY_TAGS and not getattr(tag, "handle", None)
