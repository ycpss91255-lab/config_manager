"""core/utf8 — 把位元組解成 UTF-8 文字；解不開時說出在哪一行、哪一欄（#516）。

config 的內容與系統自己的設定檔（清單檔、白名單設定檔、規則設定檔、
規則檔、schema 檔、主機名稱候選檔）都經這裡解碼。先前各處直接
`decode("utf-8")`，訊息裡只有 Python 的「position 16」這種位元組位移，
人得自己從檔頭數（不變式 2、§0.4 的「在哪裡」）。

純邏輯：內容當參數傳進來，不碰檔案。
"""

from __future__ import annotations

from config_manager.core.errors import NotUtf8


def decode(content: bytes) -> str:
    """`content` 解成 UTF-8 文字；解不開丟 `NotUtf8`。

    `NotUtf8` 帶第一個解不開的位元組的行與欄。行照原始位元組的換行（`\\n`）數，
    CRLF 的 `\\r` 留在前一行尾，不影響行號。欄是那一行開頭到它之間的
    **字元**數加 1（同 `json` 的 `colno`）：它前面的位元組都解得開。
    """
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as error:
        start = error.start
        line_start = content.rfind(b"\n", 0, start) + 1
        line = content.count(b"\n", 0, start) + 1
        column = len(content[line_start:start].decode("utf-8")) + 1
        raise NotUtf8(error, line, column) from error
