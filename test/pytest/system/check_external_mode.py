"""起服務指令模式的略過清單檢查（#531）。

**不以 `test_` 開頭**：`pytest test/pytest`、`script/test.sh` 的收集
與 `runtime-test` 都收不到它，所以它不進覆蓋率的 gate，就地模式也不會
跑它。只有 `script/test.sh --part api-external`、`--part web-external`
在對 `test_api.py`、`test_web.py` 跑完起服務指令模式之後，指名這個檔
執行，讀那一次寫出的 `CM_SYSTEM_SKIP_REPORT`。

判的是 #531、#537 的完成條件：設了起服務的指令時，

- 沒有規格因為「要這一則自己的服務」而略過（類別 1）；
- 沒有規格在測試行程裡起 Python 服務（`uvicorn.Server.run`；頁面所在的
  靜態伺服器與 `stalled_body` 的假服務是 `http.server`，不是後端，不算）；
- 每一則略過的理由都分得出類別（還會略過的只剩類別 2、類別 3 與以 root 執行）；
- `test_web.py` 的略過只剩類別 2 與以 root 執行（#537）；
- 沒有規格以類別 2「在測試行程裡改動服務端」略過：外部做得到的改成從服務行程外面注入故障，
  外部做不到的改以「等維護者決定（#534）」略過，那一類不算紅（#535）。
- 沒有規格以類別 3「測試端直接讀寫設定庫」略過：外部模式下 `repo`、`sources_root` 就是服務
  那一份設定庫與白名單根，規格直接讀寫它們（#536）。

類別的字和 `conftest.py` 的 `OWN_SERVICE`、`SERVER_SIDE`、`PENDING_534`、`AS_ROOT`、
`REPO_ON_DISK`、`UNCLASSIFIED` 相同，改那裡要一起改這裡。
"""

import json
import os
import pathlib

_OWN_SERVICE = "類別 1：每則自己的服務"
_UNCLASSIFIED = "未分類"
_SERVER_SIDE = "類別 2：在測試行程裡改動服務端"
_PENDING_534 = "類別 2（等維護者決定，#534）"
_REPO_ON_DISK = "類別 3：測試端直接讀寫設定庫"
_AS_ROOT = "以 root 執行"
_WEB_SPEC = "test_web.py::"


def _report() -> dict:
    """讀起服務指令模式寫出的略過清單；讀不到或讀不懂就讓這一則失敗。"""
    path = os.environ.get("CM_SYSTEM_SKIP_REPORT", "")
    try:
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise AssertionError(
            f"讀不到略過清單 {path!r}（{error}）："
            "外部段的 test_api.py 沒有寫出它，或沒有設 CM_SYSTEM_START_COMMAND"
        ) from error


def _skipped_as(category: str) -> list[str]:
    return [
        f"{row['nodeid']}：{row['reason']}"
        for row in _report()["skipped"]
        if row["category"] == category
    ]


def test_the_skip_report_lists_the_skipped_and_the_in_process_specs():
    assert sorted(_report()) == ["in_process", "skipped"]


def test_no_spec_is_skipped_for_needing_its_own_service():
    assert _skipped_as(_OWN_SERVICE) == []


def test_no_spec_starts_a_python_service_in_the_test_process():
    assert _report()["in_process"] == []


def test_no_spec_is_skipped_for_changing_the_server():
    assert _skipped_as(_SERVER_SIDE) == []


def test_no_spec_is_skipped_for_reading_or_writing_the_repo_on_disk():
    assert _skipped_as(_REPO_ON_DISK) == []


def test_every_skip_reason_has_a_known_category():
    assert _skipped_as(_UNCLASSIFIED) == []


def test_web_specs_are_skipped_only_for_changing_the_server_or_as_root():
    assert [
        f"{row['nodeid']}：{row['reason']}"
        for row in _report()["skipped"]
        if _WEB_SPEC in row["nodeid"]
        and row["category"] not in (_SERVER_SIDE, _PENDING_534, _AS_ROOT)
    ] == []
