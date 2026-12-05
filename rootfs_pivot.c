#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

static void fail(const char *operation, const char *path) {
    fprintf(stderr, "redroid-rootfs-pivot: %s %s: %s\n", operation, path,
            strerror(errno));
    _exit(125);
}

static void clone_mount(const char *source, const char *destination,
                        unsigned long flags) {
    if (mount(source, destination, NULL, flags, NULL) != 0) {
        fail("bind mount", source);
    }
}

static void clone_optional_file_mount(const char *source, const char *destination) {
    struct stat st;
    if (stat(source, &st) != 0) {
        if (errno == ENOENT) return;
        fail("stat", source);
    }
    if (stat(destination, &st) != 0) {
        if (errno != ENOENT) fail("stat", destination);
        int fd = open(destination, O_CREAT | O_WRONLY | O_CLOEXEC, 0644);
        if (fd < 0) fail("create", destination);
        close(fd);
    }
    clone_mount(source, destination, MS_BIND);
}

int main(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "usage: redroid-rootfs-pivot NEW_ROOT COMMAND [ARG ...]\n");
        return 2;
    }

    const char *new_root = argv[1];
    char destination[PATH_MAX];
    struct stat st;
    if (stat(new_root, &st) != 0 || !S_ISDIR(st.st_mode)) {
        errno = ENOTDIR;
        fail("check root", new_root);
    }

    // All mounts are private to this container before relocating them.
    if (mount(NULL, "/", NULL, MS_REC | MS_PRIVATE, NULL) != 0) {
        fail("make mounts private", "/");
    }

    // Clone Docker's runtime mounts and the persistent Android data volume into
    // the ext4 root. Keeping the original mounts in the old root until pivot
    // completes avoids changing the mount objects init inherited from runc.
    const char *tree_mounts[] = {"/dev", "/proc", "/sys", "/data"};
    for (size_t i = 0; i < sizeof(tree_mounts) / sizeof(tree_mounts[0]); ++i) {
        if (snprintf(destination, sizeof(destination), "%s%s", new_root,
                     tree_mounts[i]) >= (int)sizeof(destination)) {
            errno = ENAMETOOLONG;
            fail("build destination", new_root);
        }
        clone_mount(tree_mounts[i], destination, MS_BIND | MS_REC);
    }

    // Keep Docker's resolver mount so guest networking continues to resolve
    // names. The host-generated hosts/hostname files stay with the old root.
    if (snprintf(destination, sizeof(destination), "%s/etc/resolv.conf", new_root)
        >= (int)sizeof(destination)) {
        errno = ENAMETOOLONG;
        fail("build destination", new_root);
    }
    clone_optional_file_mount("/etc/resolv.conf", destination);

    if (snprintf(destination, sizeof(destination), "%s/.redroid-oldroot", new_root)
        >= (int)sizeof(destination)) {
        errno = ENAMETOOLONG;
        fail("build old root", new_root);
    }
    if (syscall(SYS_pivot_root, new_root, destination) != 0) {
        fail("pivot_root", new_root);
    }
    if (chdir("/") != 0) fail("chdir", "/");
    if (umount2("/.redroid-oldroot", MNT_DETACH) != 0) {
        fail("detach old root", "/.redroid-oldroot");
    }

    execv(argv[2], &argv[2]);
    fail("exec", argv[2]);
    return 125;
}
