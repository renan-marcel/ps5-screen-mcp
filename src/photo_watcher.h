/* SPDX-License-Identifier: GPL-3.0-only */
#ifndef PS5_SHOTD_PHOTO_WATCHER_H
#define PS5_SHOTD_PHOTO_WATCHER_H

#include "protocol.h"

#include <limits.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>
#include <time.h>

#ifndef PATH_MAX
#define PATH_MAX 1024
#endif

#define PHOTO_SNAPSHOT_MAX_RECENT 64

typedef struct PhotoEntry {
    bool       valid;
    char       path[PATH_MAX];
    char       filename[256];
    dev_t      dev;
    ino_t      ino;
    int64_t    mtime_sec;
    int64_t    mtime_nsec;
    uint64_t   size;
    ShotFormat format;
} PhotoEntry;

typedef struct PhotoId {
    dev_t dev;
    ino_t ino;
} PhotoId;

typedef struct PhotoSnapshot {
    PhotoEntry latest;
    size_t     recent_count;
    PhotoId    recent_ids[PHOTO_SNAPSHOT_MAX_RECENT];
} PhotoSnapshot;

ShotFormat photo_watcher_detect_format(const char *filename);
int photo_watcher_snapshot(const char *root_dir, PhotoSnapshot *snap);
int photo_watcher_find_latest(const char *root_dir, PhotoEntry *out);
bool photo_watcher_wait_flush(PhotoEntry *entry, uint32_t remaining_ms);
uint32_t photo_watcher_wait_new(const char *root_dir,
                                const PhotoSnapshot *baseline,
                                uint32_t timeout_ms,
                                PhotoEntry *out);
int photo_watcher_send_all(int fd, const void *buf, size_t len);
int photo_watcher_send_error(int client_fd, uint32_t status);
int photo_watcher_stream_buffer(int client_fd,
                                ShotFormat format,
                                const char *filename,
                                const uint8_t *data,
                                size_t data_len);
int photo_watcher_stream_file(int client_fd, const PhotoEntry *entry, int cleanup);

#endif /* PS5_SHOTD_PHOTO_WATCHER_H */
