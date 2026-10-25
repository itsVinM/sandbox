# sandbox

A C++20 Linux job-execution daemon that runs untrusted shell commands in isolated sandboxes pulled from a TCP broker queue.

## Isolation
- **Namespaces**: PID (`CLONE_NEWPID`), network (`CLONE_NEWNET`) unless enabled
- **cgroups v2**: Per-job limits on memory, CPU and PIDs
- **seccomp BPF**: Minimal allowlist, kills on unknown syscalls
- **I/O streaming**: stdout/stderr piped back to the broker in real-time

## Quick Start
```sh
# Build
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build

# Run with mock broker
python3 tests/python/mock_redis.py --port 1234 --demo-job "echo hello"
./build/sandbox --host 127.0.0.1 --port 1234 --id sandbox-1 --no-seccomp
```

## Requirements
- Linux with cgroup v2 at `/sys/fs/cgroup`
- `CAP_SYS_ADMIN` (or root/privileged)
- libseccomp, CMake ≥ 3.20, C++20 compiler

## Notes
- Binary length-prefixed protocol over TCP (no Redis dependency)
- Prometheus metrics on `:9090/metrics`
- Dockerfile provided for reproducible builds
