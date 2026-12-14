"""api/target_state — 單筆內容裡 target 現況的那幾個欄位（#30、#469）。

從 `api/routes` 原樣搬出來（#551）：那個檔已貼近單檔行數上限（C0302），單筆內容要多帶欄位。
"""

from __future__ import annotations

from config_manager.api.history import leaf_types
from config_manager.core.errors import SyntaxParse
from config_manager.core.inference import infer_types
from config_manager.core.models import FileEntry
from config_manager.core.parse import parse, values
from config_manager.core.utf8 import decode
from config_manager.io.digest import read_target
from config_manager.io.errors import TargetReadError


def target_state(entry: FileEntry) -> dict[str, object]:
    """target 現況的 `target_values`（值樹）、`target_error`、`target_types`（合併型別）與
    `target_leaf_types`（每個值各自的型別，#469）。型別照目標自己的內容推斷、不套人工指定。
    不存在→值 null、型別空表；讀不到／解析不了→值 null、型別空表、`target_error` 說原因。

    不走白名單：target 是清單檔裡的絕對路徑，比對與寫出都不靠白名單（§7.9、scan 亦然）——
    白名單管的是納管與瀏覽可以碰哪些目錄，不是已納管目標在哪。
    """
    view: dict[str, object] = {
        "target_values": None,
        "target_error": None,
        "target_types": {},
        "target_leaf_types": {},
    }
    try:
        content = read_target(entry.target)  # 守門的讀取（F14）：不卡、不跟連結、有上限
        if content is None:
            return view
        data = values(parse(decode(content), entry.format))
    except (TargetReadError, OSError, UnicodeDecodeError, SyntaxParse, RecursionError) as error:
        view["target_error"] = f"目標現況讀不到或解析不了：{error}"
        return view
    try:
        types, each = infer_types(data), leaf_types(data)
    except RecursionError:
        # 推斷也會遞迴（同 inspect）：解析得過、巢狀深到推斷爆掉時照實說巢狀太深，不說成解析不了。
        view["target_error"] = (
            "目標現況巢狀太深，無法分析它的型別。下一步：確認它不是刻意構造的深層巢狀"
        )
        return view
    view.update(target_values=data, target_types=types, target_leaf_types=each)
    return view
