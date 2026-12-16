#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE_NAME="${SQR_BUILD_IMAGE:-localhost/quick-resume-builder:latest}"
BUILD_TYPE="${CMAKE_BUILD_TYPE:-RelWithDebInfo}"

if ! podman image exists "${IMAGE_NAME}"; then
    echo "Building container image ${IMAGE_NAME}..."
    podman build -t "${IMAGE_NAME}" -f "${REPO_ROOT}/vk_layer/Containerfile" "${REPO_ROOT}/vk_layer"
fi

echo "Configuring and building VK_LAYER_STEAM_QUICK_RESUME (${BUILD_TYPE})..."
podman run --rm \
    --userns=keep-id \
    -v "${REPO_ROOT}:/src:Z" \
    -w /src \
    "${IMAGE_NAME}" \
    bash -lc "
        cmake -S vk_layer -B vk_layer/build -G Ninja \
            -DCMAKE_BUILD_TYPE=${BUILD_TYPE} \
            -DSQR_HOST_BUILD_DIR=${REPO_ROOT}/vk_layer/build
        cmake --build vk_layer/build
    "

echo "Built layer: ${REPO_ROOT}/vk_layer/build/libVkLayer_STEAM_QUICK_RESUME.so"
echo "Manifest:    ${REPO_ROOT}/vk_layer/build/VkLayer_STEAM_QUICK_RESUME.json"
