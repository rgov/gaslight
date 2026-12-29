from __future__ import annotations

import argparse
import gzip
import sqlite3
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
        journal_mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
        busy_timeout = conn.execute('PRAGMA busy_timeout').fetchone()[0]
        assert journal_mode.lower() == 'wal'
        assert busy_timeout == 5000
    finally:
        conn.close()
        gaslight.db = None


def test_store_and_push_replays_in_order(
    client: TestClient,
    isolated_db: tuple[Path, sqlite3.Connection],
    capture_server,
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

    with capture_server() as srv:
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
    capture_server,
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

    with capture_server(status=500) as srv, pytest.raises(SystemExit):
        gaslight.cmd_push(
            argparse.Namespace(
                graph_endpoint=f'{srv.base_url}/public',
                otlp_endpoint=f'{srv.base_url}/otel',
            )
        )

    assert conn.execute('SELECT COUNT(*) FROM requests').fetchone()[0] == 1


def test_push_streams_across_multiple_batches(
    isolated_db: tuple[Path, sqlite3.Connection],
    capture_server,
):
    _, conn = isolated_db
    total = gaslight.PUSH_BATCH_SIZE + 5
    for i in range(total):
        gaslight.save_to_db(
            'otel:/v1/traces',
            f'{{"i":{i}}}'.encode(),
            content_type='application/json',
        )

    with capture_server() as srv:
        gaslight.cmd_push(
            argparse.Namespace(
                graph_endpoint=f'{srv.base_url}/public',
                otlp_endpoint=f'{srv.base_url}/otel',
            )
        )

    assert [r['body'] for r in srv.requests] == [
        f'{{"i":{i}}}'.encode() for i in range(total)
    ]
    assert conn.execute('SELECT COUNT(*) FROM requests').fetchone()[0] == 0


@pytest.mark.parametrize('signal', ['traces', 'logs'])
def test_otlp_protobuf_response_and_replay(
    signal: str,
    client: TestClient,
    isolated_db: tuple[Path, sqlite3.Connection],
    capture_server,
):
    _, conn = isolated_db
    payload = gzip.compress(f'\x0a\x04{signal}'.encode())

    resp = client.post(
        f'/otel/v1/{signal}',
        content=payload,
        headers={
            'Content-Type': 'application/x-protobuf',
            'Content-Encoding': 'gzip',
        },
    )
    assert resp.status_code == 200
    assert resp.content == b''
    assert resp.headers['content-type'].startswith('application/x-protobuf')

    with capture_server() as srv:
        gaslight.cmd_push(
            argparse.Namespace(
                graph_endpoint=f'{srv.base_url}/public',
                otlp_endpoint=f'{srv.base_url}/otel',
            )
        )

    assert srv.requests == [
        {
            'path': f'/otel/v1/{signal}',
            'content_type': 'application/x-protobuf',
            'content_encoding': 'gzip',
            'body': payload,
        }
    ]
    assert conn.execute('SELECT COUNT(*) FROM requests').fetchone()[0] == 0


@pytest.mark.parametrize('signal', ['traces', 'logs'])
def test_otlp_json_returns_partial_success(
    signal: str,
    client: TestClient,
):
    resp = client.post(
        f'/otel/v1/{signal}',
        json={'resourceSpans': []},
    )
    assert resp.status_code == 200
    assert resp.json() == {'partialSuccess': {}}
    assert resp.headers['content-type'].startswith('application/json')
