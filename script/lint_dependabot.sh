#!/usr/bin/env bash
#
# Dependabot 設定 lint。`.github/dependabot.yml` 要有每週檢查 GitHub Actions 版本更新的那一筆（#367）。
#
# 檢查的項目，第一個不符的就停下、指名那一項：
#
#   檔案   repo 根目錄有 `.github/dependabot.yml`
#   YAML   讀得成 YAML，頂層是對應表
#   版本   `version: 2`
#   生態系 `updates` 裡有一筆 `package-ecosystem: github-actions`
#   目錄   那一筆的 `directory` 是 `/`（GitHub 文件：github-actions 從 `/` 自己找 `.github/workflows`）
#   排程   那一筆的 `schedule.interval` 是 `weekly`
#
# **擋不住的**：GitHub 接不接受這份設定。完整的格式只有 GitHub 自己判，而且只在預設分支上判；這裡只看上面幾項，
# 其餘欄位（`groups`、`commit-message`、`open-pull-requests-limit` 等）寫錯不會出聲。Dependabot 有沒有真的照排程
# 跑，要在合併後看 GitHub 上的 Dependabot 分頁或執行紀錄（#367 的追蹤 issue）。副檔名寫成 `.yaml` 的那一份也不看。
set -euo pipefail

readonly CONFIG='.github/dependabot.yml'

usage() {
  cat <<'USAGE'
用法：script/lint_dependabot.sh

  在目前所在的 git repo 的根目錄檢查 .github/dependabot.yml：
  version 是 2，updates 裡有一筆 github-actions，directory 是 /，schedule.interval 是 weekly

  exit 0   通過
  exit 1   不符（訊息指名第一個不符的項目）
  exit 2   不在 git repo 裡，或用法不對
USAGE
}

if [[ $# -ne 0 ]]; then
  usage >&2
  exit 2
fi

if ! root="$(git rev-parse --show-toplevel 2>/dev/null)"; then
  printf 'lint_dependabot: 目前目錄 %s 不在 git repo 裡，無從檢查\n' "${PWD}" >&2
  printf 'lint_dependabot: 下一步：在 repo 的簽出裡執行\n' >&2
  exit 2
fi
cd "${root}"

if [[ ! -f "${CONFIG}" ]]; then
  printf 'lint_dependabot: 失敗——沒有 %s，Dependabot 不會檢查任何版本更新\n' "${CONFIG}" >&2
  printf 'lint_dependabot: 下一步：加上 %s，寫一筆每週檢查 github-actions 的設定（#367）\n' "${CONFIG}" >&2
  exit 1
fi

# 判定在 python 裡：用 ruamel.yaml 的安全載入（測試映像的 requirements 已經有它）。
python3 - "${CONFIG}" <<'PY'
import sys

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

path = sys.argv[1]


def fail(item: str, detail: str, step: str) -> None:
    print(f"lint_dependabot: 失敗——{path} 的 {item}：{detail}", file=sys.stderr)
    print(f"lint_dependabot: 下一步：{step}", file=sys.stderr)
    sys.exit(1)


try:
    with open(path, encoding="utf-8") as handle:
        data = YAML(typ="safe").load(handle)
except YAMLError as error:
    fail("YAML", f"讀不成 YAML（{type(error).__name__}）", "修正 YAML 語法")

if not isinstance(data, dict):
    fail("YAML", "頂層不是對應表", "頂層寫成 version 與 updates 兩個鍵")

if data.get("version") != 2:
    fail("version", f"是 {data.get('version')!r}，要是 2", "寫成 version: 2")

updates = data.get("updates")
entries = [
    entry
    for entry in (updates if isinstance(updates, list) else [])
    if isinstance(entry, dict) and entry.get("package-ecosystem") == "github-actions"
]
if not entries:
    fail("updates", "沒有 package-ecosystem: github-actions 那一筆", "在 updates 加一筆 github-actions")

entry = entries[0]
if entry.get("directory") != "/":
    fail("directory", f"github-actions 那一筆是 {entry.get('directory')!r}，要是 '/'", 'github-actions 那一筆寫 directory: "/"')

schedule = entry.get("schedule")
interval = schedule.get("interval") if isinstance(schedule, dict) else None
if interval != "weekly":
    fail("schedule.interval", f"github-actions 那一筆是 {interval!r}，要是 'weekly'", 'github-actions 那一筆寫 schedule.interval: "weekly"')

print(f"lint_dependabot: 通過：{path} 每週檢查 github-actions")
PY
