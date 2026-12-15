#!/usr/bin/env bash
#
# bash 3.2 lint。使用者會用到的腳本用了 bash 3.2 不支援的寫法就失敗（#562）。
#
# macOS 內建的 bash 是 3.2。`just docker …` 轉給的腳本與它們的 hook 是使用者在自己的電腦上跑的，要在那上面
# 跑得動，macOS 才不必另裝 bash。測試映像裡沒有 bash 3.2（test/bats/unit/githook.bats 開頭），CI 不能實際用
# 3.2 執行，所以用靜態檢查擋。
#
# 掃描範圍由 script/justfile.docker 推出：recipe 本體裡寫到的每一支 script/<名>.sh，加上 script/hooks/pre/<名>.sh、
# script/hooks/post/<名>.sh（存在才掃）與 script/hooks/dispatch.sh。開發用的腳本（test.sh、lint_*、ci_* 等）不在
# 範圍裡：它們只在容器或開發者的機器上跑，可以用 bash 4 以上。
#
# 規則清單的依據是 bash 的版本紀錄（Chet Ramey 的 NEWS 與 CHANGES），不是在主機上實測（協調工作階段 2026-12-15
# 定，#562 本文）。每一項都是 3.2 之後才加入的；括號裡是加入的版本：
#
#   mapfile、readarray（4.0）               關聯陣列 declare／local -A（4.0）
#   case 的 ;;& 與 ;&（4.0）                |&（4.0）、&>>（4.0）、coproc（4.0）
#   wait -n（4.3）                          {名}> 自動配 fd（4.1）
#   ${x,,}、${x^^}（4.0）                   declare／local -l／-u（4.0）、-g（4.2）、-n（4.3）
#   ${x@…}（4.4）                           負數陣列索引（4.2）
#   $EPOCHSECONDS（5.0）                    printf '%(…)T'（4.2）
#   shopt -s globstar（4.0）、lastpipe（4.2） [[ -v（4.2）
#   空陣列在 set -u 下展開（4.4 才不報未設定變數；CHANGES 的 bash-4.4-rc2 一節）
#
# local 的選項沿用 declare 那幾項的版本：bash 手冊 local 一節寫「The option can be any of the options accepted by
# `declare`.」（Bash Reference Manual 5.3，https://tiswww.case.edu/php/chet/bash/bashref.html#index-local）。
#
# 空陣列：每一個 ${名[@]}、${名[*]} 都要用 + 保護（${名[@]+"${名[@]}"}）；取長度 ${#名[@]}、取索引 ${!名[@]} 不算。
# 例外清單（檔案＋陣列名，不比行號）：readonly 而且字面上就有值的陣列，以及前一行先用數量判斷保護的展開。
#
# 只看程式行：整行註解、heredoc 的內文不掃；以反斜線續行的實體行併回同一邏輯行（同 lint_portability.sh）。
set -euo pipefail

usage() {
  cat <<'USAGE'
用法：script/lint_bash32.sh [<repo 根目錄>]

  <repo 根目錄>  預設是這支腳本所在的 repo。掃描範圍由它底下的 script/justfile.docker 推出。

  fail  使用者會用到的腳本用了 bash 3.2 不支援的寫法，或沒有保護的空陣列展開
USAGE
}

# 檔案＋陣列名：這幾處的空陣列展開不會遇到空陣列。
_exceptions() {
  cat <<'LIST'
script/hooks/post/run.sh WRITER
script/hooks/pre/run.sh found
LIST
}

# 名稱<TAB>延伸正規式。
_rules() {
  cat <<'RULES'
mapfile／readarray（bash 4.0）	(^|[;&|[:space:]({])(mapfile|readarray)([[:space:]]|$)
關聯陣列 -A（bash 4.0）	(^|[;&|[:space:]({])(declare|local|typeset)[[:space:]]+-[[:alpha:]]*A
declare／local -l／-u（4.0）、-g（4.2）、-n（4.3）	(^|[;&|[:space:]({])(declare|typeset|local)[[:space:]]+-[[:alpha:]]*[lugn]
case 的 ;;& 或 ;&（bash 4.0）	;;?&
|&（bash 4.0）	(^|[^|])\|&
&>>（bash 4.0）	&>>
coproc（bash 4.0）	(^|[;&|[:space:]({])coproc([[:space:]]|$)
wait -n（bash 4.3）	(^|[;&|[:space:]({])wait[[:space:]]+-[[:alpha:]]*n
{名}> 自動配 fd（bash 4.1）	\{[A-Za-z_][A-Za-z0-9_]*\}[<>]
${x,,}、${x^^}（bash 4.0）	\$\{[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?(\^|,)
${x@…}（bash 4.4）	\$\{[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?@[A-Za-z]
負數陣列索引（bash 4.2）	(\$\{[A-Za-z_][A-Za-z0-9_]*|(^|[^A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*)\[-[0-9]
$EPOCHSECONDS（bash 5.0）	EPOCHSECONDS
printf '%(…)T'（bash 4.2）	(^|[^[:alnum:]_])printf[[:space:]].*%\([^)]*\)T
shopt -s globstar（4.0）／lastpipe（4.2）	(^|[^[:alnum:]_])shopt[[:space:]]+-s[[:space:]].*(globstar|lastpipe)
[[ -v（bash 4.2）	\[\[[[:space:]]+-v[[:space:]]
RULES
}

# 掃描範圍：相對於 repo 根目錄的路徑，一行一個。
_targets() {
  local root="$1" name
  {
    grep -oE 'script/[a-z_]+\.sh' "${root}/script/justfile.docker" | sed -e 's#^script/##' -e 's#\.sh$##' |
      sort -u | while IFS= read -r name; do
        printf 'script/%s.sh\n' "${name}"
        printf 'script/hooks/pre/%s.sh\n' "${name}"
        printf 'script/hooks/post/%s.sh\n' "${name}"
      done
    printf 'script/hooks/dispatch.sh\n'
  } | while IFS= read -r name; do
    [[ -f "${root}/${name}" ]] && printf '%s\n' "${name}"
  done
}

# 程式行，各自保留起始行號：略過整行註解與 heredoc 內文，併回反斜線續行。
_code_lines() {
  awk '
    function heredoc_tag(text,    m) {
      if (match(text, /<<-?[[:space:]]*["'"'"']?[A-Za-z_][A-Za-z0-9_]*["'"'"']?/)) {
        m = substr(text, RSTART, RLENGTH)
        strip_tabs = (m ~ /^<<-/)
        gsub(/^<<-?[[:space:]]*/, "", m)
        gsub(/["'"'"']/, "", m)
        return m
      }
      return ""
    }
    {
      if (tag != "") {
        line = $0
        if (strip_tabs) sub(/^\t+/, "", line)
        if (line == tag) tag = ""
        next
      }
      if (buffer == "") {
        if ($0 ~ /^[[:space:]]*#/) next
        start = NR
      }
      line = $0
      if (line ~ /\\[[:space:]]*$/) {
        sub(/\\[[:space:]]*$/, "", line)
        buffer = buffer line " "
        next
      }
      text = buffer line
      printf "%d:%s\n", start, text
      buffer = ""
      found = heredoc_tag(text)
      if (found != "") tag = found
    }
    END { if (buffer != "") printf "%d:%s\n", start, buffer }
  ' "$1"
}

# 一行裡沒有保護的空陣列展開：先剝掉 ${名[@]+"${名[@]}"} 這種保護形式，再找剩下的 ${名[@]}、${名[*]}，印出陣列名。
_unguarded_arrays() {
  sed -E 's/\$\{([A-Za-z_][A-Za-z0-9_]*)\[[@*]\]\+"\$\{\1\[[@*]\]\}"\}//g' |
    grep -oE '\$\{[A-Za-z_][A-Za-z0-9_]*\[[@*]\]\}' |
    sed -E 's/^\$\{([A-Za-z_][A-Za-z0-9_]*)\[.*$/\1/' || true
}

main() {
  case "${1:-}" in -h | --help)
    usage
    return 0
    ;;
  esac
  local root
  root="${1:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)}"

  if [[ ! -f "${root}/script/justfile.docker" ]]; then
    printf 'lint_bash32: %s/script/justfile.docker 不存在，推不出要掃哪些腳本\n' "${root}" >&2
    printf 'lint_bash32: 下一步：以第一個參數指定 repo 的根目錄\n' >&2
    return 1
  fi

  local failures=0 count=0 file code texts name regex hits hit number array
  while IFS= read -r file; do
    count=$((count + 1))
    code="$(_code_lines "${root}/${file}")"
    # 規則比對的是程式本身：「行號:」前綴拿掉，規則裡的 ^ 才是那一行的開頭。命中的是第幾個程式行，再回 code 取行號。
    texts="$(printf '%s\n' "${code}" | sed -E 's/^[0-9]+://')"

    while IFS=$'\t' read -r name regex; do
      [[ -n "${name}" ]] || continue
      hits="$(printf '%s\n' "${texts}" | grep -nE -- "${regex}" | cut -d: -f1 || true)"
      [[ -n "${hits}" ]] || continue
      while IFS= read -r hit; do
        number="$(printf '%s\n' "${code}" | sed -n "${hit}p" | cut -d: -f1)"
        printf 'FAIL  %s:%s  用到 %s，macOS 內建的 bash 3.2 不支援\n' "${file}" "${number}" "${name}" >&2
        printf '      下一步：改成 bash 3.2 也有的寫法\n' >&2
        failures=$((failures + 1))
      done <<<"${hits}"
    done < <(_rules)

    while IFS= read -r hit; do
      [[ -n "${hit}" ]] || continue
      number="${hit%%:*}"
      while IFS= read -r array; do
        [[ -n "${array}" ]] || continue
        if _exceptions | grep -qx -- "${file} ${array}"; then
          continue
        fi
        printf 'FAIL  %s:%s  沒有保護的陣列展開 ${%s[@]}：空陣列在 bash 3.2 的 set -u 下會停\n' \
          "${file}" "${number}" "${array}" >&2
        printf '      下一步：寫成 ${%s[@]+"${%s[@]}"}\n' "${array}" "${array}" >&2
        failures=$((failures + 1))
      done < <(printf '%s\n' "${hit#*:}" | _unguarded_arrays)
    done <<<"${code}"
  done < <(_targets "${root}")

  printf 'lint_bash32: 掃了 %d 支使用者會用到的腳本，%d 處違規\n' "${count}" "${failures}"
  ((failures == 0))
}

main "$@"
