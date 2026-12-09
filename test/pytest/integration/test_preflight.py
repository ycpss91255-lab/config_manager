"""T15 — 啟動前置檢查。測試介面：io/preflight 的 preflight。

契約在做實事之前先自我驗證（不變式 2）：掛載壞掉、清單檔不可解析、來源內容
不存在時立即失敗，而不是等容器起來後才在某個請求裡爆開。

以真實的檔案系統測（io 層），用 tmp_path。
"""

import re

import pytest

from config_manager.io import preflight as preflight_module
from config_manager.core.lintrc import DEFAULT, default_text
from config_manager.io.lintrc import read_lintrc
from config_manager.io.errors import (
    AllowedRootsMissing,
    AllowedRootsUnparsable,
    ConfigListMissing,
    ConfigListUnparsable,
    SourceMissing,
    LintrcUnparsable,
)
from config_manager.io.preflight import preflight

_MINIMAL_LIST = """\
list_version = 1

[defaults.permissions]
owner = "root"
group = "root"
mode = "0644"
"""

_ONE_ENTRY = """\
list_version = 1

[defaults.permissions]
owner = "root"
group = "root"
mode = "0644"

[[files]]
uid      = "mfz3k9q1"
name     = "navigation-params"
hostname = "amr01"
source   = "files/amr01/nav2_params.yaml"
target   = "/opt/robot/config/nav2_params.yaml"
format   = "yaml"
groups   = []
"""


def _write_list(repo, text):
    (repo / "config-list.toml").write_text(text, encoding="utf-8")


def _write_source(repo, relative):
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("max_vel_x: 0.8\n", encoding="utf-8")


# entrypoint 種下的最小白名單設定檔（§7.9, #202）：preflight 一併驗它可解析。
_MINIMAL_ROOTS = "roots_version = 1\n"


def _write_roots(repo, text):
    (repo / "allowed-roots.toml").write_text(text, encoding="utf-8")


def test_missing_config_list_raises_named_exception_naming_the_path(tmp_path):
    # repo 在，清單檔不在。這不是首次啟動——首次啟動時 entrypoint 已經種下它了
    # ——所以是有人刪了它或掛錯路徑（不變式 2：大聲失敗）。
    with pytest.raises(ConfigListMissing) as exc:
        preflight(str(tmp_path))

    assert "config-list.toml" in str(exc.value)


def test_unparsable_config_list_raises_named_exception_with_the_parse_error(tmp_path):
    # 壞掉的 TOML。訊息要帶得出解析器說了什麼，否則操作者只知道「壞了」。
    (tmp_path / "config-list.toml").write_text("list_version = [unclosed\n", encoding="utf-8")

    with pytest.raises(ConfigListUnparsable) as exc:
        preflight(str(tmp_path))

    assert "config-list.toml" in str(exc.value)


def test_minimal_config_list_with_no_entries_passes(tmp_path):
    # 什麼都還沒納管是合法狀態，不是故障——entrypoint 種下的就是這份檔案。
    _write_list(tmp_path, _MINIMAL_LIST)
    _write_roots(tmp_path, _MINIMAL_ROOTS)

    preflight(str(tmp_path))


def test_missing_source_content_raises_named_exception_with_the_ref_and_path(tmp_path):
    # 清單檔說管了某份 config，repo 裡卻沒有它的內容。這是 ADR-00000002 的
    # 「唯一真實來源」被掏空——起得來但每一次 apply 都會失敗，正是不變式 2
    # 要求在啟動時就攔下的狀況。原 T1 的來源存在性移到這裡（#60）。
    _write_list(tmp_path, _ONE_ENTRY)

    with pytest.raises(SourceMissing) as exc:
        preflight(str(tmp_path))

    message = str(exc.value)
    assert "navigation-params@amr01-mfz3k9q1" in message
    assert "files/amr01/nav2_params.yaml" in message


def test_a_bug_inside_load_is_not_relabelled_as_an_unparsable_config_list(
    tmp_path, monkeypatch
):
    # 清單檔完全合法，壞的是 load() 自己。把這種例外重貼成「清單檔無法解析」的話，
    # 三要素每一項都是假的：清單檔沒有無法解析、指向的檔案沒壞、而「下一步」把人
    # 送去改一個沒有問題的東西——那比沒有訊息更糟，因為系統告訴他問題在那裡。
    #
    # 設計 §0.4：捕捉即代表有處理策略，否則應向上拋出。重貼標籤不是處理策略。
    _write_list(tmp_path, _MINIMAL_LIST)

    def explode(_text):
        raise TypeError("'NoneType' object has no attribute 'keys'")

    monkeypatch.setattr(preflight_module, "load", explode)

    with pytest.raises(TypeError):
        preflight(str(tmp_path))


def test_a_config_list_that_does_not_match_the_schema_is_still_named_unparsable(
    tmp_path,
):
    # list_version 該是整數。這是「清單檔真的有問題」，所以仍然要被收成具名例外
    # 並帶上路徑——縮小捕捉範圍不能把這一類一起放掉。
    _write_list(tmp_path, _MINIMAL_LIST.replace("list_version = 1", 'list_version = "一"'))

    with pytest.raises(ConfigListUnparsable) as exc:
        preflight(str(tmp_path))

    assert "config-list.toml" in str(exc.value)


def test_a_config_list_that_fails_its_integrity_checks_is_still_named_unparsable(
    tmp_path,
):
    # 未知欄位是 core/config_list 的具名例外（T1）。它同樣是「清單檔真的有問題」，
    # 而 preflight.main 只接 PreflightError——所以這一類必須在這裡被收起來，
    # 否則使用者的打字錯誤會以 traceback 的形式呈現。
    _write_list(tmp_path, _MINIMAL_LIST + '\nlist_versionn = 2\n')

    with pytest.raises(ConfigListUnparsable) as exc:
        preflight(str(tmp_path))

    assert "config-list.toml" in str(exc.value)


def test_undeployed_target_is_not_a_preflight_failure(tmp_path):
    # 只查來源側。目標尚未部署是合法狀態——「未部署」是 T2 的四種狀態之一，
    # 不是故障；因為目標不存在就拒絕啟動，等於讓系統無法完成第一次 apply。
    _write_list(tmp_path, _ONE_ENTRY)
    _write_source(tmp_path, "files/amr01/nav2_params.yaml")
    _write_roots(tmp_path, _MINIMAL_ROOTS)

    preflight(str(tmp_path))


def test_missing_allowed_roots_raises_named_exception(tmp_path):
    # 清單檔在、白名單設定檔不在。種子後不該發生（entrypoint 已種），所以是有人刪了它或
    # 掛錯路徑——啟動時具名失敗、指名該路徑，而不是等第一次瀏覽才在請求裡爆。
    _write_list(tmp_path, _MINIMAL_LIST)

    with pytest.raises(AllowedRootsMissing) as exc:
        preflight(str(tmp_path))

    assert "allowed-roots.toml" in str(exc.value)


def test_unparsable_allowed_roots_raises_named_exception(tmp_path):
    # 白名單設定檔可解析也是啟動前置檢查的一環（§7.9, #202）：清單檔沒問題，
    # 但白名單設定檔壞掉時仍要在啟動時具名失敗，而不是等第一次瀏覽才爆。
    _write_list(tmp_path, _MINIMAL_LIST)
    _write_roots(tmp_path, "roots_version = [unclosed\n")

    with pytest.raises(AllowedRootsUnparsable) as exc:
        preflight(str(tmp_path))

    assert "allowed-roots.toml" in str(exc.value)


def test_a_non_utf8_config_list_is_named_unparsable_not_a_bare_unicode_error(tmp_path):
    # #248：非 UTF-8 位元組（UnicodeDecodeError，ValueError 子類）先前不被 except OSError／
    # (ParseError, ValidationError, ConfigListError) 接住 → GET /api/configs 熱路徑裸 500。
    (tmp_path / "config-list.toml").write_bytes(b"list_version = 1\nx = \xff\xfe\n")

    with pytest.raises(ConfigListUnparsable):
        preflight_module.read_config_list(str(tmp_path))


def _names_line_and_column(text, line, column):
    """訊息帶「（第 N 行）」（只出現一次，同 JSON 語法錯誤）與「欄 M」（#516）。"""
    has_column = re.search(rf"欄 {column}(?!\d)", text) is not None
    return (f"（第 {line} 行）" in text, has_column, text.count("（第")) == (True, True, 1)


def test_a_non_utf8_config_list_names_the_line_and_column(tmp_path):
    # #516：先前訊息裡只有 Python 的「position 20」，人得自己從檔頭數位元組。
    (tmp_path / "config-list.toml").write_bytes(b"list_version = 1\nx = \xff\xfe\n")

    with pytest.raises(ConfigListUnparsable) as exc:
        preflight_module.read_config_list(str(tmp_path))

    assert _names_line_and_column(str(exc.value), 2, 5)


# ── .lintrc.toml（第 1 層規則的設定檔，#43）────────────────────────────────────


def test_a_repo_without_a_lintrc_uses_the_defaults_and_passes_preflight(tmp_path):
    # 沒有這個檔不是故障：既有的 repo 一個行為都不變。
    _write_list(tmp_path, _MINIMAL_LIST)
    _write_roots(tmp_path, _MINIMAL_ROOTS)

    preflight(str(tmp_path))

    assert read_lintrc(str(tmp_path)) == DEFAULT


def test_the_lintrc_in_the_repo_is_the_one_read(tmp_path):
    _write_list(tmp_path, _MINIMAL_LIST)
    _write_roots(tmp_path, _MINIMAL_ROOTS)
    loosened = default_text().replace('duplicate_key = "error"', 'duplicate_key = "warn"', 1)
    (tmp_path / ".lintrc.toml").write_text(loosened, encoding="utf-8")

    lintrc = read_lintrc(str(tmp_path))

    assert lintrc.formats["yaml"].duplicate_key == "warn"
    assert lintrc.formats["toml"].duplicate_key == "error"


def test_an_unusable_lintrc_fails_preflight_naming_the_file(tmp_path):
    # 它管的是硬擋的第 1 層：壞了不能當成預設值放行，啟動時就具名失敗。
    _write_list(tmp_path, _MINIMAL_LIST)
    _write_roots(tmp_path, _MINIMAL_ROOTS)
    (tmp_path / ".lintrc.toml").write_text('[yaml]\nduplicate_key = "ignore"\n', encoding="utf-8")

    with pytest.raises(LintrcUnparsable) as exc:
        preflight(str(tmp_path))

    assert ".lintrc.toml" in str(exc.value) and "ignore" in str(exc.value)
    assert exc.value.file == str(tmp_path / ".lintrc.toml")


def test_a_non_utf8_lintrc_names_the_line_and_column(tmp_path):
    # #516：先前訊息裡只有 Python 的位元組位移。
    (tmp_path / ".lintrc.toml").write_bytes(b'[yaml]\nx = "\xff"\n')

    with pytest.raises(LintrcUnparsable) as exc:
        read_lintrc(str(tmp_path))

    assert _names_line_and_column(str(exc.value), 2, 6)
