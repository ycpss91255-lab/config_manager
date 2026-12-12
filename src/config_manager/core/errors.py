"""core/errors — 核心層的具名例外。

具名（而非裸 Exception / ValueError），讓呼叫端與測試能精確辨識失敗種類。
訊息一律大聲且具體（不變式 2）。

一層一支 errors 模組，與 `io/errors` 同構——那支已經同時裝了 writer、變更紀錄與
前置檢查三個互不相干的家族。核心層的例外集中在這裡，理由相同：呼叫端只要記得
「這一層的例外從哪裡匯入」一件事，而不是每多一個模組就多一個匯入來源。
"""


from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # 只給型別檢查用：validate 匯入 errors（SyntaxParse），執行期反向匯入會循環。
    from config_manager.core.problem import Problem


class ConfigListError(Exception):
    """config 清單檔完整性錯誤的基底。"""


class DuplicateUid(ConfigListError):
    """兩筆條目共用同一個 uid。uid 是唯一的真實識別碼，重號是靜默 bug 的來源。"""


class DuplicateTarget(ConfigListError):
    """兩筆條目寫到同一個目標位置。寫出順序決定最終結果，是靜默 bug。"""


class AlreadyManaged(DuplicateTarget):
    """要納管的檔案已經在管理中了。

    是 `DuplicateTarget` 的一種（同一個目標不能有兩筆），但說法不同：`DuplicateTarget` 講的是
    清單檔裡已經有兩筆撞在一起、要人去改；這裡是納管當下發現「它已經在了」——這次沒有納管，
    該做的是去看既有的那一份，不是改任何東西。`uid` 是既有那一份的。
    """

    def __init__(self, message: str, uid: str) -> None:
        super().__init__(message)
        self.uid = uid


class DuplicateSource(ConfigListError):
    """兩筆條目指向同一個 repo 內來源檔。複本其實是同一份，動一個會牽到另一個。

    編碼單射（#192）讓納管不會產生這種狀態，但手改的清單檔仍可能有——與 target 唯一
    是同一種危害的兩個面向：target 是「寫去哪」，source 是「複本存哪」，兩者都不該重號。
    """


class TargetEscape(ConfigListError):
    """目標路徑含 .. 路徑段，可逃逸到預期目錄外。"""


class SourceEscape(ConfigListError):
    """來源路徑逃出 config repo：是絕對路徑，或含 .. 路徑段。

    `source` 是 repo 內複本的相對路徑（`files/<hostname>/…`，納管時由 io 放置）。它之後以
    `os.path.join(repo, source)` 被 preflight／scan／讀取端使用——絕對的 source 會讓
    `os.path.join` 丟掉 repo、含 `..` 會往上跳層，兩者都指到 repo 外。手改的清單檔即可藉此讀
    repo 外任意檔（掃描把它當受管來源比對、apply 把它寫到 target），打破「config repo 是唯一
    真實來源」。與 `target` 的 `..` 檢查對稱——字面逃逸這一關屬 core（realpath 的 within-repo
    解析仍留在 io）。
    """


class InvalidFormat(ConfigListError):
    """format 非允許值。format 明寫、不由副檔名推斷。"""


class UnknownField(ConfigListError):
    """清單檔含無法辨識的欄位。格式錯誤須大聲失敗、指名行號（PDF §329）。"""


class ConfigListMalformed(ConfigListError):
    """清單檔的 `files` 不是 `[[files]]` 表格串列，或 permissions 不是表格：是純量、
    非空的 inline 陣列，或其他型別。空的 `files = []` 是「沒有條目」，不在此列。

    `files = 5`、`files = [{{uid="x"}}]`、`permissions = "0644"` 都是**合法 TOML**，但不是
    清單檔要的形狀。先前 `_check_unknown_fields` 會在 pydantic 驗型別之前就迭代它、對它取
    `.keys()`，丟出 raw TypeError／AttributeError，逃過「結構驗證交給 pydantic、讀取層認得
    load 的失敗詞彙」的契約（讓 bug 冒成 500 或未攔的 traceback）；inline 陣列的 files 更是
    load 接受、dump 才崩（只吃 AoT）。故在 load 一開始就以具名例外擋下這種形狀，指引改用
    `[[files]]`／表格書寫。與 allowed_roots 的 `RootsMalformed` 對稱。"""


class UnsafeDefaultHostname(ConfigListError):
    """清單檔 `[defaults] hostname`（新納管的預設主機名稱，#385）不是安全的 hostname。

    它會成為之後每一筆新條目的 hostname，流進 `files/<hostname>/` 的路徑段、參照形式與變更紀錄
    的主旨。含 `/`、空白、`.`／`..` 或控制字元的值會逃出 `files/` 邊界或重塑主旨——載入與寫出前
    都大聲失敗（不變式 2），不悄悄清洗。
    """


class MissingHostname(ConfigListError):
    """清單檔的某一筆條目沒有 `hostname`（#385）。

    不變式 8：既有條目的身分只來自它自己那一筆。缺了就是資料問題，要指名是哪一筆——
    **不以 `[defaults] hostname` 補上**：那個值只是新納管的預設，補進舊條目等於替它改名。
    """


class DumpMismatch(ConfigListError):
    """dump 拿到的原樣資訊無法以 uid 對回條目：有一筆沒有 uid，或兩筆共用 uid。

    三種變更（新增／改動／移除）都由 dump 支援，所以這一則講的不是「還不支援」，
    而是**定位不到**：dump 靠 uid 把模型的每一筆對回原文的那一筆（uid 納管後
    永不變更，ADR-00000012）。對不回去就會刪錯或漏改，兩者都是靜默丟資料。
    `load` 擋得住這兩種清單檔，但 dump 的原樣資訊是獨立參數，沒有東西保證它
    經過 `load`。
    """


class AllowedRootsError(Exception):
    """白名單設定檔（allowed-roots.toml，§7.9 / #202）完整性錯誤的基底。

    不併進 `ConfigListError`：那一族講的是「清單檔（config-list.toml）的內容有問題」，
    這一族講的是「白名單**設定檔**的內容有問題」——兩者是不同的檔、不同的 schema，
    處置也不同（前者改清單檔，後者改白名單）。與 T1／T23 的介面分工一致。
    """


class DuplicatePrefix(AllowedRootsError):
    """兩筆白名單根共用同一個路徑前綴。重複前綴是靜默的設定錯誤，訊息指出是哪兩筆。"""


class InvalidPrefix(AllowedRootsError):
    """白名單根的前綴不是合法的絕對路徑：不以 / 開頭，或含 .. 路徑段。

    字面比對即擋下（比照 T4／T5）；realpath 正規化與可見性留給 I/O 層（realpath 是 I/O）。
    """


class RootsUnknownField(AllowedRootsError):
    """白名單設定檔含無法辨識的欄位。格式錯誤須大聲失敗、指名行號，防止由設定檔注入。"""


class RootsMalformed(AllowedRootsError):
    """白名單設定檔的 `roots` 不是 `[[roots]]` 表格串列：是純量、非空的 inline 陣列，或其他
    型別。空的 `roots = []` 是「沒有根」，不在此列。

    `roots = 5`、`roots = "x"`、`roots = [{{prefix="/a"}}]` 都是**合法 TOML**，但不是本檔要的
    形狀。先前 `_check_unknown_fields` 會在 pydantic 驗型別之前就迭代它、丟出 raw
    TypeError／AttributeError，逃過「結構驗證交給 pydantic、讀取層認得 load 的失敗詞彙」
    的契約（讓 bug 冒成 500 或未攔的 traceback）；dump 也只吃 AoT。故在 load 一開始就以
    具名例外擋下這種形狀，訊息指引改用 `[[roots]]` 書寫。"""


class PrefixNotFound(AllowedRootsError):
    """要移除的前綴不在白名單設定檔裡。移除以「檔案原樣儲存的 prefix」定位（dump 也以原樣
    定位）；定位不到不是靜默 no-op，而是大聲失敗、指名（不變式 2），api 對應 404。

    與 `RootsDumpMismatch` 不同：那一則是原樣資訊本身對不回模型（缺 prefix／重複），是
    設定檔壞掉；這一則是原樣資訊合法、只是不含呼叫端指名要刪的那個前綴。
    """


class RootsDumpMismatch(AllowedRootsError):
    """dump 拿到的原樣資訊無法以 prefix 對回白名單根：有一筆缺 prefix，或兩筆共用 prefix。

    與 `DumpMismatch` 是同一種形狀的兩個檔：那一個以 uid 定位清單檔條目，這一個以 prefix
    定位白名單根（白名單根沒有 uid，prefix 就是它的識別碼）。對不回去就會刪錯或漏改，
    兩者都是靜默丟資料。`load` 擋得住，但 dump 的原樣資訊是獨立參數，沒有東西保證它
    經過 `load`。
    """


class UnknownScope(Exception):
    """搜尋範圍不在允許集合內。

    不繼承 ConfigListError：那一族講的是「清單檔的內容有問題」，這一則講的是
    「呼叫端傳了一個不存在的範圍」，來源與處置都不同。`io/errors` 的
    `ContentUnreadable` 同樣獨立成一則，理由一樣。
    """


class NameUnderivable(Exception):
    """目標路徑推導不出名稱：不是絕對路徑，或最後二層裡有一層是空的。

    **放這裡而不是 `core/identity.py` 自己一支 errors。** 本檔開頭那段講的是
    「一層一支 errors 模組」，而那個決定是為了讓呼叫端只要記得一件事：這一層的
    例外從哪裡匯入。`core/` 現在有 config_list、identity、index、state 四個模組，
    照模組分開會得到四個匯入來源，換來的只是把已經寫在每一則 docstring 裡的歸屬
    再寫進檔名一次。被否決的另一個選項是塞進 `ConfigListError` 那一族——不行，
    那一族講的是「清單檔的內容有問題」，這一則的來源是呼叫端傳進來的一個路徑
    字串，與清單檔無關，處置也不同（改呼叫端，不是改清單檔）。與 `UnknownScope`
    同一個形狀，所以同樣直接繼承 `Exception`。

    **為什麼不是回一個湊合的名字。** 完整參照形式是 `<name>@<hostname>-<uid>`
    （CONTEXT 身分欄位）。`/opt/robot/` 湊得出 `robot-`、`params.yaml` 湊得出
    `params`——前者接進參照形式之後分不出哪一段是 name，後者悄悄把一個相對路徑
    當成合法的目標位置。兩者都是不變式 2 禁止的靜默處理：消掉的是訊號，不是麻煩。
    """


class UidHorizonReached(Exception):
    """匯入時刻已達 uid 固定 8 碼寬度容納不下的時間 horizon（2059-05-25T17:38:27Z 起）。

    uid 由毫秒時間戳轉 base36：`36^8 = 2821109907456 ms` 起需要 9 碼。舊碼以
    `rjust(8)` 產生——只補不截，會原樣放行 9 碼，靜默破壞「固定 8 碼、字串可排序」
    不變式（8 碼與 9 碼混排時，字串序不再等同時間序）。uid 是參照
    `<name>@<hostname>-<uid>` 的一部分、且 ADR-00000012 說 uid 永不變，寬度是格式
    契約，不逕自加寬；故在溢位前大聲失敗、指出 horizon（不變式 2），把「悄悄產生
    壞 uid」換成「明確擋下」。防撞路徑（prev+1）在邊界附近把值推過 36^8 時同樣由此擋下。

    **放這裡而不是 identity 自己一支 errors**，理由同 `NameUnderivable`：這一層的
    例外集中一處匯入。也不併進 `ConfigListError`——那一族講清單檔內容有問題，這一則
    講的是 identity 產生 uid 時撞到格式 horizon，來源與處置都不同（改的是 uid 格式
    契約，見 #231），故與 `NameUnderivable`／`UnknownScope` 同樣直接繼承 `Exception`。
    """


class ParseError(Exception):
    """T6 格式解析的錯誤基底。

    自成一族，不併進 `ConfigListError`。那一族講的是「清單檔（config-list.toml）
    的內容有問題」；這一族講的是「**被管理的那份 config 檔**解析不了」——兩者的來源
    與處置都不同（前者改清單檔，後者改被納管的檔案或它宣告的 format）。
    """


class UnsupportedFormat(ParseError):
    """format 不是支援的五種（yaml／json／toml／ini／raw）之一。

    format 明寫於清單檔、不由副檔名推斷（`.yml`、`.param` 等變體不可靠），所以
    「不支援」是一個明確的值錯誤，不是「猜不出來」。
    """


class SyntaxParse(ParseError):
    """被管理的 config 檔語法本身壞掉，解析不下去。

    訊息含行號（不變式 2：壞掉的檔案要大聲失敗、指得出位置），這樣呼叫端與使用者
    都知道去哪裡看，而不是收到一句「解析失敗」。

    `message` 是「<fmt> 語法錯誤，解析不下去（第 N 行）：<reason>」；`reason` 是解析器自己的說法
    （原文、可讀跳脫）；`suggestion` 是依說法分類的中文建議，或格式候選句（第 7 批 F2）。
    `str()` 把兩者接成一句：「<message>。下一步：<suggestion>」。
    """

    GENERIC_SUGGESTION = "依上面解析器指出的位置修正該行"

    def __init__(
        self, message: str, line: int | None = None, reason: str = "", suggestion: str = ""
    ) -> None:
        self.message = message
        self.line = line
        self.reason = reason
        self.suggestion = suggestion or self.GENERIC_SUGGESTION
        super().__init__(message)

    def __str__(self) -> str:
        return f"{self.message}。下一步：{self.suggestion}"


class NonFiniteNumber(SyntaxParse):
    """json 裡有 `NaN`、`Infinity` 或 `-Infinity`（#515）。

    RFC 8259 沒有這三個字：Python 的 json 照收，別的解析器拒絕——同一份檔案兩種結果（N-1）。是
    `SyntaxParse` 的一種（偵測、驗證、存草稿、取單筆內容照語法錯誤那條路），但建議**不換成**格式
    候選句（第 7 批 F2 的例外）：照 yaml 讀它們會變成字串，建議改選格式等於建議靜默改值（N-2）。
    """


class NotUtf8(UnicodeDecodeError):
    """內容不是 UTF-8（#516）：帶第一個解不開的位元組在哪一行、哪一欄。

    由 `core/utf8.decode` 換算。是 `UnicodeDecodeError` 的子類：
    既有接它的地方不用改就接得住。各處訊息把它放進 `{error}`，
    `str()` 給的是位置，「（第」只出現一次（同 JSON 語法錯誤，
    頁面與測試靠它辨識行號）；下一步由各處的訊息說。
    """

    def __init__(self, error: UnicodeDecodeError, line: int, column: int) -> None:
        super().__init__(error.encoding, error.object, error.start, error.end, error.reason)
        self.line = line
        self.column = column

    def __str__(self) -> str:
        byte = self.object[self.start]
        return f"欄 {self.column} 的位元組 0x{byte:02x} 解不成 UTF-8（第 {self.line} 行）"


class UnknownPath(ParseError):
    r"""`set_value` 的路徑在這份 config 裡找不到對應的值（#17）。

    路徑文法與 core/inference 的欄位路徑一致（`.` 相接、`\.` 跳脫、`[索引]`）；指不到就是
    路徑與實際結構對不上。具名拋出，端點才映得成 422 而非裸 500（不變式 2）。
    """


class UnrepresentableValue(ParseError):
    """`set_value` 拿到的值在這個格式裡寫不出「讀回來還是同一個值」的樣子（F15／F16）。

    ini（configobj）寫不了多行值——三引號是 configobj 自己的擴充、別的 INI 讀取器不認，所以
    不寫；也包不住同時含兩種三引號的字串。其他任何「寫得出、讀不回」（值或型別變了、連別的
    鍵都變了）的情況也走這裡：具名拒絕、文件一個位元組都不動——不靜默轉換、不丟字元、不換型別。
    """


class MissingInheritedKey(UnrepresentableValue):
    """yaml 送回的物件少了只經 merge（`<<`）繼承的鍵（#477）。

    照寫的話那個鍵照舊經 `<<` 繼承、讀回仍在，和送出的不同；要照送出的寫，得切斷這個物件的繼承
    或改 anchor（會連帶改到其他繼承者）。後端分不出要哪一個，比照不變式 2「歧義值報錯而非猜測」
    具名拒絕、文件不動。是 `UnrepresentableValue` 的一種：存草稿照同一條路回 422、指名那個欄位。
    """


class SameSpelledKeys(UnrepresentableValue):
    """yaml 同一個對照表裡有兩個以上的鍵在 API 給的寫法相同，送來的改動會改寫它（#507）。

    `GET /api/configs/{uid}` 的 JSON 只給得出其中一個：照寫可能改到看不到的那一個，或在整個物件、
    整份清單送回時悄悄丟掉它（不變式 2）。具名拒絕、文件不動；是 `UnrepresentableValue` 的一種：
    存草稿照同一條路回 422、指名那筆改動。
    """


class DoubleOutOfRange(UnrepresentableValue):
    """整數要寫進 double 欄位，卻超出 double 能表示的範圍（約 ±1.8e308），轉不成小數（#530）。

    double 欄位的整數要先轉成 float 才寫得出小數點（現值是小數的 `keep_double`、
    人工指定 double 的 `as_specified`）；轉不了的不能默默寫成整數（就是 double
    要避免的型別錯誤），也不能回裸 500（不變式 2）。是 `UnrepresentableValue` 的
    一種：存草稿照同一條路回 422、指名那個欄位。`path` 是那筆改動的路徑；
    `core/value_match` 不知道路徑，由 `set_value` 補上。
    """

    def __init__(self, path: str | None = None) -> None:
        self.path = path
        where = "新值" if path is None else f"「{path}」的新值"
        super().__init__(
            f"{where}是超出小數（double）能表示的範圍的整數，寫不成小數。"
            "下一步：把值改小到小數（double）能表示的範圍（約 ±1.8e308）以內"
        )


class DraftError(Exception):
    """T18 草稿層的錯誤基底（#18）。與 ParseError／ConfigListError 分族：講的是編輯階段裡的
    草稿操作，處置是改草稿內容或指對 uid，不是改檔案或清單檔。"""


class DraftInvalid(DraftError):
    """`save_draft` 的內容沒通過第 1 層驗證，草稿**沒有**被存下。

    `problems` 是 core/validate 回的問題清單（各帶行號與建議），端點原樣回給介面逐條標示。
    adopt_draft 不拋這個——它把壞內容載入並回警告（偏離處置要把它撈進來修）；內容本身解析不了的
    丟 `AdoptUnparsable`（#459），頁面上沒有欄位表的那一份有 error 時丟 `AdoptUneditable`（#465）。
    """

    def __init__(self, message: str, problems: Sequence[Problem]) -> None:
        super().__init__(message)
        self.problems = tuple(problems)


class AdoptUnparsable(DraftError):
    """「先納入、待修正」的目標現況本身解析不了（`parse()` 丟 `SyntaxParse`），草稿**沒有**
    載入（#459）。

    解析不了就讀不出參數，欄位表沒有東西可以修（ADR-00000013），載入了也打不開。`problems` 是解析器
    那一句（行號、原因、建議）；端點把它和訊息原樣回給介面。
    """

    def __init__(self, message: str, problems: Sequence[Problem]) -> None:
        super().__init__(message)
        self.problems = tuple(problems)


class AdoptUneditable(DraftError):
    """「先納入、待修正」的目標現況有第 1、2 層的 error，而這份在頁面上沒有欄位表（來源頂層不是
    物件：整份是一個陣列或單一值），草稿**沒有**載入（#465）。

    沒有欄位表就改不了，載入了也修不了，只會擋住整批進版。`problems` 是那幾個 error（行號、原因、
    建議）；端點把它和訊息原樣回給介面，形狀同 `AdoptUnparsable`。
    """

    def __init__(self, message: str, problems: Sequence[Problem]) -> None:
        super().__init__(message)
        self.problems = tuple(problems)


class OverrideRequired(DraftError):
    """內容違反了第 3 層的規則，而沒有（或沒填）略過的理由——草稿**沒有**存下（#42）。

    不是硬擋的錯：填了理由再送就存得成。`problems` 是那幾條警告（各帶 `rule`），端點原樣回給
    介面，讓人對著每一條填理由。
    """

    def __init__(self, message: str, problems: Sequence[Problem]) -> None:
        super().__init__(message)
        self.problems = tuple(problems)


class ReasonInvalid(DraftError):
    """略過規則的理由不能用：它會寫進變更紀錄的一行，所以不可換行、不可過長（#42）。"""


class DraftNotFound(DraftError):
    """`discard` 指名的 uid 在階段裡沒有草稿。具名而非靜默略過：叫人捨棄一份不存在的草稿，
    多半是 uid 拿錯了（不變式 2）。"""


class PromoteInvalid(DraftError):
    """`promote` 發現某份草稿沒通過驗證，**整批不進版**（T18：不做「先進通過的那幾份」）。

    `uid` 指出是哪一份、`problems` 指出是哪些參數（各帶行號與建議）——介面據此把人帶到那一列。
    也涵蓋草稿指到的 uid 已不在清單檔（進版期間被解除管理）的情況。
    """

    def __init__(self, message: str, uid: str, problems: Sequence[Problem] = ()) -> None:
        super().__init__(message)
        self.uid = uid
        self.problems = tuple(problems)


class SchemaInvalid(Exception):
    """一份 schema 本身不是合法的 JSON Schema（#39）。

    schema 檔可以手改（收緊必填、範圍），也就可能改壞。壞掉的 schema 驗出來的「沒問題」是假的，
    所以不拿它驗、大聲失敗（不變式 2／4）。`reason` 是「哪裡不合法」那一段（位置與驗證器的說法），
    I/O 層把它接上檔名與下一步。
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class ManualTypeError(Exception):
    """人工指定型別（#285、ADR-00000021）做不成的基底：送錯的請求，不是伺服器的錯。"""


class UnknownTypeName(ManualTypeError):
    """要指定的型別不在可指定的集合裡（int／float／bool／string）。"""


class PathNotSpecifiable(ManualTypeError):
    """這個欄位路徑不能個別指定型別：清單元素（`a[0]`）或寫法不合。

    清單的元素型別是整個清單共用的（schema 的 `items`），不是某一個元素自己的。
    """


class TypeNotSpecified(ManualTypeError):
    """要清除的欄位沒有人工指定的型別——沒有東西可以清。"""


class TypeAlreadySpecified(ManualTypeError):
    """要指定的欄位已經人工指定成同一個型別——schema 不會變，沒有東西可記（#517）。"""


class TypeIncompatible(ManualTypeError):
    """要指定的型別與這個欄位現在的值不相容（把 `0.8` 指定成整數、把文字指定成布林）。

    指定下去這份 config 當場就不合格、之後連存都存不了，所以擋在指定這一步（不變式 4）。
    """


class AttributesError(Exception):
    """修改 config 屬性（#286、T16）做不成的基底：送錯的請求，不是伺服器的錯。"""


class AttributeInvalid(AttributesError):
    """某一項屬性的值不合法。`field` 是哪一項（name／hostname／groups／description），介面據此
    把錯誤標在那個輸入框旁。"""

    def __init__(self, message: str, field: str) -> None:
        super().__init__(message)
        self.field = field


class AttributesUnchanged(AttributesError):
    """送來的屬性與現在的一模一樣——沒有東西要改，不留一筆空的變更紀錄。"""


class EntryNotFound(AttributesError):
    """要修改的 uid 不在清單檔裡。"""


class RulesInvalid(Exception):
    """規則檔（`.rules/<uid>.toml`）本身寫錯了（#41）：不是合法的 TOML、有不認得的鍵、比較方式
    不在允許的六種裡、缺了比較對象、代號重複。

    訊息指名是第幾條、哪裡錯——寫錯的規則不默默當成沒有那條規則（不變式 2）。
    """


class LintrcInvalid(Exception):
    """規則設定檔（`.lintrc.toml`）本身寫錯了（#43）：不是合法的 TOML、不認得的分節或鍵、值不在
    允許的選項裡（如 `duplicate_key = "ignore"`）、個別檔案的豁免沒填理由。

    訊息指名哪裡錯與下一步。這份檔管的是硬擋的第 1 層——寫錯了不能當成預設值放行（不變式 4）。
    """


class UnknownAction(Exception):
    """權限對照表（`core/roles.permits`）收到不認得的動作代號（#47）。

    這是呼叫端寫錯代號，不是「這個角色不被允許」——兩者該做的處置相反，所以不回 False。
    """
