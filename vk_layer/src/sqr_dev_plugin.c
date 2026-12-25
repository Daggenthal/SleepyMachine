#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/vfs.h>
#include <unistd.h>

#ifndef DMA_BUF_MAGIC
#define DMA_BUF_MAGIC 0x444d4142L
#endif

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

struct dev_identity {
    char kind[16];    /* "hidraw", "event", or "" */
    char id_str[64];  /* HID_ID or bustype:vendor:product */
    char name[160];   /* HID_NAME or input device/name */
    char phys[160];   /* HID_PHYS or input device/phys */
};

static void sanitize_field(char *s) {
    for (; *s; ++s) {
        if (*s == '\t' || *s == '\n' || *s == '\r') {
            *s = ' ';
        }
    }
}

static int read_small_sysfs_file(const char *path, char *out, size_t out_sz) {
    if (out_sz == 0) return -1;
    out[0] = '\0';
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;
    ssize_t n = read(fd, out, out_sz - 1);
    close(fd);
    if (n <= 0) {
        out[0] = '\0';
        return -1;
    }
    out[n] = '\0';
    while (n > 0 && (out[n - 1] == '\n' || out[n - 1] == '\r')) {
        out[--n] = '\0';
    }
    sanitize_field(out);
    return 0;
}

static int query_hidraw_identity(const char *dev_name, struct dev_identity *ident) {
    memset(ident, 0, sizeof(*ident));
    snprintf(ident->kind, sizeof(ident->kind), "hidraw");

    char uevent_path[PATH_MAX];
    snprintf(uevent_path, sizeof(uevent_path), "/sys/class/hidraw/%s/device/uevent", dev_name);
    int fd = open(uevent_path, O_RDONLY);
    if (fd < 0) return -1;
    char buf[2048];
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) return -1;
    buf[n] = '\0';

    char *saveptr = NULL;
    for (char *line = strtok_r(buf, "\n", &saveptr); line; line = strtok_r(NULL, "\n", &saveptr)) {
        if (strncmp(line, "HID_ID=", 7) == 0) {
            snprintf(ident->id_str, sizeof(ident->id_str), "%s", line + 7);
            sanitize_field(ident->id_str);
        } else if (strncmp(line, "HID_NAME=", 9) == 0) {
            snprintf(ident->name, sizeof(ident->name), "%s", line + 9);
            sanitize_field(ident->name);
        } else if (strncmp(line, "HID_PHYS=", 9) == 0) {
            snprintf(ident->phys, sizeof(ident->phys), "%s", line + 9);
            sanitize_field(ident->phys);
        }
    }
    return (ident->id_str[0] != '\0' || ident->name[0] != '\0') ? 0 : -1;
}

static int query_evdev_identity(const char *dev_name, struct dev_identity *ident) {
    memset(ident, 0, sizeof(*ident));
    snprintf(ident->kind, sizeof(ident->kind), "event");

    char p[PATH_MAX];
    char bustype[16] = "", vendor[16] = "", product[16] = "";
    snprintf(p, sizeof(p), "/sys/class/input/%s/device/name", dev_name);
    read_small_sysfs_file(p, ident->name, sizeof(ident->name));
    snprintf(p, sizeof(p), "/sys/class/input/%s/device/phys", dev_name);
    read_small_sysfs_file(p, ident->phys, sizeof(ident->phys));
    snprintf(p, sizeof(p), "/sys/class/input/%s/device/id/bustype", dev_name);
    read_small_sysfs_file(p, bustype, sizeof(bustype));
    snprintf(p, sizeof(p), "/sys/class/input/%s/device/id/vendor", dev_name);
    read_small_sysfs_file(p, vendor, sizeof(vendor));
    snprintf(p, sizeof(p), "/sys/class/input/%s/device/id/product", dev_name);
    read_small_sysfs_file(p, product, sizeof(product));
    if (bustype[0] || vendor[0] || product[0]) {
        snprintf(ident->id_str, sizeof(ident->id_str), "%s:%s:%s", bustype, vendor, product);
    }
    return (ident->id_str[0] != '\0' || ident->name[0] != '\0') ? 0 : -1;
}

static int query_dev_identity_for_path(const char *dev_path, struct dev_identity *ident) {
    memset(ident, 0, sizeof(*ident));
    if (strncmp(dev_path, "/dev/hidraw", 11) == 0) {
        return query_hidraw_identity(dev_path + 5, ident);
    }
    if (strncmp(dev_path, "/dev/input/event", 16) == 0) {
        return query_evdev_identity(dev_path + 11, ident);
    }
    return -1;
}

static int score_identity_match(const struct dev_identity *want, const struct dev_identity *cand) {
    int id_match = (want->id_str[0] && cand->id_str[0] && strcmp(want->id_str, cand->id_str) == 0);
    int name_match = (want->name[0] && cand->name[0] && strcmp(want->name, cand->name) == 0);
    int phys_match = (want->phys[0] && cand->phys[0] && strcmp(want->phys, cand->phys) == 0);

    if (id_match && name_match && phys_match) return 4;
    if (id_match && name_match) return 3;
    if (id_match && phys_match) return 2;
    /* Virtual gamepads (e.g. Steam Input "Microsoft X-Box 360 pad") may lack phys */
    if (name_match && !want->id_str[0]) return 2;
    if (name_match && id_match == 0 && strncmp(want->name, "Microsoft X-Box", 15) == 0) return 1;
    return 0;
}

/* Resolve a hardware-matched device path across reboots when eventN / hidrawM numbers shift. */
static int resolve_dev_by_identity(
    const char *orig_path,
    const struct dev_identity *want,
    char *resolved_out,
    size_t resolved_sz
) {
    if (!want->kind[0] || (!want->id_str[0] && !want->name[0])) {
        snprintf(resolved_out, resolved_sz, "%s", orig_path);
        return 0;
    }

    /* Fast path: same-boot or identical enumeration order where orig_path still matches! */
    struct dev_identity cur;
    if (query_dev_identity_for_path(orig_path, &cur) == 0 && score_identity_match(want, &cur) >= 3) {
        snprintf(resolved_out, resolved_sz, "%s", orig_path);
        return 0;
    }

    int is_hidraw = (strcmp(want->kind, "hidraw") == 0);
    int is_evdev = (strcmp(want->kind, "event") == 0);
    if (!is_hidraw && !is_evdev) {
        snprintf(resolved_out, resolved_sz, "%s", orig_path);
        return 0;
    }

    const char *sys_dir = is_hidraw ? "/sys/class/hidraw" : "/sys/class/input";
    const char *prefix = is_hidraw ? "hidraw" : "event";
    size_t prefix_len = strlen(prefix);
    DIR *dp = opendir(sys_dir);
    if (!dp) {
        return -1;
    }

    int best_score = 0;
    char best_path[PATH_MAX] = "";
    struct dirent *de;
    while ((de = readdir(dp)) != NULL) {
        if (strncmp(de->d_name, prefix, prefix_len) != 0) {
            continue;
        }
        struct dev_identity cand;
        int ok = is_hidraw ? query_hidraw_identity(de->d_name, &cand)
                           : query_evdev_identity(de->d_name, &cand);
        if (ok != 0) {
            continue;
        }
        int sc = score_identity_match(want, &cand);
        if (sc > best_score) {
            best_score = sc;
            if (is_hidraw) {
                snprintf(best_path, sizeof(best_path), "/dev/%s", de->d_name);
            } else {
                snprintf(best_path, sizeof(best_path), "/dev/input/%s", de->d_name);
            }
            if (best_score >= 4) {
                break;
            }
        }
    }
    closedir(dp);

    if (best_score > 0 && best_path[0] != '\0') {
        snprintf(resolved_out, resolved_sz, "%s", best_path);
        return 0;
    }
    return -1;
}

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

static void strip_deleted_suffix(char *path) {
    if (!path) return;
    size_t len = strlen(path);
    const char *suffix = " (deleted)";
    const size_t suffix_len = 10;
    if (len > suffix_len && strcmp(path + len - suffix_len, suffix) == 0) {
        path[len - suffix_len] = '\0';
    }
}

static int is_supported_ephemeral_gpu_fd(int fd, const char *path) {
    struct statfs sfs;
    if (fstatfs(fd, &sfs) == 0 && (long)sfs.f_type == DMA_BUF_MAGIC) {
        return 1;
    }
    return (strncmp(path, "/dmabuf:", 8) == 0) ||
           (strcmp(path, "dmabuf") == 0) ||
           (strncmp(path, "anon_inode:dmabuf", 17) == 0) ||
           (strncmp(path, "anon_inode:[dmabuf", 18) == 0) ||
           (strncmp(path, "anon_inode:sync_file", 20) == 0) ||
           (strncmp(path, "anon_inode:[sync_file", 21) == 0);
}

static int sqr_dump_file(int fd, int id) {
    struct stat st;
    if (fstat(fd, &st) != 0) {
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
    /* Steam Input destroys & recreates its virtual Xbox 360 uinput node right when
       sentinel exits during suspend, causing /proc/self/fd/N to read as
       "/dev/input/eventN (deleted)". Strip the suffix before querying sysfs identity
       and writing sqr-dev-*.meta so restore reopens the live recreated evdev node
       instead of falling back to /dev/null! */
    strip_deleted_suffix(dev_path);

    int flags = fcntl(fd, F_GETFL);
    if (flags < 0) {
        flags = O_RDWR | O_NONBLOCK;
    }

    int is_dmabuf = is_supported_ephemeral_gpu_fd(fd, dev_path);
    if (!is_dmabuf) {
        if (!S_ISCHR(st.st_mode) || !is_supported_input_chr(dev_path)) {
            return -ENOTSUP;
        }
    }

    struct dev_identity ident;
    memset(&ident, 0, sizeof(ident));
    if (is_dmabuf) {
        /* Proton/DXVK shared resources (D3D11_RESOURCE_MISC_SHARED / vkGetMemoryFdKHR)
           pass an exported /dmabuf: fd into wineserver's Win32 handle table while the
           client's VkDeviceMemory is already evicted & restored by VK_LAYER_STEAM_QUICK_RESUME.
           Persist size + flags so restore supplies a sparse S_IFREG memfd placeholder. */
        snprintf(ident.kind, sizeof(ident.kind), "dmabuf");
        snprintf(ident.id_str, sizeof(ident.id_str), "%lld", (long long)st.st_size);
        snprintf(ident.name, sizeof(ident.name), "%s", dev_path);
        sanitize_field(ident.name);
        snprintf(dev_path, sizeof(dev_path), "__SQR_DMABUF__");
    } else {
        query_dev_identity_for_path(dev_path, &ident);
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

    char buf[PATH_MAX + 512];
    int n = snprintf(
        buf,
        sizeof(buf),
        "%d\t%s\t%s\t%s\t%s\t%s\n",
        flags,
        dev_path,
        ident.kind,
        ident.id_str,
        ident.name,
        ident.phys
    );
    ssize_t written = (n > 0) ? write(mfd, buf, (size_t)n) : -1;
    close(mfd);
    if (written != n) {
        return -EIO;
    }
    return 0;
}

static char *next_tab_field(char **cursor) {
    if (!cursor || !*cursor) return "";
    char *start = *cursor;
    char *tab = strchr(start, '\t');
    if (tab) {
        *tab = '\0';
        *cursor = tab + 1;
    } else {
        *cursor = NULL;
    }
    return start;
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

    char buf[PATH_MAX + 512];
    ssize_t n = read(mfd, buf, sizeof(buf) - 1);
    close(mfd);
    if (n <= 0) {
        return -EIO;
    }
    buf[n] = '\0';
    char *nl = strchr(buf, '\n');
    if (nl) {
        *nl = '\0';
    }

    char *cur = buf;
    char *flags_s = next_tab_field(&cur);
    char *dev_path = next_tab_field(&cur);
    if (!dev_path || !dev_path[0]) {
        return -EINVAL;
    }
    strip_deleted_suffix(dev_path);
    int orig_flags = (int)strtol(flags_s, NULL, 10);

    struct dev_identity want;
    memset(&want, 0, sizeof(want));
    if (cur) {
        snprintf(want.kind, sizeof(want.kind), "%s", next_tab_field(&cur));
        snprintf(want.id_str, sizeof(want.id_str), "%s", next_tab_field(&cur));
        snprintf(want.name, sizeof(want.name), "%s", next_tab_field(&cur));
        snprintf(want.phys, sizeof(want.phys), "%s", next_tab_field(&cur));
    }

    int rfd = -1;
    if (strcmp(dev_path, "__SQR_DMABUF__") == 0 || strcmp(want.kind, "dmabuf") == 0) {
        rfd = memfd_create("sqr-dmabuf", 0);
        if (rfd >= 0) {
            long long orig_sz = want.id_str[0] ? strtoll(want.id_str, NULL, 10) : 0;
            if (orig_sz > 0 && orig_sz <= (1LL << 30)) {
                (void)ftruncate(rfd, (off_t)orig_sz);
            }
            if (orig_flags & O_NONBLOCK) {
                int cur_fl = fcntl(rfd, F_GETFL);
                if (cur_fl >= 0) {
                    (void)fcntl(rfd, F_SETFL, cur_fl | O_NONBLOCK);
                }
            }
            return rfd;
        }
        rfd = open("/dev/null", O_RDWR);
        return (rfd < 0) ? -errno : rfd;
    }

    char resolved_path[PATH_MAX] = "";
    int open_flags = (orig_flags & (O_ACCMODE | O_NONBLOCK));
    if (resolve_dev_by_identity(dev_path, &want, resolved_path, sizeof(resolved_path)) == 0 &&
        resolved_path[0] != '\0') {
        rfd = open(resolved_path, open_flags);
        if (rfd < 0) {
            rfd = open(resolved_path, O_RDONLY | O_NONBLOCK);
        }
    }
    if (rfd < 0) {
        /* If a previous-boot device no longer exists (e.g. disconnected virtual gamepad),
           fall back cleanly to /dev/null rather than binding an unrelated device node! */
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
