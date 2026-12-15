#!/usr/bin/env bash
#
# 同一個 docker daemon 上一次只讓一份服務實測占用主機埠（#390）。
#
# compose_smoke.sh 與 backup_drill.sh 起的服務聽固定的主機埠：127.0.0.1:8080／8081（compose.yaml 的
# host 網路，bridge 疊加檔也對應到這兩個），compose_smoke 的對照服務另聽 18099。名稱與資源已經照
# 擁有者鍵分開（#356），埠分不開：同一個 daemon 上同時跑兩份，後起的後端綁不到 8080，而等它的
# 請求會被**另一份**的後端回答。所以排隊——兩支腳本在起任何服務之前先拿這把鎖，結束時放掉。
#
# **鎖是 daemon 上一個固定名稱、不啟動的容器**（cm_ports_lock），帶 cm.ci.owner=<擁有者>。容器名在
# 一個 daemon 裡唯一、由 daemon 原子地判定，所以同一個 daemon 的所有用戶端——同一台機器上的幾個
# runner、DOCKER_HOST 指到同一個遠端 daemon 的幾台機器——看到的是同一把。主機上的檔案鎖做不到後者。
# 為什麼不是每個 job 自己的網路命名空間：host 網路就是 daemon 主機的命名空間，要分開只能在 CI 把
# host 換掉，那就不再量部署預設的網路（#390 的方案紀錄）。
#
# **它擋不住的：**持有者被 SIGKILL 或機器當掉，鎖留著，後到的等滿上限後失敗並指名持有者，要人確認
# 那個 job 已經結束再移除；`docker container prune` 會收掉沒啟動的鎖容器；不經這把鎖、自己占著
# 8080 的東西（例如真的部署）仍由兩支腳本「埠被占用就停下」那道擋，不是等。
set -euo pipefail

readonly NAME="cm_ports_lock"
readonly WAIT="${CM_PORT_LOCK_WAIT:-1200}"
readonly POLL="${CM_PORT_LOCK_POLL:-2}"

usage() {
  cat <<'USAGE'
用法：script/ci_port_lock.sh acquire <擁有者> <映像>
      script/ci_port_lock.sh release <擁有者>

  acquire  在 docker daemon 上建立不啟動的容器 cm_ports_lock（以 <映像> 建立，帶 cm.ci.owner=<擁有者>）。
           名稱被別人占著就印「等待埠鎖」與持有者，每 CM_PORT_LOCK_POLL 秒（預設 2）再試，
           等到 CM_PORT_LOCK_WAIT 秒（預設 1200）為止；等滿以 1 結束並指名持有者。鎖已經是自己的就當拿到。
           docker 回的不是名稱衝突（daemon 連不到、映像不存在）時不等，立刻以 1 結束。
  release  鎖是自己的才移除；是別人的不動、以 0 結束；沒有鎖也以 0 結束。

<擁有者> 與 script/ci_owner.sh 的鍵同一種格式（小寫英數字開頭，只含小寫英數字、-、_），不符以 2 結束。
USAGE
}

refuse() {
  printf 'ci_port_lock: %s。下一步：%s\n' "$1" "$2" >&2
  exit 2
}

fail() {
  printf 'ci_port_lock: 失敗：%s。下一步：%s\n' "$1" "$2" >&2
  exit 1
}

# holder —— 印出「擁有者 建立時間」；沒有鎖時什麼都不印、以 1 結束。
holder() {
  docker container inspect --format '{{index .Config.Labels "cm.ci.owner"}} {{.Created}}' "${NAME}" 2>/dev/null
}

acquire() {
  local owner="$1" image="$2" deadline error now held announced=""
  deadline=$(($(date +%s) + WAIT))
  while true; do
    if error="$(docker container create --name "${NAME}" --label "cm.ci.owner=${owner}" "${image}" true 2>&1 >/dev/null)"; then
      printf 'ci_port_lock: 拿到埠鎖（擁有者 %s）\n' "${owner}"
      return 0
    fi
    [[ "${error}" == *"Conflict"* || "${error}" == *"is already in use"* ]] \
      || fail "建立 ${NAME} 時 docker 回的不是名稱衝突：${error}" "先處理 docker 印出的原因（daemon 連不連得到、映像 ${image} 在不在）"
    held="$(holder || true)"
    if [[ "${held%% *}" == "${owner}" ]]; then
      printf 'ci_port_lock: 埠鎖已經是自己的（擁有者 %s）\n' "${owner}"
      return 0
    fi
    now="$(date +%s)"
    if ((now >= deadline)); then
      fail "等了 ${WAIT} 秒，埠鎖仍由 ${held%% *}（建立於 ${held#* }）持有" \
        "確認擁有者 ${held%% *} 的那個 job 已經結束，再執行 docker container rm ${NAME}"
    fi
    if [[ "${announced}" != "${held%% *}" ]]; then
      printf 'ci_port_lock: 等待埠鎖，持有者是 %s\n' "${held%% *}"
      announced="${held%% *}"
    fi
    sleep "${POLL}"
  done
}

release() {
  local owner="$1" held
  held="$(holder)" || return 0
  if [[ "${held%% *}" != "${owner}" ]]; then
    printf 'ci_port_lock: 埠鎖由 %s 持有，不是 %s，不動它\n' "${held%% *}" "${owner}"
    return 0
  fi
  docker container rm --force "${NAME}" >/dev/null
  printf 'ci_port_lock: 放掉埠鎖（擁有者 %s）\n' "${owner}"
}

main() {
  local command="${1:-}"
  case "${command}" in
    -h | --help)
      usage
      return 0
      ;;
    acquire) (($# == 3)) || refuse "acquire 要兩個參數：<擁有者> <映像>" "照 script/ci_port_lock.sh --help 呼叫" ;;
    release) (($# == 2)) || refuse "release 要一個參數：<擁有者>" "照 script/ci_port_lock.sh --help 呼叫" ;;
    *) refuse "不認得的子指令「${command}」" "用 acquire 或 release，見 --help" ;;
  esac
  [[ "$2" =~ ^[a-z0-9][a-z0-9_-]*$ ]] \
    || refuse "擁有者「$2」不是 script/ci_owner.sh 那種鍵（小寫英數字、-、_）" "用 CM_CI_KEY 的值，本機用 local-<pid>"
  "${command}" "${@:2}"
}

main "$@"
