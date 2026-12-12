"""從服務行程外面注入故障（#535）：`test_api.py`、`test_web.py` 共用。

不以 `test_` 開頭，pytest 不收集。寫出、還原、記錄的失敗不在測試行程裡替換產品函式，改在共用的檔案
系統上造，同一份規格才能對照指令另起的後端跑（#334 第 5 步）：

- 目標所在的目錄設成不可寫：寫出要先在那個目錄開暫存檔（`io/atomic`），開不了就寫不進去。只讓第 k 份
  寫不進去時，那一份的目標放在自己的子目錄。
- 設定庫的 git hook（設定庫本機設 `core.hooksPath`，只在那一次請求前後）：控制「第 1 份
  寫出成功、之後才失敗」的時機，讓 reset 或 commit 失敗。
  **依賴後端提交時執行 git hooks**：後端改用不跑 hooks 的 git 函式庫時，
  用這些的規格對它會紅（`doc/TEST-PLAN.md` T9）。

以 root 執行時目錄權限擋不住，用目錄權限的規格呼叫 `skip_as_root` 略過。
"""

import contextlib
import os
import pathlib
import shlex
import shutil
import stat
import subprocess
import tempfile

import pytest

SKIP_AS_ROOT = "root 不受目錄權限限制，造不出寫不進去的目標目錄"


def skip_as_root():
    if os.getuid() == 0:
        pytest.skip(SKIP_AS_ROOT)


def own_dir(root, name):
    """在 `root` 底下開一個子目錄，回它相對 `root` 的名字（目標要自己一個目錄時用）。"""
    (pathlib.Path(root) / name).mkdir(exist_ok=True)
    return name


def real_dir(target):
    """寫出時暫存檔開在解析後的真檔所在的目錄（`io/writer`）：訊息裡的目錄是這一個。"""
    return os.path.dirname(os.path.realpath(target))


@contextlib.contextmanager
def restored_mode(directory):
    """離開時把目錄的權限改回進來時的樣子（中間被 hook 改掉也一樣）。"""
    path = pathlib.Path(directory)
    mode = stat.S_IMODE(path.stat().st_mode)
    try:
        yield
    finally:
        path.chmod(mode)


@contextlib.contextmanager
def read_only(directory):
    """這一段裡 `directory` 不可寫：在那裡的目標寫不進去、也還原不了。"""
    with restored_mode(directory):
        pathlib.Path(directory).chmod(0o555)
        yield


@contextlib.contextmanager
def git_hooks(repo, hooks):
    """這一段裡設定庫的 git 跑 `hooks`（hook 名 → sh 內文）。離開時一定把 `core.hooksPath`
    改回原本的值（原本沒設就拿掉）、刪掉 hook 檔：設定庫可能是共用的，
    留著會讓後面的規格也跑到這些 hook。"""
    directory = pathlib.Path(tempfile.mkdtemp(prefix="cm-hooks-"))
    for name, body in hooks.items():
        script = directory / name
        script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        script.chmod(0o755)
    config = ["git", "-C", str(repo), "config", "--local"]
    previous = subprocess.run(
        [*config, "--get", "core.hooksPath"], capture_output=True, text=True, check=False
    ).stdout.strip()
    try:
        subprocess.run([*config, "core.hooksPath", str(directory)], check=True)
        yield directory
    finally:
        if previous:
            subprocess.run([*config, "core.hooksPath", previous], check=True)
        else:
            subprocess.run([*config, "--unset", "core.hooksPath"], check=False)
        shutil.rmtree(directory, ignore_errors=True)
        _restored_hooks(config, previous, directory)


def _restored_hooks(config, previous, directory):
    """核對 hook 真的拿掉了：`core.hooksPath` 回到原本的值（原本沒設就是沒有）、hook 目錄已刪。
    沒還原就讓這一則失敗——不默默過，否則後面用同一份設定庫的規格會跑到這些 hook、連帶紅。"""
    now = subprocess.run(
        [*config, "--get", "core.hooksPath"], capture_output=True, text=True, check=False
    ).stdout.strip()
    if (now, directory.exists()) != (previous, False):
        raise AssertionError(
            f"hook 沒有還原：core.hooksPath 是 {now!r}（原本 {previous!r}），"
            f"hook 目錄 {directory} {'還在' if directory.exists() else '已刪'}"
        )


@contextlib.contextmanager
def read_only_at_second_commit(repo, directory):
    """pre-commit 數這一段裡的第幾筆 commit，第 2 筆時把 `directory` 設成不可寫。

    進版逐份「寫來源複本 → 記錄 → 寫目標」：第 1 份的目標寫出成功；第 2 份記錄時目錄變成不可寫，
    第 2 份寫不進去，回滾還原第 1 份時也寫不回去 → 第 1 份帶「未還原」。依賴後端執行 git hooks。"""
    counter = pathlib.Path(tempfile.mkdtemp(prefix="cm-count-")) / "count"
    count = shlex.quote(str(counter))
    body = (
        f"n=$(($(cat {count} 2>/dev/null || echo 0) + 1))\n"
        f"echo $n > {count}\n"
        f"if [ $n -eq 2 ]; then chmod 555 {shlex.quote(str(directory))}; fi\n"
    )
    try:
        with restored_mode(directory), git_hooks(repo, {"pre-commit": body}):
            yield
    finally:
        shutil.rmtree(counter.parent, ignore_errors=True)


@contextlib.contextmanager
def write_and_reset_refused(repo, target):
    """目標寫不進去、回滾時 `git reset --hard` 也失敗：設定庫沒能退回（單一份的操作只有這樣才會回滾
    未竟）。post-commit 在 commit 之後建 `index.lock`，reset 拿不到 index 鎖。離開時刪掉鎖。
    依賴後端執行 git hooks。"""
    lock = pathlib.Path(repo) / ".git" / "index.lock"
    try:
        with read_only(real_dir(target)), git_hooks(
            repo, {"post-commit": f": > {shlex.quote(str(lock))}\n"}
        ):
            yield
    finally:
        lock.unlink(missing_ok=True)


@contextlib.contextmanager
def commit_refused(repo, read_only=None):
    """commit-msg 記下每次要提交的主旨，以結束碼 1 拒絕這筆 commit；給了 `read_only`，拒絕之前先把
    那個目錄設成不可寫。yield 一個 list，離開時填入被拒的主旨（注入真的觸發了才有）。
    依賴後端執行 git hooks。"""
    log = pathlib.Path(tempfile.mkdtemp(prefix="cm-commit-msg-")) / "subjects"
    chmod = f"chmod 555 {shlex.quote(str(read_only))}\n" if read_only is not None else ""
    body = f'head -n 1 "$1" >> {shlex.quote(str(log))}\n{chmod}exit 1\n'
    subjects = []
    try:
        with contextlib.ExitStack() as stack:
            if read_only is not None:
                stack.enter_context(restored_mode(read_only))
            stack.enter_context(git_hooks(repo, {"commit-msg": body}))
            yield subjects
    finally:
        if log.exists():
            subjects.extend(log.read_text(encoding="utf-8").splitlines())
        shutil.rmtree(log.parent, ignore_errors=True)
