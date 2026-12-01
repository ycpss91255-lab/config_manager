#!/usr/bin/env bash
#
# 建測試工具映像（docker/Dockerfile.test-tools）時，下載 GitHub release 上的工具（#452）。
#
# 任何一個下載失敗，映像就建不起來，那個 job 一條檢查都沒跑到。所以失敗就自己重試，而且每一次
# 失敗都說得出是哪一個工具、哪一個網址、第幾次、錯誤碼；次數、等待與時間都有上限，用完仍失敗就
# 大聲停下——不跳過、不改用別的版本或別的鏡像（不變式 2）。
#
# ## 為什麼不用 curl 的 --retry
#
# 它只重試一組固定的錯誤，而 2026-12-01 遇到的 HTTP 618 不在裡面；它也不說這是第幾次。這裡任何
# 失敗都重試，不維護「哪些碼值得重試」的清單，代價是 404 這種不會自己好的失敗也要等滿間隔。
#
# ## 上限
#
# 等待與整體時間的上限是**一次呼叫**的，不是一個下載的。Dockerfile 在兩個 RUN 各呼叫一次，所以四個
# 下載的等待合計最多 60 秒。30 秒是一個下載試滿五次要等的秒數（2＋4＋8＋16）；兩個 RUN 之間不共用：
# 要共用就得把等掉的秒數留在映像的層裡，那一層取自快取時，讀到的是別次建置的數字。
# 下一次等待會超過上限就停下並說明，不縮短間隔。
#
# ## 印什麼、不印什麼
#
# GitHub 會把 release 的網址重新導向到另一台主機、查詢字串帶簽章的網址。重新導向之後只印主機名，
# 查詢字串一律不印；curl 自己的錯誤文字也不轉印，因為無法保證它每一種訊息都不含網址。
#
# 時間與等待用 PATH 上的 date 與 sleep，不用 bash 內建的 SECONDS：規格要換得掉它們，才不必為了
# 測試開一個可以調上限的開關（T19）。
set -euo pipefail

readonly -a DELAYS=(2 4 8 16)                  # 第 n 次失敗之後等幾秒
readonly MAX_ATTEMPTS=$((${#DELAYS[@]} + 1))   # 每個下載最多試幾次
readonly WAIT_LIMIT=30                         # 一次呼叫合計最多等幾秒
readonly TOTAL_LIMIT=300                       # 一次呼叫的整體時間（秒）
readonly CONNECT_LIMIT=10                      # 一次嘗試的連線時間（秒）
readonly ATTEMPT_LIMIT=120                     # 一次嘗試的時間，含重新導向與傳輸（秒）

STARTED=0    # 這一次呼叫開始的時刻
WAITED=0     # 這一次呼叫已經等了幾秒
HEADERS=""   # 回應標頭的暫存檔
FAILURE=""   # 上一次嘗試為什麼失敗

usage() {
  cat <<USAGE
用法：script/fetch_tool.sh <工具> <網址> <落地路徑> [<工具> <網址> <落地路徑>]...

依序把每個網址下載成它的落地路徑。失敗就重試，用完仍失敗就停，後面的不下載。

  每個下載最多試 ${MAX_ATTEMPTS} 次，間隔 ${DELAYS[*]} 秒
  一次呼叫合計最多等 ${WAIT_LIMIT} 秒、整體最多 ${TOTAL_LIMIT} 秒
  一次嘗試最多 ${ATTEMPT_LIMIT} 秒，其中連線最多 ${CONNECT_LIMIT} 秒

  exit 0  全部下載完成
  exit 1  有一個下載失敗
  exit 2  參數不是三個一組
USAGE
}

# 這一次呼叫的整體時間還剩幾秒。
remaining() {
  printf '%d' "$((STARTED + TOTAL_LIMIT - $(date +%s)))"
}

# 一個網址的主機名：去掉協定、路徑與查詢字串、帳號、埠。
host_of() {
  local rest="${1#*://}"
  rest="${rest%%[/?#]*}"
  rest="${rest##*@}"
  printf '%s' "${rest%:*}"
}

# 最後一個狀態列在狀態碼後面的文字；沒有（HTTP/2）就是空的。只留看得見的字元，最多 80 個。
status_text() {
  local line last=""
  while IFS= read -r line; do
    if [[ "${line}" == HTTP/* ]]; then last="${line}"; fi
  done <"${HEADERS}"
  last="${last//[^[:print:]]/}"
  last="${last#* }"
  if [[ "${last%% *}" != "$1" || "${last}" != *' '* ]]; then return 0; fi
  last="${last#* }"
  printf '%s' "${last:0:80}"
}

# try_once <網址> <落地路徑> <這一次最多幾秒>。失敗時把原因寫進 FAILURE，回 1。
try_once() {
  local url="$1" dest="$2" limit="$3"
  local code=0 told="" http="" final="" text=""
  : >"${HEADERS}"
  told="$(curl --fail --silent --location \
    --connect-timeout "${CONNECT_LIMIT}" --max-time "${limit}" \
    --dump-header "${HEADERS}" --output "${dest}" \
    --write-out '%{http_code} %{url_effective}' "${url}")" || code=$?
  if ((code == 0)); then return 0; fi

  http="${told%% *}"
  final="${told#* }"
  FAILURE="${url%%[?#]*}"
  if [[ -n "${final}" && "${final%%[?#]*}" != "${url%%[?#]*}" ]]; then
    FAILURE+="，重新導向到 $(host_of "${final}")"
  fi
  if [[ "${http}" =~ ^[1-9][0-9][0-9]$ ]]; then
    text="$(status_text "${http}")"
    FAILURE+="，HTTP ${http}${text:+ ${text}}"
  else
    FAILURE+="，沒有 HTTP 回應"
  fi
  FAILURE+="，curl 結束碼 ${code}"
  return 1
}

# give_up <工具> <為什麼不再試>
give_up() {
  printf 'fetch_tool: %s 下載失敗，%s；到此停下，不跳過也不改用別的版本\n' "$1" "$2" >&2
  printf 'fetch_tool: 下一步：看上面每一次的狀態碼與結束碼，核對 docker/Dockerfile.test-tools 裡這個工具的版本與網址、以及 https://www.githubstatus.com/\n' >&2
  exit 1
}

# fetch <工具> <網址> <落地路徑>
fetch() {
  local tool="$1" url="$2" dest="$3"
  local attempt=1 left=0 delay=0 stop=""
  while true; do
    left="$(remaining)"
    if ((left <= 0)); then
      give_up "${tool}" "這一次呼叫已經用完整體時間上限 ${TOTAL_LIMIT} 秒"
    fi
    if try_once "${url}" "${dest}" "$((left < ATTEMPT_LIMIT ? left : ATTEMPT_LIMIT))"; then
      if ((attempt > 1)); then
        printf 'fetch_tool: %s 第 %d 次下載成功\n' "${tool}" "${attempt}"
      fi
      return 0
    fi

    stop=""
    if ((attempt == MAX_ATTEMPTS)); then
      stop="試了 ${attempt} 次都沒有成功"
    else
      delay="${DELAYS[attempt - 1]}"
      if ((WAITED + delay > WAIT_LIMIT)); then
        stop="已經等了 ${WAITED} 秒，再等 ${delay} 秒會超過一次呼叫的等待上限 ${WAIT_LIMIT} 秒"
      elif (($(remaining) <= delay)); then
        stop="再等 ${delay} 秒會超過一次呼叫的整體時間上限 ${TOTAL_LIMIT} 秒"
      fi
    fi
    if [[ -n "${stop}" ]]; then
      printf 'fetch_tool: %s 第 %d 次下載失敗（最多 %d 次）：%s\n' \
        "${tool}" "${attempt}" "${MAX_ATTEMPTS}" "${FAILURE}"
      give_up "${tool}" "${stop}"
    fi
    printf 'fetch_tool: %s 第 %d 次下載失敗（最多 %d 次）：%s；%d 秒後再試\n' \
      "${tool}" "${attempt}" "${MAX_ATTEMPTS}" "${FAILURE}" "${delay}"
    sleep "${delay}"
    WAITED=$((WAITED + delay))
    attempt=$((attempt + 1))
  done
}

main() {
  case "${1:-}" in -h | --help)
    usage
    return 0
    ;;
  esac
  if (($# == 0 || $# % 3 != 0)); then
    usage >&2
    return 2
  fi
  HEADERS="$(mktemp)"
  trap 'rm -f -- "${HEADERS}"' EXIT
  STARTED="$(date +%s)"
  while (($# > 0)); do
    fetch "$1" "$2" "$3"
    shift 3
  done
}

main "$@"
