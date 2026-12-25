#include "vram_eviction.hpp"
#include "layer_log.hpp"

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <dirent.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <limits>
#include <new>
#include <sys/mman.h>
#include <thread>
#include <unistd.h>
#include <unordered_set>

namespace sqr {

namespace {

constexpr VkDeviceSize kMaxStagingChunkBytes = 64ull * 1024ull * 1024ull; // 64 MiB per async DMA slot

// Parallelize large (>= 16 MiB) host RAM <-> staging buffer copies across up to 4 threads
// so single-core 4 KiB/2 MiB page-faulting never bottlenecks PCIe DMA readback/upload.
void parallel_memcpy(void* dst, const void* src, size_t bytes) {
    if (bytes < (16ull * 1024ull * 1024ull)) {
        std::memcpy(dst, src, bytes);
        return;
    }
    const unsigned hw = std::thread::hardware_concurrency();
    const size_t nthreads = std::min<size_t>(4, hw > 1 ? hw : 1);
    if (nthreads <= 1) {
        std::memcpy(dst, src, bytes);
        return;
    }
    auto* d = static_cast<uint8_t*>(dst);
    const auto* s = static_cast<const uint8_t*>(src);
    const size_t stripe = ((bytes / nthreads) + 4095u) & ~static_cast<size_t>(4095u);
    std::vector<std::thread> workers;
    workers.reserve(nthreads - 1);
    for (size_t t = 1; t < nthreads; ++t) {
        const size_t off = t * stripe;
        if (off >= bytes) break;
        const size_t len = (t + 1 == nthreads) ? (bytes - off) : std::min(stripe, bytes - off);
        workers.emplace_back([d, s, off, len]() { std::memcpy(d + off, s + off, len); });
    }
    const size_t main_len = std::min(stripe, bytes);
    std::memcpy(d, s, main_len);
    for (auto& w : workers) {
        w.join();
    }
}

// Lightweight one-shot progress reporter for live UI speed / % / ETA during VRAM FREEZE & THAW.
// Opens, writes a single JSON line, and closes immediately (zero lingering FDs for CRIU).
void write_vram_progress(
    const char* op,
    uint64_t done_bytes,
    uint64_t total_bytes,
    double elapsed_sec,
    uint32_t allocs_done,
    uint32_t allocs_total) {
    const char* path = std::getenv("STEAM_QUICK_RESUME_PROGRESS_FILE");
    if (!path || path[0] == '\0') {
        return;
    }
    const double mb_per_sec = (elapsed_sec > 0.005)
                                  ? (static_cast<double>(done_bytes) / (1024.0 * 1024.0)) / elapsed_sec
                                  : 0.0;
    char buf[256];
    int n = std::snprintf(
        buf,
        sizeof(buf),
        "{\"op\":\"%s\",\"done_bytes\":%llu,\"total_bytes\":%llu,\"mb_per_sec\":%.1f,"
        "\"allocs_done\":%u,\"allocs_total\":%u,\"pid\":%d}\n",
        op,
        static_cast<unsigned long long>(done_bytes),
        static_cast<unsigned long long>(total_bytes),
        mb_per_sec,
        allocs_done,
        allocs_total,
        static_cast<int>(getpid()));
    if (n <= 0) {
        return;
    }
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    if (fd >= 0) {
        ssize_t ignored = write(fd, buf, static_cast<size_t>(n));
        (void)ignored;
        close(fd);
    }
}

// RAII guard that sets STEAM_QUICK_RESUME_DISABLE=1 while THAW calls into libvulkan.so.1
// so the newly created RADV VkInstance bypasses VK_LAYER_STEAM_QUICK_RESUME completely.
class ScopedDisableLayerEnv {
public:
    ScopedDisableLayerEnv() {
        const char* prev = std::getenv("STEAM_QUICK_RESUME_DISABLE");
        if (prev) {
            had_prev_ = true;
            prev_val_ = prev;
        }
        setenv("STEAM_QUICK_RESUME_DISABLE", "1", 1);
    }

    ~ScopedDisableLayerEnv() {
        if (had_prev_) {
            setenv("STEAM_QUICK_RESUME_DISABLE", prev_val_.c_str(), 1);
        } else {
            unsetenv("STEAM_QUICK_RESUME_DISABLE");
        }
    }

private:
    bool had_prev_ = false;
    std::string prev_val_;
};

bool find_memory_type(
    const VkPhysicalDeviceMemoryProperties& props,
    uint32_t type_filter,
    VkMemoryPropertyFlags required_flags,
    VkMemoryPropertyFlags preferred_flags,
    uint32_t& out_index,
    VkMemoryPropertyFlags& out_flags) {
    uint32_t fallback_idx = UINT32_MAX;
    VkMemoryPropertyFlags fallback_flags = 0;

    for (uint32_t i = 0; i < props.memoryTypeCount; ++i) {
        if ((type_filter & (1u << i)) == 0) {
            continue;
        }
        VkMemoryPropertyFlags flags = props.memoryTypes[i].propertyFlags;
        if ((flags & required_flags) != required_flags) {
            continue;
        }
        if ((flags & preferred_flags) == preferred_flags) {
            out_index = i;
            out_flags = flags;
            return true;
        }
        if (fallback_idx == UINT32_MAX) {
            fallback_idx = i;
            fallback_flags = flags;
        }
    }

    if (fallback_idx != UINT32_MAX) {
        out_index = fallback_idx;
        out_flags = fallback_flags;
        return true;
    }
    return false;
}

bool pick_transfer_queue(DeviceData& dev, VkQueue& out_queue, uint32_t& out_family) {
    if (!dev.queues.empty()) {
        out_queue = dev.queues[0]->real;
        out_family = dev.queues[0]->family_index;
        return out_queue != VK_NULL_HANDLE;
    }

    if (!dev.create_snapshot.queue_family_indices.empty() && dev.dispatch.GetDeviceQueue) {
        uint32_t family = dev.create_snapshot.queue_family_indices[0];
        VkQueue q = VK_NULL_HANDLE;
        dev.dispatch.GetDeviceQueue(dev.real_device, family, 0, &q);
        if (q != VK_NULL_HANDLE) {
            out_queue = q;
            out_family = family;
            return true;
        }
    }

    return false;
}

// Initialize all recreated VkQueryPools so every slot has availability=1 on THAW.
// Prevents RADV PKT3_WAIT_REG_MEM GPU ring timeouts when VKD3D-Proton/DX12 resolves
// a pre-freeze or torn-frame query via vkCmdCopyQueryPoolResults(..., VK_QUERY_RESULT_WAIT_BIT).
void initialize_restored_query_pools(DeviceData& dev) {
    if (dev.query_pools.empty() || !dev.dispatch.CreateCommandPool ||
        !dev.dispatch.AllocateCommandBuffers || !dev.dispatch.BeginCommandBuffer ||
        !dev.dispatch.EndCommandBuffer || !dev.dispatch.QueueSubmit ||
        !dev.dispatch.QueueWaitIdle || !dev.dispatch.DestroyCommandPool ||
        !dev.dispatch.CmdResetQueryPool) {
        return;
    }

    VkQueue q = VK_NULL_HANDLE;
    uint32_t q_family = 0;
    bool is_graphics = false;
    bool ts_valid = true;

    for (const auto& wq : dev.queues) {
        if (!wq || wq->real == VK_NULL_HANDLE) continue;
        bool has_gfx = (wq->family_index < dev.queue_family_props.size())
                           ? ((dev.queue_family_props[wq->family_index].queueFlags & VK_QUEUE_GRAPHICS_BIT) != 0)
                           : true;
        if (has_gfx) {
            q = wq->real;
            q_family = wq->family_index;
            is_graphics = true;
            ts_valid = (wq->family_index < dev.queue_family_props.size())
                           ? (dev.queue_family_props[wq->family_index].timestampValidBits > 0)
                           : true;
            break;
        }
        if (q == VK_NULL_HANDLE) {
            q = wq->real;
            q_family = wq->family_index;
            is_graphics = false;
            ts_valid = (wq->family_index < dev.queue_family_props.size())
                           ? (dev.queue_family_props[wq->family_index].timestampValidBits > 0)
                           : true;
        }
    }
    if (q == VK_NULL_HANDLE) {
        if (!pick_transfer_queue(dev, q, q_family) || q == VK_NULL_HANDLE) {
            return;
        }
        is_graphics = (q_family < dev.queue_family_props.size())
                          ? ((dev.queue_family_props[q_family].queueFlags & VK_QUEUE_GRAPHICS_BIT) != 0)
                          : true;
        ts_valid = (q_family < dev.queue_family_props.size())
                       ? (dev.queue_family_props[q_family].timestampValidBits > 0)
                       : true;
    }

    VkCommandPoolCreateInfo pool_ci{};
    pool_ci.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO;
    pool_ci.flags = VK_COMMAND_POOL_CREATE_TRANSIENT_BIT | VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    pool_ci.queueFamilyIndex = q_family;
    VkCommandPool tmp_pool = VK_NULL_HANDLE;
    if (dev.dispatch.CreateCommandPool(dev.real_device, &pool_ci, nullptr, &tmp_pool) != VK_SUCCESS ||
        tmp_pool == VK_NULL_HANDLE) {
        return;
    }

    VkCommandBufferAllocateInfo cb_ai{};
    cb_ai.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO;
    cb_ai.commandPool = tmp_pool;
    cb_ai.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    cb_ai.commandBufferCount = 1;
    VkCommandBuffer cb = VK_NULL_HANDLE;
    if (dev.dispatch.AllocateCommandBuffers(dev.real_device, &cb_ai, &cb) != VK_SUCCESS || cb == VK_NULL_HANDLE) {
        dev.dispatch.DestroyCommandPool(dev.real_device, tmp_pool, nullptr);
        return;
    }
    if (*reinterpret_cast<uintptr_t*>(cb) == ICD_LOADER_MAGIC) {
        *reinterpret_cast<void**>(cb) = *reinterpret_cast<void**>(dev.real_device);
    }

    uint32_t pools_inited = 0;
    uint32_t slots_inited = 0;
    constexpr uint32_t kMaxInitQueriesPerPool = 65536u;
    constexpr uint32_t kChunkQueries = 4096u;

    for (const auto& [_, qprec] : dev.query_pools) {
        if (qprec.real_handle == VK_NULL_HANDLE || qprec.create_info.queryCount == 0 ||
            qprec.create_info.queryCount > kMaxInitQueriesPerPool) {
            continue;
        }
        const VkQueryType qt = qprec.create_info.queryType;
        const bool do_ts = (qt == VK_QUERY_TYPE_TIMESTAMP) && ts_valid && dev.dispatch.CmdWriteTimestamp;
        const bool do_begin_end =
            (qt == VK_QUERY_TYPE_OCCLUSION || qt == VK_QUERY_TYPE_PIPELINE_STATISTICS) &&
            is_graphics && dev.dispatch.CmdBeginQuery && dev.dispatch.CmdEndQuery;
        if (!do_ts && !do_begin_end) {
            continue;
        }

        bool pool_ok = true;
        const uint32_t total_q = qprec.create_info.queryCount;
        for (uint32_t first = 0; first < total_q; first += kChunkQueries) {
            const uint32_t cnt = std::min(kChunkQueries, total_q - first);
            VkCommandBufferBeginInfo bi{};
            bi.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
            bi.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
            if (dev.dispatch.BeginCommandBuffer(cb, &bi) != VK_SUCCESS) {
                pool_ok = false;
                break;
            }
            dev.dispatch.CmdResetQueryPool(cb, qprec.real_handle, first, cnt);
            if (do_ts) {
                for (uint32_t i = 0; i < cnt; ++i) {
                    dev.dispatch.CmdWriteTimestamp(
                        cb, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, qprec.real_handle, first + i);
                }
            } else {
                for (uint32_t i = 0; i < cnt; ++i) {
                    dev.dispatch.CmdBeginQuery(cb, qprec.real_handle, first + i, 0);
                    dev.dispatch.CmdEndQuery(cb, qprec.real_handle, first + i);
                }
            }
            if (dev.dispatch.EndCommandBuffer(cb) != VK_SUCCESS) {
                pool_ok = false;
                break;
            }
            VkSubmitInfo si{};
            si.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO;
            si.commandBufferCount = 1;
            si.pCommandBuffers = &cb;
            if (dev.dispatch.QueueSubmit(q, 1, &si, VK_NULL_HANDLE) != VK_SUCCESS ||
                dev.dispatch.QueueWaitIdle(q) != VK_SUCCESS) {
                pool_ok = false;
                break;
            }
            if (dev.dispatch.ResetCommandBuffer) {
                dev.dispatch.ResetCommandBuffer(cb, 0);
            }
        }
        if (pool_ok) {
            ++pools_inited;
            slots_inited += total_q;
        }
    }

    dev.dispatch.DestroyCommandPool(dev.real_device, tmp_pool, nullptr);
    if (pools_inited > 0) {
        SQR_LOG_INFO("THAW: initialized %u/%zu VkQueryPool(s) (%u query slots marked available)",
                     pools_inited, dev.query_pools.size(), slots_inited);
    }
}

bool alias_drm_vma_to_app_va(void* real_ptr, void* app_va, size_t len) {
    if (!real_ptr || !app_va || len == 0) {
        return false;
    }
    const size_t page_sz = static_cast<size_t>(sysconf(_SC_PAGESIZE));
    const uintptr_t real_addr = reinterpret_cast<uintptr_t>(real_ptr);
    const uintptr_t target_addr = reinterpret_cast<uintptr_t>(app_va);
    if (page_sz == 0 || (real_addr % page_sz) != 0 || (target_addr % page_sz) != 0 || (len % page_sz) != 0) {
        return false;
    }

    // 1. Locate the DRM GEM VMA backing real_ptr in /proc/self/maps
    FILE* maps = std::fopen("/proc/self/maps", "r");
    if (!maps) {
        return false;
    }
    uintptr_t vma_start = 0;
    uintptr_t vma_end = 0;
    uint64_t vma_off = 0;
    std::string vma_path;
    char line[1024];
    while (std::fgets(line, sizeof(line), maps)) {
        unsigned long long s = 0, e = 0, off = 0;
        char perms[8]{};
        char dev[32]{};
        unsigned long long inode = 0;
        char path[512]{};
        int n = std::sscanf(line, "%llx-%llx %7s %llx %31s %llu %511[^\n]", &s, &e, perms, &off, dev, &inode, path);
        if (n >= 7 && real_addr >= static_cast<uintptr_t>(s) && real_addr < static_cast<uintptr_t>(e)) {
            vma_start = static_cast<uintptr_t>(s);
            vma_end = static_cast<uintptr_t>(e);
            vma_off = static_cast<uint64_t>(off);
            vma_path = path;
            break;
        }
    }
    std::fclose(maps);

    if (vma_path.rfind("/dev/dri/", 0) != 0 || (vma_end - real_addr) < len) {
        return false;
    }

    const off_t map_off = static_cast<off_t>(vma_off + (real_addr - vma_start));

    // 2. Find the open DRM fd that owns this GEM BO (probe safely WITHOUT MAP_FIXED first!)
    DIR* dir = opendir("/proc/self/fd");
    if (!dir) {
        return false;
    }
    int owning_fd = -1;
    struct dirent* ent = nullptr;
    while ((ent = readdir(dir)) != nullptr) {
        if (ent->d_name[0] < '0' || ent->d_name[0] > '9') {
            continue;
        }
        int fd = std::atoi(ent->d_name);
        if (fd < 0) {
            continue;
        }
        char fd_link[64];
        char target[512];
        std::snprintf(fd_link, sizeof(fd_link), "/proc/self/fd/%d", fd);
        ssize_t n = readlink(fd_link, target, sizeof(target) - 1);
        if (n <= 0) {
            continue;
        }
        target[n] = '\0';
        if (vma_path != target) {
            continue;
        }
        void* probe = mmap(nullptr, page_sz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, map_off);
        if (probe != MAP_FAILED) {
            munmap(probe, page_sz);
            owning_fd = fd;
            break;
        }
    }
    closedir(dir);

    if (owning_fd < 0) {
        return false;
    }

    // 3. Atomically replace anonymous host RAM at app_va with a zero-copy direct DRM GEM alias!
    void* aliased = mmap(app_va, len, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_FIXED, owning_fd, map_off);
    return aliased == app_va;
}

void* open_private_xlib_display() {
    void* x11_lib = dlopen("libX11.so.6", RTLD_LAZY | RTLD_NOLOAD);
    if (!x11_lib) {
        x11_lib = dlopen("libX11.so.6", RTLD_LAZY);
    }
    if (!x11_lib) {
        return nullptr;
    }
    using PfnXOpenDisplay = void* (*)(const char*);
    auto fn_open = reinterpret_cast<PfnXOpenDisplay>(dlsym(x11_lib, "XOpenDisplay"));
    return fn_open ? fn_open(nullptr) : nullptr;
}

std::mutex g_window_remap_mutex;
std::unordered_map<uint32_t, uint32_t> g_window_remap;

std::string resolve_window_remap_path() {
    if (const char* env_p = std::getenv("STEAM_QUICK_RESUME_WINDOW_REMAP"); env_p && env_p[0] != '\0') {
        return std::string(env_p);
    }
    if (const char* sock_p = std::getenv("STEAM_QUICK_RESUME_SOCK"); sock_p && sock_p[0] != '\0') {
        std::string s(sock_p);
        auto slash = s.find_last_of('/');
        if (slash != std::string::npos) {
            return s.substr(0, slash) + "/window_remap.json";
        }
    }
    if (const char* prog_p = std::getenv("STEAM_QUICK_RESUME_PROGRESS_FILE"); prog_p && prog_p[0] != '\0') {
        std::string s(prog_p);
        auto slash = s.find_last_of('/');
        if (slash != std::string::npos) {
            return s.substr(0, slash) + "/window_remap.json";
        }
    }
    return {};
}

} // namespace

void* open_private_xcb_connection() {
    void* xcb_lib = dlopen("libxcb.so.1", RTLD_LAZY | RTLD_NOLOAD);
    if (!xcb_lib) {
        xcb_lib = dlopen("libxcb.so.1", RTLD_LAZY);
    }
    if (!xcb_lib) {
        return nullptr;
    }
    using PfnXcbConnect = void* (*)(const char*, int*);
    using PfnXcbConnHasErr = int (*)(void*);
    using PfnXcbDisconnect = void (*)(void*);
    auto fn_connect = reinterpret_cast<PfnXcbConnect>(dlsym(xcb_lib, "xcb_connect"));
    auto fn_has_err = reinterpret_cast<PfnXcbConnHasErr>(dlsym(xcb_lib, "xcb_connection_has_error"));
    auto fn_disconnect = reinterpret_cast<PfnXcbDisconnect>(dlsym(xcb_lib, "xcb_disconnect"));
    if (!fn_connect || !fn_has_err || !fn_disconnect) {
        return nullptr;
    }
    void* conn = fn_connect(nullptr, nullptr);
    if (!conn) {
        return nullptr;
    }
    if (fn_has_err(conn) != 0) {
        fn_disconnect(conn);
        return nullptr;
    }
    return conn;
}

void reload_x11_window_remap() {
    const std::string path = resolve_window_remap_path();
    std::unordered_map<uint32_t, uint32_t> parsed;
    if (!path.empty()) {
        std::FILE* fp = std::fopen(path.c_str(), "rb");
        if (fp) {
            char buf[65536];
            size_t n = std::fread(buf, 1, sizeof(buf) - 1, fp);
            std::fclose(fp);
            buf[n] = '\0';
            // Parse flat JSON object {"<old_u32>": <new_u32>, ...}
            const char* p = buf;
            while (*p) {
                while (*p && *p != '"') ++p;
                if (!*p) break;
                ++p;
                char* key_end = nullptr;
                unsigned long old_v = std::strtoul(p, &key_end, 0);
                if (!key_end || key_end == p) {
                    while (*p && *p != '"') ++p;
                    if (*p) ++p;
                    continue;
                }
                p = key_end;
                while (*p && *p != ':') ++p;
                if (!*p) break;
                ++p;
                while (*p && (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r' || *p == '"')) ++p;
                char* val_end = nullptr;
                unsigned long new_v = std::strtoul(p, &val_end, 0);
                if (val_end && val_end != p && old_v != 0 && new_v != 0) {
                    parsed[static_cast<uint32_t>(old_v)] = static_cast<uint32_t>(new_v);
                    p = val_end;
                }
            }
        }
    }
    {
        std::lock_guard<std::mutex> lock(g_window_remap_mutex);
        g_window_remap = std::move(parsed);
    }
}

uint32_t remap_x11_window_id(uint32_t old_win) {
    std::lock_guard<std::mutex> lock(g_window_remap_mutex);
    auto it = g_window_remap.find(old_win);
    return (it != g_window_remap.end() && it->second != 0) ? it->second : old_win;
}

void complete_dropped_query_slots(
    DeviceData& dev,
    VkQueue real_queue,
    uint32_t queue_family_index,
    const std::vector<RecordedQueryUse>& dropped_queries) {
    if (dropped_queries.empty() || real_queue == VK_NULL_HANDLE || dev.real_device == VK_NULL_HANDLE ||
        !dev.dispatch.CreateCommandPool || !dev.dispatch.AllocateCommandBuffers ||
        !dev.dispatch.BeginCommandBuffer || !dev.dispatch.EndCommandBuffer ||
        !dev.dispatch.QueueSubmit || !dev.dispatch.QueueWaitIdle ||
        !dev.dispatch.DestroyCommandPool || !dev.dispatch.CmdResetQueryPool) {
        return;
    }

    struct ResolvedQuerySlot {
        VkQueryPool real_pool = VK_NULL_HANDLE;
        VkQueryType query_type = VK_QUERY_TYPE_OCCLUSION;
        uint32_t query = 0;
    };
    std::vector<ResolvedQuerySlot> resolved;
    bool is_graphics = true;
    bool ts_valid = true;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        if (dev.torn_down_for_freeze) {
            return;
        }
        is_graphics = (queue_family_index < dev.queue_family_props.size())
                          ? ((dev.queue_family_props[queue_family_index].queueFlags & VK_QUEUE_GRAPHICS_BIT) != 0)
                          : true;
        ts_valid = (queue_family_index < dev.queue_family_props.size())
                       ? (dev.queue_family_props[queue_family_index].timestampValidBits > 0)
                       : true;
        resolved.reserve(dropped_queries.size());
        std::unordered_set<uint64_t> seen_slots;
        seen_slots.reserve(dropped_queries.size());
        for (const auto& dq : dropped_queries) {
            auto it = dev.query_pools.find(dq.app_pool);
            if (it == dev.query_pools.end() || it->second.real_handle == VK_NULL_HANDLE ||
                dq.query >= it->second.create_info.queryCount) {
                continue;
            }
            // O(1) deduplication of identical (real_pool, query) slots (UE5 batches >512 occlusion queries!)
            const uint64_t slot_key =
                (reinterpret_cast<uint64_t>(it->second.real_handle) * 0x9E3779B97F4A7C15ULL) ^
                static_cast<uint64_t>(dq.query);
            if (seen_slots.insert(slot_key).second) {
                resolved.push_back({it->second.real_handle, it->second.create_info.queryType, dq.query});
            }
        }
    }
    if (resolved.empty()) {
        return;
    }

    VkCommandPoolCreateInfo pool_ci{};
    pool_ci.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO;
    pool_ci.flags = VK_COMMAND_POOL_CREATE_TRANSIENT_BIT;
    pool_ci.queueFamilyIndex = queue_family_index;
    VkCommandPool tmp_pool = VK_NULL_HANDLE;
    if (dev.dispatch.CreateCommandPool(dev.real_device, &pool_ci, nullptr, &tmp_pool) != VK_SUCCESS ||
        tmp_pool == VK_NULL_HANDLE) {
        return;
    }

    VkCommandBufferAllocateInfo cb_ai{};
    cb_ai.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO;
    cb_ai.commandPool = tmp_pool;
    cb_ai.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    cb_ai.commandBufferCount = 1;
    VkCommandBuffer cb = VK_NULL_HANDLE;
    if (dev.dispatch.AllocateCommandBuffers(dev.real_device, &cb_ai, &cb) != VK_SUCCESS || cb == VK_NULL_HANDLE) {
        dev.dispatch.DestroyCommandPool(dev.real_device, tmp_pool, nullptr);
        return;
    }
    if (*reinterpret_cast<uintptr_t*>(cb) == ICD_LOADER_MAGIC) {
        *reinterpret_cast<void**>(cb) = *reinterpret_cast<void**>(dev.real_device);
    }

    VkCommandBufferBeginInfo bi{};
    bi.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
    bi.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    uint32_t completed = 0;
    if (dev.dispatch.BeginCommandBuffer(cb, &bi) == VK_SUCCESS) {
        for (const auto& r : resolved) {
            const bool do_ts = (r.query_type == VK_QUERY_TYPE_TIMESTAMP) && ts_valid && dev.dispatch.CmdWriteTimestamp;
            const bool do_be =
                (r.query_type == VK_QUERY_TYPE_OCCLUSION || r.query_type == VK_QUERY_TYPE_PIPELINE_STATISTICS) &&
                is_graphics && dev.dispatch.CmdBeginQuery && dev.dispatch.CmdEndQuery;
            if (!do_ts && !do_be) {
                continue;
            }
            dev.dispatch.CmdResetQueryPool(cb, r.real_pool, r.query, 1);
            if (do_ts) {
                dev.dispatch.CmdWriteTimestamp(cb, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, r.real_pool, r.query);
            } else {
                dev.dispatch.CmdBeginQuery(cb, r.real_pool, r.query, 0);
                dev.dispatch.CmdEndQuery(cb, r.real_pool, r.query);
            }
            ++completed;
        }
        if (completed > 0 && dev.dispatch.EndCommandBuffer(cb) == VK_SUCCESS) {
            VkSubmitInfo si{};
            si.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO;
            si.commandBufferCount = 1;
            si.pCommandBuffers = &cb;
            if (dev.dispatch.QueueSubmit(real_queue, 1, &si, VK_NULL_HANDLE) == VK_SUCCESS) {
                dev.dispatch.QueueWaitIdle(real_queue);
                SQR_LOG_INFO("[POST-THAW] Completed %u dropped torn-frame VkQueryPool slot(s) on GPU", completed);
            }
        }
    }
    dev.dispatch.DestroyCommandPool(dev.real_device, tmp_pool, nullptr);
}

void close_owned_surface_connections(void*& owned_xcb, void*& owned_xlib) {
    if (owned_xcb) {
        void* xcb_lib = dlopen("libxcb.so.1", RTLD_LAZY | RTLD_NOLOAD);
        if (xcb_lib) {
            using PfnXcbDisconnect = void (*)(void*);
            auto fn_disconnect = reinterpret_cast<PfnXcbDisconnect>(dlsym(xcb_lib, "xcb_disconnect"));
            if (fn_disconnect) {
                fn_disconnect(owned_xcb);
            }
        }
        owned_xcb = nullptr;
    }
    if (owned_xlib) {
        void* x11_lib = dlopen("libX11.so.6", RTLD_LAZY | RTLD_NOLOAD);
        if (x11_lib) {
            using PfnXCloseDisplay = int (*)(void*);
            auto fn_close = reinterpret_cast<PfnXCloseDisplay>(dlsym(x11_lib, "XCloseDisplay"));
            if (fn_close) {
                fn_close(owned_xlib);
            }
        }
        owned_xlib = nullptr;
    }
}

VramEvictionController& VramEvictionController::instance() {
    static VramEvictionController ctrl;
    return ctrl;
}

bool VramEvictionController::init_staging_context(
    DeviceData& dev,
    VkDeviceSize requested_size,
    StagingContext& ctx,
    bool prefer_cached) {
    if (!dev.dispatch.CreateBuffer || !dev.dispatch.GetBufferMemoryRequirements ||
        !dev.dispatch.AllocateMemory || !dev.dispatch.BindBufferMemory ||
        !dev.dispatch.MapMemory || !dev.dispatch.CreateCommandPool ||
        !dev.dispatch.AllocateCommandBuffers || !dev.dispatch.BeginCommandBuffer ||
        !dev.dispatch.EndCommandBuffer || !dev.dispatch.CmdCopyBuffer ||
        !dev.dispatch.CreateFence || !dev.dispatch.WaitForFences ||
        !dev.dispatch.QueueSubmit) {
        SQR_LOG_ERROR("Missing Vulkan transfer dispatch pointers for staging context");
        return false;
    }

    if (!pick_transfer_queue(dev, ctx.queue, ctx.queue_family_index)) {
        SQR_LOG_ERROR("No VkQueue available on device %p for VRAM staging",
                      static_cast<void*>(dev.real_device));
        return false;
    }

    ctx.staging_size = std::min(std::max<VkDeviceSize>(requested_size, 4096), kMaxStagingChunkBytes);
    const uint32_t desired_slots = (requested_size > ctx.staging_size) ? 2u : 1u;

    VkCommandPoolCreateInfo pool_ci{};
    pool_ci.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO;
    pool_ci.flags = VK_COMMAND_POOL_CREATE_TRANSIENT_BIT | VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    pool_ci.queueFamilyIndex = ctx.queue_family_index;

    VkResult res = dev.dispatch.CreateCommandPool(dev.real_device, &pool_ci, nullptr, &ctx.cmd_pool);
    if (res != VK_SUCCESS) {
        SQR_LOG_ERROR("vkCreateCommandPool(staging) failed (VkResult=%d)", static_cast<int>(res));
        destroy_staging_context(dev, ctx);
        return false;
    }

    ctx.slot_count = 0;
    for (uint32_t s = 0; s < desired_slots; ++s) {
        StagingSlot& slot = ctx.slots[s];

        VkBufferCreateInfo buf_ci{};
        buf_ci.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO;
        buf_ci.size = ctx.staging_size;
        buf_ci.usage = VK_BUFFER_USAGE_TRANSFER_SRC_BIT | VK_BUFFER_USAGE_TRANSFER_DST_BIT;
        buf_ci.sharingMode = VK_SHARING_MODE_EXCLUSIVE;

        res = dev.dispatch.CreateBuffer(dev.real_device, &buf_ci, nullptr, &slot.staging_buf);
        if (res != VK_SUCCESS) {
            if (s == 0) {
                SQR_LOG_ERROR("vkCreateBuffer(staging) failed (VkResult=%d)", static_cast<int>(res));
                destroy_staging_context(dev, ctx);
                return false;
            }
            break;
        }

        VkMemoryRequirements mem_reqs{};
        dev.dispatch.GetBufferMemoryRequirements(dev.real_device, slot.staging_buf, &mem_reqs);

        uint32_t mem_type_idx = 0;
        VkMemoryPropertyFlags mem_flags = 0;
        VkMemoryPropertyFlags preferred_flags =
            VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT;
        if (prefer_cached) {
            preferred_flags |= VK_MEMORY_PROPERTY_HOST_CACHED_BIT;
        }
        if (!find_memory_type(
                dev.memory_properties,
                mem_reqs.memoryTypeBits,
                VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT,
                preferred_flags,
                mem_type_idx,
                mem_flags)) {
            if (s == 0) {
                SQR_LOG_ERROR("No HOST_VISIBLE memory type available for VRAM staging buffer");
                destroy_staging_context(dev, ctx);
                return false;
            }
            dev.dispatch.DestroyBuffer(dev.real_device, slot.staging_buf, nullptr);
            slot.staging_buf = VK_NULL_HANDLE;
            break;
        }

        if (s == 0) {
            ctx.is_host_coherent = (mem_flags & VK_MEMORY_PROPERTY_HOST_COHERENT_BIT) != 0;
        }

        VkMemoryAllocateInfo alloc_ci{};
        alloc_ci.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO;
        alloc_ci.allocationSize = mem_reqs.size;
        alloc_ci.memoryTypeIndex = mem_type_idx;

        res = dev.dispatch.AllocateMemory(dev.real_device, &alloc_ci, nullptr, &slot.staging_mem);
        if (res != VK_SUCCESS) {
            if (s == 0) {
                SQR_LOG_ERROR("vkAllocateMemory(staging, %llu bytes) failed (VkResult=%d)",
                              static_cast<unsigned long long>(mem_reqs.size), static_cast<int>(res));
                destroy_staging_context(dev, ctx);
                return false;
            }
            dev.dispatch.DestroyBuffer(dev.real_device, slot.staging_buf, nullptr);
            slot.staging_buf = VK_NULL_HANDLE;
            break;
        }

        res = dev.dispatch.BindBufferMemory(dev.real_device, slot.staging_buf, slot.staging_mem, 0);
        if (res != VK_SUCCESS) {
            if (s == 0) {
                SQR_LOG_ERROR("vkBindBufferMemory(staging) failed (VkResult=%d)", static_cast<int>(res));
                destroy_staging_context(dev, ctx);
                return false;
            }
            dev.dispatch.FreeMemory(dev.real_device, slot.staging_mem, nullptr);
            dev.dispatch.DestroyBuffer(dev.real_device, slot.staging_buf, nullptr);
            slot.staging_mem = VK_NULL_HANDLE;
            slot.staging_buf = VK_NULL_HANDLE;
            break;
        }

        res = dev.dispatch.MapMemory(dev.real_device, slot.staging_mem, 0, mem_reqs.size, 0, &slot.mapped_ptr);
        if (res != VK_SUCCESS || !slot.mapped_ptr) {
            if (s == 0) {
                SQR_LOG_ERROR("vkMapMemory(staging) failed (VkResult=%d)", static_cast<int>(res));
                destroy_staging_context(dev, ctx);
                return false;
            }
            dev.dispatch.FreeMemory(dev.real_device, slot.staging_mem, nullptr);
            dev.dispatch.DestroyBuffer(dev.real_device, slot.staging_buf, nullptr);
            slot.staging_mem = VK_NULL_HANDLE;
            slot.staging_buf = VK_NULL_HANDLE;
            break;
        }

        VkCommandBufferAllocateInfo cb_ai{};
        cb_ai.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO;
        cb_ai.commandPool = ctx.cmd_pool;
        cb_ai.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
        cb_ai.commandBufferCount = 1;

        res = dev.dispatch.AllocateCommandBuffers(dev.real_device, &cb_ai, &slot.cmd_buf);
        if (res != VK_SUCCESS) {
            if (s == 0) {
                SQR_LOG_ERROR("vkAllocateCommandBuffers(staging) failed (VkResult=%d)", static_cast<int>(res));
                destroy_staging_context(dev, ctx);
                return false;
            }
            break;
        }

        VkFenceCreateInfo fence_ci{};
        fence_ci.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO;
        res = dev.dispatch.CreateFence(dev.real_device, &fence_ci, nullptr, &slot.fence);
        if (res != VK_SUCCESS) {
            if (s == 0) {
                SQR_LOG_ERROR("vkCreateFence(staging) failed (VkResult=%d)", static_cast<int>(res));
                destroy_staging_context(dev, ctx);
                return false;
            }
            break;
        }

        ctx.slot_count = s + 1;
    }

    return ctx.slot_count > 0;
}

void VramEvictionController::destroy_staging_context(DeviceData& dev, StagingContext& ctx) {
    for (uint32_t s = 0; s < 2; ++s) {
        StagingSlot& slot = ctx.slots[s];
        if (slot.fence != VK_NULL_HANDLE && dev.dispatch.DestroyFence) {
            dev.dispatch.DestroyFence(dev.real_device, slot.fence, nullptr);
            slot.fence = VK_NULL_HANDLE;
        }
        slot.cmd_buf = VK_NULL_HANDLE;
        if (slot.mapped_ptr && slot.staging_mem != VK_NULL_HANDLE && dev.dispatch.UnmapMemory) {
            dev.dispatch.UnmapMemory(dev.real_device, slot.staging_mem);
            slot.mapped_ptr = nullptr;
        }
        if (slot.staging_buf != VK_NULL_HANDLE && dev.dispatch.DestroyBuffer) {
            dev.dispatch.DestroyBuffer(dev.real_device, slot.staging_buf, nullptr);
            slot.staging_buf = VK_NULL_HANDLE;
        }
        if (slot.staging_mem != VK_NULL_HANDLE && dev.dispatch.FreeMemory) {
            dev.dispatch.FreeMemory(dev.real_device, slot.staging_mem, nullptr);
            slot.staging_mem = VK_NULL_HANDLE;
        }
    }
    ctx.slot_count = 0;
    if (ctx.cmd_pool != VK_NULL_HANDLE && dev.dispatch.DestroyCommandPool) {
        dev.dispatch.DestroyCommandPool(dev.real_device, ctx.cmd_pool, nullptr);
        ctx.cmd_pool = VK_NULL_HANDLE;
    }
}

// ---------------------------------------------------------------------------
// FREEZE (Milestone 2)
// ---------------------------------------------------------------------------

sqr_ipc_status_t VramEvictionController::freeze(LayerRuntime& runtime) {
    if (runtime.lifecycle_state() != SQR_STATE_RUNNING) {
        SQR_LOG_WARN("FREEZE rejected: current state=%u", static_cast<unsigned>(runtime.lifecycle_state()));
        return SQR_STATUS_ERR_INVALID_STATE;
    }

    auto& tel = runtime.telemetry();
    SQR_LOG_INFO(
        "FREEZE started: signaling freeze_requested & acquiring freeze gate (active waiters: sem=%u fen=%u acq=%u pres=%u)...",
        tel.active_wait_sems.load(std::memory_order_relaxed),
        tel.active_wait_fences.load(std::memory_order_relaxed),
        tel.active_acquires.load(std::memory_order_relaxed),
        tel.active_wait_presents.load(std::memory_order_relaxed));
    runtime.set_lifecycle_state(SQR_STATE_FREEZING);

    // Best-effort alignment to the next vkQueuePresentKHR frame boundary (capped at 40 ms)
    // so actively rendering games freeze cleanly between frames rather than mid-command-recording.
    if (tel.presents_ok.load(std::memory_order_relaxed) > 0) {
        bool has_swapchain = false;
        for (const auto& d : runtime.snapshot_all_devices()) {
            std::lock_guard<std::mutex> dl(d->state_mutex);
            if (!d->swapchains.empty()) {
                has_swapchain = true;
                break;
            }
        }
        if (has_swapchain) {
            const uint64_t epoch0 = tel.present_epoch.load(std::memory_order_acquire);
            const auto t_align0 = std::chrono::steady_clock::now();
            while (tel.present_epoch.load(std::memory_order_acquire) == epoch0) {
                const auto elapsed_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                    std::chrono::steady_clock::now() - t_align0).count();
                if (elapsed_ms >= 40) {
                    break;
                }
                std::this_thread::sleep_for(std::chrono::milliseconds(1));
            }
            if (tel.present_epoch.load(std::memory_order_acquire) != epoch0) {
                const double align_ms = std::chrono::duration<double, std::milli>(
                    std::chrono::steady_clock::now() - t_align0).count();
                SQR_LOG_DEBUG("FREEZE: aligned to vkQueuePresentKHR boundary in %.1f ms", align_ms);
            }
        }
    }

    runtime.set_freeze_requested(true);

    const auto t_freeze_start = std::chrono::steady_clock::now();
    active_freeze_lock_ = std::unique_lock<std::shared_mutex>(runtime.freeze_gate());
    const double gate_ms =
        std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t_freeze_start).count();

    auto devices = runtime.snapshot_all_devices();
    SQR_LOG_INFO("FREEZE gate acquired in %.1f ms. Active VkDevices: %zu", gate_ms, devices.size());

    for (const auto& dev : devices) {
        const auto t_idle0 = std::chrono::steady_clock::now();
        if (dev->dispatch.DeviceWaitIdle) {
            VkResult idle_res = dev->dispatch.DeviceWaitIdle(dev->real_device);
            if (idle_res != VK_SUCCESS) {
                SQR_LOG_ERROR("vkDeviceWaitIdle failed on device %p (VkResult=%d)",
                              static_cast<void*>(dev->real_device), static_cast<int>(idle_res));
                runtime.set_freeze_requested(false);
                if (active_freeze_lock_.owns_lock()) {
                    active_freeze_lock_.unlock();
                }
                runtime.set_lifecycle_state(SQR_STATE_ERROR);
                return SQR_STATUS_ERR_VULKAN;
            }
        }
        const double wait_idle_ms =
            std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t_idle0).count();

        // Snapshot fence signaled states and mid-flight swapchain acquire state before teardown.
        {
            std::lock_guard<std::mutex> lock(dev->state_mutex);
            if (dev->dispatch.GetFenceStatus) {
                for (auto& [_, frec] : dev->fences) {
                    frec.signaled_at_freeze =
                        frec.used_as_present_fence ||
                        (dev->dispatch.GetFenceStatus(dev->real_device, frec.real_handle) == VK_SUCCESS);
                }
            }
            for (auto& [_, srec] : dev->swapchains) {
                srec.thawed_swapchain = true;
                srec.trigger_out_of_date_once = true;
                if (srec.frame_acquired_in_flight) {
                    auto sem_it = dev->semaphores.find(srec.last_acquire_semaphore);
                    if (sem_it != dev->semaphores.end()) {
                        sem_it->second.acquired_pending = true;
                        sem_it->second.binary_signaled = true;
                    }
                }
            }
        }

        const auto t_evict0 = std::chrono::steady_clock::now();
        sqr_ipc_status_t evict_status = evict_device_memory(*dev);
        const double evict_ms =
            std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t_evict0).count();
        if (evict_status != SQR_STATUS_OK) {
            SQR_LOG_ERROR("VRAM eviction failed on device %p (status=%u)",
                          static_cast<void*>(dev->real_device), static_cast<unsigned>(evict_status));
            runtime.set_freeze_requested(false);
            if (active_freeze_lock_.owns_lock()) {
                active_freeze_lock_.unlock();
            }
            runtime.set_lifecycle_state(SQR_STATE_ERROR);
            return evict_status;
        }

        const auto t_td0 = std::chrono::steady_clock::now();
        teardown_device_for_criu(*dev);
        const double td_ms =
            std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t_td0).count();
        SQR_LOG_INFO("FREEZE device timings: wait_idle=%.1fms evict=%.1fms teardown=%.1fms",
                     wait_idle_ms, evict_ms, td_ms);
    }

    auto instances = runtime.snapshot_all_instances();
    for (const auto& inst : instances) {
        teardown_instance_for_criu(*inst);
    }

    const double total_freeze_ms =
        std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t_freeze_start).count();
    uint32_t open_drm = LayerRuntime::count_open_drm_render_fds();
    uint32_t drm_vmas = LayerRuntime::count_drm_render_vmas();
    SQR_LOG_INFO("FREEZE complete in %.1f ms (gate=%.1f ms). Remaining open /dev/dri/renderD* fds: %u, VMAs: %u",
                 total_freeze_ms, gate_ms, open_drm, drm_vmas);

    runtime.set_lifecycle_state(SQR_STATE_FROZEN);
    if (open_drm > 0 || drm_vmas > 0) {
        SQR_LOG_WARN("DRM render resources still present (fds=%u, vmas=%u) after teardown",
                     open_drm, drm_vmas);
        return SQR_STATUS_ERR_DRM_STILL_OPEN;
    }

    return SQR_STATUS_OK;
}

sqr_ipc_status_t VramEvictionController::evict_device_memory(DeviceData& dev) {
    std::lock_guard<std::mutex> lock(dev.state_mutex);

    VkDeviceSize max_dma_evict_size = 0;
    auto should_dma_evict = [](const MemoryAllocationRecord& rec) -> bool {
        if (!rec.is_host_visible) {
            return true;
        }
        // Uncached write-combined HOST_VISIBLE memory (e.g. Resizable BAR VRAM or WC GTT) is
        // 20-50x slower for CPU memcpy reads than GPU DMA -> HOST_CACHED staging buffer!
        if ((rec.property_flags & VK_MEMORY_PROPERTY_HOST_CACHED_BIT) == 0 &&
            rec.is_host_coherent &&
            !(rec.is_mapped && rec.shadow_ptr) &&
            rec.size >= 256ull * 1024ull) {
            return true;
        }
        return false;
    };
    uint64_t total_planned = 0;
    for (const auto& [_, rec] : dev.allocations) {
        total_planned += rec.size;
        if (should_dma_evict(rec) && rec.size > max_dma_evict_size) {
            max_dma_evict_size = rec.size;
        }
    }

    StagingContext staging{};
    bool has_staging = false;
    if (max_dma_evict_size > 0) {
        has_staging = init_staging_context(dev, max_dma_evict_size, staging, /*prefer_cached=*/true);
        if (!has_staging) {
            return SQR_STATUS_ERR_VULKAN;
        }
    }

    const auto t_evict_start = std::chrono::steady_clock::now();
    const bool report_progress = total_planned >= (16ull * 1024ull * 1024ull);
    const uint32_t total_allocs = static_cast<uint32_t>(dev.allocations.size());
    if (report_progress) {
        write_vram_progress("evict", 0, total_planned, 0.0, 0, total_allocs);
    }

    uint64_t total_evicted = 0;
    uint64_t dma_bytes = 0;
    uint64_t cpu_bytes = 0;
    uint32_t host_vis_count = 0;
    uint32_t dev_local_count = 0;
    uint32_t allocs_done = 0;
    sqr_ipc_status_t final_status = SQR_STATUS_OK;

    for (auto& [_, rec] : dev.allocations) {
        if (rec.size == 0) {
            ++allocs_done;
            continue;
        }

        sqr_ipc_status_t status = SQR_STATUS_OK;
        if (should_dma_evict(rec)) {
            status = evict_device_local_allocation(dev, staging, rec);
            if (status == SQR_STATUS_OK && rec.is_host_visible && rec.host_backup.size() < rec.size) {
                // Fallback to direct CPU map if buffer aliasing didn't match this memory type
                status = evict_host_visible_allocation(dev, rec);
                if (status == SQR_STATUS_OK) {
                    cpu_bytes += static_cast<uint64_t>(rec.host_backup.size());
                }
            } else if (status == SQR_STATUS_OK) {
                dma_bytes += static_cast<uint64_t>(rec.host_backup.size());
            }
            if (status == SQR_STATUS_OK) {
                if (rec.is_host_visible) ++host_vis_count;
                else ++dev_local_count;
            }
        } else {
            status = evict_host_visible_allocation(dev, rec);
            if (status == SQR_STATUS_OK) {
                ++host_vis_count;
                cpu_bytes += static_cast<uint64_t>(rec.host_backup.size());
            }
        }

        if (status != SQR_STATUS_OK) {
            final_status = status;
            break;
        }
        total_evicted += static_cast<uint64_t>(rec.host_backup.size());
        ++allocs_done;
        if (report_progress) {
            double elapsed_s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t_evict_start).count();
            write_vram_progress("evict", total_evicted, total_planned, elapsed_s, allocs_done, total_allocs);
        }
    }

    if (has_staging) {
        destroy_staging_context(dev, staging);
    }

    if (final_status == SQR_STATUS_OK) {
        double elapsed_s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t_evict_start).count();
        double mbps = (elapsed_s > 0.001) ? (static_cast<double>(total_evicted) / (1024.0 * 1024.0)) / elapsed_s : 0.0;
        SQR_LOG_INFO(
            "Evicted %zu allocations (%u host-visible, %u device-local; %llu bytes backed up: dma=%.1fMiB cpu=%.1fMiB @ %.1f MB/s) for device %p",
            dev.allocations.size(),
            host_vis_count,
            dev_local_count,
            static_cast<unsigned long long>(total_evicted),
            static_cast<double>(dma_bytes) / (1024.0 * 1024.0),
            static_cast<double>(cpu_bytes) / (1024.0 * 1024.0),
            mbps,
            static_cast<void*>(dev.real_device));
    }
    return final_status;
}

sqr_ipc_status_t VramEvictionController::evict_host_visible_allocation(
    DeviceData& dev,
    MemoryAllocationRecord& rec) {
    try {
        rec.host_backup.resize(static_cast<size_t>(rec.size));
    } catch (const std::bad_alloc&) {
        return SQR_STATUS_ERR_OOM;
    }

    // If the app has a shadow mapping currently active, shadow_ptr holds the latest CPU writes.
    if (rec.is_mapped && rec.shadow_ptr) {
        std::memcpy(rec.host_backup.data(), rec.shadow_ptr, static_cast<size_t>(rec.size));
        rec.evicted = true;
        return SQR_STATUS_OK;
    }

    void* ptr = rec.real_mapped_ptr;
    bool temp_mapped = false;
    if (!ptr) {
        if (!dev.dispatch.MapMemory) {
            return SQR_STATUS_ERR_VULKAN;
        }
        VkResult res = dev.dispatch.MapMemory(dev.real_device, rec.real_handle, 0, rec.size, 0, &ptr);
        if (res != VK_SUCCESS || !ptr) {
            SQR_LOG_ERROR("vkMapMemory failed during eviction (handle=%p, VkResult=%d)",
                          static_cast<void*>(rec.real_handle), static_cast<int>(res));
            return SQR_STATUS_ERR_VULKAN;
        }
        temp_mapped = true;
    }

    if (!rec.is_host_coherent && dev.dispatch.InvalidateMappedMemoryRanges) {
        VkMappedMemoryRange range{};
        range.sType = VK_STRUCTURE_TYPE_MAPPED_MEMORY_RANGE;
        range.memory = rec.real_handle;
        range.offset = 0;
        range.size = VK_WHOLE_SIZE;
        dev.dispatch.InvalidateMappedMemoryRanges(dev.real_device, 1, &range);
    }

    std::memcpy(rec.host_backup.data(), ptr, static_cast<size_t>(rec.size));

    if (temp_mapped && dev.dispatch.UnmapMemory) {
        dev.dispatch.UnmapMemory(dev.real_device, rec.real_handle);
    }

    rec.evicted = true;
    return SQR_STATUS_OK;
}

sqr_ipc_status_t VramEvictionController::evict_device_local_allocation(
    DeviceData& dev,
    StagingContext& staging,
    MemoryAllocationRecord& rec) {
    VkBufferCreateInfo alias_ci{};
    alias_ci.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO;
    alias_ci.size = rec.size;
    alias_ci.usage = VK_BUFFER_USAGE_TRANSFER_SRC_BIT;
    alias_ci.sharingMode = VK_SHARING_MODE_EXCLUSIVE;

    VkBuffer alias_buf = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateBuffer(dev.real_device, &alias_ci, nullptr, &alias_buf);
    if (res != VK_SUCCESS) {
        return SQR_STATUS_ERR_VULKAN;
    }

    VkMemoryRequirements reqs{};
    dev.dispatch.GetBufferMemoryRequirements(dev.real_device, alias_buf, &reqs);

    if ((reqs.memoryTypeBits & (1u << rec.memory_type_index)) == 0) {
        dev.dispatch.DestroyBuffer(dev.real_device, alias_buf, nullptr);
        return SQR_STATUS_OK;
    }

    VkDeviceSize copy_total = rec.size;
    if (reqs.size > rec.size) {
        VkDeviceSize align = (reqs.alignment > 0) ? reqs.alignment : 1;
        copy_total = (rec.size / align) * align;
        dev.dispatch.DestroyBuffer(dev.real_device, alias_buf, nullptr);
        if (copy_total == 0) {
            return SQR_STATUS_OK;
        }
        alias_ci.size = copy_total;
        res = dev.dispatch.CreateBuffer(dev.real_device, &alias_ci, nullptr, &alias_buf);
        if (res != VK_SUCCESS) {
            return SQR_STATUS_ERR_VULKAN;
        }
    }

    res = dev.dispatch.BindBufferMemory(dev.real_device, alias_buf, rec.real_handle, 0);
    if (res != VK_SUCCESS) {
        dev.dispatch.DestroyBuffer(dev.real_device, alias_buf, nullptr);
        return SQR_STATUS_ERR_VULKAN;
    }

    try {
        rec.host_backup.resize(static_cast<size_t>(copy_total));
    } catch (const std::bad_alloc&) {
        dev.dispatch.DestroyBuffer(dev.real_device, alias_buf, nullptr);
        return SQR_STATUS_ERR_OOM;
    }

    // Double-buffered async pipelined DMA readback: GPU DMA of chunk N+1 overlaps CPU memcpy of chunk N!
    const uint32_t num_slots = (staging.slot_count >= 2 && copy_total > staging.staging_size) ? 2u : 1u;
    struct PendingRead {
        bool active = false;
        VkDeviceSize offset = 0;
        VkDeviceSize size = 0;
    };
    PendingRead pending[2]{};

    auto submit_read = [&](uint32_t s, VkDeviceSize off, VkDeviceSize len) -> VkResult {
        StagingSlot& slot = staging.slots[s];
        if (dev.dispatch.ResetCommandBuffer) {
            dev.dispatch.ResetCommandBuffer(slot.cmd_buf, 0);
        }
        VkCommandBufferBeginInfo begin_info{};
        begin_info.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
        begin_info.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
        VkResult r = dev.dispatch.BeginCommandBuffer(slot.cmd_buf, &begin_info);
        if (r != VK_SUCCESS) return r;

        VkBufferCopy region{};
        region.srcOffset = off;
        region.dstOffset = 0;
        region.size = len;
        dev.dispatch.CmdCopyBuffer(slot.cmd_buf, alias_buf, slot.staging_buf, 1, &region);

        r = dev.dispatch.EndCommandBuffer(slot.cmd_buf);
        if (r != VK_SUCCESS) return r;

        if (dev.dispatch.ResetFences) {
            dev.dispatch.ResetFences(dev.real_device, 1, &slot.fence);
        }
        VkSubmitInfo submit_info{};
        submit_info.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO;
        submit_info.commandBufferCount = 1;
        submit_info.pCommandBuffers = &slot.cmd_buf;
        r = dev.dispatch.QueueSubmit(staging.queue, 1, &submit_info, slot.fence);
        if (r == VK_SUCCESS) {
            pending[s] = {true, off, len};
        }
        return r;
    };

    auto finish_read = [&](uint32_t s) -> VkResult {
        if (!pending[s].active) return VK_SUCCESS;
        StagingSlot& slot = staging.slots[s];
        VkResult r = dev.dispatch.WaitForFences(
            dev.real_device, 1, &slot.fence, VK_TRUE, std::numeric_limits<uint64_t>::max());
        if (r != VK_SUCCESS) return r;
        if (!staging.is_host_coherent && dev.dispatch.InvalidateMappedMemoryRanges) {
            VkMappedMemoryRange range{};
            range.sType = VK_STRUCTURE_TYPE_MAPPED_MEMORY_RANGE;
            range.memory = slot.staging_mem;
            range.offset = 0;
            range.size = VK_WHOLE_SIZE;
            dev.dispatch.InvalidateMappedMemoryRanges(dev.real_device, 1, &range);
        }
        parallel_memcpy(
            rec.host_backup.data() + pending[s].offset,
            slot.mapped_ptr,
            static_cast<size_t>(pending[s].size));
        pending[s].active = false;
        return VK_SUCCESS;
    };

    VkDeviceSize offset = 0;
    uint32_t cur_slot = 0;
    while (offset < copy_total) {
        if (pending[cur_slot].active) {
            res = finish_read(cur_slot);
            if (res != VK_SUCCESS) {
                dev.dispatch.DestroyBuffer(dev.real_device, alias_buf, nullptr);
                return SQR_STATUS_ERR_VULKAN;
            }
        }
        VkDeviceSize chunk = std::min(copy_total - offset, staging.staging_size);
        res = submit_read(cur_slot, offset, chunk);
        if (res != VK_SUCCESS) {
            dev.dispatch.DestroyBuffer(dev.real_device, alias_buf, nullptr);
            return SQR_STATUS_ERR_VULKAN;
        }
        offset += chunk;
        cur_slot = (cur_slot + 1u) % num_slots;
    }

    // Drain any remaining in-flight slots
    for (uint32_t i = 0; i < num_slots; ++i) {
        uint32_t s = (cur_slot + i) % num_slots;
        if (pending[s].active) {
            res = finish_read(s);
            if (res != VK_SUCCESS) {
                dev.dispatch.DestroyBuffer(dev.real_device, alias_buf, nullptr);
                return SQR_STATUS_ERR_VULKAN;
            }
        }
    }

    dev.dispatch.DestroyBuffer(dev.real_device, alias_buf, nullptr);
    rec.evicted = true;
    return SQR_STATUS_OK;
}

void VramEvictionController::teardown_device_for_criu(DeviceData& dev) {
    std::lock_guard<std::mutex> lock(dev.state_mutex);

    // Snapshot the Vulkan Loader's device dispatch table before terminator_DestroyDevice
    // frees loader_device, and point all wrapped dispatchable handles at our owned copy.
    if (!dev.has_preserved_loader_dispatch && dev.wrapped_device != nullptr) {
        void* loader_disp = *reinterpret_cast<void**>(dev.wrapped_device);
        if (loader_disp && reinterpret_cast<uintptr_t>(loader_disp) != ICD_LOADER_MAGIC) {
            std::memcpy(dev.preserved_loader_dispatch, loader_disp, sizeof(dev.preserved_loader_dispatch));
            dev.has_preserved_loader_dispatch = true;
            void* owned_disp = dev.preserved_loader_dispatch;
            *reinterpret_cast<void**>(dev.wrapped_device) = owned_disp;
            for (auto& wq : dev.queues) {
                *reinterpret_cast<void**>(wq.get()) = owned_disp;
            }
            for (auto& wcb : dev.command_buffers) {
                *reinterpret_cast<void**>(wcb.get()) = owned_disp;
            }
        }
    }

    // Snapshot GPU virtual addresses & descriptor-buffer capture/replay blobs before teardown
    if (dev.dispatch.GetDeviceProcAddr) {
        uint32_t pinned_mems = 0, pinned_bufs = 0, pinned_imgs = 0, pinned_ivs = 0, pinned_samps = 0;
        if (dev.bda_capture_replay_enabled) {
            auto get_mem_addr = reinterpret_cast<PFN_vkGetDeviceMemoryOpaqueCaptureAddress>(
                dev.dispatch.GetDeviceProcAddr(dev.real_device, "vkGetDeviceMemoryOpaqueCaptureAddress"));
            if (!get_mem_addr) {
                get_mem_addr = reinterpret_cast<PFN_vkGetDeviceMemoryOpaqueCaptureAddress>(
                    dev.dispatch.GetDeviceProcAddr(dev.real_device, "vkGetDeviceMemoryOpaqueCaptureAddressKHR"));
            }
            if (get_mem_addr) {
                for (auto& [_, rec] : dev.allocations) {
                    if ((rec.allocate_flags & VK_MEMORY_ALLOCATE_DEVICE_ADDRESS_CAPTURE_REPLAY_BIT) &&
                        rec.real_handle != VK_NULL_HANDLE) {
                        VkDeviceMemoryOpaqueCaptureAddressInfo info{};
                        info.sType = VK_STRUCTURE_TYPE_DEVICE_MEMORY_OPAQUE_CAPTURE_ADDRESS_INFO;
                        info.memory = rec.real_handle;
                        rec.opaque_capture_address = get_mem_addr(dev.real_device, &info);
                        if (rec.opaque_capture_address != 0) {
                            ++pinned_mems;
                        }
                    }
                }
            }
            auto get_buf_addr = reinterpret_cast<PFN_vkGetBufferOpaqueCaptureAddress>(
                dev.dispatch.GetDeviceProcAddr(dev.real_device, "vkGetBufferOpaqueCaptureAddress"));
            if (!get_buf_addr) {
                get_buf_addr = reinterpret_cast<PFN_vkGetBufferOpaqueCaptureAddress>(
                    dev.dispatch.GetDeviceProcAddr(dev.real_device, "vkGetBufferOpaqueCaptureAddressKHR"));
            }
            if (get_buf_addr) {
                for (auto& [_, brec] : dev.buffers) {
                    if ((brec.create_info.flags & VK_BUFFER_CREATE_DEVICE_ADDRESS_CAPTURE_REPLAY_BIT) &&
                        brec.bound && brec.real_handle != VK_NULL_HANDLE) {
                        VkBufferDeviceAddressInfo info{};
                        info.sType = VK_STRUCTURE_TYPE_BUFFER_DEVICE_ADDRESS_INFO;
                        info.buffer = brec.real_handle;
                        brec.opaque_capture_address = get_buf_addr(dev.real_device, &info);
                        if (brec.opaque_capture_address != 0) ++pinned_bufs;
                    }
                }
            }
        }
        if (dev.desc_buf_capture_replay_enabled) {
            auto get_buf_dd = reinterpret_cast<PFN_vkGetBufferOpaqueCaptureDescriptorDataEXT>(
                dev.dispatch.GetDeviceProcAddr(dev.real_device, "vkGetBufferOpaqueCaptureDescriptorDataEXT"));
            auto get_img_dd = reinterpret_cast<PFN_vkGetImageOpaqueCaptureDescriptorDataEXT>(
                dev.dispatch.GetDeviceProcAddr(dev.real_device, "vkGetImageOpaqueCaptureDescriptorDataEXT"));
            auto get_iv_dd = reinterpret_cast<PFN_vkGetImageViewOpaqueCaptureDescriptorDataEXT>(
                dev.dispatch.GetDeviceProcAddr(dev.real_device, "vkGetImageViewOpaqueCaptureDescriptorDataEXT"));
            auto get_samp_dd = reinterpret_cast<PFN_vkGetSamplerOpaqueCaptureDescriptorDataEXT>(
                dev.dispatch.GetDeviceProcAddr(dev.real_device, "vkGetSamplerOpaqueCaptureDescriptorDataEXT"));
            if (get_buf_dd && dev.buf_capture_data_size > 0) {
                for (auto& [_, brec] : dev.buffers) {
                    const bool is_bound_or_sparse = brec.bound || !brec.sparse_binds.empty();
                    if ((brec.create_info.flags & VK_BUFFER_CREATE_DESCRIPTOR_BUFFER_CAPTURE_REPLAY_BIT_EXT) &&
                        is_bound_or_sparse && brec.real_handle != VK_NULL_HANDLE) {
                        brec.capture_descriptor_data.resize(dev.buf_capture_data_size);
                        VkBufferCaptureDescriptorDataInfoEXT info{};
                        info.sType = VK_STRUCTURE_TYPE_BUFFER_CAPTURE_DESCRIPTOR_DATA_INFO_EXT;
                        info.buffer = brec.real_handle;
                        if (get_buf_dd(dev.real_device, &info, brec.capture_descriptor_data.data()) != VK_SUCCESS) {
                            brec.capture_descriptor_data.clear();
                        }
                    }
                }
            }
            if (get_img_dd && dev.img_capture_data_size > 0) {
                for (auto& [_, irec] : dev.images) {
                    const bool is_bound_or_sparse =
                        irec.bound || !irec.sparse_opaque_binds.empty() || !irec.sparse_image_binds.empty();
                    if (!irec.is_swapchain_image && is_bound_or_sparse &&
                        (irec.create_info.flags & VK_IMAGE_CREATE_DESCRIPTOR_BUFFER_CAPTURE_REPLAY_BIT_EXT) &&
                        irec.real_handle != VK_NULL_HANDLE) {
                        irec.capture_descriptor_data.resize(dev.img_capture_data_size);
                        VkImageCaptureDescriptorDataInfoEXT info{};
                        info.sType = VK_STRUCTURE_TYPE_IMAGE_CAPTURE_DESCRIPTOR_DATA_INFO_EXT;
                        info.image = irec.real_handle;
                        if (get_img_dd(dev.real_device, &info, irec.capture_descriptor_data.data()) == VK_SUCCESS) {
                            ++pinned_imgs;
                        } else {
                            irec.capture_descriptor_data.clear();
                        }
                    }
                }
            }
            if (get_iv_dd && dev.img_view_capture_data_size > 0) {
                for (auto& [_, ivrec] : dev.image_views) {
                    if ((ivrec.create_info.flags & VK_IMAGE_VIEW_CREATE_DESCRIPTOR_BUFFER_CAPTURE_REPLAY_BIT_EXT) &&
                        ivrec.real_handle != VK_NULL_HANDLE) {
                        ivrec.capture_descriptor_data.resize(dev.img_view_capture_data_size);
                        VkImageViewCaptureDescriptorDataInfoEXT info{};
                        info.sType = VK_STRUCTURE_TYPE_IMAGE_VIEW_CAPTURE_DESCRIPTOR_DATA_INFO_EXT;
                        info.imageView = ivrec.real_handle;
                        if (get_iv_dd(dev.real_device, &info, ivrec.capture_descriptor_data.data()) == VK_SUCCESS) {
                            ++pinned_ivs;
                        } else {
                            ivrec.capture_descriptor_data.clear();
                        }
                    }
                }
            }
            if (get_samp_dd && dev.sampler_capture_data_size > 0) {
                for (auto& [_, srec] : dev.samplers) {
                    if ((srec.create_info.flags & VK_SAMPLER_CREATE_DESCRIPTOR_BUFFER_CAPTURE_REPLAY_BIT_EXT) &&
                        srec.real_handle != VK_NULL_HANDLE) {
                        srec.capture_descriptor_data.resize(dev.sampler_capture_data_size);
                        VkSamplerCaptureDescriptorDataInfoEXT info{};
                        info.sType = VK_STRUCTURE_TYPE_SAMPLER_CAPTURE_DESCRIPTOR_DATA_INFO_EXT;
                        info.sampler = srec.real_handle;
                        if (get_samp_dd(dev.real_device, &info, srec.capture_descriptor_data.data()) == VK_SUCCESS) {
                            ++pinned_samps;
                        } else {
                            srec.capture_descriptor_data.clear();
                        }
                    }
                }
            }
        }
        if (pinned_mems || pinned_bufs || pinned_imgs || pinned_ivs || pinned_samps) {
            SQR_LOG_INFO("FREEZE: pinned GPU VA/descriptor capture state (mems=%u, bufs=%u, imgs=%u, views=%u, samps=%u)",
                         pinned_mems, pinned_bufs, pinned_imgs, pinned_ivs, pinned_samps);
        }
        uint32_t cbs_recording = 0, cbs_executable = 0, cbs_recorded = 0, cbs_discarded = 0, cbs_xfer_preserved = 0;
        for (auto& wcb : dev.command_buffers) {
            if (wcb->is_recording) ++cbs_recording;
            if (wcb->is_executable) ++cbs_executable;
            if (wcb->has_recorded_stream) ++cbs_recorded;
            // On descriptor-buffer devices (VKD3D-Proton/UE5), preserve unsubmitted pure-transfer/copy
            // CBs so mid-stream texture uploads replay intact on THAW; discard non-replayable or
            // already-submitted CBs cleanly.
            const bool can_replay_cb =
                wcb->replayable && !wcb->replay_ops.empty() &&
                (!dev.desc_buf_capture_replay_enabled || (wcb->transfer_only && !wcb->submitted_since_begin));
            if ((wcb->is_recording || wcb->is_executable) && !can_replay_cb) {
                wcb->invalidate_replay();
                wcb->discard_until_reset = true;
                ++cbs_discarded;
            } else if ((wcb->is_recording || wcb->is_executable) && can_replay_cb && wcb->transfer_only) {
                ++cbs_xfer_preserved;
            }
        }
        SQR_LOG_INFO("FREEZE: cmdbufs total=%zu recording=%u executable=%u replayable=%u xfer_preserved=%u discarded=%u | dsets=%zu dpools=%zu",
                     dev.command_buffers.size(), cbs_recording, cbs_executable, cbs_recorded, cbs_xfer_preserved, cbs_discarded,
                     dev.descriptor_sets.size(), dev.descriptor_pools.size());
    }

    // Snapshot timeline semaphore counter values before destroying them
    PFN_vkGetSemaphoreCounterValue get_sem_val = nullptr;
    if (dev.dispatch.GetDeviceProcAddr) {
        get_sem_val = reinterpret_cast<PFN_vkGetSemaphoreCounterValue>(
            dev.dispatch.GetDeviceProcAddr(dev.real_device, "vkGetSemaphoreCounterValue"));
        if (!get_sem_val) {
            get_sem_val = reinterpret_cast<PFN_vkGetSemaphoreCounterValue>(
                dev.dispatch.GetDeviceProcAddr(dev.real_device, "vkGetSemaphoreCounterValueKHR"));
        }
    }
    uint32_t timeline_sems_saved = 0;
    for (auto& [_, srec] : dev.semaphores) {
        if (srec.semaphore_type == VK_SEMAPHORE_TYPE_TIMELINE && get_sem_val && srec.real_handle != VK_NULL_HANDLE) {
            uint64_t val = srec.timeline_value;
            if (get_sem_val(dev.real_device, srec.real_handle, &val) == VK_SUCCESS) {
                srec.timeline_value = val;
                ++timeline_sems_saved;
            }
        }
    }
    if (timeline_sems_saved > 0) {
        SQR_LOG_INFO("FREEZE: snapshotted %u timeline semaphore counters", timeline_sems_saved);
    }

    if (dev.dispatch.DestroySwapchainKHR) {
        for (auto& [_, rec] : dev.swapchains) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroySwapchainKHR(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }

    if (dev.dispatch.DestroyFramebuffer) {
        for (auto& [_, rec] : dev.framebuffers) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyFramebuffer(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyPipeline) {
        for (auto& [_, rec] : dev.pipelines) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyPipeline(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyPipelineLayout) {
        for (auto& [_, rec] : dev.pipeline_layouts) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyPipelineLayout(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.GetPipelineCacheData && !dev.pipeline_caches.empty()) {
        size_t snapped_caches = 0;
        size_t total_cache_bytes = 0;
        constexpr size_t kMaxCacheBytes = 512ULL * 1024ULL * 1024ULL;
        for (auto& [_, rec] : dev.pipeline_caches) {
            rec.cache_data.clear();
            if (rec.real_handle == VK_NULL_HANDLE) continue;
            size_t sz = 0;
            if (dev.dispatch.GetPipelineCacheData(dev.real_device, rec.real_handle, &sz, nullptr) == VK_SUCCESS &&
                sz > 0 && sz <= kMaxCacheBytes) {
                try {
                    rec.cache_data.resize(sz);
                    size_t out_sz = sz;
                    VkResult pc_res =
                        dev.dispatch.GetPipelineCacheData(dev.real_device, rec.real_handle, &out_sz, rec.cache_data.data());
                    if (pc_res == VK_SUCCESS || pc_res == VK_INCOMPLETE) {
                        rec.cache_data.resize(out_sz);
                        ++snapped_caches;
                        total_cache_bytes += out_sz;
                    } else {
                        rec.cache_data.clear();
                    }
                } catch (const std::bad_alloc&) {
                    rec.cache_data.clear();
                }
            }
        }
        if (snapped_caches > 0) {
            SQR_LOG_INFO("FREEZE: snapshotted %zu/%zu VkPipelineCache(s) (%zu bytes)",
                         snapped_caches, dev.pipeline_caches.size(), total_cache_bytes);
        }
    }
    if (dev.dispatch.DestroyPipelineCache) {
        for (auto& [_, rec] : dev.pipeline_caches) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyPipelineCache(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyRenderPass) {
        for (auto& [_, rec] : dev.render_passes) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyRenderPass(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyShaderModule) {
        for (auto& [_, rec] : dev.shader_modules) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyShaderModule(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyDescriptorUpdateTemplate) {
        for (auto& [_, rec] : dev.descriptor_update_templates) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyDescriptorUpdateTemplate(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyPrivateDataSlot) {
        for (auto& [_, rec] : dev.private_data_slots) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyPrivateDataSlot(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    for (auto& [_, dsrec] : dev.descriptor_sets) {
        dsrec.real_handle = VK_NULL_HANDLE;
    }
    if (dev.dispatch.DestroyDescriptorPool) {
        for (auto& [_, rec] : dev.descriptor_pools) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyDescriptorPool(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyDescriptorSetLayout) {
        for (auto& [_, rec] : dev.descriptor_set_layouts) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyDescriptorSetLayout(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    for (auto& wcb : dev.command_buffers) {
        wcb->real = VK_NULL_HANDLE;
    }
    if (dev.dispatch.DestroyCommandPool) {
        for (auto& [_, rec] : dev.command_pools) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyCommandPool(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyImageView) {
        for (auto& [_, rec] : dev.image_views) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyImageView(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyImage) {
        for (auto& [_, rec] : dev.images) {
            if (!rec.is_swapchain_image && rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyImage(dev.real_device, rec.real_handle, nullptr);
            }
            rec.real_handle = VK_NULL_HANDLE;
        }
    }
    if (dev.dispatch.DestroyBufferView) {
        for (auto& [_, rec] : dev.buffer_views) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyBufferView(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyBuffer) {
        for (auto& [_, rec] : dev.buffers) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyBuffer(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroySampler) {
        for (auto& [_, rec] : dev.samplers) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroySampler(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyQueryPool) {
        for (auto& [_, rec] : dev.query_pools) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyQueryPool(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    dev.query_not_ready_since.clear();
    dev.has_unblocked_query_since_thaw = false;
    if (dev.dispatch.DestroyEvent) {
        for (auto& [_, rec] : dev.events) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                rec.signaled_at_freeze =
                    dev.dispatch.GetEventStatus &&
                    (dev.dispatch.GetEventStatus(dev.real_device, rec.real_handle) == VK_EVENT_SET);
                dev.dispatch.DestroyEvent(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroyFence) {
        for (auto& [_, rec] : dev.fences) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroyFence(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }
    if (dev.dispatch.DestroySemaphore) {
        for (auto& [_, rec] : dev.semaphores) {
            if (rec.real_handle != VK_NULL_HANDLE) {
                dev.dispatch.DestroySemaphore(dev.real_device, rec.real_handle, nullptr);
                rec.real_handle = VK_NULL_HANDLE;
            }
        }
    }

    struct PendingPin {
        MemoryAllocationRecord* rec;
        void* app_va;
        size_t mmap_len;
    };
    std::vector<PendingPin> pins;
    const size_t page_sz = static_cast<size_t>(sysconf(_SC_PAGESIZE));

    uint32_t pinned_va_count = 0;
    if (dev.dispatch.FreeMemory) {
        for (auto& [_, rec] : dev.allocations) {
            // If direct_alias_ptr is distinct from RADV's real_mapped_ptr (Cycle 2+), atomically
            // replace app_va with anonymous host RAM via MAP_FIXED without any unmapped hole!
            if (rec.is_mapped && rec.direct_alias_ptr && rec.direct_alias_ptr != rec.real_mapped_ptr &&
                rec.size > 0) {
                uintptr_t addr = reinterpret_cast<uintptr_t>(rec.direct_alias_ptr);
                if ((addr % page_sz) == 0) {
                    size_t aligned = ((static_cast<size_t>(rec.size) + page_sz - 1) / page_sz) * page_sz;
                    void* mapped = mmap(
                        rec.direct_alias_ptr,
                        aligned,
                        PROT_READ | PROT_WRITE,
                        MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED,
                        -1,
                        0);
                    if (mapped == rec.direct_alias_ptr) {
                        if (!rec.host_backup.empty()) {
                            std::memcpy(mapped, rec.host_backup.data(), std::min(rec.host_backup.size(), aligned));
                            rec.host_backup.clear();
                            rec.host_backup.shrink_to_fit();
                        }
                        rec.direct_alias_ptr = nullptr;
                        rec.direct_alias_len = 0;
                        rec.shadow_ptr = mapped;
                        rec.shadow_is_mmap = true;
                        rec.shadow_mmap_len = aligned;
                        ++pinned_va_count;
                    } else {
                        unmap_direct_alias(rec);
                        pins.push_back({&rec, reinterpret_cast<void*>(addr), aligned});
                    }
                } else {
                    unmap_direct_alias(rec);
                }
            } else {
                void* app_va = rec.direct_alias_ptr ? rec.direct_alias_ptr
                                                    : (!rec.shadow_ptr ? rec.real_mapped_ptr : nullptr);
                if (rec.is_mapped && app_va && rec.size > 0) {
                    uintptr_t addr = reinterpret_cast<uintptr_t>(app_va);
                    if ((addr % page_sz) == 0) {
                        size_t aligned = ((static_cast<size_t>(rec.size) + page_sz - 1) / page_sz) * page_sz;
                        pins.push_back({&rec, app_va, aligned});
                    }
                }
                unmap_direct_alias(rec);
            }
            if (rec.real_mapped_ptr && dev.dispatch.UnmapMemory) {
                dev.dispatch.UnmapMemory(dev.real_device, rec.real_handle);
                rec.real_mapped_ptr = nullptr;
            }
            dev.dispatch.FreeMemory(dev.real_device, rec.real_handle, nullptr);
        }
    }

    if (dev.dispatch.DestroyDevice && !dev.torn_down_for_freeze) {
        dev.dispatch.DestroyDevice(dev.real_device, nullptr);
        dev.torn_down_for_freeze = true;
    }

    // Re-claim exact virtual addresses of persistently mapped buffers as anonymous host RAM
    // so cached application pointers remain valid during CRIU checkpoint and across THAW.
    for (const auto& p : pins) {
        void* mapped = mmap(
            p.app_va,
            p.mmap_len,
            PROT_READ | PROT_WRITE,
            MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED,
            -1,
            0);
        if (mapped == p.app_va) {
            if (!p.rec->host_backup.empty()) {
                std::memcpy(mapped, p.rec->host_backup.data(), std::min(p.rec->host_backup.size(), p.mmap_len));
                // Avoid dumping two copies of persistently-mapped buffers in the CRIU image
                p.rec->host_backup.clear();
                p.rec->host_backup.shrink_to_fit();
            }
            p.rec->shadow_ptr = mapped;
            p.rec->shadow_is_mmap = true;
            p.rec->shadow_mmap_len = p.mmap_len;
            ++pinned_va_count;
        } else {
            SQR_LOG_WARN("FREEZE: failed to MAP_FIXED host shadow at %p (len=%zu)", p.app_va, p.mmap_len);
        }
    }
    if (pinned_va_count > 0) {
        SQR_LOG_INFO("FREEZE: converted %u persistent GPU mappings to host RAM at identical VAs", pinned_va_count);
    }

    SQR_LOG_INFO("Torn down VkDevice %p for CRIU checkpoint", static_cast<void*>(dev.real_device));
}

void VramEvictionController::teardown_instance_for_criu(InstanceData& inst) {
    std::lock_guard<std::mutex> lock(inst.state_mutex);

    if (inst.dispatch.DestroySurfaceKHR) {
        for (const auto& [_, rec] : inst.surfaces) {
            inst.dispatch.DestroySurfaceKHR(inst.real_instance, rec.real_handle, nullptr);
        }
    }

    if (inst.dispatch.DestroyInstance && !inst.torn_down_for_freeze) {
        inst.dispatch.DestroyInstance(inst.real_instance, nullptr);
        inst.torn_down_for_freeze = true;
    }

    // Close any private X11/XCB connections opened during a prior THAW before CRIU dump
    // so we leave zero extra sockets behind and X11Proxy closes their upstream channels cleanly.
    for (auto& [_, rec] : inst.surfaces) {
        close_owned_surface_connections(rec.owned_xcb_connection, rec.owned_xlib_display);
    }

    // Flush all pending Wayland teardown requests to the compositor and drain all
    // incoming replies (including wl_display.delete_id) out of the kernel socket
    // buffers into libwayland-client user-space memory before CRIU dump.
    void* wl_lib = dlopen("libwayland-client.so.0", RTLD_LAZY | RTLD_NOLOAD);
    if (wl_lib) {
        using PfnCreateQueue = void* (*)(void*);
        using PfnRoundtripQueue = int (*)(void*, void*);
        using PfnDestroyQueue = void (*)(void*);
        auto wl_create_q = reinterpret_cast<PfnCreateQueue>(dlsym(wl_lib, "wl_display_create_queue"));
        auto wl_rt_q = reinterpret_cast<PfnRoundtripQueue>(dlsym(wl_lib, "wl_display_roundtrip_queue"));
        auto wl_destroy_q = reinterpret_cast<PfnDestroyQueue>(dlsym(wl_lib, "wl_event_queue_destroy"));
        if (wl_create_q && wl_rt_q && wl_destroy_q) {
            std::vector<void*> synced_displays;
            for (const auto& [_, rec] : inst.surfaces) {
                if (rec.platform == SurfacePlatform::Wayland && rec.wayland_display) {
                    if (std::find(synced_displays.begin(), synced_displays.end(), rec.wayland_display) ==
                        synced_displays.end()) {
                        synced_displays.push_back(rec.wayland_display);
                        void* q = wl_create_q(rec.wayland_display);
                        if (q) {
                            int rc = wl_rt_q(rec.wayland_display, q);
                            wl_destroy_q(q);
                            SQR_LOG_INFO("Drained Wayland display %p via roundtrip_queue (rc=%d)",
                                         rec.wayland_display, rc);
                        }
                    }
                }
            }
        }
    }

    SQR_LOG_INFO("Torn down VkInstance %p for CRIU checkpoint", static_cast<void*>(inst.real_instance));
}

// ---------------------------------------------------------------------------
// THAW (Milestone 3)
// ---------------------------------------------------------------------------

sqr_ipc_status_t VramEvictionController::thaw(LayerRuntime& runtime) {
    if (runtime.lifecycle_state() != SQR_STATE_FROZEN) {
        SQR_LOG_WARN("THAW rejected: current state=%u", static_cast<unsigned>(runtime.lifecycle_state()));
        return SQR_STATUS_ERR_INVALID_STATE;
    }

    const auto t_thaw_start = std::chrono::steady_clock::now();
    runtime.set_lifecycle_state(SQR_STATE_THAWING);
    SQR_LOG_INFO("THAW started: reconstructing Vulkan stack and uploading evicted VRAM...");

    void* vk_lib = dlopen("libvulkan.so.1", RTLD_LAZY | RTLD_NOLOAD);
    if (!vk_lib) {
        vk_lib = dlopen("libvulkan.so.1", RTLD_LAZY);
    }
    if (!vk_lib) {
        SQR_LOG_ERROR("THAW failed: unable to open libvulkan.so.1: %s", dlerror());
        runtime.set_lifecycle_state(SQR_STATE_ERROR);
        return SQR_STATUS_ERR_VULKAN;
    }

    auto loader_create_instance =
        reinterpret_cast<PFN_vkCreateInstance>(dlsym(vk_lib, "vkCreateInstance"));
    auto loader_gipa =
        reinterpret_cast<PFN_vkGetInstanceProcAddr>(dlsym(vk_lib, "vkGetInstanceProcAddr"));
    auto loader_gdpa =
        reinterpret_cast<PFN_vkGetDeviceProcAddr>(dlsym(vk_lib, "vkGetDeviceProcAddr"));
    if (!loader_create_instance || !loader_gipa || !loader_gdpa) {
        SQR_LOG_ERROR("THAW failed: missing Vulkan loader entry points");
        runtime.set_lifecycle_state(SQR_STATE_ERROR);
        return SQR_STATUS_ERR_VULKAN;
    }

    {
        // Prevent the fresh VkInstance created inside THAW from loading VK_LAYER_STEAM_QUICK_RESUME again
        ScopedDisableLayerEnv disable_layer_guard;

        auto instances = runtime.snapshot_all_instances();
        for (const auto& inst : instances) {
            sqr_ipc_status_t st = restore_instance(*inst, loader_create_instance, loader_gipa);
            if (st != SQR_STATUS_OK) {
                runtime.set_lifecycle_state(SQR_STATE_ERROR);
                return st;
            }
        }

        auto devices = runtime.snapshot_all_devices();
        for (const auto& dev : devices) {
            sqr_ipc_status_t st = restore_device(*dev, loader_gdpa);
            if (st != SQR_STATUS_OK) {
                runtime.set_lifecycle_state(SQR_STATE_ERROR);
                return st;
            }
        }
    }

    const uint32_t trace_budget =
        is_live_logging_enabled() ? 48u : (get_log_level() >= LogLevel::Debug ? 20u : 0u);
    runtime.set_freeze_requested(false);
    runtime.bump_thaw_generation(trace_budget);
    runtime.set_lifecycle_state(SQR_STATE_RUNNING);
    if (active_freeze_lock_.owns_lock()) {
        active_freeze_lock_.unlock();
    }

    const double total_thaw_ms =
        std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t_thaw_start).count();
    SQR_LOG_INFO("THAW complete in %.1f ms! Resumed rendering (open DRM render fds: %u, post_thaw_trace=%u)",
                 total_thaw_ms, LayerRuntime::count_open_drm_render_fds(), trace_budget);
    return SQR_STATUS_OK;
}

sqr_ipc_status_t VramEvictionController::restore_instance(
    InstanceData& inst,
    PFN_vkCreateInstance loader_create_instance,
    PFN_vkGetInstanceProcAddr loader_gipa) {
    std::lock_guard<std::mutex> lock(inst.state_mutex);

    VkApplicationInfo app_info{};
    app_info.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO;
    app_info.pApplicationName = inst.create_snapshot.app_name.empty()
                                    ? nullptr
                                    : inst.create_snapshot.app_name.c_str();
    app_info.applicationVersion = inst.create_snapshot.app_version;
    app_info.pEngineName = inst.create_snapshot.engine_name.empty()
                               ? nullptr
                               : inst.create_snapshot.engine_name.c_str();
    app_info.engineVersion = inst.create_snapshot.engine_version;
    app_info.apiVersion = inst.create_snapshot.api_version;

    std::vector<const char*> exts;
    exts.reserve(inst.create_snapshot.enabled_extensions.size() + 1);
    bool has_xcb_ext = false;
    for (const auto& e : inst.create_snapshot.enabled_extensions) {
        if (e == VK_KHR_XCB_SURFACE_EXTENSION_NAME) {
            has_xcb_ext = true;
        }
        exts.push_back(e.c_str());
    }

    // If this instance owns any Xlib/Xcb surface, prefer enabling VK_KHR_xcb_surface so THAW can
    // recreate the surface on a private xcb_connection_t* — completely avoiding libX11 LockDisplay /
    // XlibOwnsEventQueue deadlocks with Wine's X11 thread during vkCreateSwapchainKHR!
    bool has_x11_surface = false;
    for (const auto& [_, srec] : inst.surfaces) {
        if (srec.platform == SurfacePlatform::Xlib || srec.platform == SurfacePlatform::Xcb) {
            has_x11_surface = true;
            break;
        }
    }
    bool added_xcb_ext = false;
    if (has_x11_surface && !has_xcb_ext) {
        exts.push_back(VK_KHR_XCB_SURFACE_EXTENSION_NAME);
        added_xcb_ext = true;
    }

    std::vector<const char*> layers;
    for (const auto& l : inst.create_snapshot.enabled_layers) {
        if (l != "VK_LAYER_STEAM_QUICK_RESUME") {
            layers.push_back(l.c_str());
        }
    }

    VkInstanceCreateInfo ci{};
    ci.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO;
    ci.pApplicationInfo = &app_info;
    ci.enabledExtensionCount = static_cast<uint32_t>(exts.size());
    ci.ppEnabledExtensionNames = exts.empty() ? nullptr : exts.data();
    ci.enabledLayerCount = static_cast<uint32_t>(layers.size());
    ci.ppEnabledLayerNames = layers.empty() ? nullptr : layers.data();

    VkInstance new_inst = VK_NULL_HANDLE;
    VkResult res = loader_create_instance(&ci, nullptr, &new_inst);
    if (res == VK_ERROR_EXTENSION_NOT_PRESENT && added_xcb_ext) {
        exts.pop_back();
        ci.enabledExtensionCount = static_cast<uint32_t>(exts.size());
        ci.ppEnabledExtensionNames = exts.empty() ? nullptr : exts.data();
        res = loader_create_instance(&ci, nullptr, &new_inst);
    }
    if (res != VK_SUCCESS || new_inst == VK_NULL_HANDLE) {
        SQR_LOG_ERROR("THAW: vkCreateInstance failed (VkResult=%d)", static_cast<int>(res));
        return SQR_STATUS_ERR_VULKAN;
    }

    inst.real_instance = new_inst;
    inst.torn_down_for_freeze = false;
    inst.recreated_via_loader = true;
    {
        std::lock_guard<std::mutex> flock(inst.fn_cache_mutex);
        inst.ext_fn_cache.clear();
    }
    LayerRuntime::populate_instance_dispatch(inst.dispatch, loader_gipa, new_inst);

    // Re-enumerate physical devices and update wrapped pointers in-place
    uint32_t phys_count = 0;
    inst.dispatch.EnumeratePhysicalDevices(new_inst, &phys_count, nullptr);
    std::vector<VkPhysicalDevice> real_phys(phys_count);
    if (phys_count > 0) {
        inst.dispatch.EnumeratePhysicalDevices(new_inst, &phys_count, real_phys.data());
    }
    for (auto& [_, prec] : inst.physical_devices) {
        if (prec.device_index < real_phys.size()) {
            prec.real_handle = real_phys[prec.device_index];
        } else if (!real_phys.empty()) {
            prec.real_handle = real_phys[0];
        }
    }

    // Reload any cold-boot X11 window-ID remap written by SleepyMachine before THAW
    reload_x11_window_remap();

    // Recreate WSI surfaces
    for (auto& [_, srec] : inst.surfaces) {
        close_owned_surface_connections(srec.owned_xcb_connection, srec.owned_xlib_display);
        VkSurfaceKHR new_surf = VK_NULL_HANDLE;
        if (srec.platform == SurfacePlatform::Wayland && inst.dispatch.CreateWaylandSurfaceKHR) {
            VkWaylandSurfaceCreateInfoKHR wci{};
            wci.sType = VK_STRUCTURE_TYPE_WAYLAND_SURFACE_CREATE_INFO_KHR;
            wci.display = static_cast<struct wl_display*>(srec.wayland_display);
            wci.surface = static_cast<struct wl_surface*>(srec.wayland_surface);
            res = inst.dispatch.CreateWaylandSurfaceKHR(new_inst, &wci, nullptr, &new_surf);
        } else if (srec.platform == SurfacePlatform::Xcb || srec.platform == SurfacePlatform::Xlib) {
            const uint32_t orig_win_xid = (srec.platform == SurfacePlatform::Xcb)
                                              ? srec.xcb_window
                                              : static_cast<uint32_t>(srec.xlib_window);
            const uint32_t win_xid = remap_x11_window_id(orig_win_xid);
            if (win_xid != orig_win_xid) {
                SQR_LOG_INFO("THAW: Cold-boot remapped X11 window 0x%x -> 0x%x", orig_win_xid, win_xid);
            }
            res = VK_ERROR_INITIALIZATION_FAILED;
            // 1. Prefer a private dedicated xcb_connection_t* so WSI never touches Wine's/app's
            //    shared Display* (prevents LockDisplay / XlibOwnsEventQueue deadlocks on THAW!).
            if (win_xid != 0 && inst.dispatch.CreateXcbSurfaceKHR) {
                void* priv_conn = open_private_xcb_connection();
                if (priv_conn) {
                    VkXcbSurfaceCreateInfoKHR xci{};
                    xci.sType = VK_STRUCTURE_TYPE_XCB_SURFACE_CREATE_INFO_KHR;
                    xci.connection = static_cast<xcb_connection_t*>(priv_conn);
                    xci.window = static_cast<xcb_window_t>(win_xid);
                    res = inst.dispatch.CreateXcbSurfaceKHR(new_inst, &xci, nullptr, &new_surf);
                    if (res == VK_SUCCESS && new_surf != VK_NULL_HANDLE) {
                        srec.owned_xcb_connection = priv_conn;
                        SQR_LOG_INFO("THAW: Recreated X11 VkSurfaceKHR via private XCB conn %p (win=0x%x)",
                                     priv_conn, win_xid);
                    } else {
                        void* dummy_xlib = nullptr;
                        close_owned_surface_connections(priv_conn, dummy_xlib);
                    }
                }
            }
            // 2. Fallback for Xlib surfaces: try a private Display*, else original srec.xlib_dpy
            if (new_surf == VK_NULL_HANDLE && srec.platform == SurfacePlatform::Xlib &&
                inst.dispatch.CreateXlibSurfaceKHR) {
                void* priv_dpy = open_private_xlib_display();
                VkXlibSurfaceCreateInfoKHR xlci{};
                xlci.sType = VK_STRUCTURE_TYPE_XLIB_SURFACE_CREATE_INFO_KHR;
                xlci.dpy = static_cast<Display*>(priv_dpy ? priv_dpy : srec.xlib_dpy);
                xlci.window = static_cast<Window>(priv_dpy ? win_xid : srec.xlib_window);
                res = inst.dispatch.CreateXlibSurfaceKHR(new_inst, &xlci, nullptr, &new_surf);
                if (res == VK_SUCCESS && new_surf != VK_NULL_HANDLE && priv_dpy) {
                    srec.owned_xlib_display = priv_dpy;
                    SQR_LOG_INFO("THAW: Recreated Xlib VkSurfaceKHR via private Display %p (win=0x%lx)",
                                 priv_dpy, srec.xlib_window);
                } else if (priv_dpy) {
                    void* dummy_xcb = nullptr;
                    close_owned_surface_connections(dummy_xcb, priv_dpy);
                }
            }
            // 3. Fallback for Xcb surfaces: original srec.xcb_connection
            if (new_surf == VK_NULL_HANDLE && srec.platform == SurfacePlatform::Xcb &&
                inst.dispatch.CreateXcbSurfaceKHR) {
                VkXcbSurfaceCreateInfoKHR xci{};
                xci.sType = VK_STRUCTURE_TYPE_XCB_SURFACE_CREATE_INFO_KHR;
                xci.connection = static_cast<xcb_connection_t*>(srec.xcb_connection);
                xci.window = static_cast<xcb_window_t>(srec.xcb_window);
                res = inst.dispatch.CreateXcbSurfaceKHR(new_inst, &xci, nullptr, &new_surf);
            }
        }
        if (res != VK_SUCCESS || new_surf == VK_NULL_HANDLE) {
            SQR_LOG_ERROR("THAW: failed to recreate VkSurfaceKHR (VkResult=%d)", static_cast<int>(res));
            return SQR_STATUS_ERR_VULKAN;
        }
        srec.real_handle = new_surf;
    }

    SQR_LOG_INFO("THAW: Recreated VkInstance %p (%zu physical devices, %zu surfaces)",
                 static_cast<void*>(new_inst), inst.physical_devices.size(), inst.surfaces.size());
    return SQR_STATUS_OK;
}

sqr_ipc_status_t VramEvictionController::upload_device_local_allocation(
    DeviceData& dev,
    StagingContext& staging,
    MemoryAllocationRecord& rec) {
    if (rec.host_backup.empty()) {
        return SQR_STATUS_OK;
    }

    VkDeviceSize copy_total = rec.host_backup.size();
    VkBufferCreateInfo alias_ci{};
    alias_ci.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO;
    alias_ci.size = copy_total;
    alias_ci.usage = VK_BUFFER_USAGE_TRANSFER_DST_BIT;
    alias_ci.sharingMode = VK_SHARING_MODE_EXCLUSIVE;

    VkBuffer alias_buf = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateBuffer(dev.real_device, &alias_ci, nullptr, &alias_buf);
    if (res != VK_SUCCESS) {
        return SQR_STATUS_ERR_VULKAN;
    }

    res = dev.dispatch.BindBufferMemory(dev.real_device, alias_buf, rec.real_handle, 0);
    if (res != VK_SUCCESS) {
        dev.dispatch.DestroyBuffer(dev.real_device, alias_buf, nullptr);
        return SQR_STATUS_ERR_VULKAN;
    }

    // Double-buffered async pipelined DMA upload: CPU memcpy of chunk N+1 overlaps GPU upload of chunk N!
    const uint32_t num_slots = (staging.slot_count >= 2 && copy_total > staging.staging_size) ? 2u : 1u;
    bool in_flight[2] = {false, false};
    VkDeviceSize offset = 0;
    uint32_t cur_slot = 0;

    while (offset < copy_total) {
        StagingSlot& slot = staging.slots[cur_slot];
        if (in_flight[cur_slot]) {
            dev.dispatch.WaitForFences(
                dev.real_device, 1, &slot.fence, VK_TRUE, std::numeric_limits<uint64_t>::max());
            in_flight[cur_slot] = false;
        }

        VkDeviceSize chunk = std::min(copy_total - offset, staging.staging_size);
        parallel_memcpy(slot.mapped_ptr, rec.host_backup.data() + offset, static_cast<size_t>(chunk));

        if (!staging.is_host_coherent && dev.dispatch.FlushMappedMemoryRanges) {
            VkMappedMemoryRange range{};
            range.sType = VK_STRUCTURE_TYPE_MAPPED_MEMORY_RANGE;
            range.memory = slot.staging_mem;
            range.offset = 0;
            range.size = VK_WHOLE_SIZE;
            dev.dispatch.FlushMappedMemoryRanges(dev.real_device, 1, &range);
        }

        if (dev.dispatch.ResetCommandBuffer) {
            dev.dispatch.ResetCommandBuffer(slot.cmd_buf, 0);
        }

        VkCommandBufferBeginInfo begin_info{};
        begin_info.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
        begin_info.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
        dev.dispatch.BeginCommandBuffer(slot.cmd_buf, &begin_info);

        VkBufferCopy region{};
        region.srcOffset = 0;
        region.dstOffset = offset;
        region.size = chunk;
        dev.dispatch.CmdCopyBuffer(slot.cmd_buf, slot.staging_buf, alias_buf, 1, &region);
        dev.dispatch.EndCommandBuffer(slot.cmd_buf);

        if (dev.dispatch.ResetFences) {
            dev.dispatch.ResetFences(dev.real_device, 1, &slot.fence);
        }

        VkSubmitInfo submit_info{};
        submit_info.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO;
        submit_info.commandBufferCount = 1;
        submit_info.pCommandBuffers = &slot.cmd_buf;

        res = dev.dispatch.QueueSubmit(staging.queue, 1, &submit_info, slot.fence);
        if (res != VK_SUCCESS) {
            for (uint32_t s = 0; s < num_slots; ++s) {
                if (in_flight[s]) {
                    dev.dispatch.WaitForFences(
                        dev.real_device, 1, &staging.slots[s].fence, VK_TRUE, std::numeric_limits<uint64_t>::max());
                }
            }
            dev.dispatch.DestroyBuffer(dev.real_device, alias_buf, nullptr);
            return SQR_STATUS_ERR_VULKAN;
        }
        in_flight[cur_slot] = true;
        offset += chunk;
        cur_slot = (cur_slot + 1u) % num_slots;
    }

    for (uint32_t s = 0; s < num_slots; ++s) {
        if (in_flight[s]) {
            dev.dispatch.WaitForFences(
                dev.real_device, 1, &staging.slots[s].fence, VK_TRUE, std::numeric_limits<uint64_t>::max());
        }
    }

    dev.dispatch.DestroyBuffer(dev.real_device, alias_buf, nullptr);
    return SQR_STATUS_OK;
}

void VramEvictionController::transition_restored_images(DeviceData& dev, StagingContext& staging) {
    if (!dev.dispatch.CmdPipelineBarrier) {
        return;
    }

    std::vector<VkImageMemoryBarrier> barriers;
    for (const auto& [_, irec] : dev.images) {
        if (irec.is_swapchain_image || irec.real_handle == VK_NULL_HANDLE) {
            continue;
        }
        if (irec.last_known_layout == VK_IMAGE_LAYOUT_UNDEFINED ||
            irec.last_known_layout == VK_IMAGE_LAYOUT_PREINITIALIZED) {
            continue;
        }

        VkImageMemoryBarrier b{};
        b.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER;
        b.oldLayout = VK_IMAGE_LAYOUT_UNDEFINED;
        b.newLayout = irec.last_known_layout;
        b.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
        b.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
        b.image = irec.real_handle;
        b.subresourceRange.aspectMask =
            (irec.create_info.usage & VK_IMAGE_USAGE_DEPTH_STENCIL_ATTACHMENT_BIT)
                ? VK_IMAGE_ASPECT_DEPTH_BIT
                : VK_IMAGE_ASPECT_COLOR_BIT;
        b.subresourceRange.baseMipLevel = 0;
        b.subresourceRange.levelCount = irec.create_info.mipLevels;
        b.subresourceRange.baseArrayLayer = 0;
        b.subresourceRange.layerCount = irec.create_info.arrayLayers;
        barriers.push_back(b);
    }

    if (barriers.empty()) {
        return;
    }

    if (staging.slot_count == 0) {
        return;
    }
    StagingSlot& slot = staging.slots[0];
    if (dev.dispatch.ResetCommandBuffer) {
        dev.dispatch.ResetCommandBuffer(slot.cmd_buf, 0);
    }
    VkCommandBufferBeginInfo bi{};
    bi.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
    bi.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    dev.dispatch.BeginCommandBuffer(slot.cmd_buf, &bi);
    dev.dispatch.CmdPipelineBarrier(
        slot.cmd_buf,
        VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT,
        VK_PIPELINE_STAGE_ALL_COMMANDS_BIT,
        0, 0, nullptr, 0, nullptr,
        static_cast<uint32_t>(barriers.size()), barriers.data());
    dev.dispatch.EndCommandBuffer(slot.cmd_buf);

    if (dev.dispatch.ResetFences) {
        dev.dispatch.ResetFences(dev.real_device, 1, &slot.fence);
    }
    VkSubmitInfo si{};
    si.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO;
    si.commandBufferCount = 1;
    si.pCommandBuffers = &slot.cmd_buf;
    dev.dispatch.QueueSubmit(staging.queue, 1, &si, slot.fence);
    dev.dispatch.WaitForFences(
        dev.real_device, 1, &slot.fence, VK_TRUE, std::numeric_limits<uint64_t>::max());
}

int VramEvictionController::replay_recorded_command_buffer(DeviceData& dev, WrappedCommandBuffer& wcb) {
    if (!wcb.replayable || wcb.replay_ops.empty() ||
        (!wcb.has_recorded_stream && !wcb.is_recording) || wcb.real == VK_NULL_HANDLE) {
        return 0;
    }

    auto abort_and_discard = [&]() {
        auto cpit = dev.command_pools.find(wcb.app_pool);
        if (cpit != dev.command_pools.end() &&
            (cpit->second.create_info.flags & VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT) &&
            dev.dispatch.ResetCommandBuffer) {
            dev.dispatch.ResetCommandBuffer(wcb.real, 0);
        }
        wcb.invalidate_replay();
        wcb.discard_until_reset = true;
    };

    VkCommandBufferBeginInfo bi{};
    bi.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
    bi.flags = wcb.begin_flags;
    if (dev.dispatch.BeginCommandBuffer(wcb.real, &bi) != VK_SUCCESS) {
        abort_and_discard();
        return -1;
    }

    for (const auto& op : wcb.replay_ops) {
        if (!op(dev, wcb.real)) {
            abort_and_discard();
            return -1;
        }
    }

    if (!wcb.is_recording) {
        if (dev.dispatch.EndCommandBuffer(wcb.real) != VK_SUCCESS) {
            abort_and_discard();
            return -1;
        }
    }
    return 1;
}

sqr_ipc_status_t VramEvictionController::restore_device(
    DeviceData& dev,
    PFN_vkGetDeviceProcAddr loader_gdpa) {
    std::lock_guard<std::mutex> lock(dev.state_mutex);

    if (!dev.instance_data || dev.app_phys_device == VK_NULL_HANDLE) {
        return SQR_STATUS_ERR_VULKAN;
    }

    VkPhysicalDevice real_phys = VK_NULL_HANDLE;
    {
        std::lock_guard<std::mutex> ilock(dev.instance_data->state_mutex);
        real_phys = translate_handle(dev.instance_data->physical_devices, dev.app_phys_device);
    }
    dev.instance_data->dispatch.GetPhysicalDeviceMemoryProperties(real_phys, &dev.memory_properties);

    // 1. Recreate VkDevice
    std::vector<VkDeviceQueueCreateInfo> queue_cis(dev.create_snapshot.queue_family_indices.size());
    for (size_t i = 0; i < queue_cis.size(); ++i) {
        queue_cis[i].sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO;
        queue_cis[i].queueFamilyIndex = dev.create_snapshot.queue_family_indices[i];
        queue_cis[i].queueCount = static_cast<uint32_t>(dev.create_snapshot.queue_priorities[i].size());
        queue_cis[i].pQueuePriorities = dev.create_snapshot.queue_priorities[i].data();
    }

    std::vector<const char*> exts;
    exts.reserve(dev.create_snapshot.enabled_extensions.size());
    for (const auto& e : dev.create_snapshot.enabled_extensions) {
        exts.push_back(e.c_str());
    }

    VkDeviceCreateInfo dci{};
    dci.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO;
    dci.queueCreateInfoCount = static_cast<uint32_t>(queue_cis.size());
    dci.pQueueCreateInfos = queue_cis.empty() ? nullptr : queue_cis.data();
    dci.enabledExtensionCount = static_cast<uint32_t>(exts.size());
    dci.ppEnabledExtensionNames = exts.empty() ? nullptr : exts.data();

    // Rebuild full captured pNext feature/config chain
    std::vector<std::vector<uint8_t>> pnext_copies = dev.create_snapshot.pnext_blobs;
    if (!dev.create_snapshot.has_features2 && dev.create_snapshot.has_enabled_features) {
        dci.pEnabledFeatures = &dev.create_snapshot.enabled_features;
    }
    void** pnext_tail = const_cast<void**>(&dci.pNext);
    for (auto& blob : pnext_copies) {
        auto* hdr = reinterpret_cast<VkBaseOutStructure*>(blob.data());
        hdr->pNext = nullptr;
        *pnext_tail = hdr;
        pnext_tail = reinterpret_cast<void**>(&hdr->pNext);
    }

    SQR_LOG_INFO("THAW: restore_device step 1 (vkCreateDevice, %zu exts, %zu pNext structs)...",
                 exts.size(), pnext_copies.size());
    VkDevice new_dev = VK_NULL_HANDLE;
    VkResult res = dev.instance_data->dispatch.CreateDevice(real_phys, &dci, nullptr, &new_dev);
    if (res != VK_SUCCESS || new_dev == VK_NULL_HANDLE) {
        SQR_LOG_ERROR("THAW: vkCreateDevice failed (VkResult=%d)", static_cast<int>(res));
        return SQR_STATUS_ERR_VULKAN;
    }

    dev.real_device = new_dev;
    dev.wrapped_device->real = new_dev;
    dev.torn_down_for_freeze = false;
    dev.dropping_torn_frame = false;
    dev.torn_frame_submits_dropped = 0;
    dev.wait_present_err_log_budget.store(4, std::memory_order_relaxed);
    if (dev.instance_data && dev.instance_data->dispatch.GetPhysicalDeviceQueueFamilyProperties) {
        uint32_t qf_count = 0;
        dev.instance_data->dispatch.GetPhysicalDeviceQueueFamilyProperties(real_phys, &qf_count, nullptr);
        if (qf_count > 0) {
            dev.queue_family_props.resize(qf_count);
            dev.instance_data->dispatch.GetPhysicalDeviceQueueFamilyProperties(
                real_phys, &qf_count, dev.queue_family_props.data());
        }
    }
    {
        std::lock_guard<std::mutex> flock(dev.fn_cache_mutex);
        dev.ext_fn_cache.clear();
    }
    LayerRuntime::populate_device_dispatch(dev.dispatch, loader_gdpa, new_dev);
    SQR_LOG_DEBUG("THAW: restore_device step 2 (queues=%zu)...", dev.queues.size());

    // 2. Re-acquire VkQueues
    for (auto& wq : dev.queues) {
        dev.dispatch.GetDeviceQueue(new_dev, wq->family_index, wq->queue_index, &wq->real);
        if (wq->real && *reinterpret_cast<uintptr_t*>(wq->real) == ICD_LOADER_MAGIC) {
            *reinterpret_cast<void**>(wq->real) = *reinterpret_cast<void**>(new_dev);
        }
    }

    SQR_LOG_DEBUG("THAW: restore_device step 3a (creating %zu buffers & %zu images before dedicated allocations)...",
                  dev.buffers.size(), dev.images.size());
    // 3a. Recreate VkBuffers & non-swapchain VkImages FIRST (matching Vulkan's creation order so
    //     step 3b can attach VkMemoryDedicatedAllocateInfo with live handles for exact RADV DCC/tiling metadata!).
    for (auto& [_, brec] : dev.buffers) {
        VkBufferCreateInfo bci = brec.create_info;
        bci.pQueueFamilyIndices = brec.queue_family_indices.empty() ? nullptr : brec.queue_family_indices.data();
        bci.pNext = nullptr;
        VkBufferOpaqueCaptureAddressCreateInfo boca{};
        VkOpaqueCaptureDescriptorDataCreateInfoEXT bdd{};
        void** bci_tail = const_cast<void**>(&bci.pNext);
        if (brec.opaque_capture_address != 0) {
            boca.sType = VK_STRUCTURE_TYPE_BUFFER_OPAQUE_CAPTURE_ADDRESS_CREATE_INFO;
            boca.opaqueCaptureAddress = brec.opaque_capture_address;
            *bci_tail = &boca;
            bci_tail = const_cast<void**>(&boca.pNext);
        }
        if (!brec.capture_descriptor_data.empty()) {
            bdd.sType = VK_STRUCTURE_TYPE_OPAQUE_CAPTURE_DESCRIPTOR_DATA_CREATE_INFO_EXT;
            bdd.opaqueCaptureDescriptorData = brec.capture_descriptor_data.data();
            *bci_tail = &bdd;
            bci_tail = const_cast<void**>(&bdd.pNext);
        }
        res = dev.dispatch.CreateBuffer(new_dev, &bci, nullptr, &brec.real_handle);
        if (res != VK_SUCCESS) {
            SQR_LOG_ERROR("THAW: vkCreateBuffer(size=%llu, oca=0x%llx) failed (VkResult=%d)",
                          static_cast<unsigned long long>(bci.size),
                          static_cast<unsigned long long>(brec.opaque_capture_address),
                          static_cast<int>(res));
            return SQR_STATUS_ERR_VULKAN;
        }
    }

    for (auto& [_, irec] : dev.images) {
        if (irec.is_swapchain_image) {
            continue;
        }
        VkImageCreateInfo ici = irec.create_info;
        ici.pQueueFamilyIndices = irec.queue_family_indices.empty() ? nullptr : irec.queue_family_indices.data();
        ici.pNext = nullptr;
        VkImageFormatListCreateInfo img_fmt_list{};
        VkOpaqueCaptureDescriptorDataCreateInfoEXT idd{};
        void** ici_tail = const_cast<void**>(&ici.pNext);
        if (!irec.view_formats.empty()) {
            img_fmt_list.sType = VK_STRUCTURE_TYPE_IMAGE_FORMAT_LIST_CREATE_INFO;
            img_fmt_list.viewFormatCount = static_cast<uint32_t>(irec.view_formats.size());
            img_fmt_list.pViewFormats = irec.view_formats.data();
            *ici_tail = &img_fmt_list;
            ici_tail = const_cast<void**>(&img_fmt_list.pNext);
        }
        if (!irec.capture_descriptor_data.empty()) {
            idd.sType = VK_STRUCTURE_TYPE_OPAQUE_CAPTURE_DESCRIPTOR_DATA_CREATE_INFO_EXT;
            idd.opaqueCaptureDescriptorData = irec.capture_descriptor_data.data();
            *ici_tail = &idd;
            ici_tail = const_cast<void**>(&idd.pNext);
        }
        res = dev.dispatch.CreateImage(new_dev, &ici, nullptr, &irec.real_handle);
        if (res != VK_SUCCESS) {
            SQR_LOG_ERROR("THAW: vkCreateImage failed (VkResult=%d)", static_cast<int>(res));
            return SQR_STATUS_ERR_VULKAN;
        }
    }

    SQR_LOG_DEBUG("THAW: restore_device step 3b (pinning %zu allocations with dedicated/VA info)...", dev.allocations.size());
    // 3b. Reallocate ALL VkDeviceMemory BEFORE staging buffers so pinned GPU VAs never collide,
    //     preserving VkMemoryDedicatedAllocateInfo for exact RADV DCC/HTILE/tiling metadata.
    uint32_t dedicated_restored = 0;
    for (auto& [_, rec] : dev.allocations) {
        VkMemoryAllocateInfo mai{};
        mai.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO;
        mai.allocationSize = rec.size;
        mai.memoryTypeIndex = rec.memory_type_index;
        VkMemoryAllocateFlagsInfo mafi{};
        VkMemoryOpaqueCaptureAddressAllocateInfo oca{};
        VkMemoryDedicatedAllocateInfo mdai{};
        void** mai_tail = const_cast<void**>(&mai.pNext);
        if (rec.allocate_flags != 0) {
            mafi.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_FLAGS_INFO;
            mafi.flags = rec.allocate_flags;
            *mai_tail = &mafi;
            mai_tail = const_cast<void**>(&mafi.pNext);
        }
        if (rec.opaque_capture_address != 0) {
            oca.sType = VK_STRUCTURE_TYPE_MEMORY_OPAQUE_CAPTURE_ADDRESS_ALLOCATE_INFO;
            oca.opaqueCaptureAddress = rec.opaque_capture_address;
            *mai_tail = &oca;
            mai_tail = const_cast<void**>(&oca.pNext);
        }
        VkImage real_ded_img = VK_NULL_HANDLE;
        VkBuffer real_ded_buf = VK_NULL_HANDLE;
        if (rec.dedicated_image != VK_NULL_HANDLE) {
            auto iit = dev.images.find(rec.dedicated_image);
            if (iit != dev.images.end() && !iit->second.is_swapchain_image && iit->second.real_handle != VK_NULL_HANDLE) {
                real_ded_img = iit->second.real_handle;
            }
        }
        if (rec.dedicated_buffer != VK_NULL_HANDLE) {
            auto bit = dev.buffers.find(rec.dedicated_buffer);
            if (bit != dev.buffers.end() && bit->second.real_handle != VK_NULL_HANDLE) {
                real_ded_buf = bit->second.real_handle;
            }
        }
        if (real_ded_img != VK_NULL_HANDLE || real_ded_buf != VK_NULL_HANDLE) {
            mdai.sType = VK_STRUCTURE_TYPE_MEMORY_DEDICATED_ALLOCATE_INFO;
            mdai.image = real_ded_img;
            mdai.buffer = real_ded_buf;
            *mai_tail = &mdai;
            mai_tail = const_cast<void**>(&mdai.pNext);
            ++dedicated_restored;
        }

        VkDeviceMemory new_mem = VK_NULL_HANDLE;
        res = dev.dispatch.AllocateMemory(new_dev, &mai, nullptr, &new_mem);
        if (res != VK_SUCCESS) {
            SQR_LOG_ERROR("THAW: vkAllocateMemory(%llu bytes, oca=0x%llx) failed (VkResult=%d)",
                          static_cast<unsigned long long>(rec.size),
                          static_cast<unsigned long long>(rec.opaque_capture_address),
                          static_cast<int>(res));
            return SQR_STATUS_ERR_VULKAN;
        }
        rec.real_handle = new_mem;
        if (dev.bda_capture_replay_enabled && rec.opaque_capture_address != 0) {
            auto get_mem_addr = reinterpret_cast<PFN_vkGetDeviceMemoryOpaqueCaptureAddress>(
                dev.dispatch.GetDeviceProcAddr(new_dev, "vkGetDeviceMemoryOpaqueCaptureAddress"));
            if (get_mem_addr) {
                VkDeviceMemoryOpaqueCaptureAddressInfo info{};
                info.sType = VK_STRUCTURE_TYPE_DEVICE_MEMORY_OPAQUE_CAPTURE_ADDRESS_INFO;
                info.memory = new_mem;
                uint64_t new_va = get_mem_addr(new_dev, &info);
                if (new_va != rec.opaque_capture_address) {
                    SQR_LOG_WARN("THAW VA MISMATCH mem %p: old=0x%llx new=0x%llx",
                                 static_cast<void*>(rec.app_handle),
                                 static_cast<unsigned long long>(rec.opaque_capture_address),
                                 static_cast<unsigned long long>(new_va));
                }
            }
        }
    }
    if (dedicated_restored > 0) {
        SQR_LOG_INFO("THAW: preserved VkMemoryDedicatedAllocateInfo on %u allocations", dedicated_restored);
    }

    // 3c. Bind VkBuffers, recreate VkBufferViews, bind VkImages & replay sparse bindings
    for (auto& [_, brec] : dev.buffers) {
        if (brec.bound) {
            dev.dispatch.BindBufferMemory(
                new_dev, brec.real_handle, translate_handle(dev.allocations, brec.bound_memory), brec.bound_offset);
            if (dev.bda_capture_replay_enabled && brec.opaque_capture_address != 0) {
                auto get_buf_addr = reinterpret_cast<PFN_vkGetBufferDeviceAddress>(
                    dev.dispatch.GetDeviceProcAddr(new_dev, "vkGetBufferDeviceAddress"));
                if (get_buf_addr) {
                    VkBufferDeviceAddressInfo binfo{};
                    binfo.sType = VK_STRUCTURE_TYPE_BUFFER_DEVICE_ADDRESS_INFO;
                    binfo.buffer = brec.real_handle;
                    uint64_t new_bva = get_buf_addr(new_dev, &binfo);
                    if (new_bva != brec.opaque_capture_address) {
                        SQR_LOG_WARN("THAW BUF VA MISMATCH %p: old=0x%llx new=0x%llx",
                                     static_cast<void*>(brec.app_handle),
                                     static_cast<unsigned long long>(brec.opaque_capture_address),
                                     static_cast<unsigned long long>(new_bva));
                    }
                }
            }
        }
    }

    for (auto& [_, bvrec] : dev.buffer_views) {
        VkBufferViewCreateInfo bvci = bvrec.create_info;
        bvci.buffer = translate_handle(dev.buffers, bvrec.create_info.buffer);
        res = dev.dispatch.CreateBufferView(new_dev, &bvci, nullptr, &bvrec.real_handle);
        if (res != VK_SUCCESS) {
            return SQR_STATUS_ERR_VULKAN;
        }
    }

    for (auto& [_, irec] : dev.images) {
        if (irec.is_swapchain_image) {
            continue;
        }
        if (irec.bound) {
            dev.dispatch.BindImageMemory(
                new_dev, irec.real_handle, translate_handle(dev.allocations, irec.bound_memory), irec.bound_offset);
        }
    }

    // 3c-sparse. Replay tracked vkQueueBindSparse mappings (DX12 Reserved/Tiled Resources & UE5 Virtual Textures)
    if (dev.dispatch.QueueBindSparse && !dev.queues.empty()) {
        std::vector<VkSparseBufferMemoryBindInfo> sp_buf_infos;
        std::vector<std::vector<VkSparseMemoryBind>> sp_buf_binds;
        std::vector<VkSparseImageOpaqueMemoryBindInfo> sp_img_opaque_infos;
        std::vector<std::vector<VkSparseMemoryBind>> sp_img_opaque_binds;
        std::vector<VkSparseImageMemoryBindInfo> sp_img_infos;
        std::vector<std::vector<VkSparseImageMemoryBind>> sp_img_binds;
        uint32_t total_sp_binds = 0;

        for (const auto& [_, brec] : dev.buffers) {
            if (brec.sparse_binds.empty() || brec.real_handle == VK_NULL_HANDLE) continue;
            std::vector<VkSparseMemoryBind> binds;
            binds.reserve(brec.sparse_binds.size());
            for (const auto& b : brec.sparse_binds) {
                VkSparseMemoryBind rb = b;
                if (!try_translate_handle(dev.allocations, b.memory, rb.memory)) continue;
                binds.push_back(rb);
            }
            if (!binds.empty()) {
                total_sp_binds += static_cast<uint32_t>(binds.size());
                sp_buf_binds.push_back(std::move(binds));
                VkSparseBufferMemoryBindInfo info{};
                info.buffer = brec.real_handle;
                info.bindCount = static_cast<uint32_t>(sp_buf_binds.back().size());
                info.pBinds = sp_buf_binds.back().data();
                sp_buf_infos.push_back(info);
            }
        }
        for (const auto& [_, irec] : dev.images) {
            if (irec.is_swapchain_image || irec.real_handle == VK_NULL_HANDLE) continue;
            if (!irec.sparse_opaque_binds.empty()) {
                std::vector<VkSparseMemoryBind> binds;
                binds.reserve(irec.sparse_opaque_binds.size());
                for (const auto& b : irec.sparse_opaque_binds) {
                    VkSparseMemoryBind rb = b;
                    if (!try_translate_handle(dev.allocations, b.memory, rb.memory)) continue;
                    binds.push_back(rb);
                }
                if (!binds.empty()) {
                    total_sp_binds += static_cast<uint32_t>(binds.size());
                    sp_img_opaque_binds.push_back(std::move(binds));
                    VkSparseImageOpaqueMemoryBindInfo info{};
                    info.image = irec.real_handle;
                    info.bindCount = static_cast<uint32_t>(sp_img_opaque_binds.back().size());
                    info.pBinds = sp_img_opaque_binds.back().data();
                    sp_img_opaque_infos.push_back(info);
                }
            }
            if (!irec.sparse_image_binds.empty()) {
                std::vector<VkSparseImageMemoryBind> binds;
                binds.reserve(irec.sparse_image_binds.size());
                for (const auto& b : irec.sparse_image_binds) {
                    VkSparseImageMemoryBind rb = b;
                    if (!try_translate_handle(dev.allocations, b.memory, rb.memory)) continue;
                    binds.push_back(rb);
                }
                if (!binds.empty()) {
                    total_sp_binds += static_cast<uint32_t>(binds.size());
                    sp_img_binds.push_back(std::move(binds));
                    VkSparseImageMemoryBindInfo info{};
                    info.image = irec.real_handle;
                    info.bindCount = static_cast<uint32_t>(sp_img_binds.back().size());
                    info.pBinds = sp_img_binds.back().data();
                    sp_img_infos.push_back(info);
                }
            }
        }
        if (total_sp_binds > 0) {
            VkQueue sparse_q = dev.queues[0]->real;
            for (const auto& wq : dev.queues) {
                if (wq->family_index < dev.queue_family_props.size() &&
                    (dev.queue_family_props[wq->family_index].queueFlags & VK_QUEUE_SPARSE_BINDING_BIT)) {
                    sparse_q = wq->real;
                    break;
                }
            }
            VkBindSparseInfo bsi{};
            bsi.sType = VK_STRUCTURE_TYPE_BIND_SPARSE_INFO;
            bsi.bufferBindCount = static_cast<uint32_t>(sp_buf_infos.size());
            bsi.pBufferBinds = sp_buf_infos.empty() ? nullptr : sp_buf_infos.data();
            bsi.imageOpaqueBindCount = static_cast<uint32_t>(sp_img_opaque_infos.size());
            bsi.pImageOpaqueBinds = sp_img_opaque_infos.empty() ? nullptr : sp_img_opaque_infos.data();
            bsi.imageBindCount = static_cast<uint32_t>(sp_img_infos.size());
            bsi.pImageBinds = sp_img_infos.empty() ? nullptr : sp_img_infos.data();
            VkResult sp_res = dev.dispatch.QueueBindSparse(sparse_q, 1, &bsi, VK_NULL_HANDLE);
            if (sp_res == VK_SUCCESS && dev.dispatch.QueueWaitIdle) {
                dev.dispatch.QueueWaitIdle(sparse_q);
            }
            SQR_LOG_INFO("THAW: replayed %u sparse bindings (bufs=%zu, img_opaque=%zu, img_tiled=%zu, res=%d)",
                         total_sp_binds, sp_buf_infos.size(), sp_img_opaque_infos.size(), sp_img_infos.size(),
                         static_cast<int>(sp_res));
        }
    }

    // 3d. Now create temporary staging context & upload evicted host_backup -> VRAM
    VkDeviceSize max_upload_size = 0;
    uint64_t total_upload_planned = 0;
    for (const auto& [_, rec] : dev.allocations) {
        if (rec.is_host_visible) {
            total_upload_planned += (rec.is_mapped && rec.shadow_ptr) ? rec.size : rec.host_backup.size();
        } else {
            total_upload_planned += rec.host_backup.size();
            if (rec.host_backup.size() > max_upload_size) {
                max_upload_size = rec.host_backup.size();
            }
        }
    }
    StagingContext staging{};
    bool has_staging = init_staging_context(dev, std::max<VkDeviceSize>(max_upload_size, 4096), staging);

    const auto t_upload_start = std::chrono::steady_clock::now();
    const bool report_upload_progress = total_upload_planned >= (16ull * 1024ull * 1024ull);
    const uint32_t upload_allocs_total = static_cast<uint32_t>(dev.allocations.size());
    if (report_upload_progress) {
        write_vram_progress("upload", 0, total_upload_planned, 0.0, 0, upload_allocs_total);
    }

    uint64_t uploaded_bytes = 0;
    uint32_t upload_allocs_done = 0;
    uint32_t direct_aliased_count = 0;
    uint32_t persistent_mapped_count = 0;
    for (auto& [_, rec] : dev.allocations) {
        if (rec.is_host_visible) {
            void* ptr = nullptr;
            res = dev.dispatch.MapMemory(new_dev, rec.real_handle, 0, rec.size, 0, &ptr);
            if (res == VK_SUCCESS && ptr) {
                if (rec.is_mapped && rec.shadow_ptr) {
                    std::memcpy(ptr, rec.shadow_ptr, static_cast<size_t>(rec.size));
                    uploaded_bytes += rec.size;
                } else if (!rec.host_backup.empty()) {
                    std::memcpy(ptr, rec.host_backup.data(), rec.host_backup.size());
                    uploaded_bytes += rec.host_backup.size();
                }
                if (!rec.is_host_coherent && dev.dispatch.FlushMappedMemoryRanges) {
                    VkMappedMemoryRange r{};
                    r.sType = VK_STRUCTURE_TYPE_MAPPED_MEMORY_RANGE;
                    r.memory = rec.real_handle;
                    r.offset = 0;
                    r.size = VK_WHOLE_SIZE;
                    dev.dispatch.FlushMappedMemoryRanges(new_dev, 1, &r);
                }
                if (rec.is_mapped) {
                    rec.real_mapped_ptr = ptr;
                    ++persistent_mapped_count;
                    if (rec.shadow_ptr && rec.shadow_is_mmap && rec.shadow_mmap_len > 0) {
                        void* app_va = rec.shadow_ptr;
                        size_t map_len = rec.shadow_mmap_len;
                        if (alias_drm_vma_to_app_va(ptr, app_va, map_len)) {
                            rec.direct_alias_ptr = app_va;
                            rec.direct_alias_len = map_len;
                            rec.shadow_ptr = nullptr;
                            rec.shadow_is_mmap = false;
                            rec.shadow_mmap_len = 0;
                            ++direct_aliased_count;
                        } else if (rec.placed_address && dev.dispatch.MapMemory2 &&
                                   (rec.map_flags & VK_MEMORY_MAP_PLACED_BIT_EXT)) {
                            // Fallback for VK_EXT_map_memory_placed: unmap temporary ptr, then re-map placed at exact app VA
                            std::vector<uint8_t> placed_copy(static_cast<size_t>(rec.size));
                            std::memcpy(placed_copy.data(), app_va, static_cast<size_t>(rec.size));
                            dev.dispatch.UnmapMemory(new_dev, rec.real_handle);
                            VkMemoryMapPlacedInfoEXT placed_info{};
                            placed_info.sType = VK_STRUCTURE_TYPE_MEMORY_MAP_PLACED_INFO_EXT;
                            placed_info.pPlacedAddress = rec.placed_address;
                            VkMemoryMapInfoKHR map_info{};
                            map_info.sType = VK_STRUCTURE_TYPE_MEMORY_MAP_INFO_KHR;
                            map_info.pNext = &placed_info;
                            map_info.flags = rec.map_flags;
                            map_info.memory = rec.real_handle;
                            map_info.offset = rec.mapped_offset;
                            map_info.size = rec.mapped_size ? rec.mapped_size : VK_WHOLE_SIZE;
                            void* placed_ptr = nullptr;
                            if (dev.dispatch.MapMemory2(new_dev, &map_info, &placed_ptr) == VK_SUCCESS && placed_ptr) {
                                std::memcpy(placed_ptr, placed_copy.data(), static_cast<size_t>(rec.size));
                                rec.real_mapped_ptr = placed_ptr;
                                rec.shadow_ptr = nullptr;
                                rec.shadow_is_mmap = false;
                                rec.shadow_mmap_len = 0;
                                ++direct_aliased_count;
                            }
                        }
                    }
                } else {
                    dev.dispatch.UnmapMemory(new_dev, rec.real_handle);
                    rec.real_mapped_ptr = nullptr;
                }
            }
        } else if (has_staging && !rec.host_backup.empty()) {
            sqr_ipc_status_t ust = upload_device_local_allocation(dev, staging, rec);
            if (ust != SQR_STATUS_OK) {
                destroy_staging_context(dev, staging);
                return ust;
            }
            uploaded_bytes += rec.host_backup.size();
        }
        rec.evicted = false;
        rec.host_backup.clear();
        rec.host_backup.shrink_to_fit();
        ++upload_allocs_done;
        if (report_upload_progress) {
            double elapsed_s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t_upload_start).count();
            write_vram_progress("upload", uploaded_bytes, total_upload_planned, elapsed_s, upload_allocs_done, upload_allocs_total);
        }
    }
    if (persistent_mapped_count > 0) {
        SQR_LOG_INFO("THAW: zero-copy direct DRM aliased %u/%u persistent GPU mappings at exact app VAs",
                     direct_aliased_count, persistent_mapped_count);
    }

    if (has_staging) {
        // NOTE: Do NOT run oldLayout=VK_IMAGE_LAYOUT_UNDEFINED barriers on restored images!
        // We uploaded the exact pre-freeze VkDeviceMemory bytes (including tiled pixels and
        // RADV DCC/HTILE metadata). An UNDEFINED transition allows RADV to re-initialize DCC
        // metadata to transparent zeros, erasing restored textures!
        destroy_staging_context(dev, staging);
    }

    // 6. Recreate VkSwapchainKHRs and remap swapchain images
    SQR_LOG_INFO("THAW: restore_device step 6 (swapchains=%zu, buffers=%zu, images=%zu)...",
                 dev.swapchains.size(), dev.buffers.size(), dev.images.size());
    for (auto& [_, screc] : dev.swapchains) {
        VkSwapchainCreateInfoKHR sci = screc.create_info;
        {
            std::lock_guard<std::mutex> ilock(dev.instance_data->state_mutex);
            sci.surface = translate_handle(dev.instance_data->surfaces, screc.create_info.surface);
        }
        sci.oldSwapchain = VK_NULL_HANDLE;
        sci.pQueueFamilyIndices = screc.queue_family_indices.empty() ? nullptr : screc.queue_family_indices.data();
        sci.pNext = nullptr;

        VkImageFormatListCreateInfo sc_fmt_list{};
        VkSwapchainPresentModesCreateInfoEXT sc_pm_info{};
        void** sc_tail = const_cast<void**>(&sci.pNext);
        if (!screc.view_formats.empty()) {
            sc_fmt_list.sType = VK_STRUCTURE_TYPE_IMAGE_FORMAT_LIST_CREATE_INFO;
            sc_fmt_list.viewFormatCount = static_cast<uint32_t>(screc.view_formats.size());
            sc_fmt_list.pViewFormats = screc.view_formats.data();
            *sc_tail = &sc_fmt_list;
            sc_tail = const_cast<void**>(&sc_fmt_list.pNext);
        }
        if (!screc.present_modes.empty()) {
            sc_pm_info.sType = VK_STRUCTURE_TYPE_SWAPCHAIN_PRESENT_MODES_CREATE_INFO_EXT;
            sc_pm_info.presentModeCount = static_cast<uint32_t>(screc.present_modes.size());
            sc_pm_info.pPresentModes = screc.present_modes.data();
            *sc_tail = &sc_pm_info;
            sc_tail = const_cast<void**>(&sc_pm_info.pNext);
        }

        res = dev.dispatch.CreateSwapchainKHR(new_dev, &sci, nullptr, &screc.real_handle);
        if (res != VK_SUCCESS) {
            SQR_LOG_ERROR("THAW: vkCreateSwapchainKHR failed (VkResult=%d)", static_cast<int>(res));
            return SQR_STATUS_ERR_VULKAN;
        }
        SQR_LOG_INFO("THAW: step 6 recreated VkSwapchainKHR %p (%ux%u)",
                     static_cast<void*>(screc.real_handle), sci.imageExtent.width, sci.imageExtent.height);

        uint32_t img_count = 0;
        dev.dispatch.GetSwapchainImagesKHR(new_dev, screc.real_handle, &img_count, nullptr);
        std::vector<VkImage> new_imgs(img_count);
        if (img_count > 0) {
            dev.dispatch.GetSwapchainImagesKHR(new_dev, screc.real_handle, &img_count, new_imgs.data());
        }
        for (size_t i = 0; i < screc.app_images.size() && i < new_imgs.size(); ++i) {
            auto it = dev.images.find(screc.app_images[i]);
            if (it != dev.images.end()) {
                it->second.real_handle = new_imgs[i];
            }
        }
        if (screc.app_images.size() != new_imgs.size()) {
            screc.trigger_out_of_date_once = true;
        }
    }

    SQR_LOG_DEBUG("THAW: restore_device step 7-15 (views=%zu samplers=%zu shaders=%zu rps=%zu fbs=%zu pipes=%zu)...",
                  dev.image_views.size(), dev.samplers.size(), dev.shader_modules.size(),
                  dev.render_passes.size(), dev.framebuffers.size(), dev.pipelines.size());
    // 7. Recreate VkImageViews
    for (auto& [_, ivrec] : dev.image_views) {
        VkImageViewCreateInfo ivci = ivrec.create_info;
        ivci.image = translate_handle(dev.images, ivrec.create_info.image);
        ivci.pNext = nullptr;
        VkOpaqueCaptureDescriptorDataCreateInfoEXT ivdd{};
        if (!ivrec.capture_descriptor_data.empty()) {
            ivdd.sType = VK_STRUCTURE_TYPE_OPAQUE_CAPTURE_DESCRIPTOR_DATA_CREATE_INFO_EXT;
            ivdd.opaqueCaptureDescriptorData = ivrec.capture_descriptor_data.data();
            ivci.pNext = &ivdd;
        }
        res = dev.dispatch.CreateImageView(new_dev, &ivci, nullptr, &ivrec.real_handle);
        if (res != VK_SUCCESS) {
            SQR_LOG_ERROR("THAW: vkCreateImageView failed (VkResult=%d)", static_cast<int>(res));
            return SQR_STATUS_ERR_VULKAN;
        }
    }

    // 8. Recreate VkSamplers
    for (auto& [_, srec] : dev.samplers) {
        VkSamplerCreateInfo sci = srec.create_info;
        sci.pNext = nullptr;
        VkOpaqueCaptureDescriptorDataCreateInfoEXT sdd{};
        if (!srec.capture_descriptor_data.empty()) {
            sdd.sType = VK_STRUCTURE_TYPE_OPAQUE_CAPTURE_DESCRIPTOR_DATA_CREATE_INFO_EXT;
            sdd.opaqueCaptureDescriptorData = srec.capture_descriptor_data.data();
            sci.pNext = &sdd;
        }
        res = dev.dispatch.CreateSampler(new_dev, &sci, nullptr, &srec.real_handle);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
    }

    // 9. Recreate VkShaderModules
    for (auto& [_, smrec] : dev.shader_modules) {
        VkShaderModuleCreateInfo smci{};
        smci.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO;
        smci.flags = smrec.flags;
        smci.codeSize = smrec.code ? (smrec.code->size() * sizeof(uint32_t)) : 0;
        smci.pCode = smrec.code ? smrec.code->data() : nullptr;
        res = dev.dispatch.CreateShaderModule(new_dev, &smci, nullptr, &smrec.real_handle);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
    }

    // 10. Recreate VkRenderPasses (both v1 and Vulkan 1.2 RenderPass2)
    for (auto& [_, rprec] : dev.render_passes) {
        if (rprec.is_v2 && dev.dispatch.CreateRenderPass2) {
            std::vector<VkSubpassDescription2> subpasses2(rprec.subpasses2.size());
            for (size_t i = 0; i < rprec.subpasses2.size(); ++i) {
                const auto& sp = rprec.subpasses2[i];
                subpasses2[i].sType = VK_STRUCTURE_TYPE_SUBPASS_DESCRIPTION_2;
                subpasses2[i].flags = sp.flags;
                subpasses2[i].pipelineBindPoint = sp.bind_point;
                subpasses2[i].viewMask = sp.view_mask;
                subpasses2[i].inputAttachmentCount = static_cast<uint32_t>(sp.input_attachments.size());
                subpasses2[i].pInputAttachments =
                    sp.input_attachments.empty() ? nullptr : sp.input_attachments.data();
                subpasses2[i].colorAttachmentCount = static_cast<uint32_t>(sp.color_attachments.size());
                subpasses2[i].pColorAttachments =
                    sp.color_attachments.empty() ? nullptr : sp.color_attachments.data();
                subpasses2[i].pResolveAttachments =
                    sp.resolve_attachments.empty() ? nullptr : sp.resolve_attachments.data();
                subpasses2[i].pDepthStencilAttachment =
                    sp.has_depth_stencil ? &sp.depth_stencil_attachment : nullptr;
                subpasses2[i].preserveAttachmentCount = static_cast<uint32_t>(sp.preserve_attachments.size());
                subpasses2[i].pPreserveAttachments =
                    sp.preserve_attachments.empty() ? nullptr : sp.preserve_attachments.data();
            }
            VkRenderPassCreateInfo2 rpci2{};
            rpci2.sType = VK_STRUCTURE_TYPE_RENDER_PASS_CREATE_INFO_2;
            rpci2.flags = rprec.flags;
            rpci2.attachmentCount = static_cast<uint32_t>(rprec.attachments2.size());
            rpci2.pAttachments = rprec.attachments2.empty() ? nullptr : rprec.attachments2.data();
            rpci2.subpassCount = static_cast<uint32_t>(subpasses2.size());
            rpci2.pSubpasses = subpasses2.empty() ? nullptr : subpasses2.data();
            rpci2.dependencyCount = static_cast<uint32_t>(rprec.dependencies2.size());
            rpci2.pDependencies = rprec.dependencies2.empty() ? nullptr : rprec.dependencies2.data();
            rpci2.correlatedViewMaskCount = static_cast<uint32_t>(rprec.correlated_view_masks.size());
            rpci2.pCorrelatedViewMasks =
                rprec.correlated_view_masks.empty() ? nullptr : rprec.correlated_view_masks.data();
            res = dev.dispatch.CreateRenderPass2(new_dev, &rpci2, nullptr, &rprec.real_handle);
            if (res != VK_SUCCESS) {
                SQR_LOG_ERROR("THAW: vkCreateRenderPass2 failed (VkResult=%d)", static_cast<int>(res));
                return SQR_STATUS_ERR_VULKAN;
            }
            continue;
        }
        std::vector<VkSubpassDescription> subpasses(rprec.subpasses.size());
        for (size_t i = 0; i < rprec.subpasses.size(); ++i) {
            const auto& sp = rprec.subpasses[i];
            subpasses[i].flags = sp.flags;
            subpasses[i].pipelineBindPoint = sp.bind_point;
            subpasses[i].inputAttachmentCount = static_cast<uint32_t>(sp.input_attachments.size());
            subpasses[i].pInputAttachments = sp.input_attachments.empty() ? nullptr : sp.input_attachments.data();
            subpasses[i].colorAttachmentCount = static_cast<uint32_t>(sp.color_attachments.size());
            subpasses[i].pColorAttachments = sp.color_attachments.empty() ? nullptr : sp.color_attachments.data();
            subpasses[i].pResolveAttachments =
                sp.resolve_attachments.empty() ? nullptr : sp.resolve_attachments.data();
            subpasses[i].pDepthStencilAttachment =
                sp.has_depth_stencil ? &sp.depth_stencil_attachment : nullptr;
            subpasses[i].preserveAttachmentCount = static_cast<uint32_t>(sp.preserve_attachments.size());
            subpasses[i].pPreserveAttachments =
                sp.preserve_attachments.empty() ? nullptr : sp.preserve_attachments.data();
        }

        VkRenderPassCreateInfo rpci{};
        rpci.sType = VK_STRUCTURE_TYPE_RENDER_PASS_CREATE_INFO;
        rpci.flags = rprec.flags;
        rpci.attachmentCount = static_cast<uint32_t>(rprec.attachments.size());
        rpci.pAttachments = rprec.attachments.empty() ? nullptr : rprec.attachments.data();
        rpci.subpassCount = static_cast<uint32_t>(subpasses.size());
        rpci.pSubpasses = subpasses.empty() ? nullptr : subpasses.data();
        rpci.dependencyCount = static_cast<uint32_t>(rprec.dependencies.size());
        rpci.pDependencies = rprec.dependencies.empty() ? nullptr : rprec.dependencies.data();

        res = dev.dispatch.CreateRenderPass(new_dev, &rpci, nullptr, &rprec.real_handle);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
    }

    // 11. Recreate VkFramebuffers
    for (auto& [_, fbrec] : dev.framebuffers) {
        std::vector<VkImageView> real_att(fbrec.attachments.size());
        for (size_t i = 0; i < fbrec.attachments.size(); ++i) {
            real_att[i] = translate_handle(dev.image_views, fbrec.attachments[i]);
        }
        VkFramebufferCreateInfo fbci{};
        fbci.sType = VK_STRUCTURE_TYPE_FRAMEBUFFER_CREATE_INFO;
        fbci.flags = fbrec.flags;
        fbci.renderPass = translate_handle(dev.render_passes, fbrec.render_pass);
        fbci.attachmentCount = static_cast<uint32_t>(real_att.size());
        fbci.pAttachments = real_att.empty() ? nullptr : real_att.data();
        fbci.width = fbrec.width;
        fbci.height = fbrec.height;
        fbci.layers = fbrec.layers;

        res = dev.dispatch.CreateFramebuffer(new_dev, &fbci, nullptr, &fbrec.real_handle);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
    }

    // 12. Recreate VkDescriptorSetLayouts
    for (auto& [_, dslrec] : dev.descriptor_set_layouts) {
        std::vector<VkDescriptorSetLayoutBinding> bindings(dslrec.bindings.size());
        std::vector<std::vector<VkSampler>> real_samps(dslrec.bindings.size());
        for (size_t i = 0; i < dslrec.bindings.size(); ++i) {
            bindings[i] = dslrec.bindings[i].binding;
            if (!dslrec.bindings[i].immutable_samplers.empty()) {
                real_samps[i].resize(dslrec.bindings[i].immutable_samplers.size());
                for (size_t j = 0; j < real_samps[i].size(); ++j) {
                    real_samps[i][j] = translate_handle(dev.samplers, dslrec.bindings[i].immutable_samplers[j]);
                }
                bindings[i].pImmutableSamplers = real_samps[i].data();
            }
        }
        VkDescriptorSetLayoutCreateInfo dslci{};
        dslci.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO;
        dslci.flags = dslrec.flags;
        dslci.bindingCount = static_cast<uint32_t>(bindings.size());
        dslci.pBindings = bindings.empty() ? nullptr : bindings.data();

        VkDescriptorSetLayoutBindingFlagsCreateInfo bf_info{};
        VkMutableDescriptorTypeCreateInfoEXT mt_info{};
        std::vector<VkMutableDescriptorTypeListEXT> mt_lists;
        void** dsl_tail = const_cast<void**>(&dslci.pNext);
        if (!dslrec.binding_flags.empty()) {
            bf_info.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_BINDING_FLAGS_CREATE_INFO;
            bf_info.bindingCount = static_cast<uint32_t>(dslrec.binding_flags.size());
            bf_info.pBindingFlags = dslrec.binding_flags.data();
            *dsl_tail = &bf_info;
            dsl_tail = const_cast<void**>(&bf_info.pNext);
        }
        if (!dslrec.mutable_type_lists.empty()) {
            mt_lists.resize(dslrec.mutable_type_lists.size());
            for (size_t m = 0; m < dslrec.mutable_type_lists.size(); ++m) {
                mt_lists[m].descriptorTypeCount = static_cast<uint32_t>(dslrec.mutable_type_lists[m].size());
                mt_lists[m].pDescriptorTypes =
                    dslrec.mutable_type_lists[m].empty() ? nullptr : dslrec.mutable_type_lists[m].data();
            }
            mt_info.sType = VK_STRUCTURE_TYPE_MUTABLE_DESCRIPTOR_TYPE_CREATE_INFO_EXT;
            mt_info.mutableDescriptorTypeListCount = static_cast<uint32_t>(mt_lists.size());
            mt_info.pMutableDescriptorTypeLists = mt_lists.data();
            *dsl_tail = &mt_info;
            dsl_tail = const_cast<void**>(&mt_info.pNext);
        }

        res = dev.dispatch.CreateDescriptorSetLayout(new_dev, &dslci, nullptr, &dslrec.real_handle);
        if (res != VK_SUCCESS) {
            SQR_LOG_ERROR("THAW: vkCreateDescriptorSetLayout failed (VkResult=%d)", static_cast<int>(res));
            return SQR_STATUS_ERR_VULKAN;
        }
    }

    // 13. Recreate VkPipelineLayouts
    for (auto& [_, plrec] : dev.pipeline_layouts) {
        std::vector<VkDescriptorSetLayout> real_layouts(plrec.set_layouts.size());
        for (size_t i = 0; i < plrec.set_layouts.size(); ++i) {
            real_layouts[i] = translate_handle(dev.descriptor_set_layouts, plrec.set_layouts[i]);
        }
        VkPipelineLayoutCreateInfo plci{};
        plci.sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO;
        plci.flags = plrec.flags;
        plci.setLayoutCount = static_cast<uint32_t>(real_layouts.size());
        plci.pSetLayouts = real_layouts.empty() ? nullptr : real_layouts.data();
        plci.pushConstantRangeCount = static_cast<uint32_t>(plrec.push_constant_ranges.size());
        plci.pPushConstantRanges =
            plrec.push_constant_ranges.empty() ? nullptr : plrec.push_constant_ranges.data();
        res = dev.dispatch.CreatePipelineLayout(new_dev, &plci, nullptr, &plrec.real_handle);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
    }

    // 14. Recreate VkPipelineCaches (preserving snapshotted binary cache data for fast THAW & shader_module_identifier)
    for (auto& [_, pcrec] : dev.pipeline_caches) {
        VkPipelineCacheCreateInfo pcci{};
        pcci.sType = VK_STRUCTURE_TYPE_PIPELINE_CACHE_CREATE_INFO;
        pcci.flags = pcrec.flags;
        pcci.initialDataSize = pcrec.cache_data.size();
        pcci.pInitialData = pcrec.cache_data.empty() ? nullptr : pcrec.cache_data.data();
        res = dev.dispatch.CreatePipelineCache(new_dev, &pcci, nullptr, &pcrec.real_handle);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
    }

    // 15. Recreate Graphics & Compute VkPipelines in parallel waves (Wave 1: independent
    //     pipelines + GPL libraries; Wave 2: GPL-linked pipelines referencing Wave 1 handles).
    //     VkDevice / VkPipelineCache / vkCreate*Pipelines are thread-safe per the Vulkan spec.
    SQR_LOG_INFO("THAW: restore_device step 15 (pipelines=%zu, pcaches=%zu, rps=%zu, fbs=%zu, dsls=%zu, playouts=%zu)...",
                 dev.pipelines.size(), dev.pipeline_caches.size(), dev.render_passes.size(), dev.framebuffers.size(),
                 dev.descriptor_set_layouts.size(), dev.pipeline_layouts.size());
    const auto t_step15_start = std::chrono::steady_clock::now();
    std::atomic<size_t> recreated_graphics{0};
    std::atomic<size_t> recreated_compute{0};
    std::atomic<size_t> recreated_mod_id{0};
    std::vector<VkPipeline> wave1_pipes;
    std::vector<VkPipeline> wave2_pipes;
    wave1_pipes.reserve(dev.pipelines.size());
    for (const auto& [k, prec] : dev.pipelines) {
        if (prec.library_pipelines.empty()) {
            wave1_pipes.push_back(k);
        } else {
            wave2_pipes.push_back(k);
        }
    }
    auto ptr_less = [](VkPipeline a, VkPipeline b) {
        return reinterpret_cast<uintptr_t>(a) < reinterpret_cast<uintptr_t>(b);
    };
    std::sort(wave1_pipes.begin(), wave1_pipes.end(), ptr_less);
    std::sort(wave2_pipes.begin(), wave2_pipes.end(), ptr_less);

    auto recreate_one_pipeline = [&](VkPipeline pipe_key) -> sqr_ipc_status_t {
        auto& prec = dev.pipelines.at(pipe_key);
        std::vector<VkPipelineShaderStageCreateInfo> stages(prec.stages.size());
        std::vector<VkSpecializationInfo> spec_infos(prec.stages.size());
        std::vector<VkPipelineShaderStageModuleIdentifierCreateInfoEXT> mod_id_infos(prec.stages.size());
        std::vector<VkPipelineShaderStageRequiredSubgroupSizeCreateInfo> subgrp_infos(prec.stages.size());
        std::vector<VkShaderModule> temp_shader_modules;
        bool uses_module_identifier = false;
        VkResult local_res = VK_SUCCESS;
        for (size_t i = 0; i < prec.stages.size(); ++i) {
            const auto& sr = prec.stages[i];
            stages[i].sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
            stages[i].flags = sr.flags;
            stages[i].stage = sr.stage;
            void** st_tail = const_cast<void**>(&stages[i].pNext);
            auto sm_it = dev.shader_modules.find(sr.module);
            if (sm_it != dev.shader_modules.end()) {
                stages[i].module = sm_it->second.real_handle;
            } else if (sr.spirv_code && !sr.spirv_code->empty()) {
                VkShaderModuleCreateInfo smci{};
                smci.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO;
                smci.codeSize = sr.spirv_code->size() * sizeof(uint32_t);
                smci.pCode = sr.spirv_code->data();
                VkShaderModule tmp_mod = VK_NULL_HANDLE;
                local_res = dev.dispatch.CreateShaderModule(new_dev, &smci, nullptr, &tmp_mod);
                if (local_res != VK_SUCCESS) {
                    for (auto m : temp_shader_modules) dev.dispatch.DestroyShaderModule(new_dev, m, nullptr);
                    return SQR_STATUS_ERR_VULKAN;
                }
                temp_shader_modules.push_back(tmp_mod);
                stages[i].module = tmp_mod;
            } else if (!sr.module_identifier.empty()) {
                uses_module_identifier = true;
                stages[i].module = VK_NULL_HANDLE;
                mod_id_infos[i].sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_MODULE_IDENTIFIER_CREATE_INFO_EXT;
                mod_id_infos[i].pNext = nullptr;
                mod_id_infos[i].identifierSize = static_cast<uint32_t>(sr.module_identifier.size());
                mod_id_infos[i].pIdentifier = sr.module_identifier.data();
                *st_tail = &mod_id_infos[i];
                st_tail = const_cast<void**>(&mod_id_infos[i].pNext);
            } else {
                SQR_LOG_ERROR(
                    "THAW: missing SPIR-V and module_identifier for pipeline (compute=%d stage_idx=%zu stage=0x%x flags=0x%x flags2=0x%llx gpl=0x%x libs=%zu module=%p)",
                    prec.is_compute ? 1 : 0, i, static_cast<unsigned>(sr.stage),
                    static_cast<unsigned>(prec.flags), static_cast<unsigned long long>(prec.flags2),
                    static_cast<unsigned>(prec.gpl_flags), prec.library_pipelines.size(),
                    static_cast<void*>(sr.module));
                for (auto m : temp_shader_modules) dev.dispatch.DestroyShaderModule(new_dev, m, nullptr);
                return SQR_STATUS_ERR_VULKAN;
            }
            if (sr.has_required_subgroup_size) {
                subgrp_infos[i].sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_REQUIRED_SUBGROUP_SIZE_CREATE_INFO;
                subgrp_infos[i].pNext = nullptr;
                subgrp_infos[i].requiredSubgroupSize = sr.required_subgroup_size;
                *st_tail = &subgrp_infos[i];
                st_tail = const_cast<void**>(&subgrp_infos[i].pNext);
            }
            stages[i].pName = sr.entry_name.c_str();
            if (sr.has_specialization) {
                spec_infos[i].mapEntryCount = static_cast<uint32_t>(sr.spec_entries.size());
                spec_infos[i].pMapEntries = sr.spec_entries.data();
                spec_infos[i].dataSize = sr.spec_data.size();
                spec_infos[i].pData = sr.spec_data.data();
                stages[i].pSpecializationInfo = &spec_infos[i];
            }
        }

        VkPipelineCache real_cache = translate_handle(dev.pipeline_caches, prec.cache);

        if (prec.is_compute) {
            VkComputePipelineCreateInfo cpci{};
            cpci.sType = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO;
            cpci.flags = uses_module_identifier
                             ? (prec.flags | VK_PIPELINE_CREATE_FAIL_ON_PIPELINE_COMPILE_REQUIRED_BIT)
                             : (prec.flags & ~VK_PIPELINE_CREATE_FAIL_ON_PIPELINE_COMPILE_REQUIRED_BIT);
            cpci.stage = stages[0];
            cpci.layout = translate_handle(dev.pipeline_layouts, prec.layout);
            VkPipelineCreateFlags2CreateInfoKHR cflags2{};
            if (prec.has_flags2) {
                cflags2.sType = VK_STRUCTURE_TYPE_PIPELINE_CREATE_FLAGS_2_CREATE_INFO_KHR;
                cflags2.flags =
                    uses_module_identifier
                        ? (prec.flags2 | static_cast<VkPipelineCreateFlags2KHR>(
                                             VK_PIPELINE_CREATE_2_FAIL_ON_PIPELINE_COMPILE_REQUIRED_BIT_KHR))
                        : (prec.flags2 & ~static_cast<VkPipelineCreateFlags2KHR>(
                                             VK_PIPELINE_CREATE_2_FAIL_ON_PIPELINE_COMPILE_REQUIRED_BIT_KHR));
                cpci.pNext = &cflags2;
            }
            prec.real_handle = VK_NULL_HANDLE;
            local_res = dev.dispatch.CreateComputePipelines(new_dev, real_cache, 1, &cpci, nullptr, &prec.real_handle);
            if ((local_res != VK_SUCCESS || prec.real_handle == VK_NULL_HANDLE) && uses_module_identifier) {
                for (const auto& [_, pcrec] : dev.pipeline_caches) {
                    if (pcrec.real_handle != VK_NULL_HANDLE && pcrec.real_handle != real_cache) {
                        prec.real_handle = VK_NULL_HANDLE;
                        local_res = dev.dispatch.CreateComputePipelines(
                            new_dev, pcrec.real_handle, 1, &cpci, nullptr, &prec.real_handle);
                        if (local_res == VK_SUCCESS && prec.real_handle != VK_NULL_HANDLE) break;
                    }
                }
            }
            for (auto m : temp_shader_modules) {
                dev.dispatch.DestroyShaderModule(new_dev, m, nullptr);
            }
            if (local_res != VK_SUCCESS || prec.real_handle == VK_NULL_HANDLE) {
                SQR_LOG_ERROR("THAW: vkCreateComputePipelines failed (VkResult=%d, mod_id=%d, cache=%p)",
                              static_cast<int>(local_res), uses_module_identifier ? 1 : 0, static_cast<void*>(real_cache));
                return SQR_STATUS_ERR_VULKAN;
            }
            recreated_compute.fetch_add(1, std::memory_order_relaxed);
            if (uses_module_identifier) recreated_mod_id.fetch_add(1, std::memory_order_relaxed);
            return SQR_STATUS_OK;
        }

        VkPipelineVertexInputStateCreateInfo vi{};
        vi.sType = VK_STRUCTURE_TYPE_PIPELINE_VERTEX_INPUT_STATE_CREATE_INFO;
        vi.flags = prec.vi_flags;
        vi.vertexBindingDescriptionCount = static_cast<uint32_t>(prec.vi_bindings.size());
        vi.pVertexBindingDescriptions = prec.vi_bindings.empty() ? nullptr : prec.vi_bindings.data();
        vi.vertexAttributeDescriptionCount = static_cast<uint32_t>(prec.vi_attributes.size());
        vi.pVertexAttributeDescriptions = prec.vi_attributes.empty() ? nullptr : prec.vi_attributes.data();

        VkPipelineViewportStateCreateInfo vp{};
        vp.sType = VK_STRUCTURE_TYPE_PIPELINE_VIEWPORT_STATE_CREATE_INFO;
        vp.flags = prec.vp_flags;
        vp.viewportCount = prec.viewport_count;
        vp.pViewports = prec.viewports.empty() ? nullptr : prec.viewports.data();
        vp.scissorCount = prec.scissor_count;
        vp.pScissors = prec.scissors.empty() ? nullptr : prec.scissors.data();

        VkPipelineRasterizationStateCreateInfo rast = prec.rasterization;
        rast.pNext = nullptr;
        VkPipelineRasterizationDepthClipStateCreateInfoEXT rast_dc = prec.depth_clip;
        VkPipelineRasterizationProvokingVertexStateCreateInfoEXT rast_pv = prec.provoking_vertex;
        VkPipelineRasterizationLineStateCreateInfoEXT rast_ln = prec.line_state;
        void** rast_tail = const_cast<void**>(&rast.pNext);
        if (prec.has_depth_clip) {
            rast_dc.pNext = nullptr;
            *rast_tail = &rast_dc;
            rast_tail = const_cast<void**>(&rast_dc.pNext);
        }
        if (prec.has_provoking_vertex) {
            rast_pv.pNext = nullptr;
            *rast_tail = &rast_pv;
            rast_tail = const_cast<void**>(&rast_pv.pNext);
        }
        if (prec.has_line_state) {
            rast_ln.pNext = nullptr;
            *rast_tail = &rast_ln;
            rast_tail = const_cast<void**>(&rast_ln.pNext);
        }

        VkPipelineMultisampleStateCreateInfo ms = prec.multisample;
        ms.pSampleMask = prec.sample_masks.empty() ? nullptr : prec.sample_masks.data();

        VkPipelineColorBlendStateCreateInfo cb = prec.color_blend;
        cb.attachmentCount = static_cast<uint32_t>(prec.color_blend_attachments.size());
        cb.pAttachments = prec.color_blend_attachments.empty() ? nullptr : prec.color_blend_attachments.data();

        VkPipelineDynamicStateCreateInfo dyn{};
        dyn.sType = VK_STRUCTURE_TYPE_PIPELINE_DYNAMIC_STATE_CREATE_INFO;
        dyn.flags = prec.dynamic_flags;
        dyn.dynamicStateCount = static_cast<uint32_t>(prec.dynamic_states.size());
        dyn.pDynamicStates = prec.dynamic_states.empty() ? nullptr : prec.dynamic_states.data();

        VkGraphicsPipelineCreateInfo gpci{};
        gpci.sType = VK_STRUCTURE_TYPE_GRAPHICS_PIPELINE_CREATE_INFO;
        gpci.flags = uses_module_identifier
                         ? (prec.flags | VK_PIPELINE_CREATE_FAIL_ON_PIPELINE_COMPILE_REQUIRED_BIT)
                         : (prec.flags & ~VK_PIPELINE_CREATE_FAIL_ON_PIPELINE_COMPILE_REQUIRED_BIT);
        gpci.stageCount = static_cast<uint32_t>(stages.size());
        gpci.pStages = stages.empty() ? nullptr : stages.data();
        gpci.pVertexInputState = prec.has_vertex_input ? &vi : nullptr;
        gpci.pInputAssemblyState = prec.has_input_assembly ? &prec.input_assembly : nullptr;
        gpci.pTessellationState = prec.has_tessellation ? &prec.tessellation : nullptr;
        gpci.pViewportState = prec.has_viewport ? &vp : nullptr;
        gpci.pRasterizationState = prec.has_rasterization ? &rast : nullptr;
        gpci.pMultisampleState = prec.has_multisample ? &ms : nullptr;
        gpci.pDepthStencilState = prec.has_depth_stencil ? &prec.depth_stencil : nullptr;
        gpci.pColorBlendState = prec.has_color_blend ? &cb : nullptr;
        gpci.pDynamicState = prec.has_dynamic_state ? &dyn : nullptr;
        gpci.layout = translate_handle(dev.pipeline_layouts, prec.layout);
        gpci.renderPass = translate_handle(dev.render_passes, prec.render_pass);
        gpci.subpass = prec.subpass;

        VkPipelineRenderingCreateInfo rend_info = prec.rendering_info;
        VkGraphicsPipelineLibraryCreateInfoEXT gpl_info{};
        VkPipelineLibraryCreateInfoKHR lib_info{};
        std::vector<VkPipeline> real_libs;
        VkPipelineCreateFlags2CreateInfoKHR flags2_info{};
        void** gpci_tail = const_cast<void**>(&gpci.pNext);
        if (prec.has_rendering_info) {
            rend_info.pNext = nullptr;
            rend_info.colorAttachmentCount = static_cast<uint32_t>(prec.rendering_color_formats.size());
            rend_info.pColorAttachmentFormats =
                prec.rendering_color_formats.empty() ? nullptr : prec.rendering_color_formats.data();
            *gpci_tail = &rend_info;
            gpci_tail = const_cast<void**>(&rend_info.pNext);
        }
        if (prec.has_gpl_info) {
            gpl_info.sType = VK_STRUCTURE_TYPE_GRAPHICS_PIPELINE_LIBRARY_CREATE_INFO_EXT;
            gpl_info.flags = prec.gpl_flags;
            *gpci_tail = &gpl_info;
            gpci_tail = const_cast<void**>(&gpl_info.pNext);
        }
        if (!prec.library_pipelines.empty()) {
            real_libs.resize(prec.library_pipelines.size());
            for (size_t li = 0; li < prec.library_pipelines.size(); ++li) {
                real_libs[li] = translate_handle(dev.pipelines, prec.library_pipelines[li]);
            }
            lib_info.sType = VK_STRUCTURE_TYPE_PIPELINE_LIBRARY_CREATE_INFO_KHR;
            lib_info.libraryCount = static_cast<uint32_t>(real_libs.size());
            lib_info.pLibraries = real_libs.data();
            *gpci_tail = &lib_info;
            gpci_tail = const_cast<void**>(&lib_info.pNext);
        }
        if (prec.has_flags2) {
            flags2_info.sType = VK_STRUCTURE_TYPE_PIPELINE_CREATE_FLAGS_2_CREATE_INFO_KHR;
            flags2_info.flags =
                uses_module_identifier
                    ? (prec.flags2 | static_cast<VkPipelineCreateFlags2KHR>(
                                         VK_PIPELINE_CREATE_2_FAIL_ON_PIPELINE_COMPILE_REQUIRED_BIT_KHR))
                    : (prec.flags2 & ~static_cast<VkPipelineCreateFlags2KHR>(
                                         VK_PIPELINE_CREATE_2_FAIL_ON_PIPELINE_COMPILE_REQUIRED_BIT_KHR));
            *gpci_tail = &flags2_info;
            gpci_tail = const_cast<void**>(&flags2_info.pNext);
        }

        prec.real_handle = VK_NULL_HANDLE;
        local_res = dev.dispatch.CreateGraphicsPipelines(new_dev, real_cache, 1, &gpci, nullptr, &prec.real_handle);
        if ((local_res != VK_SUCCESS || prec.real_handle == VK_NULL_HANDLE) && uses_module_identifier) {
            for (const auto& [_, pcrec] : dev.pipeline_caches) {
                if (pcrec.real_handle != VK_NULL_HANDLE && pcrec.real_handle != real_cache) {
                    prec.real_handle = VK_NULL_HANDLE;
                    local_res = dev.dispatch.CreateGraphicsPipelines(
                        new_dev, pcrec.real_handle, 1, &gpci, nullptr, &prec.real_handle);
                    if (local_res == VK_SUCCESS && prec.real_handle != VK_NULL_HANDLE) break;
                }
            }
        }
        for (auto m : temp_shader_modules) {
            dev.dispatch.DestroyShaderModule(new_dev, m, nullptr);
        }
        if (local_res != VK_SUCCESS || prec.real_handle == VK_NULL_HANDLE) {
            SQR_LOG_ERROR(
                "THAW: vkCreateGraphicsPipelines failed (VkResult=%d, mod_id=%d, stages=%zu, libs=%zu, gpl=0x%x, cache=%p)",
                static_cast<int>(local_res), uses_module_identifier ? 1 : 0, stages.size(), prec.library_pipelines.size(),
                static_cast<unsigned>(prec.gpl_flags), static_cast<void*>(real_cache));
            return SQR_STATUS_ERR_VULKAN;
        }
        recreated_graphics.fetch_add(1, std::memory_order_relaxed);
        if (uses_module_identifier) recreated_mod_id.fetch_add(1, std::memory_order_relaxed);
        return SQR_STATUS_OK;
    };

    const unsigned hw_threads = std::thread::hardware_concurrency();
    size_t auto_workers = 1;
    if (hw_threads >= 3) {
        // Dynamically scale to detected hardware threads minus 1 (leaving 1 thread for Gamescope/DRM),
        // capped at 12 to avoid RADV VkPipelineCache mutex contention on high-core desktops.
        auto_workers = std::min<size_t>(12, static_cast<size_t>(hw_threads - 1));
    } else if (hw_threads == 2) {
        auto_workers = 2;
    }
    if (const char* env_threads = std::getenv("STEAM_QUICK_RESUME_PIPELINE_THREADS");
        env_threads && env_threads[0] != '\0') {
        unsigned long req = std::strtoul(env_threads, nullptr, 10);
        if (req >= 1 && req <= 32) {
            auto_workers = static_cast<size_t>(req);
        }
    }
    const size_t max_pipe_workers = auto_workers;
    auto run_pipeline_wave = [&](const std::vector<VkPipeline>& wave) -> sqr_ipc_status_t {
        if (wave.empty()) return SQR_STATUS_OK;
        if (wave.size() < 16 || max_pipe_workers <= 1) {
            for (VkPipeline pk : wave) {
                sqr_ipc_status_t st = recreate_one_pipeline(pk);
                if (st != SQR_STATUS_OK) return st;
            }
            return SQR_STATUS_OK;
        }
        std::atomic<size_t> next_idx{0};
        std::atomic<int> failed{0};
        const size_t nworkers = std::min(max_pipe_workers, wave.size());
        std::vector<std::thread> workers;
        workers.reserve(nworkers);
        for (size_t w = 0; w < nworkers; ++w) {
            workers.emplace_back([&]() {
                while (failed.load(std::memory_order_relaxed) == 0) {
                    const size_t idx = next_idx.fetch_add(1, std::memory_order_relaxed);
                    if (idx >= wave.size()) break;
                    if (recreate_one_pipeline(wave[idx]) != SQR_STATUS_OK) {
                        failed.store(1, std::memory_order_relaxed);
                        break;
                    }
                }
            });
        }
        for (auto& t : workers) {
            t.join();
        }
        return (failed.load(std::memory_order_relaxed) == 0) ? SQR_STATUS_OK : SQR_STATUS_ERR_VULKAN;
    };

    if (run_pipeline_wave(wave1_pipes) != SQR_STATUS_OK) {
        return SQR_STATUS_ERR_VULKAN;
    }
    if (run_pipeline_wave(wave2_pipes) != SQR_STATUS_OK) {
        return SQR_STATUS_ERR_VULKAN;
    }

    // Release temporary pipeline cache CPU snapshots now that Step 15 succeeded
    for (auto& [_, pcrec] : dev.pipeline_caches) {
        pcrec.cache_data.clear();
        pcrec.cache_data.shrink_to_fit();
    }
    const double step15_ms =
        std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t_step15_start).count();
    SQR_LOG_INFO("THAW: step 15 complete (%zu graphics, %zu compute, %zu via module_identifier, threads=%zu/%u) in %.1f ms",
                 recreated_graphics.load(), recreated_compute.load(), recreated_mod_id.load(),
                 max_pipe_workers, hw_threads, step15_ms);

    SQR_LOG_INFO("THAW: restore_device step 16-18 (dpools=%zu dsets=%zu utmpl=%zu pdata=%zu cpools=%zu cbufs=%zu fences=%zu sems=%zu qpools=%zu events=%zu)...",
                 dev.descriptor_pools.size(), dev.descriptor_sets.size(),
                 dev.descriptor_update_templates.size(), dev.private_data_slots.size(),
                 dev.command_pools.size(), dev.command_buffers.size(),
                 dev.fences.size(), dev.semaphores.size(),
                 dev.query_pools.size(), dev.events.size());
    // 16. Recreate VkDescriptorPools, VkDescriptorUpdateTemplates, VkPrivateDataSlots, & VkDescriptorSets + replay writes
    for (auto& [_, dprec] : dev.descriptor_pools) {
        VkDescriptorPoolCreateInfo dpci{};
        dpci.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO;
        dpci.flags = dprec.flags;
        dpci.maxSets = dprec.max_sets;
        dpci.poolSizeCount = static_cast<uint32_t>(dprec.pool_sizes.size());
        dpci.pPoolSizes = dprec.pool_sizes.empty() ? nullptr : dprec.pool_sizes.data();

        VkMutableDescriptorTypeCreateInfoEXT mt_info{};
        std::vector<VkMutableDescriptorTypeListEXT> mt_lists;
        VkDescriptorPoolInlineUniformBlockCreateInfo iub_info{};
        void** dp_tail = const_cast<void**>(&dpci.pNext);
        if (!dprec.mutable_type_lists.empty()) {
            mt_lists.resize(dprec.mutable_type_lists.size());
            for (size_t m = 0; m < dprec.mutable_type_lists.size(); ++m) {
                mt_lists[m].descriptorTypeCount = static_cast<uint32_t>(dprec.mutable_type_lists[m].size());
                mt_lists[m].pDescriptorTypes =
                    dprec.mutable_type_lists[m].empty() ? nullptr : dprec.mutable_type_lists[m].data();
            }
            mt_info.sType = VK_STRUCTURE_TYPE_MUTABLE_DESCRIPTOR_TYPE_CREATE_INFO_EXT;
            mt_info.mutableDescriptorTypeListCount = static_cast<uint32_t>(mt_lists.size());
            mt_info.pMutableDescriptorTypeLists = mt_lists.data();
            *dp_tail = &mt_info;
            dp_tail = const_cast<void**>(&mt_info.pNext);
        }
        if (dprec.has_inline_ub_info) {
            iub_info.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_INLINE_UNIFORM_BLOCK_CREATE_INFO;
            iub_info.maxInlineUniformBlockBindings = dprec.max_inline_ub_bindings;
            *dp_tail = &iub_info;
            dp_tail = const_cast<void**>(&iub_info.pNext);
        }

        res = dev.dispatch.CreateDescriptorPool(new_dev, &dpci, nullptr, &dprec.real_handle);
        if (res != VK_SUCCESS) {
            SQR_LOG_ERROR("THAW: vkCreateDescriptorPool failed (VkResult=%d)", static_cast<int>(res));
            return SQR_STATUS_ERR_VULKAN;
        }
    }

    if (dev.dispatch.CreateDescriptorUpdateTemplate) {
        for (auto& [_, trec] : dev.descriptor_update_templates) {
            VkDescriptorUpdateTemplateCreateInfo tci = trec.create_info;
            tci.pNext = nullptr;
            tci.descriptorUpdateEntryCount = static_cast<uint32_t>(trec.entries.size());
            tci.pDescriptorUpdateEntries = trec.entries.empty() ? nullptr : trec.entries.data();
            tci.descriptorSetLayout = translate_handle(dev.descriptor_set_layouts, trec.create_info.descriptorSetLayout);
            tci.pipelineLayout = translate_handle(dev.pipeline_layouts, trec.create_info.pipelineLayout);
            res = dev.dispatch.CreateDescriptorUpdateTemplate(new_dev, &tci, nullptr, &trec.real_handle);
            if (res != VK_SUCCESS) {
                SQR_LOG_ERROR("THAW: vkCreateDescriptorUpdateTemplate failed (VkResult=%d)", static_cast<int>(res));
                return SQR_STATUS_ERR_VULKAN;
            }
        }
    }

    if (dev.dispatch.CreatePrivateDataSlot) {
        for (auto& [_, srec] : dev.private_data_slots) {
            VkPrivateDataSlotCreateInfo sci{};
            sci.sType = VK_STRUCTURE_TYPE_PRIVATE_DATA_SLOT_CREATE_INFO;
            sci.flags = srec.flags;
            res = dev.dispatch.CreatePrivateDataSlot(new_dev, &sci, nullptr, &srec.real_handle);
            if (res != VK_SUCCESS) {
                SQR_LOG_ERROR("THAW: vkCreatePrivateDataSlot failed (VkResult=%d)", static_cast<int>(res));
                return SQR_STATUS_ERR_VULKAN;
            }
        }
    }

    for (auto& [_, dsrec] : dev.descriptor_sets) {
        VkDescriptorSetLayout real_layout = translate_handle(dev.descriptor_set_layouts, dsrec.layout);
        VkDescriptorSetAllocateInfo dsai{};
        dsai.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO;
        dsai.descriptorPool = translate_handle(dev.descriptor_pools, dsrec.pool);
        dsai.descriptorSetCount = 1;
        dsai.pSetLayouts = &real_layout;
        VkDescriptorSetVariableDescriptorCountAllocateInfo vc_info{};
        uint32_t var_count = dsrec.variable_descriptor_count;
        if (dsrec.has_variable_count) {
            vc_info.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_VARIABLE_DESCRIPTOR_COUNT_ALLOCATE_INFO;
            vc_info.descriptorSetCount = 1;
            vc_info.pDescriptorCounts = &var_count;
            dsai.pNext = &vc_info;
        }
        res = dev.dispatch.AllocateDescriptorSets(new_dev, &dsai, &dsrec.real_handle);
        if (res != VK_SUCCESS) {
            SQR_LOG_ERROR("THAW: vkAllocateDescriptorSets failed (VkResult=%d)", static_cast<int>(res));
            return SQR_STATUS_ERR_VULKAN;
        }

        for (const auto& wrec : dsrec.writes) {
            VkWriteDescriptorSet w{};
            w.sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;
            w.dstSet = dsrec.real_handle;
            w.dstBinding = wrec.dst_binding;
            w.dstArrayElement = wrec.dst_array_element;
            w.descriptorType = wrec.descriptor_type;

            std::vector<VkDescriptorImageInfo> iis = wrec.image_infos;
            for (auto& ii : iis) {
                ii.sampler = translate_handle(dev.samplers, ii.sampler);
                ii.imageView = translate_handle(dev.image_views, ii.imageView);
            }
            std::vector<VkDescriptorBufferInfo> bis = wrec.buffer_infos;
            for (auto& bi : bis) {
                bi.buffer = translate_handle(dev.buffers, bi.buffer);
            }
            std::vector<VkBufferView> bvs(wrec.texel_buffer_views.size());
            for (size_t t = 0; t < wrec.texel_buffer_views.size(); ++t) {
                bvs[t] = translate_handle(dev.buffer_views, wrec.texel_buffer_views[t]);
            }
            VkWriteDescriptorSetInlineUniformBlock iub_w{};

            if (!iis.empty()) {
                w.descriptorCount = static_cast<uint32_t>(iis.size());
                w.pImageInfo = iis.data();
            } else if (!bis.empty()) {
                w.descriptorCount = static_cast<uint32_t>(bis.size());
                w.pBufferInfo = bis.data();
            } else if (!bvs.empty()) {
                w.descriptorCount = static_cast<uint32_t>(bvs.size());
                w.pTexelBufferView = bvs.data();
            } else if (!wrec.inline_uniform_data.empty()) {
                iub_w.sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET_INLINE_UNIFORM_BLOCK;
                iub_w.dataSize = static_cast<uint32_t>(wrec.inline_uniform_data.size());
                iub_w.pData = wrec.inline_uniform_data.data();
                w.descriptorCount = iub_w.dataSize;
                w.pNext = &iub_w;
            }
            if (w.descriptorCount > 0) {
                dev.dispatch.UpdateDescriptorSets(new_dev, 1, &w, 0, nullptr);
            }
        }
    }

    // 17. Recreate VkFences (preserving pre-freeze signaled state), VkSemaphores, VkQueryPools, & VkEvents
    // BEFORE replaying any recorded command buffers so every device handle is live first!
    uint32_t fences_signaled = 0;
    for (auto& [_, frec] : dev.fences) {
        VkFenceCreateInfo fci{};
        fci.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO;
        fci.flags = frec.signaled_at_freeze ? VK_FENCE_CREATE_SIGNALED_BIT : 0;
        if (frec.signaled_at_freeze) {
            ++fences_signaled;
        }
        res = dev.dispatch.CreateFence(new_dev, &fci, nullptr, &frec.real_handle);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
    }

    std::vector<VkSemaphore> binary_sems_to_resignal;
    uint32_t timeline_sems_restored = 0;
    for (auto& [_, srec] : dev.semaphores) {
        VkSemaphoreCreateInfo sci{};
        sci.sType = VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO;
        sci.flags = srec.create_flags;
        VkSemaphoreTypeCreateInfo stci{};
        if (srec.semaphore_type == VK_SEMAPHORE_TYPE_TIMELINE) {
            stci.sType = VK_STRUCTURE_TYPE_SEMAPHORE_TYPE_CREATE_INFO;
            stci.semaphoreType = VK_SEMAPHORE_TYPE_TIMELINE;
            stci.initialValue = srec.timeline_value;
            sci.pNext = &stci;
            ++timeline_sems_restored;
        }
        res = dev.dispatch.CreateSemaphore(new_dev, &sci, nullptr, &srec.real_handle);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
        if (srec.semaphore_type == VK_SEMAPHORE_TYPE_BINARY &&
            (srec.binary_signaled || srec.acquired_pending)) {
            binary_sems_to_resignal.push_back(srec.real_handle);
        }
    }

    // Re-signal any binary semaphores that were already signaled at FREEZE (e.g. acquired swapchain
    // image or cross-queue signal) so post-THAW QueueSubmit / QueuePresent never deadlocks waiting on them!
    uint32_t binary_resignaled = 0;
    if (!binary_sems_to_resignal.empty() && dev.dispatch.QueueSubmit) {
        VkQueue sig_q = VK_NULL_HANDLE;
        uint32_t sig_fam = 0;
        if (pick_transfer_queue(dev, sig_q, sig_fam) && sig_q != VK_NULL_HANDLE) {
            VkSubmitInfo sig_si{};
            sig_si.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO;
            sig_si.signalSemaphoreCount = static_cast<uint32_t>(binary_sems_to_resignal.size());
            sig_si.pSignalSemaphores = binary_sems_to_resignal.data();
            if (dev.dispatch.QueueSubmit(sig_q, 1, &sig_si, VK_NULL_HANDLE) == VK_SUCCESS) {
                binary_resignaled = static_cast<uint32_t>(binary_sems_to_resignal.size());
                for (auto& [_, srec] : dev.semaphores) {
                    if (srec.semaphore_type == VK_SEMAPHORE_TYPE_BINARY &&
                        (srec.binary_signaled || srec.acquired_pending)) {
                        srec.binary_signaled = true;
                        srec.acquired_pending = false;
                    }
                }
            }
        }
    }

    for (auto& [_, qprec] : dev.query_pools) {
        res = dev.dispatch.CreateQueryPool(new_dev, &qprec.create_info, nullptr, &qprec.real_handle);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
    }
    initialize_restored_query_pools(dev);
    dev.has_thawed_once = true;
    dev.last_thaw_time = std::chrono::steady_clock::now();
    dev.query_not_ready_since.clear();
    dev.has_unblocked_query_since_thaw = false;
    dev.query_unblock_log_budget.store(16, std::memory_order_relaxed);

    for (auto& [_, evrec] : dev.events) {
        res = dev.dispatch.CreateEvent(new_dev, &evrec.create_info, nullptr, &evrec.real_handle);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
        if (evrec.signaled_at_freeze && dev.dispatch.SetEvent) {
            dev.dispatch.SetEvent(new_dev, evrec.real_handle);
        }
    }

    // 18. Recreate VkCommandPools & VkCommandBuffers + safely replay static recorded command streams
    for (auto& [_, cprec] : dev.command_pools) {
        res = dev.dispatch.CreateCommandPool(new_dev, &cprec.create_info, nullptr, &cprec.real_handle);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
    }

    uint32_t cbs_replayed = 0;
    uint32_t cbs_replay_aborted = 0;
    for (auto& wcb : dev.command_buffers) {
        VkCommandBufferAllocateInfo cbai{};
        cbai.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO;
        cbai.commandPool = translate_handle(dev.command_pools, wcb->app_pool);
        cbai.level = wcb->level;
        cbai.commandBufferCount = 1;
        res = dev.dispatch.AllocateCommandBuffers(new_dev, &cbai, &wcb->real);
        if (res != VK_SUCCESS) return SQR_STATUS_ERR_VULKAN;
        if (wcb->real && *reinterpret_cast<uintptr_t*>(wcb->real) == ICD_LOADER_MAGIC) {
            *reinterpret_cast<void**>(wcb->real) = *reinterpret_cast<void**>(new_dev);
        }
        int rrc = replay_recorded_command_buffer(dev, *wcb);
        if (rrc > 0) {
            ++cbs_replayed;
        } else if (rrc < 0) {
            ++cbs_replay_aborted;
        }
    }

    SQR_LOG_INFO("THAW: Restored VkDevice %p (%llu bytes uploaded to VRAM, %zu pipelines, %zu cmdbufs [replayed=%u aborted=%u], %u/%zu fences signaled, %u timeline sems, %u binary sems re-signaled)",
                 static_cast<void*>(new_dev),
                 static_cast<unsigned long long>(uploaded_bytes),
                 dev.pipelines.size(),
                 dev.command_buffers.size(),
                 cbs_replayed,
                 cbs_replay_aborted,
                 fences_signaled,
                 dev.fences.size(),
                 timeline_sems_restored,
                 binary_resignaled);
    return SQR_STATUS_OK;
}

sqr_ipc_status_t VramEvictionController::abort_freeze(LayerRuntime& runtime) {
    SQR_LOG_WARN("ABORT_FREEZE requested from state=%u", static_cast<unsigned>(runtime.lifecycle_state()));
    runtime.set_freeze_requested(false);
    if (active_freeze_lock_.owns_lock()) {
        active_freeze_lock_.unlock();
    }
    runtime.set_lifecycle_state(SQR_STATE_RUNNING);
    return SQR_STATUS_OK;
}

} // namespace sqr
