from __future__ import annotations

import http.server
import threading

import pytest


class CaptureServer:
    def __init__(self, status: int = 200):
        self.requests: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                outer.requests.append(
                    {
                        'path': self.path,
                        'content_type': self.headers.get('Content-Type'),
                        'content_encoding': self.headers.get(
                            'Content-Encoding'
                        ),
                        'body': self.rfile.read(length),
                    }
                )
                self.send_response(status)
                self.end_headers()

            def log_message(self, format, *args):
                return

        self._server = http.server.ThreadingHTTPServer(
            ('127.0.0.1', 0), Handler
        )
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f'http://{host}:{port}'

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


@pytest.fixture()
def capture_server():
    return CaptureServer
