#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dlfcn.h>
#include <errno.h>
#include <netinet/in.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

typedef int (*connect_fn_t)(int, const struct sockaddr *, socklen_t);
typedef long (*syscall_fn_t)(long, ...);
typedef int (*clock_gettime_fn_t)(clockid_t, struct timespec *);

static int should_remap_monotonic_raw(void) {
    static int cached = -1;
    if (cached < 0) {
        const char *val = getenv("SQR_REMAP_MONOTONIC_RAW");
        cached = (val && val[0] == '1') ? 1 : 0;
    }
    return cached;
}

static clockid_t maybe_remap_clock_id(clockid_t clk_id) {
#ifdef CLOCK_MONOTONIC_RAW
    if (clk_id == CLOCK_MONOTONIC_RAW && should_remap_monotonic_raw()) {
        return CLOCK_MONOTONIC;
    }
#endif
    return clk_id;
}

int clock_gettime(clockid_t clk_id, struct timespec *tp) {
    static clock_gettime_fn_t real_clock_gettime = NULL;
    if (!real_clock_gettime) {
        real_clock_gettime = (clock_gettime_fn_t)dlsym(RTLD_NEXT, "clock_gettime");
    }
    clockid_t mapped = maybe_remap_clock_id(clk_id);
    if (!real_clock_gettime) {
#ifdef SYS_clock_gettime
        return (int)syscall(SYS_clock_gettime, mapped, tp);
#else
        errno = ENOSYS;
        return -1;
#endif
    }
    return real_clock_gettime(mapped, tp);
}

static uint16_t parse_port_env(const char *name, uint16_t fallback) {
    const char *val = getenv(name);
    if (!val || !*val) return fallback;
    long p = strtol(val, NULL, 10);
    if (p <= 0 || p > 65535) return fallback;
    return (uint16_t)p;
}

long syscall(long number, ...) {
    static syscall_fn_t real_syscall = NULL;
    if (!real_syscall) {
        real_syscall = (syscall_fn_t)dlsym(RTLD_NEXT, "syscall");
    }
#ifdef SYS_userfaultfd
    if (number == SYS_userfaultfd) {
        const char *dis = getenv("SQR_DISABLE_USERFAULTFD");
        if (dis && dis[0] == '1') {
            errno = EPERM;
            return -1;
        }
    }
#endif
    va_list ap;
    va_start(ap, number);
    long a1 = va_arg(ap, long);
    long a2 = va_arg(ap, long);
    long a3 = va_arg(ap, long);
    long a4 = va_arg(ap, long);
    long a5 = va_arg(ap, long);
    long a6 = va_arg(ap, long);
    va_end(ap);
#ifdef SYS_clock_gettime
    if (number == SYS_clock_gettime) {
        a1 = (long)maybe_remap_clock_id((clockid_t)a1);
    }
#endif
    if (!real_syscall) {
        errno = ENOSYS;
        return -1;
    }
    return real_syscall(number, a1, a2, a3, a4, a5, a6);
}

int connect(int sockfd, const struct sockaddr *addr, socklen_t addrlen) {
    static connect_fn_t real_connect = NULL;
    if (!real_connect) {
        real_connect = (connect_fn_t)dlsym(RTLD_NEXT, "connect");
    }
    if (!real_connect) {
        return -1;
    }

    uint16_t proxy_port = parse_port_env("SQR_STEAM_IPC_PROXY_PORT", 0);
    if (proxy_port != 0 && addr != NULL && addr->sa_family == AF_INET &&
        addrlen >= (socklen_t)sizeof(struct sockaddr_in)) {
        const struct sockaddr_in *in = (const struct sockaddr_in *)addr;
        uint16_t upstream_port = parse_port_env("SQR_STEAM_IPC_UPSTREAM_PORT", 57343);
        if (in->sin_addr.s_addr == htonl(INADDR_LOOPBACK) &&
            ntohs(in->sin_port) == upstream_port) {
            struct sockaddr_in redirected;
            memcpy(&redirected, in, sizeof(redirected));
            redirected.sin_port = htons(proxy_port);
            return real_connect(sockfd, (const struct sockaddr *)&redirected, sizeof(redirected));
        }
    }

    return real_connect(sockfd, addr, addrlen);
}
