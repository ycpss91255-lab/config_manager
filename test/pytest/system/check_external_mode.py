"""起服務指令模式的略過清單檢查（#531）。

**不以 `test_` 開頭**：`pytest test/pytest`、`script/test.sh` 的收集
與 `runtime-test` 都收不到它，所以它不進覆蓋率的 gate，就地模式也不會
跑它。只有 `script/test.sh --part api-external` 在對 `test_api.py` 跑完
起服務指令模式之後，指名這個檔執行，讀那一次寫出的
`CM_SYSTEM_SKIP_REPORT`。

判的是 #531 的完成條件：設了起服務的指令時，

- 沒有規格因為「要這一則自己的服務」而略過（類別 1）；
- 沒有規格在測試行程裡起 Python 服務；
- 每一則略過的理由都分得出類別（還會略過的只剩類別 2、類別 3 與以 root 執行）。

類別的字和 `conftest.py` 的 `OWN_SERVICE`、`UNCLASSIFIED` 相同，
改那裡要一起改這裡。
"""

import json
import os
import pathlib

_OWN_SERVICE = "類別 1：每則自己的服務"
_UNCLASSIFIED = "未分類"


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


def test_every_skip_reason_has_a_known_category():
    assert _skipped_as(_UNCLASSIFIED) == []
