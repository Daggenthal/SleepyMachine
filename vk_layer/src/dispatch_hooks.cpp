#include "generated_dispatch.hpp"
#include "ipc_server.hpp"
#include "layer_log.hpp"
#include "layer_state.hpp"
#include "vram_eviction.hpp"

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <dirent.h>
#include <fcntl.h>
#include <limits.h>
#include <shared_mutex>
#include <sys/mman.h>
#include <thread>
#include <unistd.h>

namespace sqr {

namespace {

VkLayerInstanceCreateInfo* find_layer_instance_info(
    const VkInstanceCreateInfo* pCreateInfo,
    VkLayerFunction fn) {
    auto* chain = const_cast<VkLayerInstanceCreateInfo*>(
        reinterpret_cast<const VkLayerInstanceCreateInfo*>(pCreateInfo->pNext));
    while (chain) {
        if (chain->sType == VK_STRUCTURE_TYPE_LOADER_INSTANCE_CREATE_INFO &&
            chain->function == fn) {
            return chain;
        }
        chain = const_cast<VkLayerInstanceCreateInfo*>(
            reinterpret_cast<const VkLayerInstanceCreateInfo*>(chain->pNext));
    }
    return nullptr;
}

VkLayerDeviceCreateInfo* find_layer_device_info(
    const VkDeviceCreateInfo* pCreateInfo,
    VkLayerFunction fn) {
    auto* chain = const_cast<VkLayerDeviceCreateInfo*>(
        reinterpret_cast<const VkLayerDeviceCreateInfo*>(pCreateInfo->pNext));
    while (chain) {
        if (chain->sType == VK_STRUCTURE_TYPE_LOADER_DEVICE_CREATE_INFO &&
            chain->function == fn) {
            return chain;
        }
        chain = const_cast<VkLayerDeviceCreateInfo*>(
            reinterpret_cast<const VkLayerDeviceCreateInfo*>(chain->pNext));
    }
    return nullptr;
}

std::shared_ptr<const std::vector<uint32_t>> intern_spirv_locked(
    DeviceData& dev,
    const uint32_t* words,
    size_t word_count) {
    if (!words || word_count == 0) {
        return nullptr;
    }
    uint64_t h = 14695981039346656037ULL ^ static_cast<uint64_t>(word_count);
    for (size_t i = 0; i < word_count; ++i) {
        h ^= static_cast<uint64_t>(words[i]);
        h *= 1099511628211ULL;
    }
    auto it = dev.spirv_dedup_cache.find(h);
    if (it != dev.spirv_dedup_cache.end()) {
        if (auto existing = it->second.lock()) {
            if (existing->size() == word_count &&
                std::memcmp(existing->data(), words, word_count * sizeof(uint32_t)) == 0) {
                return existing;
            }
        }
    }
    auto blob = std::make_shared<std::vector<uint32_t>>(words, words + word_count);
    dev.spirv_dedup_cache[h] = blob;
    return blob;
}

void populate_shader_stage_record_locked(
    DeviceData& dev,
    const VkPipelineShaderStageCreateInfo& st,
    const void* pipeline_pnext,
    bool is_compute,
    ShaderStageRecord& srec) {
    srec.flags = st.flags;
    srec.stage = st.stage;
    srec.module = st.module;
    auto sm_it = dev.shader_modules.find(st.module);
    if (sm_it != dev.shader_modules.end()) {
        srec.spirv_code = sm_it->second.code;
    }
    if (st.pNext) {
        const auto* snext = static_cast<const VkBaseInStructure*>(st.pNext);
        while (snext) {
            if (snext->sType == VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO) {
                if (!srec.spirv_code) {
                    const auto* smci = reinterpret_cast<const VkShaderModuleCreateInfo*>(snext);
                    if (smci->pCode && smci->codeSize >= sizeof(uint32_t)) {
                        srec.spirv_code = intern_spirv_locked(dev, smci->pCode, smci->codeSize / sizeof(uint32_t));
                    }
                }
            } else if (snext->sType == VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_MODULE_IDENTIFIER_CREATE_INFO_EXT) {
                const auto* mi = reinterpret_cast<const VkPipelineShaderStageModuleIdentifierCreateInfoEXT*>(snext);
                if (mi->pIdentifier && mi->identifierSize > 0) {
                    srec.module_identifier.assign(mi->pIdentifier, mi->pIdentifier + mi->identifierSize);
                }
            } else if (snext->sType == VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_REQUIRED_SUBGROUP_SIZE_CREATE_INFO) {
                const auto* sg = reinterpret_cast<const VkPipelineShaderStageRequiredSubgroupSizeCreateInfo*>(snext);
                srec.has_required_subgroup_size = true;
                srec.required_subgroup_size = sg->requiredSubgroupSize;
            }
            snext = snext->pNext;
        }
    }
    if (!srec.spirv_code && srec.module_identifier.empty()) {
        static std::atomic<uint32_t> warn_count{0};
        if (warn_count.fetch_add(1, std::memory_order_relaxed) < 8) {
            std::string st_types;
            for (const auto* snext = static_cast<const VkBaseInStructure*>(st.pNext); snext; snext = snext->pNext) {
                if (!st_types.empty()) st_types += ",";
                st_types += std::to_string(static_cast<int>(snext->sType));
            }
            std::string pl_types;
            for (const auto* pnext = static_cast<const VkBaseInStructure*>(pipeline_pnext); pnext; pnext = pnext->pNext) {
                if (!pl_types.empty()) pl_types += ",";
                pl_types += std::to_string(static_cast<int>(pnext->sType));
            }
            SQR_LOG_WARN(
                "Create%sPipelines: shader stage=0x%x module=%p has no SPIR-V or module_identifier (stage pNext=[%s], pipe pNext=[%s])",
                is_compute ? "Compute" : "Graphics",
                static_cast<unsigned>(st.stage),
                static_cast<void*>(st.module),
                st_types.c_str(),
                pl_types.c_str());
        }
    }
    srec.entry_name = st.pName ? st.pName : "main";
    if (st.pSpecializationInfo) {
        srec.has_specialization = true;
        const auto* sp = st.pSpecializationInfo;
        if (sp->pMapEntries) {
            srec.spec_entries.assign(sp->pMapEntries, sp->pMapEntries + sp->mapEntryCount);
        }
        if (sp->pData && sp->dataSize > 0) {
            const auto* bytes = static_cast<const uint8_t*>(sp->pData);
            srec.spec_data.assign(bytes, bytes + sp->dataSize);
        }
    }
}

void stamp_device_loader_data(DeviceData& dev, void* obj) {
    if (dev.has_preserved_loader_dispatch) {
        *reinterpret_cast<void**>(obj) = dev.preserved_loader_dispatch;
        return;
    }
    set_loader_magic_value(obj);
    if (dev.set_device_loader_data && dev.wrapped_device != nullptr) {
        dev.set_device_loader_data(reinterpret_cast<VkDevice>(dev.wrapped_device), obj);
    } else if (dev.wrapped_device != nullptr) {
        // Fallback: copy loader dispatch table directly from WrappedDevice
        *reinterpret_cast<void**>(obj) = *reinterpret_cast<void**>(dev.wrapped_device);
    }
}

} // namespace

// ---------------------------------------------------------------------------
// Shadow Mapping Sync
// ---------------------------------------------------------------------------

void free_shadow_buffer(MemoryAllocationRecord& rec) {
    if (!rec.shadow_ptr) {
        return;
    }
    if (rec.shadow_is_mmap && rec.shadow_mmap_len > 0) {
        munmap(rec.shadow_ptr, rec.shadow_mmap_len);
    } else {
        std::free(rec.shadow_ptr);
    }
    rec.shadow_ptr = nullptr;
    rec.shadow_is_mmap = false;
    rec.shadow_mmap_len = 0;
}

void unmap_direct_alias(MemoryAllocationRecord& rec) {
    if (rec.direct_alias_ptr && rec.direct_alias_len > 0) {
        munmap(rec.direct_alias_ptr, rec.direct_alias_len);
        rec.direct_alias_ptr = nullptr;
        rec.direct_alias_len = 0;
    }
}

void sync_shadow_mappings_to_gpu(DeviceData& dev) {
    std::lock_guard<std::mutex> lock(dev.state_mutex);
    if (dev.torn_down_for_freeze) {
        return;
    }
    // Fast-path: when all post-thaw persistent maps are zero-copy DRM-aliased,
    // rec.shadow_ptr is nullptr and this loop is an immediate no-op!
    for (auto& [_, rec] : dev.allocations) {
        if (!rec.is_mapped || !rec.shadow_ptr || !rec.real_mapped_ptr || rec.size == 0) {
            continue;
        }
        std::memcpy(rec.real_mapped_ptr, rec.shadow_ptr, static_cast<size_t>(rec.size));
        if (!rec.is_host_coherent && dev.dispatch.FlushMappedMemoryRanges) {
            VkMappedMemoryRange range{};
            range.sType = VK_STRUCTURE_TYPE_MAPPED_MEMORY_RANGE;
            range.memory = rec.real_handle;
            range.offset = 0;
            range.size = VK_WHOLE_SIZE;
            dev.dispatch.FlushMappedMemoryRanges(dev.real_device, 1, &range);
        }
    }
}

void sync_gpu_to_shadow_mappings(DeviceData& dev) {
    std::lock_guard<std::mutex> lock(dev.state_mutex);
    if (dev.torn_down_for_freeze) {
        return;
    }
    for (auto& [_, rec] : dev.allocations) {
        if (!rec.is_mapped || !rec.shadow_ptr || !rec.real_mapped_ptr || rec.size == 0) {
            continue;
        }
        // Only sync GPU -> shadow for HOST_CACHED (readback) allocations so we never clobber
        // concurrent CPU writes to write-combined upload/staging rings on other threads.
        if ((rec.property_flags & VK_MEMORY_PROPERTY_HOST_CACHED_BIT) == 0) {
            continue;
        }
        if (!rec.is_host_coherent && dev.dispatch.InvalidateMappedMemoryRanges) {
            VkMappedMemoryRange range{};
            range.sType = VK_STRUCTURE_TYPE_MAPPED_MEMORY_RANGE;
            range.memory = rec.real_handle;
            range.offset = 0;
            range.size = VK_WHOLE_SIZE;
            dev.dispatch.InvalidateMappedMemoryRanges(dev.real_device, 1, &range);
        }
        std::memcpy(rec.shadow_ptr, rec.real_mapped_ptr, static_cast<size_t>(rec.size));
    }
}

// ---------------------------------------------------------------------------
// LayerRuntime
// ---------------------------------------------------------------------------

LayerRuntime& LayerRuntime::instance() {
    static LayerRuntime runtime;
    return runtime;
}

LayerRuntime::LayerRuntime() = default;

LayerRuntime::~LayerRuntime() {
    std::lock_guard<std::mutex> lock(ipc_mutex_);
    if (ipc_server_) {
        ipc_server_->stop();
        ipc_server_.reset();
    }
}

void LayerRuntime::register_instance(void* key, std::shared_ptr<InstanceData> data) {
    std::lock_guard<std::mutex> lock(registry_mutex_);
    instances_[key] = std::move(data);
}

void LayerRuntime::unregister_instance(void* key) {
    std::lock_guard<std::mutex> lock(registry_mutex_);
    instances_.erase(key);
}

std::shared_ptr<InstanceData> LayerRuntime::find_instance(void* key) {
    std::lock_guard<std::mutex> lock(registry_mutex_);
    auto it = instances_.find(key);
    return (it != instances_.end()) ? it->second : nullptr;
}

std::vector<std::shared_ptr<InstanceData>> LayerRuntime::snapshot_all_instances() {
    std::lock_guard<std::mutex> lock(registry_mutex_);
    std::vector<std::shared_ptr<InstanceData>> result;
    result.reserve(instances_.size());
    for (const auto& [_, inst] : instances_) {
        result.push_back(inst);
    }
    return result;
}

void LayerRuntime::register_physical_device(VkPhysicalDevice app_phys, std::shared_ptr<InstanceData> inst) {
    std::lock_guard<std::mutex> lock(registry_mutex_);
    phys_to_instance_[app_phys] = std::move(inst);
}

std::shared_ptr<InstanceData> LayerRuntime::find_instance_by_phys(VkPhysicalDevice app_phys) {
    {
        std::lock_guard<std::mutex> lock(registry_mutex_);
        auto it = phys_to_instance_.find(app_phys);
        if (it != phys_to_instance_.end()) {
            return it->second;
        }
    }
    return find_instance(dispatch_key(app_phys));
}

VkPhysicalDevice LayerRuntime::translate_physical_device(VkPhysicalDevice app_phys) {
    auto inst = find_instance_by_phys(app_phys);
    if (!inst) {
        return app_phys;
    }
    std::lock_guard<std::mutex> lock(inst->state_mutex);
    return translate_handle(inst->physical_devices, app_phys);
}

void LayerRuntime::register_device(WrappedDevice* wrapped, std::shared_ptr<DeviceData> data) {
    std::lock_guard<std::mutex> lock(registry_mutex_);
    devices_[wrapped] = std::move(data);
}

void LayerRuntime::unregister_device(WrappedDevice* wrapped) {
    std::lock_guard<std::mutex> lock(registry_mutex_);
    devices_.erase(wrapped);
}

std::vector<std::shared_ptr<DeviceData>> LayerRuntime::snapshot_all_devices() {
    std::lock_guard<std::mutex> lock(registry_mutex_);
    std::vector<std::shared_ptr<DeviceData>> result;
    result.reserve(devices_.size());
    for (const auto& [_, dev] : devices_) {
        result.push_back(dev);
    }
    return result;
}

void LayerRuntime::ensure_ipc_started() {
    std::lock_guard<std::mutex> lock(ipc_mutex_);
    if (!ipc_server_) {
        ipc_server_ = std::make_unique<IpcServer>(*this);
        if (!ipc_server_->start()) {
            SQR_LOG_WARN("Failed to start IPC server; Quick Resume control unavailable");
        }
    }
}

void LayerRuntime::stop_ipc_if_no_instances() {
    bool no_instances = false;
    {
        std::lock_guard<std::mutex> lock(registry_mutex_);
        no_instances = instances_.empty();
    }
    if (no_instances) {
        std::lock_guard<std::mutex> lock(ipc_mutex_);
        if (ipc_server_) {
            ipc_server_->stop();
            ipc_server_.reset();
        }
    }
}

uint32_t LayerRuntime::count_open_drm_render_fds() {
    uint32_t count = 0;
    DIR* dir = opendir("/proc/self/fd");
    if (!dir) {
        return 0;
    }

    char link_path[300];
    char target[PATH_MAX];
    struct dirent* entry = nullptr;
    while ((entry = readdir(dir)) != nullptr) {
        if (entry->d_name[0] == '.') {
            continue;
        }
        std::snprintf(link_path, sizeof(link_path), "/proc/self/fd/%s", entry->d_name);
        ssize_t len = readlink(link_path, target, sizeof(target) - 1);
        if (len <= 0) {
            continue;
        }
        target[len] = '\0';
        if (std::strncmp(target, "/dev/dri/renderD", 16) == 0) {
            ++count;
        }
    }

    closedir(dir);
    return count;
}

uint32_t LayerRuntime::count_drm_render_vmas() {
    uint32_t count = 0;
    FILE* fp = std::fopen("/proc/self/maps", "r");
    if (!fp) {
        return 0;
    }
    char line[1024];
    while (std::fgets(line, sizeof(line), fp)) {
        if (std::strstr(line, "/dev/dri/renderD") != nullptr) {
            ++count;
        }
    }
    std::fclose(fp);
    return count;
}

void LayerRuntime::populate_instance_dispatch(
    InstanceDispatchTable& dt,
    PFN_vkGetInstanceProcAddr gipa,
    VkInstance real_inst) {
    auto load = [&](const char* name) { return gipa(real_inst, name); };
    dt.GetInstanceProcAddr = gipa;
    dt.DestroyInstance = reinterpret_cast<PFN_vkDestroyInstance>(load("vkDestroyInstance"));
    dt.CreateDevice = reinterpret_cast<PFN_vkCreateDevice>(load("vkCreateDevice"));
    dt.EnumeratePhysicalDevices =
        reinterpret_cast<PFN_vkEnumeratePhysicalDevices>(load("vkEnumeratePhysicalDevices"));
    dt.GetPhysicalDeviceProperties =
        reinterpret_cast<PFN_vkGetPhysicalDeviceProperties>(load("vkGetPhysicalDeviceProperties"));
    dt.GetPhysicalDeviceFeatures =
        reinterpret_cast<PFN_vkGetPhysicalDeviceFeatures>(load("vkGetPhysicalDeviceFeatures"));
    dt.GetPhysicalDeviceFormatProperties =
        reinterpret_cast<PFN_vkGetPhysicalDeviceFormatProperties>(load("vkGetPhysicalDeviceFormatProperties"));
    dt.GetPhysicalDeviceMemoryProperties =
        reinterpret_cast<PFN_vkGetPhysicalDeviceMemoryProperties>(load("vkGetPhysicalDeviceMemoryProperties"));
    dt.GetPhysicalDeviceQueueFamilyProperties =
        reinterpret_cast<PFN_vkGetPhysicalDeviceQueueFamilyProperties>(
            load("vkGetPhysicalDeviceQueueFamilyProperties"));
    dt.EnumerateDeviceExtensionProperties =
        reinterpret_cast<PFN_vkEnumerateDeviceExtensionProperties>(load("vkEnumerateDeviceExtensionProperties"));
    dt.EnumerateDeviceLayerProperties =
        reinterpret_cast<PFN_vkEnumerateDeviceLayerProperties>(load("vkEnumerateDeviceLayerProperties"));

    dt.CreateWaylandSurfaceKHR =
        reinterpret_cast<PFN_vkCreateWaylandSurfaceKHR>(load("vkCreateWaylandSurfaceKHR"));
    dt.CreateXcbSurfaceKHR =
        reinterpret_cast<PFN_vkCreateXcbSurfaceKHR>(load("vkCreateXcbSurfaceKHR"));
    dt.CreateXlibSurfaceKHR =
        reinterpret_cast<PFN_vkCreateXlibSurfaceKHR>(load("vkCreateXlibSurfaceKHR"));
    dt.DestroySurfaceKHR = reinterpret_cast<PFN_vkDestroySurfaceKHR>(load("vkDestroySurfaceKHR"));
    dt.GetPhysicalDeviceSurfaceSupportKHR =
        reinterpret_cast<PFN_vkGetPhysicalDeviceSurfaceSupportKHR>(load("vkGetPhysicalDeviceSurfaceSupportKHR"));
    dt.GetPhysicalDeviceSurfaceCapabilitiesKHR =
        reinterpret_cast<PFN_vkGetPhysicalDeviceSurfaceCapabilitiesKHR>(
            load("vkGetPhysicalDeviceSurfaceCapabilitiesKHR"));
    dt.GetPhysicalDeviceSurfaceFormatsKHR =
        reinterpret_cast<PFN_vkGetPhysicalDeviceSurfaceFormatsKHR>(load("vkGetPhysicalDeviceSurfaceFormatsKHR"));
    dt.GetPhysicalDeviceSurfacePresentModesKHR =
        reinterpret_cast<PFN_vkGetPhysicalDeviceSurfacePresentModesKHR>(
            load("vkGetPhysicalDeviceSurfacePresentModesKHR"));
    dt.CreateDebugUtilsMessengerEXT =
        reinterpret_cast<PFN_vkCreateDebugUtilsMessengerEXT>(load("vkCreateDebugUtilsMessengerEXT"));
    dt.DestroyDebugUtilsMessengerEXT =
        reinterpret_cast<PFN_vkDestroyDebugUtilsMessengerEXT>(load("vkDestroyDebugUtilsMessengerEXT"));
}

void LayerRuntime::populate_device_dispatch(
    DeviceDispatchTable& dt,
    PFN_vkGetDeviceProcAddr gdpa,
    VkDevice real_dev) {
    auto load = [&](const char* name) { return gdpa(real_dev, name); };
    dt.GetDeviceProcAddr = gdpa;
    dt.DestroyDevice = reinterpret_cast<PFN_vkDestroyDevice>(load("vkDestroyDevice"));
    dt.DeviceWaitIdle = reinterpret_cast<PFN_vkDeviceWaitIdle>(load("vkDeviceWaitIdle"));
    dt.GetDeviceQueue = reinterpret_cast<PFN_vkGetDeviceQueue>(load("vkGetDeviceQueue"));
    dt.GetDeviceQueue2 = reinterpret_cast<PFN_vkGetDeviceQueue2>(load("vkGetDeviceQueue2"));
    dt.AllocateMemory = reinterpret_cast<PFN_vkAllocateMemory>(load("vkAllocateMemory"));
    dt.FreeMemory = reinterpret_cast<PFN_vkFreeMemory>(load("vkFreeMemory"));
    dt.MapMemory = reinterpret_cast<PFN_vkMapMemory>(load("vkMapMemory"));
    dt.MapMemory2 = reinterpret_cast<PFN_vkMapMemory2KHR>(load("vkMapMemory2"));
    if (!dt.MapMemory2) {
        dt.MapMemory2 = reinterpret_cast<PFN_vkMapMemory2KHR>(load("vkMapMemory2KHR"));
    }
    dt.UnmapMemory = reinterpret_cast<PFN_vkUnmapMemory>(load("vkUnmapMemory"));
    dt.UnmapMemory2 = reinterpret_cast<PFN_vkUnmapMemory2KHR>(load("vkUnmapMemory2"));
    if (!dt.UnmapMemory2) {
        dt.UnmapMemory2 = reinterpret_cast<PFN_vkUnmapMemory2KHR>(load("vkUnmapMemory2KHR"));
    }
    dt.FlushMappedMemoryRanges =
        reinterpret_cast<PFN_vkFlushMappedMemoryRanges>(load("vkFlushMappedMemoryRanges"));
    dt.InvalidateMappedMemoryRanges =
        reinterpret_cast<PFN_vkInvalidateMappedMemoryRanges>(load("vkInvalidateMappedMemoryRanges"));
    dt.QueueSubmit = reinterpret_cast<PFN_vkQueueSubmit>(load("vkQueueSubmit"));
    dt.QueueSubmit2 = reinterpret_cast<PFN_vkQueueSubmit2>(load("vkQueueSubmit2"));
    if (!dt.QueueSubmit2) {
        dt.QueueSubmit2 = reinterpret_cast<PFN_vkQueueSubmit2>(load("vkQueueSubmit2KHR"));
    }
    dt.QueueBindSparse = reinterpret_cast<PFN_vkQueueBindSparse>(load("vkQueueBindSparse"));
    dt.QueueWaitIdle = reinterpret_cast<PFN_vkQueueWaitIdle>(load("vkQueueWaitIdle"));

    dt.CreateBuffer = reinterpret_cast<PFN_vkCreateBuffer>(load("vkCreateBuffer"));
    dt.DestroyBuffer = reinterpret_cast<PFN_vkDestroyBuffer>(load("vkDestroyBuffer"));
    dt.GetBufferMemoryRequirements =
        reinterpret_cast<PFN_vkGetBufferMemoryRequirements>(load("vkGetBufferMemoryRequirements"));
    dt.BindBufferMemory = reinterpret_cast<PFN_vkBindBufferMemory>(load("vkBindBufferMemory"));
    dt.BindBufferMemory2 = reinterpret_cast<PFN_vkBindBufferMemory2>(load("vkBindBufferMemory2"));
    if (!dt.BindBufferMemory2) {
        dt.BindBufferMemory2 = reinterpret_cast<PFN_vkBindBufferMemory2>(load("vkBindBufferMemory2KHR"));
    }
    dt.CreateBufferView = reinterpret_cast<PFN_vkCreateBufferView>(load("vkCreateBufferView"));
    dt.DestroyBufferView = reinterpret_cast<PFN_vkDestroyBufferView>(load("vkDestroyBufferView"));

    dt.CreateImage = reinterpret_cast<PFN_vkCreateImage>(load("vkCreateImage"));
    dt.DestroyImage = reinterpret_cast<PFN_vkDestroyImage>(load("vkDestroyImage"));
    dt.GetImageMemoryRequirements =
        reinterpret_cast<PFN_vkGetImageMemoryRequirements>(load("vkGetImageMemoryRequirements"));
    dt.GetImageSubresourceLayout =
        reinterpret_cast<PFN_vkGetImageSubresourceLayout>(load("vkGetImageSubresourceLayout"));
    dt.BindImageMemory = reinterpret_cast<PFN_vkBindImageMemory>(load("vkBindImageMemory"));
    dt.BindImageMemory2 = reinterpret_cast<PFN_vkBindImageMemory2>(load("vkBindImageMemory2"));
    if (!dt.BindImageMemory2) {
        dt.BindImageMemory2 = reinterpret_cast<PFN_vkBindImageMemory2>(load("vkBindImageMemory2KHR"));
    }

    dt.CreateImageView = reinterpret_cast<PFN_vkCreateImageView>(load("vkCreateImageView"));
    dt.DestroyImageView = reinterpret_cast<PFN_vkDestroyImageView>(load("vkDestroyImageView"));
    dt.CreateSampler = reinterpret_cast<PFN_vkCreateSampler>(load("vkCreateSampler"));
    dt.DestroySampler = reinterpret_cast<PFN_vkDestroySampler>(load("vkDestroySampler"));
    dt.CreateFramebuffer = reinterpret_cast<PFN_vkCreateFramebuffer>(load("vkCreateFramebuffer"));
    dt.DestroyFramebuffer = reinterpret_cast<PFN_vkDestroyFramebuffer>(load("vkDestroyFramebuffer"));
    dt.CreateRenderPass = reinterpret_cast<PFN_vkCreateRenderPass>(load("vkCreateRenderPass"));
    dt.CreateRenderPass2 = reinterpret_cast<PFN_vkCreateRenderPass2>(load("vkCreateRenderPass2"));
    if (!dt.CreateRenderPass2) {
        dt.CreateRenderPass2 = reinterpret_cast<PFN_vkCreateRenderPass2>(load("vkCreateRenderPass2KHR"));
    }
    dt.DestroyRenderPass = reinterpret_cast<PFN_vkDestroyRenderPass>(load("vkDestroyRenderPass"));
    dt.CreateShaderModule = reinterpret_cast<PFN_vkCreateShaderModule>(load("vkCreateShaderModule"));
    dt.DestroyShaderModule = reinterpret_cast<PFN_vkDestroyShaderModule>(load("vkDestroyShaderModule"));
    dt.CreatePipelineCache = reinterpret_cast<PFN_vkCreatePipelineCache>(load("vkCreatePipelineCache"));
    dt.DestroyPipelineCache = reinterpret_cast<PFN_vkDestroyPipelineCache>(load("vkDestroyPipelineCache"));
    dt.GetPipelineCacheData = reinterpret_cast<PFN_vkGetPipelineCacheData>(load("vkGetPipelineCacheData"));
    dt.CreatePipelineLayout = reinterpret_cast<PFN_vkCreatePipelineLayout>(load("vkCreatePipelineLayout"));
    dt.DestroyPipelineLayout = reinterpret_cast<PFN_vkDestroyPipelineLayout>(load("vkDestroyPipelineLayout"));
    dt.CreateGraphicsPipelines =
        reinterpret_cast<PFN_vkCreateGraphicsPipelines>(load("vkCreateGraphicsPipelines"));
    dt.CreateComputePipelines =
        reinterpret_cast<PFN_vkCreateComputePipelines>(load("vkCreateComputePipelines"));
    dt.DestroyPipeline = reinterpret_cast<PFN_vkDestroyPipeline>(load("vkDestroyPipeline"));
    dt.CreateDescriptorSetLayout =
        reinterpret_cast<PFN_vkCreateDescriptorSetLayout>(load("vkCreateDescriptorSetLayout"));
    dt.DestroyDescriptorSetLayout =
        reinterpret_cast<PFN_vkDestroyDescriptorSetLayout>(load("vkDestroyDescriptorSetLayout"));
    dt.CreateDescriptorUpdateTemplate =
        reinterpret_cast<PFN_vkCreateDescriptorUpdateTemplate>(load("vkCreateDescriptorUpdateTemplate"));
    if (!dt.CreateDescriptorUpdateTemplate) {
        dt.CreateDescriptorUpdateTemplate =
            reinterpret_cast<PFN_vkCreateDescriptorUpdateTemplate>(load("vkCreateDescriptorUpdateTemplateKHR"));
    }
    dt.DestroyDescriptorUpdateTemplate =
        reinterpret_cast<PFN_vkDestroyDescriptorUpdateTemplate>(load("vkDestroyDescriptorUpdateTemplate"));
    if (!dt.DestroyDescriptorUpdateTemplate) {
        dt.DestroyDescriptorUpdateTemplate =
            reinterpret_cast<PFN_vkDestroyDescriptorUpdateTemplate>(load("vkDestroyDescriptorUpdateTemplateKHR"));
    }
    dt.UpdateDescriptorSetWithTemplate =
        reinterpret_cast<PFN_vkUpdateDescriptorSetWithTemplate>(load("vkUpdateDescriptorSetWithTemplate"));
    if (!dt.UpdateDescriptorSetWithTemplate) {
        dt.UpdateDescriptorSetWithTemplate =
            reinterpret_cast<PFN_vkUpdateDescriptorSetWithTemplate>(load("vkUpdateDescriptorSetWithTemplateKHR"));
    }
    dt.CreatePrivateDataSlot = reinterpret_cast<PFN_vkCreatePrivateDataSlot>(load("vkCreatePrivateDataSlot"));
    if (!dt.CreatePrivateDataSlot) {
        dt.CreatePrivateDataSlot = reinterpret_cast<PFN_vkCreatePrivateDataSlot>(load("vkCreatePrivateDataSlotEXT"));
    }
    dt.DestroyPrivateDataSlot = reinterpret_cast<PFN_vkDestroyPrivateDataSlot>(load("vkDestroyPrivateDataSlot"));
    if (!dt.DestroyPrivateDataSlot) {
        dt.DestroyPrivateDataSlot = reinterpret_cast<PFN_vkDestroyPrivateDataSlot>(load("vkDestroyPrivateDataSlotEXT"));
    }
    dt.SetPrivateData = reinterpret_cast<PFN_vkSetPrivateData>(load("vkSetPrivateData"));
    if (!dt.SetPrivateData) {
        dt.SetPrivateData = reinterpret_cast<PFN_vkSetPrivateData>(load("vkSetPrivateDataEXT"));
    }
    dt.GetPrivateData = reinterpret_cast<PFN_vkGetPrivateData>(load("vkGetPrivateData"));
    if (!dt.GetPrivateData) {
        dt.GetPrivateData = reinterpret_cast<PFN_vkGetPrivateData>(load("vkGetPrivateDataEXT"));
    }
    dt.CreateDescriptorPool = reinterpret_cast<PFN_vkCreateDescriptorPool>(load("vkCreateDescriptorPool"));
    dt.DestroyDescriptorPool = reinterpret_cast<PFN_vkDestroyDescriptorPool>(load("vkDestroyDescriptorPool"));
    dt.AllocateDescriptorSets =
        reinterpret_cast<PFN_vkAllocateDescriptorSets>(load("vkAllocateDescriptorSets"));
    dt.FreeDescriptorSets = reinterpret_cast<PFN_vkFreeDescriptorSets>(load("vkFreeDescriptorSets"));
    dt.UpdateDescriptorSets = reinterpret_cast<PFN_vkUpdateDescriptorSets>(load("vkUpdateDescriptorSets"));

    dt.CreateCommandPool = reinterpret_cast<PFN_vkCreateCommandPool>(load("vkCreateCommandPool"));
    dt.DestroyCommandPool = reinterpret_cast<PFN_vkDestroyCommandPool>(load("vkDestroyCommandPool"));
    dt.ResetCommandPool = reinterpret_cast<PFN_vkResetCommandPool>(load("vkResetCommandPool"));
    dt.AllocateCommandBuffers =
        reinterpret_cast<PFN_vkAllocateCommandBuffers>(load("vkAllocateCommandBuffers"));
    dt.FreeCommandBuffers = reinterpret_cast<PFN_vkFreeCommandBuffers>(load("vkFreeCommandBuffers"));
    dt.ResetCommandBuffer = reinterpret_cast<PFN_vkResetCommandBuffer>(load("vkResetCommandBuffer"));
    dt.BeginCommandBuffer = reinterpret_cast<PFN_vkBeginCommandBuffer>(load("vkBeginCommandBuffer"));
    dt.EndCommandBuffer = reinterpret_cast<PFN_vkEndCommandBuffer>(load("vkEndCommandBuffer"));
    dt.CmdBeginRenderPass = reinterpret_cast<PFN_vkCmdBeginRenderPass>(load("vkCmdBeginRenderPass"));
    dt.CmdEndRenderPass = reinterpret_cast<PFN_vkCmdEndRenderPass>(load("vkCmdEndRenderPass"));
    dt.CmdBindPipeline = reinterpret_cast<PFN_vkCmdBindPipeline>(load("vkCmdBindPipeline"));
    dt.CmdBindDescriptorSets =
        reinterpret_cast<PFN_vkCmdBindDescriptorSets>(load("vkCmdBindDescriptorSets"));
    dt.CmdSetViewport = reinterpret_cast<PFN_vkCmdSetViewport>(load("vkCmdSetViewport"));
    dt.CmdSetScissor = reinterpret_cast<PFN_vkCmdSetScissor>(load("vkCmdSetScissor"));
    dt.CmdDraw = reinterpret_cast<PFN_vkCmdDraw>(load("vkCmdDraw"));
    dt.CmdPipelineBarrier = reinterpret_cast<PFN_vkCmdPipelineBarrier>(load("vkCmdPipelineBarrier"));
    dt.CmdCopyBuffer = reinterpret_cast<PFN_vkCmdCopyBuffer>(load("vkCmdCopyBuffer"));
    dt.CmdCopyBufferToImage = reinterpret_cast<PFN_vkCmdCopyBufferToImage>(load("vkCmdCopyBufferToImage"));
    dt.CmdBeginDebugUtilsLabelEXT =
        reinterpret_cast<PFN_vkCmdBeginDebugUtilsLabelEXT>(load("vkCmdBeginDebugUtilsLabelEXT"));
    dt.CmdEndDebugUtilsLabelEXT =
        reinterpret_cast<PFN_vkCmdEndDebugUtilsLabelEXT>(load("vkCmdEndDebugUtilsLabelEXT"));
    dt.SetDebugUtilsObjectNameEXT =
        reinterpret_cast<PFN_vkSetDebugUtilsObjectNameEXT>(load("vkSetDebugUtilsObjectNameEXT"));

    dt.CreateFence = reinterpret_cast<PFN_vkCreateFence>(load("vkCreateFence"));
    dt.DestroyFence = reinterpret_cast<PFN_vkDestroyFence>(load("vkDestroyFence"));
    dt.ResetFences = reinterpret_cast<PFN_vkResetFences>(load("vkResetFences"));
    dt.WaitForFences = reinterpret_cast<PFN_vkWaitForFences>(load("vkWaitForFences"));
    dt.GetFenceStatus = reinterpret_cast<PFN_vkGetFenceStatus>(load("vkGetFenceStatus"));
    dt.CreateSemaphore = reinterpret_cast<PFN_vkCreateSemaphore>(load("vkCreateSemaphore"));
    dt.DestroySemaphore = reinterpret_cast<PFN_vkDestroySemaphore>(load("vkDestroySemaphore"));
    dt.CreateQueryPool = reinterpret_cast<PFN_vkCreateQueryPool>(load("vkCreateQueryPool"));
    dt.DestroyQueryPool = reinterpret_cast<PFN_vkDestroyQueryPool>(load("vkDestroyQueryPool"));
    dt.GetQueryPoolResults = reinterpret_cast<PFN_vkGetQueryPoolResults>(load("vkGetQueryPoolResults"));
    dt.CmdResetQueryPool = reinterpret_cast<PFN_vkCmdResetQueryPool>(load("vkCmdResetQueryPool"));
    dt.CmdWriteTimestamp = reinterpret_cast<PFN_vkCmdWriteTimestamp>(load("vkCmdWriteTimestamp"));
    dt.CmdWriteTimestamp2 = reinterpret_cast<PFN_vkCmdWriteTimestamp2>(load("vkCmdWriteTimestamp2"));
    if (!dt.CmdWriteTimestamp2) {
        dt.CmdWriteTimestamp2 = reinterpret_cast<PFN_vkCmdWriteTimestamp2>(load("vkCmdWriteTimestamp2KHR"));
    }
    dt.CmdBeginQuery = reinterpret_cast<PFN_vkCmdBeginQuery>(load("vkCmdBeginQuery"));
    dt.CmdEndQuery = reinterpret_cast<PFN_vkCmdEndQuery>(load("vkCmdEndQuery"));
    dt.CreateEvent = reinterpret_cast<PFN_vkCreateEvent>(load("vkCreateEvent"));
    dt.DestroyEvent = reinterpret_cast<PFN_vkDestroyEvent>(load("vkDestroyEvent"));
    dt.GetEventStatus = reinterpret_cast<PFN_vkGetEventStatus>(load("vkGetEventStatus"));
    dt.SetEvent = reinterpret_cast<PFN_vkSetEvent>(load("vkSetEvent"));

    dt.CreateSwapchainKHR = reinterpret_cast<PFN_vkCreateSwapchainKHR>(load("vkCreateSwapchainKHR"));
    dt.DestroySwapchainKHR = reinterpret_cast<PFN_vkDestroySwapchainKHR>(load("vkDestroySwapchainKHR"));
    dt.GetSwapchainImagesKHR =
        reinterpret_cast<PFN_vkGetSwapchainImagesKHR>(load("vkGetSwapchainImagesKHR"));
    dt.AcquireNextImageKHR = reinterpret_cast<PFN_vkAcquireNextImageKHR>(load("vkAcquireNextImageKHR"));
    dt.QueuePresentKHR = reinterpret_cast<PFN_vkQueuePresentKHR>(load("vkQueuePresentKHR"));
}

sqr_ipc_status_payload_t LayerRuntime::build_status_payload() {
    sqr_ipc_status_payload_t status{};
    status.pid = static_cast<uint32_t>(getpid());
    status.lifecycle_state = static_cast<uint32_t>(lifecycle_state());
    status.open_drm_fds = count_open_drm_render_fds();
    status.present_count = present_count();

    auto all_devices = snapshot_all_devices();
    status.tracked_devices = static_cast<uint32_t>(all_devices.size());

    for (const auto& dev : all_devices) {
        std::lock_guard<std::mutex> lock(dev->state_mutex);
        status.tracked_allocations += static_cast<uint32_t>(dev->allocations.size());
        status.tracked_swapchains += static_cast<uint32_t>(dev->swapchains.size());
        for (const auto& [_, rec] : dev->allocations) {
            if (rec.is_device_local) {
                status.tracked_vram_bytes += static_cast<uint64_t>(rec.size);
            }
            status.evicted_host_bytes += static_cast<uint64_t>(rec.host_backup.size());
        }
    }

    return status;
}

// ---------------------------------------------------------------------------
// Instance & PhysicalDevice Hooks
// ---------------------------------------------------------------------------

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateInstance(
    const VkInstanceCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator,
    VkInstance* pInstance) {
    auto* link_info = find_layer_instance_info(pCreateInfo, VK_LAYER_LINK_INFO);
    if (!link_info || !link_info->u.pLayerInfo) {
        SQR_LOG_ERROR("vkCreateInstance: missing VK_LAYER_LINK_INFO");
        return VK_ERROR_INITIALIZATION_FAILED;
    }

    PFN_vkGetInstanceProcAddr next_gipa = link_info->u.pLayerInfo->pfnNextGetInstanceProcAddr;
    link_info->u.pLayerInfo = link_info->u.pLayerInfo->pNext;

    auto* loader_cb = find_layer_instance_info(pCreateInfo, VK_LOADER_DATA_CALLBACK);

    auto next_create_instance =
        reinterpret_cast<PFN_vkCreateInstance>(next_gipa(VK_NULL_HANDLE, "vkCreateInstance"));
    if (!next_create_instance) {
        SQR_LOG_ERROR("vkCreateInstance: failed to resolve downstream vkCreateInstance");
        return VK_ERROR_INITIALIZATION_FAILED;
    }

    VkResult res = next_create_instance(pCreateInfo, pAllocator, pInstance);
    if (res != VK_SUCCESS) {
        return res;
    }

    auto inst = std::make_shared<InstanceData>();
    inst->app_instance = *pInstance;
    inst->real_instance = *pInstance;
    if (loader_cb) {
        inst->set_instance_loader_data = loader_cb->u.pfnSetInstanceLoaderData;
    }
    LayerRuntime::populate_instance_dispatch(inst->dispatch, next_gipa, *pInstance);

    if (pCreateInfo) {
        if (pCreateInfo->pApplicationInfo) {
            const auto* app = pCreateInfo->pApplicationInfo;
            if (app->pApplicationName) inst->create_snapshot.app_name = app->pApplicationName;
            inst->create_snapshot.app_version = app->applicationVersion;
            if (app->pEngineName) inst->create_snapshot.engine_name = app->pEngineName;
            inst->create_snapshot.engine_version = app->engineVersion;
            inst->create_snapshot.api_version = app->apiVersion;
        }
        if (pCreateInfo->ppEnabledExtensionNames) {
            for (uint32_t i = 0; i < pCreateInfo->enabledExtensionCount; ++i) {
                inst->create_snapshot.enabled_extensions.emplace_back(pCreateInfo->ppEnabledExtensionNames[i]);
            }
        }
        if (pCreateInfo->ppEnabledLayerNames) {
            for (uint32_t i = 0; i < pCreateInfo->enabledLayerCount; ++i) {
                inst->create_snapshot.enabled_layers.emplace_back(pCreateInfo->ppEnabledLayerNames[i]);
            }
        }
    }

    LayerRuntime::instance().register_instance(dispatch_key(*pInstance), inst);
    LayerRuntime::instance().ensure_ipc_started();

    SQR_LOG_INFO("Attached to VkInstance %p (open DRM render fds: %u)",
                 static_cast<void*>(*pInstance),
                 LayerRuntime::count_open_drm_render_fds());
    return VK_SUCCESS;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyInstance(
    VkInstance instance,
    const VkAllocationCallbacks* pAllocator) {
    if (instance == VK_NULL_HANDLE) {
        return;
    }

    void* key = dispatch_key(instance);
    auto inst = LayerRuntime::instance().find_instance(key);
    if (inst && inst->dispatch.DestroyInstance && !inst->torn_down_for_freeze) {
        inst->dispatch.DestroyInstance(inst->real_instance, pAllocator);
    }
    if (inst) {
        std::lock_guard<std::mutex> lock(inst->state_mutex);
        for (auto& [_, srec] : inst->surfaces) {
            close_owned_surface_connections(srec.owned_xcb_connection, srec.owned_xlib_display);
        }
        inst->surfaces.clear();
    }

    LayerRuntime::instance().unregister_instance(key);
    LayerRuntime::instance().stop_ipc_if_no_instances();
    SQR_LOG_INFO("Destroyed VkInstance %p", static_cast<void*>(instance));
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkEnumeratePhysicalDevices(
    VkInstance instance,
    uint32_t* pPhysicalDeviceCount,
    VkPhysicalDevice* pPhysicalDevices) {
    auto inst = LayerRuntime::instance().find_instance(dispatch_key(instance));
    if (!inst || !inst->dispatch.EnumeratePhysicalDevices) {
        return VK_ERROR_INITIALIZATION_FAILED;
    }

    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkResult res = inst->dispatch.EnumeratePhysicalDevices(
        inst->real_instance, pPhysicalDeviceCount, pPhysicalDevices);
    if ((res == VK_SUCCESS || res == VK_INCOMPLETE) && pPhysicalDevices && pPhysicalDeviceCount) {
        std::lock_guard<std::mutex> lock(inst->state_mutex);
        for (uint32_t i = 0; i < *pPhysicalDeviceCount; ++i) {
            PhysicalDeviceRecord rec{};
            rec.app_handle = pPhysicalDevices[i];
            rec.real_handle = pPhysicalDevices[i];
            rec.device_index = i;
            rec.instance_data = inst;
            inst->physical_devices[pPhysicalDevices[i]] = rec;
            LayerRuntime::instance().register_physical_device(pPhysicalDevices[i], inst);
        }
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkGetPhysicalDeviceProperties(
    VkPhysicalDevice physicalDevice, VkPhysicalDeviceProperties* pProperties) {
    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);
    inst->dispatch.GetPhysicalDeviceProperties(real_phys, pProperties);
}

VKAPI_ATTR void VKAPI_CALL hook_vkGetPhysicalDeviceFeatures(
    VkPhysicalDevice physicalDevice, VkPhysicalDeviceFeatures* pFeatures) {
    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);
    inst->dispatch.GetPhysicalDeviceFeatures(real_phys, pFeatures);
}

VKAPI_ATTR void VKAPI_CALL hook_vkGetPhysicalDeviceFormatProperties(
    VkPhysicalDevice physicalDevice, VkFormat format, VkFormatProperties* pFormatProperties) {
    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);
    inst->dispatch.GetPhysicalDeviceFormatProperties(real_phys, format, pFormatProperties);
}

VKAPI_ATTR void VKAPI_CALL hook_vkGetPhysicalDeviceMemoryProperties(
    VkPhysicalDevice physicalDevice, VkPhysicalDeviceMemoryProperties* pMemoryProperties) {
    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);
    inst->dispatch.GetPhysicalDeviceMemoryProperties(real_phys, pMemoryProperties);
}

VKAPI_ATTR void VKAPI_CALL hook_vkGetPhysicalDeviceQueueFamilyProperties(
    VkPhysicalDevice physicalDevice, uint32_t* pQueueFamilyPropertyCount,
    VkQueueFamilyProperties* pQueueFamilyProperties) {
    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);
    inst->dispatch.GetPhysicalDeviceQueueFamilyProperties(
        real_phys, pQueueFamilyPropertyCount, pQueueFamilyProperties);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkEnumerateDeviceExtensionProperties(
    VkPhysicalDevice physicalDevice, const char* pLayerName,
    uint32_t* pPropertyCount, VkExtensionProperties* pProperties) {
    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);
    if (pLayerName != nullptr || !pPropertyCount) {
        return inst->dispatch.EnumerateDeviceExtensionProperties(
            real_phys, pLayerName, pPropertyCount, pProperties);
    }

    // Filter out opaque binary/shader-object/DGC extensions not reconstructible across FREEZE/THAW
    // and VK_KHR_present_wait(2) which triggers Mesa X11 WSI VK_ERROR_DEVICE_LOST (-4) spam under
    // DISABLE_GAMESCOPE_WSI=1 + X11Proxy (DXVK & VKD3D-Proton cleanly fall back to fence/semaphore pacing).
    auto is_hidden_ext = [](const char* name) -> bool {
        return std::strcmp(name, "VK_KHR_pipeline_binary") == 0 ||
               std::strcmp(name, "VK_EXT_shader_object") == 0 ||
               std::strcmp(name, "VK_EXT_device_generated_commands") == 0 ||
               std::strcmp(name, "VK_KHR_present_wait") == 0 ||
               std::strcmp(name, "VK_KHR_present_wait2") == 0;
    };

    uint32_t raw_count = 0;
    VkResult res = inst->dispatch.EnumerateDeviceExtensionProperties(real_phys, nullptr, &raw_count, nullptr);
    if (res != VK_SUCCESS) {
        return res;
    }
    std::vector<VkExtensionProperties> raw(raw_count);
    if (raw_count > 0) {
        res = inst->dispatch.EnumerateDeviceExtensionProperties(real_phys, nullptr, &raw_count, raw.data());
        if (res != VK_SUCCESS && res != VK_INCOMPLETE) {
            return res;
        }
        raw.resize(raw_count);
    }

    std::vector<VkExtensionProperties> filtered;
    filtered.reserve(raw.size());
    for (const auto& ext : raw) {
        if (!is_hidden_ext(ext.extensionName)) {
            filtered.push_back(ext);
        }
    }

    if (!pProperties) {
        *pPropertyCount = static_cast<uint32_t>(filtered.size());
        return VK_SUCCESS;
    }

    uint32_t to_copy = std::min(*pPropertyCount, static_cast<uint32_t>(filtered.size()));
    if (to_copy > 0) {
        std::memcpy(pProperties, filtered.data(), to_copy * sizeof(VkExtensionProperties));
    }
    *pPropertyCount = to_copy;
    return (to_copy < filtered.size()) ? VK_INCOMPLETE : VK_SUCCESS;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkEnumerateDeviceLayerProperties(
    VkPhysicalDevice physicalDevice, uint32_t* pPropertyCount, VkLayerProperties* pProperties) {
    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);
    return inst->dispatch.EnumerateDeviceLayerProperties(
        real_phys, pPropertyCount, pProperties);
}

// ---------------------------------------------------------------------------
// WSI Surface Hooks
// ---------------------------------------------------------------------------

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateWaylandSurfaceKHR(
    VkInstance instance,
    const VkWaylandSurfaceCreateInfoKHR* pCreateInfo,
    const VkAllocationCallbacks* pAllocator,
    VkSurfaceKHR* pSurface) {
    auto inst = LayerRuntime::instance().find_instance(dispatch_key(instance));
    if (!inst || !inst->dispatch.CreateWaylandSurfaceKHR) {
        return VK_ERROR_EXTENSION_NOT_PRESENT;
    }

    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkSurfaceKHR real_surf = VK_NULL_HANDLE;
    VkResult res = inst->dispatch.CreateWaylandSurfaceKHR(
        inst->real_instance, pCreateInfo, pAllocator, &real_surf);
    if (res == VK_SUCCESS && pCreateInfo && pSurface) {
        VkSurfaceKHR vh = alloc_virtual_handle<VkSurfaceKHR>();
        SurfaceRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_surf;
        rec.platform = SurfacePlatform::Wayland;
        rec.wayland_display = pCreateInfo->display;
        rec.wayland_surface = pCreateInfo->surface;
        std::lock_guard<std::mutex> lock(inst->state_mutex);
        inst->surfaces[vh] = rec;
        *pSurface = vh;
        SQR_LOG_INFO("Tracked Wayland VkSurfaceKHR %p (real=%p)",
                     static_cast<void*>(vh), static_cast<void*>(real_surf));
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateXcbSurfaceKHR(
    VkInstance instance,
    const VkXcbSurfaceCreateInfoKHR* pCreateInfo,
    const VkAllocationCallbacks* pAllocator,
    VkSurfaceKHR* pSurface) {
    auto inst = LayerRuntime::instance().find_instance(dispatch_key(instance));
    if (!inst || !inst->dispatch.CreateXcbSurfaceKHR) {
        return VK_ERROR_EXTENSION_NOT_PRESENT;
    }

    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkSurfaceKHR real_surf = VK_NULL_HANDLE;
    void* owned_xcb = nullptr;
    VkResult res = VK_ERROR_INITIALIZATION_FAILED;
    if (pCreateInfo) {
        const uint32_t orig_win = static_cast<uint32_t>(pCreateInfo->window);
        const uint32_t mapped_win = remap_x11_window_id(orig_win);
        if (mapped_win != orig_win) {
            void* priv_conn = open_private_xcb_connection();
            if (priv_conn) {
                VkXcbSurfaceCreateInfoKHR xci = *pCreateInfo;
                xci.connection = static_cast<xcb_connection_t*>(priv_conn);
                xci.window = static_cast<xcb_window_t>(mapped_win);
                res = inst->dispatch.CreateXcbSurfaceKHR(inst->real_instance, &xci, pAllocator, &real_surf);
                if (res == VK_SUCCESS && real_surf != VK_NULL_HANDLE) {
                    owned_xcb = priv_conn;
                    SQR_LOG_INFO("CreateXcbSurfaceKHR: cold-boot remapped win 0x%x -> 0x%x (private XCB %p)",
                                 orig_win, mapped_win, priv_conn);
                } else {
                    void* dummy_xlib = nullptr;
                    close_owned_surface_connections(priv_conn, dummy_xlib);
                }
            }
        }
    }
    if (real_surf == VK_NULL_HANDLE) {
        res = inst->dispatch.CreateXcbSurfaceKHR(
            inst->real_instance, pCreateInfo, pAllocator, &real_surf);
    }
    if (res == VK_SUCCESS && pCreateInfo && pSurface) {
        VkSurfaceKHR vh = alloc_virtual_handle<VkSurfaceKHR>();
        SurfaceRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_surf;
        rec.platform = SurfacePlatform::Xcb;
        rec.xcb_connection = pCreateInfo->connection;
        rec.xcb_window = static_cast<uint32_t>(pCreateInfo->window);
        rec.owned_xcb_connection = owned_xcb;
        std::lock_guard<std::mutex> lock(inst->state_mutex);
        inst->surfaces[vh] = rec;
        *pSurface = vh;
        SQR_LOG_INFO("Tracked XCB VkSurfaceKHR %p (real=%p)",
                     static_cast<void*>(vh), static_cast<void*>(real_surf));
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateXlibSurfaceKHR(
    VkInstance instance,
    const VkXlibSurfaceCreateInfoKHR* pCreateInfo,
    const VkAllocationCallbacks* pAllocator,
    VkSurfaceKHR* pSurface) {
    auto inst = LayerRuntime::instance().find_instance(dispatch_key(instance));
    if (!inst || !inst->dispatch.CreateXlibSurfaceKHR) {
        return VK_ERROR_EXTENSION_NOT_PRESENT;
    }

    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkSurfaceKHR real_surf = VK_NULL_HANDLE;
    void* owned_xcb = nullptr;
    VkResult res = VK_ERROR_INITIALIZATION_FAILED;
    if (pCreateInfo && inst->dispatch.CreateXcbSurfaceKHR) {
        const uint32_t orig_win = static_cast<uint32_t>(pCreateInfo->window);
        const uint32_t mapped_win = remap_x11_window_id(orig_win);
        if (mapped_win != orig_win) {
            void* priv_conn = open_private_xcb_connection();
            if (priv_conn) {
                VkXcbSurfaceCreateInfoKHR xci{};
                xci.sType = VK_STRUCTURE_TYPE_XCB_SURFACE_CREATE_INFO_KHR;
                xci.connection = static_cast<xcb_connection_t*>(priv_conn);
                xci.window = static_cast<xcb_window_t>(mapped_win);
                res = inst->dispatch.CreateXcbSurfaceKHR(inst->real_instance, &xci, pAllocator, &real_surf);
                if (res == VK_SUCCESS && real_surf != VK_NULL_HANDLE) {
                    owned_xcb = priv_conn;
                    SQR_LOG_INFO("CreateXlibSurfaceKHR: cold-boot remapped win 0x%x -> 0x%x (private XCB %p)",
                                 orig_win, mapped_win, priv_conn);
                } else {
                    void* dummy_xlib = nullptr;
                    close_owned_surface_connections(priv_conn, dummy_xlib);
                }
            }
        }
    }
    if (real_surf == VK_NULL_HANDLE) {
        res = inst->dispatch.CreateXlibSurfaceKHR(
            inst->real_instance, pCreateInfo, pAllocator, &real_surf);
    }
    if (res == VK_SUCCESS && pCreateInfo && pSurface) {
        VkSurfaceKHR vh = alloc_virtual_handle<VkSurfaceKHR>();
        SurfaceRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_surf;
        rec.platform = SurfacePlatform::Xlib;
        rec.xlib_dpy = pCreateInfo->dpy;
        rec.xlib_window = static_cast<unsigned long>(pCreateInfo->window);
        rec.owned_xcb_connection = owned_xcb;
        std::lock_guard<std::mutex> lock(inst->state_mutex);
        inst->surfaces[vh] = rec;
        *pSurface = vh;
        SQR_LOG_INFO("Tracked Xlib VkSurfaceKHR %p (real=%p)",
                     static_cast<void*>(vh), static_cast<void*>(real_surf));
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroySurfaceKHR(
    VkInstance instance, VkSurfaceKHR surface, const VkAllocationCallbacks* pAllocator) {
    auto inst = LayerRuntime::instance().find_instance(dispatch_key(instance));
    if (!inst) {
        return;
    }

    VkSurfaceKHR real_surface = surface;
    void* owned_xcb = nullptr;
    void* owned_xlib = nullptr;
    {
        std::lock_guard<std::mutex> lock(inst->state_mutex);
        auto it = inst->surfaces.find(surface);
        if (it != inst->surfaces.end()) {
            real_surface = it->second.real_handle;
            owned_xcb = it->second.owned_xcb_connection;
            owned_xlib = it->second.owned_xlib_display;
            inst->surfaces.erase(it);
        }
    }

    if (inst->dispatch.DestroySurfaceKHR && !inst->torn_down_for_freeze) {
        inst->dispatch.DestroySurfaceKHR(inst->real_instance, real_surface, pAllocator);
    }
    close_owned_surface_connections(owned_xcb, owned_xlib);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetPhysicalDeviceSurfaceSupportKHR(
    VkPhysicalDevice physicalDevice, uint32_t queueFamilyIndex, VkSurfaceKHR surface, VkBool32* pSupported) {
    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);
    VkSurfaceKHR real_surf = VK_NULL_HANDLE;
    {
        std::lock_guard<std::mutex> lock(inst->state_mutex);
        real_surf = translate_handle(inst->surfaces, surface);
    }
    return inst->dispatch.GetPhysicalDeviceSurfaceSupportKHR(
        real_phys, queueFamilyIndex, real_surf, pSupported);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetPhysicalDeviceSurfaceCapabilitiesKHR(
    VkPhysicalDevice physicalDevice, VkSurfaceKHR surface, VkSurfaceCapabilitiesKHR* pSurfaceCapabilities) {
    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);
    VkSurfaceKHR real_surf = VK_NULL_HANDLE;
    {
        std::lock_guard<std::mutex> lock(inst->state_mutex);
        real_surf = translate_handle(inst->surfaces, surface);
    }
    return inst->dispatch.GetPhysicalDeviceSurfaceCapabilitiesKHR(
        real_phys, real_surf, pSurfaceCapabilities);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetPhysicalDeviceSurfaceFormatsKHR(
    VkPhysicalDevice physicalDevice, VkSurfaceKHR surface,
    uint32_t* pSurfaceFormatCount, VkSurfaceFormatKHR* pSurfaceFormats) {
    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);
    VkSurfaceKHR real_surf = VK_NULL_HANDLE;
    {
        std::lock_guard<std::mutex> lock(inst->state_mutex);
        real_surf = translate_handle(inst->surfaces, surface);
    }
    return inst->dispatch.GetPhysicalDeviceSurfaceFormatsKHR(
        real_phys, real_surf, pSurfaceFormatCount, pSurfaceFormats);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetPhysicalDeviceSurfacePresentModesKHR(
    VkPhysicalDevice physicalDevice, VkSurfaceKHR surface,
    uint32_t* pPresentModeCount, VkPresentModeKHR* pPresentModes) {
    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);
    VkSurfaceKHR real_surf = VK_NULL_HANDLE;
    {
        std::lock_guard<std::mutex> lock(inst->state_mutex);
        real_surf = translate_handle(inst->surfaces, surface);
    }
    return inst->dispatch.GetPhysicalDeviceSurfacePresentModesKHR(
        real_phys, real_surf, pPresentModeCount, pPresentModes);
}

// ---------------------------------------------------------------------------
// Device & Queue Hooks
// ---------------------------------------------------------------------------

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateDevice(
    VkPhysicalDevice physicalDevice,
    const VkDeviceCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator,
    VkDevice* pDevice) {
    auto* link_info = find_layer_device_info(pCreateInfo, VK_LAYER_LINK_INFO);
    if (!link_info || !link_info->u.pLayerInfo) {
        SQR_LOG_ERROR("vkCreateDevice: missing VK_LAYER_LINK_INFO");
        return VK_ERROR_INITIALIZATION_FAILED;
    }

    PFN_vkGetInstanceProcAddr next_gipa = link_info->u.pLayerInfo->pfnNextGetInstanceProcAddr;
    PFN_vkGetDeviceProcAddr next_gdpa = link_info->u.pLayerInfo->pfnNextGetDeviceProcAddr;
    link_info->u.pLayerInfo = link_info->u.pLayerInfo->pNext;

    auto* loader_cb = find_layer_device_info(pCreateInfo, VK_LOADER_DATA_CALLBACK);

    auto inst = LayerRuntime::instance().find_instance_by_phys(physicalDevice);
    VkInstance real_inst = inst ? inst->real_instance : VK_NULL_HANDLE;
    VkPhysicalDevice real_phys = LayerRuntime::instance().translate_physical_device(physicalDevice);

    auto next_create_device =
        reinterpret_cast<PFN_vkCreateDevice>(next_gipa(real_inst, "vkCreateDevice"));
    if (!next_create_device) {
        SQR_LOG_ERROR("vkCreateDevice: failed to resolve downstream vkCreateDevice");
        return VK_ERROR_INITIALIZATION_FAILED;
    }

    // Check if physical device supports BDA & DescriptorBuffer capture/replay so we can preserve
    // exact 64-bit GPU virtual addresses across FREEZE -> THAW.
    bool phys_supports_bda_cr = false;
    bool phys_supports_desc_buf_cr = false;
    if (next_gipa && real_inst != VK_NULL_HANDLE) {
        auto get_feat2 = reinterpret_cast<PFN_vkGetPhysicalDeviceFeatures2>(
            next_gipa(real_inst, "vkGetPhysicalDeviceFeatures2"));
        if (get_feat2) {
            VkPhysicalDeviceDescriptorBufferFeaturesEXT supp_db{};
            supp_db.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DESCRIPTOR_BUFFER_FEATURES_EXT;
            VkPhysicalDeviceVulkan12Features supp_vk12{};
            supp_vk12.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_FEATURES;
            supp_vk12.pNext = &supp_db;
            VkPhysicalDeviceFeatures2 supp_f2{};
            supp_f2.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_FEATURES_2;
            supp_f2.pNext = &supp_vk12;
            get_feat2(real_phys, &supp_f2);
            phys_supports_bda_cr = (supp_vk12.bufferDeviceAddressCaptureReplay == VK_TRUE);
            phys_supports_desc_buf_cr = (supp_db.descriptorBufferCaptureReplay == VK_TRUE);
        }
    }

    // Temporarily enable capture/replay bits in caller's feature structs if the app enabled BDA / DescriptorBuffer,
    // and restore caller's original values immediately after vkCreateDevice.
    struct SavedBoolPatch {
        VkBool32* ptr;
        VkBool32 orig;
    };
    std::vector<SavedBoolPatch> patches;
    bool bda_cr_enabled = false;
    bool desc_buf_cr_enabled = false;
    if (pCreateInfo && pCreateInfo->pNext) {
        auto* cur = const_cast<VkBaseOutStructure*>(
            reinterpret_cast<const VkBaseOutStructure*>(pCreateInfo->pNext));
        while (cur) {
            if (cur->sType == VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_FEATURES && phys_supports_bda_cr) {
                auto* f12 = reinterpret_cast<VkPhysicalDeviceVulkan12Features*>(cur);
                if (f12->bufferDeviceAddress) {
                    patches.push_back({&f12->bufferDeviceAddressCaptureReplay, f12->bufferDeviceAddressCaptureReplay});
                    f12->bufferDeviceAddressCaptureReplay = VK_TRUE;
                    bda_cr_enabled = true;
                }
            } else if (cur->sType == VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_BUFFER_DEVICE_ADDRESS_FEATURES &&
                       phys_supports_bda_cr) {
                auto* fbda = reinterpret_cast<VkPhysicalDeviceBufferDeviceAddressFeatures*>(cur);
                if (fbda->bufferDeviceAddress) {
                    patches.push_back({&fbda->bufferDeviceAddressCaptureReplay, fbda->bufferDeviceAddressCaptureReplay});
                    fbda->bufferDeviceAddressCaptureReplay = VK_TRUE;
                    bda_cr_enabled = true;
                }
            } else if (cur->sType == VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DESCRIPTOR_BUFFER_FEATURES_EXT &&
                       phys_supports_desc_buf_cr) {
                auto* fdb = reinterpret_cast<VkPhysicalDeviceDescriptorBufferFeaturesEXT*>(cur);
                if (fdb->descriptorBuffer) {
                    patches.push_back({&fdb->descriptorBufferCaptureReplay, fdb->descriptorBufferCaptureReplay});
                    fdb->descriptorBufferCaptureReplay = VK_TRUE;
                    desc_buf_cr_enabled = true;
                }
            }
            cur = cur->pNext;
        }
    }

    // Preserve IN/OUT *pDevice passed by Vulkan Loader trampoline (Policy #LLP_LAYER_22).
    VkDevice real_device = *pDevice;
    VkResult res = next_create_device(real_phys, pCreateInfo, pAllocator, &real_device);
    if (res != VK_SUCCESS) {
        for (const auto& p : patches) {
            *p.ptr = p.orig;
        }
        return res;
    }

    auto dev = std::make_shared<DeviceData>();
    dev->real_device = real_device;
    dev->app_phys_device = physicalDevice;
    dev->instance_data = inst;
    dev->bda_capture_replay_enabled = bda_cr_enabled;
    dev->desc_buf_capture_replay_enabled = desc_buf_cr_enabled;
    if (desc_buf_cr_enabled && next_gipa && real_inst != VK_NULL_HANDLE) {
        auto get_props2 = reinterpret_cast<PFN_vkGetPhysicalDeviceProperties2>(
            next_gipa(real_inst, "vkGetPhysicalDeviceProperties2"));
        if (get_props2) {
            VkPhysicalDeviceDescriptorBufferPropertiesEXT db_props{};
            db_props.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DESCRIPTOR_BUFFER_PROPERTIES_EXT;
            VkPhysicalDeviceProperties2 p2{};
            p2.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2;
            p2.pNext = &db_props;
            get_props2(real_phys, &p2);
            dev->buf_capture_data_size = db_props.bufferCaptureReplayDescriptorDataSize;
            dev->img_capture_data_size = db_props.imageCaptureReplayDescriptorDataSize;
            dev->img_view_capture_data_size = db_props.imageViewCaptureReplayDescriptorDataSize;
            dev->sampler_capture_data_size = db_props.samplerCaptureReplayDescriptorDataSize;
        }
    }
    if (loader_cb) {
        dev->set_device_loader_data = loader_cb->u.pfnSetDeviceLoaderData;
    }

    LayerRuntime::populate_device_dispatch(dev->dispatch, next_gdpa, real_device);

    if (inst && inst->dispatch.GetPhysicalDeviceMemoryProperties) {
        inst->dispatch.GetPhysicalDeviceMemoryProperties(real_phys, &dev->memory_properties);
    }
    if (inst && inst->dispatch.GetPhysicalDeviceQueueFamilyProperties) {
        uint32_t qf_count = 0;
        inst->dispatch.GetPhysicalDeviceQueueFamilyProperties(real_phys, &qf_count, nullptr);
        if (qf_count > 0) {
            dev->queue_family_props.resize(qf_count);
            inst->dispatch.GetPhysicalDeviceQueueFamilyProperties(
                real_phys, &qf_count, dev->queue_family_props.data());
        }
    }

    if (pCreateInfo) {
        if (pCreateInfo->ppEnabledExtensionNames) {
            for (uint32_t i = 0; i < pCreateInfo->enabledExtensionCount; ++i) {
                dev->create_snapshot.enabled_extensions.emplace_back(pCreateInfo->ppEnabledExtensionNames[i]);
            }
        }
        if (pCreateInfo->pQueueCreateInfos) {
            for (uint32_t i = 0; i < pCreateInfo->queueCreateInfoCount; ++i) {
                const auto& qci = pCreateInfo->pQueueCreateInfos[i];
                dev->create_snapshot.queue_family_indices.push_back(qci.queueFamilyIndex);
                std::vector<float> prios;
                if (qci.pQueuePriorities) {
                    prios.assign(qci.pQueuePriorities, qci.pQueuePriorities + qci.queueCount);
                }
                dev->create_snapshot.queue_priorities.push_back(std::move(prios));
            }
        }
        if (pCreateInfo->pEnabledFeatures) {
            dev->create_snapshot.has_enabled_features = true;
            dev->create_snapshot.enabled_features = *pCreateInfo->pEnabledFeatures;
        }
        // Snapshot ALL POD pNext feature/config structs (preserving our enabled capture/replay bits!)
        const auto* next = reinterpret_cast<const VkBaseInStructure*>(pCreateInfo->pNext);
        while (next) {
            if (next->sType == VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_FEATURES_2) {
                dev->create_snapshot.has_features2 = true;
            }
            size_t blob_sz = get_device_create_pnext_struct_size(next->sType);
            if (blob_sz == 0) {
                if (next->sType == VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_4_FEATURES) {
                    blob_sz = sizeof(VkPhysicalDeviceVulkan14Features);
                } else if (next->sType == VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_MAP_MEMORY_PLACED_FEATURES_EXT) {
                    blob_sz = sizeof(VkPhysicalDeviceMapMemoryPlacedFeaturesEXT);
                }
            }
            if (blob_sz >= sizeof(VkBaseOutStructure)) {
                std::vector<uint8_t> blob(blob_sz);
                std::memcpy(blob.data(), next, blob_sz);
                reinterpret_cast<VkBaseOutStructure*>(blob.data())->pNext = nullptr;
                dev->create_snapshot.pnext_blobs.push_back(std::move(blob));
            }
            next = next->pNext;
        }
    }
    // Restore caller's original feature booleans
    for (const auto& p : patches) {
        *p.ptr = p.orig;
    }
    if (bda_cr_enabled || desc_buf_cr_enabled) {
        SQR_LOG_INFO("Enabled GPU VA capture/replay (bda=%d, descBuf=%d, sizes=%zu/%zu/%zu/%zu)",
                     bda_cr_enabled ? 1 : 0, desc_buf_cr_enabled ? 1 : 0,
                     dev->buf_capture_data_size, dev->img_capture_data_size,
                     dev->img_view_capture_data_size, dev->sampler_capture_data_size);
    }

    auto* wdev = new WrappedDevice{};
    set_loader_magic_value(wdev);
    wdev->real = real_device;
    wdev->device_data = dev;
    dev->wrapped_device = wdev;
    if (dev->set_device_loader_data) {
        dev->set_device_loader_data(real_device, wdev);
    } else {
        *reinterpret_cast<void**>(wdev) = *reinterpret_cast<void**>(real_device);
    }

    LayerRuntime::instance().register_device(wdev, dev);
    *pDevice = reinterpret_cast<VkDevice>(wdev);

    SQR_LOG_INFO("Tracked wrapped VkDevice %p (real=%p, memory types=%u, open DRM fds=%u)",
                 static_cast<void*>(wdev),
                 static_cast<void*>(real_device),
                 dev->memory_properties.memoryTypeCount,
                 LayerRuntime::count_open_drm_render_fds());
    return VK_SUCCESS;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyDevice(
    VkDevice device, const VkAllocationCallbacks* pAllocator) {
    if (device == VK_NULL_HANDLE) {
        return;
    }

    auto* wdev = unwrap_dev(device);
    auto dev = wdev->device_data;
    if (dev) {
        {
            std::lock_guard<std::mutex> lock(dev->state_mutex);
            for (auto& [_, rec] : dev->allocations) {
                free_shadow_buffer(rec);
            }
        }
        if (dev->dispatch.DestroyDevice && !dev->torn_down_for_freeze) {
            dev->dispatch.DestroyDevice(dev->real_device, pAllocator);
        }
        LayerRuntime::instance().unregister_device(wdev);
    }

    SQR_LOG_INFO("Destroyed wrapped VkDevice %p", static_cast<void*>(wdev));
    delete wdev;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkDeviceWaitIdle(VkDevice device) {
    auto* wdev = unwrap_dev(device);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkResult res = wdev->device_data->dispatch.DeviceWaitIdle(wdev->real);
    if (res == VK_SUCCESS) {
        sync_gpu_to_shadow_mappings(*wdev->device_data);
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkGetDeviceQueue(
    VkDevice device, uint32_t queueFamilyIndex, uint32_t queueIndex, VkQueue* pQueue) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::lock_guard<std::mutex> lock(dev.state_mutex);
    for (const auto& q : dev.queues) {
        if (q->family_index == queueFamilyIndex && q->queue_index == queueIndex) {
            *pQueue = reinterpret_cast<VkQueue>(q.get());
            return;
        }
    }

    VkQueue real_queue = VK_NULL_HANDLE;
    dev.dispatch.GetDeviceQueue(wdev->real, queueFamilyIndex, queueIndex, &real_queue);
    if (real_queue == VK_NULL_HANDLE) {
        *pQueue = VK_NULL_HANDLE;
        return;
    }

    auto wq = std::make_unique<WrappedQueue>();
    wq->real = real_queue;
    wq->family_index = queueFamilyIndex;
    wq->queue_index = queueIndex;
    wq->device_data = wdev->device_data;
    stamp_device_loader_data(dev, wq.get());

    *pQueue = reinterpret_cast<VkQueue>(wq.get());
    dev.queues.push_back(std::move(wq));
}

VKAPI_ATTR void VKAPI_CALL hook_vkGetDeviceQueue2(
    VkDevice device, const VkDeviceQueueInfo2* pQueueInfo, VkQueue* pQueue) {
    if (!pQueueInfo || !pQueue) {
        return;
    }
    hook_vkGetDeviceQueue(device, pQueueInfo->queueFamilyIndex, pQueueInfo->queueIndex, pQueue);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkQueueWaitIdle(VkQueue queue) {
    auto* wq = unwrap_queue(queue);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkResult res = wq->device_data->dispatch.QueueWaitIdle(wq->real);
    if (res == VK_SUCCESS) {
        sync_gpu_to_shadow_mappings(*wq->device_data);
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkQueueSubmit(
    VkQueue queue, uint32_t submitCount, const VkSubmitInfo* pSubmits, VkFence fence) {
    auto* wq = unwrap_queue(queue);
    auto& dev = *wq->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    sync_shadow_mappings_to_gpu(dev);

    std::vector<VkSubmitInfo> translated_submits(submitCount);
    std::vector<std::vector<VkSemaphore>> wait_sems(submitCount);
    std::vector<std::vector<VkPipelineStageFlags>> wait_stages(submitCount);
    std::vector<std::vector<VkCommandBuffer>> cmd_bufs(submitCount);
    std::vector<std::vector<VkSemaphore>> sig_sems(submitCount);
    std::vector<RecordedQueryUse> all_dropped_queries;
    VkFence real_fence = VK_NULL_HANDLE;

    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_fence = translate_handle(dev.fences, fence);
        const bool queue_is_gfx_comp =
            (wq->family_index >= dev.queue_family_props.size()) ||
            ((dev.queue_family_props[wq->family_index].queueFlags &
              (VK_QUEUE_GRAPHICS_BIT | VK_QUEUE_COMPUTE_BIT)) != 0);
        const bool has_swapchains = !dev.swapchains.empty();
        bool dropped_for_torn_frame = false;

        for (uint32_t i = 0; i < submitCount; ++i) {
            translated_submits[i] = pSubmits[i];

            for (uint32_t j = 0; j < pSubmits[i].waitSemaphoreCount; ++j) {
                VkSemaphore app_sem = pSubmits[i].pWaitSemaphores[j];
                auto it = dev.semaphores.find(app_sem);
                if (it != dev.semaphores.end()) {
                    if (it->second.semaphore_type == VK_SEMAPHORE_TYPE_BINARY) {
                        it->second.binary_signaled = false;
                    }
                    if (it->second.acquired_pending) {
                        // Consume stale post-thaw semaphore wait once to prevent deadlock
                        it->second.acquired_pending = false;
                        continue;
                    }
                }
                wait_sems[i].push_back(translate_handle(dev.semaphores, app_sem));
                wait_stages[i].push_back(pSubmits[i].pWaitDstStageMask[j]);
            }
            translated_submits[i].waitSemaphoreCount = static_cast<uint32_t>(wait_sems[i].size());
            translated_submits[i].pWaitSemaphores = wait_sems[i].empty() ? nullptr : wait_sems[i].data();
            translated_submits[i].pWaitDstStageMask = wait_stages[i].empty() ? nullptr : wait_stages[i].data();

            uint32_t stale_cbs = 0;
            for (uint32_t j = 0; j < pSubmits[i].commandBufferCount; ++j) {
                auto* wcb = unwrap_cmd(pSubmits[i].pCommandBuffers[j]);
                if (wcb->discard_until_reset) {
                    ++stale_cbs;
                }
            }
            bool drop_entire_batch = (stale_cbs > 0);
            if (stale_cbs > 0) {
                if (has_swapchains && queue_is_gfx_comp && !dev.dropping_torn_frame) {
                    dev.dropping_torn_frame = true;
                    dev.torn_frame_submits_dropped = 0;
                    SQR_LOG_INFO(
                        "[POST-THAW] vkQueueSubmit detected torn frame (%u/%u stale pre-freeze CBs) — dropping entire batch & draining torn frame until vkQueuePresentKHR (preserving sync)",
                        stale_cbs, pSubmits[i].commandBufferCount);
                } else {
                    SQR_LOG_INFO(
                        "[POST-THAW] vkQueueSubmit dropped torn batch (%u/%u stale pre-freeze CBs, preserving sync)",
                        stale_cbs, pSubmits[i].commandBufferCount);
                }
            } else if (dev.dropping_torn_frame && queue_is_gfx_comp) {
                constexpr uint32_t kMaxTornFrameSubmits = 128u;
                if (dev.torn_frame_submits_dropped < kMaxTornFrameSubmits) {
                    drop_entire_batch = true;
                } else {
                    SQR_LOG_WARN(
                        "[POST-THAW] vkQueueSubmit torn-frame drain cap (%u submits) reached without vkQueuePresentKHR — resuming normal submits",
                        dev.torn_frame_submits_dropped);
                    dev.dropping_torn_frame = false;
                    dev.torn_frame_submits_dropped = 0;
                }
            }
            if (drop_entire_batch && dev.dropping_torn_frame && pSubmits[i].commandBufferCount > 0) {
                dropped_for_torn_frame = true;
            }

            cmd_bufs[i].reserve(drop_entire_batch ? 0 : pSubmits[i].commandBufferCount);
            for (uint32_t j = 0; j < pSubmits[i].commandBufferCount; ++j) {
                auto* wcb = unwrap_cmd(pSubmits[i].pCommandBuffers[j]);
                if (!drop_entire_batch) {
                    cmd_bufs[i].push_back(wcb->real);
                } else if (!wcb->recorded_queries.empty()) {
                    all_dropped_queries.insert(
                        all_dropped_queries.end(),
                        wcb->recorded_queries.begin(),
                        wcb->recorded_queries.end());
                }
                wcb->submitted_since_begin = true;
                if ((wcb->begin_flags & VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT) ||
                    dev.desc_buf_capture_replay_enabled) {
                    wcb->is_executable = false;
                    wcb->has_recorded_stream = false;
                    wcb->replayable = false;
                    wcb->replay_ops.clear();
                }
            }
            translated_submits[i].commandBufferCount = static_cast<uint32_t>(cmd_bufs[i].size());
            translated_submits[i].pCommandBuffers = cmd_bufs[i].empty() ? nullptr : cmd_bufs[i].data();

            sig_sems[i].resize(pSubmits[i].signalSemaphoreCount);
            for (uint32_t j = 0; j < pSubmits[i].signalSemaphoreCount; ++j) {
                VkSemaphore app_sig = pSubmits[i].pSignalSemaphores[j];
                auto sit = dev.semaphores.find(app_sig);
                if (sit != dev.semaphores.end() && sit->second.semaphore_type == VK_SEMAPHORE_TYPE_BINARY) {
                    sit->second.binary_signaled = true;
                }
                sig_sems[i][j] = translate_handle(dev.semaphores, app_sig);
            }
            translated_submits[i].pSignalSemaphores = sig_sems[i].empty() ? nullptr : sig_sems[i].data();
        }
        if (dropped_for_torn_frame) {
            ++dev.torn_frame_submits_dropped;
        }
    }

    VkResult res = dev.dispatch.QueueSubmit(wq->real, submitCount, translated_submits.data(), real_fence);
    if (res == VK_SUCCESS && !all_dropped_queries.empty()) {
        complete_dropped_query_slots(dev, wq->real, wq->family_index, all_dropped_queries);
    }
    auto& tel = LayerRuntime::instance().telemetry();
    tel.submits.fetch_add(1, std::memory_order_relaxed);
    tel.last_submit_res.store(static_cast<int32_t>(res), std::memory_order_relaxed);
    if (res != VK_SUCCESS || LayerRuntime::instance().consume_post_thaw_trace()) {
        SQR_LOG_INFO("[TRACE] vkQueueSubmit(q=%p, count=%u, fence=%p) -> VkResult=%d",
                     static_cast<void*>(queue), submitCount, static_cast<void*>(fence), static_cast<int>(res));
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkQueueSubmit2(
    VkQueue queue, uint32_t submitCount, const VkSubmitInfo2* pSubmits, VkFence fence) {
    auto* wq = unwrap_queue(queue);
    auto& dev = *wq->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    sync_shadow_mappings_to_gpu(dev);

    std::vector<VkSubmitInfo2> translated_submits(submitCount);
    std::vector<std::vector<VkSemaphoreSubmitInfo>> wait_infos(submitCount);
    std::vector<std::vector<VkCommandBufferSubmitInfo>> cb_infos(submitCount);
    std::vector<std::vector<VkSemaphoreSubmitInfo>> sig_infos(submitCount);
    std::vector<RecordedQueryUse> all_dropped_queries;
    VkFence real_fence = VK_NULL_HANDLE;

    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_fence = translate_handle(dev.fences, fence);
        const bool queue_is_gfx_comp =
            (wq->family_index >= dev.queue_family_props.size()) ||
            ((dev.queue_family_props[wq->family_index].queueFlags &
              (VK_QUEUE_GRAPHICS_BIT | VK_QUEUE_COMPUTE_BIT)) != 0);
        const bool has_swapchains = !dev.swapchains.empty();
        bool dropped_for_torn_frame = false;
        for (uint32_t i = 0; i < submitCount; ++i) {
            translated_submits[i] = pSubmits[i];
            for (uint32_t j = 0; j < pSubmits[i].waitSemaphoreInfoCount; ++j) {
                auto wi = pSubmits[i].pWaitSemaphoreInfos[j];
                auto it = dev.semaphores.find(wi.semaphore);
                if (it != dev.semaphores.end()) {
                    if (it->second.semaphore_type == VK_SEMAPHORE_TYPE_BINARY) {
                        it->second.binary_signaled = false;
                    }
                    if (it->second.acquired_pending) {
                        it->second.acquired_pending = false;
                        continue;
                    }
                }
                wi.semaphore = translate_handle(dev.semaphores, wi.semaphore);
                wait_infos[i].push_back(wi);
            }
            translated_submits[i].waitSemaphoreInfoCount = static_cast<uint32_t>(wait_infos[i].size());
            translated_submits[i].pWaitSemaphoreInfos = wait_infos[i].empty() ? nullptr : wait_infos[i].data();

            uint32_t stale_cbs = 0;
            for (uint32_t j = 0; j < pSubmits[i].commandBufferInfoCount; ++j) {
                auto* wcb = unwrap_cmd(pSubmits[i].pCommandBufferInfos[j].commandBuffer);
                if (wcb->discard_until_reset) {
                    ++stale_cbs;
                }
            }
            bool drop_entire_batch = (stale_cbs > 0);
            if (stale_cbs > 0) {
                if (has_swapchains && queue_is_gfx_comp && !dev.dropping_torn_frame) {
                    dev.dropping_torn_frame = true;
                    dev.torn_frame_submits_dropped = 0;
                    SQR_LOG_INFO(
                        "[POST-THAW] vkQueueSubmit2 detected torn frame (%u/%u stale pre-freeze CBs) — dropping entire batch & draining torn frame until vkQueuePresentKHR (preserving sync)",
                        stale_cbs, pSubmits[i].commandBufferInfoCount);
                } else {
                    SQR_LOG_INFO(
                        "[POST-THAW] vkQueueSubmit2 dropped torn batch (%u/%u stale pre-freeze CBs, preserving sync)",
                        stale_cbs, pSubmits[i].commandBufferInfoCount);
                }
            } else if (dev.dropping_torn_frame && queue_is_gfx_comp) {
                constexpr uint32_t kMaxTornFrameSubmits = 128u;
                if (dev.torn_frame_submits_dropped < kMaxTornFrameSubmits) {
                    drop_entire_batch = true;
                } else {
                    SQR_LOG_WARN(
                        "[POST-THAW] vkQueueSubmit2 torn-frame drain cap (%u submits) reached without vkQueuePresentKHR — resuming normal submits",
                        dev.torn_frame_submits_dropped);
                    dev.dropping_torn_frame = false;
                    dev.torn_frame_submits_dropped = 0;
                }
            }
            if (drop_entire_batch && dev.dropping_torn_frame && pSubmits[i].commandBufferInfoCount > 0) {
                dropped_for_torn_frame = true;
            }

            cb_infos[i].reserve(drop_entire_batch ? 0 : pSubmits[i].commandBufferInfoCount);
            for (uint32_t j = 0; j < pSubmits[i].commandBufferInfoCount; ++j) {
                auto ci = pSubmits[i].pCommandBufferInfos[j];
                auto* wcb = unwrap_cmd(ci.commandBuffer);
                if (!drop_entire_batch) {
                    ci.commandBuffer = wcb->real;
                    cb_infos[i].push_back(ci);
                } else if (!wcb->recorded_queries.empty()) {
                    all_dropped_queries.insert(
                        all_dropped_queries.end(),
                        wcb->recorded_queries.begin(),
                        wcb->recorded_queries.end());
                }
                wcb->submitted_since_begin = true;
                if ((wcb->begin_flags & VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT) ||
                    dev.desc_buf_capture_replay_enabled) {
                    wcb->is_executable = false;
                    wcb->has_recorded_stream = false;
                    wcb->replayable = false;
                    wcb->replay_ops.clear();
                }
            }
            translated_submits[i].commandBufferInfoCount = static_cast<uint32_t>(cb_infos[i].size());
            translated_submits[i].pCommandBufferInfos = cb_infos[i].empty() ? nullptr : cb_infos[i].data();

            sig_infos[i].assign(
                pSubmits[i].pSignalSemaphoreInfos,
                pSubmits[i].pSignalSemaphoreInfos + pSubmits[i].signalSemaphoreInfoCount);
            for (auto& si : sig_infos[i]) {
                auto sit = dev.semaphores.find(si.semaphore);
                if (sit != dev.semaphores.end() && sit->second.semaphore_type == VK_SEMAPHORE_TYPE_BINARY) {
                    sit->second.binary_signaled = true;
                }
                si.semaphore = translate_handle(dev.semaphores, si.semaphore);
            }
            translated_submits[i].pSignalSemaphoreInfos = sig_infos[i].data();
        }
        if (dropped_for_torn_frame) {
            ++dev.torn_frame_submits_dropped;
        }
    }

    VkResult res = dev.dispatch.QueueSubmit2(wq->real, submitCount, translated_submits.data(), real_fence);
    if (res == VK_SUCCESS && !all_dropped_queries.empty()) {
        complete_dropped_query_slots(dev, wq->real, wq->family_index, all_dropped_queries);
    }
    auto& tel = LayerRuntime::instance().telemetry();
    tel.submits.fetch_add(1, std::memory_order_relaxed);
    tel.last_submit_res.store(static_cast<int32_t>(res), std::memory_order_relaxed);
    if (res != VK_SUCCESS || LayerRuntime::instance().consume_post_thaw_trace()) {
        uint32_t wcnt = (submitCount > 0) ? pSubmits[0].waitSemaphoreInfoCount : 0;
        uint32_t ccnt = (submitCount > 0) ? pSubmits[0].commandBufferInfoCount : 0;
        uint32_t scnt = (submitCount > 0) ? pSubmits[0].signalSemaphoreInfoCount : 0;
        SQR_LOG_INFO("[TRACE] vkQueueSubmit2(q=%p, count=%u, s0[w=%u cb=%u sig=%u], fence=%p) -> VkResult=%d",
                     static_cast<void*>(queue), submitCount, wcnt, ccnt, scnt,
                     static_cast<void*>(fence), static_cast<int>(res));
    }
    return res;
}

static void record_sparse_memory_bind(std::vector<VkSparseMemoryBind>& list, const VkSparseMemoryBind& bind) {
    // Coalesce exact-matching offset+size entries so repeated tile streaming stays bounded
    for (auto& existing : list) {
        if (existing.resourceOffset == bind.resourceOffset &&
            existing.size == bind.size &&
            existing.flags == bind.flags) {
            existing = bind;
            return;
        }
    }
    list.push_back(bind);
}

static void record_sparse_image_bind(std::vector<VkSparseImageMemoryBind>& list, const VkSparseImageMemoryBind& bind) {
    for (auto& existing : list) {
        if (existing.subresource.aspectMask == bind.subresource.aspectMask &&
            existing.subresource.mipLevel == bind.subresource.mipLevel &&
            existing.subresource.arrayLayer == bind.subresource.arrayLayer &&
            existing.offset.x == bind.offset.x &&
            existing.offset.y == bind.offset.y &&
            existing.offset.z == bind.offset.z &&
            existing.extent.width == bind.extent.width &&
            existing.extent.height == bind.extent.height &&
            existing.extent.depth == bind.extent.depth &&
            existing.flags == bind.flags) {
            existing = bind;
            return;
        }
    }
    list.push_back(bind);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkQueueBindSparse(
    VkQueue queue, uint32_t bindInfoCount, const VkBindSparseInfo* pBindInfo, VkFence fence) {
    auto* wq = unwrap_queue(queue);
    auto& dev = *wq->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    if (!dev.dispatch.QueueBindSparse) {
        return VK_ERROR_FEATURE_NOT_PRESENT;
    }

    std::vector<VkBindSparseInfo> translated(bindInfoCount);
    std::vector<std::vector<VkSemaphore>> wait_sems(bindInfoCount);
    std::vector<std::vector<VkSemaphore>> sig_sems(bindInfoCount);
    std::vector<std::vector<VkSparseBufferMemoryBindInfo>> buf_infos(bindInfoCount);
    std::vector<std::vector<std::vector<VkSparseMemoryBind>>> buf_binds(bindInfoCount);
    std::vector<std::vector<VkSparseImageOpaqueMemoryBindInfo>> img_opaque_infos(bindInfoCount);
    std::vector<std::vector<std::vector<VkSparseMemoryBind>>> img_opaque_binds(bindInfoCount);
    std::vector<std::vector<VkSparseImageMemoryBindInfo>> img_infos(bindInfoCount);
    std::vector<std::vector<std::vector<VkSparseImageMemoryBind>>> img_binds(bindInfoCount);
    VkFence real_fence = VK_NULL_HANDLE;

    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_fence = translate_handle(dev.fences, fence);
        for (uint32_t i = 0; i < bindInfoCount; ++i) {
            const auto& src = pBindInfo[i];
            translated[i] = src;

            // Wait semaphores
            for (uint32_t j = 0; j < src.waitSemaphoreCount; ++j) {
                VkSemaphore app_sem = src.pWaitSemaphores[j];
                auto sit = dev.semaphores.find(app_sem);
                if (sit != dev.semaphores.end()) {
                    if (sit->second.semaphore_type == VK_SEMAPHORE_TYPE_BINARY) {
                        sit->second.binary_signaled = false;
                    }
                    if (sit->second.acquired_pending) {
                        sit->second.acquired_pending = false;
                        continue;
                    }
                }
                wait_sems[i].push_back(translate_handle(dev.semaphores, app_sem));
            }
            translated[i].waitSemaphoreCount = static_cast<uint32_t>(wait_sems[i].size());
            translated[i].pWaitSemaphores = wait_sems[i].empty() ? nullptr : wait_sems[i].data();

            // Buffer sparse binds
            buf_infos[i].resize(src.bufferBindCount);
            buf_binds[i].resize(src.bufferBindCount);
            for (uint32_t j = 0; j < src.bufferBindCount; ++j) {
                const auto& sb = src.pBufferBinds[j];
                auto bit = dev.buffers.find(sb.buffer);
                buf_infos[i][j].buffer = translate_handle(dev.buffers, sb.buffer);
                buf_binds[i][j].resize(sb.bindCount);
                for (uint32_t k = 0; k < sb.bindCount; ++k) {
                    VkSparseMemoryBind app_bind = sb.pBinds[k];
                    if (bit != dev.buffers.end()) {
                        record_sparse_memory_bind(bit->second.sparse_binds, app_bind);
                    }
                    VkSparseMemoryBind real_bind = app_bind;
                    real_bind.memory = translate_handle(dev.allocations, app_bind.memory);
                    buf_binds[i][j][k] = real_bind;
                }
                buf_infos[i][j].bindCount = sb.bindCount;
                buf_infos[i][j].pBinds = buf_binds[i][j].empty() ? nullptr : buf_binds[i][j].data();
            }
            translated[i].pBufferBinds = buf_infos[i].empty() ? nullptr : buf_infos[i].data();

            // Image opaque sparse binds
            img_opaque_infos[i].resize(src.imageOpaqueBindCount);
            img_opaque_binds[i].resize(src.imageOpaqueBindCount);
            for (uint32_t j = 0; j < src.imageOpaqueBindCount; ++j) {
                const auto& io = src.pImageOpaqueBinds[j];
                auto iit = dev.images.find(io.image);
                img_opaque_infos[i][j].image = translate_handle(dev.images, io.image);
                img_opaque_binds[i][j].resize(io.bindCount);
                for (uint32_t k = 0; k < io.bindCount; ++k) {
                    VkSparseMemoryBind app_bind = io.pBinds[k];
                    if (iit != dev.images.end()) {
                        record_sparse_memory_bind(iit->second.sparse_opaque_binds, app_bind);
                    }
                    VkSparseMemoryBind real_bind = app_bind;
                    real_bind.memory = translate_handle(dev.allocations, app_bind.memory);
                    img_opaque_binds[i][j][k] = real_bind;
                }
                img_opaque_infos[i][j].bindCount = io.bindCount;
                img_opaque_infos[i][j].pBinds = img_opaque_binds[i][j].empty() ? nullptr : img_opaque_binds[i][j].data();
            }
            translated[i].pImageOpaqueBinds = img_opaque_infos[i].empty() ? nullptr : img_opaque_infos[i].data();

            // Image tiled sparse binds
            img_infos[i].resize(src.imageBindCount);
            img_binds[i].resize(src.imageBindCount);
            for (uint32_t j = 0; j < src.imageBindCount; ++j) {
                const auto& im = src.pImageBinds[j];
                auto iit = dev.images.find(im.image);
                img_infos[i][j].image = translate_handle(dev.images, im.image);
                img_binds[i][j].resize(im.bindCount);
                for (uint32_t k = 0; k < im.bindCount; ++k) {
                    VkSparseImageMemoryBind app_bind = im.pBinds[k];
                    if (iit != dev.images.end()) {
                        record_sparse_image_bind(iit->second.sparse_image_binds, app_bind);
                    }
                    VkSparseImageMemoryBind real_bind = app_bind;
                    real_bind.memory = translate_handle(dev.allocations, app_bind.memory);
                    img_binds[i][j][k] = real_bind;
                }
                img_infos[i][j].bindCount = im.bindCount;
                img_infos[i][j].pBinds = img_binds[i][j].empty() ? nullptr : img_binds[i][j].data();
            }
            translated[i].pImageBinds = img_infos[i].empty() ? nullptr : img_infos[i].data();

            // Signal semaphores
            sig_sems[i].resize(src.signalSemaphoreCount);
            for (uint32_t j = 0; j < src.signalSemaphoreCount; ++j) {
                VkSemaphore app_sig = src.pSignalSemaphores[j];
                auto sit = dev.semaphores.find(app_sig);
                if (sit != dev.semaphores.end() && sit->second.semaphore_type == VK_SEMAPHORE_TYPE_BINARY) {
                    sit->second.binary_signaled = true;
                }
                sig_sems[i][j] = translate_handle(dev.semaphores, app_sig);
            }
            translated[i].pSignalSemaphores = sig_sems[i].empty() ? nullptr : sig_sems[i].data();
        }
    }

    return dev.dispatch.QueueBindSparse(wq->real, bindInfoCount, translated.data(), real_fence);
}

// ---------------------------------------------------------------------------
// Memory Hooks (with Persistent Shadow Mapping)
// ---------------------------------------------------------------------------

VKAPI_ATTR VkResult VKAPI_CALL hook_vkAllocateMemory(
    VkDevice device, const VkMemoryAllocateInfo* pAllocateInfo,
    const VkAllocationCallbacks* pAllocator, VkDeviceMemory* pMemory) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    // Translate any VkMemoryDedicatedAllocateInfo in pAllocateInfo->pNext without mutating caller memory
    VkMemoryAllocateInfo alloc_copy = *pAllocateInfo;
    VkMemoryDedicatedAllocateInfo dedicated_copy{};
    VkImage app_dedicated_image = VK_NULL_HANDLE;
    VkBuffer app_dedicated_buffer = VK_NULL_HANDLE;
    bool has_dedicated = false;
    std::vector<VkBaseOutStructure*> cloned_chain;
    // If pNext contains a VkMemoryDedicatedAllocateInfo, shallow-clone just the pNext nodes up to and including it
    {
        const auto* cur = static_cast<const VkBaseInStructure*>(pAllocateInfo->pNext);
        while (cur) {
            if (cur->sType == VK_STRUCTURE_TYPE_MEMORY_DEDICATED_ALLOCATE_INFO) {
                has_dedicated = true;
                dedicated_copy = *reinterpret_cast<const VkMemoryDedicatedAllocateInfo*>(cur);
                app_dedicated_image = dedicated_copy.image;
                app_dedicated_buffer = dedicated_copy.buffer;
                break;
            }
            cur = cur->pNext;
        }
    }
    std::vector<std::vector<uint8_t>> pnext_storage;
    if (has_dedicated) {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dedicated_copy.image = translate_handle(dev.images, dedicated_copy.image);
        dedicated_copy.buffer = translate_handle(dev.buffers, dedicated_copy.buffer);
        // Rebuild pNext links preserving all other structs; if dedicated is first, point directly
        if (pAllocateInfo->pNext &&
            static_cast<const VkBaseInStructure*>(pAllocateInfo->pNext)->sType ==
                VK_STRUCTURE_TYPE_MEMORY_DEDICATED_ALLOCATE_INFO) {
            alloc_copy.pNext = &dedicated_copy;
        } else {
            // Walk chain and copy intermediate known headers? Better: temporarily patch only if direct,
            // otherwise place dedicated_copy at head and skip original dedicated node by linking around it
            // only if simple. To stay completely general without knowing arbitrary struct sizes:
            // link dedicated_copy->pNext = orig_dedicated->pNext, and if there are preceding nodes,
            // handle common preceding nodes (VkMemoryAllocateFlagsInfo, VkExportMemoryAllocateInfo, VkImportMemoryFdInfoKHR).
            const auto* cur = static_cast<const VkBaseInStructure*>(pAllocateInfo->pNext);
            const void* prev_next = nullptr;
            bool rebuilt = true;
            // Collect nodes before dedicated
            std::vector<const VkBaseInStructure*> before;
            while (cur && cur->sType != VK_STRUCTURE_TYPE_MEMORY_DEDICATED_ALLOCATE_INFO) {
                before.push_back(cur);
                cur = cur->pNext;
            }
            const void* after_dedicated = cur ? cur->pNext : nullptr;
            dedicated_copy.pNext = after_dedicated;
            const void* tail = &dedicated_copy;
            for (auto it = before.rbegin(); it != before.rend(); ++it) {
                const auto* node = *it;
                size_t sz = 0;
                if (node->sType == VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_FLAGS_INFO) {
                    sz = sizeof(VkMemoryAllocateFlagsInfo);
                } else if (node->sType == VK_STRUCTURE_TYPE_EXPORT_MEMORY_ALLOCATE_INFO) {
                    sz = sizeof(VkExportMemoryAllocateInfo);
                } else if (node->sType == VK_STRUCTURE_TYPE_IMPORT_MEMORY_FD_INFO_KHR) {
                    sz = sizeof(VkImportMemoryFdInfoKHR);
                } else if (node->sType == VK_STRUCTURE_TYPE_MEMORY_PRIORITY_ALLOCATE_INFO_EXT) {
                    sz = sizeof(VkMemoryPriorityAllocateInfoEXT);
                } else if (node->sType == VK_STRUCTURE_TYPE_MEMORY_OPAQUE_CAPTURE_ADDRESS_ALLOCATE_INFO) {
                    sz = sizeof(VkMemoryOpaqueCaptureAddressAllocateInfo);
                } else {
                    rebuilt = false;
                    break;
                }
                pnext_storage.emplace_back(sz);
                std::memcpy(pnext_storage.back().data(), node, sz);
                auto* out_hdr = reinterpret_cast<VkBaseOutStructure*>(pnext_storage.back().data());
                out_hdr->pNext = const_cast<VkBaseOutStructure*>(static_cast<const VkBaseOutStructure*>(tail));
                tail = out_hdr;
            }
            if (rebuilt) {
                alloc_copy.pNext = tail;
            } else {
                // Fallback: mutate in-place temporarily (rare unknown pNext preceding dedicated)
                alloc_copy.pNext = &dedicated_copy;
            }
            (void)prev_next;
        }
    }

    // Inject DEVICE_ADDRESS_CAPTURE_REPLAY_BIT for non-imported allocations when capture/replay is enabled
    VkMemoryAllocateFlagsInfo injected_flags_info{};
    VkMemoryAllocateFlags* existing_flags_ptr = nullptr;
    VkMemoryAllocateFlags orig_existing_flags = 0;
    VkMemoryAllocateFlags effective_alloc_flags = 0;
    bool has_external_import = false;
    {
        const auto* cur = static_cast<const VkBaseInStructure*>(alloc_copy.pNext);
        while (cur) {
            if (cur->sType == VK_STRUCTURE_TYPE_IMPORT_MEMORY_FD_INFO_KHR ||
                cur->sType == VK_STRUCTURE_TYPE_IMPORT_MEMORY_HOST_POINTER_INFO_EXT) {
                has_external_import = true;
            } else if (cur->sType == VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_FLAGS_INFO) {
                existing_flags_ptr = &const_cast<VkMemoryAllocateFlagsInfo*>(
                                          reinterpret_cast<const VkMemoryAllocateFlagsInfo*>(cur))
                                          ->flags;
                orig_existing_flags = *existing_flags_ptr;
                effective_alloc_flags = orig_existing_flags;
            }
            cur = cur->pNext;
        }
    }
    if (dev.bda_capture_replay_enabled && !has_external_import) {
        const VkMemoryAllocateFlags cr_bits =
            VK_MEMORY_ALLOCATE_DEVICE_ADDRESS_BIT | VK_MEMORY_ALLOCATE_DEVICE_ADDRESS_CAPTURE_REPLAY_BIT;
        if (existing_flags_ptr) {
            *existing_flags_ptr |= cr_bits;
            effective_alloc_flags = *existing_flags_ptr;
        } else {
            injected_flags_info.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_FLAGS_INFO;
            injected_flags_info.pNext = alloc_copy.pNext;
            injected_flags_info.flags = cr_bits;
            alloc_copy.pNext = &injected_flags_info;
            effective_alloc_flags = cr_bits;
        }
    }

    VkDeviceMemory real_mem = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.AllocateMemory(wdev->real, &alloc_copy, pAllocator, &real_mem);
    if (existing_flags_ptr) {
        *existing_flags_ptr = orig_existing_flags;
    }
    if (res != VK_SUCCESS || !pAllocateInfo || !pMemory) {
        return res;
    }

    VkDeviceMemory vh = alloc_virtual_handle<VkDeviceMemory>();
    MemoryAllocationRecord rec{};
    rec.app_handle = vh;
    rec.real_handle = real_mem;
    rec.size = pAllocateInfo->allocationSize;
    rec.memory_type_index = pAllocateInfo->memoryTypeIndex;
    rec.allocate_flags = effective_alloc_flags;
    rec.dedicated_image = app_dedicated_image;
    rec.dedicated_buffer = app_dedicated_buffer;
    if (rec.memory_type_index < dev.memory_properties.memoryTypeCount) {
        rec.property_flags = dev.memory_properties.memoryTypes[rec.memory_type_index].propertyFlags;
    }
    rec.is_device_local = (rec.property_flags & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT) != 0;
    rec.is_host_visible = (rec.property_flags & VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT) != 0;
    rec.is_host_coherent = (rec.property_flags & VK_MEMORY_PROPERTY_HOST_COHERENT_BIT) != 0;

    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.allocations[vh] = std::move(rec);
    }
    *pMemory = vh;

    SQR_LOG_DEBUG("vkAllocateMemory: handle=%p (real=%p) size=%llu type=%u flags=0x%x",
                  static_cast<void*>(vh),
                  static_cast<void*>(real_mem),
                  static_cast<unsigned long long>(pAllocateInfo->allocationSize),
                  pAllocateInfo->memoryTypeIndex,
                  static_cast<unsigned>(rec.property_flags));
    return VK_SUCCESS;
}

VKAPI_ATTR void VKAPI_CALL hook_vkFreeMemory(
    VkDevice device, VkDeviceMemory memory, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkDeviceMemory real_mem = memory;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.allocations.find(memory);
        if (it != dev.allocations.end()) {
            real_mem = it->second.real_handle;
            unmap_direct_alias(it->second);
            if (it->second.real_mapped_ptr && dev.dispatch.UnmapMemory && !dev.torn_down_for_freeze) {
                dev.dispatch.UnmapMemory(wdev->real, real_mem);
                it->second.real_mapped_ptr = nullptr;
            }
            free_shadow_buffer(it->second);
            dev.allocations.erase(it);
        }
    }

    if (dev.dispatch.FreeMemory && !dev.torn_down_for_freeze) {
        dev.dispatch.FreeMemory(wdev->real, real_mem, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkMapMemory(
    VkDevice device, VkDeviceMemory memory, VkDeviceSize offset, VkDeviceSize size,
    VkMemoryMapFlags flags, void** ppData) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::lock_guard<std::mutex> lock(dev.state_mutex);
    auto it = dev.allocations.find(memory);
    if (it == dev.allocations.end()) {
        return dev.dispatch.MapMemory(wdev->real, memory, offset, size, flags, ppData);
    }

    auto& rec = it->second;
    if (!rec.real_mapped_ptr) {
        VkResult res = dev.dispatch.MapMemory(wdev->real, rec.real_handle, 0, rec.size, flags, &rec.real_mapped_ptr);
        if (res != VK_SUCCESS || !rec.real_mapped_ptr) {
            return res;
        }
    }

    // Zero-overhead direct mapping during normal execution: return real_mapped_ptr directly
    // (avoiding per-submit memcpy overhead and multi-threaded staging races). If a FREEZE
    // later occurs while mapped, teardown_device_for_criu pins an anonymous host RAM mapping
    // at this exact virtual address via mmap(MAP_FIXED) and transitions it into shadow mode.
    rec.is_mapped = true;
    rec.mapped_offset = offset;
    rec.mapped_size = (size == VK_WHOLE_SIZE) ? (rec.size - offset) : size;
    if (ppData) {
        void* base = rec.direct_alias_ptr ? rec.direct_alias_ptr
                                          : (rec.shadow_ptr ? rec.shadow_ptr : rec.real_mapped_ptr);
        *ppData = static_cast<uint8_t*>(base) + offset;
    }
    return VK_SUCCESS;
}

VKAPI_ATTR void VKAPI_CALL hook_vkUnmapMemory(VkDevice device, VkDeviceMemory memory) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::lock_guard<std::mutex> lock(dev.state_mutex);
    auto it = dev.allocations.find(memory);
    if (it == dev.allocations.end()) {
        if (!dev.torn_down_for_freeze) {
            dev.dispatch.UnmapMemory(wdev->real, memory);
        }
        return;
    }

    auto& rec = it->second;
    unmap_direct_alias(rec);
    if (rec.real_mapped_ptr && !dev.torn_down_for_freeze) {
        if (rec.shadow_ptr) {
            std::memcpy(rec.real_mapped_ptr, rec.shadow_ptr, static_cast<size_t>(rec.size));
            if (!rec.is_host_coherent && dev.dispatch.FlushMappedMemoryRanges) {
                VkMappedMemoryRange range{};
                range.sType = VK_STRUCTURE_TYPE_MAPPED_MEMORY_RANGE;
                range.memory = rec.real_handle;
                range.offset = 0;
                range.size = VK_WHOLE_SIZE;
                dev.dispatch.FlushMappedMemoryRanges(wdev->real, 1, &range);
            }
        }
        dev.dispatch.UnmapMemory(wdev->real, rec.real_handle);
        rec.real_mapped_ptr = nullptr;
    }
    free_shadow_buffer(rec);
    rec.is_mapped = false;
    rec.mapped_offset = 0;
    rec.mapped_size = 0;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkMapMemory2(
    VkDevice device, const VkMemoryMapInfoKHR* pMemoryMapInfo, void** ppData) {
    if (!pMemoryMapInfo) {
        return VK_ERROR_MEMORY_MAP_FAILED;
    }
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    // Preserve VK_EXT_map_memory_placed (VkMemoryMapPlacedInfoEXT + VK_MEMORY_MAP_PLACED_BIT_EXT)
    // used heavily by VKD3D-Proton (DirectX 12) so placed GPU mappings land at exact requested VAs!
    void* placed_addr = nullptr;
    const auto* cur = static_cast<const VkBaseInStructure*>(pMemoryMapInfo->pNext);
    while (cur) {
        if (cur->sType == VK_STRUCTURE_TYPE_MEMORY_MAP_PLACED_INFO_EXT) {
            placed_addr = reinterpret_cast<const VkMemoryMapPlacedInfoEXT*>(cur)->pPlacedAddress;
            break;
        }
        cur = cur->pNext;
    }

    if (placed_addr == nullptr && pMemoryMapInfo->flags == 0) {
        return hook_vkMapMemory(
            device, pMemoryMapInfo->memory, pMemoryMapInfo->offset, pMemoryMapInfo->size, 0, ppData);
    }

    std::lock_guard<std::mutex> lock(dev.state_mutex);
    auto it = dev.allocations.find(pMemoryMapInfo->memory);
    if (it == dev.allocations.end()) {
        if (dev.dispatch.MapMemory2) {
            return dev.dispatch.MapMemory2(wdev->real, pMemoryMapInfo, ppData);
        }
        return dev.dispatch.MapMemory(
            wdev->real, pMemoryMapInfo->memory, pMemoryMapInfo->offset, pMemoryMapInfo->size,
            pMemoryMapInfo->flags, ppData);
    }

    auto& rec = it->second;
    VkMemoryMapInfoKHR translated = *pMemoryMapInfo;
    translated.memory = rec.real_handle;

    void* mapped_ptr = nullptr;
    VkResult res = VK_ERROR_MEMORY_MAP_FAILED;
    if (dev.dispatch.MapMemory2) {
        res = dev.dispatch.MapMemory2(wdev->real, &translated, &mapped_ptr);
    } else {
        res = dev.dispatch.MapMemory(
            wdev->real, rec.real_handle, translated.offset, translated.size, translated.flags, &mapped_ptr);
    }
    if (res != VK_SUCCESS) {
        return res;
    }
    rec.is_mapped = true;
    rec.real_mapped_ptr = mapped_ptr;
    rec.placed_address = placed_addr;
    rec.map_flags = pMemoryMapInfo->flags;
    rec.mapped_offset = pMemoryMapInfo->offset;
    rec.mapped_size = (pMemoryMapInfo->size == VK_WHOLE_SIZE) ? (rec.size - pMemoryMapInfo->offset) : pMemoryMapInfo->size;
    if (ppData) {
        *ppData = mapped_ptr;
    }
    return VK_SUCCESS;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkUnmapMemory2(
    VkDevice device, const VkMemoryUnmapInfoKHR* pMemoryUnmapInfo) {
    if (!pMemoryUnmapInfo) {
        return VK_SUCCESS;
    }
    if (pMemoryUnmapInfo->flags == 0) {
        hook_vkUnmapMemory(device, pMemoryUnmapInfo->memory);
        return VK_SUCCESS;
    }

    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::lock_guard<std::mutex> lock(dev.state_mutex);
    auto it = dev.allocations.find(pMemoryUnmapInfo->memory);
    if (it == dev.allocations.end()) {
        if (!dev.torn_down_for_freeze && dev.dispatch.UnmapMemory2) {
            return dev.dispatch.UnmapMemory2(wdev->real, pMemoryUnmapInfo);
        }
        return VK_SUCCESS;
    }
    auto& rec = it->second;
    unmap_direct_alias(rec);
    VkResult res = VK_SUCCESS;
    if (rec.real_mapped_ptr && !dev.torn_down_for_freeze) {
        if (dev.dispatch.UnmapMemory2) {
            VkMemoryUnmapInfoKHR translated = *pMemoryUnmapInfo;
            translated.memory = rec.real_handle;
            res = dev.dispatch.UnmapMemory2(wdev->real, &translated);
        } else {
            dev.dispatch.UnmapMemory(wdev->real, rec.real_handle);
        }
        rec.real_mapped_ptr = nullptr;
    }
    free_shadow_buffer(rec);
    rec.is_mapped = false;
    rec.placed_address = nullptr;
    rec.map_flags = 0;
    rec.mapped_offset = 0;
    rec.mapped_size = 0;
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkFlushMappedMemoryRanges(
    VkDevice device, uint32_t memoryRangeCount, const VkMappedMemoryRange* pMemoryRanges) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::vector<VkMappedMemoryRange> ranges(pMemoryRanges, pMemoryRanges + memoryRangeCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (auto& r : ranges) {
            auto it = dev.allocations.find(r.memory);
            if (it != dev.allocations.end()) {
                auto& rec = it->second;
                if (rec.shadow_ptr && rec.real_mapped_ptr) {
                    VkDeviceSize copy_size = (r.size == VK_WHOLE_SIZE) ? (rec.size - r.offset) : r.size;
                    std::memcpy(
                        static_cast<uint8_t*>(rec.real_mapped_ptr) + r.offset,
                        static_cast<uint8_t*>(rec.shadow_ptr) + r.offset,
                        static_cast<size_t>(copy_size));
                }
                r.memory = rec.real_handle;
            }
        }
    }
    return dev.dispatch.FlushMappedMemoryRanges(wdev->real, memoryRangeCount, ranges.data());
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkInvalidateMappedMemoryRanges(
    VkDevice device, uint32_t memoryRangeCount, const VkMappedMemoryRange* pMemoryRanges) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::vector<VkMappedMemoryRange> ranges(pMemoryRanges, pMemoryRanges + memoryRangeCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (auto& r : ranges) {
            r.memory = translate_handle(dev.allocations, r.memory);
        }
    }
    VkResult res = dev.dispatch.InvalidateMappedMemoryRanges(wdev->real, memoryRangeCount, ranges.data());
    if (res == VK_SUCCESS) {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (uint32_t i = 0; i < memoryRangeCount; ++i) {
            auto it = dev.allocations.find(pMemoryRanges[i].memory);
            if (it != dev.allocations.end() && it->second.shadow_ptr && it->second.real_mapped_ptr) {
                auto& rec = it->second;
                VkDeviceSize off = pMemoryRanges[i].offset;
                VkDeviceSize sz = (pMemoryRanges[i].size == VK_WHOLE_SIZE) ? (rec.size - off) : pMemoryRanges[i].size;
                std::memcpy(
                    static_cast<uint8_t*>(rec.shadow_ptr) + off,
                    static_cast<uint8_t*>(rec.real_mapped_ptr) + off,
                    static_cast<size_t>(sz));
            }
        }
    }
    return res;
}

// ---------------------------------------------------------------------------
// Buffer, Image, ImageView, Sampler Hooks
// ---------------------------------------------------------------------------

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateBuffer(
    VkDevice device, const VkBufferCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkBuffer* pBuffer) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkBufferCreateInfo bci = *pCreateInfo;
    if (dev.bda_capture_replay_enabled && (bci.usage & VK_BUFFER_USAGE_SHADER_DEVICE_ADDRESS_BIT)) {
        bci.flags |= VK_BUFFER_CREATE_DEVICE_ADDRESS_CAPTURE_REPLAY_BIT;
    }
    if (dev.desc_buf_capture_replay_enabled) {
        bci.flags |= VK_BUFFER_CREATE_DESCRIPTOR_BUFFER_CAPTURE_REPLAY_BIT_EXT;
    }

    VkBuffer real_buf = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateBuffer(wdev->real, &bci, pAllocator, &real_buf);
    if (res == VK_SUCCESS && pCreateInfo && pBuffer) {
        VkBuffer vh = alloc_virtual_handle<VkBuffer>();
        BufferRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_buf;
        rec.create_info = bci;
        rec.create_info.pNext = nullptr;
        if (pCreateInfo->pQueueFamilyIndices && pCreateInfo->queueFamilyIndexCount > 0) {
            rec.queue_family_indices.assign(
                pCreateInfo->pQueueFamilyIndices,
                pCreateInfo->pQueueFamilyIndices + pCreateInfo->queueFamilyIndexCount);
        }
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.buffers[vh] = std::move(rec);
        *pBuffer = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyBuffer(
    VkDevice device, VkBuffer buffer, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkBuffer real_h = buffer;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.buffers.find(buffer);
        if (it != dev.buffers.end()) {
            real_h = it->second.real_handle;
            dev.buffers.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyBuffer(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR void VKAPI_CALL hook_vkGetBufferMemoryRequirements(
    VkDevice device, VkBuffer buffer, VkMemoryRequirements* pMemoryRequirements) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkBuffer real_h = VK_NULL_HANDLE;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_h = translate_handle(dev.buffers, buffer);
    }
    dev.dispatch.GetBufferMemoryRequirements(wdev->real, real_h, pMemoryRequirements);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkBindBufferMemory(
    VkDevice device, VkBuffer buffer, VkDeviceMemory memory, VkDeviceSize memoryOffset) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkBuffer real_buf = buffer;
    VkDeviceMemory real_mem = memory;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_buf = translate_handle(dev.buffers, buffer);
        real_mem = translate_handle(dev.allocations, memory);
        auto it = dev.buffers.find(buffer);
        if (it != dev.buffers.end()) {
            it->second.bound = true;
            it->second.bound_memory = memory;
            it->second.bound_offset = memoryOffset;
        }
    }
    return dev.dispatch.BindBufferMemory(wdev->real, real_buf, real_mem, memoryOffset);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkBindBufferMemory2(
    VkDevice device, uint32_t bindInfoCount, const VkBindBufferMemoryInfo* pBindInfos) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::vector<VkBindBufferMemoryInfo> translated(pBindInfos, pBindInfos + bindInfoCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (uint32_t i = 0; i < bindInfoCount; ++i) {
            auto it = dev.buffers.find(pBindInfos[i].buffer);
            if (it != dev.buffers.end()) {
                it->second.bound = true;
                it->second.bound_memory = pBindInfos[i].memory;
                it->second.bound_offset = pBindInfos[i].memoryOffset;
            }
            translated[i].buffer = translate_handle(dev.buffers, pBindInfos[i].buffer);
            translated[i].memory = translate_handle(dev.allocations, pBindInfos[i].memory);
        }
    }
    return dev.dispatch.BindBufferMemory2(wdev->real, bindInfoCount, translated.data());
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateBufferView(
    VkDevice device, const VkBufferViewCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkBufferView* pView) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkBufferViewCreateInfo translated = *pCreateInfo;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        translated.buffer = translate_handle(dev.buffers, pCreateInfo->buffer);
    }
    VkBufferView real_bv = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateBufferView(wdev->real, &translated, pAllocator, &real_bv);
    if (res == VK_SUCCESS && pView) {
        VkBufferView vh = alloc_virtual_handle<VkBufferView>();
        BufferViewRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_bv;
        rec.create_info = *pCreateInfo;
        rec.create_info.pNext = nullptr;
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.buffer_views[vh] = rec;
        *pView = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyBufferView(
    VkDevice device, VkBufferView bufferView, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkBufferView real_h = bufferView;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.buffer_views.find(bufferView);
        if (it != dev.buffer_views.end()) {
            real_h = it->second.real_handle;
            dev.buffer_views.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze && dev.dispatch.DestroyBufferView) {
        dev.dispatch.DestroyBufferView(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateImage(
    VkDevice device, const VkImageCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkImage* pImage) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkImageCreateInfo ici = *pCreateInfo;
    if (dev.desc_buf_capture_replay_enabled) {
        ici.flags |= VK_IMAGE_CREATE_DESCRIPTOR_BUFFER_CAPTURE_REPLAY_BIT_EXT;
    }

    VkImage real_img = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateImage(wdev->real, &ici, pAllocator, &real_img);
    if (res == VK_SUCCESS && pCreateInfo && pImage) {
        VkImage vh = alloc_virtual_handle<VkImage>();
        ImageRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_img;
        rec.create_info = ici;
        rec.create_info.pNext = nullptr;
        rec.last_known_layout = pCreateInfo->initialLayout;
        if (pCreateInfo->pQueueFamilyIndices && pCreateInfo->queueFamilyIndexCount > 0) {
            rec.queue_family_indices.assign(
                pCreateInfo->pQueueFamilyIndices,
                pCreateInfo->pQueueFamilyIndices + pCreateInfo->queueFamilyIndexCount);
        }
        {
            const auto* cur = static_cast<const VkBaseInStructure*>(pCreateInfo->pNext);
            while (cur) {
                if (cur->sType == VK_STRUCTURE_TYPE_IMAGE_FORMAT_LIST_CREATE_INFO) {
                    const auto* fl = reinterpret_cast<const VkImageFormatListCreateInfo*>(cur);
                    if (fl->pViewFormats && fl->viewFormatCount > 0) {
                        rec.view_formats.assign(fl->pViewFormats, fl->pViewFormats + fl->viewFormatCount);
                    }
                }
                cur = cur->pNext;
            }
        }
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.images[vh] = std::move(rec);
        *pImage = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyImage(
    VkDevice device, VkImage image, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkImage real_h = image;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.images.find(image);
        if (it != dev.images.end()) {
            real_h = it->second.real_handle;
            dev.images.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyImage(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR void VKAPI_CALL hook_vkGetImageMemoryRequirements(
    VkDevice device, VkImage image, VkMemoryRequirements* pMemoryRequirements) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkImage real_h = VK_NULL_HANDLE;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_h = translate_handle(dev.images, image);
    }
    dev.dispatch.GetImageMemoryRequirements(wdev->real, real_h, pMemoryRequirements);
}

VKAPI_ATTR void VKAPI_CALL hook_vkGetImageSubresourceLayout(
    VkDevice device, VkImage image, const VkImageSubresource* pSubresource, VkSubresourceLayout* pLayout) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    VkImage real_h = VK_NULL_HANDLE;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_h = translate_handle(dev.images, image);
    }
    dev.dispatch.GetImageSubresourceLayout(wdev->real, real_h, pSubresource, pLayout);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkBindImageMemory(
    VkDevice device, VkImage image, VkDeviceMemory memory, VkDeviceSize memoryOffset) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkImage real_img = image;
    VkDeviceMemory real_mem = memory;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_img = translate_handle(dev.images, image);
        real_mem = translate_handle(dev.allocations, memory);
        auto it = dev.images.find(image);
        if (it != dev.images.end()) {
            it->second.bound = true;
            it->second.bound_memory = memory;
            it->second.bound_offset = memoryOffset;
        }
    }
    return dev.dispatch.BindImageMemory(wdev->real, real_img, real_mem, memoryOffset);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkBindImageMemory2(
    VkDevice device, uint32_t bindInfoCount, const VkBindImageMemoryInfo* pBindInfos) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::vector<VkBindImageMemoryInfo> translated(pBindInfos, pBindInfos + bindInfoCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (uint32_t i = 0; i < bindInfoCount; ++i) {
            auto it = dev.images.find(pBindInfos[i].image);
            if (it != dev.images.end()) {
                it->second.bound = true;
                it->second.bound_memory = pBindInfos[i].memory;
                it->second.bound_offset = pBindInfos[i].memoryOffset;
            }
            translated[i].image = translate_handle(dev.images, pBindInfos[i].image);
            translated[i].memory = translate_handle(dev.allocations, pBindInfos[i].memory);
        }
    }
    return dev.dispatch.BindImageMemory2(wdev->real, bindInfoCount, translated.data());
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateImageView(
    VkDevice device, const VkImageViewCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkImageView* pView) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkImageViewCreateInfo translated = *pCreateInfo;
    bool is_swapchain_img = false;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.images.find(pCreateInfo->image);
        if (it != dev.images.end()) {
            translated.image = it->second.real_handle;
            is_swapchain_img = it->second.is_swapchain_image;
        }
    }
    if (dev.desc_buf_capture_replay_enabled && !is_swapchain_img) {
        translated.flags |= VK_IMAGE_VIEW_CREATE_DESCRIPTOR_BUFFER_CAPTURE_REPLAY_BIT_EXT;
    }

    VkImageView real_iv = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateImageView(wdev->real, &translated, pAllocator, &real_iv);
    if (res == VK_SUCCESS && pView) {
        VkImageView vh = alloc_virtual_handle<VkImageView>();
        ImageViewRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_iv;
        rec.create_info = *pCreateInfo; // Keep app-facing image handle
        rec.create_info.flags = translated.flags;
        rec.create_info.pNext = nullptr;
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.image_views[vh] = rec;
        *pView = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyImageView(
    VkDevice device, VkImageView imageView, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkImageView real_h = imageView;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.image_views.find(imageView);
        if (it != dev.image_views.end()) {
            real_h = it->second.real_handle;
            dev.image_views.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyImageView(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateSampler(
    VkDevice device, const VkSamplerCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkSampler* pSampler) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkSamplerCreateInfo sci = *pCreateInfo;
    if (dev.desc_buf_capture_replay_enabled) {
        sci.flags |= VK_SAMPLER_CREATE_DESCRIPTOR_BUFFER_CAPTURE_REPLAY_BIT_EXT;
    }

    VkSampler real_samp = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateSampler(wdev->real, &sci, pAllocator, &real_samp);
    if (res == VK_SUCCESS && pCreateInfo && pSampler) {
        VkSampler vh = alloc_virtual_handle<VkSampler>();
        SamplerRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_samp;
        rec.create_info = sci;
        rec.create_info.pNext = nullptr;
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.samplers[vh] = rec;
        *pSampler = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroySampler(
    VkDevice device, VkSampler sampler, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkSampler real_h = sampler;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.samplers.find(sampler);
        if (it != dev.samplers.end()) {
            real_h = it->second.real_handle;
            dev.samplers.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroySampler(wdev->real, real_h, pAllocator);
    }
}

// ---------------------------------------------------------------------------
// Shader, RenderPass, Framebuffer, Descriptor, Pipeline Hooks
// ---------------------------------------------------------------------------

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateShaderModule(
    VkDevice device, const VkShaderModuleCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkShaderModule* pShaderModule) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkShaderModule real_sm = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateShaderModule(wdev->real, pCreateInfo, pAllocator, &real_sm);
    if (res == VK_SUCCESS && pCreateInfo && pShaderModule) {
        VkShaderModule vh = alloc_virtual_handle<VkShaderModule>();
        ShaderModuleRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_sm;
        rec.flags = pCreateInfo->flags;
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        if (pCreateInfo->pCode && pCreateInfo->codeSize >= 4) {
            rec.code = intern_spirv_locked(dev, pCreateInfo->pCode, pCreateInfo->codeSize / 4);
        }
        dev.shader_modules[vh] = std::move(rec);
        *pShaderModule = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyShaderModule(
    VkDevice device, VkShaderModule shaderModule, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkShaderModule real_h = shaderModule;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.shader_modules.find(shaderModule);
        if (it != dev.shader_modules.end()) {
            real_h = it->second.real_handle;
            dev.shader_modules.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyShaderModule(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateRenderPass(
    VkDevice device, const VkRenderPassCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkRenderPass* pRenderPass) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkRenderPass real_rp = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateRenderPass(wdev->real, pCreateInfo, pAllocator, &real_rp);
    if (res == VK_SUCCESS && pCreateInfo && pRenderPass) {
        VkRenderPass vh = alloc_virtual_handle<VkRenderPass>();
        RenderPassRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_rp;
        rec.flags = pCreateInfo->flags;
        if (pCreateInfo->pAttachments) {
            rec.attachments.assign(
                pCreateInfo->pAttachments, pCreateInfo->pAttachments + pCreateInfo->attachmentCount);
        }
        if (pCreateInfo->pSubpasses) {
            rec.subpasses.reserve(pCreateInfo->subpassCount);
            for (uint32_t i = 0; i < pCreateInfo->subpassCount; ++i) {
                const auto& sp = pCreateInfo->pSubpasses[i];
                SubpassRecord srec{};
                srec.flags = sp.flags;
                srec.bind_point = sp.pipelineBindPoint;
                if (sp.pInputAttachments) {
                    srec.input_attachments.assign(sp.pInputAttachments, sp.pInputAttachments + sp.inputAttachmentCount);
                }
                if (sp.pColorAttachments) {
                    srec.color_attachments.assign(sp.pColorAttachments, sp.pColorAttachments + sp.colorAttachmentCount);
                }
                if (sp.pResolveAttachments) {
                    srec.resolve_attachments.assign(
                        sp.pResolveAttachments, sp.pResolveAttachments + sp.colorAttachmentCount);
                }
                if (sp.pDepthStencilAttachment) {
                    srec.has_depth_stencil = true;
                    srec.depth_stencil_attachment = *sp.pDepthStencilAttachment;
                }
                if (sp.pPreserveAttachments) {
                    srec.preserve_attachments.assign(
                        sp.pPreserveAttachments, sp.pPreserveAttachments + sp.preserveAttachmentCount);
                }
                rec.subpasses.push_back(std::move(srec));
            }
        }
        if (pCreateInfo->pDependencies) {
            rec.dependencies.assign(
                pCreateInfo->pDependencies, pCreateInfo->pDependencies + pCreateInfo->dependencyCount);
        }
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.render_passes[vh] = std::move(rec);
        *pRenderPass = vh;
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateRenderPass2(
    VkDevice device, const VkRenderPassCreateInfo2* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkRenderPass* pRenderPass) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    if (!dev.dispatch.CreateRenderPass2) {
        return VK_ERROR_EXTENSION_NOT_PRESENT;
    }
    VkRenderPass real_rp = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateRenderPass2(wdev->real, pCreateInfo, pAllocator, &real_rp);
    if (res == VK_SUCCESS && pCreateInfo && pRenderPass) {
        VkRenderPass vh = alloc_virtual_handle<VkRenderPass>();
        RenderPassRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_rp;
        rec.is_v2 = true;
        rec.flags = pCreateInfo->flags;
        if (pCreateInfo->pAttachments) {
            rec.attachments2.assign(
                pCreateInfo->pAttachments, pCreateInfo->pAttachments + pCreateInfo->attachmentCount);
            for (auto& a : rec.attachments2) a.pNext = nullptr;
        }
        if (pCreateInfo->pSubpasses) {
            rec.subpasses2.reserve(pCreateInfo->subpassCount);
            for (uint32_t i = 0; i < pCreateInfo->subpassCount; ++i) {
                const auto& sp = pCreateInfo->pSubpasses[i];
                SubpassRecord2 srec{};
                srec.flags = sp.flags;
                srec.bind_point = sp.pipelineBindPoint;
                srec.view_mask = sp.viewMask;
                if (sp.pInputAttachments) {
                    srec.input_attachments.assign(
                        sp.pInputAttachments, sp.pInputAttachments + sp.inputAttachmentCount);
                    for (auto& a : srec.input_attachments) a.pNext = nullptr;
                }
                if (sp.pColorAttachments) {
                    srec.color_attachments.assign(
                        sp.pColorAttachments, sp.pColorAttachments + sp.colorAttachmentCount);
                    for (auto& a : srec.color_attachments) a.pNext = nullptr;
                }
                if (sp.pResolveAttachments) {
                    srec.resolve_attachments.assign(
                        sp.pResolveAttachments, sp.pResolveAttachments + sp.colorAttachmentCount);
                    for (auto& a : srec.resolve_attachments) a.pNext = nullptr;
                }
                if (sp.pDepthStencilAttachment) {
                    srec.has_depth_stencil = true;
                    srec.depth_stencil_attachment = *sp.pDepthStencilAttachment;
                    srec.depth_stencil_attachment.pNext = nullptr;
                }
                if (sp.pPreserveAttachments) {
                    srec.preserve_attachments.assign(
                        sp.pPreserveAttachments, sp.pPreserveAttachments + sp.preserveAttachmentCount);
                }
                rec.subpasses2.push_back(std::move(srec));
            }
        }
        if (pCreateInfo->pDependencies) {
            rec.dependencies2.assign(
                pCreateInfo->pDependencies, pCreateInfo->pDependencies + pCreateInfo->dependencyCount);
            for (auto& d : rec.dependencies2) d.pNext = nullptr;
        }
        if (pCreateInfo->pCorrelatedViewMasks && pCreateInfo->correlatedViewMaskCount > 0) {
            rec.correlated_view_masks.assign(
                pCreateInfo->pCorrelatedViewMasks,
                pCreateInfo->pCorrelatedViewMasks + pCreateInfo->correlatedViewMaskCount);
        }
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.render_passes[vh] = std::move(rec);
        *pRenderPass = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyRenderPass(
    VkDevice device, VkRenderPass renderPass, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkRenderPass real_h = renderPass;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.render_passes.find(renderPass);
        if (it != dev.render_passes.end()) {
            real_h = it->second.real_handle;
            dev.render_passes.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyRenderPass(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateFramebuffer(
    VkDevice device, const VkFramebufferCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkFramebuffer* pFramebuffer) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkFramebufferCreateInfo translated = *pCreateInfo;
    std::vector<VkImageView> real_attachments(pCreateInfo->attachmentCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        translated.renderPass = translate_handle(dev.render_passes, pCreateInfo->renderPass);
        for (uint32_t i = 0; i < pCreateInfo->attachmentCount; ++i) {
            real_attachments[i] = translate_handle(dev.image_views, pCreateInfo->pAttachments[i]);
        }
    }
    translated.pAttachments = real_attachments.data();

    VkFramebuffer real_fb = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateFramebuffer(wdev->real, &translated, pAllocator, &real_fb);
    if (res == VK_SUCCESS && pFramebuffer) {
        VkFramebuffer vh = alloc_virtual_handle<VkFramebuffer>();
        FramebufferRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_fb;
        rec.flags = pCreateInfo->flags;
        rec.render_pass = pCreateInfo->renderPass;
        if (pCreateInfo->pAttachments) {
            rec.attachments.assign(
                pCreateInfo->pAttachments, pCreateInfo->pAttachments + pCreateInfo->attachmentCount);
        }
        rec.width = pCreateInfo->width;
        rec.height = pCreateInfo->height;
        rec.layers = pCreateInfo->layers;
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.framebuffers[vh] = std::move(rec);
        *pFramebuffer = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyFramebuffer(
    VkDevice device, VkFramebuffer framebuffer, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkFramebuffer real_h = framebuffer;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.framebuffers.find(framebuffer);
        if (it != dev.framebuffers.end()) {
            real_h = it->second.real_handle;
            dev.framebuffers.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyFramebuffer(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateDescriptorSetLayout(
    VkDevice device, const VkDescriptorSetLayoutCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkDescriptorSetLayout* pSetLayout) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkDescriptorSetLayoutCreateInfo translated = *pCreateInfo;
    std::vector<VkDescriptorSetLayoutBinding> bindings(pCreateInfo->bindingCount);
    std::vector<std::vector<VkSampler>> real_samplers(pCreateInfo->bindingCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (uint32_t i = 0; i < pCreateInfo->bindingCount; ++i) {
            bindings[i] = pCreateInfo->pBindings[i];
            if (bindings[i].pImmutableSamplers && bindings[i].descriptorCount > 0) {
                real_samplers[i].resize(bindings[i].descriptorCount);
                for (uint32_t j = 0; j < bindings[i].descriptorCount; ++j) {
                    real_samplers[i][j] = translate_handle(dev.samplers, bindings[i].pImmutableSamplers[j]);
                }
                bindings[i].pImmutableSamplers = real_samplers[i].data();
            }
        }
    }
    translated.pBindings = bindings.data();

    VkDescriptorSetLayout real_dsl = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateDescriptorSetLayout(wdev->real, &translated, pAllocator, &real_dsl);
    if (res == VK_SUCCESS && pSetLayout) {
        VkDescriptorSetLayout vh = alloc_virtual_handle<VkDescriptorSetLayout>();
        DescriptorSetLayoutRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_dsl;
        rec.flags = pCreateInfo->flags;
        for (uint32_t i = 0; i < pCreateInfo->bindingCount; ++i) {
            DescriptorSetLayoutBindingRecord brec{};
            brec.binding = pCreateInfo->pBindings[i];
            if (pCreateInfo->pBindings[i].pImmutableSamplers && pCreateInfo->pBindings[i].descriptorCount > 0) {
                brec.immutable_samplers.assign(
                    pCreateInfo->pBindings[i].pImmutableSamplers,
                    pCreateInfo->pBindings[i].pImmutableSamplers + pCreateInfo->pBindings[i].descriptorCount);
            }
            brec.binding.pImmutableSamplers = nullptr;
            rec.bindings.push_back(std::move(brec));
        }
        // Snapshot pNext bindless & mutable descriptor type structs used by VKD3D-Proton
        const auto* cur = static_cast<const VkBaseInStructure*>(pCreateInfo->pNext);
        while (cur) {
            if (cur->sType == VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_BINDING_FLAGS_CREATE_INFO) {
                const auto* bf = reinterpret_cast<const VkDescriptorSetLayoutBindingFlagsCreateInfo*>(cur);
                if (bf->pBindingFlags && bf->bindingCount > 0) {
                    rec.binding_flags.assign(bf->pBindingFlags, bf->pBindingFlags + bf->bindingCount);
                }
            } else if (cur->sType == VK_STRUCTURE_TYPE_MUTABLE_DESCRIPTOR_TYPE_CREATE_INFO_EXT) {
                const auto* mt = reinterpret_cast<const VkMutableDescriptorTypeCreateInfoEXT*>(cur);
                if (mt->pMutableDescriptorTypeLists && mt->mutableDescriptorTypeListCount > 0) {
                    rec.mutable_type_lists.resize(mt->mutableDescriptorTypeListCount);
                    for (uint32_t m = 0; m < mt->mutableDescriptorTypeListCount; ++m) {
                        const auto& lst = mt->pMutableDescriptorTypeLists[m];
                        if (lst.pDescriptorTypes && lst.descriptorTypeCount > 0) {
                            rec.mutable_type_lists[m].assign(
                                lst.pDescriptorTypes, lst.pDescriptorTypes + lst.descriptorTypeCount);
                        }
                    }
                }
            }
            cur = cur->pNext;
        }
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.descriptor_set_layouts[vh] = std::move(rec);
        *pSetLayout = vh;
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateDescriptorUpdateTemplate(
    VkDevice device, const VkDescriptorUpdateTemplateCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkDescriptorUpdateTemplate* pDescriptorUpdateTemplate) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    if (!dev.dispatch.CreateDescriptorUpdateTemplate || !pCreateInfo) {
        return VK_ERROR_EXTENSION_NOT_PRESENT;
    }

    VkDescriptorUpdateTemplateCreateInfo translated = *pCreateInfo;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        translated.descriptorSetLayout = translate_handle(dev.descriptor_set_layouts, pCreateInfo->descriptorSetLayout);
        translated.pipelineLayout = translate_handle(dev.pipeline_layouts, pCreateInfo->pipelineLayout);
    }

    VkDescriptorUpdateTemplate real_tmpl = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateDescriptorUpdateTemplate(wdev->real, &translated, pAllocator, &real_tmpl);
    if (res == VK_SUCCESS && pDescriptorUpdateTemplate) {
        VkDescriptorUpdateTemplate vh = alloc_virtual_handle<VkDescriptorUpdateTemplate>();
        DescriptorUpdateTemplateRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_tmpl;
        rec.create_info = *pCreateInfo;
        rec.create_info.pNext = nullptr;
        rec.create_info.pDescriptorUpdateEntries = nullptr;
        if (pCreateInfo->pDescriptorUpdateEntries && pCreateInfo->descriptorUpdateEntryCount > 0) {
            rec.entries.assign(
                pCreateInfo->pDescriptorUpdateEntries,
                pCreateInfo->pDescriptorUpdateEntries + pCreateInfo->descriptorUpdateEntryCount);
        }
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.descriptor_update_templates[vh] = std::move(rec);
        *pDescriptorUpdateTemplate = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyDescriptorUpdateTemplate(
    VkDevice device, VkDescriptorUpdateTemplate descriptorUpdateTemplate, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkDescriptorUpdateTemplate real_h = descriptorUpdateTemplate;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.descriptor_update_templates.find(descriptorUpdateTemplate);
        if (it != dev.descriptor_update_templates.end()) {
            real_h = it->second.real_handle;
            dev.descriptor_update_templates.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze && dev.dispatch.DestroyDescriptorUpdateTemplate) {
        dev.dispatch.DestroyDescriptorUpdateTemplate(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR void VKAPI_CALL hook_vkUpdateDescriptorSetWithTemplate(
    VkDevice device, VkDescriptorSet descriptorSet, VkDescriptorUpdateTemplate descriptorUpdateTemplate,
    const void* pData) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    if (!dev.dispatch.UpdateDescriptorSetWithTemplate || !pData) {
        return;
    }

    VkDescriptorSet real_set = descriptorSet;
    VkDescriptorUpdateTemplate real_tmpl = descriptorUpdateTemplate;
    std::vector<VkDescriptorUpdateTemplateEntry> entries;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_set = translate_handle(dev.descriptor_sets, descriptorSet);
        auto it = dev.descriptor_update_templates.find(descriptorUpdateTemplate);
        if (it != dev.descriptor_update_templates.end()) {
            real_tmpl = it->second.real_handle;
            entries = it->second.entries;
        }
    }

    if (entries.empty()) {
        dev.dispatch.UpdateDescriptorSetWithTemplate(wdev->real, real_set, real_tmpl, pData);
        return;
    }

    // Compute buffer span needed to copy & translate non-dispatchable handles safely
    size_t max_end = 0;
    for (const auto& e : entries) {
        size_t elem_sz = 0;
        switch (e.descriptorType) {
            case VK_DESCRIPTOR_TYPE_SAMPLER:
            case VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER:
            case VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE:
            case VK_DESCRIPTOR_TYPE_STORAGE_IMAGE:
            case VK_DESCRIPTOR_TYPE_INPUT_ATTACHMENT:
                elem_sz = sizeof(VkDescriptorImageInfo);
                break;
            case VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER:
            case VK_DESCRIPTOR_TYPE_STORAGE_BUFFER:
            case VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER_DYNAMIC:
            case VK_DESCRIPTOR_TYPE_STORAGE_BUFFER_DYNAMIC:
                elem_sz = sizeof(VkDescriptorBufferInfo);
                break;
            case VK_DESCRIPTOR_TYPE_UNIFORM_TEXEL_BUFFER:
            case VK_DESCRIPTOR_TYPE_STORAGE_TEXEL_BUFFER:
                elem_sz = sizeof(VkBufferView);
                break;
            case VK_DESCRIPTOR_TYPE_INLINE_UNIFORM_BLOCK:
                elem_sz = 1;
                break;
            default:
                elem_sz = 8;
                break;
        }
        size_t span = (e.descriptorCount > 0)
                          ? (e.offset + (e.descriptorCount - 1) * e.stride + elem_sz)
                          : e.offset;
        if (span > max_end) max_end = span;
    }

    std::vector<uint8_t> translated_data(max_end);
    if (max_end > 0) {
        std::memcpy(translated_data.data(), pData, max_end);
    }

    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto sit = dev.descriptor_sets.find(descriptorSet);
        for (const auto& e : entries) {
            DescriptorWriteRecord wrec{};
            wrec.dst_set = descriptorSet;
            wrec.dst_binding = e.dstBinding;
            wrec.dst_array_element = e.dstArrayElement;
            wrec.descriptor_type = e.descriptorType;

            if (e.descriptorType == VK_DESCRIPTOR_TYPE_INLINE_UNIFORM_BLOCK) {
                if (e.descriptorCount > 0 && e.offset + e.descriptorCount <= translated_data.size()) {
                    wrec.inline_uniform_data.assign(
                        translated_data.data() + e.offset,
                        translated_data.data() + e.offset + e.descriptorCount);
                }
            } else {
                for (uint32_t j = 0; j < e.descriptorCount; ++j) {
                    size_t off = e.offset + j * e.stride;
                    switch (e.descriptorType) {
                        case VK_DESCRIPTOR_TYPE_SAMPLER:
                        case VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER:
                        case VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE:
                        case VK_DESCRIPTOR_TYPE_STORAGE_IMAGE:
                        case VK_DESCRIPTOR_TYPE_INPUT_ATTACHMENT: {
                            auto* ii = reinterpret_cast<VkDescriptorImageInfo*>(translated_data.data() + off);
                            wrec.image_infos.push_back(*ii);
                            ii->sampler = translate_handle(dev.samplers, ii->sampler);
                            ii->imageView = translate_handle(dev.image_views, ii->imageView);
                            break;
                        }
                        case VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER:
                        case VK_DESCRIPTOR_TYPE_STORAGE_BUFFER:
                        case VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER_DYNAMIC:
                        case VK_DESCRIPTOR_TYPE_STORAGE_BUFFER_DYNAMIC: {
                            auto* bi = reinterpret_cast<VkDescriptorBufferInfo*>(translated_data.data() + off);
                            wrec.buffer_infos.push_back(*bi);
                            bi->buffer = translate_handle(dev.buffers, bi->buffer);
                            break;
                        }
                        case VK_DESCRIPTOR_TYPE_UNIFORM_TEXEL_BUFFER:
                        case VK_DESCRIPTOR_TYPE_STORAGE_TEXEL_BUFFER: {
                            auto* bv = reinterpret_cast<VkBufferView*>(translated_data.data() + off);
                            wrec.texel_buffer_views.push_back(*bv);
                            *bv = translate_handle(dev.buffer_views, *bv);
                            break;
                        }
                        default:
                            break;
                    }
                }
            }
            if (sit != dev.descriptor_sets.end()) {
                sit->second.writes.push_back(std::move(wrec));
            }
        }
    }

    dev.dispatch.UpdateDescriptorSetWithTemplate(wdev->real, real_set, real_tmpl, translated_data.data());
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreatePrivateDataSlot(
    VkDevice device, const VkPrivateDataSlotCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkPrivateDataSlot* pPrivateDataSlot) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkPrivateDataSlot real_slot = VK_NULL_HANDLE;
    if (dev.dispatch.CreatePrivateDataSlot) {
        VkResult res = dev.dispatch.CreatePrivateDataSlot(wdev->real, pCreateInfo, pAllocator, &real_slot);
        if (res != VK_SUCCESS) return res;
    }
    if (pPrivateDataSlot) {
        VkPrivateDataSlot vh = alloc_virtual_handle<VkPrivateDataSlot>();
        PrivateDataSlotRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_slot;
        rec.flags = pCreateInfo ? pCreateInfo->flags : 0;
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.private_data_slots[vh] = std::move(rec);
        *pPrivateDataSlot = vh;
    }
    return VK_SUCCESS;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyPrivateDataSlot(
    VkDevice device, VkPrivateDataSlot privateDataSlot, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkPrivateDataSlot real_h = VK_NULL_HANDLE;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.private_data_slots.find(privateDataSlot);
        if (it != dev.private_data_slots.end()) {
            real_h = it->second.real_handle;
            dev.private_data_slots.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze && real_h != VK_NULL_HANDLE && dev.dispatch.DestroyPrivateDataSlot) {
        dev.dispatch.DestroyPrivateDataSlot(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkSetPrivateData(
    VkDevice device, VkObjectType objectType, uint64_t objectHandle,
    VkPrivateDataSlot privateDataSlot, uint64_t data) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::lock_guard<std::mutex> lock(dev.state_mutex);
    auto it = dev.private_data_slots.find(privateDataSlot);
    if (it != dev.private_data_slots.end()) {
        it->second.data_by_handle[objectHandle][static_cast<uint32_t>(objectType)] = data;
    }
    return VK_SUCCESS;
}

VKAPI_ATTR void VKAPI_CALL hook_vkGetPrivateData(
    VkDevice device, VkObjectType objectType, uint64_t objectHandle,
    VkPrivateDataSlot privateDataSlot, uint64_t* pData) {
    if (!pData) return;
    *pData = 0;
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::lock_guard<std::mutex> lock(dev.state_mutex);
    auto it = dev.private_data_slots.find(privateDataSlot);
    if (it != dev.private_data_slots.end()) {
        auto hit = it->second.data_by_handle.find(objectHandle);
        if (hit != it->second.data_by_handle.end()) {
            auto tit = hit->second.find(static_cast<uint32_t>(objectType));
            if (tit != hit->second.end()) {
                *pData = tit->second;
            }
        }
    }
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyDescriptorSetLayout(
    VkDevice device, VkDescriptorSetLayout descriptorSetLayout, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkDescriptorSetLayout real_h = descriptorSetLayout;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.descriptor_set_layouts.find(descriptorSetLayout);
        if (it != dev.descriptor_set_layouts.end()) {
            real_h = it->second.real_handle;
            dev.descriptor_set_layouts.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyDescriptorSetLayout(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreatePipelineLayout(
    VkDevice device, const VkPipelineLayoutCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkPipelineLayout* pPipelineLayout) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkPipelineLayoutCreateInfo translated = *pCreateInfo;
    std::vector<VkDescriptorSetLayout> real_layouts(pCreateInfo->setLayoutCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (uint32_t i = 0; i < pCreateInfo->setLayoutCount; ++i) {
            real_layouts[i] = translate_handle(dev.descriptor_set_layouts, pCreateInfo->pSetLayouts[i]);
        }
    }
    translated.pSetLayouts = real_layouts.data();

    VkPipelineLayout real_pl = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreatePipelineLayout(wdev->real, &translated, pAllocator, &real_pl);
    if (res == VK_SUCCESS && pPipelineLayout) {
        VkPipelineLayout vh = alloc_virtual_handle<VkPipelineLayout>();
        PipelineLayoutRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_pl;
        rec.flags = pCreateInfo->flags;
        if (pCreateInfo->pSetLayouts) {
            rec.set_layouts.assign(
                pCreateInfo->pSetLayouts, pCreateInfo->pSetLayouts + pCreateInfo->setLayoutCount);
        }
        if (pCreateInfo->pPushConstantRanges) {
            rec.push_constant_ranges.assign(
                pCreateInfo->pPushConstantRanges,
                pCreateInfo->pPushConstantRanges + pCreateInfo->pushConstantRangeCount);
        }
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.pipeline_layouts[vh] = std::move(rec);
        *pPipelineLayout = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyPipelineLayout(
    VkDevice device, VkPipelineLayout pipelineLayout, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkPipelineLayout real_h = pipelineLayout;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.pipeline_layouts.find(pipelineLayout);
        if (it != dev.pipeline_layouts.end()) {
            real_h = it->second.real_handle;
            dev.pipeline_layouts.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyPipelineLayout(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreatePipelineCache(
    VkDevice device, const VkPipelineCacheCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkPipelineCache* pPipelineCache) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkPipelineCache real_pc = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreatePipelineCache(wdev->real, pCreateInfo, pAllocator, &real_pc);
    if (res == VK_SUCCESS && pCreateInfo && pPipelineCache) {
        VkPipelineCache vh = alloc_virtual_handle<VkPipelineCache>();
        PipelineCacheRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_pc;
        rec.flags = pCreateInfo->flags;
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.pipeline_caches[vh] = rec;
        *pPipelineCache = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyPipelineCache(
    VkDevice device, VkPipelineCache pipelineCache, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkPipelineCache real_h = pipelineCache;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.pipeline_caches.find(pipelineCache);
        if (it != dev.pipeline_caches.end()) {
            real_h = it->second.real_handle;
            dev.pipeline_caches.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyPipelineCache(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateGraphicsPipelines(
    VkDevice device, VkPipelineCache pipelineCache, uint32_t createInfoCount,
    const VkGraphicsPipelineCreateInfo* pCreateInfos, const VkAllocationCallbacks* pAllocator,
    VkPipeline* pPipelines) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkPipelineCache real_cache = VK_NULL_HANDLE;
    std::vector<VkGraphicsPipelineCreateInfo> translated(createInfoCount);
    std::vector<std::vector<VkPipelineShaderStageCreateInfo>> stages_vec(createInfoCount);
    std::vector<VkPipelineLibraryCreateInfoKHR> lib_infos(createInfoCount);
    std::vector<std::vector<VkPipeline>> lib_pipes(createInfoCount);
    std::vector<std::vector<std::vector<uint8_t>>> pnext_storage(createInfoCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_cache = translate_handle(dev.pipeline_caches, pipelineCache);
        for (uint32_t i = 0; i < createInfoCount; ++i) {
            translated[i] = pCreateInfos[i];
            translated[i].layout = translate_handle(dev.pipeline_layouts, pCreateInfos[i].layout);
            translated[i].renderPass = translate_handle(dev.render_passes, pCreateInfos[i].renderPass);
            if (pCreateInfos[i].basePipelineHandle != VK_NULL_HANDLE) {
                translated[i].basePipelineHandle =
                    translate_handle(dev.pipelines, pCreateInfos[i].basePipelineHandle);
            }
            if (pCreateInfos[i].pStages && pCreateInfos[i].stageCount > 0) {
                stages_vec[i].assign(
                    pCreateInfos[i].pStages, pCreateInfos[i].pStages + pCreateInfos[i].stageCount);
                for (auto& st : stages_vec[i]) {
                    st.module = translate_handle(dev.shader_modules, st.module);
                }
                translated[i].pStages = stages_vec[i].data();
            } else {
                translated[i].pStages = nullptr;
            }
            // Translate VkPipelineLibraryCreateInfoKHR::pLibraries ANYWHERE in the pNext chain
            // (DXVK commonly chains VkPipelineCreateFlags2CreateInfoKHR / VkPipelineRenderingCreateInfo
            // / VkGraphicsPipelineLibraryCreateInfoEXT ahead of VkPipelineLibraryCreateInfoKHR).
            std::vector<const VkBaseInStructure*> before;
            const VkPipelineLibraryCreateInfoKHR* orig_pl = nullptr;
            {
                const auto* cur = static_cast<const VkBaseInStructure*>(pCreateInfos[i].pNext);
                while (cur) {
                    if (cur->sType == VK_STRUCTURE_TYPE_PIPELINE_LIBRARY_CREATE_INFO_KHR) {
                        orig_pl = reinterpret_cast<const VkPipelineLibraryCreateInfoKHR*>(cur);
                        break;
                    }
                    before.push_back(cur);
                    cur = cur->pNext;
                }
            }
            if (orig_pl) {
                lib_infos[i] = *orig_pl;
                if (orig_pl->pLibraries && orig_pl->libraryCount > 0) {
                    lib_pipes[i].resize(orig_pl->libraryCount);
                    for (uint32_t l = 0; l < orig_pl->libraryCount; ++l) {
                        lib_pipes[i][l] = translate_handle(dev.pipelines, orig_pl->pLibraries[l]);
                    }
                    lib_infos[i].pLibraries = lib_pipes[i].data();
                }
                if (before.empty()) {
                    translated[i].pNext = &lib_infos[i];
                } else {
                    const void* tail = &lib_infos[i];
                    bool rebuilt = true;
                    auto& storage = pnext_storage[i];
                    storage.reserve(before.size());
                    for (auto it = before.rbegin(); it != before.rend(); ++it) {
                        const auto* node = *it;
                        size_t sz = 0;
                        switch (node->sType) {
                            case VK_STRUCTURE_TYPE_PIPELINE_CREATE_FLAGS_2_CREATE_INFO_KHR:
                                sz = sizeof(VkPipelineCreateFlags2CreateInfoKHR);
                                break;
                            case VK_STRUCTURE_TYPE_PIPELINE_RENDERING_CREATE_INFO:
                                sz = sizeof(VkPipelineRenderingCreateInfo);
                                break;
                            case VK_STRUCTURE_TYPE_GRAPHICS_PIPELINE_LIBRARY_CREATE_INFO_EXT:
                                sz = sizeof(VkGraphicsPipelineLibraryCreateInfoEXT);
                                break;
                            case VK_STRUCTURE_TYPE_PIPELINE_CREATION_FEEDBACK_CREATE_INFO:
                                sz = sizeof(VkPipelineCreationFeedbackCreateInfo);
                                break;
                            case VK_STRUCTURE_TYPE_PIPELINE_ROBUSTNESS_CREATE_INFO_EXT:
                                sz = sizeof(VkPipelineRobustnessCreateInfoEXT);
                                break;
                            case VK_STRUCTURE_TYPE_PIPELINE_DISCARD_RECTANGLE_STATE_CREATE_INFO_EXT:
                                sz = sizeof(VkPipelineDiscardRectangleStateCreateInfoEXT);
                                break;
                            case VK_STRUCTURE_TYPE_PIPELINE_FRAGMENT_SHADING_RATE_STATE_CREATE_INFO_KHR:
                                sz = sizeof(VkPipelineFragmentShadingRateStateCreateInfoKHR);
                                break;
                            case VK_STRUCTURE_TYPE_ATTACHMENT_SAMPLE_COUNT_INFO_AMD:
                                sz = sizeof(VkAttachmentSampleCountInfoAMD);
                                break;
                            case VK_STRUCTURE_TYPE_MULTIVIEW_PER_VIEW_ATTRIBUTES_INFO_NVX:
                                sz = sizeof(VkMultiviewPerViewAttributesInfoNVX);
                                break;
#ifdef VK_KHR_dynamic_rendering_local_read
                            case VK_STRUCTURE_TYPE_RENDERING_INPUT_ATTACHMENT_INDEX_INFO_KHR:
                                sz = sizeof(VkRenderingInputAttachmentIndexInfoKHR);
                                break;
                            case VK_STRUCTURE_TYPE_RENDERING_ATTACHMENT_LOCATION_INFO_KHR:
                                sz = sizeof(VkRenderingAttachmentLocationInfoKHR);
                                break;
#endif
                            default:
                                SQR_LOG_WARN(
                                    "vkCreateGraphicsPipelines: unknown sType=%d before VkPipelineLibraryCreateInfoKHR",
                                    static_cast<int>(node->sType));
                                rebuilt = false;
                                break;
                        }
                        if (!rebuilt) break;
                        storage.emplace_back(sz);
                        std::memcpy(storage.back().data(), node, sz);
                        auto* out_hdr = reinterpret_cast<VkBaseOutStructure*>(storage.back().data());
                        out_hdr->pNext = const_cast<VkBaseOutStructure*>(static_cast<const VkBaseOutStructure*>(tail));
                        tail = out_hdr;
                    }
                    translated[i].pNext = rebuilt ? tail : static_cast<const void*>(&lib_infos[i]);
                }
            }
        }
    }

    std::vector<VkPipeline> real_pipes(createInfoCount, VK_NULL_HANDLE);
    VkResult res = dev.dispatch.CreateGraphicsPipelines(
        wdev->real, real_cache, createInfoCount, translated.data(), pAllocator, real_pipes.data());

    if (pPipelines) {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (uint32_t i = 0; i < createInfoCount; ++i) {
            if (real_pipes[i] == VK_NULL_HANDLE) {
                pPipelines[i] = VK_NULL_HANDLE;
                continue;
            }
            VkPipeline vh = alloc_virtual_handle<VkPipeline>();
            const auto& ci = pCreateInfos[i];
            PipelineRecord rec{};
            rec.app_handle = vh;
            rec.real_handle = real_pipes[i];
            rec.is_compute = false;
            rec.cache = pipelineCache;
            rec.flags = ci.flags;
            rec.layout = ci.layout;
            rec.render_pass = ci.renderPass;
            rec.subpass = ci.subpass;

            for (uint32_t s = 0; s < ci.stageCount; ++s) {
                ShaderStageRecord srec{};
                populate_shader_stage_record_locked(dev, ci.pStages[s], ci.pNext, /*is_compute=*/false, srec);
                rec.stages.push_back(std::move(srec));
            }

            if (ci.pVertexInputState) {
                rec.has_vertex_input = true;
                rec.vi_flags = ci.pVertexInputState->flags;
                if (ci.pVertexInputState->pVertexBindingDescriptions) {
                    rec.vi_bindings.assign(
                        ci.pVertexInputState->pVertexBindingDescriptions,
                        ci.pVertexInputState->pVertexBindingDescriptions +
                            ci.pVertexInputState->vertexBindingDescriptionCount);
                }
                if (ci.pVertexInputState->pVertexAttributeDescriptions) {
                    rec.vi_attributes.assign(
                        ci.pVertexInputState->pVertexAttributeDescriptions,
                        ci.pVertexInputState->pVertexAttributeDescriptions +
                            ci.pVertexInputState->vertexAttributeDescriptionCount);
                }
            }
            if (ci.pInputAssemblyState) {
                rec.has_input_assembly = true;
                rec.input_assembly = *ci.pInputAssemblyState;
                rec.input_assembly.pNext = nullptr;
            }
            if (ci.pTessellationState) {
                rec.has_tessellation = true;
                rec.tessellation = *ci.pTessellationState;
                rec.tessellation.pNext = nullptr;
            }
            if (ci.pViewportState) {
                rec.has_viewport = true;
                rec.vp_flags = ci.pViewportState->flags;
                rec.viewport_count = ci.pViewportState->viewportCount;
                rec.scissor_count = ci.pViewportState->scissorCount;
                if (ci.pViewportState->pViewports) {
                    rec.viewports.assign(
                        ci.pViewportState->pViewports,
                        ci.pViewportState->pViewports + ci.pViewportState->viewportCount);
                }
                if (ci.pViewportState->pScissors) {
                    rec.scissors.assign(
                        ci.pViewportState->pScissors,
                        ci.pViewportState->pScissors + ci.pViewportState->scissorCount);
                }
            }
            if (ci.pRasterizationState) {
                rec.has_rasterization = true;
                rec.rasterization = *ci.pRasterizationState;
                rec.rasterization.pNext = nullptr;
            }
            if (ci.pMultisampleState) {
                rec.has_multisample = true;
                rec.multisample = *ci.pMultisampleState;
                rec.multisample.pNext = nullptr;
                rec.multisample.pSampleMask = nullptr;
                if (ci.pMultisampleState->pSampleMask) {
                    uint32_t words = (static_cast<uint32_t>(ci.pMultisampleState->rasterizationSamples) + 31u) / 32u;
                    rec.sample_masks.assign(
                        ci.pMultisampleState->pSampleMask, ci.pMultisampleState->pSampleMask + words);
                }
            }
            if (ci.pDepthStencilState) {
                rec.has_depth_stencil = true;
                rec.depth_stencil = *ci.pDepthStencilState;
                rec.depth_stencil.pNext = nullptr;
            }
            if (ci.pColorBlendState) {
                rec.has_color_blend = true;
                rec.color_blend = *ci.pColorBlendState;
                rec.color_blend.pNext = nullptr;
                rec.color_blend.pAttachments = nullptr;
                if (ci.pColorBlendState->pAttachments) {
                    rec.color_blend_attachments.assign(
                        ci.pColorBlendState->pAttachments,
                        ci.pColorBlendState->pAttachments + ci.pColorBlendState->attachmentCount);
                }
            }
            if (ci.pDynamicState) {
                rec.has_dynamic_state = true;
                rec.dynamic_flags = ci.pDynamicState->flags;
                if (ci.pDynamicState->pDynamicStates) {
                    rec.dynamic_states.assign(
                        ci.pDynamicState->pDynamicStates,
                        ci.pDynamicState->pDynamicStates + ci.pDynamicState->dynamicStateCount);
                }
            }
            // Capture dynamic rendering, GPL, flags2, and rasterization pNext structs
            {
                const VkPipelineRenderingCreateInfo* pending_rend_info = nullptr;
                const auto* cur = static_cast<const VkBaseInStructure*>(ci.pNext);
                while (cur) {
                    if (cur->sType == VK_STRUCTURE_TYPE_PIPELINE_RENDERING_CREATE_INFO) {
                        pending_rend_info = reinterpret_cast<const VkPipelineRenderingCreateInfo*>(cur);
                    } else if (cur->sType == VK_STRUCTURE_TYPE_GRAPHICS_PIPELINE_LIBRARY_CREATE_INFO_EXT) {
                        const auto* gpl = reinterpret_cast<const VkGraphicsPipelineLibraryCreateInfoEXT*>(cur);
                        rec.has_gpl_info = true;
                        rec.gpl_flags = gpl->flags;
                    } else if (cur->sType == VK_STRUCTURE_TYPE_PIPELINE_LIBRARY_CREATE_INFO_KHR) {
                        const auto* pl = reinterpret_cast<const VkPipelineLibraryCreateInfoKHR*>(cur);
                        if (pl->pLibraries && pl->libraryCount > 0) {
                            rec.library_pipelines.assign(pl->pLibraries, pl->pLibraries + pl->libraryCount);
                        }
                    } else if (cur->sType == VK_STRUCTURE_TYPE_PIPELINE_CREATE_FLAGS_2_CREATE_INFO_KHR) {
                        const auto* f2 = reinterpret_cast<const VkPipelineCreateFlags2CreateInfoKHR*>(cur);
                        rec.has_flags2 = true;
                        rec.flags2 = f2->flags;
                    }
                    cur = cur->pNext;
                }
                // Per Vulkan spec, VkPipelineRenderingCreateInfo is only valid when renderPass == VK_NULL_HANDLE
                // and (not a GPL library, or the library includes FRAGMENT_OUTPUT_INTERFACE_BIT_EXT).
                const bool rend_info_valid =
                    pending_rend_info != nullptr &&
                    ci.renderPass == VK_NULL_HANDLE &&
                    (!rec.has_gpl_info ||
                     (rec.gpl_flags & VK_GRAPHICS_PIPELINE_LIBRARY_FRAGMENT_OUTPUT_INTERFACE_BIT_EXT) != 0);
                if (rend_info_valid) {
                    rec.has_rendering_info = true;
                    rec.rendering_info = *pending_rend_info;
                    rec.rendering_info.pNext = nullptr;
                    if (pending_rend_info->pColorAttachmentFormats &&
                        pending_rend_info->colorAttachmentCount > 0 &&
                        pending_rend_info->colorAttachmentCount <= 32) {
                        rec.rendering_color_formats.assign(
                            pending_rend_info->pColorAttachmentFormats,
                            pending_rend_info->pColorAttachmentFormats +
                                pending_rend_info->colorAttachmentCount);
                    }
                }
                if (ci.pRasterizationState && ci.pRasterizationState->pNext) {
                    const auto* rcur = static_cast<const VkBaseInStructure*>(ci.pRasterizationState->pNext);
                    while (rcur) {
                        if (rcur->sType == VK_STRUCTURE_TYPE_PIPELINE_RASTERIZATION_DEPTH_CLIP_STATE_CREATE_INFO_EXT) {
                            rec.has_depth_clip = true;
                            rec.depth_clip =
                                *reinterpret_cast<const VkPipelineRasterizationDepthClipStateCreateInfoEXT*>(rcur);
                            rec.depth_clip.pNext = nullptr;
                        } else if (rcur->sType ==
                                   VK_STRUCTURE_TYPE_PIPELINE_RASTERIZATION_PROVOKING_VERTEX_STATE_CREATE_INFO_EXT) {
                            rec.has_provoking_vertex = true;
                            rec.provoking_vertex =
                                *reinterpret_cast<const VkPipelineRasterizationProvokingVertexStateCreateInfoEXT*>(
                                    rcur);
                            rec.provoking_vertex.pNext = nullptr;
                        } else if (rcur->sType ==
                                   VK_STRUCTURE_TYPE_PIPELINE_RASTERIZATION_LINE_STATE_CREATE_INFO_EXT) {
                            rec.has_line_state = true;
                            rec.line_state =
                                *reinterpret_cast<const VkPipelineRasterizationLineStateCreateInfoEXT*>(rcur);
                            rec.line_state.pNext = nullptr;
                        }
                        rcur = rcur->pNext;
                    }
                }
            }

            dev.pipelines[vh] = std::move(rec);
            pPipelines[i] = vh;
        }
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateComputePipelines(
    VkDevice device, VkPipelineCache pipelineCache, uint32_t createInfoCount,
    const VkComputePipelineCreateInfo* pCreateInfos, const VkAllocationCallbacks* pAllocator,
    VkPipeline* pPipelines) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkPipelineCache real_cache = VK_NULL_HANDLE;
    std::vector<VkComputePipelineCreateInfo> translated(createInfoCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_cache = translate_handle(dev.pipeline_caches, pipelineCache);
        for (uint32_t i = 0; i < createInfoCount; ++i) {
            translated[i] = pCreateInfos[i];
            translated[i].layout = translate_handle(dev.pipeline_layouts, pCreateInfos[i].layout);
            translated[i].stage.module = translate_handle(dev.shader_modules, pCreateInfos[i].stage.module);
            if (pCreateInfos[i].basePipelineHandle != VK_NULL_HANDLE) {
                translated[i].basePipelineHandle =
                    translate_handle(dev.pipelines, pCreateInfos[i].basePipelineHandle);
            }
        }
    }
    std::vector<VkPipeline> real_pipes(createInfoCount, VK_NULL_HANDLE);
    VkResult res = dev.dispatch.CreateComputePipelines(
        wdev->real, real_cache, createInfoCount, translated.data(), pAllocator, real_pipes.data());

    if (pPipelines) {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (uint32_t i = 0; i < createInfoCount; ++i) {
            if (real_pipes[i] == VK_NULL_HANDLE) {
                pPipelines[i] = VK_NULL_HANDLE;
                continue;
            }
            VkPipeline vh = alloc_virtual_handle<VkPipeline>();
            const auto& ci = pCreateInfos[i];
            PipelineRecord rec{};
            rec.app_handle = vh;
            rec.real_handle = real_pipes[i];
            rec.cache = pipelineCache;
            rec.is_compute = true;
            rec.flags = ci.flags;
            rec.layout = ci.layout;

            ShaderStageRecord srec{};
            populate_shader_stage_record_locked(dev, ci.stage, ci.pNext, /*is_compute=*/true, srec);
            if (ci.pNext) {
                const auto* cur = static_cast<const VkBaseInStructure*>(ci.pNext);
                while (cur) {
                    if (cur->sType == VK_STRUCTURE_TYPE_PIPELINE_CREATE_FLAGS_2_CREATE_INFO_KHR) {
                        const auto* f2 = reinterpret_cast<const VkPipelineCreateFlags2CreateInfoKHR*>(cur);
                        rec.has_flags2 = true;
                        rec.flags2 = f2->flags;
                    }
                    cur = cur->pNext;
                }
            }
            rec.stages.push_back(std::move(srec));
            dev.pipelines[vh] = std::move(rec);
            pPipelines[i] = vh;
        }
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyPipeline(
    VkDevice device, VkPipeline pipeline, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkPipeline real_h = pipeline;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.pipelines.find(pipeline);
        if (it != dev.pipelines.end()) {
            real_h = it->second.real_handle;
            dev.pipelines.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyPipeline(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateDescriptorPool(
    VkDevice device, const VkDescriptorPoolCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkDescriptorPool* pDescriptorPool) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkDescriptorPool real_dp = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateDescriptorPool(wdev->real, pCreateInfo, pAllocator, &real_dp);
    if (res == VK_SUCCESS && pCreateInfo && pDescriptorPool) {
        VkDescriptorPool vh = alloc_virtual_handle<VkDescriptorPool>();
        DescriptorPoolRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_dp;
        rec.flags = pCreateInfo->flags;
        rec.max_sets = pCreateInfo->maxSets;
        if (pCreateInfo->pPoolSizes) {
            rec.pool_sizes.assign(
                pCreateInfo->pPoolSizes, pCreateInfo->pPoolSizes + pCreateInfo->poolSizeCount);
        }
        const auto* cur = static_cast<const VkBaseInStructure*>(pCreateInfo->pNext);
        while (cur) {
            if (cur->sType == VK_STRUCTURE_TYPE_MUTABLE_DESCRIPTOR_TYPE_CREATE_INFO_EXT) {
                const auto* mt = reinterpret_cast<const VkMutableDescriptorTypeCreateInfoEXT*>(cur);
                if (mt->pMutableDescriptorTypeLists && mt->mutableDescriptorTypeListCount > 0) {
                    rec.mutable_type_lists.resize(mt->mutableDescriptorTypeListCount);
                    for (uint32_t m = 0; m < mt->mutableDescriptorTypeListCount; ++m) {
                        const auto& lst = mt->pMutableDescriptorTypeLists[m];
                        if (lst.pDescriptorTypes && lst.descriptorTypeCount > 0) {
                            rec.mutable_type_lists[m].assign(
                                lst.pDescriptorTypes, lst.pDescriptorTypes + lst.descriptorTypeCount);
                        }
                    }
                }
            } else if (cur->sType == VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_INLINE_UNIFORM_BLOCK_CREATE_INFO) {
                const auto* iub = reinterpret_cast<const VkDescriptorPoolInlineUniformBlockCreateInfo*>(cur);
                rec.has_inline_ub_info = true;
                rec.max_inline_ub_bindings = iub->maxInlineUniformBlockBindings;
            }
            cur = cur->pNext;
        }
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.descriptor_pools[vh] = std::move(rec);
        *pDescriptorPool = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyDescriptorPool(
    VkDevice device, VkDescriptorPool descriptorPool, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkDescriptorPool real_h = descriptorPool;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.descriptor_pools.find(descriptorPool);
        if (it != dev.descriptor_pools.end()) {
            real_h = it->second.real_handle;
            dev.descriptor_pools.erase(it);
        }
        for (auto sit = dev.descriptor_sets.begin(); sit != dev.descriptor_sets.end();) {
            if (sit->second.pool == descriptorPool) {
                sit = dev.descriptor_sets.erase(sit);
            } else {
                ++sit;
            }
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyDescriptorPool(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkAllocateDescriptorSets(
    VkDevice device, const VkDescriptorSetAllocateInfo* pAllocateInfo, VkDescriptorSet* pDescriptorSets) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkDescriptorSetAllocateInfo translated = *pAllocateInfo;
    std::vector<VkDescriptorSetLayout> real_layouts(pAllocateInfo->descriptorSetCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        translated.descriptorPool = translate_handle(dev.descriptor_pools, pAllocateInfo->descriptorPool);
        for (uint32_t i = 0; i < pAllocateInfo->descriptorSetCount; ++i) {
            real_layouts[i] = translate_handle(dev.descriptor_set_layouts, pAllocateInfo->pSetLayouts[i]);
        }
    }
    translated.pSetLayouts = real_layouts.data();

    std::vector<VkDescriptorSet> real_sets(pAllocateInfo->descriptorSetCount, VK_NULL_HANDLE);
    VkResult res = dev.dispatch.AllocateDescriptorSets(wdev->real, &translated, real_sets.data());
    if (res == VK_SUCCESS && pDescriptorSets) {
        const uint32_t* var_counts = nullptr;
        uint32_t var_count_len = 0;
        const auto* cur = static_cast<const VkBaseInStructure*>(pAllocateInfo->pNext);
        while (cur) {
            if (cur->sType == VK_STRUCTURE_TYPE_DESCRIPTOR_SET_VARIABLE_DESCRIPTOR_COUNT_ALLOCATE_INFO) {
                const auto* vc = reinterpret_cast<const VkDescriptorSetVariableDescriptorCountAllocateInfo*>(cur);
                var_counts = vc->pDescriptorCounts;
                var_count_len = vc->descriptorSetCount;
                break;
            }
            cur = cur->pNext;
        }
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (uint32_t i = 0; i < pAllocateInfo->descriptorSetCount; ++i) {
            VkDescriptorSet vh = alloc_virtual_handle<VkDescriptorSet>();
            DescriptorSetRecord rec{};
            rec.app_handle = vh;
            rec.real_handle = real_sets[i];
            rec.pool = pAllocateInfo->descriptorPool;
            rec.layout = pAllocateInfo->pSetLayouts[i];
            if (var_counts && i < var_count_len) {
                rec.has_variable_count = true;
                rec.variable_descriptor_count = var_counts[i];
            }
            dev.descriptor_sets[vh] = std::move(rec);
            pDescriptorSets[i] = vh;
        }
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkFreeDescriptorSets(
    VkDevice device, VkDescriptorPool descriptorPool, uint32_t descriptorSetCount,
    const VkDescriptorSet* pDescriptorSets) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkDescriptorPool real_pool = descriptorPool;
    std::vector<VkDescriptorSet> real_sets(descriptorSetCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_pool = translate_handle(dev.descriptor_pools, descriptorPool);
        for (uint32_t i = 0; i < descriptorSetCount; ++i) {
            real_sets[i] = translate_handle(dev.descriptor_sets, pDescriptorSets[i]);
            dev.descriptor_sets.erase(pDescriptorSets[i]);
        }
    }
    if (dev.torn_down_for_freeze) {
        return VK_SUCCESS;
    }
    return dev.dispatch.FreeDescriptorSets(wdev->real, real_pool, descriptorSetCount, real_sets.data());
}

VKAPI_ATTR void VKAPI_CALL hook_vkUpdateDescriptorSets(
    VkDevice device, uint32_t descriptorWriteCount, const VkWriteDescriptorSet* pDescriptorWrites,
    uint32_t descriptorCopyCount, const VkCopyDescriptorSet* pDescriptorCopies) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::vector<VkWriteDescriptorSet> writes(descriptorWriteCount);
    std::vector<std::vector<VkDescriptorImageInfo>> img_infos(descriptorWriteCount);
    std::vector<std::vector<VkDescriptorBufferInfo>> buf_infos(descriptorWriteCount);
    std::vector<std::vector<VkBufferView>> texel_views(descriptorWriteCount);
    std::vector<VkCopyDescriptorSet> copies(descriptorCopyCount);

    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (uint32_t i = 0; i < descriptorWriteCount; ++i) {
            const auto& w = pDescriptorWrites[i];
            writes[i] = w;
            writes[i].dstSet = translate_handle(dev.descriptor_sets, w.dstSet);

            // Save app-facing write record for replay on THAW
            DescriptorWriteRecord wrec{};
            wrec.dst_set = w.dstSet;
            wrec.dst_binding = w.dstBinding;
            wrec.dst_array_element = w.dstArrayElement;
            wrec.descriptor_type = w.descriptorType;

            if (w.pImageInfo && w.descriptorCount > 0 &&
                (w.descriptorType == VK_DESCRIPTOR_TYPE_SAMPLER ||
                 w.descriptorType == VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER ||
                 w.descriptorType == VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE ||
                 w.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_IMAGE ||
                 w.descriptorType == VK_DESCRIPTOR_TYPE_INPUT_ATTACHMENT)) {
                wrec.image_infos.assign(w.pImageInfo, w.pImageInfo + w.descriptorCount);
                img_infos[i] = wrec.image_infos;
                for (auto& ii : img_infos[i]) {
                    ii.sampler = translate_handle(dev.samplers, ii.sampler);
                    ii.imageView = translate_handle(dev.image_views, ii.imageView);
                }
                writes[i].pImageInfo = img_infos[i].data();
            }
            if (w.pBufferInfo && w.descriptorCount > 0 &&
                (w.descriptorType == VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER ||
                 w.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_BUFFER ||
                 w.descriptorType == VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER_DYNAMIC ||
                 w.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_BUFFER_DYNAMIC)) {
                wrec.buffer_infos.assign(w.pBufferInfo, w.pBufferInfo + w.descriptorCount);
                buf_infos[i] = wrec.buffer_infos;
                for (auto& bi : buf_infos[i]) {
                    bi.buffer = translate_handle(dev.buffers, bi.buffer);
                }
                writes[i].pBufferInfo = buf_infos[i].data();
            }
            if (w.pTexelBufferView && w.descriptorCount > 0 &&
                (w.descriptorType == VK_DESCRIPTOR_TYPE_UNIFORM_TEXEL_BUFFER ||
                 w.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_TEXEL_BUFFER)) {
                wrec.texel_buffer_views.assign(w.pTexelBufferView, w.pTexelBufferView + w.descriptorCount);
                texel_views[i].resize(w.descriptorCount);
                for (uint32_t t = 0; t < w.descriptorCount; ++t) {
                    texel_views[i][t] = translate_handle(dev.buffer_views, w.pTexelBufferView[t]);
                }
                writes[i].pTexelBufferView = texel_views[i].data();
            }
            if (w.descriptorType == VK_DESCRIPTOR_TYPE_INLINE_UNIFORM_BLOCK && w.pNext) {
                const auto* cur = static_cast<const VkBaseInStructure*>(w.pNext);
                while (cur) {
                    if (cur->sType == VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET_INLINE_UNIFORM_BLOCK) {
                        const auto* iub = reinterpret_cast<const VkWriteDescriptorSetInlineUniformBlock*>(cur);
                        if (iub->pData && iub->dataSize > 0) {
                            const auto* bytes = static_cast<const uint8_t*>(iub->pData);
                            wrec.inline_uniform_data.assign(bytes, bytes + iub->dataSize);
                        }
                        break;
                    }
                    cur = cur->pNext;
                }
            }

            auto sit = dev.descriptor_sets.find(w.dstSet);
            if (sit != dev.descriptor_sets.end()) {
                sit->second.writes.push_back(std::move(wrec));
            }
        }

        for (uint32_t i = 0; i < descriptorCopyCount; ++i) {
            copies[i] = pDescriptorCopies[i];
            copies[i].srcSet = translate_handle(dev.descriptor_sets, copies[i].srcSet);
            copies[i].dstSet = translate_handle(dev.descriptor_sets, copies[i].dstSet);
        }
    }

    dev.dispatch.UpdateDescriptorSets(
        wdev->real, descriptorWriteCount, writes.data(), descriptorCopyCount, copies.data());
}

// ---------------------------------------------------------------------------
// Command Pool & Command Buffer Hooks
// ---------------------------------------------------------------------------

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateCommandPool(
    VkDevice device, const VkCommandPoolCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkCommandPool* pCommandPool) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkCommandPool real_cp = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateCommandPool(wdev->real, pCreateInfo, pAllocator, &real_cp);
    if (res == VK_SUCCESS && pCreateInfo && pCommandPool) {
        VkCommandPool vh = alloc_virtual_handle<VkCommandPool>();
        CommandPoolRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_cp;
        rec.create_info = *pCreateInfo;
        rec.create_info.pNext = nullptr;
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.command_pools[vh] = rec;
        *pCommandPool = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyCommandPool(
    VkDevice device, VkCommandPool commandPool, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkCommandPool real_h = commandPool;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.command_pools.find(commandPool);
        if (it != dev.command_pools.end()) {
            real_h = it->second.real_handle;
            dev.command_pools.erase(it);
        }
        dev.command_buffers.erase(
            std::remove_if(dev.command_buffers.begin(), dev.command_buffers.end(),
                           [commandPool](const std::unique_ptr<WrappedCommandBuffer>& cb) {
                               return cb->app_pool == commandPool;
                           }),
            dev.command_buffers.end());
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyCommandPool(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkResetCommandPool(
    VkDevice device, VkCommandPool commandPool, VkCommandPoolResetFlags flags) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkCommandPool real_h = commandPool;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_h = translate_handle(dev.command_pools, commandPool);
        for (auto& cb : dev.command_buffers) {
            if (cb->app_pool == commandPool) {
                cb->is_recording = false;
                cb->is_executable = false;
                cb->has_recorded_stream = false;
                cb->replayable = false;
                cb->inside_render_pass = false;
                cb->discard_until_reset = false;
                cb->recorded_cmds.clear();
                cb->recorded_queries.clear();
                cb->replay_ops.clear();
            }
        }
    }
    return dev.dispatch.ResetCommandPool(wdev->real, real_h, flags);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkAllocateCommandBuffers(
    VkDevice device, const VkCommandBufferAllocateInfo* pAllocateInfo, VkCommandBuffer* pCommandBuffers) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkCommandBufferAllocateInfo translated = *pAllocateInfo;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        translated.commandPool = translate_handle(dev.command_pools, pAllocateInfo->commandPool);
    }

    std::vector<VkCommandBuffer> real_cbs(pAllocateInfo->commandBufferCount);
    VkResult res = dev.dispatch.AllocateCommandBuffers(wdev->real, &translated, real_cbs.data());
    if (res != VK_SUCCESS) {
        return res;
    }

    std::lock_guard<std::mutex> lock(dev.state_mutex);
    for (uint32_t i = 0; i < pAllocateInfo->commandBufferCount; ++i) {
        auto wcb = std::make_unique<WrappedCommandBuffer>();
        wcb->real = real_cbs[i];
        wcb->app_pool = pAllocateInfo->commandPool;
        wcb->level = pAllocateInfo->level;
        wcb->device_data = wdev->device_data;
        stamp_device_loader_data(dev, wcb.get());
        pCommandBuffers[i] = reinterpret_cast<VkCommandBuffer>(wcb.get());
        dev.command_buffers.push_back(std::move(wcb));
    }
    return VK_SUCCESS;
}

VKAPI_ATTR void VKAPI_CALL hook_vkFreeCommandBuffers(
    VkDevice device, VkCommandPool commandPool, uint32_t commandBufferCount,
    const VkCommandBuffer* pCommandBuffers) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkCommandPool real_pool = commandPool;
    std::vector<VkCommandBuffer> real_cbs;
    real_cbs.reserve(commandBufferCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_pool = translate_handle(dev.command_pools, commandPool);
        for (uint32_t i = 0; i < commandBufferCount; ++i) {
            if (pCommandBuffers[i] == VK_NULL_HANDLE) {
                continue;
            }
            auto* wcb = unwrap_cmd(pCommandBuffers[i]);
            real_cbs.push_back(wcb->real);
            dev.command_buffers.erase(
                std::remove_if(dev.command_buffers.begin(), dev.command_buffers.end(),
                               [wcb](const std::unique_ptr<WrappedCommandBuffer>& p) { return p.get() == wcb; }),
                dev.command_buffers.end());
        }
    }

    if (!dev.torn_down_for_freeze && !real_cbs.empty()) {
        dev.dispatch.FreeCommandBuffers(
            wdev->real, real_pool, static_cast<uint32_t>(real_cbs.size()), real_cbs.data());
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkResetCommandBuffer(
    VkCommandBuffer commandBuffer, VkCommandBufferResetFlags flags) {
    auto* wcb = unwrap_cmd(commandBuffer);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    wcb->is_recording = false;
    wcb->is_executable = false;
    wcb->has_recorded_stream = false;
    wcb->replayable = false;
    wcb->transfer_only = true;
    wcb->submitted_since_begin = false;
    wcb->inside_render_pass = false;
    wcb->discard_until_reset = false;
    wcb->recorded_cmds.clear();
    wcb->recorded_queries.clear();
    wcb->replay_ops.clear();
    return wcb->device_data->dispatch.ResetCommandBuffer(wcb->real, flags);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkBeginCommandBuffer(
    VkCommandBuffer commandBuffer, const VkCommandBufferBeginInfo* pBeginInfo) {
    auto* wcb = unwrap_cmd(commandBuffer);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    wcb->is_recording = true;
    wcb->is_executable = false;
    wcb->has_recorded_stream = false;
    wcb->transfer_only = true;
    wcb->submitted_since_begin = false;
    wcb->inside_render_pass = false;
    wcb->discard_until_reset = false;
    wcb->recorded_cmds.clear();
    wcb->recorded_queries.clear();
    wcb->replay_ops.clear();
    wcb->begin_flags = pBeginInfo ? pBeginInfo->flags : 0;
    // Record replayable streams for:
    //  1) static/reusable primary command buffers on non-descriptor-buffer devices (e.g. vkcube)
    //  2) pure transfer/copy primary command buffers on VK_EXT_descriptor_buffer devices (VKD3D-Proton/UE5),
    //     so unsubmitted texture-upload CBs queued right before FREEZE replay intact on THAW instead of
    //     dropping texture uploads! Any non-transfer cmd immediately invalidates replay with zero overhead.
    const bool is_primary = (wcb->level == VK_COMMAND_BUFFER_LEVEL_PRIMARY);
    wcb->replayable =
        is_primary &&
        (wcb->device_data->desc_buf_capture_replay_enabled ||
         (wcb->begin_flags & VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT) == 0);
    return wcb->device_data->dispatch.BeginCommandBuffer(wcb->real, pBeginInfo);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkEndCommandBuffer(VkCommandBuffer commandBuffer) {
    auto* wcb = unwrap_cmd(commandBuffer);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) {
        wcb->is_recording = false;
        wcb->inside_render_pass = false;
        wcb->is_executable = true;
        return VK_SUCCESS;
    }
    wcb->is_recording = false;
    wcb->inside_render_pass = false;
    VkResult res = wcb->device_data->dispatch.EndCommandBuffer(wcb->real);
    if (res == VK_SUCCESS) {
        wcb->is_executable = true;
        if (wcb->replayable && !wcb->replay_ops.empty()) {
            wcb->has_recorded_stream = true;
        }
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdBeginRenderPass(
    VkCommandBuffer commandBuffer, const VkRenderPassBeginInfo* pRenderPassBegin, VkSubpassContents contents) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;

    wcb->inside_render_pass = true;
    wcb->transfer_only = false;
    if (dev.desc_buf_capture_replay_enabled && wcb->replayable) {
        wcb->invalidate_replay();
    }
    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            VkRenderPass app_rp = pRenderPassBegin->renderPass;
            VkFramebuffer app_fb = pRenderPassBegin->framebuffer;
            VkRect2D render_area = pRenderPassBegin->renderArea;
            std::vector<VkClearValue> clears;
            if (pRenderPassBegin->pClearValues && pRenderPassBegin->clearValueCount > 0) {
                clears.assign(
                    pRenderPassBegin->pClearValues, pRenderPassBegin->pClearValues + pRenderPassBegin->clearValueCount);
            }
            wcb->replay_ops.push_back(
                [app_rp, app_fb, render_area, clears = std::move(clears), contents](DeviceData& d, VkCommandBuffer cb) -> bool {
                    VkRenderPass real_rp = VK_NULL_HANDLE;
                    VkFramebuffer real_fb = VK_NULL_HANDLE;
                    if (!try_translate_handle(d.render_passes, app_rp, real_rp) ||
                        !try_translate_handle(d.framebuffers, app_fb, real_fb)) {
                        return false;
                    }
                    VkRenderPassBeginInfo rpbi{};
                    rpbi.sType = VK_STRUCTURE_TYPE_RENDER_PASS_BEGIN_INFO;
                    rpbi.renderPass = real_rp;
                    rpbi.framebuffer = real_fb;
                    rpbi.renderArea = render_area;
                    rpbi.clearValueCount = static_cast<uint32_t>(clears.size());
                    rpbi.pClearValues = clears.empty() ? nullptr : clears.data();
                    d.dispatch.CmdBeginRenderPass(cb, &rpbi, contents);
                    return true;
                });
        }
    }

    VkRenderPassBeginInfo translated = *pRenderPassBegin;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        translated.renderPass = translate_handle(dev.render_passes, pRenderPassBegin->renderPass);
        translated.framebuffer = translate_handle(dev.framebuffers, pRenderPassBegin->framebuffer);
    }
    dev.dispatch.CmdBeginRenderPass(wcb->real, &translated, contents);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdEndRenderPass(VkCommandBuffer commandBuffer) {
    auto* wcb = unwrap_cmd(commandBuffer);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;

    wcb->inside_render_pass = false;
    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            wcb->replay_ops.push_back([](DeviceData& d, VkCommandBuffer cb) -> bool {
                d.dispatch.CmdEndRenderPass(cb);
                return true;
            });
        }
    }

    wcb->device_data->dispatch.CmdEndRenderPass(wcb->real);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdBindPipeline(
    VkCommandBuffer commandBuffer, VkPipelineBindPoint pipelineBindPoint, VkPipeline pipeline) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;

    wcb->transfer_only = false;
    if (dev.desc_buf_capture_replay_enabled && wcb->replayable) {
        wcb->invalidate_replay();
    }
    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            wcb->replay_ops.push_back([pipelineBindPoint, pipeline](DeviceData& d, VkCommandBuffer cb) -> bool {
                VkPipeline real_p = VK_NULL_HANDLE;
                if (!try_translate_handle(d.pipelines, pipeline, real_p)) return false;
                d.dispatch.CmdBindPipeline(cb, pipelineBindPoint, real_p);
                return true;
            });
        }
    }

    VkPipeline real_pipe = pipeline;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_pipe = translate_handle(dev.pipelines, pipeline);
    }
    dev.dispatch.CmdBindPipeline(wcb->real, pipelineBindPoint, real_pipe);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdBindDescriptorSets(
    VkCommandBuffer commandBuffer, VkPipelineBindPoint pipelineBindPoint, VkPipelineLayout layout,
    uint32_t firstSet, uint32_t descriptorSetCount, const VkDescriptorSet* pDescriptorSets,
    uint32_t dynamicOffsetCount, const uint32_t* pDynamicOffsets) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;

    wcb->transfer_only = false;
    if (dev.desc_buf_capture_replay_enabled && wcb->replayable) {
        wcb->invalidate_replay();
    }
    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            std::vector<VkDescriptorSet> saved_sets;
            if (pDescriptorSets && descriptorSetCount > 0) {
                saved_sets.assign(pDescriptorSets, pDescriptorSets + descriptorSetCount);
            }
            std::vector<uint32_t> saved_offsets;
            if (pDynamicOffsets && dynamicOffsetCount > 0) {
                saved_offsets.assign(pDynamicOffsets, pDynamicOffsets + dynamicOffsetCount);
            }
            wcb->replay_ops.push_back(
                [pipelineBindPoint, layout, firstSet, saved_sets = std::move(saved_sets),
                 saved_offsets = std::move(saved_offsets)](DeviceData& d, VkCommandBuffer cb) -> bool {
                    VkPipelineLayout real_pl = VK_NULL_HANDLE;
                    if (!try_translate_handle(d.pipeline_layouts, layout, real_pl)) return false;
                    std::vector<VkDescriptorSet> rsets(saved_sets.size());
                    for (size_t i = 0; i < saved_sets.size(); ++i) {
                        if (!try_translate_handle(d.descriptor_sets, saved_sets[i], rsets[i])) return false;
                    }
                    d.dispatch.CmdBindDescriptorSets(
                        cb, pipelineBindPoint, real_pl, firstSet,
                        static_cast<uint32_t>(rsets.size()), rsets.empty() ? nullptr : rsets.data(),
                        static_cast<uint32_t>(saved_offsets.size()), saved_offsets.empty() ? nullptr : saved_offsets.data());
                    return true;
                });
        }
    }

    VkPipelineLayout real_layout = layout;
    std::vector<VkDescriptorSet> real_sets(descriptorSetCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_layout = translate_handle(dev.pipeline_layouts, layout);
        for (uint32_t i = 0; i < descriptorSetCount; ++i) {
            real_sets[i] = translate_handle(dev.descriptor_sets, pDescriptorSets[i]);
        }
    }
    dev.dispatch.CmdBindDescriptorSets(
        wcb->real, pipelineBindPoint, real_layout, firstSet, descriptorSetCount,
        real_sets.data(), dynamicOffsetCount, pDynamicOffsets);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdSetViewport(
    VkCommandBuffer commandBuffer, uint32_t firstViewport, uint32_t viewportCount, const VkViewport* pViewports) {
    auto* wcb = unwrap_cmd(commandBuffer);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;

    wcb->transfer_only = false;
    if (wcb->device_data->desc_buf_capture_replay_enabled && wcb->replayable) {
        wcb->invalidate_replay();
    }
    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            std::vector<VkViewport> vps;
            if (pViewports && viewportCount > 0) {
                vps.assign(pViewports, pViewports + viewportCount);
            }
            wcb->replay_ops.push_back([firstViewport, vps = std::move(vps)](DeviceData& d, VkCommandBuffer cb) -> bool {
                d.dispatch.CmdSetViewport(cb, firstViewport, static_cast<uint32_t>(vps.size()), vps.data());
                return true;
            });
        }
    }

    wcb->device_data->dispatch.CmdSetViewport(wcb->real, firstViewport, viewportCount, pViewports);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdSetScissor(
    VkCommandBuffer commandBuffer, uint32_t firstScissor, uint32_t scissorCount, const VkRect2D* pScissors) {
    auto* wcb = unwrap_cmd(commandBuffer);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;

    wcb->transfer_only = false;
    if (wcb->device_data->desc_buf_capture_replay_enabled && wcb->replayable) {
        wcb->invalidate_replay();
    }
    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            std::vector<VkRect2D> scs;
            if (pScissors && scissorCount > 0) {
                scs.assign(pScissors, pScissors + scissorCount);
            }
            wcb->replay_ops.push_back([firstScissor, scs = std::move(scs)](DeviceData& d, VkCommandBuffer cb) -> bool {
                d.dispatch.CmdSetScissor(cb, firstScissor, static_cast<uint32_t>(scs.size()), scs.data());
                return true;
            });
        }
    }

    wcb->device_data->dispatch.CmdSetScissor(wcb->real, firstScissor, scissorCount, pScissors);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdDraw(
    VkCommandBuffer commandBuffer, uint32_t vertexCount, uint32_t instanceCount,
    uint32_t firstVertex, uint32_t firstInstance) {
    auto* wcb = unwrap_cmd(commandBuffer);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;

    wcb->transfer_only = false;
    if (wcb->device_data->desc_buf_capture_replay_enabled && wcb->replayable) {
        wcb->invalidate_replay();
    }
    if (wcb->replayable) {
        if (!wcb->inside_render_pass || wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            wcb->replay_ops.push_back(
                [vertexCount, instanceCount, firstVertex, firstInstance](DeviceData& d, VkCommandBuffer cb) -> bool {
                    d.dispatch.CmdDraw(cb, vertexCount, instanceCount, firstVertex, firstInstance);
                    return true;
                });
        }
    }

    wcb->device_data->dispatch.CmdDraw(wcb->real, vertexCount, instanceCount, firstVertex, firstInstance);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdPipelineBarrier(
    VkCommandBuffer commandBuffer, VkPipelineStageFlags srcStageMask, VkPipelineStageFlags dstStageMask,
    VkDependencyFlags dependencyFlags, uint32_t memoryBarrierCount, const VkMemoryBarrier* pMemoryBarriers,
    uint32_t bufferMemoryBarrierCount, const VkBufferMemoryBarrier* pBufferMemoryBarriers,
    uint32_t imageMemoryBarrierCount, const VkImageMemoryBarrier* pImageMemoryBarriers) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;

    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            std::vector<VkMemoryBarrier> saved_mb;
            std::vector<VkBufferMemoryBarrier> saved_bb;
            std::vector<VkImageMemoryBarrier> saved_ib;
            if (pMemoryBarriers && memoryBarrierCount > 0) {
                saved_mb.assign(pMemoryBarriers, pMemoryBarriers + memoryBarrierCount);
                for (auto& m : saved_mb) m.pNext = nullptr;
            }
            if (pBufferMemoryBarriers && bufferMemoryBarrierCount > 0) {
                saved_bb.assign(pBufferMemoryBarriers, pBufferMemoryBarriers + bufferMemoryBarrierCount);
                for (auto& b : saved_bb) b.pNext = nullptr;
            }
            if (pImageMemoryBarriers && imageMemoryBarrierCount > 0) {
                saved_ib.assign(pImageMemoryBarriers, pImageMemoryBarriers + imageMemoryBarrierCount);
                for (auto& im : saved_ib) im.pNext = nullptr;
            }
            wcb->replay_ops.push_back(
                [srcStageMask, dstStageMask, dependencyFlags, saved_mb = std::move(saved_mb),
                 saved_bb = std::move(saved_bb), saved_ib = std::move(saved_ib)](DeviceData& d, VkCommandBuffer cb) -> bool {
                    auto bb = saved_bb;
                    for (auto& b : bb) {
                        if (!try_translate_handle(d.buffers, b.buffer, b.buffer)) return false;
                    }
                    auto ib = saved_ib;
                    for (auto& im : ib) {
                        if (!try_translate_handle(d.images, im.image, im.image)) return false;
                    }
                    d.dispatch.CmdPipelineBarrier(
                        cb, srcStageMask, dstStageMask, dependencyFlags,
                        static_cast<uint32_t>(saved_mb.size()), saved_mb.empty() ? nullptr : saved_mb.data(),
                        static_cast<uint32_t>(bb.size()), bb.empty() ? nullptr : bb.data(),
                        static_cast<uint32_t>(ib.size()), ib.empty() ? nullptr : ib.data());
                    return true;
                });
        }
    }

    std::vector<VkBufferMemoryBarrier> real_bb(
        pBufferMemoryBarriers, pBufferMemoryBarriers + bufferMemoryBarrierCount);
    std::vector<VkImageMemoryBarrier> real_ib(
        pImageMemoryBarriers, pImageMemoryBarriers + imageMemoryBarrierCount);

    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (auto& b : real_bb) {
            b.buffer = translate_handle(dev.buffers, b.buffer);
        }
        for (auto& im : real_ib) {
            auto it = dev.images.find(im.image);
            if (it != dev.images.end()) {
                it->second.last_known_layout = im.newLayout;
                im.image = it->second.real_handle;
            }
        }
    }

    dev.dispatch.CmdPipelineBarrier(
        wcb->real, srcStageMask, dstStageMask, dependencyFlags,
        memoryBarrierCount, pMemoryBarriers,
        bufferMemoryBarrierCount, real_bb.empty() ? nullptr : real_bb.data(),
        imageMemoryBarrierCount, real_ib.empty() ? nullptr : real_ib.data());
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyBuffer(
    VkCommandBuffer commandBuffer, VkBuffer srcBuffer, VkBuffer dstBuffer,
    uint32_t regionCount, const VkBufferCopy* pRegions) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;

    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            std::vector<VkBufferCopy> regions;
            if (pRegions && regionCount > 0) {
                regions.assign(pRegions, pRegions + regionCount);
            }
            wcb->replay_ops.push_back(
                [srcBuffer, dstBuffer, regions = std::move(regions)](DeviceData& d, VkCommandBuffer cb) -> bool {
                    VkBuffer rsrc = VK_NULL_HANDLE, rdst = VK_NULL_HANDLE;
                    if (!try_translate_handle(d.buffers, srcBuffer, rsrc) ||
                        !try_translate_handle(d.buffers, dstBuffer, rdst)) {
                        return false;
                    }
                    d.dispatch.CmdCopyBuffer(
                        cb, rsrc, rdst,
                        static_cast<uint32_t>(regions.size()), regions.empty() ? nullptr : regions.data());
                    return true;
                });
        }
    }

    VkBuffer real_src = srcBuffer;
    VkBuffer real_dst = dstBuffer;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_src = translate_handle(dev.buffers, srcBuffer);
        real_dst = translate_handle(dev.buffers, dstBuffer);
    }
    dev.dispatch.CmdCopyBuffer(wcb->real, real_src, real_dst, regionCount, pRegions);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyBufferToImage(
    VkCommandBuffer commandBuffer, VkBuffer srcBuffer, VkImage dstImage,
    VkImageLayout dstImageLayout, uint32_t regionCount, const VkBufferImageCopy* pRegions) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;

    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            std::vector<VkBufferImageCopy> regions;
            if (pRegions && regionCount > 0) {
                regions.assign(pRegions, pRegions + regionCount);
            }
            wcb->replay_ops.push_back(
                [srcBuffer, dstImage, dstImageLayout, regions = std::move(regions)](DeviceData& d, VkCommandBuffer cb) -> bool {
                    VkBuffer rsrc = VK_NULL_HANDLE;
                    VkImage rdst = VK_NULL_HANDLE;
                    if (!try_translate_handle(d.buffers, srcBuffer, rsrc) ||
                        !try_translate_handle(d.images, dstImage, rdst)) {
                        return false;
                    }
                    d.dispatch.CmdCopyBufferToImage(
                        cb, rsrc, rdst,
                        dstImageLayout, static_cast<uint32_t>(regions.size()), regions.empty() ? nullptr : regions.data());
                    return true;
                });
        }
    }

    VkBuffer real_src = srcBuffer;
    VkImage real_dst = dstImage;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_src = translate_handle(dev.buffers, srcBuffer);
        real_dst = translate_handle(dev.images, dstImage);
    }
    dev.dispatch.CmdCopyBufferToImage(wcb->real, real_src, real_dst, dstImageLayout, regionCount, pRegions);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyImage(
    VkCommandBuffer commandBuffer, VkImage srcImage, VkImageLayout srcImageLayout,
    VkImage dstImage, VkImageLayout dstImageLayout, uint32_t regionCount, const VkImageCopy* pRegions) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;

    auto fn = resolve_device_fn<PFN_vkCmdCopyImage>(dev, "vkCmdCopyImage");
    if (!fn) return;

    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            std::vector<VkImageCopy> regions;
            if (pRegions && regionCount > 0) {
                regions.assign(pRegions, pRegions + regionCount);
            }
            wcb->replay_ops.push_back(
                [srcImage, srcImageLayout, dstImage, dstImageLayout, regions = std::move(regions)](
                    DeviceData& d, VkCommandBuffer cb) -> bool {
                    auto rfn = resolve_device_fn<PFN_vkCmdCopyImage>(d, "vkCmdCopyImage");
                    if (!rfn) return false;
                    VkImage rsrc = VK_NULL_HANDLE, rdst = VK_NULL_HANDLE;
                    if (!try_translate_handle(d.images, srcImage, rsrc) ||
                        !try_translate_handle(d.images, dstImage, rdst)) {
                        return false;
                    }
                    rfn(cb, rsrc, srcImageLayout, rdst, dstImageLayout,
                        static_cast<uint32_t>(regions.size()), regions.empty() ? nullptr : regions.data());
                    return true;
                });
        }
    }

    VkImage real_src = srcImage, real_dst = dstImage;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_src = translate_handle(dev.images, srcImage);
        real_dst = translate_handle(dev.images, dstImage);
    }
    fn(wcb->real, real_src, srcImageLayout, real_dst, dstImageLayout, regionCount, pRegions);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyBuffer2(
    VkCommandBuffer commandBuffer, const VkCopyBufferInfo2* pCopyBufferInfo) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset || !pCopyBufferInfo) return;

    auto fn = resolve_device_fn<PFN_vkCmdCopyBuffer2>(dev, "vkCmdCopyBuffer2");
    if (!fn) fn = resolve_device_fn<PFN_vkCmdCopyBuffer2>(dev, "vkCmdCopyBuffer2KHR");
    if (!fn) return;

    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            VkBuffer app_src = pCopyBufferInfo->srcBuffer;
            VkBuffer app_dst = pCopyBufferInfo->dstBuffer;
            std::vector<VkBufferCopy2> regions;
            if (pCopyBufferInfo->pRegions && pCopyBufferInfo->regionCount > 0) {
                regions.assign(pCopyBufferInfo->pRegions, pCopyBufferInfo->pRegions + pCopyBufferInfo->regionCount);
                for (auto& r : regions) r.pNext = nullptr;
            }
            wcb->replay_ops.push_back(
                [app_src, app_dst, regions = std::move(regions)](DeviceData& d, VkCommandBuffer cb) -> bool {
                    auto rfn = resolve_device_fn<PFN_vkCmdCopyBuffer2>(d, "vkCmdCopyBuffer2");
                    if (!rfn) rfn = resolve_device_fn<PFN_vkCmdCopyBuffer2>(d, "vkCmdCopyBuffer2KHR");
                    if (!rfn) return false;
                    VkBuffer rsrc = VK_NULL_HANDLE, rdst = VK_NULL_HANDLE;
                    if (!try_translate_handle(d.buffers, app_src, rsrc) ||
                        !try_translate_handle(d.buffers, app_dst, rdst)) {
                        return false;
                    }
                    VkCopyBufferInfo2 info{};
                    info.sType = VK_STRUCTURE_TYPE_COPY_BUFFER_INFO_2;
                    info.srcBuffer = rsrc;
                    info.dstBuffer = rdst;
                    info.regionCount = static_cast<uint32_t>(regions.size());
                    info.pRegions = regions.empty() ? nullptr : regions.data();
                    rfn(cb, &info);
                    return true;
                });
        }
    }

    VkCopyBufferInfo2 translated = *pCopyBufferInfo;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        translated.srcBuffer = translate_handle(dev.buffers, pCopyBufferInfo->srcBuffer);
        translated.dstBuffer = translate_handle(dev.buffers, pCopyBufferInfo->dstBuffer);
    }
    fn(wcb->real, &translated);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyBufferToImage2(
    VkCommandBuffer commandBuffer, const VkCopyBufferToImageInfo2* pCopyBufferToImageInfo) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset || !pCopyBufferToImageInfo) return;

    auto fn = resolve_device_fn<PFN_vkCmdCopyBufferToImage2>(dev, "vkCmdCopyBufferToImage2");
    if (!fn) fn = resolve_device_fn<PFN_vkCmdCopyBufferToImage2>(dev, "vkCmdCopyBufferToImage2KHR");
    if (!fn) return;

    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            VkBuffer app_src = pCopyBufferToImageInfo->srcBuffer;
            VkImage app_dst = pCopyBufferToImageInfo->dstImage;
            VkImageLayout dst_layout = pCopyBufferToImageInfo->dstImageLayout;
            std::vector<VkBufferImageCopy2> regions;
            if (pCopyBufferToImageInfo->pRegions && pCopyBufferToImageInfo->regionCount > 0) {
                regions.assign(
                    pCopyBufferToImageInfo->pRegions,
                    pCopyBufferToImageInfo->pRegions + pCopyBufferToImageInfo->regionCount);
                for (auto& r : regions) r.pNext = nullptr;
            }
            wcb->replay_ops.push_back(
                [app_src, app_dst, dst_layout, regions = std::move(regions)](
                    DeviceData& d, VkCommandBuffer cb) -> bool {
                    auto rfn = resolve_device_fn<PFN_vkCmdCopyBufferToImage2>(d, "vkCmdCopyBufferToImage2");
                    if (!rfn) rfn = resolve_device_fn<PFN_vkCmdCopyBufferToImage2>(d, "vkCmdCopyBufferToImage2KHR");
                    if (!rfn) return false;
                    VkBuffer rsrc = VK_NULL_HANDLE;
                    VkImage rdst = VK_NULL_HANDLE;
                    if (!try_translate_handle(d.buffers, app_src, rsrc) ||
                        !try_translate_handle(d.images, app_dst, rdst)) {
                        return false;
                    }
                    VkCopyBufferToImageInfo2 info{};
                    info.sType = VK_STRUCTURE_TYPE_COPY_BUFFER_TO_IMAGE_INFO_2;
                    info.srcBuffer = rsrc;
                    info.dstImage = rdst;
                    info.dstImageLayout = dst_layout;
                    info.regionCount = static_cast<uint32_t>(regions.size());
                    info.pRegions = regions.empty() ? nullptr : regions.data();
                    rfn(cb, &info);
                    return true;
                });
        }
    }

    VkCopyBufferToImageInfo2 translated = *pCopyBufferToImageInfo;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        translated.srcBuffer = translate_handle(dev.buffers, pCopyBufferToImageInfo->srcBuffer);
        translated.dstImage = translate_handle(dev.images, pCopyBufferToImageInfo->dstImage);
    }
    fn(wcb->real, &translated);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdCopyImage2(
    VkCommandBuffer commandBuffer, const VkCopyImageInfo2* pCopyImageInfo) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset || !pCopyImageInfo) return;

    auto fn = resolve_device_fn<PFN_vkCmdCopyImage2>(dev, "vkCmdCopyImage2");
    if (!fn) fn = resolve_device_fn<PFN_vkCmdCopyImage2>(dev, "vkCmdCopyImage2KHR");
    if (!fn) return;

    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            VkImage app_src = pCopyImageInfo->srcImage;
            VkImageLayout src_layout = pCopyImageInfo->srcImageLayout;
            VkImage app_dst = pCopyImageInfo->dstImage;
            VkImageLayout dst_layout = pCopyImageInfo->dstImageLayout;
            std::vector<VkImageCopy2> regions;
            if (pCopyImageInfo->pRegions && pCopyImageInfo->regionCount > 0) {
                regions.assign(pCopyImageInfo->pRegions, pCopyImageInfo->pRegions + pCopyImageInfo->regionCount);
                for (auto& r : regions) r.pNext = nullptr;
            }
            wcb->replay_ops.push_back(
                [app_src, src_layout, app_dst, dst_layout, regions = std::move(regions)](
                    DeviceData& d, VkCommandBuffer cb) -> bool {
                    auto rfn = resolve_device_fn<PFN_vkCmdCopyImage2>(d, "vkCmdCopyImage2");
                    if (!rfn) rfn = resolve_device_fn<PFN_vkCmdCopyImage2>(d, "vkCmdCopyImage2KHR");
                    if (!rfn) return false;
                    VkImage rsrc = VK_NULL_HANDLE, rdst = VK_NULL_HANDLE;
                    if (!try_translate_handle(d.images, app_src, rsrc) ||
                        !try_translate_handle(d.images, app_dst, rdst)) {
                        return false;
                    }
                    VkCopyImageInfo2 info{};
                    info.sType = VK_STRUCTURE_TYPE_COPY_IMAGE_INFO_2;
                    info.srcImage = rsrc;
                    info.srcImageLayout = src_layout;
                    info.dstImage = rdst;
                    info.dstImageLayout = dst_layout;
                    info.regionCount = static_cast<uint32_t>(regions.size());
                    info.pRegions = regions.empty() ? nullptr : regions.data();
                    rfn(cb, &info);
                    return true;
                });
        }
    }

    VkCopyImageInfo2 translated = *pCopyImageInfo;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        translated.srcImage = translate_handle(dev.images, pCopyImageInfo->srcImage);
        translated.dstImage = translate_handle(dev.images, pCopyImageInfo->dstImage);
    }
    fn(wcb->real, &translated);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdPipelineBarrier2(
    VkCommandBuffer commandBuffer, const VkDependencyInfo* pDependencyInfo) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset || !pDependencyInfo) return;

    auto fn = resolve_device_fn<PFN_vkCmdPipelineBarrier2>(dev, "vkCmdPipelineBarrier2");
    if (!fn) fn = resolve_device_fn<PFN_vkCmdPipelineBarrier2>(dev, "vkCmdPipelineBarrier2KHR");
    if (!fn) return;

    if (wcb->replayable) {
        if (wcb->replay_ops.size() >= WrappedCommandBuffer::kMaxReplayOps) {
            wcb->invalidate_replay();
        } else {
            VkDependencyFlags dep_flags = pDependencyInfo->dependencyFlags;
            std::vector<VkMemoryBarrier2> mbs;
            if (pDependencyInfo->pMemoryBarriers && pDependencyInfo->memoryBarrierCount > 0) {
                mbs.assign(
                    pDependencyInfo->pMemoryBarriers,
                    pDependencyInfo->pMemoryBarriers + pDependencyInfo->memoryBarrierCount);
                for (auto& m : mbs) m.pNext = nullptr;
            }
            std::vector<VkBufferMemoryBarrier2> bbs;
            if (pDependencyInfo->pBufferMemoryBarriers && pDependencyInfo->bufferMemoryBarrierCount > 0) {
                bbs.assign(
                    pDependencyInfo->pBufferMemoryBarriers,
                    pDependencyInfo->pBufferMemoryBarriers + pDependencyInfo->bufferMemoryBarrierCount);
                for (auto& b : bbs) b.pNext = nullptr;
            }
            std::vector<VkImageMemoryBarrier2> ibs;
            if (pDependencyInfo->pImageMemoryBarriers && pDependencyInfo->imageMemoryBarrierCount > 0) {
                ibs.assign(
                    pDependencyInfo->pImageMemoryBarriers,
                    pDependencyInfo->pImageMemoryBarriers + pDependencyInfo->imageMemoryBarrierCount);
                for (auto& im : ibs) im.pNext = nullptr;
            }
            wcb->replay_ops.push_back(
                [dep_flags, mbs = std::move(mbs), bbs = std::move(bbs), ibs = std::move(ibs)](
                    DeviceData& d, VkCommandBuffer cb) -> bool {
                    auto rfn = resolve_device_fn<PFN_vkCmdPipelineBarrier2>(d, "vkCmdPipelineBarrier2");
                    if (!rfn) rfn = resolve_device_fn<PFN_vkCmdPipelineBarrier2>(d, "vkCmdPipelineBarrier2KHR");
                    if (!rfn) return false;
                    std::vector<VkBufferMemoryBarrier2> rbbs = bbs;
                    for (auto& b : rbbs) {
                        if (!try_translate_handle(d.buffers, b.buffer, b.buffer)) return false;
                    }
                    std::vector<VkImageMemoryBarrier2> ribs = ibs;
                    for (auto& im : ribs) {
                        if (!try_translate_handle(d.images, im.image, im.image)) return false;
                    }
                    VkDependencyInfo dep{};
                    dep.sType = VK_STRUCTURE_TYPE_DEPENDENCY_INFO;
                    dep.dependencyFlags = dep_flags;
                    dep.memoryBarrierCount = static_cast<uint32_t>(mbs.size());
                    dep.pMemoryBarriers = mbs.empty() ? nullptr : mbs.data();
                    dep.bufferMemoryBarrierCount = static_cast<uint32_t>(rbbs.size());
                    dep.pBufferMemoryBarriers = rbbs.empty() ? nullptr : rbbs.data();
                    dep.imageMemoryBarrierCount = static_cast<uint32_t>(ribs.size());
                    dep.pImageMemoryBarriers = ribs.empty() ? nullptr : ribs.data();
                    rfn(cb, &dep);
                    return true;
                });
        }
    }

    VkDependencyInfo translated = *pDependencyInfo;
    std::vector<VkBufferMemoryBarrier2> tbbs;
    std::vector<VkImageMemoryBarrier2> tibs;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        if (pDependencyInfo->pBufferMemoryBarriers && pDependencyInfo->bufferMemoryBarrierCount > 0) {
            tbbs.assign(
                pDependencyInfo->pBufferMemoryBarriers,
                pDependencyInfo->pBufferMemoryBarriers + pDependencyInfo->bufferMemoryBarrierCount);
            for (auto& b : tbbs) {
                b.buffer = translate_handle(dev.buffers, b.buffer);
            }
            translated.pBufferMemoryBarriers = tbbs.data();
        }
        if (pDependencyInfo->pImageMemoryBarriers && pDependencyInfo->imageMemoryBarrierCount > 0) {
            tibs.assign(
                pDependencyInfo->pImageMemoryBarriers,
                pDependencyInfo->pImageMemoryBarriers + pDependencyInfo->imageMemoryBarrierCount);
            for (auto& im : tibs) {
                auto it = dev.images.find(im.image);
                if (it != dev.images.end()) {
                    it->second.last_known_layout = im.newLayout;
                }
                im.image = translate_handle(dev.images, im.image);
            }
            translated.pImageMemoryBarriers = tibs.data();
        }
    }
    fn(wcb->real, &translated);
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdBeginDebugUtilsLabelEXT(
    VkCommandBuffer commandBuffer, const VkDebugUtilsLabelEXT* pLabelInfo) {
    auto* wcb = unwrap_cmd(commandBuffer);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;
    if (wcb->device_data->dispatch.CmdBeginDebugUtilsLabelEXT) {
        wcb->device_data->dispatch.CmdBeginDebugUtilsLabelEXT(wcb->real, pLabelInfo);
    }
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdEndDebugUtilsLabelEXT(VkCommandBuffer commandBuffer) {
    auto* wcb = unwrap_cmd(commandBuffer);
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;
    if (wcb->device_data->dispatch.CmdEndDebugUtilsLabelEXT) {
        wcb->device_data->dispatch.CmdEndDebugUtilsLabelEXT(wcb->real);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkSetDebugUtilsObjectNameEXT(
    VkDevice device, const VkDebugUtilsObjectNameInfoEXT* pNameInfo) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (!dev.dispatch.SetDebugUtilsObjectNameEXT) {
        return VK_SUCCESS;
    }
    (void)pNameInfo;
    return VK_SUCCESS;
}

// ---------------------------------------------------------------------------
// Fence & Semaphore Hooks
// ---------------------------------------------------------------------------

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateFence(
    VkDevice device, const VkFenceCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkFence* pFence) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkFence real_f = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateFence(wdev->real, pCreateInfo, pAllocator, &real_f);
    if (res == VK_SUCCESS && pCreateInfo && pFence) {
        VkFence vh = alloc_virtual_handle<VkFence>();
        FenceRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_f;
        rec.create_flags = pCreateInfo->flags;
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.fences[vh] = rec;
        *pFence = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyFence(
    VkDevice device, VkFence fence, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkFence real_h = fence;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.fences.find(fence);
        if (it != dev.fences.end()) {
            real_h = it->second.real_handle;
            dev.fences.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroyFence(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkResetFences(
    VkDevice device, uint32_t fenceCount, const VkFence* pFences) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    std::vector<VkFence> real_fences(fenceCount);
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        for (uint32_t i = 0; i < fenceCount; ++i) {
            auto it = dev.fences.find(pFences[i]);
            if (it != dev.fences.end()) {
                it->second.used_as_present_fence = false;
                real_fences[i] = it->second.real_handle;
            } else {
                real_fences[i] = pFences[i];
            }
        }
    }
    return dev.dispatch.ResetFences(wdev->real, fenceCount, real_fences.data());
}

namespace {

constexpr uint64_t kFreezeSafeWaitSliceNs = 5'000'000ULL; // 5 ms slice so FREEZE never stalls 10s on waiters

struct ScopedAtomicCounter {
    std::atomic<uint32_t>& counter;
    explicit ScopedAtomicCounter(std::atomic<uint32_t>& c) : counter(c) {
        counter.fetch_add(1, std::memory_order_relaxed);
    }
    ~ScopedAtomicCounter() {
        counter.fetch_sub(1, std::memory_order_relaxed);
    }
};

struct SqrPresentWait2InfoKHR {
    VkStructureType sType;
    const void* pNext;
    uint64_t presentId;
    uint64_t timeout;
};

} // namespace

VKAPI_ATTR VkResult VKAPI_CALL hook_vkWaitForFences(
    VkDevice device, uint32_t fenceCount, const VkFence* pFences, VkBool32 waitAll, uint64_t timeout) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    auto& runtime = LayerRuntime::instance();
    auto& tel = runtime.telemetry();
    tel.wait_fences.fetch_add(1, std::memory_order_relaxed);

    auto run_once = [&](uint64_t slice_timeout) -> VkResult {
        std::shared_lock<std::shared_mutex> gate(runtime.freeze_gate());
        std::vector<VkFence> real_fences(fenceCount);
        {
            std::lock_guard<std::mutex> lock(dev.state_mutex);
            for (uint32_t i = 0; i < fenceCount; ++i) {
                auto it = dev.fences.find(pFences[i]);
                if (it != dev.fences.end()) {
                    it->second.used_as_present_fence = false;
                    real_fences[i] = it->second.real_handle;
                } else {
                    real_fences[i] = pFences[i];
                }
            }
        }
        VkResult r = dev.dispatch.WaitForFences(wdev->real, fenceCount, real_fences.data(), waitAll, slice_timeout);
        if (r == VK_SUCCESS) {
            sync_gpu_to_shadow_mappings(dev);
        }
        return r;
    };

    VkResult res = VK_SUCCESS;
    if (timeout == 0) {
        res = run_once(0);
    } else {
        ScopedAtomicCounter active_guard(tel.active_wait_fences);
        const bool infinite = (timeout == UINT64_MAX);
        uint64_t remaining = timeout;
        while (true) {
            uint64_t slice = infinite ? kFreezeSafeWaitSliceNs : std::min(remaining, kFreezeSafeWaitSliceNs);
            const auto t0 = std::chrono::steady_clock::now();
            res = run_once(slice);
            if (res != VK_TIMEOUT) {
                break;
            }
            if (runtime.is_freeze_requested()) {
                // Yield cleanly to FREEZE without charging frozen wall-clock time to the caller's timeout
                std::shared_lock<std::shared_mutex> pause_gate(runtime.freeze_gate());
                continue;
            }
            if (!infinite) {
                const uint64_t elapsed = static_cast<uint64_t>(
                    std::chrono::duration_cast<std::chrono::nanoseconds>(
                        std::chrono::steady_clock::now() - t0).count());
                const uint64_t step = std::max(elapsed, slice);
                if (step >= remaining) {
                    res = VK_TIMEOUT;
                    break;
                }
                remaining -= step;
            }
        }
    }

    tel.last_wait_fence_res.store(static_cast<int32_t>(res), std::memory_order_relaxed);
    if ((res != VK_SUCCESS && !(res == VK_TIMEOUT && timeout == 0)) || runtime.consume_post_thaw_trace()) {
        SQR_LOG_INFO("[TRACE] vkWaitForFences(count=%u, waitAll=%u, timeout=%llu) -> VkResult=%d",
                     fenceCount, static_cast<unsigned>(waitAll),
                     static_cast<unsigned long long>(timeout), static_cast<int>(res));
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetFenceStatus(VkDevice device, VkFence fence) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkFence real_h = fence;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_h = translate_handle(dev.fences, fence);
    }
    return dev.dispatch.GetFenceStatus(wdev->real, real_h);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateSemaphore(
    VkDevice device, const VkSemaphoreCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkSemaphore* pSemaphore) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkSemaphore real_sem = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateSemaphore(wdev->real, pCreateInfo, pAllocator, &real_sem);
    if (res == VK_SUCCESS && pCreateInfo && pSemaphore) {
        VkSemaphore vh = alloc_virtual_handle<VkSemaphore>();
        SemaphoreRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_sem;
        rec.create_flags = pCreateInfo->flags;
        {
            const auto* cur = static_cast<const VkBaseInStructure*>(pCreateInfo->pNext);
            while (cur) {
                if (cur->sType == VK_STRUCTURE_TYPE_SEMAPHORE_TYPE_CREATE_INFO) {
                    const auto* stci = reinterpret_cast<const VkSemaphoreTypeCreateInfo*>(cur);
                    rec.semaphore_type = stci->semaphoreType;
                    rec.timeline_value = stci->initialValue;
                }
                cur = cur->pNext;
            }
        }
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.semaphores[vh] = rec;
        *pSemaphore = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroySemaphore(
    VkDevice device, VkSemaphore semaphore, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkSemaphore real_h = semaphore;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.semaphores.find(semaphore);
        if (it != dev.semaphores.end()) {
            real_h = it->second.real_handle;
            dev.semaphores.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroySemaphore(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkWaitSemaphores(
    VkDevice device, const VkSemaphoreWaitInfo* pWaitInfo, uint64_t timeout) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    auto& runtime = LayerRuntime::instance();
    auto& tel = runtime.telemetry();
    tel.wait_sems.fetch_add(1, std::memory_order_relaxed);

    auto run_once = [&](uint64_t slice_timeout) -> VkResult {
        std::shared_lock<std::shared_mutex> gate(runtime.freeze_gate());
        auto fn = resolve_device_fn<PFN_vkWaitSemaphores>(dev, "vkWaitSemaphores");
        if (!fn) {
            fn = resolve_device_fn<PFN_vkWaitSemaphores>(dev, "vkWaitSemaphoresKHR");
        }
        if (!fn) {
            return VK_ERROR_EXTENSION_NOT_PRESENT;
        }
        if (!pWaitInfo) {
            return fn(wdev->real, nullptr, slice_timeout);
        }
        VkSemaphoreWaitInfo translated = *pWaitInfo;
        std::vector<VkSemaphore> real_sems;
        if (pWaitInfo->pSemaphores && pWaitInfo->semaphoreCount > 0) {
            real_sems.resize(pWaitInfo->semaphoreCount);
            std::lock_guard<std::mutex> lock(dev.state_mutex);
            for (uint32_t i = 0; i < pWaitInfo->semaphoreCount; ++i) {
                real_sems[i] = translate_handle(dev.semaphores, pWaitInfo->pSemaphores[i]);
            }
            translated.pSemaphores = real_sems.data();
        }
        VkResult r = fn(wdev->real, &translated, slice_timeout);
        if (r == VK_SUCCESS) {
            sync_gpu_to_shadow_mappings(dev);
        }
        return r;
    };

    VkResult res = VK_SUCCESS;
    if (timeout == 0) {
        res = run_once(0);
    } else {
        ScopedAtomicCounter active_guard(tel.active_wait_sems);
        const bool infinite = (timeout == UINT64_MAX);
        uint64_t remaining = timeout;
        while (true) {
            uint64_t slice = infinite ? kFreezeSafeWaitSliceNs : std::min(remaining, kFreezeSafeWaitSliceNs);
            const auto t0 = std::chrono::steady_clock::now();
            res = run_once(slice);
            if (res != VK_TIMEOUT) {
                break;
            }
            if (runtime.is_freeze_requested()) {
                // Yield cleanly to FREEZE so writer lock never starves 10s waiting on GPU timeline semaphores!
                std::shared_lock<std::shared_mutex> pause_gate(runtime.freeze_gate());
                continue;
            }
            if (!infinite) {
                const uint64_t elapsed = static_cast<uint64_t>(
                    std::chrono::duration_cast<std::chrono::nanoseconds>(
                        std::chrono::steady_clock::now() - t0).count());
                const uint64_t step = std::max(elapsed, slice);
                if (step >= remaining) {
                    res = VK_TIMEOUT;
                    break;
                }
                remaining -= step;
            }
        }
    }

    tel.last_wait_sem_res.store(static_cast<int32_t>(res), std::memory_order_relaxed);
    if ((res != VK_SUCCESS && !(res == VK_TIMEOUT && timeout == 0)) ||
        runtime.consume_post_thaw_wait_sem_trace()) {
        uint64_t target_val = (pWaitInfo && pWaitInfo->pValues && pWaitInfo->semaphoreCount > 0) ? pWaitInfo->pValues[0] : 0;
        SQR_LOG_INFO("[TRACE] vkWaitSemaphores(count=%u, val0=%llu, timeout=%llu) -> VkResult=%d",
                     pWaitInfo ? pWaitInfo->semaphoreCount : 0u,
                     static_cast<unsigned long long>(target_val),
                     static_cast<unsigned long long>(timeout),
                     static_cast<int>(res));
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdEndRendering2KHR(
    VkCommandBuffer commandBuffer, const void* pRenderingEndInfo) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());
    if (wcb->discard_until_reset) return;
    if (wcb->replayable) {
        wcb->invalidate_replay();
    }
    using PfnCmdEndRendering2KHR = void (VKAPI_CALL*)(VkCommandBuffer, const void*);
    auto fn = resolve_device_fn<PfnCmdEndRendering2KHR>(dev, "vkCmdEndRendering2KHR");
    if (fn) {
        fn(wcb->real, pRenderingEndInfo);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateQueryPool(
    VkDevice device, const VkQueryPoolCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkQueryPool* pQueryPool) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkQueryPool real_qp = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateQueryPool(wdev->real, pCreateInfo, pAllocator, &real_qp);
    if (res == VK_SUCCESS && pCreateInfo && pQueryPool) {
        VkQueryPool vh = alloc_virtual_handle<VkQueryPool>();
        QueryPoolRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_qp;
        rec.create_info = *pCreateInfo;
        rec.create_info.pNext = nullptr;
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.query_pools[vh] = rec;
        *pQueryPool = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyQueryPool(
    VkDevice device, VkQueryPool queryPool, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkQueryPool real_h = queryPool;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.query_pools.find(queryPool);
        if (it != dev.query_pools.end()) {
            real_h = it->second.real_handle;
            dev.query_pools.erase(it);
        }
        dev.query_not_ready_since.clear();
    }
    if (!dev.torn_down_for_freeze && dev.dispatch.DestroyQueryPool) {
        dev.dispatch.DestroyQueryPool(wdev->real, real_h, pAllocator);
    }
}

static uint64_t make_query_wait_key(VkQueryPool app_pool, uint32_t first_query) {
    const uint64_t p = reinterpret_cast<uint64_t>(app_pool);
    return (p * 0x9E3779B97F4A7C15ULL) ^ static_cast<uint64_t>(first_query);
}

static void fill_synthetic_available_query_results(
    const VkQueryPoolCreateInfo& ci,
    uint32_t queryCount,
    size_t dataSize,
    void* pData,
    VkDeviceSize stride,
    VkQueryResultFlags flags) {
    if (!pData || dataSize == 0) {
        return;
    }
    std::memset(pData, 0, dataSize);
    if ((flags & VK_QUERY_RESULT_WITH_AVAILABILITY_BIT) == 0) {
        return;
    }
    uint32_t value_elems = 1;
    if (ci.queryType == VK_QUERY_TYPE_PIPELINE_STATISTICS) {
        value_elems = static_cast<uint32_t>(__builtin_popcount(ci.pipelineStatistics));
    } else if (ci.queryType == VK_QUERY_TYPE_TRANSFORM_FEEDBACK_STREAM_EXT) {
        value_elems = 2;
    }
    const bool is_64 = (flags & VK_QUERY_RESULT_64_BIT) != 0;
    const size_t elem_sz = is_64 ? sizeof(uint64_t) : sizeof(uint32_t);
    const size_t avail_off = static_cast<size_t>(value_elems) * elem_sz;
    const size_t eff_stride = (stride > 0) ? static_cast<size_t>(stride) : (avail_off + elem_sz);
    auto* base = static_cast<uint8_t*>(pData);
    for (uint32_t i = 0; i < queryCount; ++i) {
        const size_t pos = static_cast<size_t>(i) * eff_stride + avail_off;
        if (pos + elem_sz > dataSize) {
            break;
        }
        if (is_64) {
            const uint64_t one = 1;
            std::memcpy(base + pos, &one, sizeof(one));
        } else {
            const uint32_t one = 1;
            std::memcpy(base + pos, &one, sizeof(one));
        }
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetQueryPoolResults(
    VkDevice device, VkQueryPool queryPool, uint32_t firstQuery, uint32_t queryCount,
    size_t dataSize, void* pData, VkDeviceSize stride, VkQueryResultFlags flags) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkQueryPool real_qp = queryPool;
    VkQueryPoolCreateInfo ci{};
    bool in_post_thaw_window = false;
    bool fast_burst_unblock = false;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.query_pools.find(queryPool);
        if (it != dev.query_pools.end()) {
            real_qp = it->second.real_handle;
            ci = it->second.create_info;
        }
        if (dev.has_thawed_once) {
            const auto now_chk = std::chrono::steady_clock::now();
            const auto elapsed = now_chk - dev.last_thaw_time;
            const bool recent_unblock =
                dev.has_unblocked_query_since_thaw &&
                (now_chk - dev.last_query_unblock_time < std::chrono::seconds(5));
            in_post_thaw_window = (elapsed < std::chrono::seconds(30)) || recent_unblock;
            fast_burst_unblock =
                dev.has_unblocked_query_since_thaw &&
                (now_chk - dev.last_query_unblock_time < std::chrono::seconds(2));
        }
    }

    auto fn = dev.dispatch.GetQueryPoolResults;
    if (!fn) {
        fn = resolve_device_fn<PFN_vkGetQueryPoolResults>(dev, "vkGetQueryPoolResults");
    }
    if (!fn) {
        return VK_ERROR_INITIALIZATION_FAILED;
    }

    if (!in_post_thaw_window) {
        return fn(wdev->real, real_qp, firstQuery, queryCount, dataSize, pData, stride, flags);
    }

    // Inside the post-THAW grace window: protect against queries stranded as VK_NOT_READY
    // by a FREEZE or dropped torn-frame submit (which otherwise spin-lock RenderThread forever!).
    // Once a stranded query burst is detected, drop per-query timeout from 150ms to 10ms so
    // draining dozens of stranded occlusion queries takes <1s instead of stalling past 30s.
    const auto stranded_timeout =
        fast_burst_unblock ? std::chrono::milliseconds(10) : std::chrono::milliseconds(150);
    if ((flags & VK_QUERY_RESULT_WAIT_BIT) != 0) {
        const VkQueryResultFlags poll_flags = flags & ~VK_QUERY_RESULT_WAIT_BIT;
        const auto start = std::chrono::steady_clock::now();
        while (true) {
            VkResult r = fn(wdev->real, real_qp, firstQuery, queryCount, dataSize, pData, stride, poll_flags);
            if (r != VK_NOT_READY) {
                return r;
            }
            if (std::chrono::steady_clock::now() - start >= stranded_timeout) {
                fill_synthetic_available_query_results(ci, queryCount, dataSize, pData, stride, flags);
                {
                    std::lock_guard<std::mutex> lock(dev.state_mutex);
                    dev.has_unblocked_query_since_thaw = true;
                    dev.last_query_unblock_time = std::chrono::steady_clock::now();
                }
                if (dev.query_unblock_log_budget.fetch_sub(1, std::memory_order_relaxed) > 0) {
                    SQR_LOG_WARN(
                        "[POST-THAW] Unblocked stranded WAIT vkGetQueryPoolResults(qp=%p, first=%u, count=%u, flags=0x%x) after %lld ms",
                        static_cast<void*>(queryPool), firstQuery, queryCount, static_cast<unsigned>(flags),
                        static_cast<long long>(stranded_timeout.count()));
                }
                return VK_SUCCESS;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
    }

    VkResult res = fn(wdev->real, real_qp, firstQuery, queryCount, dataSize, pData, stride, flags);
    const uint64_t qkey = make_query_wait_key(queryPool, firstQuery);
    if (res == VK_SUCCESS) {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.query_not_ready_since.erase(qkey);
        return VK_SUCCESS;
    }
    if (res == VK_NOT_READY) {
        const auto now = std::chrono::steady_clock::now();
        bool stranded = false;
        long long waited_ms = 0;
        {
            std::lock_guard<std::mutex> lock(dev.state_mutex);
            auto it = dev.query_not_ready_since.find(qkey);
            if (it == dev.query_not_ready_since.end()) {
                if (dev.query_not_ready_since.size() < 4096) {
                    dev.query_not_ready_since[qkey] = now;
                }
            } else {
                const auto dt = now - it->second;
                if (dt >= stranded_timeout) {
                    stranded = true;
                    waited_ms = std::chrono::duration_cast<std::chrono::milliseconds>(dt).count();
                    dev.query_not_ready_since.erase(it);
                    dev.has_unblocked_query_since_thaw = true;
                    dev.last_query_unblock_time = now;
                }
            }
        }
        if (stranded) {
            fill_synthetic_available_query_results(ci, queryCount, dataSize, pData, stride, flags);
            if (dev.query_unblock_log_budget.fetch_sub(1, std::memory_order_relaxed) > 0) {
                SQR_LOG_WARN(
                    "[POST-THAW] Unblocked stranded poll vkGetQueryPoolResults(qp=%p, first=%u, count=%u, flags=0x%x) after %lld ms",
                    static_cast<void*>(queryPool), firstQuery, queryCount, static_cast<unsigned>(flags), waited_ms);
            }
            return VK_SUCCESS;
        }
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdEndQuery(
    VkCommandBuffer commandBuffer, VkQueryPool queryPool, uint32_t query) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkQueryPool real_qp = queryPool;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_qp = translate_handle(dev.query_pools, queryPool);
        if (wcb->recorded_queries.size() < WrappedCommandBuffer::kMaxRecordedQueries) {
            wcb->recorded_queries.push_back({queryPool, query});
        }
    }
    if (dev.dispatch.CmdEndQuery) {
        dev.dispatch.CmdEndQuery(wcb->real, real_qp, query);
    }
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdWriteTimestamp(
    VkCommandBuffer commandBuffer, VkPipelineStageFlagBits pipelineStage,
    VkQueryPool queryPool, uint32_t query) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkQueryPool real_qp = queryPool;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_qp = translate_handle(dev.query_pools, queryPool);
        if (wcb->recorded_queries.size() < WrappedCommandBuffer::kMaxRecordedQueries) {
            wcb->recorded_queries.push_back({queryPool, query});
        }
    }
    if (dev.dispatch.CmdWriteTimestamp) {
        dev.dispatch.CmdWriteTimestamp(wcb->real, pipelineStage, real_qp, query);
    }
}

VKAPI_ATTR void VKAPI_CALL hook_vkCmdWriteTimestamp2(
    VkCommandBuffer commandBuffer, VkPipelineStageFlags2 stage,
    VkQueryPool queryPool, uint32_t query) {
    auto* wcb = unwrap_cmd(commandBuffer);
    auto& dev = *wcb->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkQueryPool real_qp = queryPool;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_qp = translate_handle(dev.query_pools, queryPool);
        if (wcb->recorded_queries.size() < WrappedCommandBuffer::kMaxRecordedQueries) {
            wcb->recorded_queries.push_back({queryPool, query});
        }
    }
    if (dev.dispatch.CmdWriteTimestamp2) {
        dev.dispatch.CmdWriteTimestamp2(wcb->real, stage, real_qp, query);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateEvent(
    VkDevice device, const VkEventCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkEvent* pEvent) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkEvent real_ev = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateEvent(wdev->real, pCreateInfo, pAllocator, &real_ev);
    if (res == VK_SUCCESS && pCreateInfo && pEvent) {
        VkEvent vh = alloc_virtual_handle<VkEvent>();
        EventRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_ev;
        rec.create_info = *pCreateInfo;
        rec.create_info.pNext = nullptr;
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.events[vh] = rec;
        *pEvent = vh;
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroyEvent(
    VkDevice device, VkEvent event, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkEvent real_h = event;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.events.find(event);
        if (it != dev.events.end()) {
            real_h = it->second.real_handle;
            dev.events.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze && dev.dispatch.DestroyEvent) {
        dev.dispatch.DestroyEvent(wdev->real, real_h, pAllocator);
    }
}

// ---------------------------------------------------------------------------
// Swapchain Hooks
// ---------------------------------------------------------------------------

VKAPI_ATTR VkResult VKAPI_CALL hook_vkCreateSwapchainKHR(
    VkDevice device, const VkSwapchainCreateInfoKHR* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkSwapchainKHR* pSwapchain) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkSwapchainCreateInfoKHR translated = *pCreateInfo;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        if (dev.instance_data) {
            std::lock_guard<std::mutex> ilock(dev.instance_data->state_mutex);
            translated.surface = translate_handle(dev.instance_data->surfaces, pCreateInfo->surface);
        }
        translated.oldSwapchain = translate_handle(dev.swapchains, pCreateInfo->oldSwapchain);
    }

    VkSwapchainKHR real_sc = VK_NULL_HANDLE;
    VkResult res = dev.dispatch.CreateSwapchainKHR(wdev->real, &translated, pAllocator, &real_sc);
    if (res == VK_SUCCESS && pCreateInfo && pSwapchain) {
        VkSwapchainKHR vh = alloc_virtual_handle<VkSwapchainKHR>();
        SwapchainRecord rec{};
        rec.app_handle = vh;
        rec.real_handle = real_sc;
        rec.create_info = *pCreateInfo;
        rec.create_info.pNext = nullptr;
        rec.create_info.oldSwapchain = VK_NULL_HANDLE;
        if (pCreateInfo->pQueueFamilyIndices && pCreateInfo->queueFamilyIndexCount > 0) {
            rec.queue_family_indices.assign(
                pCreateInfo->pQueueFamilyIndices,
                pCreateInfo->pQueueFamilyIndices + pCreateInfo->queueFamilyIndexCount);
        }
        {
            const auto* cur = static_cast<const VkBaseInStructure*>(pCreateInfo->pNext);
            while (cur) {
                if (cur->sType == VK_STRUCTURE_TYPE_IMAGE_FORMAT_LIST_CREATE_INFO) {
                    const auto* fl = reinterpret_cast<const VkImageFormatListCreateInfo*>(cur);
                    if (fl->pViewFormats && fl->viewFormatCount > 0) {
                        rec.view_formats.assign(fl->pViewFormats, fl->pViewFormats + fl->viewFormatCount);
                    }
                } else if (cur->sType == VK_STRUCTURE_TYPE_SWAPCHAIN_PRESENT_MODES_CREATE_INFO_EXT) {
                    const auto* pm = reinterpret_cast<const VkSwapchainPresentModesCreateInfoEXT*>(cur);
                    if (pm->pPresentModes && pm->presentModeCount > 0) {
                        rec.present_modes.assign(pm->pPresentModes, pm->pPresentModes + pm->presentModeCount);
                    }
                }
                cur = cur->pNext;
            }
        }
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        dev.swapchains[vh] = std::move(rec);
        *pSwapchain = vh;

        SQR_LOG_INFO("Tracked VkSwapchainKHR %p (real=%p, %ux%u, minImages=%u)",
                     static_cast<void*>(vh),
                     static_cast<void*>(real_sc),
                     pCreateInfo->imageExtent.width,
                     pCreateInfo->imageExtent.height,
                     pCreateInfo->minImageCount);
    }
    return res;
}

VKAPI_ATTR void VKAPI_CALL hook_vkDestroySwapchainKHR(
    VkDevice device, VkSwapchainKHR swapchain, const VkAllocationCallbacks* pAllocator) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkSwapchainKHR real_h = swapchain;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto it = dev.swapchains.find(swapchain);
        if (it != dev.swapchains.end()) {
            real_h = it->second.real_handle;
            for (VkImage img : it->second.app_images) {
                dev.images.erase(img);
            }
            dev.swapchains.erase(it);
        }
    }
    if (!dev.torn_down_for_freeze) {
        dev.dispatch.DestroySwapchainKHR(wdev->real, real_h, pAllocator);
    }
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkGetSwapchainImagesKHR(
    VkDevice device, VkSwapchainKHR swapchain, uint32_t* pSwapchainImageCount, VkImage* pSwapchainImages) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    VkSwapchainKHR real_sc = swapchain;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        real_sc = translate_handle(dev.swapchains, swapchain);
    }

    if (!pSwapchainImages) {
        return dev.dispatch.GetSwapchainImagesKHR(wdev->real, real_sc, pSwapchainImageCount, nullptr);
    }

    uint32_t req = pSwapchainImageCount ? *pSwapchainImageCount : 0;
    std::vector<VkImage> real_imgs(req, VK_NULL_HANDLE);
    VkResult res = dev.dispatch.GetSwapchainImagesKHR(wdev->real, real_sc, pSwapchainImageCount, real_imgs.data());
    if ((res == VK_SUCCESS || res == VK_INCOMPLETE) && pSwapchainImageCount) {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        auto sc_it = dev.swapchains.find(swapchain);
        uint32_t count = *pSwapchainImageCount;
        if (sc_it != dev.swapchains.end()) {
            // Return cached virtual swapchain image handles if already queried, else allocate new unique handles.
            if (sc_it->second.app_images.size() < count) {
                sc_it->second.app_images.reserve(count);
                for (uint32_t i = static_cast<uint32_t>(sc_it->second.app_images.size()); i < count; ++i) {
                    VkImage vh = alloc_virtual_handle<VkImage>();
                    ImageRecord irec{};
                    irec.app_handle = vh;
                    irec.real_handle = real_imgs[i];
                    irec.is_swapchain_image = true;
                    dev.images[vh] = irec;
                    sc_it->second.app_images.push_back(vh);
                }
            }
            for (uint32_t i = 0; i < count; ++i) {
                VkImage vh = sc_it->second.app_images[i];
                dev.images[vh].real_handle = real_imgs[i];
                pSwapchainImages[i] = vh;
            }
        } else {
            for (uint32_t i = 0; i < count; ++i) {
                pSwapchainImages[i] = real_imgs[i];
            }
        }
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkAcquireNextImageKHR(
    VkDevice device, VkSwapchainKHR swapchain, uint64_t timeout,
    VkSemaphore semaphore, VkFence fence, uint32_t* pImageIndex) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    auto& runtime = LayerRuntime::instance();
    auto& tel = runtime.telemetry();
    tel.acquires.fetch_add(1, std::memory_order_relaxed);

    auto run_once = [&](uint64_t slice_timeout) -> VkResult {
        std::shared_lock<std::shared_mutex> gate(runtime.freeze_gate());
        VkSwapchainKHR real_sc = swapchain;
        VkSemaphore real_sem = semaphore;
        VkFence real_fence = fence;
        {
            std::lock_guard<std::mutex> lock(dev.state_mutex);
            real_sc = translate_handle(dev.swapchains, swapchain);
            real_sem = translate_handle(dev.semaphores, semaphore);
            auto fit = dev.fences.find(fence);
            if (fit != dev.fences.end()) {
                fit->second.used_as_present_fence = true;
                real_fence = fit->second.real_handle;
            } else {
                real_fence = fence;
            }
            auto sit = dev.semaphores.find(semaphore);
            if (sit != dev.semaphores.end()) {
                sit->second.acquired_pending = false;
            }
        }
        VkResult r = dev.dispatch.AcquireNextImageKHR(
            wdev->real, real_sc, slice_timeout, real_sem, real_fence, pImageIndex);
        if (r == VK_SUCCESS || r == VK_SUBOPTIMAL_KHR) {
            std::lock_guard<std::mutex> lock(dev.state_mutex);
            auto sc_it = dev.swapchains.find(swapchain);
            if (sc_it != dev.swapchains.end()) {
                sc_it->second.frame_acquired_in_flight = true;
                sc_it->second.last_acquire_semaphore = semaphore;
            }
            auto sit = dev.semaphores.find(semaphore);
            if (sit != dev.semaphores.end() && sit->second.semaphore_type == VK_SEMAPHORE_TYPE_BINARY) {
                sit->second.binary_signaled = true;
            }
        }
        return r;
    };

    VkResult res = VK_SUCCESS;
    if (timeout == 0) {
        res = run_once(0);
    } else {
        ScopedAtomicCounter active_guard(tel.active_acquires);
        const bool infinite = (timeout == UINT64_MAX);
        uint64_t remaining = timeout;
        while (true) {
            uint64_t slice = infinite ? kFreezeSafeWaitSliceNs : std::min(remaining, kFreezeSafeWaitSliceNs);
            const auto t0 = std::chrono::steady_clock::now();
            res = run_once(slice);
            if (res != VK_TIMEOUT) {
                break;
            }
            if (runtime.is_freeze_requested()) {
                std::shared_lock<std::shared_mutex> pause_gate(runtime.freeze_gate());
                continue;
            }
            if (!infinite) {
                const uint64_t elapsed = static_cast<uint64_t>(
                    std::chrono::duration_cast<std::chrono::nanoseconds>(
                        std::chrono::steady_clock::now() - t0).count());
                const uint64_t step = std::max(elapsed, slice);
                if (step >= remaining) {
                    res = VK_TIMEOUT;
                    break;
                }
                remaining -= step;
            }
        }
    }

    tel.last_acquire_res.store(static_cast<int32_t>(res), std::memory_order_relaxed);
    if ((res != VK_SUCCESS && !(res == VK_TIMEOUT && timeout == 0)) || runtime.consume_post_thaw_trace()) {
        SQR_LOG_INFO("[TRACE] vkAcquireNextImageKHR(sc=%p, idx=%u, sem=%p, fence=%p) -> VkResult=%d",
                     static_cast<void*>(swapchain), pImageIndex ? *pImageIndex : 0u,
                     static_cast<void*>(semaphore), static_cast<void*>(fence), static_cast<int>(res));
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkAcquireNextImage2KHR(
    VkDevice device, const VkAcquireNextImageInfoKHR* pAcquireInfo, uint32_t* pImageIndex) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    auto& runtime = LayerRuntime::instance();
    auto& tel = runtime.telemetry();
    tel.acquires.fetch_add(1, std::memory_order_relaxed);

    if (!pAcquireInfo) {
        std::shared_lock<std::shared_mutex> gate(runtime.freeze_gate());
        auto fn = resolve_device_fn<PFN_vkAcquireNextImage2KHR>(dev, "vkAcquireNextImage2KHR");
        return fn ? fn(wdev->real, nullptr, pImageIndex) : VK_ERROR_EXTENSION_NOT_PRESENT;
    }

    auto run_once = [&](uint64_t slice_timeout) -> VkResult {
        std::shared_lock<std::shared_mutex> gate(runtime.freeze_gate());
        auto fn = resolve_device_fn<PFN_vkAcquireNextImage2KHR>(dev, "vkAcquireNextImage2KHR");
        if (!fn) {
            return VK_ERROR_EXTENSION_NOT_PRESENT;
        }
        VkAcquireNextImageInfoKHR translated = *pAcquireInfo;
        translated.timeout = slice_timeout;
        {
            std::lock_guard<std::mutex> lock(dev.state_mutex);
            translated.swapchain = translate_handle(dev.swapchains, pAcquireInfo->swapchain);
            translated.semaphore = translate_handle(dev.semaphores, pAcquireInfo->semaphore);
            auto fit = dev.fences.find(pAcquireInfo->fence);
            if (fit != dev.fences.end()) {
                fit->second.used_as_present_fence = true;
                translated.fence = fit->second.real_handle;
            }
            auto sit = dev.semaphores.find(pAcquireInfo->semaphore);
            if (sit != dev.semaphores.end()) {
                sit->second.acquired_pending = false;
            }
        }
        VkResult r = fn(wdev->real, &translated, pImageIndex);
        if (r == VK_SUCCESS || r == VK_SUBOPTIMAL_KHR) {
            std::lock_guard<std::mutex> lock(dev.state_mutex);
            auto sc_it = dev.swapchains.find(pAcquireInfo->swapchain);
            if (sc_it != dev.swapchains.end()) {
                sc_it->second.frame_acquired_in_flight = true;
                sc_it->second.last_acquire_semaphore = pAcquireInfo->semaphore;
            }
            auto sit = dev.semaphores.find(pAcquireInfo->semaphore);
            if (sit != dev.semaphores.end() && sit->second.semaphore_type == VK_SEMAPHORE_TYPE_BINARY) {
                sit->second.binary_signaled = true;
            }
        }
        return r;
    };

    const uint64_t timeout = pAcquireInfo->timeout;
    VkResult res = VK_SUCCESS;
    if (timeout == 0) {
        res = run_once(0);
    } else {
        ScopedAtomicCounter active_guard(tel.active_acquires);
        const bool infinite = (timeout == UINT64_MAX);
        uint64_t remaining = timeout;
        while (true) {
            uint64_t slice = infinite ? kFreezeSafeWaitSliceNs : std::min(remaining, kFreezeSafeWaitSliceNs);
            const auto t0 = std::chrono::steady_clock::now();
            res = run_once(slice);
            if (res != VK_TIMEOUT) {
                break;
            }
            if (runtime.is_freeze_requested()) {
                std::shared_lock<std::shared_mutex> pause_gate(runtime.freeze_gate());
                continue;
            }
            if (!infinite) {
                const uint64_t elapsed = static_cast<uint64_t>(
                    std::chrono::duration_cast<std::chrono::nanoseconds>(
                        std::chrono::steady_clock::now() - t0).count());
                const uint64_t step = std::max(elapsed, slice);
                if (step >= remaining) {
                    res = VK_TIMEOUT;
                    break;
                }
                remaining -= step;
            }
        }
    }

    tel.last_acquire_res.store(static_cast<int32_t>(res), std::memory_order_relaxed);
    if ((res != VK_SUCCESS && !(res == VK_TIMEOUT && timeout == 0)) || runtime.consume_post_thaw_trace()) {
        SQR_LOG_INFO("[TRACE] vkAcquireNextImage2KHR(sc=%p, idx=%u, sem=%p, fence=%p) -> VkResult=%d",
                     static_cast<void*>(pAcquireInfo->swapchain), pImageIndex ? *pImageIndex : 0u,
                     static_cast<void*>(pAcquireInfo->semaphore), static_cast<void*>(pAcquireInfo->fence),
                     static_cast<int>(res));
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkQueuePresentKHR(
    VkQueue queue, const VkPresentInfoKHR* pPresentInfo) {
    auto* wq = unwrap_queue(queue);
    auto& dev = *wq->device_data;
    auto& runtime = LayerRuntime::instance();
    auto& tel = runtime.telemetry();
    std::shared_lock<std::shared_mutex> gate(runtime.freeze_gate());

    VkPresentInfoKHR translated = *pPresentInfo;
    std::vector<VkSemaphore> real_sems(pPresentInfo->waitSemaphoreCount);
    std::vector<VkSemaphore> drain_sems;
    std::vector<VkSwapchainKHR> real_scs(pPresentInfo->swapchainCount);
    VkSwapchainPresentFenceInfoEXT fence_info_copy{};
    std::vector<VkFence> real_present_fences;
    std::vector<std::vector<uint8_t>> pnext_storage;
    bool force_out_of_date = false;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        if (dev.dropping_torn_frame) {
            SQR_LOG_INFO("[POST-THAW] Torn frame drained cleanly (%u submit(s) dropped before vkQueuePresentKHR)",
                         dev.torn_frame_submits_dropped);
            dev.dropping_torn_frame = false;
            dev.torn_frame_submits_dropped = 0;
        }
        for (uint32_t i = 0; i < pPresentInfo->waitSemaphoreCount; ++i) {
            VkSemaphore app_sem = pPresentInfo->pWaitSemaphores[i];
            auto sit = dev.semaphores.find(app_sem);
            if (sit != dev.semaphores.end()) {
                real_sems[i] = sit->second.real_handle;
                if (sit->second.semaphore_type == VK_SEMAPHORE_TYPE_BINARY) {
                    if (sit->second.binary_signaled) {
                        drain_sems.push_back(sit->second.real_handle);
                    }
                    sit->second.binary_signaled = false;
                }
            } else {
                real_sems[i] = app_sem;
            }
        }
        for (uint32_t i = 0; i < pPresentInfo->swapchainCount; ++i) {
            VkSwapchainKHR app_sc = pPresentInfo->pSwapchains[i];
            auto it = dev.swapchains.find(app_sc);
            if (it != dev.swapchains.end()) {
                real_scs[i] = it->second.real_handle;
                it->second.frame_acquired_in_flight = false;
                it->second.last_acquire_semaphore = VK_NULL_HANDLE;
                if (it->second.trigger_out_of_date_once) {
                    it->second.trigger_out_of_date_once = false;
                    force_out_of_date = true;
                }
            } else {
                real_scs[i] = app_sc;
            }
        }
        // Translate VkSwapchainPresentFenceInfoEXT/KHR::pFences anywhere in pPresentInfo->pNext
        std::vector<const VkBaseInStructure*> before;
        const VkSwapchainPresentFenceInfoEXT* orig_fi = nullptr;
        {
            const auto* cur = static_cast<const VkBaseInStructure*>(pPresentInfo->pNext);
            while (cur) {
                if (cur->sType == VK_STRUCTURE_TYPE_SWAPCHAIN_PRESENT_FENCE_INFO_EXT) {
                    orig_fi = reinterpret_cast<const VkSwapchainPresentFenceInfoEXT*>(cur);
                    break;
                }
                before.push_back(cur);
                cur = cur->pNext;
            }
        }
        if (orig_fi) {
            fence_info_copy = *orig_fi;
            if (orig_fi->pFences && orig_fi->swapchainCount > 0) {
                real_present_fences.resize(orig_fi->swapchainCount);
                for (uint32_t i = 0; i < orig_fi->swapchainCount; ++i) {
                    auto fit = dev.fences.find(orig_fi->pFences[i]);
                    if (fit != dev.fences.end()) {
                        fit->second.used_as_present_fence = true;
                        real_present_fences[i] = fit->second.real_handle;
                    } else {
                        real_present_fences[i] = orig_fi->pFences[i];
                    }
                }
                fence_info_copy.pFences = real_present_fences.data();
            }
            if (before.empty()) {
                translated.pNext = &fence_info_copy;
            } else {
                const void* tail = &fence_info_copy;
                bool rebuilt = true;
                pnext_storage.reserve(before.size());
                for (auto it = before.rbegin(); it != before.rend(); ++it) {
                    const auto* node = *it;
                    size_t sz = 0;
                    switch (node->sType) {
                        case VK_STRUCTURE_TYPE_PRESENT_ID_KHR:
                            sz = sizeof(VkPresentIdKHR);
                            break;
                        case VK_STRUCTURE_TYPE_SWAPCHAIN_PRESENT_MODE_INFO_EXT:
                            sz = sizeof(VkSwapchainPresentModeInfoEXT);
                            break;
                        case VK_STRUCTURE_TYPE_PRESENT_REGIONS_KHR:
                            sz = sizeof(VkPresentRegionsKHR);
                            break;
                        case VK_STRUCTURE_TYPE_DEVICE_GROUP_PRESENT_INFO_KHR:
                            sz = sizeof(VkDeviceGroupPresentInfoKHR);
                            break;
                        case VK_STRUCTURE_TYPE_DISPLAY_PRESENT_INFO_KHR:
                            sz = sizeof(VkDisplayPresentInfoKHR);
                            break;
                        case VK_STRUCTURE_TYPE_PRESENT_TIMES_INFO_GOOGLE:
                            sz = sizeof(VkPresentTimesInfoGOOGLE);
                            break;
                        default:
                            if (static_cast<uint32_t>(node->sType) == 1000479002u) {
                                // VkPresentId2KHR: { sType, pNext, swapchainCount, pPresentIds } = 32 bytes on 64-bit
                                sz = sizeof(VkPresentIdKHR);
                                break;
                            }
                            SQR_LOG_WARN(
                                "vkQueuePresentKHR: unknown sType=%d before VkSwapchainPresentFenceInfoEXT",
                                static_cast<int>(node->sType));
                            rebuilt = false;
                            break;
                    }
                    if (!rebuilt) break;
                    pnext_storage.emplace_back(sz);
                    std::memcpy(pnext_storage.back().data(), node, sz);
                    auto* out_hdr = reinterpret_cast<VkBaseOutStructure*>(pnext_storage.back().data());
                    out_hdr->pNext = const_cast<VkBaseOutStructure*>(static_cast<const VkBaseOutStructure*>(tail));
                    tail = out_hdr;
                }
                translated.pNext = rebuilt ? tail : static_cast<const void*>(&fence_info_copy);
            }
        }
    }
    translated.pWaitSemaphores = real_sems.empty() ? nullptr : real_sems.data();
    translated.pSwapchains = real_scs.empty() ? nullptr : real_scs.data();

    if (force_out_of_date) {
        if (pPresentInfo->pResults) {
            for (uint32_t i = 0; i < pPresentInfo->swapchainCount; ++i) {
                pPresentInfo->pResults[i] = VK_ERROR_OUT_OF_DATE_KHR;
            }
        }
        // Drain any signaled binary wait semaphores AND signal any VkSwapchainPresentFenceInfoEXT fences
        // so DXVK/VKD3D-Proton never leave binary semaphores dangling or deadlock waiting on present fences!
        if (dev.dispatch.QueueSubmit) {
            VkFence first_fence = VK_NULL_HANDLE;
            size_t fence_start = 0;
            for (size_t i = 0; i < real_present_fences.size(); ++i) {
                if (real_present_fences[i] != VK_NULL_HANDLE) {
                    first_fence = real_present_fences[i];
                    fence_start = i + 1;
                    break;
                }
            }
            if (!drain_sems.empty()) {
                std::vector<VkPipelineStageFlags> stages(drain_sems.size(), VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT);
                VkSubmitInfo drain_si{};
                drain_si.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO;
                drain_si.waitSemaphoreCount = static_cast<uint32_t>(drain_sems.size());
                drain_si.pWaitSemaphores = drain_sems.data();
                drain_si.pWaitDstStageMask = stages.data();
                dev.dispatch.QueueSubmit(wq->real, 1, &drain_si, first_fence);
            } else if (first_fence != VK_NULL_HANDLE) {
                dev.dispatch.QueueSubmit(wq->real, 0, nullptr, first_fence);
            }
            for (size_t i = fence_start; i < real_present_fences.size(); ++i) {
                if (real_present_fences[i] != VK_NULL_HANDLE) {
                    dev.dispatch.QueueSubmit(wq->real, 0, nullptr, real_present_fences[i]);
                }
            }
        }
        tel.presents_ood.fetch_add(1, std::memory_order_relaxed);
        tel.last_present_res.store(static_cast<int32_t>(VK_ERROR_OUT_OF_DATE_KHR), std::memory_order_relaxed);
        tel.present_epoch.fetch_add(1, std::memory_order_release);
        SQR_LOG_INFO("[POST-THAW] vkQueuePresentKHR forced VK_ERROR_OUT_OF_DATE_KHR (drained=%zu wait sems, signaled=%zu fences)",
                     drain_sems.size(), real_present_fences.size());
        return VK_ERROR_OUT_OF_DATE_KHR;
    }

    VkResult res = dev.dispatch.QueuePresentKHR(wq->real, &translated);
    tel.last_present_res.store(static_cast<int32_t>(res), std::memory_order_relaxed);
    tel.present_epoch.fetch_add(1, std::memory_order_release);
    if (res == VK_SUCCESS || res == VK_SUBOPTIMAL_KHR) {
        tel.presents_ok.fetch_add(1, std::memory_order_relaxed);
        runtime.increment_present_count();
    } else if (res == VK_ERROR_OUT_OF_DATE_KHR) {
        tel.presents_ood.fetch_add(1, std::memory_order_relaxed);
    }
    if (res != VK_SUCCESS || runtime.consume_post_thaw_trace()) {
        SQR_LOG_INFO("[TRACE] vkQueuePresentKHR(waitSems=%u, scs=%u, fences=%zu) -> VkResult=%d",
                     pPresentInfo->waitSemaphoreCount, pPresentInfo->swapchainCount,
                     real_present_fences.size(), static_cast<int>(res));
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkReleaseSwapchainImagesKHR(
    VkDevice device, const VkReleaseSwapchainImagesInfoEXT* pReleaseInfo) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());

    auto fn = reinterpret_cast<PFN_vkReleaseSwapchainImagesEXT>(
        dev.dispatch.GetDeviceProcAddr(wdev->real, "vkReleaseSwapchainImagesKHR"));
    if (!fn) {
        fn = reinterpret_cast<PFN_vkReleaseSwapchainImagesEXT>(
            dev.dispatch.GetDeviceProcAddr(wdev->real, "vkReleaseSwapchainImagesEXT"));
    }
    if (!fn) {
        return VK_ERROR_EXTENSION_NOT_PRESENT;
    }
    if (!pReleaseInfo) {
        return fn(wdev->real, nullptr);
    }
    VkReleaseSwapchainImagesInfoEXT translated = *pReleaseInfo;
    {
        std::lock_guard<std::mutex> lock(dev.state_mutex);
        translated.swapchain = translate_handle(dev.swapchains, pReleaseInfo->swapchain);
    }
    return fn(wdev->real, &translated);
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkWaitForPresentKHR(
    VkDevice device, VkSwapchainKHR swapchain, uint64_t presentId, uint64_t timeout) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    auto& runtime = LayerRuntime::instance();
    auto& tel = runtime.telemetry();

    auto run_once = [&](uint64_t slice_timeout) -> VkResult {
        std::shared_lock<std::shared_mutex> gate(runtime.freeze_gate());
        VkSwapchainKHR real_sc = swapchain;
        bool was_thawed = false;
        {
            std::lock_guard<std::mutex> lock(dev.state_mutex);
            auto it = dev.swapchains.find(swapchain);
            if (it != dev.swapchains.end()) {
                real_sc = it->second.real_handle;
                was_thawed = it->second.thawed_swapchain;
            }
        }
        if (was_thawed) {
            return VK_ERROR_OUT_OF_DATE_KHR;
        }
        auto fn = resolve_device_fn<PFN_vkWaitForPresentKHR>(dev, "vkWaitForPresentKHR");
        if (!fn) {
            return VK_ERROR_EXTENSION_NOT_PRESENT;
        }
        return fn(wdev->real, real_sc, presentId, slice_timeout);
    };

    VkResult res = VK_SUCCESS;
    if (timeout == 0) {
        res = run_once(0);
    } else {
        ScopedAtomicCounter active_guard(tel.active_wait_presents);
        const bool infinite = (timeout == UINT64_MAX);
        uint64_t remaining = timeout;
        while (true) {
            uint64_t slice = infinite ? kFreezeSafeWaitSliceNs : std::min(remaining, kFreezeSafeWaitSliceNs);
            const auto t0 = std::chrono::steady_clock::now();
            res = run_once(slice);
            if (res != VK_TIMEOUT) {
                break;
            }
            if (runtime.is_freeze_requested()) {
                std::shared_lock<std::shared_mutex> pause_gate(runtime.freeze_gate());
                continue;
            }
            if (!infinite) {
                const uint64_t elapsed = static_cast<uint64_t>(
                    std::chrono::duration_cast<std::chrono::nanoseconds>(
                        std::chrono::steady_clock::now() - t0).count());
                const uint64_t step = std::max(elapsed, slice);
                if (step >= remaining) {
                    res = VK_TIMEOUT;
                    break;
                }
                remaining -= step;
            }
        }
    }

    bool should_log = runtime.consume_post_thaw_trace();
    if (!should_log && res != VK_SUCCESS && res != VK_TIMEOUT) {
        uint32_t cur = dev.wait_present_err_log_budget.load(std::memory_order_relaxed);
        while (cur > 0 && !dev.wait_present_err_log_budget.compare_exchange_weak(cur, cur - 1, std::memory_order_relaxed)) {}
        should_log = (cur > 0);
    }
    if (should_log) {
        SQR_LOG_INFO("[TRACE] vkWaitForPresentKHR(sc=%p, presentId=%llu) -> VkResult=%d",
                     static_cast<void*>(swapchain), static_cast<unsigned long long>(presentId),
                     static_cast<int>(res));
    }
    return res;
}

VKAPI_ATTR VkResult VKAPI_CALL hook_vkWaitForPresent2KHR(
    VkDevice device, VkSwapchainKHR swapchain, const void* pPresentWait2Info) {
    auto* wdev = unwrap_dev(device);
    auto& dev = *wdev->device_data;
    auto& runtime = LayerRuntime::instance();
    auto& tel = runtime.telemetry();
    using PFN_sqr_vkWaitForPresent2KHR = VkResult (VKAPI_CALL*)(VkDevice, VkSwapchainKHR, const void*);

    if (!pPresentWait2Info) {
        std::shared_lock<std::shared_mutex> gate(runtime.freeze_gate());
        auto fn = resolve_device_fn<PFN_sqr_vkWaitForPresent2KHR>(dev, "vkWaitForPresent2KHR");
        return fn ? fn(wdev->real, translate_handle(dev.swapchains, swapchain), nullptr) : VK_ERROR_EXTENSION_NOT_PRESENT;
    }

    const auto* orig_info = static_cast<const SqrPresentWait2InfoKHR*>(pPresentWait2Info);
    const uint64_t timeout = orig_info->timeout;

    auto run_once = [&](uint64_t slice_timeout) -> VkResult {
        std::shared_lock<std::shared_mutex> gate(runtime.freeze_gate());
        VkSwapchainKHR real_sc = swapchain;
        bool was_thawed = false;
        {
            std::lock_guard<std::mutex> lock(dev.state_mutex);
            auto it = dev.swapchains.find(swapchain);
            if (it != dev.swapchains.end()) {
                real_sc = it->second.real_handle;
                was_thawed = it->second.thawed_swapchain;
            }
        }
        if (was_thawed) {
            return VK_ERROR_OUT_OF_DATE_KHR;
        }
        auto fn = resolve_device_fn<PFN_sqr_vkWaitForPresent2KHR>(dev, "vkWaitForPresent2KHR");
        if (!fn) {
            return VK_ERROR_EXTENSION_NOT_PRESENT;
        }
        SqrPresentWait2InfoKHR sliced = *orig_info;
        sliced.timeout = slice_timeout;
        return fn(wdev->real, real_sc, &sliced);
    };

    VkResult res = VK_SUCCESS;
    if (timeout == 0) {
        res = run_once(0);
    } else {
        ScopedAtomicCounter active_guard(tel.active_wait_presents);
        const bool infinite = (timeout == UINT64_MAX);
        uint64_t remaining = timeout;
        while (true) {
            uint64_t slice = infinite ? kFreezeSafeWaitSliceNs : std::min(remaining, kFreezeSafeWaitSliceNs);
            const auto t0 = std::chrono::steady_clock::now();
            res = run_once(slice);
            if (res != VK_TIMEOUT) {
                break;
            }
            if (runtime.is_freeze_requested()) {
                std::shared_lock<std::shared_mutex> pause_gate(runtime.freeze_gate());
                continue;
            }
            if (!infinite) {
                const uint64_t elapsed = static_cast<uint64_t>(
                    std::chrono::duration_cast<std::chrono::nanoseconds>(
                        std::chrono::steady_clock::now() - t0).count());
                const uint64_t step = std::max(elapsed, slice);
                if (step >= remaining) {
                    res = VK_TIMEOUT;
                    break;
                }
                remaining -= step;
            }
        }
    }

    bool should_log = runtime.consume_post_thaw_trace();
    if (!should_log && res != VK_SUCCESS && res != VK_TIMEOUT) {
        uint32_t cur = dev.wait_present_err_log_budget.load(std::memory_order_relaxed);
        while (cur > 0 && !dev.wait_present_err_log_budget.compare_exchange_weak(cur, cur - 1, std::memory_order_relaxed)) {}
        should_log = (cur > 0);
    }
    if (should_log) {
        SQR_LOG_INFO("[TRACE] vkWaitForPresent2KHR(sc=%p, presentId=%llu) -> VkResult=%d",
                     static_cast<void*>(swapchain), static_cast<unsigned long long>(orig_info->presentId),
                     static_cast<int>(res));
    }
    return res;
}

} // namespace sqr
