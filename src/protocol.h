/* SPDX-License-Identifier: GPL-3.0-only */
#ifndef PS5_SHOTD_PROTOCOL_H
#define PS5_SHOTD_PROTOCOL_H

#include <stdbool.h>
#include <stdint.h>

#define PS5_SHOTD_VERSION "0.3.1"

#ifndef PS5_SHOTD_DEFAULT_PORT
#define PS5_SHOTD_DEFAULT_PORT 9095
#endif

#define PS5_SHOTD_DATA_DIR      "/data/ps5-screen-mcp"
#define PS5_SHOTD_QUIET_FILE    "quiet"
#define PS5_PHOTO_ROOT          "/user/av_contents/photo"
#define PS5_SHOTD_CHUNK_SIZE    (64U * 1024U)
#define PS5_STREAM_DEFAULT_SEC  30U
#define PS5_STREAM_MAX_SEC      120U
#define PS5_BURST_DEFAULT_MS    1500U
#define PS5_BURST_MIN_MS        200U
#define PS5_BURST_MAX_MS        5000U
#define PS5_BURST_DEFAULT_FRAMES 6U
#define PS5_BURST_MAX_FRAMES    30U
#define STREAM_FLAG_IDR         0x00000001U
#define STREAM_FLAG_AUDIO       0x00000002U

/* Little-endian magic integer 0x50533553 ("PS5S") */
#define SHOT_HEADER_MAGIC 0x50533553U

typedef enum ShotFormat {
    SHOT_FMT_UNKNOWN = 0,
    SHOT_FMT_PNG     = 1,
    SHOT_FMT_JPG     = 2,
    SHOT_FMT_JXR     = 3,
    SHOT_FMT_H264    = 4,
    SHOT_FMT_HEVC    = 5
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

/*
 * Packed Little-Endian per-frame header sent after the initial ShotHeader
 * (with data_len == 0) + filename in STREAM mode.
 * data_len == 0 indicates clean End-Of-Stream (EOS).
 */
typedef struct __attribute__((packed)) StreamFrameHeader {
    uint64_t pts_us;   /* Timestamp relative to stream start in microseconds (CLOCK_MONOTONIC) */
    uint32_t flags;    /* Bit 0 (STREAM_FLAG_IDR) = 1 if frame contains an IDR NAL */
    uint32_t data_len; /* H.264 Annex-B payload bytes following this header; 0 = EOS */
} StreamFrameHeader;

_Static_assert(sizeof(StreamFrameHeader) == 16, "StreamFrameHeader must be exactly 16 bytes");

/*
 * Parse optional <max_sec> argument for STREAM command.
 * Empty/whitespace uses PS5_STREAM_DEFAULT_SEC.
 * Accepts integers in [1, PS5_STREAM_MAX_SEC]; rejects anything else.
 */
typedef enum AvcapResolution {
    AVCAP_RES_720P  = 3,
    AVCAP_RES_1080P = 4,
    AVCAP_RES_1440P = 5,
    AVCAP_RES_4K    = 6
} AvcapResolution;

typedef enum AvcapCodec {
    AVCAP_CODEC_H264 = 0,
    AVCAP_CODEC_HEVC = 1
} AvcapCodec;

typedef struct ShotCaptureArgs {
    int             cleanup;
    uint32_t        timeout_ms;
    AvcapResolution resolution;
    AvcapCodec      codec;
} ShotCaptureArgs;

typedef struct ShotStreamArgs {
    uint32_t        max_sec;
    AvcapResolution resolution;
    AvcapCodec      codec;
    bool            audio;
} ShotStreamArgs;

typedef struct ShotBurstArgs {
    uint32_t        duration_ms;
    uint32_t        max_frames;
    AvcapResolution resolution;
    AvcapCodec      codec;
    bool            audio;
} ShotBurstArgs;

bool shot_parse_resolution(const char *tok, AvcapResolution *out_res);
bool shot_parse_codec(const char *tok, AvcapCodec *out_codec);
const char *shot_resolution_name(AvcapResolution res);
const char *shot_codec_name(AvcapCodec codec);

bool shot_parse_capture_args(const char *args, ShotCaptureArgs *out);
bool shot_parse_stream_args(const char *args, ShotStreamArgs *out);
bool shot_parse_burst_args_ex(const char *args, ShotBurstArgs *out);

bool shot_parse_stream_max_sec(const char *args, uint32_t *out_max_sec);

/*
 * Parse optional <duration_ms> [max_frames] arguments for BURST command.
 * Empty/whitespace uses PS5_BURST_DEFAULT_MS and PS5_BURST_DEFAULT_FRAMES.
 */
bool shot_parse_burst_args(const char *args,
                           uint32_t *out_duration_ms,
                           uint32_t *out_max_frames);

/*
 * Parse CLI arguments for ps5-shotd (optional TCP port and --quiet/-q flag).
 */
void shot_parse_cli_args(int argc, char **argv, uint16_t *out_port, bool *out_quiet);

/*
 * Check whether <data_dir>/quiet exists to suppress the startup TV toast.
 */
bool shot_has_quiet_marker(const char *data_dir);

#endif /* PS5_SHOTD_PROTOCOL_H */
