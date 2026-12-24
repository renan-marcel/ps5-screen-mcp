/* SPDX-License-Identifier: GPL-3.0-only */
#ifndef PS5_SHOTD_CAPTURE_BACKEND_H
#define PS5_SHOTD_CAPTURE_BACKEND_H

#include "protocol.h"

#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/*
 * Name this thread/process "ps5-shotd.elf" and ask any older ps5-shotd.elf
 * instance to exit cleanly so updates replace the running daemon seamlessly.
 */
void capture_backend_replace_previous(void);

/*
 * Record whether startup notifications are muted (exposed in PROBE output).
 */
void capture_backend_set_quiet(bool quiet);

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
 * Capture a single Annex-B keyframe (H.264 or HEVC, 720p/1080p/1440p/4K) directly
 * from the PS5 hardware encoder via libSceAvcap2 + libSceResourceArbitrator
 * (resource 180 for <=1080p, resource 182 for 1440p/4K).
 * Zero UI popups, zero virtual controllers, works on Home and inside any game.
 * Tears down Avcap2 and releases ResourceArbitrator before returning.
 *
 * On SHOT_STATUS_OK, *out_buf is heap-allocated (caller must free()) and
 * *out_len holds its byte length.
 */
uint32_t capture_backend_capture_video(uint32_t timeout_ms,
                                       AvcapResolution res,
                                       AvcapCodec codec,
                                       uint8_t **out_buf,
                                       size_t *out_len,
                                       char *detail_buf,
                                       size_t detail_size);

/* Backwards-compatible wrapper for 1080p H.264 single-frame capture. */
uint32_t capture_backend_capture_h264(uint32_t timeout_ms,
                                      uint8_t **out_buf,
                                      size_t *out_len,
                                      char *detail_buf,
                                      size_t detail_size);

/*
 * Stream Annex-B video frames (H.264 or HEVC, 720p/1080p/1440p/4K) and optional
 * interleaved PCM float32 stereo 48 kHz audio (STREAM_FLAG_AUDIO) over TCP:
 *   1) ShotHeader (data_len == 0, format == SHOT_FMT_H264|SHOT_FMT_HEVC) + filename
 *   2) Repeated StreamFrameHeader (16 bytes) + payload bytes
 *   3) Final StreamFrameHeader with data_len == 0 on clean STOP or max_sec watchdog
 *
 * Always tears down audio, video, encoder memory, and releases ResourceArbitrator
 * (180 or 182) before returning.
 */
uint32_t capture_backend_stream_video(int client_fd,
                                      uint32_t max_sec,
                                      AvcapResolution res,
                                      AvcapCodec codec,
                                      bool with_audio,
                                      const volatile sig_atomic_t *running_flag,
                                      bool *header_sent,
                                      char *detail_buf,
                                      size_t detail_size);

/*
 * Short burst capture (duration_ms in 200..5000 ms) with resolution/codec/audio.
 */
uint32_t capture_backend_burst_video(int client_fd,
                                     uint32_t duration_ms,
                                     AvcapResolution res,
                                     AvcapCodec codec,
                                     bool with_audio,
                                     const volatile sig_atomic_t *running_flag,
                                     bool *header_sent,
                                     char *detail_buf,
                                     size_t detail_size);

#endif /* PS5_SHOTD_CAPTURE_BACKEND_H */
