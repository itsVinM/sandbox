#include <health_monitor.hpp>
#include <chrono>

namespace devops {

HealthMonitor::HealthMonitor() = default;
HealthMonitor::~HealthMonitor() { stop(); }

void HealthMonitor::register_check(const std::string& id, HealthCheckFn fn) {
    std::lock_guard lock(mutex_);
    checks_[id] = std::move(fn);
    statuses_[id] = {id, true, "pending", std::chrono::steady_clock::now()};
}

void HealthMonitor::set_interval_ms(uint32_t ms) {
    {
        std::lock_guard lock(mutex_);
        interval_ms_ = ms;
    }
    wait_cv_.notify_all();
}

void HealthMonitor::start() {
    if (thread_.joinable()) return;
    thread_ = std::jthread([this](std::stop_token stop) { monitor_loop(stop); });
}

void HealthMonitor::stop() {
    if (!thread_.joinable()) return;
    thread_.request_stop();
    wait_cv_.notify_all();
    thread_.join();
}

std::vector<HealthStatus> HealthMonitor::get_all() const {
    std::lock_guard lock(mutex_);
    std::vector<HealthStatus> result;
    for (const auto& [id, status] : statuses_) {
        result.push_back(status);
    }
    return result;
}

bool HealthMonitor::is_healthy(const std::string& id) const {
    std::lock_guard lock(mutex_);
    auto it = statuses_.find(id);
    return it != statuses_.end() && it->second.healthy;
}

int HealthMonitor::unhealthy_count() const {
    std::lock_guard lock(mutex_);
    int count = 0;
    for (const auto& [id, status] : statuses_) {
        if (!status.healthy) count++;
    }
    return count;
}

void HealthMonitor::monitor_loop(std::stop_token stop) {
    while (!stop.stop_requested()) {
        std::map<std::string, HealthCheckFn> checks;
        uint32_t interval_ms;
        {
            std::lock_guard lock(mutex_);
            checks = checks_;
            interval_ms = interval_ms_;
        }

        auto now = std::chrono::steady_clock::now();
        for (const auto& [id, fn] : checks) {
            if (stop.stop_requested()) return;
            std::string msg;
            bool healthy = fn(msg);

            {
                std::lock_guard lock(mutex_);
                statuses_[id] = {
                    id,
                    healthy,
                    msg.empty() ? (healthy ? "ok" : "unhealthy") : msg,
                    now
                };
            }
        }

        std::unique_lock lock(wait_mutex_);
        wait_cv_.wait_for(lock, stop, std::chrono::milliseconds(interval_ms),
                          [] { return false; });
    }
}

} // namespace devops
