"""照起服務指令的介面起現行的 Python 後端（#531）。

**不是 spec**，是系統規格「起服務指令模式」用的啟動程式（與
`v8_coverage.py` 相同，不以 `test_` 開頭，pytest 不收集它）。
`CM_SYSTEM_START_COMMAND` 設成 `python test/pytest/system/start_backend.py`，
`conftest.py` 在後面接上：

    --repo <設定庫>  --port <埠>  --mode deployment|development
    [--runtime-dir <執行期目錄>]  [--access-log <紀錄檔>]  [--origin <來源>]...

這組旗標就是起服務指令的介面：以後的 Rust 後端（或代理加 Rust）的
啟動指令要收同樣的旗標、同樣的意思。服務只綁 127.0.0.1。
`--access-log` 給了就把每個請求的紀錄行（`api/access_log` 的格式）
逐行附加到那個檔，寫完就 flush，測試端讀檔。
`--origin` 是允許的來源（CORS），可以給多次；沒給用後端的預設
（`test_api.py` 不帶）。`test_web.py` 帶頁面所在的來源：頁面由測試行程裡
的靜態伺服器供應，綁的是隨機埠，不放行它，頁面的每一發請求都被擋（#537）。
這是 #531 那一組之後多出來的旗標，Rust 後端也要收。

不用 `config_manager.api.cli serve`：它設不到執行期目錄
（`create_app` 的 `runtime_dir`），紀錄行也只寫 stderr。
"""

import argparse
from typing import Any

import uvicorn

from config_manager.api.access_log import access_logged
from config_manager.api.routes import create_app
from config_manager.core.roles import MODES

_HOST = "127.0.0.1"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="start_backend")
    parser.add_argument("--repo", required=True, help="設定庫（config-repo）的路徑")
    parser.add_argument("--port", type=int, required=True, help="綁在 127.0.0.1 的埠")
    parser.add_argument("--mode", choices=MODES, required=True, help="開發或部署模式")
    parser.add_argument("--runtime-dir", help="執行期目錄；沒給用後端的預設")
    parser.add_argument("--access-log", help="紀錄行附加到這個檔；沒給不記")
    parser.add_argument("--origin", action="append", help="允許的來源；可給多次")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    options: dict[str, Any] = {}
    if args.runtime_dir is not None:
        options["runtime_dir"] = args.runtime_dir
    if args.origin is not None:
        options["allowed_origins"] = tuple(args.origin)
    app = create_app(args.repo, mode=args.mode, **options)
    if args.access_log is None:
        uvicorn.run(app, host=_HOST, port=args.port, log_level="error")
        return
    with open(args.access_log, "a", encoding="utf-8") as log:

        def write(line: str) -> None:
            log.write(line + "\n")
            log.flush()

        app.add_middleware(access_logged, sink=write)
        uvicorn.run(app, host=_HOST, port=args.port, log_level="error")


if __name__ == "__main__":
    main()
