#ifndef EPD_BOARD_H
#define EPD_BOARD_H

#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

#define FB "/dev/graphics/fb0"
#define SYSFB "/sys/class/graphics/fb0/"
#define API_VERSION 0x80044f80u
#define SCREEN_UPDATE 0x40044f82u
#define POLL_ACTIVE 0x4f84u
#define GET_FIXPAR 0x80084f85u
#define GET_HWSTATE 0x80044f88u
#define GET_STATS 0x80444f89u
#define GET_BUFFADDRS 0x80fc4f94u
#define TEMPERATURE 0x80044f95u
#define CHECK_READY 0x80044f9bu
#define SET_AREA 0x40205280u
#define GET_AREA 0xc0205281u
#define RESET_AREA 0xc0045282u
#define VAR_SCREENINFO 0x4600u
#define FIX_SCREENINFO 0x4602u

enum { W = 600, H = 800, PANEL_ROTATION = 270, GC = 0, GU = 1, DU = 2, A2 = 3, GL = 4 };
enum { STAT_WORDS = 17, SLOTS = 8, PIXELS = W * H };

struct area { uint32_t x0, y0, x1, y1, mode, threshold; };
struct effect { int index, flags; struct area box; };
struct buffer { uint32_t phys, aligned, lines, virt, size; };
struct shared { uint32_t virt, phys, size; };
struct buffers {
    struct buffer bfb, blits;
    struct { struct buffer header, data; } frame[4];
    struct shared rd, wr, stats, gpmc;
    uint32_t shared_size;
};

static long long mono_us(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) return -1;
    return (long long)ts.tv_sec * 1000000 + ts.tv_nsec / 1000;
}

static int irq_count(int fd, unsigned long long *value) {
    char line[4096];
    if (lseek(fd, 0, SEEK_SET) < 0) return -1;
    int n = read(fd, line, sizeof(line)-1);
    if (n < 1) return -1;
    line[n] = 0;
    char *p = strstr(line, "\nintr ");
    if (!p) { errno = EIO; return -1; }
    p += 6;
    /* Skip the aggregate and IRQs 0 through 24. */
    for (int i = -1; i <= 25; ++i) {
        char *end;
        *value = strtoull(p, &end, 10);
        if (p == end) { errno = EIO; return -1; }
        p = end;
    }
    return 0;
}

static int idle(int fb) {
    if (!ioctl(fb, POLL_ACTIVE, 0)) return 1;
    return errno == EAGAIN ? 0 : -1;
}

static int sys_zero(const char *path) {
    char b[16];
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;
    int n = read(fd, b, sizeof(b) - 1);
    close(fd);
    if (n < 1) return -1;
    b[n] = 0;
    return b[0] == '0' && (b[1] == '\n' || b[1] == 0) ? 0 : -1;
}

static int power_lock(const char *name, const char *value) {
    int fd = open(name, O_WRONLY);
    if (fd < 0) return -1;
    int ok = write(fd, value, strlen(value)) == (ssize_t)strlen(value);
    close(fd);
    return ok ? 0 : -1;
}

static int geometry(int fb, int *active) {
    uint32_t var[64] = {0}, fix[32] = {0};
    if (ioctl(fb, VAR_SCREENINFO, var) || ioctl(fb, FIX_SCREENINFO, fix)) return -1;
    if (var[0] != W || var[1] != H || var[2] != W || var[3] != 2*H || var[4] ||
        (var[5] != 0 && var[5] != H) || var[6] != 16 || var[7] ||
        var[8] != 11 || var[9] != 5 || var[11] != 5 || var[12] != 6 ||
        var[14] != 0 || var[15] != 5 || var[34] || fix[11] != 2*W ||
        fix[5] < 2*PIXELS*sizeof(uint16_t)) { errno = EINVAL; return -1; }
    *active = var[5];
    return 0;
}

#endif
