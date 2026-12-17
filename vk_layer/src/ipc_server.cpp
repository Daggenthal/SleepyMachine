#include "ipc_server.hpp"
#include "layer_log.hpp"
#include "layer_state.hpp"
#include "vram_eviction.hpp"

#include <atomic>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstdlib>
#include <cstring>
#include <poll.h>
#include <sys/eventfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#include <vector>

namespace sqr {

namespace {

// Async-signal-safe state for optional SIGUSR1 (FREEZE) / SIGUSR2 (THAW) fallback
std::atomic<int> g_signal_wakeup_fd{-1};
std::atomic<uint32_t> g_pending_signal_cmd{0};

void signal_handler(int signo) {
    if (signo == SIGUSR1) {
        g_pending_signal_cmd.store(SQR_CMD_FREEZE, std::memory_order_release);
    } else if (signo == SIGUSR2) {
        g_pending_signal_cmd.store(SQR_CMD_THAW, std::memory_order_release);
    } else {
        return;
    }

    int fd = g_signal_wakeup_fd.load(std::memory_order_acquire);
    if (fd >= 0) {
        uint64_t one = 1;
        ssize_t ignored = write(fd, &one, sizeof(one));
        (void)ignored;
    }
}

bool read_exact(int fd, void* buf, size_t len) {
    uint8_t* ptr = static_cast<uint8_t*>(buf);
    size_t remaining = len;
    while (remaining > 0) {
        ssize_t n = recv(fd, ptr, remaining, 0);
        if (n == 0) {
            return false;
        }
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        ptr += n;
        remaining -= static_cast<size_t>(n);
    }
    return true;
}

bool write_exact(int fd, const void* buf, size_t len) {
    const uint8_t* ptr = static_cast<const uint8_t*>(buf);
    size_t remaining = len;
    while (remaining > 0) {
        ssize_t n = send(fd, ptr, remaining, MSG_NOSIGNAL);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) {
                continue;
            }
            return false;
        }
        ptr += n;
        remaining -= static_cast<size_t>(n);
    }
    return true;
}

} // namespace

IpcServer::IpcServer(LayerRuntime& runtime) : runtime_(runtime) {}

IpcServer::~IpcServer() {
    stop();
}

std::string IpcServer::resolve_socket_path() {
    const char* sock_dir = std::getenv("STEAM_QUICK_RESUME_SOCK_DIR");
    if (sock_dir && sock_dir[0] != '\0') {
        pid_t pid = getpid();
        return std::string(sock_dir) + "/layer-" + std::to_string(pid) + ".sock";
    }

    const char* explicit_path = std::getenv("STEAM_QUICK_RESUME_SOCK");
    if (explicit_path && explicit_path[0] != '\0') {
        return std::string(explicit_path);
    }

    pid_t pid = getpid();
    const char* runtime_dir = std::getenv("XDG_RUNTIME_DIR");
    if (runtime_dir && runtime_dir[0] != '\0') {
        std::string dir = std::string(runtime_dir) + "/steam-quick-resume";
        mkdir(dir.c_str(), 0700);
        return dir + "/" + std::to_string(pid) + ".sock";
    }

    return "/tmp/steam-quick-resume-" + std::to_string(pid) + ".sock";
}

void IpcServer::install_signal_handlers() {
    // Wine/Proton, Unity, Mono, and .NET GC use SIGUSR1/SIGUSR2 internally (e.g., Wine
    // SuspendThread). Installing SIGUSR1/SIGUSR2 handlers by default steals Wine's signals
    // and freezes Proton games on startup! Only opt-in when explicitly requested.
    const char* enable_sig = std::getenv("STEAM_QUICK_RESUME_ENABLE_SIGNALS");
    if (!enable_sig || std::strcmp(enable_sig, "1") != 0) {
        return;
    }

    g_signal_wakeup_fd.store(wakeup_fd_, std::memory_order_release);

    struct sigaction sa{};
    sa.sa_handler = signal_handler;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = SA_RESTART;

    sigaction(SIGUSR1, &sa, nullptr);
    sigaction(SIGUSR2, &sa, nullptr);
}

bool IpcServer::start() {
    if (running_.exchange(true)) {
        return true;
    }

    wakeup_fd_ = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (wakeup_fd_ < 0) {
        SQR_LOG_ERROR("eventfd() failed: %s", std::strerror(errno));
        running_.store(false);
        return false;
    }

    socket_path_ = resolve_socket_path();

    listen_fd_ = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (listen_fd_ < 0) {
        SQR_LOG_ERROR("socket(AF_UNIX) failed: %s", std::strerror(errno));
        close(wakeup_fd_);
        wakeup_fd_ = -1;
        running_.store(false);
        return false;
    }

    struct sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    if (socket_path_.size() >= sizeof(addr.sun_path)) {
        SQR_LOG_ERROR("IPC socket path too long: %s", socket_path_.c_str());
        close(listen_fd_);
        close(wakeup_fd_);
        listen_fd_ = -1;
        wakeup_fd_ = -1;
        running_.store(false);
        return false;
    }

    unlink(socket_path_.c_str());
    std::strncpy(addr.sun_path, socket_path_.c_str(), sizeof(addr.sun_path) - 1);

    if (bind(listen_fd_, reinterpret_cast<struct sockaddr*>(&addr), sizeof(addr)) < 0) {
        SQR_LOG_ERROR("bind(%s) failed: %s", socket_path_.c_str(), std::strerror(errno));
        close(listen_fd_);
        close(wakeup_fd_);
        listen_fd_ = -1;
        wakeup_fd_ = -1;
        running_.store(false);
        return false;
    }

    chmod(socket_path_.c_str(), 0600);

    if (listen(listen_fd_, 8) < 0) {
        SQR_LOG_ERROR("listen(%s) failed: %s", socket_path_.c_str(), std::strerror(errno));
        unlink(socket_path_.c_str());
        close(listen_fd_);
        close(wakeup_fd_);
        listen_fd_ = -1;
        wakeup_fd_ = -1;
        running_.store(false);
        return false;
    }

    install_signal_handlers();

    worker_thread_ = std::thread(&IpcServer::run_loop, this);
    SQR_LOG_INFO("IPC server listening on %s (SIGUSR1=freeze, SIGUSR2=thaw)", socket_path_.c_str());
    return true;
}

void IpcServer::stop() {
    if (!running_.exchange(false)) {
        return;
    }

    g_signal_wakeup_fd.store(-1, std::memory_order_release);

    if (wakeup_fd_ >= 0) {
        uint64_t one = 1;
        ssize_t ignored = write(wakeup_fd_, &one, sizeof(one));
        (void)ignored;
    }

    if (worker_thread_.joinable()) {
        worker_thread_.join();
    }

    if (listen_fd_ >= 0) {
        close(listen_fd_);
        listen_fd_ = -1;
    }
    if (wakeup_fd_ >= 0) {
        close(wakeup_fd_);
        wakeup_fd_ = -1;
    }
    if (!socket_path_.empty()) {
        unlink(socket_path_.c_str());
        socket_path_.clear();
    }
}

void IpcServer::run_loop() {
    struct pollfd fds[2]{};
    fds[0].fd = listen_fd_;
    fds[0].events = POLLIN;
    fds[1].fd = wakeup_fd_;
    fds[1].events = POLLIN;

    const bool live_enabled = is_live_logging_enabled();
    auto last_hb = std::chrono::steady_clock::now();
    uint64_t prev_presents = 0;
    uint64_t prev_ood = 0;
    uint64_t prev_submits = 0;
    uint64_t prev_acquires = 0;
    uint64_t prev_wsems = 0;
    uint64_t prev_wfences = 0;
    uint64_t last_thaw_gen = runtime_.thaw_generation();
    uint32_t post_thaw_fast_secs = 0;
    uint32_t zero_present_secs = 0;

    while (running_.load(std::memory_order_acquire)) {
        const uint64_t cur_gen = runtime_.thaw_generation();
        if (cur_gen != last_thaw_gen) {
            last_thaw_gen = cur_gen;
            post_thaw_fast_secs = 15;
            zero_present_secs = 0;
        }
        const bool want_hb = live_enabled || (post_thaw_fast_secs > 0 && get_log_level() >= LogLevel::Debug);
        const int poll_timeout_ms = want_hb ? 1000 : -1;

        int rc = poll(fds, 2, poll_timeout_ms);
        if (rc < 0) {
            if (errno == EINTR) {
                continue;
            }
            SQR_LOG_ERROR("IPC poll() failed: %s", std::strerror(errno));
            break;
        }

        if (fds[1].revents & POLLIN) {
            uint64_t val = 0;
            ssize_t ignored = read(wakeup_fd_, &val, sizeof(val));
            (void)ignored;

            if (!running_.load(std::memory_order_acquire)) {
                break;
            }

            uint32_t sig_cmd = g_pending_signal_cmd.exchange(0, std::memory_order_acq_rel);
            if (sig_cmd == SQR_CMD_FREEZE) {
                SQR_LOG_INFO("Received SIGUSR1 -> initiating FREEZE");
                VramEvictionController::instance().freeze(runtime_);
            } else if (sig_cmd == SQR_CMD_THAW) {
                SQR_LOG_INFO("Received SIGUSR2 -> initiating THAW");
                VramEvictionController::instance().thaw(runtime_);
            }
        }

        if (fds[0].revents & POLLIN) {
            int client_fd = accept4(listen_fd_, nullptr, nullptr, SOCK_CLOEXEC);
            if (client_fd >= 0) {
                handle_client(client_fd);
                close(client_fd);
            }
        }

        if (want_hb && runtime_.lifecycle_state() == SQR_STATE_RUNNING) {
            const auto now = std::chrono::steady_clock::now();
            const double dt = std::chrono::duration<double>(now - last_hb).count();
            const double interval = (post_thaw_fast_secs > 0 || zero_present_secs >= 3) ? 1.0 : 2.0;
            if (dt >= interval) {
                last_hb = now;
                if (post_thaw_fast_secs > 0) {
                    --post_thaw_fast_secs;
                }
                auto& tel = runtime_.telemetry();
                const uint64_t cur_pres = runtime_.present_count();
                const uint64_t cur_ood = tel.presents_ood.load(std::memory_order_relaxed);
                const uint64_t cur_sub = tel.submits.load(std::memory_order_relaxed);
                const uint64_t cur_acq = tel.acquires.load(std::memory_order_relaxed);
                const uint64_t cur_wsem = tel.wait_sems.load(std::memory_order_relaxed);
                const uint64_t cur_wfen = tel.wait_fences.load(std::memory_order_relaxed);

                const uint64_t d_pres = cur_pres - prev_presents;
                const uint64_t d_ood = cur_ood - prev_ood;
                const uint64_t d_sub = cur_sub - prev_submits;
                const uint64_t d_acq = cur_acq - prev_acquires;
                const uint64_t d_wsem = cur_wsem - prev_wsems;
                const uint64_t d_wfen = cur_wfen - prev_wfences;

                prev_presents = cur_pres;
                prev_ood = cur_ood;
                prev_submits = cur_sub;
                prev_acquires = cur_acq;
                prev_wsems = cur_wsem;
                prev_wfences = cur_wfen;

                auto status = runtime_.build_status_payload();
                if (status.tracked_swapchains > 0 || d_sub > 0 || d_pres > 0) {
                    if (status.tracked_swapchains > 0 && d_pres == 0) {
                        zero_present_secs += static_cast<uint32_t>(dt >= 1.5 ? 2 : 1);
                    } else {
                        zero_present_secs = 0;
                    }
                    SQR_LOG_INFO(
                        "[LIVE] pres=%llu (+%llu, ood=+%llu) sub=+%llu acq=+%llu wsem=+%llu wfen=+%llu | "
                        "waiters(sem=%u fen=%u acq=%u pres=%u) | rc(pres=%d acq=%d sub=%d wsem=%d wfen=%d) | "
                        "sc=%u vram=%lluMiB drm_fds=%u",
                        static_cast<unsigned long long>(cur_pres),
                        static_cast<unsigned long long>(d_pres),
                        static_cast<unsigned long long>(d_ood),
                        static_cast<unsigned long long>(d_sub),
                        static_cast<unsigned long long>(d_acq),
                        static_cast<unsigned long long>(d_wsem),
                        static_cast<unsigned long long>(d_wfen),
                        tel.active_wait_sems.load(std::memory_order_relaxed),
                        tel.active_wait_fences.load(std::memory_order_relaxed),
                        tel.active_acquires.load(std::memory_order_relaxed),
                        tel.active_wait_presents.load(std::memory_order_relaxed),
                        tel.last_present_res.load(std::memory_order_relaxed),
                        tel.last_acquire_res.load(std::memory_order_relaxed),
                        tel.last_submit_res.load(std::memory_order_relaxed),
                        tel.last_wait_sem_res.load(std::memory_order_relaxed),
                        tel.last_wait_fence_res.load(std::memory_order_relaxed),
                        status.tracked_swapchains,
                        static_cast<unsigned long long>(status.tracked_vram_bytes / (1024ULL * 1024ULL)),
                        status.open_drm_fds);

                    if (zero_present_secs >= 4 && (zero_present_secs == 4 || (zero_present_secs % 5) == 0)) {
                        auto devs = runtime_.snapshot_all_devices();
                        for (const auto& dev : devs) {
                            std::unique_lock<std::mutex> dlock(dev->state_mutex, std::try_to_lock);
                            if (!dlock.owns_lock() || dev->swapchains.empty()) {
                                continue;
                            }
                            uint32_t bin_sig = 0;
                            uint32_t tl_cnt = 0;
                            std::string tl_vals;
                            auto get_val = dev->dispatch.GetDeviceProcAddr
                                               ? reinterpret_cast<PFN_vkGetSemaphoreCounterValue>(
                                                     dev->dispatch.GetDeviceProcAddr(dev->real_device, "vkGetSemaphoreCounterValue"))
                                               : nullptr;
                            for (const auto& [_, sr] : dev->semaphores) {
                                if (sr.semaphore_type == VK_SEMAPHORE_TYPE_BINARY && sr.binary_signaled) {
                                    ++bin_sig;
                                } else if (sr.semaphore_type == VK_SEMAPHORE_TYPE_TIMELINE) {
                                    ++tl_cnt;
                                    if (get_val && sr.real_handle != VK_NULL_HANDLE && tl_cnt <= 8) {
                                        uint64_t v = 0;
                                        if (get_val(dev->real_device, sr.real_handle, &v) == VK_SUCCESS) {
                                            if (!tl_vals.empty()) tl_vals += ",";
                                            tl_vals += std::to_string(v);
                                        }
                                    }
                                }
                            }
                            uint32_t fen_sig = 0;
                            if (dev->dispatch.GetFenceStatus) {
                                for (const auto& [_, fr] : dev->fences) {
                                    if (dev->dispatch.GetFenceStatus(dev->real_device, fr.real_handle) == VK_SUCCESS) {
                                        ++fen_sig;
                                    }
                                }
                            }
                            SQR_LOG_WARN(
                                "[LIVE STALL %us] 0 frames presented! sc=%zu fences_sig=%u/%zu bin_sems_sig=%u timeline_sems=%u vals=[%s]",
                                zero_present_secs, dev->swapchains.size(), fen_sig, dev->fences.size(),
                                bin_sig, tl_cnt, tl_vals.c_str());
                        }
                    }
                }
            }
        }
    }
}

void IpcServer::handle_client(int client_fd) {
    sqr_ipc_header_t req{};
    if (!read_exact(client_fd, &req, sizeof(req))) {
        return;
    }

    if (req.magic != SQR_IPC_MAGIC || req.version != SQR_IPC_PROTOCOL_VERSION) {
        SQR_LOG_WARN("Rejected IPC request with invalid magic=0x%08x version=%u", req.magic, req.version);
        return;
    }

    // Drain any unexpected request payload up to max limit
    if (req.payload_size > 0 && req.payload_size <= SQR_IPC_MAX_PAYLOAD_SIZE) {
        std::vector<uint8_t> discard(req.payload_size);
        if (!read_exact(client_fd, discard.data(), discard.size())) {
            return;
        }
    }

    sqr_ipc_status_t status = SQR_STATUS_OK;
    sqr_ipc_status_payload_t payload{};
    bool has_payload = false;

    dispatch_command(req, status, payload, has_payload);

    sqr_ipc_header_t resp{};
    resp.magic = SQR_IPC_MAGIC;
    resp.version = SQR_IPC_PROTOCOL_VERSION;
    resp.command = req.command;
    resp.status = static_cast<uint32_t>(status);
    resp.payload_size = has_payload ? static_cast<uint32_t>(sizeof(payload)) : 0u;

    if (!write_exact(client_fd, &resp, sizeof(resp))) {
        return;
    }
    if (has_payload) {
        write_exact(client_fd, &payload, sizeof(payload));
    }
}

void IpcServer::dispatch_command(
    const sqr_ipc_header_t& req,
    sqr_ipc_status_t& out_status,
    sqr_ipc_status_payload_t& out_payload,
    bool& out_has_payload) {
    out_has_payload = false;

    switch (req.command) {
        case SQR_CMD_PING:
            out_status = SQR_STATUS_OK;
            break;

        case SQR_CMD_GET_STATUS:
            out_status = SQR_STATUS_OK;
            out_payload = runtime_.build_status_payload();
            out_has_payload = true;
            break;

        case SQR_CMD_FREEZE:
            out_status = VramEvictionController::instance().freeze(runtime_);
            out_payload = runtime_.build_status_payload();
            out_has_payload = true;
            break;

        case SQR_CMD_THAW:
            out_status = VramEvictionController::instance().thaw(runtime_);
            out_payload = runtime_.build_status_payload();
            out_has_payload = true;
            break;

        case SQR_CMD_ABORT_FREEZE:
            out_status = VramEvictionController::instance().abort_freeze(runtime_);
            out_payload = runtime_.build_status_payload();
            out_has_payload = true;
            break;

        default:
            SQR_LOG_WARN("Unknown IPC command: 0x%04x", req.command);
            out_status = SQR_STATUS_ERR_UNKNOWN_CMD;
            break;
    }
}

} // namespace sqr
