/* SPDX-License-Identifier: GPL-3.0-only */
#include "avcap_config.h"

#include <string.h>

/*
 * Firmware-specific libSceAvcap2 OpenVideo configuration records (720p/1080p/1440p/4K,
 * H.264 and HEVC) and OpenAudio configuration record (raw PCM float32 stereo 48 kHz).
 */

static void
put_u32(uint8_t *p, size_t off, uint32_t v) {
    memcpy(p + off, &v, sizeof(v));
}

static void
put_u64(uint8_t *p, size_t off, uint64_t v) {
    memcpy(p + off, &v, sizeof(v));
}

AvcapFwProfile
avcap_select_profile(uint32_t fw) {
    if (fw < 0x05000000U) {
        AvcapFwProfile p = {
            .name = "fw_4xx",
            .kind = AVCAP_LAYOUT_FW4,
            .record_size = 0x230U,
            .video_mode_offset = 0x218U,
            .shift = 0,
            .uses_qp = false,
        };
        return p;
    }
    if (fw < 0x06000000U) {
        AvcapFwProfile p = {
            .name = "fw_5xx",
            .kind = AVCAP_LAYOUT_FW5,
            .record_size = 0x298U,
            .video_mode_offset = 0x280U,
            .shift = 0,
            .uses_qp = false,
        };
        return p;
    }
    if (fw < 0x09000000U) {
        AvcapFwProfile p = {
            .name = "fw_6xx_8xx",
            .kind = AVCAP_LAYOUT_FW6_8,
            .record_size = 0x2a8U,
            .video_mode_offset = 0x280U,
            .shift = 0,
            .uses_qp = false,
        };
        return p;
    }
    if (fw < 0x10000000U) {
        AvcapFwProfile p = {
            .name = "fw_9xx",
            .kind = AVCAP_LAYOUT_SHIFTED,
            .record_size = 0x2c0U,
            .video_mode_offset = 0x280U,
            .shift = -0x20,
            .uses_qp = true,
        };
        return p;
    }
    if (fw < 0x11000000U) {
        AvcapFwProfile p = {
            .name = "fw_10xx",
            .kind = AVCAP_LAYOUT_SHIFTED,
            .record_size = 0x2c8U,
            .video_mode_offset = 0x288U,
            .shift = -0x18,
            .uses_qp = true,
        };
        return p;
    }
    if (fw < 0x13400000U) {
        AvcapFwProfile p = {
            .name = "fw_11xx_1339",
            .kind = AVCAP_LAYOUT_SHIFTED,
            .record_size = 0x2e0U,
            .video_mode_offset = 0x2a0U,
            .shift = 0,
            .uses_qp = false,
        };
        return p;
    }
    AvcapFwProfile p = {
        .name = "fw_1340_plus",
        .kind = AVCAP_LAYOUT_SHIFTED,
        .record_size = 0x2e8U,
        .video_mode_offset = 0x2a8U,
        .shift = 8,
        .uses_qp = false,
    };
    return p;
}

int
avcap_resource_for_resolution(AvcapResolution res) {
    return (res >= AVCAP_RES_1440P) ? AVCAP_RESOURCE_4K : AVCAP_RESOURCE_2K;
}

bool
avcap_hevc_needs_memory_reserve(uint32_t fw, AvcapCodec codec) {
    if (codec != AVCAP_CODEC_HEVC) {
        return false;
    }
    AvcapFwProfile prof = avcap_select_profile(fw);
    return (prof.kind == AVCAP_LAYOUT_SHIFTED && prof.shift >= 0);
}

static void
resolution_dims_and_rates(AvcapResolution res,
                          uint32_t *out_w,
                          uint32_t *out_h,
                          uint32_t *out_avg_bps,
                          uint32_t *out_peak_bps,
                          uint32_t *out_hevc_budget) {
    switch (res) {
    case AVCAP_RES_720P:
        *out_w = 1280U;
        *out_h = 720U;
        *out_avg_bps = 8000000U;
        *out_peak_bps = 12000000U;
        *out_hevc_budget = 0x40000U;
        break;
    case AVCAP_RES_1440P:
        *out_w = 2560U;
        *out_h = 1440U;
        *out_avg_bps = 25000000U;
        *out_peak_bps = 35000000U;
        *out_hevc_budget = 0xc0000U;
        break;
    case AVCAP_RES_4K:
        *out_w = 3840U;
        *out_h = 2160U;
        *out_avg_bps = 40000000U;
        *out_peak_bps = 50000000U;
        *out_hevc_budget = 0x100000U;
        break;
    case AVCAP_RES_1080P:
    default:
        *out_w = 1920U;
        *out_h = 1080U;
        *out_avg_bps = 15000000U;
        *out_peak_bps = 20000000U;
        *out_hevc_budget = 0x60000U;
        break;
    }
}

static uint32_t
fw4_resolution_enum(AvcapResolution res, uint32_t *out_w, uint32_t *out_h) {
    /* FW 4.xx resolution table has no 1440p: 3=720p, 4=1080p, 5=2160p */
    if (res == AVCAP_RES_720P) {
        *out_w = 1280U;
        *out_h = 720U;
        return 3U;
    }
    if (res == AVCAP_RES_4K) {
        *out_w = 3840U;
        *out_h = 2160U;
        return 5U;
    }
    *out_w = 1920U;
    *out_h = 1080U;
    return 4U;
}

static void
build_fw4_config(uint8_t *p,
                 uint32_t video_out_mode,
                 uint32_t resource_id,
                 AvcapResolution res) {
    uint32_t width = 1920U, height = 1080U;
    uint32_t average_bps = 15000000U, peak_bps = 20000000U, hevc_budget = 0x60000U;
    resolution_dims_and_rates(res, &width, &height, &average_bps, &peak_bps, &hevc_budget);
    (void)hevc_budget;

    uint32_t res_enum = fw4_resolution_enum(res, &width, &height);
    const uint32_t bits_per_frame = (uint32_t)(((uint64_t)peak_bps * 1001ULL) / 60000ULL);

    put_u64(p, 0x000, 0x230ULL);
    put_u64(p, 0x008, 0x28ULL);
    put_u32(p, 0x014, 2U);           /* purpose: Remote Play */
    put_u32(p, 0x018, res_enum);
    put_u32(p, 0x01c, 1U);           /* timing: 1 = 60 fps */
    put_u32(p, 0x028, resource_id);

    /* Rate block @ 0x90 (size 0x68, descriptor 0x20) */
    put_u64(p, 0x090, 0x68ULL);
    put_u64(p, 0x098, 0x20ULL);
    put_u32(p, 0x0a0, average_bps);
    put_u32(p, 0x0a4, peak_bps);
    put_u32(p, 0x0a8, bits_per_frame);
    put_u32(p, 0x0ac, 35U);          /* qp_min */
    put_u32(p, 0x0b0, 51U);          /* qp_max */

    /* Image block @ 0x148 (size 0xe8, descriptor 0x40, paste block @ 0x190) */
    put_u64(p, 0x148, 0xe8ULL);
    put_u64(p, 0x150, 0x40ULL);
    put_u32(p, 0x168, width);
    put_u32(p, 0x16c, height);
    put_u64(p, 0x190, 0x88ULL);
    memset(p + 0x198, 0xff, 0x80);

    put_u32(p, 0x218, video_out_mode);
    put_u32(p, 0x21c, 2U);           /* composited screen, including Home UI */
    put_u64(p, 0x220, 0x10ULL);
    put_u32(p, 0x228, 1U);
    p[0x22c] = 1;
}

static void
build_fw5_to_8_config(uint8_t *p,
                      const AvcapFwProfile *prof,
                      uint32_t video_out_mode,
                      uint32_t resource_id,
                      AvcapResolution res) {
    uint32_t width = 1920U, height = 1080U;
    uint32_t average_bps = 15000000U, peak_bps = 20000000U, hevc_budget = 0x60000U;
    resolution_dims_and_rates(res, &width, &height, &average_bps, &peak_bps, &hevc_budget);
    (void)hevc_budget;

    const uint32_t bits_per_frame = (uint32_t)(((uint64_t)peak_bps * 1001ULL) / 60000ULL);
    const bool has_extended_tail = (prof->kind == AVCAP_LAYOUT_FW6_8);

    put_u64(p, 0x000, (uint64_t)prof->record_size);
    put_u64(p, 0x008, 0x28ULL);
    put_u32(p, 0x010, 0U);           /* source kind: standard video */
    put_u32(p, 0x014, 2U);           /* purpose: Remote Play */
    put_u32(p, 0x018, (uint32_t)res);
    put_u32(p, 0x01c, 1U);           /* timing: 1 = 60 fps */
    put_u32(p, 0x020, 0U);           /* 8-bit SDR */
    put_u32(p, 0x024, 0U);           /* codec: 0 = H.264 */
    put_u32(p, 0x028, resource_id);

    /* Encoder / codec sub-headers shared by 5.xx and 6.xx-8.xx */
    put_u64(p, 0x030, 0x48ULL);
    put_u64(p, 0x038, 0x18ULL);
    p[0x048] = 1;
    put_u64(p, 0x050, 0x10ULL);
    p[0x058] = 1;
    p[0x05c] = 9;
    put_u64(p, 0x060, 0x18ULL);
    p[0x068] = 1;
    put_u64(p, 0x078, 0x18ULL);

    /* Rate block @ 0x90 (size 0xd0, descriptor 0x20) */
    put_u64(p, 0x090, 0xd0ULL);
    put_u64(p, 0x098, 0x20ULL);
    put_u32(p, 0x0a0, average_bps);
    put_u32(p, 0x0a4, peak_bps);
    put_u32(p, 0x0a8, bits_per_frame);
    put_u32(p, 0x0ac, 35U);          /* qp_min (0x23) */
    put_u32(p, 0x0b0, 51U);          /* qp_max (0x33) */
    put_u64(p, 0x0b8, 0x20ULL);
    put_u64(p, 0x0d8, 0x10ULL);
    p[0x0e0] = 1;
    put_u64(p, 0x0e8, 0x18ULL);
    p[0x0f0] = 1;
    p[0x0f4] = 0x19;
    put_u64(p, 0x150, 0x10ULL);

    /* Mode block @ 0x160 (size 0x50) */
    put_u64(p, 0x160, 0x50ULL);
    p[0x168] = 1;

    /* Image block @ 0x1b0 (0xe8 on 5.xx, 0xf8 on 6.xx-8.xx) */
    put_u64(p, 0x1b0, has_extended_tail ? 0xf8ULL : 0xe8ULL);
    put_u64(p, 0x1b8, 0x40ULL);
    put_u32(p, 0x1d0, width);
    put_u32(p, 0x1d4, height);
    put_u64(p, 0x1f8, 0x88ULL);
    memset(p + 0x200, 0xff, 0x80);

    put_u32(p, 0x280, video_out_mode);
    put_u32(p, 0x284, 2U);           /* composited screen, including Home UI */
    put_u64(p, 0x288, 0x10ULL);
    put_u32(p, 0x290, 1U);
    p[0x294] = 1;

    if (has_extended_tail) {
        put_u64(p, 0x298, 0x10ULL);
        put_u32(p, 0x2a0, 1U);
        p[0x2a4] = 0x6e;
    }
}

static void
build_shifted_config(uint8_t *p,
                     const AvcapFwProfile *prof,
                     uint32_t video_out_mode,
                     uint32_t resource_id,
                     AvcapResolution res,
                     AvcapCodec codec,
                     bool include_slices) {
    static const struct {
        size_t   at;
        uint64_t size;
    } k_headers[] = {
        {0x000, 0x2e0}, {0x008, 0x28}, {0x030, 0x58}, {0x038, 0x18},
        {0x050, 0x10},  {0x088, 0x30}, {0x0b8, 0xe0}, {0x0c0, 0x20},
        {0x0e0, 0x20},  {0x100, 0x20}, {0x120, 0x18}, {0x1e8, 0xf8},
        {0x1f0, 0x28},  {0x218, 0x88}, {0x2a8, 0x10},
    };

    const ptrdiff_t shift = prof->shift;
    uint32_t width = 1920U, height = 1080U;
    uint32_t average_bps = 15000000U, peak_bps = 20000000U, hevc_budget = 0x60000U;
    resolution_dims_and_rates(res, &width, &height, &average_bps, &peak_bps, &hevc_budget);
    (void)width;
    (void)height;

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

    /*
     * Above 1080p (1440p/4K), HEVC requires purpose 6 (VideoChat, preset 300)
     * because purpose 2 (Remote Play) fails memory reservation with 0x81950003.
     */
    const uint32_t purpose =
        (codec == AVCAP_CODEC_HEVC && res >= AVCAP_RES_1440P) ? 6U : 2U;

    put_u32(p, 0x10, 0U);                 /* source kind: standard video */
    put_u32(p, 0x14, purpose);
    put_u32(p, 0x18, (uint32_t)res);      /* 3=720p, 4=1080p, 5=1440p, 6=4K */
    put_u32(p, 0x1c, 1U);                 /* timing: 1 = 60 fps */
    put_u32(p, 0x20, 0U);                 /* 8-bit SDR */
    put_u32(p, 0x24, (uint32_t)codec);    /* 0 = H.264, 1 = HEVC */
    put_u32(p, 0x28, resource_id);        /* 180 (2K) or 182 (4K) */
    put_u32(p, 0x94, 60U);                /* IDR interval */

    if (prof->uses_qp && codec == AVCAP_CODEC_H264 && include_slices) {
        /* 9.xx / 10.xx H.264 slice control: request single-slice frames */
        put_u32(p, 0x40, 1U);
        put_u32(p, 0x44, 1U);
        put_u32(p, 0x48, 1U);
    }

    if (shift >= 0) {
        put_u32(p, 0xc8, average_bps);
        put_u32(p, 0xcc, peak_bps);
        put_u32(p, 0xd0, (uint32_t)(((uint64_t)peak_bps * 1001ULL) / 60000ULL));
    } else {
        size_t qp_off = (shift == -0x20) ? 0x160U : 0x178U;
        put_u32(p, qp_off, 22U);
        put_u32(p, qp_off + 4U, 24U);
    }

    put_u32(p, (size_t)((ptrdiff_t)0x2a0 + shift), video_out_mode);
    put_u32(p, (size_t)((ptrdiff_t)0x2a4 + shift), 2U); /* composited screen, including Home UI */
    put_u32(p, (size_t)((ptrdiff_t)0x2b0 + shift), 1U);
    p[(size_t)((ptrdiff_t)0x2b4 + shift)] = 1;

    if (shift >= 0 && codec == AVCAP_CODEC_HEVC) {
        /* Remote Play HEVC fields required for sceAvcap2Start on FW >= 11.00 */
        put_u32(p, 0x044, 1U);
        put_u32(p, 0x10c, hevc_budget);
        put_u64(p, 0x188, 0x10ULL);
        p[0x190] = 1;
        put_u32(p, 0x194, 1U);
        memset(p + (size_t)((ptrdiff_t)0x220 + shift), 0xff, 0x80);
        put_u64(p, (size_t)((ptrdiff_t)0x2b8 + shift), 0x10ULL);
        put_u32(p, (size_t)((ptrdiff_t)0x2c0 + shift), 1U);
        put_u32(p, (size_t)((ptrdiff_t)0x2c4 + shift), 0x6eU);
    }
}

size_t
avcap_build_video_config(uint32_t fw,
                         uint32_t video_out_mode,
                         uint32_t resource_id,
                         AvcapResolution res,
                         AvcapCodec codec,
                         bool include_slices,
                         uint8_t *dst,
                         size_t cap) {
    AvcapFwProfile prof = avcap_select_profile(fw);
    if (!dst || cap < prof.record_size) {
        return 0;
    }

    memset(dst, 0, cap);

    switch (prof.kind) {
    case AVCAP_LAYOUT_FW4:
        build_fw4_config(dst, video_out_mode, resource_id, res);
        break;
    case AVCAP_LAYOUT_FW5:
    case AVCAP_LAYOUT_FW6_8:
        build_fw5_to_8_config(dst, &prof, video_out_mode, resource_id, res);
        break;
    case AVCAP_LAYOUT_SHIFTED:
        build_shifted_config(dst, &prof, video_out_mode, resource_id, res, codec, include_slices);
        break;
    }

    return prof.record_size;
}

size_t
avcap_build_h264_1080p_config(uint32_t fw,
                              uint32_t video_out_mode,
                              uint32_t resource_id,
                              bool include_slices,
                              uint8_t *dst,
                              size_t cap) {
    return avcap_build_video_config(
        fw, video_out_mode, resource_id, AVCAP_RES_1080P, AVCAP_CODEC_H264, include_slices, dst, cap);
}

void
avcap_patch_hevc_memory(uint32_t fw,
                        uint8_t *config,
                        const uint8_t mem1[0x20],
                        const uint8_t mem2[0x20]) {
    if (!config || !mem1 || !mem2) {
        return;
    }
    AvcapFwProfile prof = avcap_select_profile(fw);
    if (prof.kind != AVCAP_LAYOUT_SHIFTED || prof.shift < 0) {
        return;
    }
    const size_t base = (size_t)((ptrdiff_t)0x198 + prof.shift);
    put_u64(config, base, 0x50ULL);
    put_u32(config, base + 0x08U, 1U);
    memcpy(config + base + 0x10U, mem1, 0x20U);
    memcpy(config + base + 0x30U, mem2, 0x20U);
}

void
avcap_build_audio_config(uint32_t resource_id, uint8_t dst[AVCAP_AUDIO_CONFIG_SIZE]) {
    if (!dst) {
        return;
    }
    memset(dst, 0, AVCAP_AUDIO_CONFIG_SIZE);
    put_u64(dst, 0x00, AVCAP_AUDIO_CONFIG_SIZE);
    put_u64(dst, 0x08, 0x18ULL);
    put_u32(dst, 0x10, 0U);
    put_u32(dst, 0x14, 2U);           /* purpose: Remote Play full game-audio mix */
    put_u32(dst, 0x18, 0U);           /* encoder: 0 = raw PCM float32 stereo 48 kHz */
    put_u32(dst, 0x1c, resource_id);  /* ResourceArbitrator ID (180 or 182) */
    put_u64(dst, 0x20, 0x10ULL);
    put_u32(dst, 0x28, 0U);           /* bitrate (unused for raw PCM) */
    put_u32(dst, 0x30, 0U);           /* frame_index */
}
