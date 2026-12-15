#!/usr/bin/env bats
#
# `justfile` — 任務進入點的接線。
#
# 被觀察的是命令列（T19）：在一份**乾淨簽出**上跑 `just`，看它列得出哪些指令、
# 結束碼是什麼。不碰 recipe 本體——那些是薄 wrapper，#74 把它們列為刻意的空格，
# 而那個理由到今天仍然成立。**接線不是**：`justfile` 先前把 repo 自己的命令組
# 註冊在 `import? 'script/local/justfile.local'`，而 `.gitignore` 的 `*.local`
# 讓那個檔案永遠不存在於簽出。`import?` 的問號使它缺席時不報錯，所以
# 「repo 送出了一組沒有人叫得動的指令」這件事**安靜地成立**（#108）。
#
# 為什麼要在一份另外簽出的樹上跑，而不是在 REPO_ROOT 上：開發用的簽出可能真的有
# 一份 `script/local/justfile.local`（操作者自有的，永不提交），那樣這則規格會因為
# 一個不在版控裡的檔案而變綠——測到的是那台機器，不是這個 repo。

setup() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"
  CHECKOUT="$(mktemp -d)"
  # 「乾淨簽出」的定義就是 `git ls-files`：被追蹤的檔案，一個不多一個不少。
  # 內容取自工作區而不是 HEAD，這樣一次還沒提交的修改也在這則規格的管轄內。
  local file
  while IFS= read -r -d '' file; do
    # `ls-files` 也會列出 gitlink（`.claude/skills/` 底下有一個），那不是檔案。
    [[ -f "${REPO_ROOT}/${file}" ]] || continue
    mkdir -p "${CHECKOUT}/$(dirname "${file}")"
    cp "${REPO_ROOT}/${file}" "${CHECKOUT}/${file}"
  done < <(git -C "${REPO_ROOT}" ls-files -z)
}

teardown() {
  rm -rf "${CHECKOUT}"
}

@test "乾淨簽出上 just --list 列得出 repo 自己註冊的 cfg 命令組" {
  run just --justfile "${CHECKOUT}/justfile" --working-directory "${CHECKOUT}" --list
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"cfg"* ]]
}

@test "乾淨簽出上 cfg 的 recipe 叫得出來，不是只有命名空間存在" {
  run just --justfile "${CHECKOUT}/justfile" --working-directory "${CHECKOUT}" --list cfg
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"list"* ]]
  [[ "${output}" == *"serve"* ]]
}

@test "操作者自有的 justfile.local 缺席不算錯誤" {
  [ ! -e "${CHECKOUT}/script/local/justfile.local" ]

  run just --justfile "${CHECKOUT}/justfile" --working-directory "${CHECKOUT}" --list
  [ "${status}" -eq 0 ]
}

@test "docker 與 test 兩個既有命名空間仍然列得出來" {
  run just --justfile "${CHECKOUT}/justfile" --working-directory "${CHECKOUT}" --list
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"docker"* ]]
  [[ "${output}" == *"test"* ]]
}

# 疊加檔的入口（#51）。recipe 本體仍是薄 wrapper（刻意的空格）；被觀察的是**接線**：
# `just docker dev <動作>` 轉給的是與 `just docker <動作>` 同一支腳本，只多帶疊加檔，而且它
# 指名的那幾份 compose 檔在乾淨簽出上真的存在——指到一個不存在的檔案，compose 要到執行時才說。
overlay_wiring() {
  local entry="$1" overlay="$2"
  run just --justfile "${CHECKOUT}/justfile" --working-directory "${CHECKOUT}" --dry-run docker "${entry}" run
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"COMPOSE_FILE=compose.yaml:${overlay}"* ]]
  [[ "${output}" == *"/script/run.sh"* ]]
  [ -f "${CHECKOUT}/compose.yaml" ]
  [ -f "${CHECKOUT}/${overlay}" ]
}

@test "just docker dev 把動作轉給同一支腳本，只多疊一份開發用的 compose 檔" {
  overlay_wiring dev compose.dev.yaml
}

@test "just docker bridge 把動作轉給同一支腳本，只多疊一份 bridge 網路的 compose 檔" {
  overlay_wiring bridge compose.bridge.yaml
}

# 本機 git hook 的開關（#391）。被觀察的仍是接線：`just setup` 列得出來，兩個 recipe 轉給同一支
# 腳本的 on／off。那支腳本本身的行為在 setup_hooks.bats。
@test "just --list 列得出 setup 命名空間（#391）" {
  run just --justfile "${CHECKOUT}/justfile" --working-directory "${CHECKOUT}" --list
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"setup"* ]]
}

@test "just setup hooks 與 hooks-off 轉給 script/setup_hooks.sh 的 on 與 off（#391）" {
  run just --justfile "${CHECKOUT}/justfile" --working-directory "${CHECKOUT}" --dry-run setup hooks
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"/script/setup_hooks.sh on"* ]]
  run just --justfile "${CHECKOUT}/justfile" --working-directory "${CHECKOUT}" --dry-run setup hooks-off
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"/script/setup_hooks.sh off"* ]]
  [ -f "${CHECKOUT}/script/setup_hooks.sh" ]
}

# `just docker up`（#562）：一個指令完成設定、建置與啟動。被觀察的仍是接線：`docker` 命名空間列得出 `up`，
# 而且轉給 script/up.sh；`bridge up` 經既有的 bridge recipe 疊上 bridge 的 compose 檔。up.sh 本身的行為在 docker_up.bats。
@test "just docker up 列得出來並轉給 script/up.sh，bridge up 多疊 bridge 的 compose 檔（#562）" {
  run just --justfile "${CHECKOUT}/justfile" --working-directory "${CHECKOUT}" --list docker
  [ "${status}" -eq 0 ]
  printf '%s\n' "${output}" | grep -Eq '^[[:space:]]+up([[:space:]]|$)'
  run just --justfile "${CHECKOUT}/justfile" --working-directory "${CHECKOUT}" --dry-run docker up
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"/script/up.sh"* ]]
  run just --justfile "${CHECKOUT}/justfile" --working-directory "${CHECKOUT}" --dry-run docker bridge up
  [ "${status}" -eq 0 ]
  [[ "${output}" == *"COMPOSE_FILE=compose.yaml:compose.bridge.yaml"*"/script/up.sh"* ]]
}
