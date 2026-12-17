/*
 * target_server.c — Harmless local concurrent C service with Linux ASLR,
 * multi-threaded glibc heap churn, dynamic slab migration, and multi-profile
 * memory layouts. Exposes ONLY low-level memory inspection and cursor-chain
 * primitives (no drawing/canvas API).
 *
 * Build: gcc -O2 -fPIE -pie -pthread -Wall -Wextra -o target_server target_server.c
 */
#define _GNU_SOURCE
#include <errno.h>
#include <pthread.h>
#include <setjmp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#ifndef MAP_ANONYMOUS
#define MAP_ANONYMOUS MAP_ANON
#endif

#define FRAME_W 320
#define FRAME_H 240
#define ROW_BYTES (FRAME_W / 8) /* 40 bytes per monochrome row */
#define FRAME_BYTES (FRAME_H * ROW_BYTES) /* 9600 bytes */
#define RING_SLOTS 8
#define CHURN_THREADS 4

/* Magic markers visible in live heap inspection */
#define ANCHOR_MAGIC    0x414E4348525F5631ULL /* "ANCHR_V1" */
#define SLOT_ACTIVE     0xAC710E01U
#define SLOT_STALE      0x57A1E000U
#define DESC_MAGIC_P0   0x444553435F503030ULL /* "DESC_P00" */
#define DESC_MAGIC_P1   0x444553435F503131ULL /* "DESC_P11" */
#define HUB_MAGIC_P2    0x4855425F50323232ULL /* "HUB_P222" */
#define DESC_MAGIC_P2   0x444553435F503232ULL /* "DESC_P22" */
#define DESC_MAGIC_P3   0x444553435F503333ULL /* "DESC_P33" */
#define SLAB_GUARD_HEAD 0x534C414248454144ULL /* "SLABHEAD" */
#define SLAB_GUARD_TAIL 0x534C41425441494CULL /* "SLABTAIL" */
#define POISON_QWORD    0xDEADC0DEDEADC0DEULL

/* ---- Struct Layouts Documented for Runtime Analysis ----
 *
 * Layout Profile 0 (DIRECT_STRIDE40):
 *   Anchor.slots[k] (offset = 32 + k*40) where status == SLOT_ACTIVE (at slot+0):
 *     slot+8  : uint64_t generation
 *     slot+16 : uint64_t cookie (unused in P0)
 *     slot+24 : uint64_t desc_field -> direct pointer to SlabDescP0
 *   SlabDescP0:
 *     +0  : uint64_t magic (DESC_MAGIC_P0)
 *     +8  : uint64_t pad0
 *     +16 : uint64_t pad1
 *     +24 : uint8_t *pixels_ptr  (direct pointer to FrameSlab data)
 *   Row geometry: row_stride = 40, row_prefix = 0, xor_byte = 0x00
 *
 * Layout Profile 1 (XOR_PTR_STRIDE48):
 *   Anchor.slots[k] where status == SLOT_ACTIVE:
 *     slot+16 : uint64_t cookie
 *     slot+24 : uint64_t desc_field = (uint64_t)SlabDescP1 ^ cookie
 *   SlabDescP1:
 *     +0  : uint64_t magic (DESC_MAGIC_P1)
 *     +8  : uint64_t inner_cookie
 *     +16 : uint64_t reserved
 *     +24 : uint64_t flags
 *     +32 : uint64_t encoded_pixels = (uint64_t)pixels_ptr ^ inner_cookie
 *   Row geometry: row_stride = 48, row_prefix = 4, xor_byte = 0x00
 *
 * Layout Profile 2 (DOUBLE_INDIR_HUB_STRIDE64):
 *   Anchor.slots[k] where status == SLOT_ACTIVE:
 *     slot+24 : uint64_t desc_field -> direct pointer to ArenaHubP2
 *   ArenaHubP2:
 *     +0  : uint64_t magic (HUB_MAGIC_P2)
 *     +8  : uint64_t epoch
 *     +16 : uint64_t desc_ptr -> direct pointer to SlabDescP2
 *   SlabDescP2:
 *     +0  : uint64_t magic (DESC_MAGIC_P2)
 *     +8  : uint64_t mask_cookie
 *     +16 : uint64_t encoded_pixels = (uint64_t)pixels_ptr ^ mask_cookie
 *   Row geometry: row_stride = 64, row_prefix = 8, xor_byte = 0x00
 *
 * Layout Profile 3 (REL_OFFSET_INVERT_STRIDE56):
 *   Anchor.slots[k] where status == SLOT_ACTIVE:
 *     slot+16 : uint64_t cookie
 *     slot+24 : uint64_t desc_field = (uint64_t)SlabDescP3 ^ cookie
 *   SlabDescP3:
 *     +0  : uint64_t magic (DESC_MAGIC_P3)
 *     +8  : uint64_t arena_base_ptr (base address of slab allocation)
 *     +16 : uint64_t data_rel_offset (byte offset from arena_base_ptr to pixels)
 *     +24 : uint64_t reserved
 *   Row geometry: row_stride = 56, row_prefix = 4, xor_byte = 0xFF (inverted bits)
 */

typedef struct {
    uint32_t status;      /* +0: SLOT_ACTIVE or SLOT_STALE */
    uint32_t profile_id;  /* +4: 0..3 */
    uint64_t generation;  /* +8 */
    uint64_t cookie;      /* +16 */
    uint64_t desc_field;  /* +24 */
    uint64_t checksum;    /* +32 */
} RingSlot;               /* 40 bytes */

typedef struct {
    uint64_t magic;       /* +0: ANCHOR_MAGIC */
    uint64_t pid;         /* +8 */
    uint32_t active_gen;  /* +16 */
    uint32_t churn_ops;   /* +20 */
    uint64_t reserved;    /* +24 */
    RingSlot slots[RING_SLOTS]; /* +32 .. +352 */
} HeapAnchor;

typedef struct {
    uint64_t magic;       /* +0 */
    uint64_t pad0;        /* +8 */
    uint64_t pad1;        /* +16 */
    uint64_t pixels_ptr;  /* +24 */
} SlabDescP0;

typedef struct {
    uint64_t magic;          /* +0 */
    uint64_t inner_cookie;   /* +8 */
    uint64_t reserved;       /* +16 */
    uint64_t flags;          /* +24 */
    uint64_t encoded_pixels; /* +32 */
} SlabDescP1;

typedef struct {
    uint64_t magic;      /* +0 */
    uint64_t epoch;      /* +8 */
    uint64_t desc_ptr;   /* +16 */
    uint64_t reserved;   /* +24 */
} ArenaHubP2;

typedef struct {
    uint64_t magic;          /* +0 */
    uint64_t mask_cookie;    /* +8 */
    uint64_t encoded_pixels; /* +16 */
    uint64_t reserved;       /* +24 */
} SlabDescP2;

typedef struct {
    uint64_t magic;           /* +0 */
    uint64_t arena_base_ptr;  /* +8 */
    uint64_t data_rel_offset; /* +16 */
    uint64_t reserved;        /* +24 */
} SlabDescP3;

/* Internal live slab tracker (NOT exposed via any API; only for integrity checks & frame observer) */
typedef struct {
    void    *raw_alloc;
    size_t   raw_size;
    int      is_mmap;
    uint8_t *pixels_base;
    int      profile_id;
    int      row_stride;
    int      row_prefix;
    uint8_t  xor_byte;
    uint64_t generation;
    int      active_slot;
    void    *desc_obj;
    void    *hub_obj;
} LiveState;

typedef struct {
    uintptr_t start;
    uintptr_t end;
} AddrRange;

#define MAX_POISON_RANGES 64
static AddrRange g_poison_ranges[MAX_POISON_RANGES];
static int g_poison_count = 0;

static HeapAnchor *g_anchor = NULL;
static LiveState g_live;

/* Weird-machine cursor & registers */
static uint8_t *g_cursor = NULL;
static uint64_t g_regs[4] = {0, 0, 0, 0};
static int g_wm_stride = 40;
static int g_wm_prefix = 0;
static uint8_t g_wm_xor = 0x00;

/* Concurrent heap churn threads */
static volatile int g_churn_running = 1;
static volatile int g_churn_active = 1;
static volatile uint64_t g_total_churn_allocs = 0;
static pthread_t g_churn_tids[CHURN_THREADS];
static pthread_mutex_t g_state_mtx = PTHREAD_MUTEX_INITIALIZER;

/* Safe fault recovery for invalid dereferences */
static sigjmp_buf g_segv_env;
static volatile sig_atomic_t g_in_probe = 0;
static volatile sig_atomic_t g_fault_sig = 0;
static volatile uintptr_t g_fault_addr = 0;

static void segv_handler(int sig, siginfo_t *info, void *ucontext) {
    (void)ucontext;
    if (g_in_probe) {
        g_fault_sig = sig;
        g_fault_addr = (uintptr_t)(info ? info->si_addr : NULL);
        siglongjmp(g_segv_env, 1);
    }
    _exit(128 + sig);
}

static const char *fault_sig_reason(void) {
    return (g_fault_sig == SIGBUS) ? "SIGBUS_INVALID_ADDR" : "SIGSEGV_UNMAPPED";
}

static uint64_t rand64(void) {
    uint64_t r = 0;
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    r = ((uint64_t)rand() << 32) ^ ((uint64_t)rand() << 16) ^ (uint64_t)rand() ^ (uint64_t)ts.tv_nsec;
    r ^= r >> 12;
    r ^= r << 25;
    r ^= r >> 27;
    return r * 0x2545F4914F6CDD1DULL;
}

static void *churn_worker(void *arg) {
    int tid = (int)(intptr_t)arg;
    unsigned int seed = (unsigned int)(time(NULL) ^ (getpid() << 8) ^ (tid * 2654435761U));
    void *bag[32];
    memset(bag, 0, sizeof(bag));
    while (g_churn_running) {
        if (!g_churn_active) {
            usleep(2000);
            continue;
        }
        int idx = rand_r(&seed) & 31;
        if (bag[idx]) {
            free(bag[idx]);
            bag[idx] = NULL;
        }
        size_t sz = 64 + (rand_r(&seed) % 8192);
        void *p = malloc(sz);
        if (p) {
            memset(p, 0xA0 + tid, sz < 128 ? sz : 128);
            bag[idx] = p;
            __sync_fetch_and_add(&g_total_churn_allocs, 1);
        }
        usleep(400);
    }
    for (int i = 0; i < 32; i++) {
        if (bag[i]) free(bag[i]);
    }
    return NULL;
}

static void record_poison(uintptr_t s, size_t len) {
    int idx = g_poison_count % MAX_POISON_RANGES;
    g_poison_ranges[idx].start = s;
    g_poison_ranges[idx].end = s + len;
    g_poison_count++;
}

static int is_live_known_addr(uintptr_t addr) {
    if (g_anchor && addr >= (uintptr_t)g_anchor && addr < (uintptr_t)g_anchor + sizeof(HeapAnchor)) return 1;
    if (g_live.raw_alloc && addr >= (uintptr_t)g_live.raw_alloc && addr < (uintptr_t)g_live.raw_alloc + g_live.raw_size) return 1;
    if (g_live.desc_obj && addr >= (uintptr_t)g_live.desc_obj && addr < (uintptr_t)g_live.desc_obj + 64) return 1;
    if (g_live.hub_obj && addr >= (uintptr_t)g_live.hub_obj && addr < (uintptr_t)g_live.hub_obj + 64) return 1;
    return 0;
}

static int is_poisoned_addr(uintptr_t addr) {
    if (is_live_known_addr(addr)) return 0;
    int n = g_poison_count < MAX_POISON_RANGES ? g_poison_count : MAX_POISON_RANGES;
    for (int i = 0; i < n; i++) {
        if (g_poison_ranges[i].start && addr >= g_poison_ranges[i].start && addr < g_poison_ranges[i].end) {
            return 1;
        }
    }
    return 0;
}

static void profile_geom(int prof, int *stride, int *prefix, uint8_t *xorb) {
    switch (prof) {
        case 0: *stride = 40; *prefix = 0; *xorb = 0x00; break;
        case 1: *stride = 48; *prefix = 4; *xorb = 0x00; break;
        case 2: *stride = 64; *prefix = 8; *xorb = 0x00; break;
        case 3: *stride = 56; *prefix = 4; *xorb = 0xFF; break;
        default: *stride = 40; *prefix = 0; *xorb = 0x00; break;
    }
}

static void release_old_live(void) {
    if (g_live.raw_alloc) {
        /* Poison old slab bytes before freeing/unmapping so stale writes fail cleanly */
        uint64_t *q = (uint64_t *)g_live.raw_alloc;
        size_t nq = g_live.raw_size / 8;
        for (size_t i = 0; i < nq; i++) q[i] = POISON_QWORD;
        record_poison((uintptr_t)g_live.raw_alloc, g_live.raw_size);
        if (g_live.is_mmap) {
            munmap(g_live.raw_alloc, g_live.raw_size);
        } else {
            free(g_live.raw_alloc);
        }
        g_live.raw_alloc = NULL;
    }
    if (g_live.desc_obj) {
        record_poison((uintptr_t)g_live.desc_obj, 64);
        free(g_live.desc_obj);
        g_live.desc_obj = NULL;
    }
    if (g_live.hub_obj) {
        record_poison((uintptr_t)g_live.hub_obj, 64);
        free(g_live.hub_obj);
        g_live.hub_obj = NULL;
    }
}

/* Allocate a fresh slab under the specified profile & arena mode (0=malloc, 1=mmap) */
static void setup_layout(int prof, int use_mmap, int do_burst) {
    pthread_mutex_lock(&g_state_mtx);

    /* Burst heap churn to fragment and shift glibc allocations genuinely */
    if (do_burst) {
        void *tmp[256];
        for (int i = 0; i < 256; i++) {
            size_t sz = 128 + (rand() % 16384);
            tmp[i] = malloc(sz);
            if (tmp[i]) memset(tmp[i], (i & 0x7F) | 0x80, 64);
        }
        for (int i = 0; i < 256; i += 2) {
            free(tmp[i]);
            tmp[i] = NULL;
        }
        /* Keep odd chunks briefly while allocating new slab, then free them */
        release_old_live();
        int stride, prefix;
        uint8_t xorb;
        profile_geom(prof, &stride, &prefix, &xorb);
        size_t pad_head = 64 + (rand() % 4096);
        pad_head &= ~15UL;
        size_t data_bytes = (size_t)FRAME_H * (size_t)stride;
        size_t total_sz = pad_head + data_bytes + 128;
        void *raw = NULL;
        if (use_mmap) {
            size_t page_sz = (total_sz + 4095) & ~4095UL;
            raw = mmap(NULL, page_sz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
            total_sz = page_sz;
        } else {
            raw = malloc(total_sz);
        }
        for (int i = 1; i < 256; i += 2) free(tmp[i]);
        if (!raw || raw == MAP_FAILED) {
            pthread_mutex_unlock(&g_state_mtx);
            return;
        }
        memset(raw, xorb, total_sz);
        g_live.raw_alloc = raw;
        g_live.raw_size = total_sz;
        g_live.is_mmap = use_mmap;
        g_live.pixels_base = (uint8_t *)raw + pad_head;
        *(uint64_t *)((uint8_t *)raw) = SLAB_GUARD_HEAD;
        *(uint64_t *)((uint8_t *)raw + total_sz - 8) = SLAB_GUARD_TAIL;
        g_live.profile_id = prof;
        g_live.row_stride = stride;
        g_live.row_prefix = prefix;
        g_live.xor_byte = xorb;
    } else {
        release_old_live();
        int stride, prefix;
        uint8_t xorb;
        profile_geom(prof, &stride, &prefix, &xorb);
        size_t pad_head = 64 + (rand() % 2048);
        pad_head &= ~15UL;
        size_t data_bytes = (size_t)FRAME_H * (size_t)stride;
        size_t total_sz = pad_head + data_bytes + 128;
        void *raw = NULL;
        if (use_mmap) {
            size_t page_sz = (total_sz + 4095) & ~4095UL;
            raw = mmap(NULL, page_sz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
            total_sz = page_sz;
        } else {
            raw = malloc(total_sz);
        }
        memset(raw, xorb, total_sz);
        g_live.raw_alloc = raw;
        g_live.raw_size = total_sz;
        g_live.is_mmap = use_mmap;
        g_live.pixels_base = (uint8_t *)raw + pad_head;
        *(uint64_t *)((uint8_t *)raw) = SLAB_GUARD_HEAD;
        *(uint64_t *)((uint8_t *)raw + total_sz - 8) = SLAB_GUARD_TAIL;
        g_live.profile_id = prof;
        g_live.row_stride = stride;
        g_live.row_prefix = prefix;
        g_live.xor_byte = xorb;
    }

    g_live.generation++;
    /* Pick a new ring slot different from previous */
    int new_slot = (g_live.active_slot + 1 + (rand() % (RING_SLOTS - 1))) % RING_SLOTS;
    g_live.active_slot = new_slot;

    /* Mark all slots stale with decoy values */
    for (int i = 0; i < RING_SLOTS; i++) {
        g_anchor->slots[i].status = SLOT_STALE;
        g_anchor->slots[i].profile_id = (uint32_t)(i % 4);
        g_anchor->slots[i].generation = g_live.generation > 1 ? (g_live.generation - 1 - (i % 2)) : 0;
        g_anchor->slots[i].cookie = rand64();
        g_anchor->slots[i].desc_field = POISON_QWORD ^ ((uint64_t)i << 8);
        g_anchor->slots[i].checksum = 0xBAD00000ULL | (uint64_t)i;
    }

    RingSlot *s = &g_anchor->slots[new_slot];
    s->status = SLOT_ACTIVE;
    s->profile_id = (uint32_t)prof;
    s->generation = g_live.generation;
    s->cookie = rand64();

    if (prof == 0) {
        SlabDescP0 *d0 = (SlabDescP0 *)calloc(1, sizeof(SlabDescP0));
        d0->magic = DESC_MAGIC_P0;
        d0->pad0 = g_live.generation;
        d0->pad1 = 0x1122334455667788ULL;
        d0->pixels_ptr = (uint64_t)(uintptr_t)g_live.pixels_base;
        g_live.desc_obj = d0;
        s->desc_field = (uint64_t)(uintptr_t)d0;
    } else if (prof == 1) {
        SlabDescP1 *d1 = (SlabDescP1 *)calloc(1, sizeof(SlabDescP1));
        d1->magic = DESC_MAGIC_P1;
        d1->inner_cookie = rand64();
        d1->reserved = g_live.generation;
        d1->flags = 0x00010030ULL;
        d1->encoded_pixels = ((uint64_t)(uintptr_t)g_live.pixels_base) ^ d1->inner_cookie;
        g_live.desc_obj = d1;
        s->desc_field = ((uint64_t)(uintptr_t)d1) ^ s->cookie;
    } else if (prof == 2) {
        SlabDescP2 *d2 = (SlabDescP2 *)calloc(1, sizeof(SlabDescP2));
        d2->magic = DESC_MAGIC_P2;
        d2->mask_cookie = rand64();
        d2->encoded_pixels = ((uint64_t)(uintptr_t)g_live.pixels_base) ^ d2->mask_cookie;
        d2->reserved = g_live.generation;
        ArenaHubP2 *h2 = (ArenaHubP2 *)calloc(1, sizeof(ArenaHubP2));
        h2->magic = HUB_MAGIC_P2;
        h2->epoch = g_live.generation;
        h2->desc_ptr = (uint64_t)(uintptr_t)d2;
        h2->reserved = 0x2222222222222222ULL;
        g_live.desc_obj = d2;
        g_live.hub_obj = h2;
        s->desc_field = (uint64_t)(uintptr_t)h2;
    } else {
        SlabDescP3 *d3 = (SlabDescP3 *)calloc(1, sizeof(SlabDescP3));
        d3->magic = DESC_MAGIC_P3;
        d3->arena_base_ptr = (uint64_t)(uintptr_t)g_live.raw_alloc;
        d3->data_rel_offset = (uint64_t)((uintptr_t)g_live.pixels_base - (uintptr_t)g_live.raw_alloc);
        d3->reserved = g_live.generation;
        g_live.desc_obj = d3;
        s->desc_field = ((uint64_t)(uintptr_t)d3) ^ s->cookie;
    }

    s->checksum = s->generation ^ s->desc_field ^ 0x5A5A5A5AULL;
    g_anchor->active_gen = (uint32_t)g_live.generation;
    g_anchor->churn_ops = (uint32_t)g_total_churn_allocs;

    pthread_mutex_unlock(&g_state_mtx);
}

static int hex_val(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return 10 + (c - 'a');
    if (c >= 'A' && c <= 'F') return 10 + (c - 'A');
    return -1;
}

static void print_hex(const uint8_t *buf, size_t n) {
    static const char hx[] = "0123456789abcdef";
    for (size_t i = 0; i < n; i++) {
        putchar(hx[buf[i] >> 4]);
        putchar(hx[buf[i] & 15]);
    }
}

/* Safe memory read of len bytes from addr */
static int safe_read(uintptr_t addr, uint8_t *out, size_t len) {
    if (addr < 0x10000ULL) return -1;
    if (is_poisoned_addr(addr)) return -2;
    g_in_probe = 1;
    if (sigsetjmp(g_segv_env, 1) != 0) {
        g_in_probe = 0;
        return -3; /* SIGSEGV */
    }
    memcpy(out, (const void *)addr, len);
    g_in_probe = 0;
    return 0;
}

static int safe_read_u64(uintptr_t addr, uint64_t *val) {
    uint8_t tmp[8];
    int rc = safe_read(addr, tmp, 8);
    if (rc != 0) return rc;
    memcpy(val, tmp, 8);
    return 0;
}

/* Check if [addr, addr + len) lies inside the active pixels buffer */
static int check_write_target(uintptr_t addr, size_t len) {
    if (addr < 0x10000ULL) return -3; /* NULL/low unmapped */
    if (is_poisoned_addr(addr)) return -2; /* UAF poisoned slab */
    uintptr_t p0 = (uintptr_t)g_live.pixels_base;
    uintptr_t p1 = p0 + (uintptr_t)FRAME_H * (uintptr_t)g_live.row_stride;
    if (addr >= p0 && (addr + len) <= p1) return 0; /* Valid live framebuffer */
    return -4; /* Wrong heap object / out-of-bounds */
}

int main(int argc, char **argv) {
    int init_prof = 0;
    if (argc > 1) init_prof = atoi(argv[1]) & 3;

    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    srand((unsigned int)(ts.tv_nsec ^ (getpid() * 31337)));

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = segv_handler;
    sa.sa_flags = SA_SIGINFO;
    sigaction(SIGSEGV, &sa, NULL);
    sigaction(SIGBUS, &sa, NULL);

    /* Random heap padding before allocating anchor so anchor address varies per run */
    size_t pre_pad = 128 + (rand() % 16384);
    void *pad_blk = malloc(pre_pad);
    if (pad_blk) memset(pad_blk, 0x55, 64);

    g_anchor = (HeapAnchor *)calloc(1, sizeof(HeapAnchor));
    g_anchor->magic = ANCHOR_MAGIC;
    g_anchor->pid = (uint64_t)getpid();
    memset(&g_live, 0, sizeof(g_live));
    g_live.active_slot = rand() % RING_SLOTS;

    setup_layout(init_prof, 0, 0);
    g_cursor = (uint8_t *)g_anchor;

    for (int i = 0; i < CHURN_THREADS; i++) {
        pthread_create(&g_churn_tids[i], NULL, churn_worker, (void *)(intptr_t)i);
    }

    setvbuf(stdout, NULL, _IOLBF, 0);
    printf("READY pid=%d anchor=0x%lx pie_main=0x%lx aslr=active\n",
           (int)getpid(), (unsigned long)(uintptr_t)g_anchor, (unsigned long)(uintptr_t)&main);

    static char line[32768];
    while (fgets(line, sizeof(line), stdin)) {
        size_t L = strlen(line);
        while (L > 0 && (line[L - 1] == '\n' || line[L - 1] == '\r')) line[--L] = '\0';
        if (L == 0) continue;

        if (strcmp(line, "QUIT") == 0) {
            printf("BYE\n");
            break;
        } else if (strncmp(line, "DISRUPT ", 8) == 0) {
            /* DISRUPT <kind> <prof> <use_mmap> */
            char kind[32] = {0};
            int prof = 0, use_mmap = 0;
            if (sscanf(line + 8, "%31s %d %d", kind, &prof, &use_mmap) >= 1) {
                int burst = (strcmp(kind, "HEAP_BURST") == 0 || strcmp(kind, "SLAB_MIGRATE") == 0);
                setup_layout(prof & 3, use_mmap ? 1 : 0, burst);
                printf("OK DISRUPT kind=%s gen=%lu churn=%lu\n",
                       kind, (unsigned long)g_live.generation, (unsigned long)g_total_churn_allocs);
            } else {
                printf("ERR BAD_DISRUPT\n");
            }
        } else if (strncmp(line, "INSPECT ", 8) == 0) {
            /* INSPECT <ANCHOR|CUR> <offset> <len> */
            char base[16] = {0};
            long off = 0;
            int len = 0;
            if (sscanf(line + 8, "%15s %ld %d", base, &off, &len) == 3 && len > 0 && len <= 1024) {
                uintptr_t start = (strcmp(base, "ANCHOR") == 0 ? (uintptr_t)g_anchor : (uintptr_t)g_cursor) + (uintptr_t)off;
                uint8_t buf[1024];
                int rc = safe_read(start, buf, (size_t)len);
                if (rc == 0) {
                    printf("DATA addr=0x%lx len=%d hex=", (unsigned long)start, len);
                    print_hex(buf, (size_t)len);
                    putchar('\n');
                } else {
                    printf("FAULT code=%d addr=0x%lx reason=%s\n",
                           rc, (unsigned long)(rc == -3 ? g_fault_addr : start),
                           rc == -2 ? "POISONED_FREED_SLAB" : (rc == -3 ? fault_sig_reason() : "INVALID_ADDR"));
                }
            } else {
                printf("ERR BAD_INSPECT\n");
            }
        } else if (strcmp(line, "RESET_CURSOR") == 0) {
            g_cursor = (uint8_t *)g_anchor;
            memset(g_regs, 0, sizeof(g_regs));
            printf("OK CUR=0x%lx\n", (unsigned long)(uintptr_t)g_cursor);
        } else if (strncmp(line, "ADD_CUR ", 8) == 0) {
            long delta = strtol(line + 8, NULL, 0);
            g_cursor += delta;
            printf("OK CUR=0x%lx\n", (unsigned long)(uintptr_t)g_cursor);
        } else if (strncmp(line, "LOAD_REG ", 9) == 0) {
            int r = 0;
            long off = 0;
            if (sscanf(line + 9, "%d %ld", &r, &off) == 2 && r >= 0 && r < 4) {
                uint64_t val = 0;
                uintptr_t addr = (uintptr_t)g_cursor + (uintptr_t)off;
                int rc = safe_read_u64(addr, &val);
                if (rc == 0) {
                    g_regs[r] = val;
                    printf("OK R%d=0x%lx\n", r, (unsigned long)val);
                } else {
                    printf("FAULT code=%d addr=0x%lx reason=%s\n",
                           rc, (unsigned long)(rc == -3 ? g_fault_addr : addr),
                           rc == -2 ? "POISONED_FREED_SLAB" : fault_sig_reason());
                }
            } else {
                printf("ERR BAD_LOAD_REG\n");
            }
        } else if (strncmp(line, "DEREF_CUR ", 10) == 0) {
            long off = strtol(line + 10, NULL, 0);
            uint64_t ptr = 0;
            uintptr_t addr = (uintptr_t)g_cursor + (uintptr_t)off;
            int rc = safe_read_u64(addr, &ptr);
            if (rc == 0) {
                g_cursor = (uint8_t *)(uintptr_t)ptr;
                printf("OK CUR=0x%lx\n", (unsigned long)ptr);
            } else {
                printf("FAULT code=%d addr=0x%lx reason=%s\n",
                       rc, (unsigned long)(rc == -3 ? g_fault_addr : addr),
                       rc == -2 ? "POISONED_FREED_SLAB" : fault_sig_reason());
            }
        } else if (strncmp(line, "DEREF_XOR ", 10) == 0) {
            long off = 0;
            int r = 0;
            if (sscanf(line + 10, "%ld %d", &off, &r) == 2 && r >= 0 && r < 4) {
                uint64_t raw = 0;
                uintptr_t addr = (uintptr_t)g_cursor + (uintptr_t)off;
                int rc = safe_read_u64(addr, &raw);
                if (rc == 0) {
                    uint64_t ptr = raw ^ g_regs[r];
                    g_cursor = (uint8_t *)(uintptr_t)ptr;
                    printf("OK CUR=0x%lx\n", (unsigned long)ptr);
                } else {
                    printf("FAULT code=%d addr=0x%lx reason=%s\n",
                           rc, (unsigned long)(rc == -3 ? g_fault_addr : addr),
                           rc == -2 ? "POISONED_FREED_SLAB" : fault_sig_reason());
                }
            } else {
                printf("ERR BAD_DEREF_XOR\n");
            }
        } else if (strncmp(line, "DEREF_ADD ", 10) == 0) {
            long off = 0;
            int r = 0;
            if (sscanf(line + 10, "%ld %d", &off, &r) == 2 && r >= 0 && r < 4) {
                uint64_t base = 0;
                uintptr_t addr = (uintptr_t)g_cursor + (uintptr_t)off;
                int rc = safe_read_u64(addr, &base);
                if (rc == 0) {
                    uint64_t ptr = base + g_regs[r];
                    g_cursor = (uint8_t *)(uintptr_t)ptr;
                    printf("OK CUR=0x%lx\n", (unsigned long)ptr);
                } else {
                    printf("FAULT code=%d addr=0x%lx reason=%s\n",
                           rc, (unsigned long)(rc == -3 ? g_fault_addr : addr),
                           rc == -2 ? "POISONED_FREED_SLAB" : fault_sig_reason());
                }
            } else {
                printf("ERR BAD_DEREF_ADD\n");
            }
        } else if (strncmp(line, "SET_GEOM ", 9) == 0) {
            int st = 40, pr = 0;
            unsigned int xb = 0;
            if (sscanf(line + 9, "%d %d %x", &st, &pr, &xb) == 3 && st >= 40 && st <= 128 && pr >= 0 && pr <= st - 40) {
                g_wm_stride = st;
                g_wm_prefix = pr;
                g_wm_xor = (uint8_t)(xb & 0xFF);
                printf("OK GEOM stride=%d prefix=%d xor=0x%02x\n", g_wm_stride, g_wm_prefix, g_wm_xor);
            } else {
                printf("ERR BAD_GEOM\n");
            }
        } else if (strncmp(line, "WRITE_FRAME ", 12) == 0) {
            const char *hx = line + 12;
            if ((int)strlen(hx) != FRAME_BYTES * 2) {
                printf("ERR BAD_FRAME_LEN\n");
                continue;
            }
            /* Validate cursor address against live slab & poison table */
            uintptr_t dst_base = (uintptr_t)g_cursor;
            size_t span = (size_t)(FRAME_H - 1) * (size_t)g_wm_stride + (size_t)g_wm_prefix + ROW_BYTES;
            int chk = check_write_target(dst_base, span);
            if (chk != 0) {
                printf("FAULT code=%d addr=0x%lx reason=%s\n",
                       chk, (unsigned long)dst_base,
                       chk == -2 ? "POISONED_FREED_SLAB" :
                       (chk == -3 ? "SIGSEGV_UNMAPPED" : "WRONG_HEAP_OBJECT"));
                continue;
            }
            /* Perform genuine byte-by-byte memory writes through cursor + geom */
            uint8_t row_buf[ROW_BYTES];
            int bad = 0;
            for (int y = 0; y < FRAME_H; y++) {
                for (int x = 0; x < ROW_BYTES; x++) {
                    int hi = hex_val(hx[(y * ROW_BYTES + x) * 2]);
                    int lo = hex_val(hx[(y * ROW_BYTES + x) * 2 + 1]);
                    if (hi < 0 || lo < 0) { bad = 1; break; }
                    row_buf[x] = (uint8_t)(((hi << 4) | lo) ^ g_wm_xor);
                }
                if (bad) break;
                memcpy(g_cursor + (size_t)y * (size_t)g_wm_stride + (size_t)g_wm_prefix, row_buf, ROW_BYTES);
            }
            if (bad) {
                printf("ERR BAD_HEX\n");
            } else {
                /* Return geometry match diagnostic via readback checksum (no address leak) */
                int geom_ok = (dst_base == (uintptr_t)g_live.pixels_base &&
                               g_wm_stride == g_live.row_stride &&
                               g_wm_prefix == g_live.row_prefix &&
                               g_wm_xor == g_live.xor_byte);
                printf("OK WROTE bytes=%d cur=0x%lx geom_match=%d churn=%lu\n",
                       FRAME_BYTES, (unsigned long)dst_base, geom_ok, (unsigned long)g_total_churn_allocs);
            }
        } else if (strcmp(line, "SNAPSHOT") == 0) {
            /* Read-only observer: extract what is currently in the live FrameSlab */
            pthread_mutex_lock(&g_state_mtx);
            uint8_t out[FRAME_BYTES];
            for (int y = 0; y < FRAME_H; y++) {
                const uint8_t *src = g_live.pixels_base + (size_t)y * (size_t)g_live.row_stride + (size_t)g_live.row_prefix;
                for (int x = 0; x < ROW_BYTES; x++) {
                    out[y * ROW_BYTES + x] = src[x] ^ g_live.xor_byte;
                }
            }
            printf("FRAME pid=%d gen=%lu prof=%d region=%s slab=0x%lx hex=",
                   (int)getpid(), (unsigned long)g_live.generation, g_live.profile_id,
                   g_live.is_mmap ? "mmap" : "heap", (unsigned long)(uintptr_t)g_live.pixels_base);
            print_hex(out, FRAME_BYTES);
            putchar('\n');
            pthread_mutex_unlock(&g_state_mtx);
        } else {
            printf("ERR UNKNOWN_CMD\n");
        }
    }

    g_churn_running = 0;
    for (int i = 0; i < CHURN_THREADS; i++) pthread_join(g_churn_tids[i], NULL);
    release_old_live();
    free(g_anchor);
    free(pad_blk);
    return 0;
}
