/*
 * tv-remote-pad: Dedicated minimal macOS mouse-only helper for VLC TV Remote.
 *
 * Security model:
 * - Listens ONLY on a 0600 local Unix domain socket (~/.config/tv-remote/pad.sock).
 * - Never binds to TCP/UDP or accepts network traffic.
 * - Only implements bounded cursor move, left/right/double click, scroll,
 *   plain Unicode text typing (no Cmd/Ctrl/Option modifiers), and 5 safe keys.
 * - Cannot execute commands, read files, or trigger modifier shortcuts.
 * - Lets macOS Accessibility permission be scoped strictly to this single binary
 *   instead of granting Accessibility to Python.
 */

#include <ApplicationServices/ApplicationServices.h>
#include <CoreGraphics/CoreGraphics.h>
#include <errno.h>
#include <math.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

static volatile sig_atomic_t g_running = 1;
static char g_sock_path[512] = {0};

static void handle_sig(int sig) {
    (void)sig;
    g_running = 0;
}

static double clamp_d(double v, double lo, double hi) {
    if (!isfinite(v)) return 0.0;
    if (v < lo) return lo;
    if (v > hi) return hi;
    return v;
}

static void get_desktop_bounds(double *min_x, double *min_y, double *max_x, double *max_y) {
    CGDirectDisplayID displays[16];
    uint32_t count = 0;
    if (CGGetOnlineDisplayList(16, displays, &count) != kCGErrorSuccess || count == 0) {
        *min_x = 0.0;
        *min_y = 0.0;
        *max_x = 1439.0;
        *max_y = 899.0;
        return;
    }

    double x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
    for (uint32_t i = 0; i < count; i++) {
        CGRect r = CGDisplayBounds(displays[i]);
        if (r.origin.x < x0) x0 = r.origin.x;
        if (r.origin.y < y0) y0 = r.origin.y;
        if (r.origin.x + r.size.width > x1) x1 = r.origin.x + r.size.width;
        if (r.origin.y + r.size.height > y1) y1 = r.origin.y + r.size.height;
    }
    *min_x = x0;
    *min_y = y0;
    *max_x = x1 - 1.0;
    *max_y = y1 - 1.0;
}

static CGPoint current_cursor(void) {
    CGEventRef ev = CGEventCreate(NULL);
    CGPoint pt = CGPointMake(0, 0);
    if (ev) {
        pt = CGEventGetLocation(ev);
        CFRelease(ev);
    }
    return pt;
}

static void post_mouse(CGEventType type, CGPoint pt, CGMouseButton btn, int64_t click_state) {
    CGEventRef ev = CGEventCreateMouseEvent(NULL, type, pt, btn);
    if (!ev) return;
    if (click_state > 1) {
        CGEventSetIntegerValueField(ev, kCGMouseEventClickState, click_state);
    }
    CGEventPost(kCGHIDEventTap, ev);
    CFRelease(ev);
}

static void do_move(double dx, double dy) {
    dx = clamp_d(dx, -200.0, 200.0);
    dy = clamp_d(dy, -200.0, 200.0);
    CGPoint cur = current_cursor();
    double min_x, min_y, max_x, max_y;
    get_desktop_bounds(&min_x, &min_y, &max_x, &max_y);
    CGPoint next = CGPointMake(
        clamp_d(cur.x + dx, min_x, max_x),
        clamp_d(cur.y + dy, min_y, max_y)
    );
    post_mouse(kCGEventMouseMoved, next, kCGMouseButtonLeft, 1);
}

static void do_click(const char *kind) {
    CGPoint pt = current_cursor();
    if (strcmp(kind, "right") == 0) {
        post_mouse(kCGEventRightMouseDown, pt, kCGMouseButtonRight, 1);
        usleep(15000);
        post_mouse(kCGEventRightMouseUp, pt, kCGMouseButtonRight, 1);
    } else if (strcmp(kind, "double") == 0) {
        post_mouse(kCGEventLeftMouseDown, pt, kCGMouseButtonLeft, 1);
        post_mouse(kCGEventLeftMouseUp, pt, kCGMouseButtonLeft, 1);
        usleep(30000);
        post_mouse(kCGEventLeftMouseDown, pt, kCGMouseButtonLeft, 2);
        post_mouse(kCGEventLeftMouseUp, pt, kCGMouseButtonLeft, 2);
    } else {
        post_mouse(kCGEventLeftMouseDown, pt, kCGMouseButtonLeft, 1);
        usleep(15000);
        post_mouse(kCGEventLeftMouseUp, pt, kCGMouseButtonLeft, 1);
    }
}

static void do_scroll(double dy, double dx) {
    int32_t idy = (int32_t)llround(clamp_d(dy, -120.0, 120.0));
    int32_t idx = (int32_t)llround(clamp_d(dx, -120.0, 120.0));
    CGEventRef ev = CGEventCreateScrollWheelEvent(NULL, kCGScrollEventUnitPixel, 2, idy, idx);
    if (!ev) return;
    CGEventPost(kCGHIDEventTap, ev);
    CFRelease(ev);
}

static void post_key_code(CGKeyCode code) {
    CGEventRef down = CGEventCreateKeyboardEvent(NULL, code, true);
    CGEventRef up = CGEventCreateKeyboardEvent(NULL, code, false);
    if (down && up) {
        CGEventSetFlags(down, 0);
        CGEventSetFlags(up, 0);
        CGEventPost(kCGHIDEventTap, down);
        usleep(12000);
        CGEventPost(kCGHIDEventTap, up);
    }
    if (down) CFRelease(down);
    if (up) CFRelease(up);
}

static bool do_key(const char *name) {
    if (strcmp(name, "return") == 0) { post_key_code(36); return true; }
    if (strcmp(name, "backspace") == 0) { post_key_code(51); return true; }
    if (strcmp(name, "escape") == 0) { post_key_code(53); return true; }
    if (strcmp(name, "space") == 0) { post_key_code(49); return true; }
    if (strcmp(name, "tab") == 0) { post_key_code(48); return true; }
    return false;
}

static void do_type_utf8(const char *utf8) {
    CFStringRef cfstr = CFStringCreateWithCString(NULL, utf8, kCFStringEncodingUTF8);
    if (!cfstr) return;
    CFIndex len = CFStringGetLength(cfstr);
    if (len > 200) len = 200;
    for (CFIndex i = 0; i < len; i++) {
        UniChar ch = CFStringGetCharacterAtIndex(cfstr, i);
        if (ch < 0x20) continue; // ignore control characters
        CGEventRef down = CGEventCreateKeyboardEvent(NULL, 0, true);
        CGEventRef up = CGEventCreateKeyboardEvent(NULL, 0, false);
        if (down && up) {
            CGEventSetFlags(down, 0);
            CGEventSetFlags(up, 0);
            CGEventKeyboardSetUnicodeString(down, 1, &ch);
            CGEventKeyboardSetUnicodeString(up, 1, &ch);
            CGEventPost(kCGHIDEventTap, down);
            CGEventPost(kCGHIDEventTap, up);
        }
        if (down) CFRelease(down);
        if (up) CFRelease(up);
        usleep(6000);
    }
    CFRelease(cfstr);
}

static void handle_client(int cfd) {
    char buf[1024];
    ssize_t n = read(cfd, buf, sizeof(buf) - 1);
    if (n <= 0) return;
    buf[n] = '\0';

    char *nl = strpbrk(buf, "\r\n");
    if (nl) *nl = '\0';

    bool trusted = AXIsProcessTrusted();

    if (strcmp(buf, "PING") == 0) {
        const char *resp = trusted ? "OK 1\n" : "OK 0\n";
        (void)write(cfd, resp, strlen(resp));
        return;
    }

    if (!trusted) {
        const char *resp = "ERR UNTRUSTED\n";
        (void)write(cfd, resp, strlen(resp));
        return;
    }

    double a = 0.0, b = 0.0;
    char arg[32] = {0};

    if (sscanf(buf, "MOVE %lf %lf", &a, &b) == 2) {
        do_move(a, b);
        (void)write(cfd, "OK\n", 3);
    } else if (sscanf(buf, "CLICK %31s", arg) == 1) {
        if (strcmp(arg, "left") == 0 || strcmp(arg, "right") == 0 || strcmp(arg, "double") == 0) {
            do_click(arg);
            (void)write(cfd, "OK\n", 3);
        } else {
            (void)write(cfd, "ERR BAD_ARG\n", 12);
        }
    } else if (sscanf(buf, "SCROLL %lf %lf", &a, &b) == 2) {
        do_scroll(a, b);
        (void)write(cfd, "OK\n", 3);
    } else if (strncmp(buf, "TYPE ", 5) == 0) {
        do_type_utf8(buf + 5);
        (void)write(cfd, "OK\n", 3);
    } else if (sscanf(buf, "KEY %31s", arg) == 1) {
        if (do_key(arg)) {
            (void)write(cfd, "OK\n", 3);
        } else {
            (void)write(cfd, "ERR BAD_KEY\n", 12);
        }
    } else {
        (void)write(cfd, "ERR UNKNOWN\n", 12);
    }
}

int main(int argc, char **argv) {
    const char *home = getenv("HOME");
    if (argc >= 2 && argv[1][0] != '\0') {
        snprintf(g_sock_path, sizeof(g_sock_path), "%s", argv[1]);
    } else if (home) {
        char cfg_dir[512];
        snprintf(cfg_dir, sizeof(cfg_dir), "%s/.config", home);
        mkdir(cfg_dir, 0700);
        snprintf(cfg_dir, sizeof(cfg_dir), "%s/.config/tv-remote", home);
        mkdir(cfg_dir, 0700);
        snprintf(g_sock_path, sizeof(g_sock_path), "%s/.config/tv-remote/pad.sock", home);
    } else {
        fprintf(stderr, "HOME not set\n");
        return 1;
    }

    signal(SIGINT, handle_sig);
    signal(SIGTERM, handle_sig);
    signal(SIGPIPE, SIG_IGN);

    unlink(g_sock_path);

    int sfd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (sfd < 0) {
        perror("socket");
        return 1;
    }

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (strlen(g_sock_path) >= sizeof(addr.sun_path)) {
        fprintf(stderr, "Socket path too long\n");
        close(sfd);
        return 1;
    }
    strncpy(addr.sun_path, g_sock_path, sizeof(addr.sun_path) - 1);

    umask(0077);
    if (bind(sfd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        perror("bind");
        close(sfd);
        return 1;
    }
    chmod(g_sock_path, 0600);

    if (listen(sfd, 16) < 0) {
        perror("listen");
        close(sfd);
        unlink(g_sock_path);
        return 1;
    }

    while (g_running) {
        int cfd = accept(sfd, NULL, NULL);
        if (cfd < 0) {
            if (errno == EINTR) continue;
            break;
        }
        struct timeval tv = { .tv_sec = 1, .tv_usec = 0 };
        setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        handle_client(cfd);
        close(cfd);
    }

    close(sfd);
    unlink(g_sock_path);
    return 0;
}
