#include "generated_dispatch.hpp"
#include "layer_log.hpp"
#include "layer_state.hpp"

#include <cstring>

#if defined(__GNUC__) && __GNUC__ >= 4
#define SQR_LAYER_EXPORT __attribute__((visibility("default")))
#else
#define SQR_LAYER_EXPORT
#endif

namespace {

PFN_vkVoidFunction lookup_instance_hook(const char* pName) {
#define SQR_MATCH_INST(fn) \
    if (std::strcmp(pName, #fn) == 0) return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_##fn)

    SQR_MATCH_INST(vkCreateInstance);
    SQR_MATCH_INST(vkDestroyInstance);
    SQR_MATCH_INST(vkEnumeratePhysicalDevices);
    SQR_MATCH_INST(vkGetPhysicalDeviceProperties);
    SQR_MATCH_INST(vkGetPhysicalDeviceFeatures);
    SQR_MATCH_INST(vkGetPhysicalDeviceFormatProperties);
    SQR_MATCH_INST(vkGetPhysicalDeviceMemoryProperties);
    SQR_MATCH_INST(vkGetPhysicalDeviceQueueFamilyProperties);
    SQR_MATCH_INST(vkEnumerateDeviceExtensionProperties);
    SQR_MATCH_INST(vkEnumerateDeviceLayerProperties);
    SQR_MATCH_INST(vkCreateDevice);

    SQR_MATCH_INST(vkCreateWaylandSurfaceKHR);
    SQR_MATCH_INST(vkCreateXcbSurfaceKHR);
    SQR_MATCH_INST(vkCreateXlibSurfaceKHR);
    SQR_MATCH_INST(vkDestroySurfaceKHR);
    SQR_MATCH_INST(vkGetPhysicalDeviceSurfaceSupportKHR);
    SQR_MATCH_INST(vkGetPhysicalDeviceSurfaceCapabilitiesKHR);
    SQR_MATCH_INST(vkGetPhysicalDeviceSurfaceFormatsKHR);
    SQR_MATCH_INST(vkGetPhysicalDeviceSurfacePresentModesKHR);

#undef SQR_MATCH_INST
    return nullptr;
}

PFN_vkVoidFunction lookup_device_hook(const char* pName) {
#define SQR_MATCH_DEV(fn) \
    if (std::strcmp(pName, #fn) == 0) return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_##fn)

    SQR_MATCH_DEV(vkDestroyDevice);
    SQR_MATCH_DEV(vkDeviceWaitIdle);
    SQR_MATCH_DEV(vkGetDeviceQueue);
    SQR_MATCH_DEV(vkGetDeviceQueue2);
    SQR_MATCH_DEV(vkQueueWaitIdle);
    SQR_MATCH_DEV(vkQueueSubmit);
    SQR_MATCH_DEV(vkQueueSubmit2);
    if (std::strcmp(pName, "vkQueueSubmit2KHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkQueueSubmit2);
    SQR_MATCH_DEV(vkQueueBindSparse);

    SQR_MATCH_DEV(vkAllocateMemory);
    SQR_MATCH_DEV(vkFreeMemory);
    SQR_MATCH_DEV(vkMapMemory);
    SQR_MATCH_DEV(vkMapMemory2);
    if (std::strcmp(pName, "vkMapMemory2KHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkMapMemory2);
    SQR_MATCH_DEV(vkUnmapMemory);
    SQR_MATCH_DEV(vkUnmapMemory2);
    if (std::strcmp(pName, "vkUnmapMemory2KHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkUnmapMemory2);
    SQR_MATCH_DEV(vkFlushMappedMemoryRanges);
    SQR_MATCH_DEV(vkInvalidateMappedMemoryRanges);

    SQR_MATCH_DEV(vkCreateBuffer);
    SQR_MATCH_DEV(vkDestroyBuffer);
    SQR_MATCH_DEV(vkGetBufferMemoryRequirements);
    SQR_MATCH_DEV(vkBindBufferMemory);
    SQR_MATCH_DEV(vkBindBufferMemory2);
    if (std::strcmp(pName, "vkBindBufferMemory2KHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkBindBufferMemory2);
    SQR_MATCH_DEV(vkCreateBufferView);
    SQR_MATCH_DEV(vkDestroyBufferView);

    SQR_MATCH_DEV(vkCreateImage);
    SQR_MATCH_DEV(vkDestroyImage);
    SQR_MATCH_DEV(vkGetImageMemoryRequirements);
    SQR_MATCH_DEV(vkGetImageSubresourceLayout);
    SQR_MATCH_DEV(vkBindImageMemory);
    SQR_MATCH_DEV(vkBindImageMemory2);
    if (std::strcmp(pName, "vkBindImageMemory2KHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkBindImageMemory2);

    SQR_MATCH_DEV(vkCreateImageView);
    SQR_MATCH_DEV(vkDestroyImageView);
    SQR_MATCH_DEV(vkCreateSampler);
    SQR_MATCH_DEV(vkDestroySampler);

    SQR_MATCH_DEV(vkCreateShaderModule);
    SQR_MATCH_DEV(vkDestroyShaderModule);
    SQR_MATCH_DEV(vkCreateRenderPass);
    SQR_MATCH_DEV(vkCreateRenderPass2);
    if (std::strcmp(pName, "vkCreateRenderPass2KHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkCreateRenderPass2);
    SQR_MATCH_DEV(vkDestroyRenderPass);
    SQR_MATCH_DEV(vkCreateFramebuffer);
    SQR_MATCH_DEV(vkDestroyFramebuffer);
    SQR_MATCH_DEV(vkCreateDescriptorSetLayout);
    SQR_MATCH_DEV(vkDestroyDescriptorSetLayout);
    SQR_MATCH_DEV(vkCreateDescriptorUpdateTemplate);
    if (std::strcmp(pName, "vkCreateDescriptorUpdateTemplateKHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkCreateDescriptorUpdateTemplate);
    SQR_MATCH_DEV(vkDestroyDescriptorUpdateTemplate);
    if (std::strcmp(pName, "vkDestroyDescriptorUpdateTemplateKHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkDestroyDescriptorUpdateTemplate);
    SQR_MATCH_DEV(vkUpdateDescriptorSetWithTemplate);
    if (std::strcmp(pName, "vkUpdateDescriptorSetWithTemplateKHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkUpdateDescriptorSetWithTemplate);
    SQR_MATCH_DEV(vkCreatePrivateDataSlot);
    if (std::strcmp(pName, "vkCreatePrivateDataSlotEXT") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkCreatePrivateDataSlot);
    SQR_MATCH_DEV(vkDestroyPrivateDataSlot);
    if (std::strcmp(pName, "vkDestroyPrivateDataSlotEXT") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkDestroyPrivateDataSlot);
    SQR_MATCH_DEV(vkSetPrivateData);
    if (std::strcmp(pName, "vkSetPrivateDataEXT") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkSetPrivateData);
    SQR_MATCH_DEV(vkGetPrivateData);
    if (std::strcmp(pName, "vkGetPrivateDataEXT") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkGetPrivateData);
    SQR_MATCH_DEV(vkCreatePipelineLayout);
    SQR_MATCH_DEV(vkDestroyPipelineLayout);
    SQR_MATCH_DEV(vkCreatePipelineCache);
    SQR_MATCH_DEV(vkDestroyPipelineCache);
    SQR_MATCH_DEV(vkCreateGraphicsPipelines);
    SQR_MATCH_DEV(vkCreateComputePipelines);
    SQR_MATCH_DEV(vkDestroyPipeline);
    SQR_MATCH_DEV(vkCreateDescriptorPool);
    SQR_MATCH_DEV(vkDestroyDescriptorPool);
    SQR_MATCH_DEV(vkAllocateDescriptorSets);
    SQR_MATCH_DEV(vkFreeDescriptorSets);
    SQR_MATCH_DEV(vkUpdateDescriptorSets);

    SQR_MATCH_DEV(vkCreateCommandPool);
    SQR_MATCH_DEV(vkDestroyCommandPool);
    SQR_MATCH_DEV(vkResetCommandPool);
    SQR_MATCH_DEV(vkAllocateCommandBuffers);
    SQR_MATCH_DEV(vkFreeCommandBuffers);
    SQR_MATCH_DEV(vkResetCommandBuffer);
    SQR_MATCH_DEV(vkBeginCommandBuffer);
    SQR_MATCH_DEV(vkEndCommandBuffer);
    SQR_MATCH_DEV(vkCmdBeginRenderPass);
    SQR_MATCH_DEV(vkCmdEndRenderPass);
    SQR_MATCH_DEV(vkCmdBindPipeline);
    SQR_MATCH_DEV(vkCmdBindDescriptorSets);
    SQR_MATCH_DEV(vkCmdSetViewport);
    SQR_MATCH_DEV(vkCmdSetScissor);
    SQR_MATCH_DEV(vkCmdDraw);
    SQR_MATCH_DEV(vkCmdPipelineBarrier);
    SQR_MATCH_DEV(vkCmdPipelineBarrier2);
    if (std::strcmp(pName, "vkCmdPipelineBarrier2KHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkCmdPipelineBarrier2);
    SQR_MATCH_DEV(vkCmdCopyBuffer);
    SQR_MATCH_DEV(vkCmdCopyBuffer2);
    if (std::strcmp(pName, "vkCmdCopyBuffer2KHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkCmdCopyBuffer2);
    SQR_MATCH_DEV(vkCmdCopyBufferToImage);
    SQR_MATCH_DEV(vkCmdCopyBufferToImage2);
    if (std::strcmp(pName, "vkCmdCopyBufferToImage2KHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkCmdCopyBufferToImage2);
    SQR_MATCH_DEV(vkCmdCopyImage);
    SQR_MATCH_DEV(vkCmdCopyImage2);
    if (std::strcmp(pName, "vkCmdCopyImage2KHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkCmdCopyImage2);
    SQR_MATCH_DEV(vkCmdBeginDebugUtilsLabelEXT);
    SQR_MATCH_DEV(vkCmdEndDebugUtilsLabelEXT);
    SQR_MATCH_DEV(vkSetDebugUtilsObjectNameEXT);

    SQR_MATCH_DEV(vkCreateFence);
    SQR_MATCH_DEV(vkDestroyFence);
    SQR_MATCH_DEV(vkResetFences);
    SQR_MATCH_DEV(vkWaitForFences);
    SQR_MATCH_DEV(vkGetFenceStatus);
    SQR_MATCH_DEV(vkCreateSemaphore);
    SQR_MATCH_DEV(vkDestroySemaphore);
    SQR_MATCH_DEV(vkWaitSemaphores);
    if (std::strcmp(pName, "vkWaitSemaphoresKHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkWaitSemaphores);
    SQR_MATCH_DEV(vkCmdEndRendering2KHR);
    SQR_MATCH_DEV(vkCreateQueryPool);
    SQR_MATCH_DEV(vkDestroyQueryPool);
    SQR_MATCH_DEV(vkGetQueryPoolResults);
    SQR_MATCH_DEV(vkCmdEndQuery);
    SQR_MATCH_DEV(vkCmdWriteTimestamp);
    SQR_MATCH_DEV(vkCmdWriteTimestamp2);
    if (std::strcmp(pName, "vkCmdWriteTimestamp2KHR") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkCmdWriteTimestamp2);
    SQR_MATCH_DEV(vkCreateEvent);
    SQR_MATCH_DEV(vkDestroyEvent);

    SQR_MATCH_DEV(vkCreateSwapchainKHR);
    SQR_MATCH_DEV(vkDestroySwapchainKHR);
    SQR_MATCH_DEV(vkGetSwapchainImagesKHR);
    SQR_MATCH_DEV(vkAcquireNextImageKHR);
    SQR_MATCH_DEV(vkAcquireNextImage2KHR);
    SQR_MATCH_DEV(vkQueuePresentKHR);
    SQR_MATCH_DEV(vkReleaseSwapchainImagesKHR);
    if (std::strcmp(pName, "vkReleaseSwapchainImagesEXT") == 0)
        return reinterpret_cast<PFN_vkVoidFunction>(sqr::hook_vkReleaseSwapchainImagesKHR);
    SQR_MATCH_DEV(vkWaitForPresentKHR);
    SQR_MATCH_DEV(vkWaitForPresent2KHR);

#undef SQR_MATCH_DEV
    return nullptr;
}

} // namespace

extern "C" {

SQR_LAYER_EXPORT VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL
sqr_vkGetDeviceProcAddr(VkDevice device, const char* pName) {
    if (!pName) {
        return nullptr;
    }

    if (std::strcmp(pName, "vkGetDeviceProcAddr") == 0) {
        return reinterpret_cast<PFN_vkVoidFunction>(sqr_vkGetDeviceProcAddr);
    }
    if (PFN_vkVoidFunction fn = lookup_device_hook(pName)) {
        return fn;
    }

    if (device == VK_NULL_HANDLE) {
        return nullptr;
    }

    auto* wdev = sqr::unwrap_dev(device);
    if (!wdev || !wdev->device_data || !wdev->device_data->dispatch.GetDeviceProcAddr) {
        return nullptr;
    }
    // Check if the underlying driver supports pName before returning an auto-generated wrapper
    PFN_vkVoidFunction real_fn = wdev->device_data->dispatch.GetDeviceProcAddr(wdev->real, pName);
    if (!real_fn) {
        return nullptr;
    }
    if (PFN_vkVoidFunction gen_fn = sqr::lookup_generated_device_hook(pName)) {
        return gen_fn;
    }
    SQR_LOG_DEBUG("UNWRAPPED device function requested: %s", pName);
    return real_fn;
}

SQR_LAYER_EXPORT VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL
sqr_vkGetInstanceProcAddr(VkInstance instance, const char* pName) {
    if (!pName) {
        return nullptr;
    }

    if (std::strcmp(pName, "vkGetInstanceProcAddr") == 0) {
        return reinterpret_cast<PFN_vkVoidFunction>(sqr_vkGetInstanceProcAddr);
    }
    if (std::strcmp(pName, "vkGetDeviceProcAddr") == 0) {
        return reinterpret_cast<PFN_vkVoidFunction>(sqr_vkGetDeviceProcAddr);
    }
    if (PFN_vkVoidFunction fn = lookup_instance_hook(pName)) {
        return fn;
    }
    if (PFN_vkVoidFunction fn = lookup_device_hook(pName)) {
        return fn;
    }

    if (instance == VK_NULL_HANDLE) {
        return nullptr;
    }

    auto inst = sqr::LayerRuntime::instance().find_instance(sqr::dispatch_key(instance));
    if (!inst || !inst->dispatch.GetInstanceProcAddr) {
        return nullptr;
    }
    PFN_vkVoidFunction real_fn = inst->dispatch.GetInstanceProcAddr(inst->real_instance, pName);
    if (!real_fn) {
        return nullptr;
    }
    if (PFN_vkVoidFunction gen_inst = sqr::lookup_generated_instance_hook(pName)) {
        return gen_inst;
    }
    if (PFN_vkVoidFunction gen_dev = sqr::lookup_generated_device_hook(pName)) {
        return gen_dev;
    }
    SQR_LOG_DEBUG("UNWRAPPED instance function requested: %s", pName);
    return real_fn;
}

SQR_LAYER_EXPORT VKAPI_ATTR VkResult VKAPI_CALL
sqr_vkNegotiateLoaderLayerInterfaceVersion(VkNegotiateLayerInterface* pVersionStruct) {
    if (!pVersionStruct || pVersionStruct->sType != LAYER_NEGOTIATE_INTERFACE_STRUCT) {
        return VK_ERROR_INITIALIZATION_FAILED;
    }

    if (pVersionStruct->loaderLayerInterfaceVersion >= 2) {
        pVersionStruct->loaderLayerInterfaceVersion = 2;
        pVersionStruct->pfnGetInstanceProcAddr = sqr_vkGetInstanceProcAddr;
        pVersionStruct->pfnGetDeviceProcAddr = sqr_vkGetDeviceProcAddr;
        pVersionStruct->pfnGetPhysicalDeviceProcAddr = nullptr;
    }

    SQR_LOG_DEBUG("Negotiated Vulkan loader-layer interface version %u",
                  pVersionStruct->loaderLayerInterfaceVersion);
    return VK_SUCCESS;
}

} // extern "C"
