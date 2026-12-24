/* SPDX-License-Identifier: GPL-3.0-only */
#include "avcap_config.h"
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
#define AVCAP_ERR_AGAIN          ((int)0x81950002U)
#define AVCAP_ERR_NOT_ACTIVE     ((int)0x81950008U)
#define AVCAP_FRAME_BUFFER_BYTES (4U * 1024U * 1024U)
#define AVCAP_AUDIO_BUFFER_BYTES (16U * 1024U)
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
typedef int (*avcap_open_audio_fn)(intptr_t *handle, const void *config, uint8_t flag);
typedef int (*avcap_read_audio_fn)(intptr_t handle,
                                   void *buf,
                                   size_t cap,
                                   void *desc,
                                   uint32_t flags);
typedef int (*avcap_reserve_mem_fn)(const void *req, void *out1, void *out2);
typedef int (*avcap_free_mem_fn)(const void *mem1, const void *mem2);

typedef struct avcap_api {
    bool     initialized;
    bool     photo_root_ok;
    bool     ready;

    uint32_t mod_ipmi;
    uint32_t mod_avcap;
    uint32_t mod_ra;
    intptr_t ra_base;

    ra_register_fn       ra_register;
    ra_unregister_fn     ra_unregister;
    ra_request_fn        ra_request;
    ra_list_fn           ra_list;

    avcap_init_fn        av_init;
    avcap_terminate_fn   av_terminate;
    avcap_get_mode_fn    av_get_mode;
    avcap_open_video_fn  av_open_video;
    avcap_handle_fn      av_start;
    avcap_handle_fn      av_stop;
    avcap_handle_fn      av_close;
    avcap_headers_fn     av_headers;
    avcap_read_video_fn  av_read_video;
    avcap_read_video_fn  av_read_video2;  /* optional: required for HEVC */
    avcap_open_audio_fn  av_open_audio;   /* optional: required for audio */
    avcap_read_audio_fn  av_read_audio;   /* optional: required for audio */
    avcap_reserve_mem_fn av_reserve_mem;  /* optional: HEVC >= 11.00 */
    avcap_free_mem_fn    av_free_mem;     /* optional: HEVC >= 11.00 */
} avcap_api_t;

static avcap_api_t g_api;
static bool g_quiet_mode = false;
static atomic_int g_slices_refused = 0;

/* ResourceArbitrator async grant callback state (process-lifetime atomics) */
static atomic_int g_ra_active_id = AVCAP_RESOURCE_2K;
static atomic_int g_ra_granted = 0;
static atomic_int g_ra_revoked = 0;
static atomic_int g_ra_refused = 0;
static atomic_int g_ra_refused_val = -1;

void
capture_backend_set_quiet(bool quiet) {
    g_quiet_mode = quiet;
}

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
    if (id != atomic_load(&g_ra_active_id)) {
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

    /* Optional symbols for HEVC and optional PCM game audio */
    g_api.av_read_video2 =
        (avcap_read_video_fn)kernel_dynlib_dlsym(-1, g_api.mod_avcap, "sceAvcap2ReadVideo2");
    g_api.av_open_audio =
        (avcap_open_audio_fn)kernel_dynlib_dlsym(-1, g_api.mod_avcap, "sceAvcap2OpenAudio");
    g_api.av_read_audio =
        (avcap_read_audio_fn)kernel_dynlib_dlsym(-1, g_api.mod_avcap, "sceAvcap2ReadAudio");
    g_api.av_reserve_mem =
        (avcap_reserve_mem_fn)kernel_dynlib_resolve(-1, g_api.mod_avcap, "yN0w4tWivqs");
    g_api.av_free_mem =
        (avcap_free_mem_fn)kernel_dynlib_resolve(-1, g_api.mod_avcap, "96UQhNnBlxc");

    if (!g_api.av_init || !g_api.av_terminate || !g_api.av_get_mode ||
        !g_api.av_open_video || !g_api.av_start || !g_api.av_stop ||
        !g_api.av_close || !g_api.av_headers || !g_api.av_read_video) {
        return -1;
    }

    g_api.ready = true;
    return 0;
}

static bool
annexb_has_h264_nal_type(const uint8_t *data, size_t len, uint8_t nal_type) {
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

static bool
annexb_has_hevc_nal_type(const uint8_t *data, size_t len, uint8_t nal_type) {
    for (size_t i = 0; i + 4 < len; ++i) {
        if (data[i] != 0 || data[i + 1] != 0) {
            continue;
        }
        if (data[i + 2] == 1 && ((data[i + 3] >> 1) & 0x3FU) == nal_type) {
            return true;
        }
        if (i + 5 < len && data[i + 2] == 0 && data[i + 3] == 1 &&
            ((data[i + 4] >> 1) & 0x3FU) == nal_type) {
            return true;
        }
    }
    return false;
}

static bool
frame_is_keyframe(const uint8_t *data, size_t len, AvcapCodec codec) {
    if (codec == AVCAP_CODEC_HEVC) {
        return annexb_has_hevc_nal_type(data, len, 19U) ||
               annexb_has_hevc_nal_type(data, len, 20U);
    }
    return annexb_has_h264_nal_type(data, len, 5U);
}

static bool
frame_has_param_sets(const uint8_t *data, size_t len, AvcapCodec codec) {
    if (codec == AVCAP_CODEC_HEVC) {
        return annexb_has_hevc_nal_type(data, len, 32U) ||
               annexb_has_hevc_nal_type(data, len, 33U);
    }
    return annexb_has_h264_nal_type(data, len, 7U);
}

static int
append_nal_entry(const uint8_t *nal_buf, size_t entry_off, uint8_t *dst, size_t cap, size_t *used) {
    uint64_t n = 0;
    memcpy(&n, nal_buf + entry_off, sizeof(n));
    if (n == 0) {
        return 0;
    }
    if (n > 0x80) {
        return -1;
    }
    const uint8_t *src = nal_buf + entry_off + 8U;
    bool has_start_code = (n >= 4 && src[0] == 0 && src[1] == 0 &&
                           (src[2] == 1 || (src[2] == 0 && src[3] == 1)));
    size_t extra = has_start_code ? 0U : 4U;
    if (*used + extra + (size_t)n > cap) {
        return -1;
    }
    if (!has_start_code) {
        dst[(*used)++] = 0x00;
        dst[(*used)++] = 0x00;
        dst[(*used)++] = 0x00;
        dst[(*used)++] = 0x01;
    }
    memcpy(dst + *used, src, (size_t)n);
    *used += (size_t)n;
    return 0;
}

static int
extract_video_headers(intptr_t handle, AvcapCodec codec, uint8_t *dst, size_t cap) {
    uint8_t nal[0x1a8];
    memset(nal, 0, sizeof(nal));
    put_u64(nal, 0, sizeof(nal));

    int rc = g_api.av_headers(handle, nal);
    if (rc != 0) {
        return rc < 0 ? rc : -1;
    }

    size_t used = 0;
    if (codec == AVCAP_CODEC_HEVC) {
        /* Reorder from Avcap2's (SPS=0x10, PPS=0x98, VPS=0x120) to (VPS, SPS, PPS) for FFmpeg */
        static const size_t k_hevc_order[3] = {0x120, 0x10, 0x98};
        for (size_t i = 0; i < 3; ++i) {
            if (append_nal_entry(nal, k_hevc_order[i], dst, cap, &used) != 0) {
                return -1;
            }
        }
    } else {
        static const size_t k_h264_order[2] = {0x10, 0x98};
        for (size_t i = 0; i < 2; ++i) {
            if (append_nal_entry(nal, k_h264_order[i], dst, cap, &used) != 0) {
                return -1;
            }
        }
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

    uint32_t fw = kernel_get_fw_version();
    AvcapFwProfile prof = avcap_select_profile(fw);

    bool hevc_ok = (g_api.av_read_video2 != NULL &&
                    (!avcap_hevc_needs_memory_reserve(fw, AVCAP_CODEC_HEVC) ||
                     (g_api.av_reserve_mem != NULL && g_api.av_free_mem != NULL)));
    bool audio_ok = (g_api.av_open_audio != NULL && g_api.av_read_audio != NULL);

    capture_backend_format_fw(fw_buf, sizeof(fw_buf));
    snprintf(out_buf,
             out_size,
             "%s backend=avcap2 fw_profile=%s record_size=0x%zx mode_off=0x%zx quiet=%d "
             "hevc_ok=%d audio_ok=%d photo_ok=%d ready=%d "
             "mod_ipmi=0x%x mod_avcap=0x%x mod_ra=0x%x "
             "ra_offs=0x%lx,0x%lx,0x%lx,0x%lx "
             "ra_list(rc=0x%x)=%s mode(rc=0x%x)=0x%x",
             fw_buf,
             prof.name,
             prof.record_size,
             prof.video_mode_offset,
             g_quiet_mode ? 1 : 0,
             hevc_ok ? 1 : 0,
             audio_ok ? 1 : 0,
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
    intptr_t        handle;
    intptr_t        audio_handle;
    int             resource_id;
    int             video_mode;
    AvcapResolution resolution;
    AvcapCodec      codec;
    bool            registered;
    bool            requested;
    bool            av_initialized;
    bool            enc_mem_reserved;
    bool            opened;
    bool            started;
    bool            audio_opened;
    bool            audio_started;
    uint8_t         enc_mem1[0x20];
    uint8_t         enc_mem2[0x20];
    uint8_t        *frame_buf;
    uint8_t        *audio_buf;
    uint8_t         headers[512];
    int             headers_len;
} avcap_session_t;

static void
avcap_session_close(avcap_session_t *s) {
    if (!s) {
        return;
    }
    if (s->audio_started) {
        (void)g_api.av_stop(s->audio_handle);
    }
    if (s->audio_opened) {
        (void)g_api.av_close(s->audio_handle);
    }
    if (s->started) {
        (void)g_api.av_stop(s->handle);
    }
    if (s->opened) {
        (void)g_api.av_close(s->handle);
    }
    if (s->enc_mem_reserved && g_api.av_free_mem) {
        (void)g_api.av_free_mem(s->enc_mem1, s->enc_mem2);
    }
    if (s->av_initialized) {
        (void)g_api.av_terminate();
    }
    if (s->requested) {
        (void)g_api.ra_request(s->resource_id, "STOP", NULL, (int)getpid());
    }
    if (s->registered) {
        (void)g_api.ra_unregister(s->resource_id);
    }
    free(s->audio_buf);
    free(s->frame_buf);
    memset(s, 0, sizeof(*s));
}

static int
avcap_session_read_video(avcap_session_t *s) {
    if (s->codec == AVCAP_CODEC_HEVC) {
        uint8_t desc[0x88];
        memset(desc, 0, sizeof(desc));
        put_u64(desc, 0, sizeof(desc));
        return g_api.av_read_video2(s->handle, s->frame_buf, AVCAP_FRAME_BUFFER_BYTES, desc, 1U);
    }
    uint8_t desc[0x70];
    memset(desc, 0, sizeof(desc));
    put_u64(desc, 0, sizeof(desc));
    return g_api.av_read_video(s->handle, s->frame_buf, AVCAP_FRAME_BUFFER_BYTES, desc, 1U);
}

static uint32_t
avcap_session_open(avcap_session_t *s,
                   AvcapResolution res,
                   AvcapCodec codec,
                   bool with_audio,
                   uint64_t deadline_ms,
                   char *detail_buf,
                   size_t detail_size) {
    uint32_t status = SHOT_ERR_INTERNAL;
    int rc;

    memset(s, 0, sizeof(*s));
    s->resolution = res;
    s->codec = codec;
    s->resource_id = avcap_resource_for_resolution(res);

    if (!g_api.initialized) {
        capture_backend_init();
    }
    if (!g_api.ready && resolve_all_apis() != 0) {
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "avcap2/ra symbols unresolved (run PROBE)");
        }
        return SHOT_ERR_CAPTURE_UNAVAILABLE;
    }

    uint32_t fw = kernel_get_fw_version();
    AvcapFwProfile prof = avcap_select_profile(fw);

    if (codec == AVCAP_CODEC_HEVC) {
        if (fw < 0x10000000U || !g_api.av_read_video2) {
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "HEVC unavailable on %s (ReadVideo2 missing)", prof.name);
            }
            return SHOT_ERR_CAPTURE_UNAVAILABLE;
        }
        if (avcap_hevc_needs_memory_reserve(fw, codec) &&
            (!g_api.av_reserve_mem || !g_api.av_free_mem)) {
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "HEVC encoder memory NIDs unresolved");
            }
            return SHOT_ERR_CAPTURE_UNAVAILABLE;
        }
    }

    if (with_audio && (!g_api.av_open_audio || !g_api.av_read_audio)) {
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "sceAvcap2OpenAudio/ReadAudio unresolved");
        }
        return SHOT_ERR_CAPTURE_UNAVAILABLE;
    }

    s->frame_buf = (uint8_t *)malloc(AVCAP_FRAME_BUFFER_BYTES);
    if (!s->frame_buf) {
        return SHOT_ERR_INTERNAL;
    }
    if (with_audio) {
        s->audio_buf = (uint8_t *)malloc(AVCAP_AUDIO_BUFFER_BYTES);
        if (!s->audio_buf) {
            goto fail;
        }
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
            if (active[i] == s->resource_id) {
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
                snprintf(detail_buf, detail_size, "resource %d busy", s->resource_id);
            }
            goto fail;
        }
        usleep(20000);
    }

    atomic_store(&g_ra_active_id, s->resource_id);
    atomic_store(&g_ra_granted, 0);
    atomic_store(&g_ra_revoked, 0);
    atomic_store(&g_ra_refused, 0);
    atomic_store(&g_ra_refused_val, -1);

    rc = g_api.ra_register(s->resource_id, ra_event_callback, NULL);
    if (rc != 0) {
        status = (uint32_t)rc;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "ra_register(%d) rc=0x%08x", s->resource_id, status);
        }
        goto fail;
    }
    s->registered = true;

    s->requested = true;
    rc = g_api.ra_request(s->resource_id, "RUNNING", NULL, (int)getpid());
    if (rc < 0) {
        status = (uint32_t)rc;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "ra_request(%d) RUNNING rc=0x%08x", s->resource_id, status);
        }
        goto fail;
    }

    while (!atomic_load(&g_ra_granted) &&
           !atomic_load(&g_ra_revoked) &&
           !atomic_load(&g_ra_refused)) {
        if (monotonic_ms() >= deadline_ms) {
            status = SHOT_ERR_TIMEOUT;
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "ra grant timeout (res=%d)", s->resource_id);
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
                     "ra grant denied (res=%d revoked=%d refused=%d val=%d)",
                     s->resource_id,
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

    bool use_slices = (prof.uses_qp && codec == AVCAP_CODEC_H264 && !atomic_load(&g_slices_refused));
    uint8_t config[AVCAP_RECORD_CAPACITY];
    (void)avcap_build_video_config(
        fw, (uint32_t)video_mode, (uint32_t)s->resource_id, res, codec, use_slices, config, sizeof(config));

    if (avcap_hevc_needs_memory_reserve(fw, codec)) {
        uint8_t mem_req[0x90];
        memset(mem_req, 0, sizeof(mem_req));
        put_u64(mem_req, 0, sizeof(mem_req));
        memcpy(mem_req + 0x08, config + 0x08, 0x28);
        memcpy(mem_req + 0x30, config + 0x30, 0x58);
        rc = g_api.av_reserve_mem(mem_req, s->enc_mem1, s->enc_mem2);
        if (rc != 0) {
            status = (uint32_t)rc;
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "HEVC reserve_mem rc=0x%08x", status);
            }
            goto fail;
        }
        s->enc_mem_reserved = true;
        avcap_patch_hevc_memory(fw, config, s->enc_mem1, s->enc_mem2);
    }

    rc = -1;
    for (int attempt = 0; attempt < 25; ++attempt) {
        rc = g_api.av_open_video(&s->handle, config, 0);
        if (rc == 0) {
            break;
        }
        if (rc != AVCAP_ERR_NOT_ACTIVE && use_slices) {
            use_slices = false;
            atomic_store(&g_slices_refused, 1);
            (void)avcap_build_video_config(fw,
                                           (uint32_t)video_mode,
                                           (uint32_t)s->resource_id,
                                           res,
                                           codec,
                                           false,
                                           config,
                                           sizeof(config));
            continue;
        }
        if (rc != AVCAP_ERR_NOT_ACTIVE || atomic_load(&g_ra_revoked)) {
            break;
        }
        if (monotonic_ms() >= deadline_ms) {
            break;
        }
        usleep(40000);
        int cur_mode = 0;
        if (g_api.av_get_mode(&cur_mode) == 0 && cur_mode != 0 && cur_mode != video_mode) {
            video_mode = cur_mode;
            (void)avcap_build_video_config(fw,
                                           (uint32_t)video_mode,
                                           (uint32_t)s->resource_id,
                                           res,
                                           codec,
                                           use_slices,
                                           config,
                                           sizeof(config));
            if (s->enc_mem_reserved) {
                avcap_patch_hevc_memory(fw, config, s->enc_mem1, s->enc_mem2);
            }
        }
    }
    if (rc != 0 || s->handle == 0) {
        status = (rc != 0) ? (uint32_t)rc : SHOT_ERR_INTERNAL;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf,
                     detail_size,
                     "OpenVideo rc=0x%08x profile=%s res=%s codec=%s mode=0x%x",
                     status,
                     prof.name,
                     shot_resolution_name(res),
                     shot_codec_name(codec),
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

    s->headers_len = extract_video_headers(s->handle, codec, s->headers, sizeof(s->headers));
    if (s->headers_len <= 0) {
        status = (s->headers_len < 0) ? (uint32_t)s->headers_len : SHOT_ERR_INTERNAL;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "GetNonVclNalUnitStream rc=0x%08x", status);
        }
        goto fail;
    }

    if (with_audio) {
        uint8_t audio_cfg[AVCAP_AUDIO_CONFIG_SIZE];
        avcap_build_audio_config((uint32_t)s->resource_id, audio_cfg);
        rc = g_api.av_open_audio(&s->audio_handle, audio_cfg, 0);
        if (rc != 0 || s->audio_handle == 0) {
            status = (rc != 0) ? (uint32_t)rc : SHOT_ERR_INTERNAL;
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "OpenAudio rc=0x%08x", status);
            }
            goto fail;
        }
        s->audio_opened = true;

        rc = g_api.av_start(s->audio_handle);
        if (rc != 0) {
            status = (uint32_t)rc;
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "Audio Start rc=0x%08x", status);
            }
            goto fail;
        }
        s->audio_started = true;
    }

    return SHOT_STATUS_OK;

fail:
    avcap_session_close(s);
    return status;
}

uint32_t
capture_backend_capture_video(uint32_t timeout_ms,
                              AvcapResolution res,
                              AvcapCodec codec,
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

    status = avcap_session_open(&sess, res, codec, false, deadline, detail_buf, detail_size);
    if (status != SHOT_STATUS_OK) {
        return status;
    }

    int frame_len = 0;
    while (monotonic_ms() < deadline) {
        if (atomic_load(&g_ra_revoked)) {
            status = SHOT_ERR_PRIVILEGE;
            if (detail_buf && detail_size > 0) {
                snprintf(detail_buf, detail_size, "resource revoked during ReadVideo");
            }
            goto cleanup;
        }

        rc = avcap_session_read_video(&sess);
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
        if (frame_is_keyframe(sess.frame_buf, (size_t)rc, codec)) {
            frame_len = rc;
            break;
        }
    }

    if (frame_len <= 0) {
        status = SHOT_ERR_TIMEOUT;
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "timed out waiting for %s IDR keyframe", shot_codec_name(codec));
        }
        goto cleanup;
    }

    bool has_ps = frame_has_param_sets(sess.frame_buf, (size_t)frame_len, codec);
    size_t total_len = (size_t)frame_len + (has_ps ? 0U : (size_t)sess.headers_len);
    result_buf = (uint8_t *)malloc(total_len);
    if (!result_buf) {
        status = SHOT_ERR_INTERNAL;
        goto cleanup;
    }

    size_t off = 0;
    if (!has_ps) {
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
                 "OK %s %s=%zu bytes mode=0x%x",
                 shot_resolution_name(res),
                 shot_codec_name(codec),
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

uint32_t
capture_backend_capture_h264(uint32_t timeout_ms,
                             uint8_t **out_buf,
                             size_t *out_len,
                             char *detail_buf,
                             size_t detail_size) {
    return capture_backend_capture_video(
        timeout_ms, AVCAP_RES_1080P, AVCAP_CODEC_H264, out_buf, out_len, detail_buf, detail_size);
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

static uint32_t
capture_backend_stream_video_ms(int client_fd,
                                uint64_t max_ms,
                                AvcapResolution res,
                                AvcapCodec codec,
                                bool with_audio,
                                const char *stream_name,
                                const volatile sig_atomic_t *running_flag,
                                bool *header_sent,
                                char *detail_buf,
                                size_t detail_size) {
    avcap_session_t sess;
    uint32_t status = SHOT_ERR_INTERNAL;
    bool send_eos = false;
    bool stop_requested = false;
    bool client_closed = false;
    bool got_first_idr = false;
    size_t frames_sent = 0;
    size_t audio_pkts_sent = 0;
    const char *reason = "done";
    size_t name_len = stream_name ? strlen(stream_name) : 0;

    if (header_sent) {
        *header_sent = false;
    }
    if (max_ms == 0ULL || max_ms > (uint64_t)PS5_STREAM_MAX_SEC * 1000ULL) {
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "invalid max_ms=%llu", (unsigned long long)max_ms);
        }
        return SHOT_ERR_INVALID_ARG;
    }

    uint64_t open_deadline = monotonic_ms() + 5000ULL;
    status = avcap_session_open(&sess, res, codec, with_audio, open_deadline, detail_buf, detail_size);
    if (status != SHOT_STATUS_OK) {
        return status;
    }

    /* Send initial ShotHeader (data_len == 0 signals frame-by-frame stream mode) */
    ShotHeader hdr;
    hdr.magic = SHOT_HEADER_MAGIC;
    hdr.status = SHOT_STATUS_OK;
    hdr.format = (uint32_t)((codec == AVCAP_CODEC_HEVC) ? SHOT_FMT_HEVC : SHOT_FMT_H264);
    hdr.filename_len = (uint32_t)name_len;
    hdr.data_len = 0ULL;

    if (header_sent) {
        *header_sent = true;
    }
    if (photo_watcher_send_all(client_fd, &hdr, sizeof(hdr)) != 0 ||
        (name_len > 0 && photo_watcher_send_all(client_fd, stream_name, name_len) != 0)) {
        status = SHOT_ERR_IO;
        reason = "header_send_failed";
        goto cleanup;
    }

    uint64_t watchdog_start_us = monotonic_us();
    uint64_t pts_base_us = watchdog_start_us;
    uint64_t max_us = max_ms * 1000ULL;
    char cmd_buf[32];
    size_t cmd_len = 0;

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

        /* Drain optional PCM float32 stereo 48kHz audio packets (synchronized after first IDR) */
        if (sess.audio_started) {
            bool audio_io_failed = false;
            for (int ap = 0; ap < 8; ++ap) {
                uint8_t ahdr[0x10];
                memset(ahdr, 0, sizeof(ahdr));
                put_u64(ahdr, 0, sizeof(ahdr));
                int arc = g_api.av_read_audio(
                    sess.audio_handle, sess.audio_buf, AVCAP_AUDIO_BUFFER_BYTES, ahdr, 1U);
                if (arc == AVCAP_ERR_AGAIN || arc == 0) {
                    break;
                }
                if (arc < 0 || (size_t)arc > AVCAP_AUDIO_BUFFER_BYTES) {
                    break;
                }
                if (!got_first_idr) {
                    continue;
                }
                uint64_t a_now = monotonic_us();
                StreamFrameHeader afh;
                afh.pts_us = (a_now >= pts_base_us) ? (a_now - pts_base_us) : 0ULL;
                afh.flags = STREAM_FLAG_AUDIO;
                afh.data_len = (uint32_t)arc;
                if (photo_watcher_send_all(client_fd, &afh, sizeof(afh)) != 0 ||
                    photo_watcher_send_all(client_fd, sess.audio_buf, (size_t)arc) != 0) {
                    audio_io_failed = true;
                    break;
                }
                audio_pkts_sent++;
            }
            if (audio_io_failed) {
                status = SHOT_ERR_IO;
                reason = "audio_send_failed";
                break;
            }
        }

        int rc = avcap_session_read_video(&sess);
        if (rc == AVCAP_ERR_AGAIN || rc == 0) {
            usleep(2000);
            continue;
        }
        if (rc < 0 || (size_t)rc > AVCAP_FRAME_BUFFER_BYTES) {
            status = (uint32_t)rc;
            reason = "read_error";
            break;
        }

        bool is_idr = frame_is_keyframe(sess.frame_buf, (size_t)rc, codec);
        if (!got_first_idr) {
            if (!is_idr) {
                continue;
            }
            got_first_idr = true;
            pts_base_us = monotonic_us();
        }

        now_us = monotonic_us();
        uint64_t pts_us = (now_us >= pts_base_us) ? (now_us - pts_base_us) : 0ULL;
        bool need_headers = is_idr && !frame_has_param_sets(sess.frame_buf, (size_t)rc, codec);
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
            reason = "param_sets_send_failed";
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
                 "%s %s %s/%s frames=%zu audio=%zu max_ms=%llu rc=0x%08x",
                 stream_name ? stream_name : "stream",
                 reason,
                 shot_resolution_name(res),
                 shot_codec_name(codec),
                 frames_sent,
                 audio_pkts_sent,
                 (unsigned long long)max_ms,
                 status);
    }
    return status;
}

uint32_t
capture_backend_stream_video(int client_fd,
                             uint32_t max_sec,
                             AvcapResolution res,
                             AvcapCodec codec,
                             bool with_audio,
                             const volatile sig_atomic_t *running_flag,
                             bool *header_sent,
                             char *detail_buf,
                             size_t detail_size) {
    if (max_sec < 1U || max_sec > PS5_STREAM_MAX_SEC) {
        if (header_sent) {
            *header_sent = false;
        }
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "invalid max_sec=%u", max_sec);
        }
        return SHOT_ERR_INVALID_ARG;
    }
    const char *name = (codec == AVCAP_CODEC_HEVC) ? "avcap2_stream.hevc" : "avcap2_stream.h264";
    return capture_backend_stream_video_ms(client_fd,
                                           (uint64_t)max_sec * 1000ULL,
                                           res,
                                           codec,
                                           with_audio,
                                           name,
                                           running_flag,
                                           header_sent,
                                           detail_buf,
                                           detail_size);
}

uint32_t
capture_backend_burst_video(int client_fd,
                            uint32_t duration_ms,
                            AvcapResolution res,
                            AvcapCodec codec,
                            bool with_audio,
                            const volatile sig_atomic_t *running_flag,
                            bool *header_sent,
                            char *detail_buf,
                            size_t detail_size) {
    if (duration_ms < PS5_BURST_MIN_MS || duration_ms > PS5_BURST_MAX_MS) {
        if (header_sent) {
            *header_sent = false;
        }
        if (detail_buf && detail_size > 0) {
            snprintf(detail_buf, detail_size, "invalid duration_ms=%u", duration_ms);
        }
        return SHOT_ERR_INVALID_ARG;
    }
    const char *name = (codec == AVCAP_CODEC_HEVC) ? "avcap2_burst.hevc" : "avcap2_burst.h264";
    return capture_backend_stream_video_ms(client_fd,
                                           (uint64_t)duration_ms,
                                           res,
                                           codec,
                                           with_audio,
                                           name,
                                           running_flag,
                                           header_sent,
                                           detail_buf,
                                           detail_size);
}
