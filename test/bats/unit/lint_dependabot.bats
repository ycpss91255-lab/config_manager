#!/usr/bin/env bats
#
# script/lint_dependabot.sh —— `.github/dependabot.yml` 有沒有每週檢查 GitHub Actions 的那一筆設定（T19、#367）。
#
# 檢查的項目：檔案在、讀得成 YAML、`version: 2`，`updates` 裡有一筆 `package-ecosystem: github-actions`，
# 它的 `directory` 是 `/`、`schedule.interval` 是 `weekly`。
#
# 測的是公開行為：在暫存目錄建一份真的 git repo，放進各種形狀的設定再執行，看結束碼與訊息指名的是哪一項。
# 這支只證明檔案裡有這幾項，不證明 GitHub 接受這份設定（完整的格式只有 GitHub 自己判）。

setup() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"
  LINT="${REPO_ROOT}/script/lint_dependabot.sh"
  WORK="$(cd -- "$(mktemp -d)" && pwd -P)"
  cd "${WORK}" || return 1
  git init -q .
  mkdir -p .github
}

teardown() {
  cd / || true
  rm -rf "${WORK}"
}

# 一份合格的設定；各規格用參數換掉其中一項。
# 參數：version、ecosystem、directory、interval。
write_config() {
  local version="${1:-2}" ecosystem="${2:-github-actions}" directory="${3:-/}" interval="${4:-weekly}"
  cat >.github/dependabot.yml <<EOF
version: ${version}
updates:
  - package-ecosystem: "${ecosystem}"
    directory: "${directory}"
    schedule:
      interval: "${interval}"
EOF
}

@test "設定有每週檢查 GitHub Actions 的那一筆時通過" {
  write_config

  run "${LINT}"

  [ "${status}" -eq 0 ]
}

@test "這個 repo 自己的簽出通過" {
  cd "${REPO_ROOT}" || return 1

  run "${LINT}"

  [ "${status}" -eq 0 ]
}

@test "沒有 .github/dependabot.yml 時失敗，訊息指名那個檔" {
  run "${LINT}"

  [ "${status}" -eq 1 ]
  [[ "${output}" == *".github/dependabot.yml"* ]]
}

@test "檔案讀不成 YAML 時失敗，訊息指名 YAML" {
  printf 'version: 2\nupdates: [\n' >.github/dependabot.yml

  run "${LINT}"

  [ "${status}" -eq 1 ]
  [[ "${output}" == *"YAML"* ]]
}

@test "version 不是 2 時失敗，訊息指名 version" {
  write_config 1

  run "${LINT}"

  [ "${status}" -eq 1 ]
  [[ "${output}" == *"version"* ]]
}

@test "updates 裡沒有 github-actions 那一筆時失敗，訊息指名 github-actions" {
  write_config 2 pip

  run "${LINT}"

  [ "${status}" -eq 1 ]
  [[ "${output}" == *"github-actions"* ]]
}

@test "github-actions 那一筆的 directory 不是 / 時失敗，訊息指名 directory" {
  write_config 2 github-actions /.github

  run "${LINT}"

  [ "${status}" -eq 1 ]
  [[ "${output}" == *"directory"* ]]
}

@test "github-actions 那一筆的 schedule.interval 不是 weekly 時失敗，訊息指名 interval" {
  write_config 2 github-actions / monthly

  run "${LINT}"

  [ "${status}" -eq 1 ]
  [[ "${output}" == *"interval"* ]]
}

@test "帶了參數時以 2 結束並印出用法" {
  write_config

  run "${LINT}" extra

  [ "${status}" -eq 2 ]
  [[ "${output}" == *"用法"* ]]
}
