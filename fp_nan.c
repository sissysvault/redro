/*
 * libfpstate.so: make floating-point NaNs look like an ARM CPU's.
 *
 * An x86 CPU answers an invalid operation (inf - inf, 0/0, sqrt(-1)) with a NaN
 * whose sign bit is set; an ARM CPU answers with the sign bit clear. The bit is
 * visible to any code that looks at a float's bytes, e.g. a web page reading a
 * Float32Array through a Uint8Array sees 255 on x86 and 127 on ARM.
 *
 * No CPU setting changes that, so this library, preloaded into zygote and so
 * inherited by every app process and thread:
 *   - unmasks the SSE invalid-operation exception, so such an operation traps
 *     (SIGFPE) instead of completing;
 *   - on that trap, masks the exception again and single-steps the one
 *     instruction (trap flag), which now completes with the x86 NaN;
 *   - on the single-step trap (SIGTRAP), clears the sign bit of the NaN the
 *     instruction wrote to its XMM register, and unmasks the exception again.
 * Nothing is decoded: the result is found by comparing the XMM registers before
 * and after the step. Only invalid operations pay for this; they are rare.
 *
 * Apps may install their own SIGFPE and SIGTRAP handlers (crash reporters do).
 * sigaction() is interposed for those two signals: the app's handler is recorded
 * and called for everything that is not one of this library's own traps.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <signal.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <ucontext.h>
#include <unistd.h>

#if defined(__x86_64__)

#define MXCSR_INVALID_MASK 0x0080u
#define EFLAGS_TRAP 0x100
#define DOUBLE_NAN 0xFFF8000000000000ull   /* the x86 "real indefinite" */
#define FLOAT_NAN 0xFFC00000u

typedef int (*sigaction_fn)(int, const struct sigaction *, struct sigaction *);
static sigaction_fn real_sigaction;
static struct sigaction app_fpe, app_trap;          /* what the app asked for */
static volatile int app_lock;

static __thread struct {
    int stepping;
    uint32_t xmm[16][4];
} step __attribute__((tls_model("initial-exec")));

static uint32_t get_mxcsr(void) { uint32_t v; __asm__ volatile("stmxcsr %0" : "=m"(v)); return v; }
static void set_mxcsr(uint32_t v) { __asm__ volatile("ldmxcsr %0" : : "m"(v)); }

static void forward(const struct sigaction *app, int sig, siginfo_t *info, void *context) {
    struct sigaction sa;
    while (__atomic_exchange_n(&app_lock, 1, __ATOMIC_ACQUIRE)) {}
    sa = *app;
    __atomic_store_n(&app_lock, 0, __ATOMIC_RELEASE);
    if (sa.sa_flags & SA_SIGINFO) {
        if (sa.sa_sigaction) sa.sa_sigaction(sig, info, context);
    } else if (sa.sa_handler == SIG_DFL) {
        /* take the default action: uninstall and deliver the signal again */
        struct sigaction dfl;
        memset(&dfl, 0, sizeof dfl);
        dfl.sa_handler = SIG_DFL;
        real_sigaction(sig, &dfl, 0);
        syscall(SYS_tgkill, getpid(), gettid(), sig);
    } else if (sa.sa_handler != SIG_IGN) {
        sa.sa_handler(sig);
    }
}

static void on_fpe(int sig, siginfo_t *info, void *context) {
    ucontext_t *uc = context;
    struct _libc_fpstate *fp = (struct _libc_fpstate *)uc->uc_mcontext.fpregs;
    if (info->si_code == FPE_FLTINV && fp && !(fp->mxcsr & MXCSR_INVALID_MASK)) {
        memcpy(step.xmm, fp->_xmm, sizeof step.xmm);
        step.stepping = 1;
        fp->mxcsr |= MXCSR_INVALID_MASK;
        uc->uc_mcontext.gregs[REG_EFL] |= EFLAGS_TRAP;
        return;
    }
    forward(&app_fpe, sig, info, context);
}

static void on_trap(int sig, siginfo_t *info, void *context) {
    ucontext_t *uc = context;
    struct _libc_fpstate *fp = (struct _libc_fpstate *)uc->uc_mcontext.fpregs;
    if (!step.stepping || !fp) {
        forward(&app_trap, sig, info, context);
        return;
    }
    step.stepping = 0;
    for (int r = 0; r < 16; r++) {
        uint32_t *now = (uint32_t *)&fp->_xmm[r], *was = step.xmm[r];
        if (!memcmp(now, was, 16)) continue;
        for (int half = 0; half < 4; half += 2) {
            uint64_t value = now[half] | (uint64_t)now[half + 1] << 32;
            uint64_t before = was[half] | (uint64_t)was[half + 1] << 32;
            if (value == before) continue;
            if (value == DOUBLE_NAN) {
                now[half + 1] &= 0x7FFFFFFFu;
                continue;
            }
            for (int lane = half; lane < half + 2; lane++)
                if (now[lane] == FLOAT_NAN && was[lane] != FLOAT_NAN) now[lane] &= 0x7FFFFFFFu;
        }
    }
    fp->mxcsr &= ~MXCSR_INVALID_MASK;
    uc->uc_mcontext.gregs[REG_EFL] &= ~(long long)EFLAGS_TRAP;
}

static int record(int sig, const struct sigaction *act, struct sigaction *old) {
    struct sigaction *slot = sig == SIGFPE ? &app_fpe : &app_trap;
    while (__atomic_exchange_n(&app_lock, 1, __ATOMIC_ACQUIRE)) {}
    if (old) *old = *slot;
    if (act) *slot = *act;
    __atomic_store_n(&app_lock, 0, __ATOMIC_RELEASE);
    return 0;
}

__attribute__((visibility("default")))
int sigaction(int sig, const struct sigaction *act, struct sigaction *old) {
    if (!real_sigaction) real_sigaction = (sigaction_fn)dlsym(RTLD_NEXT, "sigaction");
    if (sig == SIGFPE || sig == SIGTRAP) return record(sig, act, old);
    return real_sigaction(sig, act, old);
}

/* LP64: struct sigaction64 is struct sigaction. */
__attribute__((visibility("default")))
int sigaction64(int sig, const struct sigaction64 *act, struct sigaction64 *old) {
    _Static_assert(sizeof(struct sigaction64) == sizeof(struct sigaction), "LP64 layouts match");
    return sigaction(sig, (const struct sigaction *)act, (struct sigaction *)old);
}

static sighandler_t set_handler(int sig, sighandler_t handler, int flags) {
    struct sigaction sa, old;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = handler;
    sa.sa_flags = flags;
    return sigaction(sig, &sa, &old) < 0 ? SIG_ERR : old.sa_handler;
}
__attribute__((visibility("default"))) sighandler_t signal(int sig, sighandler_t h) { return set_handler(sig, h, SA_RESTART); }
__attribute__((visibility("default"))) sighandler_t bsd_signal(int sig, sighandler_t h) { return set_handler(sig, h, SA_RESTART); }
__attribute__((visibility("default"))) sighandler_t sysv_signal(int sig, sighandler_t h) { return set_handler(sig, h, SA_RESETHAND); }

/* Drop LD_PRELOAD from the environment block, so apps do not inherit or see it. */
extern char **environ;
static void forget_preload(void) {
    char **entry = environ;
    if (!entry) return;
    for (; *entry; entry++)
        if (!strncmp(*entry, "LD_PRELOAD=", 11)) break;
    if (!*entry) return;
    char *gone = *entry;
    size_t size = strlen(gone) + 1;
    char *end = gone + size;                 /* end of the strings that follow it */
    for (char **e = environ; *e; e++) {
        char *stop = *e + strlen(*e) + 1;
        if (*e > gone && stop > end) end = stop;
    }
    memmove(gone, gone + size, (size_t)(end - gone) - size);
    memset(end - size, 0, size);
    char **out = environ;
    for (char **e = environ; *e; e++) {
        if (e == entry) continue;
        *out++ = *e > gone ? *e - size : *e;
    }
    *out = 0;
}

__attribute__((constructor)) static void start(void) {
    real_sigaction = (sigaction_fn)dlsym(RTLD_NEXT, "sigaction");
    forget_preload();
    if (!real_sigaction) return;
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_flags = SA_SIGINFO | SA_ONSTACK | SA_RESTART;
    sa.sa_sigaction = on_fpe;
    if (real_sigaction(SIGFPE, &sa, &app_fpe) < 0) return;
    sa.sa_sigaction = on_trap;
    if (real_sigaction(SIGTRAP, &sa, &app_trap) < 0) return;
    set_mxcsr(get_mxcsr() & ~MXCSR_INVALID_MASK);
}

#else   /* 32-bit processes: present so the preload resolves; no change in behaviour */

extern char **environ;
__attribute__((constructor)) static void start(void) {}

#endif
