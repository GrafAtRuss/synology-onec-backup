/* Если имя сервера 1С не находится в DNS, подставить IP из мастера.
   Только GLIBC_2.2.5, чтобы библиотека грузилась на DSM 7.2.
   ONEC_HOST_MAP=name=ip,name2=ip2
   ONEC_HOST_FALLBACK=ip
   ONEC_HOST_FALLBACK_ANY=1 — любое нерезолвящееся имя, не только без точки. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <netdb.h>
#include <stdlib.h>
#include <string.h>

__asm__(".symver dlsym,dlsym@GLIBC_2.2.5");

static int eq_ci(const char *a, const char *b) {
    unsigned char ca;
    unsigned char cb;
    if (!a || !b)
        return 0;
    while (*a && *b) {
        ca = (unsigned char)*a;
        cb = (unsigned char)*b;
        if (ca >= 'A' && ca <= 'Z')
            ca = (unsigned char)(ca + 32);
        if (cb >= 'A' && cb <= 'Z')
            cb = (unsigned char)(cb + 32);
        if (ca != cb)
            return 0;
        a++;
        b++;
    }
    return *a == 0 && *b == 0;
}

static int copy_ip(const char *src, char *dst, size_t n) {
    size_t i;
    int dots = 0;
    if (!src || !dst || n < 8)
        return 0;
    for (i = 0; src[i]; i++) {
        char c = src[i];
        if (c == '.')
            dots++;
        else if (c < '0' || c > '9')
            return 0;
        if (i + 1 >= n)
            return 0;
        dst[i] = c;
    }
    if (i == 0 || dots != 3)
        return 0;
    dst[i] = 0;
    return 1;
}

static int explicit_map(const char *node, char *dst, size_t n) {
    const char *map;
    size_t nlen;
    if (!node || !node[0])
        return 0;
    map = getenv("ONEC_HOST_MAP");
    if (!map || !map[0])
        return 0;
    nlen = strlen(node);
    while (*map) {
        const char *eq = strchr(map, '=');
        const char *end = strchr(map, ',');
        if (!end)
            end = map + strlen(map);
        if (eq && eq > map && eq < end && (size_t)(eq - map) == nlen && strncasecmp(map, node, nlen) == 0) {
            size_t ilen = (size_t)(end - (eq + 1));
            size_t i;
            if (ilen > 0 && ilen + 1 < n) {
                for (i = 0; i < ilen; i++)
                    dst[i] = eq[1 + i];
                dst[ilen] = 0;
                return 1;
            }
        }
        if (*end != ',')
            break;
        map = end + 1;
    }
    return 0;
}

static int use_fallback(const char *node) {
    const char *any;
    const char *p;
    if (!node || !node[0] || strlen(node) > 253)
        return 0;
    if (eq_ci(node, "localhost") || eq_ci(node, "broadcasthost") || eq_ci(node, "ip6-localhost") || eq_ci(node, "ip6-loopback"))
        return 0;
    for (p = node; *p; p++) {
        if (*p == ':' || *p == ' ' || *p == '/' || *p == '\\')
            return 0;
    }
    any = getenv("ONEC_HOST_FALLBACK_ANY");
    if (any && any[0] == '1')
        return 1;
    return strchr(node, '.') == 0;
}

int getaddrinfo(const char *node, const char *service,
                const struct addrinfo *hints, struct addrinfo **res) {
    static int (*real_fn)(const char *, const char *, const struct addrinfo *, struct addrinfo **) = 0;
    char buf[80];
    int rc;
    if (!real_fn)
        real_fn = (int (*)(const char *, const char *, const struct addrinfo *, struct addrinfo **))dlsym(RTLD_NEXT, "getaddrinfo");
    if (explicit_map(node, buf, sizeof(buf)))
        return real_fn(buf, service, hints, res);
    rc = real_fn(node, service, hints, res);
    if (rc != 0 && use_fallback(node) && copy_ip(getenv("ONEC_HOST_FALLBACK"), buf, sizeof(buf)))
        return real_fn(buf, service, hints, res);
    return rc;
}

struct hostent *gethostbyname(const char *name) {
    static struct hostent *(*real_fn)(const char *) = 0;
    struct hostent *ent;
    char buf[80];
    if (!real_fn)
        real_fn = (struct hostent *(*)(const char *))dlsym(RTLD_NEXT, "gethostbyname");
    if (explicit_map(name, buf, sizeof(buf)))
        return real_fn(buf);
    ent = real_fn(name);
    if (!ent && use_fallback(name) && copy_ip(getenv("ONEC_HOST_FALLBACK"), buf, sizeof(buf)))
        return real_fn(buf);
    return ent;
}

struct hostent *gethostbyname2(const char *name, int af) {
    static struct hostent *(*real_fn)(const char *, int) = 0;
    struct hostent *ent;
    char buf[80];
    if (!real_fn)
        real_fn = (struct hostent *(*)(const char *, int))dlsym(RTLD_NEXT, "gethostbyname2");
    if (explicit_map(name, buf, sizeof(buf)))
        return real_fn(buf, af);
    ent = real_fn(name, af);
    if (!ent && use_fallback(name) && copy_ip(getenv("ONEC_HOST_FALLBACK"), buf, sizeof(buf)))
        return real_fn(buf, af);
    return ent;
}
