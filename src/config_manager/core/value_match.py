"""core/value_match — 改值時，送來的新值和舊值怎麼比、清單元素怎麼配對（T6）。

介面改清單裡任何一處都送出最外層的整個清單，而且是純 dict／list（經 JSON，#46）；寫回要分得出
哪裡沒改，沒改的部分才沿用原文的寫法（F9）。`same` 判斷沒改（值與種類都相同；double 的例外見
`keep_double`），`twins` 把新清單的每一項配到舊清單的一項（調序、增刪之後也跟著元素走）。
`core/parse` 的 yaml 與 json 寫回共用這一套。

從 `core/parse.py` 原樣搬出來（#475），因為那支已經貼近 pylint 的 1000 行上限。
"""

from __future__ import annotations

from collections.abc import Hashable, Sequence


def keep_double(value: object, old: object) -> object:
    """舊值是 double、新值是整數 → 轉成 float，寫出才帶小數點（ADR-00000013）。

    JSON 分不出 `5` 與 `5.0`（介面送來的 5.0 到這裡已是 int）；型別由原值決定、不由新值的
    寫法決定，不然改一次 double 就把它降成 int——ROS 2 最常見的型別錯誤正是這樣造出來的。
    bool 是 int 的子類別，明確排除。
    """
    if isinstance(old, float) and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    # 整個清單替換（#46）：原本是 double 清單的，新元素寫成整數樣子也要帶小數點——與單一欄位
    # 同一條規則，清單裡新增的那一項才不會變成 ROS 讀不了的 int。
    if (
        isinstance(value, list)
        and isinstance(old, Sequence)
        and not isinstance(old, (str, bytes))
        and any(isinstance(item, float) for item in old)
    ):
        return [
            float(item) if isinstance(item, int) and not isinstance(item, bool) else item
            for item in value
        ]
    return value


def twins(value: list[object], old: Sequence[object]) -> list[int | None]:
    """新清單每一項向舊清單的哪一項借寫法（舊索引；None＝新項，照預設寫）。yaml 與 json 共用。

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
    return sum(key in old and same(item, old[key]) for key, item in value.items())


def _bucket(value: object) -> object:
    """分桶的鍵：值相同的一定同桶（1、1.0、True 同桶無妨，桶內再由 `same` 細比）。"""
    if isinstance(value, dict):
        return frozenset((key, _bucket(item)) for key, item in value.items())
    if isinstance(value, list):
        return tuple(_bucket(item) for item in value)
    return value if isinstance(value, Hashable) else repr(value)


def same(value: object, old: object) -> bool:
    """值與種類都沒變。Python 裡 `True == 1`、`1 == 1.0`，寫回去卻是不同的字，種類也要相同；
    唯一的例外：舊值是 double、新值送來整數樣子，算同一個值（JSON 分不出 5 與 5.0，同
    `keep_double`）。只逐項比、不套它整個清單的規則——沒改的 `[1, 0.5]` 不算改成 `[1.0, 0.5]`。"""
    if isinstance(value, dict) and isinstance(old, dict):
        return value.keys() == old.keys() and all(
            same(item, old[key]) for key, item in value.items()
        )
    if isinstance(value, list) and isinstance(old, list):
        return len(value) == len(old) and all(map(same, value, old))
    value = keep_double(value, old)
    return _kind(value) is _kind(old) and bool(value == old)


def _kind(value: object) -> type:
    # bool 是 int 的子類別，要先比；ruamel 的 ScalarFloat、ScalarInt、引號字串各歸 float、int、str。
    return next((kind for kind in (bool, int, float, str) if isinstance(value, kind)), type(value))
