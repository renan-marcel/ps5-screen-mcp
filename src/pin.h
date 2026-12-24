/* SPDX-License-Identifier: GPL-3.0-only */
#ifndef PS5_SHOTD_PIN_H
#define PS5_SHOTD_PIN_H

#include <stdbool.h>
#include <stdint.h>

#define PIN_LEN     6
#define PIN_TRIES   5
#define PIN_LOCK_MS 30000

typedef enum PinCheckResult {
    PIN_OK     = 0,
    PIN_BAD    = 1,
    PIN_LOCKED = 2
} PinCheckResult;

/*
 * Load a persisted 6-digit PIN from <dir_path>/pin.txt, or generate a new
 * random 6-digit PIN via /dev/urandom and save it to <dir_path>/pin.txt.
 * Returns true on success.
 */
bool pin_init(const char *dir_path);

/*
 * Return the active 6-digit PIN string (valid after pin_init).
 */
const char *pin_value(void);

/*
 * Check whether s is a syntactically valid 6-digit numeric PIN.
 */
bool pin_is_valid_format(const char *s);

/*
 * Validate candidate against the active PIN at monotonic time now_ms.
 * Five consecutive wrong non-empty attempts lock authentication for 30s.
 * If just_locked is non-NULL, sets *just_locked = true on the attempt that
 * triggered the lockout.
 */
PinCheckResult pin_check(const char *candidate, int64_t now_ms, bool *just_locked);

/*
 * Return true if authentication is currently locked out at now_ms.
 */
bool pin_is_locked(int64_t now_ms);

/*
 * Reset internal PIN and rate-limit state (used by unit tests).
 */
void pin_reset_state(void);

#endif /* PS5_SHOTD_PIN_H */
