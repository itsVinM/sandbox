from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _sandbox_binary() -> Path:
    override = os.environ.get("SANDBOX_BIN")
    if override:
        binary = Path(override).expanduser().resolve()
        assert binary.is_file(), f"SANDBOX_BIN does not exist: {binary}"
        return binary

    build_dir = Path(os.environ.get("SANDBOX_BUILD_DIR", REPO_ROOT / "build"))
    binary = build_dir / "sandbox"
    if not binary.exists():
        subprocess.run(
            ["cmake", "-S", str(REPO_ROOT), "-B", str(build_dir),
             "-DCMAKE_BUILD_TYPE=Release"],
            check=True,
        )
        subprocess.run(["cmake", "--build", str(build_dir), "--parallel"], check=True)
    assert binary.is_file(), f"expected sandbox executable at {binary}"
    return binary


@pytest.fixture(scope="session")
def sandbox_bin() -> Path:
    return _sandbox_binary()


def test_cli_help(sandbox_bin: Path) -> None:
    result = subprocess.run([str(sandbox_bin), "--help"], capture_output=True, text=True)
    assert result.returncode == 0
    assert "--rootfs DIR" in result.stdout
    assert "COMMAND [ARG...]" in result.stdout
    assert "redis" not in result.stdout.lower()


def test_cli_requires_rootfs_and_command(sandbox_bin: Path) -> None:
    result = subprocess.run(
        [str(sandbox_bin), "--", "/bin/echo", "not-run"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "--rootfs is required" in result.stderr


@pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("SANDBOX_REQUIRE_EXEC") != "1",
    reason="requires privileged Linux namespace and cgroup support",
)
def test_cli_executes_command_in_rootfs(sandbox_bin: Path) -> None:
    rootfs = os.environ["SANDBOX_ROOTFS"]
    result = subprocess.run(
        [
            str(sandbox_bin),
            "--rootfs", rootfs,
            "--",
            "/bin/sh", "-c", "printf 'isolated-cli-ok\\n'",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "isolated-cli-ok\n"
