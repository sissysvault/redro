#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/loop.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc != 2) {
        fprintf(stderr, "usage: redroid-loop-direct-io LOOP_DEVICE\n");
        return 2;
    }

    int fd = open(argv[1], O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        fprintf(stderr, "redroid-loop-direct-io: open %s: %s\n", argv[1],
                strerror(errno));
        return 1;
    }

    if (ioctl(fd, LOOP_SET_DIRECT_IO, 1UL) != 0) {
        fprintf(stderr, "redroid-loop-direct-io: enable direct I/O on %s: %s\n",
                argv[1], strerror(errno));
        close(fd);
        return 1;
    }

    close(fd);
    return 0;
}
