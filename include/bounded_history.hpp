#pragma once

#include <cstddef>
#include <deque>
#include <utility>

namespace devops {

template <typename T>
void append_bounded(std::deque<T>& entries, T entry, std::size_t capacity) {
    entries.push_back(std::move(entry));
    while (entries.size() > capacity) {
        entries.pop_front();
    }
}

} // namespace devops
