"""`fetch_tool_http.bats` 用的 127.0.0.1 伺服器（T19、#452）。不是 pytest 規格。

用法：python3 fetch_tool_server.py <目錄>。埠由系統給，寫進 <目錄>/port；每個請求的路徑
（不含查詢字串）逐行附加到 <目錄>/requests。

- /seq/<標籤>/<碼>,<碼>,…：同一個路徑的第 n 次請求回第 n 個碼，超過就一直回最後一個。
  200 的內容是「第 n 次的內容」；618 的狀態列文字是 jwt:expired。
- /redirect/<標籤>：302 到 localhost 的 /seq/<標籤>/618，網址帶查詢字串。
- /hang/<標籤>：回 200 與 10 個位元組，之後不送完，等到對方斷線（最多 60 秒）。
"""

import http.server
import pathlib
import sys
import threading
import urllib.parse
from http import HTTPStatus

REASONS = {618: "jwt:expired"}
HANG_SECONDS = 60


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, directory):
        super().__init__(("127.0.0.1", 0), Handler)
        self.directory = directory
        self.lock = threading.Lock()
        self.seen = {}

    def record(self, path):
        """記下一次請求，回這個路徑之前被請求過幾次。"""
        with self.lock:
            before = self.seen.get(path, 0)
            self.seen[path] = before + 1
            with (self.directory / "requests").open("a", encoding="utf-8") as log:
                log.write(f"{path}\n")
            return before


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        """不印：請求記在 requests 檔。"""

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        before = self.server.record(path)
        kind, label, *rest = path.strip("/").split("/")
        if kind == "redirect":
            self.redirect(label)
        elif kind == "hang":
            self.hang()
        else:
            codes = [int(code) for code in rest[0].split(",")]
            self.answer(codes[min(before, len(codes) - 1)], before + 1)

    def answer(self, code, nth):
        body = f"第 {nth} 次的內容\n".encode()
        self.send_response(code, REASONS.get(code))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, label):
        query = "sig=SIGNATURE-SENTINEL&jwt=JWT-SENTINEL"
        port = self.server.server_address[1]
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", f"http://localhost:{port}/seq/{label}/618?{query}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def hang(self):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Length", "1000000")
        self.end_headers()
        self.wfile.write(b"0123456789")
        self.wfile.flush()
        self.connection.settimeout(HANG_SECONDS)
        try:
            self.rfile.read(1)
        except OSError:
            self.close_connection = True


def main():
    directory = pathlib.Path(sys.argv[1])
    server = Server(directory)
    ready = directory / "port.partial"
    ready.write_text(f"{server.server_address[1]}\n", encoding="utf-8")
    ready.rename(directory / "port")
    server.serve_forever()


if __name__ == "__main__":
    main()
