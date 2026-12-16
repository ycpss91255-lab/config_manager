#!/usr/bin/env bats
#
# script/up.sh —— `just docker up`：一個指令完成設定、建置與啟動（T19、#562）。
#
# 被觀察的是命令列：結束碼、訊息、它寫出的 `.env`、建出的資料夾，以及它往下呼叫建置與啟動的順序
# 與當下的 COMPOSE_FILE。
#
# 隔離方式（#562 本文寫「PATH 上的假 docker 記錄參數」；這裡把同一手法用在下一層）：
#   - 規格在一份複製出來的 repo 上跑，不碰開發用簽出的 `.env`。複本裡的 script/build.sh、script/run.sh
#     換成替身：各記一行「名稱 COMPOSE_FILE=…」到 ${CALLS}，FAKE_BUILD_FAIL 非空時建置失敗。
#     建置與啟動本身各有自己的規格（T25 等），這裡只看 up.sh 的順序與傳下去的值。
#   - PATH 上的 docker：`info`、`compose version` 由替身回（FAKE_DOCKER_INFO＝down／perm 模擬問不到
#     daemon 與權限不足，FAKE_NO_COMPOSE 非空模擬沒有 docker compose）；`compose config` 以外的
#     compose 子命令不該被呼叫，記下來以便發現；`compose config` 轉給工具映像裡真的 docker-compose
#     （同 hooks_pre_run.bats），讀 `.env` 的規則因此是 compose 自己的。
#   - HOME 指到暫存目錄。

setup() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"
  WORK="$(cd -- "$(mktemp -d)" && pwd -P)"
  CHECKOUT="${WORK}/repo"
  mkdir -p "${CHECKOUT}/script" "${WORK}/bin" "${WORK}/home"
  local file
  for file in compose.yaml compose.bridge.yaml compose.dev.yaml Dockerfile; do
    cp "${REPO_ROOT}/${file}" "${CHECKOUT}/${file}"
  done
  # up.sh 還不存在時（TDD red）不在這裡失敗：規格本身去執行它，紅在斷言。
  if [[ -f "${REPO_ROOT}/script/up.sh" ]]; then
    cp "${REPO_ROOT}/script/up.sh" "${CHECKOUT}/script/up.sh"
  fi
  UP="${CHECKOUT}/script/up.sh"

  CALLS="${WORK}/calls"
  export CALLS
  : >"${CALLS}"
  local name
  for name in build run; do
    printf '#!/usr/bin/env bash\nprintf "%%s COMPOSE_FILE=%%s\\n" %s "${COMPOSE_FILE:-}" >>"${CALLS}"\n' "${name}" \
      >"${CHECKOUT}/script/${name}.sh"
    chmod +x "${CHECKOUT}/script/${name}.sh"
  done
  printf '[[ -z "${FAKE_BUILD_FAIL:-}" ]] || exit 3\n' >>"${CHECKOUT}/script/build.sh"

  cat >"${WORK}/bin/docker" <<'STUB'
#!/usr/bin/env bash
case "$1" in
  info)
    case "${FAKE_DOCKER_INFO:-ok}" in
      down) echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?" >&2; exit 1 ;;
      perm) echo "permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock" >&2; exit 1 ;;
      *) echo "fake"; exit 0 ;;
    esac
    ;;
  compose)
    shift
    case "$1" in
      version)
        [[ -z "${FAKE_NO_COMPOSE:-}" ]] || { echo "docker: 'compose' is not a docker command." >&2; exit 1; }
        echo "Docker Compose version v2.0.0-fake"
        ;;
      config) exec docker-compose "$@" ;;
      *) printf 'compose %s\n' "$*" >>"${CALLS}"; exit 0 ;;
    esac
    ;;
  *) printf 'docker %s\n' "$*" >>"${CALLS}"; exit 0 ;;
esac
STUB
  chmod +x "${WORK}/bin/docker"
  export PATH="${WORK}/bin:${PATH}"

  export HOME="${WORK}/home"
  export COMPOSE_PROJECT_NAME=spec
  unset CM_TARGET_ROOT COMPOSE_FILE COMPOSE_ENV_FILES CM_HOSTNAME FAKE_DOCKER_INFO FAKE_NO_COMPOSE FAKE_BUILD_FAIL
  cd "${CHECKOUT}" || return 1
}

teardown() {
  rm -rf "${WORK}"
}

# ── 驗收 2：CM_TARGET_ROOT 與 .env ────────────────────────────────────────────

@test "環境變數的 CM_TARGET_ROOT 優先於預設，寫進 .env" {
  CM_TARGET_ROOT="${HOME}/t" run "${UP}"
  [ "${status}" -eq 0 ]
  [ "$(cat .env)" = "CM_TARGET_ROOT=${HOME}/t" ]
}

@test "沒有環境變數時用 .env 的值" {
  mkdir -p "${HOME}/from-env"
  printf 'CM_TARGET_ROOT=%s\n' "${HOME}/from-env" >.env
  run "${UP}"
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"${HOME}/from-env"* ]]
}

@test "環境變數與 .env 都沒有時用 compose 的預設 /opt/robot/config，並說出來" {
  run "${UP}"
  [[ "${output}" == *"/opt/robot/config"* ]]
  # 預設在家目錄以外：資料夾不存在時照設計停下。映像裡碰巧有這個目錄時，這一句不成立，只看上一句。
  [ -d /opt/robot/config ] || [ "${status}" -ne 0 ]
}

@test "環境變數與 .env 的值不一致時停下，說出兩個值，不建置" {
  mkdir -p "${HOME}/a" "${HOME}/b"
  printf 'CM_TARGET_ROOT=%s\n' "${HOME}/a" >.env
  CM_TARGET_ROOT="${HOME}/b" run "${UP}"
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"${HOME}/a"* ]]
  [[ "${output}" == *"${HOME}/b"* ]]
  [ ! -s "${CALLS}" ]
}

@test ".env 用 export 與加引號的寫法時照 compose 解讀，和同值的環境變數不算不一致" {
  mkdir -p "${HOME}/q"
  printf 'export CM_TARGET_ROOT="%s"\n' "${HOME}/q" >.env
  CM_TARGET_ROOT="${HOME}/q" run "${UP}"
  [ "${status}" -eq 0 ]
}

@test ".env 裡只有註解掉的 CM_TARGET_ROOT 時算沒有這一行，在檔尾補上" {
  printf '# CM_TARGET_ROOT=/elsewhere\n' >.env
  CM_TARGET_ROOT="${HOME}/t" run "${UP}"
  [ "${status}" -eq 0 ]
  [ "$(cat .env)" = "$(printf '# CM_TARGET_ROOT=/elsewhere\nCM_TARGET_ROOT=%s' "${HOME}/t")" ]
}

@test "路徑不是以 / 開頭時停下，不寫 .env、不建置" {
  CM_TARGET_ROOT="relative/t" run "${UP}"
  [ "${status}" -ne 0 ]
  # 停下時說出被拒的值：只看結束碼的話，up.sh 不存在（127）也成立。
  [[ "${output}" == *"relative/t"* ]]
  [ ! -e .env ]
  [ ! -s "${CALLS}" ]
}

@test "路徑含 ..、雙引號、反斜線、冒號、逗號時各自停下，不寫 .env、不建置" {
  local bad
  for bad in "${HOME}/a/../b" "${HOME}/a\"b" "${HOME}/a\\b" "${HOME}/a:b" "${HOME}/a,b"; do
    CM_TARGET_ROOT="${bad}" run "${UP}"
    [ "${status}" -ne 0 ]
    # 停下時說出被拒的值：只看結束碼的話，up.sh 不存在（127）也成立。
    [[ "${output}" == *"${bad}"* ]]
    [ ! -e .env ]
    [ ! -s "${CALLS}" ]
  done
}

@test "字面的 ~ 不展開，停下並說明" {
  CM_TARGET_ROOT='~/t' run "${UP}"
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"~"* ]]
  [ ! -e .env ]
}

@test ".env 已存在而缺 CM_TARGET_ROOT 時只在檔尾補這一行，原本的內容不變" {
  printf 'CM_TAG=runtime\n' >.env
  CM_TARGET_ROOT="${HOME}/t" run "${UP}"
  [ "${status}" -eq 0 ]
  [ "$(cat .env)" = "$(printf 'CM_TAG=runtime\nCM_TARGET_ROOT=%s' "${HOME}/t")" ]
}

@test ".env 最後一行沒有換行時先補換行再補那一行" {
  printf 'CM_TAG=runtime' >.env
  CM_TARGET_ROOT="${HOME}/t" run "${UP}"
  [ "${status}" -eq 0 ]
  [ "$(sed -n 1p .env)" = "CM_TAG=runtime" ]
  [ "$(sed -n 2p .env)" = "CM_TARGET_ROOT=${HOME}/t" ]
}

@test ".env 已有 CM_TARGET_ROOT 時位元組不變，並說出用了哪個值" {
  mkdir -p "${HOME}/kept"
  printf 'CM_TAG=runtime\nCM_TARGET_ROOT=%s\n' "${HOME}/kept" >.env
  cp .env "${WORK}/before"
  run "${UP}"
  [ "${status}" -eq 0 ]
  cmp -s .env "${WORK}/before"
  [[ "${output}" == *"${HOME}/kept"* ]]
}

@test "經 up、bridge up、dev up 執行後 .env 都只有 CM_TARGET_ROOT 一行，不寫 COMPOSE_FILE" {
  local overlay
  for overlay in "" "compose.yaml:compose.bridge.yaml" "compose.yaml:compose.dev.yaml"; do
    rm -f .env
    if [[ -n "${overlay}" ]]; then
      COMPOSE_FILE="${overlay}" CM_TARGET_ROOT="${HOME}/t" run "${UP}"
    else
      CM_TARGET_ROOT="${HOME}/t" run "${UP}"
    fi
    [ "${status}" -eq 0 ]
    [ "$(cat .env)" = "CM_TARGET_ROOT=${HOME}/t" ]
  done
}

@test "連跑兩次 .env 的位元組不變" {
  CM_TARGET_ROOT="${HOME}/t" run "${UP}"
  [ "${status}" -eq 0 ]
  cp .env "${WORK}/first"
  run "${UP}"
  [ "${status}" -eq 0 ]
  cmp -s .env "${WORK}/first"
}

# ── 驗收 3：docker 檢查、資料夾、執行順序 ──────────────────────────────────────

@test "問不到 Docker daemon 時停下說 Docker 沒有在執行，不寫 .env、不建資料夾" {
  FAKE_DOCKER_INFO=down CM_TARGET_ROOT="${HOME}/t" run "${UP}"
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"沒有在執行"* ]]
  [ ! -e .env ]
  [ ! -e "${HOME}/t" ]
}

@test "沒有權限連 Docker daemon 時說權限不足，不寫 .env、不建資料夾" {
  FAKE_DOCKER_INFO=perm CM_TARGET_ROOT="${HOME}/t" run "${UP}"
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"權限不足"* ]]
  [ ! -e .env ]
  [ ! -e "${HOME}/t" ]
}

@test "沒有 docker compose 時停下並說明，不寫 .env、不建資料夾" {
  FAKE_NO_COMPOSE=1 CM_TARGET_ROOT="${HOME}/t" run "${UP}"
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"docker compose"* ]]
  [ ! -e .env ]
  [ ! -e "${HOME}/t" ]
}

@test "家目錄底下不存在的資料夾會被建出來" {
  CM_TARGET_ROOT="${HOME}/cm-targets" run "${UP}"
  [ "${status}" -eq 0 ]
  [ -d "${HOME}/cm-targets" ]
}

@test "家目錄以外不存在時停下，印出建資料夾與設權限的指令，提醒 Docker Desktop 改用 bridge up，不寫 .env、不建置" {
  CM_TARGET_ROOT="${WORK}/outside/t" run "${UP}"
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"sudo mkdir -p ${WORK}/outside/t"* ]]
  [[ "${output}" == *"1000"* ]]
  [[ "${output}" == *"just docker bridge up"* ]]
  [ ! -e "${WORK}/outside/t" ]
  [ ! -e .env ]
  [ ! -s "${CALLS}" ]
}

@test "家目錄的判斷不是字串前綴：HOME 是 …/al 時 …/alice 底下算家目錄以外" {
  export HOME="${WORK}/home/al"
  mkdir -p "${HOME}"
  CM_TARGET_ROOT="${WORK}/home/alice/t" run "${UP}"
  [ "${status}" -ne 0 ]
  # 停在「家目錄以外」那一步（印出建資料夾的指令），不是別的原因；只看結束碼的話，up.sh 不存在（127）也成立。
  [[ "${output}" == *"sudo mkdir -p ${WORK}/home/alice/t"* ]]
  [ ! -e "${WORK}/home/alice/t" ]
}

@test "先呼叫建置再呼叫啟動" {
  CM_TARGET_ROOT="${HOME}/t" run "${UP}"
  [ "${status}" -eq 0 ]
  [ "$(cut -d' ' -f1 "${CALLS}" | paste -sd' ' -)" = "build run" ]
}

@test "建置失敗時不呼叫啟動，結束碼不是 0" {
  FAKE_BUILD_FAIL=1 CM_TARGET_ROOT="${HOME}/t" run "${UP}"
  [ "${status}" -ne 0 ]
  [ "$(cut -d' ' -f1 "${CALLS}" | paste -sd' ' -)" = "build" ]
}

@test "bridge up 時建置與啟動拿到的 COMPOSE_FILE 含 compose.bridge.yaml" {
  COMPOSE_FILE=compose.yaml:compose.bridge.yaml CM_TARGET_ROOT="${HOME}/t" run "${UP}"
  [ "${status}" -eq 0 ]
  [ "$(grep -c 'COMPOSE_FILE=compose.yaml:compose.bridge.yaml$' "${CALLS}")" -eq 2 ]
}
