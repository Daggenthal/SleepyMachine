cmake_minimum_required(VERSION 3.20)
project(VkLayer_STEAM_QUICK_RESUME VERSION 0.2.0 LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

include(GNUInstallDirs)

find_package(Vulkan QUIET)
if(Vulkan_FOUND)
    set(SQR_VULKAN_INCLUDE_DIR "${Vulkan_INCLUDE_DIRS}")
else()
    find_path(SQR_VULKAN_INCLUDE_DIR
        NAMES vulkan/vulkan.h vulkan/vk_layer.h
        HINTS /usr/include /usr/local/include
    )
    if(NOT SQR_VULKAN_INCLUDE_DIR)
        message(FATAL_ERROR "Vulkan headers not found.")
    endif()
endif()

find_package(Python3 COMPONENTS Interpreter REQUIRED)
find_package(Threads REQUIRED)

find_file(SQR_VK_XML
    NAMES vk.xml
    HINTS /usr/share/vulkan/registry /usr/local/share/vulkan/registry
)
if(NOT SQR_VK_XML)
    message(FATAL_ERROR "Vulkan registry vk.xml not found (needed by gen_dispatch.py).")
endif()

set(SQR_GEN_DIR "${CMAKE_CURRENT_BINARY_DIR}/generated")
set(SQR_GEN_HPP "${SQR_GEN_DIR}/generated_dispatch.hpp")
set(SQR_GEN_CPP "${SQR_GEN_DIR}/generated_dispatch.cpp")

add_custom_command(
    OUTPUT "${SQR_GEN_HPP}" "${SQR_GEN_CPP}"
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/gen_dispatch.py"
        --vk-xml "${SQR_VK_XML}"
        --out-hpp "${SQR_GEN_HPP}"
        --out-cpp "${SQR_GEN_CPP}"
    DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/scripts/gen_dispatch.py" "${SQR_VK_XML}"
    COMMENT "Generating Vulkan 1.0-1.3 dispatch wrappers from vk.xml"
)

add_library(VkLayer_STEAM_QUICK_RESUME SHARED
    src/layer_entry.cpp
    src/dispatch_hooks.cpp
    src/ipc_server.cpp
    src/vram_eviction.cpp
    "${SQR_GEN_CPP}"
)

target_include_directories(VkLayer_STEAM_QUICK_RESUME
    PRIVATE
        ${CMAKE_CURRENT_SOURCE_DIR}/include
        ${CMAKE_CURRENT_SOURCE_DIR}/../common
        ${SQR_GEN_DIR}
        ${SQR_VULKAN_INCLUDE_DIR}
)

target_link_libraries(VkLayer_STEAM_QUICK_RESUME
    PRIVATE
        Threads::Threads
        ${CMAKE_DL_LIBS}
)

target_compile_definitions(VkLayer_STEAM_QUICK_RESUME
    PRIVATE
        VK_USE_PLATFORM_XCB_KHR
        VK_USE_PLATFORM_XLIB_KHR
        VK_USE_PLATFORM_WAYLAND_KHR
)

target_compile_options(VkLayer_STEAM_QUICK_RESUME
    PRIVATE
        -Wall
        -Wextra
        -Wpedantic
        -fvisibility=hidden
)

set_target_properties(VkLayer_STEAM_QUICK_RESUME PROPERTIES
    OUTPUT_NAME "VkLayer_STEAM_QUICK_RESUME"
    C_VISIBILITY_PRESET hidden
    CXX_VISIBILITY_PRESET hidden
    VISIBILITY_INLINES_HIDDEN YES
)

# Configure a dev manifest pointing at the host-visible build path
set(SQR_HOST_BUILD_DIR "${CMAKE_CURRENT_BINARY_DIR}" CACHE PATH "Host path to build directory for dev Vulkan manifest")
set(SQR_DEV_MANIFEST_PATH "${CMAKE_CURRENT_BINARY_DIR}/VkLayer_STEAM_QUICK_RESUME.json")
set(SQR_MANIFEST_LIB_PATH "${SQR_HOST_BUILD_DIR}/libVkLayer_STEAM_QUICK_RESUME.so")
configure_file(
    ${CMAKE_CURRENT_SOURCE_DIR}/manifest/VkLayer_STEAM_QUICK_RESUME.json.in
    ${SQR_DEV_MANIFEST_PATH}
    @ONLY
)

set(SQR_MANIFEST_LIB_PATH "${CMAKE_INSTALL_FULL_LIBDIR}/libVkLayer_STEAM_QUICK_RESUME.so")
set(SQR_INSTALL_MANIFEST_PATH "${CMAKE_CURRENT_BINARY_DIR}/install/VkLayer_STEAM_QUICK_RESUME.json")
configure_file(
    ${CMAKE_CURRENT_SOURCE_DIR}/manifest/VkLayer_STEAM_QUICK_RESUME.json.in
    ${SQR_INSTALL_MANIFEST_PATH}
    @ONLY
)

add_library(sqr_steam_shim SHARED
    src/steam_ipc_shim.c
)

target_link_libraries(sqr_steam_shim
    PRIVATE
        ${CMAKE_DL_LIBS}
)

target_compile_options(sqr_steam_shim
    PRIVATE
        -Wall
        -Wextra
)

add_library(sqr_dev_plugin SHARED
    src/sqr_dev_plugin.c
)

set_target_properties(sqr_dev_plugin PROPERTIES
    PREFIX ""
    LIBRARY_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/criu_plugins"
)

target_compile_options(sqr_dev_plugin
    PRIVATE
        -Wall
        -Wextra
)

set_target_properties(sqr_steam_shim PROPERTIES
    OUTPUT_NAME "sqr_steam_shim"
)

install(TARGETS VkLayer_STEAM_QUICK_RESUME sqr_steam_shim
    LIBRARY DESTINATION "${CMAKE_INSTALL_LIBDIR}"
)

install(FILES "${SQR_INSTALL_MANIFEST_PATH}"
    DESTINATION "${CMAKE_INSTALL_DATADIR}/vulkan/implicit_layer.d"
)
