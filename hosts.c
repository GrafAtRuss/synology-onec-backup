/* Подмена имени сервера 1С на его IP, если в DNS записи нет.
   Только GLIBC_2.2.5, чтобы библиотека грузилась на DSM 7.2. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <netdb.h>
#include <stdlib.h>
#include <string.h>

__asm__(".symver dlsym,dlsym@GLIBC_2.2.5");

/* ONEC_HOST_MAP=name=ip,name2=ip2 */
static const char *mapped(const char *node) {
    const char *map;
    const char *eq;
    const char *end;
    size_t nlen;
    size_t klen;
    static __thread char ip[80];
    if (!node || !node[0])
        return 0;
    map = getenv("ONEC_HOST_MAP");
    if (!map || !map[0])
        return 0;
    nlen = strlen(node);
    while (*map) {
        eq = strchr(map, '=');
        end = strchr(map, ',');
        if (!end)
            end = map + strlen(map);
        if (eq && eq > map && eq < end) {
            klen = (size_t)(eq - map);
            if (klen == nlen && strncasecmp(map, node, klen) == 0) {
                size_t ilen = (size_t)(end - (eq + 1));
                if (ilen > 0 && ilen < sizeof(ip)) {
                    memcpy(ip, eq + 1, ilen);
                    ip[ilen] = 0;
                    return ip;
                }
            }
        }
        if (*end != ',')
            break;
        map = end + 1;
    }
    return 0;
}

int getaddrinfo(const char *node, const char *service,
                const struct addrinfo *hints, struct addrinfo **res) {
    static int (*real_fn)(const char *, const char *, const struct addrinfo *, struct addrinfo **) = 0;
    const char *ip;
    if (!real_fn)
        real_fn = (int (*)(const char *, const char *, const struct addrinfo *, struct addrinfo **))dlsym(RTLD_NEXT, "getaddrinfo");
    ip = mapped(node);
    return real_fn(ip ? ip : node, service, hints, res);
}

struct hostent *gethostbyname(const char *name) {
    static struct hostent *(*real_fn)(const char *) = 0;
    const char *ip;
    if (!real_fn)
        real_fn = (struct hostent *(*)(const char *))dlsym(RTLD_NEXT, "gethostbyname");
    ip = mapped(name);
    return real_fn(ip ? ip : name);
}

struct hostent *gethostbyname2(const char *name, int af) {
    static struct hostent *(*real_fn)(const char *, int) = 0;
    const char *ip;
    if (!real_fn)
        real_fn = (struct hostent *(*)(const char *, int))dlsym(RTLD_NEXT, "gethostbyname2");
    ip = mapped(name);
    return real_fn(ip ? ip : name, af);
}
