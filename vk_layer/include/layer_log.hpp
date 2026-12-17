#pragma once

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <mutex>
#include <sys/time.h>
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

inline bool is_live_logging_enabled() {
    static const bool enabled = []() {
        const char* env = std::getenv("STEAM_QUICK_RESUME_LIVE_LOG");
        if (!env || env[0] == '\0') {
            return false;
        }
        return std::strcmp(env, "1") == 0 || std::strcmp(env, "true") == 0 || std::strcmp(env, "TRUE") == 0;
    }();
    return enabled;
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

inline void format_timestamp(char* buf, size_t buf_sz) {
    struct timeval tv{};
    gettimeofday(&tv, nullptr);
    struct tm tm_now{};
    localtime_r(&tv.tv_sec, &tm_now);
    std::snprintf(
        buf,
        buf_sz,
        "%02d:%02d:%02d.%03d",
        tm_now.tm_hour,
        tm_now.tm_min,
        tm_now.tm_sec,
        static_cast<int>(tv.tv_usec / 1000));
}

template <typename... Args>
inline void log_msg(LogLevel level, const char* fmt, Args... args) {
    if (static_cast<int>(level) > static_cast<int>(get_log_level())) {
        return;
    }
    char ts[24];
    format_timestamp(ts, sizeof(ts));
    std::lock_guard<std::mutex> lock(log_mutex());
    std::fprintf(stderr, "[%s VK_LAYER_STEAM_QUICK_RESUME pid=%d %s] ", ts, static_cast<int>(getpid()), level_tag(level));
    std::fprintf(stderr, fmt, args...);
    std::fputc('\n', stderr);
    std::fflush(stderr);
}

inline void log_msg(LogLevel level, const char* msg) {
    if (static_cast<int>(level) > static_cast<int>(get_log_level())) {
        return;
    }
    char ts[24];
    format_timestamp(ts, sizeof(ts));
    std::lock_guard<std::mutex> lock(log_mutex());
    std::fprintf(stderr, "[%s VK_LAYER_STEAM_QUICK_RESUME pid=%d %s] %s\n", ts, static_cast<int>(getpid()), level_tag(level), msg);
    std::fflush(stderr);
}

#define SQR_LOG_ERROR(...) ::sqr::log_msg(::sqr::LogLevel::Error, __VA_ARGS__)
#define SQR_LOG_WARN(...)  ::sqr::log_msg(::sqr::LogLevel::Warn, __VA_ARGS__)
#define SQR_LOG_INFO(...)  ::sqr::log_msg(::sqr::LogLevel::Info, __VA_ARGS__)
#define SQR_LOG_DEBUG(...) ::sqr::log_msg(::sqr::LogLevel::Debug, __VA_ARGS__)
#define SQR_LOG_LIVE(...) do { if (::sqr::is_live_logging_enabled()) { ::sqr::log_msg(::sqr::LogLevel::Info, __VA_ARGS__); } } while (0)

} // namespace sqr
