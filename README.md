# sandbox

[![CI](https://github.com/itsVinM/sandbox_cpp20/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/itsVinM/sandbox_cpp20/actions/workflows/ci.yml)
![C++20](https://img.shields.io/badge/C%2B%2B-20-00599C?style=flat&logo=cplusplus&logoColor=white)
![Linux](https://img.shields.io/badge/platform-Linux-FCC624?style=flat&logo=linux&logoColor=black)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?style=flat&logo=docker&logoColor=white)

A C++20 Linux command runner that executes programs inside kernel-isolated containers. It takes a command directly on the CLI; it does not depend on a broker or Redis.

## Isolation

| Layer | Implementation |
|---|---|
| Namespaces | User, PID, mount, IPC, UTS, and network |
| cgroups v2 | Memory, CPU, and process-count limits |
| Filesystem | Required root filesystem with a private `/proc` |
| seccomp BPF | Syscall allowlist installed before execution |
| Networking | Isolated by default; `--host-network` shares the host network |

This uses Linux kernel container isolation, not a hardware VM. Run it on Linux; on macOS, use a Linux VM.

## Quick start

Requires Linux with cgroup v2 at `/sys/fs/cgroup`, user namespaces enabled, permission to configure cgroups, libseccomp, CMake ≥ 3.20, and a C++20 compiler.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build
ctest --test-dir build --output-on-failure

# Rootfs must contain /bin/sh and its runtime dependencies.
sudo mkdir -p ./rootfs/proc
sudo ./build/sandbox --rootfs ./rootfs -- /bin/sh -c 'echo hello'
```

Commands run directly; pass `/bin/sh -c '...'` only when shell interpretation is needed. The Dockerfile and Compose configuration provide reproducible builds and privileged Linux integration tests.

## Layout

- `include/`: public types and component interfaces
- `src/`: CLI and sandboxing, monitoring, metrics, and process supervision
- `tests/`: C++ unit/smoke tests and CLI integration tests

For architecture, the source map, CI, and Docker matrix, see [docs/development.md](docs/development.md).
