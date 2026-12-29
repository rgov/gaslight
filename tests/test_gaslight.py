from __future__ import annotations

import argparse
import gzip
import http.server
import sqlite3
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import gaslight


@pytest.fixture()
def isolated_db(tmp_path: Path):
    db_path = tmp_path / 'test.db'
    conn = gaslight.init_db(str(db_path))
    try:
        yield db_path, conn
    finally:
        if gaslight.db is not None:
            gaslight.db.close()
            gaslight.db = None


@pytest.fixture()
def client(isolated_db):
    with TestClient(gaslight.app) as test_client:
        yield test_client


class _CaptureServer:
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


def test_init_db_creates_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = tmp_path / 'custom.db'
    monkeypatch.setenv('GASLIGHT_DB', str(db_path))
    conn = gaslight.init_db()
    try:
        assert db_path.exists()
        cols = [
            row[1]
            for row in conn.execute('PRAGMA table_info(requests)').fetchall()
        ]
        assert cols == [
            'destination',
            'request',
            'content_type',
            'content_encoding',
        ]
    finally:
        conn.close()
        gaslight.db = None


def test_store_and_push_replays_in_order(
    client: TestClient,
    isolated_db: tuple[Path, sqlite3.Connection],
):
    _, conn = isolated_db
    gql_payload = {
        'operationName': 'identifySession',
        'query': 'mutation identifySession { identifySession }',
        'variables': {'session_secure_id': 's1'},
    }
    otel_payload = gzip.compress(b'\x0a\x04span')

    assert client.post('/public', json=gql_payload).status_code == 200
    assert (
        client.post(
            '/otel/v1/traces',
            content=otel_payload,
            headers={
                'Content-Type': 'application/x-protobuf',
                'Content-Encoding': 'gzip',
            },
        ).status_code
        == 200
    )

    with _CaptureServer() as srv:
        gaslight.cmd_push(
            argparse.Namespace(
                graph_endpoint=f'{srv.base_url}/public',
                otlp_endpoint=f'{srv.base_url}/otel',
            )
        )

    assert [r['path'] for r in srv.requests] == ['/public', '/otel/v1/traces']
    assert srv.requests[0]['content_type'] == 'application/json'
    assert srv.requests[1] == {
        'path': '/otel/v1/traces',
        'content_type': 'application/x-protobuf',
        'content_encoding': 'gzip',
        'body': otel_payload,
    }
    assert conn.execute('SELECT COUNT(*) FROM requests').fetchone()[0] == 0


def test_push_retains_rows_on_upstream_error(
    client: TestClient,
    isolated_db: tuple[Path, sqlite3.Connection],
):
    _, conn = isolated_db
    assert (
        client.post(
            '/otel/v1/traces',
            content=b'{}',
            headers={'Content-Type': 'application/json'},
        ).status_code
        == 200
    )

    with _CaptureServer(status=500) as srv, pytest.raises(SystemExit):
        gaslight.cmd_push(
            argparse.Namespace(
                graph_endpoint=f'{srv.base_url}/public',
                otlp_endpoint=f'{srv.base_url}/otel',
            )
        )

    assert conn.execute('SELECT COUNT(*) FROM requests').fetchone()[0] == 1
