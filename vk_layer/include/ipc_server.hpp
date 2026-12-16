#pragma once

#include "ipc_protocol.h"

#include <atomic>
#include <string>
#include <thread>

namespace sqr {

class LayerRuntime;

/*
 * Background IPC server running inside the hooked game process.
 *
 * Listens on:
 *   1. AF_UNIX SOCK_STREAM socket (resolved via $STEAM_QUICK_RESUME_SOCK,
 *      $XDG_RUNTIME_DIR/steam-quick-resume/<pid>.sock, or /tmp/steam-quick-resume-<pid>.sock).
 *   2. Async-signal-safe eventfd triggered by SIGUSR1 (FREEZE) / SIGUSR2 (THAW) fallback
 *      for quick Milestone 1 manual testing with `kill -USR1 <pid>`.
 */
class IpcServer {
public:
    explicit IpcServer(LayerRuntime& runtime);
    ~IpcServer();

    bool start();
    void stop();

    const std::string& socket_path() const { return socket_path_; }

    static std::string resolve_socket_path();

private:
    void run_loop();
    void handle_client(int client_fd);
    void dispatch_command(
        const sqr_ipc_header_t& req,
        sqr_ipc_status_t& out_status,
        sqr_ipc_status_payload_t& out_payload,
        bool& out_has_payload);

    void install_signal_handlers();

    LayerRuntime& runtime_;
    std::string socket_path_;
    int listen_fd_ = -1;
    int wakeup_fd_ = -1;
    std::atomic<bool> running_{false};
    std::thread worker_thread_;
};

} // namespace sqr
