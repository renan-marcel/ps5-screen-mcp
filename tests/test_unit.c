/* SPDX-License-Identifier: GPL-3.0-only */
#include "photo_watcher.h"
#include "pin.h"
#include "protocol.h"

#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static void
test_protocol_header(void) {
    assert(sizeof(ShotHeader) == 24);
    assert(sizeof(StreamFrameHeader) == 16);
    assert(SHOT_HEADER_MAGIC == 0x50533553U);
    assert(SHOT_FMT_PNG == 1);
    assert(SHOT_FMT_JPG == 2);
    assert(SHOT_FMT_JXR == 3);
    assert(SHOT_FMT_H264 == 4);
    assert(SHOT_ERR_AUTH == 8);
    assert(SHOT_ERR_RATE_LIMIT == 9);
    assert(PS5_STREAM_DEFAULT_SEC == 30U);
    assert(PS5_STREAM_MAX_SEC == 120U);
    assert(STREAM_FLAG_IDR == 1U);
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
test_format_detection(void) {
    assert(photo_watcher_detect_format("shot.png") == SHOT_FMT_PNG);
    assert(photo_watcher_detect_format("SHOT.PNG") == SHOT_FMT_PNG);
    assert(photo_watcher_detect_format("shot.jpg") == SHOT_FMT_JPG);
    assert(photo_watcher_detect_format("shot.JPEG") == SHOT_FMT_JPG);
    assert(photo_watcher_detect_format("hdr.jxr") == SHOT_FMT_JXR);
    assert(photo_watcher_detect_format("avcap2_1080p.h264") == SHOT_FMT_H264);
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
    test_format_detection();
    test_pin_lifecycle_and_lockout();
    puts("test_unit: all checks passed");
    return 0;
}
