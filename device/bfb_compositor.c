/* Keep the stock daemon registered while publishing one drawing descriptor. */
#include <dirent.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include "epd_board.h"

#define WORKDIR "/data/local/tmp/nook-run012"
#define OPTICS_DIR "/data/local/tmp/nook-run013"
#define DAEMON "/system/bin/omap-edpd.elf"
#define AREA_UPDATE 0xc0184f83u
#define BFB_GET_ADDRS 0x80144f8bu
#define BFB_UPDATE 0xc0104f8cu
#define BRIDGE_ATTACH 0x07u
#define BRIDGE_FLUSH 0x15u
#define DSP_SOK 0x8000
#define DSP_SALREADYATTACHED 0x8001
#define FIXTURE_MAGIC 0x32424642u

enum {
    POLL_US = 1000, QUIET_US = 160000, LIMIT_US = 4500000,
    WATCHES = 32, MAX_FRAMES = 64, MAX_BLITS = 8, BLIT_SLOTS = 16,
    BQWI = 20, SEQUENCE = 21, BQRI = 7, DSP_TEMP = 18
};
enum { CHECKER, READER, OVERLAY, PAGE_PAIRS };
enum { DU_GU, A2_GU, MULTI4, SUBWORD, NAIVE, FUNNEL, GROUPS };

struct box { uint32_t x0, y0, x1, y1; };
struct watches { uint32_t count, pixel[WATCHES]; };
struct blit { struct box box; uint32_t sequence, sleep, reserved[2]; };
struct queue { uint32_t bqwi, bqri, sequence, sfwi, sfri; };
struct reqq { uint32_t read, write; };
struct event { long long us; unsigned inc; };
struct frame { unsigned last; unsigned char data[WATCHES]; };
struct trace {
    struct queue before, after;
    struct reqq rq_before, rq_after;
    struct blit blits[MAX_BLITS];
    struct frame frames[MAX_FRAMES];
    struct event events[MAX_FRAMES];
    unsigned char bfb[WATCHES];
    uint32_t stats[2][STAT_WORDS];
    unsigned irq, n_blits, n_frames, n_events, lost, counts[5], wake_requests, stock_requests;
    unsigned long long irq_before, irq_after;
    int temp[2], dsp_temp[2];
    long long t0, complete, ioctl_us, max_gap;
};
struct group { const char *name; int pages, fast, trials, steps; };
struct update_plan {
    const struct box *box, *forced_box;
    int forced, hold, test_signal;
    long long deadline;
};

static const struct group groups[GROUPS] = {
    {"BFB_DU_GU", CHECKER, DU, 20, 1},
    {"BFB_A2_GU", CHECKER, A2, 20, 1},
    {"BFB_MULTI4", READER, DU, 20, 1},
    {"BFB_SUBWORD_OVERLAY", OVERLAY, A2, 20, 1},
    {"NAIVE_GRAY8_A2_DU", 0, A2, 10, 2},
    {"FUNNEL_GRAY8_DU_A2_A2", 0, A2, 10, 3},
};
static const struct box ptm_box = {180, 272, 259, 319};
static const struct watches ptm_points = {2, {296*W+196, 296*W+244}};
static const struct watches no_points;
static const struct box full_box = {0, 0, W-1, H-1};

static volatile sig_atomic_t interrupted;
static const char *stage = "open";
static int fb = -1, irq_fd = -1, kmem = -1, bridge = -1;
static int yoffset, wake_lock_held, backup_saved, effects_paused;
static uint32_t processor, par, start_time;
static pid_t daemon_pid;
static struct buffers bufs;
static struct effect baseline[SLOTS];
static unsigned baseline_mask, flushes;
static uint16_t original[PIXELS], inactive[PIXELS], expected[PIXELS];
static uint16_t *page, *other;
static uint8_t shadow_gray[PIXELS], ptm[PIXELS];
static uint8_t level_page[PAGE_PAIRS][2][PIXELS];
static struct watches watch[4][2];
static volatile uint8_t *bfb;
static volatile const uint8_t *frame_data[4];
static volatile const uint32_t *rd, *wr;
static volatile const struct blit *blit_ring;

static int fail(int error) { errno = error; return -1; }
static void stop(int sig) { interrupted = sig; }

static int optics_abort(void) {
    if (interrupted) return fail(EINTR);
    if (!access("active/quit", F_OK)) return fail(ECANCELED);
    return errno == ENOENT ? 0 : -1;
}

static int wait_until(long long deadline) {
    for (;;) {
        if (optics_abort()) return -1;
        long long now = mono_us();
        if (now < 0) return -1;
        if (now >= deadline) return 0;
        long long remaining = deadline - now;
        usleep((useconds_t)(remaining < 100000 ? remaining : 100000));
    }
}

static void dsb(void) {
    __asm__ volatile("dsb sy" ::: "memory");
}

static int read_text(const char *path, char *out, size_t length) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;
    ssize_t n = read(fd, out, length-1);
    close(fd);
    if (n <= 0) return fail(EIO);
    out[n] = 0;
    return 0;
}

static int kernel_read(uint32_t addr, void *out, size_t size) {
    if (addr < 0xc0000000u || (addr & 3)) return fail(EINVAL);
    if (lseek64(kmem, addr, SEEK_SET) < 0) return -1;
    return read(kmem, out, size) == (ssize_t)size ? 0 : fail(EIO);
}

/* Offsets in the 1.1.2 #3 kernel. Confirm the symbols and the BFB pointer. */
static int open_reqq(void) {
    uint32_t info, phys, flush_entry;
    char line[256];
    unsigned verified = 0;
    FILE *symbols = fopen("/proc/kallsyms", "r");
    if (!symbols) return -1;
    while (verified != 7 && fgets(line, sizeof(line), symbols)) {
        unsigned addr;
        char name[128];
        if (sscanf(line, "%x %*c %127s", &addr, name) != 2) continue;
        if (addr == 0xc01717b0 && !strcmp(name, "omap3epfb_ioctl")) verified |= 1;
        if (addr == 0xc0172068 && !strcmp(name, "omap3epfb_reqq_pop_front_sync")) verified |= 2;
        if (addr == 0xc03dd14c && !strcmp(name, "registered_fb")) verified |= 4;
    }
    fclose(symbols);
    if (verified != 7) return fail(ENOTSUP);
    kmem = open("/dev/kmem", O_RDONLY);
    if (kmem < 0) return -1;
    if (kernel_read(0xc03dd14c, &info, sizeof(info)) ||
        kernel_read(info + 0x270, &par, sizeof(par)) ||
        kernel_read(par + 0x34, &phys, sizeof(phys)) ||
        kernel_read(0xc03ad388, &flush_entry, sizeof(flush_entry))) return -1;
    return phys == bufs.bfb.phys && flush_entry == 0xc0036c94u ? 0 : fail(ENOTSUP);
}

static int daemon_stat(pid_t pid, uint32_t *started) {
    char path[64], text[512], *field;
    snprintf(path, sizeof(path), "/proc/%d/stat", pid);
    if (read_text(path, text, sizeof(text))) return -1;
    field = strrchr(text, ')');
    if (!field || field[1] != ' ' || field[2] != 'S') return fail(EBUSY);
    for (int i = 3; i <= 22; ++i) {
        field = strchr(field+1, ' ');
        if (!field) return fail(EIO);
    }
    *started = strtoul(field+1, NULL, 10);
    return 0;
}

static int find_daemon(void) {
    DIR *dir = opendir("/proc");
    if (!dir) return -1;
    struct dirent *entry;
    while ((entry = readdir(dir)) != NULL) {
        char *end, path[64], exe[64];
        long pid = strtol(entry->d_name, &end, 10);
        if (*end || pid < 2 || pid > INT_MAX) continue;
        snprintf(path, sizeof(path), "/proc/%ld/exe", pid);
        ssize_t n = readlink(path, exe, sizeof(exe)-1);
        if (n < 0) continue;
        exe[n] = 0;
        if (strcmp(exe, DAEMON)) continue;
        if (daemon_pid) { closedir(dir); return fail(EBUSY); }
        daemon_pid = (pid_t)pid;
    }
    closedir(dir);
    return daemon_pid ? daemon_stat(daemon_pid, &start_time) : fail(ESRCH);
}

static int sleeping_writer(struct reqq *rq) {
    char path[64], wchan[64];
    uint32_t started, state;
    int ready;
    if (kernel_read(par + 0x18, &state, sizeof(state)) ||
        kernel_read(par + 0x184, rq, sizeof(*rq)) ||
        ioctl(fb, CHECK_READY, &ready) || daemon_stat(daemon_pid, &started)) return -1;
    snprintf(path, sizeof(path), "/proc/%d/wchan", daemon_pid);
    if (read_text(path, wchan, sizeof(wchan))) return -1;
    wchan[strcspn(wchan, "\r\n")] = 0;
    if ((state & 0xff) != 1 || ready != 1 || start_time != started ||
        rq->read != rq->write || strcmp(wchan, "omap3epfb_reqq_pop_front_sync"))
        return fail(EBUSY);
    return 0;
}

static int inspect_bfb(void) {
    char path[64], line[256], perms[8], region[64] = "";
    unsigned from, to, offset;
    uint32_t high;
    int mapped = 0, in_ram = 0;
    uint32_t phys = bufs.bfb.phys;
    if (kernel_read(0xc03d9d34, &high, sizeof(high))) return -1;
    FILE *file = fopen("/proc/iomem", "r");
    if (!file) return -1;
    while (fgets(line, sizeof(line), file)) {
        if (sscanf(line, "%x-%x : %63[^\r\n]", &from, &to, region) != 3) continue;
        if (from > phys || to < phys + PIXELS - 1) continue;
        if (!strcmp(region, "System RAM")) in_ram = 1;
        else { in_ram = 0; break; }
    }
    fclose(file);
    snprintf(path, sizeof(path), "/proc/%d/maps", daemon_pid);
    file = fopen(path, "r");
    if (!file) return -1;
    while (fgets(line, sizeof(line), file)) {
        if (sscanf(line, "%x-%x %7s %x", &from, &to, perms, &offset) == 4 &&
            offset == phys && to > from && to - from >= PIXELS &&
            !strcmp(perms, "rwxs") && strstr(line, "/dev/mem")) {
            mapped = 1;
            break;
        }
    }
    fclose(file);
    printf("{\"type\":\"bfb_mapping\",\"phys\":%u,\"bytes\":%u,\"system_ram\":%d,"
           "\"stock_dev_mem\":%d,\"below_high_memory\":%d,\"v7_flush_all\":1}\n",
           phys, bufs.bfb.size, in_ram, mapped, high >= 0xc0000000u && phys < high - 0x40000000u);
    return in_ram && mapped ? 0 : fail(ENOTSUP);
}

static void *view(int mem, uint32_t phys, uint32_t size, int protection) {
    if (!phys || (phys & 4095u)) { errno = EINVAL; return MAP_FAILED; }
    return mmap(NULL, size, protection, MAP_SHARED, mem, (off_t)phys);
}

static int open_buffers(int modify) {
    struct buffer single;
    if (sizeof(bufs) != 252 || sizeof(struct blit) != 32 ||
        ioctl(fb, GET_BUFFADDRS, &bufs) || ioctl(fb, BFB_GET_ADDRS, &single)) return -1;
    if (memcmp(&single, &bufs.bfb, sizeof(single)) || bufs.bfb.size < PIXELS ||
        bufs.blits.size < BLIT_SLOTS*sizeof(struct blit) || bufs.shared_size != 128)
        return fail(ENOTSUP);

    stage = "reqq";
    if (open_reqq() || find_daemon()) return -1;
    stage = "bfb_mapping";
    if (inspect_bfb()) return -1;
    int mem = open("/dev/mem", O_RDONLY | O_SYNC);
    if (mem < 0) return -1;
    rd = view(mem, bufs.rd.phys, 128, PROT_READ);
    wr = view(mem, bufs.wr.phys, 128, PROT_READ);
    blit_ring = view(mem, bufs.blits.phys, BLIT_SLOTS*sizeof(struct blit), PROT_READ);
    int ok = rd != MAP_FAILED && wr != MAP_FAILED && blit_ring != MAP_FAILED;
    for (int i = 0; ok && i < 4; ++i) {
        if (bufs.frame[i].data.size < PIXELS/4) { errno = EINVAL; ok = 0; break; }
        frame_data[i] = view(mem, bufs.frame[i].data.phys, PIXELS/4, PROT_READ);
        ok = frame_data[i] != MAP_FAILED;
    }
    close(mem);
    if (!ok) return -1;
    mem = open("/dev/mem", (modify ? O_RDWR : O_RDONLY) | O_SYNC);
    if (mem < 0) return -1;
    bfb = view(mem, single.phys, PIXELS, PROT_READ | (modify ? PROT_WRITE : 0));
    close(mem);
    return bfb == MAP_FAILED ? -1 : 0;
}

static int flush_bfb(void) {
    uint32_t arg[6] = {processor, (uintptr_t)bfb, PIXELS, 3, 0, 0};
    dsb();
    int ret = ioctl(bridge, BRIDGE_FLUSH, arg);
    if (ret != DSP_SOK) return ret < 0 ? -1 : fail(EIO);
    dsb();
    ++flushes;
    return 0;
}

static int open_bridge(void) {
    bridge = open("/dev/DspBridge", O_RDWR);
    if (bridge < 0) return -1;
    uint32_t arg[6] = {0, 0, (uintptr_t)&processor, 0, 0, 0};
    int ret = ioctl(bridge, BRIDGE_ATTACH, arg);
    printf("{\"type\":\"bridge_attach\",\"status\":%d,\"handle\":%d}\n", ret, processor != 0);
    if ((ret != DSP_SOK && ret != DSP_SALREADYATTACHED) || !processor)
        return ret < 0 ? -1 : fail(EIO);
    return 0;
}

static struct queue queue_snapshot(void) {
    struct queue q = {rd[BQWI], wr[BQRI], rd[SEQUENCE], wr[0], rd[0]};
    return q;
}

static int rings_empty(struct queue q) {
    return q.bqwi < 32 && q.sfwi < 8 && q.bqwi == q.bqri && q.sfwi == q.sfri;
}

static int quiet(int honor_signal, unsigned *irq) {
    unsigned long long first, prev, count;
    long long start = mono_us(), since = start;
    if (start < 0 || irq_count(irq_fd, &first)) return -1;
    prev = first;
    for (;;) {
        if (honor_signal && interrupted) return fail(EINTR);
        int state = idle(fb);
        if (state < 0 || irq_count(irq_fd, &count) || count < prev) return -1;
        long long now = mono_us();
        if (!state || count != prev || !rings_empty(queue_snapshot())) since = now;
        if (now - since >= QUIET_US) { *irq = (unsigned)(count - first); return 0; }
        if (now - start >= LIMIT_US) return fail(ETIMEDOUT);
        prev = count;
        usleep(POLL_US);
    }
}

static int effect_slot(int slot, struct effect *effect) {
    memset(effect, 0, sizeof(*effect));
    effect->index = slot;
    return ioctl(fb, GET_AREA, effect);
}

static int check_effects(int restore) {
    for (int i = 0; i < SLOTS; ++i) {
        struct effect effect;
        if (effect_slot(i, &effect)) return -1;
        if (restore ? memcmp(&effect, &baseline[i], sizeof(effect)) : effect.flags)
            return fail(EBUSY);
    }
    return 0;
}

static int framebuffer_state(void) {
    int active, hw, fixed[2];
    if (geometry(fb, &active) || ioctl(fb, GET_FIXPAR, fixed) ||
        ioctl(fb, GET_HWSTATE, &hw)) return -1;
    if (active != yoffset || hw || fixed[0] != PANEL_ROTATION || fixed[1] ||
        sys_zero(SYSFB "pgflip_refresh") || sys_zero(SYSFB "rotate") ||
        sys_zero(SYSFB "epd_disable")) return fail(EBUSY);
    return 0;
}

static int writer_guard(struct reqq *rq) {
    if (interrupted) return fail(EINTR);
    if (framebuffer_state() || check_effects(0) || idle(fb) != 1 ||
        memcmp(page, expected, sizeof(expected)) || memcmp(other, inactive, sizeof(inactive)) ||
        !rings_empty(queue_snapshot())) return fail(EBUSY);
    return sleeping_writer(rq);
}

static unsigned native_pixel(unsigned pixel) {
    return pixel % W * H + H - 1 - pixel / W;
}

static struct box native_box(const struct box *box) {
    return (struct box){H-1-box->y1, box->x0, H-1-box->y0, box->x1};
}

static int capture_frames(struct trace *t, const struct watches *points, unsigned *cursor) {
    unsigned consumed = rd[0], produced = wr[0];
    if (produced > 7 || consumed > 7) return fail(EIO);
    dsb();
    while (*cursor != produced) {
        if (t->n_frames == MAX_FRAMES) return fail(EOVERFLOW);
        struct frame *f = &t->frames[t->n_frames++];
        unsigned slot = *cursor & 3;
        f->last = wr[1+slot];
        for (unsigned i = 0; i < points->count; ++i)
            f->data[i] = frame_data[slot][native_pixel(points->pixel[i])/4];
        dsb();
        unsigned new_r = rd[0], new_w = wr[0];
        if (((*cursor - consumed) & 7) >= ((produced - consumed) & 7) ||
            ((*cursor - new_r) & 7) >= ((new_w - new_r) & 7)) ++t->lost;
        *cursor = (*cursor + 1) & 7;
    }
    return 0;
}

static int capture_blits(struct trace *t, unsigned *cursor) {
    unsigned produced = rd[BQWI];
    if (produced > 31) return fail(EIO);
    dsb();
    while (*cursor != produced) {
        if (t->n_blits == MAX_BLITS) return fail(EOVERFLOW);
        t->blits[t->n_blits++] = blit_ring[*cursor & (BLIT_SLOTS-1)];
        *cursor = (*cursor + 1) & 31;
    }
    return 0;
}

static int begin_trace(struct trace *t, unsigned long long *irq) {
    memset(t, 0, sizeof(*t));
    t->dsp_temp[0] = t->dsp_temp[1] = rd[DSP_TEMP];
    t->before = queue_snapshot();
    if (!rings_empty(t->before)) return fail(EBUSY);
    return ioctl(fb, GET_STATS, t->stats[0]) || ioctl(fb, TEMPERATURE, &t->temp[0]) ||
           irq_count(irq_fd, irq) ? -1 : 0;
}

static int finish_trace(struct trace *t, const struct watches *points, unsigned long long first,
                        int honor_signal) {
    unsigned sf = t->before.sfwi, blit = t->before.bqwi;
    unsigned long long prev = first, current;
    long long previous_poll = 0, quiet_since = 0;
    for (;;) {
        if (honor_signal && interrupted) return fail(EINTR);
        if (capture_frames(t, points, &sf) || capture_blits(t, &blit) ||
            irq_count(irq_fd, &current)) return -1;
        long long now = mono_us() - t->t0;
        if (now < 0 || now >= LIMIT_US) return fail(ETIMEDOUT);
        long long gap = now - previous_poll;
        if (gap > t->max_gap) t->max_gap = gap;
        previous_poll = now;
        if (current != prev) {
            if (t->n_events == MAX_FRAMES || current < prev) return fail(EOVERFLOW);
            t->events[t->n_events++] = (struct event){now, (unsigned)(current-prev)};
            quiet_since = now;
            prev = current;
        }
        int temp = rd[DSP_TEMP];
        if (temp < t->dsp_temp[0]) t->dsp_temp[0] = temp;
        if (temp > t->dsp_temp[1]) t->dsp_temp[1] = temp;
        int state = idle(fb);
        if (state < 0) return -1;
        t->after = queue_snapshot();
        if (!state || !rings_empty(t->after) || sf != t->after.sfwi || blit != t->after.bqwi)
            quiet_since = now;
        if (current > first && now - quiet_since >= QUIET_US) break;
        usleep(POLL_US);
    }
    t->irq = (unsigned)(current-first);
    t->irq_before = first;
    t->irq_after = current;
    if (ioctl(fb, GET_STATS, t->stats[1]) || ioctl(fb, TEMPERATURE, &t->temp[1])) return -1;
    t->complete = mono_us();
    return t->complete < 0 ? -1 : 0;
}

static int checked_blit(const struct trace *t, const struct box *native) {
    unsigned draws = 0;
    if (!t->n_blits || ((t->before.bqwi + t->n_blits) & 31) != t->after.bqri ||
        t->after.sequence != t->before.sequence + 16*t->n_blits ||
        t->stats[1][8] - t->stats[0][8] != 1 || !rings_empty(t->after))
        return fail(EIO);
    for (unsigned i = 0; i < t->n_blits; ++i) {
        const struct blit *b = &t->blits[i];
        if (b->sequence != t->before.sequence + 16*(i+1)) return fail(EIO);
        if (!b->sleep) {
            if (memcmp(&b->box, native, sizeof(*native))) return fail(EIO);
            ++draws;
        } else if (b->sleep != 1 || b->box.x0 || b->box.y0 || b->box.x1 || b->box.y1) {
            return fail(EIO);
        }
    }
    return draws == 1 ? 0 : fail(EIO);
}

static int checked_wake_requests(struct trace *t) {
    if (sleeping_writer(&t->rq_after)) return -1;
    t->wake_requests = t->rq_after.read - t->rq_before.read;
    if (t->wake_requests > 1) return fail(EBUSY);
    if (t->wake_requests) {
        struct area a;
        uint32_t addr = par + 0x18c + (t->rq_before.read & 31)*sizeof(a);
        if (kernel_read(addr, &a, sizeof(a)) || a.mode != 0x20000000u) return fail(EBUSY);
    }
    return 0;
}

static uint16_t gray_rgb(unsigned level) {
    unsigned gray = 17*level;
    return (uint16_t)(((gray >> 3) << 11) | ((gray >> 2) << 5) | (gray >> 3));
}

static int stock_refresh(const uint8_t *levels, const struct box *box, unsigned mode,
                         const struct watches *points, struct trace *t, int honor_signal,
                         long long deadline) {
    unsigned long long first;
    struct reqq rq;
    if (levels) {
        for (unsigned i = 0; i < PIXELS; ++i) expected[i] = gray_rgb(levels[i]);
    } else {
        memcpy(expected, original, sizeof(expected));
    }
    if ((deadline && wait_until(deadline)) || framebuffer_state() || check_effects(0) ||
        sleeping_writer(&rq) || begin_trace(t, &first)) return -1;
    if (honor_signal && interrupted) return fail(EINTR);
    t->rq_before = rq;
    struct area area = {box->x0, box->y0, box->x1, box->y1, mode, 0};
    memcpy(page, expected, sizeof(expected));
    dsb();
    t->t0 = mono_us();
    if (t->t0 < 0 || (mode == GC ? ioctl(fb, SCREEN_UPDATE, (unsigned long)GC) :
                                    ioctl(fb, AREA_UPDATE, &area))) return -1;
    t->ioctl_us = mono_us() - t->t0;
    if (finish_trace(t, points, first, honor_signal)) return -1;
    struct box native = native_box(box);
    if (t->irq != 39 || checked_blit(t, &native) || sleeping_writer(&t->rq_after)) return fail(EIO);
    t->stock_requests = t->rq_after.read - t->rq_before.read;
    t->counts[mode] = (box->x1-box->x0+1)*(box->y1-box->y0+1);
    /* The stock writer uses a cached BFB mapping. */
    if (flush_bfb()) return -1;
    for (unsigned i = 0; i < points->count; ++i) t->bfb[i] = bfb[native_pixel(points->pixel[i])];
    if (mode == GU) {
        memcpy(shadow_gray, levels, sizeof(shadow_gray));
        return 0;
    }
    for (unsigned x = 0; x < W; ++x)
        for (unsigned y = 0; y < H; ++y) {
            unsigned i = y*W+x;
            uint8_t pixel = bfb[native_pixel(i)];
            if (pixel > 15 || (levels && pixel != levels[i])) return fail(EIO);
            shadow_gray[i] = pixel;
        }
    return 0;
}

static int sync_gc(const uint8_t *levels, int honor_signal, unsigned *irq) {
    struct trace t;
    if (stock_refresh(levels, &full_box, GC, &no_points, &t, honor_signal, 0)) return -1;
    *irq = t.irq;
    return 0;
}

static struct box tight_box(const uint8_t *levels) {
    struct box box = {W, H, 0, 0};
    for (unsigned y = 0; y < H; ++y)
        for (unsigned x = 0; x < W; ++x) {
            unsigned i = y*W+x;
            if (levels[i] == shadow_gray[i]) continue;
            if (x < box.x0) box.x0 = x;
            if (x > box.x1) box.x1 = x;
            if (y < box.y0) box.y0 = y;
            if (y > box.y1) box.y1 = y;
        }
    return box;
}

static unsigned waveform(unsigned old, unsigned next, unsigned fast) {
    if (old == next || (next > 0 && next < 15)) return GU;
    return old > 0 && old < 15 ? DU : fast;
}

static int compose(const uint8_t *levels, const struct box *box, unsigned fast,
                   const struct update_plan *plan,
                   unsigned counts[5]) {
    const struct box *force = plan->forced_box;
    for (unsigned x = box->x0; x <= box->x1; ++x) {
        if (interrupted) return fail(EINTR);
        for (int y = box->y1; y >= (int)box->y0; --y) {
            unsigned i = y*W+x;
            unsigned old = shadow_gray[i], next = levels[i];
            unsigned mode;
            if (plan->forced >= 0 && (!force ||
                (x >= force->x0 && x <= force->x1 && y >= (int)force->y0 && y <= (int)force->y1)))
                mode = plan->forced;
            else if (plan->hold >= 0 && old == next) mode = plan->hold;
            else mode = waveform(old, next, fast);
            bfb[native_pixel(i)] = (uint8_t)((mode << 4) | next);
            ++counts[mode];
        }
    }
    return 0;
}

static void print_queue(const struct queue *q) {
    printf("[%u,%u,%u,%u,%u]", q->bqwi, q->bqri, q->sequence, q->sfwi, q->sfri);
}

static void report(const struct group *group, int trial, int step, const struct box *box,
                   const struct trace *t, const struct watches *points) {
    printf("{\"type\":\"sample\",\"group\":\"%s\",\"trial\":%d,\"step\":%d,"
           "\"bbox\":[%u,%u,%u,%u],\"irq\":%u,\"ioctl_us\":%lld,\"max_poll_gap_us\":%lld,"
           "\"irq25_before_after\":[%llu,%llu],"
           "\"submit_mono_us\":%lld,\"complete_mono_us\":%lld,"
           "\"temp_c\":[%d,%d],\"dsp_temp_c\":[%d,%d],\"lost_frames\":%u,\"queue_before\":",
           group->name, trial, step, box->x0, box->y0, box->x1, box->y1,
           t->irq, t->ioctl_us, t->max_gap, t->irq_before, t->irq_after,
           t->t0, t->complete, t->temp[0], t->temp[1],
           t->dsp_temp[0], t->dsp_temp[1], t->lost);
    print_queue(&t->before);
    printf(",\"queue_after\":");
    print_queue(&t->after);
    printf(",\"reqq\":[%u,%u,%u,%u],\"wake_requests\":%u,\"stock_requests\":%u,\"label_counts\":[",
           t->rq_before.read, t->rq_before.write, t->rq_after.read, t->rq_after.write,
           t->wake_requests, t->stock_requests);
    for (int i = 0; i < 5; ++i) printf("%s%u", i ? "," : "", t->counts[i]);
    printf("],\"bfb\":\"");
    for (unsigned i = 0; i < points->count; ++i) printf("%02x", t->bfb[i]);
    printf("\",\"blits\":[");
    for (unsigned i = 0; i < t->n_blits; ++i) {
        const struct blit *b = &t->blits[i];
        printf("%s[%u,%u,%u,%u,%u,%u]", i ? "," : "", b->box.x0, b->box.y0,
               b->box.x1, b->box.y1, b->sequence, b->sleep);
    }
    printf("],\"events\":[");
    for (unsigned i = 0; i < t->n_events; ++i)
        printf("%s[%lld,%u]", i ? "," : "", t->events[i].us, t->events[i].inc);
    printf("],\"frames\":[");
    for (unsigned i = 0; i < t->n_frames; ++i) {
        printf("%s[%u,\"", i ? "," : "", t->frames[i].last);
        for (unsigned j = 0; j < points->count; ++j) printf("%02x", t->frames[i].data[j]);
        printf("\"]");
    }
    printf("],\"stats_delta\":[");
    for (int i = 0; i < STAT_WORDS; ++i)
        printf("%s%u", i ? "," : "", t->stats[1][i]-t->stats[0][i]);
    puts("],\"poll_active\":0}");
}

static int signal_in_flight(int sig, const struct queue *before) {
    struct queue live = queue_snapshot();
    int active = idle(fb);
    if (live.bqwi != ((before->bqwi+1) & 31) || active != 0) return fail(EIO);
    pid_t parent = getpid(), sender = fork();
    if (sender < 0) return -1;
    if (!sender) _exit(getppid() == parent && !kill(parent, sig) ? 0 : 1);
    int status;
    pid_t waited;
    do { waited = waitpid(sender, &status, 0); } while (waited < 0 && errno == EINTR);
    if (waited != sender || !WIFEXITED(status) || WEXITSTATUS(status) || interrupted != sig)
        return fail(EIO);
    printf("{\"type\":\"signal_sent\",\"signal\":%d,\"bqwi_before\":%u,"
           "\"bqwi_after\":%u,\"sequence\":%u,\"poll_busy\":1}\n",
           sig, before->bqwi, live.bqwi, live.sequence);
    return fail(EINTR);
}

static int update(const struct group *g, int trial, int step, const uint8_t *levels,
                  const struct watches *points, struct update_plan plan) {
    struct box box = plan.box ? *plan.box : tight_box(levels);
    if (box.x0 > box.x1 || box.y0 > box.y1) return 0;
    struct box native = native_box(&box);
    if ((native.x1-native.x0+21)*(native.y1-native.y0+1)+1000 > 493000)
        return fail(EOVERFLOW);

    struct reqq rq;
    struct trace t;
    unsigned long long irq, irq_check, irq_at_submit;
    unsigned labels[5] = {0};
    stage = "before_write";
    if (writer_guard(&rq) || irq_count(irq_fd, &irq_check)) return -1;
    struct queue stable = queue_snapshot();
    stage = "bfb_write";
    if (flush_bfb() || compose(levels, &box, g->fast, &plan, labels) || flush_bfb()) return -1;

    stage = "before_submit";
    if (begin_trace(&t, &irq) || writer_guard(&t.rq_before)) return -1;
    if (memcmp(&stable, &t.before, sizeof(stable)) ||
        memcmp(&rq, &t.rq_before, sizeof(rq)) || irq != irq_check) return fail(EBUSY);
    memcpy(t.counts, labels, sizeof(labels));
    for (unsigned i = 0; i < points->count; ++i) t.bfb[i] = bfb[native_pixel(points->pixel[i])];
    if (plan.deadline) {
        if (wait_until(plan.deadline) || framebuffer_state() || sleeping_writer(&rq)) return -1;
        struct queue at_deadline = queue_snapshot();
        if (memcmp(&rq, &t.rq_before, sizeof(rq)) || memcmp(&at_deadline, &t.before, sizeof(at_deadline)))
            return fail(EBUSY);
    }
    if (interrupted) return fail(EINTR);
    if (irq_count(irq_fd, &irq_at_submit) || irq_at_submit != irq) return fail(EBUSY);
    stage = "submit";
    dsb();
    t.t0 = mono_us();
    if (t.t0 < 0 || ioctl(fb, BFB_UPDATE, &native)) return -1;
    t.ioctl_us = mono_us() - t.t0;
    if (plan.test_signal) return signal_in_flight(plan.test_signal, &t.before);

    stage = "drain";
    if (finish_trace(&t, points, irq, 1)) return -1;
    stage = "verify_submit";
    if (checked_blit(&t, &native) || checked_wake_requests(&t) || writer_guard(&rq) ||
        memcmp(&rq, &t.rq_after, sizeof(rq))) {
        report(g, trial, step, &box, &t, points);
        return -1;
    }
    if (plan.forced < 0 || plan.forced_box) memcpy(shadow_gray, levels, sizeof(shadow_gray));
    report(g, trial, step, &box, &t, points);
    return 0;
}

static const uint8_t *prepare_ptm(unsigned gray, unsigned control) {
    for (unsigned y = ptm_box.y0; y <= ptm_box.y1; ++y)
        for (unsigned x = ptm_box.x0; x <= ptm_box.x1; ++x)
            ptm[y*W+x] = x < 220 ? gray : control;
    return ptm;
}

static int fixture(void) {
    uint32_t magic;
    FILE *file = fopen("targets.bin", "rb");
    if (!file) return -1;
    int ok = fread(&magic, sizeof(magic), 1, file) == 1 && magic == FIXTURE_MAGIC &&
             fread(level_page, sizeof(level_page), 1, file) == 1 &&
             fread(watch, sizeof(watch), 1, file) == 1 && fgetc(file) == EOF;
    fclose(file);
    if (!ok) return fail(EINVAL);
    for (int i = 0; i < PAGE_PAIRS; ++i)
        for (int j = 0; j < 2; ++j)
            for (unsigned p = 0; p < PIXELS; ++p)
                if (level_page[i][j][p] > 15) return fail(EINVAL);
    for (int i = 0; i < 4; ++i)
        for (int j = 0; j < 2; ++j) {
            const struct watches *w = &watch[i][j];
            if (!w->count || w->count > WATCHES) return fail(EINVAL);
            for (unsigned p = 0; p < w->count; ++p)
                if (w->pixel[p] >= PIXELS) return fail(EINVAL);
        }
    return 0;
}

static int start_trial(int group, int from, unsigned *gc_irq) {
    const struct group *g = &groups[group];
    struct reqq rq;
    stage = "before_setup";
    if (writer_guard(&rq)) return -1;
    stage = "setup_gc";
    const uint8_t *old = group >= NAIVE ? prepare_ptm(8, 15) :
                         level_page[g->pages == READER ? READER : CHECKER][from];
    if (sync_gc(old, 1, gc_irq)) return -1;
    stage = "pretrial_quiet";
    unsigned delta;
    if (quiet(1, &delta) || delta) return fail(EBUSY);
    return 0;
}

static int bench(int limit, int first_group, int last_group, int test_signal) {
    memset(ptm, 15, sizeof(ptm));
    for (int group = first_group; group <= last_group; ++group) {
        const struct group *g = &groups[group];
        int count = limit && limit < g->trials ? limit : g->trials;
        for (int trial = 1; trial <= count; ++trial) {
            int from = (trial-1) & 1;
            unsigned gc_irq;
            if (start_trial(group, from, &gc_irq)) return -1;
            printf("{\"type\":\"trial\",\"group\":\"%s\",\"trial\":%d,\"from\":%d,"
                   "\"gc_irq\":%u,\"quiet_us\":%d,\"quiet_irq\":0}\n",
                   g->name, trial, from, gc_irq, QUIET_US);
            for (int step = 1; step <= g->steps; ++step) {
                const uint8_t *next;
                const struct watches *points;
                int forced = -1;
                if (group >= NAIVE) {
                    next = prepare_ptm(group == FUNNEL && step == 2 ? 15 : 0, step == 2 ? 15 : 0);
                    points = &ptm_points;
                    /* Raw tags are used only in the PTM counterexample. */
                    if (group == NAIVE) forced = step == 1 ? A2 : DU;
                } else {
                    next = level_page[g->pages][!from];
                    points = &watch[group][from];
                }
                struct update_plan plan = { .box = forced >= 0 ? &ptm_box : NULL,
                    .forced = forced, .hold = -1, .test_signal = test_signal };
                if (update(g, trial, step, next, points, plan)) return -1;
            }
        }
    }
    return 0;
}

static int camera(int profile) {
    const struct group *g = &groups[profile];
    unsigned gc_irq;
    if (start_trial(profile, 0, &gc_irq)) return -1;
    printf("{\"type\":\"camera_ready\",\"group\":\"%s\",\"gc_irq\":%u}\n", g->name, gc_irq);
    char line[16];
    for (int i = 0; !interrupted && fgets(line, sizeof(line), stdin); ++i) {
        if (!strcmp(line, "quit\n")) return 0;
        if (strcmp(line, "next\n")) return fail(EINVAL);
        int from = i & 1;
        struct update_plan plan = { .forced = -1, .hold = -1 };
        if (update(g, i+1, 1, level_page[g->pages][!from], &watch[profile][from], plan))
            return -1;
    }
    return interrupted ? fail(EINTR) : ferror(stdin) ? -1 : 0;
}

/* Four 70x70 corner marks and one top orientation mark. */
static const struct box optics_marks[] = {
    {25,25,94,94}, {505,25,574,94}, {505,705,574,774}, {25,705,94,774},
    {250,104,349,163},
};
static const struct box optics_left = {105,280,274,479}, optics_right = {325,280,494,479};
static const struct box optics_box = {105,280,494,479};
#define OPTICS_PIXELS 326*W+160, 430*W+235, 326*W+370, 430*W+440, 326*W+297, 430*W+305
static const struct watches optics_points = {6, {OPTICS_PIXELS}};
static const struct watches optics_gc_points = {9, {OPTICS_PIXELS, 61*W+300, 130*W+300, 711*W+300}};
#undef OPTICS_PIXELS

static void paint(const struct box *box, unsigned level) {
    for (unsigned y = box->y0; y <= box->y1; ++y)
        memset(ptm + y*W + box->x0, level, box->x1-box->x0+1);
}

static int optics_command(const char *want) {
    for (;;) {
        if (optics_abort()) return -1;
        if (!access(want, F_OK)) return unlink(want);
        if (errno != ENOENT) return -1;
        usleep(5000);
    }
}

static int optics(void) {
    static const struct group first[] = {{"PTM_A2_DU",0,A2,1,1}, {"PTM_DU_A2",0,A2,1,2}};
    static const struct group gc = {"OPTICS_GC",0,GC,1,1}, gu = {"TIGHT_GU",0,GU,1,2};
    static const struct {
        unsigned at_us, left, right;
        int force_left, stock;
        const struct group *group;
    } steps[] = {
        { 1600000,  0,  0, A2, -1, &first[0]},
        { 3800000,  0, 15, DU, -1, &first[1]},
        { 6000000,  0,  0, DU, -1, &first[1]},
        { 8200000,  0,  3, -1, GC, &gc},
        {10800000, 15, 12, -1, GU, &gu},
        {13000000,  0,  3, -1, -1, &groups[A2_GU]},
        {15200000, 15, 12, -1, -1, &groups[A2_GU]},
        {17400000,  0,  3, -1, GU, &gu},
    };
    unsigned gc_irq, quiet_irq;
    struct reqq rq;
    memset(ptm, 15, sizeof(ptm));
    for (unsigned i = 0; i < sizeof(optics_marks)/sizeof(optics_marks[0]); ++i)
        paint(&optics_marks[i], 0);
    paint(&optics_left, 8);
    paint(&optics_right, 8);
    stage = "optics_setup";
    if (writer_guard(&rq) || sync_gc(ptm, 1, &gc_irq) || quiet(1, &quiet_irq)) return -1;
    if (quiet_irq || writer_guard(&rq)) return fail(EBUSY);
    long long ready = mono_us();
    if (ready < 0) return -1;
    printf("{\"type\":\"optics_ready\",\"mono_us\":%lld,\"gc_irq\":%u,\"quiet_irq\":%u}\n",
           ready, gc_irq, quiet_irq);

    stage = "optics_wait_start";
    alarm(90);
    if (optics_command("active/go")) return -1;
    alarm(30);
    long long epoch = mono_us();
    if (epoch < 0) return -1;
    printf("{\"type\":\"optics_start\",\"mono_us\":%lld}\n", epoch);
    for (unsigned i = 0; i < sizeof(steps)/sizeof(steps[0]); ++i) {
        long long deadline = epoch + steps[i].at_us;
        stage = "optics_wait_step";
        /* Prepare the input and publish at the absolute ioctl deadline. */
        if (wait_until(deadline - 80000)) return -1;
        paint(&optics_left, steps[i].left);
        paint(&optics_right, steps[i].right);
        int mode = steps[i].stock;
        if (mode >= 0) {
            struct trace t;
            const struct box *box = mode == GC ? &full_box : &optics_box;
            const struct watches *points = mode == GC ? &optics_gc_points : &optics_points;
            stage = "optics_stock";
            if (writer_guard(&rq) || stock_refresh(ptm, box, mode, points, &t, 1, deadline) ||
                writer_guard(&rq) || memcmp(&rq, &t.rq_after, sizeof(rq))) return -1;
            report(steps[i].group, 1, i+1, box, &t, points);
        } else {
            struct update_plan plan = { .box = &optics_box, .forced_box = &optics_left,
                .forced = steps[i].force_left, .hold = i < 3 ? A2 : -1, .deadline = deadline };
            if (update(steps[i].group, 1, i+1, ptm, &optics_points, plan)) return -1;
        }
    }
    stage = "optics_hold";
    unsigned long long tail_irq, final_irq;
    if (irq_count(irq_fd, &tail_irq) || wait_until(epoch + 19600000) || writer_guard(&rq) ||
        irq_count(irq_fd, &final_irq)) return -1;
    if (tail_irq != final_irq) return fail(EBUSY);
    printf("{\"type\":\"optics_done\",\"mono_us\":%lld,\"quiet_irq\":0}\n", mono_us());
    if (optics_command("active/finish") || writer_guard(&rq) || irq_count(irq_fd, &final_irq)) return -1;
    if (tail_irq != final_irq) return fail(EBUSY);
    printf("{\"type\":\"optics_release\",\"mono_us\":%lld,\"quiet_irq\":0}\n", mono_us());
    return 0;
}

static int save_state(void) {
    for (int i = 0; i < SLOTS; ++i) {
        if (effect_slot(i, &baseline[i])) return -1;
        if (baseline[i].flags) {
            if (baseline[i].index != i) return fail(EIO);
            baseline_mask |= 1u << i;
        }
    }
    int fd = open("restore.bin", O_WRONLY | O_CREAT | O_EXCL, 0600);
    if (fd < 0) return -1;
    FILE *file = fdopen(fd, "wb");
    if (!file) { close(fd); unlink("restore.bin"); return -1; }
    int ok = fwrite(&yoffset, sizeof(yoffset), 1, file) == 1 &&
             fwrite(baseline, sizeof(baseline), 1, file) == 1 &&
             fwrite(original, sizeof(original), 1, file) == 1 &&
             !fflush(file) && !fsync(fileno(file));
    if (fclose(file)) ok = 0;
    if (!ok) { unlink("restore.bin"); return fail(EIO); }
    backup_saved = 1;
    return 0;
}

static int restore(void) {
    long long started = mono_us();
    unsigned drained = 0, gc_irq = 0;
    int drain = !quiet(0, &drained);
    struct queue drained_queue = queue_snapshot();
    int cleared = !check_effects(0);
    if (!cleared && !check_effects(1))
        cleared = !ioctl(fb, RESET_AREA, baseline_mask) && !check_effects(0);
    int gc = drain && cleared && !sync_gc(NULL, 0, &gc_irq);
    int same_page = !framebuffer_state(), pixels = !memcmp(page, original, sizeof(original));
    int other_ok = !memcmp(other, inactive, sizeof(inactive)), effects = gc;
    if (gc) {
        for (int i = 0; i < SLOTS; ++i)
            if ((baseline_mask & (1u << i)) && ioctl(fb, SET_AREA, &baseline[i])) effects = 0;
        if (check_effects(1)) effects = 0;
    }
    int clean = idle(fb) == 1 && rings_empty(queue_snapshot());
    int ok = drain && gc && same_page && pixels && other_ok && effects && clean;
    printf("{\"type\":\"restore\",\"drain\":%d,\"drain_irq\":%u,\"same_page\":%d,"
           "\"gc\":%d,\"gc_irq\":%u,\"pixels\":%d,\"inactive\":%d,\"effects\":%d,"
           "\"effect_mask\":%u,\"idle\":%d,\"start_mono_us\":%lld,\"complete_mono_us\":%lld,"
           "\"drained_queue\":", drain, drained, same_page, gc, gc_irq, pixels, other_ok,
           effects, baseline_mask, clean, started, mono_us());
    print_queue(&drained_queue);
    printf(",\"ok\":%d}\n", ok);
    return ok ? 0 : -1;
}

int main(int argc, char **argv) {
    int mode = argc > 1 && !strcmp(argv[1], "bench") ? 1 :
               argc > 1 && !strcmp(argv[1], "camera") ? 2 :
               argc > 1 && !strcmp(argv[1], "signal") ? 3 :
               argc == 2 && !strcmp(argv[1], "optics") ? 4 : 0;
    int inspect = argc == 2 && !strcmp(argv[1], "inspect");
    int limit = 0, first = 0, last = GROUPS-1, sig = 0;
    if (mode == 1 && argc >= 3) {
        char *end;
        long count = strtol(argv[2], &end, 10);
        if (*end || count < 1 || count > 20 || argc > 4) mode = 0;
        else limit = (int)count;
    }
    if ((mode == 1 && argc == 4) || (mode == 2 && argc == 3)) {
        const char *name = argv[argc-1];
        int i;
        for (i = 0; i < (mode == 2 ? NAIVE : GROUPS); ++i)
            if (!strcmp(name, groups[i].name)) break;
        if (i == (mode == 2 ? NAIVE : GROUPS)) mode = 0;
        else first = last = i;
    }
    if (mode == 2 && argc != 3) mode = 0;
    if (mode == 3 && argc == 3) {
        sig = !strcmp(argv[2], "INT") ? SIGINT : !strcmp(argv[2], "TERM") ? SIGTERM :
              !strcmp(argv[2], "HUP") ? SIGHUP : 0;
        first = last = DU_GU;
        limit = 1;
    }
    if ((!mode && !inspect) || (mode == 3 && !sig)) {
        fputs("usage: bfb_compositor inspect | bench [trials [group]] | camera group | signal INT|TERM|HUP | optics\n",
              stderr);
        return 2;
    }

    setvbuf(stdout, NULL, _IOLBF, 0);
    struct sigaction action;
    memset(&action, 0, sizeof(action));
    action.sa_handler = stop;
    sigemptyset(&action.sa_mask);
    sigaction(SIGINT, &action, NULL);
    sigaction(SIGTERM, &action, NULL);
    sigaction(SIGHUP, &action, NULL);
    sigaction(SIGALRM, &action, NULL);
    signal(SIGPIPE, SIG_IGN);
    alarm(280);

    unsigned delta;
    struct reqq rq;
    int api, rc = 1;
    uint16_t *map = MAP_FAILED;
    if (chdir(mode == 4 ? OPTICS_DIR : WORKDIR)) goto done;
    fb = open(FB, mode ? O_RDWR : O_RDONLY);
    irq_fd = open("/proc/stat", O_RDONLY);
    if (fb < 0 || irq_fd < 0) goto done;
    stage = "abi";
    if (ioctl(fb, API_VERSION, &api) || api != 0x207 || geometry(fb, &yoffset) ||
        framebuffer_state() || open_buffers(mode)) goto done;
    stage = "wake_lock";
    if (mode && power_lock("/sys/power/wake_lock", mode == 4 ? "nook-run013 130000000000\n" :
                          "nook-run012 300000000000\n")) goto done;
    wake_lock_held = mode != 0;
    stage = "initial_idle";
    if (quiet(1, &delta) || delta || sleeping_writer(&rq)) goto done;
    printf("{\"type\":\"ready\",\"mode\":\"%s\",\"pid\":%d,\"daemon_pid\":%d,"
           "\"api\":%d,\"yoffset\":%d,\"pgflip_refresh\":0,\"quiet_irq\":%u,"
           "\"quiet_us\":%d,\"reqq\":[%u,%u]}\n", mode ? argv[1] : "inspect",
           getpid(), daemon_pid, api, yoffset, delta, QUIET_US, rq.read, rq.write);
    if (inspect) { rc = 0; goto done; }
    stage = "fixture";
    if (mode != 4 && fixture()) goto done;
    stage = "mmap_framebuffer";
    map = mmap(NULL, 2*sizeof(original), PROT_READ | PROT_WRITE, MAP_SHARED, fb, 0);
    if (map == MAP_FAILED) goto done;
    page = map + W*yoffset;
    other = map + W*(H-yoffset);
    memcpy(original, page, sizeof(original));
    memcpy(inactive, other, sizeof(inactive));
    memcpy(expected, original, sizeof(expected));
    stage = "bridge_attach";
    if (open_bridge()) goto done;
    stage = "snapshot";
    if (save_state()) goto done;
    stage = "clear_effects";
    if (interrupted || framebuffer_state() || sleeping_writer(&rq) || check_effects(1) ||
        memcmp(page, original, sizeof(original)) || memcmp(other, inactive, sizeof(inactive))) goto done;
    effects_paused = 1;
    if ((baseline_mask && ioctl(fb, RESET_AREA, baseline_mask)) || check_effects(0)) goto done;
    printf("{\"type\":\"effects_paused\",\"mask\":%u}\n", baseline_mask);
    rc = mode == 4 ? optics() : mode == 2 ? camera(first) : bench(limit, first, last, sig);
    if (sig && (rc != -1 || interrupted != sig || errno != EINTR)) rc = 1;
    else if (sig) rc = 0;

done:
    if (rc) printf("{\"type\":\"error\",\"stage\":\"%s\",\"errno\":%d,\"signal\":%d}\n",
                   stage, errno, interrupted);
    sigset_t blocked;
    sigemptyset(&blocked);
    sigaddset(&blocked, SIGINT);
    sigaddset(&blocked, SIGTERM);
    sigaddset(&blocked, SIGHUP);
    sigaddset(&blocked, SIGALRM);
    sigprocmask(SIG_BLOCK, &blocked, NULL);
    alarm(0);
    if (effects_paused && restore()) rc = 1;
    else if (backup_saved && unlink("restore.bin")) rc = 1;
    int unlocked = !wake_lock_held || !power_lock("/sys/power/wake_unlock",
                                                  mode == 4 ? "nook-run013\n" : "nook-run012\n");
    if (!unlocked) rc = 1;
    if (bridge >= 0) close(bridge);
    if (map != MAP_FAILED) munmap(map, 2*sizeof(original));
    if (fb >= 0) close(fb);
    if (irq_fd >= 0) close(irq_fd);
    if (kmem >= 0) close(kmem);
    printf("{\"type\":\"exit\",\"rc\":%d,\"signal\":%d,\"cache_flushes\":%u,\"wake_released\":%d}\n",
           !!rc, interrupted, flushes, unlocked);
    return !!rc;
}
