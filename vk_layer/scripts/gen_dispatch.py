#!/usr/bin/env python3
"""Generate Vulkan 1.0-1.3 + Linux/DXVK/VKD3D dispatch passthrough wrappers from vk.xml.

Every generated wrapper:
  1. Unwraps dispatchable handles (VkPhysicalDevice, VkDevice, VkQueue, VkCommandBuffer).
  2. Acquires LayerRuntime::freeze_gate() shared lock.
  3. Translates all direct non-dispatchable handles, handle arrays, and key Vulkan 1.2/1.3
     structs containing handles (e.g., VkRenderingInfo, VkDependencyInfo, VkBufferDeviceAddressInfo,
     VkCopyBufferInfo2, VkSemaphoreWaitInfo, VkBufferMemoryRequirementsInfo2, etc.).
  4. Resolves & caches the downstream PFN on the active InstanceData / DeviceData
     (cache automatically invalidated on THAW when VkInstance/VkDevice are recreated).
"""

from __future__ import annotations

import argparse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

# Functions implemented manually with full state recording in dispatch_hooks.cpp / layer_entry.cpp
HAND_WRITTEN_HOOKS: Set[str] = {
    "vkNegotiateLoaderLayerInterfaceVersion",
    "vkGetInstanceProcAddr",
    "vkGetDeviceProcAddr",
    "vkCreateInstance",
    "vkDestroyInstance",
    "vkEnumerateInstanceExtensionProperties",
    "vkEnumerateInstanceLayerProperties",
    "vkEnumerateInstanceVersion",
    "vkEnumeratePhysicalDevices",
    "vkGetPhysicalDeviceProperties",
    "vkGetPhysicalDeviceFeatures",
    "vkGetPhysicalDeviceFormatProperties",
    "vkGetPhysicalDeviceMemoryProperties",
    "vkGetPhysicalDeviceQueueFamilyProperties",
    "vkEnumerateDeviceExtensionProperties",
    "vkEnumerateDeviceLayerProperties",
    "vkCreateWaylandSurfaceKHR",
    "vkCreateXcbSurfaceKHR",
    "vkCreateXlibSurfaceKHR",
    "vkDestroySurfaceKHR",
    "vkGetPhysicalDeviceSurfaceSupportKHR",
    "vkGetPhysicalDeviceSurfaceCapabilitiesKHR",
    "vkGetPhysicalDeviceSurfaceFormatsKHR",
    "vkGetPhysicalDeviceSurfacePresentModesKHR",
    "vkCreateDevice",
    "vkDestroyDevice",
    "vkDeviceWaitIdle",
    "vkGetDeviceQueue",
    "vkGetDeviceQueue2",
    "vkQueueWaitIdle",
    "vkQueueSubmit",
    "vkQueueSubmit2",
    "vkQueueSubmit2KHR",
    "vkAllocateMemory",
    "vkFreeMemory",
    "vkMapMemory",
    "vkMapMemory2",
    "vkMapMemory2KHR",
    "vkUnmapMemory",
    "vkUnmapMemory2",
    "vkUnmapMemory2KHR",
    "vkFlushMappedMemoryRanges",
    "vkInvalidateMappedMemoryRanges",
    "vkCreateBuffer",
    "vkDestroyBuffer",
    "vkGetBufferMemoryRequirements",
    "vkBindBufferMemory",
    "vkBindBufferMemory2",
    "vkBindBufferMemory2KHR",
    "vkCreateBufferView",
    "vkDestroyBufferView",
    "vkCreateImage",
    "vkDestroyImage",
    "vkGetImageMemoryRequirements",
    "vkGetImageSubresourceLayout",
    "vkBindImageMemory",
    "vkBindImageMemory2",
    "vkBindImageMemory2KHR",
    "vkCreateImageView",
    "vkDestroyImageView",
    "vkCreateSampler",
    "vkDestroySampler",
    "vkCreateShaderModule",
    "vkDestroyShaderModule",
    "vkCreateRenderPass",
    "vkCreateRenderPass2",
    "vkCreateRenderPass2KHR",
    "vkDestroyRenderPass",
    "vkCreateFramebuffer",
    "vkDestroyFramebuffer",
    "vkCreateDescriptorSetLayout",
    "vkDestroyDescriptorSetLayout",
    "vkCreateDescriptorUpdateTemplate",
    "vkCreateDescriptorUpdateTemplateKHR",
    "vkDestroyDescriptorUpdateTemplate",
    "vkDestroyDescriptorUpdateTemplateKHR",
    "vkUpdateDescriptorSetWithTemplate",
    "vkUpdateDescriptorSetWithTemplateKHR",
    "vkCreatePrivateDataSlot",
    "vkCreatePrivateDataSlotEXT",
    "vkDestroyPrivateDataSlot",
    "vkDestroyPrivateDataSlotEXT",
    "vkSetPrivateData",
    "vkSetPrivateDataEXT",
    "vkGetPrivateData",
    "vkGetPrivateDataEXT",
    "vkCreatePipelineLayout",
    "vkDestroyPipelineLayout",
    "vkCreatePipelineCache",
    "vkDestroyPipelineCache",
    "vkCreateGraphicsPipelines",
    "vkCreateComputePipelines",
    "vkDestroyPipeline",
    "vkCreateDescriptorPool",
    "vkDestroyDescriptorPool",
    "vkAllocateDescriptorSets",
    "vkFreeDescriptorSets",
    "vkUpdateDescriptorSets",
    "vkCreateCommandPool",
    "vkDestroyCommandPool",
    "vkResetCommandPool",
    "vkAllocateCommandBuffers",
    "vkFreeCommandBuffers",
    "vkResetCommandBuffer",
    "vkBeginCommandBuffer",
    "vkEndCommandBuffer",
    "vkCmdBeginRenderPass",
    "vkCmdEndRenderPass",
    "vkCmdBindPipeline",
    "vkCmdBindDescriptorSets",
    "vkCmdSetViewport",
    "vkCmdSetScissor",
    "vkCmdDraw",
    "vkCmdPipelineBarrier",
    "vkCmdCopyBuffer",
    "vkCmdCopyBufferToImage",
    "vkCmdBeginDebugUtilsLabelEXT",
    "vkCmdEndDebugUtilsLabelEXT",
    "vkSetDebugUtilsObjectNameEXT",
    "vkCreateFence",
    "vkDestroyFence",
    "vkResetFences",
    "vkWaitForFences",
    "vkGetFenceStatus",
    "vkCreateSemaphore",
    "vkDestroySemaphore",
    "vkWaitSemaphores",
    "vkWaitSemaphoresKHR",
    "vkCreateQueryPool",
    "vkDestroyQueryPool",
    "vkCreateEvent",
    "vkDestroyEvent",
    "vkCreateSwapchainKHR",
    "vkDestroySwapchainKHR",
    "vkGetSwapchainImagesKHR",
    "vkAcquireNextImageKHR",
    "vkAcquireNextImage2KHR",
    "vkQueuePresentKHR",
    "vkReleaseSwapchainImagesKHR",
    "vkReleaseSwapchainImagesEXT",
    "vkWaitForPresentKHR",
    "vkWaitForPresent2KHR",
    "vkCmdEndRendering2KHR",
}

ALLOWED_PLATFORMS: Set[str] = {"", "wayland", "xcb", "xlib"}

# Extensions to skip (require extra headers like vk_video/*.h or beta/provisional defines)
SKIP_EXTENSION_SUBSTRINGS: Tuple[str, ...] = (
    "video",
    "provisional",
    "nvidia_sci",
)

# Handle types tracked in DeviceData / InstanceData maps
DEVICE_HANDLE_MAP_EXPR: Dict[str, str] = {
    "VkDeviceMemory": "dev.allocations",
    "VkBuffer": "dev.buffers",
    "VkBufferView": "dev.buffer_views",
    "VkImage": "dev.images",
    "VkImageView": "dev.image_views",
    "VkSampler": "dev.samplers",
    "VkShaderModule": "dev.shader_modules",
    "VkRenderPass": "dev.render_passes",
    "VkFramebuffer": "dev.framebuffers",
    "VkDescriptorSetLayout": "dev.descriptor_set_layouts",
    "VkPipelineLayout": "dev.pipeline_layouts",
    "VkPipelineCache": "dev.pipeline_caches",
    "VkPipeline": "dev.pipelines",
    "VkDescriptorPool": "dev.descriptor_pools",
    "VkDescriptorSet": "dev.descriptor_sets",
    "VkDescriptorUpdateTemplate": "dev.descriptor_update_templates",
    "VkPrivateDataSlot": "dev.private_data_slots",
    "VkCommandPool": "dev.command_pools",
    "VkFence": "dev.fences",
    "VkSemaphore": "dev.semaphores",
    "VkQueryPool": "dev.query_pools",
    "VkEvent": "dev.events",
    "VkSwapchainKHR": "dev.swapchains",
}

INSTANCE_HANDLE_MAP_EXPR: Dict[str, str] = {
    "VkSurfaceKHR": "inst.surfaces",
}

DISPATCHABLE_TYPES: Set[str] = {
    "VkInstance",
    "VkPhysicalDevice",
    "VkDevice",
    "VkQueue",
    "VkCommandBuffer",
}


@dataclass
class Param:
    type_name: str
    name: str
    full_decl: str
    is_const: bool
    pointer_depth: int
    len_expr: Optional[str]


@dataclass
class Command:
    name: str
    ret_type: str
    params: List[Param]
    alias_of: Optional[str] = None


def parse_param(elem: ET.Element) -> Param:
    type_el = elem.find("type")
    name_el = elem.find("name")
    assert type_el is not None and name_el is not None
    type_name = (type_el.text or "").strip()
    name = (name_el.text or "").strip()

    # Reconstruct exact C declaration without XML tags
    parts: List[str] = []
    if elem.text:
        parts.append(elem.text)
    for child in elem:
        if child.tag in ("type", "name"):
            parts.append(child.text or "")
        if child.tail:
            parts.append(child.tail)
    full_decl = " ".join("".join(parts).split())
    # Clean spacing around '*'
    full_decl = full_decl.replace(" *", "* ").replace("  ", " ").strip()

    # Determine pointer depth before name (rsplit from right so e.g. 'pInfo' inside 'VkCopyMicromapInfoEXT' doesn't match)
    prefix = full_decl.rsplit(name, 1)[0]
    pointer_depth = prefix.count("*")
    is_const = "const" in prefix
    len_expr = elem.attrib.get("len")
    return Param(
        type_name=type_name,
        name=name,
        full_decl=full_decl,
        is_const=is_const,
        pointer_depth=pointer_depth,
        len_expr=len_expr,
    )


@dataclass
class StructFieldInfo:
    name: str
    type_name: str
    is_ptr: bool
    len_member: Optional[str]


@dataclass
class StructDef:
    name: str
    fields: List[StructFieldInfo]
    alias_of: Optional[str] = None
    has_ptr_member: bool = False
    has_pnext: bool = False


def parse_struct_defs(root: ET.Element) -> Dict[str, StructDef]:
    raw: Dict[str, StructDef] = {}
    types_el = root.find("types")
    if types_el is None:
        return raw
    for t_el in types_el.findall("type"):
        if t_el.attrib.get("category") != "struct":
            continue
        sname = t_el.attrib.get("name", "")
        if not sname:
            continue
        if "alias" in t_el.attrib:
            raw[sname] = StructDef(name=sname, fields=[], alias_of=t_el.attrib["alias"])
            continue
        member_names: Set[str] = set()
        members_tmp: List[Tuple[str, str, bool, Optional[str]]] = []
        has_ptr_member = False
        has_pnext = False
        for m_el in t_el.findall("member"):
            m_apis = m_el.attrib.get("api", "vulkan").split(",")
            if "vulkan" not in m_apis:
                continue
            mt = m_el.find("type")
            mn = m_el.find("name")
            if mt is None or mn is None:
                continue
            mtype = (mt.text or "").strip()
            mname = (mn.text or "").strip()
            member_names.add(mname)
            txt = "".join(m_el.itertext())
            prefix = txt.split(mname)[0]
            is_ptr = "*" in prefix
            if mname == "pNext":
                has_pnext = True
            elif is_ptr:
                has_ptr_member = True
            is_array = "[" in txt
            if is_array:
                continue
            len_attr = m_el.attrib.get("len")
            if len_attr and "," in len_attr:
                len_attr = len_attr.split(",")[0].strip()
            members_tmp.append((mname, mtype, is_ptr, len_attr))

        fields: List[StructFieldInfo] = []
        for mname, mtype, is_ptr, len_attr in members_tmp:
            if mtype in DEVICE_HANDLE_MAP_EXPR or mtype in INSTANCE_HANDLE_MAP_EXPR:
                if not is_ptr:
                    fields.append(StructFieldInfo(name=mname, type_name=mtype, is_ptr=False, len_member=None))
                elif len_attr and len_attr in member_names:
                    fields.append(StructFieldInfo(name=mname, type_name=mtype, is_ptr=True, len_member=len_attr))
        raw[sname] = StructDef(
            name=sname, fields=fields, has_ptr_member=has_ptr_member, has_pnext=has_pnext
        )

    resolved: Dict[str, StructDef] = {}
    for sname, sdef in raw.items():
        if sdef.alias_of:
            target = sdef.alias_of
            while target in raw and raw[target].alias_of:
                target = raw[target].alias_of  # type: ignore[assignment]
            if target in raw:
                resolved[sname] = StructDef(
                    name=sname,
                    fields=raw[target].fields,
                    alias_of=target,
                    has_ptr_member=raw[target].has_ptr_member,
                    has_pnext=raw[target].has_pnext,
                )
        else:
            resolved[sname] = sdef
    return resolved


def parse_device_create_pnext_structs(root: ET.Element, allowed_types: Set[str]) -> List[Tuple[str, str]]:
    """Collect (VK_STRUCTURE_TYPE_..., StructName) for POD structs extending VkDeviceCreateInfo."""
    out: List[Tuple[str, str]] = []
    seen_stypes: Set[str] = set()
    types_el = root.find("types")
    if types_el is None:
        return out
    for t_el in types_el.findall("type"):
        if t_el.attrib.get("category") != "struct" or "alias" in t_el.attrib:
            continue
        sname = t_el.attrib.get("name", "")
        if sname not in allowed_types:
            continue
        extends = t_el.attrib.get("structextends", "").split(",")
        if "VkDeviceCreateInfo" not in extends:
            continue
        stype = None
        has_other_ptr = False
        for m_el in t_el.findall("member"):
            m_apis = m_el.attrib.get("api", "vulkan").split(",")
            if "vulkan" not in m_apis:
                continue
            mn = m_el.find("name")
            if mn is None:
                continue
            if mn.text == "sType":
                stype = m_el.attrib.get("values")
            elif mn.text != "pNext":
                txt = "".join(m_el.itertext())
                if "*" in txt:
                    has_other_ptr = True
        if stype and not has_other_ptr and stype not in seen_stypes:
            seen_stypes.add(stype)
            out.append((stype, sname))
    return sorted(out)


def load_vk_xml(
    xml_path: Path,
) -> Tuple[Dict[str, Command], Set[str], Dict[str, StructDef], List[Tuple[str, str]]]:
    tree = ET.parse(xml_path)
    root = tree.getroot()

    struct_defs = parse_struct_defs(root)

    # 1. Collect all command names and type names from Vulkan 1.0-1.3 features and Linux-compatible extensions
    selected: Set[str] = set()
    allowed_types: Set[str] = set()
    for feat in root.findall("feature"):
        apis = feat.attrib.get("api", "").split(",")
        if "vulkan" not in apis:
            continue
        num = feat.attrib.get("number", "")
        if num not in ("1.0", "1.1", "1.2", "1.3", "1.4"):
            continue
        for req in feat.findall("require"):
            for cmd in req.findall("command"):
                selected.add(cmd.attrib["name"])
            for tp in req.findall("type"):
                allowed_types.add(tp.attrib["name"])

    extensions_el = root.find("extensions")
    if extensions_el is not None:
        for ext in extensions_el.findall("extension"):
            ext_name = ext.attrib.get("name", "")
            supported = ext.attrib.get("supported", "").split(",")
            if "vulkan" not in supported:
                continue
            if ext.attrib.get("provisional", "") == "true":
                continue
            platform = ext.attrib.get("platform", "")
            if platform not in ALLOWED_PLATFORMS:
                continue
            low = ext_name.lower()
            if any(sub in low for sub in SKIP_EXTENSION_SUBSTRINGS):
                continue
            for req in ext.findall("require"):
                req_apis = req.attrib.get("api", "vulkan").split(",")
                if "vulkan" not in req_apis:
                    continue
                for cmd in req.findall("command"):
                    selected.add(cmd.attrib["name"])
                for tp in req.findall("type"):
                    allowed_types.add(tp.attrib["name"])

    dev_pnext_structs = parse_device_create_pnext_structs(root, allowed_types)

    # 2. Parse command prototypes & aliases
    commands: Dict[str, Command] = {}
    commands_el = root.find("commands")
    assert commands_el is not None
    for cmd_el in commands_el.findall("command"):
        apis = cmd_el.attrib.get("api", "vulkan").split(",")
        if "vulkan" not in apis:
            continue
        if "alias" in cmd_el.attrib:
            name = cmd_el.attrib["name"]
            alias = cmd_el.attrib["alias"]
            commands[name] = Command(name=name, ret_type="", params=[], alias_of=alias)
            continue

        proto = cmd_el.find("proto")
        if proto is None:
            continue
        ret_type = "".join(proto.itertext()).strip()
        cmd_name = (proto.find("name").text or "").strip()  # type: ignore[union-attr]
        ret_type = ret_type[: -len(cmd_name)].strip()

        params: List[Param] = []
        for p_el in cmd_el.findall("param"):
            p_apis = p_el.attrib.get("api", "vulkan").split(",")
            if "vulkan" not in p_apis:
                continue
            params.append(parse_param(p_el))

        commands[cmd_name] = Command(name=cmd_name, ret_type=ret_type, params=params)

    # Resolve aliases
    resolved: Dict[str, Command] = {}
    for name in sorted(selected):
        if name in HAND_WRITTEN_HOOKS:
            continue
        if name not in commands:
            continue
        c = commands[name]
        if c.alias_of:
            target = c.alias_of
            while target in commands and commands[target].alias_of:
                target = commands[target].alias_of  # type: ignore[assignment]
            if target not in commands:
                continue
            base = commands[target]
            resolved[name] = Command(name=name, ret_type=base.ret_type, params=base.params)
        else:
            resolved[name] = c

    return resolved, selected, struct_defs, dev_pnext_structs


# Custom C++ translation snippets for key const-struct-pointer parameter types
# that contain non-dispatchable handles (Vulkan 1.2 / 1.3 DXVK & VKD3D hot paths).
STRUCT_TRANSLATORS_CPP = r"""
namespace {

VkBufferMemoryRequirementsInfo2 translate_struct(DeviceData& dev, const VkBufferMemoryRequirementsInfo2& in) {
    VkBufferMemoryRequirementsInfo2 out = in;
    out.buffer = translate_handle(dev.buffers, in.buffer);
    return out;
}

VkImageMemoryRequirementsInfo2 translate_struct(DeviceData& dev, const VkImageMemoryRequirementsInfo2& in) {
    VkImageMemoryRequirementsInfo2 out = in;
    out.image = translate_handle(dev.images, in.image);
    return out;
}

VkImageSparseMemoryRequirementsInfo2 translate_struct(DeviceData& dev, const VkImageSparseMemoryRequirementsInfo2& in) {
    VkImageSparseMemoryRequirementsInfo2 out = in;
    out.image = translate_handle(dev.images, in.image);
    return out;
}

VkBufferDeviceAddressInfo translate_struct(DeviceData& dev, const VkBufferDeviceAddressInfo& in) {
    VkBufferDeviceAddressInfo out = in;
    out.buffer = translate_handle(dev.buffers, in.buffer);
    return out;
}

VkDeviceMemoryOpaqueCaptureAddressInfo translate_struct(DeviceData& dev, const VkDeviceMemoryOpaqueCaptureAddressInfo& in) {
    VkDeviceMemoryOpaqueCaptureAddressInfo out = in;
    out.memory = translate_handle(dev.allocations, in.memory);
    return out;
}

VkSemaphoreSignalInfo translate_struct(DeviceData& dev, const VkSemaphoreSignalInfo& in) {
    VkSemaphoreSignalInfo out = in;
    out.semaphore = translate_handle(dev.semaphores, in.semaphore);
    return out;
}

VkCopyBufferInfo2 translate_struct(DeviceData& dev, const VkCopyBufferInfo2& in) {
    VkCopyBufferInfo2 out = in;
    out.srcBuffer = translate_handle(dev.buffers, in.srcBuffer);
    out.dstBuffer = translate_handle(dev.buffers, in.dstBuffer);
    return out;
}

VkCopyImageInfo2 translate_struct(DeviceData& dev, const VkCopyImageInfo2& in) {
    VkCopyImageInfo2 out = in;
    out.srcImage = translate_handle(dev.images, in.srcImage);
    out.dstImage = translate_handle(dev.images, in.dstImage);
    return out;
}

VkBlitImageInfo2 translate_struct(DeviceData& dev, const VkBlitImageInfo2& in) {
    VkBlitImageInfo2 out = in;
    out.srcImage = translate_handle(dev.images, in.srcImage);
    out.dstImage = translate_handle(dev.images, in.dstImage);
    return out;
}

VkCopyBufferToImageInfo2 translate_struct(DeviceData& dev, const VkCopyBufferToImageInfo2& in) {
    VkCopyBufferToImageInfo2 out = in;
    out.srcBuffer = translate_handle(dev.buffers, in.srcBuffer);
    out.dstImage = translate_handle(dev.images, in.dstImage);
    return out;
}

VkCopyImageToBufferInfo2 translate_struct(DeviceData& dev, const VkCopyImageToBufferInfo2& in) {
    VkCopyImageToBufferInfo2 out = in;
    out.srcImage = translate_handle(dev.images, in.srcImage);
    out.dstBuffer = translate_handle(dev.buffers, in.dstBuffer);
    return out;
}

VkResolveImageInfo2 translate_struct(DeviceData& dev, const VkResolveImageInfo2& in) {
    VkResolveImageInfo2 out = in;
    out.srcImage = translate_handle(dev.images, in.srcImage);
    out.dstImage = translate_handle(dev.images, in.dstImage);
    return out;
}

VkAcquireNextImageInfoKHR translate_struct(DeviceData& dev, const VkAcquireNextImageInfoKHR& in) {
    VkAcquireNextImageInfoKHR out = in;
    out.swapchain = translate_handle(dev.swapchains, in.swapchain);
    out.semaphore = translate_handle(dev.semaphores, in.semaphore);
    out.fence = translate_handle(dev.fences, in.fence);
    return out;
}

VkRenderPassBeginInfo translate_struct(DeviceData& dev, const VkRenderPassBeginInfo& in) {
    VkRenderPassBeginInfo out = in;
    out.renderPass = translate_handle(dev.render_passes, in.renderPass);
    out.framebuffer = translate_handle(dev.framebuffers, in.framebuffer);
    return out;
}

VkConditionalRenderingBeginInfoEXT translate_struct(DeviceData& dev, const VkConditionalRenderingBeginInfoEXT& in) {
    VkConditionalRenderingBeginInfoEXT out = in;
    out.buffer = translate_handle(dev.buffers, in.buffer);
    return out;
}

VkPhysicalDeviceSurfaceInfo2KHR translate_inst_struct(InstanceData& inst, const VkPhysicalDeviceSurfaceInfo2KHR& in) {
    VkPhysicalDeviceSurfaceInfo2KHR out = in;
    out.surface = translate_handle(inst.surfaces, in.surface);
    return out;
}

struct TranslatedRenderingInfo {
    VkRenderingInfo info{};
    std::vector<VkRenderingAttachmentInfo> color_atts;
    VkRenderingAttachmentInfo depth_att{};
    VkRenderingAttachmentInfo stencil_att{};

    TranslatedRenderingInfo(DeviceData& dev, const VkRenderingInfo& in) : info(in) {
        if (in.pColorAttachments && in.colorAttachmentCount > 0) {
            color_atts.assign(in.pColorAttachments, in.pColorAttachments + in.colorAttachmentCount);
            for (auto& a : color_atts) {
                a.imageView = translate_handle(dev.image_views, a.imageView);
                a.resolveImageView = translate_handle(dev.image_views, a.resolveImageView);
            }
            info.pColorAttachments = color_atts.data();
        }
        if (in.pDepthAttachment) {
            depth_att = *in.pDepthAttachment;
            depth_att.imageView = translate_handle(dev.image_views, depth_att.imageView);
            depth_att.resolveImageView = translate_handle(dev.image_views, depth_att.resolveImageView);
            info.pDepthAttachment = &depth_att;
        }
        if (in.pStencilAttachment) {
            stencil_att = *in.pStencilAttachment;
            stencil_att.imageView = translate_handle(dev.image_views, stencil_att.imageView);
            stencil_att.resolveImageView = translate_handle(dev.image_views, stencil_att.resolveImageView);
            info.pStencilAttachment = &stencil_att;
        }
    }
};

struct TranslatedDependencyInfo {
    VkDependencyInfo info{};
    std::vector<VkBufferMemoryBarrier2> buf_barriers;
    std::vector<VkImageMemoryBarrier2> img_barriers;

    TranslatedDependencyInfo(DeviceData& dev, const VkDependencyInfo& in) : info(in) {
        if (in.pBufferMemoryBarriers && in.bufferMemoryBarrierCount > 0) {
            buf_barriers.assign(in.pBufferMemoryBarriers, in.pBufferMemoryBarriers + in.bufferMemoryBarrierCount);
            for (auto& b : buf_barriers) {
                b.buffer = translate_handle(dev.buffers, b.buffer);
            }
            info.pBufferMemoryBarriers = buf_barriers.data();
        }
        if (in.pImageMemoryBarriers && in.imageMemoryBarrierCount > 0) {
            img_barriers.assign(in.pImageMemoryBarriers, in.pImageMemoryBarriers + in.imageMemoryBarrierCount);
            for (auto& im : img_barriers) {
                auto it = dev.images.find(im.image);
                if (it != dev.images.end()) {
                    it->second.last_known_layout = im.newLayout;
                    im.image = it->second.real_handle;
                }
            }
            info.pImageMemoryBarriers = img_barriers.data();
        }
    }
};

struct TranslatedSemaphoreWaitInfo {
    VkSemaphoreWaitInfo info{};
    std::vector<VkSemaphore> sems;

    TranslatedSemaphoreWaitInfo(DeviceData& dev, const VkSemaphoreWaitInfo& in) : info(in) {
        if (in.pSemaphores && in.semaphoreCount > 0) {
            sems.resize(in.semaphoreCount);
            for (uint32_t i = 0; i < in.semaphoreCount; ++i) {
                sems[i] = translate_handle(dev.semaphores, in.pSemaphores[i]);
            }
            info.pSemaphores = sems.data();
        }
    }
};

struct TranslatedWriteDescriptorSet {
    VkWriteDescriptorSet info{};
    std::vector<VkDescriptorImageInfo> img_infos;
    std::vector<VkDescriptorBufferInfo> buf_infos;
    std::vector<VkBufferView> texel_views;

    TranslatedWriteDescriptorSet(DeviceData& dev, const VkWriteDescriptorSet& in) : info(in) {
        info.dstSet = translate_handle(dev.descriptor_sets, in.dstSet);
        if (in.pImageInfo && in.descriptorCount > 0 &&
            (in.descriptorType == VK_DESCRIPTOR_TYPE_SAMPLER ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_IMAGE ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_INPUT_ATTACHMENT)) {
            img_infos.assign(in.pImageInfo, in.pImageInfo + in.descriptorCount);
            for (auto& ii : img_infos) {
                ii.sampler = translate_handle(dev.samplers, ii.sampler);
                ii.imageView = translate_handle(dev.image_views, ii.imageView);
            }
            info.pImageInfo = img_infos.data();
        }
        if (in.pBufferInfo && in.descriptorCount > 0 &&
            (in.descriptorType == VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_BUFFER ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER_DYNAMIC ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_BUFFER_DYNAMIC)) {
            buf_infos.assign(in.pBufferInfo, in.pBufferInfo + in.descriptorCount);
            for (auto& bi : buf_infos) {
                bi.buffer = translate_handle(dev.buffers, bi.buffer);
            }
            info.pBufferInfo = buf_infos.data();
        }
        if (in.pTexelBufferView && in.descriptorCount > 0 &&
            (in.descriptorType == VK_DESCRIPTOR_TYPE_UNIFORM_TEXEL_BUFFER ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_TEXEL_BUFFER)) {
            texel_views.resize(in.descriptorCount);
            for (uint32_t i = 0; i < in.descriptorCount; ++i) {
                texel_views[i] = translate_handle(dev.buffer_views, in.pTexelBufferView[i]);
            }
            info.pTexelBufferView = texel_views.data();
        }
    }
};

struct TranslatedDescriptorGetInfoEXT {
    VkDescriptorGetInfoEXT info{};
    VkSampler sampler = VK_NULL_HANDLE;
    VkDescriptorImageInfo img_info{};

    TranslatedDescriptorGetInfoEXT(DeviceData& dev, const VkDescriptorGetInfoEXT& in) : info(in) {
        switch (in.type) {
            case VK_DESCRIPTOR_TYPE_SAMPLER:
                if (in.data.pSampler) {
                    sampler = translate_handle(dev.samplers, *in.data.pSampler);
                    info.data.pSampler = &sampler;
                }
                break;
            case VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER:
                if (in.data.pCombinedImageSampler) {
                    img_info = *in.data.pCombinedImageSampler;
                    img_info.sampler = translate_handle(dev.samplers, img_info.sampler);
                    img_info.imageView = translate_handle(dev.image_views, img_info.imageView);
                    info.data.pCombinedImageSampler = &img_info;
                }
                break;
            case VK_DESCRIPTOR_TYPE_INPUT_ATTACHMENT:
                if (in.data.pInputAttachmentImage) {
                    img_info = *in.data.pInputAttachmentImage;
                    img_info.sampler = translate_handle(dev.samplers, img_info.sampler);
                    img_info.imageView = translate_handle(dev.image_views, img_info.imageView);
                    info.data.pInputAttachmentImage = &img_info;
                }
                break;
            case VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE:
                if (in.data.pSampledImage) {
                    img_info = *in.data.pSampledImage;
                    img_info.sampler = translate_handle(dev.samplers, img_info.sampler);
                    img_info.imageView = translate_handle(dev.image_views, img_info.imageView);
                    info.data.pSampledImage = &img_info;
                }
                break;
            case VK_DESCRIPTOR_TYPE_STORAGE_IMAGE:
                if (in.data.pStorageImage) {
                    img_info = *in.data.pStorageImage;
                    img_info.sampler = translate_handle(dev.samplers, img_info.sampler);
                    img_info.imageView = translate_handle(dev.image_views, img_info.imageView);
                    info.data.pStorageImage = &img_info;
                }
                break;
            default:
                break;
        }
    }
};

struct TranslatedPushDescriptorSetInfoKHR {
    VkPushDescriptorSetInfoKHR info{};
    std::vector<std::unique_ptr<TranslatedWriteDescriptorSet>> write_holders;
    std::vector<VkWriteDescriptorSet> writes;

    TranslatedPushDescriptorSetInfoKHR(DeviceData& dev, const VkPushDescriptorSetInfoKHR& in) : info(in) {
        info.layout = translate_handle(dev.pipeline_layouts, in.layout);
        if (in.pDescriptorWrites && in.descriptorWriteCount > 0) {
            write_holders.reserve(in.descriptorWriteCount);
            writes.reserve(in.descriptorWriteCount);
            for (uint32_t i = 0; i < in.descriptorWriteCount; ++i) {
                write_holders.push_back(std::make_unique<TranslatedWriteDescriptorSet>(dev, in.pDescriptorWrites[i]));
                writes.push_back(write_holders.back()->info);
            }
            info.pDescriptorWrites = writes.data();
        }
    }
};

struct SavedRenderingInfo {
    VkRenderingInfo info{};
    std::vector<VkRenderingAttachmentInfo> color_atts;
    bool has_depth = false;
    VkRenderingAttachmentInfo depth_att{};
    bool has_stencil = false;
    VkRenderingAttachmentInfo stencil_att{};

    explicit SavedRenderingInfo(const VkRenderingInfo& in) : info(in) {
        info.pNext = nullptr;
        if (in.pColorAttachments && in.colorAttachmentCount > 0) {
            color_atts.assign(in.pColorAttachments, in.pColorAttachments + in.colorAttachmentCount);
            for (auto& a : color_atts) a.pNext = nullptr;
        }
        if (in.pDepthAttachment) {
            has_depth = true;
            depth_att = *in.pDepthAttachment;
            depth_att.pNext = nullptr;
        }
        if (in.pStencilAttachment) {
            has_stencil = true;
            stencil_att = *in.pStencilAttachment;
            stencil_att.pNext = nullptr;
        }
    }
    std::unique_ptr<TranslatedRenderingInfo> to_translated(DeviceData& dev) const {
        VkRenderingInfo raw = info;
        raw.colorAttachmentCount = static_cast<uint32_t>(color_atts.size());
        raw.pColorAttachments = color_atts.empty() ? nullptr : color_atts.data();
        raw.pDepthAttachment = has_depth ? &depth_att : nullptr;
        raw.pStencilAttachment = has_stencil ? &stencil_att : nullptr;
        return std::make_unique<TranslatedRenderingInfo>(dev, raw);
    }
};

struct SavedDependencyInfo {
    VkDependencyInfo info{};
    std::vector<VkMemoryBarrier2> mem_barriers;
    std::vector<VkBufferMemoryBarrier2> buf_barriers;
    std::vector<VkImageMemoryBarrier2> img_barriers;

    explicit SavedDependencyInfo(const VkDependencyInfo& in) : info(in) {
        info.pNext = nullptr;
        if (in.pMemoryBarriers && in.memoryBarrierCount > 0) {
            mem_barriers.assign(in.pMemoryBarriers, in.pMemoryBarriers + in.memoryBarrierCount);
            for (auto& b : mem_barriers) b.pNext = nullptr;
        }
        if (in.pBufferMemoryBarriers && in.bufferMemoryBarrierCount > 0) {
            buf_barriers.assign(in.pBufferMemoryBarriers, in.pBufferMemoryBarriers + in.bufferMemoryBarrierCount);
            for (auto& b : buf_barriers) b.pNext = nullptr;
        }
        if (in.pImageMemoryBarriers && in.imageMemoryBarrierCount > 0) {
            img_barriers.assign(in.pImageMemoryBarriers, in.pImageMemoryBarriers + in.imageMemoryBarrierCount);
            for (auto& b : img_barriers) b.pNext = nullptr;
        }
    }
    std::unique_ptr<TranslatedDependencyInfo> to_translated(DeviceData& dev) const {
        VkDependencyInfo raw = info;
        raw.memoryBarrierCount = static_cast<uint32_t>(mem_barriers.size());
        raw.pMemoryBarriers = mem_barriers.empty() ? nullptr : mem_barriers.data();
        raw.bufferMemoryBarrierCount = static_cast<uint32_t>(buf_barriers.size());
        raw.pBufferMemoryBarriers = buf_barriers.empty() ? nullptr : buf_barriers.data();
        raw.imageMemoryBarrierCount = static_cast<uint32_t>(img_barriers.size());
        raw.pImageMemoryBarriers = img_barriers.empty() ? nullptr : img_barriers.data();
        return std::make_unique<TranslatedDependencyInfo>(dev, raw);
    }
};

struct SavedWriteDescriptorSet {
    VkWriteDescriptorSet info{};
    std::vector<VkDescriptorImageInfo> img_infos;
    std::vector<VkDescriptorBufferInfo> buf_infos;
    std::vector<VkBufferView> texel_views;

    explicit SavedWriteDescriptorSet(const VkWriteDescriptorSet& in) : info(in) {
        info.pNext = nullptr;
        if (in.pImageInfo && in.descriptorCount > 0 &&
            (in.descriptorType == VK_DESCRIPTOR_TYPE_SAMPLER ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_IMAGE ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_INPUT_ATTACHMENT)) {
            img_infos.assign(in.pImageInfo, in.pImageInfo + in.descriptorCount);
        }
        if (in.pBufferInfo && in.descriptorCount > 0 &&
            (in.descriptorType == VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_BUFFER ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER_DYNAMIC ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_BUFFER_DYNAMIC)) {
            buf_infos.assign(in.pBufferInfo, in.pBufferInfo + in.descriptorCount);
        }
        if (in.pTexelBufferView && in.descriptorCount > 0 &&
            (in.descriptorType == VK_DESCRIPTOR_TYPE_UNIFORM_TEXEL_BUFFER ||
             in.descriptorType == VK_DESCRIPTOR_TYPE_STORAGE_TEXEL_BUFFER)) {
            texel_views.assign(in.pTexelBufferView, in.pTexelBufferView + in.descriptorCount);
        }
    }
    std::unique_ptr<TranslatedWriteDescriptorSet> to_translated(DeviceData& dev) const {
        VkWriteDescriptorSet raw = info;
        raw.pImageInfo = img_infos.empty() ? nullptr : img_infos.data();
        raw.pBufferInfo = buf_infos.empty() ? nullptr : buf_infos.data();
        raw.pTexelBufferView = texel_views.empty() ? nullptr : texel_views.data();
        return std::make_unique<TranslatedWriteDescriptorSet>(dev, raw);
    }
};

struct SavedCopyBufferInfo2 {
    VkCopyBufferInfo2 info{};
    std::vector<VkBufferCopy2> regions;
    explicit SavedCopyBufferInfo2(const VkCopyBufferInfo2& in) : info(in) {
        info.pNext = nullptr;
        if (in.pRegions && in.regionCount > 0) {
            regions.assign(in.pRegions, in.pRegions + in.regionCount);
            for (auto& r : regions) r.pNext = nullptr;
        }
    }
    VkCopyBufferInfo2 to_translated(DeviceData& dev) const {
        VkCopyBufferInfo2 out = translate_struct(dev, info);
        out.regionCount = static_cast<uint32_t>(regions.size());
        out.pRegions = regions.empty() ? nullptr : regions.data();
        return out;
    }
};

struct SavedCopyImageInfo2 {
    VkCopyImageInfo2 info{};
    std::vector<VkImageCopy2> regions;
    explicit SavedCopyImageInfo2(const VkCopyImageInfo2& in) : info(in) {
        info.pNext = nullptr;
        if (in.pRegions && in.regionCount > 0) {
            regions.assign(in.pRegions, in.pRegions + in.regionCount);
            for (auto& r : regions) r.pNext = nullptr;
        }
    }
    VkCopyImageInfo2 to_translated(DeviceData& dev) const {
        VkCopyImageInfo2 out = translate_struct(dev, info);
        out.regionCount = static_cast<uint32_t>(regions.size());
        out.pRegions = regions.empty() ? nullptr : regions.data();
        return out;
    }
};

struct SavedBlitImageInfo2 {
    VkBlitImageInfo2 info{};
    std::vector<VkImageBlit2> regions;
    explicit SavedBlitImageInfo2(const VkBlitImageInfo2& in) : info(in) {
        info.pNext = nullptr;
        if (in.pRegions && in.regionCount > 0) {
            regions.assign(in.pRegions, in.pRegions + in.regionCount);
            for (auto& r : regions) r.pNext = nullptr;
        }
    }
    VkBlitImageInfo2 to_translated(DeviceData& dev) const {
        VkBlitImageInfo2 out = translate_struct(dev, info);
        out.regionCount = static_cast<uint32_t>(regions.size());
        out.pRegions = regions.empty() ? nullptr : regions.data();
        return out;
    }
};

struct SavedCopyBufferToImageInfo2 {
    VkCopyBufferToImageInfo2 info{};
    std::vector<VkBufferImageCopy2> regions;
    explicit SavedCopyBufferToImageInfo2(const VkCopyBufferToImageInfo2& in) : info(in) {
        info.pNext = nullptr;
        if (in.pRegions && in.regionCount > 0) {
            regions.assign(in.pRegions, in.pRegions + in.regionCount);
            for (auto& r : regions) r.pNext = nullptr;
        }
    }
    VkCopyBufferToImageInfo2 to_translated(DeviceData& dev) const {
        VkCopyBufferToImageInfo2 out = translate_struct(dev, info);
        out.regionCount = static_cast<uint32_t>(regions.size());
        out.pRegions = regions.empty() ? nullptr : regions.data();
        return out;
    }
};

struct SavedCopyImageToBufferInfo2 {
    VkCopyImageToBufferInfo2 info{};
    std::vector<VkBufferImageCopy2> regions;
    explicit SavedCopyImageToBufferInfo2(const VkCopyImageToBufferInfo2& in) : info(in) {
        info.pNext = nullptr;
        if (in.pRegions && in.regionCount > 0) {
            regions.assign(in.pRegions, in.pRegions + in.regionCount);
            for (auto& r : regions) r.pNext = nullptr;
        }
    }
    VkCopyImageToBufferInfo2 to_translated(DeviceData& dev) const {
        VkCopyImageToBufferInfo2 out = translate_struct(dev, info);
        out.regionCount = static_cast<uint32_t>(regions.size());
        out.pRegions = regions.empty() ? nullptr : regions.data();
        return out;
    }
};

struct SavedResolveImageInfo2 {
    VkResolveImageInfo2 info{};
    std::vector<VkImageResolve2> regions;
    explicit SavedResolveImageInfo2(const VkResolveImageInfo2& in) : info(in) {
        info.pNext = nullptr;
        if (in.pRegions && in.regionCount > 0) {
            regions.assign(in.pRegions, in.pRegions + in.regionCount);
            for (auto& r : regions) r.pNext = nullptr;
        }
    }
    VkResolveImageInfo2 to_translated(DeviceData& dev) const {
        VkResolveImageInfo2 out = translate_struct(dev, info);
        out.regionCount = static_cast<uint32_t>(regions.size());
        out.pRegions = regions.empty() ? nullptr : regions.data();
        return out;
    }
};

struct SavedRenderPassBeginInfo {
    VkRenderPassBeginInfo info{};
    std::vector<VkClearValue> clears;
    explicit SavedRenderPassBeginInfo(const VkRenderPassBeginInfo& in) : info(in) {
        info.pNext = nullptr;
        if (in.pClearValues && in.clearValueCount > 0) {
            clears.assign(in.pClearValues, in.pClearValues + in.clearValueCount);
        }
    }
    VkRenderPassBeginInfo to_translated(DeviceData& dev) const {
        VkRenderPassBeginInfo out = translate_struct(dev, info);
        out.clearValueCount = static_cast<uint32_t>(clears.size());
        out.pClearValues = clears.empty() ? nullptr : clears.data();
        return out;
    }
};

} // namespace
"""

# Structs with custom deep-copy savers for command buffer replay:
# maps struct name -> (SaverClass, returns_wrapper_with_info_member: bool)
CMD_SAVED_STRUCTS: Dict[str, Tuple[str, bool]] = {
    "VkRenderingInfo": ("SavedRenderingInfo", True),
    "VkRenderingInfoKHR": ("SavedRenderingInfo", True),
    "VkDependencyInfo": ("SavedDependencyInfo", True),
    "VkDependencyInfoKHR": ("SavedDependencyInfo", True),
    "VkCopyBufferInfo2": ("SavedCopyBufferInfo2", False),
    "VkCopyBufferInfo2KHR": ("SavedCopyBufferInfo2", False),
    "VkCopyImageInfo2": ("SavedCopyImageInfo2", False),
    "VkCopyImageInfo2KHR": ("SavedCopyImageInfo2", False),
    "VkBlitImageInfo2": ("SavedBlitImageInfo2", False),
    "VkBlitImageInfo2KHR": ("SavedBlitImageInfo2", False),
    "VkCopyBufferToImageInfo2": ("SavedCopyBufferToImageInfo2", False),
    "VkCopyBufferToImageInfo2KHR": ("SavedCopyBufferToImageInfo2", False),
    "VkCopyImageToBufferInfo2": ("SavedCopyImageToBufferInfo2", False),
    "VkCopyImageToBufferInfo2KHR": ("SavedCopyImageToBufferInfo2", False),
    "VkResolveImageInfo2": ("SavedResolveImageInfo2", False),
    "VkResolveImageInfo2KHR": ("SavedResolveImageInfo2", False),
    "VkRenderPassBeginInfo": ("SavedRenderPassBeginInfo", False),
}

# Vulkan 1.4 promoted core names whose signatures are 100% ABI-identical to Vulkan 1.3 KHR/EXT commands
VK14_CORE_ALIASES: Dict[str, str] = {
    "vkGetDeviceImageSubresourceLayout": "vkGetDeviceImageSubresourceLayoutKHR",
    "vkGetImageSubresourceLayout2": "vkGetImageSubresourceLayout2KHR",
    "vkCopyMemoryToImage": "vkCopyMemoryToImageEXT",
    "vkCopyImageToMemory": "vkCopyImageToMemoryEXT",
    "vkCopyImageToImage": "vkCopyImageToImageEXT",
    "vkTransitionImageLayout": "vkTransitionImageLayoutEXT",
    "vkCmdPushDescriptorSet": "vkCmdPushDescriptorSetKHR",
    "vkCmdPushDescriptorSetWithTemplate": "vkCmdPushDescriptorSetWithTemplateKHR",
    "vkCmdBindDescriptorSets2": "vkCmdBindDescriptorSets2KHR",
    "vkCmdPushConstants2": "vkCmdPushConstants2KHR",
    "vkCmdPushDescriptorSet2": "vkCmdPushDescriptorSet2KHR",
    "vkCmdPushDescriptorSetWithTemplate2": "vkCmdPushDescriptorSetWithTemplate2KHR",
    "vkCmdSetLineStipple": "vkCmdSetLineStippleEXT",
    "vkCmdBindIndexBuffer2": "vkCmdBindIndexBuffer2KHR",
    "vkGetRenderingAreaGranularity": "vkGetRenderingAreaGranularityKHR",
    "vkCmdSetRenderingAttachmentLocations": "vkCmdSetRenderingAttachmentLocationsKHR",
    "vkCmdSetRenderingInputAttachmentIndices": "vkCmdSetRenderingInputAttachmentIndicesKHR",
}

SIMPLE_DEV_STRUCTS: Set[str] = {
    "VkBufferMemoryRequirementsInfo2",
    "VkBufferMemoryRequirementsInfo2KHR",
    "VkImageMemoryRequirementsInfo2",
    "VkImageMemoryRequirementsInfo2KHR",
    "VkImageSparseMemoryRequirementsInfo2",
    "VkImageSparseMemoryRequirementsInfo2KHR",
    "VkBufferDeviceAddressInfo",
    "VkBufferDeviceAddressInfoKHR",
    "VkBufferDeviceAddressInfoEXT",
    "VkDeviceMemoryOpaqueCaptureAddressInfo",
    "VkDeviceMemoryOpaqueCaptureAddressInfoKHR",
    "VkSemaphoreSignalInfo",
    "VkSemaphoreSignalInfoKHR",
    "VkCopyBufferInfo2",
    "VkCopyBufferInfo2KHR",
    "VkCopyImageInfo2",
    "VkCopyImageInfo2KHR",
    "VkBlitImageInfo2",
    "VkBlitImageInfo2KHR",
    "VkCopyBufferToImageInfo2",
    "VkCopyBufferToImageInfo2KHR",
    "VkCopyImageToBufferInfo2",
    "VkCopyImageToBufferInfo2KHR",
    "VkResolveImageInfo2",
    "VkResolveImageInfo2KHR",
    "VkAcquireNextImageInfoKHR",
    "VkRenderPassBeginInfo",
    "VkConditionalRenderingBeginInfoEXT",
}

SIMPLE_INST_STRUCTS: Set[str] = {
    "VkPhysicalDeviceSurfaceInfo2KHR",
}

COMPLEX_DEV_STRUCTS: Dict[str, str] = {
    "VkRenderingInfo": "TranslatedRenderingInfo",
    "VkRenderingInfoKHR": "TranslatedRenderingInfo",
    "VkDependencyInfo": "TranslatedDependencyInfo",
    "VkDependencyInfoKHR": "TranslatedDependencyInfo",
    "VkSemaphoreWaitInfo": "TranslatedSemaphoreWaitInfo",
    "VkSemaphoreWaitInfoKHR": "TranslatedSemaphoreWaitInfo",
    "VkWriteDescriptorSet": "TranslatedWriteDescriptorSet",
    "VkDescriptorGetInfoEXT": "TranslatedDescriptorGetInfoEXT",
    "VkPushDescriptorSetInfoKHR": "TranslatedPushDescriptorSetInfoKHR",
}


def canonical_struct_name(sname: str, struct_defs: Dict[str, StructDef]) -> str:
    sd = struct_defs.get(sname)
    if sd and sd.alias_of:
        return sd.alias_of
    return sname


def emit_auto_struct_translator(
    sname: str, sdef: StructDef, is_instance_scope: bool
) -> Optional[str]:
    map_table = INSTANCE_HANDLE_MAP_EXPR if is_instance_scope else DEVICE_HANDLE_MAP_EXPR
    relevant = [f for f in sdef.fields if f.type_name in map_table]
    if not relevant:
        return None
    owner_param = "InstanceData& owner" if is_instance_scope else "DeviceData& owner"
    prefix = "owner."
    cls_name = f"AutoTranslated_{'Inst_' if is_instance_scope else 'Dev_'}{sname}"

    lines: List[str] = []
    lines.append(f"struct {cls_name} {{")
    lines.append(f"    {sname} info{{}};")
    for idx, f in enumerate(relevant):
        if f.is_ptr:
            lines.append(f"    std::vector<{f.type_name}> vec_{idx};")
    lines.append(f"    {cls_name}({owner_param}, const {sname}& in) : info(in) {{")
    for idx, f in enumerate(relevant):
        mexpr = map_table[f.type_name].replace("dev.", prefix).replace("inst.", prefix)
        if not f.is_ptr:
            lines.append(f"        info.{f.name} = translate_handle({mexpr}, in.{f.name});")
        else:
            lines.append(f"        if (in.{f.name} && in.{f.len_member} > 0) {{")
            lines.append(f"            vec_{idx}.resize(in.{f.len_member});")
            lines.append(f"            for (uint32_t i = 0; i < in.{f.len_member}; ++i) {{")
            lines.append(f"                vec_{idx}[i] = translate_handle({mexpr}, in.{f.name}[i]);")
            lines.append("            }")
            lines.append(f"            info.{f.name} = vec_{idx}.data();")
            lines.append("        }")
    lines.append("    }")
    lines.append("};")
    return "\n".join(lines)


def emit_cmd_replay_recorder(
    cmd: Command,
    struct_defs: Dict[str, StructDef],
    auto_dev_structs: Dict[str, str],
) -> Optional[List[str]]:
    """Generate deep-copy capture & replay_ops lambda for a void vkCmd*(VkCommandBuffer, ...) command."""
    if cmd.ret_type != "void" or not cmd.params or cmd.params[0].type_name != "VkCommandBuffer":
        return None
    if not cmd.name.startswith("vkCmd"):
        return None
    # Skip debug-only labels/markers
    if "Debug" in cmd.name or "Checkpoint" in cmd.name:
        return None

    param_names = {p.name for p in cmd.params}
    setup_lines: List[str] = []
    captures: List[str] = []
    body_lines: List[str] = []
    replay_args: List[str] = ["rcb"]

    for idx, p in enumerate(cmd.params[1:], start=1):
        t = p.type_name
        canon_t = canonical_struct_name(t, struct_defs)
        has_array_bracket = "[" in p.full_decl

        if has_array_bracket:
            # e.g., const float blendConstants[4]
            if t == "float" and "[4]" in p.full_decl:
                cap = f"cap_{idx}"
                setup_lines.append(f"        std::array<float, 4> {cap}{{}};")
                setup_lines.append(
                    f"        if ({p.name}) {{ for (int i = 0; i < 4; ++i) {cap}[i] = {p.name}[i]; }}"
                )
                captures.append(cap)
                replay_args.append(f"{cap}.data()")
                continue
            return None

        if p.pointer_depth == 0:
            cap = f"cap_{idx}"
            setup_lines.append(f"        {t} {cap} = {p.name};")
            captures.append(cap)
            if t in DEVICE_HANDLE_MAP_EXPR:
                mexpr = DEVICE_HANDLE_MAP_EXPR[t].replace("dev.", "d.")
                replay_args.append(f"translate_handle({mexpr}, {cap})")
            else:
                replay_args.append(cap)
            continue

        if p.pointer_depth != 1 or not p.is_const:
            return None

        # const void* with byte length param (vkCmdPushConstants, vkCmdUpdateBuffer)
        if t == "void":
            if p.len_expr and p.len_expr in param_names:
                cap = f"cap_{idx}"
                setup_lines.append(f"        std::vector<uint8_t> {cap};")
                setup_lines.append(f"        if ({p.name} && {p.len_expr} > 0) {{")
                setup_lines.append(f"            const auto* _b = static_cast<const uint8_t*>({p.name});")
                setup_lines.append(f"            {cap}.assign(_b, _b + static_cast<size_t>({p.len_expr}));")
                setup_lines.append("        }")
                captures.append(cap)
                replay_args.append(f"({cap}.empty() ? nullptr : static_cast<const void*>({cap}.data()))")
                continue
            return None

        # Counted const array: const T* pArr with len in param_names
        if p.len_expr and p.len_expr in param_names:
            cap = f"cap_{idx}"
            has_v = f"has_{idx}"
            setup_lines.append(f"        bool {has_v} = ({p.name} != nullptr);")
            captures.append(has_v)
            if t == "VkCommandBuffer":
                setup_lines.append(f"        std::vector<WrappedCommandBuffer*> {cap};")
                setup_lines.append(f"        if ({p.name} && {p.len_expr} > 0) {{")
                setup_lines.append(f"            {cap}.resize({p.len_expr});")
                setup_lines.append(f"            for (uint32_t i = 0; i < {p.len_expr}; ++i) {cap}[i] = unwrap_cmd({p.name}[i]);")
                setup_lines.append("        }")
                captures.append(cap)
                rv = f"rvec_{idx}"
                body_lines.append(f"            std::vector<VkCommandBuffer> {rv}({cap}.size());")
                body_lines.append(f"            for (size_t i = 0; i < {cap}.size(); ++i) {rv}[i] = {cap}[i]->real;")
                replay_args.append(f"({has_v} ? {rv}.data() : nullptr)")
                continue
            if t in DEVICE_HANDLE_MAP_EXPR:
                mexpr = DEVICE_HANDLE_MAP_EXPR[t].replace("dev.", "d.")
                setup_lines.append(f"        std::vector<{t}> {cap};")
                setup_lines.append(f"        if ({p.name} && {p.len_expr} > 0) {cap}.assign({p.name}, {p.name} + {p.len_expr});")
                captures.append(cap)
                rv = f"rvec_{idx}"
                body_lines.append(f"            std::vector<{t}> {rv}({cap}.size());")
                body_lines.append(f"            for (size_t i = 0; i < {cap}.size(); ++i) {rv}[i] = translate_handle({mexpr}, {cap}[i]);")
                replay_args.append(f"({has_v} ? {rv}.data() : nullptr)")
                continue
            if t == "VkWriteDescriptorSet":
                setup_lines.append(f"        std::vector<SavedWriteDescriptorSet> {cap};")
                setup_lines.append(f"        if ({p.name} && {p.len_expr} > 0) {{")
                setup_lines.append(f"            {cap}.reserve({p.len_expr});")
                setup_lines.append(f"            for (uint32_t i = 0; i < {p.len_expr}; ++i) {cap}.emplace_back({p.name}[i]);")
                setup_lines.append("        }")
                captures.append(cap)
                rh = f"rhold_{idx}"
                ra = f"rarr_{idx}"
                body_lines.append(f"            std::vector<std::unique_ptr<TranslatedWriteDescriptorSet>> {rh};")
                body_lines.append(f"            std::vector<VkWriteDescriptorSet> {ra};")
                body_lines.append(f"            {rh}.reserve({cap}.size()); {ra}.reserve({cap}.size());")
                body_lines.append(f"            for (const auto& sw : {cap}) {{ {rh}.push_back(sw.to_translated(d)); {ra}.push_back({rh}.back()->info); }}")
                replay_args.append(f"({has_v} ? {ra}.data() : nullptr)")
                continue
            sdef = struct_defs.get(canon_t)
            if sdef is not None and sdef.has_ptr_member:
                return None
            setup_lines.append(f"        std::vector<{t}> {cap};")
            setup_lines.append(f"        if ({p.name} && {p.len_expr} > 0) {{")
            setup_lines.append(f"            {cap}.assign({p.name}, {p.name} + {p.len_expr});")
            if sdef is not None and sdef.has_pnext:
                setup_lines.append(f"            for (auto& _el : {cap}) _el.pNext = nullptr;")
            setup_lines.append("        }")
            captures.append(cap)
            if canon_t in auto_dev_structs:
                cls_name = f"AutoTranslated_Dev_{canon_t}"
                rh = f"rhold_{idx}"
                ra = f"rarr_{idx}"
                body_lines.append(f"            std::vector<{cls_name}> {rh};")
                body_lines.append(f"            std::vector<{t}> {ra};")
                body_lines.append(f"            {rh}.reserve({cap}.size()); {ra}.reserve({cap}.size());")
                body_lines.append(f"            for (const auto& _el : {cap}) {{ {rh}.emplace_back(d, _el); {ra}.push_back({rh}.back().info); }}")
                replay_args.append(f"({has_v} ? {ra}.data() : nullptr)")
            else:
                replay_args.append(f"({has_v} ? {cap}.data() : nullptr)")
            continue

        # Single const struct/union pointer (not an array)
        if not p.len_expr:
            cap = f"cap_{idx}"
            if t in CMD_SAVED_STRUCTS:
                saver_cls, returns_wrapper = CMD_SAVED_STRUCTS[t]
                setup_lines.append(f"        std::optional<{saver_cls}> {cap};")
                setup_lines.append(f"        if ({p.name}) {cap}.emplace(*{p.name});")
                captures.append(cap)
                if returns_wrapper:
                    rv = f"rtr_{idx}"
                    body_lines.append(f"            auto {rv} = {cap} ? {cap}->to_translated(d) : nullptr;")
                    replay_args.append(f"({rv} ? &{rv}->info : nullptr)")
                else:
                    rv = f"rtr_{idx}"
                    body_lines.append(f"            {t} {rv}{{}};")
                    body_lines.append(f"            if ({cap}) {rv} = {cap}->to_translated(d);")
                    replay_args.append(f"({cap} ? &{rv} : nullptr)")
                continue

            sdef = struct_defs.get(canon_t)
            if sdef is not None and sdef.has_ptr_member:
                return None
            setup_lines.append(f"        std::optional<{t}> {cap};")
            setup_lines.append(f"        if ({p.name}) {{")
            setup_lines.append(f"            {cap} = *{p.name};")
            if sdef is not None and sdef.has_pnext:
                setup_lines.append(f"            {cap}->pNext = nullptr;")
            setup_lines.append("        }")
            captures.append(cap)
            if t in SIMPLE_DEV_STRUCTS:
                rv = f"rst_{idx}"
                body_lines.append(f"            {t} {rv}{{}};")
                body_lines.append(f"            if ({cap}) {rv} = translate_struct(d, *{cap});")
                replay_args.append(f"({cap} ? &{rv} : nullptr)")
            elif canon_t in auto_dev_structs:
                cls_name = f"AutoTranslated_Dev_{canon_t}"
                rv = f"rauto_{idx}"
                body_lines.append(f"            std::optional<{cls_name}> {rv};")
                body_lines.append(f"            if ({cap}) {rv}.emplace(d, *{cap});")
                replay_args.append(f"({rv} ? &{rv}->info : nullptr)")
            else:
                replay_args.append(f"({cap} ? &*{cap} : nullptr)")
            continue

        return None

    cap_list = ", ".join(captures)
    rarg_str = ", ".join(replay_args)
    out: List[str] = ["    if (wcb->replayable) {"]
    out.extend(setup_lines)
    out.append(f"        wcb->replay_ops.push_back([{cap_list}](DeviceData& d, VkCommandBuffer rcb) {{")
    out.append(f'            auto rfn = resolve_device_fn<PFN_{cmd.name}>(d, "{cmd.name}");')
    out.append("            if (!rfn) return;")
    out.extend(body_lines)
    out.append(f"            rfn({rarg_str});")
    out.append("        });")
    out.append("    }")
    return out


def default_error_return(ret_type: str) -> str:
    if ret_type == "void":
        return "return;"
    if ret_type == "VkResult":
        return "return VK_ERROR_EXTENSION_NOT_PRESENT;"
    return f"return static_cast<{ret_type}>(0);"


def emit_command(
    cmd: Command,
    struct_defs: Dict[str, StructDef],
    auto_dev_structs: Dict[str, str],
    auto_inst_structs: Dict[str, str],
) -> Optional[Tuple[str, str, str]]:
    """Return (scope: 'instance'|'device', decl_hpp, impl_cpp) or None if unroutable."""
    if not cmd.params:
        return None
    p0 = cmd.params[0]
    if p0.type_name not in DISPATCHABLE_TYPES:
        return None

    sig_params = ", ".join(p.full_decl for p in cmd.params)
    decl = f"VKAPI_ATTR {cmd.ret_type} VKAPI_CALL gen_hook_{cmd.name}({sig_params});"

    is_instance_scope = p0.type_name in ("VkInstance", "VkPhysicalDevice")
    scope = "instance" if is_instance_scope else "device"

    lines: List[str] = []
    lines.append(f"VKAPI_ATTR {cmd.ret_type} VKAPI_CALL gen_hook_{cmd.name}({sig_params}) {{")

    call_args: List[str] = []
    needs_dev_lock = False
    needs_inst_lock = False

    if p0.type_name == "VkInstance":
        lines.append(f"    auto inst_ptr = LayerRuntime::instance().find_instance(dispatch_key({p0.name}));")
        lines.append(f"    if (!inst_ptr) {default_error_return(cmd.ret_type)}")
        lines.append("    auto& inst = *inst_ptr;")
        lines.append("    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());")
        lines.append(f'    auto fn = resolve_instance_fn<PFN_{cmd.name}>(inst, "{cmd.name}");')
        lines.append(f"    if (!fn) {default_error_return(cmd.ret_type)}")
        call_args.append("inst.real_instance")
    elif p0.type_name == "VkPhysicalDevice":
        lines.append(f"    auto inst_ptr = LayerRuntime::instance().find_instance_by_phys({p0.name});")
        lines.append(f"    if (!inst_ptr) {default_error_return(cmd.ret_type)}")
        lines.append("    auto& inst = *inst_ptr;")
        lines.append("    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());")
        lines.append(f'    auto fn = resolve_instance_fn<PFN_{cmd.name}>(inst, "{cmd.name}");')
        lines.append(f"    if (!fn) {default_error_return(cmd.ret_type)}")
        lines.append(f"    VkPhysicalDevice real_p0 = LayerRuntime::instance().translate_physical_device({p0.name});")
        call_args.append("real_p0")
    elif p0.type_name == "VkDevice":
        lines.append(f"    auto* wdev = unwrap_dev({p0.name});")
        lines.append("    auto& dev = *wdev->device_data;")
        lines.append("    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());")
        lines.append(f'    auto fn = resolve_device_fn<PFN_{cmd.name}>(dev, "{cmd.name}");')
        lines.append(f"    if (!fn) {default_error_return(cmd.ret_type)}")
        call_args.append("wdev->real")
    elif p0.type_name == "VkQueue":
        lines.append(f"    auto* wq = unwrap_queue({p0.name});")
        lines.append("    auto& dev = *wq->device_data;")
        lines.append("    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());")
        lines.append(f'    auto fn = resolve_device_fn<PFN_{cmd.name}>(dev, "{cmd.name}");')
        lines.append(f"    if (!fn) {default_error_return(cmd.ret_type)}")
        call_args.append("wq->real")
    elif p0.type_name == "VkCommandBuffer":
        lines.append(f"    auto* wcb = unwrap_cmd({p0.name});")
        lines.append("    auto& dev = *wcb->device_data;")
        lines.append("    std::shared_lock<std::shared_mutex> gate(LayerRuntime::instance().freeze_gate());")
        lines.append(f"    if (wcb->discard_until_reset) {default_error_return(cmd.ret_type)}")
        lines.append(f'    auto fn = resolve_device_fn<PFN_{cmd.name}>(dev, "{cmd.name}");')
        lines.append(f"    if (!fn) {default_error_return(cmd.ret_type)}")
        call_args.append("wcb->real")

    # Determine if any remaining parameter requires translating handles
    param_names = {p.name for p in cmd.params}
    pre_call_decls: List[str] = []
    locked_stmts: List[str] = []

    for idx, p in enumerate(cmd.params[1:], start=1):
        t = p.type_name
        canon_t = canonical_struct_name(t, struct_defs)
        # 1. Direct non-dispatchable handle value
        if p.pointer_depth == 0 and not is_instance_scope and t in DEVICE_HANDLE_MAP_EXPR:
            needs_dev_lock = True
            v = f"real_arg_{idx}"
            pre_call_decls.append(f"    {t} {v} = {p.name};")
            locked_stmts.append(f"        {v} = translate_handle({DEVICE_HANDLE_MAP_EXPR[t]}, {p.name});")
            call_args.append(v)
        elif p.pointer_depth == 0 and is_instance_scope and t in INSTANCE_HANDLE_MAP_EXPR:
            needs_inst_lock = True
            v = f"real_arg_{idx}"
            pre_call_decls.append(f"    {t} {v} = {p.name};")
            locked_stmts.append(f"        {v} = translate_handle({INSTANCE_HANDLE_MAP_EXPR[t]}, {p.name});")
            call_args.append(v)
        # 2. Const array of non-dispatchable handles (e.g. const VkBuffer* pBuffers)
        elif (
            p.pointer_depth == 1
            and p.is_const
            and not is_instance_scope
            and t in DEVICE_HANDLE_MAP_EXPR
            and p.len_expr
            and p.len_expr in param_names
        ):
            needs_dev_lock = True
            v = f"real_vec_{idx}"
            pre_call_decls.append(f"    std::vector<{t}> {v};")
            locked_stmts.append(f"        if ({p.name} && {p.len_expr} > 0) {{")
            locked_stmts.append(f"            {v}.resize({p.len_expr});")
            locked_stmts.append(f"            for (uint32_t i = 0; i < {p.len_expr}; ++i) {{")
            locked_stmts.append(
                f"                {v}[i] = translate_handle({DEVICE_HANDLE_MAP_EXPR[t]}, {p.name}[i]);"
            )
            locked_stmts.append("            }")
            locked_stmts.append("        }")
            call_args.append(f"({p.name} ? {v}.data() : nullptr)")
        # 3. Const array of VkCommandBuffer* (vkCmdExecuteCommands)
        elif (
            p.pointer_depth == 1
            and p.is_const
            and t == "VkCommandBuffer"
            and p.len_expr
            and p.len_expr in param_names
        ):
            v = f"real_vec_{idx}"
            pre_call_decls.append(f"    std::vector<VkCommandBuffer> {v};")
            pre_call_decls.append(f"    if ({p.name} && {p.len_expr} > 0) {{")
            pre_call_decls.append(f"        {v}.reserve({p.len_expr});")
            pre_call_decls.append(f"        for (uint32_t i = 0; i < {p.len_expr}; ++i) {{")
            pre_call_decls.append(f"            auto* sub_cb = unwrap_cmd({p.name}[i]);")
            pre_call_decls.append(f"            if (!sub_cb->discard_until_reset) {v}.push_back(sub_cb->real);")
            pre_call_decls.append("        }")
            pre_call_decls.append(f"        if ({v}.empty()) return;")
            pre_call_decls.append(f"        {p.len_expr} = static_cast<uint32_t>({v}.size());")
            pre_call_decls.append("    }")
            call_args.append(f"({p.name} ? {v}.data() : nullptr)")
        # 4. Simple const struct pointer with handles (device scope)
        elif p.pointer_depth == 1 and p.is_const and not is_instance_scope and t in SIMPLE_DEV_STRUCTS and not p.len_expr:
            needs_dev_lock = True
            v = f"real_st_{idx}"
            pre_call_decls.append(f"    {t} {v}{{}};")
            locked_stmts.append(f"        if ({p.name}) {v} = translate_struct(dev, *{p.name});")
            call_args.append(f"({p.name} ? &{v} : nullptr)")
        # 5. Simple const struct pointer with handles (instance scope)
        elif p.pointer_depth == 1 and p.is_const and is_instance_scope and t in SIMPLE_INST_STRUCTS and not p.len_expr:
            needs_inst_lock = True
            v = f"real_st_{idx}"
            pre_call_decls.append(f"    {t} {v}{{}};")
            locked_stmts.append(f"        if ({p.name}) {v} = translate_inst_struct(inst, *{p.name});")
            call_args.append(f"({p.name} ? &{v} : nullptr)")
        # 6. Complex const struct pointer (single or counted array)
        elif p.pointer_depth == 1 and p.is_const and not is_instance_scope and t in COMPLEX_DEV_STRUCTS and not p.len_expr:
            needs_dev_lock = True
            helper = COMPLEX_DEV_STRUCTS[t]
            v = f"real_cx_{idx}"
            pre_call_decls.append(f"    std::unique_ptr<{helper}> {v};")
            locked_stmts.append(f"        if ({p.name}) {v} = std::make_unique<{helper}>(dev, *{p.name});")
            call_args.append(f"({v} ? &{v}->info : nullptr)")
        elif (
            p.pointer_depth == 1
            and p.is_const
            and not is_instance_scope
            and t in COMPLEX_DEV_STRUCTS
            and p.len_expr
            and p.len_expr in param_names
        ):
            needs_dev_lock = True
            helper = COMPLEX_DEV_STRUCTS[t]
            vh = f"real_cx_holders_{idx}"
            va = f"real_cx_arr_{idx}"
            pre_call_decls.append(f"    std::vector<std::unique_ptr<{helper}>> {vh};")
            pre_call_decls.append(f"    std::vector<{t}> {va};")
            locked_stmts.append(f"        if ({p.name} && {p.len_expr} > 0) {{")
            locked_stmts.append(f"            {vh}.reserve({p.len_expr});")
            locked_stmts.append(f"            {va}.reserve({p.len_expr});")
            locked_stmts.append(f"            for (uint32_t i = 0; i < {p.len_expr}; ++i) {{")
            locked_stmts.append(f"                {vh}.push_back(std::make_unique<{helper}>(dev, {p.name}[i]));")
            locked_stmts.append(f"                {va}.push_back({vh}.back()->info);")
            locked_stmts.append("            }")
            locked_stmts.append("        }")
            call_args.append(f"({p.name} ? {va}.data() : nullptr)")
        # 7. Auto-translated const struct pointer (single or counted array) from vk.xml
        elif (
            p.pointer_depth == 1
            and p.is_const
            and canon_t in struct_defs
            and (not p.len_expr or p.len_expr in param_names)
        ):
            sdef = struct_defs[canon_t]
            helper_code = emit_auto_struct_translator(canon_t, sdef, is_instance_scope)
            if helper_code is not None:
                cls_name = f"AutoTranslated_{'Inst_' if is_instance_scope else 'Dev_'}{canon_t}"
                if is_instance_scope:
                    auto_inst_structs[canon_t] = helper_code
                    needs_inst_lock = True
                    owner_var = "inst"
                else:
                    auto_dev_structs[canon_t] = helper_code
                    needs_dev_lock = True
                    owner_var = "dev"

                if not p.len_expr:
                    v = f"real_auto_{idx}"
                    pre_call_decls.append(f"    std::unique_ptr<{cls_name}> {v};")
                    locked_stmts.append(f"        if ({p.name}) {v} = std::make_unique<{cls_name}>({owner_var}, *{p.name});")
                    call_args.append(f"({v} ? &{v}->info : nullptr)")
                else:
                    vh = f"real_auto_holders_{idx}"
                    va = f"real_auto_arr_{idx}"
                    pre_call_decls.append(f"    std::vector<std::unique_ptr<{cls_name}>> {vh};")
                    pre_call_decls.append(f"    std::vector<{t}> {va};")
                    locked_stmts.append(f"        if ({p.name} && {p.len_expr} > 0) {{")
                    locked_stmts.append(f"            {vh}.reserve({p.len_expr});")
                    locked_stmts.append(f"            {va}.reserve({p.len_expr});")
                    locked_stmts.append(f"            for (uint32_t i = 0; i < {p.len_expr}; ++i) {{")
                    locked_stmts.append(f"                {vh}.push_back(std::make_unique<{cls_name}>({owner_var}, {p.name}[i]));")
                    locked_stmts.append(f"                {va}.push_back({vh}.back()->info);")
                    locked_stmts.append("            }")
                    locked_stmts.append("        }")
                    call_args.append(f"({p.name} ? {va}.data() : nullptr)")
            else:
                call_args.append(p.name)
        else:
            call_args.append(p.name)

    lines.extend(pre_call_decls)
    if needs_dev_lock and locked_stmts:
        lines.append("    {")
        lines.append("        std::lock_guard<std::mutex> lock(dev.state_mutex);")
        lines.extend(locked_stmts)
        lines.append("    }")
    elif needs_inst_lock and locked_stmts:
        lines.append("    {")
        lines.append("        std::lock_guard<std::mutex> lock(inst.state_mutex);")
        lines.extend(locked_stmts)
        lines.append("    }")

    arg_str = ", ".join(call_args)
    if cmd.ret_type == "void":
        lines.append(f"    fn({arg_str});")
        rec_lines = emit_cmd_replay_recorder(cmd, struct_defs, auto_dev_structs)
        if rec_lines:
            lines.extend(rec_lines)
    else:
        lines.append(f"    return fn({arg_str});")
    lines.append("}")
    return (scope, decl, "\n".join(lines))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--vk-xml", required=True, type=Path)
    parser.add_argument("--out-hpp", required=True, type=Path)
    parser.add_argument("--out-cpp", required=True, type=Path)
    args = parser.parse_args()

    commands, _, struct_defs, dev_pnext_structs = load_vk_xml(args.vk_xml)

    inst_names: List[str] = []
    dev_names: List[str] = []
    decls: List[str] = []
    impls: List[str] = []
    auto_dev_structs: Dict[str, str] = {}
    auto_inst_structs: Dict[str, str] = {}

    for name, cmd in sorted(commands.items()):
        res = emit_command(cmd, struct_defs, auto_dev_structs, auto_inst_structs)
        if res is None:
            continue
        scope, decl, impl = res
        decls.append(decl)
        impls.append(impl)
        if scope == "instance":
            inst_names.append(name)
        else:
            dev_names.append(name)

    args.out_hpp.parent.mkdir(parents=True, exist_ok=True)
    args.out_cpp.parent.mkdir(parents=True, exist_ok=True)

    hpp_content = "\n".join([
        "#pragma once",
        "// Auto-generated from vk.xml by vk_layer/scripts/gen_dispatch.py — DO NOT EDIT",
        "",
        '#include "layer_state.hpp"',
        "",
        "namespace sqr {",
        "",
        "PFN_vkVoidFunction lookup_generated_instance_hook(const char* pName);",
        "PFN_vkVoidFunction lookup_generated_device_hook(const char* pName);",
        "size_t get_device_create_pnext_struct_size(VkStructureType sType);",
        "",
        *decls,
        "",
        "} // namespace sqr",
        "",
    ])
    args.out_hpp.write_text(hpp_content, encoding="utf-8")

    lookup_inst_lines = [
        "PFN_vkVoidFunction lookup_generated_instance_hook(const char* pName) {",
        "    static const std::unordered_map<std::string_view, PFN_vkVoidFunction> table = {",
        *[f'        {{"{n}", reinterpret_cast<PFN_vkVoidFunction>(gen_hook_{n})}},' for n in inst_names],
        "    };",
        "    auto it = table.find(pName);",
        "    return (it != table.end()) ? it->second : nullptr;",
        "}",
    ]
    lookup_dev_lines = [
        "PFN_vkVoidFunction lookup_generated_device_hook(const char* pName) {",
        "    static const std::unordered_map<std::string_view, PFN_vkVoidFunction> table = {",
        *[f'        {{"{n}", reinterpret_cast<PFN_vkVoidFunction>(gen_hook_{n})}},' for n in dev_names],
        *[
            f'        {{"{alias}", reinterpret_cast<PFN_vkVoidFunction>(gen_hook_{target})}},'
            for alias, target in sorted(VK14_CORE_ALIASES.items())
            if target in dev_names and alias not in dev_names
        ],
        "    };",
        "    auto it = table.find(pName);",
        "    return (it != table.end()) ? it->second : nullptr;",
        "}",
    ]

    auto_structs_block = "\n\n".join(
        ["namespace {"]
        + [auto_inst_structs[k] for k in sorted(auto_inst_structs)]
        + [auto_dev_structs[k] for k in sorted(auto_dev_structs)]
        + ["} // namespace"]
    )

    pnext_size_lines = [
        "size_t get_device_create_pnext_struct_size(VkStructureType sType) {",
        "    switch (sType) {",
        *[f"        case {stype}: return sizeof({sname});" for stype, sname in dev_pnext_structs],
        "        default: return 0;",
        "    }",
        "}",
    ]

    cpp_content = "\n".join([
        "// Auto-generated from vk.xml by vk_layer/scripts/gen_dispatch.py — DO NOT EDIT",
        '#include "generated_dispatch.hpp"',
        "",
        "#include <array>",
        "#include <memory>",
        "#include <optional>",
        "#include <string_view>",
        "#include <unordered_map>",
        "#include <vector>",
        "",
        "namespace sqr {",
        STRUCT_TRANSLATORS_CPP,
        auto_structs_block,
        *impls,
        "",
        *lookup_inst_lines,
        "",
        *lookup_dev_lines,
        "",
        *pnext_size_lines,
        "",
        "} // namespace sqr",
        "",
    ])
    args.out_cpp.write_text(cpp_content, encoding="utf-8")

    print(
        f"Generated {len(inst_names)} instance hooks, {len(dev_names)} device hooks, "
        f"and {len(auto_inst_structs) + len(auto_dev_structs)} auto struct translators "
        f"({len(inst_names) + len(dev_names)} total hooks) from {args.vk_xml}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
