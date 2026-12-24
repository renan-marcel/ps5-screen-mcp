/* SPDX-License-Identifier: GPL-3.0-only */
#include "capture_backend.h"
#include "photo_watcher.h"
#include "protocol.h"

#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/param.h>
#include <sys/proc.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/sysctl.h>
#include <sys/types.h>
#include <sys/user.h>
#include <time.h>
#include <unistd.h>

#include <ps5/kernel.h>
#include <ps5/klog.h>

/*
 * Standalone hardware frame capture backend using libSceAvcap2.sprx +
 * libSceResourceArbitrator.sprx (verified on PS5 firmware 13.60).
 *
 * Key properties:
 * - Zero UI popups (no virtual controller / no "Who's using this controller?")
 * - Zero process injection, zero ucred/rootdir mutation
 * - Captures composited screen (Home UI and active games) as 1080p H.264 IDR
 * - Releases hardware encoder and ResourceArbitrator immediately after 1 frame
 */

#define SELF_PROC_NAME           "ps5-shotd.elf"
#define AVCAP_RESOURCE_2K        180
#define AVCAP_ERR_AGAIN          ((int)0x81950002U)
#define AVCAP_ERR_NOT_ACTIVE     ((int)0x81950008U)
#define AVCAP_RECORD_CAPACITY    0x300
#define AVCAP_FRAME_BUFFER_BYTES (2U * 1024U * 1024U)
#define RA_MODULE_WINDOW         0x100000

struct notify_request {
    char unused[45];
    char message[3075];
};

extern int sceKernelSendNotificationRequest(int, struct notify_request *, size_t, int);
extern int sceKernelLoadStartModule(const char *path,
                                    size_t args,
                                    const void *argp,
                                    uint32_t flags,
                                    const void *opt,
                                    int *res);

typedef int (*ra_register_fn)(int id, int (*cb)(int, int, const uint8_t *), void *user);
typedef int (*ra_unregister_fn)(int id);
typedef int (*ra_request_fn)(int id, const char *state, void *data, int pid);
typedef int (*ra_list_fn)(int32_t active[32]);

typedef int (*avcap_init_fn)(void);
typedef int (*avcap_terminate_fn)(void);
typedef int (*avcap_get_mode_fn)(int *mode);
typedef int (*avcap_open_video_fn)(intptr_t *handle, const void *config, uint8_t flag);
typedef int (*avcap_handle_fn)(intptr_t handle);
typedef int (*avcap_headers_fn)(intptr_t handle, void *nal_buf);
typedef int (*avcap_read_video_fn)(intptr_t handle,
                                   void *buf,
                                   size_t cap,
                                   void *desc,
                                   uint32_t flags);

typedef struct avcap_api {
    bool     initialized;
    bool     photo_root_ok;
    bool     ready;

    uint32_t mod_ipmi;
    uint32_t mod_avcap;
    uint32_t mod_ra;
    intptr_t ra_base;

    ra_register_fn      ra_register;
    ra_unregister_fn    ra_unregister;
    ra_request_fn       ra_request;
    ra_list_fn          ra_list;

    avcap_init_fn       av_init;
    avcap_terminate_fn  av_terminate;
    avcap_get_mode_fn   av_get_mode;
    avcap_open_video_fn av_open_video;
    avcap_handle_fn     av_start;
    avcap_handle_fn     av_stop;
    avcap_handle_fn     av_close;
    avcap_headers_fn    av_headers;
    avcap_read_video_fn av_read_video;
} avcap_api_t;

static avcap_api_t g_api;

/* ResourceArbitrator async grant callback state (process-lifetime atomics) */
static atomic_int g_ra_granted = 0;
static atomic_int g_ra_revoked = 0;
static atomic_int g_ra_refused = 0;
static atomic_int g_ra_refused_val = -1;

void
capture_backend_notify(const char *msg) {
    static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
    static struct notify_request req;
    if (!msg) {
        return;
    }
    pthread_mutex_lock(&lock);
    memset(&req, 0, sizeof(req));
    snprintf(req.message, sizeof(req.message), "%s", msg);
    (void)sceKernelSendNotificationRequest(0, &req, sizeof(req), 0);
    pthread_mutex_unlock(&lock);
}

void
capture_backend_replace_previous(void) {
    int mib[4] = {CTL_KERN, KERN_PROC, KERN_PROC_PROC, 0};
    pid_t self = getpid();
    size_t size = 0;

    (void)syscall(SYS_thr_set_name, -1, SELF_PROC_NAME);

    if (sysctl(mib, 4, NULL, &size, NULL, 0) != 0 || size == 0) {
        return;
    }
    size += 16 * sizeof(struct kinfo_proc);
    char *buf = (char *)malloc(size);
    if (!buf) {
        return;
    }
    if (sysctl(mib, 4, buf, &size, NULL, 0) == 0) {
        for (char *p = buf; p + sizeof(struct kinfo_proc) <= buf + size; ) {
            const struct kinfo_proc *ki = (const struct kinfo_proc *)p;
            if (ki->ki_structsize <= 0) {
                break;
            }
            p += ki->ki_structsize;
            if (ki->ki_stat == SZOMB || ki->ki_pid <= 1 || ki->ki_pid == self) {
                continue;
            }
            if (strncmp(ki->ki_comm, SELF_PROC_NAME, sizeof(ki->ki_comm)) == 0 ||
                strncmp(ki->ki_tdname, SELF_PROC_NAME, sizeof(ki->ki_tdname)) == 0) {
                (void)kill(ki->ki_pid, SIGTERM);
            }
        }
    }
    free(buf);
}

static int
ra_event_callback(int id, int event, const uint8_t *data) {
    if (id != AVCAP_RESOURCE_2K) {
        return 0;
    }
    if (event == 1 && data != NULL) {
        if (data[0] == 1) {
            atomic_store(&g_ra_granted, 1);
        } else {
            atomic_store(&g_ra_refused_val, (int)data[0]);
            atomic_store(&g_ra_refused, 1);
        }
    } else if (event == 2) {
        atomic_store(&g_ra_revoked, 1);
        atomic_store(&g_ra_granted, 0);
    }
    return 0;
}

static uint64_t
monotonic_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0;
    }
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000L);
}

static uint64_t
monotonic_us(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0;
    }
    return (uint64_t)ts.tv_sec * 1000000ULL + (uint64_t)(ts.tv_nsec / 1000L);
}

static void
put_u32(uint8_t *p, size_t off, uint32_t v) {
    memcpy(p + off, &v, sizeof(v));
}

static void
put_u64(uint8_t *p, size_t off, uint64_t v) {
    memcpy(p + off, &v, sizeof(v));
}

static uint32_t
load_system_module(const char *name) {
    uint32_t handle = 0;
    if (kernel_dynlib_handle(-1, name, &handle) == 0 && handle != 0) {
        return handle;
    }
    char path[160];
    int mod_res = 0;
    snprintf(path, sizeof(path), "/system/common/lib/%s", name);
    int rc = sceKernelLoadStartModule(path, 0, NULL, 0, NULL, &mod_res);
    klog_printf("[ps5-shotd] load %s rc=0x%x res=0x%x\n",
                name,
                (unsigned int)rc,
                (unsigned int)mod_res);
    if (kernel_dynlib_handle(-1, name, &handle) == 0 && handle != 0) {
        return handle;
    }
    return 0;
}

static void *
resolve_ra_nid(uint32_t ra_handle, intptr_t ra_base, const char *nid) {
    intptr_t addr = kernel_dynlib_resolve(-1, ra_handle, nid);
    if (!addr || !ra_base) {
        return NULL;
    }
    intptr_t rel = addr - ra_base;
    if (rel <= 0 || rel >= RA_MODULE_WINDOW) {
        return NULL;
    }
    return (void *)addr;
}

static int
resolve_all_apis(void) {
    if (g_api.ready) {
        return 0;
    }

    g_api.mod_ipmi = load_system_module("libSceIpmi.sprx");
    g_api.mod_avcap = load_system_module("libSceAvcap2.sprx");
    g_api.mod_ra = load_system_module("libSceResourceArbitrator.sprx");
    if (!g_api.mod_ipmi || !g_api.mod_avcap || !g_api.mod_ra) {
        return -1;
    }

    g_api.ra_base = kernel_dynlib_mapbase_addr(-1, g_api.mod_ra);
    if (!g_api.ra_base) {
        return -1;
    }

    /* Verified ResourceArbitrator export NIDs */
    g_api.ra_register =
        (ra_register_fn)resolve_ra_nid(g_api.mod_ra, g_api.ra_base, "kJvjeet+f9I");
    g_api.ra_unregister =
        (ra_unregister_fn)resolve_ra_nid(g_api.mod_ra, g_api.ra_base, "LqmYZGB-UEQ");
    g_api.ra_request =
        (ra_request_fn)resolve_ra_nid(g_api.mod_ra, g_api.ra_base, "CYjfezkWcaE");
    g_api.ra_list =
        (ra_list_fn)resolve_ra_nid(g_api.mod_ra, g_api.ra_base, "fBX+DBOwNis");

    if (!g_api.ra_register || !g_api.ra_unregister || !g_api.ra_request || !g_api.ra_list) {
        return -1;
    }

    /* libSceAvcap2 exports by symbol name */
    g_api.av_init =
        (avcap_init_fn)kernel_dynlib_dlsym(-1, g_api.mod_avcap, "sceAvcap2Initialize");
    g_api.av_terminate =
        (avcap_terminate_fn)kernel_dynlib_dlsym(-1, g_api.mod_avcap, "sceAvcap2Terminate");
    g_api.av_get_mode =
        (avcap_get_mode_fn)kernel_dynlib_dlsym(-1, g_api.mod_avcap, "sceAvcap2GetVideoOutMode");
    g_api.av_open_video =
        (avcap_open_video_fn)kernel_dynlib_dlsym(-1, g_api.mod_avcap, "sceAvcap2OpenVideo");
    g_api.av_start =
        (avcap_handle_fn)kernel_dynlib_dlsym(-1, g_api.mod_avcap, "sceAvcap2Start");
    g_api.av_stop =
        (avcap_handle_fn)kernel_dynlib_dlsym(-1, g_api.mod_avcap, "sceAvcap2Stop");
    g_api.av_close =
        (avcap_handle_fn)kernel_dynlib_dlsym(-1, g_api.mod_avcap, "sceAvcap2Close");
    g_api.av_headers = (avcap_headers_fn)kernel_dynlib_dlsym(
        -1, g_api.mod_avcap, "sceAvcap2GetNonVclNalUnitStream");
    g_api.av_read_video =
        (avcap_read_video_fn)kernel_dynlib_dlsym(-1, g_api.mod_avcap, "sceAvcap2ReadVideo");

    if (!g_api.av_init || !g_api.av_terminate || !g_api.av_get_mode ||
        !g_api.av_open_video || !g_api.av_start || !g_api.av_stop ||
        !g_api.av_close || !g_api.av_headers || !g_api.av_read_video) {
        return -1;
    }

    g_api.ready = true;
    return 0;
}

static ptrdiff_t
avcap_record_shift(uint32_t fw) {
    if (fw < 0x10000000U) {
        return -0x20;
    }
    if (fw < 0x11000000U) {
        return -0x18;
    }
    if (fw >= 0x13400000U && fw < 0x14000000U) {
        return 8;
    }
    return 0;
}

static void
build_h264_1080p_config(uint8_t *p, uint32_t video_out_mode, uint32_t fw) {
    static const struct {
        size_t   at;
        uint64_t size;
    } k_headers[] = {
        {0x000, 0x2e0}, {0x008, 0x28}, {0x030, 0x58}, {0x038, 0x18},
        {0x050, 0x10},  {0x088, 0x30}, {0x0b8, 0xe0}, {0x0c0, 0x20},
        {0x0e0, 0x20},  {0x100, 0x20}, {0x120, 0x18}, {0x1e8, 0xf8},
        {0x1f0, 0x28},  {0x218, 0x88}, {0x2a8, 0x10},
    };

    const ptrdiff_t shift = avcap_record_shift(fw);
    memset(p, 0, AVCAP_RECORD_CAPACITY);

    for (size_t i = 0; i < sizeof(k_headers) / sizeof(k_headers[0]); ++i) {
        size_t at = k_headers[i].at;
        if (shift < 0 && at > 0xb8 && at < 0x198) {
            continue;
        }
        size_t dst_off = (at >= 0x198) ? (size_t)((ptrdiff_t)at + shift) : at;
        uint64_t sz = (at == 0 || at == 0xb8)
                          ? (uint64_t)((ptrdiff_t)k_headers[i].size + shift)
                          : k_headers[i].size;
        put_u64(p, dst_off, sz);
    }

    const uint32_t average_bps = 15000000U;
    const uint32_t peak_bps = 20000000U;

    put_u32(p, 0x10, 0);                  /* source kind: standard video */
    put_u32(p, 0x14, 2);                  /* purpose: Remote Play */
    put_u32(p, 0x18, 4);                  /* resolution: 4 = 1920x1080 */
    put_u32(p, 0x1c, 1);                  /* timing: 1 = 60 fps */
    put_u32(p, 0x20, 0);                  /* 8-bit SDR */
    put_u32(p, 0x24, 0);                  /* codec: 0 = H.264 */
    put_u32(p, 0x28, AVCAP_RESOURCE_2K);  /* resource arbitrator ID 180 */
    put_u32(p, 0x94, 60U);                /* IDR interval */

    if (shift >= 0) {
        put_u32(p, 0xc8, average_bps);
        put_u32(p, 0xcc, peak_bps);
        put_u32(p, 0xd0, (uint32_t)(((uint64_t)peak_bps * 1001ULL) / 60000ULL));
    } else {
        size_t qp_off = (shift == -0x20) ? 0x160 : 0x178;
        put_u32(p, qp_off, 22U);
        put_u32(p, qp_off + 4, 24U);
    }

    put_u32(p, (size_t)(0x2a0 + shift), video_out_mode);
    put_u32(p, (size_t)(0x2a4 + shift), 2U); /* composited screen, including Home UI */
    put_u32(p, (size_t)(0x2b0 + shift), 1U);
    p[(size_t)(0x2b4 + shift)] = 1;
}

static bool
annexb_has_nal_type(const uint8_t *data, size_t len, uint8_t nal_type) {
    for (size_t i = 0; i + 4 < len; ++i) {
        if (data[i] != 0 || data[i + 1] != 0) {
            continue;
        }
        if (data[i + 2] == 1 && (data[i + 3] & 0x1FU) == nal_type) {
            return true;
        }
        if (i + 5 < len && data[i + 2] == 0 && data[i + 3] == 1 &&
            (data[i + 4] & 0x1FU) == nal_type) {
            return true;
        }
    }
    return false;
}

static int
extract_h264_headers(intptr_t handle, uint8_t *dst, size_t cap) {
    uint8_t nal[0x1a8];
    memset(nal, 0, sizeof(nal));
    put_u64(nal, 0, sizeof(nal));

    int rc = g_api.av_headers(handle, nal);
    if (rc != 0) {
        return rc < 0 ? rc : -1;
    }

    static const size_t k_offsets[2] = {0x10, 0x98}; /* SPS, PPS */
    size_t used = 0;
    for (size_t i = 0; i < 2; ++i) {
        uint64_t n = 0;
        memcpy(&n, nal + k_offsets[i], sizeof(n));
        if (n == 0) {
            continue;
        }
        if (n > 0x80 || used + 4 + (size_t)n > cap) {
            return -1;
        }
        dst[used++] = 0x00;
        dst[used++] = 0x00;
        dst[used++] = 0x00;
        dst[used++] = 0x01;
        memcpy(dst + used, nal + k_offsets[i] + 8, (size_t)n);
        used += (size_t)n;
    }
    return (int)used;
}

void
capture_backend_format_fw(char *out_buf, size_t out_size) {
    uint32_t fw = kernel_get_fw_version();
    unsigned int major = (fw >> 24) & 0xFFU;
    unsigned int minor = (fw >> 16) & 0xFFU;
    snprintf(out_buf, out_size, "fw=%x.%02x(0x%08x)", major, minor, fw);
}

int
capture_backend_init(void) {
    if (g_api.initialized) {
        return 0;
    }

    struct stat st;
    g_api.photo_root_ok = (stat(PS5_PHOTO_ROOT, &st) == 0 && S_ISDIR(st.st_mode));
    (void)resolve_all_apis();
    g_api.initialized = true;
    return 0;
}

void
capture_backend_shutdown(void) {
    g_api.initialized = false;
}

int
capture_backend_probe(char *out_buf, size_t out_size) {
    char fw_buf[48];
    char active_buf[128] = "none";
    int video_mode = 0;
    int mode_rc = -1;
    int list_rc = -1;

    struct stat st;
    g_api.photo_root_ok = (stat(PS5_PHOTO_ROOT, &st) == 0 && S_ISDIR(st.st_mode));
    (void)resolve_all_apis();

    if (g_api.ra_list != NULL) {
        int32_t active[32] = {0};
        list_rc = g_api.ra_list(active);
        if (list_rc == 0) {
            size_t pos = 0;
            active_buf[0] = '\0';
            for (size_t i = 0; i < 32; ++i) {
                if (active[i] != 0 && pos < sizeof(active_buf) - 1) {
                    pos += (size_t)snprintf(active_buf + pos,
                                            sizeof(active_buf) - pos,
                                            "%s%d",
                                            pos ? "," : "",
                                            active[i]);
                }
            }
            if (active_buf[0] == '\0') {
                snprintf(active_buf, sizeof(active_buf), "none");
            }
        }
    }

    if (g_api.av_get_mode != NULL) {
        mode_rc = g_api.av_get_mode(&video_mode);
    }

    capture_backend_format_fw(fw_buf, sizeof(fw_buf));
    snprintf(out_buf,
             out_size,
             "%s backend=avcap2 photo_ok=%d ready=%d "
             "mod_ipmi=0x%x mod_avcap=0x%x mod_ra=0x%x "
             "ra_offs=0x%lx,0x%lx,0x%lx,0x%lx "
             "ra_list(rc=0x%x)=%s mode(rc=0x%x)=0x%x",
             fw_buf,
             g_api.photo_root_ok ? 1 : 0,
             g_api.ready ? 1 : 0,
             g_api.mod_ipmi,
             g_api.mod_avcap,
             g_api.mod_ra,
             g_api.ra_register ? (unsigned long)((intptr_t)g_api.ra_register - g_api.ra_base) : 0UL,
             g_api.ra_unregister ? (unsigned long)((intptr_t)g_api.ra_unregister - g_api.ra_base) : 0UL,
             g_api.ra_request ? (unsigned long)((intptr_t)g_api.ra_request - g_api.ra_base) : 0UL,
             g_api.ra_list ? (unsigned long)((intptr_t)g_api.ra_list - g_api.ra_base) : 0UL,
             (unsigned int)list_rc,
             active_buf,
             (unsigned int)mode_rc,
             (unsigned int)video_mode);
    return 0;
}

typedef struct avcap_session {
    intptr_t handle;
    int      video_mode;
    bool     registered;
    bool     requested;
    bool     av_initialized;
    bool     opened;
    bool     started;
    uint8_t *frame_buf;
    uint8_t  headers[512];
    int      headers_len;
} avcap_session_t;

static void
avcap_session_close(avcap_session_t *s) {
    if (!s) {
        return;
    }
    if (s->started) {
        (void)g_api.av_stop(s->handle);
    }
    if (s->opened) {
        (void)g_api.av_close(s->handle);
    }
    if (s->av_initialized) {
        (void)g_api.av_terminate();
    }
    if (s->requested) {
        (void)g_api.ra_request(AVCAP_RESOURCE_2K, "STOP", NULL, (int)getpid());
    }
    if (s->registered) {
        (void)g_api.ra_unregister(AVCAP_RESOURCE_2K);
    }
    free(s->frame_buf);
    memset(s, 0, sizeof(*s));
}

static uint32_t
avcap_session_open(avcap_session_t *s,
                   uint64_t deadline_ms,
                   char *detail_buf,
                   size_t detail_size) {
    uint32_t status = SHOT_ERR_INTERNAL;
    int rc;

    memset(s, 0, sizeof(*s));

    if (!g_api.initialized) {
        capture_backend_init();
    }
    if (!g_api.ready && resolve_all_apis() != 0) {
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "avcap2/ra symbols unresolved (run PROBE)");
        }
        return SHOT_ERR_CAPTURE_UNAVAILABLE;
    }

    s->frame_buf = (uint8_t *)malloc(AVCAP_FRAME_BUFFER_BYTES);
    if (!s->frame_buf) {
        return SHOT_ERR_INTERNAL;
    }

    for (int attempt = 0; attempt < 40; ++attempt) {
        int32_t active[32] = {0};
        rc = g_api.ra_list(active);
        if (rc != 0) {
            status = (uint32_t)rc;
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "ra_list rc=0x%08x", status);
            }
            goto fail;
        }
        bool busy = false;
        for (size_t i = 0; i < 32; ++i) {
            if (active[i] == AVCAP_RESOURCE_2K) {
                busy = true;
                break;
            }
        }
        if (!busy) {
            break;
        }
        if (attempt == 39 || monotonic_ms() >= deadline_ms) {
            status = SHOT_ERR_TIMEOUT;
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "resource %d busy", AVCAP_RESOURCE_2K);
            }
            goto fail;
        }
        usleep(20000);
    }

    atomic_store(&g_ra_granted, 0);
    atomic_store(&g_ra_revoked, 0);
    atomic_store(&g_ra_refused, 0);
    atomic_store(&g_ra_refused_val, -1);

    rc = g_api.ra_register(AVCAP_RESOURCE_2K, ra_event_callback, NULL);
    if (rc != 0) {
        status = (uint32_t)rc;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "ra_register rc=0x%08x", status);
        }
        goto fail;
    }
    s->registered = true;

    s->requested = true;
    rc = g_api.ra_request(AVCAP_RESOURCE_2K, "RUNNING", NULL, (int)getpid());
    if (rc < 0) {
        status = (uint32_t)rc;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "ra_request RUNNING rc=0x%08x", status);
        }
        goto fail;
    }

    while (!atomic_load(&g_ra_granted) &&
           !atomic_load(&g_ra_revoked) &&
           !atomic_load(&g_ra_refused)) {
        if (monotonic_ms() >= deadline_ms) {
            status = SHOT_ERR_TIMEOUT;
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "ra grant timeout");
            }
            goto fail;
        }
        usleep(10000);
    }

    if (!atomic_load(&g_ra_granted) || atomic_load(&g_ra_revoked)) {
        status = SHOT_ERR_PRIVILEGE;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf,
                     detail_size,
                     "ra grant denied (revoked=%d refused=%d val=%d)",
                     atomic_load(&g_ra_revoked),
                     atomic_load(&g_ra_refused),
                     atomic_load(&g_ra_refused_val));
        }
        goto fail;
    }

    rc = g_api.av_init();
    if (rc != 0) {
        status = (uint32_t)rc;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "sceAvcap2Initialize rc=0x%08x", status);
        }
        goto fail;
    }
    s->av_initialized = true;

    int video_mode = 0;
    while (monotonic_ms() < deadline_ms) {
        rc = g_api.av_get_mode(&video_mode);
        if (rc != 0) {
            status = (uint32_t)rc;
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "GetVideoOutMode rc=0x%08x", status);
            }
            goto fail;
        }
        if (video_mode != 0) {
            break;
        }
        usleep(20000);
    }
    if (video_mode == 0) {
        status = SHOT_ERR_TIMEOUT;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "video_out_mode remained 0");
        }
        goto fail;
    }

    uint32_t fw = kernel_get_fw_version();
    uint8_t config[AVCAP_RECORD_CAPACITY];
    build_h264_1080p_config(config, (uint32_t)video_mode, fw);

    rc = -1;
    for (int attempt = 0; attempt < 25; ++attempt) {
        rc = g_api.av_open_video(&s->handle, config, 0);
        if (rc == 0 || rc != AVCAP_ERR_NOT_ACTIVE || atomic_load(&g_ra_revoked)) {
            break;
        }
        if (monotonic_ms() >= deadline_ms) {
            break;
        }
        usleep(40000);
        int cur_mode = 0;
        if (g_api.av_get_mode(&cur_mode) == 0 && cur_mode != 0 && cur_mode != video_mode) {
            video_mode = cur_mode;
            build_h264_1080p_config(config, (uint32_t)video_mode, fw);
        }
    }
    if (rc != 0 || s->handle == 0) {
        status = (rc != 0) ? (uint32_t)rc : SHOT_ERR_INTERNAL;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf,
                     detail_size,
                     "OpenVideo rc=0x%08x mode=0x%x",
                     status,
                     (unsigned int)video_mode);
        }
        goto fail;
    }
    s->video_mode = video_mode;
    s->opened = true;

    rc = g_api.av_start(s->handle);
    if (rc != 0) {
        status = (uint32_t)rc;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "Start rc=0x%08x", status);
        }
        goto fail;
    }
    s->started = true;

    s->headers_len = extract_h264_headers(s->handle, s->headers, sizeof(s->headers));
    if (s->headers_len <= 0) {
        status = (s->headers_len < 0) ? (uint32_t)s->headers_len : SHOT_ERR_INTERNAL;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "GetNonVclNalUnitStream rc=0x%08x", status);
        }
        goto fail;
    }

    return SHOT_STATUS_OK;

fail:
    avcap_session_close(s);
    return status;
}

uint32_t
capture_backend_capture_h264(uint32_t timeout_ms,
                             uint8_t **out_buf,
                             size_t *out_len,
                             char *detail_buf,
                             size_t detail_size) {
    avcap_session_t sess;
    uint32_t status = SHOT_ERR_INTERNAL;
    uint8_t *result_buf = NULL;
    uint64_t deadline;
    int rc;

    *out_buf = NULL;
    *out_len = 0;

    if (timeout_ms < 1000U) {
        timeout_ms = 1000U;
    }
    deadline = monotonic_ms() + (uint64_t)timeout_ms;

    status = avcap_session_open(&sess, deadline, detail_buf, detail_size);
    if (status != SHOT_STATUS_OK) {
        return status;
    }

    uint8_t desc[0x70];
    int frame_len = 0;
    while (monotonic_ms() < deadline) {
        if (atomic_load(&g_ra_revoked)) {
            status = SHOT_ERR_PRIVILEGE;
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "resource revoked during ReadVideo");
            }
            goto cleanup;
        }
        memset(desc, 0, sizeof(desc));
        put_u64(desc, 0, sizeof(desc));

        rc = g_api.av_read_video(sess.handle, sess.frame_buf, AVCAP_FRAME_BUFFER_BYTES, desc, 1U);
        if (rc == AVCAP_ERR_AGAIN || rc == 0) {
            usleep(2000);
            continue;
        }
        if (rc < 0 || (size_t)rc > AVCAP_FRAME_BUFFER_BYTES) {
            status = (uint32_t)rc;
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "ReadVideo rc=0x%08x", status);
            }
            goto cleanup;
        }
        if (annexb_has_nal_type(sess.frame_buf, (size_t)rc, 5U)) {
            frame_len = rc;
            break;
        }
    }

    if (frame_len <= 0) {
        status = SHOT_ERR_TIMEOUT;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "timed out waiting for H.264 IDR keyframe");
        }
        goto cleanup;
    }

    bool has_sps = annexb_has_nal_type(sess.frame_buf, (size_t)frame_len, 7U);
    size_t total_len = (size_t)frame_len + (has_sps ? 0U : (size_t)sess.headers_len);
    result_buf = (uint8_t *)malloc(total_len);
    if (!result_buf) {
        status = SHOT_ERR_INTERNAL;
        goto cleanup;
    }

    size_t off = 0;
    if (!has_sps) {
        memcpy(result_buf, sess.headers, (size_t)sess.headers_len);
        off = (size_t)sess.headers_len;
    }
    memcpy(result_buf + off, sess.frame_buf, (size_t)frame_len);

    *out_buf = result_buf;
    *out_len = total_len;
    status = SHOT_STATUS_OK;
    if (detail_buf && detail_size > 0) {
        snprintf(detail_buf,
                 detail_size,
                 "OK h264=%zu bytes mode=0x%x",
                 total_len,
                 (unsigned int)sess.video_mode);
    }

cleanup:
    avcap_session_close(&sess);
    if (status != SHOT_STATUS_OK) {
        free(result_buf);
        *out_buf = NULL;
        *out_len = 0;
    }
    return status;
}

static void
check_stream_client_control(int client_fd,
                            char *cmd_buf,
                            size_t *cmd_len,
                            size_t cmd_cap,
                            bool *stop_requested,
                            bool *client_closed) {
    struct pollfd pfd;
    pfd.fd = client_fd;
    pfd.events = POLLIN;
    pfd.revents = 0;

    int pr = poll(&pfd, 1, 0);
    if (pr < 0) {
        if (errno != EINTR) {
            *client_closed = true;
        }
        return;
    }
    if (pr == 0) {
        return;
    }

    if (pfd.revents & POLLIN) {
        char tmp[64];
        for (;;) {
            ssize_t n = recv(client_fd, tmp, sizeof(tmp), MSG_DONTWAIT);
            if (n > 0) {
                for (ssize_t i = 0; i < n; ++i) {
                    char c = tmp[i];
                    if (c == '\n') {
                        while (*cmd_len > 0 &&
                               (cmd_buf[*cmd_len - 1] == '\r' || cmd_buf[*cmd_len - 1] == ' ')) {
                            (*cmd_len)--;
                        }
                        cmd_buf[*cmd_len] = '\0';
                        if (strcmp(cmd_buf, "STOP") == 0) {
                            *stop_requested = true;
                            return;
                        }
                        *cmd_len = 0;
                    } else if (c != '\r') {
                        if (*cmd_len + 1 < cmd_cap) {
                            cmd_buf[(*cmd_len)++] = c;
                        }
                    }
                }
            } else if (n == 0) {
                *client_closed = true;
                return;
            } else {
                if (errno == EAGAIN || errno == EWOULDBLOCK) {
                    break;
                }
                if (errno == EINTR) {
                    continue;
                }
                *client_closed = true;
                return;
            }
        }
    }

    if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) {
        *client_closed = true;
    }
}

uint32_t
capture_backend_stream_h264(int client_fd,
                            uint32_t max_sec,
                            const volatile sig_atomic_t *running_flag,
                            bool *header_sent,
                            char *detail_buf,
                            size_t detail_size) {
    static const char k_stream_name[] = "avcap2_stream.h264";
    avcap_session_t sess;
    uint32_t status = SHOT_ERR_INTERNAL;
    bool send_eos = false;
    bool stop_requested = false;
    bool client_closed = false;
    bool got_first_idr = false;
    size_t frames_sent = 0;
    const char *reason = "done";

    if (header_sent) {
        *header_sent = false;
    }
    if (max_sec < 1U || max_sec > PS5_STREAM_MAX_SEC) {
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "invalid max_sec=%u", max_sec);
        }
        return SHOT_ERR_INVALID_ARG;
    }

    uint64_t open_deadline = monotonic_ms() + 5000ULL;
    status = avcap_session_open(&sess, open_deadline, detail_buf, detail_size);
    if (status != SHOT_STATUS_OK) {
        return status;
    }

    /* Send initial ShotHeader (data_len == 0 signals frame-by-frame stream mode) */
    ShotHeader hdr;
    hdr.magic = SHOT_HEADER_MAGIC;
    hdr.status = SHOT_STATUS_OK;
    hdr.format = (uint32_t)SHOT_FMT_H264;
    hdr.filename_len = (uint32_t)(sizeof(k_stream_name) - 1U);
    hdr.data_len = 0ULL;

    if (header_sent) {
        *header_sent = true;
    }
    if (photo_watcher_send_all(client_fd, &hdr, sizeof(hdr)) != 0 ||
        photo_watcher_send_all(client_fd, k_stream_name, sizeof(k_stream_name) - 1U) != 0) {
        status = SHOT_ERR_IO;
        reason = "header_send_failed";
        goto cleanup;
    }

    uint64_t watchdog_start_us = monotonic_us();
    uint64_t pts_base_us = watchdog_start_us;
    uint64_t max_us = (uint64_t)max_sec * 1000000ULL;
    char cmd_buf[32];
    size_t cmd_len = 0;
    uint8_t desc[0x70];

    for (;;) {
        if (running_flag && !*running_flag) {
            status = SHOT_STATUS_OK;
            reason = "signal";
            break;
        }
        if (atomic_load(&g_ra_revoked)) {
            status = SHOT_ERR_PRIVILEGE;
            reason = "ra_revoked";
            break;
        }

        check_stream_client_control(
            client_fd, cmd_buf, &cmd_len, sizeof(cmd_buf), &stop_requested, &client_closed);
        if (stop_requested) {
            send_eos = true;
            status = SHOT_STATUS_OK;
            reason = "client_stop";
            break;
        }
        if (client_closed) {
            status = SHOT_STATUS_OK;
            reason = "client_eof";
            break;
        }

        uint64_t now_us = monotonic_us();
        if (now_us >= watchdog_start_us && (now_us - watchdog_start_us) >= max_us) {
            send_eos = true;
            status = SHOT_STATUS_OK;
            reason = "watchdog";
            break;
        }

        memset(desc, 0, sizeof(desc));
        put_u64(desc, 0, sizeof(desc));

        int rc = g_api.av_read_video(sess.handle, sess.frame_buf, AVCAP_FRAME_BUFFER_BYTES, desc, 1U);
        if (rc == AVCAP_ERR_AGAIN || rc == 0) {
            usleep(2000);
            continue;
        }
        if (rc < 0 || (size_t)rc > AVCAP_FRAME_BUFFER_BYTES) {
            status = (uint32_t)rc;
            reason = "read_error";
            break;
        }

        bool is_idr = annexb_has_nal_type(sess.frame_buf, (size_t)rc, 5U);
        if (!got_first_idr) {
            if (!is_idr) {
                continue;
            }
            got_first_idr = true;
            pts_base_us = monotonic_us();
        }

        now_us = monotonic_us();
        uint64_t pts_us = (now_us >= pts_base_us) ? (now_us - pts_base_us) : 0ULL;
        bool need_headers = is_idr && !annexb_has_nal_type(sess.frame_buf, (size_t)rc, 7U);
        uint32_t total_len = (uint32_t)rc + (need_headers ? (uint32_t)sess.headers_len : 0U);

        StreamFrameHeader fh;
        fh.pts_us = pts_us;
        fh.flags = is_idr ? STREAM_FLAG_IDR : 0U;
        fh.data_len = total_len;

        if (photo_watcher_send_all(client_fd, &fh, sizeof(fh)) != 0) {
            status = SHOT_ERR_IO;
            reason = "frame_hdr_send_failed";
            break;
        }
        if (need_headers &&
            photo_watcher_send_all(client_fd, sess.headers, (size_t)sess.headers_len) != 0) {
            status = SHOT_ERR_IO;
            reason = "sps_pps_send_failed";
            break;
        }
        if (photo_watcher_send_all(client_fd, sess.frame_buf, (size_t)rc) != 0) {
            status = SHOT_ERR_IO;
            reason = "frame_data_send_failed";
            break;
        }
        frames_sent++;
    }

    if (send_eos && !client_closed) {
        uint64_t end_us = monotonic_us();
        StreamFrameHeader eos;
        eos.pts_us = (end_us >= pts_base_us) ? (end_us - pts_base_us) : 0ULL;
        eos.flags = 0U;
        eos.data_len = 0U;
        (void)photo_watcher_send_all(client_fd, &eos, sizeof(eos));
    }

cleanup:
    avcap_session_close(&sess);
    if (detail_buf && detail_size > 0) {
        snprintf(detail_buf,
                 detail_size,
                 "stream %s frames=%zu max_sec=%u rc=0x%08x",
                 reason,
                 frames_sent,
                 max_sec,
                 status);
    }
    return status;
}
