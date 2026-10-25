"""End-to-end tests: real daemon binary + mock broker over TCP.

The daemon is built with CMake and started as a subprocess. On Linux with the
privileges the sandbox needs, the jobs actually execute (set
SANDBOX_REQUIRE_EXEC=1 to require that). On macOS the daemon still runs the
whole control plane, but Sandbox::run() is the documented "not supported" stub,
so the test only asserts the protocol flow and the reported exit status.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mock_redis import MockRedisServer

REPO_ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _build_sandbox() -> Path:
    override = os.environ.get("SANDBOX_BIN")
    if override:
        binary = Path(override).expanduser().resolve()
        assert binary.exists(), f"SANDBOX_BIN does not exist: {binary}"
        return binary

    build_dir = Path(
        os.environ.get("SANDBOX_BUILD_DIR", str(REPO_ROOT / "build"))
    ).expanduser()
    binary = build_dir / "sandbox"
    if not binary.exists():
        subprocess.run(
            [
                "cmake",
                "-S",
                str(REPO_ROOT),
                "-B",
                str(build_dir),
                "-DCMAKE_BUILD_TYPE=Release",
            ],
            check=True,
        )
        subprocess.run(
            ["cmake", "--build", str(build_dir), "--parallel"],
            check=True,
        )
    assert binary.exists(), f"expected daemon binary at {binary}"
    return binary


@pytest.fixture(scope="session")
def sandbox_bin() -> Path:
    return _build_sandbox()


@pytest.fixture()
def broker():
    with MockRedisServer() as server:
        yield server


def _wait_until(predicate, timeout: float = 20.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _stop(process: subprocess.Popen[str]) -> str:
    if process.poll() is None:
        process.send_signal(signal.SIGINT)
    try:
        output, _ = process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        output, _ = process.communicate()
    except ValueError:
        # communicate() was already called (e.g. while building a failure
        # message); its pipes are closed, so there is no new output to read.
        return ""
    return output or ""


@pytest.mark.skipif(sys.platform == "win32", reason="daemon is POSIX-only")
def test_daemon_runs_jobs_and_reports_results(broker, sandbox_bin):
    ok_job = broker.submit("ok", "printf 'hello-from-e2e\\n'")
    fail_job = broker.submit("fail", "exit 7")

    metrics_port = _free_port()
    process = subprocess.Popen(
        [
            str(sandbox_bin),
            "--host",
            "127.0.0.1",
            "--port",
            str(broker.port),
            "--id",
            "e2e-worker",
            "--metrics-port",
            str(metrics_port),
            "--no-seccomp",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    try:
        completed = _wait_until(
            lambda: all(job.state == "done" for job in (ok_job, fail_job))
            and broker.workers.get("e2e-worker", {}).get("current_job") is None
        )
        assert completed, (
            f"jobs did not complete; daemon output:\n{_stop(process)}\n"
            f"broker commands: {broker.commands}\n"
            f"jobs: {[(job.id, job.state, job.logs) for job in broker.jobs]}"
        )

        assert broker.workers["e2e-worker"]["type"] == "local"
        assert broker.workers["e2e-worker"]["addr"] == f"127.0.0.1:{broker.port}"

        assert broker.job(ok_job.id).state == "done"
        assert broker.job(fail_job.id).state == "done"
        assert broker.job(ok_job.id).duration_ms is not None
        assert broker.job(fail_job.id).duration_ms is not None

        assert "sandbox: starting execution" in broker.job(ok_job.id).logs
        assert "sandbox: starting execution" in broker.job(fail_job.id).logs

        commands = [command[0] for command in broker.commands]
        assert "sandbox register" in commands
        assert "job next" in commands
        assert "sandbox claim" in commands
        assert "job log" in commands
        assert "job result" in commands
        assert "sandbox release" in commands

        require_exec = os.environ.get("SANDBOX_REQUIRE_EXEC") == "1"
        if require_exec:
            assert broker.job(ok_job.id).exit_code == 0
            assert broker.job(fail_job.id).exit_code == 7
            assert "hello-from-e2e" in "\n".join(broker.job(ok_job.id).logs)
        else:
            # macOS stub (and unprivileged Linux) reports -1 without executing.
            assert broker.job(ok_job.id).exit_code in (0, -1)
            assert broker.job(fail_job.id).exit_code in (7, -1)
    finally:
        output = _stop(process)

    assert "registered" in output
    assert "shutting down" in output
