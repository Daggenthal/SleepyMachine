// Vulkan 1.3 DXVK/VKD3D-like stress & bit-exact 64 MiB DEVICE_LOCAL VRAM integrity test.
//
// Exercises:
//   - Vulkan 1.3 VkPhysicalDeviceFeatures2 + Vulkan12/13Features pNext chain on vkCreateDevice
//   - vkGetDeviceQueue2, vkGetBufferMemoryRequirements2, vkBindBufferMemory2
//   - vkCreateBufferView, vkCreateQueryPool, vkCreateEvent
//   - vkCmdCopyBuffer2, vkCmdPipelineBarrier2, vkQueueSubmit2 (auto-generated + stateful hooks)
//   - Uploads 64 MiB deterministic pattern into pure DEVICE_LOCAL VRAM, waits for external
//     FREEZE -> THAW (via IPC), then reads all 64 MiB back from VRAM and verifies 100% bit-exactness!

#include <vulkan/vulkan.h>

#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <vector>

namespace {

constexpr VkDeviceSize kVramBytes = 64ull * 1024ull * 1024ull; // 64 MiB pure DEVICE_LOCAL VRAM
constexpr size_t kWordCount = static_cast<size_t>(kVramBytes / sizeof(uint32_t));

uint32_t expected_word(size_t idx) {
    return static_cast<uint32_t>((idx * 2654435761u) ^ 0xA5A55A5Au);
}

#define VK_CHECK(expr)                                                                         \
    do {                                                                                       \
        VkResult _r = (expr);                                                                  \
        if (_r != VK_SUCCESS) {                                                                \
            std::fprintf(stderr, "VK_CHECK failed at line %d: %s -> %d\n", __LINE__, #expr,    \
                         static_cast<int>(_r));                                                \
            std::exit(1);                                                                      \
        }                                                                                      \
    } while (0)

uint32_t find_mem_type(
    const VkPhysicalDeviceMemoryProperties& props,
    uint32_t type_bits,
    VkMemoryPropertyFlags req,
    VkMemoryPropertyFlags forbid = 0) {
    for (uint32_t i = 0; i < props.memoryTypeCount; ++i) {
        if ((type_bits & (1u << i)) == 0) continue;
        VkMemoryPropertyFlags f = props.memoryTypes[i].propertyFlags;
        if ((f & req) == req && (f & forbid) == 0) return i;
    }
    std::fprintf(stderr, "Failed to find memory type req=0x%x forbid=0x%x\n", req, forbid);
    std::exit(2);
}

} // namespace

int main() {
    VkApplicationInfo app{};
    app.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO;
    app.pApplicationName = "vk13_vram_integrity_test";
    app.apiVersion = VK_API_VERSION_1_3;

    VkInstanceCreateInfo ici{};
    ici.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO;
    ici.pApplicationInfo = &app;

    VkInstance inst = VK_NULL_HANDLE;
    VK_CHECK(vkCreateInstance(&ici, nullptr, &inst));

    uint32_t phys_count = 0;
    VK_CHECK(vkEnumeratePhysicalDevices(inst, &phys_count, nullptr));
    std::vector<VkPhysicalDevice> phys_list(phys_count);
    VK_CHECK(vkEnumeratePhysicalDevices(inst, &phys_count, phys_list.data()));
    VkPhysicalDevice phys = phys_list[0];

    VkPhysicalDeviceProperties2 props2{};
    props2.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2;
    vkGetPhysicalDeviceProperties2(phys, &props2);
    std::printf("Using GPU: %s (API %u.%u.%u)\n",
                props2.properties.deviceName,
                VK_API_VERSION_MAJOR(props2.properties.apiVersion),
                VK_API_VERSION_MINOR(props2.properties.apiVersion),
                VK_API_VERSION_PATCH(props2.properties.apiVersion));

    VkPhysicalDeviceMemoryProperties mem_props{};
    vkGetPhysicalDeviceMemoryProperties(phys, &mem_props);

    float prio = 1.0f;
    VkDeviceQueueCreateInfo qci{};
    qci.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO;
    qci.queueFamilyIndex = 0;
    qci.queueCount = 1;
    qci.pQueuePriorities = &prio;

    // Enable Vulkan 1.2 + 1.3 features via pNext (same pattern as DXVK / VKD3D-Proton)
    VkPhysicalDeviceVulkan13Features f13{};
    f13.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_3_FEATURES;
    f13.synchronization2 = VK_TRUE;
    f13.dynamicRendering = VK_TRUE;

    VkPhysicalDeviceVulkan12Features f12{};
    f12.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_FEATURES;
    f12.pNext = &f13;
    f12.timelineSemaphore = VK_TRUE;

    VkPhysicalDeviceFeatures2 f2{};
    f2.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_FEATURES_2;
    f2.pNext = &f12;

    VkDeviceCreateInfo dci{};
    dci.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO;
    dci.pNext = &f2;
    dci.queueCreateInfoCount = 1;
    dci.pQueueCreateInfos = &qci;

    VkDevice dev = VK_NULL_HANDLE;
    VK_CHECK(vkCreateDevice(phys, &dci, nullptr, &dev));

    VkDeviceQueueInfo2 qi2{};
    qi2.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_INFO_2;
    qi2.queueFamilyIndex = 0;
    qi2.queueIndex = 0;
    VkQueue queue = VK_NULL_HANDLE;
    vkGetDeviceQueue2(dev, &qi2, &queue);

    // Create 64 MiB pure DEVICE_LOCAL VRAM buffer + 64 MiB HOST_VISIBLE staging buffer
    VkBufferCreateInfo bci{};
    bci.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO;
    bci.size = kVramBytes;
    bci.usage = VK_BUFFER_USAGE_TRANSFER_SRC_BIT | VK_BUFFER_USAGE_TRANSFER_DST_BIT |
                VK_BUFFER_USAGE_STORAGE_BUFFER_BIT | VK_BUFFER_USAGE_UNIFORM_TEXEL_BUFFER_BIT;
    bci.sharingMode = VK_SHARING_MODE_EXCLUSIVE;

    VkBuffer vram_buf = VK_NULL_HANDLE;
    VkBuffer stage_buf = VK_NULL_HANDLE;
    VK_CHECK(vkCreateBuffer(dev, &bci, nullptr, &vram_buf));
    VK_CHECK(vkCreateBuffer(dev, &bci, nullptr, &stage_buf));

    VkBufferMemoryRequirementsInfo2 req_in{};
    req_in.sType = VK_STRUCTURE_TYPE_BUFFER_MEMORY_REQUIREMENTS_INFO_2;
    req_in.buffer = vram_buf;
    VkMemoryRequirements2 vram_reqs{};
    vram_reqs.sType = VK_STRUCTURE_TYPE_MEMORY_REQUIREMENTS_2;
    vkGetBufferMemoryRequirements2(dev, &req_in, &vram_reqs);

    req_in.buffer = stage_buf;
    VkMemoryRequirements2 stage_reqs{};
    stage_reqs.sType = VK_STRUCTURE_TYPE_MEMORY_REQUIREMENTS_2;
    vkGetBufferMemoryRequirements2(dev, &req_in, &stage_reqs);

    VkMemoryAllocateInfo mai{};
    mai.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO;
    mai.allocationSize = vram_reqs.memoryRequirements.size;
    mai.memoryTypeIndex = find_mem_type(
        mem_props, vram_reqs.memoryRequirements.memoryTypeBits,
        VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT, VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT);
    VkDeviceMemory vram_mem = VK_NULL_HANDLE;
    VK_CHECK(vkAllocateMemory(dev, &mai, nullptr, &vram_mem));

    mai.allocationSize = stage_reqs.memoryRequirements.size;
    mai.memoryTypeIndex = find_mem_type(
        mem_props, stage_reqs.memoryRequirements.memoryTypeBits,
        VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT);
    VkDeviceMemory stage_mem = VK_NULL_HANDLE;
    VK_CHECK(vkAllocateMemory(dev, &mai, nullptr, &stage_mem));

    // Bind via Vulkan 1.1 vkBindBufferMemory2
    VkBindBufferMemoryInfo binds[2]{};
    binds[0].sType = VK_STRUCTURE_TYPE_BIND_BUFFER_MEMORY_INFO;
    binds[0].buffer = vram_buf;
    binds[0].memory = vram_mem;
    binds[0].memoryOffset = 0;
    binds[1].sType = VK_STRUCTURE_TYPE_BIND_BUFFER_MEMORY_INFO;
    binds[1].buffer = stage_buf;
    binds[1].memory = stage_mem;
    binds[1].memoryOffset = 0;
    VK_CHECK(vkBindBufferMemory2(dev, 2, binds));

    // Exercise BufferView, QueryPool, and Event creation/reconstruction across FREEZE -> THAW
    VkBufferViewCreateInfo bvci{};
    bvci.sType = VK_STRUCTURE_TYPE_BUFFER_VIEW_CREATE_INFO;
    bvci.buffer = vram_buf;
    bvci.format = VK_FORMAT_R32_UINT;
    bvci.offset = 0;
    bvci.range = 4096;
    VkBufferView bview = VK_NULL_HANDLE;
    VK_CHECK(vkCreateBufferView(dev, &bvci, nullptr, &bview));

    VkQueryPoolCreateInfo qpci{};
    qpci.sType = VK_STRUCTURE_TYPE_QUERY_POOL_CREATE_INFO;
    qpci.queryType = VK_QUERY_TYPE_TIMESTAMP;
    qpci.queryCount = 4;
    VkQueryPool qpool = VK_NULL_HANDLE;
    VK_CHECK(vkCreateQueryPool(dev, &qpci, nullptr, &qpool));

    VkEventCreateInfo evci{};
    evci.sType = VK_STRUCTURE_TYPE_EVENT_CREATE_INFO;
    VkEvent ev = VK_NULL_HANDLE;
    VK_CHECK(vkCreateEvent(dev, &evci, nullptr, &ev));

    // Populate staging buffer with deterministic 64 MiB pattern
    void* mapped = nullptr;
    VK_CHECK(vkMapMemory(dev, stage_mem, 0, kVramBytes, 0, &mapped));
    auto* words = static_cast<uint32_t*>(mapped);
    for (size_t i = 0; i < kWordCount; ++i) {
        words[i] = expected_word(i);
    }

    VkCommandPoolCreateInfo cpci{};
    cpci.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO;
    cpci.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    cpci.queueFamilyIndex = 0;
    VkCommandPool cmd_pool = VK_NULL_HANDLE;
    VK_CHECK(vkCreateCommandPool(dev, &cpci, nullptr, &cmd_pool));

    VkCommandBufferAllocateInfo cbai{};
    cbai.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO;
    cbai.commandPool = cmd_pool;
    cbai.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    cbai.commandBufferCount = 1;
    VkCommandBuffer cmd = VK_NULL_HANDLE;
    VK_CHECK(vkAllocateCommandBuffers(dev, &cbai, &cmd));

    VkFenceCreateInfo fci{};
    fci.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO;
    VkFence fence = VK_NULL_HANDLE;
    VK_CHECK(vkCreateFence(dev, &fci, nullptr, &fence));

    // Upload 64 MiB stage_buf -> vram_buf using Vulkan 1.3 vkCmdCopyBuffer2 + vkQueueSubmit2
    VkCommandBufferBeginInfo cbbi{};
    cbbi.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
    cbbi.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    VK_CHECK(vkBeginCommandBuffer(cmd, &cbbi));

    VkBufferCopy2 region{};
    region.sType = VK_STRUCTURE_TYPE_BUFFER_COPY_2;
    region.srcOffset = 0;
    region.dstOffset = 0;
    region.size = kVramBytes;
    VkCopyBufferInfo2 copy_info{};
    copy_info.sType = VK_STRUCTURE_TYPE_COPY_BUFFER_INFO_2;
    copy_info.srcBuffer = stage_buf;
    copy_info.dstBuffer = vram_buf;
    copy_info.regionCount = 1;
    copy_info.pRegions = &region;
    vkCmdCopyBuffer2(cmd, &copy_info);

    VkBufferMemoryBarrier2 bmb{};
    bmb.sType = VK_STRUCTURE_TYPE_BUFFER_MEMORY_BARRIER_2;
    bmb.srcStageMask = VK_PIPELINE_STAGE_2_COPY_BIT;
    bmb.srcAccessMask = VK_ACCESS_2_TRANSFER_WRITE_BIT;
    bmb.dstStageMask = VK_PIPELINE_STAGE_2_COPY_BIT;
    bmb.dstAccessMask = VK_ACCESS_2_TRANSFER_READ_BIT;
    bmb.buffer = vram_buf;
    bmb.offset = 0;
    bmb.size = kVramBytes;
    VkDependencyInfo dep{};
    dep.sType = VK_STRUCTURE_TYPE_DEPENDENCY_INFO;
    dep.bufferMemoryBarrierCount = 1;
    dep.pBufferMemoryBarriers = &bmb;
    vkCmdPipelineBarrier2(cmd, &dep);
    VK_CHECK(vkEndCommandBuffer(cmd));

    VkCommandBufferSubmitInfo cbsi{};
    cbsi.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_SUBMIT_INFO;
    cbsi.commandBuffer = cmd;
    VkSubmitInfo2 si2{};
    si2.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO_2;
    si2.commandBufferInfoCount = 1;
    si2.pCommandBufferInfos = &cbsi;
    VK_CHECK(vkQueueSubmit2(queue, 1, &si2, fence));
    VK_CHECK(vkWaitForFences(dev, 1, &fence, VK_TRUE, std::numeric_limits<uint64_t>::max()));
    VK_CHECK(vkResetFences(dev, 1, &fence));

    // Zero out staging buffer BEFORE freeze so readback proves data truly came from restored VRAM!
    std::memset(mapped, 0, kVramBytes);

    std::printf("READY_FOR_FREEZE\n");
    std::fflush(stdout);

    // Wait for test harness to send newline on stdin after FREEZE -> THAW completes
    int ch = std::getchar();
    (void)ch;

    // Read back all 64 MiB from DEVICE_LOCAL vram_buf -> stage_buf via vkCmdCopyBuffer2 + vkQueueSubmit2
    VK_CHECK(vkResetCommandBuffer(cmd, 0));
    VK_CHECK(vkBeginCommandBuffer(cmd, &cbbi));
    copy_info.srcBuffer = vram_buf;
    copy_info.dstBuffer = stage_buf;
    vkCmdCopyBuffer2(cmd, &copy_info);
    VK_CHECK(vkEndCommandBuffer(cmd));

    VK_CHECK(vkQueueSubmit2(queue, 1, &si2, fence));
    VK_CHECK(vkWaitForFences(dev, 1, &fence, VK_TRUE, std::numeric_limits<uint64_t>::max()));

    size_t mismatches = 0;
    for (size_t i = 0; i < kWordCount; ++i) {
        if (words[i] != expected_word(i)) {
            if (mismatches < 5) {
                std::fprintf(stderr, "MISMATCH at word %zu: got 0x%08x expected 0x%08x\n",
                             i, words[i], expected_word(i));
            }
            ++mismatches;
        }
    }

    if (mismatches != 0) {
        std::fprintf(stderr, "FAILED: %zu / %zu words mismatched after FREEZE -> THAW!\n",
                     mismatches, kWordCount);
        return 3;
    }

    std::printf("VERIFIED_64MIB_VRAM_BIT_EXACT (%zu words = 67,108,864 bytes)\n", kWordCount);
    std::fflush(stdout);

    vkUnmapMemory(dev, stage_mem);
    vkDestroyFence(dev, fence, nullptr);
    vkDestroyCommandPool(dev, cmd_pool, nullptr);
    vkDestroyEvent(dev, ev, nullptr);
    vkDestroyQueryPool(dev, qpool, nullptr);
    vkDestroyBufferView(dev, bview, nullptr);
    vkDestroyBuffer(dev, vram_buf, nullptr);
    vkDestroyBuffer(dev, stage_buf, nullptr);
    vkFreeMemory(dev, vram_mem, nullptr);
    vkFreeMemory(dev, stage_mem, nullptr);
    vkDestroyDevice(dev, nullptr);
    vkDestroyInstance(inst, nullptr);
    return 0;
}
