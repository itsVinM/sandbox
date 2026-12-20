#include <sandbox.hpp>
#include <result.hpp>

#include <charconv>
#include <format>
#include <iostream>
#include <limits>
#include <string>
#include <string_view>
#include <vector>
#include <unistd.h>

namespace {

struct Options {
    devops::SandboxConfig sandbox;
    std::string command;
    std::vector<std::string> arguments;
    bool help = false;
};

template <typename T>
devops::Result<T> parse_number(std::string_view text) {
    T value{};
    const auto [end, error] = std::from_chars(text.data(), text.data() + text.size(), value);
    if (error != std::errc{} || end != text.data() + text.size()) {
        return devops::Error{devops::Errc::config,
                             std::format("invalid number '{}'", text)};
    }
    return value;
}

void print_usage(const char* program) {
    std::cout << std::format(
        "Usage: {} --rootfs DIR [options] -- COMMAND [ARG...]\n"
        "\n"
        "Run COMMAND in an isolated Linux sandbox.\n"
        "\n"
        "Options:\n"
        "  --rootfs DIR       Root filesystem for the sandbox (required)\n"
        "  --memory-mb N      Memory limit in MiB (default: 256)\n"
        "  --cpu-percent N    CPU quota from 1 to 100 (default: 50)\n"
        "  --pids N           Maximum process count (default: 64)\n"
        "  --host-network     Share the host network (isolated by default)\n"
        "  --help             Show this help\n",
        program);
}

devops::Result<Options> parse_args(int argc, char* argv[]) {
    Options options;
    options.sandbox.id = std::format("sandbox-{}", ::getpid());

    for (int i = 1; i < argc; ++i) {
        const std::string_view arg(argv[i]);
        if (arg == "--help" || arg == "-h") {
            options.help = true;
            return options;
        }
        if (arg == "--") {
            if (options.sandbox.rootfs.empty()) {
                return devops::Error{devops::Errc::config, "--rootfs is required"};
            }
            if (++i == argc) {
                return devops::Error{devops::Errc::config, "missing command after '--'"};
            }
            options.command = argv[i++];
            for (; i < argc; ++i) {
                options.arguments.emplace_back(argv[i]);
            }
            return options;
        }

        auto value = [&]() -> devops::Result<std::string_view> {
            if (i + 1 >= argc) {
                return devops::Error{devops::Errc::config,
                                     std::format("missing value for '{}'", arg)};
            }
            return std::string_view(argv[++i]);
        };

        if (arg == "--rootfs") {
            auto parsed = value();
            if (!parsed) return parsed.error();
            options.sandbox.rootfs = *parsed;
        } else if (arg == "--memory-mb") {
            auto parsed = value();
            if (!parsed) return parsed.error();
            auto amount = parse_number<uint64_t>(*parsed);
            if (!amount || *amount == 0 ||
                *amount > std::numeric_limits<uint64_t>::max() / (1024 * 1024)) {
                return devops::Error{devops::Errc::config, "invalid --memory-mb value"};
            }
            options.sandbox.memory_limit_bytes = *amount * 1024 * 1024;
        } else if (arg == "--cpu-percent") {
            auto parsed = value();
            if (!parsed) return parsed.error();
            auto percent = parse_number<uint32_t>(*parsed);
            if (!percent || *percent == 0 || *percent > 100) {
                return devops::Error{devops::Errc::config,
                                     "--cpu-percent must be between 1 and 100"};
            }
            options.sandbox.cpu_quota_us = *percent * options.sandbox.cpu_period_us / 100;
        } else if (arg == "--pids") {
            auto parsed = value();
            if (!parsed) return parsed.error();
            auto limit = parse_number<uint32_t>(*parsed);
            if (!limit || *limit == 0) {
                return devops::Error{devops::Errc::config, "--pids must be greater than zero"};
            }
            options.sandbox.pids_limit = *limit;
        } else if (arg == "--host-network") {
            options.sandbox.enable_network = true;
        } else {
            return devops::Error{devops::Errc::config,
                                 std::format("unknown option '{}'", arg)};
        }
    }

    if (options.sandbox.rootfs.empty()) {
        return devops::Error{devops::Errc::config, "--rootfs is required"};
    }
    return devops::Error{devops::Errc::config, "missing command; use '-- COMMAND [ARG...]'"};
}

} // namespace

int main(int argc, char* argv[]) {
    auto parsed = parse_args(argc, argv);
    if (!parsed) {
        print_usage(argv[0]);
        std::cerr << std::format("[sandbox] {}\n", parsed.error().message);
        return 2;
    }
    if (parsed->help) {
        print_usage(argv[0]);
        return 0;
    }

    devops::Sandbox sandbox(std::move(parsed->sandbox));
    const auto result = sandbox.run(parsed->command, parsed->arguments, [](const std::string& chunk) {
        std::cout.write(chunk.data(), static_cast<std::streamsize>(chunk.size()));
        std::cout.flush();
    });

    if (result.exit_code < 0) {
        std::cerr << std::format("[sandbox] {}\n", result.err);
        return 125;
    }
    return result.exit_code;
}
