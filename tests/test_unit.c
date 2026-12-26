/* SPDX-License-Identifier: GPL-3.0-only */
#include "avcap_config.h"
#include "photo_watcher.h"
#include "pin.h"
#include "protocol.h"

#include <assert.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static uint32_t
get_u32(const uint8_t *p, size_t off) {
    uint32_t v = 0;
    memcpy(&v, p + off, sizeof(v));
    return v;
}

static uint64_t
get_u64(const uint8_t *p, size_t off) {
    uint64_t v = 0;
    memcpy(&v, p + off, sizeof(v));
    return v;
}

static void
test_protocol_header(void) {
    assert(sizeof(ShotHeader) == 24);
    assert(sizeof(StreamFrameHeader) == 16);
    assert(SHOT_HEADER_MAGIC == 0x50533553U);
    assert(SHOT_FMT_PNG == 1);
    assert(SHOT_FMT_JPG == 2);
    assert(SHOT_FMT_JXR == 3);
    assert(SHOT_FMT_H264 == 4);
    assert(SHOT_FMT_HEVC == 5);
    assert(SHOT_ERR_AUTH == 8);
    assert(SHOT_ERR_RATE_LIMIT == 9);
    assert(PS5_STREAM_DEFAULT_SEC == 30U);
    assert(PS5_STREAM_MAX_SEC == 120U);
    assert(STREAM_FLAG_IDR == 1U);
    assert(STREAM_FLAG_AUDIO == 2U);
}

static void
test_stream_arg_validation(void) {
    uint32_t max_sec = 0;

    /* Default when omitted or blank */
    assert(shot_parse_stream_max_sec(NULL, &max_sec) == true);
    assert(max_sec == PS5_STREAM_DEFAULT_SEC);
    assert(shot_parse_stream_max_sec("", &max_sec) == true);
    assert(max_sec == PS5_STREAM_DEFAULT_SEC);
    assert(shot_parse_stream_max_sec("   \t ", &max_sec) == true);
    assert(max_sec == PS5_STREAM_DEFAULT_SEC);

    /* Valid boundaries and whitespace */
    assert(shot_parse_stream_max_sec("1", &max_sec) == true);
    assert(max_sec == 1U);
    assert(shot_parse_stream_max_sec(" 45  ", &max_sec) == true);
    assert(max_sec == 45U);
    assert(shot_parse_stream_max_sec("120", &max_sec) == true);
    assert(max_sec == 120U);

    /* Invalid values */
    assert(shot_parse_stream_max_sec("0", &max_sec) == false);
    assert(shot_parse_stream_max_sec("121", &max_sec) == false);
    assert(shot_parse_stream_max_sec("-5", &max_sec) == false);
    assert(shot_parse_stream_max_sec("+10", &max_sec) == false);
    assert(shot_parse_stream_max_sec("10abc", &max_sec) == false);
    assert(shot_parse_stream_max_sec("10 20", &max_sec) == false);
    assert(shot_parse_stream_max_sec("abc", &max_sec) == false);
    assert(shot_parse_stream_max_sec("99999999999999999999999", &max_sec) == false);
    assert(shot_parse_stream_max_sec("10", NULL) == false);
}

static void
test_burst_arg_validation(void) {
    uint32_t dur_ms = 0;
    uint32_t max_frames = 0;

    assert(shot_parse_burst_args(NULL, &dur_ms, &max_frames) == true);
    assert(dur_ms == PS5_BURST_DEFAULT_MS && max_frames == PS5_BURST_DEFAULT_FRAMES);

    assert(shot_parse_burst_args("   ", &dur_ms, &max_frames) == true);
    assert(dur_ms == PS5_BURST_DEFAULT_MS && max_frames == PS5_BURST_DEFAULT_FRAMES);

    assert(shot_parse_burst_args("2000", &dur_ms, &max_frames) == true);
    assert(dur_ms == 2000U && max_frames == PS5_BURST_DEFAULT_FRAMES);

    assert(shot_parse_burst_args("200 1", &dur_ms, &max_frames) == true);
    assert(dur_ms == 200U && max_frames == 1U);

    assert(shot_parse_burst_args(" 5000   30 ", &dur_ms, &max_frames) == true);
    assert(dur_ms == 5000U && max_frames == 30U);

    /* Invalid cases */
    assert(shot_parse_burst_args("199 6", &dur_ms, &max_frames) == false);
    assert(shot_parse_burst_args("5001 6", &dur_ms, &max_frames) == false);
    assert(shot_parse_burst_args("1000 0", &dur_ms, &max_frames) == false);
    assert(shot_parse_burst_args("1000 31", &dur_ms, &max_frames) == false);
    assert(shot_parse_burst_args("1000 6 extra", &dur_ms, &max_frames) == false);
    assert(shot_parse_burst_args("-500 6", &dur_ms, &max_frames) == false);
    assert(shot_parse_burst_args("abc 6", &dur_ms, &max_frames) == false);
    assert(shot_parse_burst_args("1000", NULL, &max_frames) == false);
}

static void
test_cli_and_quiet_marker(void) {
    uint16_t port = 0;
    bool quiet = true;

    char *argv1[] = {"ps5-shotd.elf"};
    shot_parse_cli_args(1, argv1, &port, &quiet);
    assert(port == PS5_SHOTD_DEFAULT_PORT && quiet == false);

    char *argv2[] = {"ps5-shotd.elf", "--quiet"};
    shot_parse_cli_args(2, argv2, &port, &quiet);
    assert(port == PS5_SHOTD_DEFAULT_PORT && quiet == true);

    char *argv3[] = {"ps5-shotd.elf", "9195", "-q"};
    shot_parse_cli_args(3, argv3, &port, &quiet);
    assert(port == 9195U && quiet == true);

    char *argv4[] = {"ps5-shotd.elf", "--quiet", "9295"};
    shot_parse_cli_args(3, argv4, &port, &quiet);
    assert(port == 9295U && quiet == true);

    char dir_tmpl[] = "/tmp/ps5shotd_quiet_XXXXXX";
    char *dir = mkdtemp(dir_tmpl);
    assert(dir != NULL);
    assert(shot_has_quiet_marker(dir) == false);

    char marker[256];
    snprintf(marker, sizeof(marker), "%s/%s", dir, PS5_SHOTD_QUIET_FILE);
    int fd = open(marker, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    assert(fd >= 0);
    close(fd);
    assert(shot_has_quiet_marker(dir) == true);

    (void)unlink(marker);
    (void)rmdir(dir);
}

static void
test_avcap_firmware_profiles(void) {
    uint8_t buf[AVCAP_RECORD_CAPACITY];
    const uint32_t mode = 0x1234U;
    const uint32_t res = 180U;

    /* 4.03 / 4.51 -> 0x230 */
    AvcapFwProfile p4 = avcap_select_profile(0x04030000U);
    assert(strcmp(p4.name, "fw_4xx") == 0);
    assert(p4.record_size == 0x230U);
    assert(p4.video_mode_offset == 0x218U);
    assert(avcap_build_h264_1080p_config(0x04030000U, mode, res, true, buf, sizeof(buf)) == 0x230U);
    assert(get_u64(buf, 0x000) == 0x230ULL);
    assert(get_u64(buf, 0x090) == 0x68ULL);
    assert(get_u64(buf, 0x148) == 0xe8ULL);
    assert(get_u32(buf, 0x168) == 1920U && get_u32(buf, 0x16c) == 1080U);
    assert(get_u32(buf, 0x218) == mode && get_u32(buf, 0x21c) == 2U);
    assert(buf[0x22c] == 1);

    /* 5.00 / 5.50 -> 0x298 */
    AvcapFwProfile p5 = avcap_select_profile(0x05500000U);
    assert(strcmp(p5.name, "fw_5xx") == 0);
    assert(p5.record_size == 0x298U);
    assert(p5.video_mode_offset == 0x280U);
    assert(avcap_build_h264_1080p_config(0x05500000U, mode, res, true, buf, sizeof(buf)) == 0x298U);
    assert(get_u64(buf, 0x000) == 0x298ULL);
    assert(get_u64(buf, 0x1b0) == 0xe8ULL);
    assert(get_u32(buf, 0x1d0) == 1920U && get_u32(buf, 0x1d4) == 1080U);
    assert(get_u32(buf, 0x280) == mode && get_u32(buf, 0x284) == 2U);
    assert(buf[0x294] == 1);

    /* 6.02 / 7.61 / 8.40 -> 0x2a8 */
    AvcapFwProfile p68 = avcap_select_profile(0x07610000U);
    assert(strcmp(p68.name, "fw_6xx_8xx") == 0);
    assert(p68.record_size == 0x2a8U);
    assert(avcap_build_h264_1080p_config(0x07610000U, mode, res, true, buf, sizeof(buf)) == 0x2a8U);
    assert(get_u64(buf, 0x000) == 0x2a8ULL);
    assert(get_u64(buf, 0x1b0) == 0xf8ULL);
    assert(get_u32(buf, 0x280) == mode && get_u32(buf, 0x284) == 2U);
    assert(get_u64(buf, 0x298) == 0x10ULL && buf[0x2a4] == 0x6e);

    /* 9.60 -> 0x2c0 (with and without slices) */
    AvcapFwProfile p9 = avcap_select_profile(0x09600004U);
    assert(strcmp(p9.name, "fw_9xx") == 0);
    assert(p9.record_size == 0x2c0U && p9.uses_qp == true);
    assert(avcap_build_h264_1080p_config(0x09600004U, mode, res, true, buf, sizeof(buf)) == 0x2c0U);
    assert(get_u64(buf, 0x000) == 0x2c0ULL);
    assert(get_u32(buf, 0x044) == 1U && get_u32(buf, 0x160) == 22U);
    assert(get_u32(buf, 0x280) == mode && get_u32(buf, 0x284) == 2U);
    assert(avcap_build_h264_1080p_config(0x09600004U, mode, res, false, buf, sizeof(buf)) == 0x2c0U);
    assert(get_u32(buf, 0x044) == 0U);

    /* 10.20 -> 0x2c8 */
    AvcapFwProfile p10 = avcap_select_profile(0x10200000U);
    assert(strcmp(p10.name, "fw_10xx") == 0);
    assert(p10.record_size == 0x2c8U && p10.video_mode_offset == 0x288U);
    assert(avcap_build_h264_1080p_config(0x10200000U, mode, res, true, buf, sizeof(buf)) == 0x2c8U);
    assert(get_u64(buf, 0x000) == 0x2c8ULL);
    assert(get_u32(buf, 0x178) == 22U && get_u32(buf, 0x288) == mode && get_u32(buf, 0x28c) == 2U);

    /* 11.40 / 13.00 -> 0x2e0 */
    AvcapFwProfile p11 = avcap_select_profile(0x13000000U);
    assert(strcmp(p11.name, "fw_11xx_1339") == 0);
    assert(p11.record_size == 0x2e0U && p11.video_mode_offset == 0x2a0U);
    assert(avcap_build_h264_1080p_config(0x13000000U, mode, res, true, buf, sizeof(buf)) == 0x2e0U);
    assert(get_u64(buf, 0x000) == 0x2e0ULL);
    assert(get_u32(buf, 0x2a0) == mode && get_u32(buf, 0x2a4) == 2U);

    /* 13.60 -> 0x2e8 */
    AvcapFwProfile p136 = avcap_select_profile(0x13600007U);
    assert(strcmp(p136.name, "fw_1340_plus") == 0);
    assert(p136.record_size == 0x2e8U && p136.video_mode_offset == 0x2a8U);
    assert(avcap_build_h264_1080p_config(0x13600007U, mode, res, true, buf, sizeof(buf)) == 0x2e8U);
    assert(get_u64(buf, 0x000) == 0x2e8ULL);
    assert(get_u32(buf, 0x2a8) == mode && get_u32(buf, 0x2ac) == 2U);

    /* 14.00 - 14.42 -> 0x2e8 (fw_1340_plus) */
    AvcapFwProfile p140 = avcap_select_profile(0x14000000U);
    AvcapFwProfile p1442 = avcap_select_profile(0x14420000U);
    assert(strcmp(p140.name, "fw_1340_plus") == 0 && p140.record_size == 0x2e8U);
    assert(strcmp(p1442.name, "fw_1340_plus") == 0 && p1442.record_size == 0x2e8U);
    assert(avcap_build_h264_1080p_config(0x14420000U, mode, res, true, buf, sizeof(buf)) == 0x2e8U);
    assert(avcap_hevc_needs_memory_reserve(0x14420000U, AVCAP_CODEC_HEVC) == true);

    /* Undersized buffer rejected cleanly */
    assert(avcap_build_h264_1080p_config(0x13600007U, mode, res, true, buf, 0x100U) == 0U);
    assert(avcap_build_h264_1080p_config(0x04030000U, mode, res, true, NULL, sizeof(buf)) == 0U);

    /* Resolution -> resource mapping */
    assert(avcap_resource_for_resolution(AVCAP_RES_720P) == AVCAP_RESOURCE_2K);
    assert(avcap_resource_for_resolution(AVCAP_RES_1080P) == AVCAP_RESOURCE_2K);
    assert(avcap_resource_for_resolution(AVCAP_RES_1440P) == AVCAP_RESOURCE_4K);
    assert(avcap_resource_for_resolution(AVCAP_RES_4K) == AVCAP_RESOURCE_4K);

    /* 4K HEVC on 13.60 -> purpose 6 (VideoChat), codec 1, res 6, resource 182, budget 0x100000 */
    assert(avcap_hevc_needs_memory_reserve(0x13600007U, AVCAP_CODEC_HEVC) == true);
    assert(avcap_hevc_needs_memory_reserve(0x10200000U, AVCAP_CODEC_HEVC) == false);
    assert(avcap_build_video_config(0x13600007U,
                                    mode,
                                    AVCAP_RESOURCE_4K,
                                    AVCAP_RES_4K,
                                    AVCAP_CODEC_HEVC,
                                    true,
                                    buf,
                                    sizeof(buf)) == 0x2e8U);
    assert(get_u32(buf, 0x14) == 6U);
    assert(get_u32(buf, 0x18) == (uint32_t)AVCAP_RES_4K);
    assert(get_u32(buf, 0x24) == (uint32_t)AVCAP_CODEC_HEVC);
    assert(get_u32(buf, 0x28) == (uint32_t)AVCAP_RESOURCE_4K);
    assert(get_u32(buf, 0x10c) == 0x100000U);

    uint8_t m1[0x20];
    uint8_t m2[0x20];
    memset(m1, 0xaa, sizeof(m1));
    memset(m2, 0xbb, sizeof(m2));
    avcap_patch_hevc_memory(0x13600007U, buf, m1, m2);
    assert(get_u64(buf, 0x1a0) == 0x50ULL);
    assert(get_u32(buf, 0x1a8) == 1U);
    assert(buf[0x1b0] == 0xaa && buf[0x1d0] == 0xbb);

    /* 720p H.264 on 4.03 -> res enum 3, dims 1280x720 */
    assert(avcap_build_video_config(0x04030000U,
                                    mode,
                                    AVCAP_RESOURCE_2K,
                                    AVCAP_RES_720P,
                                    AVCAP_CODEC_H264,
                                    false,
                                    buf,
                                    sizeof(buf)) == 0x230U);
    assert(get_u32(buf, 0x18) == 3U && get_u32(buf, 0x168) == 1280U && get_u32(buf, 0x16c) == 720U);

    /* Audio config (raw PCM float32 stereo 48kHz) */
    uint8_t acfg[AVCAP_AUDIO_CONFIG_SIZE];
    avcap_build_audio_config(AVCAP_RESOURCE_4K, acfg);
    assert(get_u64(acfg, 0x00) == AVCAP_AUDIO_CONFIG_SIZE);
    assert(get_u32(acfg, 0x14) == 2U);
    assert(get_u32(acfg, 0x18) == 0U);
    assert(get_u32(acfg, 0x1c) == (uint32_t)AVCAP_RESOURCE_4K);
}

static void
test_extended_command_parsers(void) {
    ShotCaptureArgs ca;
    assert(shot_parse_capture_args("1 5000 4k hevc", &ca) == true);
    assert(ca.cleanup == 1 && ca.timeout_ms == 5000U &&
           ca.resolution == AVCAP_RES_4K && ca.codec == AVCAP_CODEC_HEVC);
    assert(shot_parse_capture_args("0 3000 720p", &ca) == true);
    assert(ca.cleanup == 0 && ca.resolution == AVCAP_RES_720P && ca.codec == AVCAP_CODEC_H264);
    assert(shot_parse_capture_args("1 5000 8k", &ca) == false);

    ShotStreamArgs sa;
    assert(shot_parse_stream_args("45 1440p hevc 1", &sa) == true);
    assert(sa.max_sec == 45U && sa.resolution == AVCAP_RES_1440P &&
           sa.codec == AVCAP_CODEC_HEVC && sa.audio == true);
    assert(shot_parse_stream_args("20 720p h264 0", &sa) == true);
    assert(sa.max_sec == 20U && sa.resolution == AVCAP_RES_720P &&
           sa.codec == AVCAP_CODEC_H264 && sa.audio == false);
    assert(shot_parse_stream_args("20 1080p vp9 1", &sa) == false);

    ShotBurstArgs ba;
    assert(shot_parse_burst_args_ex("1500 6 4k hevc 1", &ba) == true);
    assert(ba.duration_ms == 1500U && ba.max_frames == 6U &&
           ba.resolution == AVCAP_RES_4K && ba.codec == AVCAP_CODEC_HEVC && ba.audio == true);
    assert(shot_parse_burst_args_ex("1500 6 1080p h264 maybe", &ba) == false);
}

static void
test_format_detection(void) {
    assert(photo_watcher_detect_format("shot.png") == SHOT_FMT_PNG);
    assert(photo_watcher_detect_format("SHOT.PNG") == SHOT_FMT_PNG);
    assert(photo_watcher_detect_format("shot.jpg") == SHOT_FMT_JPG);
    assert(photo_watcher_detect_format("shot.JPEG") == SHOT_FMT_JPG);
    assert(photo_watcher_detect_format("hdr.jxr") == SHOT_FMT_JXR);
    assert(photo_watcher_detect_format("avcap2_1080p.h264") == SHOT_FMT_H264);
    assert(photo_watcher_detect_format("avcap2_4k.hevc") == SHOT_FMT_HEVC);
    assert(photo_watcher_detect_format("notes.txt") == SHOT_FMT_UNKNOWN);
    assert(photo_watcher_detect_format("noext") == SHOT_FMT_UNKNOWN);
    assert(photo_watcher_detect_format(NULL) == SHOT_FMT_UNKNOWN);
}

static void
test_pin_lifecycle_and_lockout(void) {
    char dir_tmpl[] = "/tmp/ps5shotd_test_XXXXXX";
    char *dir = mkdtemp(dir_tmpl);
    assert(dir != NULL);

    /* 1. Generate and persist a 6-digit PIN */
    pin_reset_state();
    assert(pin_init(dir) == true);
    char first_pin[8];
    snprintf(first_pin, sizeof(first_pin), "%s", pin_value());
    assert(pin_is_valid_format(first_pin) == true);

    /* 2. Reloading from the same directory preserves the PIN */
    pin_reset_state();
    assert(pin_init(dir) == true);
    assert(strcmp(pin_value(), first_pin) == 0);

    /* 3. Empty PIN returns PIN_BAD without triggering lockout even after 10 calls */
    bool just_locked = false;
    for (int i = 0; i < 10; ++i) {
        assert(pin_check("", 1000 + i, &just_locked) == PIN_BAD);
        assert(!just_locked);
    }
    assert(!pin_is_locked(1020));

    /* 4. Correct PIN succeeds */
    assert(pin_check(first_pin, 1020, &just_locked) == PIN_OK);
    assert(!just_locked);

    /* 5. Five consecutive wrong PINs lock for 30,000 ms */
    const char *wrong = (strcmp(first_pin, "000000") == 0) ? "111111" : "000000";
    for (int i = 0; i < PIN_TRIES - 1; ++i) {
        assert(pin_check(wrong, 2000 + i, &just_locked) == PIN_BAD);
        assert(!just_locked);
    }
    assert(pin_check(wrong, 2010, &just_locked) == PIN_LOCKED);
    assert(just_locked == true);
    assert(pin_is_locked(2010) == true);

    /* Even the correct PIN is rejected while locked */
    assert(pin_check(first_pin, 2010 + PIN_LOCK_MS - 1, &just_locked) == PIN_LOCKED);
    assert(!just_locked);

    /* After 30,000 ms, the correct PIN works again */
    assert(pin_is_locked(2010 + PIN_LOCK_MS) == false);
    assert(pin_check(first_pin, 2010 + PIN_LOCK_MS, &just_locked) == PIN_OK);

    /* Cleanup temp files */
    char pin_file[256];
    snprintf(pin_file, sizeof(pin_file), "%s/pin.txt", dir);
    (void)unlink(pin_file);
    (void)rmdir(dir);
}

int
main(void) {
    test_protocol_header();
    test_stream_arg_validation();
    test_burst_arg_validation();
    test_cli_and_quiet_marker();
    test_avcap_firmware_profiles();
    test_extended_command_parsers();
    test_format_detection();
    test_pin_lifecycle_and_lockout();
    puts("test_unit: all checks passed");
    return 0;
}
