#!/usr/bin/env bash
#
# 建測試工具映像（docker/Dockerfile.test-tools）時，下載 GitHub release 上的工具（#452）。
#
# 現在的行為和 Dockerfile 原本寫的一樣：每個檔下載一次，失敗就停，不重試。
set -euo pipefail

usage() {
  cat <<'USAGE'
用法：script/fetch_tool.sh <工具> <網址> <落地路徑> [<工具> <網址> <落地路徑>]...

依序把每個網址下載成它的落地路徑。有一個失敗就停，後面的不下載。

  exit 0  全部下載完成
  exit 2  參數不是三個一組
  其他    下載失敗
USAGE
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
  while (($# > 0)); do
    curl -fsSL -o "$3" "$2"
    shift 3
  done
}

main "$@"
