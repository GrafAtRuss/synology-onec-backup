/* Вид root и запись /opt и /etc в каталог пакета, без unshare.
   Системные вызовы напрямую, чтобы библиотека грузилась на старом glibc DSM. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <unistd.h>

#undef stat
#undef lstat
#undef open
#undef open64

static char fake_root[3840];
static char keep_buf[8192];

static int sys_open(const char *path, int flags, mode_t mode) {
    return (int)syscall(SYS_openat, AT_FDCWD, path, flags, mode);
}

static int sys_mkdir(const char *path, mode_t mode) {
#ifdef SYS_mkdir
    return (int)syscall(SYS_mkdir, path, mode);
#else
    return (int)syscall(SYS_mkdirat, AT_FDCWD, path, mode);
#endif
}

static int sys_stat(const char *path, struct stat *st, int flags) {
    return (int)syscall(SYS_newfstatat, AT_FDCWD, path, st, flags);
}

static int under(const char *path, const char *prefix) {
    size_t n = strlen(prefix);
    return strncmp(path, prefix, n) == 0 && (path[n] == '/' || path[n] == '\0');
}

static void parents(char *path) {
    char *slash = path + strlen(fake_root);
    for (slash = strchr(slash + 1, '/'); slash; slash = strchr(slash + 1, '/')) {
        *slash = '\0';
        sys_mkdir(path, 0755);
        *slash = '/';
    }
}

static int claimed(const char *path) {
    if (!path || path[0] != '/')
        return 0;
    return under(path, "/opt") || under(path, "/tmp") || under(path, "/var")
        || under(path, "/etc") || under(path, "/usr/local") || under(path, "/usr/share");
}

static int inside_fake(const char *path) {
    size_t n;
    if (!fake_root[0] || !path)
        return 0;
    n = strlen(fake_root);
    while (n > 1 && fake_root[n - 1] == '/')
        n--;
    return strncmp(path, fake_root, n) == 0 && (path[n] == '/' || path[n] == '\0');
}

static int kept(const char *path) {
    const char *p = keep_buf;
    size_t n;
    if (!path || !keep_buf[0])
        return 0;
    while (*p) {
        const char *colon = strchr(p, ':');
        n = colon ? (size_t)(colon - p) : strlen(p);
        if (n > 0 && strlen(path) == n && strncmp(path, p, n) == 0)
            return 1;
        if (!colon)
            break;
        p = colon + 1;
    }
    return 0;
}

/* Каталоги /opt и /tmp никогда не показываем с диска NAS: иначе mkdir -p
   заходит в настоящий каталог. Уже существующий обычный файл (сам установщик)
   читается с диска. Запись всегда идёт в каталог пакета. */
static const char *map_path(const char *path, char *buf, size_t n, int create) {
    struct stat st;
    if (!path || !fake_root[0] || !claimed(path) || inside_fake(path) || kept(path))
        return path;
    if ((size_t)snprintf(buf, n, "%s%s", fake_root, path) >= n)
        return path;
    if (create) {
        parents(buf);
        return buf;
    }
    if (sys_stat(buf, &st, 0) == 0)
        return buf;
    if (sys_stat(path, &st, 0) == 0 && S_ISREG(st.st_mode))
        return path;
    return buf;
}

static void init(void) __attribute__((constructor));
static void init(void) {
    const char *env = getenv("ONEC_FAKE_ROOT");
    const char *keep = getenv("ONEC_KEEP");
    if (env && strlen(env) + 8 < sizeof(fake_root))
        snprintf(fake_root, sizeof(fake_root), "%s", env);
    if (keep && strlen(keep) + 1 < sizeof(keep_buf))
        snprintf(keep_buf, sizeof(keep_buf), "%s", keep);
}

uid_t getuid(void) { return 0; }
uid_t geteuid(void) { return 0; }
gid_t getgid(void) { return 0; }
gid_t getegid(void) { return 0; }
int setuid(uid_t u) { (void)u; return 0; }
int seteuid(uid_t u) { (void)u; return 0; }
int setgid(gid_t g) { (void)g; return 0; }
int setegid(gid_t g) { (void)g; return 0; }
int setreuid(uid_t a, uid_t b) { (void)a; (void)b; return 0; }
int setregid(gid_t a, gid_t b) { (void)a; (void)b; return 0; }
int setresuid(uid_t a, uid_t b, uid_t c) { (void)a; (void)b; (void)c; return 0; }
int setresgid(gid_t a, gid_t b, gid_t c) { (void)a; (void)b; (void)c; return 0; }

static int writing(int flags) {
    int acc = flags & O_ACCMODE;
    return acc == O_WRONLY || acc == O_RDWR || (flags & (O_CREAT | O_TRUNC));
}

int open(const char *path, int flags, ...) {
    mode_t mode = 0;
    char buf[4096];
    if (flags & (O_CREAT)) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }
    return sys_open(map_path(path, buf, sizeof(buf), writing(flags)), flags, mode);
}

int open64(const char *path, int flags, ...) {
    mode_t mode = 0;
    char buf[4096];
    if (flags & O_CREAT) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }
    return sys_open(map_path(path, buf, sizeof(buf), writing(flags)), flags, mode);
}

int openat(int dirfd, const char *path, int flags, ...) {
    mode_t mode = 0;
    char buf[4096];
    const char *use = path;
    if (flags & O_CREAT) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }
    if (!path)
        path = "";
    if (path[0] == '/')
        use = map_path(path, buf, sizeof(buf), writing(flags));
    if (dirfd == AT_FDCWD || path[0] == '/')
        return sys_open(use, flags, mode);
    return (int)syscall(SYS_openat, dirfd, path, flags, mode);
}

int creat(const char *path, mode_t mode) {
    return open(path, O_CREAT | O_WRONLY | O_TRUNC, mode);
}

static int mode_flags(const char *mode) {
    int read = 0, write = 0, append = 0, plus = 0, excl = 0, cloexec = 0, flags;
    const char *s;
    if (!mode)
        return -1;
    for (s = mode; *s; ++s) {
        if (*s == 'r')
            read = 1;
        else if (*s == 'w')
            write = 1;
        else if (*s == 'a') {
            append = 1;
            write = 1;
        } else if (*s == '+')
            plus = 1;
        else if (*s == 'x')
            excl = 1;
        else if (*s == 'e')
            cloexec = 1;
    }
    if (!read && !write)
        return -1;
    flags = plus ? O_RDWR : (read && !write ? O_RDONLY : O_WRONLY);
    if (write)
        flags |= O_CREAT;
    if (write && !append)
        flags |= O_TRUNC;
    if (append)
        flags |= O_APPEND;
    if (excl)
        flags |= O_EXCL;
    if (cloexec)
        flags |= O_CLOEXEC;
    return flags;
}

static void clean_mode(const char *mode, char *out) {
    int i = 0;
    for (; mode && *mode && i < 6; ++mode) {
        if (*mode == 'r' || *mode == 'w' || *mode == 'a' || *mode == '+' || *mode == 'b')
            out[i++] = *mode;
    }
    out[i] = '\0';
}

FILE *fopen(const char *path, const char *mode) {
    char buf[4096], text[8];
    int flags = mode_flags(mode);
    int fd;
    FILE *fp;
    if (flags < 0) {
        errno = EINVAL;
        return NULL;
    }
    fd = sys_open(map_path(path, buf, sizeof(buf), writing(flags)), flags, 0666);
    if (fd < 0)
        return NULL;
    clean_mode(mode, text);
    fp = fdopen(fd, text[0] ? text : mode);
    if (!fp)
        close(fd);
    return fp;
}

FILE *fopen64(const char *path, const char *mode) {
    return fopen(path, mode);
}

int mkdir(const char *path, mode_t mode) {
    char buf[4096];
    const char *use = map_path(path, buf, sizeof(buf), 1);
    int rc = sys_mkdir(use, mode);
    if (use != path && rc != 0 && errno == EEXIST)
        return 0;
    return rc;
}

int mkdirat(int dirfd, const char *path, mode_t mode) {
    char buf[4096];
    const char *use = path ? path : "";
    if (use[0] == '/')
        use = map_path(path, buf, sizeof(buf), 1);
    int rc;
    if (dirfd == AT_FDCWD || (path && path[0] == '/'))
        rc = sys_mkdir(use, mode);
    else
        rc = (int)syscall(SYS_mkdirat, dirfd, path, mode);
    if (use != path && rc != 0 && errno == EEXIST)
        return 0;
    return rc;
}

int chdir(const char *path) {
    char buf[4096];
    return (int)syscall(SYS_chdir, map_path(path, buf, sizeof(buf), 1));
}

int __open_2(const char *path, int flags) { return open(path, flags); }
int __open64_2(const char *path, int flags) { return open64(path, flags); }
int __openat_2(int dirfd, const char *path, int flags) { return openat(dirfd, path, flags); }

int stat(const char *path, struct stat *st) {
    char buf[4096];
    return sys_stat(map_path(path, buf, sizeof(buf), 0), st, 0);
}

int lstat(const char *path, struct stat *st) {
    char buf[4096];
    return sys_stat(map_path(path, buf, sizeof(buf), 0), st, AT_SYMLINK_NOFOLLOW);
}

int __xstat(int ver, const char *path, struct stat *st) {
    (void)ver;
    return stat(path, st);
}

int __lxstat(int ver, const char *path, struct stat *st) {
    (void)ver;
    return lstat(path, st);
}

int access(const char *path, int mode) {
    char buf[4096];
    const char *use = map_path(path, buf, sizeof(buf), 0);
    return (int)syscall(SYS_faccessat, AT_FDCWD, use, mode, 0);
}

int chmod(const char *path, mode_t mode) {
    char buf[4096];
    const char *use = map_path(path, buf, sizeof(buf), 1);
    int rc;
#ifdef SYS_fchmodat
    rc = (int)syscall(SYS_fchmodat, AT_FDCWD, use, mode, 0);
#else
    rc = (int)syscall(SYS_chmod, use, mode);
#endif
    if (use != path)
        return 0;
    return rc;
}

int chown(const char *path, uid_t uid, gid_t gid) {
    (void)path;
    (void)uid;
    (void)gid;
    return 0;
}

int lchown(const char *path, uid_t uid, gid_t gid) {
    return chown(path, uid, gid);
}

int fchownat(int dirfd, const char *path, uid_t uid, gid_t gid, int flag) {
    (void)dirfd;
    (void)path;
    (void)uid;
    (void)gid;
    (void)flag;
    return 0;
}

int fchown(int fd, uid_t uid, gid_t gid) {
    (void)fd;
    (void)uid;
    (void)gid;
    return 0;
}

int unlink(const char *path) {
    char buf[4096];
    struct stat st;
    const char *use = map_path(path, buf, sizeof(buf), 0);
    if (use != path && sys_stat(use, &st, 0) != 0)
        return 0;
    return (int)syscall(SYS_unlinkat, AT_FDCWD, use, 0);
}

int rename(const char *from, const char *to) {
    char a[4096], b[4096];
    return (int)syscall(SYS_renameat, AT_FDCWD, map_path(from, a, sizeof(a), 0),
                        AT_FDCWD, map_path(to, b, sizeof(b), 1));
}

int symlink(const char *target, const char *path) {
    char buf[4096];
    return (int)syscall(SYS_symlinkat, target, AT_FDCWD, map_path(path, buf, sizeof(buf), 1));
}

ssize_t readlink(const char *path, char *out, size_t n) {
    char buf[4096];
    return (ssize_t)syscall(SYS_readlinkat, AT_FDCWD, map_path(path, buf, sizeof(buf), 0), out, n);
}
