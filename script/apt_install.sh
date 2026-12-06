#!/usr/bin/env bash
#
# 建測試工具映像（docker/Dockerfile.test-tools）時，裝 apt 套件（#500）。
#
# 現在的行為和 Dockerfile 原本寫的一樣：把 sources 檔裡的 deb.debian.org 換成鏡像主機，apt-get update
# 之後 apt-get install；失敗就停，不換來源。
set -euo pipefail

usage() {
  cat <<'USAGE'
用法：script/apt_install.sh <sources 檔> <鏡像主機> <套件>...

把 <sources 檔> 裡的 deb.debian.org 換成 <鏡像主機>，apt-get update 之後裝這些套件。

  exit 0  裝起來了
  exit 2  參數不夠
  其他    裝不起來
USAGE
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
  local sources="$1" mirror="$2" content=""
  shift 2
  content="$(<"${sources}")"
  printf '%s\n' "${content//deb.debian.org/"${mirror}"}" >"${sources}"
  apt-get update
  apt-get install -y --no-install-recommends "$@"
}

main "$@"
