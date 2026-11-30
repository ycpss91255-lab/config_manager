#!/usr/bin/env bats
#
# 扣住的工具放行之前要等到真的扣住（T19、#443）。
#
# 被觀察的是一個命令列的結束碼與訊息：`wait_held_probe.py` 以 pytest 跑一則在空白頁上掛好就放行的
# 規格，用系統測試真的那兩個工具。結束碼的意思寫在那個檔的開頭；12 是「放行了空的清單，沒有失敗」，
# 10 是探針自己沒跑成，兩者不能混為一談。

@test "一個請求都沒有扣到就放行，扣住的工具失敗並說明沒有扣到" {
  local root status=0
  root="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"

  PYTHONPATH="${root}/src:${root}/test/pytest/system" \
    python3 "${root}/test/bats/integration/wait_held_probe.py" || status=$?

  printf '探針的結束碼：%s\n' "${status}"
  [ "${status}" -eq 0 ]
}
