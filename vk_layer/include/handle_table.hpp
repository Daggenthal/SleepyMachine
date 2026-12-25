#pragma once

#include <vulkan/vk_icd.h>
#include <vulkan/vk_layer.h>
#include <vulkan/vulkan.h>

// ABI-compatible fallbacks when building against Vulkan 1.3 headers for Vulkan 1.4 / RADV hosts
#ifndef VK_EXT_map_memory_placed
#define VK_EXT_map_memory_placed 1
#define VK_MEMORY_MAP_PLACED_BIT_EXT 0x00000001u
#define VK_MEMORY_UNMAP_RESERVE_BIT_EXT 0x00000001u
static constexpr VkStructureType VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_MAP_MEMORY_PLACED_FEATURES_EXT =
    static_cast<VkStructureType>(1000272000);
static constexpr VkStructureType VK_STRUCTURE_TYPE_MEMORY_MAP_PLACED_INFO_EXT =
    static_cast<VkStructureType>(1000272002);
typedef struct VkPhysicalDeviceMapMemoryPlacedFeaturesEXT {
    VkStructureType sType;
    void* pNext;
    VkBool32 memoryMapPlaced;
    VkBool32 memoryMapRangePlaced;
    VkBool32 memoryUnmapReserve;
} VkPhysicalDeviceMapMemoryPlacedFeaturesEXT;
typedef struct VkMemoryMapPlacedInfoEXT {
    VkStructureType sType;
    const void* pNext;
    void* pPlacedAddress;
} VkMemoryMapPlacedInfoEXT;
#endif

#ifndef VK_VERSION_1_4
static constexpr VkStructureType VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_4_FEATURES =
    static_cast<VkStructureType>(55);
typedef struct VkPhysicalDeviceVulkan14Features {
    VkStructureType sType;
    void* pNext;
    VkBool32 globalPriorityQuery;
    VkBool32 shaderSubgroupRotate;
    VkBool32 shaderSubgroupRotateClustered;
    VkBool32 shaderFloatControls2;
    VkBool32 shaderExpectAssume;
    VkBool32 rectangularLines;
    VkBool32 bresenhamLines;
    VkBool32 smoothLines;
    VkBool32 stippledRectangularLines;
    VkBool32 stippledBresenhamLines;
    VkBool32 stippledSmoothLines;
    VkBool32 vertexAttributeInstanceRateDivisor;
    VkBool32 vertexAttributeInstanceRateZeroDivisor;
    VkBool32 indexTypeUint8;
    VkBool32 dynamicRenderingLocalRead;
    VkBool32 maintenance5;
    VkBool32 maintenance6;
    VkBool32 pipelineProtectedAccess;
    VkBool32 pipelineRobustness;
    VkBool32 hostImageCopy;
    VkBool32 pushDescriptor;
} VkPhysicalDeviceVulkan14Features;
#endif

#ifndef VK_EXT_shader_module_identifier
#define VK_EXT_shader_module_identifier 1
#define VK_MAX_SHADER_MODULE_IDENTIFIER_SIZE_EXT 32U
static constexpr VkStructureType VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_MODULE_IDENTIFIER_CREATE_INFO_EXT =
    static_cast<VkStructureType>(1000462002);
typedef struct VkPipelineShaderStageModuleIdentifierCreateInfoEXT {
    VkStructureType sType;
    const void* pNext;
    uint32_t identifierSize;
    const uint8_t* pIdentifier;
} VkPipelineShaderStageModuleIdentifierCreateInfoEXT;
#endif

#include <atomic>
#include <cstdint>
#include <functional>
#include <memory>
#include <string>
#include <unordered_map>
#include <vector>

namespace sqr {

// Generates globally unique, monotonic 64-bit non-dispatchable handles so RADV
// pointer reuse after FREEZE -> THAW can never collide with an existing app handle.
template <typename HandleT>
inline HandleT alloc_virtual_handle() {
    static std::atomic<uint64_t> counter{0x5351520000000001ULL};
    return reinterpret_cast<HandleT>(counter.fetch_add(1, std::memory_order_relaxed));
}

struct InstanceData;
struct DeviceData;

// ---------------------------------------------------------------------------
// Wrapped Dispatchable Handles
//
// Each wrapped dispatchable struct begins with VK_LOADER_DATA initialized with
// set_loader_magic_value() (and stamped via pfnSetInstanceLoaderData /
// pfnSetDeviceLoaderData). Because the wrapper lives on our layer's heap,
// destroying the underlying RADV VkInstance/VkDevice during FREEZE never
// invalidates the loader's dispatch pointer held by the application.
// ---------------------------------------------------------------------------

struct PhysicalDeviceRecord {
    VkPhysicalDevice app_handle = VK_NULL_HANDLE;
    VkPhysicalDevice real_handle = VK_NULL_HANDLE;
    uint32_t device_index = 0;
    std::shared_ptr<InstanceData> instance_data;
};

struct WrappedDevice {
    VK_LOADER_DATA loader_data{};
    VkDevice real = VK_NULL_HANDLE;
    std::shared_ptr<DeviceData> device_data;
};

struct WrappedQueue {
    VK_LOADER_DATA loader_data{};
    VkQueue real = VK_NULL_HANDLE;
    uint32_t family_index = 0;
    uint32_t queue_index = 0;
    std::shared_ptr<DeviceData> device_data;
};

// Lightweight command buffer recorder so pre-recorded command buffers
// (such as vkcube's per-swapchain-image command buffers) can be faithfully
// replayed onto freshly allocated VkCommandBuffers during THAW.
enum class RecordedCmdType : uint32_t {
    BeginRenderPass,
    EndRenderPass,
    BindPipeline,
    BindDescriptorSets,
    SetViewport,
    SetScissor,
    Draw,
    PipelineBarrier,
    CopyBufferToImage,
};

struct RecordedCmd {
    RecordedCmdType type = RecordedCmdType::Draw;

    // BeginRenderPass
    VkRenderPass render_pass = VK_NULL_HANDLE;
    VkFramebuffer framebuffer = VK_NULL_HANDLE;
    VkRect2D render_area{};
    std::vector<VkClearValue> clear_values;
    VkSubpassContents subpass_contents = VK_SUBPASS_CONTENTS_INLINE;

    // BindPipeline / BindDescriptorSets
    VkPipelineBindPoint bind_point = VK_PIPELINE_BIND_POINT_GRAPHICS;
    VkPipeline pipeline = VK_NULL_HANDLE;
    VkPipelineLayout pipeline_layout = VK_NULL_HANDLE;
    uint32_t first_set = 0;
    std::vector<VkDescriptorSet> descriptor_sets;
    std::vector<uint32_t> dynamic_offsets;

    // SetViewport / SetScissor
    uint32_t first_viewport_or_scissor = 0;
    std::vector<VkViewport> viewports;
    std::vector<VkRect2D> scissors;

    // Draw
    uint32_t vertex_count = 0;
    uint32_t instance_count = 0;
    uint32_t first_vertex = 0;
    uint32_t first_instance = 0;

    // PipelineBarrier
    VkPipelineStageFlags src_stage_mask = 0;
    VkPipelineStageFlags dst_stage_mask = 0;
    VkDependencyFlags dependency_flags = 0;
    std::vector<VkMemoryBarrier> memory_barriers;
    std::vector<VkBufferMemoryBarrier> buffer_barriers;
    std::vector<VkImageMemoryBarrier> image_barriers;

    // CopyBufferToImage
    VkBuffer src_buffer = VK_NULL_HANDLE;
    VkImage dst_image = VK_NULL_HANDLE;
    VkImageLayout dst_image_layout = VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL;
    std::vector<VkBufferImageCopy> buffer_image_regions;
};

struct RecordedQueryUse {
    VkQueryPool app_pool = VK_NULL_HANDLE;
    uint32_t query = 0;
};

struct WrappedCommandBuffer {
    VK_LOADER_DATA loader_data{};
    VkCommandBuffer real = VK_NULL_HANDLE;
    VkCommandPool app_pool = VK_NULL_HANDLE;
    VkCommandBufferLevel level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    std::shared_ptr<DeviceData> device_data;

    static constexpr size_t kMaxReplayOps = 256;
    static constexpr size_t kMaxRecordedQueries = 32768;

    bool is_recording = false;
    bool is_executable = false;
    bool has_recorded_stream = false;
    bool replayable = false;
    bool transfer_only = true;
    bool submitted_since_begin = false;
    bool inside_render_pass = false;
    bool discard_until_reset = false;
    VkCommandBufferUsageFlags begin_flags = 0;
    std::vector<RecordedCmd> recorded_cmds;
    std::vector<RecordedQueryUse> recorded_queries;
    std::vector<std::function<bool(DeviceData&, VkCommandBuffer)>> replay_ops;

    void invalidate_replay() {
        replayable = false;
        has_recorded_stream = false;
        replay_ops.clear();
    }
};

// ---------------------------------------------------------------------------
// Deep-Copy Creation Records for Milestone 3 Thaw Reconstruction
// ---------------------------------------------------------------------------

struct BufferRecord {
    VkBuffer app_handle = VK_NULL_HANDLE;
    VkBuffer real_handle = VK_NULL_HANDLE;
    VkBufferCreateInfo create_info{};
    std::vector<uint32_t> queue_family_indices;

    bool bound = false;
    VkDeviceMemory bound_memory = VK_NULL_HANDLE;
    VkDeviceSize bound_offset = 0;
    std::vector<VkSparseMemoryBind> sparse_binds;

    uint64_t opaque_capture_address = 0;
    std::vector<uint8_t> capture_descriptor_data;
};

struct BufferViewRecord {
    VkBufferView app_handle = VK_NULL_HANDLE;
    VkBufferView real_handle = VK_NULL_HANDLE;
    VkBufferViewCreateInfo create_info{};
};

struct QueryPoolRecord {
    VkQueryPool app_handle = VK_NULL_HANDLE;
    VkQueryPool real_handle = VK_NULL_HANDLE;
    VkQueryPoolCreateInfo create_info{};
};

struct EventRecord {
    VkEvent app_handle = VK_NULL_HANDLE;
    VkEvent real_handle = VK_NULL_HANDLE;
    VkEventCreateInfo create_info{};
    bool signaled_at_freeze = false;
};

struct ImageRecord {
    VkImage app_handle = VK_NULL_HANDLE;
    VkImage real_handle = VK_NULL_HANDLE;
    VkImageCreateInfo create_info{};
    std::vector<uint32_t> queue_family_indices;
    std::vector<VkFormat> view_formats;
    bool is_swapchain_image = false;

    bool bound = false;
    VkDeviceMemory bound_memory = VK_NULL_HANDLE;
    VkDeviceSize bound_offset = 0;
    VkImageLayout last_known_layout = VK_IMAGE_LAYOUT_UNDEFINED;
    std::vector<VkSparseMemoryBind> sparse_opaque_binds;
    std::vector<VkSparseImageMemoryBind> sparse_image_binds;

    std::vector<uint8_t> capture_descriptor_data;
};

struct ImageViewRecord {
    VkImageView app_handle = VK_NULL_HANDLE;
    VkImageView real_handle = VK_NULL_HANDLE;
    VkImageViewCreateInfo create_info{};
    std::vector<uint8_t> capture_descriptor_data;
};

struct SamplerRecord {
    VkSampler app_handle = VK_NULL_HANDLE;
    VkSampler real_handle = VK_NULL_HANDLE;
    VkSamplerCreateInfo create_info{};
    std::vector<uint8_t> capture_descriptor_data;
};

struct ShaderModuleRecord {
    VkShaderModule app_handle = VK_NULL_HANDLE;
    VkShaderModule real_handle = VK_NULL_HANDLE;
    VkShaderModuleCreateFlags flags = 0;
    std::shared_ptr<const std::vector<uint32_t>> code;
};

struct SubpassRecord {
    VkSubpassDescriptionFlags flags = 0;
    VkPipelineBindPoint bind_point = VK_PIPELINE_BIND_POINT_GRAPHICS;
    std::vector<VkAttachmentReference> input_attachments;
    std::vector<VkAttachmentReference> color_attachments;
    std::vector<VkAttachmentReference> resolve_attachments;
    bool has_depth_stencil = false;
    VkAttachmentReference depth_stencil_attachment{};
    std::vector<uint32_t> preserve_attachments;
};

struct SubpassRecord2 {
    VkSubpassDescriptionFlags flags = 0;
    VkPipelineBindPoint bind_point = VK_PIPELINE_BIND_POINT_GRAPHICS;
    uint32_t view_mask = 0;
    std::vector<VkAttachmentReference2> input_attachments;
    std::vector<VkAttachmentReference2> color_attachments;
    std::vector<VkAttachmentReference2> resolve_attachments;
    bool has_depth_stencil = false;
    VkAttachmentReference2 depth_stencil_attachment{};
    std::vector<uint32_t> preserve_attachments;
};

struct RenderPassRecord {
    VkRenderPass app_handle = VK_NULL_HANDLE;
    VkRenderPass real_handle = VK_NULL_HANDLE;
    bool is_v2 = false;
    VkRenderPassCreateFlags flags = 0;
    std::vector<VkAttachmentDescription> attachments;
    std::vector<SubpassRecord> subpasses;
    std::vector<VkSubpassDependency> dependencies;

    // Vulkan 1.2 vkCreateRenderPass2 state
    std::vector<VkAttachmentDescription2> attachments2;
    std::vector<SubpassRecord2> subpasses2;
    std::vector<VkSubpassDependency2> dependencies2;
    std::vector<uint32_t> correlated_view_masks;
};

struct FramebufferRecord {
    VkFramebuffer app_handle = VK_NULL_HANDLE;
    VkFramebuffer real_handle = VK_NULL_HANDLE;
    VkFramebufferCreateFlags flags = 0;
    VkRenderPass render_pass = VK_NULL_HANDLE;
    std::vector<VkImageView> attachments;
    uint32_t width = 0;
    uint32_t height = 0;
    uint32_t layers = 1;
};

struct DescriptorSetLayoutBindingRecord {
    VkDescriptorSetLayoutBinding binding{};
    std::vector<VkSampler> immutable_samplers;
};

struct DescriptorSetLayoutRecord {
    VkDescriptorSetLayout app_handle = VK_NULL_HANDLE;
    VkDescriptorSetLayout real_handle = VK_NULL_HANDLE;
    VkDescriptorSetLayoutCreateFlags flags = 0;
    std::vector<DescriptorSetLayoutBindingRecord> bindings;
    std::vector<VkDescriptorBindingFlags> binding_flags;
    std::vector<std::vector<VkDescriptorType>> mutable_type_lists;
};

struct DescriptorUpdateTemplateRecord {
    VkDescriptorUpdateTemplate app_handle = VK_NULL_HANDLE;
    VkDescriptorUpdateTemplate real_handle = VK_NULL_HANDLE;
    VkDescriptorUpdateTemplateCreateInfo create_info{};
    std::vector<VkDescriptorUpdateTemplateEntry> entries;
};

struct PrivateDataSlotRecord {
    VkPrivateDataSlot app_handle = VK_NULL_HANDLE;
    VkPrivateDataSlot real_handle = VK_NULL_HANDLE;
    VkPrivateDataSlotCreateFlags flags = 0;
    // Keyed by (objectType, app-facing objectHandle) so values survive THAW
    std::unordered_map<uint64_t, std::unordered_map<uint32_t, uint64_t>> data_by_handle;
};

struct PipelineLayoutRecord {
    VkPipelineLayout app_handle = VK_NULL_HANDLE;
    VkPipelineLayout real_handle = VK_NULL_HANDLE;
    VkPipelineLayoutCreateFlags flags = 0;
    std::vector<VkDescriptorSetLayout> set_layouts;
    std::vector<VkPushConstantRange> push_constant_ranges;
};

struct PipelineCacheRecord {
    VkPipelineCache app_handle = VK_NULL_HANDLE;
    VkPipelineCache real_handle = VK_NULL_HANDLE;
    VkPipelineCacheCreateFlags flags = 0;
    std::vector<uint8_t> cache_data; // Snapshotted via vkGetPipelineCacheData on FREEZE, restored on THAW
};

struct ShaderStageRecord {
    VkPipelineShaderStageCreateFlags flags = 0;
    VkShaderStageFlagBits stage = VK_SHADER_STAGE_VERTEX_BIT;
    VkShaderModule module = VK_NULL_HANDLE;
    // Shared/deduplicated SPIR-V snapshot in case app destroyed VkShaderModule or passed inline SPIR-V
    std::shared_ptr<const std::vector<uint32_t>> spirv_code;
    // VK_EXT_shader_module_identifier hash used by VKD3D-Proton / Fossilize cached pipelines
    std::vector<uint8_t> module_identifier;
    // VK_EXT_subgroup_size_control / Vulkan 1.3 required subgroup size (Wave32/Wave64)
    bool has_required_subgroup_size = false;
    uint32_t required_subgroup_size = 0;
    std::string entry_name;
    bool has_specialization = false;
    std::vector<VkSpecializationMapEntry> spec_entries;
    std::vector<uint8_t> spec_data;
};

struct PipelineRecord {
    VkPipeline app_handle = VK_NULL_HANDLE;
    VkPipeline real_handle = VK_NULL_HANDLE;
    VkPipelineCache cache = VK_NULL_HANDLE;
    bool is_compute = false;
    VkPipelineCreateFlags flags = 0;
    std::vector<ShaderStageRecord> stages;

    bool has_vertex_input = false;
    VkPipelineVertexInputStateCreateFlags vi_flags = 0;
    std::vector<VkVertexInputBindingDescription> vi_bindings;
    std::vector<VkVertexInputAttributeDescription> vi_attributes;

    bool has_input_assembly = false;
    VkPipelineInputAssemblyStateCreateInfo input_assembly{};

    bool has_tessellation = false;
    VkPipelineTessellationStateCreateInfo tessellation{};

    bool has_viewport = false;
    VkPipelineViewportStateCreateFlags vp_flags = 0;
    uint32_t viewport_count = 0;
    uint32_t scissor_count = 0;
    std::vector<VkViewport> viewports;
    std::vector<VkRect2D> scissors;

    bool has_rasterization = false;
    VkPipelineRasterizationStateCreateInfo rasterization{};

    bool has_multisample = false;
    VkPipelineMultisampleStateCreateInfo multisample{};
    std::vector<VkSampleMask> sample_masks;

    bool has_depth_stencil = false;
    VkPipelineDepthStencilStateCreateInfo depth_stencil{};

    bool has_color_blend = false;
    VkPipelineColorBlendStateCreateInfo color_blend{};
    std::vector<VkPipelineColorBlendAttachmentState> color_blend_attachments;

    bool has_dynamic_state = false;
    VkPipelineDynamicStateCreateFlags dynamic_flags = 0;
    std::vector<VkDynamicState> dynamic_states;

    VkPipelineLayout layout = VK_NULL_HANDLE;
    VkRenderPass render_pass = VK_NULL_HANDLE;
    uint32_t subpass = 0;

    // Vulkan 1.3 dynamic rendering & GPL (VK_EXT_graphics_pipeline_library) pNext state
    bool has_rendering_info = false;
    VkPipelineRenderingCreateInfo rendering_info{};
    std::vector<VkFormat> rendering_color_formats;
    bool has_gpl_info = false;
    VkGraphicsPipelineLibraryFlagsEXT gpl_flags = 0;
    std::vector<VkPipeline> library_pipelines;
    bool has_flags2 = false;
    VkPipelineCreateFlags2KHR flags2 = 0;
    bool has_depth_clip = false;
    VkPipelineRasterizationDepthClipStateCreateInfoEXT depth_clip{};
    bool has_provoking_vertex = false;
    VkPipelineRasterizationProvokingVertexStateCreateInfoEXT provoking_vertex{};
    bool has_line_state = false;
    VkPipelineRasterizationLineStateCreateInfoEXT line_state{};
};

struct DescriptorPoolRecord {
    VkDescriptorPool app_handle = VK_NULL_HANDLE;
    VkDescriptorPool real_handle = VK_NULL_HANDLE;
    VkDescriptorPoolCreateFlags flags = 0;
    uint32_t max_sets = 0;
    std::vector<VkDescriptorPoolSize> pool_sizes;
    std::vector<std::vector<VkDescriptorType>> mutable_type_lists;
    bool has_inline_ub_info = false;
    uint32_t max_inline_ub_bindings = 0;
};

struct DescriptorWriteRecord {
    VkDescriptorSet dst_set = VK_NULL_HANDLE;
    uint32_t dst_binding = 0;
    uint32_t dst_array_element = 0;
    VkDescriptorType descriptor_type = VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER;
    std::vector<VkDescriptorImageInfo> image_infos;
    std::vector<VkDescriptorBufferInfo> buffer_infos;
    std::vector<VkBufferView> texel_buffer_views;
    std::vector<uint8_t> inline_uniform_data;
};

struct DescriptorSetRecord {
    VkDescriptorSet app_handle = VK_NULL_HANDLE;
    VkDescriptorSet real_handle = VK_NULL_HANDLE;
    VkDescriptorPool pool = VK_NULL_HANDLE;
    VkDescriptorSetLayout layout = VK_NULL_HANDLE;
    bool has_variable_count = false;
    uint32_t variable_descriptor_count = 0;
    std::vector<DescriptorWriteRecord> writes;
};

struct CommandPoolRecord {
    VkCommandPool app_handle = VK_NULL_HANDLE;
    VkCommandPool real_handle = VK_NULL_HANDLE;
    VkCommandPoolCreateInfo create_info{};
};

struct FenceRecord {
    VkFence app_handle = VK_NULL_HANDLE;
    VkFence real_handle = VK_NULL_HANDLE;
    VkFenceCreateFlags create_flags = 0;
    bool signaled_at_freeze = false;
    bool used_as_present_fence = false;
};

struct SemaphoreRecord {
    VkSemaphore app_handle = VK_NULL_HANDLE;
    VkSemaphore real_handle = VK_NULL_HANDLE;
    VkSemaphoreCreateFlags create_flags = 0;
    VkSemaphoreType semaphore_type = VK_SEMAPHORE_TYPE_BINARY;
    uint64_t timeline_value = 0;
    bool acquired_pending = false;
    bool binary_signaled = false;
};

// Generic helper to translate an app-facing non-dispatchable handle to its live RADV handle.
template <typename MapT, typename HandleT>
inline HandleT translate_handle(const MapT& map, HandleT app_handle) {
    if (app_handle == VK_NULL_HANDLE) {
        return VK_NULL_HANDLE;
    }
    auto it = map.find(app_handle);
    if (it == map.end()) {
        return app_handle;
    }
    return it->second.real_handle;
}

// Strict translation helper for THAW replay: fails cleanly if the app handle was destroyed or
// not yet recreated instead of leaking a fake virtual handle (0x535152...) or dangling pointer.
template <typename MapT, typename HandleT>
inline bool try_translate_handle(const MapT& map, HandleT app_handle, HandleT& out_real) {
    if (app_handle == VK_NULL_HANDLE) {
        out_real = VK_NULL_HANDLE;
        return true;
    }
    auto it = map.find(app_handle);
    if (it == map.end() || it->second.real_handle == VK_NULL_HANDLE) {
        out_real = VK_NULL_HANDLE;
        return false;
    }
    out_real = it->second.real_handle;
    return true;
}

} // namespace sqr
