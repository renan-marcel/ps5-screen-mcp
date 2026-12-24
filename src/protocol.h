/* SPDX-License-Identifier: GPL-3.0-only */
#ifndef PS5_SHOTD_PROTOCOL_H
#define PS5_SHOTD_PROTOCOL_H

#include <stdint.h>

#define PS5_SHOTD_VERSION "0.1.0"

#ifndef PS5_SHOTD_DEFAULT_PORT
#define PS5_SHOTD_DEFAULT_PORT 9095
#endif

#define PS5_SHOTD_DATA_DIR "/data/ps5-screen-mcp"
#define PS5_PHOTO_ROOT     "/user/av_contents/photo"
#define PS5_SHOTD_CHUNK_SIZE (64U * 1024U)

/* Little-endian magic integer 0x50533553 ("PS5S") */
#define SHOT_HEADER_MAGIC 0x50533553U

typedef enum ShotFormat {
    SHOT_FMT_UNKNOWN = 0,
    SHOT_FMT_PNG     = 1,
    SHOT_FMT_JPG     = 2,
    SHOT_FMT_JXR     = 3,
    SHOT_FMT_H264    = 4
} ShotFormat;

/*
 * Status codes returned in ShotHeader.status.
 *
 * Values in the 0x80000000..0xFFFFFFFF range represent raw SCE error codes
 * returned directly by PS5 system libraries/syscalls.
 * Small positive values (1..0x0FFF) are daemon-level status codes.
 */
typedef enum ShotStatus {
    SHOT_STATUS_OK               = 0,
    SHOT_ERR_INVALID_ARG         = 1,
    SHOT_ERR_TIMEOUT             = 2,
    SHOT_ERR_NOT_FOUND           = 3,
    SHOT_ERR_IO                  = 4,
    SHOT_ERR_CAPTURE_UNAVAILABLE = 5,
    SHOT_ERR_PRIVILEGE           = 6,
    SHOT_ERR_INTERNAL            = 7,
    SHOT_ERR_AUTH                = 8,
    SHOT_ERR_RATE_LIMIT          = 9
} ShotStatus;

/*
 * Packed Little-Endian binary response header for CAPTURE and LATEST.
 * Immediately followed on the wire by:
 *   char    filename[filename_len];  (UTF-8, no NUL terminator)
 *   uint8_t data[data_len];          (raw image or H.264 bitstream bytes)
 */
typedef struct __attribute__((packed)) ShotHeader {
    uint32_t magic;        /* 0x50533553 ("PS5S") */
    uint32_t status;       /* 0 = OK, != 0 = ShotStatus or raw SCE error code */
    uint32_t format;       /* ShotFormat: 1=PNG, 2=JPG, 3=JXR, 4=H264, 0=unknown */
    uint32_t filename_len; /* Length of filename in bytes */
    uint64_t data_len;     /* Length of raw payload data in bytes */
} ShotHeader;

_Static_assert(sizeof(ShotHeader) == 24, "ShotHeader must be exactly 24 bytes");

#endif /* PS5_SHOTD_PROTOCOL_H */
