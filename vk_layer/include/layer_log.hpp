#pragma once

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <unistd.h>

namespace sqr {

enum class LogLevel : int {
    Error = 0,
    Warn  = 1,
    Info  = 2,
    Debug = 3,
};

inline LogLevel get_log_level() {
    static const LogLevel level = []() {
        const char* env = std::getenv("STEAM_QUICK_RESUME_LOG");
        if (!env || env[0] == '\0') {
            return LogLevel::Info;
        }
        if (std::strcmp(env, "debug") == 0) return LogLevel::Debug;
        if (std::strcmp(env, "info") == 0)  return LogLevel::Info;
        if (std::strcmp(env, "warn") == 0)  return LogLevel::Warn;
        if (std::strcmp(env, "error") == 0) return LogLevel::Error;
        return LogLevel::Info;
    }();
    return level;
}

inline std::mutex& log_mutex() {
    static std::mutex mtx;
    return mtx;
}

inline const char* level_tag(LogLevel level) {
    switch (level) {
        case LogLevel::Error: return "ERROR";
        case LogLevel::Warn:  return "WARN";
        case LogLevel::Info:  return "INFO";
        case LogLevel::Debug: return "DEBUG";
    }
    return "INFO";
}

template <typename... Args>
inline void log_msg(LogLevel level, const char* fmt, Args... args) {
    if (static_cast<int>(level) > static_cast<int>(get_log_level())) {
        return;
    }
    std::lock_guard<std::mutex> lock(log_mutex());
    std::fprintf(stderr, "[VK_LAYER_STEAM_QUICK_RESUME pid=%d %s] ", static_cast<int>(getpid()), level_tag(level));
    std::fprintf(stderr, fmt, args...);
    std::fputc('\n', stderr);
    std::fflush(stderr);
}

inline void log_msg(LogLevel level, const char* msg) {
    if (static_cast<int>(level) > static_cast<int>(get_log_level())) {
        return;
    }
    std::lock_guard<std::mutex> lock(log_mutex());
    std::fprintf(stderr, "[VK_LAYER_STEAM_QUICK_RESUME pid=%d %s] %s\n", static_cast<int>(getpid()), level_tag(level), msg);
    std::fflush(stderr);
}

#define SQR_LOG_ERROR(...) ::sqr::log_msg(::sqr::LogLevel::Error, __VA_ARGS__)
#define SQR_LOG_WARN(...)  ::sqr::log_msg(::sqr::LogLevel::Warn, __VA_ARGS__)
#define SQR_LOG_INFO(...)  ::sqr::log_msg(::sqr::LogLevel::Info, __VA_ARGS__)
#define SQR_LOG_DEBUG(...) ::sqr::log_msg(::sqr::LogLevel::Debug, __VA_ARGS__)

} // namespace sqr
