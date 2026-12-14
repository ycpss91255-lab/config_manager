"""api/checks — 一份 config 此刻要過的檢查（schema 與規則），以及變更紀錄裡的略過標記。

儲存草稿、進版、偏離處置都要同一組檢查：第 2 層的 schema（#39）與第 3 層的規則（#41）。集中
在這裡讀，三個呼叫端就不會各讀各的、漏掉其中一層。另有這份在頁面上有沒有欄位表（`has_table`，
#465）：先納入擋不擋、被擋時的下一步怎麼說，依它而定。還有來源內容的警告（`content_warnings`，
#507）：GET 與納管都附上。單筆內容裡草稿此刻的警告（`draft_warnings`，#529）也在這裡算。預覽與
納管列出的第 1 層清單（`inspect_lint`、`onboard_warnings`，#550）也在這裡。
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from config_manager.api.shapes import as_problem
from config_manager.core.drafts import Checks, Draft
from config_manager.core.errors import ParseError, SyntaxParse
from config_manager.core.key_spelling import same_spelled_warnings
from config_manager.core.line_fix import fixable_paths
from config_manager.core.models import FileEntry
from config_manager.core.lintrc import rules_for
from config_manager.core.parse import Parsed, parse, values
from config_manager.core.problem import WARNING, Problem
from config_manager.core.validate import check
from config_manager.io.errors import LintrcUnparsable, SchemaUnreadable
from config_manager.io.lintrc import read_lintrc
from config_manager.io.onboard import source_lint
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


# `.lintrc.toml` 讀不出來的訊息裡沒有「。下一步：」時的下一步（`io/lintrc` 的訊息都有，保險用）。
_LINTRC_NEXT = "修正該檔，或先把它移走以回到預設值"


def draft_warnings(
    repo: str, entry: FileEntry, draft: Draft
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """單筆內容裡這份草稿此刻的警告（#44），與檢查設定讀不出來的說明（`as_problem` 的形狀）。

    單筆內容要讓值看得到（才能退版、解除納管），所以這裡不讓兩種讀不出來的設定變成 500（#529）：
    - schema 讀不出來：第 2 層不跑。第 2 層只出 error、這裡只留 warning，算出來的警告和 schema
      好的時候一樣；原因由 `schema_view` 放在 `schema_error`，這裡不重說。
    - `.lintrc.toml` 讀不出來：第 1 層要套的設定沒有，算不出可信的警告，回空；這次檢查沒跑成要說出來
      （不靜默略過），第二個回傳值放一則指名那份檔的問題，放進單筆內容頂層的 `warnings`。
    只接這兩種；驗證時丟的其他例外照舊往外丟。存草稿、進版照舊經 `checks_for` 擋下。
    """
    try:
        lintrc = rules_for(read_lintrc(repo), entry.format, entry.source)
    except LintrcUnparsable as error:
        return [], [_lintrc_problem(error)]
    try:
        schema = read_schema(repo, entry)
    except SchemaUnreadable:
        schema = None
    found = check(
        draft.text, draft.fmt, rules=read_rules(repo, entry.uid), schema=schema, lintrc=lintrc
    )
    return [as_problem(p) for p in found if p.severity == WARNING], []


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


def _lintrc_problem(error: LintrcUnparsable) -> dict[str, object]:
    """`.lintrc.toml` 讀不出來的說明（`as_problem` 的形狀），指名那份檔。

    拆法同 `draft_warnings`。"""
    message, _, suggestion = str(error).partition("。下一步：")
    return as_problem(Problem(None, message, suggestion or _LINTRC_NEXT))


def inspect_lint(repo: str, text: str, fmt: str) -> dict[str, object]:
    """預覽的第 1 層清單（#550，設計 §6.3），不擋預覽。

    `lint_problems` 列出來源全文第 1 層的問題（error 與警告都列）。
    `lint_error` 在 `.lintrc.toml` 讀不出來時放一則指名那份檔的說明，清單空著。
    預覽時來源複本還沒有路徑，只套格式層的設定。raw 不解析，沒有東西可列。
    """
    if fmt == "raw":
        return {"lint_problems": [], "lint_error": None}
    try:
        found = source_lint(repo, text, fmt, "")
    except LintrcUnparsable as error:
        return {"lint_problems": [], "lint_error": _lintrc_problem(error)}
    return {"lint_problems": [as_problem(p) for p in found], "lint_error": None}


def onboard_warnings(repo: str, entry: FileEntry) -> list[dict[str, object]]:
    """納管回應的 `warnings`：#507 的 `source_warnings`，後面接來源複本第 1 層的問題（#550）。

    第 1 層以納管後的路徑套豁免，和 import 紀錄、之後修改時用的設定一致。來源複本讀不到或不是 UTF-8
    時不列；`.lintrc.toml` 讀不出來時改接一則指名那份檔的說明。單筆內容的 `content_warnings` 不變。
    """
    warnings = source_warnings(repo, entry)
    try:
        text = read_source(repo, entry.source, entry.format)
    except (OSError, UnicodeDecodeError):
        return warnings
    try:
        found = source_lint(repo, text, entry.format, entry.source)
    except LintrcUnparsable as error:
        return [*warnings, _lintrc_problem(error)]
    return [*warnings, *(as_problem(p) for p in found)]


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


def lint_fix_view(repo: str, entry: FileEntry, draft: Draft | None) -> dict[str, list[str]]:
    """單筆內容的 `lint_fixable`、`draft_lint_fixed`（#551）。

    頁面據此讓有第 1 層問題的那一列動過就能存：
    - `lint_fixable`：來源裡送回等值的值、存草稿就會把那一行寫成合規寫法的欄位（`core/line_fix`，
      和存草稿同一個判斷）。
    - `draft_lint_fixed`：其中在這份草稿裡已經修好的：頁面之後每次存草稿都照送，草稿以來源為底重建
      時修正才不會不見。

    `.lintrc.toml` 讀不出來時兩個都是空的、不回 500（同 `draft_warnings`，#529）：存草稿照舊經
    `checks_for` 擋下。來源複本由呼叫端先讀過、解析得過，這裡再讀一次。
    """
    try:
        lintrc = rules_for(read_lintrc(repo), entry.format, entry.source)
    except LintrcUnparsable:
        return {"lint_fixable": [], "draft_lint_fixed": []}
    source_text = read_source(repo, entry.source, entry.format)
    fixable = fixable_paths(source_text, entry.format, lintrc)
    still = [] if draft is None else fixable_paths(draft.text, draft.fmt, lintrc)
    fixed_in_draft = [] if draft is None else [path for path in fixable if path not in still]
    return {"lint_fixable": fixable, "draft_lint_fixed": fixed_in_draft}
