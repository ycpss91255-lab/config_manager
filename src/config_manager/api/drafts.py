"""api/drafts — 草稿與進版的端點（三段式的儲存／捨棄／進版，ADR-00000022；#18／#19／#21）。

`GET`／`POST`／`DELETE /api/drafts`、`DELETE /api/drafts/{uid}`、`POST /api/promote`。從
`api/routes` 搬出來（#41）：那個檔已貼近單檔行數上限（C0302），而儲存與進版要接的檢查越來越多
——第 1 層、schema（#39）、跨欄位規則與略過的理由（#41／#42）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from config_manager.api.checks import checks_for, source_has_table
from config_manager.api.history import require_entry, source_unreadable
from config_manager.api.browser import ticket_of
from config_manager.api.left_behind import write_failures
from config_manager.api.lock import Editing, owner_of
from config_manager.api.schema import as_specified
from config_manager.api.shapes import as_problem, draft_sha, drafts_view
from config_manager.core.drafts import Owner, Stage, discard, promote, save_draft
from config_manager.core.errors import (
    DoubleOutOfRange,
    DraftInvalid,
    DraftNotFound,
    OverrideRequired,
    PromoteInvalid,
    ReasonInvalid,
    SyntaxParse,
    UnknownPath,
    UnrepresentableValue,
)
from config_manager.core.models import ConfigList, FileEntry
from config_manager.core.line_fix import fixed
from config_manager.core.parse import Parsed, dump, parse, set_value
from config_manager.core.problem import WARNING, Problem
from config_manager.core.validate import check
from config_manager.io.allowed_roots import root_prefixes
from config_manager.io.errors import TargetReadError
from config_manager.io.parsers import read_source as read_source_copy
from config_manager.io.parsers import same_as_source
from config_manager.io.preflight import read_config_list
from config_manager.io.promote import apply as apply_promotions

_LOG = logging.getLogger(__name__)


class ExpectedDraft(BaseModel):
    """進版確認當下看到的一份草稿：uid 與文字的 sha256（`GET /api/drafts` 的 `sha`）。"""

    uid: str
    sha: str


class PromoteInput(BaseModel):
    """進版的請求主體（可省略）。`expected`：確認框開著時頁面看到的草稿簽章——此刻的草稿和它不同
    （多了、少了、內容變了）就不進版，回 409 `drafts_changed` 讓人重新確認（ADR-00000032）。"""

    expected: list[ExpectedDraft] | None = None


class DraftInput(BaseModel):
    """儲存草稿的請求：哪份 config（uid）與欄位表送來的改動（路徑 → 新值，#18／#21）。

    送的是**改動**不是整份文字：介面是帶型別的欄位表、不是文字編輯器（ADR-00000013）；伺服器
    拿來源複本當底、以 core/parse.set_value 套上改動再 dump，註解與未改欄位的格式因此保留。
    路徑文法與型別樹一致（`a.b\\.c[2]`）。值由 JSON 帶進來：double 請送小數（如 1.0），
    寫出一定帶小數點。
    """

    uid: str
    edits: dict[str, object]
    # 規則代號 → 略過那條警告的理由（#42）。內容違反規則時，沒有理由就存不成。
    overrides: dict[str, str] = {}


def register_drafts(app: FastAPI, repo: str, editing: Editing) -> None:
    """把草稿與進版的端點（三段式的儲存／捨棄／進版，ADR-00000022）掛上 app（#18／#19）。

    抽成一個模組的理由同 `api/history`：`routes.py` 已貼近單檔行數上限（C0302）。
    `editing.stage_box` 是目前階段的容器（不可變 `Stage` 每次換新的進去）；寫入都經 `editing.write`
    ——只接受持有編輯權的那個分頁，作者是它的身分（#288、F23）。
    """
    stage_box = editing.stage_box

    def viewer(request: Request) -> Owner | None:
        """看的人：這個瀏覽器的身分＋票；沒身分就 None（mine 一律 false）。"""
        identity = editing.browsers.current(request)
        return None if identity is None else owner_of(identity, ticket_of(request))

    @app.get("/api/drafts")
    def list_drafts(request: Request) -> dict[str, object]:
        """目前階段裡的草稿（uid、format、sha、誰存的），供工具列顯示「進版 (N)」（#22）。"""
        return drafts_view(stage_box["stage"], viewer(request))

    @app.post("/api/drafts")
    def save_one_draft(payload: DraftInput, request: Request) -> dict[str, object]:
        """儲存草稿：把欄位表送來的改動套到來源複本上、跑三層驗證、存進編輯階段（#18／#21）。
        不產生變更紀錄、不寫到目標——那是進版的事。成功才記下是誰存的（ADR-00000032）。"""
        with editing.write(request, "儲存草稿") as identity:
            return _save_draft(repo, stage_box, payload, owner_of(identity, ticket_of(request)))

    @app.delete("/api/drafts")
    def discard_all_drafts(request: Request) -> dict[str, object]:
        """捨棄變更（全域）：清空全部草稿，來源與目標皆不動。"""
        with editing.write(request, "捨棄變更") as identity:
            return _discard_drafts(stage_box, None, owner_of(identity, ticket_of(request)))

    @app.delete("/api/drafts/{uid}")
    def discard_one_draft(uid: str, request: Request) -> dict[str, object]:
        """捨棄變更（單一 config）。"""
        with editing.write(request, "捨棄變更") as identity:
            return _discard_drafts(stage_box, uid, owner_of(identity, ticket_of(request)))

    @app.post("/api/promote")
    def promote_all_drafts(
        request: Request, payload: PromoteInput | None = None
    ) -> dict[str, object]:
        """進版（全域動作）：全部草稿一次驗證、記錄、寫出，整批原子（#19、ADR-00000022）。
        body 可帶確認當下的草稿簽章（`expected`），不符就 409 不進版。"""
        with editing.write(request, "進版") as identity:
            me = owner_of(identity, ticket_of(request))
            expected = None if payload is None else payload.expected
            return _promote_all(repo, root_prefixes(repo), me, editing, expected)


def _apply_edits(
    parsed: Parsed,
    edits: dict[str, object],
    schema: Mapping[str, object] | None,
    uid: str,
    source: str,
) -> None:
    """把每一筆改動套到來源複本上。值寫不出「讀回還是同一個值」的樣子（F15／F16：ini 的多行、
    兩種三引號、或寫完讀回不一樣；double 欄位的整數超出 double 的範圍，#530）→ 422，detail 與
    第 1 層驗證同形、`problems` 指名那個欄位（`path`），介面據此標在那一列；草稿不存、來源複本不動。
    人工指定 double 的欄位先經 `as_specified` 轉成小數，它擋下的也走同一條路。"""
    try:
        specified = as_specified(schema, edits)
    except DoubleOutOfRange as error:
        raise _unrepresentable(error, error.path or "", uid, source) from error
    for path, value in specified.items():
        try:
            set_value(parsed, path, value)
        except UnrepresentableValue as error:
            raise _unrepresentable(error, path, uid, source) from error


def _unrepresentable(
    error: UnrepresentableValue, path: str, uid: str, source: str
) -> HTTPException:
    """寫不出的值 → 422，`problems` 指名那筆改動的路徑（`_apply_edits` 的兩條路共用）。"""
    message, _, suggestion = str(error).partition("下一步：")
    problem = Problem(None, message.rstrip("。"), suggestion, path=path)
    return HTTPException(
        status_code=422,
        detail={
            "message": f"草稿「{uid}」沒有存下：{error}",
            "uid": uid,
            "file": source,
            "problems": [as_problem(problem)],
        },
    )


def _save_draft(
    repo: str, stage_box: dict[str, Stage], payload: DraftInput, owner: Owner
) -> dict[str, object]:
    """儲存草稿的邏輯（#18／#21）：以來源複本為底套上改動、跑驗證、存進階段。不記錄、不寫目標
    ——那是進版的事。

    第 1 層一律跑；這份有 schema 再跑第 2 層（#39）——兩者有問題就是硬擋，422。這份有規則再跑
    第 3 層（#41）：違反規則而請求沒帶理由→409，detail 的 `kind` 是 `override_required`、
    `problems` 列出那幾條警告（各帶 `rule`），介面據此讓人逐條填理由再送（#42）。存成後回草稿
    清單，另帶這份內容的全部警告（`warnings`，含已填理由略過的）。

    套好改動之後和來源複本逐字相同的不存，同一份原本的草稿也拿掉，
    回 200 並說明（#517，見 `_unchanged`）。比在驗證之前：不存的東西不必驗。

    套改動之前，送了值的那幾行若在第 1 層有 error、改得成合規寫法，先改好（`core/line_fix`，#551）：
    使用者在介面上送回等值的值就修得好那一行；沒送的行照原文，之後照現況整份擋。
    """
    entry = require_entry(read_config_list(repo), payload.uid)
    checks = replace(checks_for(repo, entry, payload.overrides), owner=owner)
    try:
        base = fixed(
            read_source_copy(repo, entry.source), entry.format, payload.edits, checks.lintrc
        )
        parsed = parse(base, entry.format)
        _apply_edits(parsed, payload.edits, checks.schema, payload.uid, entry.source)
        text = dump(parsed)
    except UnknownPath as error:
        # 路徑指不到值：送錯的請求 → 422，訊息已含路徑與下一步。
        raise HTTPException(status_code=422, detail=str(error)) from error
    except (OSError, SyntaxParse) as error:
        # 來源複本讀不到或解析不了：伺服器端資料的問題，非請求端能修——帶訊息的 500。
        raise source_unreadable(entry, error) from error
    _warn_yaml_fallback(entry, parsed)
    if same_as_source(repo, entry.source, text):
        return _unchanged(stage_box, entry, owner)
    try:
        stage_box["stage"] = save_draft(stage_box["stage"], payload.uid, text, entry.format, checks)
    except ReasonInvalid as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except OverrideRequired as error:
        # 不是硬擋：填了理由再送就存得成。409 而非 422——內容沒有錯，是還缺使用者的一個決定。
        raise HTTPException(
            status_code=409,
            detail={
                "kind": "override_required",
                "message": str(error),
                "uid": payload.uid,
                "file": entry.source,
                "problems": [as_problem(problem) for problem in error.problems],
            },
        ) from error
    except DraftInvalid as error:
        # 驗證沒過：422，逐條問題（行號／欄位路徑／訊息／建議）原樣回給介面標示在那一列。
        raise HTTPException(
            status_code=422,
            detail={
                "message": str(error),
                "uid": payload.uid,
                "file": entry.source,
                "problems": [as_problem(problem) for problem in error.problems],
            },
        ) from error
    found = check(
        text, entry.format, rules=checks.rules, schema=checks.schema, lintrc=checks.lintrc
    )
    warnings = [as_problem(problem) for problem in found if problem.severity == WARNING]
    return {**drafts_view(stage_box["stage"], owner), "warnings": warnings, "unchanged": False}


def _warn_yaml_fallback(entry: FileEntry, parsed: Parsed) -> None:
    """改過的 yaml 沒能只把改到的部分套回原文、整份照 ruamel 寫出時記一筆 warning（#548）。

    存草稿照常：值是對的，只是沒改到的行可能被改寫；記下哪一份、為什麼，不安靜地退回。
    """
    if parsed.yaml_fallback:
        _LOG.warning(
            "yaml 寫出沒能照原文套回（uid %s，%s）：%s",
            entry.uid,
            entry.source,
            parsed.yaml_fallback,
        )


def _unchanged(
    stage_box: dict[str, Stage], entry: FileEntry, owner: Owner
) -> dict[str, object]:
    """存草稿時內容和來源相同（#517）：不存；這一份原本有草稿就拿掉。

    回 200 而不是拒絕：這次請求有結果（原本那份草稿拿掉了）。頁面照成功
    那條路，用回應裡的草稿清單更新標記，`message` 寫在原本說「已存為草稿」
    的地方。前例：主機名稱設成相同的值也回 200、什麼都不記。
    """
    stage = stage_box["stage"]
    dropped = entry.uid in stage.drafts
    if dropped:
        stage_box["stage"] = discard(stage, entry.uid)
    label = f"「{entry.name}@{entry.hostname}」（{entry.uid}）"
    also = "；這一份原本的草稿也拿掉了" if dropped else ""
    message = (
        f"{label}的內容和來源相同，沒有存草稿{also}。"
        "下一步：要修改就改動至少一個值再儲存"
    )
    return {
        **drafts_view(stage_box["stage"], owner),
        "warnings": [],
        "unchanged": True,
        "message": message,
    }


def _discard_drafts(
    stage_box: dict[str, Stage], uid: str | None, viewer: Owner
) -> dict[str, object]:
    try:
        stage_box["stage"] = discard(stage_box["stage"], uid)
    except DraftNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return drafts_view(stage_box["stage"], viewer)


def _promote_all(
    repo: str,
    roots: tuple[str, ...],
    promoter: Owner,
    editing: Editing,
    expected: list[ExpectedDraft] | None,
) -> dict[str, object]:
    """進版的邏輯（#19）：core promote 全部驗證 → io apply 寫出＋記錄（失敗整批回滾）→ 清空草稿。
    `expected` 不是 None 時先比簽章（ADR-00000032）：確認框開著時草稿變了就不進版。

    「未還原」標記（#345）：回滾錯誤記成事件、回物件格式的 500；整批成功才收起這批寫出的目標，
    回 `left_behind_cleared`（依寫出順序，只列確實收起的）。"""
    stage_box = editing.stage_box
    stage = stage_box["stage"]
    if not stage.drafts:
        raise HTTPException(
            status_code=409,
            detail="沒有草稿可進版。下一步：先儲存至少一份草稿（POST /api/drafts）",
        )
    if expected is not None:
        now = {(draft.uid, draft_sha(draft)) for draft in stage.drafts.values()}
        if {(item.uid, item.sha) for item in expected} != now:
            raise HTTPException(
                status_code=409,
                detail={
                    "kind": "drafts_changed",
                    "message": "確認之後草稿變了（多了、少了或內容不同），這次沒有進版。"
                    "下一步：重新看一次要進版的草稿，再按一次進版",
                },
            )
    config_list = read_config_list(repo)
    _refuse_unchanged(repo, config_list, stage)
    # 進版時依**此刻**的 schema 與規則重驗（#39／#41）：草稿存下之後 schema 被收緊、或規則才
    # 加上而草稿沒有略過它的理由，都在這裡被擋。
    # 另帶這份在頁面上有沒有欄位表（#465）：沒有的那一份被擋時，下一步說只捨棄這一份。
    checks = {
        entry.uid: replace(checks_for(repo, entry), has_table=source_has_table(repo, entry))
        for entry in config_list.files
        if entry.uid in stage.drafts
    }
    try:
        plans = promote(stage, config_list, checks, promoter)
    except PromoteInvalid as error:
        # 任一份沒過整批不進版；指出哪一份（uid）的哪些參數。
        raise HTTPException(
            status_code=422,
            detail={
                "message": str(error),
                "uid": error.uid,
                "file": next((e.source for e in config_list.files if e.uid == error.uid), None),
                "problems": [as_problem(problem) for problem in error.problems],
            },
        ) from error
    try:
        # 寫出／記錄／回滾失敗：伺服器側的錯，500（回滾錯誤另記「未還原」、回物件格式，#345）。
        with write_failures(editing.marks):
            promoted = apply_promotions(repo, plans, promoter.label, roots)
    except TargetReadError as error:
        # 某份目標不是一般檔案／太大／讀不出來：拍現場時就停、整批不進版、草稿保留（F14）。
        raise HTTPException(status_code=422, detail=str(error)) from error
    stage_box["stage"] = discard(stage)  # 進版後草稿清空（T18）
    cleared = editing.marks.cleared((plan.uid, plan.target) for plan in plans)
    return {"promoted": promoted, "count": 0, "left_behind_cleared": cleared}


def _refuse_unchanged(repo: str, config_list: ConfigList, stage: Stage) -> None:
    """進版前（#517）：草稿和來源複本逐字相同的沒有東西可記，整批不進版，
    回具名的 409。這種草稿是存下之後來源才變得一樣（例如「將現況納入來源」）。

    不交給 git 去失敗：那只回得出整串 commit 指令與作者資料。只指名相同的
    那幾份、下一步只捨棄它們；`uid`／`file` 是第一份，頁面據此打開那一份
    （形狀同進版的 422）。不附草稿清單。條目已不在清單裡的照舊交給 `promote`。
    """
    entries = {entry.uid: entry for entry in config_list.files}
    same = [
        entries[uid]
        for uid, draft in stage.drafts.items()
        if uid in entries and same_as_source(repo, entries[uid].source, draft.text)
    ]
    if not same:
        return
    names = "、".join(f"「{e.name}@{e.hostname}」（{e.uid}）" for e in same)
    which = "這一份" if len(same) == 1 else "這幾份"
    raise HTTPException(
        status_code=409,
        detail={
            "kind": "draft_unchanged",
            "message": f"{names}的草稿和來源的內容相同，沒有東西可以進版，整批不進版。"
            f"下一步：按{which}區塊裡的「捨棄變更」只捨棄{which}，再進版",
            "uid": same[0].uid,
            "file": same[0].source,
            "problems": [],
        },
    )
