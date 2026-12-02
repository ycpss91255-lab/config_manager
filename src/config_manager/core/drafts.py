"""core/drafts — T18 草稿（#18）。進版 `promote` 留給 #19。

草稿是「已在介面編輯但尚未進版的內容」，存於**編輯階段**、不在來源也不在目標（CONTEXT.md）。
三段式：編輯 → 儲存（草稿）→ 進版（記錄＋寫出，原子），ADR-00000022。**草稿不是第五種狀態**
——四種狀態比較的是目標與來源，草稿與之正交，這裡完全不看它們。

核心層純邏輯、不做 I/O：`Stage` 是不可變的資料結構，每個操作回**新的**階段。儲存不產生變更
紀錄、不寫到目標位置——這裡沒有任何 I/O 可做，那是結構上的保證，不是靠約定。API 層把目前的
階段放在 app 的 `held`（單一編輯階段，ADR-00000014；階段生命週期的 acquire／renew／sweep 是
#33，逾時清草稿在那裡接線——#18 的 D1）。

內容是改好的**文字**＋format：第 1 層驗證（core/validate）要靠它們。
- `save_draft` **擋第 1 層**（error 級；warning 如 `1.10` 不擋）：人正在編輯，壞內容不該存。
- `adopt_draft` **不擋、只回警告**：偏離處置的「先納入、待修正」要把目標現況撈進來修，
  拒載等於叫人先用 vim 修好——那正是要避免的。兩者的分界就在這裡。**例外有兩個**：內容本身
  解析不了（`AdoptUnparsable`，#459）：讀不出參數就沒有東西可以修，載入了也打不開；這份在頁面上
  沒有欄位表（`Checks.has_table` 為假：來源頂層不是物件）而內容有 error（`AdoptUneditable`，#465）：
  撈進來也修不了。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import NamedTuple, NoReturn

from config_manager.core.errors import (
    AdoptUneditable,
    AdoptUnparsable,
    DraftInvalid,
    DraftNotFound,
    OverrideRequired,
    PromoteInvalid,
    ReasonInvalid,
)
from config_manager.core.models import ConfigList, FileEntry, Permissions
from config_manager.core.lintrc import FormatRules
from config_manager.core.rules import Rules
from config_manager.core.validate import ERROR, Problem, check, parse_problem

_MAX_REASON = 200
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class Owner(NamedTuple):
    """一個瀏覽器身分（ADR-00000032）：姓名＋email＋瀏覽器票。

    系統沒有認證，同名同 email 但票不同是**另一個瀏覽器身分**，不等於證明是另一個人。
    票只在這裡比對用——不回給頁面、不寫進紀錄。
    """

    name: str
    email: str
    ticket: str

    @property
    def label(self) -> str:
        """紀錄裡的寫法（io/git.record 收的作者格式）：`姓名 <email>`，沒有票。"""
        return f"{self.name} <{self.email}>"

    def same_person_as(self, other: Owner) -> bool:
        """姓名與 email 相同（票可能不同）。"""
        return (self.name, self.email) == (other.name, other.email)


@dataclass(frozen=True)
class Draft:
    """一份草稿：哪個 config（uid）、改好的文字、它的 format，以及略過規則的理由。

    `reasons` 是規則代號 → 理由（#42）：只記這份內容真的違反、而使用者填了理由略過的那幾條。
    理由跟著草稿走，進版時寫進那一筆變更紀錄。
    `saved_by`／`touched_by`（ADR-00000032）：最後成功儲存的人、所有成功儲存過的人（依首次順序、
    去重）。只有成功儲存算——驗證失敗的那一次不留名。None／空＝沒記（只在直接操作核心層時）。
    """

    uid: str
    text: str
    fmt: str
    reasons: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    saved_by: Owner | None = None
    touched_by: tuple[Owner, ...] = ()


@dataclass(frozen=True)
class Checks:
    """一份 config 要過的第 2、3 層檢查，與這次儲存帶來的理由。

    `schema`：有 schema 就跑第 2 層（硬擋，#39）。`rules`：有規則就跑第 3 層（警告，#41）。
    `reasons`：規則代號 → 略過那條警告的理由（#42）；進版時不看這裡的、看草稿自己帶的。
    第 1 層一律跑；`lintrc` 是它要套的規則（`.lintrc.toml`，#43），沒給就是預設值。
    """

    schema: Mapping[str, object] | None = None
    rules: Rules | None = None
    reasons: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    lintrc: FormatRules | None = None  # 第 1 層的設定（#43）；None＝預設值
    # 這次儲存的人（ADR-00000032）：成功才記進草稿的 saved_by／touched_by。放在這裡而不是另一個
    # 參數——儲存的介面已經五個參數，而「這次儲存帶來的東西」本來就在這個物件裡。
    owner: Owner | None = None
    # 這份在頁面上有沒有欄位表（#465）：來源頂層是物件才有。沒有的（yaml／json 整份是一個陣列或
    # 單一值）頁面上改不了、也填不了理由：先納入有 error 就不載入，進版被擋時的下一步是只捨棄
    # 這一份。由呼叫端依來源判斷（核心層不讀檔），和 owner 同一個理由放在這裡。
    has_table: bool = True


@dataclass(frozen=True)
class Stage:
    """編輯階段裡的全部草稿（uid → Draft）。不可變：操作一律回新的 Stage。"""

    drafts: Mapping[str, Draft] = field(default_factory=lambda: MappingProxyType({}))


def save_draft(
    stage: Stage, uid: str, text: str, fmt: str, checks: Checks | None = None
) -> Stage:
    """存一份草稿。有硬擋的問題丟 `DraftInvalid`；違反規則而沒填理由丟 `OverrideRequired`；
    兩者都**不存**（階段不變）。

    第 1 層一律跑；`checks` 帶 schema 再跑第 2 層（#39，硬擋）、帶規則再跑第 3 層（#41，警告）。
    第 3 層的警告要有理由才略過（#42）——理由只略過警告，蓋不掉第 1／2 層的硬擋。存下的草稿
    記著這次真的略過了哪幾條、理由是什麼。
    """
    checks = checks or Checks()
    found = check(text, fmt, rules=checks.rules, schema=checks.schema, lintrc=checks.lintrc)
    problems = [p for p in found if p.severity == ERROR]
    if problems:
        first = problems[0]
        raise DraftInvalid(
            f"草稿「{uid}」沒通過驗證（{first.where}：{first.message}），沒有存下。"
            f"下一步：{first.suggestion}；共 {len(problems)} 處，逐條修正後再儲存",
            problems,
        )
    reasons = {
        rule: _reason(rule, given) for rule, given in checks.reasons.items() if given.strip()
    }
    broken = [p for p in found if p.rule is not None]
    pending = [p for p in broken if p.rule not in reasons]
    if pending:
        names = "、".join(dict.fromkeys(str(p.rule) for p in pending))
        raise OverrideRequired(
            f"草稿「{uid}」違反了規則 {names}（{pending[0].message}），沒有存下。"
            "下一步：調整數值讓規則成立；確定要這樣設，就對每一條填寫理由後再儲存",
            pending,
        )
    kept = {str(p.rule): reasons[str(p.rule)] for p in broken}
    return _with(stage, Draft(uid, text, fmt, MappingProxyType(kept)), checks.owner)


def _reason(rule: str, text: str) -> str:
    """略過規則的理由會寫進變更紀錄的一行：去掉前後空白，不可換行、不可過長。"""
    reason = text.strip()
    if len(reason) > _MAX_REASON or _CONTROL.search(reason):
        raise ReasonInvalid(
            f"略過規則「{rule}」的理由不能用：限單行、不可含換行等控制字元、"
            f"最長 {_MAX_REASON} 個字。下一步：把理由縮成一行"
        )
    return reason


def adopt_draft(
    stage: Stage, uid: str, target_text: str, fmt: str, checks: Checks | None = None
) -> tuple[Stage, list[Problem]]:
    """把目標現況載入草稿（偏離處置的「先納入、待修正」）。內容照載，回傳每個問題當警告。

    不因非法而拒載——但這份草稿仍受進版約束：含非法值（含不符 schema，#39）時整批不進版
    （#19）；違反規則的（#41）要在草稿上儲存時填了理由才進得了版（#42）。

    內容本身解析不了（語法壞掉，或 yaml／toml／ini 的重複 key，不論 `duplicate_key`）丟
    `AdoptUnparsable`、階段不變（#459）：看的是解析器本身，不是 `check()` 的嚴重度。

    這份在頁面上沒有欄位表（`checks.has_table` 為假）而內容有 error（第 1、2 層）時丟
    `AdoptUneditable`、階段不變（#465）：載入了也修不了。帶 `rule` 的是警告，照載。解析不了的
    照上面那一條，說法只有一種。
    """
    checks = checks or Checks()
    broken = parse_problem(target_text, fmt)
    if broken is not None:
        raise AdoptUnparsable(
            f"目標現況解析不了，沒有載入草稿：{broken.message}。來源與目標都沒動；"
            "解析不了的內容讀不出參數，欄位表沒有東西可以修。"
            "下一步：要讓目標回到來源的內容，按「以來源覆蓋目標」（現場的修改會丟掉）",
            [broken],
        )
    found = check(
        target_text, fmt, rules=checks.rules, schema=checks.schema, lintrc=checks.lintrc
    )
    errors = [p for p in found if p.severity == ERROR]
    if errors and not checks.has_table:
        first = errors[0]
        raise AdoptUneditable(
            f"目標現況沒通過驗證（{first.where}：{first.message}），沒有載入草稿。"
            "這份的頂層不是物件（整份是一個陣列或單一值），頁面上沒有欄位表、改不了，"
            "載入了也修不了；來源與目標都沒動。"
            "下一步：要讓目標回到來源的內容，按「以來源覆蓋目標」（現場的修改會丟掉）",
            errors,
        )
    return _with(stage, Draft(uid, target_text, fmt), checks.owner), found


def discard(stage: Stage, uid: str | None = None) -> Stage:
    """捨棄變更：指名 uid 就只丟那一份，不指名就清空。指名的 uid 沒草稿 → `DraftNotFound`。"""
    if uid is None:
        return Stage()
    if uid not in stage.drafts:
        raise DraftNotFound(
            f"階段裡沒有「{uid}」的草稿，沒有東西可以捨棄。"
            "下一步：確認 uid 是否拿錯，或這份草稿是否已經捨棄／進版"
        )
    return Stage(MappingProxyType({k: v for k, v in stage.drafts.items() if k != uid}))


def _with(stage: Stage, draft: Draft, owner: Owner | None) -> Stage:
    """把這份草稿放進階段，並記下這次成功儲存的人：`saved_by`＝這次的人、`touched_by` 接在同一份
    先前的參與者後面（首次順序、去重；同名同 email 票不同是另一個參與者）。"""
    before = stage.drafts.get(draft.uid)
    touched = before.touched_by if before is not None else ()
    if owner is not None and owner not in touched:
        touched = (*touched, owner)
    stamped = replace(draft, saved_by=owner, touched_by=touched)
    return Stage(MappingProxyType({**stage.drafts, draft.uid: stamped}))


def drafted_by_lines(draft: Draft, promoter: Owner | None) -> list[str]:
    """進版紀錄內文裡的草稿作者行（ADR-00000032）：`drafted-by: 姓名 <email>`，只寫**不是進版者**的
    參與者，照首次順序；同名同 email 但票不同的加「（另一個瀏覽器）」。不寫票。進版者不明時不寫。"""
    if promoter is None:
        return []
    return [
        f"drafted-by: {who.label}" + ("（另一個瀏覽器）" if who.same_person_as(promoter) else "")
        for who in draft.touched_by
        if who != promoter
    ]


# ── 進版（promote，#19）──────────────────────────────────────────────────────


@dataclass(frozen=True)
class Promotion:
    """一份要進版的 config：寫回哪裡（repo 內來源複本與部署目標）、寫什麼、用什麼權限、紀錄怎麼說。

    核心 `promote` 只產生這批資料並保證「全部驗證才進版」；實際寫出、記錄與失敗回復牽涉 I/O，
    在 `io/promote`（T9 系統層驗批次回滾）。`summary` 進變更紀錄主旨（kind `cfg`，介面顯示為
    「修改參數」，CONTEXT.md 變更紀錄類型）。
    """

    uid: str
    source: str
    target: str
    text: str
    permissions: Permissions
    summary: str
    # 變更紀錄的類型：進版是 cfg；退版把舊版內容當一筆 revert 寫回（#24），走同一條 apply。
    kind: str = "cfg"


def promote(
    stage: Stage,
    config_list: ConfigList,
    checks: Mapping[str, Checks] | None = None,
    promoter: Owner | None = None,
) -> list[Promotion]:
    """把階段裡**全部**草稿一次驗證，回傳每份的進版資料；任一份沒過就丟 `PromoteInvalid`。

    進版是全域動作、整批原子（ADR-00000022、ADR-00000006）：不做「先進通過的那幾份」，所以
    先把每一份都驗完才回傳任何東西。adopt_draft 撈進來的壞內容在這裡被擋——改乾淨才進得了版，
    且作者記為進版者（偏離內容因此重新掛到真人身上，由呼叫端傳作者）。權限用條目自己的、
    沒寫就用清單檔的 defaults（T1 的語意）。沒有草稿時回空清單，要不要當錯由呼叫端決定。

    `checks` 是 uid → 那份 config **此刻**的檢查（schema 與規則，#39／#41）：進版時重驗，草稿
    存下之後 schema 被收緊、或 adopt 進來的內容不符 schema，都在這裡被擋。違反規則的警告要草稿
    自己帶著理由（#42）——草稿存下之後才加上的規則沒有理由，同樣整批不進版。沒列到的 uid 只過
    第 1 層。略過的規則與理由寫進那一筆紀錄的內文，一行一條 `override(<規則>): <理由>`。
    """
    checks = checks or {}
    entries = {entry.uid: entry for entry in config_list.files}
    plans: list[Promotion] = []
    for uid, draft in stage.drafts.items():
        entry = entries.get(uid)
        if entry is None:
            raise PromoteInvalid(
                f"草稿「{uid}」對應的條目已不在清單檔裡，整批不進版。"
                "下一步：捨棄這份草稿，或確認該 config 是否已被解除管理",
                uid,
            )
        # 內文（ADR-00000032）：先列草稿由誰存（只有不是進版者的；author 是進版者，由呼叫端
        # 傳給 io），再列略過的規則與理由。誰編輯、誰進版都留得下來。
        body = drafted_by_lines(draft, promoter) + _cleared(draft, entry, checks.get(uid, Checks()))
        summary = f"修改參數（{entry.name}@{entry.hostname}）"
        plans.append(
            Promotion(
                uid=uid,
                source=entry.source,
                target=entry.target,
                text=draft.text,
                permissions=entry.permissions or config_list.defaults.permissions,
                summary="\n\n".join([summary, "\n".join(body)]) if body else summary,
            )
        )
    return plans


def _cleared(draft: Draft, entry: FileEntry, gate: Checks) -> list[str]:
    """一份草稿過不過得了進版的檢查。過得了回它略過的規則（`override(<規則>): <理由>`，
    一條一行、不重複）；有硬擋的問題、或違反規則而草稿沒有理由，丟 `PromoteInvalid`。
    `gate.has_table` 為假（頁面上沒有欄位表，#465）時，訊息的下一步是只捨棄這一份。"""
    found = check(draft.text, draft.fmt, rules=gate.rules, schema=gate.schema, lintrc=gate.lintrc)
    label = f"「{entry.name}@{entry.hostname}」（{draft.uid}）"
    problems = [p for p in found if p.severity == ERROR]
    if problems:
        first = problems[0]
        what = f"{first.where}沒通過驗證：{first.message}"
        if not gate.has_table:
            _refuse_without_a_table(label, what, "改不了", draft.uid, problems)
        raise PromoteInvalid(
            f"{label}{what}，整批不進版。下一步：{first.suggestion}；修正後再進版",
            draft.uid,
            problems,
        )
    broken = [p for p in found if p.rule is not None]
    pending = [p for p in broken if p.rule not in draft.reasons]
    if pending:
        what = f"違反了規則 {pending[0].rule}，而這份草稿沒有略過它的理由"
        if not gate.has_table:
            _refuse_without_a_table(label, what, "改不了、填不了理由", draft.uid, pending)
        raise PromoteInvalid(
            f"{label}{what}，整批不進版。"
            "下一步：開啟那份 config，調整數值或在儲存時填寫理由，再進版",
            draft.uid,
            pending,
        )
    return list(dict.fromkeys(f"override({p.rule}): {draft.reasons[str(p.rule)]}" for p in broken))


def _refuse_without_a_table(
    label: str, what: str, cannot: str, uid: str, problems: list[Problem]
) -> NoReturn:
    """頁面上沒有欄位表的那一份被擋（#465）：改不了、也填不了理由，介面裡做得到的只有只捨棄
    這一份。"""
    raise PromoteInvalid(
        f"{label}{what}，整批不進版。這份的頂層不是物件，頁面上{cannot}。"
        "下一步：按這份區塊裡的「捨棄變更」只捨棄這一份，再進版",
        uid,
        problems,
    )
