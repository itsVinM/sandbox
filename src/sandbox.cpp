#include <sandbox.hpp>

#include <chrono>
#include <cerrno>
#include <cstring>
#include <filesystem>
#include <format>
#include <string>
#include <utility>
#include <vector>

#ifdef __linux__
#include <fcntl.h>
#include <sched.h>
#include <seccomp.h>
#include <signal.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace devops {

Sandbox::Sandbox(SandboxConfig config) : config_(std::move(config)) {}

Sandbox::~Sandbox() {
    cleanup();
}

void Sandbox::cleanup() {
#ifdef __linux__
    if (cgroup_created_) {
        rmdir(("/sys/fs/cgroup" + cgroup_path_).c_str());
        cgroup_created_ = false;
    }
    for (int& fd : pipe_fd_) {
        if (fd >= 0) close(fd);
        fd = -1;
    }
#endif
}

#ifdef __linux__
namespace {

constexpr size_t kStackSize = 1024 * 1024;
constexpr const char* kCgroupRoot = "/sys/fs/cgroup";

struct ChildArgs {
    const std::string* rootfs;
    const std::string* command;
    const std::vector<std::string>* arguments;
    int output_read_fd;
    int output_write_fd;
    int gate_read_fd;
    int gate_write_fd;
    bool enable_seccomp;
};

bool write_file(const std::string& path, const std::string& value) {
    const int fd = open(path.c_str(), O_WRONLY | O_CLOEXEC);
    if (fd < 0) return false;

    size_t written = 0;
    while (written < value.size()) {
        const ssize_t count = write(fd, value.data() + written, value.size() - written);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) {
            const int error = errno;
            close(fd);
            errno = error;
            return false;
        }
        written += static_cast<size_t>(count);
    }
    return close(fd) == 0;
}

std::string system_error(const std::string& operation) {
    return std::format("{}: {}", operation, std::strerror(errno));
}

bool set_cgroup_limits(const std::string& path, const SandboxConfig& config,
                       std::string& error) {
    if (mkdir(path.c_str(), 0755) != 0) {
        error = system_error("create cgroup");
        return false;
    }

    const std::vector<std::pair<std::string, std::string>> controls = {
        {"memory.max", std::to_string(config.memory_limit_bytes)},
        {"cpu.max", std::format("{} {}", config.cpu_quota_us, config.cpu_period_us)},
        {"pids.max", std::to_string(config.pids_limit)},
    };
    for (const auto& [name, value] : controls) {
        if (!write_file(path + "/" + name, value)) {
            error = system_error(std::format("write cgroup control '{}'", name));
            rmdir(path.c_str());
            return false;
        }
    }
    return true;
}

bool map_user_namespace(pid_t pid, std::string& error) {
    const std::string proc_path = std::format("/proc/{}", pid);
    if (!write_file(proc_path + "/setgroups", "deny")) {
        error = system_error("disable setgroups in user namespace");
        return false;
    }
    if (!write_file(proc_path + "/uid_map",
                    std::format("0 {} 1", static_cast<unsigned long>(getuid())))) {
        error = system_error("write user namespace uid map");
        return false;
    }
    if (!write_file(proc_path + "/gid_map",
                    std::format("0 {} 1", static_cast<unsigned long>(getgid())))) {
        error = system_error("write user namespace gid map");
        return false;
    }
    return true;
}

bool allow_syscall(scmp_filter_ctx context, const char* name) {
    const int number = seccomp_syscall_resolve_name(name);
    return number == __NR_SCMP_ERROR ||
           seccomp_rule_add(context, SCMP_ACT_ALLOW, number, 0) == 0;
}

bool install_allowlist() {
    scmp_filter_ctx context = seccomp_init(SCMP_ACT_KILL);
    if (!context) return false;

    constexpr const char* syscalls[] = {
        "read", "write", "close", "openat", "lseek", "poll", "ppoll",
        "select", "pselect6", "pipe", "pipe2", "mmap", "munmap",
        "mprotect", "mremap", "brk", "execve", "execveat", "exit",
        "exit_group", "getpid", "getppid", "getuid", "geteuid",
        "getgid", "getegid", "getrandom", "futex", "rseq",
        "set_robust_list", "set_tid_address", "fstat", "newfstatat",
        "statfs", "fstatfs", "faccessat", "faccessat2", "readlinkat",
        "getcwd", "chdir", "uname", "getdents64", "ioctl", "arch_prctl",
        "prctl", "rt_sigaction", "rt_sigprocmask", "sigaltstack",
        "clock_gettime", "nanosleep", "clone", "clone3", "wait4",
        "waitid", "fcntl", "dup", "dup2", "dup3", "prlimit64",
        "getrlimit", "setrlimit", "getrusage", "access", "umask",
    };

    bool success = true;
    for (const char* name : syscalls) {
        success = allow_syscall(context, name) && success;
    }
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0 ||
        seccomp_load(context) != 0) {
        success = false;
    }
    seccomp_release(context);
    return success;
}

[[noreturn]] void child_error(const char* message) {
    write(STDERR_FILENO, message, std::strlen(message));
    write(STDERR_FILENO, "\n", 1);
    _exit(125);
}

int child_entry(void* raw_args) {
    const auto& args = *static_cast<ChildArgs*>(raw_args);
    close(args.output_read_fd);
    close(args.gate_write_fd);

    if (dup2(args.output_write_fd, STDOUT_FILENO) < 0 ||
        dup2(args.output_write_fd, STDERR_FILENO) < 0) {
        _exit(125);
    }
    close(args.output_write_fd);

    char start = 0;
    ssize_t received;
    do {
        received = read(args.gate_read_fd, &start, 1);
    } while (received < 0 && errno == EINTR);
    close(args.gate_read_fd);
    if (received != 1) child_error("sandbox: parent failed to configure isolation");

    if (mount(nullptr, "/", nullptr, MS_REC | MS_PRIVATE, nullptr) != 0) {
        child_error("sandbox: failed to make mount tree private");
    }

    const std::string proc_path = *args.rootfs + "/proc";
    if (mount("proc", proc_path.c_str(), "proc",
              MS_NOSUID | MS_NODEV | MS_NOEXEC, nullptr) != 0) {
        child_error("sandbox: failed to mount /proc in root filesystem");
    }
    if (chroot(args.rootfs->c_str()) != 0 || chdir("/") != 0) {
        child_error("sandbox: failed to enter root filesystem");
    }

    if (args.enable_seccomp && !install_allowlist()) {
        child_error("sandbox: failed to install seccomp filter");
    }

    std::vector<char*> argv;
    argv.reserve(args.arguments->size() + 2);
    argv.push_back(const_cast<char*>(args.command->c_str()));
    for (const auto& argument : *args.arguments) {
        argv.push_back(const_cast<char*>(argument.c_str()));
    }
    argv.push_back(nullptr);

    execvp(args.command->c_str(), argv.data());
    child_error("sandbox: command could not be executed");
}

} // namespace

ExecResult Sandbox::run(const std::string& command, const std::vector<std::string>& arguments,
                        std::function<void(const std::string&)> output_fn) {
    ExecResult result{};
    if (command.empty()) {
        result.exit_code = -1;
        result.err = "command cannot be empty";
        return result;
    }

    std::error_code fs_error;
    const auto rootfs = std::filesystem::canonical(config_.rootfs, fs_error);
    if (fs_error || !std::filesystem::is_directory(rootfs, fs_error)) {
        result.exit_code = -1;
        result.err = "root filesystem must be an existing directory";
        return result;
    }
    if (rootfs == rootfs.root_path()) {
        result.exit_code = -1;
        result.err = "root filesystem must not be the host root directory";
        return result;
    }
    if (!std::filesystem::is_directory(rootfs / "proc", fs_error)) {
        result.exit_code = -1;
        result.err = "root filesystem must contain a /proc mount point";
        return result;
    }

    std::string id = config_.id.empty() ? std::format("sandbox-{}", getpid()) : config_.id;
    if (id.find_first_not_of(
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-") !=
        std::string::npos) {
        result.exit_code = -1;
        result.err = "sandbox ID may contain only letters, numbers, '-' and '_'";
        return result;
    }

    cgroup_path_ = std::format("/devops-{}-{}", id, getpid());
    const std::string cgroup = std::string(kCgroupRoot) + cgroup_path_;
    if (!set_cgroup_limits(cgroup, config_, result.err)) {
        result.exit_code = -1;
        return result;
    }
    cgroup_created_ = true;

    int gate[2] = {-1, -1};
    if (pipe(pipe_fd_) != 0 || pipe(gate) != 0) {
        result.exit_code = -1;
        result.err = system_error("create sandbox pipes");
        if (gate[0] >= 0) close(gate[0]);
        if (gate[1] >= 0) close(gate[1]);
        cleanup();
        return result;
    }

    const std::string rootfs_string = rootfs.string();
    ChildArgs child_args{
        &rootfs_string, &command, &arguments,
        pipe_fd_[0], pipe_fd_[1], gate[0], gate[1], config_.enable_seccomp
    };
    auto* stack = static_cast<char*>(malloc(kStackSize));
    if (!stack) {
        result.exit_code = -1;
        result.err = "failed to allocate child stack";
        close(gate[0]);
        close(gate[1]);
        cleanup();
        return result;
    }

    unsigned long flags = CLONE_NEWUSER | CLONE_NEWNS | CLONE_NEWIPC |
                          CLONE_NEWUTS | CLONE_NEWPID | SIGCHLD;
    if (!config_.enable_network) flags |= CLONE_NEWNET;

    const auto start = std::chrono::steady_clock::now();
    child_pid_ = clone(child_entry, stack + kStackSize, flags, &child_args);
    if (child_pid_ < 0) {
        result.exit_code = -1;
        result.err = system_error("clone");
        free(stack);
        close(gate[0]);
        close(gate[1]);
        cleanup();
        return result;
    }

    close(pipe_fd_[1]);
    pipe_fd_[1] = -1;
    close(gate[0]);

    if (!map_user_namespace(child_pid_, result.err) ||
        !write_file(cgroup + "/cgroup.procs", std::to_string(child_pid_))) {
        if (result.err.empty()) result.err = system_error("attach sandbox to cgroup");
        result.exit_code = -1;
        close(gate[1]);
        kill(child_pid_, SIGKILL);
        waitpid(child_pid_, nullptr, 0);
        free(stack);
        cleanup();
        return result;
    }

    const char release = 1;
    if (write(gate[1], &release, sizeof(release)) != sizeof(release)) {
        result.exit_code = -1;
        result.err = system_error("release sandbox child");
        close(gate[1]);
        kill(child_pid_, SIGKILL);
        waitpid(child_pid_, nullptr, 0);
        free(stack);
        cleanup();
        return result;
    }
    close(gate[1]);

    char buffer[4096];
    ssize_t count;
    while ((count = read(pipe_fd_[0], buffer, sizeof(buffer))) > 0) {
        std::string chunk(buffer, static_cast<size_t>(count));
        if (output_fn) output_fn(chunk);
        result.out += chunk;
    }
    const bool output_error = count < 0;
    if (output_error) {
        result.err = system_error("read command output");
    }

    int status = 0;
    while (waitpid(child_pid_, &status, 0) < 0) {
        if (errno == EINTR) continue;
        result.exit_code = -1;
        result.err = system_error("waitpid");
        break;
    }

    const auto end = std::chrono::steady_clock::now();
    result.duration_ms =
        std::chrono::duration_cast<std::chrono::milliseconds>(end - start).count();
    free(stack);

    if (result.exit_code != -1 && !output_error) {
        if (WIFEXITED(status)) {
            result.exit_code = WEXITSTATUS(status);
        } else if (WIFSIGNALED(status)) {
            result.exit_code = 128 + WTERMSIG(status);
        } else {
            result.exit_code = -1;
            result.err = "sandbox child ended without an exit status";
        }
    }

    cleanup();
    return result;
}

#else

ExecResult Sandbox::run(const std::string&, const std::vector<std::string>&,
                        std::function<void(const std::string&)>) {
    ExecResult result{};
    result.exit_code = -1;
    result.err = "sandbox only supported on Linux; use a Linux VM for macOS";
    return result;
}

#endif

} // namespace devops
