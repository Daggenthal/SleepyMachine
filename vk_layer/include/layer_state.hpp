#pragma once

#include "handle_table.hpp"
#include "ipc_protocol.h"

#include <atomic>
#include <chrono>
#include <cstdint>
#include <memory>
#include <mutex>
#include <shared_mutex>
#include <string>
#include <sys/mman.h>
#include <unordered_map>
#include <vector>

namespace sqr {

// Standard Vulkan loader dispatch key stored in the first pointer word of dispatchable handles.
inline void* dispatch_key(const void* dispatchable_handle) {
    return *reinterpret_cast<void* const*>(dispatchable_handle);
}

struct InstanceDispatchTable {
    PFN_vkGetInstanceProcAddr GetInstanceProcAddr = nullptr;
    PFN_vkDestroyInstance DestroyInstance = nullptr;
    PFN_vkCreateDevice CreateDevice = nullptr;
    PFN_vkEnumeratePhysicalDevices EnumeratePhysicalDevices = nullptr;
    PFN_vkGetPhysicalDeviceProperties GetPhysicalDeviceProperties = nullptr;
    PFN_vkGetPhysicalDeviceFeatures GetPhysicalDeviceFeatures = nullptr;
    PFN_vkGetPhysicalDeviceFormatProperties GetPhysicalDeviceFormatProperties = nullptr;
    PFN_vkGetPhysicalDeviceMemoryProperties GetPhysicalDeviceMemoryProperties = nullptr;
    PFN_vkGetPhysicalDeviceQueueFamilyProperties GetPhysicalDeviceQueueFamilyProperties = nullptr;
    PFN_vkEnumerateDeviceExtensionProperties EnumerateDeviceExtensionProperties = nullptr;
    PFN_vkEnumerateDeviceLayerProperties EnumerateDeviceLayerProperties = nullptr;

    // WSI surface hooks
    PFN_vkCreateWaylandSurfaceKHR CreateWaylandSurfaceKHR = nullptr;
    PFN_vkCreateXcbSurfaceKHR CreateXcbSurfaceKHR = nullptr;
    PFN_vkCreateXlibSurfaceKHR CreateXlibSurfaceKHR = nullptr;
    PFN_vkDestroySurfaceKHR DestroySurfaceKHR = nullptr;
    PFN_vkGetPhysicalDeviceSurfaceSupportKHR GetPhysicalDeviceSurfaceSupportKHR = nullptr;
    PFN_vkGetPhysicalDeviceSurfaceCapabilitiesKHR GetPhysicalDeviceSurfaceCapabilitiesKHR = nullptr;
    PFN_vkGetPhysicalDeviceSurfaceFormatsKHR GetPhysicalDeviceSurfaceFormatsKHR = nullptr;
    PFN_vkGetPhysicalDeviceSurfacePresentModesKHR GetPhysicalDeviceSurfacePresentModesKHR = nullptr;

    // Debug utils (optional)
    PFN_vkCreateDebugUtilsMessengerEXT CreateDebugUtilsMessengerEXT = nullptr;
    PFN_vkDestroyDebugUtilsMessengerEXT DestroyDebugUtilsMessengerEXT = nullptr;
};

struct DeviceDispatchTable {
    PFN_vkGetDeviceProcAddr GetDeviceProcAddr = nullptr;
    PFN_vkDestroyDevice DestroyDevice = nullptr;
    PFN_vkDeviceWaitIdle DeviceWaitIdle = nullptr;
    PFN_vkGetDeviceQueue GetDeviceQueue = nullptr;
    PFN_vkGetDeviceQueue2 GetDeviceQueue2 = nullptr;
    PFN_vkAllocateMemory AllocateMemory = nullptr;
    PFN_vkFreeMemory FreeMemory = nullptr;
    PFN_vkMapMemory MapMemory = nullptr;
    PFN_vkMapMemory2KHR MapMemory2 = nullptr;
    PFN_vkUnmapMemory UnmapMemory = nullptr;
    PFN_vkUnmapMemory2KHR UnmapMemory2 = nullptr;
    PFN_vkFlushMappedMemoryRanges FlushMappedMemoryRanges = nullptr;
    PFN_vkInvalidateMappedMemoryRanges InvalidateMappedMemoryRanges = nullptr;
    PFN_vkQueueSubmit QueueSubmit = nullptr;
    PFN_vkQueueSubmit2 QueueSubmit2 = nullptr;
    PFN_vkQueueBindSparse QueueBindSparse = nullptr;
    PFN_vkQueueWaitIdle QueueWaitIdle = nullptr;

    // Resource lifecycle & binding
    PFN_vkCreateBuffer CreateBuffer = nullptr;
    PFN_vkDestroyBuffer DestroyBuffer = nullptr;
    PFN_vkGetBufferMemoryRequirements GetBufferMemoryRequirements = nullptr;
    PFN_vkBindBufferMemory BindBufferMemory = nullptr;
    PFN_vkBindBufferMemory2 BindBufferMemory2 = nullptr;
    PFN_vkCreateBufferView CreateBufferView = nullptr;
    PFN_vkDestroyBufferView DestroyBufferView = nullptr;
    PFN_vkCreateImage CreateImage = nullptr;
    PFN_vkDestroyImage DestroyImage = nullptr;
    PFN_vkGetImageMemoryRequirements GetImageMemoryRequirements = nullptr;
    PFN_vkGetImageSubresourceLayout GetImageSubresourceLayout = nullptr;
    PFN_vkBindImageMemory BindImageMemory = nullptr;
    PFN_vkBindImageMemory2 BindImageMemory2 = nullptr;
    PFN_vkCreateImageView CreateImageView = nullptr;
    PFN_vkDestroyImageView DestroyImageView = nullptr;
    PFN_vkCreateSampler CreateSampler = nullptr;
    PFN_vkDestroySampler DestroySampler = nullptr;
    PFN_vkCreateFramebuffer CreateFramebuffer = nullptr;
    PFN_vkDestroyFramebuffer DestroyFramebuffer = nullptr;
    PFN_vkCreateRenderPass CreateRenderPass = nullptr;
    PFN_vkCreateRenderPass2 CreateRenderPass2 = nullptr;
    PFN_vkDestroyRenderPass DestroyRenderPass = nullptr;
    PFN_vkCreateShaderModule CreateShaderModule = nullptr;
    PFN_vkDestroyShaderModule DestroyShaderModule = nullptr;
    PFN_vkCreatePipelineCache CreatePipelineCache = nullptr;
    PFN_vkDestroyPipelineCache DestroyPipelineCache = nullptr;
    PFN_vkGetPipelineCacheData GetPipelineCacheData = nullptr;
    PFN_vkCreatePipelineLayout CreatePipelineLayout = nullptr;
    PFN_vkDestroyPipelineLayout DestroyPipelineLayout = nullptr;
    PFN_vkCreateGraphicsPipelines CreateGraphicsPipelines = nullptr;
    PFN_vkCreateComputePipelines CreateComputePipelines = nullptr;
    PFN_vkDestroyPipeline DestroyPipeline = nullptr;
    PFN_vkCreateDescriptorSetLayout CreateDescriptorSetLayout = nullptr;
    PFN_vkDestroyDescriptorSetLayout DestroyDescriptorSetLayout = nullptr;
    PFN_vkCreateDescriptorUpdateTemplate CreateDescriptorUpdateTemplate = nullptr;
    PFN_vkDestroyDescriptorUpdateTemplate DestroyDescriptorUpdateTemplate = nullptr;
    PFN_vkUpdateDescriptorSetWithTemplate UpdateDescriptorSetWithTemplate = nullptr;
    PFN_vkCreatePrivateDataSlot CreatePrivateDataSlot = nullptr;
    PFN_vkDestroyPrivateDataSlot DestroyPrivateDataSlot = nullptr;
    PFN_vkSetPrivateData SetPrivateData = nullptr;
    PFN_vkGetPrivateData GetPrivateData = nullptr;
    PFN_vkCreateDescriptorPool CreateDescriptorPool = nullptr;
    PFN_vkDestroyDescriptorPool DestroyDescriptorPool = nullptr;
    PFN_vkAllocateDescriptorSets AllocateDescriptorSets = nullptr;
    PFN_vkFreeDescriptorSets FreeDescriptorSets = nullptr;
    PFN_vkUpdateDescriptorSets UpdateDescriptorSets = nullptr;

    // Command pools & command buffers
    PFN_vkCreateCommandPool CreateCommandPool = nullptr;
    PFN_vkDestroyCommandPool DestroyCommandPool = nullptr;
    PFN_vkResetCommandPool ResetCommandPool = nullptr;
    PFN_vkAllocateCommandBuffers AllocateCommandBuffers = nullptr;
    PFN_vkFreeCommandBuffers FreeCommandBuffers = nullptr;
    PFN_vkResetCommandBuffer ResetCommandBuffer = nullptr;
    PFN_vkBeginCommandBuffer BeginCommandBuffer = nullptr;
    PFN_vkEndCommandBuffer EndCommandBuffer = nullptr;
    PFN_vkCmdBeginRenderPass CmdBeginRenderPass = nullptr;
    PFN_vkCmdEndRenderPass CmdEndRenderPass = nullptr;
    PFN_vkCmdBindPipeline CmdBindPipeline = nullptr;
    PFN_vkCmdBindDescriptorSets CmdBindDescriptorSets = nullptr;
    PFN_vkCmdSetViewport CmdSetViewport = nullptr;
    PFN_vkCmdSetScissor CmdSetScissor = nullptr;
    PFN_vkCmdDraw CmdDraw = nullptr;
    PFN_vkCmdPipelineBarrier CmdPipelineBarrier = nullptr;
    PFN_vkCmdCopyBuffer CmdCopyBuffer = nullptr;
    PFN_vkCmdCopyBufferToImage CmdCopyBufferToImage = nullptr;
    PFN_vkCmdBeginDebugUtilsLabelEXT CmdBeginDebugUtilsLabelEXT = nullptr;
    PFN_vkCmdEndDebugUtilsLabelEXT CmdEndDebugUtilsLabelEXT = nullptr;
    PFN_vkSetDebugUtilsObjectNameEXT SetDebugUtilsObjectNameEXT = nullptr;

    // Synchronization
    PFN_vkCreateFence CreateFence = nullptr;
    PFN_vkDestroyFence DestroyFence = nullptr;
    PFN_vkResetFences ResetFences = nullptr;
    PFN_vkWaitForFences WaitForFences = nullptr;
    PFN_vkGetFenceStatus GetFenceStatus = nullptr;
    PFN_vkCreateSemaphore CreateSemaphore = nullptr;
    PFN_vkDestroySemaphore DestroySemaphore = nullptr;
    PFN_vkCreateQueryPool CreateQueryPool = nullptr;
    PFN_vkDestroyQueryPool DestroyQueryPool = nullptr;
    PFN_vkGetQueryPoolResults GetQueryPoolResults = nullptr;
    PFN_vkCmdResetQueryPool CmdResetQueryPool = nullptr;
    PFN_vkCmdWriteTimestamp CmdWriteTimestamp = nullptr;
    PFN_vkCmdWriteTimestamp2 CmdWriteTimestamp2 = nullptr;
    PFN_vkCmdBeginQuery CmdBeginQuery = nullptr;
    PFN_vkCmdEndQuery CmdEndQuery = nullptr;
    PFN_vkCreateEvent CreateEvent = nullptr;
    PFN_vkDestroyEvent DestroyEvent = nullptr;
    PFN_vkGetEventStatus GetEventStatus = nullptr;
    PFN_vkSetEvent SetEvent = nullptr;

    // KHR Swapchain
    PFN_vkCreateSwapchainKHR CreateSwapchainKHR = nullptr;
    PFN_vkDestroySwapchainKHR DestroySwapchainKHR = nullptr;
    PFN_vkGetSwapchainImagesKHR GetSwapchainImagesKHR = nullptr;
    PFN_vkAcquireNextImageKHR AcquireNextImageKHR = nullptr;
    PFN_vkQueuePresentKHR QueuePresentKHR = nullptr;
};

enum class SurfacePlatform : uint32_t {
    Unknown = 0,
    Wayland = 1,
    Xcb     = 2,
    Xlib    = 3,
};

struct SurfaceRecord {
    VkSurfaceKHR app_handle = VK_NULL_HANDLE;
    VkSurfaceKHR real_handle = VK_NULL_HANDLE;
    SurfacePlatform platform = SurfacePlatform::Unknown;
    void* wayland_display = nullptr;
    void* wayland_surface = nullptr;
    void* xcb_connection = nullptr;
    uint32_t xcb_window = 0;
    void* xlib_dpy = nullptr;
    unsigned long xlib_window = 0;
    // Private X11/XCB connection opened by THAW so vkCreateSwapchainKHR & WSI layers
    // never contend with Wine's/app's shared Display* (LockDisplay / XlibOwnsEventQueue).
    void* owned_xcb_connection = nullptr;
    void* owned_xlib_display = nullptr;
};

struct InstanceCreateSnapshot {
    std::string app_name;
    uint32_t app_version = 0;
    std::string engine_name;
    uint32_t engine_version = 0;
    uint32_t api_version = VK_API_VERSION_1_0;
    std::vector<std::string> enabled_extensions;
    std::vector<std::string> enabled_layers;
};

struct InstanceData {
    VkInstance app_instance = VK_NULL_HANDLE;
    VkInstance real_instance = VK_NULL_HANDLE;
    PFN_vkSetInstanceLoaderData set_instance_loader_data = nullptr;
    InstanceDispatchTable dispatch{};
    InstanceCreateSnapshot create_snapshot{};

    std::mutex state_mutex;
    std::unordered_map<VkPhysicalDevice, PhysicalDeviceRecord> physical_devices;
    std::unordered_map<VkSurfaceKHR, SurfaceRecord> surfaces;
    std::mutex fn_cache_mutex;
    std::unordered_map<std::string, PFN_vkVoidFunction> ext_fn_cache;
    bool torn_down_for_freeze = false;
    bool recreated_via_loader = false;
};

// Uninitialized byte buffer for fast multi-GiB VRAM eviction without wasted zero-fill page faults.
class RawByteBuffer {
public:
    RawByteBuffer() = default;
    RawByteBuffer(RawByteBuffer&&) noexcept = default;
    RawByteBuffer& operator=(RawByteBuffer&&) noexcept = default;
    RawByteBuffer(const RawByteBuffer&) = delete;
    RawByteBuffer& operator=(const RawByteBuffer&) = delete;

    void resize(size_t new_size) {
        if (new_size == 0) {
            clear();
            return;
        }
        if (new_size > capacity_) {
            data_ = std::make_unique_for_overwrite<uint8_t[]>(new_size);
            capacity_ = new_size;
#ifdef MADV_HUGEPAGE
            if (new_size >= (2ull * 1024ull * 1024ull)) {
                constexpr uintptr_t kPageMask = ~static_cast<uintptr_t>(4095u);
                uintptr_t start = (reinterpret_cast<uintptr_t>(data_.get()) + 4095u) & kPageMask;
                uintptr_t end = (reinterpret_cast<uintptr_t>(data_.get()) + new_size) & kPageMask;
                if (end > start) {
                    madvise(reinterpret_cast<void*>(start), static_cast<size_t>(end - start), MADV_HUGEPAGE);
                }
            }
#endif
        }
        size_ = new_size;
    }

    void clear() noexcept { size_ = 0; }

    void shrink_to_fit() noexcept {
        if (size_ == 0) {
            data_.reset();
            capacity_ = 0;
        }
    }

    uint8_t* data() noexcept { return data_.get(); }
    const uint8_t* data() const noexcept { return data_.get(); }
    size_t size() const noexcept { return size_; }
    bool empty() const noexcept { return size_ == 0; }

private:
    std::unique_ptr<uint8_t[]> data_;
    size_t size_ = 0;
    size_t capacity_ = 0;
};

struct MemoryAllocationRecord {
    VkDeviceMemory app_handle = VK_NULL_HANDLE;
    VkDeviceMemory real_handle = VK_NULL_HANDLE;
    VkDeviceSize size = 0;
    uint32_t memory_type_index = 0;
    VkMemoryPropertyFlags property_flags = 0;
    VkMemoryAllocateFlags allocate_flags = 0;
    uint64_t opaque_capture_address = 0;
    VkImage dedicated_image = VK_NULL_HANDLE;
    VkBuffer dedicated_buffer = VK_NULL_HANDLE;
    bool is_device_local = false;
    bool is_host_visible = false;
    bool is_host_coherent = false;

    // Shadow host-RAM buffer for vkMapMemory while frozen (or fallback if DRM aliasing fails),
    // and zero-copy direct DRM VMA alias after THAW so cached app pointers stay at the exact
    // same virtual address with full native hardware performance.
    bool is_mapped = false;
    void* real_mapped_ptr = nullptr;
    void* placed_address = nullptr;
    VkMemoryMapFlags map_flags = 0;
    void* direct_alias_ptr = nullptr;
    size_t direct_alias_len = 0;
    void* shadow_ptr = nullptr;
    bool shadow_is_mmap = false;
    size_t shadow_mmap_len = 0;
    VkDeviceSize mapped_offset = 0;
    VkDeviceSize mapped_size = 0;

    // Host RAM backup populated during FREEZE and uploaded during THAW (uninitialized allocation)
    RawByteBuffer host_backup;
    bool evicted = false;
};

struct SwapchainRecord {
    VkSwapchainKHR app_handle = VK_NULL_HANDLE;
    VkSwapchainKHR real_handle = VK_NULL_HANDLE;
    VkSwapchainCreateInfoKHR create_info{};
    std::vector<uint32_t> queue_family_indices;
    std::vector<VkFormat> view_formats;
    std::vector<VkPresentModeKHR> present_modes;
    std::vector<VkImage> app_images;
    bool frame_acquired_in_flight = false;
    VkSemaphore last_acquire_semaphore = VK_NULL_HANDLE;
    bool trigger_out_of_date_once = false;
    bool thawed_swapchain = false;
};

struct DeviceCreateSnapshot {
    std::vector<std::string> enabled_extensions;
    std::vector<uint32_t> queue_family_indices;
    std::vector<std::vector<float>> queue_priorities;
    bool has_enabled_features = false;
    VkPhysicalDeviceFeatures enabled_features{};

    // Vulkan 1.1/1.2/1.3 & DXVK/VKD3D-Proton pNext feature structs preserved across THAW
    bool has_features2 = false;
    VkPhysicalDeviceFeatures2 features2{};
    bool has_vk11_features = false;
    VkPhysicalDeviceVulkan11Features vk11_features{};
    bool has_vk12_features = false;
    VkPhysicalDeviceVulkan12Features vk12_features{};
    bool has_vk13_features = false;
    VkPhysicalDeviceVulkan13Features vk13_features{};
    bool has_dynamic_rendering = false;
    VkPhysicalDeviceDynamicRenderingFeatures dynamic_rendering{};
    bool has_sync2 = false;
    VkPhysicalDeviceSynchronization2Features sync2{};
    bool has_timeline_sem = false;
    VkPhysicalDeviceTimelineSemaphoreFeatures timeline_sem{};
    bool has_bda = false;
    VkPhysicalDeviceBufferDeviceAddressFeatures bda{};

    // Generic POD pNext feature/config structs captured via vk.xml-generated size table
    std::vector<std::vector<uint8_t>> pnext_blobs;
};

struct DeviceData {
    WrappedDevice* wrapped_device = nullptr; // owned by DeviceData lifecycle until vkDestroyDevice
    VkDevice real_device = VK_NULL_HANDLE;
    VkPhysicalDevice app_phys_device = VK_NULL_HANDLE;
    std::shared_ptr<InstanceData> instance_data;
    PFN_vkSetDeviceLoaderData set_device_loader_data = nullptr;
    DeviceDispatchTable dispatch{};
    VkPhysicalDeviceMemoryProperties memory_properties{};
    std::vector<VkQueueFamilyProperties> queue_family_props;
    DeviceCreateSnapshot create_snapshot{};

    // GPU VA & descriptor-buffer capture/replay state (preserves exact 64-bit GPU VAs across THAW)
    bool bda_capture_replay_enabled = false;
    bool desc_buf_capture_replay_enabled = false;
    size_t buf_capture_data_size = 0;
    size_t img_capture_data_size = 0;
    size_t img_view_capture_data_size = 0;
    size_t sampler_capture_data_size = 0;

    std::mutex state_mutex;
    std::unordered_map<VkDeviceMemory, MemoryAllocationRecord> allocations;
    std::vector<std::unique_ptr<WrappedQueue>> queues;
    std::unordered_map<VkSwapchainKHR, SwapchainRecord> swapchains;

    std::unordered_map<VkCommandPool, CommandPoolRecord> command_pools;
    std::vector<std::unique_ptr<WrappedCommandBuffer>> command_buffers;
    std::unordered_map<VkDescriptorPool, DescriptorPoolRecord> descriptor_pools;
    std::unordered_map<VkDescriptorSet, DescriptorSetRecord> descriptor_sets;
    std::unordered_map<VkDescriptorSetLayout, DescriptorSetLayoutRecord> descriptor_set_layouts;
    std::unordered_map<VkDescriptorUpdateTemplate, DescriptorUpdateTemplateRecord> descriptor_update_templates;
    std::unordered_map<VkPrivateDataSlot, PrivateDataSlotRecord> private_data_slots;
    std::unordered_map<VkPipeline, PipelineRecord> pipelines;
    std::unordered_map<VkPipelineLayout, PipelineLayoutRecord> pipeline_layouts;
    std::unordered_map<VkPipelineCache, PipelineCacheRecord> pipeline_caches;
    std::unordered_map<VkShaderModule, ShaderModuleRecord> shader_modules;
    // Weak-ptr deduplication table for SPIR-V blobs shared across thousands of UE5/VKD3D pipelines
    std::unordered_map<uint64_t, std::weak_ptr<const std::vector<uint32_t>>> spirv_dedup_cache;
    std::unordered_map<VkRenderPass, RenderPassRecord> render_passes;
    std::unordered_map<VkFramebuffer, FramebufferRecord> framebuffers;
    std::unordered_map<VkImageView, ImageViewRecord> image_views;
    std::unordered_map<VkImage, ImageRecord> images;
    std::unordered_map<VkBuffer, BufferRecord> buffers;
    std::unordered_map<VkBufferView, BufferViewRecord> buffer_views;
    std::unordered_map<VkSampler, SamplerRecord> samplers;
    std::unordered_map<VkFence, FenceRecord> fences;
    std::unordered_map<VkSemaphore, SemaphoreRecord> semaphores;
    std::unordered_map<VkQueryPool, QueryPoolRecord> query_pools;
    std::unordered_map<VkEvent, EventRecord> events;

    std::mutex fn_cache_mutex;
    std::unordered_map<std::string, PFN_vkVoidFunction> ext_fn_cache;

    // Owned copy of the Vulkan Loader's device dispatch table (VkLayerDispatchTable)
    // snapshotted before FREEZE teardown so loader trampolines remain 100% valid
    // even if terminator_DestroyDevice / terminator_DestroyInstance frees loader_device.
    alignas(16) uint8_t preserved_loader_dispatch[8192]{};
    bool has_preserved_loader_dispatch = false;

    bool torn_down_for_freeze = false;

    // Post-THAW torn-frame protection: if a submit contains any stale pre-freeze command buffer
    // (discard_until_reset), drop the entire torn batch and remaining graphics/compute submits
    // (preserving all wait/signal semaphores & fences) until the torn frame ends at vkQueuePresentKHR.
    bool dropping_torn_frame = false;
    uint32_t torn_frame_submits_dropped = 0;
    bool has_thawed_once = false;
    std::chrono::steady_clock::time_point last_thaw_time{};
    bool has_unblocked_query_since_thaw = false;
    std::chrono::steady_clock::time_point last_query_unblock_time{};
    std::unordered_map<uint64_t, std::chrono::steady_clock::time_point> query_not_ready_since;
    std::atomic<int32_t> query_unblock_log_budget{16};
    std::atomic<uint32_t> wait_present_err_log_budget{4};
};

struct LiveTelemetry {
    std::atomic<uint64_t> submits{0};
    std::atomic<uint64_t> acquires{0};
    std::atomic<uint64_t> presents_ok{0};
    std::atomic<uint64_t> presents_ood{0};
    std::atomic<uint64_t> wait_sems{0};
    std::atomic<uint64_t> wait_fences{0};

    std::atomic<uint32_t> active_wait_sems{0};
    std::atomic<uint32_t> active_wait_fences{0};
    std::atomic<uint32_t> active_acquires{0};
    std::atomic<uint32_t> active_wait_presents{0};

    std::atomic<int32_t> last_present_res{0};
    std::atomic<int32_t> last_acquire_res{0};
    std::atomic<int32_t> last_submit_res{0};
    std::atomic<int32_t> last_wait_sem_res{0};
    std::atomic<int32_t> last_wait_fence_res{0};

    std::atomic<uint32_t> post_thaw_trace_budget{0};
    std::atomic<uint32_t> post_thaw_wait_sem_trace_budget{0};
    std::atomic<uint64_t> present_epoch{0};
};

class IpcServer;

class LayerRuntime {
public:
    static LayerRuntime& instance();

    void register_instance(void* key, std::shared_ptr<InstanceData> data);
    void unregister_instance(void* key);
    std::shared_ptr<InstanceData> find_instance(void* key);
    std::vector<std::shared_ptr<InstanceData>> snapshot_all_instances();

    void register_physical_device(VkPhysicalDevice app_phys, std::shared_ptr<InstanceData> inst);
    std::shared_ptr<InstanceData> find_instance_by_phys(VkPhysicalDevice app_phys);
    VkPhysicalDevice translate_physical_device(VkPhysicalDevice app_phys);

    void register_device(WrappedDevice* wrapped, std::shared_ptr<DeviceData> data);
    void unregister_device(WrappedDevice* wrapped);
    std::vector<std::shared_ptr<DeviceData>> snapshot_all_devices();

    std::shared_mutex& freeze_gate() { return freeze_gate_; }

    bool is_freeze_requested() const {
        return freeze_requested_.load(std::memory_order_acquire);
    }
    void set_freeze_requested(bool requested) {
        freeze_requested_.store(requested, std::memory_order_release);
    }
    uint64_t thaw_generation() const {
        return thaw_generation_.load(std::memory_order_acquire);
    }
    void bump_thaw_generation(uint32_t trace_budget) {
        thaw_generation_.fetch_add(1, std::memory_order_acq_rel);
        telemetry_.post_thaw_trace_budget.store(trace_budget, std::memory_order_release);
        telemetry_.post_thaw_wait_sem_trace_budget.store(trace_budget > 0 ? 4u : 0u, std::memory_order_release);
    }
    bool consume_post_thaw_trace() {
        uint32_t cur = telemetry_.post_thaw_trace_budget.load(std::memory_order_relaxed);
        while (cur > 0) {
            if (telemetry_.post_thaw_trace_budget.compare_exchange_weak(
                    cur, cur - 1, std::memory_order_acq_rel, std::memory_order_relaxed)) {
                return true;
            }
        }
        return false;
    }
    bool consume_post_thaw_wait_sem_trace() {
        uint32_t cur = telemetry_.post_thaw_wait_sem_trace_budget.load(std::memory_order_relaxed);
        while (cur > 0) {
            if (telemetry_.post_thaw_wait_sem_trace_budget.compare_exchange_weak(
                    cur, cur - 1, std::memory_order_acq_rel, std::memory_order_relaxed)) {
                return true;
            }
        }
        return false;
    }
    LiveTelemetry& telemetry() { return telemetry_; }

    sqr_layer_lifecycle_state_t lifecycle_state() const {
        return static_cast<sqr_layer_lifecycle_state_t>(lifecycle_state_.load(std::memory_order_acquire));
    }
    void set_lifecycle_state(sqr_layer_lifecycle_state_t state) {
        lifecycle_state_.store(static_cast<uint32_t>(state), std::memory_order_release);
    }

    void increment_present_count() {
        present_count_.fetch_add(1, std::memory_order_relaxed);
    }
    uint64_t present_count() const {
        return present_count_.load(std::memory_order_relaxed);
    }

    void ensure_ipc_started();
    void stop_ipc_if_no_instances();

    sqr_ipc_status_payload_t build_status_payload();

    static uint32_t count_open_drm_render_fds();
    static uint32_t count_drm_render_vmas();

    // Populate dispatch tables from a live VkInstance / VkDevice GIPA/GDPA
    static void populate_instance_dispatch(
        InstanceDispatchTable& dt,
        PFN_vkGetInstanceProcAddr gipa,
        VkInstance real_inst);
    static void populate_device_dispatch(
        DeviceDispatchTable& dt,
        PFN_vkGetDeviceProcAddr gdpa,
        VkDevice real_dev);

private:
    LayerRuntime();
    ~LayerRuntime();

    LayerRuntime(const LayerRuntime&) = delete;
    LayerRuntime& operator=(const LayerRuntime&) = delete;

    std::mutex registry_mutex_;
    std::unordered_map<void*, std::shared_ptr<InstanceData>> instances_;
    std::unordered_map<VkPhysicalDevice, std::shared_ptr<InstanceData>> phys_to_instance_;
    std::unordered_map<WrappedDevice*, std::shared_ptr<DeviceData>> devices_;

    std::shared_mutex freeze_gate_;
    std::atomic<bool> freeze_requested_{false};
    std::atomic<uint64_t> thaw_generation_{0};
    std::atomic<uint32_t> lifecycle_state_{SQR_STATE_RUNNING};
    std::atomic<uint64_t> present_count_{0};
    LiveTelemetry telemetry_{};

    std::mutex ipc_mutex_;
    std::unique_ptr<IpcServer> ipc_server_;
};

// Unwrap helpers for our wrapped dispatchable handles
inline WrappedDevice* unwrap_dev(VkDevice h) {
    return reinterpret_cast<WrappedDevice*>(h);
}
inline WrappedQueue* unwrap_queue(VkQueue h) {
    return reinterpret_cast<WrappedQueue*>(h);
}
inline WrappedCommandBuffer* unwrap_cmd(VkCommandBuffer h) {
    return reinterpret_cast<WrappedCommandBuffer*>(h);
}

// Dynamic downstream PFN lookup caches for auto-generated Vulkan 1.0-1.3 wrappers
template <typename PfnT>
inline PfnT resolve_instance_fn(InstanceData& inst, const char* name) {
    {
        std::lock_guard<std::mutex> lock(inst.fn_cache_mutex);
        auto it = inst.ext_fn_cache.find(name);
        if (it != inst.ext_fn_cache.end()) {
            return reinterpret_cast<PfnT>(it->second);
        }
    }
    PFN_vkVoidFunction fn =
        inst.dispatch.GetInstanceProcAddr ? inst.dispatch.GetInstanceProcAddr(inst.real_instance, name) : nullptr;
    {
        std::lock_guard<std::mutex> lock(inst.fn_cache_mutex);
        inst.ext_fn_cache[name] = fn;
    }
    return reinterpret_cast<PfnT>(fn);
}

template <typename PfnT>
inline PfnT resolve_device_fn(DeviceData& dev, const char* name) {
    {
        std::lock_guard<std::mutex> lock(dev.fn_cache_mutex);
        auto it = dev.ext_fn_cache.find(name);
        if (it != dev.ext_fn_cache.end()) {
            return reinterpret_cast<PfnT>(it->second);
        }
    }
    PFN_vkVoidFunction fn =
        dev.dispatch.GetDeviceProcAddr ? dev.dispatch.GetDeviceProcAddr(dev.real_device, name) : nullptr;
    {
        std::lock_guard<std::mutex> lock(dev.fn_cache_mutex);
        dev.ext_fn_cache[name] = fn;
    }
    return reinterpret_cast<PfnT>(fn);
}

// Sync fallback shadow-mapped allocations and manage zero-copy direct DRM VMA aliases
void sync_shadow_mappings_to_gpu(DeviceData& dev);
void sync_gpu_to_shadow_mappings(DeviceData& dev);
void unmap_direct_alias(MemoryAllocationRecord& rec);

// ---------------------------------------------------------------------------
// Instance & PhysicalDevice Hooks
// ---------------------------------------------------------------------------
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateInstance(
    const VkInstanceCreateInfo* pCreateInfo, const VkAllocationCallbacks* pAllocator, VkInstance* pInstance);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyInstance(
    VkInstance instance, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkEnumeratePhysicalDevices(
    VkInstance instance, uint32_t* pPhysicalDeviceCount, VkPhysicalDevice* pPhysicalDevices);
VKAPI_ATTR void VKAPI_CALL hook_vkGetPhysicalDeviceProperties(
    VkPhysicalDevice physicalDevice, VkPhysicalDeviceProperties* pProperties);
VKAPI_ATTR void VKAPI_CALL hook_vkGetPhysicalDeviceFeatures(
    VkPhysicalDevice physicalDevice, VkPhysicalDeviceFeatures* pFeatures);
VKAPI_ATTR void VKAPI_CALL hook_vkGetPhysicalDeviceFormatProperties(
    VkPhysicalDevice physicalDevice, VkFormat format, VkFormatProperties* pFormatProperties);
VKAPI_ATTR void VKAPI_CALL hook_vkGetPhysicalDeviceMemoryProperties(
    VkPhysicalDevice physicalDevice, VkPhysicalDeviceMemoryProperties* pMemoryProperties);
VKAPI_ATTR void VKAPI_CALL hook_vkGetPhysicalDeviceQueueFamilyProperties(
    VkPhysicalDevice physicalDevice, uint32_t* pQueueFamilyPropertyCount, VkQueueFamilyProperties* pQueueFamilyProperties);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkEnumerateDeviceExtensionProperties(
    VkPhysicalDevice physicalDevice, const char* pLayerName, uint32_t* pPropertyCount, VkExtensionProperties* pProperties);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkEnumerateDeviceLayerProperties(
    VkPhysicalDevice physicalDevice, uint32_t* pPropertyCount, VkLayerProperties* pProperties);

// WSI Surface Hooks
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateWaylandSurfaceKHR(
    VkInstance instance, const VkWaylandSurfaceCreateInfoKHR* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkSurfaceKHR* pSurface);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateXcbSurfaceKHR(
    VkInstance instance, const VkXcbSurfaceCreateInfoKHR* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkSurfaceKHR* pSurface);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateXlibSurfaceKHR(
    VkInstance instance, const VkXlibSurfaceCreateInfoKHR* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkSurfaceKHR* pSurface);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroySurfaceKHR(
    VkInstance instance, VkSurfaceKHR surface, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetPhysicalDeviceSurfaceSupportKHR(
    VkPhysicalDevice physicalDevice, uint32_t queueFamilyIndex, VkSurfaceKHR surface, VkBool32* pSupported);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetPhysicalDeviceSurfaceCapabilitiesKHR(
    VkPhysicalDevice physicalDevice, VkSurfaceKHR surface, VkSurfaceCapabilitiesKHR* pSurfaceCapabilities);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetPhysicalDeviceSurfaceFormatsKHR(
    VkPhysicalDevice physicalDevice, VkSurfaceKHR surface, uint32_t* pSurfaceFormatCount, VkSurfaceFormatKHR* pSurfaceFormats);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetPhysicalDeviceSurfacePresentModesKHR(
    VkPhysicalDevice physicalDevice, VkSurfaceKHR surface, uint32_t* pPresentModeCount, VkPresentModeKHR* pPresentModes);

// Device & Queue Hooks
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateDevice(
    VkPhysicalDevice physicalDevice, const VkDeviceCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkDevice* pDevice);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyDevice(
    VkDevice device, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkDeviceWaitIdle(VkDevice device);
VKAPI_ATTR void VKAPI_CALL hook_vkGetDeviceQueue(
    VkDevice device, uint32_t queueFamilyIndex, uint32_t queueIndex, VkQueue* pQueue);
VKAPI_ATTR void VKAPI_CALL hook_vkGetDeviceQueue2(
    VkDevice device, const VkDeviceQueueInfo2* pQueueInfo, VkQueue* pQueue);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkQueueWaitIdle(VkQueue queue);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkQueueSubmit(
    VkQueue queue, uint32_t submitCount, const VkSubmitInfo* pSubmits, VkFence fence);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkQueueSubmit2(
    VkQueue queue, uint32_t submitCount, const VkSubmitInfo2* pSubmits, VkFence fence);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkQueueBindSparse(
    VkQueue queue, uint32_t bindInfoCount, const VkBindSparseInfo* pBindInfo, VkFence fence);

// Memory Hooks
VKAPI_ATTR VkResult VKAPI_CALL hook_vkAllocateMemory(
    VkDevice device, const VkMemoryAllocateInfo* pAllocateInfo,
    const VkAllocationCallbacks* pAllocator, VkDeviceMemory* pMemory);
VKAPI_ATTR void VKAPI_CALL hook_vkFreeMemory(
    VkDevice device, VkDeviceMemory memory, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkMapMemory(
    VkDevice device, VkDeviceMemory memory, VkDeviceSize offset, VkDeviceSize size,
    VkMemoryMapFlags flags, void** ppData);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkMapMemory2(
    VkDevice device, const VkMemoryMapInfoKHR* pMemoryMapInfo, void** ppData);
VKAPI_ATTR void VKAPI_CALL hook_vkUnmapMemory(VkDevice device, VkDeviceMemory memory);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkUnmapMemory2(
    VkDevice device, const VkMemoryUnmapInfoKHR* pMemoryUnmapInfo);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkFlushMappedMemoryRanges(
    VkDevice device, uint32_t memoryRangeCount, const VkMappedMemoryRange* pMemoryRanges);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkInvalidateMappedMemoryRanges(
    VkDevice device, uint32_t memoryRangeCount, const VkMappedMemoryRange* pMemoryRanges);

// Buffer & Image Hooks
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateBuffer(
    VkDevice device, const VkBufferCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkBuffer* pBuffer);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyBuffer(
    VkDevice device, VkBuffer buffer, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR void VKAPI_CALL hook_vkGetBufferMemoryRequirements(
    VkDevice device, VkBuffer buffer, VkMemoryRequirements* pMemoryRequirements);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkBindBufferMemory(
    VkDevice device, VkBuffer buffer, VkDeviceMemory memory, VkDeviceSize memoryOffset);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkBindBufferMemory2(
    VkDevice device, uint32_t bindInfoCount, const VkBindBufferMemoryInfo* pBindInfos);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateBufferView(
    VkDevice device, const VkBufferViewCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkBufferView* pView);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyBufferView(
    VkDevice device, VkBufferView bufferView, const VkAllocationCallbacks* pAllocator);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateImage(
    VkDevice device, const VkImageCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkImage* pImage);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyImage(
    VkDevice device, VkImage image, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR void VKAPI_CALL hook_vkGetImageMemoryRequirements(
    VkDevice device, VkImage image, VkMemoryRequirements* pMemoryRequirements);
VKAPI_ATTR void VKAPI_CALL hook_vkGetImageSubresourceLayout(
    VkDevice device, VkImage image, const VkImageSubresource* pSubresource, VkSubresourceLayout* pLayout);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkBindImageMemory(
    VkDevice device, VkImage image, VkDeviceMemory memory, VkDeviceSize memoryOffset);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkBindImageMemory2(
    VkDevice device, uint32_t bindInfoCount, const VkBindImageMemoryInfo* pBindInfos);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateImageView(
    VkDevice device, const VkImageViewCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkImageView* pView);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyImageView(
    VkDevice device, VkImageView imageView, const VkAllocationCallbacks* pAllocator);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateSampler(
    VkDevice device, const VkSamplerCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkSampler* pSampler);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroySampler(
    VkDevice device, VkSampler sampler, const VkAllocationCallbacks* pAllocator);

// Pipeline / RenderPass / Framebuffer / Shader / Descriptor Hooks
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateShaderModule(
    VkDevice device, const VkShaderModuleCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkShaderModule* pShaderModule);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyShaderModule(
    VkDevice device, VkShaderModule shaderModule, const VkAllocationCallbacks* pAllocator);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateRenderPass(
    VkDevice device, const VkRenderPassCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkRenderPass* pRenderPass);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateRenderPass2(
    VkDevice device, const VkRenderPassCreateInfo2* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkRenderPass* pRenderPass);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyRenderPass(
    VkDevice device, VkRenderPass renderPass, const VkAllocationCallbacks* pAllocator);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateFramebuffer(
    VkDevice device, const VkFramebufferCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkFramebuffer* pFramebuffer);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyFramebuffer(
    VkDevice device, VkFramebuffer framebuffer, const VkAllocationCallbacks* pAllocator);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateDescriptorSetLayout(
    VkDevice device, const VkDescriptorSetLayoutCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkDescriptorSetLayout* pSetLayout);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyDescriptorSetLayout(
    VkDevice device, VkDescriptorSetLayout descriptorSetLayout, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateDescriptorUpdateTemplate(
    VkDevice device, const VkDescriptorUpdateTemplateCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkDescriptorUpdateTemplate* pDescriptorUpdateTemplate);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyDescriptorUpdateTemplate(
    VkDevice device, VkDescriptorUpdateTemplate descriptorUpdateTemplate, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR void VKAPI_CALL hook_vkUpdateDescriptorSetWithTemplate(
    VkDevice device, VkDescriptorSet descriptorSet, VkDescriptorUpdateTemplate descriptorUpdateTemplate,
    const void* pData);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreatePrivateDataSlot(
    VkDevice device, const VkPrivateDataSlotCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkPrivateDataSlot* pPrivateDataSlot);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyPrivateDataSlot(
    VkDevice device, VkPrivateDataSlot privateDataSlot, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkSetPrivateData(
    VkDevice device, VkObjectType objectType, uint64_t objectHandle,
    VkPrivateDataSlot privateDataSlot, uint64_t data);
VKAPI_ATTR void VKAPI_CALL hook_vkGetPrivateData(
    VkDevice device, VkObjectType objectType, uint64_t objectHandle,
    VkPrivateDataSlot privateDataSlot, uint64_t* pData);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreatePipelineLayout(
    VkDevice device, const VkPipelineLayoutCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkPipelineLayout* pPipelineLayout);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyPipelineLayout(
    VkDevice device, VkPipelineLayout pipelineLayout, const VkAllocationCallbacks* pAllocator);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreatePipelineCache(
    VkDevice device, const VkPipelineCacheCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkPipelineCache* pPipelineCache);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyPipelineCache(
    VkDevice device, VkPipelineCache pipelineCache, const VkAllocationCallbacks* pAllocator);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateGraphicsPipelines(
    VkDevice device, VkPipelineCache pipelineCache, uint32_t createInfoCount,
    const VkGraphicsPipelineCreateInfo* pCreateInfos, const VkAllocationCallbacks* pAllocator,
    VkPipeline* pPipelines);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateComputePipelines(
    VkDevice device, VkPipelineCache pipelineCache, uint32_t createInfoCount,
    const VkComputePipelineCreateInfo* pCreateInfos, const VkAllocationCallbacks* pAllocator,
    VkPipeline* pPipelines);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyPipeline(
    VkDevice device, VkPipeline pipeline, const VkAllocationCallbacks* pAllocator);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateDescriptorPool(
    VkDevice device, const VkDescriptorPoolCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkDescriptorPool* pDescriptorPool);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyDescriptorPool(
    VkDevice device, VkDescriptorPool descriptorPool, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkAllocateDescriptorSets(
    VkDevice device, const VkDescriptorSetAllocateInfo* pAllocateInfo, VkDescriptorSet* pDescriptorSets);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkFreeDescriptorSets(
    VkDevice device, VkDescriptorPool descriptorPool, uint32_t descriptorSetCount,
    const VkDescriptorSet* pDescriptorSets);
VKAPI_ATTR void VKAPI_CALL hook_vkUpdateDescriptorSets(
    VkDevice device, uint32_t descriptorWriteCount, const VkWriteDescriptorSet* pDescriptorWrites,
    uint32_t descriptorCopyCount, const VkCopyDescriptorSet* pDescriptorCopies);

// Command Pool & Command Buffer Hooks
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateCommandPool(
    VkDevice device, const VkCommandPoolCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkCommandPool* pCommandPool);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyCommandPool(
    VkDevice device, VkCommandPool commandPool, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkResetCommandPool(
    VkDevice device, VkCommandPool commandPool, VkCommandPoolResetFlags flags);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkAllocateCommandBuffers(
    VkDevice device, const VkCommandBufferAllocateInfo* pAllocateInfo, VkCommandBuffer* pCommandBuffers);
VKAPI_ATTR void VKAPI_CALL hook_vkFreeCommandBuffers(
    VkDevice device, VkCommandPool commandPool, uint32_t commandBufferCount,
    const VkCommandBuffer* pCommandBuffers);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkResetCommandBuffer(
    VkCommandBuffer commandBuffer, VkCommandBufferResetFlags flags);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkBeginCommandBuffer(
    VkCommandBuffer commandBuffer, const VkCommandBufferBeginInfo* pBeginInfo);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkEndCommandBuffer(VkCommandBuffer commandBuffer);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdBeginRenderPass(
    VkCommandBuffer commandBuffer, const VkRenderPassBeginInfo* pRenderPassBegin, VkSubpassContents contents);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdEndRenderPass(VkCommandBuffer commandBuffer);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdBindPipeline(
    VkCommandBuffer commandBuffer, VkPipelineBindPoint pipelineBindPoint, VkPipeline pipeline);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdBindDescriptorSets(
    VkCommandBuffer commandBuffer, VkPipelineBindPoint pipelineBindPoint, VkPipelineLayout layout,
    uint32_t firstSet, uint32_t descriptorSetCount, const VkDescriptorSet* pDescriptorSets,
    uint32_t dynamicOffsetCount, const uint32_t* pDynamicOffsets);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdSetViewport(
    VkCommandBuffer commandBuffer, uint32_t firstViewport, uint32_t viewportCount, const VkViewport* pViewports);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdSetScissor(
    VkCommandBuffer commandBuffer, uint32_t firstScissor, uint32_t scissorCount, const VkRect2D* pScissors);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdDraw(
    VkCommandBuffer commandBuffer, uint32_t vertexCount, uint32_t instanceCount,
    uint32_t firstVertex, uint32_t firstInstance);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdPipelineBarrier(
    VkCommandBuffer commandBuffer, VkPipelineStageFlags srcStageMask, VkPipelineStageFlags dstStageMask,
    VkDependencyFlags dependencyFlags, uint32_t memoryBarrierCount, const VkMemoryBarrier* pMemoryBarriers,
    uint32_t bufferMemoryBarrierCount, const VkBufferMemoryBarrier* pBufferMemoryBarriers,
    uint32_t imageMemoryBarrierCount, const VkImageMemoryBarrier* pImageMemoryBarriers);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyBuffer(
    VkCommandBuffer commandBuffer, VkBuffer srcBuffer, VkBuffer dstBuffer,
    uint32_t regionCount, const VkBufferCopy* pRegions);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyBufferToImage(
    VkCommandBuffer commandBuffer, VkBuffer srcBuffer, VkImage dstImage,
    VkImageLayout dstImageLayout, uint32_t regionCount, const VkBufferImageCopy* pRegions);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyImage(
    VkCommandBuffer commandBuffer, VkImage srcImage, VkImageLayout srcImageLayout,
    VkImage dstImage, VkImageLayout dstImageLayout, uint32_t regionCount, const VkImageCopy* pRegions);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyBuffer2(
    VkCommandBuffer commandBuffer, const VkCopyBufferInfo2* pCopyBufferInfo);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyBufferToImage2(
    VkCommandBuffer commandBuffer, const VkCopyBufferToImageInfo2* pCopyBufferToImageInfo);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyImage2(
    VkCommandBuffer commandBuffer, const VkCopyImageInfo2* pCopyImageInfo);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdPipelineBarrier2(
    VkCommandBuffer commandBuffer, const VkDependencyInfo* pDependencyInfo);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdBeginDebugUtilsLabelEXT(
    VkCommandBuffer commandBuffer, const VkDebugUtilsLabelEXT* pLabelInfo);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdEndDebugUtilsLabelEXT(VkCommandBuffer commandBuffer);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkSetDebugUtilsObjectNameEXT(
    VkDevice device, const VkDebugUtilsObjectNameInfoEXT* pNameInfo);

// Fence & Semaphore Hooks
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateFence(
    VkDevice device, const VkFenceCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkFence* pFence);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyFence(
    VkDevice device, VkFence fence, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkResetFences(
    VkDevice device, uint32_t fenceCount, const VkFence* pFences);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkWaitForFences(
    VkDevice device, uint32_t fenceCount, const VkFence* pFences, VkBool32 waitAll, uint64_t timeout);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetFenceStatus(VkDevice device, VkFence fence);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateSemaphore(
    VkDevice device, const VkSemaphoreCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkSemaphore* pSemaphore);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroySemaphore(
    VkDevice device, VkSemaphore semaphore, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkWaitSemaphores(
    VkDevice device, const VkSemaphoreWaitInfo* pWaitInfo, uint64_t timeout);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdEndRendering2KHR(
    VkCommandBuffer commandBuffer, const void* pRenderingEndInfo);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateQueryPool(
    VkDevice device, const VkQueryPoolCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkQueryPool* pQueryPool);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyQueryPool(
    VkDevice device, VkQueryPool queryPool, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetQueryPoolResults(
    VkDevice device, VkQueryPool queryPool, uint32_t firstQuery, uint32_t queryCount,
    size_t dataSize, void* pData, VkDeviceSize stride, VkQueryResultFlags flags);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdEndQuery(
    VkCommandBuffer commandBuffer, VkQueryPool queryPool, uint32_t query);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdWriteTimestamp(
    VkCommandBuffer commandBuffer, VkPipelineStageFlagBits pipelineStage,
    VkQueryPool queryPool, uint32_t query);
VKAPI_ATTR void VKAPI_CALL hook_vkCmdWriteTimestamp2(
    VkCommandBuffer commandBuffer, VkPipelineStageFlags2 stage,
    VkQueryPool queryPool, uint32_t query);

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateEvent(
    VkDevice device, const VkEventCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkEvent* pEvent);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroyEvent(
    VkDevice device, VkEvent event, const VkAllocationCallbacks* pAllocator);

// Swapchain Hooks
VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateSwapchainKHR(
    VkDevice device, const VkSwapchainCreateInfoKHR* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkSwapchainKHR* pSwapchain);
VKAPI_ATTR void VKAPI_CALL hook_vkDestroySwapchainKHR(
    VkDevice device, VkSwapchainKHR swapchain, const VkAllocationCallbacks* pAllocator);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetSwapchainImagesKHR(
    VkDevice device, VkSwapchainKHR swapchain, uint32_t* pSwapchainImageCount, VkImage* pSwapchainImages);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkAcquireNextImageKHR(
    VkDevice device, VkSwapchainKHR swapchain, uint64_t timeout, VkSemaphore semaphore,
    VkFence fence, uint32_t* pImageIndex);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkAcquireNextImage2KHR(
    VkDevice device, const VkAcquireNextImageInfoKHR* pAcquireInfo, uint32_t* pImageIndex);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkQueuePresentKHR(
    VkQueue queue, const VkPresentInfoKHR* pPresentInfo);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkReleaseSwapchainImagesKHR(
    VkDevice device, const VkReleaseSwapchainImagesInfoEXT* pReleaseInfo);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkWaitForPresentKHR(
    VkDevice device, VkSwapchainKHR swapchain, uint64_t presentId, uint64_t timeout);
VKAPI_ATTR VkResult VKAPI_CALL hook_vkWaitForPresent2KHR(
    VkDevice device, VkSwapchainKHR swapchain, const void* pPresentWait2Info);

} // namespace sqr
