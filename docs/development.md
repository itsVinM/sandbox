# sandbox Development Guide

`sandbox` is a C++20 Linux command runner: one process invokes another inside
Linux namespaces, a cgroup v2 limit set, a chrooted root filesystem and a seccomp
BPF allowlist. It is a one-shot CLI, not a daemon or job server. This guide
documents the execution path, the supporting modules, testing/CI, and the
container matrix.

## Architecture

```text
src/main.cpp
  parse_args(): --rootfs, --memory-mb, --cpu-percent, --pids,
                --host-network, -- / --help
        │
        ▼
Sandbox::run(command, args, output_fn)        (src/sandbox.cpp)
  1. validate rootfs (exists, directory, not /, has /proc) and sandbox ID
  2. create /sys/fs/cgroup/devops-<id>-<pid>
     write memory.max, cpu.max, pids.max
  3. create output pipe + parent/child gate pipe
  4. clone(child_entry, stack, flags):
       CLONE_NEWUSER | CLONE_NEWNS | CLONE_NEWIPC | CLONE_NEWUTS |
       CLONE_NEWPID | SIGCHLD [+ CLONE_NEWNET unless --host-network]
  5. parent: write uid_map/gid_map/setgroups, attach child to cgroup,
             release gate, stream output, waitpid, compute exit code/duration
  6. child: wait for gate, make mounts private, mount /proc in rootfs,
            chroot + chdir /, optionally install seccomp allowlist,
            execvp(command, args)
        │
        ▼
cleanup: remove cgroup directory, close pipes, free child stack
```

### Active path

`src/sandbox.cpp` is the implementation used by the CLI. On Linux it validates
the configuration before forking, sets up the cgroup control files, and uses
`clone` with a 1 MiB child stack. The parent maps the user/group IDs into the
new user namespace (`uid_map`, `gid_map`, `setgroups=deny`), writes the child
PID into `cgroup.procs`, then releases the child only after configuration
succeeds. The child mounts a fresh `/proc`, chroots into `--rootfs`, optionally
installs the seccomp filter, and executes the command. The parent collects
combined stdout/stderr through a pipe, waits for the child, and returns
`ExecResult` with exit status (or `128 + signal` when signaled), elapsed
milliseconds, and captured output. The CLI prints output chunks live and maps
internal failures to exit code 125.

The seccomp allowlist is defined in `src/sandbox.cpp` (`install_allowlist`):
`SCMP_ACT_KILL` by default, then explicit `SCMP_ACT_ALLOW` entries for the
syscalls needed by the runner, followed by `PR_SET_NO_NEW_PRIVS` before loading
the filter. `src/seccomp.cpp` contains a separate, smaller
`Seccomp::install_default_filter()` helper that is not called by
`Sandbox::run`; the active path is the one in `sandbox.cpp`.

The non-Linux `#else` branch returns an error explaining that sandboxing is
Linux-only; it is compiled by the cross-compile checks. A `SandboxConfig` can
also disable seccomp (`enable_seccomp = false`) and enable host networking;
the CLI exposes `--host-network` but not a seccomp-off flag.

### Isolation layers

| Layer | Implementation |
|---|---|
| User namespace | `CLONE_NEWUSER`, parent-written uid/gid maps |
| PID / mount / IPC / UTS | `CLONE_NEWPID`, `CLONE_NEWNS`, `CLONE_NEWIPC`, `CLONE_NEWUTS` |
| Network | `CLONE_NEWNET` unless `--host-network` |
| Filesystem | required rootfs, private mount propagation, new `/proc`, `chroot` |
| cgroups v2 | `memory.max`, `cpu.max`, `pids.max` |
| seccomp BPF | default-kill allowlist installed before `execvp` |

The host root filesystem is never accepted as `--rootfs`, and the rootfs must
already contain a `/proc` directory. This is kernel container isolation, not a
hardware virtual machine.

### Supporting component modules

The repository also contains a set of reusable C++ components that are compiled
into the `sandbox` target but are **not wired into the CLI execution path**:

- `metrics.cpp`: Prometheus/JSON metric rendering and a small HTTP server;
- `log_aggregator.cpp`: bounded in-memory log search/filtering;
- `health_monitor.cpp`: periodic health-check thread using `std::jthread`;
- `resource_monitor.cpp`: `/proc`-based resource sampling and alerts;
- `process_supervisor.cpp`: process lifecycle/restart scaffolding;
- `bounded_history.hpp`, `result.hpp`: bounded deque helper and a
  `Result<T>`/`Error` type used by CLI argument parsing and these modules.

Only `sandbox.cpp` + the CLI path implement the actual isolation behavior. The
C++ unit tests currently exercise `MetricsExporter`, `LogAggregator` and
`append_bounded`; runtime sandbox behavior is covered by the functional test
scripts instead.

## Code map

| Path | Responsibility |
|---|---|
| `src/main.cpp` | CLI argument parsing, usage text, output streaming, exit codes |
| `src/sandbox.cpp` | cgroup setup, clone/user mapping/chroot/seccomp, process I/O, cleanup |
| `include/sandbox.hpp`, `include/result.hpp` | sandbox configuration/API and `Result<T>` error handling |
| `src/seccomp.cpp` | standalone seccomp helper not used by `Sandbox::run` |
| `src/metrics.cpp`, `log_aggregator.cpp`, `health_monitor.cpp`, `resource_monitor.cpp`, `process_supervisor.cpp` | supporting component modules (see note above) |
| `include/*.hpp` | component headers and helper types |
| `tests/test_main.cpp` | C++ unit tests for metrics/log helpers |
| `tests/python/test_sandbox_cli.py` | pytest CLI checks (help, validation, optional privileged exec) |
| `tests/smoke.cpp` | real sandbox smoke tests (seccomp on/off, exit codes) |
| `tests/test_linux.sh` | privileged Linux workflow: build, ctest, pytest, smoke |
| `tests/cross_stub_main.cpp` | non-Linux stub compile/link check for cross targets |
| `Dockerfile`, `compose.yaml` | multi-stage build/cross-check images and test services |

## Local development

Requirements for the real runner: Linux with cgroup v2 mounted at
`/sys/fs/cgroup`, user namespaces enabled, permission to create cgroups (run
as root or a suitably delegated user), `libseccomp` development headers
(`libseccomp-dev`), CMake ≥ 3.20 and a C++20 compiler. macOS can compile and
run argument/validation checks, but the runtime path is stubbed; use a Linux
VM or container for real isolation testing.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build
ctest --test-dir build --output-on-failure

# Minimal rootfs must contain /bin/sh + its libraries and a /proc directory
sudo mkdir -p ./rootfs/proc
sudo ./build/sandbox --rootfs ./rootfs -- /bin/sh -c 'echo hello'

./build/sandbox --help
SANDBOX_BIN=./build/sandbox python3 -m pytest tests/python -v
```

The CLI returns `2` for usage/configuration errors, `125` when the sandbox
itself fails, and otherwise the command's exit code. Place only the minimal
runtime in the rootfs; the sandbox bind-mounts nothing from the host and mounts
a fresh `/proc`. The `ctest` target runs only the C++ unit tests; the Python
suite skips the execution test unless `SANDBOX_REQUIRE_EXEC=1` and a valid
`SANDBOX_ROOTFS` are set. To run the full Linux workflow inside a privileged
container, see the Compose `test` service below.

## CI (`.github/workflows/ci.yml`)

The workflow runs on pushes to `main`, pull requests and manual dispatch, with
four jobs (all on `ubuntu-latest`):

1. **`matrix`** (`fail-fast: false`) builds three Docker targets with
   `docker/build-push-action@v6`, no push, using GitHub Actions cache:
   - `native`: builds the project with CMake/Ninja and runs `ctest` inside the
     image build;
   - `cross-win`: compiles `sandbox.cpp` + the stub with mingw-w64;
   - `cross-mac`: compiles them with Zig targeting `x86_64-macos`.
2. **`functional`**: verifies `/sys/fs/cgroup` is cgroup v2, then runs
   `docker compose run --rm test` on the runner VM. That service is privileged
   because the test creates namespaces and writes cgroup files; it runs
   `tests/test_linux.sh` (build, ctest, pytest e2e, compiled smoke test, CLI
   help).
3. **`image`** (depends on `matrix` and `functional`): builds the `runtime`
   target, loads `devops-sandbox:ci`, and runs `docker run --rm
   devops-sandbox:ci --help` to catch missing runtime libraries/entrypoint
   errors.

The functional job runs on the VM rather than in a GitHub container job
because GitHub's container runner cannot grant the namespaces/cgroup
privileges the sandbox needs; Docker on the VM supplies the privileged test
environment.

## Docker

The `Dockerfile` is a multi-stage build whose stages double as compile/test
checks:

- **`base`**: Ubuntu 24.04 with `ca-certificates`, `curl`, `file`, `xz-utils`.
- **`native`**: adds build-essential, CMake, Ninja, `libseccomp-dev`, Python 3
  and pytest; copies `CMakeLists.txt`, `include/`, `src/`, `tests/`; configures
  with Ninja, builds, and runs `ctest`. A failing compile or unit test fails the
  image build.
- **`cross-win`**: installs `g++-mingw-w64-x86-64`, compiles the non-Linux stub
  and `sandbox.cpp` with the posix threading model, statically links
  `sandbox.exe`, and verifies the executable with `file`.
- **`cross-mac`**: downloads Zig 0.14.1 (architecture selected from
  `dpkg --print-architecture`), compiles the stub and `sandbox.cpp` for
  `x86_64-macos`, links `sandbox-mac`, and verifies it with `file`. This
  checks the `__APPLE__` compile branches without Apple hardware or an Xcode
  licence.
- **`runtime`**: Ubuntu 24.04 with only `libseccomp2`; copies
  `/src/build/sandbox` and sets `ENTRYPOINT ["/usr/local/bin/sandbox"]` and
  `CMD ["--help"]`. (The Dockerfile comment calls this "the daemon"; the
  binary is the one-shot CLI described above.)

`compose.yaml` defines:

| Service | Profile | Purpose |
|---|---|---|
| `sandbox` | default | Builds/runs the slim CLI image (`--help` by default) |
| `test` | `functional` (explicitly invoked) | Builds the `native` image and runs `tests/test_linux.sh` with `privileged: true` |
| `cross-win` | `matrix` | Builds `cross-win` target; no runtime |
| `cross-mac` | `matrix` | Builds `cross-mac` target; no runtime |

Typical commands:

```sh
docker compose build sandbox
docker compose run --rm sandbox --help

# Functional test (Linux; privileged because namespaces/cgroups are real)
docker compose run --rm test

# Cross-compile matrix (build-time checks)
docker compose --profile matrix build
```

Why Docker here: the isolation tests require Linux kernel features, and the
cross checks need foreign compilers (mingw-w64, Zig's macOS SDK) that would be
painful to install on every developer machine. Docker gives a reproducible
build, keeps the compiler out of the runtime image, and provides the privileged
Linux environment that CI needs for the functional test. The source context is
excluded by `.dockerignore` (`build/`, `.git/`, editor/Python caches), so the
image is built from the checked-in tree and does not carry stale host build
artifacts. The Compose `test` service is intentionally privileged; treat it as
a local/CI test harness, not a production deployment mechanism.
