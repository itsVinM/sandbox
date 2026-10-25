#!/usr/bin/env python3
"""In-process mock of the broker protocol spoken by src/redis_client.cpp.

The daemon calls its peer "Redis", but the wire format is not RESP. Each
request is a length-prefixed binary frame:

    u32 frame_len | u32 nargs | (u32 arg_len | arg_bytes) * nargs

`frame_len` counts everything after itself (the argument count and the
length-prefixed arguments). A response is a one-byte tag followed by the
tagged payload:

    0 nil
    1 error  : i32 code, u32 msg_len, msg
    2 string : u32 len, bytes
    3 int    : i64
    4 double : f64
    5 array  : u32 count, value*

All integers are little-endian. This server is intentionally dependency-free
so it can run inside pytest, in CI, or as a standalone demo process:

    python3 tests/python/mock_redis.py --port 1234 --demo-job "echo hello"

It implements the command subset the daemon uses plus the small Redis-style
helpers exposed by RedisClient (SET/GET/DEL/LPUSH/RPOP/LRANGE/LLEN).
"""

from __future__ import annotations

import argparse
import socket
import socketserver
import struct
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

MAX_FRAME = 64 * 1024 * 1024  # matches MAX_FRAME in redis_client.cpp
U32 = struct.Struct("<I")
I32 = struct.Struct("<i")
I64 = struct.Struct("<q")
F64 = struct.Struct("<d")

TAG_NIL = 0
TAG_ERROR = 1
TAG_STRING = 2
TAG_INT = 3
TAG_DOUBLE = 4
TAG_ARRAY = 5


class ProtocolError(Exception):
    """The peer sent a frame that doesn't match the wire format."""


class BrokerError(RuntimeError):
    """An error response returned by the broker."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Wire format
# ---------------------------------------------------------------------------


def encode_request(*args: str | int) -> bytes:
    encoded = [str(arg).encode("utf-8") for arg in args]
    body = U32.pack(len(encoded)) + b"".join(
        U32.pack(len(arg)) + arg for arg in encoded
    )
    return U32.pack(len(body)) + body


def decode_request(body: bytes) -> list[str]:
    if len(body) < 4:
        raise ProtocolError("frame too short")

    nargs = U32.unpack_from(body, 0)[0]
    pos = 4
    args: list[str] = []
    for _ in range(nargs):
        if pos + 4 > len(body):
            raise ProtocolError("truncated argument length")
        length = U32.unpack_from(body, pos)[0]
        pos += 4
        if pos + length > len(body):
            raise ProtocolError("truncated argument")
        args.append(body[pos : pos + length].decode("utf-8", errors="replace"))
        pos += length

    if pos != len(body):
        raise ProtocolError("trailing bytes in frame")
    return args


def nil() -> bytes:
    return bytes([TAG_NIL])


def string(value: str) -> bytes:
    data = value.encode("utf-8")
    return bytes([TAG_STRING]) + U32.pack(len(data)) + data


def integer(value: int) -> bytes:
    return bytes([TAG_INT]) + I64.pack(value)


def double(value: float) -> bytes:
    return bytes([TAG_DOUBLE]) + F64.pack(value)


def array(values: list[bytes]) -> bytes:
    return bytes([TAG_ARRAY]) + U32.pack(len(values)) + b"".join(values)


def error(code: int, message: str) -> bytes:
    data = message.encode("utf-8")
    return (
        bytes([TAG_ERROR])
        + I32.pack(code)
        + U32.pack(len(data))
        + data
    )


def decode_response(body: bytes, pos: int = 0) -> tuple[Any, int]:
    if pos >= len(body):
        raise ProtocolError("truncated response")

    tag = body[pos]
    pos += 1

    if tag == TAG_NIL:
        return None, pos

    if tag == TAG_ERROR:
        if pos + 8 > len(body):
            raise ProtocolError("truncated error")
        code = I32.unpack_from(body, pos)[0]
        length = U32.unpack_from(body, pos + 4)[0]
        pos += 8
        if pos + length > len(body):
            raise ProtocolError("truncated error message")
        message = body[pos : pos + length].decode("utf-8", errors="replace")
        raise BrokerError(code, message)

    if tag == TAG_STRING:
        if pos + 4 > len(body):
            raise ProtocolError("truncated string length")
        length = U32.unpack_from(body, pos)[0]
        pos += 4
        if pos + length > len(body):
            raise ProtocolError("truncated string")
        value = body[pos : pos + length].decode("utf-8", errors="replace")
        return value, pos + length

    if tag == TAG_INT:
        if pos + 8 > len(body):
            raise ProtocolError("truncated integer")
        return I64.unpack_from(body, pos)[0], pos + 8

    if tag == TAG_DOUBLE:
        if pos + 8 > len(body):
            raise ProtocolError("truncated double")
        return F64.unpack_from(body, pos)[0], pos + 8

    if tag == TAG_ARRAY:
        if pos + 4 > len(body):
            raise ProtocolError("truncated array length")
        count = U32.unpack_from(body, pos)[0]
        pos += 4
        values: list[Any] = []
        for _ in range(count):
            value, pos = decode_response(body, pos)
            values.append(value)
        return values, pos

    raise ProtocolError(f"unknown response tag {tag}")


# ---------------------------------------------------------------------------
# Broker state
# ---------------------------------------------------------------------------


@dataclass
class Job:
    id: str
    name: str
    target: str
    command: str
    state: str = "queued"
    logs: list[str] = field(default_factory=list)
    exit_code: int | None = None
    duration_ms: int | None = None


class MockRedisServer:
    """A tiny threaded TCP server implementing the daemon's broker protocol."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0,
                 verbose: bool = False) -> None:
        self.host = host
        self._requested_port = port
        self.verbose = verbose

        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._queue: deque[str] = deque()
        self._workers: dict[str, dict[str, str | None]] = {}
        self._values: dict[str, str] = {}
        self._lists: dict[str, deque[str]] = {}
        self._commands: list[list[str]] = []
        self._next_job = 1

        self._server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> "MockRedisServer":
        broker = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                while True:
                    header = self.rfile.read(4)
                    if not header:
                        return
                    if len(header) != 4:
                        return

                    (length,) = U32.unpack(header)
                    if length > MAX_FRAME:
                        return

                    body = self.rfile.read(length)
                    if len(body) != length:
                        return

                    try:
                        args = decode_request(body)
                        if broker.verbose:
                            print(f"[mock-redis] <- {args}", file=sys.stderr, flush=True)
                        response = broker.dispatch(args)
                    except Exception as exc:  # noqa: BLE001 - keep the server alive
                        response = error(1, str(exc))

                    try:
                        self.wfile.write(U32.pack(len(response)) + response)
                        self.wfile.flush()
                    except OSError:
                        return

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = Server((self.host, self._requested_port), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="mock-redis",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def __enter__(self) -> "MockRedisServer":
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("server is not running")
        return self._server.server_address[1]

    @property
    def address(self) -> tuple[str, int]:
        return self.host, self.port

    # -- test/introspection helpers ---------------------------------------

    def submit(self, name: str, command: str, target: str = "local",
               job_id: str | None = None) -> Job:
        with self._lock:
            if job_id is None:
                job_id = f"job-{self._next_job}"
                self._next_job += 1
            if job_id in self._jobs:
                raise ValueError(f"duplicate job id {job_id!r}")
            job = Job(id=job_id, name=name, target=target, command=command)
            self._jobs[job.id] = job
            self._queue.append(job.id)
            return job

    def job(self, job_id: str) -> Job:
        with self._lock:
            return self._jobs[job_id]

    @property
    def jobs(self) -> list[Job]:
        with self._lock:
            return list(self._jobs.values())

    @property
    def workers(self) -> dict[str, dict[str, str | None]]:
        with self._lock:
            return {key: dict(value) for key, value in self._workers.items()}

    @property
    def commands(self) -> list[list[str]]:
        with self._lock:
            return [list(command) for command in self._commands]

    def wait_for(self, predicate: Any, timeout: float = 10.0,
                 interval: float = 0.02) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if predicate():
                    return True
            time.sleep(interval)
        with self._lock:
            return bool(predicate())

    # -- command dispatch --------------------------------------------------

    def dispatch(self, args: list[str]) -> bytes:
        if not args:
            return error(1, "empty command")

        with self._lock:
            self._commands.append(list(args))
            command = args[0].lower()

            if command == "ping":
                return string("PONG")
            if command == "echo":
                return string(" ".join(args[1:]))
            if command == "flushall":
                self._jobs.clear()
                self._queue.clear()
                self._workers.clear()
                self._values.clear()
                self._lists.clear()
                self._next_job = 1
                return string("OK")

            if command == "sandbox register":
                return self._sandbox_register(args)
            if command == "sandbox claim":
                return self._sandbox_claim(args)
            if command == "sandbox release":
                return self._sandbox_release(args)

            if command == "job next":
                return self._job_next()
            if command == "job status":
                return self._job_status(args)
            if command == "job result":
                return self._job_result(args)
            if command == "job log":
                return self._job_log(args)

            if command == "set":
                return self._set(args)
            if command == "get":
                return self._get(args)
            if command == "del":
                return self._del(args)
            if command == "lpush":
                return self._lpush(args)
            if command == "rpop":
                return self._rpop(args)
            if command == "lrange":
                return self._lrange(args)
            if command == "llen":
                return self._llen(args)

        return error(1, f"unknown command '{args[0]}'")

    # -- daemon commands ---------------------------------------------------

    def _sandbox_register(self, args: list[str]) -> bytes:
        if len(args) != 4:
            return error(2, "usage: sandbox register <id> <type> <addr>")
        worker_id, worker_type, addr = args[1:]
        self._workers[worker_id] = {
            "type": worker_type,
            "addr": addr,
            "current_job": None,
        }
        return string("OK")

    def _sandbox_claim(self, args: list[str]) -> bytes:
        if len(args) != 3:
            return error(2, "usage: sandbox claim <id> <job id>")
        worker_id, job_id = args[1:]
        if worker_id not in self._workers:
            return error(2, f"unknown worker '{worker_id}'")
        job = self._jobs.get(job_id)
        if job is None:
            return error(2, f"unknown job '{job_id}'")
        if job.state not in {"queued", "dispatched"}:
            return error(2, f"job '{job_id}' is {job.state}")
        job.state = "claimed"
        self._workers[worker_id]["current_job"] = job_id
        return string("OK")

    def _sandbox_release(self, args: list[str]) -> bytes:
        if len(args) != 2:
            return error(2, "usage: sandbox release <id>")
        worker_id = args[1]
        worker = self._workers.get(worker_id)
        if worker is None:
            return error(2, f"unknown worker '{worker_id}'")
        worker["current_job"] = None
        return string("OK")

    def _job_next(self) -> bytes:
        while self._queue:
            job_id = self._queue.popleft()
            job = self._jobs[job_id]
            if job.state != "queued":
                continue
            job.state = "dispatched"
            return array([
                string(job.id),
                string(job.name),
                string(job.target),
                string(job.command),
                string(""),
            ])
        return nil()

    def _job_status(self, args: list[str]) -> bytes:
        if len(args) != 2:
            return error(2, "usage: job status <id>")
        job = self._jobs.get(args[1])
        if job is None:
            return error(2, f"unknown job '{args[1]}'")
        return string(job.state)

    def _job_result(self, args: list[str]) -> bytes:
        if len(args) != 4:
            return error(2, "usage: job result <id> <exit> <ms>")
        job = self._jobs.get(args[1])
        if job is None:
            return error(2, f"unknown job '{args[1]}'")
        try:
            job.exit_code = int(args[2])
            job.duration_ms = int(args[3])
        except ValueError:
            return error(2, "exit code and duration must be integers")
        job.state = "done"
        return string("OK")

    def _job_log(self, args: list[str]) -> bytes:
        if len(args) != 3:
            return error(2, "usage: job log <id> <line>")
        job = self._jobs.get(args[1])
        if job is None:
            return error(2, f"unknown job '{args[1]}'")
        job.logs.append(args[2][:1000])
        return integer(len(job.logs))

    # -- Redis-style helpers ----------------------------------------------

    def _set(self, args: list[str]) -> bytes:
        if len(args) != 3:
            return error(2, "usage: set <key> <value>")
        self._values[args[1]] = args[2]
        return string("OK")

    def _get(self, args: list[str]) -> bytes:
        if len(args) != 2:
            return error(2, "usage: get <key>")
        value = self._values.get(args[1])
        return nil() if value is None else string(value)

    def _del(self, args: list[str]) -> bytes:
        if len(args) != 2:
            return error(2, "usage: del <key>")
        existed = args[1] in self._values
        self._values.pop(args[1], None)
        self._lists.pop(args[1], None)
        return integer(1 if existed else 0)

    def _lpush(self, args: list[str]) -> bytes:
        if len(args) < 3:
            return error(2, "usage: lpush <key> <value> [value ...]")
        values = self._lists.setdefault(args[1], deque())
        for value in args[2:]:
            values.appendleft(value)
        return integer(len(values))

    def _rpop(self, args: list[str]) -> bytes:
        if len(args) != 2:
            return error(2, "usage: rpop <key>")
        values = self._lists.get(args[1])
        if not values:
            return nil()
        return string(values.pop())

    def _llen(self, args: list[str]) -> bytes:
        if len(args) != 2:
            return error(2, "usage: llen <key>")
        return integer(len(self._lists.get(args[1], ())))

    def _lrange(self, args: list[str]) -> bytes:
        if len(args) != 4:
            return error(2, "usage: lrange <key> <start> <stop>")
        try:
            start, stop = int(args[2]), int(args[3])
        except ValueError:
            return error(2, "start and stop must be integers")

        values = list(self._lists.get(args[1], ()))
        size = len(values)
        if start < 0:
            start += size
        if stop < 0:
            stop += size
        start = max(start, 0)
        stop = min(stop, size - 1)
        if start > stop or start >= size:
            return array([])
        return array([string(value) for value in values[start : stop + 1]])


# ---------------------------------------------------------------------------
# Test client
# ---------------------------------------------------------------------------


class BrokerClient:
    """Minimal client used by the pytest suite."""

    def __init__(self, host: str = "127.0.0.1", port: int = 1234,
                 timeout: float = 5.0) -> None:
        self._socket = socket.create_connection((host, port), timeout=timeout)
        self._socket.settimeout(timeout)

    def close(self) -> None:
        self._socket.close()

    def __enter__(self) -> "BrokerClient":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _read_exact(self, length: int) -> bytes:
        data = b""
        while len(data) < length:
            chunk = self._socket.recv(length - len(data))
            if not chunk:
                raise ConnectionError("broker closed the connection")
            data += chunk
        return data

    def call(self, *args: str | int) -> Any:
        self._socket.sendall(encode_request(*args))
        header = self._read_exact(4)
        (length,) = U32.unpack(header)
        body = self._read_exact(length)
        value, _ = decode_response(body)
        return value


# ---------------------------------------------------------------------------
# Standalone entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mock broker for the devops-sandbox daemon (custom binary protocol).",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=1234)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument(
        "--demo-job",
        action="append",
        default=[],
        metavar="COMMAND",
        help="queue this command after startup (repeatable)",
    )
    parser.add_argument(
        "--demo-target",
        default="local",
        help="target field for --demo-job (default: local)",
    )
    args = parser.parse_args(argv)

    broker = MockRedisServer(args.host, args.port, verbose=args.verbose)
    broker.start()
    for index, command in enumerate(args.demo_job, start=1):
        broker.submit(f"demo-{index}", command, target=args.demo_target)

    print(f"[mock-redis] listening on {args.host}:{broker.port}", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        broker.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
