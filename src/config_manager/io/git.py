"""io/git — 以 subprocess 包裝 git CLI（ADR-00000007、ADR-00000009）。

不使用 GitPython／pygit2：CLI 的行為與人工操作完全一致，除錯時可以直接把指令
複製出來重現；函式庫的抽象在 revert 與 log 過濾這些場景反而增加不確定性。

commit 訊息是 `<類型>(<uid>): <說明>`。scope 只放 uid——name 與 hostname 都可改，
寫進歷史會讓前後兩筆對不起來（ADR-00000007）。
"""

import re
import subprocess
from typing import NamedTuple

from config_manager.io.errors import RecordFieldUnsafe, UnknownKind

# 變更紀錄的類型（CONTEXT）。介面上顯示的是行為描述，這些代號只進 commit 訊息。
KINDS = ("import", "cfg", "revert", "adopt", "meta", "unmanage")

_SUBJECT = re.compile(r"^(?P<kind>[a-z]+)\((?P<uid>[^)]+)\): (?P<summary>.*)$")
_UNIT = "\x1f"
_RECORD = "\x1e"
# history() 每筆切成 sha／subject／author／at／body 五欄（以 _UNIT 分隔）；body 最後，
# 吸收多出的分隔符。
_RECORD_FIELDS = 5


class Change(NamedTuple):
    """一筆變更紀錄，如 history 所見。"""

    sha: str
    kind: str
    uid: str
    summary: str
    author: str
    body: str = ""
    # 作者時間，ISO 8601（`%aI`）。介面的歷史列表每筆顯示作者與時間（§7.6、#23）。
    at: str = ""


def _git(repo: str, *args: str) -> str:
    """跑一次 git，回傳 stdout。失敗時 CalledProcessError 帶著 git 的原始輸出。"""
    completed = subprocess.run(
        ["git", "-C", repo, *args],
        check=True,
        capture_output=True,
        # 輸出以 UTF-8 讀、解不開的位元組無損保留：`show` 拿回的可能是 raw 的二進位內容，
        # 寫回去時要一個位元組都不差（見 `io/parsers.as_text`）。
        encoding="utf-8",
        errors="surrogateescape",
    )
    return completed.stdout


def _split_author(author: str) -> tuple[str, str]:
    """把 `姓名 <email>` 拆成兩半。"""
    name, _, email = author.partition("<")
    return name.strip(), email.rstrip(">").strip()


def stage(repo: str, *paths: str) -> None:
    """把指定的路徑加入索引（`git add -- <paths>`）。

    只 stage 明確點名的路徑，不用 `git add -A`：後者會把工作區裡**任何**未追蹤檔案一起
    收進來，包括與這次變更不相干的殘留——例如某次失敗的納管留下的孤兒來源檔，會被下一筆
    不相干的 commit 默默收編（#173）。一筆 commit 該只含這次真的動到的東西。
    """
    _git(repo, "add", "--", *paths)


def unstage(repo: str, *paths: str) -> None:
    """把指定路徑的索引狀態還原到 HEAD（`git reset -q -- <paths>`）。

    納管中途失敗要回滾時用（#173）：`stage` 已跑過的話，索引裡有這次的暫存變更；把它們
    退回 HEAD，工作區的還原才不會被殘留的索引狀態干擾。點名路徑，不動索引裡的其他東西。
    """
    _git(repo, "reset", "-q", "--", *paths)


def head(repo: str) -> str:
    """目前 HEAD 的 sha。進版動 repo 之前先拍下，失敗時 `reset_hard` 回到這裡（#19）。"""
    return _git(repo, "rev-parse", "HEAD").strip()


def tracked_clean(repo: str) -> bool:
    """受追蹤的檔案在工作區與索引都沒有未提交的變更（`git status --porcelain --untracked-files=no`
    是空的）。

    進版回滾 reset 之後用來核對設定庫真的退回去了（F37）：只核對 HEAD 相符，不等於工作區
    與索引也回來了。未追蹤的檔案不算——那不是 reset 管得到的東西；這次才新建的附帶檔案由
    回滾自己點名拿掉、拿不掉就列為未還原。
    """
    return _git(repo, "status", "--porcelain", "--untracked-files=no") == ""


def reset_hard(repo: str, sha: str) -> None:
    """把 HEAD、索引與工作區一併退回 `sha`（`git reset --hard`）。

    只給進版回滾用（#19）：進版每份 config 各一筆 commit，第 k 份失敗時前 k−1 筆紀錄已在
    HEAD 上；T18 要「全部已產生的變更紀錄一併撤銷」，逐筆 `revert` 會各留一筆「退回」紀錄、
    與「整批不進版」的語意不符，reset 回進版前的 sha 才是乾淨的撤銷。工作區一併還原，來源
    複本也回到進版前。**不在其他地方用**——它會丟掉未提交的工作區變更。
    """
    _git(repo, "reset", "-q", "--hard", sha)


def record(repo: str, uid: str, kind: str, message: str, author: str) -> None:
    """把**已 staged** 的變更記成一筆 commit。

    staging 是呼叫端的事（見 `stage`）：record 不再自己 `git add -A`，於是 commit 只含
    呼叫端明確 stage 的路徑，不會掃進不相干的殘留（#173）。沒有任何 staged 變更時 git
    的 commit 會失敗——那是對的，一筆什麼都沒動的變更紀錄不該存在。

    `message` 是完整的 commit 訊息：第一段（第一個空行之前）是主旨，之後是內文。主旨
    進 `<kind>(<uid>): <說明>`，內文原樣進 commit body、透過 `history()` 的 `Change.body`
    取回。納管把歧義值的確認放內文——主旨已被 `<name>@<hostname>` 占滿（設計 §2.3），
    而確認清單可能有好幾行（#12 的 D6）。沒有內文時（大多數變更）就只有主旨。
    """
    _do_commit(repo, author, _record_parts(uid, kind, message))


def record_empty(repo: str, uid: str, kind: str, message: str, author: str) -> None:
    """沒有任何 staged 變更也記一筆（`--allow-empty`）。

    只給「以來源覆蓋目標」用（#29）：repo 內容沒變、但誰在何時決定丟掉現場修改要留在歷史上
    （A3）。其餘呼叫端用 `record`——一筆什麼都沒動的變更紀錄本不該存在，`record` 遇到沒東西
    可記會失敗，那是對的。
    """
    _do_commit(repo, author, ["--allow-empty", *_record_parts(uid, kind, message)])


def _record_parts(uid: str, kind: str, message: str) -> list[str]:
    """變更紀錄的 `-m` 參數：類型先驗過，主旨進 `<kind>(<uid>): …`。"""
    if kind not in KINDS:
        raise UnknownKind(
            f"不是允許的變更類型：{kind}。允許的是 {'／'.join(KINDS)}。"
            f"下一步：改用其中一個；介面上顯示的行為描述由上層對應，不進 commit 訊息。"
        )
    return _message_parts(message, f"{kind}({uid}): ")


def commit(repo: str, message: str, author: str) -> None:
    """把**已 staged** 的變更記成一筆**不掛在某個 config 條目上**的一般 commit。

    與 `record` 分開：record 是 T7 的變更紀錄，主旨進 `<kind>(<uid>): …`、供 `history()`
    以 uid／kind 取回；這一支動的是不屬於任何 config 條目的檔案——白名單設定檔的維護
    （allowed-roots.toml，#202）就是這種：它沒有 uid、也不是四種變更類型之一。staging
    仍是呼叫端的事（見 `stage`），commit 只含明確 stage 的路徑。`message` 的第一段是主旨、
    之後是內文，與 record 同一個切法。
    """
    _do_commit(repo, author, _message_parts(message))


# history() 以 \x1f 切欄位、\x1e 分筆。非 body 欄位（主旨、作者）含這兩個字元會讓解析切錯
# 段數、崩整庫（#212）。body 是最後一欄、能安全吸收多出的分隔符，故不在此列。
_FIELD_SEPARATORS = ("\x1f", "\x1e")


def _reject_separators(field: str, value: str) -> None:
    """`value` 含 history() 的欄位分隔符就大聲失敗、指名（不變式 2），不清洗。"""
    for separator in _FIELD_SEPARATORS:
        if separator in value:
            raise RecordFieldUnsafe(
                f"變更紀錄的{field}含分隔字元（U+{ord(separator):04X}），會讓整庫的變更紀錄"
                f"讀不出來（history 以它切欄位）。下一步：移除該字元——"
                f"檔名或身分裡的控制字元不該進 commit 訊息。"
            )


def _message_parts(message: str, subject_prefix: str = "") -> list[str]:
    """把 `message` 切成 git 的 `-m 主旨 [-m 內文]`。第一個空行之前是主旨。"""
    subject, _, body = message.partition("\n\n")
    # 主旨進 history() 的一個欄位，含分隔符會崩整庫；內文是最後一欄、安全吸收，故只擋主旨。
    _reject_separators("主旨", f"{subject_prefix}{subject}")
    # 第二個 -m 就是 commit 內文；git 以一個空行把它與主旨隔開。沒有內文就不加。
    parts = ["-m", f"{subject_prefix}{subject}"]
    if body:
        parts += ["-m", body]
    return parts


def _do_commit(repo: str, author: str, parts: list[str]) -> None:
    """以 `author`（`姓名 <email>`）為署名跑 `git commit`，commit 訊息為 `parts`。"""
    _reject_separators("作者", author)
    name, email = _split_author(author)
    _git(
        repo,
        "-c",
        f"user.name={name}",
        "-c",
        f"user.email={email}",
        "commit",
        "-q",
        *parts,
    )


def history(repo: str, uid: str, kind: str | None = None) -> list[Change]:
    """某個 uid 的變更紀錄，最新的在前。給了類型就只回那個類型。"""
    # 以記錄分隔符 %x1e 切 commit，而不是逐行切：commit 內文（%b）有換行，逐行解析
    # 會把一筆拆成好幾筆。%b 放在最後，它裡面的換行於是不影響前面的欄位。
    fmt = f"%H{_UNIT}%s{_UNIT}%an <%ae>{_UNIT}%aI{_UNIT}%b{_RECORD}"
    output = _git(repo, "log", f"--format={fmt}")
    changes: list[Change] = []
    for raw in output.split(_RECORD):
        # git 在每筆之間補一個換行；剝掉它才不會把換行算進內文的頭尾。
        entry = raw.strip("\n")
        if not entry:
            continue
        # maxsplit=4：body 是最後一欄，含分隔符的舊 commit（在寫入端擋起來之前造的、或
        # raw git／被改的 client 造的）不會切出 >4 段而崩**整庫**。段數不對的不是本工具寫的
        # 變更紀錄，略過而非炸掉——history 是唯一的帳本讀取路徑（#212）。
        parts = entry.split(_UNIT, _RECORD_FIELDS - 1)
        if len(parts) != _RECORD_FIELDS:
            continue
        sha, subject, author, at, body = parts
        matched = _SUBJECT.match(subject)
        # 不符格式的（例如 repo 的初始 commit）不是變更紀錄，略過。
        if matched is None or matched["uid"] != uid:
            continue
        if kind is not None and matched["kind"] != kind:
            continue
        changes.append(
            Change(
                sha=sha,
                kind=matched["kind"],
                uid=matched["uid"],
                summary=matched["summary"],
                author=author,
                body=body,
                at=at,
            )
        )
    return changes


def show(repo: str, sha: str, path: str) -> str:
    """`sha` 那一版裡 `path` 的內容（`git show <sha>:<path>`）。

    退版的原料（#24）：退版是「把舊版內容當成一筆新的變更寫回」——拿到內容後交給進版的
    `io/promote.apply`（kind `revert`），記錄與寫出於是走同一條原子路徑、同一份回滾邏輯；不再用
    `checkout <sha> -- <path>` 直接動工作區（那條路徑沒有寫出目標、也沒有失敗回復）。
    版本或路徑不存在時 git 非零退出，CalledProcessError 帶著它的說法。
    """
    return _git(repo, "show", f"{sha}:{path}")


# `git cat-file --batch` 找到物件時開頭行的欄位數：`<oid> <類型> <大小>`。
_HEADER_FIELDS = 3


def show_many(repo: str, revs: list[str], path: str) -> list[str | None]:
    """每個 `rev` 那一版裡 `path` 的內容，順序同 `revs`；那一版沒有這個檔案就是 None。

    歷史列表每筆要比這一版與前一版（#560）：一筆一次 `git show` 的話，N 筆要開 2N 個行程，
    所以一次交給 `git cat-file --batch` 讀完。文字的解碼與 `show` 相同（UTF-8，解不開的位元組
    以 surrogateescape 保留）。
    """
    if not revs:
        return []
    request = "".join(f"{rev}:{path}\n" for rev in revs).encode("utf-8")
    output = subprocess.run(
        ["git", "-C", repo, "cat-file", "--batch"],
        input=request,
        check=True,
        capture_output=True,
    ).stdout
    contents: list[str | None] = []
    at = 0
    for _ in revs:
        end = output.index(b"\n", at)
        header = output[at:end].split(b" ")
        at = end + 1
        # 找到的是 `<oid> <類型> <大小>`，後面跟著內容與一個換行；找不到的只有一行
        # `<名稱> missing`（或 ambiguous），沒有內容。路徑含空白時那一行也可能切成三段，所以
        # 以大小是不是數字分辨。那一版的 `path` 是目錄（tree）時內容照樣跳過，回 None。
        if len(header) != _HEADER_FIELDS or not header[2].isdigit():
            contents.append(None)
            continue
        size = int(header[2])
        text = output[at:at + size].decode("utf-8", errors="surrogateescape")
        contents.append(text if header[1] == b"blob" else None)
        at += size + 1
    return contents


def show_or_none(repo: str, sha: str, path: str) -> str | None:
    """`sha` 那一版裡 `path` 的內容；那一版還沒有這個檔案時回 None。

    退版要連 schema 一起回到那一版（#39）——而那一版當時可能還沒有 schema。`sha` 由呼叫端
    從這份 config 的歷史取得（一定存在），所以 git 非零退出就是「那一版沒有這個路徑」。
    """
    try:
        return show(repo, sha, path)
    except subprocess.CalledProcessError:
        return None
