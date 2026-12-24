// Synneu Mouse：替 bot 操作鼠标的小程序（tools/macos.py 经 unix socket 调用）。
// 单独做成 App：macOS 27 的权限页面不让选择 python3.12；而且“完全控制 Mac”的权限只给它，不给所有 Python 脚本。
// 每个连接一行指令，坐标是屏幕坐标：move x y | click x y 按键(0左 1右 2中) 次数 | drag x y x2 y2 | scroll x y 横向 纵向 | check
// 回答 ok、denied（没有权限）或 bad。要不要用户确认由 bot 判断。
#include <ApplicationServices/ApplicationServices.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

static void post(CGEventType type, double x, double y, CGMouseButton b, int clicks) {
    CGEventRef e = CGEventCreateMouseEvent(NULL, type, CGPointMake(x, y), b);
    if (clicks) CGEventSetIntegerValueField(e, kCGMouseEventClickState, clicks);
    CGEventPost(kCGHIDEventTap, e);
    CFRelease(e);
    usleep(30000);
}

static bool trusted(bool ask) {
    const void *k[] = {kAXTrustedCheckOptionPrompt}, *v[] = {ask ? kCFBooleanTrue : kCFBooleanFalse};
    CFDictionaryRef o = CFDictionaryCreate(NULL, k, v, 1, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    bool ok = AXIsProcessTrustedWithOptions(o);
    CFRelease(o);
    return ok;
}

static const char *run(const char *s) {
    double x, y, x2, y2;
    int a, b;
    if (!trusted(true)) return "denied";
    if (!strcmp(s, "check")) return "ok";
    if (sscanf(s, "click %lf %lf %d %d", &x, &y, &a, &b) == 4 && a >= 0 && a <= 2 && b >= 1 && b <= 3) {
        static const CGEventType down[] = {kCGEventLeftMouseDown, kCGEventRightMouseDown, kCGEventOtherMouseDown};
        static const CGEventType up[] = {kCGEventLeftMouseUp, kCGEventRightMouseUp, kCGEventOtherMouseUp};
        post(kCGEventMouseMoved, x, y, 0, 0);
        for (int n = 1; n <= b; n++) {
            post(down[a], x, y, a, n);
            post(up[a], x, y, a, n);
        }
    } else if (sscanf(s, "drag %lf %lf %lf %lf", &x, &y, &x2, &y2) == 4) {
        post(kCGEventMouseMoved, x, y, 0, 0);
        post(kCGEventLeftMouseDown, x, y, 0, 1);
        usleep(200000);
        for (int i = 1; i <= 20; i++) post(kCGEventLeftMouseDragged, x + (x2 - x) * i / 20, y + (y2 - y) * i / 20, 0, 0);
        usleep(200000);
        post(kCGEventLeftMouseUp, x2, y2, 0, 1);
    } else if (sscanf(s, "scroll %lf %lf %d %d", &x, &y, &a, &b) == 4 && abs(a) <= 30 && abs(b) <= 30) {
        post(kCGEventMouseMoved, x, y, 0, 0);
        for (int i = 0; i < abs(a) || i < abs(b); i++) {  // 每格 3 行；系统的横向正值是向左
            int dy = i < abs(b) ? (b > 0 ? 3 : -3) : 0, dx = i < abs(a) ? (a > 0 ? -3 : 3) : 0;
            CGEventRef e = CGEventCreateScrollWheelEvent(NULL, kCGScrollEventUnitLine, 2, dy, dx);
            CGEventPost(kCGHIDEventTap, e);
            CFRelease(e);
            usleep(20000);
        }
    } else if (sscanf(s, "move %lf %lf", &x, &y) == 2) {
        post(kCGEventMouseMoved, x, y, 0, 0);
    } else {
        return "bad";
    }
    return "ok";
}

int main(int argc, char **argv) {
    struct sockaddr_un a = {.sun_family = AF_UNIX};
    if (argc != 2 || strlen(argv[1]) >= sizeof a.sun_path) return 2;
    strcpy(a.sun_path, argv[1]);
    signal(SIGPIPE, SIG_IGN);
    umask(0077);
    unlink(argv[1]);
    int s = socket(AF_UNIX, SOCK_STREAM, 0);
    if (bind(s, (struct sockaddr *)&a, sizeof a) || listen(s, 4)) { perror(argv[1]); return 1; }
    trusted(true);  // 第一次启动时让系统弹窗
    for (;;) {
        int c = accept(s, NULL, NULL);
        if (c < 0) continue;
        uid_t u; gid_t g;
        struct timeval t = {2, 0};
        setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, &t, sizeof t);
        char buf[200];
        size_t n = 0;
        if (getpeereid(c, &u, &g) == 0 && u == getuid()) {
            while (n < sizeof buf - 1 && read(c, buf + n, 1) == 1 && buf[n] != '\n') n++;
            buf[n] = 0;
            const char *r = run(buf);
            write(c, r, strlen(r));
        }
        close(c);
    }
}
