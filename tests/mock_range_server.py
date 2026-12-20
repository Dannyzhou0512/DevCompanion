"""Serve deterministic bytes on loopback for manual download-sentinel acceptance."""
import argparse
import hashlib
import re
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer


DATA = bytes(range(256)) * 4096
MODES = ("normal", "disconnect", "etag_change", "shrink", "range_416")
LAST_MODIFIED = "Wed, 01 Jan 2025 00:00:00 GMT"


class RangeHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send_metadata(self, status, length, etag, content_range=None):
        self.send_response(status)
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", LAST_MODIFIED)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if content_range:
            self.send_header("Content-Range", content_range)
        self.end_headers()

    def serve_data(self, head=False):
        if self.path != "/data":
            self.send_error(404)
            return
        mode, interrupted = self.server.mode, self.server.interrupted
        data = DATA[:len(DATA) // 4] if interrupted and mode == "shrink" else DATA
        etag = '"fixture-v2"' if interrupted and mode == "etag_change" else '"fixture-v1"'
        size = len(data)
        range_header = self.headers.get("Range")
        if range_header is not None:
            match = re.fullmatch(r"bytes=(\d{1,12})-(\d{0,12})", range_header)
            if match:
                start = int(match[1])
                end = min(int(match[2]), size - 1) if match[2] else size - 1
            if (interrupted and mode == "range_416") or not match or not start <= end:
                self.send_metadata(416, 0, etag, f"bytes */{size}")
                return
            self.send_metadata(206, end - start + 1, etag, f"bytes {start}-{end}/{size}")
            if not head:
                self.wfile.write(data[start:end + 1])
            return
        self.send_metadata(200, size, etag)
        if head:
            return
        if mode == "normal" or interrupted:
            self.wfile.write(data)
            return

        self.server.interrupted = True
        self.wfile.write(data[:size // 2])
        self.wfile.flush()
        self.close_connection = True
        self.connection.shutdown(socket.SHUT_WR)

    def do_HEAD(self):
        self.serve_data(head=True)

    def do_GET(self):
        self.serve_data()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=MODES, default="disconnect",
                        help="normal serves the entire file; other modes interrupt the first full GET")
    parser.add_argument("--port", type=int, default=8765, help="loopback port, or 0 for an available port")
    args = parser.parse_args()
    with HTTPServer(("127.0.0.1", args.port), RangeHandler) as server:
        server.mode = args.mode
        server.interrupted = False
        print(f"URL http://127.0.0.1:{server.server_port}/data", flush=True)
        print(f"MODE {args.mode} | BYTES {len(DATA)} | HALF {len(DATA) // 2}", flush=True)
        print(f"SHA256 {hashlib.sha256(DATA).hexdigest()}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
