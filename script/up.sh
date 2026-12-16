#!/usr/bin/env bash
#
# `just docker up`：一個指令完成設定、建置與啟動（#562）。
#
# 依序做，每一步印出做了什麼：
#   1. 確認 docker 可用：問不到 daemon、權限不足、沒有 docker compose，三種分開說。停下時不寫 .env、不建資料夾。
#   2. 決定要管理的資料夾 CM_TARGET_ROOT：shell 環境變數 ＞ .env ＞ compose.yaml 的預設。
#      .env 的值問 compose（同 hooks/pre/run.sh 的 target_root_source，但不加 --env-file /dev/null），不自己解析、
#      不 source；「.env 裡有沒有這一行」照 hooks/pre/run.sh 對 CM_HOSTNAME 的逐行規則（export 與行首空白算，# 開頭不算）。
#      環境變數與 .env 都有而值不同就停：白名單只在第一次啟動時寫進設定庫（entrypoint.sh 的 seed_allowed_roots），
#      之後每次啟動都核對它看得到，換了根目錄服務會起不來、一直重試。
#      建置之前先驗路徑：以 / 開頭；不含 ..、"、\、:（會打斷 compose.yaml 的掛載寫法）、,（CM_ALLOWED_ROOTS 的分隔符）；
#      字面的 ~ 不展開。
#   3. 資料夾不存在時：在 $HOME 底下就建；不在就不提權、不建，停下並印出要使用者自己執行的指令（ADR-00000034）。
#   4. .env：不存在就寫 CM_TARGET_ROOT 一行；缺這一行只在檔尾補；已有就不改。不寫 COMPOSE_FILE（#562 定案 1）。
#   5. 建置（script/build.sh，含 post-build 的 runtime-test），失敗就停。
#   6. 啟動（script/run.sh）。
#
# 不碰 COMPOSE_FILE：照呼叫它的 recipe 帶進來的值。`just docker bridge up`、`just docker dev up` 經既有的 bridge、dev
# recipe 疊上各自的 compose 檔。不偵測平台（#562 定案 1：Docker Desktop 上由使用者打 bridge up）。
#
# 這支是 macOS 使用者也會跑的：只用 bash 3.2 也有的寫法（script/lint_bash32.sh 擋）。
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
readonly REPO_ROOT
readonly ROOTS_PATTERN='"CM_ALLOWED_ROOTS"[[:space:]]*:[[:space:]]*"([^"\\]*)"'

usage() {
  cat <<'USAGE'
用法：just docker up        （或 just docker bridge up、just docker dev up）

  一個指令完成設定、建置與啟動。要管理的資料夾第一次用環境變數指定：
    例：CM_TARGET_ROOT="$HOME/cm-targets" just docker bridge up
  之後它記在 repo 根目錄的 .env，直接再打同一個指令就好。
USAGE
}

say() {
  printf 'up: %s\n' "$*"
}

# 1. docker 可用嗎
check_docker() {
  local err
  if ! err="$(docker info 2>&1 >/dev/null)"; then
    case "${err}" in
      *[Pp]ermission\ denied*)
        printf 'up: 連 Docker daemon 時權限不足（目前的使用者 %s）：%s\n' "$(id -un)" "${err}" >&2
        printf 'up: 下一步：把這個使用者加進 docker 群組後重新登入，或請這台機器的管理者處理；up 不替你改群組\n' >&2
        ;;
      *)
        printf 'up: 問不到 Docker daemon，Docker 沒有在執行：%s\n' "${err}" >&2
        printf 'up: 下一步：啟動 Docker（Docker Desktop 要打開並等它起好），再執行一次同一個指令\n' >&2
        ;;
    esac
    exit 1
  fi
  if ! err="$(docker compose version 2>&1 >/dev/null)"; then
    printf 'up: 這台機器上沒有 docker compose：%s\n' "${err}" >&2
    printf 'up: 下一步：安裝 Docker 的 Compose 外掛（Docker Desktop 已內建），再執行一次同一個指令\n' >&2
    exit 1
  fi
}

# .env 裡有沒有寫 CM_TARGET_ROOT 這一行（照 hooks/pre/run.sh 對 CM_HOSTNAME 的規則）。
env_file_has_root() {
  [[ -f .env ]] || return 1
  local line stripped re='^(export[[:space:]]+)?CM_TARGET_ROOT[[:space:]]*='
  while IFS= read -r line || [[ -n "${line}" ]]; do
    stripped="${line#"${line%%[![:space:]]*}"}"
    [[ "${stripped}" == \#* ]] && continue
    [[ "${stripped}" =~ ${re} ]] && return 0
  done <.env
  return 1
}

# 不看環境變數時 compose 解出的目標根目錄：.env 有寫就是 .env 的值，沒寫就是 compose.yaml 的預設。
compose_root() {
  local config status=0
  config="$(env -u CM_TARGET_ROOT -u COMPOSE_ENV_FILES docker compose config --format json 2>&1)" || status=$?
  if ((status != 0)); then
    printf 'up: docker compose config 解不出這份設定（結束碼 %s）：%s\n' "${status}" \
      "$(printf '%s' "${config}" | tail -n 3 | tr '\n' ' ')" >&2
    printf 'up: 下一步：照上面 compose 的原因修正 %s/.env 或 compose 檔，再執行一次同一個指令\n' "${REPO_ROOT}" >&2
    exit 1
  fi
  if [[ ! "${config}" =~ ${ROOTS_PATTERN} ]]; then
    printf 'up: docker compose config 的結果裡找不到 backend 的 CM_ALLOWED_ROOTS（%s/compose.yaml）\n' "${REPO_ROOT}" >&2
    printf 'up: 下一步：確認 compose.yaml 的 backend 仍以 CM_TARGET_ROOT 設 CM_ALLOWED_ROOTS 與目標根目錄的掛載\n' >&2
    exit 1
  fi
  printf '%s\n' "${BASH_REMATCH[1]}"
}

# 路徑格式：提早在主機上擋，不等建置完才由 entrypoint.sh 的 check_allowed_roots_seedable 拒絕。
check_root_format() {
  local root="$1" origin="$2"
  case "${root}" in
    "~"*)
      printf 'up: 要管理的資料夾「%s」（來源：%s）以 ~ 開頭；這裡不會展開 ~\n' "${root}" "${origin}" >&2
      printf 'up: 下一步：寫成完整路徑，例如 CM_TARGET_ROOT="$HOME/cm-targets"（不加引號的 $HOME 由 shell 展開）\n' >&2
      exit 1
      ;;
    /*) ;;
    *)
      printf 'up: 要管理的資料夾「%s」（來源：%s）不是以 / 開頭的絕對路徑\n' "${root}" "${origin}" >&2
      printf 'up: 下一步：改成以 / 開頭的完整路徑，再執行一次\n' >&2
      exit 1
      ;;
  esac
  case "/${root}/" in
    */../*)
      printf 'up: 要管理的資料夾「%s」（來源：%s）含 .. 路徑段\n' "${root}" "${origin}" >&2
      printf 'up: 下一步：改成不含 .. 的完整路徑，再執行一次\n' >&2
      exit 1
      ;;
  esac
  case "${root}" in
    *\"* | *\\* | *:* | *,*)
      printf 'up: 要管理的資料夾「%s」（來源：%s）含 "、\\、: 或 , 其中之一，掛載與白名單都寫不成\n' "${root}" "${origin}" >&2
      printf 'up: 下一步：換一個不含這些字元的資料夾，再執行一次\n' >&2
      exit 1
      ;;
  esac
}

# 2. 決定要管理的資料夾，印到標準輸出。
resolve_root() {
  local from_compose
  if [[ -n "${CM_TARGET_ROOT+set}" ]]; then
    check_root_format "${CM_TARGET_ROOT}" "環境變數 CM_TARGET_ROOT"
    from_compose="$(compose_root)" || exit 1
    if env_file_has_root && [[ "${from_compose}" != "${CM_TARGET_ROOT}" ]]; then
      printf 'up: 環境變數 CM_TARGET_ROOT（%s）和 %s/.env 裡的（%s）不同\n' "${CM_TARGET_ROOT}" "${REPO_ROOT}" "${from_compose}" >&2
      printf 'up: 服務第一次啟動時記下的資料夾之後不能換，兩邊不一致的話這一次和之後的命令會用到不同的資料夾\n' >&2
      printf 'up: 下一步：不帶環境變數重跑（用 .env 的），或先把 .env 那一行改成同一個值\n' >&2
      exit 1
    fi
    printf '%s\n' "${CM_TARGET_ROOT}"
    return 0
  fi
  from_compose="$(compose_root)" || exit 1
  if env_file_has_root; then
    check_root_format "${from_compose}" "${REPO_ROOT}/.env"
  else
    check_root_format "${from_compose}" "compose.yaml 的預設值"
  fi
  printf '%s\n' "${from_compose}"
}

# 3. 資料夾不存在時：$HOME 底下才建。
ensure_root_dir() {
  local root="$1" home="${HOME:-}"
  home="${home%/}"
  [[ -d "${root}" ]] && return 0
  if [[ -n "${home}" && ("${root}" == "${home}" || "${root}" == "${home}"/*) ]]; then
    mkdir -p "${root}"
    say "建好要管理的資料夾 ${root}"
    return 0
  fi
  printf 'up: 要管理的資料夾 %s 不存在，而且不在你的家目錄（%s）底下，up 不替你用 sudo 建\n' "${root}" "${home:-沒有設定 HOME}" >&2
  printf 'up: 服務以 uid 1000 執行，資料夾要讓它寫得進去\n' >&2
  printf 'up: Docker Desktop（macOS、Windows）上請改用 just docker bridge up，並把 CM_TARGET_ROOT 指到家目錄底下：Docker Desktop 預設不分享 /opt\n' >&2
  printf 'up: 下一步：sudo mkdir -p %s && sudo chown 1000:1000 %s，再執行一次同一個指令\n' "${root}" "${root}" >&2
  exit 1
}

# 4. .env：只寫或只補 CM_TARGET_ROOT 一行。
record_root() {
  local root="$1"
  if [[ ! -e .env ]]; then
    printf 'CM_TARGET_ROOT=%s\n' "${root}" >.env
    say "寫了 ${REPO_ROOT}/.env：CM_TARGET_ROOT=${root}"
  elif ! env_file_has_root; then
    if [[ -s .env && -n "$(tail -c 1 .env)" ]]; then
      printf '\n' >>.env
    fi
    printf 'CM_TARGET_ROOT=%s\n' "${root}" >>.env
    say "在 ${REPO_ROOT}/.env 的檔尾補上 CM_TARGET_ROOT=${root}（其他內容不動）"
  else
    say "${REPO_ROOT}/.env 已有 CM_TARGET_ROOT，照它用 ${root}"
  fi
}

main() {
  case "${1:-}" in
    -h | --help)
      usage
      return 0
      ;;
    "") ;;
    *)
      printf 'up: 不認得的參數 %s\n' "$1" >&2
      printf 'up: 下一步：不帶參數執行；要管理的資料夾用環境變數 CM_TARGET_ROOT 指定（見 just docker up --help）\n' >&2
      exit 2
      ;;
  esac
  cd "${REPO_ROOT}"

  check_docker

  local root
  root="$(resolve_root)"
  say "要管理的資料夾：${root}"

  ensure_root_dir "${root}"
  record_root "${root}"

  case "${COMPOSE_FILE:-}" in
    *compose.dev.yaml*) say "疊了開發用的 compose 檔：建置的是 devel 階段，post-build 不會跑 runtime-test 規格" ;;
  esac
  say "建置映像（第一次要下載套件，會花幾分鐘）"
  if ! "${REPO_ROOT}/script/build.sh"; then
    printf 'up: 建置失敗（%s/script/build.sh），沒有啟動服務\n' "${REPO_ROOT}" >&2
    printf 'up: 下一步：看上面建置的訊息，修正後再執行一次同一個指令\n' >&2
    exit 1
  fi

  say "啟動服務"
  "${REPO_ROOT}/script/run.sh"

  say "完成。在這台機器的瀏覽器開 http://localhost:8081"
  say "第一次使用：先以開發者進入，到「設定」保存新納管預設主機名稱，之後再以一般使用者操作"
}

main "$@"
