#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

/* CRIU 4.2 plugin ABI (matches CR_PLUGIN_DESC in /usr/lib/criu/{amdgpu,cuda}_plugin.so) */
#define CR_PLUGIN_DESC_VERSION (2u << 8)
#define CR_PLUGIN_HOOK__DUMP_FILE 2
#define CR_PLUGIN_HOOK__RESTORE_FILE 3
#define CR_PLUGIN_HOOK__MAX 13

typedef int (*cr_plugin_init_t)(int stage);
typedef void (*cr_plugin_exit_t)(int stage, int ret);

struct sqr_cr_plugin_desc {
    const char *name;
    cr_plugin_init_t init;
    cr_plugin_exit_t exit;
    unsigned int version;
    unsigned int max_hooks;
    void *hooks[CR_PLUGIN_HOOK__MAX];
};

/* Exported by the criu binary itself */
extern int criu_get_image_dir(void);

static int is_supported_input_chr(const char *path) {
    return (strncmp(path, "/dev/hidraw", 11) == 0) ||
           (strncmp(path, "/dev/input/", 11) == 0) ||
           (strncmp(path, "/dev/bus/usb/", 13) == 0) ||
           (strncmp(path, "/dev/snd/", 9) == 0) ||
           (strncmp(path, "/dev/video", 10) == 0) ||
           (strncmp(path, "/dev/media", 10) == 0) ||
           (strcmp(path, "/dev/uinput") == 0) ||
           (strcmp(path, "/dev/uhid") == 0) ||
           (strcmp(path, "/dev/rfkill") == 0);
}

static int sqr_dev_init(int stage) {
    (void)stage;
    return 0;
}

static void sqr_dev_exit(int stage, int ret) {
    (void)stage;
    (void)ret;
}

static int sqr_dump_file(int fd, int id) {
    struct stat st;
    if (fstat(fd, &st) != 0) {
        return -ENOTSUP;
    }
    if (!S_ISCHR(st.st_mode)) {
        return -ENOTSUP;
    }

    char proc_fd[64];
    char dev_path[PATH_MAX];
    snprintf(proc_fd, sizeof(proc_fd), "/proc/self/fd/%d", fd);
    ssize_t len = readlink(proc_fd, dev_path, sizeof(dev_path) - 1);
    if (len <= 0) {
        return -ENOTSUP;
    }
    dev_path[len] = '\0';

    if (!is_supported_input_chr(dev_path)) {
        return -ENOTSUP;
    }

    int flags = fcntl(fd, F_GETFL);
    if (flags < 0) {
        flags = O_RDWR | O_NONBLOCK;
    }

    int img_dir_fd = criu_get_image_dir();
    if (img_dir_fd < 0) {
        return -EIO;
    }

    char meta_name[64];
    snprintf(meta_name, sizeof(meta_name), "sqr-dev-%u.meta", (unsigned int)id);
    int mfd = openat(img_dir_fd, meta_name, O_CREAT | O_WRONLY | O_TRUNC, 0644);
    if (mfd < 0) {
        return -errno;
    }

    char buf[PATH_MAX + 32];
    int n = snprintf(buf, sizeof(buf), "%d\t%s\n", flags, dev_path);
    ssize_t written = (n > 0) ? write(mfd, buf, (size_t)n) : -1;
    close(mfd);
    if (written != n) {
        return -EIO;
    }
    return 0;
}

static int sqr_restore_file(int id) {
    int img_dir_fd = criu_get_image_dir();
    if (img_dir_fd < 0) {
        return -ENOTSUP;
    }

    char meta_name[64];
    snprintf(meta_name, sizeof(meta_name), "sqr-dev-%u.meta", (unsigned int)id);
    int mfd = openat(img_dir_fd, meta_name, O_RDONLY);
    if (mfd < 0) {
        return -ENOTSUP;
    }

    char buf[PATH_MAX + 32];
    ssize_t n = read(mfd, buf, sizeof(buf) - 1);
    close(mfd);
    if (n <= 0) {
        return -EIO;
    }
    buf[n] = '\0';

    char *tab = strchr(buf, '\t');
    if (!tab) {
        return -EINVAL;
    }
    *tab = '\0';
    int orig_flags = (int)strtol(buf, NULL, 10);
    char *dev_path = tab + 1;
    char *nl = strchr(dev_path, '\n');
    if (nl) {
        *nl = '\0';
    }

    int open_flags = (orig_flags & (O_ACCMODE | O_NONBLOCK));
    int rfd = open(dev_path, open_flags);
    if (rfd < 0) {
        rfd = open(dev_path, O_RDONLY | O_NONBLOCK);
    }
    if (rfd < 0) {
        rfd = open("/dev/null", O_RDWR);
    }
    if (rfd < 0) {
        return -errno;
    }
    return rfd;
}

__attribute__((visibility("default")))
struct sqr_cr_plugin_desc CR_PLUGIN_DESC = {
    .name = "sqr_dev_plugin",
    .init = sqr_dev_init,
    .exit = sqr_dev_exit,
    .version = CR_PLUGIN_DESC_VERSION,
    .max_hooks = CR_PLUGIN_HOOK__MAX,
    .hooks = {
        [CR_PLUGIN_HOOK__DUMP_FILE] = (void *)sqr_dump_file,
        [CR_PLUGIN_HOOK__RESTORE_FILE] = (void *)sqr_restore_file,
    },
};
