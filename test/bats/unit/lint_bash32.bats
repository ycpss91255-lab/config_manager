#!/usr/bin/env bats
#
# script/lint_bash32.sh —— 使用者會用到的腳本不得用 bash 3.2 不支援的寫法（T19、#562）。
#
# macOS 內建的 bash 是 3.2。`just docker …` 轉給的腳本與它們的 hook 要在那上面跑得動（#562），可是測試映像裡
# 沒有 bash 3.2（githook.bats 開頭），CI 不能實際用 3.2 執行，所以用靜態檢查擋。
#
# 掃描範圍由 `script/justfile.docker` 推出：每個 recipe 轉給的 `script/<名>.sh`，加上 `script/hooks/pre/<名>.sh`、
# `script/hooks/post/<名>.sh` 與 `script/hooks/dispatch.sh`。範圍外的開發用腳本不掃。
#
# 規格餵一個暫存的根目錄（裡面放一份 `script/justfile.docker` 與腳本）給 lint，看結束碼與訊息；第一則看 repo 本身。

setup() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"
  LINT="${REPO_ROOT}/script/lint_bash32.sh"
  ROOT="$(mktemp -d)"
  mkdir -p "${ROOT}/script/hooks/pre" "${ROOT}/script/hooks/post"
  cat >"${ROOT}/script/justfile.docker" <<'JUST'
build *ARGS:
    @{{justfile_directory()}}/script/build.sh {{ARGS}}
run *ARGS:
    @{{justfile_directory()}}/script/run.sh {{ARGS}}
dev VERB *ARGS:
    @COMPOSE_FILE=compose.yaml:compose.dev.yaml {{justfile_directory()}}/script/{{VERB}}.sh {{ARGS}}
JUST
  write_script script/build.sh 'echo build'
  write_script script/run.sh 'echo run'
}

teardown() {
  rm -rf "${ROOT}"
}

write_script() {
  local name="$1"
  shift
  {
    printf '#!/usr/bin/env bash\n'
    printf '%s\n' "$@"
  } >"${ROOT}/${name}"
  chmod +x "${ROOT}/${name}"
}

@test "repo 本身使用者會用到的腳本通過" {
  run "${LINT}" "${REPO_ROOT}"
  [ "${status}" -eq 0 ]
}

@test "範圍內的腳本用 mapfile 被擋下，指名檔與行號" {
  write_script script/build.sh 'echo build' 'mapfile -t lines <file'

  run "${LINT}" "${ROOT}"
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"script/build.sh:3"* ]]
}

@test "hook 也在範圍內：hooks/pre 底下同名的腳本用 mapfile 被擋下" {
  write_script script/hooks/pre/run.sh 'mapfile -t lines <file'

  run "${LINT}" "${ROOT}"
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"script/hooks/pre/run.sh"* ]]
}

@test "範圍外的開發用腳本用 mapfile 不報" {
  write_script script/lint_other.sh 'mapfile -t lines <file'

  run "${LINT}" "${ROOT}"
  [ "${status}" -eq 0 ]
}

@test "沒有保護的空陣列展開 \"\${a[@]}\" 被擋下" {
  write_script script/run.sh 'local -a a=()' 'echo "${a[@]}"'

  run "${LINT}" "${ROOT}"
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"script/run.sh:3"* ]]
}

@test "沒有保護的空陣列展開 \"\${a[*]}\" 也被擋下" {
  write_script script/run.sh 'local -a a=()' 'echo "x${a[*]}y"'

  run "${LINT}" "${ROOT}"
  [ "${status}" -ne 0 ]
  [[ "${output}" == *"script/run.sh:3"* ]]
}

@test "用 + 保護的展開、取長度與取索引不報" {
  write_script script/run.sh 'local -a a=()' 'echo ${a[@]+"${a[@]}"}' 'echo ${a[*]+"${a[*]}"}' 'echo "${#a[@]}"' 'echo "${!a[@]}"'

  run "${LINT}" "${ROOT}"
  [ "${status}" -eq 0 ]
}

@test "例外清單上的兩處（post/run.sh 的 WRITER、pre/run.sh 的 found）不報" {
  write_script script/hooks/post/run.sh 'readonly WRITER=(python -m x)' 'printf x | "${WRITER[@]}"'
  write_script script/hooks/pre/run.sh 'local found=()' 'if ((${#found[@]} > 0)); then' '  printf "%s" "${found[*]}"' 'fi'

  run "${LINT}" "${ROOT}"
  [ "${status}" -eq 0 ]
}

@test "註解裡提到 mapfile 不報" {
  write_script script/build.sh '# 不用 mapfile：bash 3.2 沒有' 'echo build'

  run "${LINT}" "${ROOT}"
  [ "${status}" -eq 0 ]
}
