/* Stock omap3epfb API 2.7, zero rotation and RGB565. */
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include "epd_board.h"

#define WORKDIR "/data/local/tmp/nook-run011"
#define AREA_UPDATE 0xc0184f83u
#define GET_VARPAR 0x80104f86u

enum { VU = 128, AUTO = 256 };
enum { WATCHES = 24, MAX_FRAMES = 512, MAX_BLITS = 64 };
enum { POLL_US = 1500, QUIET_US = 160000, NO_IRQ_US = 380000, UPDATE_LIMIT_US = 4000000 };
enum { FULL, PATCH, GRAY_PATCH, GRAY_FIELD, CHECKER, READER };

struct config {
    const char *name;
    int pattern, count, effect, serial, load;
    struct area areas[4];
};
struct event { long long us; unsigned inc; };
struct rendered { unsigned last; unsigned char data[WATCHES]; };
struct blit { uint32_t word[6]; unsigned produced; long long us; };
struct trace {
    long long t0, max_gap, first, last, enter[4], leave[4];
    unsigned irq, n_events, n_frames, n_blits, lost, polls, late_polls;
    int temp0, temp1, hw, split, rc[4], dsp_before[5], dsp_after[5];
    int dsp_low, dsp_high;
    unsigned bfb_patch[2];
    uint32_t before[STAT_WORDS], after[STAT_WORDS];
    struct event events[MAX_FRAMES];
    struct rendered frames[MAX_FRAMES];
    struct blit blits[MAX_BLITS];
};

#define BOX(x0,y0,x1,y1,m) {x0,y0,x1,y1,m,0}
#define SINGLE(n,p,m) {n,p,1,0,0,0,{BOX(96,176,415,415,m)}}
#define PANEL(m) BOX(0,0,W-1,H-1,m)
#define TITLE(m) BOX(136,32,383,99,m)
#define CHESS(m) BOX(60,220,539,699,m)
#define TIGHT(m) BOX(60,32,539,699,m)
static const struct config groups[] = {
    {"GC_SCREEN",FULL,1,0,0,0,{PANEL(GC)}},
    SINGLE("GC_AREA",PATCH,GC),
    SINGLE("GU_AREA",GRAY_PATCH,GU),
    SINGLE("DU_AREA",PATCH,DU),
    SINGLE("A2_AREA",PATCH,A2),
    {"GL_SCREEN",FULL,1,0,0,0,{PANEL(GL)}},
    SINGLE("GL_AREA",PATCH,GL),
    SINGLE("VU_AREA",PATCH,VU),
    SINGLE("AUTO_PURE_BW",PATCH,AUTO),
    SINGLE("AUTO_STATIC_GRAY_BG",GRAY_FIELD,AUTO),
    SINGLE("DU_STATIC_GRAY_BG",GRAY_FIELD,DU),
    {"TIGHT_GU",CHECKER,1,0,0,0,{TIGHT(GU)}},
    {"DU_GU_0US",CHECKER,2,0,0,0,{CHESS(DU),TITLE(GU)}},
    {"A2_GU_0US",CHECKER,2,0,0,0,{CHESS(A2),TITLE(GU)}},
    {"GU_DU_0US",CHECKER,2,0,0,0,{TITLE(GU),CHESS(DU)}},
    {"EFFECT_DECOMPOSE",CHECKER,1,1,0,0,{TIGHT(GU)}},
    {"MULTI4_0US",READER,4,0,0,0,{TITLE(GU),BOX(60,220,539,459,DU),
                                BOX(60,460,539,699,DU),BOX(136,720,383,787,GU)}},
    {"DU_GU_CPU_CONTENTION",CHECKER,2,0,0,1,{CHESS(DU),TITLE(GU)}},
    {"FORCED_SERIAL",CHECKER,2,0,1,0,{CHESS(DU),TITLE(GU)}}
};

static volatile sig_atomic_t interrupted;
static int fb = -1, proc = -1, yoffset, effect_mask, dirty, saved;
static unsigned baseline_mask;
static int effects_paused;
static struct effect baseline[SLOTS];
static struct effect region_reply;
static pid_t busy = -1;
static uint16_t original[W*H], inactive[W*H], expected[W*H], next[W*H];
static uint16_t checker[2][W*H], footer[2][248*68];
static uint32_t watch_byte[WATCHES];
static int watch_count;
static uint16_t *map = MAP_FAILED, *page, *other;
static volatile uint32_t *rd, *wr, *blit_ring;
static volatile unsigned char *frames[4];
static volatile unsigned char *bfb;
static int tap, wake;

static void stop(int sig) { interrupted = sig; }

static int wait_quiet(int limit_us, int quiet_us, int honor_signal, unsigned *delta) {
    long long begin = mono_us(), change = begin;
    unsigned long long first, previous, value;
    if (begin < 0 || irq_count(proc, &first)) return -1;
    previous = first;
    for (;;) {
        int state = idle(fb);
        long long now = mono_us();
        if (state < 0 || now < begin || irq_count(proc, &value) || value < previous) return -1;
        if (honor_signal && interrupted) { errno = EINTR; return -1; }
        if (!state || value != previous) change = now;
        previous = value;
        if (state && now - change >= quiet_us) {
            *delta = (unsigned)(value - first);
            return 0;
        }
        if (now - begin >= limit_us) { errno = ETIMEDOUT; return -1; }
        usleep(POLL_US);
    }
}

static int check_effects(unsigned mask, int original_state) {
    for (int slot = 0; slot < SLOTS; ++slot) {
        if (!(mask & (1u << slot))) continue;
        memset(&region_reply, 0, sizeof(region_reply));
        region_reply.index = slot;
        if (ioctl(fb, GET_AREA, &region_reply)) return -1;
        if (original_state ? memcmp(&region_reply, &baseline[slot], sizeof(region_reply))
                           : region_reply.flags) {
            printf("{\"type\":\"effect_changed\",\"slot\":%d,\"index\":%d,\"flags\":%d}\n",
                   slot, region_reply.index, region_reply.flags);
            errno = EBUSY;
            return -1;
        }
    }
    return 0;
}

static int guard(void) {
    int active, hw, ready, fixed[2];
    if (interrupted) { errno = EINTR; return -1; }
    if (geometry(fb, &active) || ioctl(fb, GET_FIXPAR, fixed) ||
        ioctl(fb, CHECK_READY, &ready) || ioctl(fb, GET_HWSTATE, &hw)) return -1;
    int flip_ok = !sys_zero(SYSFB "pgflip_refresh");
    int rotate_ok = !sys_zero(SYSFB "rotate");
    int enable_ok = !sys_zero(SYSFB "epd_disable");
    int page_ok = !memcmp(page, expected, sizeof(expected));
    int other_ok = !memcmp(other, inactive, sizeof(inactive));
    if (active != yoffset || !ready || hw || fixed[0] != PANEL_ROTATION || fixed[1] ||
        !flip_ok || !rotate_ok || !enable_ok || !page_ok || !other_ok) {
        printf("{\"type\":\"guard_failure\",\"active\":%d,\"ready\":%d,\"hw\":%d,"
               "\"panel_rotation\":%d,\"panel_type\":%d,\"flip_ok\":%d,\"rotate_ok\":%d,"
               "\"enabled_ok\":%d,\"page_ok\":%d,\"inactive_ok\":%d}\n",
               active, ready, hw, fixed[0], fixed[1], flip_ok, rotate_ok, enable_ok, page_ok, other_ok);
        errno = EBUSY;
        return -1;
    }
    return check_effects(0xffu & ~effect_mask, !effects_paused);
}

static volatile void *view(int mem, uint32_t phys, uint32_t size) {
    if (!phys || (phys & 4095u)) { errno = EINVAL; return MAP_FAILED; }
    return mmap(NULL, size, PROT_READ, MAP_SHARED, mem, (off_t)phys);
}

static int open_tap(void) {
    struct buffers b;
    if (sizeof(b) != 252 || ioctl(fb, GET_BUFFADDRS, &b)) return -1;
    if (b.shared_size != 128 || b.blits.size < 16*32 || b.bfb.size < W*H) {
        errno = EINVAL;
        return -1;
    }
    int mem = open("/dev/mem", O_RDONLY | O_SYNC);
    if (mem < 0) return -1;
    rd = view(mem, b.rd.phys, 128);
    wr = view(mem, b.wr.phys, 128);
    blit_ring = view(mem, b.blits.phys, 16*32);
    bfb = view(mem, b.bfb.phys, W*H);
    int ok = rd != MAP_FAILED && wr != MAP_FAILED && blit_ring != MAP_FAILED && bfb != MAP_FAILED;
    for (int i = 0; ok && i < 4; ++i) {
        if (b.frame[i].data.size < W*H/4) { errno = EINVAL; ok = 0; break; }
        frames[i] = view(mem, b.frame[i].data.phys, W*H/4);
        ok = frames[i] != MAP_FAILED;
    }
    close(mem);
    return ok ? 0 : -1;
}

static int read_fixture(void) {
    FILE *f = fopen("targets.bin", "rb");
    if (!f) return -1;
    int ok = fread(checker, sizeof(checker), 1, f) == 1 &&
             fread(footer, sizeof(footer), 1, f) == 1 &&
             fread(watch_byte, sizeof(watch_byte), 1, f) == 1 && fgetc(f) == EOF;
    fclose(f);
    for (int i = 0; i < WATCHES; ++i) if (watch_byte[i] >= W*H/4) ok = 0;
    watch_count = WATCHES;
    if (!ok) errno = EINVAL;
    return ok ? 0 : -1;
}

static uint16_t gray(unsigned level) {
    unsigned value = 17 * level;
    return (uint16_t)(((value >> 3) << 11) | ((value >> 2) << 5) | (value >> 3));
}

static void paint(int pattern, int state) {
    if (pattern == CHECKER || pattern == READER) {
        memcpy(next, checker[state], sizeof(next));
        if (pattern == READER)
            for (int i = 0; i < 68; ++i)
                memcpy(next + W*(720+i) + 136, footer[state] + i*248, 248*sizeof(next[0]));
        return;
    }
    memset(next, pattern == FULL && state ? 0 : 0xff, sizeof(next));
    if (pattern == FULL) return;
    if (pattern == GRAY_FIELD)
        for (int y = 176; y <= 415; ++y)
            for (int x = 96; x <= 415; ++x) next[y*W+x] = gray(8);
    for (int y = 248; y < 288; ++y)
        for (int x = 184; x < 232; ++x)
            next[y*W+x] = pattern == GRAY_PATCH && x >= 208
                        ? gray(state ? 4 : 11) : (state ? 0 : UINT16_MAX);
}

static void write_page(void) {
    dirty = 1;
    memcpy(page, next, sizeof(next));
    memcpy(expected, next, sizeof(expected));
    __sync_synchronize();
}

static int submit(const struct config *g, struct trace *t, int i) {
    struct area box = g->areas[i];
    t->enter[i] = mono_us() - t->t0;
    int ret = g->pattern == FULL ? ioctl(fb, SCREEN_UPDATE, box.mode)
                                 : ioctl(fb, AREA_UPDATE, &box);
    t->rc[i] = ret ? -errno : 0;
    t->leave[i] = mono_us() - t->t0;
    return ret;
}

static int read_dsp(struct trace *t, unsigned *sf, unsigned *bq, long long us) {
    unsigned w = wr[0], a = rd[0];
    unsigned write_blit = rd[20];
    if (w > 7 || a > 7 || write_blit > 31) { errno = EIO; return -1; }
    while (*bq != write_blit) {
        if (t->n_blits == MAX_BLITS) { errno = EOVERFLOW; return -1; }
        struct blit *item = &t->blits[t->n_blits++];
        volatile uint32_t *word = blit_ring + (*bq & 15)*8;
        for (int i = 0; i < 6; ++i) item->word[i] = word[i];
        item->us = us;
        item->produced = t->n_frames + ((w - *sf) & 7);
        *bq = (*bq + 1) & 31;
    }
    while (*sf != w) {
        if (t->n_frames == MAX_FRAMES) { errno = EOVERFLOW; return -1; }
        struct rendered *f = &t->frames[t->n_frames++];
        unsigned slot = *sf & 3;
        f->last = wr[1+slot];
        for (int i = 0; i < watch_count; ++i) f->data[i] = frames[slot][watch_byte[i]];
        /* Check that the observed slot is still in the published window. */
        unsigned new_a = rd[0], new_w = wr[0];
        if (((*sf - a) & 7) >= ((w - a) & 7) ||
            ((*sf - new_a) & 7) >= ((new_w - new_a) & 7)) ++t->lost;
        *sf = (*sf + 1) & 7;
    }
    return 0;
}

static void dsp_state(int *state) {
    state[0] = (int)rd[18];
    state[1] = (int)rd[20];
    state[2] = (int)wr[7];
    state[3] = (int)wr[6];
    state[4] = (int)wr[0];
}

static int measure(const struct config *g, struct trace *t, int keep_frames) {
    unsigned long long first, previous, value;
    unsigned sf = 0, bq = 0;
    int sent = g->serial ? 1 : g->count;
    t->first = t->last = -1;
    t->split = -1;
    if (ioctl(fb, TEMPERATURE, &t->temp0) || ioctl(fb, GET_STATS, t->before) ||
        irq_count(proc, &first)) return -1;
    if (tap) {
        dsp_state(t->dsp_before);
        t->dsp_low = t->dsp_high = t->dsp_before[0];
    }
    if (keep_frames) { sf = wr[0]; bq = rd[20]; }
    previous = first;
    t->t0 = mono_us();
    if (t->t0 < 0) return -1;
    for (int i = 0; i < sent; ++i) if (submit(g, t, i)) return -1;
    long long prev_poll = 0;
    for (;;) {
        if (interrupted) { errno = EINTR; return -1; }
        if (irq_count(proc, &value)) return -1;
        long long time = mono_us() - t->t0;
        if (time < 0 || time > UPDATE_LIMIT_US) { errno = ETIMEDOUT; return -1; }
        if (time - prev_poll > t->max_gap) t->max_gap = time - prev_poll;
        ++t->polls;
        if (time - prev_poll > 2000) ++t->late_polls;
        prev_poll = time;
        if (value != previous) {
            if (value < previous || t->n_events == MAX_FRAMES) { errno = EOVERFLOW; return -1; }
            if (t->first < 0) t->first = time;
            t->last = time;
            t->events[t->n_events++] = (struct event){time, (unsigned)(value-previous)};
        }
        previous = value;
        if (tap) {
            int dsp_temp = (int)rd[18];
            if (dsp_temp < t->dsp_low) t->dsp_low = dsp_temp;
            if (dsp_temp > t->dsp_high) t->dsp_high = dsp_temp;
        }
        if (keep_frames && read_dsp(t, &sf, &bq, time)) return -1;
        int ready = idle(fb);
        if (ready < 0) return -1;
        if (g->serial && sent == 1 && ready && t->first >= 0) {
            t->split = (int)(value-first);
            if (submit(g, t, 1)) return -1;
            sent = 2;
        } else if (sent == g->count && ready &&
                   (t->last < 0 ? time >= NO_IRQ_US : time - t->last >= QUIET_US)) break;
        usleep(POLL_US);
    }
    t->irq = (unsigned)(value-first);
    if (tap) {
        dsp_state(t->dsp_after);
        if (g->pattern < CHECKER) {
            t->bfb_patch[0] = bfb[192*H+H-1-260];
            t->bfb_patch[1] = bfb[112*H+H-1-192];
        }
    }
    return ioctl(fb, GET_STATS, t->after) || ioctl(fb, TEMPERATURE, &t->temp1) ||
           ioctl(fb, GET_HWSTATE, &t->hw) || t->hw ? -1 : 0;
}

static int set_effects(void) {
    struct effect setup[] = {{0,1,CHESS(DU)}, {1,1,TITLE(GU)}};
    effect_mask = 3;
    for (int i = 0; i < 2; ++i) {
        if (interrupted) { errno = EINTR; return -1; }
        memset(&region_reply, 0, sizeof(region_reply));
        region_reply.index = i;
        if (ioctl(fb, SET_AREA, &setup[i]) || ioctl(fb, GET_AREA, &region_reply)) return -1;
        if (memcmp(&setup[i], &region_reply, sizeof(region_reply))) { errno = EIO; return -1; }
    }
    return 0;
}

static int reset_effects(void) {
    if (!effect_mask) return 0;
    if (ioctl(fb, RESET_AREA, effect_mask) || check_effects(effect_mask, 0)) return -1;
    effect_mask = 0;
    return 0;
}

static int read_effects(void) {
    for (int slot = 0; slot < SLOTS; ++slot) {
        struct effect *e = &baseline[slot];
        e->index = slot;
        if (ioctl(fb, GET_AREA, e)) return -1;
        if (!e->flags) continue;
        printf("{\"type\":\"effect_initial\",\"slot\":%d,\"index\":%d,\"flags\":%d,"
               "\"area\":[%u,%u,%u,%u,%u,%u]}\n",
               slot, e->index, e->flags, e->box.x0,e->box.y0,e->box.x1,e->box.y1,
               e->box.mode,e->box.threshold);
        if (e->index != slot) { errno = EINVAL; return -1; }
        baseline_mask |= 1u << slot;
    }
    return 0;
}

static int restore_effects(void) {
    int ok = 1;
    if (effects_paused)
        for (int slot = 0; slot < SLOTS; ++slot)
            if ((baseline_mask & (1u << slot)) && ioctl(fb, SET_AREA, &baseline[slot])) ok = 0;
    return ok && !check_effects(0xffu, 1);
}

static void report(const struct config *g, int i, unsigned initial, const struct trace *t) {
    printf("{\"type\":\"sample\",\"group\":\"%s\",\"trial\":%d,\"from\":%d,"
           "\"setup_irq\":%u,\"t0_us\":%lld,\"temp_c\":[%d,%d],\"irq\":%u,"
           "\"first_us\":%lld,\"last_us\":%lld,\"max_poll_gap_us\":%lld,\"split_irq\":%d,"
           "\"hwstate\":%d,\"stats_before\":[",
           g->name, i+1, i&1, initial, t->t0, t->temp0, t->temp1, t->irq,
           t->first, t->last, t->max_gap, t->split, t->hw);
    for (int j = 0; j < STAT_WORDS; ++j) printf("%s%u", j ? "," : "", t->before[j]);
    printf("],\"stats_after\":[");
    for (int j = 0; j < STAT_WORDS; ++j) printf("%s%u", j ? "," : "", t->after[j]);
    printf("],\"dsp_before\":[");
    for (int j = 0; j < 5; ++j) printf("%s%d", j ? "," : "", t->dsp_before[j]);
    printf("],\"dsp_after\":[");
    for (int j = 0; j < 5; ++j) printf("%s%d", j ? "," : "", t->dsp_after[j]);
    printf("],\"dsp_temp_c\":[%d,%d],\"bfb_patch\":[%u,%u],\"polls\":[%u,%u],"
           "\"pretrial_idle_us\":%d,\"pretrial_irq\":0,\"submits\":[",
           t->dsp_low, t->dsp_high, t->bfb_patch[0], t->bfb_patch[1],
           t->polls, t->late_polls, QUIET_US);
    for (int j = 0; j < g->count; ++j) {
        const struct area *b = &g->areas[j];
        printf("%s[%u,%u,%u,%u,%u,%lld,%lld,%d]", j ? "," : "",
               b->x0,b->y0,b->x1,b->y1,b->mode,t->enter[j],t->leave[j],t->rc[j]);
    }
    printf("],\"events\":[");
    for (unsigned j = 0; j < t->n_events; ++j)
        printf("%s[%lld,%u]", j ? "," : "", t->events[j].us, t->events[j].inc);
    printf("],\"lost_frames\":%u,\"frames\":[", t->lost);
    for (unsigned j = 0; j < t->n_frames; ++j) {
        printf("%s[%u,\"", j ? "," : "", t->frames[j].last);
        for (int k = 0; k < watch_count; ++k) printf("%02x", t->frames[j].data[k]);
        printf("\"]");
    }
    printf("],\"blits\":[");
    for (unsigned j = 0; j < t->n_blits; ++j) {
        const struct blit *b = &t->blits[j];
        printf("%s[%lld,%u,%u,%u,%u,%u,%u,%u]", j ? "," : "",
               b->us,b->produced,b->word[0],b->word[1],b->word[2],b->word[3],b->word[4],b->word[5]);
    }
    puts("]}");
}

static int start_load(void) {
    int pipefd[2];
    if (pipe(pipefd)) return -1;
    pid_t parent = getpid();
    busy = fork();
    if (!busy) {
        unsigned long cpu0 = 1;
        signal(SIGTERM, SIG_DFL);
        close(pipefd[0]);
        if (syscall(__NR_prctl, 1, SIGKILL, 0, 0, 0) || getppid() != parent ||
            syscall(__NR_sched_setaffinity, 0, sizeof(cpu0), &cpu0) ||
            write(pipefd[1], "1", 1) != 1) _exit(1);
        close(pipefd[1]);
        volatile uint32_t state = 1;
        for (;;) state = (state * 1664525u) + 1013904223u;
    }
    close(pipefd[1]);
    char ready;
    int ok = busy > 0 && read(pipefd[0], &ready, 1) == 1;
    close(pipefd[0]);
    if (!ok) errno = EIO;
    return ok ? 0 : -1;
}

static void stop_load(void) {
    if (busy <= 0) return;
    kill(busy, SIGTERM);
    while (waitpid(busy, NULL, 0) < 0 && errno == EINTR) {}
    busy = -1;
}

static int save_original(void) {
    int fd = open("active-page.bin", O_WRONLY | O_CREAT | O_EXCL, 0600);
    if (fd < 0) return -1;
    uint32_t head[2] = {0x31314b4eu, (uint32_t)yoffset};
    int ok = write(fd, head, sizeof(head)) == sizeof(head) &&
             write(fd, original, sizeof(original)) == sizeof(original) && !fsync(fd);
    if (close(fd)) ok = 0;
    if (!ok) { unlink("active-page.bin"); return -1; }
    saved = 1;
    return 0;
}

static int restore(void) {
    unsigned drained = 0, refreshed = 0;
    int owned_mask = effect_mask;
    int area_ok = !reset_effects();
    int drain_ok = !wait_quiet(UPDATE_LIMIT_US, QUIET_US, 0, &drained);
    int active = -1, layout = !geometry(fb, &active);
    memcpy(page, original, sizeof(original));
    __sync_synchronize();
    int gc = !ioctl(fb, SCREEN_UPDATE, GC);
    int idle_ok = gc && !wait_quiet(UPDATE_LIMIT_US, NO_IRQ_US, 0, &refreshed);
    int pixels_ok = !memcmp(page, original, sizeof(original));
    int inactive_ok = !memcmp(other, inactive, sizeof(inactive));
    int baseline_ok = restore_effects();
    int ok = area_ok && baseline_ok && drain_ok && layout && active == yoffset && gc && idle_ok &&
             refreshed && pixels_ok && inactive_ok;
    printf("{\"type\":\"restore\",\"owned_mask\":%d,\"effects\":%d,\"baseline_effects\":%d,\"drain\":%d,\"same_page\":%d,"
           "\"gc\":%d,\"gc_irq\":%u,\"idle\":%d,\"pixels\":%d,\"inactive\":%d,\"ok\":%d}\n",
           owned_mask, area_ok, baseline_ok, drain_ok, layout && active == yoffset, gc, refreshed, idle_ok,
           pixels_ok, inactive_ok, ok);
    return ok ? 0 : -1;
}

int main(int argc, char **argv) {
    const struct config *group = NULL;
    static const struct config setup = {"setup",FULL,1,0,0,0,{PANEL(GC)}};
    struct sigaction action;
    struct trace trace;
    int count = 0, rc = 1, api, hw, temp, active, varpar[4], tap_error = 0;
    unsigned quiet;
    const char *stage = "open";
    setvbuf(stdout, NULL, _IOLBF, 0);
    memset(&action, 0, sizeof(action));
    action.sa_handler = stop;
    sigemptyset(&action.sa_mask);
    sigaction(SIGINT, &action, NULL);
    sigaction(SIGTERM, &action, NULL);
    sigaction(SIGHUP, &action, NULL);
    sigaction(SIGALRM, &action, NULL);
    signal(SIGPIPE, SIG_IGN);
    if (argc == 3) {
        char *end;
        long requested = strtol(argv[2], &end, 10);
        for (unsigned i = 0; i < sizeof(groups)/sizeof(groups[0]); ++i)
            if (!strcmp(argv[1], groups[i].name)) group = &groups[i];
        if (group && !*end && requested >= 1 && requested <= 20) count = (int)requested;
    }
    if (!count && !(argc == 2 && !strcmp(argv[1], "inspect"))) {
        fputs("usage: co_start_probe inspect | GROUP TRIALS\n", stderr);
        return 2;
    }
    alarm(100);
    if (chdir(WORKDIR)) goto done;
    fb = open(FB, count ? O_RDWR : O_RDONLY);
    proc = open("/proc/stat", O_RDONLY);
    if (fb < 0 || proc < 0) goto done;
    stage = "abi";
    if (ioctl(fb, API_VERSION, &api) || api != 0x207 || geometry(fb, &yoffset) ||
        ioctl(fb, GET_STATS, trace.before) || ioctl(fb, GET_VARPAR, varpar) ||
        ioctl(fb, TEMPERATURE, &temp) || ioctl(fb, GET_HWSTATE, &hw) || hw) goto done;
    map = mmap(NULL, 2*sizeof(original), PROT_READ | (count ? PROT_WRITE : 0), MAP_SHARED, fb, 0);
    if (map == MAP_FAILED) goto done;
    page = map + W*yoffset;
    other = map + W*(H-yoffset);
    memcpy(original, page, sizeof(original));
    memcpy(inactive, other, sizeof(inactive));
    memcpy(expected, original, sizeof(expected));
    stage = "effect_snapshot";
    if (read_effects()) goto done;
    stage = "initial_idle";
    if (guard() || wait_quiet(UPDATE_LIMIT_US, NO_IRQ_US, 1, &quiet) ||
        wait_quiet(UPDATE_LIMIT_US, QUIET_US, 1, &quiet) || quiet || guard()) goto done;
    tap = !open_tap();
    if (!tap) tap_error = errno;
    printf("{\"type\":\"ready\",\"group\":\"%s\",\"pid\":%d,\"api\":%d,"
           "\"yoffset\":%d,\"pgflip_refresh\":0,\"rotate\":0,\"panel_rotation\":%d,\"temp_c\":%d,"
           "\"hwstate\":%d,\"idle_irq\":%u,\"auto_limit\":%d,\"tap\":%d,\"tap_errno\":%d}\n",
           count ? group->name : "inspect", getpid(), api, yoffset, PANEL_ROTATION, temp, hw, quiet, varpar[0],
           tap, tap_error);
    if (!count) { rc = 0; goto done; }
    stage = "fixture";
    if (group->pattern >= CHECKER && read_fixture()) goto done;
    if (group->pattern < CHECKER) {
        const unsigned logical[][2] = {{192,260}, {216,260}, {112,192}, {540,708}};
        watch_count = sizeof(logical)/sizeof(logical[0]);
        for (int i = 0; i < watch_count; ++i)
            watch_byte[i] = (logical[i][0]*H + H-1-logical[i][1])/4;
    }
    stage = "backup";
    if (save_original()) goto done;
    stage = "wake_lock";
    if (power_lock("/sys/power/wake_lock", "nook-run011 115000000000\n")) goto done;
    wake = 1;
    stage = "suspend_effects";
    effects_paused = 1;
    if (baseline_mask && (ioctl(fb, RESET_AREA, baseline_mask) || check_effects(0xffu, 0))) goto done;
    stage = "load";
    if (group->load && start_load()) goto done;
    for (int i = 0; i < count; ++i) {
        stage = "before_setup";
        if (guard() || idle(fb) != 1) goto done;
        paint(group->pattern, i&1);
        write_page();
        memset(&trace, 0, sizeof(trace));
        stage = "setup_gc";
        if (measure(&setup, &trace, 0) || !trace.irq) goto done;
        unsigned initial = trace.irq;
        stage = "before_trial";
        if (wait_quiet(UPDATE_LIMIT_US, QUIET_US, 1, &quiet) || quiet || guard()) goto done;
        if (group->effect) {
            stage = "set_area";
            if (set_effects()) goto done;
        }
        paint(group->pattern, !(i&1));
        if (guard() || idle(fb) != 1) goto done;
        write_page();
        memset(&trace, 0, sizeof(trace));
        stage = "trial";
        if (measure(group, &trace, tap)) goto done;
        stage = "reset_area";
        if (reset_effects()) goto done;
        stage = "after_trial";
        if (guard() || geometry(fb, &active) || active != yoffset) goto done;
        report(group, i, initial, &trace);
    }
    rc = 0;
done:
    if (rc) printf("{\"type\":\"error\",\"stage\":\"%s\",\"errno\":%d,\"signal\":%d}\n",
                   stage, errno, interrupted);
    stop_load();
    if (dirty || effect_mask || effects_paused) {
        if (restore()) rc = 1;
        else if (saved && unlink("active-page.bin")) rc = 1;
    } else if (saved && unlink("active-page.bin")) {
        rc = 1;
    }
    if (wake && power_lock("/sys/power/wake_unlock", "nook-run011\n")) rc = 1;
    if (map != MAP_FAILED) munmap(map, 2*sizeof(original));
    if (fb >= 0) close(fb);
    if (proc >= 0) close(proc);
    printf("{\"type\":\"exit\",\"rc\":%d,\"signal\":%d}\n", rc, interrupted);
    return rc;
}
