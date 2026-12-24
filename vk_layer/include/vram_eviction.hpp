#pragma once

#include "ipc_protocol.h"
#include "layer_state.hpp"

#include <memory>
#include <shared_mutex>

namespace sqr {

void close_owned_surface_connections(void*& owned_xcb, void*& owned_xlib);
void* open_private_xcb_connection();
void reload_x11_window_remap();
uint32_t remap_x11_window_id(uint32_t old_win);
void complete_dropped_query_slots(
    DeviceData& dev,
    VkQueue real_queue,
    uint32_t queue_family_index,
    const std::vector<RecordedQueryUse>& dropped_queries);

class VramEvictionController {
public:
    static VramEvictionController& instance();

    sqr_ipc_status_t freeze(LayerRuntime& runtime);
    sqr_ipc_status_t thaw(LayerRuntime& runtime);
    sqr_ipc_status_t abort_freeze(LayerRuntime& runtime);

private:
    VramEvictionController() = default;

    struct StagingSlot {
        VkCommandBuffer cmd_buf = VK_NULL_HANDLE;
        VkFence fence = VK_NULL_HANDLE;
        VkBuffer staging_buf = VK_NULL_HANDLE;
        VkDeviceMemory staging_mem = VK_NULL_HANDLE;
        void* mapped_ptr = nullptr;
    };

    struct StagingContext {
        VkQueue queue = VK_NULL_HANDLE;
        uint32_t queue_family_index = 0;
        VkCommandPool cmd_pool = VK_NULL_HANDLE;
        StagingSlot slots[2]{};
        uint32_t slot_count = 0;
        VkDeviceSize staging_size = 0;
        bool is_host_coherent = false;
    };

    bool init_staging_context(
        DeviceData& dev, VkDeviceSize requested_size, StagingContext& ctx, bool prefer_cached = false);
    void destroy_staging_context(DeviceData& dev, StagingContext& ctx);

    // Freeze helpers
    sqr_ipc_status_t evict_device_memory(DeviceData& dev);
    sqr_ipc_status_t evict_host_visible_allocation(DeviceData& dev, MemoryAllocationRecord& rec);
    sqr_ipc_status_t evict_device_local_allocation(
        DeviceData& dev, StagingContext& staging, MemoryAllocationRecord& rec);
    void teardown_device_for_criu(DeviceData& dev);
    void teardown_instance_for_criu(InstanceData& inst);

    // Thaw helpers (Milestone 3)
    sqr_ipc_status_t restore_instance(
        InstanceData& inst,
        PFN_vkCreateInstance loader_create_instance,
        PFN_vkGetInstanceProcAddr loader_gipa);
    sqr_ipc_status_t restore_device(
        DeviceData& dev,
        PFN_vkGetDeviceProcAddr loader_gdpa);
    sqr_ipc_status_t upload_device_local_allocation(
        DeviceData& dev, StagingContext& staging, MemoryAllocationRecord& rec);
    void transition_restored_images(DeviceData& dev, StagingContext& staging);
    int replay_recorded_command_buffer(DeviceData& dev, WrappedCommandBuffer& wcb);

    std::unique_lock<std::shared_mutex> active_freeze_lock_;
};

} // namespace sqr
