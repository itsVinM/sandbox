#pragma once
#include <string>
#include <vector>
#include <map>
#include <functional>
#include <thread>
#include <condition_variable>
#include <mutex>
#include <chrono>
#include <stop_token>

namespace devops {

struct HealthStatus {
    std::string id;
    bool healthy;
    std::string message;
    std::chrono::steady_clock::time_point last_check;
};

using HealthCheckFn = std::function<bool(std::string&)>;

class HealthMonitor {
public:
    HealthMonitor();
    ~HealthMonitor();

    void register_check(const std::string& id, HealthCheckFn fn);
    void set_interval_ms(uint32_t ms);
    void start();
    void stop();

    std::vector<HealthStatus> get_all() const;
    bool is_healthy(const std::string& id) const;
    int unhealthy_count() const;

private:
    void monitor_loop(std::stop_token stop);

    std::map<std::string, HealthCheckFn> checks_;
    mutable std::mutex mutex_;
    std::map<std::string, HealthStatus> statuses_;
    uint32_t interval_ms_ = 5000;
    std::mutex wait_mutex_;
    std::condition_variable_any wait_cv_;
    std::jthread thread_;
};

} // namespace devops
