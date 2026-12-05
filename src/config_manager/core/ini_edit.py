"""core/ini_edit — `set_value` 改 INI 的值時，新值怎麼寫、怎麼換進那一行（T6）。

值的寫法照 configobj 讀的規則（F16）：含 `#`、`,`、`;`、兩端空白、引號或空字串就加引號；清單照
configobj 寫清單的規則寫成逗號分隔（#484）；單一值送物件具名拒絕（#485）。被改的單一值原本加了
引號時照原本的引號寫，新值含那種引號的字元才照 F16 換（#486，需求檔 §5.2、§7.5.2）。換進那一行時，
行內註解與行尾的 CR 原樣留著。找哪個區段的哪一行、寫完讀回比對留在 `core/parse` 的 `_ini_with`：
讀回要用同一支讀 INI 的 `_ini_document`，它的語法錯誤經 `core/parse` 的 `_syntax_error` 說明，一起
搬過來就要反過來 import `core/parse`。

從 `core/parse.py` 原樣搬出（#486），因為那支已經貼近 pylint 的 1000 行上限。
"""

from __future__ import annotations

import re

from config_manager.core.errors import UnrepresentableValue


def ini_line_with(line: str, key: str, plain: str | list[str], rendered: str) -> str | None:
    """這一行是 `key = 值` 就把值換成新的寫法（行內註解、CR 原樣留著），不是就回 None。

    `rendered` 是照 F16 的寫法；被改的是單一值（`plain` 是字串）時先看原本的引號
    （`_ini_kept_quotes`，#486）。清單的每一格照 F16（#484），不看原本的引號。
    """
    pattern = re.compile(rf"^(\s*{re.escape(key)}\s*[=:]\s*)" + _INI_VALUE_AND_COMMENT)
    match = pattern.match(line.rstrip("\r"))
    if match is None:
        return None
    if isinstance(plain, str):
        rendered = _ini_kept_quotes(match.group(2), plain, rendered)
    tail = "\r" if line.endswith("\r") else ""
    return f"{match.group(1)}{rendered}{match.group(3) or ''}{tail}"


def _ini_kept_quotes(old: str, plain: str, rendered: str) -> str:
    """原本的值 `old` 整個是一個加了引號的字串、新值 `plain` 又不含那種引號的字元 → 照原本的引號寫；
    否則用照 F16 的 `rendered`。看的是引號的字元（修法 A）：單引號與單引號的三引號看 `'`，雙引號與
    雙引號的三引號看 `"`——引號裡就不會出現和外框同一種的字元，不必靠讀取器寬鬆或往回找。"""
    whole = _INI_ONE_QUOTED.fullmatch(old)
    if whole is None:
        return rendered
    quote, inside = whole.groups()
    if quote in inside or quote[0] in plain:
        return rendered
    return f"{quote}{plain}{quote}"


# 值與行內註解：值是逗號分隔的一格或多格（清單，#484），加了引號的格（三引號、單、雙）整格是值、
# 其餘到逗號為止；值後面「空白後的 #」起是行內註解。`;` 不是行內註解。
_INI_CELL = "'''.*?'''|" + '"""' + ".*?" + '"""' + "|'[^']*'|\"[^\"]*\"|[^,]*?"
_INI_VALUE_AND_COMMENT = rf"((?:{_INI_CELL})(?:\s*,\s*(?:{_INI_CELL}))*)(\s+#.*)?$"
# 需要加引號的值：含 `#`、`,`、`;`、任一種引號、兩端有空白、或是空字串。
_INI_NEEDS_QUOTES = re.compile(r"""[#,;'"]|^\s|\s$|^$""")
_INI_QUOTES = ("'", '"', "'''", '"""')
# 原本的值整個是一個加了引號的字串：開頭與結尾是同一種引號（三引號先比）。中間又有那種引號的（例如
# 每一格都加了引號的逗號清單 `'a', 'b'`）不算，由 `_ini_kept_quotes` 判斷。
_INI_ONE_QUOTED = re.compile(f"({'|'.join(reversed(_INI_QUOTES))})(.*)\\1")


def ini_rendered(value: object, path: str) -> tuple[str | list[str], str]:
    """值 → (讀回時預期的值, 寫進那一行的文字)。清單照 configobj 寫清單的規則（#484）：`, ` 分隔、
    只有一格時尾端加逗號（configobj 才讀成清單）、空清單寫一個逗號；每一格見 `_ini_cell`。
    物件寫不出來（一個鍵只有一個值，INI 的巢狀只有區段）→ 具名拒絕（#485）。"""
    if isinstance(value, dict):
        raise UnrepresentableValue(
            f"「{path}」的值是物件，ini 的一個鍵只能寫一個值、寫不出巢狀結構。"
            "下一步：把值改成文字，或改用 yaml／toml 納管這份設定"
        )
    if not isinstance(value, list):
        plain = _ini_text(value, path)
        return plain, _ini_quoted(plain, path)
    pairs = [_ini_cell(item, path) for item in value]
    rendered = ", ".join(cell for _, cell in pairs) + ("," if len(pairs) == 1 else "")
    return [text for text, _ in pairs], rendered or ","


def _ini_cell(item: object, path: str) -> tuple[str, str]:
    """清單的一格 → (文字, 寫法)：照單一值的規則轉成文字（數字、布林、null 經 `str()`）再加引號。
    格是清單或物件、或同時含單雙引號（configobj 的清單格不認三引號）都寫不出來 → 具名拒絕。"""
    if isinstance(item, list | dict):
        raise UnrepresentableValue(
            f"「{path}」的清單裡有一格是清單或物件，ini 的逗號清單寫不出巢狀結構。"
            "下一步：把那一格改成文字，或改用 yaml／toml 納管這份設定"
        )
    text = _ini_text(item, path)
    if "'" in text and '"' in text:
        raise UnrepresentableValue(
            f"「{path}」的清單裡有一格同時含有單引號與雙引號，ini 的清單沒有能原樣讀回的寫法。"
            "下一步：改掉其中一種引號，或改用 yaml／toml 納管這份設定"
        )
    return text, _ini_quoted(text, path)


def _ini_text(value: object, path: str) -> str:
    """ini 的值都是字串；含換行寫不出來（B1：三引號是 configobj 的擴充，不寫）→ 具名拒絕。"""
    text = value if isinstance(value, str) else str(value)
    if "\n" in text or "\r" in text:
        raise UnrepresentableValue(
            f"「{path}」這個欄位不支援寫入多行值（ini 的值只能一行）。"
            "下一步：把值改成一行；真的需要多行就改用 yaml／toml 納管這份設定"
        )
    return text


def _ini_quoted(text: str, path: str) -> str:
    """照 configobj 的規則給值加引號：沒有單引號用單引號、沒有雙引號用雙引號、兩種都有用三引號；
    兩種三引號都有 → 寫不出來（configobj 文件：沒有安全的引號寫法）。"""
    if not _INI_NEEDS_QUOTES.search(text):
        return text
    for quote in _INI_QUOTES:
        if quote not in text:
            return f"{quote}{text}{quote}"
    raise UnrepresentableValue(
        f"「{path}」的值同時含有兩種三引號，ini 沒有能原樣讀回的寫法。"
        "下一步：改掉其中一種三引號，或改用 yaml／toml 納管這份設定"
    )
