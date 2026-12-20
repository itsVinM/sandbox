# sandbox

A C++20 Linux command runner that executes programs inside kernel-isolated
containers. It takes a command directly on the CLI; it does not depend on a
broker or Redis.

## Isolation
- **Namespaces**: User, PID, mount, IPC, UTS, and network namespaces
- **cgroups v2**: Enforced memory, CPU, and process-count limits
- **Filesystem**: Executes inside a required root filesystem and mounts a
  private `/proc`
- **seccomp BPF**: A syscall allowlist is installed before executing the command
- **Networking**: Isolated by default; `--host-network` shares the host network

This uses Linux kernel container isolation, not a hardware virtual machine. Run
it on Linux; on macOS, use a Linux VM to host the sandbox.

## Quick Start
```sh
# Build
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build

# Run unit tests
ctest --test-dir build --output-on-failure

# Prepare a minimal Linux root filesystem with /bin/sh and /proc.
# (Use any trusted distro rootfs; for example, an extracted Debian minbase.)
sudo mkdir -p ./rootfs/proc

# Run a command directly (requires cgroup v2 and Linux namespace support)
sudo ./build/sandbox --rootfs ./rootfs -- /bin/sh -c 'echo hello'
```

## Code Layout
- `include/`: Public types and component interfaces
- `src/`: CLI entry point and implementations for sandboxing, monitoring,
  metrics, and process supervision
- `tests/`: C++ unit/smoke tests and CLI integration tests

Reusable bounded-history handling is templated. Background health and resource
polling uses stoppable `std::jthread`s.

## Requirements
- Linux with cgroup v2 at `/sys/fs/cgroup`, user namespaces enabled, and
  permission to configure cgroups
- libseccomp, CMake ≥ 3.20, C++20 compiler

## Notes
- Commands are executed directly; pass `/bin/sh -c '...'` only when shell
  interpretation is needed.
- The root filesystem must be a separate directory containing the command and
  its runtime dependencies, plus an existing `proc/` directory.
- Dockerfile and Compose configuration provide reproducible builds and
  privileged Linux integration tests.
