#!/usr/bin/env bats
#
# `open_page` 的收尾（T19、#371）。
#
# 被觀察的是一個命令列的結束碼與訊息：`held_routes_probe.py` 以 pytest 跑一則扣住請求、不放行
# 就結束的規格，用系統測試真的那一份 `open_page`。結束碼的意思寫在那個檔的開頭；12 是「收尾後
# 仍有未完成的 route 處理工作」，10 是探針自己沒跑成，兩者不能混為一談。
#
# 整檔只跑一次探針（要開一個 Chromium 與一個服務），各條規格看同一次的結果。

setup_file() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"
  local status=0

  coverage_data >"${BATS_FILE_TMPDIR}/coverage-before"
  PYTHONPATH="${REPO_ROOT}/src:${REPO_ROOT}/test/pytest/system" \
    python3 "${REPO_ROOT}/test/bats/integration/held_routes_probe.py" \
    >"${BATS_FILE_TMPDIR}/output" 2>&1 || status=$?
  printf '%s\n' "${status}" >"${BATS_FILE_TMPDIR}/status"
  coverage_data >"${BATS_FILE_TMPDIR}/coverage-after"
}

# repo 根目錄的覆蓋率資料：每個檔一行（檢查碼、大小、路徑）；沒有就是空的。
coverage_data() {
  local file
  for file in "${REPO_ROOT}"/.coverage*; do
    [ -f "${file}" ] && cksum "${file}"
  done
  return 0
}

@test "扣住的請求在 open_page 收尾之後沒有留下未完成的 route 處理工作" {
  cat "${BATS_FILE_TMPDIR}/output"
  printf '探針的結束碼：%s\n' "$(cat "${BATS_FILE_TMPDIR}/status")"
  [ "$(cat "${BATS_FILE_TMPDIR}/status")" -eq 0 ]
}

@test "探針沒有寫進覆蓋率資料" {
  diff "${BATS_FILE_TMPDIR}/coverage-before" "${BATS_FILE_TMPDIR}/coverage-after"
}
