/* SPDX-License-Identifier: GPL-3.0-only */
#include "photo_watcher.h"

#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#ifdef PS5_SHOTD_HOST_TEST
#define klog_printf(...) ((void)0)
#else
#include <ps5/klog.h>
#endif

#define PHOTO_SCAN_MAX_DEPTH    8
#define PHOTO_POLL_INTERVAL_MS  100U
#define PHOTO_FLUSH_INTERVAL_MS 100U

static uint64_t
monotonic_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0;
    }
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000L);
}

static void
sleep_ms(uint32_t ms) {
    usleep((useconds_t)ms * 1000U);
}

int
photo_watcher_send_all(int fd, const void *buf, size_t len) {
    const uint8_t *ptr = (const uint8_t *)buf;
    size_t sent = 0;

    while (sent < len) {
        ssize_t n = send(fd, ptr + sent, len - sent, 0);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        if (n == 0) {
            return -1;
        }
        sent += (size_t)n;
    }
    return 0;
}

static int
send_all(int fd, const void *buf, size_t len) {
    return photo_watcher_send_all(fd, buf, len);
}

bool
shot_parse_stream_max_sec(const char *args, uint32_t *out_max_sec) {
    if (!out_max_sec) {
        return false;
    }
    if (!args) {
        *out_max_sec = PS5_STREAM_DEFAULT_SEC;
        return true;
    }

    const char *p = args;
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    if (*p == '\0') {
        *out_max_sec = PS5_STREAM_DEFAULT_SEC;
        return true;
    }
    if (!isdigit((unsigned char)*p)) {
        return false;
    }

    errno = 0;
    char *end = NULL;
    unsigned long val = strtoul(p, &end, 10);
    if (errno == ERANGE || end == p) {
        return false;
    }
    while (*end == ' ' || *end == '\t') {
        end++;
    }
    if (*end != '\0') {
        return false;
    }
    if (val < 1UL || val > (unsigned long)PS5_STREAM_MAX_SEC) {
        return false;
    }

    *out_max_sec = (uint32_t)val;
    return true;
}

static bool
parse_u32_token(const char **cursor, uint32_t min_val, uint32_t max_val, uint32_t *out) {
    const char *p = *cursor;
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    if (!isdigit((unsigned char)*p)) {
        return false;
    }

    errno = 0;
    char *end = NULL;
    unsigned long val = strtoul(p, &end, 10);
    if (errno == ERANGE || end == p) {
        return false;
    }
    if (*end != '\0' && *end != ' ' && *end != '\t') {
        return false;
    }
    if (val < (unsigned long)min_val || val > (unsigned long)max_val) {
        return false;
    }

    *out = (uint32_t)val;
    *cursor = end;
    return true;
}

static bool
extract_token(const char **cursor, char *out, size_t cap) {
    const char *p = *cursor;
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    if (*p == '\0') {
        return false;
    }
    size_t len = 0;
    while (*p != '\0' && *p != ' ' && *p != '\t') {
        if (len + 1 >= cap) {
            return false;
        }
        out[len++] = *p++;
    }
    out[len] = '\0';
    *cursor = p;
    return true;
}

bool
shot_parse_resolution(const char *tok, AvcapResolution *out_res) {
    if (!tok || !out_res) {
        return false;
    }
    if (strcasecmp(tok, "720p") == 0 || strcmp(tok, "720") == 0) {
        *out_res = AVCAP_RES_720P;
        return true;
    }
    if (strcasecmp(tok, "1080p") == 0 || strcmp(tok, "1080") == 0) {
        *out_res = AVCAP_RES_1080P;
        return true;
    }
    if (strcasecmp(tok, "1440p") == 0 || strcmp(tok, "1440") == 0) {
        *out_res = AVCAP_RES_1440P;
        return true;
    }
    if (strcasecmp(tok, "4k") == 0 || strcasecmp(tok, "2160p") == 0 || strcmp(tok, "2160") == 0) {
        *out_res = AVCAP_RES_4K;
        return true;
    }
    return false;
}

bool
shot_parse_codec(const char *tok, AvcapCodec *out_codec) {
    if (!tok || !out_codec) {
        return false;
    }
    if (strcasecmp(tok, "h264") == 0 || strcasecmp(tok, "avc") == 0) {
        *out_codec = AVCAP_CODEC_H264;
        return true;
    }
    if (strcasecmp(tok, "hevc") == 0 || strcasecmp(tok, "h265") == 0) {
        *out_codec = AVCAP_CODEC_HEVC;
        return true;
    }
    return false;
}

const char *
shot_resolution_name(AvcapResolution res) {
    switch (res) {
    case AVCAP_RES_720P:  return "720p";
    case AVCAP_RES_1440P: return "1440p";
    case AVCAP_RES_4K:    return "4k";
    case AVCAP_RES_1080P:
    default:              return "1080p";
    }
}

const char *
shot_codec_name(AvcapCodec codec) {
    return (codec == AVCAP_CODEC_HEVC) ? "hevc" : "h264";
}

static bool
parse_bool_flag_token(const char *tok, bool *out) {
    if (!tok || !out) {
        return false;
    }
    if (strcmp(tok, "0") == 0 || strcasecmp(tok, "false") == 0 || strcasecmp(tok, "noaudio") == 0) {
        *out = false;
        return true;
    }
    if (strcmp(tok, "1") == 0 || strcasecmp(tok, "true") == 0 || strcasecmp(tok, "audio") == 0) {
        *out = true;
        return true;
    }
    return false;
}

bool
shot_parse_capture_args(const char *args, ShotCaptureArgs *out) {
    if (!out) {
        return false;
    }
    out->cleanup = 1;
    out->timeout_ms = 5000U;
    out->resolution = AVCAP_RES_1080P;
    out->codec = AVCAP_CODEC_H264;

    if (!args) {
        return true;
    }
    const char *p = args;
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    if (*p == '\0') {
        return true;
    }

    uint32_t cleanup_u = 1U;
    if (!parse_u32_token(&p, 0U, 1U, &cleanup_u)) {
        return false;
    }
    out->cleanup = (int)cleanup_u;

    while (*p == ' ' || *p == '\t') {
        p++;
    }
    if (*p == '\0') {
        return true;
    }

    uint32_t timeout_u = 5000U;
    if (!parse_u32_token(&p, 1U, 60000U, &timeout_u)) {
        return false;
    }
    out->timeout_ms = timeout_u;

    char tok[32];
    if (!extract_token(&p, tok, sizeof(tok))) {
        return true;
    }
    if (!shot_parse_resolution(tok, &out->resolution)) {
        return false;
    }
    if (!extract_token(&p, tok, sizeof(tok))) {
        return true;
    }
    if (!shot_parse_codec(tok, &out->codec)) {
        return false;
    }
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    return (*p == '\0');
}

bool
shot_parse_stream_args(const char *args, ShotStreamArgs *out) {
    if (!out) {
        return false;
    }
    out->max_sec = PS5_STREAM_DEFAULT_SEC;
    out->resolution = AVCAP_RES_1080P;
    out->codec = AVCAP_CODEC_H264;
    out->audio = false;

    if (!args) {
        return true;
    }
    const char *p = args;
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    if (*p == '\0') {
        return true;
    }

    if (!parse_u32_token(&p, 1U, PS5_STREAM_MAX_SEC, &out->max_sec)) {
        return false;
    }

    char tok[32];
    if (!extract_token(&p, tok, sizeof(tok))) {
        return true;
    }
    if (!shot_parse_resolution(tok, &out->resolution)) {
        return false;
    }
    if (!extract_token(&p, tok, sizeof(tok))) {
        return true;
    }
    if (!shot_parse_codec(tok, &out->codec)) {
        return false;
    }
    if (!extract_token(&p, tok, sizeof(tok))) {
        return true;
    }
    if (!parse_bool_flag_token(tok, &out->audio)) {
        return false;
    }
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    return (*p == '\0');
}

bool
shot_parse_burst_args_ex(const char *args, ShotBurstArgs *out) {
    if (!out) {
        return false;
    }
    out->duration_ms = PS5_BURST_DEFAULT_MS;
    out->max_frames = PS5_BURST_DEFAULT_FRAMES;
    out->resolution = AVCAP_RES_1080P;
    out->codec = AVCAP_CODEC_H264;
    out->audio = false;

    if (!args) {
        return true;
    }
    const char *p = args;
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    if (*p == '\0') {
        return true;
    }

    if (!parse_u32_token(&p, PS5_BURST_MIN_MS, PS5_BURST_MAX_MS, &out->duration_ms)) {
        return false;
    }
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    if (*p == '\0') {
        return true;
    }
    if (!parse_u32_token(&p, 1U, PS5_BURST_MAX_FRAMES, &out->max_frames)) {
        return false;
    }

    char tok[32];
    if (!extract_token(&p, tok, sizeof(tok))) {
        return true;
    }
    if (!shot_parse_resolution(tok, &out->resolution)) {
        return false;
    }
    if (!extract_token(&p, tok, sizeof(tok))) {
        return true;
    }
    if (!shot_parse_codec(tok, &out->codec)) {
        return false;
    }
    if (!extract_token(&p, tok, sizeof(tok))) {
        return true;
    }
    if (!parse_bool_flag_token(tok, &out->audio)) {
        return false;
    }
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    return (*p == '\0');
}

bool
shot_parse_burst_args(const char *args,
                      uint32_t *out_duration_ms,
                      uint32_t *out_max_frames) {
    if (!out_duration_ms || !out_max_frames) {
        return false;
    }
    ShotBurstArgs parsed;
    if (!shot_parse_burst_args_ex(args, &parsed)) {
        return false;
    }
    *out_duration_ms = parsed.duration_ms;
    *out_max_frames = parsed.max_frames;
    return true;
}

void
shot_parse_cli_args(int argc, char **argv, uint16_t *out_port, bool *out_quiet) {
    if (out_port) {
        *out_port = PS5_SHOTD_DEFAULT_PORT;
    }
    if (out_quiet) {
        *out_quiet = false;
    }
    if (!argv || argc <= 1) {
        return;
    }

    for (int i = 1; i < argc; ++i) {
        const char *arg = argv[i];
        if (!arg || !arg[0]) {
            continue;
        }
        if (strcmp(arg, "--quiet") == 0 || strcmp(arg, "-q") == 0) {
            if (out_quiet) {
                *out_quiet = true;
            }
            continue;
        }
        if (isdigit((unsigned char)arg[0])) {
            errno = 0;
            char *end = NULL;
            unsigned long parsed = strtoul(arg, &end, 10);
            if (errno != ERANGE && end != arg && *end == '\0' &&
                parsed >= 1UL && parsed <= 65535UL && out_port) {
                *out_port = (uint16_t)parsed;
            }
        }
    }
}

bool
shot_has_quiet_marker(const char *data_dir) {
    if (!data_dir || !data_dir[0]) {
        return false;
    }
    char path[PATH_MAX];
    int n = snprintf(path, sizeof(path), "%s/%s", data_dir, PS5_SHOTD_QUIET_FILE);
    if (n < 0 || (size_t)n >= sizeof(path)) {
        return false;
    }
    struct stat st;
    return (stat(path, &st) == 0);
}

ShotFormat
photo_watcher_detect_format(const char *filename) {
    if (!filename) {
        return SHOT_FMT_UNKNOWN;
    }
    const char *dot = strrchr(filename, '.');
    if (!dot || dot[1] == '\0') {
        return SHOT_FMT_UNKNOWN;
    }
    if (strcasecmp(dot, ".png") == 0) {
        return SHOT_FMT_PNG;
    }
    if (strcasecmp(dot, ".jpg") == 0 || strcasecmp(dot, ".jpeg") == 0) {
        return SHOT_FMT_JPG;
    }
    if (strcasecmp(dot, ".jxr") == 0) {
        return SHOT_FMT_JXR;
    }
    if (strcasecmp(dot, ".h264") == 0 || strcasecmp(dot, ".264") == 0) {
        return SHOT_FMT_H264;
    }
    if (strcasecmp(dot, ".hevc") == 0 || strcasecmp(dot, ".h265") == 0 || strcasecmp(dot, ".265") == 0) {
        return SHOT_FMT_HEVC;
    }
    return SHOT_FMT_UNKNOWN;
}

static int
compare_mtime(int64_t a_sec, int64_t a_nsec, int64_t b_sec, int64_t b_nsec) {
    if (a_sec != b_sec) {
        return (a_sec > b_sec) ? 1 : -1;
    }
    if (a_nsec != b_nsec) {
        return (a_nsec > b_nsec) ? 1 : -1;
    }
    return 0;
}

static bool
snapshot_contains_id(const PhotoSnapshot *snap, dev_t dev, ino_t ino) {
    if (!snap) {
        return false;
    }
    for (size_t i = 0; i < snap->recent_count; ++i) {
        if (snap->recent_ids[i].dev == dev && snap->recent_ids[i].ino == ino) {
            return true;
        }
    }
    return false;
}

typedef struct scan_ctx {
    const PhotoSnapshot *exclude_snap;
    PhotoSnapshot       *record_snap;
    PhotoEntry           best;
} scan_ctx_t;

static void
record_recent_id(PhotoSnapshot *snap, dev_t dev, ino_t ino) {
    if (!snap) {
        return;
    }
    if (snapshot_contains_id(snap, dev, ino)) {
        return;
    }
    if (snap->recent_count < PHOTO_SNAPSHOT_MAX_RECENT) {
        snap->recent_ids[snap->recent_count].dev = dev;
        snap->recent_ids[snap->recent_count].ino = ino;
        snap->recent_count++;
    } else {
        memmove(&snap->recent_ids[0],
                &snap->recent_ids[1],
                (PHOTO_SNAPSHOT_MAX_RECENT - 1) * sizeof(PhotoId));
        snap->recent_ids[PHOTO_SNAPSHOT_MAX_RECENT - 1].dev = dev;
        snap->recent_ids[PHOTO_SNAPSHOT_MAX_RECENT - 1].ino = ino;
    }
}

static void
scan_recursive(const char *dir_path, int depth, scan_ctx_t *ctx) {
    DIR *dir;
    struct dirent *dp;
    char child_path[PATH_MAX];
    struct stat st;

    if (depth > PHOTO_SCAN_MAX_DEPTH) {
        return;
    }

    dir = opendir(dir_path);
    if (!dir) {
        return;
    }

    while ((dp = readdir(dir)) != NULL) {
        if (strcmp(dp->d_name, ".") == 0 || strcmp(dp->d_name, "..") == 0) {
            continue;
        }

        int written = snprintf(child_path, sizeof(child_path), "%s/%s", dir_path, dp->d_name);
        if (written < 0 || (size_t)written >= sizeof(child_path)) {
            continue;
        }

        if (lstat(child_path, &st) != 0) {
            continue;
        }

        if (S_ISDIR(st.st_mode)) {
            scan_recursive(child_path, depth + 1, ctx);
            continue;
        }

        if (!S_ISREG(st.st_mode)) {
            continue;
        }

        ShotFormat fmt = photo_watcher_detect_format(dp->d_name);
        if (fmt == SHOT_FMT_UNKNOWN) {
            continue;
        }

        int64_t m_sec = (int64_t)st.st_mtim.tv_sec;
        int64_t m_nsec = (int64_t)st.st_mtim.tv_nsec;

        if (ctx->record_snap != NULL) {
            record_recent_id(ctx->record_snap, st.st_dev, st.st_ino);
        }

        if (ctx->exclude_snap != NULL) {
            bool is_old_id = snapshot_contains_id(ctx->exclude_snap, st.st_dev, st.st_ino);
            if (ctx->exclude_snap->latest.valid) {
                int cmp = compare_mtime(m_sec,
                                        m_nsec,
                                        ctx->exclude_snap->latest.mtime_sec,
                                        ctx->exclude_snap->latest.mtime_nsec);
                if (cmp < 0) {
                    continue;
                }
                if (cmp == 0 && (is_old_id || strcmp(child_path, ctx->exclude_snap->latest.path) == 0)) {
                    continue;
                }
            } else if (is_old_id) {
                continue;
            }
        }

        if (!ctx->best.valid ||
            compare_mtime(m_sec, m_nsec, ctx->best.mtime_sec, ctx->best.mtime_nsec) > 0) {
            ctx->best.valid = true;
            snprintf(ctx->best.path, sizeof(ctx->best.path), "%s", child_path);
            snprintf(ctx->best.filename, sizeof(ctx->best.filename), "%s", dp->d_name);
            ctx->best.dev = st.st_dev;
            ctx->best.ino = st.st_ino;
            ctx->best.mtime_sec = m_sec;
            ctx->best.mtime_nsec = m_nsec;
            ctx->best.size = (st.st_size > 0) ? (uint64_t)st.st_size : 0;
            ctx->best.format = fmt;
        }
    }

    closedir(dir);
}

int
photo_watcher_snapshot(const char *root_dir, PhotoSnapshot *snap) {
    scan_ctx_t ctx;
    memset(snap, 0, sizeof(*snap));
    memset(&ctx, 0, sizeof(ctx));
    ctx.record_snap = snap;

    scan_recursive(root_dir, 0, &ctx);
    snap->latest = ctx.best;
    return 0;
}

int
photo_watcher_find_latest(const char *root_dir, PhotoEntry *out) {
    scan_ctx_t ctx;
    memset(out, 0, sizeof(*out));
    memset(&ctx, 0, sizeof(ctx));

    scan_recursive(root_dir, 0, &ctx);
    if (!ctx.best.valid) {
        return -1;
    }

    *out = ctx.best;
    return 0;
}

bool
photo_watcher_wait_flush(PhotoEntry *entry, uint32_t remaining_ms) {
    uint64_t start = monotonic_ms();
    struct stat st1;
    struct stat st2;

    if (!entry || !entry->valid) {
        return false;
    }

    for (;;) {
        if (stat(entry->path, &st1) == 0 && st1.st_size > 0) {
            sleep_ms(PHOTO_FLUSH_INTERVAL_MS);
            if (stat(entry->path, &st2) == 0 &&
                st2.st_size > 0 &&
                st2.st_size == st1.st_size) {
                entry->size = (uint64_t)st2.st_size;
                entry->mtime_sec = (int64_t)st2.st_mtim.tv_sec;
                entry->mtime_nsec = (int64_t)st2.st_mtim.tv_nsec;
                return true;
            }
        } else {
            sleep_ms(PHOTO_FLUSH_INTERVAL_MS);
        }

        if (monotonic_ms() - start >= (uint64_t)remaining_ms) {
            return false;
        }
    }
}

uint32_t
photo_watcher_wait_new(const char *root_dir,
                       const PhotoSnapshot *baseline,
                       uint32_t timeout_ms,
                       PhotoEntry *out) {
    uint64_t start = monotonic_ms();
    memset(out, 0, sizeof(*out));

    for (;;) {
        scan_ctx_t ctx;
        memset(&ctx, 0, sizeof(ctx));
        ctx.exclude_snap = baseline;

        scan_recursive(root_dir, 0, &ctx);
        if (ctx.best.valid) {
            uint64_t elapsed = monotonic_ms() - start;
            uint32_t rem = (elapsed < (uint64_t)timeout_ms)
                               ? (uint32_t)((uint64_t)timeout_ms - elapsed)
                               : PHOTO_FLUSH_INTERVAL_MS * 2U;
            if (rem < PHOTO_FLUSH_INTERVAL_MS * 2U) {
                rem = PHOTO_FLUSH_INTERVAL_MS * 2U;
            }

            if (photo_watcher_wait_flush(&ctx.best, rem)) {
                *out = ctx.best;
                return SHOT_STATUS_OK;
            }
            return SHOT_ERR_TIMEOUT;
        }

        if (monotonic_ms() - start >= (uint64_t)timeout_ms) {
            return SHOT_ERR_TIMEOUT;
        }

        sleep_ms(PHOTO_POLL_INTERVAL_MS);
    }
}

int
photo_watcher_send_error(int client_fd, uint32_t status) {
    ShotHeader hdr;
    hdr.magic = SHOT_HEADER_MAGIC;
    hdr.status = status;
    hdr.format = SHOT_FMT_UNKNOWN;
    hdr.filename_len = 0;
    hdr.data_len = 0;

    return send_all(client_fd, &hdr, sizeof(hdr));
}

int
photo_watcher_stream_buffer(int client_fd,
                            ShotFormat format,
                            const char *filename,
                            const uint8_t *data,
                            size_t data_len) {
    ShotHeader hdr;
    size_t fname_len = filename ? strlen(filename) : 0;

    if (!data || data_len == 0) {
        return photo_watcher_send_error(client_fd, SHOT_ERR_IO);
    }

    hdr.magic = SHOT_HEADER_MAGIC;
    hdr.status = SHOT_STATUS_OK;
    hdr.format = (uint32_t)format;
    hdr.filename_len = (uint32_t)fname_len;
    hdr.data_len = (uint64_t)data_len;

    if (send_all(client_fd, &hdr, sizeof(hdr)) != 0) {
        return -1;
    }
    if (fname_len > 0 && send_all(client_fd, filename, fname_len) != 0) {
        return -1;
    }

    size_t offset = 0;
    while (offset < data_len) {
        size_t chunk_len = data_len - offset;
        if (chunk_len > PS5_SHOTD_CHUNK_SIZE) {
            chunk_len = PS5_SHOTD_CHUNK_SIZE;
        }
        if (send_all(client_fd, data + offset, chunk_len) != 0) {
            return -1;
        }
        offset += chunk_len;
    }
    return 0;
}

int
photo_watcher_stream_file(int client_fd, const PhotoEntry *entry, int cleanup) {
    static uint8_t chunk[PS5_SHOTD_CHUNK_SIZE];
    int fd;
    struct stat st;
    ShotHeader hdr;
    uint64_t remaining;
    size_t fname_len;

    if (!entry || !entry->valid) {
        return photo_watcher_send_error(client_fd, SHOT_ERR_NOT_FOUND);
    }

    fd = open(entry->path, O_RDONLY);
    if (fd < 0) {
        klog_printf("[ps5-shotd] open(%s) failed: errno=%d\n", entry->path, errno);
        return photo_watcher_send_error(client_fd, SHOT_ERR_IO);
    }

    if (fstat(fd, &st) != 0 || st.st_size <= 0) {
        close(fd);
        return photo_watcher_send_error(client_fd, SHOT_ERR_IO);
    }

    fname_len = strlen(entry->filename);
    hdr.magic = SHOT_HEADER_MAGIC;
    hdr.status = SHOT_STATUS_OK;
    hdr.format = (uint32_t)entry->format;
    hdr.filename_len = (uint32_t)fname_len;
    hdr.data_len = (uint64_t)st.st_size;

    if (send_all(client_fd, &hdr, sizeof(hdr)) != 0) {
        close(fd);
        return -1;
    }

    if (fname_len > 0 && send_all(client_fd, entry->filename, fname_len) != 0) {
        close(fd);
        return -1;
    }

    remaining = hdr.data_len;
    while (remaining > 0) {
        size_t to_read = (remaining > sizeof(chunk)) ? sizeof(chunk) : (size_t)remaining;
        ssize_t n = read(fd, chunk, to_read);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            close(fd);
            return -1;
        }
        if (n == 0) {
            close(fd);
            return -1;
        }
        if (send_all(client_fd, chunk, (size_t)n) != 0) {
            close(fd);
            return -1;
        }
        remaining -= (uint64_t)n;
    }

    close(fd);

    if (cleanup) {
        if (unlink(entry->path) != 0) {
            klog_printf("[ps5-shotd] unlink(%s) failed: errno=%d\n", entry->path, errno);
        }
    }

    return 0;
}
