#!/usr/bin/env bats
#
# script/fetch_tool.sh 對一個真的會失敗的下載做什麼（T19、#452）。
#
# 這一檔用真的 curl 對 127.0.0.1 的伺服器（fetch_tool_server.py），不連網路。換掉的只有 `sleep`
# ——假的記下要求的秒數就回來，規格不必真的等。等待幾秒、整體時間上限這些用假 curl 看得到的，
# 在 fetch_tool.bats。
#
# 伺服器整檔起一個；每條規格用自己的標籤當路徑，各自計數。

setup_file() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"
  : >"${BATS_FILE_TMPDIR}/requests"
  # 3>&-：背景行程留著 bats 的 fd 3，整個執行會等到它結束。
  python3 "${REPO_ROOT}/test/bats/unit/fetch_tool_server.py" "${BATS_FILE_TMPDIR}" \
    >"${BATS_FILE_TMPDIR}/server.log" 2>&1 3>&- &
  printf '%s\n' "$!" >"${BATS_FILE_TMPDIR}/pid"
  local tries
  for ((tries = 0; tries < 100; tries++)); do
    [ -s "${BATS_FILE_TMPDIR}/port" ] && return 0
    sleep 0.1
  done
  cat "${BATS_FILE_TMPDIR}/server.log"
  echo "127.0.0.1 的伺服器 10 秒內沒有起來"
  return 1
}

teardown_file() {
  kill "$(cat "${BATS_FILE_TMPDIR}/pid")" 2>/dev/null || true
}

setup() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"
  SCRIPT="${REPO_ROOT}/script/fetch_tool.sh"
  WORK="${BATS_TEST_TMPDIR}"
  BIN="${WORK}/bin"
  DEST="${WORK}/landed"
  LABEL="t${BATS_TEST_NUMBER}"
  BASE="http://127.0.0.1:$(cat "${BATS_FILE_TMPDIR}/port")"
  mkdir -p "${BIN}"
  printf '#!/usr/bin/env bash\nexit 0\n' >"${BIN}/sleep"
  chmod +x "${BIN}/sleep"
}

# fetch <工具> <網址>：下載到 ${DEST}。外層的 timeout 是規格自己的保險：腳本沒有上限時由它停掉，
# 結束碼 124，不會讓整份規格卡住。
fetch() {
  run env -i PATH="${BIN}:${PATH}" HOME="${WORK}" timeout 15 "${SCRIPT}" "$1" "$2" "${DEST}"
  printf '結束碼 %s，輸出：\n%s\n' "${status}" "${output}"
}

# asked <路徑>：伺服器收到這個路徑幾次。
asked() {
  grep -cxF -- "$1" "${BATS_FILE_TMPDIR}/requests"
}

@test "前兩次 618、第三次 200：結束碼 0（#452）" {
  fetch probe-tool "${BASE}/seq/${LABEL}/618,618,200"

  [ "${status}" -eq 0 ]
}

@test "前兩次 618、第三次 200：落地的檔是第三次的內容（#452）" {
  fetch probe-tool "${BASE}/seq/${LABEL}/618,618,200"

  [ "$(cat "${DEST}")" = "第 3 次的內容" ]
}

@test "一直 618：恰好試 5 次（#452）" {
  fetch probe-tool "${BASE}/seq/${LABEL}/618"

  [ "$(asked "/seq/${LABEL}/618")" -eq 5 ]
}

@test "一直 618：結束碼非 0（#452）" {
  fetch probe-tool "${BASE}/seq/${LABEL}/618"

  [ "${status}" -ne 0 ]
}

@test "一直 618：輸出有工具名（#452）" {
  fetch probe-tool "${BASE}/seq/${LABEL}/618"

  [[ "${output}" == *"probe-tool"* ]]
}

@test "一直 618：輸出有網址（#452）" {
  fetch probe-tool "${BASE}/seq/${LABEL}/618"

  [[ "${output}" == *"${BASE}/seq/${LABEL}/618"* ]]
}

@test "一直 618：第 1 到 5 次各印一行（#452）" {
  fetch probe-tool "${BASE}/seq/${LABEL}/618"

  local nth
  for nth in 1 2 3 4 5; do
    [ "$(grep -cF -- "第 ${nth} 次下載失敗" <<<"${output}")" -eq 1 ]
  done
}

@test "一直 618：輸出有 HTTP 狀態碼與狀態列文字（#452）" {
  fetch probe-tool "${BASE}/seq/${LABEL}/618"

  [[ "${output}" == *"HTTP 618 jwt:expired"* ]]
}

@test "沒有人聽的埠：輸出有 curl 結束碼（#452）" {
  local port
  port="$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"

  fetch probe-tool "http://127.0.0.1:${port}/tool"

  [[ "${output}" == *"curl 結束碼 7"* ]]
}

@test "重新導向之後才 618：輸出有重新導向後的主機名（#452）" {
  fetch probe-tool "${BASE}/redirect/${LABEL}"

  [[ "${output}" == *"重新導向到 localhost"* ]]
}

@test "重新導向之後才 618：輸出沒有查詢字串（#452）" {
  fetch probe-tool "${BASE}/redirect/${LABEL}"

  # 真的走到了帶查詢字串的那一個，否則「沒有」沒有意義。
  [ "$(asked "/seq/${LABEL}/618")" -ge 1 ]
  [ "$(grep -cF -e 'SIGNATURE-SENTINEL' -e 'JWT-SENTINEL' <<<"${output}")" -eq 0 ]
}

@test "連上之後不結束的下載：在上限內被中止，結束碼非 0（#452）" {
  # 真的 curl 前面墊一支：收到的 --max-time 換成 1 秒；沒有收到就不加。
  {
    printf '#!/usr/bin/env bash\nREAL=%q\n' "$(command -v curl)"
    cat <<'SH'
arguments=()
while (($# > 0)); do
  if [[ "$1" == --max-time ]]; then
    arguments+=(--max-time 1)
    shift 2
  else
    arguments+=("$1")
    shift
  fi
done
exec "${REAL}" "${arguments[@]}"
SH
  } >"${BIN}/curl"
  chmod +x "${BIN}/curl"

  fetch probe-tool "${BASE}/hang/${LABEL}"

  [ "${status}" -ne 124 ]
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"curl 結束碼 28"* ]]
}
