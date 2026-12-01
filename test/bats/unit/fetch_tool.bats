#!/usr/bin/env bats
#
# script/fetch_tool.sh 的等待與上限，以及 docker/Dockerfile.test-tools 怎麼用它（T19、#452）。
#
# 這一檔不連網路也不開伺服器：`PATH` 最前面放假的 `curl`、`sleep`、`date`。腳本沒有任何可以調的
# 旗標或環境變數，所以換掉的是它叫的程式，產品的值一個都沒有放寬：
#
#   curl   照 plan 檔逐次給結束碼（用完就一直給最後一個），把每次的參數記成一行
#   sleep  記下要求的秒數就回來
#   date   印出 clock 檔裡的秒數。sleep 把它往前推要求的秒數；curl 以 28 結束（逾時）時往前推
#          收到的 --max-time，沒有收到就推 3600 秒——那代表一個沒有上限的下載
#
# 真的 curl 與真的 HTTP 回應在 fetch_tool_http.bats。

setup() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"
  SCRIPT="${REPO_ROOT}/script/fetch_tool.sh"
  WORK="${BATS_TEST_TMPDIR}"
  BIN="${WORK}/bin"
  mkdir -p "${BIN}"
  : >"${WORK}/slept"
  : >"${WORK}/calls"
  printf '1000\n' >"${WORK}/clock"

  fake sleep <<'SH'
printf '%s\n' "$1" >>"${WORK}/slept"
printf '%s\n' "$(($(cat "${WORK}/clock") + $1))" >"${WORK}/clock"
SH
  fake date <<'SH'
cat "${WORK}/clock"
SH
  fake curl <<'SH'
printf '%s\n' "$*" >>"${WORK}/calls"
limit=3600 dest="" answer=""
while (($# > 0)); do
  case "$1" in
    --max-time) limit="$2"; shift 2 ;;
    -o | --output) dest="$2"; shift 2 ;;
    --write-out) answer=1; shift 2 ;;
    *) shift ;;
  esac
done
nth="$(wc -l <"${WORK}/calls")"
code="$(sed -n "$((nth))p" "${WORK}/plan")"
[[ -n "${code}" ]] || code="$(tail -n 1 "${WORK}/plan")"
if [[ "${code}" == 28 ]]; then
  printf '%s\n' "$(($(cat "${WORK}/clock") + limit))" >"${WORK}/clock"
fi
if [[ "${code}" == 0 ]]; then
  printf 'content\n' >"${dest}"
  [[ -z "${answer}" ]] || printf '200 http://127.0.0.1/tool'
else
  [[ -z "${answer}" ]] || printf '618 http://127.0.0.1/tool'
fi
exit "${code}"
SH
}

# fake <名字>：標準輸入是本體。
fake() {
  {
    printf '#!/usr/bin/env bash\nWORK=%q\n' "${WORK}"
    cat
  } >"${BIN}/$1"
  chmod +x "${BIN}/$1"
}

# plan <結束碼>…：假 curl 逐次給的結束碼。
plan() {
  printf '%s\n' "$@" >"${WORK}/plan"
}

# fetch <參數>…：外層的 timeout 是規格自己的保險，腳本沒有上限時由它停掉。
fetch() {
  run env -i PATH="${BIN}:${PATH}" HOME="${WORK}" timeout 15 "${SCRIPT}" "$@"
  printf '結束碼 %s，等待 [%s]，輸出：\n%s\n' "${status}" "$(paste -sd' ' "${WORK}/slept")" "${output}"
}

# 一共要求等了幾秒。
waited() {
  awk '{ sum += $1 } END { print sum + 0 }' "${WORK}/slept"
}

# Dockerfile.test-tools 的指令：拿掉註解行，續行併成一條。
instructions() {
  grep -vE '^[[:space:]]*#' "${REPO_ROOT}/docker/Dockerfile.test-tools" \
    | awk '{ if (sub(/\\[[:space:]]*$/, "")) { printf "%s", $0 } else { print } }'
}

@test "一直失敗：兩次嘗試之間依序等 2、4、8、16 秒（#452）" {
  plan 22

  fetch probe-tool http://127.0.0.1/tool "${WORK}/landed"

  [ "$(paste -sd' ' "${WORK}/slept")" = "2 4 8 16" ]
}

@test "第一次就成功：一次都不等（#452）" {
  plan 0

  fetch probe-tool http://127.0.0.1/tool "${WORK}/landed"

  [ "${status}" -eq 0 ]
  [ ! -s "${WORK}/slept" ]
}

@test "一次呼叫裡等待合計不超過 30 秒，要超過就停下並說明（#452）" {
  # 第一個下載失敗 3 次後成功（等了 2＋4＋8＝14 秒），第二個一直失敗：再等 14 秒之後，下一次的
  # 16 秒會超過。
  plan 22 22 22 0 22

  fetch first http://127.0.0.1/first "${WORK}/first" second http://127.0.0.1/second "${WORK}/second"

  [ "${status}" -ne 0 ]
  [[ "${output}" == *"等待上限 30 秒"* ]]
  [ "$(waited)" -le 30 ]
}

@test "每一次都掛到單次上限：一次呼叫的整體時間不超過 300 秒，並說明（#452）" {
  plan 28

  fetch probe-tool http://127.0.0.1/tool "${WORK}/landed"

  [ "${status}" -ne 0 ]
  [ "$(($(cat "${WORK}/clock") - 1000))" -le 300 ]
  [[ "${output}" == *"整體時間上限 300 秒"* ]]
}

@test "每一次嘗試都給 curl 連線時間的上限（#452）" {
  plan 22

  fetch probe-tool http://127.0.0.1/tool "${WORK}/landed"

  [ "$(grep -c -- '--connect-timeout 10' "${WORK}/calls")" -eq "$(wc -l <"${WORK}/calls")" ]
}

@test "一個工具用完次數仍失敗：後面的工具不下載（#452）" {
  plan 22

  fetch first http://127.0.0.1/first "${WORK}/first" second http://127.0.0.1/second "${WORK}/second"

  [ "${status}" -ne 0 ]
  [ "$(grep -cF -- 'http://127.0.0.1/second' "${WORK}/calls")" -eq 0 ]
}

@test "參數不是三個一組：以 2 結束並印用法（#452）" {
  plan 0

  fetch probe-tool http://127.0.0.1/tool

  [ "${status}" -eq 2 ]
  [[ "${output}" == *"用法："* ]]
}

@test "Dockerfile.test-tools 的四個 GitHub release 下載都經過 fetch_tool.sh，沒有一行直接叫 curl（#452）" {
  [ "$(instructions | grep -oF 'releases/download' | wc -l)" -eq 4 ]
  [ "$(instructions | grep -cE '(^|[^[:alnum:]_-])curl[[:space:]]+[-"h]')" -eq 0 ]
  [ "$(instructions | grep -F 'releases/download' | grep -cvF 'fetch_tool.sh')" -eq 0 ]
}

@test "Dockerfile.test-tools 裡恰好呼叫 fetch_tool.sh 兩次：四個下載的等待合計最多 60 秒（#452）" {
  [ "$(instructions | grep '^RUN' | grep -oF 'fetch_tool.sh' | wc -l)" -eq 2 ]
}

@test "Dockerfile.test-tools 的下載先落地再處理：沒有管線接 tar（#452）" {
  [ "$(instructions | grep -cE '\|[[:space:]]*tar[[:space:]]')" -eq 0 ]
}
