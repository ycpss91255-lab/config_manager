"""core/validate — T3 第 1 層：語法、正規形式白名單、重複 key（#16）；第 2 層：結構描述（#39）。

第 1 層是**硬擋**（CONTEXT.md「驗證層級」）：能否解析，以及所有值是否符合正規形式白名單。
每個問題都要含行號與修正建議（三要素的「在哪裡」與「該怎麼改」；「檔案」由呼叫端補上，
核心層不知道路徑）——這本身是被測的行為。

依格式套有意義的規則（D3）：yaml 全套；toml／json／ini 只套「能否解析＋重複 key＋尾隨空白」，
縮排規則不套。重複 key 須**列出所有出現行號**，不是只報第二次。

第 2 層依 schema 檢查**解析後的資料**：型別、必填、拼錯的 key、數值範圍。同一份 schema 驗
yaml／toml／json 的等價內容，結果一致。每個問題除了行號與建議，另帶**欄位路徑**。

核心層：純函式，收字串、回問題清單，不碰檔案。
"""

import pytest

from config_manager.core.errors import SchemaInvalid, SyntaxParse
from config_manager.core.parse import parse
from config_manager.core.schema_check import ensure_valid_schema, field_hints
from config_manager.core.validate import check


def _lines(problems):
    return sorted(p.line for p in problems)


def _messages(problems):
    return "\n".join(p.message for p in problems)


# ── 合法內容 ─────────────────────────────────────────────────────────────────


def test_canonical_yaml_passes_with_an_empty_list():
    text = "enabled: true\nport: 8080\nratio: 0.5\nname: amr01\nnothing: null\n"

    assert check(text, "yaml") == []


# ── 能否解析 ─────────────────────────────────────────────────────────────────


def test_a_syntax_error_is_a_problem_naming_the_line():
    problems = check("a: [1, 2\nb: 3\n", "yaml")

    assert problems and problems[0].line is not None


# ── 正規形式白名單：布林 ────────────────────────────────────────────────────


def test_yes_is_rejected_with_line_and_a_suggested_spelling():
    problems = check("enabled: yes\n", "yaml")

    assert _lines(problems) == [1]
    assert "true" in problems[0].suggestion


def test_on_off_and_single_letters_are_rejected_too():
    text = "a: on\nb: off\nc: y\nd: n\n"

    assert _lines(check(text, "yaml")) == [1, 2, 3, 4]


# ── 正規形式白名單：整數 ────────────────────────────────────────────────────


def test_leading_zero_hex_underscore_and_plus_integers_are_rejected():
    text = "a: 08\nb: 0x1F\nc: 1_000\nd: +5\n"

    assert _lines(check(text, "yaml")) == [1, 2, 3, 4]


# ── 正規形式白名單：浮點 ────────────────────────────────────────────────────


def test_scientific_bare_dot_inf_and_nan_floats_are_rejected():
    text = "a: 1e3\nb: .5\nc: 1.\nd: inf\ne: nan\n"

    assert _lines(check(text, "yaml")) == [1, 2, 3, 4, 5]


def test_a_trailing_zero_float_is_a_warning_not_an_error():
    # `1.10` 解析為 1.1、尾數退掉，易與版本號字串混淆——列出來讓人確認，但不硬擋。
    problems = check("version: 1.10\n", "yaml")

    assert [p.severity for p in problems] == ["warning"]


# ── 正規形式白名單：null ────────────────────────────────────────────────────


def test_null_spellings_other_than_null_are_rejected():
    text = "a: ~\nb: Null\nc: NULL\n"

    assert _lines(check(text, "yaml")) == [1, 2, 3]


# ── 縮排與尾隨空白（yaml）──────────────────────────────────────────────────


def test_a_tab_indent_is_rejected_naming_the_line():
    problems = check("root:\n\tchild: 1\n", "yaml")

    assert _lines(problems) == [2]


def test_an_indent_that_is_not_a_multiple_of_two_is_rejected():
    problems = check("root:\n   child: 1\n", "yaml")

    assert _lines(problems) == [2]


def test_trailing_whitespace_is_rejected_naming_the_line():
    problems = check("a: 1  \nb: 2\n", "yaml")

    assert _lines(problems) == [1]


# ── 重複 key：列出所有出現行號 ─────────────────────────────────────────────


def test_a_duplicate_yaml_key_lists_every_line_it_appears_on():
    text = "a: 1\nb: 2\na: 3\nc: 4\na: 5\n"
    problems = check(text, "yaml")

    assert len(problems) == 1
    assert problems[0].lines == (1, 3, 5)
    assert "a" in problems[0].message


def test_duplicate_detection_is_scoped_to_the_same_parent_in_yaml():
    # 不同父層底下同名的 key 不是重複。
    text = "x:\n  a: 1\ny:\n  a: 2\n"

    assert check(text, "yaml") == []


def test_the_same_key_in_different_list_items_is_not_a_duplicate():
    # 清單的每個項目各自是一個物件：`topic` 在兩個項目裡各出現一次，不是重複。先前只有項目的
    # 第一個鍵（緊接在 `- ` 後面那個）被算進項目的範圍，其餘的鍵落到清單的父層而互撞，
    # 合法的內容因此存不了草稿。
    text = "sources:\n  - name: scan\n    topic: /scan\n  - name: cam\n    topic: /cam\n"

    assert check(text, "yaml") == []


def test_list_items_written_at_the_parent_indent_are_scoped_the_same_way():
    # 清單項目與父鍵同一層縮排（`sources:` 下一行直接 `- `）也是合法 YAML。
    text = "sources:\n- name: scan\n  topic: /scan\n- name: cam\n  topic: /cam\nlast: 1\n"

    assert check(text, "yaml") == []


def test_a_key_repeated_inside_one_list_item_is_still_a_duplicate():
    text = "sources:\n  - name: scan\n    topic: /scan\n    topic: /other\n"

    problems = check(text, "yaml")

    assert len(problems) == 1
    assert problems[0].lines == (3, 4)


def test_a_list_item_whose_keys_start_on_the_next_line_has_its_own_scope():
    # `-` 單獨一行、鍵從下一行開始，同樣是一個獨立的項目。
    text = "sources:\n  -\n    topic: /scan\n  -\n    topic: /cam\n"

    assert check(text, "yaml") == []


def test_nested_keys_under_a_list_item_do_not_collide_across_items():
    text = (
        "sources:\n  - name: scan\n    qos:\n      depth: 5\n"
        "  - name: cam\n    qos:\n      depth: 10\n"
    )

    assert check(text, "yaml") == []


# ── 其他格式：解析＋重複 key＋尾隨空白；縮排規則不套（D3）─────────────────


def test_toml_duplicate_key_in_the_same_table_lists_every_line():
    text = 'a = 1\nb = 2\na = 3\n'
    problems = check(text, "toml")

    assert [p.lines for p in problems] == [(1, 3)]


# toml 的表格陣列（#514）：每一筆 `[[cam]]` 條目底下的 `[cam.lens]` 是那一筆自己的表（TOML
# 1.0.0：對表格陣列的參照指向最近定義的那一筆），不同條目的同名子表格不是重複；同一個表裡的
# 同名 key 才是。表頭照 TOML 的鍵語法比（點號兩側的空白、引號不算）。SUB 是 #514 的原文：兩個
# `mm` 分屬兩筆條目。
_TOML_SUB = (
    "title = 'a'\n\n[[cam]]\nname = \"front\"\n[cam.lens]\nmm = 50  # 標準\n\n"
    "[[cam]]\nname = 'rear'\n[cam.lens]\nmm = 0x23\n"
)

_TOML_KEYS_UNDER_DIFFERENT_ENTRIES = [
    pytest.param(_TOML_SUB, id="sub-table"),
    pytest.param(
        "title = 'a'\n\n[[cam]]\nname = \"front\"\nmm = 50\n\n[[cam]]\nname = 'rear'\nmm = 35\n",
        id="flat",
    ),
    pytest.param(
        "[[cam]]\n[cam.lens.x]\nmm = 1\n\n[[cam]]\n[cam.lens.x]\nmm = 2\n", id="deeper-sub-table"
    ),
    pytest.param(
        "[[cam]]\n[[cam.mode]]\nfps = 30\n[cam.lens]\nmm = 1\n\n"
        "[[cam]]\n[[cam.mode]]\nfps = 60\n[cam.lens]\nmm = 2\n",
        id="sub-table-after-an-entry-array",
    ),
    pytest.param(
        "[srv]\nport = 1\n\n[[srv.cam]]\n[srv.cam.lens]\nmm = 1\n\n"
        "[[srv.cam]]\n[srv.cam.lens]\nmm = 2\n",
        id="array-under-a-table",
    ),
    pytest.param(
        "[[cam]]\n[cam . lens]\nmm = 1\n\n[[cam]]\n[cam . lens]\nmm = 2\n", id="spaced-header"
    ),
    pytest.param(
        '[[cam]]\n["cam".lens]\nmm = 1\n\n[[cam]]\n["cam".lens]\nmm = 2\n', id="quoted-header"
    ),
]


@pytest.mark.parametrize("text", _TOML_KEYS_UNDER_DIFFERENT_ENTRIES)
def test_toml_keys_under_different_array_entries_are_not_duplicates(text):
    assert check(text, "toml") == []


# 每格：(內容, 重複的 key, 全部行號)。依 TOML 這幾份都不合法、解析不了，`check` 回掃描的結果
# （error）。
_TOML_KEYS_REPEATED_IN_ONE_TABLE = [
    pytest.param(
        ('[[cam]]\nname = "front"\n[cam.lens]\nmm = 50\nmm = 51\n', "mm", (4, 5)),
        id="in-one-entry",
    ),
    pytest.param(
        ("[[cam]]\n[cam.lens]\nmm = 50\n[cam.lens]\nmm = 51\n", "mm", (3, 5)),
        id="entry-table-twice",
    ),
    # 擋「每個表頭都記行號」的錯修法。
    pytest.param(("[a]\nx = 1\n\n[a]\nx = 2\n", "x", (2, 5)), id="table-twice"),
    # 名字和表格陣列同開頭、但不在它底下：擋「一般表頭一律帶上最近一筆條目」與「只比名字開頭」
    # 的錯修法。
    pytest.param(
        ("[[cam]]\n[camera]\nk = 1\n\n[[cam]]\n[camera]\nk = 2\n", "k", (3, 7)),
        id="lookalike-name-between-entries",
    ),
    # 同一個表、兩次表頭寫法不同：照鍵語法拆表頭後是同一個表。
    pytest.param(
        ("[a.b]\nx = 1\n\n[a . b]\nx = 2\n", "x", (2, 5)), id="table-twice-spelled-differently"
    ),
]


@pytest.mark.parametrize("case", _TOML_KEYS_REPEATED_IN_ONE_TABLE)
def test_a_toml_key_repeated_in_one_table_is_a_duplicate_listing_every_line(case):
    text, key, lines = case

    found = [(p.lines, p.severity, f"key「{key}」" in p.message) for p in check(text, "toml")]

    assert found == [(lines, "error", True)]


def _syntax_error_line(text):
    """`parse()` 對同一份內容丟出的語法錯誤行號（期望值不寫死）。"""
    try:
        parse(text, "toml")
    except SyntaxParse as error:
        return error.line
    return None


def test_a_syntax_error_in_a_toml_array_of_tables_is_reported_instead_of_a_duplicate():
    # 解析不了時 `check` 先回重複 key 的掃描結果；兩筆條目各自的 `mm` 不是重複，回的要是真正的
    # 語法錯誤。
    text = _TOML_SUB + "oops = \n"

    found = [
        (p.line, p.message.startswith("toml 語法錯誤，解析不下去")) for p in check(text, "toml")
    ]

    assert found == [(_syntax_error_line(text), True)]


def test_a_malformed_toml_table_header_is_still_a_syntax_error():
    # 護欄（撰稿者加的，#514）：表頭照 TOML 的鍵語法拆，拆不了的表頭照舊回語法錯誤，不是丟例外。
    problems = check("[a b]\nx = 1\n", "toml")

    found = [p.message.startswith("toml 語法錯誤，解析不下去") for p in problems]

    assert found == [True]


def test_toml_indentation_is_not_judged():
    # toml 的縮排沒有語意，套 yaml 的 2 空白規則只會產生無意義的誤報。
    text = "[server]\n   port = 80\n\thost = 'x'\n"

    assert check(text, "toml") == []


def test_json_duplicate_key_in_the_same_object_lists_every_line():
    # json.loads 對重複 key 靜默取後者——那正是要在這裡大聲說出來的。
    text = '{\n  "a": 1,\n  "b": 2,\n  "a": 3\n}\n'
    problems = check(text, "json")

    assert [p.lines for p in problems] == [(2, 4)]


def test_json_duplicates_in_different_objects_are_not_duplicates():
    text = '{"x": {"a": 1}, "y": {"a": 2}}\n'

    assert check(text, "json") == []


def test_ini_duplicate_key_in_the_same_section_lists_every_line():
    text = "[main]\na = 1\nb = 2\na = 3\n"
    problems = check(text, "ini")

    assert [p.lines for p in problems] == [(2, 4)]


def test_ini_with_semicolon_comments_passes_the_first_layer():
    # 人工驗證 U06 的那份檔案：分號註解不是語法錯誤，也不算重複的鍵。
    text = "; 舊式 INI 設定\n[motion]\nmax_vel = 0.55\n; 第二個註解\nenabled = true\n"

    assert check(text, "ini") == []


def test_trailing_whitespace_is_rejected_in_every_format():
    assert _lines(check("a = 1 \n", "toml")) == [1]
    assert _lines(check('{"a": 1} \n', "json")) == [1]
    assert _lines(check("[s]\na = 1 \n", "ini")) == [2]


# ── 三要素 ───────────────────────────────────────────────────────────────────


def test_every_problem_carries_a_line_and_a_suggestion():
    text = "a: yes\nb: 08\nc: 1e3  \nd: ~\n"

    for problem in check(text, "yaml"):
        assert problem.line is not None
        assert problem.suggestion


# ── 第 2 層：結構描述（#39）──────────────────────────────────────────────────

_SCHEMA = {
    "type": "object",
    "properties": {
        "robot": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "max_vel": {"type": "number", "minimum": 0, "maximum": 2},
                "retries": {"type": "integer"},
                "mode": {"enum": ["auto", "manual"]},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
}

_YAML_BAD = "robot:\n  max_vel: fast\n  retries: 3\n  name: amr01\n"
_TOML_BAD = '[robot]\nmax_vel = "fast"\nretries = 3\nname = "amr01"\n'
_JSON_BAD = (
    '{\n  "robot": {\n    "max_vel": "fast",\n'
    '    "retries": 3,\n    "name": "amr01"\n  }\n}\n'
)


def _found(problems):
    return [(p.path, p.line) for p in problems]


def test_content_that_fits_the_schema_passes():
    text = "robot:\n  name: amr01\n  max_vel: 0.8\n  retries: 3\n  mode: auto\n"

    assert check(text, "yaml", schema=_SCHEMA) == []


def test_without_a_schema_the_second_layer_does_not_run():
    assert check(_YAML_BAD, "yaml") == []


def test_a_value_of_the_wrong_type_names_the_field_and_its_line():
    problems = check(_YAML_BAD, "yaml", schema=_SCHEMA)

    assert _found(problems) == [("robot.max_vel", 2)]
    assert "robot.max_vel" in problems[0].message and "數字" in problems[0].message
    assert problems[0].suggestion


def test_the_same_schema_judges_yaml_toml_and_json_alike():
    # JSON Schema 驗的是解析後的資料結構，不是 JSON 檔：三種格式的等價內容，結果一致。
    results = [
        check(text, fmt, schema=_SCHEMA)
        for text, fmt in ((_YAML_BAD, "yaml"), (_TOML_BAD, "toml"), (_JSON_BAD, "json"))
    ]

    assert [[p.path for p in found] for found in results] == [["robot.max_vel"]] * 3
    assert len({found[0].message for found in results}) == 1
    assert [found[0].line for found in results] == [2, 2, 3]


def test_a_number_out_of_range_is_a_problem_stating_the_limit():
    text = "robot:\n  name: amr01\n  max_vel: 2.5\n"

    problems = check(text, "yaml", schema=_SCHEMA)

    assert _found(problems) == [("robot.max_vel", 3)]
    assert "2.5" in problems[0].message and "2" in problems[0].suggestion


def test_a_missing_required_field_is_named_at_its_parent():
    text = "robot:\n  max_vel: 0.8\n"

    problems = check(text, "yaml", schema=_SCHEMA)

    assert _found(problems) == [("robot.name", 1)]
    assert "必填" in problems[0].message


def test_a_misspelled_key_is_named_with_the_closest_known_key():
    text = "robot:\n  name: amr01\n  max_vell: 0.8\n"

    problems = check(text, "yaml", schema=_SCHEMA)

    assert _found(problems) == [("robot.max_vell", 3)]
    assert "max_vel" in problems[0].suggestion


def test_a_value_outside_the_enum_lists_the_allowed_values():
    text = "robot:\n  name: amr01\n  mode: turbo\n"

    problems = check(text, "yaml", schema=_SCHEMA)

    assert _found(problems) == [("robot.mode", 3)]
    assert "auto" in problems[0].suggestion and "manual" in problems[0].suggestion


def test_a_float_is_not_accepted_where_an_integer_is_required():
    # ROS 區分 1 與 1.0：整數參數寫成 3.0 會讓 node 啟動失敗，所以這裡比 JSON Schema 的預設嚴。
    text = "robot:\n  name: amr01\n  retries: 3.0\n"

    problems = check(text, "yaml", schema=_SCHEMA)

    assert _found(problems) == [("robot.retries", 3)]
    assert "整數" in problems[0].message


def test_an_integer_is_accepted_where_a_number_is_required():
    text = "robot:\n  name: amr01\n  max_vel: 1\n"

    assert check(text, "yaml", schema=_SCHEMA) == []


def test_a_problem_inside_a_list_element_points_at_that_element():
    schema = {
        "type": "object",
        "properties": {
            "servers": {
                "type": "array",
                "items": {"type": "object", "properties": {"port": {"type": "integer"}}},
            }
        },
    }
    yaml_text = "servers:\n  - host: a\n  - host: b\n    port: eighty\n"
    toml_text = (
        '[[servers]]\nhost = "a"\nport = 80\n\n'
        '[[servers]]\nhost = "b"\nport = "eighty"\n'
    )
    json_text = (
        '{"servers": [\n  {"host": "a", "port": 80},\n'
        '  {"host": "b",\n   "port": "eighty"}\n]}\n'
    )

    assert _found(check(yaml_text, "yaml", schema=schema)) == [("servers[1].port", 4)]
    assert _found(check(toml_text, "toml", schema=schema)) == [("servers[1].port", 7)]
    assert _found(check(json_text, "json", schema=schema)) == [("servers[1].port", 4)]


def test_a_key_containing_a_dot_is_escaped_in_the_path():
    # 路徑文法與欄位表的參數列一致：key 內的字面點跳脫成 `\.`，介面才對得到那一列。
    schema = {"type": "object", "properties": {"a.b": {"type": "integer"}}}

    problems = check('"a.b": text\n', "yaml", schema=schema)

    assert [p.path for p in problems] == ["a\\.b"]


def test_an_ini_value_is_located_by_section_and_key():
    schema = {
        "type": "object",
        "properties": {"net": {"type": "object", "properties": {"mode": {"enum": ["dhcp"]}}}},
    }

    problems = check("[net]\nmode = static\n", "ini", schema=schema)

    assert _found(problems) == [("net.mode", 2)]


def test_a_rule_this_layer_has_no_wording_for_is_still_reported():
    # schema 用了這裡沒有專屬訊息的關鍵字（如 pattern）：照樣回報、指名規則，不靜默放行。
    schema = {"type": "object", "properties": {"name": {"type": "string", "pattern": "^amr"}}}

    problems = check("name: robot7\n", "yaml", schema=schema)

    assert _found(problems) == [("name", 1)]
    assert "pattern" in problems[0].message


def test_syntax_that_does_not_parse_is_only_a_first_layer_problem():
    # 解析不下去就沒有值可以驗——第 2 層不跑，回第 1 層的語法問題。
    problems = check("robot: [unclosed\n", "yaml", schema=_SCHEMA)

    assert len(problems) == 1 and problems[0].path is None


def test_raw_is_never_checked_against_a_schema():
    assert check("anything at all", "raw", schema=_SCHEMA) == []


def test_every_schema_problem_carries_a_path_a_line_and_a_suggestion():
    text = "robot:\n  max_vel: fast\n  retries: 3.5\n  mode: turbo\n  extra: 1\n"

    problems = check(text, "yaml", schema=_SCHEMA)

    # 五種問題各一：型別、整數、列舉、多出來的 key、缺必填。
    assert sorted(p.path for p in problems) == [
        "robot.extra", "robot.max_vel", "robot.mode", "robot.name", "robot.retries",
    ]
    assert all(p.line and p.suggestion for p in problems)


# ── schema 給介面的提示（#40）────────────────────────────────────────────────
# 欄位表依 schema 套範圍、步進、列舉選項、字串長度（F6）與說明。保證仍在後端（第 2 層）；
# 這份提示只讓介面在輸入當下就說得出問題。鍵與 `infer_types` 同一套路徑文法，介面才對得到那一列。


def test_hints_carry_range_step_choices_and_description_per_field():
    schema = {
        "type": "object",
        "properties": {
            "max_vel": {"type": "number", "minimum": 0, "maximum": 2, "multipleOf": 0.1,
                        "description": "最大線速度（m/s）"},
            "mode": {"enum": ["auto", "manual"]},
            "ratio": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1},
        },
    }

    assert field_hints(schema) == {
        "max_vel": {"minimum": 0, "maximum": 2, "multipleOf": 0.1,
                    "description": "最大線速度（m/s）"},
        "mode": {"enum": ["auto", "manual"]},
        "ratio": {"exclusiveMinimum": 0, "exclusiveMaximum": 1},
    }


def test_hints_follow_nested_objects_and_list_elements():
    schema = {
        "type": "object",
        "properties": {
            "robot": {"type": "object", "properties": {"speed": {"maximum": 3}}},
            "servers": {
                "type": "array",
                "items": {"type": "object", "properties": {"port": {"minimum": 1}}},
            },
            "ids": {"type": "array", "items": {"minimum": 0}},
        },
    }

    assert field_hints(schema) == {
        "robot.speed": {"maximum": 3},
        "servers[].port": {"minimum": 1},
        "ids[]": {"minimum": 0},
    }


def test_fields_without_any_hint_are_not_listed():
    # 只鎖型別的骨架沒有東西要提示——回空的，不是每個欄位一個空殼。
    schema = {"type": "object", "properties": {"count": {"type": "integer"}}}

    assert field_hints(schema) == {}


def test_a_key_containing_a_dot_is_escaped_in_the_hint_path():
    schema = {"type": "object", "properties": {"a.b": {"maximum": 1}}}

    assert field_hints(schema) == {"a\\.b": {"maximum": 1}}


def test_hints_carry_the_string_length_limits():
    # F6（人工驗收 U34）：字串的長度限制也交給介面——清空一個不能空白的欄位，才能在輸入當下就標示。
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 20, "description": "名稱"},
        },
    }

    assert field_hints(schema) == {"name": {"minLength": 1, "maxLength": 20, "description": "名稱"}}


def test_required_is_not_turned_into_a_field_hint():
    # required 只管「這個鍵在不在」，空字串照樣過。它若變成提示，介面就會擋下後端收的值（N-3）。
    # 放在巢狀物件上：根節點本來就不出提示，放在那裡量不到這件事。
    schema = {
        "type": "object",
        "properties": {
            "robot": {
                "type": "object",
                "required": ["name"],
                "properties": {"name": {"type": "string"}},
            },
        },
    }

    assert field_hints(schema) == {}


# ── T3：語法問題帶原因與建議、格式候選（第 7 批 F2）；prefixItems 的提示（F17）──────────


def test_a_wrong_format_choice_is_reported_with_the_parser_reason_and_the_candidates():
    problems = check('name = "x"\ncount = 3\n', "json")

    problem = problems[0]
    assert (
        len(problems),
        "Expecting value" in problem.message,
        "下一步" in problem.message,
        "內容也可解析為 toml" in problem.suggestion,
        "請確認是否應改選" in problem.suggestion,
    ) == (1, True, False, True, True)


def test_a_genuinely_broken_file_gets_a_syntax_suggestion_not_a_format_one():
    problems = check("a: [1, 2\nb: 3\n", "yaml")

    suggestion = problems[0].suggestion
    assert ("沒有閉合" in suggestion, "改選" in suggestion) == (True, False)


_PREFIXED = {
    "type": "object",
    "properties": {
        "vals": {
            "type": "array",
            "prefixItems": [{"minimum": 0}, {"maximum": 9}],
            "items": {"enum": ["x"]},
        }
    },
}


def test_hints_skip_the_generic_items_when_the_schema_has_prefix_items():
    # items 只管前綴之後的元素；掛到 vals[] 會把前兩個元素標錯（F17）。
    assert field_hints(_PREFIXED) == {}


def test_hints_still_follow_items_without_prefix_items():
    schema = {
        "type": "object",
        "properties": {"vals": {"type": "array", "items": {"enum": ["x"]}}},
    }

    assert field_hints(schema) == {"vals[]": {"enum": ["x"]}}


def test_validation_still_checks_prefix_elements_and_the_rest_with_prefix_items():
    # 提示不掛，驗證照舊：前綴元素違反 minimum、後續元素違反 enum 各一個問題；合法的照過。
    bad = check("vals: [-1, 3, 'y']\n", "yaml", schema=_PREFIXED)
    good = check("vals: [0, 3, 'x']\n", "yaml", schema=_PREFIXED)

    assert (
        sorted(problem.path for problem in bad if problem.path),
        [problem.path for problem in good if problem.path],
    ) == (["vals[0]", "vals[2]"], [])


# ── 第 2 層：YAML 1.2 是字串的 `=`、`<<`、`!!str`（#473）──────────────────────────


def test_yaml_1_2_strings_fit_a_schema_that_wants_strings():
    # 裸 `=`、`<<` 與 `!!str 0x1F` 照 YAML 1.2 是字串（需求檔 §6.3）：schema 要 string 時通過。
    schema = {
        "type": "object",
        "properties": {key: {"type": "string"} for key in ("eq", "mg", "s")},
    }

    assert check("eq: =\nmg: <<\ns: !!str 0x1F\n", "yaml", schema=schema) == []


# ── schema 檢查：指向這份 schema 以外的 `$ref`／`$dynamicRef` 就擋（#525）──────────────
# 驗證時不連網、不讀檔，能用的只有那一份 schema 本身（需求檔 §3.3.5、§2.2）。界線看解析後的
# URI：解析後屬於同一份文件（根、或嵌入的 `$id`）的照收，其他的都擋，不分會不會真的去抓。


def _fields(count, **top):
    return {**top, "type": "object", "properties": {"count": count}}


_REMOTE = "https://example.invalid/num.json"
_PLAIN = "http://example.invalid/num.json"
_FTP = "ftp://example.invalid/num.json"

# 每格：(schema, 訊息裡要有的值, 位置裡要有的一段)。
_EXTERNAL_REFS = {
    "http": (_fields({"$ref": _PLAIN}), _PLAIN, "count"),
    "https": (_fields({"$ref": _REMOTE}), _REMOTE, "count"),
    "ftp": (_fields({"$ref": _FTP}), _FTP, "count"),
    "file": (_fields({"$ref": "file:///tmp/num.json"}), "file:///tmp/num.json", "count"),
    "relative": (_fields({"$ref": "defs.json"}), "defs.json", "count"),
    "relative-pointer": (_fields({"$ref": "./a.json#/x"}), "./a.json#/x", "count"),
    "urn": (_fields({"$ref": "urn:example:elsewhere"}), "urn:example:elsewhere", "count"),
    "dynamic": (_fields({"$dynamicRef": _REMOTE}), _REMOTE, "count"),
    # 擋只認幾種開頭、只掃淺層的修法：參照藏在 items 底下的 allOf 裡。
    "nested": (
        _fields({"type": "array", "items": {"allOf": [{"$ref": _REMOTE}]}}),
        _REMOTE,
        "allOf",
    ),
}


@pytest.mark.parametrize("case", list(_EXTERNAL_REFS))
def test_a_ref_outside_the_schema_document_is_refused_naming_it(case):
    schema, ref, where = _EXTERNAL_REFS[case]

    with pytest.raises(SchemaInvalid) as raised:
        ensure_valid_schema(schema)

    # I/O 層包裝時只帶 reason，所以值、位置與下一步（放進同一份 schema 的 $defs）都要在 reason 裡。
    reason, message = raised.value.reason, str(raised.value)
    assert (
        all(part in reason for part in (ref, where, "#/$defs/")), "下一步：" in message
    ) == (True, True)


_N = {"type": "integer", "maximum": 1}

# 同一份文件裡就解得到的參照照收（方向 3）。
_INTERNAL_REFS = {
    "pointer": _fields({"$ref": "#/$defs/n"}, **{"$defs": {"n": _N}}),
    "anchor": _fields({"$ref": "#n"}, **{"$defs": {"n": {**_N, "$anchor": "n"}}}),
    "embedded-http-id": _fields(
        {"$ref": "https://x/n.json"}, **{"$defs": {"n": {**_N, "$id": "https://x/n.json"}}}
    ),
    "embedded-urn-id": _fields(
        {"$ref": "urn:example:n"}, **{"$defs": {"n": {**_N, "$id": "urn:example:n"}}}
    ),
    "pointer-under-urn-root": _fields(
        {"$ref": "#/$defs/n"}, **{"$id": "urn:example:root", "$defs": {"n": _N}}
    ),
    "relative-to-embedded-id": _fields(
        {"$ref": "n.json"}, **{"$id": "https://x/s/", "$defs": {"n": {**_N, "$id": "n.json"}}}
    ),
    # 巢狀的 `$id` 換掉它底下的 base：`allOf` 裡的 `n.json` 照 `https://x/a/` 解析，等於
    # `$defs.n` 嵌入的 `$id`。照根的 base 解析會變成 `https://x/n.json`，被當成外部。
    "relative-under-nested-id": _fields(
        {"$id": "https://x/a/", "allOf": [{"$ref": "n.json"}]},
        **{"$id": "https://x/root.json", "$defs": {"n": {**_N, "$id": "https://x/a/n.json"}}},
    ),
    "dynamic": _fields(
        {"$dynamicRef": "#n"}, **{"$defs": {"n": {**_N, "$dynamicAnchor": "n"}}}
    ),
    # `$schema` 不是參照：寫 meta-schema 的網址照收。
    "meta-schema-declared": _fields(
        {"type": "integer"}, **{"$schema": "https://json-schema.org/draft/2020-12/schema"}
    ),
    # 不是參照、不該誤擋：欄位名字就叫 `$ref`（內容裡有這個鍵時，產生的骨架就長這樣）、
    # const／default 裡長得像參照的資料。
    "field-named-ref": {"type": "object", "properties": {"$ref": {"type": "string"}}},
    "const-data": _fields({"const": {"$ref": _REMOTE}}),
    "default-data": _fields({"type": "object", "default": {"$ref": _REMOTE}}),
}


@pytest.mark.parametrize("case", list(_INTERNAL_REFS))
def test_refs_inside_the_same_schema_document_and_ref_shaped_data_are_accepted(case):
    assert ensure_valid_schema(_INTERNAL_REFS[case]) is None


# ── schema 檢查：同一份 schema 裡指不到的 `$ref`／`$dynamicRef` 就擋（#526）────────────────
# 斷掉的參照就是壞的 schema（不變式 2）：不等到驗證時才爆，也不管有沒有欄位用到它。
# 位置比「properties／count」這段路徑，不只比「count」：referencing 的錯誤訊息本來就帶出整份
# schema。下一步比「或刪掉這個參照」，不比「下一步：」：I/O 層包裝時固定接一句「下一步：」。

_COUNT_AT = "properties／count"

# 每格：(schema, 訊息裡要有的值, 位置)。
_NOWHERE_REFS = {
    "defs-missing": (_fields({"$ref": "#/$defs/missing"}), "#/$defs/missing", _COUNT_AT),
    "definitions-missing": (
        _fields({"$ref": "#/definitions/missing"}), "#/definitions/missing", _COUNT_AT
    ),
    "defs-nested-missing": (
        _fields({"$ref": "#/$defs/n/properties/missing"}, **{"$defs": {"n": _N}}),
        "#/$defs/n/properties/missing",
        _COUNT_AT,
    ),
    "anchor": (_fields({"$ref": "#foo"}), "#foo", _COUNT_AT),
    # 鍵照字面就叫 `x~0y`／`x~1y`：解開跳脫後是 `x~y`／`x/y`，指不到。不解跳脫的修法會誤收。
    "escaped-tilde": (
        _fields({"$ref": "#/$defs/x~0y"}, **{"$defs": {"x~0y": _N}}), "#/$defs/x~0y", _COUNT_AT
    ),
    "escaped-slash": (
        _fields({"$ref": "#/$defs/x~1y"}, **{"$defs": {"x~1y": _N}}), "#/$defs/x~1y", _COUNT_AT
    ),
    # 走進字串或陣列、那一段不是數字：referencing 丟 ValueError，不是參照錯誤。
    "into-string": (_fields({"$ref": "#/type/x"}), "#/type/x", _COUNT_AT),
    "into-array": (
        _fields({"$ref": "#/required/x"}, required=["count"]), "#/required/x", _COUNT_AT
    ),
    # 走進數字：referencing 丟 TypeError。`count` 自己要有 `minimum`，不然在那一段就指不到了。
    "into-number": (
        _fields({"type": "integer", "minimum": 0, "$ref": "#/properties/count/minimum/x"}),
        "#/properties/count/minimum/x",
        _COUNT_AT,
    ),
    "dynamic": (_fields({"$dynamicRef": "#missing"}), "#missing", _COUNT_AT),
    # 等於嵌入 `$id` 的 URI 屬於同一份文件（#525 的界線），片段指不到就歸這裡。
    "embedded-id-fragment": (
        _fields(
            {"$ref": "https://example.com/n.json#/missing"},
            **{"$defs": {"n": {**_N, "$id": "https://example.com/n.json"}}},
        ),
        "https://example.com/n.json#/missing",
        _COUNT_AT,
    ),
    # 沒有被任何欄位用到、驗證時走不到的也擋。
    "unused-defs": (
        _fields({"type": "integer"}, **{"$defs": {"broken": {"$ref": "#/$defs/missing"}}}),
        "#/$defs/missing",
        "$defs／broken",
    ),
}


@pytest.mark.parametrize("case", list(_NOWHERE_REFS))
def test_a_ref_that_points_nowhere_in_the_schema_is_refused_naming_it(case):
    schema, ref, where = _NOWHERE_REFS[case]

    with pytest.raises(SchemaInvalid) as raised:
        ensure_valid_schema(schema)

    # I/O 層包裝時只帶 reason，所以值、位置與下一步（補上或刪掉）都要在 reason 裡。
    reason, message = raised.value.reason, str(raised.value)
    assert (
        all(part in reason for part in (ref, where, "或刪掉這個參照")), "下一步：" in message
    ) == (True, True)


# 指得到的照收（#526 新加的格；錨點、`$dynamicAnchor`、等於嵌入 `$id`、欄位名叫 `$ref`、
# const／default 裡像參照的資料，上面 #525 的 `_INTERNAL_REFS` 已各有一格）。
_RESOLVING_REFS = {
    "hash-recursion": {
        "type": "object",
        "properties": {"count": {"type": "integer"}, "child": {"$ref": "#"}},
    },
    "mutual-defs": _fields(
        {"$ref": "#/$defs/a"},
        **{
            "$defs": {
                "a": {"type": "object", "properties": {"b": {"$ref": "#/$defs/b"}}},
                "b": {"type": "object", "properties": {"a": {"$ref": "#/$defs/a"}}},
            }
        },
    ),
    "escaped-resolves": {
        "$defs": {"a/b": _N, "c~d": _N},
        "type": "object",
        "properties": {"count": {"$ref": "#/$defs/a~1b"}, "other": {"$ref": "#/$defs/c~0d"}},
    },
    # 嵌入 `$id` 那份資源裡的指標：根沒有 `/$defs/m`，只在根上找的修法會誤擋。
    "pointer-inside-embedded-id": _fields(
        {"$ref": "https://x/n.json#/$defs/m"},
        **{"$defs": {"n": {"$id": "https://x/n.json", "$defs": {"m": _N}}}},
    ),
    # 只有 `$ref` 的互指迴圈（`ref-only-loop`）指得到，但會繞成迴圈：改由下面 #528 那一段驗它被擋。
}


@pytest.mark.parametrize("case", list(_RESOLVING_REFS))
def test_refs_that_point_somewhere_inside_the_schema_are_accepted(case):
    assert ensure_valid_schema(_RESOLVING_REFS[case]) is None


# ── schema 檢查：在同一個值上繞成迴圈的參照就擋（#528）──────────────────────────────
# 迴圈上每一步都停在同一個實例位置（`$ref`、`$dynamicRef`、`allOf`／`anyOf`／`oneOf`／`not`、
# `if`／`then`／`else`、`dependentSchemas`），驗證時會一直繞回來、停不下來，
# 是壞的 schema（不變式 2）。不看迴圈上的 schema 有沒有別的內容；`$defs` 裡沒被用到的也擋。
# 至少一步往下一層（`properties`、`items` 等）的是合法的遞迴，照收。下一步比「打斷這個迴圈」，
# 不只比「下一步：」：I/O 層包裝時固定接一句「下一步：」。


def _loop(count, **defs):
    """`count` 用 `count` 那份 schema，`$defs` 放 `defs`。"""
    return _fields(count, **{"$defs": defs})


_TO_A = {"$ref": "#/$defs/a"}
_TO_B = {"$ref": "#/$defs/b"}
_DEFS_A, _DEFS_B, _DEFS_C = "#/$defs/a", "#/$defs/b", "#/$defs/c"

# 每格：(schema, 迴圈上每個參照的值)。
_LOOPS = {
    "mutual": (_loop(_TO_A, a=_TO_B, b=_TO_A), (_DEFS_A, _DEFS_B)),
    "self": (_loop(_TO_A, a=_TO_A), (_DEFS_A,)),
    "three": (
        _loop(_TO_A, a=_TO_B, b={"$ref": _DEFS_C}, c=_TO_A), (_DEFS_A, _DEFS_B, _DEFS_C)
    ),
    # 迴圈上的 schema 另帶關鍵字也擋：判斷看會不會停在同一個值上，不看有沒有實際內容。
    "with-type": (_loop(_TO_A, a={**_TO_B, "type": "integer"}, b=_TO_A), (_DEFS_A, _DEFS_B)),
    "all-of": (_loop(_TO_A, a={"allOf": [_TO_B]}, b=_TO_A), (_DEFS_A, _DEFS_B)),
    "any-of": (_loop(_TO_A, a={"anyOf": [_TO_A]}), (_DEFS_A,)),
    "one-of": (_loop(_TO_A, a={"oneOf": [_TO_A]}), (_DEFS_A,)),
    "not": (_loop(_TO_A, a={"not": _TO_A}), (_DEFS_A,)),
    "if": (_loop(_TO_A, a={"if": _TO_A}), (_DEFS_A,)),
    "then": (_loop(_TO_A, a={"if": True, "then": _TO_A}), (_DEFS_A,)),
    "else": (_loop(_TO_A, a={"if": False, "else": _TO_A}), (_DEFS_A,)),
    "dependent-schemas": (_loop(_TO_A, a={"dependentSchemas": {"x": _TO_A}}), (_DEFS_A,)),
    "dynamic": (_loop(_TO_A, a={"$dynamicAnchor": "a", "$dynamicRef": "#a"}), ("#a",)),
    # 沒有被任何欄位用到、驗證時走不到的也擋。
    "unused-defs": (_loop({"type": "integer"}, a=_TO_B, b=_TO_A), (_DEFS_A, _DEFS_B)),
    # #526 的 `ref-only-loop` 那一格（同一組字），#526 時照收，這張改成擋。
    "ref-only-loop": (_loop({"type": "integer"}, a=_TO_B, b=_TO_A), (_DEFS_A, _DEFS_B)),
}


@pytest.mark.parametrize("case", list(_LOOPS))
def test_a_ref_loop_that_stays_on_the_same_value_is_refused_naming_its_refs(case):
    schema, refs = _LOOPS[case]

    with pytest.raises(SchemaInvalid) as raised:
        ensure_valid_schema(schema)

    # I/O 層包裝時只帶 reason，所以迴圈上的參照與下一步（打斷迴圈）都要在 reason 裡。
    reason, message = raised.value.reason, str(raised.value)
    assert (
        all(part in reason for part in (*refs, "打斷這個迴圈")), "下一步：" in message
    ) == (True, True)


# 至少一步往下一層的是合法的遞迴，照收。欄位底下的 `#` 遞迴、經 `properties` 互指的 `$defs`
# 已在 #526 的 `_RESOLVING_REFS`（`hash-recursion`、`mutual-defs`），這裡不重複。
_DESCENDING_LOOPS = {
    "tree": _loop(
        _TO_A,
        a={"type": "object", "properties": {"children": {"type": "array", "items": _TO_A}}},
    ),
    "pattern-properties": _loop(_TO_A, a={"type": "object", "patternProperties": {"^x": _TO_A}}),
    "additional-properties": _loop(_TO_A, a={"type": "object", "additionalProperties": _TO_A}),
    "prefix-items": _loop(_TO_A, a={"type": "array", "prefixItems": [_TO_A]}),
    "contains": _loop(_TO_A, a={"type": "array", "contains": _TO_A}),
    # 迴圈上有一步停在同一個值（`allOf`）、另一步往下一層（`properties`）：照收。
    "mixed": _loop(_TO_A, a={"allOf": [_TO_B]}, b={"properties": {"x": _TO_A}}),
    # `const`／`default` 裡長得像參照、照字面會指回自己的資料：不是參照。
    "const-data": _loop({"type": "integer"}, a={"const": {"$ref": "#/$defs/a/const"}}),
    "default-data": _loop({"type": "integer"}, a={"default": {"$ref": "#/$defs/a/default"}}),
}


@pytest.mark.parametrize("case", list(_DESCENDING_LOOPS))
def test_a_ref_loop_that_goes_one_level_down_is_accepted(case):
    assert ensure_valid_schema(_DESCENDING_LOOPS[case]) is None
