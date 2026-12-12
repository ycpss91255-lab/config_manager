"""core/value_match — 改值時，送來的新值和舊值怎麼比、清單元素怎麼配對（T6）。

介面改清單裡任何一處都送出最外層的整個清單，而且是純 dict／list（經 JSON，#46）；寫回要分得出
哪裡沒改，沒改的部分才沿用原文的寫法（F9）。`same` 判斷沒改（值與種類都相同；double 的例外見
`keep_double`），`twins` 把新清單的每一項配到舊清單的一項（調序、增刪之後也跟著元素走）。
`core/parse` 的 yaml、json 寫回與 `core/toml_edit` 的 toml 寫回共用這一套（#475、#480）。

送來的字串等於舊值在 API 給的寫法，也算沒改（`api_spelling`，#475）：型別是 unknown 的值（日期、
時間戳，YAML 1.2 是字串的 `=`、`<<`、`!!str`），頁面沒改時送回的是 `GET /api/configs/{uid}` 給的
那個字串；型別由系統決定、使用者不能改（需求檔 §7.5.1），所以字串相同就不是使用者改的（§5.2
「僅改動使用者實際修改的部分」）。物件的鍵同理：YAML 不是字串的鍵（日期、時間戳，#488；整數、
浮點、布林、`~`、帶標籤的，#508）送回的是 GET 給的寫法的字串，照同一個寫法對到舊鍵（`key_spelling`、
`matched_key`、`keyed_like`）。

比對與配對那幾支從 `core/parse.py` 原樣搬出來（#475），因為那支已經貼近 pylint 的 1000 行上限。
"""

from __future__ import annotations

import json
from collections.abc import Hashable, Mapping, Sequence
from datetime import date, time
from typing import Any

from pydantic import TypeAdapter
from pydantic_core import PydanticSerializationError
from ruamel.yaml.comments import TaggedScalar
from tomlkit.items import Bool

from config_manager.core.errors import DoubleOutOfRange
from config_manager.core.yaml_constructor import yaml12_scalar


def keep_double(value: object, old: object) -> object:
    """舊值是 double、新值是整數 → 轉成 float，寫出才帶小數點（ADR-00000013）。

    JSON 分不出 `5` 與 `5.0`（介面送來的 5.0 到這裡已是 int）；型別由原值決定、不由新值的
    寫法決定，不然改一次 double 就把它降成 int——ROS 2 最常見的型別錯誤正是這樣造出來的。
    bool 是 int 的子類別，明確排除。
    """
    if isinstance(old, float) and isinstance(value, int) and not isinstance(value, bool):
        return as_double(value)
    # 整個清單替換（#46）：原本是 double 清單的，新元素寫成整數樣子也要帶小數點——與單一欄位
    # 同一條規則，清單裡新增的那一項才不會變成 ROS 讀不了的 int。
    if (
        isinstance(value, list)
        and isinstance(old, Sequence)
        and not isinstance(old, (str, bytes))
        and any(isinstance(item, float) for item in old)
    ):
        return [
            as_double(item) if isinstance(item, int) and not isinstance(item, bool) else item
            for item in value
        ]
    return value


def as_double(value: int) -> float:
    """整數轉成 double；超出 double 能表示的範圍（約 ±1.8e308）→ `DoubleOutOfRange`（#530）。

    `float()` 轉不了會丟 `OverflowError`，沒人接就是裸 500。現值是小數的欄位（`keep_double`）與
    人工指定 double 的欄位（`api/schema.as_specified`）共用這一支；路徑由呼叫端補。
    """
    try:
        return float(value)
    except OverflowError as error:
        raise DoubleOutOfRange from error


def twins(value: list[object], old: Sequence[object]) -> list[int | None]:
    """新清單每一項向舊清單的哪一項借寫法（舊索引；None＝新項，照預設寫）。yaml、json、toml 共用。

    配過的舊項不再配，依序：同一位置、值沒變的（最常見：改的是別處）；值沒變、換了位置的（調序、
    前面增刪過），它們照樣帶著自己的註解與寫法——按值分桶找、不逐對比，逐對是 n²，幾千項的數值
    陣列存一次就要好幾秒；最後才是改過的項。
    """
    found: list[int | None] = [
        position if position < len(old) and same(item, old[position]) else None
        for position, item in enumerate(value)
    ]
    free = set(range(len(old))).difference(found)
    buckets: dict[object, list[int]] = {}
    for index in sorted(free):
        buckets.setdefault(_bucket(old[index]), []).append(index)
    for position, item in enumerate(value):
        bucket = buckets.get(_bucket(item), []) if found[position] is None else []
        twin = next((index for index in bucket if same(item, old[index])), None)
        if twin is not None:
            bucket.remove(twin)
            free.remove(twin)
            found[position] = twin
    # 改過的項：全體一起排，沒改的欄位最多的先配、一樣多時同一位置優先——逐項依位置配，排在前面的
    # 新項（一個欄位都沒對上）會先搶走同一位置那個舊項，真正被改的那一項反而沒得借，寫成新項。
    claims = sorted(
        (
            (_alike(item, old[index]), index == position, index, position)
            for position, item in enumerate(value)
            if found[position] is None
            # 對照表才比欄位，其他種類只能照位置配（也免得幾千項的數值陣列逐對比）
            for index in (free if isinstance(item, dict) else free & {position})
        ),
        reverse=True,
    )
    for alike, same_place, index, position in claims:
        if (alike or same_place) and found[position] is None and index in free:
            free.remove(index)
            found[position] = index
    return found


def _alike(value: object, old: object) -> int:
    """兩個對照表有幾個欄位的值沒變；有一邊不是對照表就是 0。"""
    if not isinstance(value, dict) or not isinstance(old, dict):
        return 0
    paired = keyed_like(value, old)
    return sum(key in old and same(item, old[key]) for key, item in paired.items())


def _bucket(value: object) -> object:
    """分桶的鍵：值相同的一定同桶（1、1.0、True 同桶無妨，桶內再由 `same` 細比）。"""
    if isinstance(value, dict):
        return frozenset((key, _bucket(item)) for key, item in value.items())
    if isinstance(value, list):
        return tuple(_bucket(item) for item in value)
    # 日期類照 API 給的寫法分桶：送回的字串才和它同桶（調序之後也找得到，#475）
    spelled = api_spelling(value)
    if spelled is not None:
        return spelled
    return value if isinstance(value, Hashable) else repr(value)


def same(value: object, old: object) -> bool:
    """值與種類都沒變。Python 裡 `True == 1`、`1 == 1.0`，寫回去卻是不同的字，種類也要相同；
    唯一的例外：舊值是 double、新值送來整數樣子，算同一個值（JSON 分不出 5 與 5.0，同
    `keep_double`）。只逐項比、不套它整個清單的規則——沒改的 `[1, 0.5]` 不算改成 `[1.0, 0.5]`。"""
    if isinstance(value, dict) and isinstance(old, dict):
        paired = keyed_like(value, old)
        return paired.keys() == old.keys() and all(
            same(item, old[key]) for key, item in paired.items()
        )
    if isinstance(value, list) and isinstance(old, list):
        return len(value) == len(old) and all(map(same, value, old))
    if isinstance(value, str) and (spelled := api_spelling(old)) is not None:
        return value == spelled  # 送回的是 API 給的寫法：沒改（#475）
    value = keep_double(value, old)
    return _kind(value) is _kind(old) and bool(value == old)


def _kind(value: object) -> type:
    # bool 是 int 的子類別，要先比；ruamel 的 ScalarFloat、ScalarInt、引號字串各歸 float、int、str。
    # tomlkit 陣列裡的布林是它自己的 Bool 項（bool 不能被繼承），也歸 bool（#480）。
    if isinstance(value, Bool):
        return bool
    return next((kind for kind in (bool, int, float, str) if isinstance(value, kind)), type(value))


# API 回應的值怎麼寫成 JSON：`GET /api/configs/{uid}` 的回傳註記是 `dict[str, object]`，FastAPI
# 以它為 response model，值經 pydantic 的 JSON 模式照執行時的型別寫出（時間戳的 `.100000`、UTC 的
# `Z` 都是它的寫法，不是 `isoformat()`）。拿同一個序列化器，產生的寫法才和頁面拿到的相同。
_API_JSON: TypeAdapter[object] = TypeAdapter(object)


def api_spelling(old: object) -> str | None:
    """`old` 經 API（`GET /api/configs/{uid}`）給的寫法，是字串的才回；其餘回 None（#475）。

    只認兩種：YAML 1.2 是字串的 `=`、`<<`、`!!str`（和 `values()` 同一段轉換，`yaml12_scalar`，
    #473），與日期、時間戳、時間（ruamel 的 TimeStamp、tomlkit 的 Date／DateTime／Time 都是
    子類別）。其他種類送來字串就是改了型別，照 `same` 比種類；數值陣列也不必每項多序列化一次。
    """
    if isinstance(old, TaggedScalar):
        read = yaml12_scalar(old)
        return read if isinstance(read, str) else None
    if isinstance(old, (date, time)):
        written = _API_JSON.dump_python(old, mode="json")
        return written if isinstance(written, str) else None
    return None


def key_spelling(key: object) -> str | None:
    """`key` 在 `GET /api/configs/{uid}` 的 JSON 裡寫成的字串；算不出來回 None（#507）。

    字串鍵就是它自己。帶標籤的鍵（`!!str 5`）照 YAML 1.2 的讀法算（`api_spelling`，得 `5`；
    `values()` 給 GET 的也是這個讀法，#508）。其他（日期、時間戳、數字、布林、`~`）交給 GET 同一個
    序列化器直接寫成 JSON 文字、再讀回那個鍵；序列化不了的（複合鍵這類）回 None。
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


def matched_key(key: object, old: object) -> object:
    """送來的鍵 `key` 在舊對照表 `old` 裡對到的鍵（#488、#508）。

    字面相同的優先（照現行）；找不到時，不是字串的舊鍵在 GET 給的寫法（`key_spelling`）等於 `key`
    的剛好一個，就是那個舊鍵：YAML 的日期、整數、布林、`~` 這類鍵讀進來不是字串，
    `GET /api/configs/{uid}` 給的是字串（JSON 的鍵只能是字串），頁面與 API 送回的鍵也是字串。
    對不到或不只一個，回 `key` 本身。比的是寫法、不把 `key` 轉成數字或布林：Python 裡 `True == 1`，
    轉了會對到另一個鍵。
    """
    if not isinstance(key, str) or not isinstance(old, Mapping) or key in old:
        return key
    found = [
        candidate
        for candidate in old
        if not isinstance(candidate, str) and key_spelling(candidate) == key
    ]
    return found[0] if len(found) == 1 else key


def keyed_like(value: Mapping[Any, Any], old: object) -> dict[Any, Any]:
    """`value` 的鍵換成在 `old` 裡對到的鍵（`matched_key`，#488）。對到的舊鍵本來就字面在 `value`
    裡時不換，兩個鍵不併成一個。"""
    paired: dict[Any, Any] = {}
    for key, item in value.items():
        twin = matched_key(key, old)
        paired[key if twin is not key and twin in value else twin] = item
    return paired
