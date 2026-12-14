"""core/line_fix — 有第 1 層問題的那一行，使用者送了值就寫成合規寫法（#551）。

需求檔 §6.3：既有檔案裡的拒絕形式「後續透過介面修改時才套用硬擋規則……逐步收斂至正規形式」。
修改時照現況整份擋（§0.4，維護者 2026-12-13 定 A），所以使用者要能在介面上把那一行改成合規寫法。
現在送回等值的值（`1_000` 改成 1000）被當成沒改：各格式沿用舊的寫法，寫出和來源相同（#517）。

做法：存草稿以來源複本為底套改動之前，先改原文那一行，之後照原本的路套改動、寫出。
- 只改使用者**送了值**的那幾行（N-2：沒送的行不自動改正），而且要那一行在第 1 層有 error。
- 依序試兩種寫法，用第一個合格的：拿掉行尾空白；拿掉行尾空白再把 yaml 的純量照值與型別重寫
  （`_canonical`）。合格＝那一行沒有 error，而且整份讀出的值與種類都和原本相同（不改值、不改型別，
  §7.5.1）。都不合格就照原文，之後照現況整份擋。
- 只認確切的欄位路徑（`core/locate.lines_by_path`），不退回上層：退回會改到使用者沒送的行。

不在 ruamel、各格式的 `same` 短路那一層換值：照 ruamel 重新寫出時，`+5`、行尾空白在「底」裡就已經是
合規寫法，三方合併（#548）看不出差別、回原文。改原文那一行，四種格式同一條路，合併照舊。

核心層不做 I/O：原文由呼叫端傳進來。
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Iterator, Mapping
from decimal import Decimal
from typing import Any

from config_manager.core.errors import SyntaxParse, UnknownPath
from config_manager.core.lintrc import FormatRules
from config_manager.core.locate import Parts, lines_by_path
from config_manager.core.parse import parse, path_segments, values
from config_manager.core.problem import ERROR
from config_manager.core.validate import check
from config_manager.core.value_match import matched_key, same

# yaml 的 `鍵: 值`、`- 值` 一行：值是註解前的那一段。第 1 層認得出正規形式問題的也只有這種行
# （`core/validate` 的 `_written_scalar`）；認錯了，重讀的值不同，這個寫法就不合格。
_YAML_SCALAR = re.compile(
    r"^(?P<head>[ \t]*(?:-[ \t]+)?(?:[^#]*?:[ \t]+)?)(?P<value>[^ \t#][^#]*?)(?P<tail>[ \t]+#.*)?$"
)


def fixed(text: str, fmt: str, paths: Iterable[str], lintrc: FormatRules | None = None) -> str:
    """`paths` 指到的純量所在的那一行，第 1 層有 error 而改得成合規寫法的，改好回整份原文。

    路徑寫錯、指不到值的略過：之後套改動時照原本的路回錯誤。
    """
    if fmt == "raw":
        return text
    try:
        broken = _error_lines(text, fmt, lintrc)
        if not broken:
            return text
        data = values(parse(text, fmt))
    except SyntaxParse:
        return text  # 解析不了：之後套改動時照原本的路回錯誤
    lines = lines_by_path(text, fmt)
    for path in paths:
        located = _located(data, path)
        if located is None:
            continue
        parts, value = located
        number = lines.get(parts)
        if number is not None and number in broken:
            text = _first_clean(text, fmt, number, (value, data), lintrc)
            broken = _error_lines(text, fmt, lintrc)
    return text


def fixable_paths(text: str, fmt: str, lintrc: FormatRules | None = None) -> list[str]:
    """送回等值的值，`fixed` 就會改那一行的欄位路徑（和存草稿同一個判斷）。

    路徑寫法和 `types` 的鍵相同（鍵內字面的點寫成 `\\.`）。路徑裡有清單索引的不列：頁面上清單底下
    的列由整個清單一起送，不單獨送。
    """
    if fmt == "raw":
        return []
    broken = _error_lines(text, fmt, lintrc)
    candidates = [
        _joined(parts)
        for parts, number in lines_by_path(text, fmt).items()
        if number in broken and all(isinstance(part, str) for part in parts)
    ]
    return [path for path in candidates if fixed(text, fmt, [path], lintrc) != text]


def _error_lines(text: str, fmt: str, lintrc: FormatRules | None) -> set[int]:
    """第 1 層有 error 的行（只跑第 1 層：不帶 schema 與規則）。"""
    return {
        problem.line
        for problem in check(text, fmt, lintrc=lintrc)
        if problem.severity == ERROR and problem.line is not None
    }


def _located(data: object, path: str) -> tuple[Parts, object] | None:
    """路徑指到的（鍵與索引的原值, 值）；指不到或指到對照表、清單回 None。"""
    try:
        segments = path_segments(path)
    except UnknownPath:
        return None
    node: Any = data
    parts: list[Any] = []
    for segment in segments:
        key = matched_key(segment, node)  # 不是字串的鍵照 GET 給的寫法對（#488、#508）
        try:
            node = node[key]
        except (KeyError, IndexError, TypeError):
            return None
        parts.append(key)
    if isinstance(node, (Mapping, list)):
        return None
    return tuple(parts), node


def _first_clean(
    text: str,
    fmt: str,
    number: int,
    read: tuple[object, object],
    lintrc: FormatRules | None,
) -> str:
    """第 `number` 行換成第一個合格的寫法；都不合格回原文。`read` 是（那個值, 整份的值）。"""
    value, data = read
    lines = text.split("\n")
    for line in _candidates(lines[number - 1], fmt, value):
        rewritten = "\n".join([*lines[: number - 1], line, *lines[number:]])
        if number not in _error_lines(rewritten, fmt, lintrc) and _same_values(
            rewritten, fmt, data
        ):
            return rewritten
    return text


def _candidates(line: str, fmt: str, value: object) -> Iterator[str]:
    """那一行的候選寫法：拿掉行尾空白；yaml 再把純量照值與型別重寫。`\\r` 結尾照留。"""
    ending = "\r" if line.endswith("\r") else ""
    body = line.removesuffix("\r").rstrip(" \t")
    yield body + ending
    spelled = _canonical(value)
    match = _YAML_SCALAR.match(body)
    if fmt == "yaml" and spelled is not None and match is not None:
        yield f"{match['head']}{spelled}{match['tail'] or ''}{ending}"


def _canonical(value: object) -> str | None:
    """yaml 純量的合規寫法（第 1 層的建議）：null 寫小寫、整數十進位、浮點數寫一般小數並帶
    小數點、字串加單引號（`yes` 這類照 1.2 是字串的裸字，不改型別的寫法只有加引號）。
    inf、nan 與其他種類沒有合規寫法，回 None。"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, float):
        return _decimal(value)
    if isinstance(value, str):
        quoted = str(value).replace("'", "''")
        return f"'{quoted}'"
    return None


def _decimal(value: float) -> str | None:
    """浮點數寫成一般小數、一定帶小數點（`1e3` → `1000.0`）；inf、nan 沒有合規寫法，回 None。"""
    if not math.isfinite(value):
        return None
    written = format(Decimal(repr(float(value))), "f")
    return written if "." in written else f"{written}.0"


def _same_values(text: str, fmt: str, data: object) -> bool:
    """重讀得出、而且值與種類都和原本相同。"""
    try:
        return same(values(parse(text, fmt)), data)
    except SyntaxParse:
        return False


def _joined(parts: Parts) -> str:
    """欄位路徑的寫法：`.` 相接、鍵內字面的點寫成 `\\.`（同 `core/parse.path_segments` 的文法）。"""
    return ".".join(str(part).replace(".", "\\.") for part in parts)
