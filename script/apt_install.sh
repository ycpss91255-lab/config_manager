#!/usr/bin/env bash
#
# 建測試工具映像（docker/Dockerfile.test-tools）時，裝 apt 套件（#500）。
#
# 先用鏡像主機（Dockerfile 的 APT_MIRROR）裝；apt-get update 或 apt-get install 任一步失敗，就把 sources
# 檔裡的鏡像主機換回官方的 deb.debian.org，重跑 update 與 install。走到備援時印出哪一個來源、哪一步、
# 結束碼，以及換到哪裡；兩個來源都裝不起來就大聲停下，不跳過套件（不變式 2）。
#
# ## 為什麼是換來源，不是重試
#
# 2026-12-05 鏡像站連不上時，apt 自己的重試（每個檔再試 3 次）都失敗了；同一個 apt 行程裡連線失敗過的
# 位址之後不再連（apt 的 methods/connect.cc，讀碼推論），調高重試救不了。維護者在 #500 選了備援來源。
#
# ## 每一次呼叫都先用鏡像主機
#
# Dockerfile 的兩層 apt 各呼叫一次，第二層不沿用第一層換過的來源：一開始就把 sources 換成鏡像主機。
# 沿用的話，結果會存在映像的層裡；那一層取自快取時，第二層怎麼裝由別次建置遇到的那次斷線決定。
#
# ## 鏡像主機就是 deb.debian.org 時
#
# 失敗了不再試同一台——那是重試，不是換來源。
#
# ## 改寫 sources
#
# 只換 URI 裡「://<主機>/」整段，不換主機名的一部分：鏡像主機名裡可能含有 deb.debian.org（例如它的
# 別名 cdn-fastly.deb.debian.org），用子字串取代的話，第二層再指向一次會把第一層寫進去的
# cdn-fastly.deb.debian.org 換成 cdn-fastly.cdn-fastly.deb.debian.org。用 bash 的字串取代，不用 sed -i
# （script/lint_portability.sh 擋不帶備份字尾的 -i）。
set -euo pipefail

readonly UPSTREAM="deb.debian.org"   # 備援來源：Debian 官方的主機

SOURCES=""   # 要改寫的 sources 檔
FAILURE=""   # 上一次為什麼裝不起來：「apt-get <步驟> 以 <碼> 結束」

usage() {
  cat <<USAGE
用法：script/apt_install.sh <sources 檔> <鏡像主機> <套件>...

把 <sources 檔> 裡的 ${UPSTREAM} 換成 <鏡像主機>，apt-get update 之後裝這些套件。
任一步失敗，就把來源換回 ${UPSTREAM}，重跑 update 與 install（鏡像主機就是 ${UPSTREAM} 時不再試）。

  exit 0  裝起來了
  exit 1  裝不起來
  exit 2  參數不夠
USAGE
}

# point_to <原本的主機> <換成的主機>：把 sources 檔 URI 裡的主機換掉（只換「://<主機>/」整段）。
point_to() {
  local content=""
  content="$(<"${SOURCES}")"
  printf '%s\n' "${content//"://$1/"/"://$2/"}" >"${SOURCES}"
}

# try_install <套件>...：update 之後 install。失敗時把原因寫進 FAILURE，回 1。
try_install() {
  local code=0
  apt-get update || code=$?
  if ((code != 0)); then
    FAILURE="apt-get update 以 ${code} 結束"
    return 1
  fi
  apt-get install -y --no-install-recommends "$@" || code=$?
  if ((code != 0)); then
    FAILURE="apt-get install 以 ${code} 結束"
    return 1
  fi
}

# give_up <為什麼停下>
give_up() {
  printf 'apt_install: %s；到此停下，不跳過套件（sources 檔 %s）\n' "$1" "${SOURCES}" >&2
  printf 'apt_install: 下一步：看上面 apt-get 印的 Err 與 E: 行；連不上 %s 的網路（本專案的開發環境就是）設 CM_APT_MIRROR，換一個連得上、同時有 /debian 與 /debian-security 的鏡像\n' "${UPSTREAM}" >&2
  exit 1
}

main() {
  case "${1:-}" in -h | --help)
    usage
    return 0
    ;;
  esac
  if (($# < 3)); then
    usage >&2
    return 2
  fi
  SOURCES="$1"
  local mirror="$2" first=""
  shift 2

  point_to "${UPSTREAM}" "${mirror}"
  if try_install "$@"; then return 0; fi

  first="${FAILURE}"
  if [[ "${mirror}" == "${UPSTREAM}" ]]; then
    give_up "從 ${mirror} 裝不起來：${first}；APT_MIRROR 就是備援的 ${UPSTREAM}，沒有別的來源可換"
  fi
  printf 'apt_install: 從 %s 裝不起來：%s；換成 %s，重跑 apt-get update 與 apt-get install\n' \
    "${mirror}" "${first}" "${UPSTREAM}"
  point_to "${mirror}" "${UPSTREAM}"
  if try_install "$@"; then
    printf 'apt_install: 換成 %s 之後裝起來了\n' "${UPSTREAM}"
    return 0
  fi
  give_up "兩個來源都裝不起來：${mirror} 的 ${first}，${UPSTREAM} 的 ${FAILURE}"
}

main "$@"
