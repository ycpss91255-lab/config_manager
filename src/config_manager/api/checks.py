"""api/checks — 一份 config 此刻要過的檢查（schema 與規則），以及變更紀錄裡的略過標記。

儲存草稿、進版、偏離處置都要同一組檢查：第 2 層的 schema（#39）與第 3 層的規則（#41）。集中
在這裡讀，三個呼叫端就不會各讀各的、漏掉其中一層。另有這份在頁面上有沒有欄位表（`has_table`，
#465）：先納入擋不擋、被擋時的下一步怎麼說，依它而定。還有來源內容的警告（`content_warnings`，
#507）：GET 與納管都附上。
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from config_manager.api.shapes import as_problem
from config_manager.core.drafts import Checks
from config_manager.core.errors import ParseError, SyntaxParse
from config_manager.core.key_spelling import same_spelled_warnings
from config_manager.core.models import FileEntry
from config_manager.core.lintrc import rules_for
from config_manager.core.parse import Parsed, parse, values
from config_manager.io.lintrc import read_lintrc
from config_manager.io.parsers import read_source
from config_manager.io.rules import read_rules
from config_manager.io.schema import read_schema

# 進版把略過的規則與理由寫進紀錄內文，一行一條（`core/drafts.promote`）。
_OVERRIDE = re.compile(r"^override\((?P<rule>[^)]+)\): (?P<reason>.*)$", re.MULTILINE)
# 進版把別人存的草稿的作者寫進紀錄內文，一行一人（`core/drafts.drafted_by_lines`，ADR-00000032）。
_DRAFTED_BY = re.compile(
    r"^drafted-by: (?P<name>.+?) <(?P<email>[^>]*)>(?P<another>（另一個瀏覽器）)?$", re.MULTILINE
)


def checks_for(
    repo: str, entry: FileEntry, reasons: Mapping[str, str] | None = None
) -> Checks:
    """`entry` 那份 config 此刻的檢查；`reasons` 是這次請求帶來的、略過規則的理由（#42）。

    schema 讀不出來會丟 `SchemaUnreadable`（硬擋的那一層壞了不能當成沒有，#39）；規則讀不出來
    不丟——變成一個要填理由才略得過的警告（第 3 層不硬擋，#41）。第 1 層的設定（`.lintrc.toml`，
    #43）讀不出來丟 `LintrcUnparsable`（結構化 500）；沒有這個檔就是預設值。
    """
    return Checks(
        schema=read_schema(repo, entry),
        rules=read_rules(repo, entry.uid),
        reasons=reasons or {},
        lintrc=rules_for(read_lintrc(repo), entry.format, entry.source),
    )


def has_table(source_text: str, fmt: str) -> bool:
    """這份在頁面上有沒有欄位表（#465）：來源解析得過、而且頂層是物件（頁面 `hasTable()` 與
    `io/schema.py` 的骨架看的是同一件事）。raw 不解析，沒有。

    來源解析不了時回 True：那一份的單筆內容本來就讀不出來（500，由讀來源的地方說原因），這裡不另造
    一種說法，擋不擋與訊息照舊。
    """
    try:
        return isinstance(values(parse(source_text, fmt)), Mapping)
    except (SyntaxParse, RecursionError):
        return True


def source_has_table(repo: str, entry: FileEntry) -> bool:
    """`entry` 那份的來源複本在頁面上有沒有欄位表（`has_table`）。讀不到時回 True，理由同上。"""
    try:
        text = read_source(repo, entry.source, entry.format)
    except (OSError, UnicodeDecodeError):
        return True
    return has_table(text, entry.format)


def content_warnings(parsed: Parsed) -> list[dict[str, object]]:
    """這份內容的警告（`as_problem` 的形狀）：同一個 yaml 對照表裡在 API 給的寫法相同的鍵（#507）。
    GET 的值樹只給得出其中一個，改寫那個對照表的寫入會被拒絕；先讓人看到。"""
    found = same_spelled_warnings(parsed.document, parsed.yaml_text)
    return [as_problem(problem) for problem in found]


def source_warnings(repo: str, entry: FileEntry) -> list[dict[str, object]]:
    """`entry` 那份來源複本此刻的 `content_warnings`。讀不到或解析不了回空的：呼叫端（納管）已經
    成功，之後讀單筆內容時會照常說讀不了。"""
    try:
        parsed = parse(read_source(repo, entry.source, entry.format), entry.format)
    except (OSError, UnicodeDecodeError, ParseError, RecursionError):
        return []
    return content_warnings(parsed)


def overrides_in(body: str) -> list[dict[str, str]]:
    """一筆變更紀錄的內文裡略過了哪些規則、理由是什麼（#42）。沒有就是空清單。

    略過的紀錄本身有價值：同一條規則被反覆略過，代表規則需要修正（設計 §6.2）。
    """
    return [match.groupdict() for match in _OVERRIDE.finditer(body)]


def drafted_by_in(body: str) -> list[dict[str, object]]:
    """一筆變更紀錄的內文裡，草稿由誰存（ADR-00000032）：`[{name, email, another_browser}]`；
    沒有就是空清單。author 仍是進版者——這裡列的是「誰編輯了草稿」。"""
    return [
        {
            "name": match.group("name"),
            "email": match.group("email"),
            "another_browser": match.group("another") is not None,
        }
        for match in _DRAFTED_BY.finditer(body)
    ]
