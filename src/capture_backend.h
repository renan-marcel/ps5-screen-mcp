/* SPDX-License-Identifier: GPL-3.0-only */
#ifndef PS5_SHOTD_CAPTURE_BACKEND_H
#define PS5_SHOTD_CAPTURE_BACKEND_H

#include <stddef.h>
#include <stdint.h>

/*
 * Name this thread/process "ps5-shotd.elf" and ask any older ps5-shotd.elf
 * instance to exit cleanly so updates replace the running daemon seamlessly.
 */
void capture_backend_replace_previous(void);

/*
 * Display a native PS5 system notification toast on screen.
 */
void capture_backend_notify(const char *msg);

/*
 * Initialize the hardware Avcap2 capture backend (resolves system modules and
 * symbols once, without touching ucred, rootdir, or creating virtual devices).
 */
int capture_backend_init(void);

/*
 * Clean shutdown hook.
 */
void capture_backend_shutdown(void);

/*
 * Format firmware version string from verified SDK kernel_get_fw_version().
 */
void capture_backend_format_fw(char *out_buf, size_t out_size);

/*
 * Non-destructive PROBE: verifies module loading, ResourceArbitrator NIDs,
 * libSceAvcap2 exports, video-out mode, and photo root accessibility.
 */
int capture_backend_probe(char *out_buf, size_t out_size);

/*
 * Capture a single 1920x1080 Annex-B H.264 keyframe (SPS + PPS + IDR) directly
 * from the PS5 hardware encoder via libSceAvcap2 + libSceResourceArbitrator.
 * Zero UI popups, zero virtual controllers, works on Home and inside any game.
 * Tears down Avcap2 and releases ResourceArbitrator before returning.
 *
 * On SHOT_STATUS_OK, *out_buf is heap-allocated (caller must free()) and
 * *out_len holds its byte length.
 */
uint32_t capture_backend_capture_h264(uint32_t timeout_ms,
                                      uint8_t **out_buf,
                                      size_t *out_len,
                                      char *detail_buf,
                                      size_t detail_size);

#endif /* PS5_SHOTD_CAPTURE_BACKEND_H */
