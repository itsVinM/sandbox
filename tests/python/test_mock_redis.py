"""Protocol-level tests for tests/python/mock_redis.py.

These run anywhere (including macOS and Windows) because they only exercise the
mock broker over a TCP socket. The daemon end-to-end test lives in
test_daemon.py.
"""

from __future__ import annotations

import socket

import pytest

from mock_redis import BrokerClient, BrokerError, MockRedisServer


@pytest.fixture()
def broker():
    with MockRedisServer() as server:
        yield server


@pytest.fixture()
def client(broker):
    with BrokerClient("127.0.0.1", broker.port) as connection:
        yield connection


def test_register_and_full_job_roundtrip(client, broker):
    assert client.call("sandbox register", "worker-1", "local", "127.0.0.1:1") == "OK"
    assert broker.workers["worker-1"]["type"] == "local"

    job = broker.submit("smoke", "printf 'hello\\n'")
    assert client.call("job next") == [job.id, "smoke", "local", "printf 'hello\\n'", ""]

    assert client.call("sandbox claim", "worker-1", job.id) == "OK"
    assert broker.workers["worker-1"]["current_job"] == job.id
    assert client.call("job status", job.id) == "claimed"

    assert client.call("job log", job.id, "line one") == 1
    assert client.call("job log", job.id, "line two") == 2
    assert client.call("job result", job.id, 0, 42) == "OK"
    assert client.call("sandbox release", "worker-1") == "OK"

    recorded = broker.job(job.id)
    assert recorded.state == "done"
    assert recorded.exit_code == 0
    assert recorded.duration_ms == 42
    assert recorded.logs == ["line one", "line two"]
    assert broker.workers["worker-1"]["current_job"] is None
    assert client.call("job status", job.id) == "done"


def test_job_queue_is_fifo_and_returns_nil_when_empty(client, broker):
    first = broker.submit("one", "true")
    second = broker.submit("two", "true")

    assert client.call("job next")[0] == first.id
    assert client.call("job next")[0] == second.id
    assert client.call("job next") is None


def test_unknown_job_is_an_error_response(client):
    with pytest.raises(BrokerError) as caught:
        client.call("job status", "missing")
    assert caught.value.code == 2
    assert "unknown job" in caught.value.message


def test_unknown_command_is_an_error_response(client):
    with pytest.raises(BrokerError) as caught:
        client.call("not-a-command")
    assert caught.value.code == 1
    assert "unknown command" in caught.value.message


def test_redis_style_string_helpers(client):
    assert client.call("set", "key", "value") == "OK"
    assert client.call("get", "key") == "value"
    assert client.call("del", "key") == 1
    assert client.call("get", "key") is None
    assert client.call("del", "key") == 0


def test_redis_style_list_helpers(client):
    assert client.call("lpush", "queue", "a") == 1
    assert client.call("lpush", "queue", "b") == 2
    assert client.call("llen", "queue") == 2
    assert client.call("lrange", "queue", 0, -1) == ["b", "a"]
    assert client.call("rpop", "queue") == "a"
    assert client.call("rpop", "queue") == "b"
    assert client.call("rpop", "queue") is None


def test_empty_unicode_and_newline_payloads(client):
    value = "héllo\nwörld\x00tail"
    assert client.call("set", "payload", value) == "OK"
    assert client.call("get", "payload") == value
    assert client.call("echo", value) == value


def test_multiple_clients_share_state(broker):
    with BrokerClient("127.0.0.1", broker.port) as first:
        assert first.call("set", "shared", "yes") == "OK"

    with BrokerClient("127.0.0.1", broker.port) as second:
        assert second.call("get", "shared") == "yes"


def test_job_log_is_truncated_to_1000_chars(client, broker):
    # The daemon truncates before sending, but making the broker enforce the
    # same limit keeps the fixture honest if a future client forgets.
    job = broker.submit("long", "true")
    client.call("job next")
    client.call("job log", job.id, "x" * 1500)
    assert broker.job(job.id).logs == ["x" * 1000]


def test_malformed_frame_gets_an_error_and_server_survives(broker):
    def read_exact(sock: socket.socket, length: int) -> bytes:
        data = b""
        while len(data) < length:
            chunk = sock.recv(length - len(data))
            if not chunk:
                break
            data += chunk
        return data

    with socket.create_connection(("127.0.0.1", broker.port), timeout=2) as raw:
        # nargs says one argument, but the argument length/payload is missing.
        raw.sendall((3).to_bytes(4, "little") + (1).to_bytes(4, "little"))

        header = read_exact(raw, 4)
        assert len(header) == 4
        length = int.from_bytes(header, "little")
        body = read_exact(raw, length)
        assert len(body) == length
        assert body[0] == 1  # TAG_ERROR

    # A bad connection must not take the broker down.
    with BrokerClient("127.0.0.1", broker.port) as client:
        assert client.call("ping") == "PONG"
