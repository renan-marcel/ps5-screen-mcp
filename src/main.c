/* SPDX-License-Identifier: GPL-3.0-only */
#include "capture_backend.h"
#include "photo_watcher.h"
#include "pin.h"
#include "protocol.h"

#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#include <ps5/klog.h>

#define CMD_LINE_MAX       512
#define DEFAULT_TIMEOUT_MS 5000U
#define MAX_TIMEOUT_MS     60000U

static volatile sig_atomic_t g_running = 1;

static void
handle_signal(int sig) {
    (void)sig;
    g_running = 0;
}

static int64_t
now_mono_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0;
    }
    return (int64_t)ts.tv_sec * 1000LL + (int64_t)(ts.tv_nsec / 1000000L);
}

/* Determine local outbound IP without sending any packet (UDP connect). */
static bool
local_ip(char *out, size_t cap) {
    struct sockaddr_in sa;
    socklen_t len = sizeof(sa);
    memset(&sa, 0, sizeof(sa));
    sa.sin_family = AF_INET;
    sa.sin_port = htons(9);
    inet_pton(AF_INET, "192.0.2.1", &sa.sin_addr);
    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    bool ok = (fd >= 0 &&
               connect(fd, (struct sockaddr *)&sa, sizeof(sa)) == 0 &&
               getsockname(fd, (struct sockaddr *)&sa, &len) == 0 &&
               inet_ntop(AF_INET, &sa.sin_addr, out, (socklen_t)cap) != NULL);
    if (fd >= 0) {
        close(fd);
    }
    return ok;
}

static int
send_text(int fd, const char *str) {
    size_t len = strlen(str);
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = send(fd, str + sent, len - sent, 0);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        if (n == 0) {
            return -1;
        }
        sent += (size_t)n;
    }
    return 0;
}

static int
read_command_line(int fd, char *buf, size_t max_len) {
    size_t pos = 0;

    while (pos + 1 < max_len) {
        char c = 0;
        ssize_t n = recv(fd, &c, 1, 0);
        if (n < 0) {
            if (errno == EINTR) {
                if (!g_running) {
                    return -1;
                }
                continue;
            }
            return -1;
        }
        if (n == 0) {
            if (pos == 0) {
                return 0;
            }
            break;
        }
        if (c == '\n') {
            break;
        }
        if (c != '\r') {
            buf[pos++] = c;
        }
    }

    buf[pos] = '\0';
    return (int)pos;
}

static void
handle_capture_cmd(int client_fd, const char *args) {
    int cleanup = 1;
    unsigned int timeout_ms = DEFAULT_TIMEOUT_MS;
    uint8_t *h264_buf = NULL;
    size_t h264_len = 0;
    char detail[256];
    uint32_t rc;

    if (args && *args != '\0') {
        int parsed = sscanf(args, "%d %u", &cleanup, &timeout_ms);
        if (parsed < 1 || (cleanup != 0 && cleanup != 1)) {
            (void)photo_watcher_send_error(client_fd, SHOT_ERR_INVALID_ARG);
            return;
        }
        if (parsed < 2 || timeout_ms == 0) {
            timeout_ms = DEFAULT_TIMEOUT_MS;
        }
        if (timeout_ms > MAX_TIMEOUT_MS) {
            timeout_ms = MAX_TIMEOUT_MS;
        }
    }

    (void)cleanup;

    detail[0] = '\0';
    rc = capture_backend_capture_h264(timeout_ms, &h264_buf, &h264_len, detail, sizeof(detail));
    if (rc != SHOT_STATUS_OK || !h264_buf || h264_len == 0) {
        klog_printf("[ps5-shotd] CAPTURE avcap2 error=0x%08x (%s)\n", rc, detail);
        free(h264_buf);
        (void)photo_watcher_send_error(client_fd, rc ? rc : SHOT_ERR_INTERNAL);
        return;
    }

    (void)photo_watcher_stream_buffer(
        client_fd, SHOT_FMT_H264, "avcap2_1080p.h264", h264_buf, h264_len);
    free(h264_buf);
}

static void
handle_stream_cmd(int client_fd, const char *args) {
    uint32_t max_sec = PS5_STREAM_DEFAULT_SEC;
    bool header_sent = false;
    char detail[256];
    uint32_t rc;

    if (!shot_parse_stream_max_sec(args, &max_sec)) {
        (void)photo_watcher_send_error(client_fd, SHOT_ERR_INVALID_ARG);
        return;
    }

    /* Keep send timeout tight during streaming so a dead peer never holds resource 180 long. */
    struct timeval tv;
    tv.tv_sec = 5;
    tv.tv_usec = 0;
    (void)setsockopt(client_fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    detail[0] = '\0';
    rc = capture_backend_stream_h264(
        client_fd, max_sec, &g_running, &header_sent, detail, sizeof(detail));
    if (rc != SHOT_STATUS_OK && !header_sent) {
        klog_printf("[ps5-shotd] STREAM error=0x%08x (%s)\n", rc, detail);
        (void)photo_watcher_send_error(client_fd, rc ? rc : SHOT_ERR_INTERNAL);
        return;
    }
    klog_printf("[ps5-shotd] STREAM finished (%s)\n", detail);
}

static void
handle_latest_cmd(int client_fd) {
    PhotoEntry latest;

    if (photo_watcher_find_latest(PS5_PHOTO_ROOT, &latest) != 0) {
        (void)photo_watcher_send_error(client_fd, SHOT_ERR_NOT_FOUND);
        return;
    }

    if (!photo_watcher_wait_flush(&latest, 1000U)) {
        (void)photo_watcher_send_error(client_fd, SHOT_ERR_IO);
        return;
    }

    (void)photo_watcher_stream_file(client_fd, &latest, 0);
}

static void
serve_client(int client_fd) {
    char line[CMD_LINE_MAX];
    char resp[768];
    struct timeval tv;
    bool authed = false;

    tv.tv_sec = 30;
    tv.tv_usec = 0;
    (void)setsockopt(client_fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    (void)setsockopt(client_fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    while (g_running) {
        int n = read_command_line(client_fd, line, sizeof(line));
        if (n <= 0) {
            break;
        }

        if (strcmp(line, "PING") == 0) {
            char fw_buf[48];
            capture_backend_format_fw(fw_buf, sizeof(fw_buf));
            snprintf(resp, sizeof(resp), "OK %s %s\n", PS5_SHOTD_VERSION, fw_buf);
            if (send_text(client_fd, resp) != 0) {
                break;
            }
        } else if (strcmp(line, "PROBE") == 0) {
            char probe_buf[640];
            capture_backend_probe(probe_buf, sizeof(probe_buf));
            snprintf(resp, sizeof(resp), "OK %s\n", probe_buf);
            if (send_text(client_fd, resp) != 0) {
                break;
            }
        } else if (strncmp(line, "AUTH", 4) == 0 && (line[4] == '\0' || line[4] == ' ')) {
            const char *pin_arg = (line[4] == ' ') ? (line + 5) : "";
            while (*pin_arg == ' ') {
                pin_arg++;
            }
            bool just_locked = false;
            PinCheckResult pr = pin_check(pin_arg, now_mono_ms(), &just_locked);
            if (just_locked) {
                klog_puts("[ps5-shotd] cinco PINs errados seguidos: bloqueado por 30s");
                capture_backend_notify(
                    "ps5-shotd: cinco PINs errados seguidos. Bloqueado por 30 segundos.");
            }
            if (pr == PIN_OK) {
                authed = true;
                if (send_text(client_fd, "OK AUTH\n") != 0) {
                    break;
                }
            } else if (pr == PIN_LOCKED) {
                (void)send_text(client_fd, "ERR 429 LOCKED\n");
                break;
            } else {
                (void)send_text(client_fd, "ERR 401 BAD_PIN\n");
                break;
            }
        } else if (strncmp(line, "CAPTURE", 7) == 0 && (line[7] == '\0' || line[7] == ' ')) {
            if (!authed) {
                uint32_t st = pin_is_locked(now_mono_ms()) ? SHOT_ERR_RATE_LIMIT : SHOT_ERR_AUTH;
                (void)photo_watcher_send_error(client_fd, st);
                break;
            }
            const char *args = (line[7] == ' ') ? (line + 8) : "";
            handle_capture_cmd(client_fd, args);
            break;
        } else if (strncmp(line, "STREAM", 6) == 0 && (line[6] == '\0' || line[6] == ' ')) {
            if (!authed) {
                uint32_t st = pin_is_locked(now_mono_ms()) ? SHOT_ERR_RATE_LIMIT : SHOT_ERR_AUTH;
                (void)photo_watcher_send_error(client_fd, st);
                break;
            }
            const char *args = (line[6] == ' ') ? (line + 7) : "";
            handle_stream_cmd(client_fd, args);
            break;
        } else if (strcmp(line, "LATEST") == 0) {
            if (!authed) {
                uint32_t st = pin_is_locked(now_mono_ms()) ? SHOT_ERR_RATE_LIMIT : SHOT_ERR_AUTH;
                (void)photo_watcher_send_error(client_fd, st);
                break;
            }
            handle_latest_cmd(client_fd);
            break;
        } else if (strcmp(line, "SHUTDOWN") == 0) {
            if (!authed) {
                (void)send_text(client_fd,
                                pin_is_locked(now_mono_ms()) ? "ERR 429 LOCKED\n"
                                                             : "ERR 401 AUTH_REQUIRED\n");
                break;
            }
            (void)send_text(client_fd, "OK BYE\n");
            g_running = 0;
            break;
        } else {
            if (send_text(client_fd, "ERR UNKNOWN_CMD\n") != 0) {
                break;
            }
        }
    }
}

static int
create_listen_socket(uint16_t port) {
    int sock;
    int opt = 1;
    struct sockaddr_in addr;

    sock = socket(AF_INET, SOCK_STREAM, 0);
    if (sock < 0) {
        klog_perror("[ps5-shotd] socket");
        return -1;
    }

    (void)setsockopt(sock, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons(port);

    if (bind(sock, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        klog_perror("[ps5-shotd] bind");
        close(sock);
        return -1;
    }

    if (listen(sock, 4) < 0) {
        klog_perror("[ps5-shotd] listen");
        close(sock);
        return -1;
    }

    return sock;
}

static int
listen_retry(uint16_t port, int tries) {
    int fd = -1;
    for (int i = 0; i < tries && g_running; ++i) {
        fd = create_listen_socket(port);
        if (fd >= 0) {
            return fd;
        }
        usleep(500000);
    }
    return -1;
}

int
main(int argc, char **argv) {
    uint16_t port = PS5_SHOTD_DEFAULT_PORT;
    int listen_fd;

    if (argc >= 2) {
        long parsed = strtol(argv[1], NULL, 10);
        if (parsed > 0 && parsed <= 65535) {
            port = (uint16_t)parsed;
        }
    }

    signal(SIGPIPE, SIG_IGN);
    signal(SIGINT, handle_signal);
    signal(SIGTERM, handle_signal);

    capture_backend_replace_previous();

    if (!pin_init(PS5_SHOTD_DATA_DIR)) {
        capture_backend_notify("ps5-shotd: nao foi possivel gerar o PIN.");
        return EXIT_FAILURE;
    }

    capture_backend_init();

    listen_fd = listen_retry(port, 10);
    if (listen_fd < 0) {
        char err_msg[96];
        snprintf(err_msg, sizeof(err_msg), "ps5-shotd: a porta %u esta ocupada.", (unsigned int)port);
        capture_backend_notify(err_msg);
        capture_backend_shutdown();
        return EXIT_FAILURE;
    }

    char ip[32];
    char note[160];
    snprintf(note,
             sizeof(note),
             "ps5-shotd " PS5_SHOTD_VERSION "\n%s:%u\nPIN: %s",
             local_ip(ip, sizeof(ip)) ? ip : "IP-DO-PS5",
             (unsigned int)port,
             pin_value());
    capture_backend_notify(note);

    klog_printf("[ps5-shotd] v%s listening on TCP port %u (PIN active)\n",
                PS5_SHOTD_VERSION,
                (unsigned int)port);

    while (g_running) {
        struct sockaddr_in peer;
        socklen_t peer_len = sizeof(peer);
        int client_fd = accept(listen_fd, (struct sockaddr *)&peer, &peer_len);
        if (client_fd < 0) {
            if (errno == EINTR) {
                continue;
            }
            /* After Rest Mode the listen socket may need to be reopened */
            close(listen_fd);
            listen_fd = -1;
            while (g_running && (listen_fd = listen_retry(port, 5)) < 0) {
                usleep(2000000);
            }
            if (listen_fd < 0) {
                break;
            }
            continue;
        }

        serve_client(client_fd);
        close(client_fd);
    }

    if (listen_fd >= 0) {
        close(listen_fd);
    }
    capture_backend_shutdown();
    klog_puts("[ps5-shotd] shutdown complete");
    return EXIT_SUCCESS;
}
