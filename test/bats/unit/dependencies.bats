#!/usr/bin/env bats
#
# 可部署的映像不得帶測試工具。
#
# 這條規則本來只寫在 `config/pip/requirements-dev.txt` 的註解裡，也就是說它不存在
# ——§0.4：「所有規範必須可由工具檢查，無法自動檢查的規範等同不存在」。而它是**很
# 容易誤觸**的一條：`runtime` 是 `FROM devel-base`，而 `devel-base` 裝的是
# `requirements.txt`，所以往那份檔案加一行 pytest，測試工具就跟著進了現場產物，
# 沒有任何東西會抱怨。
#
# 檢查的是**文字**而不是建好的映像，因為這一層要在 `just test` 裡跑，而那支腳本
# 自己就在容器裡，起不了另一個容器（見 doc/TEST-PLAN.md 的 T9）。
#
# 擋不住的那一件事寫在這裡，免得日後以為它被驗過：**沒有東西在斷言建好的 runtime
# 映像裡真的沒有 pytest。** 那需要對映像本身跑一則規格，而 `runtime-test` 是
# `FROM runtime` 再把測試工具疊上去的，站在那裡問「有沒有 pytest」永遠會得到「有」
# ——要問的位置是 `runtime` 自己，而現在沒有任何階段停在那裡做這件事。

setup() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"
  RUNTIME_DEPS="${REPO_ROOT}/config/pip/requirements.txt"
  DEV_DEPS="${REPO_ROOT}/config/pip/requirements-dev.txt"
}

# 不得出現在現場產物裡的套件名。比下面那份長：`coverage` 是 pytest-cov 帶進來的，
# 沒有人會直接寫它，但寫進 requirements.txt 一樣會上線。
test_tooling() {
  printf '%s\n' pytest pytest-cov coverage ruff mypy pylint playwright
}

# 這個 repo 直接指名的檢查工具。加一支新的時，這裡也要加一行——漏掉的失敗方式
# 是安靜的：它會裝在映像裡、跑得起來，但沒有任何東西保證它留在正確的那一份清單。
declared_tooling() {
  printf '%s\n' pytest pytest-cov ruff mypy pylint playwright
}

# 要釘在確切版本的那幾支：上面指名的工具，加上 mypy 讀 jsonschema 用的 stub——它不是
# 工具，但它一換版，mypy --strict 的答案就可能跟著換，所以同樣不能漂。
pinned_tooling() {
  declared_tooling
  printf '%s\n' types-jsonschema
}

@test "現場產物的相依清單裡沒有任何測試工具" {
  local package
  while read -r package; do
    run grep -iqE "^[[:space:]]*${package}([[:space:]<>=!~]|$)" "${RUNTIME_DEPS}"
    if [ "${status}" -eq 0 ]; then
      printf 'requirements.txt 裡有測試工具 %s\n' "${package}" >&2
      printf 'runtime 是 FROM devel-base，而 devel-base 裝的就是這份——' >&2
      printf '所以它會跟著上線。下一步：移到 requirements-dev.txt\n' >&2
      return 1
    fi
  done < <(test_tooling)
}

@test "測試工具在開發相依清單裡，不是誰都沒裝" {
  # 上一則單獨存在時，把 requirements-dev.txt 清空也會綠。兩則一起才說得完整：
  # 那些工具存在，而且只存在於這一邊。
  local package
  while read -r package; do
    run grep -iqE "^[[:space:]]*${package}([[:space:]<>=!~]|$)" "${DEV_DEPS}"
    [ "${status}" -eq 0 ] || {
      printf '%s 不在 requirements-dev.txt 裡\n' "${package}" >&2
      return 1
    }
  done < <(declared_tooling)
}

@test "指名的檢查工具都釘在確切版本" {
  # `ruff>=0.5` 的意思是「建映像那一刻最新的那一版」。CI 每次重建工具映像，本機走
  # layer cache，於是同一個 commit 在兩邊跑的是不同的工具——ruff 0.17.0 一改預設值，
  # CI 對 14 處沒人動過的程式碼報錯，本機照樣全綠（#310、#311）。ADR-00000027 寫的是
  # 「工具版本一律釘住」；在這則規格之前，那句話對 pip 裝的這幾支不成立。
  local package
  while read -r package; do
    run grep -iqE "^[[:space:]]*${package}==[0-9][0-9A-Za-z.]*[[:space:]]*$" "${DEV_DEPS}"
    [ "${status}" -eq 0 ] || {
      printf '%s 在 requirements-dev.txt 裡沒有釘在確切版本（要的是 %s==<版本>）\n' \
        "${package}" "${package}" >&2
      printf '下一步：照該檔開頭的「升級檢查工具」寫上版本號\n' >&2
      return 1
    }
  done < <(pinned_tooling)
}

@test "應用映像的測試階段裝的 pytest 與工具映像同一版" {
  # `runtime-test` 自己裝一支 pytest 跑系統層規格。寫成 `pip install pytest` 的話，
  # 那一支又是「建置當下最新」——工具映像釘了，CI 的 build job 卻還在漂。版本只寫在
  # requirements-dev.txt 一個地方，Dockerfile 從那裡讀，不另外抄一份（不變式 9）。
  run grep -nE 'pip install( --[a-z-]+)* +pytest([[:space:]]|$)' "${REPO_ROOT}/Dockerfile"
  [ "${status}" -ne 0 ] || {
    printf 'Dockerfile 直接寫了沒有版本的 pytest：%s\n' "${output}" >&2
    printf '下一步：改成從 config/pip/requirements-dev.txt 讀那一行\n' >&2
    return 1
  }
  run grep -cE "grep -E '\^pytest==' /tmp/requirements-dev.txt" "${REPO_ROOT}/Dockerfile"
  [ "${output}" = "1" ]
}

@test "runtime 階段不安裝開發相依" {
  # `runtime` 與其後的 `-test` 階段共用同一份 Dockerfile。測試工具只能出現在
  # `FROM runtime` 之後的那些階段裡。
  run awk '
    /^FROM .* AS runtime$/        { inside = 1; next }
    /^FROM /                      { inside = 0 }
    inside && /requirements-dev/  { print NR ": " $0 }
  ' "${REPO_ROOT}/Dockerfile"

  [ -z "${output}" ]
}

# requirements.txt 裡 opentelemetry-api 那一行的版本範圍與旁邊的註解（#494）。只讀文字；版本範圍
# 用 packaging 判斷、不比字面，所以上限或釘死（`<1.46`、`<1.46.0`、`>=1.44,<1.46`、`==1.45.3`）都算數。
# 結束碼：0 符合；1 不符合（印出哪裡不符與下一步）；2 判斷不了（匯入不了 packaging、有一行解析不了）。
otel_api_pin_check() {
  PYTHONIOENCODING=utf-8 python3 - "$1" <<'PY'
import re
import sys

try:
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.utils import canonicalize_name
except ImportError as error:
    print(f"判斷不了：匯入 packaging 失敗（{error}），這則規格用它判斷版本範圍")
    print("下一步：在 CI 的 bats 環境跑（工具映像裝 pytest 時一起裝了 packaging）；本機跑就先裝 packaging")
    sys.exit(2)

LABEL = "config/pip/requirements.txt"
TARGET = "opentelemetry-api"
MUST_REJECT = ("1.46.0", "1.46.1", "1.47.0")
NEEDLES = ("open-telemetry/opentelemetry-python#5934", "解鎖條件")
UNLOCK = (
    "要解鎖時（那一行註解的「解鎖條件」），同一個 PR 拿掉或改寫 "
    "test/bats/unit/dependencies.bats 的這則規格"
)

with open(sys.argv[1], encoding="utf-8") as handle:
    lines = handle.read().splitlines()

hits = []
for number, raw in enumerate(lines, start=1):
    body, *comment = re.split(r"(?:^|\s)#", raw, maxsplit=1)
    body = body.strip()
    if not body or body.startswith("-"):
        continue
    try:
        requirement = Requirement(body)
    except InvalidRequirement as error:
        print(f"判斷不了：{LABEL} 第 {number} 行解析不了（{error}）：{raw}")
        print("下一步：改成 pip 認得的寫法（套件名接版本範圍，例如 fastapi>=0.110）")
        sys.exit(2)
    if canonicalize_name(requirement.name) == TARGET:
        hits.append((number, requirement, comment[0] if comment else ""))

if len(hits) != 1:
    where = "、".join(f"第 {n} 行" for n, _, _ in hits) or "沒有任何一行"
    print(
        f"{LABEL} 裡的 {TARGET} 要剛好一行，現在是：{where}。它是 fastapi 帶進來的間接依賴，"
        "沒寫就沒有上限，新建的映像會裝到 1.46.0 以後的版本（#494）"
    )
    print(
        f"下一步：在 {LABEL} 寫一行有上限的 {TARGET}（例如 {TARGET}<1.46），緊接在它上面的註解寫 "
        f"open-telemetry/opentelemetry-python#5934 與解鎖條件；{UNLOCK}"
    )
    sys.exit(1)

number, requirement, trailing = hits[0]
allowed = [version for version in MUST_REJECT if requirement.specifier.contains(version)]
if allowed:
    print(
        f"{LABEL} 第 {number} 行 {requirement} 允許 {'、'.join(allowed)}；"
        f"要的是 {'、'.join(MUST_REJECT)} 都不允許（#494）"
    )
    print(f"下一步：把上限放回 1.46 之前（例如 {TARGET}<1.46），或釘在 1.46 之前的版本；{UNLOCK}")
    sys.exit(1)

above = []
index = number - 2
while index >= 0 and lines[index].lstrip().startswith("#"):
    above.append(lines[index])
    index -= 1
notes = "\n".join([trailing, *above])
missing = [needle for needle in NEEDLES if needle not in notes]
if missing:
    print(
        f"{LABEL} 第 {number} 行 {requirement} 旁邊的註解缺：{'、'.join(missing)}"
        "（看的是那一行行尾的註解，與緊接在它上面、中間不隔空行的連續 # 註解行）"
    )
    print(
        "下一步：在那一行上面補註解，寫上游哪一版改了什麼"
        f"（open-telemetry/opentelemetry-python#5934）與解鎖條件；{UNLOCK}"
    )
    sys.exit(1)
PY
}

@test "opentelemetry-api 的版本範圍不允許 1.46.0 以後的版本，旁邊的註解寫著原因與解鎖條件" {
  # opentelemetry-api 不是我們直接用的套件：fastapi 0.165.1 要 opentelemetry-api>=1.44.0、沒有上限，
  # requirements.txt 不寫它，新建的映像就裝到建置當下的最新版。1.46.0 的 get_logger 選用參數改成只能用
  # 關鍵字（open-telemetry/opentelemetry-python#5934），加上 ProxyLoggerProvider 搬家
  # （open-telemetry/opentelemetry-python#5731），每個請求都回 500（#494）。這則確認那一行還有上限、
  # 旁邊寫著為什麼與怎麼解鎖，免得它看起來是一行沒人懂的鎖就被拿掉。
  # 要解鎖時（requirements.txt 那幾行註解的「解鎖條件」），同一個 PR 拿掉或改寫這則。
  run otel_api_pin_check "${RUNTIME_DEPS}"
  # CI 的 bats 1.8.2 不印 run 擷取的輸出：哪裡不符與下一步要在 run 外面印出來，失敗時才看得到。
  if [ "${status}" -ne 0 ]; then
    printf '%s\n' "${output}" >&2
    return 1
  fi
}
