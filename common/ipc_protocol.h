#ifndef STEAM_QUICK_RESUME_IPC_PROTOCOL_H
#define STEAM_QUICK_RESUME_IPC_PROTOCOL_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/*
 * Wire protocol between quick_resume_daemon and VK_LAYER_STEAM_QUICK_RESUME
 * over a local AF_UNIX SOCK_STREAM socket.
 *
 * Socket path resolution order:
 *   1. $STEAM_QUICK_RESUME_SOCK (if explicitly set)
 *   2. $XDG_RUNTIME_DIR/steam-quick-resume/<pid>.sock
 *   3. /tmp/steam-quick-resume-<pid>.sock
 *
 * All multi-byte integers are little-endian (native x86_64 SteamOS host order).
 */

#define SQR_IPC_MAGIC            0x52515356u /* "VSQR" in little-endian */
#define SQR_IPC_PROTOCOL_VERSION 1u
#define SQR_IPC_MAX_PAYLOAD_SIZE (64u * 1024u)

typedef enum sqr_ipc_command {
    SQR_CMD_PING          = 0x0001u, /* Health check; replies with SQR_STATUS_OK */
    SQR_CMD_GET_STATUS    = 0x0002u, /* Returns sqr_ipc_status_payload */
    SQR_CMD_FREEZE        = 0x0003u, /* Drain GPU, evict VRAM to host RAM, close DRM fd */
    SQR_CMD_THAW          = 0x0004u, /* Reopen DRM fd, recreate VkDevice/swapchain, upload VRAM */
    SQR_CMD_ABORT_FREEZE  = 0x0005u  /* Cancel freeze / resume rendering if dump failed */
} sqr_ipc_command_t;

typedef enum sqr_ipc_status {
    SQR_STATUS_OK                = 0u,
    SQR_STATUS_ERR_UNKNOWN_CMD   = 1u,
    SQR_STATUS_ERR_INVALID_STATE = 2u,
    SQR_STATUS_ERR_VULKAN        = 3u,
    SQR_STATUS_ERR_OOM           = 4u,
    SQR_STATUS_ERR_DRM_STILL_OPEN = 5u,
    SQR_STATUS_ERR_NOT_IMPLEMENTED = 6u
} sqr_ipc_status_t;

typedef enum sqr_layer_lifecycle_state {
    SQR_STATE_RUNNING  = 0u,
    SQR_STATE_FREEZING = 1u,
    SQR_STATE_FROZEN   = 2u,
    SQR_STATE_THAWING  = 3u,
    SQR_STATE_ERROR    = 4u
} sqr_layer_lifecycle_state_t;

/* 16-byte fixed header preceding every request and response message. */
typedef struct sqr_ipc_header {
    uint32_t magic;        /* Must be SQR_IPC_MAGIC */
    uint16_t version;      /* Must be SQR_IPC_PROTOCOL_VERSION */
    uint16_t command;      /* sqr_ipc_command_t (request) or echoed command (response) */
    uint32_t status;       /* 0 on request; sqr_ipc_status_t on response */
    uint32_t payload_size; /* Byte length of optional payload immediately following header */
} sqr_ipc_header_t;

/* Returned as the payload of SQR_CMD_GET_STATUS, SQR_CMD_FREEZE, and SQR_CMD_THAW. */
typedef struct sqr_ipc_status_payload {
    uint32_t pid;
    uint32_t lifecycle_state;        /* sqr_layer_lifecycle_state_t */
    uint32_t tracked_devices;        /* Active logical VkDevice count */
    uint32_t tracked_allocations;    /* Active VkDeviceMemory count */
    uint32_t tracked_swapchains;     /* Active VkSwapchainKHR count */
    uint32_t open_drm_fds;           /* Count of open /dev/dri/renderD* fds in /proc/self/fd */
    uint64_t tracked_vram_bytes;     /* Sum of tracked device-local VkDeviceMemory bytes */
    uint64_t evicted_host_bytes;     /* Total bytes currently backed up in host RAM */
    uint64_t present_count;          /* Monotonic count of vkQueuePresentKHR calls observed */
} sqr_ipc_status_payload_t;

#ifdef __cplusplus
static_assert(sizeof(sqr_ipc_header_t) == 16, "sqr_ipc_header_t must be 16 bytes");
static_assert(sizeof(sqr_ipc_status_payload_t) == 48, "sqr_ipc_status_payload_t must be 48 bytes");
}
#endif

#endif /* STEAM_QUICK_RESUME_IPC_PROTOCOL_H */
