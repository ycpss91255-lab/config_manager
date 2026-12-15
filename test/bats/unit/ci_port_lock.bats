#!/usr/bin/env bats
#
# script/ci_port_lock.sh —— 同一個 docker daemon 上一次只讓一份服務實測占用主機埠（#390）。
#
# compose_smoke.sh 與 backup_drill.sh 起的服務聽固定的主機埠。同一個 daemon 上同時跑兩份時，
# 後到的那一份先拿這把鎖：鎖是 daemon 上一個固定名稱的容器，名稱由 daemon 原子地判定，所以
# 同一個 daemon 的所有用戶端看到的是同一把。
#
# 觀察位置是腳本對 docker 發的呼叫與它的結束碼、訊息：規格跑在工具映像裡，那裡沒有 docker
# daemon。真的 daemon 上「同時起兩份」由 CI 的 shared-daemon job 量（script/ci_shared_daemon.sh）。
#
# 假 docker 以 printf 寫出，不用 heredoc：bats 的前處理是逐行的（同 test/bats/unit/test.bats）。
# 它把鎖記成狀態目錄裡的一個檔，內容是擁有者；`container inspect` 不論格式都印「擁有者 建立時間」。

setup() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"
  LOCK="${REPO_ROOT}/script/ci_port_lock.sh"
  WORK="$(mktemp -d)"
  BIN="${WORK}/bin"
  STATE="${WORK}/state"
  mkdir -p "${BIN}" "${STATE}"
  fake_docker
}

teardown() {
  rm -rf "${WORK}"
}

fake_docker() {
  printf '%s\n' \
    '#!/usr/bin/env bash' \
    'printf "%s\n" "$*" >>"${FAKE_STATE}/argv"' \
    'lock="${FAKE_STATE}/lock"' \
    'case "$1 $2" in' \
    '  "container create")' \
    '    if [[ -e "${FAKE_STATE}/broken" ]]; then' \
    '      echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?" >&2' \
    '      exit 1' \
    '    fi' \
    '    if [[ -e "${FAKE_STATE}/release-after" ]]; then' \
    '      left="$(cat "${FAKE_STATE}/release-after")"' \
    '      if (( left <= 0 )); then rm -f "${lock}" "${FAKE_STATE}/release-after"; else echo "$((left - 1))" >"${FAKE_STATE}/release-after"; fi' \
    '    fi' \
    '    if [[ -e "${lock}" ]]; then' \
    '      echo "Error response from daemon: Conflict. The container name \"/cm_ports_lock\" is already in use by container \"0123abcd\". You have to remove (or rename) that container to be able to reuse that name." >&2' \
    '      exit 1' \
    '    fi' \
    '    owner=""' \
    '    for arg in "$@"; do [[ "${arg}" == cm.ci.owner=* ]] && owner="${arg#cm.ci.owner=}"; done' \
    '    printf "%s\n" "${owner}" >"${lock}"' \
    '    echo 0123abcd' \
    '    exit 0' \
    '    ;;' \
    '  "container inspect")' \
    '    if [[ ! -e "${lock}" ]]; then echo "Error: No such container: cm_ports_lock" >&2; exit 1; fi' \
    '    printf "%s 2026-12-14T00:00:00Z\n" "$(cat "${lock}")"' \
    '    exit 0' \
    '    ;;' \
    '  "container rm")' \
    '    rm -f "${lock}"' \
    '    exit 0' \
    '    ;;' \
    '  "run "*)' \
    '    exit 1' \
    '    ;;' \
    'esac' \
    'exit 0' >"${BIN}/docker"
  chmod +x "${BIN}/docker"
}

# 假 curl：記進同一份呼叫紀錄，然後以 0 結束——在呼叫端看來「那個埠有東西在聽」，所以它量完埠就停下，
# 不會起任何服務。
fake_curl() {
  printf '%s\n' \
    '#!/usr/bin/env bash' \
    'printf "curl %s\n" "$*" >>"${FAKE_STATE}/argv"' \
    'exit 0' >"${BIN}/curl"
  chmod +x "${BIN}/curl"
}

# 呼叫紀錄裡第一次建鎖在第一次量埠之前。量埠在拿鎖之前，等於排隊之前就先撞上另一份正在用的埠；
# 這個先後在真的 daemon 上只是時序，碰巧才看得出來，所以在這裡確定地量。
lock_before_ports() {
  local create curl
  create="$(grep -n -m1 '^container create --name cm_ports_lock' "${STATE}/argv" | cut -d: -f1)"
  curl="$(grep -n -m1 '^curl ' "${STATE}/argv" | cut -d: -f1)"
  [ -n "${create}" ] && [ -n "${curl}" ] && [ "${create}" -lt "${curl}" ]
}

# 以受控環境呼叫：假 docker 在 PATH 最前面，等待與輪詢的秒數縮短。VAR=VAL 可接在前面覆寫。
lock() {
  run env -i PATH="${BIN}:${PATH}" FAKE_STATE="${STATE}" CM_PORT_LOCK_WAIT=1 CM_PORT_LOCK_POLL=0.1 "$@"
}

held_by() {
  printf '%s\n' "$1" >"${STATE}/lock"
}

@test "沒有人持有時 acquire 以 0 結束" {
  lock "${LOCK}" acquire cm-1-1-mine config_manager:runtime-cm-1-1-mine

  [ "${status}" -eq 0 ]
}

@test "acquire 拿到的鎖的擁有者是自己的鍵" {
  lock "${LOCK}" acquire cm-1-1-mine config_manager:runtime-cm-1-1-mine

  [ "$(cat "${STATE}/lock")" = "cm-1-1-mine" ]
}

@test "別人持有、等待中對方釋放時，acquire 印出等待埠鎖與持有者之後拿到鎖" {
  held_by cm-1-1-other
  printf '2\n' >"${STATE}/release-after"

  # 上限放寬到 10 秒：腳本以整秒算期限，上限 1 秒時，起點剛好落在一秒的尾端就等不到對方放鎖。
  lock CM_PORT_LOCK_WAIT=10 "${LOCK}" acquire cm-1-1-mine config_manager:runtime-cm-1-1-mine

  [ "${status}" -eq 0 ]
  [[ "${output}" == *"等待埠鎖"*"cm-1-1-other"* ]]
  [ "$(cat "${STATE}/lock")" = "cm-1-1-mine" ]
}

@test "別人一直持有時，acquire 等滿上限後以 1 結束並指名持有者與下一步" {
  held_by cm-1-1-other

  lock "${LOCK}" acquire cm-1-1-mine config_manager:runtime-cm-1-1-mine

  [ "${status}" -eq 1 ]
  [[ "${output}" == *"cm-1-1-other"*"下一步"*"docker container rm cm_ports_lock"* ]]
}

@test "等滿上限而失敗時，別人的鎖仍在" {
  held_by cm-1-1-other

  lock "${LOCK}" acquire cm-1-1-mine config_manager:runtime-cm-1-1-mine

  [ "$(cat "${STATE}/lock")" = "cm-1-1-other" ]
}

@test "docker 回的不是名稱衝突時 acquire 立刻以 1 結束，只建一次" {
  touch "${STATE}/broken"

  lock "${LOCK}" acquire cm-1-1-mine config_manager:runtime-cm-1-1-mine

  [ "${status}" -eq 1 ]
  [ "$(grep -c '^container create' "${STATE}/argv")" -eq 1 ]
}

@test "鎖已經是自己的時 acquire 以 0 結束" {
  held_by cm-1-1-mine

  lock "${LOCK}" acquire cm-1-1-mine config_manager:runtime-cm-1-1-mine

  [ "${status}" -eq 0 ]
  [ "$(cat "${STATE}/lock")" = "cm-1-1-mine" ]
}

@test "release 移除自己的鎖" {
  held_by cm-1-1-mine

  lock "${LOCK}" release cm-1-1-mine

  [ "${status}" -eq 0 ]
  [ ! -e "${STATE}/lock" ]
}

@test "release 不動別人的鎖，並以 0 結束" {
  held_by cm-1-1-other

  lock "${LOCK}" release cm-1-1-mine

  [ "${status}" -eq 0 ]
  [ "$(cat "${STATE}/lock")" = "cm-1-1-other" ]
}

@test "沒有鎖時 release 以 0 結束" {
  lock "${LOCK}" release cm-1-1-mine

  [ "${status}" -eq 0 ]
}

@test "擁有者格式不符時以 2 結束並指名它，不呼叫 docker" {
  lock "${LOCK}" acquire "Bad Key" config_manager:runtime

  [ "${status}" -eq 2 ]
  [[ "${output}" == *"Bad Key"* ]]
  [ ! -e "${STATE}/argv" ]
}

# 兩支呼叫端（#390）：起服務之前先拿埠鎖、再量埠。假 docker 讓建映像成功、映像裡 import 不到測試工具；
# 假 curl 讓量埠看到「有人在聽」，所以它們在量埠那一步就停下。觀察的是呼叫的先後，不是結束碼。
@test "compose_smoke.sh 先拿埠鎖，之後才量埠" {
  fake_curl

  run env -i PATH="${BIN}:${PATH}" FAKE_STATE="${STATE}" CM_PORT_LOCK_WAIT=1 CM_PORT_LOCK_POLL=0.1 \
    "${REPO_ROOT}/script/compose_smoke.sh"

  lock_before_ports
}

@test "backup_drill.sh 先拿埠鎖，之後才量埠" {
  fake_curl

  run env -i PATH="${BIN}:${PATH}" FAKE_STATE="${STATE}" CM_PORT_LOCK_WAIT=1 CM_PORT_LOCK_POLL=0.1 \
    "${REPO_ROOT}/script/backup_drill.sh"

  lock_before_ports
}
