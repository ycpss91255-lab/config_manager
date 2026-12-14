#!/usr/bin/env bash
#
# 同一個 docker daemon 上同時起兩份服務實測（#390，T25／T26）。
#
# compose_smoke.sh 與 backup_drill.sh 起的服務聽固定的主機埠（127.0.0.1:8080／8081，compose_smoke 的
# 對照服務另聽 18099）。GitHub-hosted runner 一個 job 一台 VM，這些埠不會被搶；self-hosted runner 這類
# 多個 job 共用一個 daemon 的情況會。這支把那個情況在一台 runner 上做出來：給的每一支腳本**同時**起，
# 各用自己的擁有者鍵（<本 job 的鍵>_<n>，名稱與清理照 #356 分開），全部結束後逐支印出輸出與結束碼。
#
# 通過要兩件事都成立：
#   1. 每一支都以 0 結束——沒有一份因為另一份占著埠而失敗，或量到另一份的服務；
#   2. 至少一支印過「等待埠鎖」（script/ci_port_lock.sh）——它們真的在同一時間搶過。沒搶到就說不出
#      第 1 件是靠鎖成立的，還是剛好錯開，所以判失敗，不讓這一關空轉通過。
#
# 只在 CI 的 Linux runner 上執行（shared-daemon job），要 docker daemon。
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
readonly REPO_ROOT
readonly WAITED="等待埠鎖"

usage() {
  cat <<'USAGE'
用法：script/ci_shared_daemon.sh <腳本> <腳本>…

在同一個 docker daemon 上同時執行給的每一支腳本（至少兩支），第 n 支的 CM_CI_KEY 是
<CM_CI_KEY>_<n>。全部結束後逐支印出輸出與結束碼。

每一支都以 0 結束，而且至少一支印過「等待埠鎖」，才以 0 結束；否則以 1 結束並指名是哪一件。
少於兩支、或沒有 CM_CI_KEY（script/ci_key.sh --github-env 寫的）時以 2 結束。
USAGE
}

refuse() {
  printf 'ci_shared_daemon: %s。下一步：%s\n' "$1" "$2" >&2
  exit 2
}

main() {
  if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    usage
    return 0
  fi
  (($# >= 2)) || refuse "只給了 $# 支腳本，同時起兩份至少要兩支" "照 --help 給兩支以上的腳本"
  [[ -n "${CM_CI_KEY:-}" ]] \
    || refuse "CM_CI_KEY 沒有值，分不開各支的擁有者" "先跑 script/ci_key.sh --github-env"
  cd "${REPO_ROOT}"

  local work
  work="$(mktemp -d)"
  # shellcheck disable=SC2064 # 路徑在這裡就定下來
  trap "rm -rf '${work}'" EXIT

  local -a pids=() keys=()
  local n=0 script
  for script in "$@"; do
    n=$((n + 1))
    keys+=("${CM_CI_KEY}_${n}")
    CM_CI_KEY="${CM_CI_KEY}_${n}" "${script}" >"${work}/${n}.log" 2>&1 &
    pids+=("$!")
    printf 'ci_shared_daemon: 第 %d 支 %s 起了（擁有者 %s）\n' "${n}" "${script}" "${keys[-1]}"
  done

  local -a codes=()
  local i code
  for i in "${!pids[@]}"; do
    code=0
    wait "${pids[${i}]}" || code=$?
    codes+=("${code}")
  done

  local failed="" waited=0
  for i in "${!pids[@]}"; do
    n=$((i + 1))
    printf 'ci_shared_daemon: ── 第 %d 支 %s（擁有者 %s）結束碼 %d ──\n' "${n}" "${!n}" "${keys[${i}]}" "${codes[${i}]}"
    cat "${work}/${n}.log"
    ((codes[i] == 0)) || failed+="第 ${n} 支 ${!n}（結束碼 ${codes[${i}]}）"
    if grep -q "${WAITED}" "${work}/${n}.log"; then
      waited=1
    fi
  done

  if [[ -n "${failed}" ]]; then
    printf 'ci_shared_daemon: 失敗：同一個 daemon 上同時起的腳本裡，%s 沒有以 0 結束。下一步：看上面那一支的輸出，「失敗」那一行說的是哪一步\n' "${failed}" >&2
    return 1
  fi
  if ((!waited)); then
    printf 'ci_shared_daemon: 失敗：沒有任何一支印過「%s」，說不出它們有沒有真的同時搶過埠。下一步：確認兩支腳本都經 script/ci_port_lock.sh 拿鎖\n' "${WAITED}" >&2
    return 1
  fi
  printf 'ci_shared_daemon: 通過：%d 支同時起、都以 0 結束，而且有一支等過埠鎖\n' "${#pids[@]}"
}

main "$@"
