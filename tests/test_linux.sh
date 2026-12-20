#!/usr/bin/env bash
# Functional test for the sandbox on Linux. Runs inside the privileged
# `test` service: `docker compose run --rm test`.
# 1. Builds the full project (unit tests + sandbox executable) with CMake.
# 2. Runs ctest.
# 3. Runs the pytest command-line suite.
# 4. Compiles & runs a smoke test that exercises the real Sandbox API
#    (CLONE_NEWPID, CLONE_NEWNET, cgroups v2, seccomp, pipes).
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"

echo "== building project (cmake/ninja) =="
cmake -S "$root" -B "$root/build" -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build "$root/build" --parallel

echo "== ctest =="
ctest --test-dir "$root/build" --output-on-failure

echo "== prepare minimal root filesystem =="
rootfs="$root/build/test-rootfs"
mkdir -p "$rootfs/bin" "$rootfs/proc"
shell="$(readlink -f /bin/sh)"
cp "$shell" "$rootfs/bin/sh"
ldd "$shell" | awk '/=> \// {print $3} /^\// {print $1}' | while read -r library; do
    install -D "$library" "$rootfs$library"
done

echo "== pytest (sandbox command-line e2e) =="
SANDBOX_REQUIRE_EXEC=1 SANDBOX_ROOTFS="$rootfs" \
    python3 -m pytest "$root/tests/python" -v

echo "== sandbox_smoke (real namespaces/cgroup/seccomp) =="
g++ -std=c++20 -I "$root/include" "$root/tests/smoke.cpp" \
    "$root/src/sandbox.cpp" -o /tmp/sandbox_smoke -lseccomp -pthread
SANDBOX_ROOTFS="$rootfs" /tmp/sandbox_smoke

echo "== built sandbox executable =="
"$root/build/sandbox" --help

echo "ALL LINUX TESTS DONE"