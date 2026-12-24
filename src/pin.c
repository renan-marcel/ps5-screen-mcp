/* SPDX-License-Identifier: GPL-3.0-only */
#include "pin.h"

#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static char g_pin[8];
static int g_bad_pins;
static int64_t g_locked_until;
static pthread_mutex_t g_pin_lock = PTHREAD_MUTEX_INITIALIZER;

bool
pin_is_valid_format(const char *s) {
    if (!s || strlen(s) != PIN_LEN) {
        return false;
    }
    for (size_t i = 0; i < PIN_LEN; ++i) {
        if (s[i] < '0' || s[i] > '9') {
            return false;
        }
    }
    return true;
}

static bool
ct_pin_equal(const char *a, const char *b) {
    if (!a || !b) {
        return false;
    }
    size_t la = strlen(a);
    size_t lb = strlen(b);
    if (la != PIN_LEN || lb != PIN_LEN) {
        return false;
    }
    volatile uint8_t diff = 0;
    for (size_t i = 0; i < PIN_LEN; ++i) {
        diff |= (uint8_t)(a[i] ^ b[i]);
    }
    return diff == 0;
}

static void
ensure_dir(const char *dir_path) {
    if (!dir_path || !dir_path[0]) {
        return;
    }
    (void)mkdir(dir_path, 0755);
}

bool
pin_init(const char *dir_path) {
    char path[512];
    char buf[64];

    pthread_mutex_lock(&g_pin_lock);
    memset(g_pin, 0, sizeof(g_pin));
    g_bad_pins = 0;
    g_locked_until = 0;

    ensure_dir(dir_path);
    snprintf(path, sizeof(path), "%s/pin.txt", dir_path);

    int fd = open(path, O_RDONLY);
    if (fd >= 0) {
        ssize_t n = read(fd, buf, sizeof(buf) - 1);
        close(fd);
        if (n > 0) {
            buf[n] = '\0';
            buf[strcspn(buf, "\r\n \t")] = '\0';
            if (pin_is_valid_format(buf)) {
                memcpy(g_pin, buf, PIN_LEN + 1);
                pthread_mutex_unlock(&g_pin_lock);
                return true;
            }
        }
    }

    uint32_t v = 0;
    int rfd = open("/dev/urandom", O_RDONLY);
    if (rfd < 0) {
        pthread_mutex_unlock(&g_pin_lock);
        return false;
    }
    bool ok = (read(rfd, &v, sizeof(v)) == (ssize_t)sizeof(v));
    close(rfd);
    if (!ok) {
        pthread_mutex_unlock(&g_pin_lock);
        return false;
    }

    snprintf(g_pin, sizeof(g_pin), "%06u", (unsigned int)(v % 1000000U));

    int wfd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (wfd >= 0) {
        /* If saving fails (e.g. read-only FS), PIN still works until reboot */
        if (write(wfd, g_pin, PIN_LEN) != (ssize_t)PIN_LEN) {
            (void)unlink(path);
        }
        close(wfd);
    }

    pthread_mutex_unlock(&g_pin_lock);
    return true;
}

const char *
pin_value(void) {
    return g_pin;
}

bool
pin_is_locked(int64_t now_ms) {
    pthread_mutex_lock(&g_pin_lock);
    bool locked = (now_ms < g_locked_until);
    pthread_mutex_unlock(&g_pin_lock);
    return locked;
}

PinCheckResult
pin_check(const char *candidate, int64_t now_ms, bool *just_locked) {
    PinCheckResult res;
    if (just_locked) {
        *just_locked = false;
    }

    pthread_mutex_lock(&g_pin_lock);
    if (now_ms < g_locked_until) {
        res = PIN_LOCKED;
    } else if (candidate && ct_pin_equal(candidate, g_pin)) {
        g_bad_pins = 0;
        res = PIN_OK;
    } else {
        if (candidate && candidate[0] != '\0' && ++g_bad_pins >= PIN_TRIES) {
            g_bad_pins = 0;
            g_locked_until = now_ms + PIN_LOCK_MS;
            if (just_locked) {
                *just_locked = true;
            }
            res = PIN_LOCKED;
        } else {
            res = PIN_BAD;
        }
    }
    pthread_mutex_unlock(&g_pin_lock);
    return res;
}

void
pin_reset_state(void) {
    pthread_mutex_lock(&g_pin_lock);
    memset(g_pin, 0, sizeof(g_pin));
    g_bad_pins = 0;
    g_locked_until = 0;
    pthread_mutex_unlock(&g_pin_lock);
}
