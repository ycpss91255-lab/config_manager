"""core/schema_check — T3 第 2 層：schema 的 `multipleOf` 照十進位精確判斷（#527）。

`multipleOf` 是小數時，jsonschema 內建的判法是浮點除法：`0.07 / 0.01` 是 `7.000000000000001`、
`0.3 / 0.1` 是 `2.9999999999999996`，真的是倍數的值被擋；值除以倍數的商在 2^52 以上時浮點商一定是
整數，照十進位不是倍數的反而放行。這裡照十進位精確判：值與倍數各取讀進來的數的最短十進位寫法
（精度照解析後的數判，不照原文），整數照原值。真的不是倍數的照舊擋，訊息照舊。

同一份 schema 驗 yaml／toml／json 三種格式的等價內容，結果一致。直接呼叫 `check_schema`，不跑
第 1 層：內容裡的 `1.0e+300` 不會先被科學記號那條擋。
"""

import pytest

from config_manager.core.schema_check import check_schema

_FORMATS = ("yaml", "toml", "json")
_TEXT = {
    "yaml": "v: {}\n",
    "toml": "v = {}\n",
    "json": '{{"v": {}}}',
}
_BEYOND_DOUBLE = str(10**309)  # 超過浮點上限的整數；TOML 只到 64 位元，只做 yaml、json


def _content(fmt, literal):
    return _TEXT[fmt].format(literal)


def _schema(step):
    return {"type": "object", "properties": {"v": {"type": "number", "multipleOf": step}}}


def _multiple_problems(fmt, literal, step):
    problems = check_schema(_content(fmt, literal), fmt, _schema(step))
    return [p for p in problems if p.path == "v" and "multipleOf" in p.message]


# (值的原文, multipleOf, 照十進位是不是倍數)
_CASES = [
    # 真的是倍數：main 上 0.07、0.3、1234567.89、0.07000000000000001 被浮點除法判不合
    ("0.07", 0.01, True),
    ("0.3", 0.1, True),
    ("1234567.89", 0.01, True),
    ("0.07000000000000001", 0.01, True),  # 讀進來等於 0.07：照讀進來的數判（方向 6）
    ("1.1", 0.1, True),
    ("1", 0.01, True),
    ("2", 0.1, True),
    # 真的不是倍數：照舊擋（擋「一律放行小數」「捨入到倍數的位數」「以容許誤差判」的錯修法）
    ("0.075", 0.01, False),
    ("0.35", 0.1, False),
    ("1.15", 0.1, False),
    ("0.070000000001", 0.01, False),
    # 商在 2^52 以上（方向 5）：main 上浮點商剛好是整數、一律放行
    ("12345678901234567", 0.3, False),
    ("12345678901234566", 0.3, True),
    ("12345678901234569", 0.3, True),  # 讀成雙精度是 …568：擋「先轉 float 再判」
    ("1500000000000000.2", 0.3, False),
    # 動工先量（讀碼推論）：負數、整數倍數、很大或很小的數、指數寫法的倍數
    ("-0.07", 0.01, True),
    ("-0.3", 0.1, True),
    ("12.5", 5, False),
    ("10.0", 5, True),
    ("0.1", 1e-7, True),
    ("1.0e+300", 0.1, True),
    ("3.0e-7", 1e-7, True),
    ("0.07", 1e-2, True),  # schema 寫成 `1E-2`：json.loads 讀進來和 0.01 是同一個浮點數
]


@pytest.mark.parametrize("fmt", _FORMATS)
@pytest.mark.parametrize(("literal", "step", "multiple"), _CASES)
def test_multiple_of_is_judged_in_exact_decimal(fmt, literal, step, multiple):
    found = _multiple_problems(fmt, literal, step)

    assert len(found) == (0 if multiple else 1)
    for problem in found:
        assert "不符合 schema 的 multipleOf 規則" in problem.message
        assert f"is not a multiple of {step}" in problem.message


@pytest.mark.parametrize("fmt", ["yaml", "json"])
def test_an_integer_beyond_double_is_judged_without_raising(fmt):
    # 方向 7（讀碼推論，動工先量）：main 上 `10**309 / 0.1` 丟 OverflowError。照十進位
    # 10**309 ÷ (1/10) = 10**310 是整數，是倍數。
    assert _multiple_problems(fmt, _BEYOND_DOUBLE, 0.1) == []


@pytest.mark.parametrize("literal", [".inf", ".nan"])
def test_infinity_and_nan_are_not_multiples_and_do_not_raise(literal):
    # 讀碼推論，動工先量：main 上 jsonschema 對 inf 丟 OverflowError、對 nan 丟 ValueError。
    # 判不了是不是倍數就落向安全：判成不是倍數，訊息照原本的格式（不變式 4）。
    found = _multiple_problems("yaml", literal, 0.01)

    assert [problem.message.split("（", 1)[1] for problem in found] == [
        f"{literal.lstrip('.')} is not a multiple of 0.01）",
    ]


@pytest.mark.parametrize("fmt", _FORMATS)
@pytest.mark.parametrize(("literal", "step"), [('"x"', 0.01), ("true", 0.3)])
def test_a_value_of_the_wrong_type_gets_only_the_type_problem(fmt, literal, step):
    # 護欄：字串、布林不是數字，只回型別問題、不多報 multipleOf、不丟例外。布林在 Python 是 1：
    # 沒擋布林、直接換成分數的錯修法，配 0.3 會多報一條。
    problems = check_schema(_content(fmt, literal), fmt, _schema(step))

    assert [(p.path, "應為數字" in p.message) for p in problems] == [("v", True)]
