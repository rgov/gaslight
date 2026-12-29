from __future__ import annotations

import argparse
import base64
import functools
import gzip
import hashlib
import http.server
import json
import os
import shlex
import socket
import sqlite3
import subprocess
import threading
import time
import warnings
import zlib
from pathlib import Path

import pytest
import uvicorn

import gaslight

playwright_sync = pytest.importorskip('playwright.sync_api')

WEBAPP_DIR = Path(__file__).resolve().parent / 'webapp'
_WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


def _build_webapp() -> None:
    if not (WEBAPP_DIR / 'node_modules').exists():
        subprocess.run(
            ['npm', 'install', '--no-audit', '--no-fund'],
            cwd=WEBAPP_DIR,
            check=True,
        )
    subprocess.run(['npm', 'run', 'build'], cwd=WEBAPP_DIR, check=True)


def _read_ws_frame(rfile) -> tuple[int, bytes] | None:
    header = rfile.read(2)
    if len(header) < 2:
        return None
    opcode = header[0] & 0x0F
    masked = bool(header[1] & 0x80)
    length = header[1] & 0x7F
    if length == 126:
        length = int.from_bytes(rfile.read(2), 'big')
    elif length == 127:
        length = int.from_bytes(rfile.read(8), 'big')
    mask_key = rfile.read(4) if masked else b''
    payload = rfile.read(length)
    if masked:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _encode_ws_frame(opcode: int, payload: bytes = b'') -> bytes:
    length = len(payload)
    assert length < 126
    return bytes([0x80 | opcode, length]) + payload


class _WebAppHandler(http.server.SimpleHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_GET(self):
        if (
            self.path.startswith('/ws')
            and self.headers.get('Upgrade', '').lower() == 'websocket'
        ):
            key = self.headers['Sec-WebSocket-Key'].strip()
            accept = base64.b64encode(
                hashlib.sha1((key + _WS_GUID).encode()).digest()
            ).decode()
            self.send_response(101, 'Switching Protocols')
            self.send_header('Upgrade', 'websocket')
            self.send_header('Connection', 'Upgrade')
            self.send_header('Sec-WebSocket-Accept', accept)
            self.end_headers()

            while True:
                frame = _read_ws_frame(self.rfile)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x8:  # Close
                    self.wfile.write(_encode_ws_frame(0x8))
                    self.wfile.flush()
                    break
                if opcode == 0x1:  # Text
                    reply = b'echo:' + payload
                    self.wfile.write(_encode_ws_frame(0x1, reply))
                    self.wfile.flush()
            self.close_connection = True
            return

        if self.path.startswith('/api/ping'):
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        super().do_GET()

    def log_message(self, format, *args):
        return


class _GaslightServer:
    def __init__(self, db_path: Path):
        self._conn = gaslight.init_db(str(db_path))
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(('127.0.0.1', 0))
        self.port = self._sock.getsockname()[1]
        self.base_url = f'http://127.0.0.1:{self.port}'

        config = uvicorn.Config(
            gaslight.app,
            log_level='warning',
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run,
            kwargs={'sockets': [self._sock]},
            daemon=True,
        )

    def __enter__(self):
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert self._server.started
        return self

    def __exit__(self, *exc):
        self._server.should_exit = True
        self._thread.join(timeout=5)
        self._sock.close()
        if gaslight.db is not None:
            gaslight.db.close()
            gaslight.db = None


class _CaptureServer:
    def __init__(self):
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
                self.send_response(200)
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


def _decode_session_events(gql_body: bytes) -> bytes:
    payload = json.loads(gql_body)
    op = payload.get('operationName')
    if op in ('PushSessionEvents', 'pushSessionEvents'):
        raw = base64.b64decode(payload['variables']['data'])
        try:
            return zlib.decompress(raw, zlib.MAX_WBITS | 32)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return gql_body


def _wait_for_destinations(
    page, db_path: Path, required: set[str], timeout: float = 15.0
) -> list[tuple]:
    deadline = time.monotonic() + timeout
    rows: list[tuple] = []
    while time.monotonic() < deadline:
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                'SELECT destination, request, content_type, content_encoding '
                'FROM requests ORDER BY rowid ASC'
            ).fetchall()
        seen = {row[0] for row in rows}
        gql_rows = [row[1] for row in rows if row[0] == 'gql']
        gql_ops = {json.loads(body).get('operationName') for body in gql_rows}
        if required.issubset(seen) and {
            'initializeSession',
            'identifySession',
        }.issubset(gql_ops):
            has_ws_replay = any(
                b'hello-from-ws' in _decode_session_events(body)
                for body in gql_rows
            )
            if has_ws_replay:
                return rows
        page.wait_for_timeout(200)
    return rows


def test_real_highlight_sdk_collects_and_replays(tmp_path: Path):
    _build_webapp()
    db_path = tmp_path / 'e2e.db'

    handler = functools.partial(_WebAppHandler, directory=str(WEBAPP_DIR))
    webapp_httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    webapp_thread = threading.Thread(
        target=webapp_httpd.serve_forever, daemon=True
    )
    webapp_thread.start()
    webapp_port = webapp_httpd.server_address[1]
    webapp_http_origin = f'http://127.0.0.1:{webapp_port}'
    webapp_ws_origin = f'ws://127.0.0.1:{webapp_port}'

    gaslight_responses: list[tuple[str, str, int]] = []
    gaslight_failures: list[str] = []
    uncaptured_connections: list[str] = []
    ws_frames_seen: list[str] = []

    try:
        with (
            warnings.catch_warnings(record=True) as caught_warnings,
            _GaslightServer(db_path) as gs,
        ):
            warnings.simplefilter('always')

            def _is_captured_gaslight_url(url: str) -> bool:
                if not url.startswith(gs.base_url):
                    return False
                path = url[len(gs.base_url) :].split('?', 1)[0]
                return path == '/public' or path.startswith('/otel/v1/')

            def _handle_route(route):
                req = route.request
                url = req.url
                if url.startswith((webapp_http_origin, 'blob:', 'data:')):
                    route.continue_()
                    return
                if _is_captured_gaslight_url(url):
                    route.continue_()
                    return
                uncaptured_connections.append(f'{req.method} {url}')
                route.abort()

            launch_kwargs: dict = {'headless': True}
            exe = os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH')
            if exe:
                launch_kwargs['executable_path'] = exe
            extra_args = os.environ.get('PLAYWRIGHT_CHROMIUM_ARGS')
            if extra_args:
                launch_kwargs['args'] = shlex.split(extra_args)

            with playwright_sync.sync_playwright() as p:
                browser = p.chromium.launch(**launch_kwargs)
                context = browser.new_context()
                context.route('**/*', _handle_route)
                # Highlight skips initialization when navigator.webdriver is true.
                context.add_init_script(
                    'Object.defineProperty(navigator, "webdriver", '
                    '{ get: () => false });'
                )
                page = context.new_page()

                def _on_ws(ws):
                    if not ws.url.startswith(webapp_ws_origin):
                        uncaptured_connections.append(f'WS {ws.url}')
                    ws.on(
                        'framesent',
                        lambda data: ws_frames_seen.append(f'sent:{data}'),
                    )
                    ws.on(
                        'framereceived',
                        lambda data: ws_frames_seen.append(f'recv:{data}'),
                    )

                page.on('websocket', _on_ws)
                page.on(
                    'response',
                    lambda r: (
                        gaslight_responses.append(
                            (r.request.method, r.url, r.status)
                        )
                        if r.url.startswith(gs.base_url)
                        else None
                    ),
                )
                page.on(
                    'requestfailed',
                    lambda r: (
                        gaslight_failures.append(
                            f'{r.method} {r.url}: {r.failure}'
                        )
                        if r.url.startswith(gs.base_url)
                        else None
                    ),
                )

                app_url = (
                    f'{webapp_http_origin}/index.html?gaslight={gs.base_url}'
                )
                page.goto(app_url, wait_until='networkidle')
                assert page.locator('#status').text_content() == 'ready'

                page.click('#btn-identify')
                assert page.locator('#status').text_content() == 'identified'

                page.click('#btn-track')
                assert page.locator('#status').text_content() == 'tracked'

                page.click('#btn-span')
                page.wait_for_function(
                    'document.getElementById("status").textContent === "spanned"'
                )

                page.click('#btn-ws')
                page.wait_for_function(
                    'document.getElementById("status").textContent === "ws:echo:hello-from-ws"'
                )

                page.click('#btn-error')
                assert page.locator('#status').text_content() == 'errored'

                # Let Highlight's active session worker flush the recorded
                # WebSocket frames and error before hiding the tab.
                _wait_for_destinations(page, db_path, {'gql'})

                # Trigger page visibility hide so OTLP flushes trace batches.
                page.evaluate(
                    """() => {
                        Object.defineProperty(document, 'visibilityState', {
                            value: 'hidden',
                            configurable: true,
                        });
                        document.dispatchEvent(new Event('visibilitychange'));
                    }"""
                )
                rows = _wait_for_destinations(
                    page, db_path, {'gql', 'otel:/v1/traces'}
                )
                page.close()
                context.close()
                browser.close()

            unexpected_warnings = [
                str(w.message)
                for w in caught_warnings
                if 'Unexpected operation' in str(w.message)
            ]
            assert unexpected_warnings == []
    finally:
        webapp_httpd.shutdown()
        webapp_httpd.server_close()
        webapp_thread.join(timeout=2)

    assert uncaptured_connections == []
    assert gaslight_failures == []
    assert gaslight_responses
    assert all(status == 200 for _, _, status in gaslight_responses)
    assert 'sent:hello-from-ws' in ws_frames_seen
    assert 'recv:echo:hello-from-ws' in ws_frames_seen

    destinations = {row[0] for row in rows}
    assert 'gql' in destinations
    assert 'otel:/v1/traces' in destinations

    gql_ops = [
        json.loads(row[1]).get('operationName')
        for row in rows
        if row[0] == 'gql'
    ]
    assert 'initializeSession' in gql_ops
    assert 'identifySession' in gql_ops
    assert any(
        op
        in {
            'PushPayload',
            'pushPayload',
            'PushSessionEvents',
            'pushSessionEvents',
        }
        for op in gql_ops
    )

    # Replay every captured SDK payload via `gaslight push`.
    gaslight.init_db(str(db_path))
    try:
        with _CaptureServer() as collector:
            gaslight.cmd_push(
                argparse.Namespace(
                    graph_endpoint=f'{collector.base_url}/public',
                    otlp_endpoint=f'{collector.base_url}/otel',
                )
            )
        assert len(collector.requests) >= len(rows)
        replayed_paths = {req['path'] for req in collector.requests}
        assert '/public' in replayed_paths
        assert '/otel/v1/traces' in replayed_paths
        decoded_public = [
            _decode_session_events(req['body'])
            for req in collector.requests
            if req['path'] == '/public'
        ]
        assert any(b'alice@example.com' in body for body in decoded_public)
        assert any(b'hello-from-ws' in body for body in decoded_public)
        assert any(b'echo:hello-from-ws' in body for body in decoded_public)
        assert any(
            b'dummy.fetch'
            in (
                gzip.decompress(req['body'])
                if req['content_encoding'] == 'gzip'
                else req['body']
            )
            for req in collector.requests
            if req['path'] == '/otel/v1/traces'
        )
        assert (
            gaslight.get_db()
            .execute('SELECT COUNT(*) FROM requests')
            .fetchone()[0]
            == 0
        )
    finally:
        if gaslight.db is not None:
            gaslight.db.close()
            gaslight.db = None
