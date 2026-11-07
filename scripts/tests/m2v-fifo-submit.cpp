// SPDX-License-Identifier: MIT
// Exercise real Turnip semaphore/fence handling with the software kernel peer.
// The peer deliberately holds GPU completion; it does not execute shaders.
#include <vulkan/vulkan.h>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <dlfcn.h>
#include <thread>

#define REQUIRE(x) do { if (!(x)) { std::fprintf(stderr, "FAIL line %d: %s\n", __LINE__, #x); return 1; } } while (0)
#define OK(x) REQUIRE((x) == VK_SUCCESS)
#define LOAD(name) auto name = reinterpret_cast<PFN_##name>(get(instance, #name)); REQUIRE(name)

int main(int argc, char **argv) {
    if (argc != 2) return 2;
    void *library = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    REQUIRE(library);
    auto get = reinterpret_cast<PFN_vkGetInstanceProcAddr>(dlsym(library, "vk_icdGetInstanceProcAddr"));
    auto hold = reinterpret_cast<void (*)(int)>(dlsym(RTLD_DEFAULT, "host_gpu_hold_completion"));
    auto submissions = reinterpret_cast<unsigned (*)()>(dlsym(RTLD_DEFAULT, "host_gpu_submissions"));
    REQUIRE(get && hold && submissions);
    VkInstance instance = VK_NULL_HANDLE;
    LOAD(vkCreateInstance);
    VkApplicationInfo app{.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO, .apiVersion = VK_API_VERSION_1_1};
    VkInstanceCreateInfo ii{.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO, .pApplicationInfo = &app};
    OK(vkCreateInstance(&ii, nullptr, &instance));
    LOAD(vkEnumeratePhysicalDevices); LOAD(vkGetPhysicalDeviceQueueFamilyProperties);
    LOAD(vkCreateDevice); LOAD(vkGetDeviceQueue); LOAD(vkCreateCommandPool);
    LOAD(vkAllocateCommandBuffers); LOAD(vkBeginCommandBuffer); LOAD(vkEndCommandBuffer);
    LOAD(vkCreateSemaphore); LOAD(vkCreateFence); LOAD(vkQueueSubmit); LOAD(vkWaitForFences);
    LOAD(vkDeviceWaitIdle); LOAD(vkDestroyFence); LOAD(vkDestroySemaphore);
    LOAD(vkDestroyCommandPool); LOAD(vkDestroyDevice); LOAD(vkDestroyInstance);
    uint32_t count = 1;
    VkPhysicalDevice physical;
    OK(vkEnumeratePhysicalDevices(instance, &count, &physical));
    REQUIRE(count == 1);
    VkQueueFamilyProperties families[8]{};
    count = 8;
    vkGetPhysicalDeviceQueueFamilyProperties(physical, &count, families);
    int family = -1;
    for (uint32_t i = 0; i < count; ++i)
        if (families[i].queueFlags & VK_QUEUE_GRAPHICS_BIT) { family = static_cast<int>(i); break; }
    REQUIRE(family >= 0);
    float priority = 1;
    VkDeviceQueueCreateInfo qi{.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO,
        .queueFamilyIndex = static_cast<uint32_t>(family), .queueCount = 1, .pQueuePriorities = &priority};
    VkDeviceCreateInfo di{.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO,
        .queueCreateInfoCount = 1, .pQueueCreateInfos = &qi};
    VkDevice device;
    OK(vkCreateDevice(physical, &di, nullptr, &device));
    VkQueue queue;
    vkGetDeviceQueue(device, static_cast<uint32_t>(family), 0, &queue);
    VkCommandPoolCreateInfo pi{.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
        .queueFamilyIndex = static_cast<uint32_t>(family)};
    VkCommandPool pool;
    OK(vkCreateCommandPool(device, &pi, nullptr, &pool));
    VkCommandBufferAllocateInfo ci{.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO,
        .commandPool = pool, .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY, .commandBufferCount = 2};
    VkCommandBuffer commands[2];
    OK(vkAllocateCommandBuffers(device, &ci, commands));
    VkCommandBufferBeginInfo begin{.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    for (auto command : commands) {
        OK(vkBeginCommandBuffer(command, &begin));
        OK(vkEndCommandBuffer(command));
    }
    VkSemaphoreCreateInfo si{.sType = VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO};
    VkSemaphore dependency;
    OK(vkCreateSemaphore(device, &si, nullptr, &dependency));
    VkFenceCreateInfo fi{.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    VkFence completed;
    OK(vkCreateFence(device, &fi, nullptr, &completed));

    hold(1);
    const unsigned before = submissions();
    VkSubmitInfo producer{.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO,
        .commandBufferCount = 1, .pCommandBuffers = &commands[0],
        .signalSemaphoreCount = 1, .pSignalSemaphores = &dependency};
    OK(vkQueueSubmit(queue, 1, &producer, VK_NULL_HANDLE));
    std::atomic<bool> finished{false}, forced{false};
    std::thread watchdog([&] {
        const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(500);
        while (!finished.load() && std::chrono::steady_clock::now() < deadline)
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        if (!finished.load()) forced = true;
        hold(0);
    });
    VkPipelineStageFlags stage = VK_PIPELINE_STAGE_ALL_COMMANDS_BIT;
    VkSubmitInfo consumer{.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO,
        .waitSemaphoreCount = 1, .pWaitSemaphores = &dependency, .pWaitDstStageMask = &stage,
        .commandBufferCount = 1, .pCommandBuffers = &commands[1]};
    const auto start = std::chrono::steady_clock::now();
    const VkResult submitted = vkQueueSubmit(queue, 1, &consumer, completed);
    const auto elapsed = std::chrono::duration_cast<std::chrono::microseconds>(
        std::chrono::steady_clock::now() - start).count();
    // While GPU completion remains held, a CPU wait must still time out.
    const unsigned accepted = submissions();
    const VkResult pending = vkWaitForFences(device, 1, &completed, VK_TRUE, 0);
    finished = true;
    watchdog.join();
    OK(submitted);
    REQUIRE(!forced.load());
    REQUIRE(accepted >= before + 2);
    REQUIRE(pending == VK_TIMEOUT);
    OK(vkWaitForFences(device, 1, &completed, VK_TRUE, 1000000000));
    OK(vkDeviceWaitIdle(device));
    vkDestroyFence(device, completed, nullptr);
    vkDestroySemaphore(device, dependency, nullptr);
    vkDestroyCommandPool(device, pool, nullptr);
    vkDestroyDevice(device, nullptr);
    vkDestroyInstance(instance, nullptr);
    std::printf("PASS: dependent submission reached the FIFO before GPU completion (%lld us); CPU fence still waited\n",
                static_cast<long long>(elapsed));
}
