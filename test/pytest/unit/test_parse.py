"""T6 — 格式解析與原樣寫回。core/parse 的單元規格。

核心層測試在無檔案系統、無 git、無網路下執行（CLAUDE.md）：待解析的 text 直接以
字串餵進去，不碰磁碟。
"""

from datetime import UTC, date, datetime, time, timedelta, timezone

import pytest

from config_manager.core import errors as core_errors
from config_manager.core.errors import SyntaxParse, UnknownPath, UnsupportedFormat
from config_manager.core import parse as core_parse
from config_manager.core.parse import Parsed, dump, parse, set_value, values


def test_raw_format_round_trips_byte_identical():
    text = "任意內容: [這不是, 合法 yaml\n  # 不平衡\n"
    assert dump(parse(text, "raw")) == text


def test_unsupported_format_raises_named_error():
    with pytest.raises(UnsupportedFormat):
        parse("x = 1", "xml")


def test_dump_of_unsupported_format_raises_named_error():
    with pytest.raises(UnsupportedFormat):
        dump(Parsed(fmt="xml", document="x"))


def test_yaml_round_trips_byte_identical_with_comments_and_quotes():
    text = '# ROS 2 參數\nrobot_name: "amr01"\nmax_speed: 1.5\nsensors:\n- lidar\n- camera\n'
    assert dump(parse(text, "yaml")) == text


# #400 例 1：二進位整數、帶底線的浮點、日期各一行（#334 的 spike 量到底線浮點被改寫）。
_UNDERSCORED_FLOAT_YAML = "a: 0b101\nb: 1_000.5\nc: 2001-12-14\n"


def test_yaml_with_an_underscored_float_round_trips_byte_identical():
    # 沒改任何值：`1_000.5` 照原文寫回，不能變成 `01000.5`。
    assert dump(parse(_UNDERSCORED_FLOAT_YAML, "yaml")) == _UNDERSCORED_FLOAT_YAML


# #400 例 2：YAML merge 規格（yaml.org/type/merge.html）的範例文件，照抄。`---` 開頭、四個 anchor，
# 接著明確寫出、merge 一個、merge 多個、覆蓋四種寫法；規格說這四個對照表相等。
_MERGE_SPEC_EXAMPLE_YAML = (
    "---\n"
    "- &CENTER { x: 1, y: 2 }\n"
    "- &LEFT { x: 0, y: 2 }\n"
    "- &BIG { r: 10 }\n"
    "- &SMALL { r: 1 }\n"
    "\n"
    "# All the following maps are equal:\n"
    "\n"
    "- # Explicit keys\n"
    "  x: 1\n"
    "  y: 2\n"
    "  r: 10\n"
    "  label: center/big\n"
    "\n"
    "- # Merge one map\n"
    "  << : *CENTER\n"
    "  r: 10\n"
    "  label: center/big\n"
    "\n"
    "- # Merge multiple maps\n"
    "  << : [ *CENTER, *BIG ]\n"
    "  label: center/big\n"
    "\n"
    "- # Override\n"
    "  << : [ *BIG, *LEFT, *SMALL ]\n"
    "  x: 1\n"
    "  label: center/big\n"
)


def test_the_yaml_merge_spec_example_round_trips_byte_identical():
    # 沒改任何值：`---`、流式對照表裡的空白、`<< :` 的寫法、註解的位置都照原文寫回。
    assert dump(parse(_MERGE_SPEC_EXAMPLE_YAML, "yaml")) == _MERGE_SPEC_EXAMPLE_YAML


def _typed(value):
    """值連同種類，逐層：Python 裡 `1 == 1.0 == True`，只比值分不出型別有沒有變。
    ruamel 的 ScalarInt、ScalarFloat 各算 int、float；bool 是 int 的子類別、datetime 是
    date 的子類別，要先比。tomlkit 的 Time 算 time（#475）。"""
    if isinstance(value, dict):
        return {key: _typed(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_typed(item) for item in value]
    kinds = (bool, int, float, datetime, date, time, str)
    kind = next((kind for kind in kinds if isinstance(value, kind)), type(value))
    if kind is datetime:
        # 帶時區的 datetime 只比時刻：`-05:00` 與 `Z` 的同一刻也相等，時區位移另外比。
        return kind, value, value.utcoffset()
    return kind, value


_CENTER_BIG = {"x": 1, "y": 2, "r": 10, "label": "center/big"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 0b101 是整數 5；1_000.5 是浮點 1000.5；2001-12-14 是日期（#400 的現象）。
        (_UNDERSCORED_FLOAT_YAML, {"a": 5, "b": 1000.5, "c": date(2001, 12, 14)}),
        # 四個 anchor 各自的值，之後四種寫法都等於 CENTER 加 BIG 加 label（merge 規格）。
        (
            _MERGE_SPEC_EXAMPLE_YAML,
            [{"x": 1, "y": 2}, {"x": 0, "y": 2}, {"r": 10}, {"r": 1}] + [_CENTER_BIG] * 4,
        ),
    ],
    ids=["underscored-float", "merge-spec-example"],
)
def test_yaml_written_without_edits_reads_back_the_same_values_and_types(text, expected):
    read_back = values(parse(dump(parse(text, "yaml")), "yaml"))

    assert _typed(read_back) == _typed(expected)


def test_yaml_syntax_error_raises_with_line_number():
    with pytest.raises(SyntaxParse) as caught:
        parse("key: [未閉合\n", "yaml")
    assert caught.value.line is not None


def test_yaml_1_2_keeps_yes_as_string_not_boolean():
    # 1.1 會把 `yes` 當成布林 True，1.2 不會——明確指定 1.2 迴避這個陷阱（#8）。
    parsed = parse("flag: yes\n", "yaml")
    assert parsed.document["flag"] == "yes"


def test_toml_round_trips_byte_identical_with_comment():
    text = '# 設定\nname = "amr01"\ncount = 3\n'
    assert dump(parse(text, "toml")) == text


def test_toml_syntax_error_raises_with_line_number():
    with pytest.raises(SyntaxParse) as caught:
        parse("[未閉合\n", "toml")
    assert caught.value.line is not None


def test_json_round_trips_byte_identical():
    text = '{\n  "name": "amr01",\n  "count": 3\n}\n'
    assert dump(parse(text, "json")) == text


def test_json_syntax_error_raises_with_line_number():
    with pytest.raises(SyntaxParse) as caught:
        parse('{"name": }\n', "json")
    assert caught.value.line is not None


def test_ini_round_trips_byte_identical_with_comment_and_section():
    text = "# 註解\n[section]\nkey = value\nnum = 3\n"
    assert dump(parse(text, "ini")) == text


def test_ini_syntax_error_raises_with_line_number():
    with pytest.raises(SyntaxParse) as caught:
        parse("[未閉合\nkey = value\n", "ini")
    assert caught.value.line is not None


@pytest.mark.parametrize(
    ("text", "fmt"),
    [
        pytest.param("count: 7\nspeed: 1.5\ncount: 8\n", "yaml", id="yaml"),
        pytest.param("a = 1\na = 2\n", "toml", id="toml"),
        pytest.param("[main]\na = 1\na = 2\n", "ini", id="ini"),
    ],
)
def test_parsing_a_duplicate_key_in_yaml_toml_or_ini_raises_a_syntax_error(text, fmt):
    # 這三個解析器遇到同一層的重複 key 直接拋錯，所以內容本身解析不了；json.loads 取後者、
    # 解析得過（`test_editing_a_duplicated_json_key_changes_the_occurrence_values_reads`）。
    # `duplicate_key = "warn"` 只對解析得過的重複 key 有意義，前提就是這一條（#460）。
    with pytest.raises(SyntaxParse):
        parse(text, fmt)


def test_parser_is_chosen_by_format_argument_not_by_content():
    # 同一份文字，format 欄位決定用哪一支解析器——不由副檔名或內容推斷（#8）。
    text = "a: 1\n"
    assert isinstance(parse(text, "raw").document, str)
    assert parse(text, "yaml").document["a"] == 1


# ── #217：INI 逐位元組往返（存原文，比照 json；configobj 只用於驗語法／取值）───────


def test_ini_round_trips_byte_identical_without_a_trailing_newline():
    # configobj 無條件補尾換行；存原文才保住「原檔沒有尾換行」（#217）。
    text = "a = 1"
    assert dump(parse(text, "ini")) == text


def test_ini_round_trips_byte_identical_for_an_empty_file():
    # 空檔不該變成 "\n"（#217）。
    assert dump(parse("", "ini")) == ""


def test_ini_round_trips_byte_identical_keeping_quotes():
    # configobj 去引號（值語意同、位元組不同）；存原文保住引號樣式（#217）。
    text = 'a = "hello world"\n'
    assert dump(parse(text, "ini")) == text


def test_ini_round_trips_byte_identical_keeping_crlf():
    # configobj 把 CRLF 壓成 LF；存原文保住換行樣式（#217）。
    text = "a = 1\r\n"
    assert dump(parse(text, "ini")) == text


def test_ini_round_trips_byte_identical_keeping_trailing_whitespace():
    # configobj 吃掉尾隨空白；存原文保住（#217）。
    text = "a = 1  \n"
    assert dump(parse(text, "ini")) == text


_INI_WITH_SEMICOLONS = (
    "; 舊式 INI 設定（驗證用範例）\n[motion]\nmax_vel = 0.55\n  ; 縮排的分號註解\nenabled = true\n"
    "\n[net]\n# 井號註解\nhost = 192.168.1.10\n"
)


def test_ini_semicolon_comment_lines_are_comments_not_syntax_errors():
    # 人工驗證 U06：`;` 開頭的整行註解是 INI 最常見的寫法（Windows 與多數工具的預設），
    # configobj 預設只認 `#`。這類檔案要解析得過、值照樣取得到，註解不變成鍵。
    data = values(parse(_INI_WITH_SEMICOLONS, "ini"))

    assert data == {
        "motion": {"max_vel": "0.55", "enabled": "true"},
        "net": {"host": "192.168.1.10"},
    }


def test_ini_with_semicolon_comments_round_trips_byte_identical():
    # 原始內容保留：`;` 不會被改寫成 `#`。
    assert dump(parse(_INI_WITH_SEMICOLONS, "ini")) == _INI_WITH_SEMICOLONS


def test_setting_a_value_keeps_the_semicolon_comment_lines_untouched():
    parsed = parse(_INI_WITH_SEMICOLONS, "ini")

    set_value(parsed, "motion.max_vel", "0.8")

    assert dump(parsed) == _INI_WITH_SEMICOLONS.replace("max_vel = 0.55", "max_vel = 0.8")


def test_an_ini_syntax_error_after_a_semicolon_comment_reports_the_right_line():
    # 把 `;` 當註解不能弄亂行號。
    broken_line = 2
    with pytest.raises(SyntaxParse) as exc:
        parse("; 註解\n[未閉合\nkey = value\n", "ini")

    assert exc.value.line == broken_line


def test_ini_values_are_extractable_for_type_inference():
    # 存原文之後，型別推斷需要的值仍取得出來（比照 json：values() 再 parse 一次）。
    data = values(parse("[s]\nn = 3\nname = amr01\n", "ini"))

    assert data["s"]["n"] == "3" and data["s"]["name"] == "amr01"


# ── 改動一個值後原樣寫回（T6 第二列，#17）──────────────────────────────────
# 路徑文法與 core/inference 的欄位路徑一致：以 `.` 相接、鍵內字面的點寫成 `\.`；清單元素
# 以 `[索引]` 指定（inference 用無索引的 `[]` 表「元素型別」，編輯要指到哪一個）。


def test_setting_a_yaml_value_keeps_comments_quotes_and_order():
    text = "# top\nspeed: 1  # fast\nname: 'x'\n"
    parsed = parse(text, "yaml")

    set_value(parsed, "speed", 2.0)

    # 註解文字、引號樣式、鍵順序、其餘各行逐位元組保留。唯一的正規化：被改那一行的新值寫到了
    # 原本註解的欄位，註解前就退成一個空白（寫得下時留在原欄位）——記在 T6 的說明段落。
    assert dump(parsed) == "# top\nspeed: 2.0 # fast\nname: 'x'\n"


def test_setting_a_double_writes_a_decimal_point_not_an_integer():
    # ROS 2 最常見的型別錯誤：1 與 1.0 是不同型別。改 double 後寫出的一定帶小數點。
    parsed = parse("ratio: 0.5\n", "yaml")

    set_value(parsed, "ratio", 1.0)

    assert dump(parsed) == "ratio: 1.0\n"


def test_setting_an_integer_on_a_double_field_still_writes_a_decimal_point():
    # 介面經 JSON 送來的 5.0 到後端已是 int 5；型別由原值決定——原值是 double 就寫 5.0，
    # 不因新值的寫法把欄位降成 int（#21）。yaml／toml／json 三種都要守。
    outputs = []
    samples = (("ratio: 0.5\n", "yaml"), ("ratio = 0.5\n", "toml"), ('{"ratio": 0.5}', "json"))
    for text, fmt in samples:
        parsed = parse(text, fmt)
        set_value(parsed, "ratio", 5)
        outputs.append(dump(parsed))

    assert outputs == ["ratio: 5.0\n", "ratio = 5.0\n", '{"ratio": 5.0}']


def test_setting_a_nested_yaml_value_by_dotted_path_and_list_index():
    parsed = parse("a:\n  b:\n    - 1\n    - 2\n", "yaml")

    set_value(parsed, "a.b[1]", 5)

    assert dump(parsed) == "a:\n  b:\n    - 1\n    - 5\n"


def test_a_key_containing_a_literal_dot_is_addressed_with_an_escaped_dot():
    parsed = parse("x.y: 1\n", "yaml")

    set_value(parsed, "x\\.y", 2)

    assert dump(parsed) == "x.y: 2\n"


def test_setting_a_toml_value_keeps_comments_and_sections():
    text = "# c\nspeed = 1 # fast\n\n[s]\nname = 'x'\n"
    parsed = parse(text, "toml")

    set_value(parsed, "speed", 2.0)

    assert dump(parsed) == "# c\nspeed = 2.0 # fast\n\n[s]\nname = 'x'\n"


def test_setting_a_json_value_keeps_the_original_indent_and_key_order():
    # json 只換掉被改的那個值的原文，縮排、key 順序跟著原文不動（#17 的 D2、F9）。
    text = '{\n    "speed": 1,\n    "name": "x"\n}\n'
    parsed = parse(text, "json")

    set_value(parsed, "speed", 2.0)

    assert dump(parsed) == '{\n    "speed": 2.0,\n    "name": "x"\n}\n'


def test_setting_an_ini_value_splices_in_place_keeping_comment_and_spacing():
    # configobj 寫回會毀格式（#217），所以 ini 走原地文字替換（#17 的 D2）。
    # 行內註解是「空白後的 #」：configobj 只認 #，值後面的 `;` 是值的一部分（F16；
    # 這則原本寫 `; fast`，那其實會被讀成值「1  ; fast」，改成 2.0 就該整個換掉）。
    text = "[main]\nspeed = 1  # fast\nname = x\n"
    parsed = parse(text, "ini")

    set_value(parsed, "main.speed", 2.0)

    assert dump(parsed) == "[main]\nspeed = 2.0  # fast\nname = x\n"


def test_setting_an_unknown_path_raises_a_named_error_naming_the_path():
    parsed = parse("a: 1\n", "yaml")

    with pytest.raises(UnknownPath) as exc:
        set_value(parsed, "b.c", 1)

    assert "b.c" in str(exc.value)


def test_raw_cannot_be_edited_by_path():
    # raw 不解析、沒有結構——沒有「哪個值」可改。
    with pytest.raises(UnsupportedFormat):
        set_value(parse("anything", "raw"), "a", 1)


def test_replacing_a_double_list_keeps_new_integer_looking_elements_as_doubles():
    # #46：清單整個替換時，原本是 double 的清單，新元素寫成 1 也要寫出 1.0（與單一欄位同一條規則）。
    parsed = parse("gains: [0.5, 1.5]\n", "yaml")

    set_value(parsed, "gains", [0.5, 1])

    assert dump(parsed) == "gains: [0.5, 1.0]\n"


def test_replacing_an_integer_list_leaves_integers_alone():
    parsed = parse("ids: [1, 2]\n", "yaml")

    set_value(parsed, "ids", [2, 1, 3])

    assert dump(parsed) == "ids: [2, 1, 3]\n"


# ── #532：yaml 寫出的一行超過 80 欄也不換行 ─────────────────────────────
# main 上 ruamel 照預設行寬拆行，冒號後的空白留在行尾，存草稿時被第 1 層擋下。

_DIGITS_74 = "1234567890" * 7 + "1234"
_SPACED_60 = " ".join(["ab"] * 60)
_UNTOUCHED_LONG = {
    "int74": f"count: {_DIGITS_74}\nother: 1\n",
    "str78": f"s: {'x' * 78}\nother: 1\n",
    "str120": f"note: {'x' * 120}\nother: 1\n",
    "str1000": f"note: {'x' * 1000}\nother: 1\n",
    "spaced": f"note: {_SPACED_60}\nother: 1\n",
}


@pytest.mark.parametrize("text", list(_UNTOUCHED_LONG.values()), ids=list(_UNTOUCHED_LONG))
def test_a_long_value_that_was_not_changed_is_written_as_it_was(text):
    # 只改 `other`：長值那一行和原文逐字相同，只有 `other` 那一行變。
    parsed = parse(text, "yaml")

    set_value(parsed, "other", 2)

    assert dump(parsed) == text.replace("other: 1\n", "other: 2\n")


@pytest.mark.parametrize(
    ("text", "path", "value", "written"),
    [
        ("count: 1\n", "count", int(_DIGITS_74), f"count: {_DIGITS_74}\n"),
        ("s: a\n", "s", "x" * 78, f"s: {'x' * 78}\n"),
    ],
    ids=["int74", "str78"],
)
def test_a_long_value_that_was_changed_is_written_on_one_line(text, path, value, written):
    # 改的整數、沒有空白的字串寫成一行，不換行。
    parsed = parse(text, "yaml")

    set_value(parsed, path, value)

    assert dump(parsed) == written


# ── #548：yaml 改了值以後，沒改的行照原文寫出 ─────────────────────────────
# main 上只要有值被改，整份交給 ruamel 重新寫出，沒改的行也被改寫
# （#548 的表，run 49083245891 量到）。
# 期望文字一律是原文只換被改的那幾行。被改的值照 ruamel 現在的寫法
# （十進位、原本的縮排），不代表要求。

_KEPT_Y6 = "c: &C { x: 1, y: 2 }\nm:\n  << : *C\n  r: 10\n"
_KEPT_Y7 = "maps:\n- # 明確寫出\n  x: 1\n- # 第二個\n  x: 2\n"
_KEPT_SPELLINGS = {
    "Y1": "a: 0b101\nb: 1_000.5\nc: 2001-12-14\nn: 1\n",
    "Y3": "---\nname: a\nn: 1\n",
    "Y4": "p: { x: 1, y: 2 }\nn: 1\n",
    "Y5": "q: [ 1, 2 ]\nn: 1\n",
    "Y6": _KEPT_Y6 + "n: 1\n",
    "Y7": _KEPT_Y7 + "n: 1\n",
}
# 組合：`---` 在第 1 行、被改的 `n` 在中間。
# Y1 的 `c` 改名成 `d`，不和 Y6 的 `c` 重複。
_KEPT_COMBINED = (
    "---\n"
    "a: 0b101\n"
    "b: 1_000.5\n"
    "d: 2001-12-14\n"
    "name: a\n"
    "p: { x: 1, y: 2 }\n"
    "q: [ 1, 2 ]\n"
    "n: 1\n" + _KEPT_Y6 + _KEPT_Y7
)
# 空白寫法和 ruamel 不同、也和上面六則不同：
# 擋「看到哪一種寫法就換成那一種固定寫法」。
_SPACED_DIFFERENTLY = {
    "flow-map": "p: {  x: 1,  y: 2 }\nn: 1\n",
    "flow-list": "q: [1 , 2]\nn: 1\n",
    "merge-key": "c: &C {x: 1, y: 2}\nm:\n  <<  : *C\n  r: 10\nn: 1\n",
}
# 本來就是 ruamel 寫法：
# 擋「寫出後一律換成 `{ x:`、一律補 `---`」這類不看原文的改法。
_RUAMEL_SPELLINGS = {
    "flow-map": "p: {x: 1, y: 2}\nn: 1\n",
    "flow-list": "q: [1, 2]\nn: 1\n",
    "no-document-start": "name: a\nn: 1\n",
    "plain-float": "b: 1000.5\nn: 1\n",
    "merge-key": "c: &C {x: 1, y: 2}\nm:\n  <<: *C\n  r: 10\nn: 1\n",
}
# 對照：整行註解與空行、行尾註解（main 上量過照原文）。
_KEPT_COMMENTS = {
    "Y8": "a: 1\n\n# 說明\n\nn: 1\n",
    "Y9": "a: 1  # 行內\nn: 1\n",
}
_N_CHANGED = {**_KEPT_SPELLINGS, **_SPACED_DIFFERENTLY, "combined": _KEPT_COMBINED}
_N_GUARDED = {
    **{f"ruamel-{name}": text for name, text in _RUAMEL_SPELLINGS.items()},
    **_KEPT_COMMENTS,
}


def _with_n_changed(text):
    parsed = parse(text, "yaml")
    set_value(parsed, "n", 2)
    return parsed


@pytest.mark.parametrize("text", list(_N_CHANGED.values()), ids=list(_N_CHANGED))
def test_lines_that_were_not_changed_are_written_as_they_were(text):
    assert dump(_with_n_changed(text)) == text.replace("n: 1\n", "n: 2\n")


@pytest.mark.parametrize("text", list(_N_GUARDED.values()), ids=list(_N_GUARDED))
def test_lines_already_spelled_like_ruamel_are_written_as_they_were(text):
    # 護欄（main 上推論是綠；Y8、Y9 量過是綠）。
    assert dump(_with_n_changed(text)) == text.replace("n: 1\n", "n: 2\n")


def test_two_changed_values_change_only_their_own_lines():
    text = _KEPT_COMBINED + "last: 1\n"
    parsed = parse(text, "yaml")

    set_value(parsed, "n", 2)
    set_value(parsed, "last", 3)

    assert dump(parsed) == text.replace("n: 1\n", "n: 2\n").replace("last: 1\n", "last: 3\n")


def test_changing_a_label_in_the_merge_spec_example_changes_only_that_line():
    # `[4]` 是 `# Explicit keys` 那個對照表；
    # 它的 label 是全文第一個 `  label: center/big`。
    parsed = parse(_MERGE_SPEC_EXAMPLE_YAML, "yaml")

    set_value(parsed, "[4].label", "changed")

    expected = _MERGE_SPEC_EXAMPLE_YAML.replace("  label: center/big\n", "  label: changed\n", 1)
    assert dump(parsed) == expected


@pytest.mark.parametrize(
    "case",
    [
        ("p: { x: 1, y: 2 }\nn: 1\n", "p.x", 3, "p: { x: 3, y: 2 }\nn: 1\n"),
        ("q: [ 1, 2 ]\nn: 1\n", "q[0]", 5, "q: [ 5, 2 ]\nn: 1\n"),
    ],
    ids=["flow-map", "flow-list"],
)
def test_a_value_changed_inside_a_flow_collection_keeps_the_rest_of_its_line(case):
    text, path, value, written = case
    parsed = parse(text, "yaml")

    set_value(parsed, path, value)

    assert dump(parsed) == written


_N_READ_BACK = {**_KEPT_SPELLINGS, "combined": _KEPT_COMBINED}


@pytest.mark.parametrize("text", list(_N_READ_BACK.values()), ids=list(_N_READ_BACK))
def test_lines_written_as_they_were_read_back_the_same_values_and_types(text):
    expected = {**values(parse(text, "yaml")), "n": 2}

    read_back = values(parse(dump(_with_n_changed(text)), "yaml"))

    assert _typed(read_back) == _typed(expected)


# 回退原因（`Parsed.yaml_fallback`）用 getattr 取：欄位或原因常數不存在時拿到哨兵，
# 紅在斷言而不是 AttributeError。兩個哨兵不同，也不會和真實原因相同。
_NO_FALLBACK_FIELD = "（Parsed 沒有 yaml_fallback 欄位）"
_NO_FALLBACK_REASON = "（core/parse 沒有這個原因常數）"


def _fallback_of(parsed):
    return getattr(parsed, "yaml_fallback", _NO_FALLBACK_FIELD)


def _fallback_reason(name):
    return getattr(core_parse, name, _NO_FALLBACK_REASON)


@pytest.mark.parametrize("text", list(_KEPT_SPELLINGS.values()), ids=list(_KEPT_SPELLINGS))
def test_lines_written_as_they_were_did_not_fall_back(text):
    parsed = _with_n_changed(text)

    dump(parsed)

    assert _fallback_of(parsed) == ""


# 改的值緊貼著 ruamel 改寫過的寫法：`1_000.5`（ruamel 寫 `01000.5`）
# 改成 `10000.5`。推論逐字合併會拼出
# `1_000.5`（值 1000.5），寫出前的核對要擋下、整份照 ruamel 寫。
_NEXT_TO_A_RESPELLING = "a: 0b101\nb: 1_000.5\nc: 2001-12-14\nn: 1\n"


def _with_b_changed():
    parsed = parse(_NEXT_TO_A_RESPELLING, "yaml")
    set_value(parsed, "b", 10000.5)
    return parsed


def test_a_value_changed_next_to_a_respelling_reads_back_as_sent():
    read_back = values(parse(dump(_with_b_changed()), "yaml"))

    assert _typed(read_back["b"]) == (float, 10000.5)


def test_a_merge_that_reads_back_differently_falls_back_and_says_why():
    parsed = _with_b_changed()

    dump(parsed)

    assert _fallback_of(parsed) == _fallback_reason("FALLBACK_MISMATCH")


def test_a_crlf_file_keeps_its_line_endings_when_a_value_changes():
    text = "p: { x: 1, y: 2 }\r\nn: 1\r\n"

    assert dump(_with_n_changed(text)) == text.replace("n: 1\r\n", "n: 2\r\n")


# CRLF 的檔每一行都和 ruamel 的寫出（LF）不同，整份成一段要逐字合併；
# 超過上限就照 ruamel 寫，並說明原因。
_CRLF_LONG = "".join(f"k{index}: 1\r\n" for index in range(600)) + "n: 1\r\n"


def test_a_long_crlf_file_falls_back_and_says_why():
    parsed = _with_n_changed(_CRLF_LONG)

    dump(parsed)

    assert _fallback_of(parsed) == _fallback_reason("FALLBACK_TOO_LONG")


# 很多一樣的行（1100 個 `- a`）：difflib 的 autojunk 預設會把出現超過 1% 的行當「熱門」，
# 不拿它當對齊的起點。這份檔裡原文和 ruamel 寫出的共同行只有那些熱門行
# （頭尾的 `---`、`{ x: 1, y: 2 }` 都被 ruamel 改寫），對不齊就整份成一段、超過逐字合併上限、回退。
# `core/text_merge` 刻意關掉 autojunk：這兩則守住那個選擇。
_MANY_SAME_LINES = "---\n" + "- a\n" * 1100 + "- { x: 1, y: 2 }\n"


def _with_first_item_changed():
    parsed = parse(_MANY_SAME_LINES, "yaml")
    set_value(parsed, "[0]", "b")
    return parsed


def test_a_long_file_of_identical_lines_changes_only_the_changed_line():
    expected = _MANY_SAME_LINES.replace("---\n- a\n", "---\n- b\n", 1)

    assert dump(_with_first_item_changed()) == expected


def test_a_long_file_of_identical_lines_does_not_fall_back():
    parsed = _with_first_item_changed()

    dump(parsed)

    assert _fallback_of(parsed) == ""


# ── F9：改了別的值，沒改的部分照原寫法寫回（人工驗收 U21、U36，T6 末三列）──────────────
# 用的是驗收時真的進版過的檔（cm-verify/accept.sh 準備的內容，逐字照抄；雜湊與驗收環境的原檔相同）。
# 期望值＝原檔只換掉被改的那幾行，被改的行取自驗收時目標檔實際寫出的樣子；送進 set_value 的路徑與值
# 照介面實際送的（數字經 JSON 送來，1.0 到這裡是 1；清單送最外層的整個清單）。一律逐行比對。

_ACCEPT_ROBOT_YAML = (  # sha256 854ae57f…：準備時的 robot.yaml
    "# 驗收用：機器人參數（U07、U19–U26、U29、U31、U33、U34、U36）\n"
    "robot:\n"
    "  name: accept-bot      # 字串\n"
    "  enabled: true         # 布林\n"
    "  max_vel: 0.55         # 小數（公尺／秒）\n"
    "  min_vel: 0.1\n"
    "  retries: 3            # 整數\n"
    "  mode: normal          # 選項：normal／safe／fast（schema 設好之後才有下拉）\n"
    "ports: [8101, 8102]\n"
    "stages:\n"
    "  - name: alpha\n"
    "    ports: [8201, 8202]\n"
    "  - name: beta\n"
    "    ports: [8301]\n"
    "notes: null             # 型別未知：未結構化編輯（U36）\n"
)

# sha256 c83e7038…：U36 動手前的 robot.yaml（U21 已把 notes 寫成空白、U29 把 max_vel 改成 1.5）。
_ROBOT_YAML_BEFORE_U36 = (
    _ACCEPT_ROBOT_YAML.replace("  max_vel: 0.55         #", "  max_vel: 1.5          #")
    .replace("  retries: 3            #", "  retries: 5            #")
    .replace("notes: null             #", "notes:                  #")
)

_ACCEPT_SENSOR_JSON = (  # sha256 5ac89d1b…：準備時的 sensor.json
    "{\n"
    '  "sensor": "lidar",\n'
    '  "enabled": true,\n'
    '  "rate_hz": 10,\n'
    '  "range_m": 12.5,\n'
    '  "max_vel": 0.55,\n'
    '  "filters": ["median", "voxel"]\n'
    "}\n"
)


def _lines(text):
    return text.splitlines(keepends=True)


def test_a_yaml_null_round_trips_as_written():
    # 沒改任何值也一樣：`notes: null` 不能變成 `notes:`（F9 的根源在寫回空值，不在改值）。
    assert _lines(dump(parse(_ACCEPT_ROBOT_YAML, "yaml"))) == _lines(_ACCEPT_ROBOT_YAML)


def test_an_empty_yaml_null_round_trips_as_written():
    # 寫成空白的空值仍是空白——「一律寫成 null」不算修好，那是反方向改寫沒改的行。
    text = "spare:\nb: 1\n"

    assert _lines(dump(parse(text, "yaml"))) == _lines(text)


def test_changing_other_yaml_values_keeps_an_untouched_null_as_written():
    # U21：只改 max_vel 與 retries，沒改的 `notes: null` 照原寫法寫回。
    parsed = parse(_ACCEPT_ROBOT_YAML, "yaml")

    set_value(parsed, "robot.max_vel", 1)
    set_value(parsed, "robot.retries", 5)

    expected = _ACCEPT_ROBOT_YAML.replace(
        "  max_vel: 0.55         #", "  max_vel: 1.0          #"
    ).replace("  retries: 3            #", "  retries: 5            #")
    assert _lines(dump(parsed)) == _lines(expected)


def test_replacing_a_list_keeps_its_untouched_parts_line_by_line():
    # U36：介面改了 alpha 的 ports，送出的是頂層 ports 與最外層的整個 stages。被改的 alpha
    # ports 寫成一行或分行這次不規定（使用者記為觀察）；它前後沒改的每一行都要逐字不動，
    # 包括 beta 的 `ports: [8301]` 與空白的 `notes:`。
    parsed = parse(_ROBOT_YAML_BEFORE_U36, "yaml")

    set_value(parsed, "ports", [8103, 8102])
    set_value(
        parsed,
        "stages",
        [{"name": "alpha", "ports": [8203, 8202]}, {"name": "beta", "ports": [8301]}],
    )

    before = _lines(_ROBOT_YAML_BEFORE_U36.replace("ports: [8101, 8102]", "ports: [8103, 8102]"))
    alpha_ports = before.index("    ports: [8201, 8202]\n")
    head, tail = before[:alpha_ports], before[alpha_ports + 1 :]
    out = _lines(dump(parsed))
    assert (out[: len(head)], out[len(out) - len(tail) :]) == (head, tail)


def test_changing_a_json_value_keeps_untouched_lines_as_written():
    # sensor.json 只改 rate_hz：一行的 filters 陣列仍是原本那一行，其餘各行逐位元組不動。
    parsed = parse(_ACCEPT_SENSOR_JSON, "json")

    set_value(parsed, "rate_hz", 30)

    expected = _ACCEPT_SENSOR_JSON.replace('"rate_hz": 10', '"rate_hz": 30')
    assert _lines(dump(parsed)) == _lines(expected)


def test_changing_two_json_values_keeps_a_multi_line_array_as_written():
    # 分行的陣列照原本的換行、縮排、排列（json.dumps 會一項一行，收成一行也不對）；
    # 介面存草稿時對每條路徑依序 set_value，連改兩個值也只有那兩行不同。
    text = (
        '{\n  "rate_hz": 10,\n  "filters": [\n    "median", "voxel"\n  ],\n  "range_m": 12.5\n}\n'
    )
    parsed = parse(text, "json")

    set_value(parsed, "rate_hz", 30)
    set_value(parsed, "range_m", 15.5)

    expected = text.replace('"rate_hz": 10', '"rate_hz": 30').replace(
        '"range_m": 12.5', '"range_m": 15.5'
    )
    assert _lines(dump(parsed)) == _lines(expected)


# ── #401：改了別的值，沒動過的時間戳照原文寫回 ─────────────────────────────────────
# #334 的 spike 經實際 API 量到的寫法：帶小數秒的兩種時間戳（小寫 `t`；空白分隔加 `-5`），其中一個在
# 清單裡。同一份檔另有三種沒被改寫的寫法（`Z`、沒有時區、日期）與一個整數。

_TIMESTAMPS_YAML = (
    "ts: 2001-12-14t21:59:43.10-05:00\n"
    "sp: 2001-12-14 21:59:43.10 -5\n"
    "utc: 2001-12-14T21:59:43Z\n"
    "naive: 2001-12-14 21:59:43\n"
    "d: 2001-12-14\n"
    "n: 1\n"
    "l: [2001-12-14t21:59:43.10-05:00, 2001-12-14, 1]\n"
)

# 改了哪一個值：流程 A 只改 n；流程 C 把 ts 改成另一個字串（issue #401 的現象）。
_TIMESTAMP_EDITS = pytest.mark.parametrize(
    ("path", "value"),
    [("n", 2), ("ts", "2001-12-15T00:00:00Z")],
    ids=["change-n", "change-ts-to-a-string"],
)


def _lines_other_than(text, key):
    return [line for line in _lines(text) if not line.startswith(f"{key}:")]


@_TIMESTAMP_EDITS
def test_changing_another_yaml_value_keeps_untouched_timestamps_as_written(path, value):
    # 被改那一行怎麼寫由函式庫決定（T6），其餘每一行照原文——包括 `sp` 與清單 `l` 裡的時間戳。
    parsed = parse(_TIMESTAMPS_YAML, "yaml")

    set_value(parsed, path, value)

    assert _lines_other_than(dump(parsed), path) == _lines_other_than(_TIMESTAMPS_YAML, path)


def test_yaml_timestamps_read_back_the_same_values_and_types_after_another_value_changes():
    # 只改 n，寫出後再讀：時間戳、日期仍是原本的時刻、時區位移與種類（期望值照 YAML timestamp
    # 的寫法：`.10` 是 0.1 秒、`-5` 是 UTC-5、`Z` 是 UTC、沒寫時區的是不帶時區的時刻）。
    parsed = parse(_TIMESTAMPS_YAML, "yaml")
    set_value(parsed, "n", 2)

    read_back = values(parse(dump(parsed), "yaml"))

    moment = datetime(2001, 12, 14, 21, 59, 43, 100000, tzinfo=timezone(timedelta(hours=-5)))
    day = date(2001, 12, 14)
    expected = {
        "ts": moment,
        "sp": moment,
        "utc": datetime(2001, 12, 14, 21, 59, 43, tzinfo=UTC),
        "naive": datetime(2001, 12, 14, 21, 59, 43),
        "d": day,
        "n": 2,
        "l": [moment, day, 1],
    }
    assert _typed(read_back) == _typed(expected)


@pytest.mark.parametrize(
    "value",
    ["2001-12-15T00:00:00Z", datetime(2001, 12, 15, tzinfo=UTC)],
    ids=["to-a-string", "to-another-moment"],
)
def test_a_changed_timestamp_is_written_as_the_new_value_not_the_original_spelling(value):
    # 照原文寫回只給沒動過的時間戳：改成字串（介面送來的樣子）或另一個時刻，讀回的是新值與它的種類。
    parsed = parse(_TIMESTAMPS_YAML, "yaml")
    set_value(parsed, "ts", value)

    read_back = values(parse(dump(parsed), "yaml"))["ts"]

    assert _typed(read_back) == _typed(value)


# ── F9 的邊界：介面送回整個清單時常見的幾種改法，沒改的部分都逐行不動 ──────────────
# 介面的清單操作（web/index.html）：改值、刪一項、上下移、新增時複製最後一項。每一種送來的都是
# 最外層的整個清單。新增的那一項怎麼寫這次不規定，只比對它以外的行。

_STAGES_YAML = (
    "stages:\n"
    "  - name: alpha  # 主線\n"
    "    ports: [8201, 8202]\n"
    "    gain: 1.00\n"
    "  - name: beta   # 備援\n"
    "    ports: [8301]\n"
    "    gain: 2.50\n"
)


def test_removing_one_element_and_changing_another_keeps_the_survivors_own_writing():
    # 刪掉 alpha、同時把 beta 的 gain 改成 3（介面送整數）：beta 帶著自己的註解與一行的 ports，
    # 被改的 gain 寫出帶小數點。
    parsed = parse(_STAGES_YAML, "yaml")

    set_value(parsed, "stages", [{"name": "beta", "ports": [8301], "gain": 3}])

    expected = "stages:\n  - name: beta   # 備援\n    ports: [8301]\n    gain: 3.0\n"
    assert _lines(dump(parsed)) == _lines(expected)


def test_swapping_two_elements_moves_each_with_its_own_comment_and_writing():
    # 上下移：兩項都沒改（介面把 1.00 送成 1、2.50 送成 2.5），各自帶著註解、一行的 ports、
    # `2.50` 與 `1.00` 的寫法換位置。
    parsed = parse(_STAGES_YAML, "yaml")

    set_value(
        parsed,
        "stages",
        [
            {"name": "beta", "ports": [8301], "gain": 2.5},
            {"name": "alpha", "ports": [8201, 8202], "gain": 1},
        ],
    )

    expected = (
        "stages:\n"
        "  - name: beta   # 備援\n"
        "    ports: [8301]\n"
        "    gain: 2.50\n"
        "  - name: alpha  # 主線\n"
        "    ports: [8201, 8202]\n"
        "    gain: 1.00\n"
    )
    assert _lines(dump(parsed)) == _lines(expected)


def test_appending_a_copy_of_the_last_element_keeps_every_existing_line():
    # 新增＝複製最後一項附在後面：原有的每一行逐字不動，新的那一項接在後面（怎麼寫不規定）。
    parsed = parse(_STAGES_YAML, "yaml")

    beta = {"name": "beta", "ports": [8301], "gain": 2.5}
    set_value(parsed, "stages", [{"name": "alpha", "ports": [8201, 8202], "gain": 1}, beta, beta])

    original = _lines(_STAGES_YAML)
    assert _lines(dump(parsed))[: len(original)] == original


def test_sending_a_list_back_unchanged_keeps_a_nested_mixed_number_list_as_written():
    # 沒改的 `[1, 0.5]` 不能因為「有一項是 double 就全轉」的清單規則變成 `[1.0, 0.5]`。
    text = "items:\n  - w: [1, 0.5]\n    tag: a\n"
    parsed = parse(text, "yaml")

    set_value(parsed, "items", [{"w": [1, 0.5], "tag": "a"}])

    assert _lines(dump(parsed)) == _lines(text)


def test_a_null_inside_a_list_element_survives_removing_a_sibling():
    parsed = parse(
        "stages:\n  - name: alpha\n    extra: null\n  - name: beta\n    extra: null\n", "yaml"
    )

    set_value(parsed, "stages", [{"name": "beta", "extra": None}])

    assert _lines(dump(parsed)) == _lines("stages:\n  - name: beta\n    extra: null\n")


def test_a_changed_string_in_a_list_keeps_its_quotes():
    # 引號不能掉：`'auto'` 寫成裸字 auto 無妨，但 `'on'`／`'off'` 這類裸字用 YAML 1.1 讀的 ROS
    # 會當成布林——被改的字串沿用原本那一項的引號。
    parsed = parse("modes: ['on', 'off']\n", "yaml")

    set_value(parsed, "modes", ["on", "auto"])

    assert dump(parsed) == "modes: ['on', 'auto']\n"


def test_null_list_items_and_a_key_named_null_round_trip_as_written():
    text = "l:\n  - null  # 空\n  - 1\nspare:\nnull: 1\n"

    assert _lines(dump(parse(text, "yaml"))) == _lines(text)


def test_a_null_next_to_a_merge_key_round_trips_as_written():
    text = "base: &b\n  k: 1\nder:\n  <<: *b\n  m: null\n"

    assert _lines(dump(parse(text, "yaml"))) == _lines(text)


def test_setting_a_null_to_none_again_keeps_it_written_as_null():
    parsed = parse("a: null\nb: 1\n", "yaml")

    set_value(parsed, "a", None)
    set_value(parsed, "b", 2)

    assert dump(parsed) == "a: null\nb: 2\n"


_STAGES_JSON = (
    "{\n"
    '  "stages": [\n'
    '    {"name": "alpha", "ports": [8201, 8202]},\n'
    "    {\n"
    '      "name": "beta",\n'
    '      "gain": 1.0\n'
    "    }\n"
    "  ]\n"
    "}\n"
)


def test_removing_the_first_json_element_keeps_the_others_byte_identical():
    parsed = parse(_STAGES_JSON, "json")

    set_value(parsed, "stages", [{"name": "beta", "gain": 1}])

    expected = _STAGES_JSON.replace('    {"name": "alpha", "ports": [8201, 8202]},\n', "")
    assert _lines(dump(parsed)) == _lines(expected)


def test_appending_to_a_json_list_keeps_everything_before_it_as_written():
    # 新增的項接在最後一項之後：之前的原文一字不差（最後一項後面多一個逗號是 json 語法要的）。
    parsed = parse(_STAGES_JSON, "json")

    alpha = {"name": "alpha", "ports": [8201, 8202]}
    set_value(parsed, "stages", [alpha, {"name": "beta", "gain": 1}, {"name": "beta", "gain": 1}])

    kept = _STAGES_JSON[: _STAGES_JSON.index("    }\n") + len("    }")]
    assert dump(parsed).startswith(kept + ",")


def test_growing_a_crlf_json_list_keeps_crlf_line_endings():
    text = '{\r\n  "l": [\r\n    1,\r\n    2\r\n  ]\r\n}\r\n'
    parsed = parse(text, "json")

    set_value(parsed, "l", [1, 2, 3])

    assert dump(parsed) == '{\r\n  "l": [\r\n    1,\r\n    2,\r\n    3\r\n  ]\r\n}\r\n'


def test_rewriting_a_tab_indented_json_list_keeps_tabs():
    text = '{\n\t"l": [\n\t\t{\n\t\t\t"a": 1\n\t\t}\n\t]\n}\n'
    parsed = parse(text, "json")

    set_value(parsed, "l", [{"a": 1}, {"a": 2}])

    expected = '{\n\t"l": [\n\t\t{\n\t\t\t"a": 1\n\t\t},\n\t\t{\n\t\t\t"a": 2\n\t\t}\n\t]\n}\n'
    assert dump(parsed) == expected


def test_editing_a_duplicated_json_key_changes_the_occurrence_values_reads():
    # json.loads 取後者；改到的也是後者，values() 讀到的才是改過的值。
    parsed = parse('{"a": 1, "b": 2, "a": 3}', "json")

    set_value(parsed, "a", 9)

    assert dump(parsed) == '{"a": 1, "b": 2, "a": 9}'


def test_a_json_path_below_a_scalar_raises_a_named_error_naming_the_path():
    parsed = parse('{"a": 1}', "json")

    with pytest.raises(UnknownPath) as exc:
        set_value(parsed, "a.b", 2)

    assert "a.b" in str(exc.value)


def test_reordering_a_list_of_scalars_moves_each_end_of_line_comment_with_its_item():
    # 純量清單的行尾註解記在清單身上、以位置為索引：調序後要跟著那一項走，不能留在原位置。
    parsed = parse("recovery:\n  - spin  # 先轉\n  - wait  # 再等\n", "yaml")

    set_value(parsed, "recovery", ["wait", "spin"])

    assert _lines(dump(parsed)) == _lines("recovery:\n  - wait  # 再等\n  - spin  # 先轉\n")


# ── 審查補上的情境：json 清單按值配對、只有一項的清單新增、介面重排了鍵、只改了種類 ──────────


def test_changing_a_value_inside_a_json_list_changes_only_that_line():
    # 介面改 json 清單裡的一個值，送回的是長度相同的整個清單：只有那一行不同，int 送來的寫成 2.0。
    parsed = parse(_STAGES_JSON, "json")

    alpha = {"name": "alpha", "ports": [8201, 8202]}
    set_value(parsed, "stages", [alpha, {"name": "beta", "gain": 2}])

    expected = _STAGES_JSON.replace('"gain": 1.0', '"gain": 2.0')
    assert _lines(dump(parsed)) == _lines(expected)


def test_swapping_json_elements_moves_each_as_written():
    parsed = parse(_STAGES_JSON, "json")

    alpha = {"name": "alpha", "ports": [8201, 8202]}
    set_value(parsed, "stages", [{"name": "beta", "gain": 1}, alpha])

    expected = (
        "{\n"
        '  "stages": [\n'
        "    {\n"
        '      "name": "beta",\n'
        '      "gain": 1.0\n'
        "    },\n"
        '    {"name": "alpha", "ports": [8201, 8202]}\n'
        "  ]\n"
        "}\n"
    )
    assert _lines(dump(parsed)) == _lines(expected)


def test_removing_one_json_element_and_changing_another_keeps_the_survivors_untouched_lines():
    # 刪掉 alpha、把 beta 改名：beta 沒改的 `"gain": 2.50` 照原寫法，只有改名那一行不同。
    text = (
        "{\n"
        '  "stages": [\n'
        '    {"name": "alpha", "gain": 1.0},\n'
        "    {\n"
        '      "name": "beta",\n'
        '      "gain": 2.50\n'
        "    }\n"
        "  ]\n"
        "}\n"
    )
    parsed = parse(text, "json")

    set_value(parsed, "stages", [{"name": "beta2", "gain": 2.5}])

    expected = (
        '{\n  "stages": [\n    {\n      "name": "beta2",\n      "gain": 2.50\n    }\n  ]\n}\n'
    )
    assert _lines(dump(parsed)) == _lines(expected)


def test_appending_to_a_one_element_json_list_keeps_the_existing_element_as_written():
    # 只有一項時按新增（複製最後一項）：原本那一項仍是一行，一行的 ports 也不被拆開。
    text = '{\n  "stages": [\n    {"name": "alpha", "ports": [8201, 8202]}\n  ]\n}\n'
    parsed = parse(text, "json")

    alpha = {"name": "alpha", "ports": [8201, 8202]}
    set_value(parsed, "stages", [alpha, alpha])

    assert dump(parsed).startswith(
        '{\n  "stages": [\n    {"name": "alpha", "ports": [8201, 8202]},'
    )


def test_json_object_keys_sent_back_in_another_order_count_as_unchanged():
    # JS 物件把數字樣子的鍵排到前面：鍵與值都沒變就是沒改，原文一字不動。
    text = '{"o": {"name": "a", "10": 1.0, "2": 2}, "x": 1}'
    parsed = parse(text, "json")

    set_value(parsed, "o", {"2": 2, "10": 1, "name": "a"})

    assert dump(parsed) == text


def test_a_new_element_in_a_json_double_list_is_written_with_a_decimal_point():
    parsed = parse('{"gains": [0.5, 1.5]}', "json")

    set_value(parsed, "gains", [0.5, 1.5, 2])

    assert dump(parsed) == '{"gains": [0.5, 1.5, 2.0]}'


def test_appending_to_a_crlf_json_list_of_objects_writes_no_bare_newline():
    text = '{\r\n  "l": [\r\n    {\r\n      "a": 1\r\n    }\r\n  ]\r\n}\r\n'
    parsed = parse(text, "json")

    set_value(parsed, "l", [{"a": 1}, {"a": 2}])

    assert "\n" not in dump(parsed).replace("\r\n", "")


def test_a_changed_yaml_element_keeps_its_key_order_when_keys_come_back_reordered():
    parsed = parse(_STAGES_YAML, "yaml")

    set_value(
        parsed,
        "stages",
        [
            {"gain": 3, "ports": [8201, 8202], "name": "alpha"},
            {"name": "beta", "ports": [8301], "gain": 2.5},
        ],
    )

    expected = _STAGES_YAML.replace("    gain: 1.00\n", "    gain: 3.0\n")
    assert _lines(dump(parsed)) == _lines(expected)


def test_changing_only_the_type_of_a_list_item_is_written():
    # Python 裡 True == 1，寫出來卻是不同的字：只改了種類也算改了。
    parsed = parse("l: [1, 2]\n", "yaml")

    set_value(parsed, "l", [True, 2])

    assert dump(parsed) == "l: [true, 2]\n"


def test_a_reordered_json_object_with_one_changed_value_changes_only_that_value():
    # 鍵被 JS 重排、又改了其中一個值：照原文的鍵順序只換那個值，沒改的 `1.0` 照原寫法。
    parsed = parse('{"o": {"name": "a", "10": 1.0, "2": 2}, "x": 1}', "json")

    set_value(parsed, "o", {"2": 3, "10": 1, "name": "a"})

    assert dump(parsed) == '{"o": {"name": "a", "10": 1.0, "2": 3}, "x": 1}'


# ── F16／F15：set_value 寫入的字串值重新 parse 後讀回相同（值與型別都相同）────────────
# 人工驗收後讀程式發現：ini 的 `_ini_with` 把 `;`／`#` 之後全當註解、新值原樣塞入不加引號，
# 而讀值的 configobj 去引號、吃前後空白、逗號分清單、`#` 起行內註解、`%(name)s` 插值——
# 寫的規則和讀的規則不同，寫進去的和讀回來的就不一樣。預期值一律是「寫進去的那個字串」。
# 無法無損表示的值（ini 含換行、含兩種三引號）要具名拒絕、文件一個位元組都不變，不靜默轉換。

_INI_ONE_KEY = "[s]\nname = v\n"


def _read_back_ini(text: str, value: str) -> tuple[str, object]:
    parsed = parse(text, "ini")
    set_value(parsed, "s.name", value)
    out = dump(parsed)
    return out, values(parse(out, "ini"))["s"]["name"]


def _unrepresentable():
    found = getattr(core_errors, "UnrepresentableValue", None)
    assert found is not None, "core.errors 還沒有 UnrepresentableValue（無法無損表示的值）"
    return found


def test_ini_a_value_containing_a_semicolon_is_replaced_whole_not_kept_as_a_comment():
    # F16-1：`a;b` 整個是值（configobj 不把 `;` 當行內註解），改成 abc 不能留下 `;b`。
    _, read = _read_back_ini("[s]\nname = a;b\n", "abc")
    assert read == "abc"


def test_ini_a_new_value_containing_a_hash_reads_back_whole_and_keeps_the_inline_comment():
    # F16-2：值裡的 `#` 不能變成註解；原本的行內註解 `#c` 要留著。
    out, read = _read_back_ini("[s]\nname = a #c\n", "x#y")
    assert (read, "#c" in out) == ("x#y", True)


def test_ini_a_new_value_keeps_its_leading_and_trailing_whitespace():
    # F16-3：前後空白是值的一部分（configobj 的規則是加引號才保得住）。
    _, read = _read_back_ini('[s]\nname = "a b"\n', " a b ")
    assert read == " a b "


def test_ini_a_new_value_containing_double_quotes_reads_back():
    # F16-4：值裡有一種引號，要用另一種引號包起來，讀回才相同、檔案才解析得了。
    _, read = _read_back_ini(_INI_ONE_KEY, 'say "hi"')
    assert read == 'say "hi"'


def test_ini_a_new_value_containing_a_comma_stays_one_string():
    # F16-5：configobj 把沒加引號的逗號當清單分隔；寫回要讓它讀成一個字串，型別不能變。
    _, read = _read_back_ini(_INI_ONE_KEY, "a, b")
    assert (read, isinstance(read, str)) == ("a, b", True)


def test_ini_a_new_value_containing_a_backslash_reads_back():
    # F16-6：反斜線不是跳脫（configobj 預設不處理）；寫回不得被吃掉或加倍。
    _, read = _read_back_ini(_INI_ONE_KEY, "C:\\dir\\x")
    assert read == "C:\\dir\\x"


def test_ini_a_new_value_that_looks_like_interpolation_reads_back_literally():
    # F16-7：`%(x)s` 是字面，不是插值；`100%` 也只是字。
    text = "[s]\nx = 1\nname = v\n"
    first, _ = _read_back_ini(text, "%(x)s")
    _, second = _read_back_ini(text, "100%")
    assert (values(parse(first, "ini"))["s"]["name"], second) == ("%(x)s", "100%")


def test_ini_a_new_value_containing_a_newline_is_refused_and_the_document_is_unchanged():
    # F16-8／B1：ini 不支援多行值；塞換行會把下一行變成壞行。要具名拒絕、文件不動。
    parsed = parse(_INI_ONE_KEY, "ini")
    with pytest.raises(_unrepresentable()):
        set_value(parsed, "s.name", "a\nb")
    assert dump(parsed) == _INI_ONE_KEY


def test_ini_a_value_with_both_kinds_of_triple_quotes_is_refused_and_the_document_is_unchanged():
    # configobj 文件：同時含兩種三引號的值沒有安全的引號寫法——無法無損表示就拒絕。
    parsed = parse(_INI_ONE_KEY, "ini")
    with pytest.raises(_unrepresentable()):
        set_value(parsed, "s.name", "a'''b\"\"\"c")
    assert dump(parsed) == _INI_ONE_KEY


def test_ini_the_semicolon_belongs_to_the_value_and_the_hash_after_a_space_is_the_comment():
    # F16-13：`a;b #c` 的值是 `a;b`、註解是 `#c`——改值後寫出的那一行要是 `name = abc #c`。
    out, read = _read_back_ini("[s]\nname = a;b #c\n", "abc")
    assert (out, read) == ("[s]\nname = abc #c\n", "abc")


def test_ini_an_existing_triple_quoted_multiline_value_survives_editing_another_key():
    # B1 的另一半：原本就有的三引號多行值不碰它、改別的鍵不能連帶壞掉或被拒絕（F16-9）。
    text = "[s]\nnotes = '''a\nb'''\ncount = 1\n"
    parsed = parse(text, "ini")
    set_value(parsed, "s.count", "2")
    out = dump(parsed)
    assert (out, values(parse(out, "ini"))["s"]["notes"]) == (text.replace("= 1", "= 2"), "a\nb")


_AWKWARD = ' a\nb, "c" #d \\e;f \'g\' 100% '


@pytest.mark.parametrize(
    ("fmt", "text", "untouched"),
    [
        ("yaml", "name: v\ncount: 1\n", "count: 1\n"),
        ("json", '{"name": "v", "count": 1}\n', '"count": 1'),
        ("toml", 'name = "v"\ncount = 1\n', "count = 1\n"),
    ],
)
def test_a_string_with_newlines_quotes_hashes_and_commas_reads_back_the_same(fmt, text, untouched):
    # F15 的下游：三種格式都有無損寫法，寫法由函式庫定、值不能變；沒改的行照舊。
    parsed = parse(text, fmt)
    set_value(parsed, "name", _AWKWARD)
    out = dump(parsed)
    assert (values(parse(out, fmt))["name"], untouched in out) == (_AWKWARD, True)


# ── T6：語法錯誤說原因與修法（第 7 批 F2）────────────────────────────────────
# 解析器自己說得出原因（少逗號、縮排、沒冒號…），不能丟掉只剩「修正該行的語法後重試」；
# 格式選錯時該改的是格式選擇，不是檔案——列出解析得過的候選、不挑一個。


def _syntax(text: str, fmt: str) -> SyntaxParse:
    with pytest.raises(SyntaxParse) as caught:
        parse(text, fmt)
    return caught.value


def test_json_missing_comma_names_the_reason_and_suggests_the_comma():
    error = _syntax('{"a": 1 "b": 2}\n', "json")

    assert (
        "Expecting ',' delimiter" in error.reason,
        "少了逗號" in error.suggestion,
        str(error).count("（第"),
    ) == (True, True, 1)


def test_json_unquoted_key_suggests_double_quotes():
    error = _syntax("{not: valid\n", "json")

    assert "雙引號" in error.suggestion


def test_yaml_bad_indent_names_the_reason_and_suggests_indentation():
    error = _syntax("key: value\n  bad: indent\n", "yaml")

    assert (
        "mapping values are not allowed here" in error.reason,
        "縮排" in error.suggestion,
        error.line,
    ) == (True, True, 2)


def test_yaml_unclosed_flow_sequence_suggests_closing_it():
    error = _syntax("a: [1, 2\nb: 3\n", "yaml")

    assert "沒有閉合" in error.suggestion


def test_toml_with_a_colon_suggests_the_key_equals_value_form():
    # 內容要是別的格式也解析不過（`a: 1\nb: 2` 是合法 yaml，會改成候選句），才看得到分類建議。
    error = _syntax("a: 1\nb\n", "toml")

    assert "key = value" in error.suggestion


def test_ini_line_without_equals_suggests_the_key_equals_value_form():
    error = _syntax("[s]\nkey\n", "ini")

    assert "key = value" in error.suggestion


def test_a_reason_with_control_characters_is_escaped_readably():
    # 解析器把壞掉的那一行回顯時，控制字元不能原樣進訊息（偽造換行）。
    error = _syntax("[s]\nke\x01y\n", "ini")

    assert ("\x01" in error.reason, "\\x01" in error.reason) == (False, True)


def test_other_formats_that_parse_lists_the_candidates_without_yaml_when_json_parses():
    cases = {
        # toml 的 key = value 行也是合法的 ini：兩個候選都列、不挑
        ('name = "x"\ncount = 3\n', "json"): ("toml", "ini"),
        # yaml 也解析得過，但 JSON 是 YAML 子集，不列
        ('{"a": 1}\n', "toml"): ("json",),
        ("a: 1\nb: 2\n", "toml"): ("yaml",),
        ("a: [1, 2\nb: 3\n", "yaml"): (),  # 真的壞掉：沒有候選
    }

    assert {key: core_parse.other_formats_that_parse(*key) for key in cases} == cases


# ── #515：JSON 的 NaN、Infinity、-Infinity 具名拒絕，讀與寫都一樣 ─────────────────────
# 這三個字不是 JSON（RFC 8259），別的解析器拒絕、Python 照收；取單筆內容還把那個值給成
# null（run 47732066823）。讀到就是語法錯誤，指出那個字的行與欄；建議是改值那一句，不換成
# 格式候選句（F2 的例外，協調工作階段 12/7 定：照 yaml 讀這幾個字會變成字串）。新值有
# nan、inf 也具名拒絕，文件不動。修之前照收，輔助回 None／False，紅在斷言。


def _json_refused_at(text: str, name: str, column: int) -> tuple[object, ...] | None:
    """json 解析被拒時的（行, 原因指名「name」, 原因含「（欄 column）」, 建議是改值那一句,
    建議有沒有「改選」, 「（第」出現幾次）；照收回 None。"""
    try:
        parse(text, "json")
    except SyntaxParse as error:
        return (
            error.line,
            f"「{name}」" in error.reason,
            f"（欄 {column}）" in error.reason,
            "改成數字、字串或 null" in error.suggestion,
            "改選" in error.suggestion,
            str(error).count("（第"),
        )
    return None


def test_json_nan_is_refused_as_a_syntax_error_at_its_line_and_column():
    # `NaN` 的第一個字元在第 1 行第 7 欄；照 yaml 讀得過，建議不能換成「內容也可解析為 yaml」。
    refused = _json_refused_at('{"a": NaN, "b": 1}\n', "NaN", 7)

    assert refused == (1, True, True, True, False, 1)


@pytest.mark.parametrize(
    ("text", "name", "line", "column"),
    [
        pytest.param('{"a": Infinity, "b": 1}\n', "Infinity", 1, 7, id="infinity"),
        pytest.param('{"a": -Infinity, "b": 1}\n', "-Infinity", 1, 7, id="minus-infinity"),
        pytest.param('{"a": [1, NaN]}\n', "NaN", 1, 11, id="in-an-array"),
        pytest.param('{"a": {"b": NaN}}\n', "NaN", 1, 13, id="in-a-nested-object"),
        pytest.param('{\n  "a": 1,\n  "b": NaN\n}\n', "NaN", 3, 8, id="on-line-3"),
        # 字串裡（含跳脫的引號）拼出的 NaN 不算：欄要對到字串外的那一個。
        pytest.param(
            '{"s": "say \\"NaN\\"", "b": NaN}\n', "NaN", 1, 27, id="after-a-string-spelling-it"
        ),
    ],
)
def test_json_nan_and_infinity_elsewhere_are_refused_the_same_way(text, name, line, column):
    assert _json_refused_at(text, name, column) == (line, True, True, True, False, 1)


def _json_write_refused(text: str, path: str, value: object) -> tuple[bool, str]:
    """（`set_value` 有沒有丟 `UnrepresentableValue`, 之後的文件全文）。"""
    parsed = parse(text, "json")
    try:
        set_value(parsed, path, value)
    except core_errors.UnrepresentableValue:
        return True, dump(parsed)
    return False, dump(parsed)


@pytest.mark.parametrize(
    ("text", "path", "value"),
    [
        pytest.param('{"a": 1.5}\n', "a", float("nan"), id="nan"),
        pytest.param('{"a": 1.5}\n', "a", float("inf"), id="inf"),
        pytest.param('{"a": 1.5}\n', "a", float("-inf"), id="minus-inf"),
        # 清單裡新增的那一項、物件裡的一個成員也算（擋「只檢查最外層」的錯修法）。
        pytest.param('{"a": [1.5]}\n', "a", [1.5, float("nan")], id="in-a-list"),
        pytest.param('{"a": {"b": 1.5}}\n', "a", {"b": float("nan")}, id="in-an-object"),
    ],
)
def test_a_json_value_set_to_nan_or_infinity_is_refused_and_the_document_is_unchanged(
    text, path, value
):
    assert _json_write_refused(text, path, value) == (True, text)


def test_legal_json_numbers_are_still_read_and_written_as_written():
    # 護欄：小數點、負零、指數、超出 64 位元的整數照舊接受；改別的值時照原文寫。
    text = '{"a": 1.0, "b": -0, "c": 1e10, "d": 123456789012345678901234567890, "e": 1}\n'
    parsed = parse(text, "json")
    set_value(parsed, "e", 2)

    assert dump(parsed) == text.replace('"e": 1}', '"e": 2}')


def test_json_1e400_is_still_accepted_and_kept_as_written():
    # 護欄：`1e400` 讀成 inf，要不要擋另判（#515「不在這張」）；修法不可順手擋掉——解析
    # 照收，改別的值時它照原文寫。
    parsed = parse('{"a": 1e400, "b": 1}\n', "json")
    set_value(parsed, "b", 2)

    assert dump(parsed) == '{"a": 1e400, "b": 2}\n'


def test_json_strings_spelled_nan_or_infinity_stay_strings():
    # 護欄：字串 "NaN"、"Infinity" 照舊讀成字串，改成字串 "-Infinity" 也照寫。
    parsed = parse('{"a": "NaN", "b": "Infinity"}\n', "json")
    read = values(parsed)
    set_value(parsed, "b", "-Infinity")

    assert (read, dump(parsed)) == (
        {"a": "NaN", "b": "Infinity"},
        '{"a": "NaN", "b": "-Infinity"}\n',
    )


def test_other_json_syntax_errors_still_suggest_the_formats_that_parse():
    # 護欄：F2 的例外只給這三個字；其他語法錯誤照舊換成格式候選句。
    error = _syntax("a: 1\n", "json")

    assert error.suggestion == "內容也可解析為 yaml，請確認是否應改選"


# ── #402：寫法不合法的數字、日曆上不存在的日期 ─────────────────────────────────
# #334 的 spike 量到的 9 個字樣：ruamel 把它們認成整數、浮點或時間戳，轉換時才失敗，
# 拋出裸 IndexError／ValueError，沒有行號。讀取流程照 issue 量的寫法：parse 之後取值。

_UNREADABLE_SCALARS = pytest.mark.parametrize(
    "written",
    [
        "0b_",  # 二進位、十六進位、八進位只有前綴、沒有數字
        "0x_",
        "0o_",
        "._",  # 只有小數點、沒有數字
        "2001-02-30",  # 2 月沒有 30 日
        "0000-01-01",  # 沒有 0 年
        "2001-13-01T00:00:00",  # 沒有 13 月
        "2001-12-14 24:00:00",  # 時是 0～23
        "2001-12-14 23:59:60",  # 秒是 0～59
    ],
)


def _read_error(text: str, fmt: str) -> SyntaxParse:
    with pytest.raises(SyntaxParse) as caught:
        values(parse(text, fmt))
    return caught.value


@_UNREADABLE_SCALARS
def test_a_yaml_value_unreadable_as_a_number_or_date_raises_a_parse_error_at_its_line(written):
    # 壞掉的值寫在第 2 行：行號要指到它，不是第 1 行，也不是沒有。
    broken_line = 2
    error = _read_error(f"ok: 1\nv: {written}\n", "yaml")

    assert error.line == broken_line


@_UNREADABLE_SCALARS
def test_a_toml_file_holding_such_a_yaml_value_still_raises_the_toml_parse_error(written):
    # 宣告成 toml 的檔解析不過時，會試其餘格式當候選（F2）；試 yaml 時同一個值也不能拋裸例外。
    error = _read_error(f"v: {written}\n", "toml")

    assert error.message.startswith("toml 語法錯誤，解析不下去（第 1 行）")


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        # 上面 9 個字樣各一個合法的同類寫法；期望值照寫法本身算（0b101 是 5、0x1f 是 31…）。
        ("0b101", 5),
        ("0x1f", 31),
        ("0o17", 15),
        (".5", 0.5),
        ("2001-02-28", date(2001, 2, 28)),
        ("0001-01-01", date(1, 1, 1)),
        ("2001-12-01T00:00:00", datetime(2001, 12, 1)),
        ("2001-12-14 23:00:00", datetime(2001, 12, 14, 23)),
        ("2001-12-14 23:59:59", datetime(2001, 12, 14, 23, 59, 59)),
    ],
)
def test_valid_yaml_numbers_and_dates_of_the_same_kinds_still_read_as_written(written, expected):
    read = values(parse(f"v: {written}\n", "yaml"))["v"]

    assert _typed(read) == _typed(expected)


# ── #473：YAML 1.2 是字串的 `=`、`<<`、`!!str`：讀值給字串，寫回照原文 ──────────────────

_YAML12_STRINGS_YAML = "eq: =\nmg: <<\ns: !!str 0x1F\nn: 1\n"


def test_yaml_with_yaml_1_2_strings_dumps_byte_for_byte_when_unchanged():
    # 護欄：沒改任何值時逐位元組相同（T6 第一列）。
    assert dump(parse(_YAML12_STRINGS_YAML, "yaml")) == _YAML12_STRINGS_YAML


def test_changing_another_value_keeps_the_yaml_1_2_string_lines_as_written():
    # 護欄：只改 n，`=`、`<<`、`!!str 0x1F` 三行逐位元組不動。
    parsed = parse(_YAML12_STRINGS_YAML, "yaml")

    set_value(parsed, "n", 2)

    assert _lines_other_than(dump(parsed), "n") == _lines_other_than(_YAML12_STRINGS_YAML, "n")


def test_reading_the_values_leaves_what_is_written_back_as_it_was():
    # 讀值給的是字串，寫回仍照原文：讀過值之後 dump 照樣逐位元組相同。
    parsed = parse(_YAML12_STRINGS_YAML, "yaml")
    values(parsed)

    assert dump(parsed) == _YAML12_STRINGS_YAML


# ── #475：清單整份送回時，沒改的日期、時間戳照原文寫回 ─────────────────────────────────
# 介面改清單裡任何一處都送出整個清單（上面 F9 那段）；日期、時間戳推成 unknown，沒改的那一格
# 送回的是 `GET /api/configs/{uid}` 給的字串（`web/index.html` 的 `currentValue`，#383）。
# 型別由系統決定、使用者不能改（需求檔 §7.5.1），所以送回的字串等於 API 給的寫法就是沒改
# （§5.2「僅改動使用者實際修改的部分」）。送出的字串照抄 API 實際給的寫法（#334 的
# run 44458114134、#475 的探測）。

_DATES_IN_A_LIST_YAML = "l: [2001-12-14t21:59:43.10-05:00, 2001-12-14, 1]\n"
_DATES_IN_A_LIST_TOML = "l = [1979-05-27T07:32:00-08:00, 1979-05-27, 1]\n"
# API 給的寫法
_YAML_MOMENT_SENT = "2001-12-14T21:59:43.100000-05:00"
_YAML_DAY_SENT = "2001-12-14"
_TOML_MOMENT_SENT = "1979-05-27T07:32:00-08:00"
_TOML_DAY_SENT = "1979-05-27"
# 讀回應有的值（期望值照 YAML timestamp 與 TOML 的寫法）
_YAML_MOMENT = datetime(2001, 12, 14, 21, 59, 43, 100000, tzinfo=timezone(timedelta(hours=-5)))
_YAML_DAY = date(2001, 12, 14)
_TOML_MOMENT = datetime(1979, 5, 27, 7, 32, tzinfo=timezone(timedelta(hours=-8)))
_TOML_DAY = date(1979, 5, 27)


def _sent_back(text, fmt, sent):
    """`l` 整份換成 `sent`（介面送回的樣子）之後寫出的文字。"""
    parsed = parse(text, fmt)
    set_value(parsed, "l", sent)
    return dump(parsed)


def _read_back(text, fmt, sent):
    return values(parse(_sent_back(text, fmt, sent), fmt))["l"]


# 第 1 例（YAML）與第 3 例（TOML）：只把第三個元素改成 2。
_THIRD_CHANGED = pytest.mark.parametrize(
    ("fmt", "text", "sent", "expected", "read"),
    [
        pytest.param(
            "yaml",
            _DATES_IN_A_LIST_YAML,
            [_YAML_MOMENT_SENT, _YAML_DAY_SENT, 2],
            "l: [2001-12-14t21:59:43.10-05:00, 2001-12-14, 2]\n",
            [_YAML_MOMENT, _YAML_DAY, 2],
            id="yaml",
        ),
        pytest.param(
            "toml",
            _DATES_IN_A_LIST_TOML,
            [_TOML_MOMENT_SENT, _TOML_DAY_SENT, 2],
            "l = [1979-05-27T07:32:00-08:00, 1979-05-27, 2]\n",
            [_TOML_MOMENT, _TOML_DAY, 2],
            id="toml",
        ),
    ],
)


@_THIRD_CHANGED
def test_a_list_sent_back_whole_keeps_its_untouched_dates_as_written(
    fmt, text, sent, expected, read
):
    # 一行的清單整行比對：沒改的時間戳、日期照原文（YAML 的小寫 t、`.10`），只有 2 是新寫的。
    assert _sent_back(text, fmt, sent) == expected


@_THIRD_CHANGED
def test_a_list_sent_back_whole_reads_its_untouched_dates_back_unchanged(
    fmt, text, sent, expected, read
):
    assert _typed(_read_back(text, fmt, sent)) == _typed(read)


def test_a_yaml_list_with_a_date_sent_back_unchanged_dumps_byte_for_byte():
    # 第 2 例：整份原樣送回（API 給的值：三個整數、日期的字串），文件逐位元組不變。
    text = "l: [0b101, 1_000, 0x1F, 2001-12-14]\n"

    assert _sent_back(text, "yaml", [5, 1000, 31, "2001-12-14"]) == text


# 調序：整數搬到最前面，時間戳、日期各往後一格（位置一定要變，跟著元素走）。
_REORDERED = pytest.mark.parametrize(
    ("fmt", "text", "sent", "expected", "read"),
    [
        pytest.param(
            "yaml",
            _DATES_IN_A_LIST_YAML,
            [1, _YAML_MOMENT_SENT, _YAML_DAY_SENT],
            "l: [1, 2001-12-14t21:59:43.10-05:00, 2001-12-14]\n",
            [1, _YAML_MOMENT, _YAML_DAY],
            id="yaml",
        ),
        pytest.param(
            "toml",
            _DATES_IN_A_LIST_TOML,
            [1, _TOML_MOMENT_SENT, _TOML_DAY_SENT],
            "l = [1, 1979-05-27T07:32:00-08:00, 1979-05-27]\n",
            [1, _TOML_MOMENT, _TOML_DAY],
            id="toml",
        ),
    ],
)


@_REORDERED
def test_reordering_a_list_keeps_the_moved_dates_as_written(fmt, text, sent, expected, read):
    assert _sent_back(text, fmt, sent) == expected


@_REORDERED
def test_reordering_a_list_reads_the_moved_dates_back_unchanged(fmt, text, sent, expected, read):
    assert _typed(_read_back(text, fmt, sent)) == _typed(read)


@pytest.mark.parametrize(
    ("fmt", "text", "sent"),
    [
        pytest.param(
            "yaml", _DATES_IN_A_LIST_YAML, ["2001-12-15T00:00:00Z", _YAML_DAY_SENT, 2], id="yaml"
        ),
        pytest.param(
            "toml",
            _DATES_IN_A_LIST_TOML,
            ["1979-05-28T07:32:00-08:00", _TOML_DAY_SENT, 2],
            id="toml",
        ),
    ],
)
def test_a_date_in_a_list_changed_to_another_string_reads_back_as_that_string(fmt, text, sent):
    # 護欄：文字和 API 給的不同就是使用者改了，照現行存成文字（型別未知的欄位，需求檔 §7.5.4）。
    assert _typed(_read_back(text, fmt, sent)[0]) == _typed(sent[0])


# 同一個原因的其他寫法：YAML 時間戳的另外三種寫法（API 給的寫法量在 run 44458114134 與
# #475 的探測）。
_OTHER_YAML_TIMESTAMPS = pytest.mark.parametrize(
    ("written", "sent", "read"),
    [
        pytest.param(
            "2001-12-14T21:59:43Z",
            "2001-12-14T21:59:43Z",
            datetime(2001, 12, 14, 21, 59, 43, tzinfo=UTC),
            id="z",
        ),
        pytest.param(
            "2001-12-14 21:59:43.10 -5", _YAML_MOMENT_SENT, _YAML_MOMENT, id="space-and-minus-5"
        ),
        pytest.param(
            "2001-12-14 21:59:43",
            "2001-12-14T21:59:43",
            datetime(2001, 12, 14, 21, 59, 43),
            id="no-time-zone",
        ),
    ],
)


@_OTHER_YAML_TIMESTAMPS
def test_other_yaml_timestamp_spellings_sent_back_in_a_list_stay_as_written(written, sent, read):
    assert _sent_back(f"l: [{written}, 1]\n", "yaml", [sent, 2]) == f"l: [{written}, 2]\n"


@_OTHER_YAML_TIMESTAMPS
def test_other_yaml_timestamp_spellings_sent_back_in_a_list_read_back_unchanged(
    written, sent, read
):
    assert _typed(_read_back(f"l: [{written}, 1]\n", "yaml", [sent, 2])) == _typed([read, 2])


_DATE_IN_AN_OBJECT_YAML = "l: [{d: 2001-12-14, n: 1}]\n"


def test_a_date_inside_an_object_in_a_yaml_list_stays_as_written():
    # 清單元素是物件、只改 n：物件裡沒改的日期照原文。
    written = _sent_back(_DATE_IN_AN_OBJECT_YAML, "yaml", [{"d": "2001-12-14", "n": 2}])

    assert written == "l: [{d: 2001-12-14, n: 2}]\n"


def test_a_date_inside_an_object_in_a_yaml_list_reads_back_unchanged():
    read = _read_back(_DATE_IN_AN_OBJECT_YAML, "yaml", [{"d": "2001-12-14", "n": 2}])

    assert _typed(read[0]["d"]) == _typed(_YAML_DAY)


_LOCAL_TIMES_TOML = "l = [1979-05-27T07:32:00, 07:32:00, 1]\n"
_LOCAL_TIMES_SENT = ["1979-05-27T07:32:00", "07:32:00", 2]


def test_toml_local_datetimes_and_times_sent_back_in_a_list_stay_as_written():
    # TOML 不帶時區的日期時間、只有時間（一行的陣列）。
    written = _sent_back(_LOCAL_TIMES_TOML, "toml", _LOCAL_TIMES_SENT)

    assert written == "l = [1979-05-27T07:32:00, 07:32:00, 2]\n"


def test_toml_local_datetimes_and_times_sent_back_in_a_list_read_back_unchanged():
    read = _read_back(_LOCAL_TIMES_TOML, "toml", _LOCAL_TIMES_SENT)

    assert _typed(read) == _typed([datetime(1979, 5, 27, 7, 32), time(7, 32), 2])


def test_a_date_in_a_multiline_toml_array_sent_back_whole_reads_back_unchanged():
    # 分行的陣列只驗讀回：陣列被整個重建（分行變一行）不在 #475（見 #480）。
    read = _read_back("l = [\n  1979-05-27,\n  1,\n]\n", "toml", ["1979-05-27", 2])

    assert _typed(read[0]) == _typed(_TOML_DAY)


def test_a_date_inside_an_object_in_a_toml_array_reads_back_unchanged():
    # 陣列裡的物件只驗讀回：改寫成 `[[l]]` 不在 #475（見 #480）。
    read = _read_back("l = [{d = 1979-05-27, n = 1}]\n", "toml", [{"d": "1979-05-27", "n": 2}])

    assert _typed(read[0]["d"]) == _typed(_TOML_DAY)


def test_a_yaml_list_sent_back_whole_keeps_its_yaml_1_2_strings_as_written():
    # #473 交過來的：清單裡裸 `=`、`<<` 與 `!!str 0x1F`，API 給的是字串（照 YAML 1.2），原樣送回、
    # 只改最後一項，這三行照原文、不被改寫成加引號的字串。
    text = "l:\n- =\n- <<\n- !!str 0x1F\n- 1\n"

    assert _sent_back(text, "yaml", ["=", "<<", "0x1F", 2]) == "l:\n- =\n- <<\n- !!str 0x1F\n- 2\n"


@pytest.mark.parametrize(
    ("written", "sent"),
    [
        pytest.param("2001-12-14", "2001-12-14", id="date"),
        pytest.param("2001-12-14t21:59:43.10-05:00", _YAML_MOMENT_SENT, id="timestamp"),
        pytest.param("=", "=", id="yaml-1-2-string"),
    ],
)
def test_a_merged_value_sent_back_in_a_list_adds_no_alias_and_keeps_the_anchor_line(written, sent):
    # 清單元素以 `<<` 繼承 anchor 裡的值、整份送回只改 n：沿用的舊值不能是 anchor 裡的同一個物件——
    # ruamel 遇到同一個物件出現兩次會加上 `&id001`／`*id001`，連 anchor 那一行都改了。只斷言這兩件；
    # 繼承來的鍵怎麼寫回（`l[0]` 那幾行）是 #474 的範圍。
    text = f"base: &b {{v: {written}, n: 1}}\nl:\n- <<: *b\n  n: 1\n"

    out = _sent_back(text, "yaml", [{"v": sent, "n": 2}])

    assert ("&id" in out or "*id" in out, out.splitlines()[0]) == (False, text.splitlines()[0])


def test_a_list_element_that_is_an_alias_keeps_the_alias_when_sent_back_whole():
    # 原文就是別名的清單元素（`*x`）整份送回、只改 1：沿用的就是 anchor 的那個物件，`*x` 照原文。
    # 用帶標籤的純量：ruamel 不記日期 anchor 的名字（日期見下一則）。
    text = "a: &x =\nl: [*x, 1]\n"

    assert _sent_back(text, "yaml", ["=", 2]) == "a: &x =\nl: [*x, 2]\n"


@pytest.mark.parametrize(
    ("written", "sent", "read"),
    [
        pytest.param("2001-12-14", "2001-12-14", _YAML_DAY, id="date"),
        pytest.param(
            "2001-12-14t21:59:43.10-05:00", _YAML_MOMENT_SENT, _YAML_MOMENT, id="timestamp"
        ),
    ],
)
def test_a_date_list_element_that_is_an_alias_reads_back_unchanged_when_sent_back_whole(
    written, sent, read
):
    # 護欄：原文就是別名的日期、時間戳整份送回、只改 1，讀回的型別與值不變。寫出的文字不驗：ruamel
    # 不記日期 anchor 的名字，寫出是 `&id001`／`*id001`（#475 的限定）。
    out = _sent_back(f"a: &x {written}\nl: [*x, 1]\n", "yaml", [sent, 2])

    assert _typed(values(parse(out, "yaml"))) == _typed({"a": read, "l": [read, 2]})


def test_a_date_inside_a_spaced_toml_object_is_written_without_trailing_spaces():
    # 護欄：一行物件裡有多餘空白、只改 n，換回的日期不帶舊位置的空白（沿用舊項本身會寫成
    # `d = 1979-05-27 `）。只驗沒有結尾空白；改寫成 `[[l]]` 是 #480。
    sent = [{"d": "1979-05-27", "n": 2}]
    written = _sent_back("l = [{ d = 1979-05-27 , n = 1 }]\n", "toml", sent)

    assert [line for line in written.splitlines() if line != line.rstrip()] == []


# ── #480：TOML 陣列整份送回時，沒改的格、分行、註解與行內表格照原文寫回 ───────────────────────
# 介面改清單裡任何一處都送出整個清單（上面 F9 那段）。之前 toml 照送來的值整個重建陣列：
# 分行變一行、行尾註解不見、行內表格的陣列改寫成 `[[l]]`。比照 yaml（F9）：沒改的格沿用原文，
# 只有改的那一格不同（需求檔 §5.2「僅改動使用者實際修改的部分」、§0.1 原樣解析）。

_COMMENTED_TOML = "l = [\n  1,  # one\n  2,  # two\n]\n"


def test_changing_one_element_of_a_multiline_toml_array_keeps_its_lines_and_comments():
    # 第 1 例：只改第二格，整份文字只把 `  2,  # two` 換成 `  3,  # two`。
    assert _sent_back(_COMMENTED_TOML, "toml", [1, 3]) == "l = [\n  1,  # one\n  3,  # two\n]\n"


def test_changing_one_inline_table_in_a_toml_array_keeps_the_array_inline():
    # 第 2 例：元素是行內表格、只改第二格的 a，不改寫成 `[[l]]`。
    written = _sent_back("l = [{a = 1}, {a = 2}]\n", "toml", [{"a": 1}, {"a": 3}])

    assert written == "l = [{a = 1}, {a = 3}]\n"


def test_changing_one_element_of_a_one_line_toml_array_changes_only_that_element():
    # 第 3 例（護欄）：一行、沒有註解的陣列。
    assert _sent_back("l = [1, 2]\n", "toml", [1, 3]) == "l = [1, 3]\n"


def test_removing_the_first_element_of_a_multiline_toml_array_keeps_the_rest_as_written():
    assert _sent_back(_COMMENTED_TOML, "toml", [2]) == "l = [\n  2,  # two\n]\n"


def test_reordering_a_multiline_toml_array_moves_each_comment_with_its_element():
    # 行尾註解跟著那一格走（同 yaml 的
    # test_reordering_a_list_of_scalars_moves_each_end_of_line_comment_with_its_item）。
    written = _sent_back(_COMMENTED_TOML, "toml", [2, 1])

    assert written == "l = [\n  2,  # two\n  1,  # one\n]\n"


def test_reordering_a_multiline_toml_array_of_booleans_moves_each_comment_with_its_element():
    # 布林也一樣：沒改的格要認得出來（配對認不出就只能照位置，註解留在原位置）。
    text = "l = [\n  true,  # on\n  false,  # off\n]\n"

    written = _sent_back(text, "toml", [False, True])

    assert written == "l = [\n  false,  # off\n  true,  # on\n]\n"


def test_appending_to_a_multiline_toml_array_keeps_the_existing_lines():
    # 新增的那一格怎麼寫不規定（同 yaml 那組），只比對它以外的行與讀回的值。
    written = _sent_back(_COMMENTED_TOML, "toml", [1, 2, 4])

    lines = written.splitlines()
    read = values(parse(written, "toml"))["l"]
    assert (lines[:3], lines[-1], read) == (["l = [", "  1,  # one", "  2,  # two"], "]", [1, 2, 4])


def test_inserting_an_element_in_the_middle_of_a_toml_array_reads_back_in_order():
    # 護欄：頁面上新增（接在最後）再上移，送來的新格就在中間；寫法不規定，讀回的順序照送來的。
    written = _sent_back(_COMMENTED_TOML, "toml", [1, 5, 2])

    assert values(parse(written, "toml"))["l"] == [1, 5, 2]


# 同一個原因的其他寫法：只改最後一格，其他格照原文的整數寫法、單引號、多行字串的引號。
@pytest.mark.parametrize(
    ("text", "sent", "expected"),
    [
        pytest.param(
            "l = [0x1F, 1_000, 2]\n",
            [31, 1000, 3],
            "l = [0x1F, 1_000, 3]\n",
            id="integer-spellings",
        ),
        pytest.param("l = ['a', \"b\"]\n", ["a", "c"], "l = ['a', \"c\"]\n", id="single-quoted"),
        pytest.param(
            'l = ["""x""", "b"]\n', ["x", "c"], 'l = ["""x""", "c"]\n', id="multiline-quoted"
        ),
    ],
)
def test_changing_the_last_element_keeps_the_other_toml_elements_as_written(text, sent, expected):
    assert _sent_back(text, "toml", sent) == expected


def test_changing_one_inner_toml_array_keeps_the_untouched_inner_array_as_written():
    # 被改的內層陣列寫成一行或分行不驗（T6「被改的那個巢狀清單…這次不規定」）。
    written = _sent_back("l = [[1,2], [3, 4]]\n", "toml", [[1, 2], [3, 5]])

    assert ("[1,2]" in written, values(parse(written, "toml"))["l"]) == (True, [[1, 2], [3, 5]])


# 日期和第 1、2 例的寫法並存：日期照 API 給的寫法以字串送回（同 #475），只改另一格。
@pytest.mark.parametrize(
    ("text", "sent", "expected"),
    [
        pytest.param(
            "l = [\n  1979-05-27,\n  1,\n]\n",
            [_TOML_DAY_SENT, 2],
            "l = [\n  1979-05-27,\n  2,\n]\n",
            id="multiline",
        ),
        pytest.param(
            "l = [{d = 1979-05-27, n = 1}]\n",
            [{"d": _TOML_DAY_SENT, "n": 2}],
            "l = [{d = 1979-05-27, n = 2}]\n",
            id="inline-table",
        ),
    ],
)
def test_a_toml_array_with_a_date_keeps_its_writing_when_another_element_changes(
    text, sent, expected
):
    assert _sent_back(text, "toml", sent) == expected


def test_a_comment_line_inside_a_toml_array_stays_when_an_element_changes():
    # 獨立一行的註解不算一格：留在原位置，不讓後面各格的行尾註解錯位。
    text = "l = [\n  # head\n  1,  # one\n  2,  # two\n]\n"

    written = _sent_back(text, "toml", [1, 3])

    assert written == "l = [\n  # head\n  1,  # one\n  3,  # two\n]\n"


def test_changing_one_value_of_a_spaced_inline_table_keeps_its_spacing():
    # 在原本的行內表格裡只換被改的值：整格換成新表格的話，空白與逗號照新表格的寫法。
    written = _sent_back("l = [{ a = 1 , b = 2 }]\n", "toml", [{"a": 1, "b": 3}])

    assert written == "l = [{ a = 1 , b = 3 }]\n"


def test_appending_an_object_to_a_toml_array_of_inline_tables_keeps_it_inline():
    # 頁面的新增＝複製最後一項附在後面：新的那一格也是行內表格，陣列不改寫成 `[[l]]`。
    written = _sent_back("l = [{a = 1}]\n", "toml", [{"a": 1}, {"a": 1}])

    read = values(parse(written, "toml"))["l"]
    assert (written.startswith("l = [{a = 1}"), read) == (True, [{"a": 1}, {"a": 1}])


@pytest.mark.parametrize(
    ("text", "sent"),
    [
        pytest.param("l = [1, 2]\n", [1, {"a": 2}], id="element-becomes-an-object"),
        pytest.param("l = [{a = 1}]\n", [{"a": {"b": 1}}], id="value-becomes-an-object"),
        pytest.param("l = [{a = 1, b = 2}]\n", [{"a": 1}], id="key-removed"),
        pytest.param("l = [{a = 1}]\n", [{"a": 1, "b": 2}], id="key-added"),
    ],
)
def test_a_toml_array_changed_in_other_ways_reads_back_the_new_value(text, sent):
    # 護欄：種類換了、鍵增刪，寫法不規定，讀回的是新值。
    assert _read_back(text, "toml", sent) == sent


# 一行寫法的陣列在最前面加元素（#549）：tomlkit 把 `, ` 拆成前一格的逗號與後一格的縮排，插在最
# 前面的新格抄原本第一格的縮排（沒有），寫成 `[0,1, 2]`。新加的每一格後面照原陣列（改之前、
# 刪格之前）第一格與第二格之間的分隔寫；其他位置的增刪、就地改值、分行的陣列照原本的寫法。


def _xs_sent_back(text, sent):
    """`xs` 整份換成 `sent`（介面送回的樣子）之後寫出的文字。"""
    parsed = parse(text, "toml")
    set_value(parsed, "xs", sent)
    return dump(parsed)


def _xs_cases(rows):
    """(id, 原文, 送的值, …) → parametrize 的參數；讀回那則只取原文與送的值。"""
    return [pytest.param(*row[1:], id=row[0]) for row in rows]


# (id, 原文, 送的值, 寫出)
_FRONT_ADDED = [
    ("one-added", "xs = [1, 2]\n", [0, 1, 2], "xs = [0, 1, 2]\n"),
    (
        "zero-to-39",
        "xs = [1, 2]\n",
        list(range(40)),
        "xs = [" + ", ".join(str(n) for n in range(40)) + "]\n",
    ),
    # 刪掉 2 之後複本只剩一格：擋「從刪格後的複本讀分隔、讀不到就出錯」
    ("added-and-removed", "xs = [1, 2]\n", [0, 1], "xs = [0, 1]\n"),
    # 擋「一律補一個空白」與「從刪格後的複本讀分隔、讀不到就補預設空白」
    ("two-spaces", "xs = [1,  2]\n", [0, 1, 2], "xs = [0,  1,  2]\n"),
    ("two-spaces-removed", "xs = [1,  2]\n", [0, 1], "xs = [0,  1]\n"),
    # 擋「只補新元素彼此之間」
    ("two-added", "xs = [1, 2]\n", [8, 9, 1, 2], "xs = [8, 9, 1, 2]\n"),
    # 擋「只補最後一個新元素和原本第一格之間」
    ("two-added-no-space", "xs = [1,2]\n", [8, 9, 1, 2], "xs = [8,9,1,2]\n"),
    # 擋「只處理整數元素」
    ("strings", 'xs = ["a", "b"]\n', ["z", "a", "b"], 'xs = ["z", "a", "b"]\n'),
    ("added-and-changed", "xs = [1, 2]\n", [0, 9, 1], "xs = [0, 9, 1]\n"),
    ("end-comment", "xs = [1, 2]  # 註解\n", [0, 1, 2], "xs = [0, 1, 2]  # 註解\n"),
]


@pytest.mark.parametrize(("text", "sent", "expected"), _xs_cases(_FRONT_ADDED))
def test_elements_added_at_the_front_of_a_one_line_toml_array_follow_its_separator(
    text, sent, expected
):
    assert _xs_sent_back(text, sent) == expected


# (id, 原文, 送的值, 新元素之後的整段)
_FRONT_ADDED_NESTED = [
    (
        "inline-tables",
        "xs = [{ a = 1 }, { a = 2 }]\n",
        [{"a": 0}, {"a": 1}, {"a": 2}],
        ", { a = 1 }, { a = 2 }]\n",
    ),
    ("arrays", "xs = [[1], [2]]\n", [[0], [1], [2]], ", [1], [2]]\n"),
]


@pytest.mark.parametrize(("text", "sent", "rest"), _xs_cases(_FRONT_ADDED_NESTED))
def test_an_object_or_array_added_at_the_front_of_a_toml_array_follows_its_separator(
    text, sent, rest
):
    # 新元素本身怎麼寫不規定：只比對開頭與新元素之後的整段（原本的兩格照原文）。
    written = _xs_sent_back(text, sent)

    assert (written.startswith("xs = ["), written.endswith(rest)) == (True, True)


# (id, 原文, 送的值, 寫出)：寫出照原本的寫法
_NOT_AT_THE_FRONT = [
    # 擋「把整行的 `,` 都換成 `, `」
    ("no-space", "xs = [1,2]\n", [0, 1, 2], "xs = [0,1,2]\n"),
    ("changed-in-place", "xs = [1, 2]\n", [1, 5], "xs = [1, 5]\n"),
    ("first-changed", "xs = [1, 2]\n", [9, 2], "xs = [9, 2]\n"),
    ("appended", "xs = [1, 2]\n", [1, 2, 3], "xs = [1, 2, 3]\n"),
    ("inserted-in-the-middle", "xs = [1, 2]\n", [1, 0, 2], "xs = [1, 0, 2]\n"),
    # 擋「把陣列整個照 tomlkit 預設重建」：第一格前的空白、分行都照原文
    ("spaced-brackets", "xs = [ 1, 2 ]\n", [0, 1, 2], "xs = [ 0, 1, 2 ]\n"),
    ("multiline", "xs = [\n  1,\n  2,\n]\n", [0, 1, 2], "xs = [\n  0,\n  1,\n  2,\n]\n"),
]


@pytest.mark.parametrize(("text", "sent", "expected"), _xs_cases(_NOT_AT_THE_FRONT))
def test_a_toml_array_keeps_its_separators_when_nothing_is_added_at_the_front_of_one_line(
    text, sent, expected
):
    assert _xs_sent_back(text, sent) == expected


@pytest.mark.parametrize(
    ("text", "sent"),
    _xs_cases(
        [
            row[:3]
            for row in [
                *_FRONT_ADDED,
                *_FRONT_ADDED_NESTED,
                *_NOT_AT_THE_FRONT,
                # 原陣列只有一格：沒有分隔可照，寫法不規定；擋「讀第二格的分隔、沒有就出錯」
                ("single-element", "xs = [1]\n", [0, 1]),
            ]
        ]
    ),
)
def test_a_toml_array_with_elements_added_at_the_front_reads_back_what_was_sent(text, sent):
    assert values(parse(_xs_sent_back(text, sent), "toml"))["xs"] == sent


def test_a_date_in_a_toml_array_of_tables_reads_back_unchanged():
    # 護欄：`[[l]]` 不是行內的陣列，條目沿用舊項、只換改過的值（#518）；物件裡沒改的日期
    # 仍讀回日期（#475）。
    read = _read_back("[[l]]\nd = 1979-05-27\nn = 1\n", "toml", [{"d": _TOML_DAY_SENT, "n": 2}])

    assert _typed(read[0]["d"]) == _typed(_TOML_DAY)


# ── #518：TOML 的 `[[表格陣列]]` 整份送回時，沒改的條目照原文寫回 ──────────────
# 介面改清單裡任何一處都送出整個清單（F9 那段）。之前 toml 把表格陣列
# 整段重建：連原樣送回都丟掉註解、單引號、`0x1E` 與空行。比照 #480 對
# 陣列的規則：沒改的條目整塊照原文，改過的只換被改的值；調序、刪除後
# 條目帶著自己的原文跟著走，分隔照位置（需求檔 §5.2、§0.1）。緊貼表頭
# 上方的註解屬於下面的條目（協調工作階段 2026-12-07 依 §5.2 定）。
# 送的值照 GET 給的樣子：日期是字串、`0x1E` 是 30、`0x23` 是 35、
# `0x1F` 是 31。

_CAMS = (
    "# 攝影機\n\n"
    '[[cam]]\nname = "front"  # 前\nfps = 30\nsince = 2001-12-14\n\n'
    "[[cam]]\nname = 'rear'\nfps = 0x1E\n\n"
    "[other]\nx = 1\n"
)
_FRONT = {"name": "front", "fps": 30, "since": "2001-12-14"}
_REAR = {"name": "rear", "fps": 30}
_PLAIN_CAMS = '[[cam]]\nname = "front"\nfps = 30\n\n[[cam]]\nname = "rear"\nfps = 30\n'
_LENSES = (
    '[[cam]]\nname = "front"\n[cam.lens]\nmm = 50  # 標準\n\n'
    "[[cam]]\nname = 'rear'\n[cam.lens]\nmm = 0x23\n"
)
_NESTED_CAMS = (
    "[srv]\nport = 1\n\n[[srv.cam]]\nname = 'a'  # 甲\n\n"
    '[[srv.cam]]\nname = "b"\n'
)
_OTHER = "[other]\nx = 0x1F  # 註\ny = 'a'\n"
_ARRAYS_IN_ENTRY = (
    "[[cam]]\nres = [\n  1920,  # 寬\n  1080,  # 高\n]\nopt = { a = 1 , b = 2 }\n"
)
_ENTRY_AOT = (
    '[[cam]]\nname = "front"\n\n'
    "[[cam.lens]]\nmm = 50  # 標準\n\n[[cam.lens]]\nmm = 0x23\n"
)
_HEADED = '[[cam]]\nname = "front"\n\n# 後面那台\n[[cam]]\nname = \'rear\'\n'


def _sent_back_at(text, path, sent):
    """toml 的 `path` 整份換成 `sent`（介面送回的樣子）之後寫出的文字。"""
    parsed = parse(text, "toml")
    set_value(parsed, path, sent)
    return dump(parsed)


def _in_order(lines, written):
    """`lines` 每一行依原順序都在 `written` 裡（中間可以夾別的行）。"""
    rest = iter(written.splitlines())
    return all(line in rest for line in lines)


@pytest.mark.parametrize(
    ("text", "path", "sent", "expected"),
    [
        pytest.param(_CAMS, "cam", [_FRONT, _REAR], _CAMS, id="unchanged"),
        pytest.param(
            _CAMS,
            "cam",
            [{**_FRONT, "fps": 60}, _REAR],
            _CAMS.replace("fps = 30", "fps = 60"),
            id="one-value-changed",
        ),
        pytest.param(
            _CAMS,
            "cam",
            [_REAR, _FRONT],
            "# 攝影機\n\n[[cam]]\nname = 'rear'\nfps = 0x1E\n\n"
            '[[cam]]\nname = "front"  # 前\nfps = 30\nsince = 2001-12-14\n\n'
            "[other]\nx = 1\n",
            id="reordered",
        ),
        pytest.param(
            _CAMS,
            "cam",
            [_REAR],
            "# 攝影機\n\n[[cam]]\nname = 'rear'\nfps = 0x1E\n\n[other]\nx = 1\n",
            id="first-removed",
        ),
        pytest.param(
            _CAMS,
            "cam",
            [{"name": "front", "fps": 30}, _REAR],
            _CAMS.replace("since = 2001-12-14\n", ""),
            id="key-removed",
        ),
    ],
)
def test_a_toml_array_of_tables_sent_back_whole_keeps_its_untouched_entries_as_written(
    text, path, sent, expected
):
    # 原文 A：原樣送回、只改 front 的 fps、調序、刪第一筆、條目刪鍵。
    # 修之前整段重建（量過，run 47729886264）：`# 前`、`'rear'`、
    # `0x1E`、`[other]` 前的空行都不見。
    assert _sent_back_at(text, path, sent) == expected


@pytest.mark.parametrize(
    "sent",
    [
        pytest.param([_FRONT, _REAR, {"name": "side", "fps": 10}], id="entry-appended"),
        pytest.param([{**_FRONT, "zoom": 2}, _REAR], id="key-added"),
    ],
)
def test_adding_to_a_toml_array_of_tables_keeps_the_existing_lines_in_order(sent):
    # 新增的條目、新增的鍵寫在哪裡、怎麼寫不規定：只比原文的每一行
    # 依序都在，與讀回的值（沒改的日期讀回日期）。
    written = _sent_back_at(_CAMS, "cam", sent)

    read = values(parse(written, "toml"))
    cams = [{**cam, "since": date(2001, 12, 14)} if "since" in cam else cam for cam in sent]
    kept = _in_order(_CAMS.splitlines(), written)
    assert (kept, read) == (True, {"cam": cams, "other": {"x": 1}})


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        pytest.param([{"name": "front", "fps": 30}, _REAR], _PLAIN_CAMS, id="unchanged"),
        pytest.param(
            [{"name": "front", "fps": 60}, _REAR],
            _PLAIN_CAMS.replace("fps = 30", "fps = 60", 1),
            id="one-value-changed",
        ),
    ],
)
def test_a_plain_toml_array_of_tables_sent_back_whole_changes_only_the_changed_line(
    sent, expected
):
    # 護欄（對照組 P）：沒有註解、雙引號、十進位、後面沒有別的表格，
    # 修之前就寫得對（量過）。
    assert _sent_back_at(_PLAIN_CAMS, "cam", sent) == expected


_FRONT_LENS = {"name": "front", "lens": {"mm": 50}}
_REAR_LENS = {"name": "rear", "lens": {"mm": 35}}


@pytest.mark.parametrize(
    ("text", "path", "sent", "expected"),
    [
        pytest.param(
            _LENSES, "cam", [_FRONT_LENS, _REAR_LENS], _LENSES, id="subtable-unchanged"
        ),
        pytest.param(
            _LENSES,
            "cam",
            [_FRONT_LENS, {"name": "rear", "lens": {"mm": 24}}],
            _LENSES.replace("mm = 0x23", "mm = 24"),
            id="subtable-rear-changed",
        ),
        pytest.param(
            _LENSES,
            "cam",
            [{"name": "front", "lens": {"mm": 24}}, _REAR_LENS],
            _LENSES.replace("mm = 50  # 標準", "mm = 24  # 標準"),
            id="subtable-front-changed",
        ),
        pytest.param(
            _NESTED_CAMS,
            "srv.cam",
            [{"name": "a"}, {"name": "b"}],
            _NESTED_CAMS,
            id="under-a-table-unchanged",
        ),
        pytest.param(
            _NESTED_CAMS,
            "srv.cam",
            [{"name": "c"}, {"name": "b"}],
            _NESTED_CAMS.replace("name = 'a'  # 甲", "name = 'c'  # 甲"),
            id="under-a-table-changed",
        ),
        pytest.param(_OTHER, "other", {"x": 31, "y": "a"}, _OTHER, id="table-unchanged"),
        pytest.param(
            _OTHER,
            "other",
            {"x": 32, "y": "a"},
            _OTHER.replace("x = 0x1F  # 註", "x = 32  # 註"),
            id="table-changed",
        ),
    ],
)
def test_a_toml_table_sent_back_whole_changes_only_the_changed_value(text, path, sent, expected):
    # 同一個原因、同一種修法的其他寫法：條目裡的子表格（S）、表格底下的
    # 表格陣列（N）、一般表格整個物件送回（只有 API 用戶端走得到）。改過的
    # 子表格、表格不整個重建：行內註解與其他值照原文。
    assert _sent_back_at(text, path, sent) == expected


_RES_OPT = {"res": [1920, 1080], "opt": {"a": 1, "b": 2}}


@pytest.mark.parametrize(
    ("text", "sent", "expected"),
    [
        pytest.param(_ARRAYS_IN_ENTRY, [_RES_OPT], _ARRAYS_IN_ENTRY, id="arrays-unchanged"),
        pytest.param(
            _ARRAYS_IN_ENTRY,
            [{**_RES_OPT, "res": [1920, 720]}],
            _ARRAYS_IN_ENTRY.replace("  1080,  # 高", "  720,  # 高"),
            id="array-changed",
        ),
        pytest.param(
            _ARRAYS_IN_ENTRY,
            [{**_RES_OPT, "opt": {"a": 1, "b": 3}}],
            _ARRAYS_IN_ENTRY.replace("b = 2", "b = 3"),
            id="inline-table-changed",
        ),
        pytest.param(
            _ENTRY_AOT,
            [{"name": "front", "lens": [{"mm": 50}, {"mm": 35}]}],
            _ENTRY_AOT,
            id="nested-aot-unchanged",
        ),
        pytest.param(
            _ENTRY_AOT,
            [{"name": "front", "lens": [{"mm": 50}, {"mm": 24}]}],
            _ENTRY_AOT.replace("mm = 0x23", "mm = 24"),
            id="nested-aot-changed",
        ),
    ],
)
def test_values_inside_a_toml_array_of_tables_entry_keep_their_writing(text, sent, expected):
    # 條目裡的分行陣列與行內表格（R，同 #480 的規則）、條目裡的表格陣列
    # （L）。讀碼推論修之前紅，動工時先量：紅在斷言就屬實，綠就照留當護欄。
    assert _sent_back_at(text, "cam", sent) == expected


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        pytest.param([{"name": "front"}, {"name": "rear"}], _HEADED, id="unchanged"),
        pytest.param(
            [{"name": "front"}, {"name": "x"}],
            _HEADED.replace("name = 'rear'", "name = 'x'"),
            id="rear-changed",
        ),
        pytest.param(
            [{"name": "rear"}, {"name": "front"}],
            "# 後面那台\n[[cam]]\nname = 'rear'\n\n[[cam]]\nname = \"front\"\n",
            id="reordered",
        ),
        pytest.param(
            [{"name": "rear"}], "# 後面那台\n[[cam]]\nname = 'rear'\n", id="front-removed"
        ),
    ],
)
def test_a_comment_right_above_a_toml_entry_header_moves_with_that_entry(sent, expected):
    # 原文 C：緊貼表頭上方、中間沒有空行的註解屬於下面的條目，調序、
    # 刪除時跟著它；原樣送回、只改值時照原位。條目之間的空行照位置
    # （只剩一筆就沒有）。
    assert _sent_back_at(_HEADED, "cam", sent) == expected


def test_removing_the_entry_below_a_comment_removes_the_comment_too():
    # 護欄：刪掉 rear，它上方的 `# 後面那台` 跟著刪；front 照原文（空行不規定）。
    written = _sent_back_at(_HEADED, "cam", [{"name": "front"}])

    assert [line for line in written.splitlines() if line] == ["[[cam]]", 'name = "front"']


@pytest.mark.parametrize(
    "sent",
    [
        pytest.param([{"name": "rear"}, {"name": "front"}], id="reordered"),
        pytest.param([{"name": "rear"}], id="front-removed"),
    ],
)
def test_a_comment_right_above_the_first_toml_entry_stays_once(sent):
    # 緊貼第一筆表頭的註解可能是整個清單的標題，意圖有歧義（§0.3 N-2）：
    # 要保留、只有一份，位置不規定。推論修之前綠（護欄），動工時先量。
    text = "# 攝影機\n[[cam]]\nname = \"front\"\n\n[[cam]]\nname = 'rear'\n"

    written = _sent_back_at(text, "cam", sent)

    count = written.splitlines().count("# 攝影機")
    assert (count, values(parse(written, "toml"))["cam"]) == (1, sent)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "[[cam]]\nname = \"front\"\n\n[[cam]]\nname = 'rear'\n# 結尾\n",
            "[[cam]]\nname = 'rear'\n\n[[cam]]\nname = \"front\"\n# 結尾\n",
            id="end-of-file",
        ),
        pytest.param(
            "[[cam]]\nname = \"front\"\n\n[[cam]]\nname = 'rear'\n# 註\n\n[other]\nx = 1\n",
            "[[cam]]\nname = 'rear'\n\n[[cam]]\nname = \"front\"\n# 註\n\n[other]\nx = 1\n",
            id="before-another-table",
        ),
    ],
)
def test_a_comment_after_the_last_toml_entry_stays_in_place_when_reordered(text, expected):
    # 最後一筆條目的內容之後的整行註解照位置留著，不跟著那一筆走。
    # 讀碼推論修之前紅，沒量。
    assert _sent_back_at(text, "cam", [{"name": "rear"}, {"name": "front"}]) == expected


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        pytest.param(_CAMS, {"other": {"x": 1}}, id="after-a-comment"),
        pytest.param(
            '[pre]\nx = 1\n\n[[cam]]\nname = "front"\n\n[other]\ny = 1\n',
            {"pre": {"x": 1}, "other": {"y": 1}},
            id="between-tables",
        ),
    ],
)
def test_a_toml_array_of_tables_cleared_reads_back_empty(text, kept):
    # 護欄：清成空的是種類改變，寫在哪裡、空行怎麼放不規定（TOML 要求
    # 最外層的鍵寫在表頭之前）。
    written = _sent_back_at(text, "cam", [])

    assert values(parse(written, "toml")) == {**kept, "cam": []}


# ── #483：TOML 改一個字串值時照原本的引號寫回 ──────────────────────────────────────────────
# 需求檔 §5.2「保留原檔的註解、引號樣式與鍵順序」、§7.5.2「引號由系統處理，使用者不需知道
# 何時要加」：使用者改的是字串的內容，原本的引號不是使用者改的部分。之前 toml 一律建成雙引號：
# `s = 'a'` 改成 b 寫出 `s = "b"`，單引號的路徑 `'C:\dir'` 改值後變成雙引號、反斜線被跳脫成兩個。
# 新值寫不進原本的引號時（單引號裝不下 `'` 與換行），換成寫得出的，以值正確為先；換成哪一種不規定。


def _set_string(text, path, value):
    """`path` 那個字串改成 `value` 之後寫出的文字。"""
    parsed = parse(text, "toml")
    set_value(parsed, path, value)
    return dump(parsed)


def test_changing_a_single_quoted_toml_string_keeps_its_single_quotes():
    # 第 1 例
    assert _set_string("s = 'a'\n", "s", "b") == "s = 'b'\n"


def test_changing_a_single_quoted_toml_path_keeps_its_quotes_and_backslash():
    # 第 2 例：單引號字串不跳脫反斜線，原本的值是 `C:\dir`（一個反斜線）。
    assert _set_string("p = 'C:\\dir'\n", "p", "C:\\other") == "p = 'C:\\other'\n"


def test_changing_a_double_quoted_toml_string_changes_only_its_value():
    # 第 3 例（護欄）：原本就是雙引號。
    assert _set_string('s = "a"\n', "s", "b") == 's = "b"\n'


@pytest.mark.parametrize(
    "value", [pytest.param("it's", id="apostrophe"), pytest.param("x\ny", id="newline")]
)
def test_a_new_toml_value_that_single_quotes_cannot_hold_reads_back_the_same(value):
    # 護欄：單引號字串沒有跳脫、寫不了 `'`，也只能寫在一行（TOML 1.0.0）。擋「一律沿用單引號」的
    # 錯修法：寫出的文件解析得過、讀回的是新值；換成哪一種引號不規定。
    written = _set_string("s = 'a'\n", "s", value)

    assert values(parse(written, "toml"))["s"] == value


# 同一個原因、同一種修法的其他寫法：行內表格裡、表格底下、兩種多行字串。
@pytest.mark.parametrize(
    ("text", "path", "value", "expected"),
    [
        pytest.param(
            "t = {s = 'a', n = 1}\n", "t.s", "b", "t = {s = 'b', n = 1}\n", id="inline-table"
        ),
        pytest.param("[sec]\ns = 'a'\n", "sec.s", "b", "[sec]\ns = 'b'\n", id="table"),
        pytest.param("s = '''a\nb'''\n", "s", "c\nd", "s = '''c\nd'''\n", id="multiline-literal"),
        pytest.param('s = """a\nb"""\n', "s", "c\nd", 's = """c\nd"""\n', id="multiline-basic"),
    ],
)
def test_changing_a_quoted_toml_string_elsewhere_keeps_its_quotes(text, path, value, expected):
    assert _set_string(text, path, value) == expected


def test_changing_a_single_quoted_element_of_a_toml_array_keeps_its_single_quotes():
    # 陣列裡被改、原本是單引號的那一格（#480 之前整個陣列重建，寫不出這一則）。
    assert _sent_back("l = ['a', 'b']\n", "toml", ["a", "c"]) == "l = ['a', 'c']\n"


# ── #474：只經 merge 繼承的鍵沒改，不寫成本地一行 ──────────────────────────────────────────────
# 需求檔 §5.2「僅改動使用者實際修改的部分」：物件以 `<<: *b` 繼承 anchor 的鍵，使用者沒改
# 那個鍵，寫回就不該在物件底下多一行本地覆蓋（多出來的那一行會切斷繼承：之後改 anchor，
# 這個物件不再跟著變）。「沒改」照現行 `same`（整數與 double 的規則同 `keep_double`），不另訂。
# 繼承的鍵真的改了，照現行寫成本地覆蓋；本來就寫在本地的鍵照留。頁面改清單裡任何一處都送
# 整份清單，繼承來的鍵也在裡面（第 3 例）。

_MERGED = "base: &b\n  k: 1\nder:\n  <<: *b\n  m: null\n"
_MERGED_TWO = _MERGED + "other:\n  <<: *b\n"
_MERGED_ITEMS = "base: &b\n  k: 1\nitems:\n  - <<: *b\n    m: 1\n"


def _merged_written(text, path, value):
    """`path` 換成 `value` 之後寫出的文字。"""
    parsed = parse(text, "yaml")
    set_value(parsed, path, value)
    return dump(parsed)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_MERGED, id="int"),
        pytest.param(_MERGED.replace("k: 1", "k: 1.0"), id="double"),
    ],
)
def test_an_inherited_key_sent_its_own_value_adds_no_local_line(text):
    # 第 2 例：單一路徑送同值（double 那則送整數樣子的 1，照 `keep_double` 算同值）。
    assert _merged_written(text, "der.k", 1) == text


def test_an_inherited_object_sent_back_whole_adds_no_line_for_its_unchanged_inherited_key():
    # 第 1 例：整個 `der` 送回、只改 m；`<<` 保留也在全文比對裡。
    written = _merged_written(_MERGED, "der", {"m": 2, "k": 1})

    assert written == _MERGED.replace("  m: null\n", "  m: 2\n")


def test_a_merged_list_element_sent_back_whole_adds_no_line_for_its_unchanged_inherited_key():
    # 第 3 例的核心層：頁面只改 items[0].m，送出整份清單（含繼承來的 k）。
    written = _merged_written(_MERGED_ITEMS, "items", [{"m": 2, "k": 1}])

    assert written == _MERGED_ITEMS.replace("    m: 1\n", "    m: 2\n")


@pytest.mark.parametrize(
    ("path", "value"),
    [pytest.param("der.k", 2, id="path"), pytest.param("der", {"m": None, "k": 2}, id="whole")],
)
def test_a_changed_inherited_key_is_written_as_a_local_override(path, value):
    # 護欄（不退步）：真的改了就照現行寫成本地覆蓋；anchor 與另一個繼承者那幾行不動。
    expected = "base: &b\n  k: 1\nder:\n  <<: *b\n  m: null\n  k: 2\nother:\n  <<: *b\n"

    assert _merged_written(_MERGED_TWO, path, value) == expected


def test_a_changed_inherited_key_in_a_merged_list_element_is_written_as_a_local_override():
    # 護欄（不退步）：清單元素帶 `<<`、改的是它繼承來的鍵。這份原文沒有其他繼承者，只驗 anchor
    # 那幾行不動、本地覆蓋那一行在、讀回是新值。
    written = _merged_written(_MERGED_ITEMS, "items", [{"m": 1, "k": 2}])
    read = values(parse(written, "yaml"))["items"][0]["k"]

    assert (written.startswith("base: &b\n  k: 1\nitems:\n"), "\n    k: 2\n" in written, read) == (
        True,
        True,
        2,
    )


@pytest.mark.parametrize(
    ("path", "value", "expected"),
    [
        pytest.param(
            "der.k", 1.0, "base: &b\n  k: 1\nder:\n  <<: *b\n  m: null\n  k: 1.0\n", id="path"
        ),
        pytest.param(
            "der",
            {"m": 2, "k": 1.0},
            "base: &b\n  k: 1\nder:\n  <<: *b\n  m: 2\n  k: 1.0\n",
            id="whole",
        ),
    ],
)
def test_an_inherited_integer_changed_to_a_double_is_written_as_a_local_override(
    path, value, expected
):
    # 護欄：種類變了也算改了（擋用 `==` 比值的修法：1 == 1.0）。
    assert _merged_written(_MERGED, path, value) == expected


def test_a_merged_list_element_keeps_inheriting_a_double_sent_back_as_an_integer():
    # 同一個原因的其他送法：anchor 的 k 是 double，頁面送回整數樣子的 1。
    text = _MERGED_ITEMS.replace("k: 1", "k: 1.0")

    assert _merged_written(text, "items", [{"m": 2, "k": 1}]) == text.replace("m: 1\n", "m: 2\n")


_INHERITED_MAP = "base: &b\n  k:\n    a: 1\nder:\n  <<: *b\n  m: null\n"
_INHERITED_LIST = "base: &b\n  k: [1, 2]\nder:\n  <<: *b\n  m: null\n"


@pytest.mark.parametrize(
    ("text", "path", "value", "expected"),
    [
        pytest.param(_INHERITED_MAP, "der.k", {"a": 1}, _INHERITED_MAP, id="map-path"),
        pytest.param(
            _INHERITED_MAP,
            "der",
            {"m": 2, "k": {"a": 1}},
            _INHERITED_MAP.replace("m: null", "m: 2"),
            id="map-whole",
        ),
        pytest.param(_INHERITED_LIST, "der.k", [1, 2], _INHERITED_LIST, id="list-path"),
        pytest.param(
            _INHERITED_LIST,
            "der",
            {"m": 2, "k": [1, 2]},
            _INHERITED_LIST.replace("m: null", "m: 2"),
            id="list-whole",
        ),
    ],
)
def test_an_inherited_object_or_list_sent_its_own_value_adds_no_local_line(
    text, path, value, expected
):
    # 同一個原因的其他送法：繼承來的值是物件或清單（沿用同一個物件寫成本地，會變成
    # `&id001`／`*id001`）。
    assert _merged_written(text, path, value) == expected


def test_a_local_key_equal_to_the_anchor_stays_written():
    # 護欄：本來就寫在本地的 k（值剛好和 anchor 相同）照留；擋「鍵在 anchor 裡、值相同就不寫」
    # 的修法。
    text = "base: &b\n  k: 1\nder:\n  <<: *b\n  k: 1\n  m: null\n"

    assert _merged_written(text, "der", {"k": 1, "m": 2}) == text.replace("m: null", "m: 2")


def test_an_inherited_key_left_out_of_the_written_lines_still_reads_back_in_memory():
    # 護欄：沒寫成本地行的繼承鍵，在改過的文件裡照樣讀得到（同一次請求的下一筆改動、`values()`）。
    parsed = parse(_MERGED, "yaml")
    set_value(parsed, "der", {"m": 2, "k": 1})

    assert values(parsed)["der"] == {"m": 2, "k": 1}


# 多來源 `<<: [*a, *c]` 與多層巢狀：同一個原因、同一種修法（動工時量到屬實，協調工作階段
# 2026-12-04 定併進）。
_MERGED_TWICE = "base: &a\n  k: 1\nalt: &c\n  j: 2\nder:\n  <<: [*a, *c]\n  m: null\n"


@pytest.mark.parametrize(
    ("path", "value", "expected"),
    [
        pytest.param(
            "der",
            {"m": 2, "k": 1, "j": 2},
            _MERGED_TWICE.replace("m: null", "m: 2"),
            id="whole",
        ),
        pytest.param("der.k", 1, _MERGED_TWICE, id="path"),
    ],
)
def test_an_object_merging_several_anchors_adds_no_line_for_its_unchanged_inherited_keys(
    path, value, expected
):
    # 多來源 `<<: [*a, *c]`：同一個原因、同一種修法。
    assert _merged_written(_MERGED_TWICE, path, value) == expected


def test_a_changed_key_inherited_from_one_of_several_anchors_is_written_as_a_local_override():
    # 護欄：多來源時改了的繼承鍵照現行寫成本地覆蓋，`<<: [*a, *c]` 照原文。
    written = _merged_written(_MERGED_TWICE, "der.j", 3)

    assert written == _MERGED_TWICE + "  j: 3\n"


def test_a_nested_merged_object_sent_back_whole_adds_no_line_for_its_unchanged_inherited_key():
    # 帶 `<<` 的物件在另一個物件裡、整個外層物件送回：同一個原因、同一種修法。
    text = "base: &b\n  k: 1\ntop:\n  der:\n    <<: *b\n    m: null\n"

    assert _merged_written(text, "top", {"der": {"m": 2, "k": 1}}) == text.replace(
        "m: null", "m: 2"
    )


# ── #477：送回的物件少了只經 merge 繼承的鍵，具名拒絕、文件不動 ─────────────────────────────────
# 不變式 2「絕不是仍然顯示成功的靜默跳過」：物件以 `<<: *b` 繼承 anchor 的鍵，送回的物件少了那個鍵，
# 照寫的話讀回還有它（和送出的不同）；要照送出的寫，得切斷這個物件的繼承或改 anchor（連帶改到其他
# 繼承者），後端分不出要哪一個，比照「歧義值報錯而非猜測」具名拒絕、文件不動。本來就寫在本地的鍵
# 少了照現行刪掉。新例外繼承 `UnrepresentableValue`（存草稿照同一條路回 422）：`pytest.raises` 接
# main 上已有的它，新名字離開 `with` 之後才取。

_NESTED_MERGED = "base: &b\n  k: 1\ntop:\n  der:\n    <<: *b\n    m: null\n"


def _refusal(text, path, value):
    """送出 `value` 被拒絕：回（是不是 #477 的具名例外, 訊息, 之後 dump 的全文）。"""
    parsed = parse(text, "yaml")
    with pytest.raises(core_errors.UnrepresentableValue) as refused:
        set_value(parsed, path, value)
    named = getattr(core_errors, "MissingInheritedKey", None)
    return named is not None and isinstance(refused.value, named), str(refused.value), dump(parsed)


def _says(message, where, key="k"):
    """訊息有三要素：物件路徑與鍵名（都帶「」比，免得子字串碰巧出現）、merge、下一步。"""
    return all(part in message for part in (f"「{where}」", f"「{key}」", "merge", "下一步："))


def test_an_object_sent_back_without_its_inherited_key_is_refused_and_left_unchanged():
    # 第 1 例：整個 `der` 送回、少了只經繼承的 k。
    named, message, written = _refusal(_MERGED, "der", {"m": None})

    assert (named, _says(message, "der"), written) == (True, True, _MERGED)


def test_an_object_sent_back_empty_while_it_inherits_is_refused_and_keeps_its_merge():
    # 第 2 例：兩個繼承者，`other` 送 `{}`；`other` 底下的 `<<: *b` 也在全文比對裡。
    named, message, written = _refusal(_MERGED_TWO, "other", {})

    assert (named, _says(message, "other"), written) == (True, True, _MERGED_TWO)


def test_a_nested_object_sent_back_without_its_inherited_key_is_refused_and_left_unchanged():
    # 同一個原因：帶 `<<` 的物件在另一個物件裡、整個外層物件送回；訊息說出完整路徑。
    named, message, written = _refusal(_NESTED_MERGED, "top", {"der": {"m": None}})

    assert (named, _says(message, "top.der"), written) == (True, True, _NESTED_MERGED)


def test_a_list_element_sent_back_without_its_inherited_key_is_refused_and_left_unchanged():
    # 同一個原因：清單元素帶 `<<`、送回的元素少了 k（頁面送回 GET 的值帶著 k，直接呼叫 API
    # 才送得出）。
    named, message, written = _refusal(_MERGED_ITEMS, "items", [{"m": 2}])

    assert (named, _says(message, "items[0]"), written) == (True, True, _MERGED_ITEMS)


def test_an_object_merging_several_anchors_sent_back_without_one_of_their_keys_is_refused():
    # 同一個原因：多來源 `<<: [*a, *c]`，送回的 `der` 少了從 `alt` 繼承的 j。
    named, message, written = _refusal(_MERGED_TWICE, "der", {"m": None, "k": 1})

    assert (named, _says(message, "der", "j"), written) == (True, True, _MERGED_TWICE)


def test_a_local_key_of_a_merged_object_changed_by_path_is_still_written():
    # 護欄：單一路徑改本地的鍵照常接受，只有那一行變。
    assert _merged_written(_MERGED, "der.m", 2) == _MERGED.replace("m: null", "m: 2")


@pytest.mark.parametrize(
    ("text", "path", "value"),
    [
        pytest.param(_MERGED, "der", {"k": 1, "m": 2}, id="object"),
        pytest.param(
            "base: &b\n  k: 1\nitems:\n- <<: *b\n  m: 1\n- m: 2\n",
            "items",
            [{"k": 1, "m": 3}, {"m": 2}],
            id="list",
        ),
    ],
)
def test_an_object_sent_back_with_its_inherited_keys_is_not_refused(text, path, value):
    # 護欄（擋「帶 merge 的物件整個送回就一律拒絕」）：繼承的鍵都在、改了一個值，照常接受，記憶體裡
    # 讀回等於送出。寫出的文字歸 #474，不在這裡比。
    parsed = parse(text, "yaml")
    set_value(parsed, path, value)

    assert values(parsed)[path] == value


def test_a_missing_local_key_of_a_merged_object_is_still_removed():
    # 護欄（擋「少了任何鍵都拒絕」）：本來就寫在本地的 x 少了，照現行刪掉那一行。
    text = "base: &b\n  k: 1\nder:\n  <<: *b\n  m: null\n  x: 1\n"

    assert _merged_written(text, "der", {"m": None, "k": 1}) == text.replace("  x: 1\n", "")


# ── #481：在只經 merge 繼承的物件裡改一個欄位，寫成繼承者自己的一份、anchor 不動 ────────────────
# 需求檔 §5.2「僅改動使用者實際修改的部分」：`der`、`other` 都經 `<<: *b` 繼承物件 `k`，使用者
# 只改 `der` 底下的 `k.a`；`base` 與 `other` 不是他改的，不能跟著變。所以把繼承來的 `k` 複製一份
# 寫成 `der` 自己的（YAML 的 merge 是淺的，要寫出整個 `k`），只改那一格。只複製值：註解屬於 `base`
# 那份、不帶，一行寫法照舊；不新增 anchor／alias（協調工作階段 2026-12-03 依 §5.2 定的）。值沒變
# 就照舊經 `<<` 繼承（同 #474）；改 anchor 來源本身照現行，所有繼承者一起變。

_HEIRS = "base: &b\n  k:\n    a: 1\nder:\n  <<: *b\n  m: 1\nother:\n  <<: *b\n"


def _edited(text, path, value):
    """`path` 換成 `value` 之後（寫出的文字, 重新讀回的值）。"""
    written = _merged_written(text, path, value)
    return written, values(parse(written, "yaml"))


def _at(tree, keys):
    """`tree` 裡沿 `keys`（鍵或索引）一路取到的值。"""
    for key in keys:
        tree = tree[key]
    return tree


def test_an_edit_inside_an_inherited_object_leaves_the_anchor_and_the_other_heir_alone():
    # 第 1 條：只改 der 底下的 k.a；base 那幾行逐字不變，other 讀回不變。
    written, read = _edited(_HEIRS, "der.k.a", 2)

    assert (
        written.startswith("base: &b\n  k:\n    a: 1\nder:\n"),
        written.endswith("other:\n  <<: *b\n"),
        read["der"]["k"]["a"],
        read["other"]["k"]["a"],
    ) == (True, True, 2, 1)


def test_an_edit_inside_an_inherited_object_adds_no_alias_and_gives_the_heir_its_own_copy():
    # 第 2 條：anchor／alias 和原文一樣只有 `&b` 與兩個 `*b`；讀回的 der.k 是 der 自己的。
    written, read = _edited(_HEIRS, "der.k.a", 2)
    own = read["der"]["k"] is not read["base"]["k"]

    assert (written.count("&"), written.count("*"), own) == (1, 2, True)


def test_an_edit_inside_an_inherited_object_writes_the_copy_after_the_heirs_own_keys():
    # 第 3 條：本地 k 是一般的值，接在 der 原有的鍵之後；`<<: *b`、`m: 1` 原位不動。
    expected = (
        "base: &b\n  k:\n    a: 1\nder:\n  <<: *b\n  m: 1\n  k:\n    a: 2\nother:\n  <<: *b\n"
    )

    assert _merged_written(_HEIRS, "der.k.a", 2) == expected


_COMMENTED_HEIRS = (
    "base: &b\n  k:\n    a: 1  # 原值\n# der 的設定\nder:\n  <<: *b\n  m: 1\nother:\n  <<: *b\n"
)


def test_an_edit_inside_an_inherited_object_copies_no_comment():
    # 第 4 條：兩則註解都只出現一次、原位不動，der 的 k 不帶註解（註解屬於 base 那份）。
    expected = (
        "base: &b\n  k:\n    a: 1  # 原值\n# der 的設定\nder:\n  <<: *b\n  m: 1\n  k:\n    a: 2\n"
        "other:\n  <<: *b\n"
    )

    assert _merged_written(_COMMENTED_HEIRS, "der.k.a", 2) == expected


def test_an_edit_inside_the_anchor_itself_still_changes_every_heir():
    # 護欄（第 6 條）：改的是 anchor 來源本身，照現行改到 base，der、other 跟著變。
    written, read = _edited(_HEIRS, "base.k.a", 2)
    expected = _HEIRS.replace("    a: 1\n", "    a: 2\n")

    assert (written, read["der"]["k"]["a"], read["other"]["k"]["a"]) == (expected, 2, 2)


def test_an_inherited_field_sent_its_own_value_leaves_the_file_unchanged():
    # 護欄（第 7 條）：送同值，文件逐位元組不變，der 底下沒有多出本地 k（同 #474）。
    assert _merged_written(_HEIRS, "der.k.a", 1) == _HEIRS


# 第 8 條與 Q1（多來源，協調工作階段 2026-12-05 定併進）：同一個原因、同一種修法的其他寫法。斷言：
# anchor 那幾行逐字不變、另一個繼承者（沒有時用 anchor 本身）讀回不變、被改的讀回是新值、`&`／`*`
# 個數和原文相同。
_TAIL = "der:\n  <<: *b\n  m: 1\nother:\n  <<: *b\n"
_NESTED_HEAD = "base: &b\n  k:\n    x:\n      y: 1\n"
_LIST_HEAD = "base: &b\n  l:\n  - 1\n  - 2\n"
_ITEM_HEAD = "base: &b\n  k:\n    a: 1\n"
_MULTI_HEAD = "base: &a\n  k:\n    a: 1\nalt: &c\n  j: 2\n"


@pytest.mark.parametrize(
    ("head", "tail", "path", "value", "reads"),
    [
        pytest.param(
            _NESTED_HEAD,
            _TAIL,
            "der.k.x.y",
            2,
            {("other", "k", "x", "y"): 1, ("der", "k", "x", "y"): 2},
            id="nested",
        ),
        pytest.param(
            _LIST_HEAD, _TAIL, "der.l[1]", 3, {("other", "l"): [1, 2], ("der", "l"): [1, 3]},
            id="list-index",
        ),
        pytest.param(
            _ITEM_HEAD,
            "items:\n- <<: *b\n  m: 1\n",
            "items[0].k.a",
            2,
            {("base", "k", "a"): 1, ("items", 0, "k", "a"): 2},
            id="in-a-list",
        ),
        pytest.param(
            _MULTI_HEAD,
            "der:\n  <<: [*a, *c]\n  m: 1\nother:\n  <<: *a\n",
            "der.k.a",
            2,
            {("other", "k", "a"): 1, ("der", "k", "a"): 2},
            id="several-anchors",
        ),
        pytest.param(
            _LIST_HEAD, _TAIL, "der.l", [1, 3], {("other", "l"): [1, 2], ("der", "l"): [1, 3]},
            id="list-whole",
        ),
    ],
)
def test_an_edit_inside_an_inherited_value_leaves_the_anchor_alone(head, tail, path, value, reads):
    # `reads`：讀回時另一個繼承者（沒有時用 anchor 本身）與被改的那一個各該是什麼。`list-whole` 是
    # 護欄（頁面的送法：整份清單送回，main 上就建新的清單，不碰 base 的）。
    text = head + tail
    written, read = _edited(text, path, value)

    assert (
        written.startswith(head + tail.split("\n", 1)[0] + "\n"),
        {keys: _at(read, keys) for keys in reads},
        written.count("&"),
        written.count("*"),
    ) == (True, reads, text.count("&"), text.count("*"))


_STAMPED_HEAD = "base: &b\n  k:\n    a: 1\n    t: 2001-12-14t21:59:43.10-05:00\n    d: 2001-12-14\n"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        pytest.param("der.k.a", 2, id="path"),
        pytest.param(
            "der", {"m": 1, "k": {"a": 2, "t": _YAML_MOMENT_SENT, "d": _YAML_DAY_SENT}}, id="whole"
        ),
    ],
)
def test_an_edit_inside_an_inherited_object_keeps_its_dates_and_timestamps(path, value):
    # 動工提醒（7371993272）：k 裡另有時間戳與日期；der 那份的值不變（CI 的 ruamel 0.19.1 上
    # `copy.deepcopy` 會丟掉時間戳的小數秒與時區，探測量到），也不和 anchor 共用物件（共用會寫成
    # `&id001`／`*id001`：`whole` 在 main 上就是這樣）。
    written, read = _edited(_STAMPED_HEAD + _TAIL, path, value)
    kept = {"t": _YAML_MOMENT, "d": _YAML_DAY}

    assert (
        written.startswith(_STAMPED_HEAD + "der:\n"),
        written.count("&"),
        _typed(read["der"]["k"]),
        _typed(read["other"]["k"]),
    ) == (True, 1, _typed({"a": 2, **kept}), _typed({"a": 1, **kept}))


_PARTIAL_HEAD = "base: &b\n  k:\n    a: 1\n    b:\n      c: 1\n"
_PARTIAL_K = {"a": 2, "b": {"c": 1}}


@pytest.mark.parametrize(
    ("tail", "path", "value", "edited"),
    [
        pytest.param(
            "der:\n  <<: *b\n  m: 1\n", "der", {"m": 1, "k": _PARTIAL_K}, ("der", "k"), id="der"
        ),
        pytest.param(
            "items:\n- <<: *b\n  m: 1\n", "items", [{"m": 1, "k": _PARTIAL_K}], ("items", 0, "k"),
            id="items",
        ),
        pytest.param("der:\n  <<: *b\n  m: 1\n", "der.k", _PARTIAL_K, ("der", "k"), id="path"),
    ],
)
def test_an_inherited_object_sent_back_with_one_field_changed_adds_no_alias(
    tail, path, value, edited
):
    # 動工提醒（7417832480）：整個物件送回、只改繼承物件裡的一格；沒改的子物件 b 不和 anchor 共用
    # （共用會寫成 `b: &id001`／`b: *id001`，連 anchor 那幾行都改了）。`items`：清單元素整份送回
    # （協調工作階段 2026-12-05 定併進）；`path`：直接呼叫 API 送整個 k。
    written, read = _edited(_PARTIAL_HEAD + tail, path, value)

    assert (
        written.startswith(_PARTIAL_HEAD + tail.split("\n", 1)[0] + "\n"),
        "&id" in written or "*id" in written,
        _at(read, edited),
    ) == (True, False, _PARTIAL_K)


def test_an_edit_inside_an_inherited_one_line_object_keeps_it_on_one_line():
    # 一行寫法照舊（協調工作階段 2026-12-05 定的；依據 §5.2 與 #482 方向 1「只拿掉註解，其他屬性
    # 照搬」）。
    text = "base: &b\n  k: {a: 1, b: 2}\n" + _TAIL
    expected = (
        "base: &b\n  k: {a: 1, b: 2}\nder:\n  <<: *b\n  m: 1\n  k: {a: 2, b: 2}\n"
        "other:\n  <<: *b\n"
    )

    assert _merged_written(text, "der.k.a", 2) == expected


# ── #482：整個換掉只經 merge 繼承的物件時，來源物件的註解只寫一次 ─────────────────────────────────
# 需求檔 §5.2「保留原檔的註解……僅改動使用者實際修改的部分」：`der` 經 `<<: *b` 繼承物件 `k`，
# 整個換掉 `der` 底下的 `k`（直接呼叫 API 送整個物件；頁面改清單裡帶 `<<` 的物件時送整份清單）時，
# 註解屬於 `base` 那份，不再寫到 `der` 底下；只拿掉註解，一行寫法等其他屬性照搬（協調工作階段
# 2026-12-03 依 §5.2 定的）。不經繼承的物件、帶 `<<` 的物件自己寫出來的鍵，照現行搬註解。

_COMMENTED = "base: &b\n  k:\n    a: 1  # 原值\nder:\n  <<: *b\n  m: 1\n"
_COMMENTED_HEAD = "base: &b\n  k:\n    a: 1  # 原值\n"


@pytest.mark.parametrize(
    ("text", "path", "value", "edited"),
    [
        pytest.param(_COMMENTED, "der.k", {"a": 2}, ("der", "k", "a"), id="path"),
        pytest.param(
            _COMMENTED_HEAD + "items:\n- <<: *b\n  m: 1\n",
            "items",
            [{"m": 1, "k": {"a": 2}}],
            ("items", 0, "k", "a"),
            id="list",
        ),
        pytest.param(_COMMENTED, "der", {"m": 1, "k": {"a": 2}}, ("der", "k", "a"), id="whole"),
    ],
)
def test_replacing_an_inherited_object_writes_its_comment_once(text, path, value, edited):
    # 第 1 條（`path`：直接呼叫 API 送整個物件）、第 2 條（`list`：頁面送的整份清單）；`whole` 是
    # 整個 der 送回，走同一支程式（通則第一種）。`# 原值` 只出現一次、base 那幾行逐字不變、
    # 讀回新值。
    written, read = _edited(text, path, value)

    assert (
        written.count("# 原值"),
        written.startswith(_COMMENTED_HEAD),
        _at(read, edited),
    ) == (1, True, 2)


@pytest.mark.parametrize(
    ("text", "path", "value", "comment", "edited"),
    [
        pytest.param(
            "base: &b\n  l:\n  - 1  # 一\n  - 2\nder:\n  <<: *b\n  m: 1\n",
            "der.l",
            [1, 3],
            "# 一",
            (("der", "l"), [1, 3]),
            id="list",
        ),
        pytest.param(
            "base: &b\n  k:\n    a: 1\n# der 的設定\nder:\n  <<: *b\n  m: 1\n",
            "der.k",
            {"a": 2},
            "# der 的設定",
            (("der", "k", "a"), 2),
            id="whole-line",
        ),
        pytest.param(
            "base: &b\n  k:\n    x:\n      y: 1  # 原值\nder:\n  <<: *b\n  m: 1\n",
            "der.k",
            {"x": {"y": 2}},
            "# 原值",
            (("der", "k", "x", "y"), 2),
            id="nested",
        ),
        pytest.param(
            "base: &a\n  k:\n    a: 1  # 原值\nalt: &c\n  j: 2\nder:\n  <<: [*a, *c]\n  m: 1\n",
            "der.k",
            {"a": 2},
            "# 原值",
            (("der", "k", "a"), 2),
            id="several-anchors",
        ),
    ],
)
def test_replacing_an_inherited_value_writes_its_comment_once(text, path, value, comment, edited):
    # 第 7 條（同一個原因、同一種修法的其他寫法）與 Q1（多來源，協調工作階段 2026-12-05 定併進）：
    # 註解只出現一次、`der:` 以前（anchor 來源）逐字不變、讀回新值。`nested` 的子物件 `x` 是 base.k
    # 自己的鍵，擋「只在最上層不帶註解、下一層照搬」。
    written, read = _edited(text, path, value)
    keys, expected = edited

    assert (
        written.count(comment),
        written.split("der:\n", 1)[0] == text.split("der:\n", 1)[0],
        _at(read, keys),
    ) == (1, True, expected)


def test_replacing_a_plain_object_keeps_its_comment():
    # 護欄（第 4 條，第 3 例）：不經繼承的物件整個送回，註解照現行留在被改的那一行
    # （擋「一律不搬註解」）。
    written = _merged_written("k:\n  a: 1  # 原值\n  b: 1\n", "k", {"a": 2, "b": 1})

    assert written == "k:\n  a: 2  # 原值\n  b: 1\n"


@pytest.mark.parametrize(
    ("text", "path", "value"),
    [
        pytest.param(
            _COMMENTED_HEAD + "der:\n  <<: *b\n  k:\n    a: 1  # 本地\n  m: 1\n",
            "der.k",
            {"a": 2},
            id="object",
        ),
        pytest.param(
            _COMMENTED_HEAD + "items:\n- <<: *b\n  k:\n    a: 1  # 本地\n  m: 1\n",
            "items",
            [{"k": {"a": 2}, "m": 1}],
            id="list",
        ),
    ],
)
def test_replacing_an_objects_own_key_keeps_its_comment(text, path, value):
    # 護欄（第 5 條）：帶 `<<` 的物件自己寫出來的 `k`（覆蓋 anchor 的那份）照現行搬註解
    # （擋「物件帶 `<<` 就一律不帶註解」）。
    written = _merged_written(text, path, value)

    assert written == text.replace("    a: 1  # 本地\n", "    a: 2  # 本地\n")


def test_replacing_an_inherited_one_line_object_keeps_it_on_one_line():
    # 護欄（第 6 條）：只拿掉註解，一行寫法照搬（擋「只經繼承的物件整個不搬屬性」）。
    written = _merged_written("base: &b\n  k: {a: 1}\nder:\n  <<: *b\n  m: 1\n", "der.k", {"a": 2})

    assert (
        written.startswith("base: &b\n  k: {a: 1}\nder:\n"),
        "\n  k: {a: 2}\n" in written,
    ) == (True, True)


def test_replacing_the_anchor_itself_keeps_its_comment():
    # 護欄（留言 7368631016 的實作提示）：換掉的是 base 自己的 `k`，舊物件就是 anchor 那一份，
    # 但鍵是 base 自己寫出的——註解照現行留著，繼承者跟著變（擋「看物件身分判斷要不要帶註解」）。
    written, read = _edited(_COMMENTED, "base.k", {"a": 2})

    assert (written, read["der"]["k"]["a"]) == (_COMMENTED.replace("a: 1", "a: 2"), 2)


_STAMPED_ONLY = (
    "base: &b\n  k:\n    a: 1\n    t: 2001-12-14t21:59:43.10-05:00\nder:\n  <<: *b\n  m: 1\n"
)


def test_replacing_an_inherited_object_keeps_an_unchanged_timestamp_as_written():
    # 護欄（實作提示）：被換掉那一層只拿掉註解、原文行列照搬，所以 der 底下沒改的 `t` 照原文寫
    # （擋「改用值複本當屬性來源」——那樣 `t` 會寫成 ruamel 的 `2001-12-14T21:59:43.100000-05:00`）。
    written = _merged_written(_STAMPED_ONLY, "der.k", {"a": 2, "t": _YAML_MOMENT_SENT})

    assert written == _STAMPED_ONLY + "  k:\n    a: 2\n    t: 2001-12-14t21:59:43.10-05:00\n"


# ── T6：INI 的逗號清單改一格後照 configobj 的寫法寫回、讀回仍是清單（#484）──────────────────
# configobj 把 `a = 1, 2` 讀成清單 `["1", "2"]`，頁面改清單任何一格都送整個清單。寫回照
# configobj 讀清單的規則（`, ` 分隔、只有一格時尾端加逗號），讀回仍是清單：需求檔 §3.4（解析後是
# 同一套資料結構）、§5.2（僅改動使用者實際修改的部分）、不變式 2（不靜默改型別）。每一格照單一值的
# 規則轉成文字、加引號（F16）；寫不出來的格具名拒絕、文件一個位元組都不變。

_COMMA = "[s]\na = 1, 2\n"


def _ini_edit(text: str, path: str, value: object) -> tuple[str, object]:
    """改 `path` 的值之後回（寫出全文, 讀回的那個值）。"""
    parsed = parse(text, "ini")
    set_value(parsed, path, value)
    out = dump(parsed)
    read = values(parse(out, "ini"))
    for name in path.split("."):
        read = read[name]
    return out, read


def _other_lines(out: str) -> list[str]:
    """寫出全文裡 `a = ` 那一行以外的行。"""
    return [line for line in out.split("\n") if not line.startswith("a = ")]


def _refused_and_unchanged(text: str, value: object) -> str:
    """`s.a` 改成 `value` 要丟具名的 `UnrepresentableValue`；回之後的文件全文。"""
    parsed = parse(text, "ini")
    with pytest.raises(core_errors.UnrepresentableValue):
        set_value(parsed, "s.a", value)
    return dump(parsed)


def test_an_ini_comma_list_with_one_element_changed_reads_back_as_a_list():
    # 第 1 例：只改第二格（修之前寫成 `a = "['1', '3']"`、讀回是字串）。
    assert _ini_edit(_COMMA, "s.a", ["1", "3"]) == ("[s]\na = 1, 3\n", ["1", "3"])


def test_an_ini_plain_value_changed_is_written_as_that_value():
    # 護欄（第 2 例，修之前就綠）：沒有逗號的單一值照現行，只有值變。
    parsed = parse("[s]\na = 1\n", "ini")

    set_value(parsed, "s.a", "3")

    assert dump(parsed) == "[s]\na = 3\n"


def test_an_ini_list_element_containing_a_comma_reads_back_as_one_element():
    # 含逗號的格要加引號才不被拆開；用哪一種引號照 F16，不規定。`a = ` 那一行以外逐位元組不變。
    out, read = _ini_edit('[s]\na = "x, y", z\n', "s.a", ["x, y", "w"])

    assert (read, _other_lines(out)) == (["x, y", "w"], ["[s]", ""])


def test_an_ini_list_element_containing_one_kind_of_quote_reads_back():
    out, read = _ini_edit(_COMMA, "s.a", ["it's", "2"])

    assert (read, _other_lines(out)) == (["it's", "2"], ["[s]", ""])


def test_an_ini_list_element_with_both_kinds_of_quotes_is_refused_and_the_document_is_unchanged():
    # configobj 的清單格不認三引號：同時含單、雙引號的格寫不出來。
    assert _refused_and_unchanged(_COMMA, ["a'b\"c", "2"]) == _COMMA


def test_an_ini_one_element_list_reads_back_as_a_list():
    # 只有一格：尾端的逗號讓 configobj 讀成清單。
    _, read = _ini_edit("[s]\na = 1,\n", "s.a", ["3"])

    assert read == ["3"]


def test_an_ini_comma_list_without_a_section_is_written_as_a_list():
    out, _ = _ini_edit("a = 1, 2\n", "a", ["1", "3"])

    assert out == "a = 1, 3\n"


@pytest.mark.parametrize(
    ("value", "written", "read"),
    [
        pytest.param([1, 3], "[s]\na = 1, 3\n", ["1", "3"], id="int"),
        pytest.param([True, "2"], "[s]\na = True, 2\n", ["True", "2"], id="bool"),
        pytest.param([None, "2"], "[s]\na = None, 2\n", ["None", "2"], id="null"),
    ],
)
def test_non_string_elements_in_an_ini_list_are_written_like_single_values(value, written, read):
    # API 送得出非字串的格（頁面送不出）：照單一值現在的規則經 `str()` 轉成文字（12/3 定的）。
    assert _ini_edit(_COMMA, "s.a", value) == (written, read)


@pytest.mark.parametrize(
    "value", [pytest.param([["1"], "2"], id="list"), pytest.param([{"k": "1"}, "2"], id="object")]
)
def test_a_list_or_object_element_in_an_ini_list_is_refused_and_the_document_is_unchanged(value):
    # 逗號清單寫不出巢狀結構：比照 F16「無法無損表示的值」。
    assert _refused_and_unchanged(_COMMA, value) == _COMMA


def test_a_quoted_ini_list_element_with_a_hash_keeps_it_and_writes_it_once():
    # 動工提醒（留言 7368970376）：引號裡的 ` #` 不是註解，清單的每一格也是。修之前改第二格回
    # 「讀回不一樣」；只修清單的寫法、不修註解的界線，會寫出 `a = 'x #y', w #y", z`（`#y` 兩次）。
    out, read = _ini_edit('[s]\na = "x #y", z\n', "s.a", ["x #y", "w"])

    assert (out.count("#y"), read) == (1, ["x #y", "w"])


def test_an_ini_comma_list_keeps_its_inline_comment():
    # 護欄：清單後面的行內註解照原樣留著。
    out, _ = _ini_edit("[s]\na = 1, 2  # c\n", "s.a", ["1", "3"])

    assert out == "[s]\na = 1, 3  # c\n"


def test_an_ini_list_emptied_is_written_as_a_lone_comma_and_reads_back_empty():
    # 清空成空清單照 configobj 的寫法寫成 `,`（2026-12-05 定的；修之前寫成 `[]`、讀回是字串）。
    assert _ini_edit(_COMMA, "s.a", []) == ("[s]\na = ,\n", [])


# ── T6：INI 的單一值送物件 → 具名拒絕、文件一個位元組都不變（#485）──────────────────────────
# 直接呼叫 API 才送得出（頁面照讀到的型別給文字框）。INI 的一個鍵寫不出物件（巢狀只有區段）：
# 需求檔不變式 2、§3.4；比照 F16「無法無損表示的值 → 具名例外」與 #484 清單的格是物件時的拒絕。
# 數字、布林、null 照單一值現在的規則經 `str()` 轉成文字（協調工作階段 2026-12-03 定的）。

_ONE_VALUE = "[s]\na = 1\n"


def _refused_with_text_kept(text: str, path: str, value: object) -> str:
    """`path` 改成 `value` 要丟具名的 `UnrepresentableValue`；回之後的文件全文。"""
    parsed = parse(text, "ini")
    with pytest.raises(core_errors.UnrepresentableValue):
        set_value(parsed, path, value)
    return dump(parsed)


def test_an_object_sent_to_an_ini_value_is_refused_and_the_document_is_unchanged():
    # 第 1 例（修之前寫成 `a = "{'k': '1'}"`，存草稿、進版都回成功）。
    assert _refused_with_text_kept(_ONE_VALUE, "s.a", {"k": "1"}) == _ONE_VALUE


@pytest.mark.parametrize(
    ("text", "path", "value"),
    [
        pytest.param(_ONE_VALUE, "s.a", {"k": {"m": "1"}}, id="nested"),
        pytest.param(_ONE_VALUE, "s.a", {}, id="empty"),
        pytest.param("a = 1\n", "a", {"k": "1"}, id="no-section"),
        pytest.param("[s]\na = 1, 2\n", "s.a", {"k": "1"}, id="comma-list"),
    ],
)
def test_other_objects_sent_to_an_ini_value_are_refused_and_the_document_is_unchanged(
    text, path, value
):
    # 同一個原因的其他寫法：巢狀更深、空物件、沒有區段的鍵、原本是逗號清單的鍵。
    assert _refused_with_text_kept(text, path, value) == text


@pytest.mark.parametrize(
    ("value", "written"),
    [
        pytest.param(3, "[s]\na = 3\n", id="number"),
        pytest.param(True, "[s]\na = True\n", id="true"),
        pytest.param(None, "[s]\na = None\n", id="null"),
    ],
)
def test_a_number_boolean_or_null_sent_to_an_ini_value_is_written_as_text(value, written):
    # 護欄（修之前就綠）：只擋物件，數字、布林、null 照 `str()` 寫成文字。
    parsed = parse(_ONE_VALUE, "ini")

    set_value(parsed, "s.a", value)

    assert dump(parsed) == written


# ── T6：INI 改一個單一值時照原本的引號寫（#486）──────────────────────────────────────────────
# 需求檔 §5.2「保留原檔的註解、引號樣式與鍵順序」、§7.5.2「引號由系統處理，使用者不需知道何時
# 要加」：使用者改的是值的內容，原本的引號不是使用者改的部分。修之前只看新值需不需要加引號（F16），
# `'x'` 改成 `y` 寫出 `y`。新值含原本那種引號的字元時照 F16 換成寫得出的（修法 A，協調工作階段
# 2026-12-03 依需求檔定的）：單引號與單引號的三引號看 `'`，雙引號與雙引號的三引號看 `"`。

_SINGLE = "[s]\nname = 'x'\n"
_DOUBLE = '[s]\nname = "x"\n'
_TRIPLE_SINGLE = "[s]\nname = '''x'''\n"
_TRIPLE_DOUBLE = '[s]\nname = """x"""\n'


@pytest.mark.parametrize(
    ("text", "written"),
    [
        pytest.param(_SINGLE, "[s]\nname = 'y'\n", id="single"),
        pytest.param(_DOUBLE, '[s]\nname = "y"\n', id="double"),
    ],
)
def test_changing_a_quoted_ini_value_keeps_its_quotes(text, written):
    # 第 1、2 例（修之前都寫成 `name = y`）。
    assert _ini_edit(text, "s.name", "y")[0] == written


def test_changing_an_unquoted_ini_value_changes_only_its_value():
    # 護欄（第 3 例，修之前就綠）：原本沒有引號的照 F16。
    assert _ini_edit("[s]\nname = x\n", "s.name", "y")[0] == "[s]\nname = y\n"


def test_a_new_ini_value_with_the_original_quote_and_a_hash_reads_back_the_same():
    # 護欄（修之前就綠）：擋「一律沿用原本的引號」——照原本的單引號寫成 `'a' #b'`，`#b'` 會被讀成
    # 註解。用哪一種引號不規定：寫出的文件解析得過、讀回的是新值。
    assert _ini_edit(_SINGLE, "s.name", "a' #b")[1] == "a' #b"


@pytest.mark.parametrize(
    ("text", "value", "written"),
    [
        pytest.param(_SINGLE, "it's", "[s]\nname = \"it's\"\n", id="single"),
        pytest.param(_TRIPLE_SINGLE, "it's", "[s]\nname = \"it's\"\n", id="triple-single"),
        pytest.param(_DOUBLE, 'say "hi"', "[s]\nname = 'say \"hi\"'\n", id="double"),
        pytest.param(_TRIPLE_DOUBLE, 'say "hi"', "[s]\nname = 'say \"hi\"'\n", id="triple-double"),
        pytest.param(_SINGLE, "it's \"a\"", "[s]\nname = '''it's \"a\"'''\n", id="both-quotes"),
    ],
)
def test_a_new_ini_value_with_the_original_kind_of_quote_is_quoted_by_the_f16_rule(
    text, value, written
):
    # 護欄（修之前就綠）：修法 A 看引號的字元。前三則擋「先照原本的引號寫、讀回不一樣才換」
    # （`'it's'` 要靠讀取器寬鬆才讀得回）、「三引號只看新值含不含整個三引號」與「只處理單引號」；
    # 後兩則（動工補充第 1 點）擋「雙引號的三引號只看外框」與「換成另一種單字元引號、不照 F16」。
    assert _ini_edit(text, "s.name", value)[0] == written


@pytest.mark.parametrize(
    ("text", "path", "value", "written"),
    [
        pytest.param("name = 'x'\n", "name", "y", "name = 'y'\n", id="no-section"),
        pytest.param(
            "[s]\nname = 'x'  # 說明\n", "s.name", "y", "[s]\nname = 'y'  # 說明\n", id="comment"
        ),
        pytest.param(_DOUBLE, "s.name", "a b ", '[s]\nname = "a b "\n', id="needs-quotes"),
        pytest.param(
            _TRIPLE_SINGLE, "s.name", "y", "[s]\nname = '''y'''\n", id="triple-single"
        ),
        pytest.param(
            _TRIPLE_DOUBLE, "s.name", "y", '[s]\nname = """y"""\n', id="triple-double"
        ),
    ],
)
def test_changing_a_quoted_ini_value_elsewhere_keeps_its_quotes(text, path, value, written):
    # 同一個原因、同一種修法的其他寫法：沒有區段的鍵、帶行內註解、新值要加引號而原本是雙引號
    # （修之前照 F16 先選單引號）、單引號與雙引號的三引號。
    assert _ini_edit(text, path, value)[0] == written


def test_a_comma_list_changed_to_one_ini_value_is_written_by_the_f16_rule():
    # 護欄（修之前就綠）：原本是逗號清單（每一格都加了引號）的鍵送單一值，不把整串清單當成一個加了
    # 引號的值，照 F16 寫。跨型別另判（#484、#485 那兩列）；那邊若改成拒絕，同一個 PR 改寫這則。
    assert _ini_edit("[s]\nname = 'a', 'b'\n", "s.name", "y")[0] == "[s]\nname = y\n"


# ── #488：YAML 物件的鍵是日期或時間戳時，照 API 給的寫法對到舊鍵 ─────────────────────────────
# `GET /api/configs/{uid}` 把日期、時間戳鍵給成字串（JSON 的鍵只能是字串），頁面與 API 送回的鍵也是
# 字串。型別由系統決定、使用者不能改（需求檔 §7.5.1），送回的鍵等於舊鍵在 API 給的寫法，就是那個
# 舊鍵（§5.2「僅改動使用者實際修改的部分」；比對同 #475 對值的做法）：路徑找得到、清單整份送回時
# 沿用舊鍵（原文寫法、位置不變）。沒改的時間戳鍵照原文寫（同 #401 對值）。字面相同的鍵照現行先比。
# 路徑照 `types` 給的寫法（鍵裡的點寫成 `\.`）；送回的鍵照抄 API 給的寫法（`_YAML_MOMENT_SENT`）。

_KEYED = "m: {2001-12-14: a, 2001-12-14t21:59:43.10-05:00: b, n: 1}\n"
_MOMENT_PATH = "2001-12-14T21:59:43\\.100000-05:00"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        pytest.param(
            f"m.{_YAML_DAY_SENT}",
            "m: {2001-12-14: c, 2001-12-14t21:59:43.10-05:00: b, n: 1}\n",
            id="date",
        ),
        pytest.param(
            f"m.{_MOMENT_PATH}",
            "m: {2001-12-14: a, 2001-12-14t21:59:43.10-05:00: c, n: 1}\n",
            id="timestamp",
        ),
    ],
)
def test_a_value_under_a_date_or_timestamp_key_is_changed_by_its_api_spelled_path(path, expected):
    # 驗收第 1 例兩則：另一個鍵（沒改的時間戳鍵）也照原文寫。
    assert _merged_written(_KEYED, path, "c") == expected


@pytest.mark.parametrize(
    ("text", "sent", "expected"),
    [
        pytest.param(
            "l: [{2001-12-14: a, n: 1}]\n",
            [{_YAML_DAY_SENT: "a", "n": 2}],
            "l: [{2001-12-14: a, n: 2}]\n",
            id="date",
        ),
        pytest.param(
            "l: [{2001-12-14t21:59:43.10-05:00: a, n: 1}]\n",
            [{_YAML_MOMENT_SENT: "a", "n": 2}],
            "l: [{2001-12-14t21:59:43.10-05:00: a, n: 2}]\n",
            id="timestamp",
        ),
    ],
)
def test_a_date_or_timestamp_key_in_a_list_sent_back_whole_keeps_its_place_and_spelling(
    text, sent, expected
):
    # 驗收第 2、3 例：照頁面改清單一格的送法，整份送回、只把 n 改成 2。
    assert _merged_written(text, "l", sent) == expected


def test_an_unchanged_timestamp_key_is_written_as_it_was():
    # 驗收：改同一個物件裡別的值，沒改的時間戳鍵照原文寫（和鍵的配對無關）。
    written = _merged_written("m: {2001-12-14t21:59:43.10-05:00: b, n: 1}\n", "m.n", 2)

    assert written == "m: {2001-12-14t21:59:43.10-05:00: b, n: 2}\n"


@pytest.mark.parametrize(
    ("text", "path", "value", "expected"),
    [
        pytest.param(
            "m: {'2001-12-14': a, n: 1}\n", "m.2001-12-14", "c", "m: {'2001-12-14': c, n: 1}\n",
            id="path",
        ),
        pytest.param(
            "l: [{'2001-12-14': a, n: 1}]\n",
            "l",
            [{"2001-12-14": "a", "n": 2}],
            "l: [{'2001-12-14': a, n: 2}]\n",
            id="list",
        ),
    ],
)
def test_a_quoted_date_like_string_key_is_still_matched_as_written(text, path, value, expected):
    # 護欄：字面相同的字串鍵照現行（先比字面）。
    assert _merged_written(text, path, value) == expected


# merge 共用的日期鍵（協調工作階段 2026-12-03 定的方向 4）：沿用的舊鍵是 anchor 那一份的鍵物件，
# 寫成別的物件的鍵時不得默默改到 anchor 那幾行、不得新增 `&id`／`*id`。

_DATE_BASE = "base: &b\n  2001-12-14: a\n"
_MOMENT_BASE = "base: &b\n  2001-12-14t21:59:43.10-05:00: a\n"
_DER = "der:\n  <<: *b\n  n: 1\n"
_ITEMS = "items:\n- <<: *b\n  n: 1\n"


def _aliased(written):
    return "&id" in written or "*id" in written


def test_a_list_item_inheriting_a_date_key_sent_back_unchanged_keeps_it_inherited():
    # (a)：清單裡帶 `<<` 的物件，照頁面改 n 的送法整份送回。日期鍵只經繼承、值沒變，不寫成本地一行
    # （#474），所以 `2001-12-14` 只出現一次。
    written, read = _edited(_DATE_BASE + _ITEMS, "items", [{_YAML_DAY_SENT: "a", "n": 2}])
    item = read["items"][0]

    assert (
        written.startswith(_DATE_BASE),
        _aliased(written),
        written.count("2001-12-14"),
        read["base"][_YAML_DAY],
        (item[_YAML_DAY], item["n"], _YAML_DAY_SENT in item),
    ) == (True, False, 1, "a", ("a", 2, False))


@pytest.mark.parametrize(
    ("head", "path", "key", "sent"),
    [
        pytest.param(_DATE_BASE, f"der.{_YAML_DAY_SENT}", _YAML_DAY, _YAML_DAY_SENT, id="date"),
        pytest.param(
            _MOMENT_BASE, f"der.{_MOMENT_PATH}", _YAML_MOMENT, _YAML_MOMENT_SENT, id="timestamp"
        ),
    ],
)
def test_changing_an_inherited_date_or_timestamp_key_adds_no_alias_and_leaves_the_anchor_alone(
    head, path, key, sent
):
    # (b)、(c)：單一路徑改只經繼承的日期鍵、時間戳鍵。時間戳那則另擋「複製鍵物件時丟掉小數秒
    # 或時區」。
    written, read = _edited(head + _DER, path, "c")
    der = read["der"]
    odd = [own for own in der if not isinstance(own, str)]

    assert (
        written.startswith(head),
        _aliased(written),
        read["base"][key],
        (der[key], len(odd), sent in der),
    ) == (True, False, "a", ("c", 1, False))


# 方向 4 的另外四條路（協調工作階段 2026-12-06 定併進）：斷言同上——anchor 那幾行開頭不變、
# 沒有 `&id`／`*id`、讀回新值、放日期鍵的那個物件沒有字串鍵。`reads` 是（新值的位置, 新值,
# 放日期鍵的物件）。

_DATE_OBJECT_BASE = "base: &b\n  2001-12-14:\n    a: 1\n"
_DATE_INSIDE_BASE = "base: &b\n  k:\n    2001-12-14: a\n    x: 1\n"


@pytest.mark.parametrize(
    ("head", "tail", "path", "value", "reads"),
    [
        # d：清單裡帶 `<<` 的物件，改繼承的日期鍵的值
        pytest.param(
            _DATE_BASE,
            _ITEMS,
            "items",
            [{_YAML_DAY_SENT: "c", "n": 1}],
            (("items", 0, _YAML_DAY), "c", ("items", 0)),
            id="list-item",
        ),
        # e：路徑經繼承的日期鍵再往下
        pytest.param(
            _DATE_OBJECT_BASE,
            _DER,
            f"der.{_YAML_DAY_SENT}.a",
            2,
            (("der", _YAML_DAY, "a"), 2, ("der",)),
            id="through-the-key",
        ),
        # f：在繼承的物件裡改別的欄位，物件裡有日期鍵（#481 的值複本）
        pytest.param(
            _DATE_INSIDE_BASE,
            _DER,
            "der.k.x",
            2,
            (("der", "k", "x"), 2, ("der", "k")),
            id="inside-a-copy",
        ),
        # g：整個 der 送回，繼承的物件裡有日期鍵、改別的欄位
        pytest.param(
            _DATE_INSIDE_BASE,
            _DER,
            "der",
            {"n": 1, "k": {_YAML_DAY_SENT: "a", "x": 2}},
            (("der", "k", "x"), 2, ("der", "k")),
            id="whole-object",
        ),
    ],
)
def test_an_inherited_date_key_carried_elsewhere_adds_no_alias_and_leaves_the_anchor_alone(
    head, tail, path, value, reads
):
    written, read = _edited(head + tail, path, value)
    changed, expected, holder = reads

    assert (
        written.startswith(head),
        _aliased(written),
        _at(read, changed),
        _YAML_DAY_SENT in _at(read, holder),
    ) == (True, False, expected, False)


# 同一個原因、同一種修法的其他寫法（斷言照第 1、2 例：整份文字）。

_TWO_DAYS = "l: [{2001-12-14: a, n: 1}, {2001-12-15: b, n: 1}]\n"


@pytest.mark.parametrize(
    ("text", "path", "value", "expected"),
    [
        pytest.param(
            "m:\n  2001-12-14: a\n  n: 1\n", "m.2001-12-14", "c", "m:\n  2001-12-14: c\n  n: 1\n",
            id="multiline",
        ),
        pytest.param(
            "m: {2001-12-14T21:59:43Z: a, n: 1}\n",
            "m.2001-12-14T21:59:43Z",
            "c",
            "m: {2001-12-14T21:59:43Z: c, n: 1}\n",
            id="zulu",
        ),
        pytest.param(
            "l: [{2001-12-14: a, n: 1}]\n", "l[0].2001-12-14", "c", "l: [{2001-12-14: c, n: 1}]\n",
            id="list-index",
        ),
        pytest.param(
            "m: {2001-12-14: {a: 1}, n: 1}\n",
            "m.2001-12-14.a",
            2,
            "m: {2001-12-14: {a: 2}, n: 1}\n",
            id="mid-path",
        ),
        pytest.param(
            "m: {2001-12-14: a, n: 1}\n",
            "m",
            {"2001-12-14": "c", "n": 1},
            "m: {2001-12-14: c, n: 1}\n",
            id="whole-object",
        ),
        pytest.param(
            _TWO_DAYS, "l", [{"2001-12-15": "b", "n": 1}], "l: [{2001-12-15: b, n: 1}]\n",
            id="drop-first",
        ),
        pytest.param(
            _TWO_DAYS,
            "l",
            [{"2001-12-15": "b", "n": 1}, {"2001-12-14": "a", "n": 1}],
            "l: [{2001-12-15: b, n: 1}, {2001-12-14: a, n: 1}]\n",
            id="reorder",
        ),
    ],
)
def test_other_spellings_of_a_date_key_keep_it_as_written(text, path, value, expected):
    assert _merged_written(text, path, value) == expected


def test_an_inherited_object_with_a_date_key_sent_back_unchanged_leaves_the_file_unchanged():
    # 其他寫法：只經繼承、裡面有日期鍵的物件原樣送回（照 API 給的寫法），算沒改，文件不變、照舊經
    # `<<` 繼承（#474）。
    text = _DATE_INSIDE_BASE + _DER

    assert _merged_written(text, "der.k", {_YAML_DAY_SENT: "a", "x": 1}) == text


def test_a_list_item_dropped_in_front_and_another_changed_keeps_the_date_key():
    # 其他寫法：清單刪掉前面的元素、留下的那一格也改了，仍配到原本的元素，日期鍵照原文。
    written = _merged_written(_TWO_DAYS, "l", [{"2001-12-15": "b", "n": 2}])

    assert written == "l: [{2001-12-15: b, n: 2}]\n"


def test_a_date_key_and_its_api_spelling_sent_together_are_kept_apart():
    # 只有直接呼叫 `set_value` 送得出（經 API 的鍵一律是字串）：同時送日期物件當鍵與它的字串寫法，
    # 字串鍵不對到已經送來的舊鍵，兩個鍵都留著，不默默併成一個（不變式 2）。
    written = _merged_written(
        "m: {2001-12-14: a, n: 1}\n", "m", {_YAML_DAY: "x", _YAML_DAY_SENT: "y", "n": 1}
    )
    read = values(parse(written, "yaml"))["m"]

    assert (read[_YAML_DAY], read[_YAML_DAY_SENT], len(read)) == ("x", "y", 3)


# ── #507：同一個對照表裡兩個鍵在 GET 的寫法相同，改寫它就具名拒絕、文件不動 ─────────────────
# 日期鍵 `2001-12-14` 與字串鍵 `'2001-12-14'`（整數 `1` 與 `'1'`、布林 `true` 與 `'true'`
# 同理）在 GET 的 JSON 裡寫成同一個鍵，API 與欄位表只給得出一個。經過它的路徑、整個物件或整份
# 清單送回含它，都具名拒絕（`UnrepresentableValue` 的一種，存草稿照同一條路回 422）。最上層的
# 對照表只擋第一段是那幾個鍵的路徑：擋了其他鍵等於整份 config 不能改（§7.1 原則 5，協調工作
# 階段定）。不用 `pytest.raises`：修之前改得成，紅在斷言。

_ALIKE = "m:\n  2001-12-14: a\n  '2001-12-14': b\n  n: 1\nother: 1\n"
_ALIKE_IN_A_LIST = "l:\n- 2001-12-14: a\n  '2001-12-14': b\n  n: 1\n"
_ALIKE_AT_THE_TOP = "2001-12-14: a\n'2001-12-14': b\nother: 1\n"
_ALIKE_MERGED = "base: &b\n  2001-12-14: a\nder:\n  <<: *b\n  '2001-12-14': b\n"


def _refused_alike(text, path, value):
    """回（有沒有被拒絕, 訊息, 之後 dump 的全文）。"""
    parsed = parse(text, "yaml")
    try:
        set_value(parsed, path, value)
    except core_errors.UnrepresentableValue as refused:
        return True, str(refused), dump(parsed)
    return False, "", dump(parsed)


@pytest.mark.parametrize(
    ("text", "path", "value", "said"),
    [
        pytest.param(_ALIKE, "m.2001-12-14", "c", ("m", "'2001-12-14'", (2, 3)), id="the-key"),
        pytest.param(_ALIKE, "m.n", 2, ("m", "'2001-12-14'", (2, 3)), id="through-it"),
        pytest.param(
            _ALIKE, "m", {"2001-12-14": "b", "n": 2}, ("m", "'2001-12-14'", (2, 3)),
            id="whole-object",
        ),
        pytest.param(
            _ALIKE_IN_A_LIST, "l", [{"2001-12-14": "b", "n": 2}],
            ("l[0]", "'2001-12-14'", (2, 3)), id="whole-list",
        ),
        pytest.param(
            _ALIKE_IN_A_LIST, "l[0].n", 2, ("l[0]", "'2001-12-14'", (2, 3)), id="list-index"
        ),
        pytest.param(
            _ALIKE_IN_A_LIST + "- x: 1\n", "l", [{"x": 1}], ("l[0]", "'2001-12-14'", (2, 3)),
            id="its-element-dropped",
        ),
        pytest.param(
            "top:\n  m:\n    2001-12-14: a\n    '2001-12-14': b\n", "top.m.2001-12-14", "c",
            ("top.m", "'2001-12-14'", (3, 4)), id="nested",
        ),
        pytest.param("m:\n  1: a\n  '1': b\n", "m.1", "c", ("m", "'1'", (2, 3)), id="int"),
        pytest.param(
            "m:\n  true: a\n  'true': b\n", "m.true", "c", ("m", "'true'", (2, 3)), id="bool"
        ),
        pytest.param(
            _ALIKE_MERGED, "der.2001-12-14", "c", ("der", "'2001-12-14'", (2, 5)), id="merge"
        ),
        pytest.param(
            _ALIKE_AT_THE_TOP, "2001-12-14", "c", ("最上層", "'2001-12-14'", (1, 2)),
            id="one-of-them-at-the-top",
        ),
        # 帶標籤的鍵照 YAML 1.2 讀（`!!str 5` 是字串 `5`），和 `'5'` 同一組：#508 讓 GET 給得出
        # 它之後就是這種情況。帶標籤那個鍵切出來的原文寫法沒量過，不斷言它。
        pytest.param(
            "m:\n  !!str 5: a\n  '5': b\n  n: 1\n", "m.n", 2, ("m", "'5'", (2, 3)), id="tagged"
        ),
    ],
)
def test_set_value_refuses_to_rewrite_a_map_with_keys_spelled_alike(text, path, value, said):
    # `said`：訊息要指名的（對照表路徑, 加引號那個鍵的原文寫法, 兩個鍵的行號）。
    where, quoted, lines = said
    refused, message, written = _refused_alike(text, path, value)

    named = (f"「{where}」" in message, quoted in message, "下一步：" in message)
    at = tuple(f"第 {line} 行" in message for line in lines)
    assert (refused, named, at, written) == (True, (True, True, True), (True, True), text)


@pytest.mark.parametrize(
    ("text", "path", "value", "expected"),
    [
        pytest.param(
            _ALIKE, "other", 2, _ALIKE.replace("other: 1\n", "other: 2\n"), id="another-key"
        ),
        pytest.param(
            _ALIKE_AT_THE_TOP, "other", 2, _ALIKE_AT_THE_TOP.replace("other: 1\n", "other: 2\n"),
            id="another-key-at-the-top",
        ),
        pytest.param(
            "m:\n  2001-12-14: a\n  n: 1\n", "m.2001-12-14", "c", "m:\n  2001-12-14: c\n  n: 1\n",
            id="only-the-date-key",
        ),
        pytest.param(
            "m:\n  '2001-12-14': b\n  n: 1\n", "m.2001-12-14", "c",
            "m:\n  '2001-12-14': c\n  n: 1\n", id="only-the-string-key",
        ),
        pytest.param(
            "a:\n  k: 1\nb:\n  k: 2\n", "a.k", 3, "a:\n  k: 3\nb:\n  k: 2\n", id="across-two-maps"
        ),
    ],
)
def test_set_value_without_keys_spelled_alike_in_the_way_works_as_before(
    text, path, value, expected
):
    assert _refused_alike(text, path, value) == (False, "", expected)


def test_set_value_sending_back_the_same_object_with_its_real_keys_is_not_refused():
    # 只有直接呼叫 `set_value` 送得出（經 API 的鍵一律是字串）：送回的物件和舊值相同（帶真的
    # 日期鍵），不算改寫——不拒絕，文件逐位元組不變。
    same_object = {_YAML_DAY: "a", "2001-12-14": "b", "n": 1}

    assert _refused_alike(_ALIKE, "m", same_object) == (False, "", _ALIKE)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("m:\n  !!str 5: a\n  n: 1\n", id="tagged-key"),
        pytest.param("m:\n  ? [a, b]\n  : 1\n  n: 1\n", id="complex-key"),
    ],
)
def test_set_value_through_a_map_with_a_key_the_api_cannot_spell_is_not_refused(text):
    # 帶標籤的鍵（GET 序列化不了，#508）、複合鍵：找同寫法的鍵時不因為它們丟錯，照常改得成。
    refused, message, written = _refused_alike(text, "m.n", 2)

    assert (refused, message, values(parse(written, "yaml"))["m"]["n"]) == (False, "", 2)


# ── #508：YAML 物件的鍵不是字串（整數、浮點、布林、`~`）時，照 GET 給的寫法對到舊鍵 ──────────
# GET 把這些鍵寫成 JSON 的字串鍵（`1`、`1.5`、`true`、`None`），頁面與 API 送回的也是這個寫法。
# 比照 #488 的日期鍵：送來的鍵字面對不到時，舊鍵在 GET 的寫法等於它、而且只有一個，就是那個舊鍵
# ——路徑改得到值，清單整份送回時鍵的型別與寫法不變（§5.2「僅改動使用者實際修改的部分」、不變式
# 2）。沒改的 `~` 鍵照原文寫（同 #488 的時間戳鍵）。修之前用路徑改丟 `UnknownPath`，清單整份送回
# 寫成 `'1': a` 這類。

# （id, 原文的寫法, GET 給的寫法, 路徑裡的那一段：鍵裡的點寫成 `\.`）
_NOT_STRINGS = [
    ("int", "1", "1", "1"),
    ("float", "1.5", "1.5", "1\\.5"),
    ("bool", "true", "true", "true"),
    ("null", "~", "None", "None"),
]


@pytest.mark.parametrize(
    ("written", "segment"),
    [pytest.param(written, segment, id=name) for name, written, _, segment in _NOT_STRINGS],
)
def test_a_value_under_a_key_that_is_not_a_string_is_changed_by_its_api_spelled_path(
    written, segment
):
    # 驗收第 1 條：路徑照 GET 給的寫法（`types` 的路徑）。
    text = f"m:\n  {written}: a\n  n: 1\n"

    assert _merged_written(text, f"m.{segment}", "c") == f"m:\n  {written}: c\n  n: 1\n"


@pytest.mark.parametrize(
    ("written", "sent"),
    [pytest.param(written, sent, id=name) for name, written, sent, _ in _NOT_STRINGS],
)
def test_a_key_that_is_not_a_string_in_a_list_sent_back_whole_keeps_its_type_and_spelling(
    written, sent
):
    # 驗收第 2 條：照頁面改清單一格的送法，整份送回（鍵照 GET 給的寫法）、只把 n 改成 2。
    text = f"l:\n- {written}: a\n  n: 1\n"

    assert _merged_written(text, "l", [{sent: "a", "n": 2}]) == f"l:\n- {written}: a\n  n: 2\n"


def test_a_string_key_that_looks_like_a_number_is_still_matched_as_written():
    # 護欄（驗收第 6 條）：字面相同的字串鍵照現行（先比字面）。
    written = _merged_written("m:\n  '1': a\n  n: 1\n", "m.1", "c")

    assert written == "m:\n  '1': c\n  n: 1\n"


def test_an_unchanged_null_key_is_written_as_it_was():
    # 驗收第 7 條：改同一個物件裡別的值，沒改的 `~` 鍵照原文寫（同 #488 的時間戳鍵）。
    assert _merged_written("m:\n  ~: a\n  n: 1\n", "m.n", 2) == "m:\n  ~: a\n  n: 2\n"


def _missed(text, path, value):
    """回（有沒有丟 UnknownPath, 之後 dump 的全文）。"""
    parsed = parse(text, "yaml")
    try:
        set_value(parsed, path, value)
    except UnknownPath:
        return True, dump(parsed)
    return False, dump(parsed)


@pytest.mark.parametrize(
    ("text", "path"),
    [
        pytest.param("m:\n  true: a\n  n: 1\n", "m.1", id="one-on-a-true-key"),
        pytest.param("m:\n  1: a\n", "m.true", id="true-on-a-one-key"),
    ],
)
def test_a_path_segment_is_not_turned_into_a_number_or_bool_to_find_a_key(text, path):
    # 護欄（驗收第 8 條）：擋「把路徑段轉成 int／bool 再查」的修法——Python 裡 `True == 1`，會改到
    # 另一個鍵。GET 的寫法不同（`true`、`1`），對不到，照舊 UnknownPath、文件不動。
    assert _missed(text, path, "c") == (True, text)


# 同一個原因、同一種修法的其他寫法（驗收第 9 條；斷言照第 1、2 條：整份文字）。

_ONE_INHERITED = "base: &b\n  1: a\nitems:\n- <<: *b\n  n: 1\n"
_TWO_ITEMS = "l:\n- 1: a\n  n: 1\n- 2: b\n  n: 1\n"


@pytest.mark.parametrize(
    ("text", "path", "value", "expected"),
    [
        pytest.param("m:\n  1:\n    k: a\n", "m.1.k", "c", "m:\n  1:\n    k: c\n", id="mid-path"),
        pytest.param("l:\n- 1: a\n", "l[0].1", "c", "l:\n- 1: c\n", id="list-index"),
        pytest.param(
            "m:\n  1: a\n  n: 1\n", "m", {"1": "a", "n": 2}, "m:\n  1: a\n  n: 2\n",
            id="whole-object",
        ),
        pytest.param(
            _ONE_INHERITED, "items", [{"1": "a", "n": 2}],
            _ONE_INHERITED.replace("  n: 1\n", "  n: 2\n"), id="merge",
        ),
        pytest.param(
            _TWO_ITEMS, "l", [{"2": "b", "n": 1}], "l:\n- 2: b\n  n: 1\n", id="drop-first"
        ),
        pytest.param(
            "l:\n- m:\n    1: a\n  n: 1\n", "l", [{"m": {"1": "a"}, "n": 2}],
            "l:\n- m:\n    1: a\n  n: 2\n", id="map-in-a-list-item",
        ),
        pytest.param(
            "l:\n- 1: a\n  n: 1\n", "l", [{"1": "c", "n": 1}], "l:\n- 1: c\n  n: 1\n",
            id="its-value-changed",
        ),
    ],
)
def test_other_spellings_of_a_key_that_is_not_a_string_keep_it_as_written(
    text, path, value, expected
):
    assert _merged_written(text, path, value) == expected


# ── #513：INI 有兩個以上的語法錯誤時，報第一個錯的行 ─────────────────────────────
# configobj 有兩個以上的錯誤時，丟一個沒有行號的總括錯誤：沒閉合的多行值後面
# 還有一行解析不了就是這樣（run 47732066823 量到 `line` 是 None）。要報第一個錯
# 的行（沒閉合的多行值就是它開始的那一行）：`line` 欄位與訊息的「（第 N 行）」
# 都要有，「（第」只出現一次。


def _ini_error_at(text: str, line: int) -> tuple[int | None, bool, int]:
    """（`line` 欄位, 訊息有沒有「（第 <line> 行）」, 「（第」出現幾次）。"""
    error = _syntax(text, "ini")
    said = str(error)
    return error.line, f"（第 {line} 行）" in said, said.count("（第")


def test_an_unclosed_ini_multiline_value_with_a_broken_next_line_reports_the_line_it_starts_on():
    assert _ini_error_at('a = """x\ny\n', 1) == (1, True, 1)


@pytest.mark.parametrize(
    ("text", "line"),
    [
        pytest.param("a = '''x\ny\"\"\"\n", 1, id="other-triple-quote-after"),
        pytest.param('[s]\na = """x\ny\n', 2, id="in-a-section"),
        pytest.param('a = 1\nb = """x\ny\n', 2, id="after-a-valid-line"),
        pytest.param("x\ny\n", 1, id="two-lines-neither-section-nor-key"),
    ],
)
def test_an_ini_with_several_syntax_errors_reports_the_first_errors_line(text, line):
    assert _ini_error_at(text, line) == (line, True, 1)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("a = '''x\n", id="one-line-only"),
        pytest.param('a = """x\nb = 1\n', id="next-line-valid"),
    ],
)
def test_an_ini_with_one_syntax_error_still_reports_its_line(text):
    # 護欄：只有一個錯時 configobj 直接丟那一個，行號本來就有。第一則
    # run 47732066823 量到 1；第二則下一行是合法的 `key = value`，只有
    # 多行值那一個錯（讀碼推論）。
    assert _ini_error_at(text, 1) == (1, True, 1)


def test_a_closed_ini_multiline_value_still_parses():
    # 護欄：合法的 INI 照舊解析（閉合的多行值讀成含換行的字串，同 F16-9 那則）。
    read = values(parse('a = """x\ny"""\nb = 1\n', "ini"))

    assert (read["a"], read["b"]) == ("x\ny", "1")
