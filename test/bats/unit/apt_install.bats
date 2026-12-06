#!/usr/bin/env bats
#
# script/apt_install.sh 的備援來源，以及 docker/Dockerfile.test-tools 怎麼用它（T19、#500）。
#
# 這一檔不連網路也不開 docker：`PATH` 最前面放假的 `apt-get`。腳本沒有任何可以調的旗標或環境變數，
# 換掉的是它叫的程式：
#
#   apt-get  照 plan 檔逐次給結束碼（用完就一直給最後一個），把每次的參數記成一行（calls），
#            並把當時 sources 檔裡的每一行 URIs 記成「<第幾次> <子命令> <URI>」（uris）——看得出
#            重跑的 update、install 是在換來源之前還是之後
#
# sources 檔是規格自己的暫存檔，照 Debian bookworm 的 deb822 寫法：兩段，URI 是
# http://deb.debian.org/debian 與 http://deb.debian.org/debian-security。

MIRROR_PAIR="http://apt-mirror.example/debian http://apt-mirror.example/debian-security"
UPSTREAM_PAIR="http://deb.debian.org/debian http://deb.debian.org/debian-security"

setup() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../../.." && pwd)"
  SCRIPT="${REPO_ROOT}/script/apt_install.sh"
  WORK="${BATS_TEST_TMPDIR}"
  BIN="${WORK}/bin"
  SOURCES="${WORK}/debian.sources"
  mkdir -p "${BIN}"
  fresh

  fake apt-get <<'SH'
printf '%s\n' "$*" >>"${WORK}/calls"
nth="$(wc -l <"${WORK}/calls")"
nth="$((nth))"
while read -r key uri; do
  if [[ "${key}" == "URIs:" ]]; then
    printf '%s %s %s\n' "${nth}" "$1" "${uri}" >>"${WORK}/uris"
  fi
done <"${SOURCES}"
code="$(sed -n "${nth}p" "${WORK}/plan")"
[[ -n "${code}" ]] || code="$(tail -n 1 "${WORK}/plan")"
exit "${code}"
SH
}

# fresh：清掉紀錄，sources 檔回到基底映像的樣子。
fresh() {
  : >"${WORK}/calls"
  : >"${WORK}/uris"
  cat >"${SOURCES}" <<'DEB822'
Types: deb
URIs: http://deb.debian.org/debian
Suites: bookworm bookworm-updates
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg

Types: deb
URIs: http://deb.debian.org/debian-security
Suites: bookworm-security
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
DEB822
}

# fake <名字>：標準輸入是本體。
fake() {
  {
    printf '#!/usr/bin/env bash\nWORK=%q\nSOURCES=%q\n' "${WORK}" "${SOURCES}"
    cat
  } >"${BIN}/$1"
  chmod +x "${BIN}/$1"
}

# plan <結束碼>…：假 apt-get 逐次給的結束碼。
plan() {
  printf '%s\n' "$@" >"${WORK}/plan"
}

# install_with <鏡像主機>：裝 pkg-a、pkg-b。外層的 timeout 是規格自己的保險。
install_with() {
  run env -i PATH="${BIN}:${PATH}" HOME="${WORK}" timeout 15 "${SCRIPT}" "${SOURCES}" "$1" pkg-a pkg-b
  printf '結束碼 %s，apt-get 依序 [%s]，輸出：\n%s\n' "${status}" "$(subcommands)" "${output}"
}

# apt-get 每一次的子命令，依序以空白隔開。
subcommands() {
  awk '{ print $1 }' "${WORK}/calls" | paste -sd' ' -
}

# uris_at <第幾次>：那一次 apt-get 被叫時，sources 檔裡的 URI，依序以空白隔開。
uris_at() {
  awk -v n="$1" '$1 == n { print $3 }' "${WORK}/uris" | paste -sd' ' -
}

# lines_with <片段>…：輸出裡同時含有每一個片段的行。
lines_with() {
  local line fragment hit
  while IFS= read -r line; do
    hit=1
    for fragment in "$@"; do
      if [[ "${line}" != *"${fragment}"* ]]; then hit=0; fi
    done
    if ((hit)); then printf '%s\n' "${line}"; fi
  done <<<"${output}"
  return 0
}

# Dockerfile.test-tools 的指令：拿掉註解行，續行併成一條。
instructions() {
  grep -vE '^[[:space:]]*#' "${REPO_ROOT}/docker/Dockerfile.test-tools" \
    | awk '{ if (sub(/\\[[:space:]]*$/, "")) { printf "%s", $0 } else { print } }'
}

@test "update 成功、install 失敗：換成 deb.debian.org，重跑 update 與 install，第二次裝起來就以 0 結束（#500）" {
  plan 0 100 0 0

  install_with apt-mirror.example

  [ "$(subcommands)" = "update install update install" ]
  [ "${status}" -eq 0 ]
}

@test "update 失敗：換成 deb.debian.org，重跑 update 與 install，裝起來就以 0 結束（#500）" {
  plan 100 0 0

  install_with apt-mirror.example

  [ "$(subcommands)" = "update update install" ]
  [ "${status}" -eq 0 ]
}

@test "換來源之後重跑的 update 與 install：/debian 與 /debian-security 兩組都指向 deb.debian.org（#500）" {
  plan 0 100 0 0

  install_with apt-mirror.example

  [ "$(uris_at 3)" = "${UPSTREAM_PAIR}" ]
  [ "$(uris_at 4)" = "${UPSTREAM_PAIR}" ]
}

@test "兩個來源都裝不起來：結束碼非 0，同一行指名兩個來源各自哪一步、結束碼多少，並寫出下一步（#500）" {
  # 鏡像那一次 install 以 100 結束，deb.debian.org 那一次 update 以 7 結束。
  plan 0 100 7

  install_with apt-mirror.example

  [ "${status}" -ne 0 ]
  [ -n "$(lines_with apt-mirror.example 'apt-get install 以 100 結束' deb.debian.org 'apt-get update 以 7 結束')" ]
  [[ "${output}" == *"下一步："* ]]
}

@test "鏡像那一次就裝起來：不換來源，update、install 各一次（#500）" {
  plan 0 0

  install_with apt-mirror.example

  [ "$(subcommands)" = "update install" ]
  [ "${status}" -eq 0 ]
  [ "$(sed -n 2p "${WORK}/calls")" = "install -y --no-install-recommends pkg-a pkg-b" ]
  [ "$(uris_at 1)" = "${MIRROR_PAIR}" ]
  [ "$(uris_at 2)" = "${MIRROR_PAIR}" ]
}

@test "走到備援時印一行：哪一個來源、哪一步、結束碼多少、換成 deb.debian.org（#500）" {
  plan 0 100 0 0

  install_with apt-mirror.example

  [ -n "$(lines_with apt-mirror.example 'apt-get install 以 100 結束' '換成 deb.debian.org')" ]

  fresh
  plan 7 0 0

  install_with apt-mirror.example

  [ -n "$(lines_with apt-mirror.example 'apt-get update 以 7 結束' '換成 deb.debian.org')" ]
}

@test "鏡像主機就是 deb.debian.org 而裝不起來：不再試同一台，結束碼非 0，說明沒有別的來源可換（#500）" {
  plan 0 100

  install_with deb.debian.org

  [ "${status}" -ne 0 ]
  [ "$(subcommands)" = "update install" ]
  [[ "${output}" == *"沒有別的來源可換"* ]]
  [[ "${output}" == *"下一步："* ]]
}

@test "參數少於三個：以 2 結束並印用法，不叫 apt-get（#500）" {
  plan 0

  run env -i PATH="${BIN}:${PATH}" HOME="${WORK}" timeout 15 "${SCRIPT}" "${SOURCES}" apt-mirror.example

  [ "${status}" -eq 2 ]
  [[ "${output}" == *"用法："* ]]
  [ ! -s "${WORK}/calls" ]
}

@test "Dockerfile.test-tools 的兩層 apt 都經過 apt_install.sh，沒有一行直接叫 apt-get update 或 apt-get install（#500）" {
  [ "$(instructions | grep -cE '(^|[^[:alnum:]_-])apt-get([[:space:]]+-[^[:space:]]+)*[[:space:]]+(update|install)([[:space:]]|$)')" -eq 0 ]
  [ "$(instructions | grep '^RUN' | grep -oF 'apt_install.sh' | wc -l)" -eq 2 ]
  [ "$(instructions | grep '^RUN' | grep -F 'apt_install.sh' | grep -cvF 'apt_install.sh /etc/apt/sources.list.d/debian.sources "${APT_MIRROR}"')" -eq 0 ]
}

@test "鏡像主機名裡含有 deb.debian.org、sources 已經指向它（第二層的情況）：URI 不被再換一次（#500）" {
  # cdn-fastly.deb.debian.org 是 deb.debian.org 的別名之一。第一層已經把 sources 指向它，第二層再呼叫一次：
  # 只換「://deb.debian.org/」整段的話不會碰到它；換子字串的話會變成 cdn-fastly.cdn-fastly.deb.debian.org。
  sed -i 's|://deb.debian.org/|://cdn-fastly.deb.debian.org/|' "${SOURCES}"
  plan 0 0

  install_with cdn-fastly.deb.debian.org

  [ "$(uris_at 1)" = "http://cdn-fastly.deb.debian.org/debian http://cdn-fastly.deb.debian.org/debian-security" ]
  [ "$(uris_at 2)" = "http://cdn-fastly.deb.debian.org/debian http://cdn-fastly.deb.debian.org/debian-security" ]
}
