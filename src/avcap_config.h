/* SPDX-License-Identifier: GPL-3.0-only */
#ifndef PS5_SHOTD_AVCAP_CONFIG_H
#define PS5_SHOTD_AVCAP_CONFIG_H

#include "protocol.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define AVCAP_RECORD_CAPACITY      0x300U
#define AVCAP_AUDIO_CONFIG_SIZE    0x38U
#define AVCAP_RESOURCE_2K          180
#define AVCAP_RESOURCE_4K          182

typedef enum AvcapLayoutKind {
    AVCAP_LAYOUT_FW4     = 1, /* 4.00-4.51: 0x230 bytes, video_out_mode @ 0x218 */
    AVCAP_LAYOUT_FW5     = 2, /* 5.00-5.50: 0x298 bytes, video_out_mode @ 0x280 */
    AVCAP_LAYOUT_FW6_8   = 3, /* 6.00-8.xx: 0x2a8 bytes, video_out_mode @ 0x280 */
    AVCAP_LAYOUT_SHIFTED = 4  /* 9.xx (0x2c0), 10.xx (0x2c8), 11.00-13.39 (0x2e0), 13.40+ (0x2e8) */
} AvcapLayoutKind;

typedef struct AvcapFwProfile {
    const char     *name;
    AvcapLayoutKind kind;
    size_t          record_size;
    size_t          video_mode_offset;
    ptrdiff_t       shift;
    bool            uses_qp;
} AvcapFwProfile;

/*
 * Select the libSceAvcap2 OpenVideo config layout profile for a PS5 firmware
 * version as returned by kernel_get_fw_version() (e.g. 0x04030000, 0x13600007).
 */
AvcapFwProfile avcap_select_profile(uint32_t fw);

/*
 * Return the ResourceArbitrator profile ID for the requested resolution:
 * 180 (scanin[2K]) for 720p/1080p, 182 (scanin[4K]) for 1440p/4K.
 */
int avcap_resource_for_resolution(AvcapResolution res);

/*
 * Return true if the firmware profile requires reserving HEVC encoder memory
 * (yN0w4tWivqs / 96UQhNnBlxc) before sceAvcap2OpenVideo/Start.
 */
bool avcap_hevc_needs_memory_reserve(uint32_t fw, AvcapCodec codec);

/*
 * Build a libSceAvcap2 OpenVideo configuration record for the requested
 * firmware, resolution (720p/1080p/1440p/4K), codec (H.264/HEVC), and
 * ResourceArbitrator ID.
 *
 * Returns the exact record_size written into dst, or 0 if dst is NULL or cap
 * is smaller than the profile's record_size.
 */
size_t avcap_build_video_config(uint32_t fw,
                                uint32_t video_out_mode,
                                uint32_t resource_id,
                                AvcapResolution res,
                                AvcapCodec codec,
                                bool include_slices,
                                uint8_t *dst,
                                size_t cap);

/*
 * Backwards-compatible wrapper for 1920x1080 H.264 configuration.
 */
size_t avcap_build_h264_1080p_config(uint32_t fw,
                                     uint32_t video_out_mode,
                                     uint32_t resource_id,
                                     bool include_slices,
                                     uint8_t *dst,
                                     size_t cap);

/*
 * Patch HEVC encoder memory descriptors returned by yN0w4tWivqs into a
 * previously built shifted (>=11.00) config record.
 */
void avcap_patch_hevc_memory(uint32_t fw,
                             uint8_t *config,
                             const uint8_t mem1[0x20],
                             const uint8_t mem2[0x20]);

/*
 * Build the 0x38-byte sceAvcap2OpenAudio config for raw PCM float32 stereo 48kHz
 * full game-audio mix tied to resource_id (180 or 182).
 */
void avcap_build_audio_config(uint32_t resource_id, uint8_t dst[AVCAP_AUDIO_CONFIG_SIZE]);

#endif /* PS5_SHOTD_AVCAP_CONFIG_H */
