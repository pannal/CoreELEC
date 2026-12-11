// SPDX-License-Identifier: GPL-2.0-or-later
#include "dns-exceptions.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <resolv.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/stat.h>
#include <unistd.h>

#ifndef DNS_EXCEPTIONS_CONF
#define DNS_EXCEPTIONS_CONF "/storage/.config/dns-exceptions.conf"
#endif
#ifndef DNS_EXCEPTIONS_PORT
#define DNS_EXCEPTIONS_PORT NS_DEFAULTPORT
#endif

union server {
    struct sockaddr_in v4;
    struct sockaddr_in6 v6;
};

static bool matches(const char *name, size_t len, const char *domain, size_t n)
{
    return n <= len && (n == len || name[len - n - 1] == '.') &&
           strncasecmp(name + len - n, domain, n) == 0;
}

static bool find_server(const char *name, size_t len, union server *server)
{
    // Never let a broad rule change Plex's built-in handling or its DNS fallback.
    if (matches(name, len, "plex.direct", sizeof("plex.direct") - 1))
        return false;

    int fd = open(DNS_EXCEPTIONS_CONF, O_RDONLY | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0)
        return false;
    struct stat st;
    FILE *file = NULL;
    if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode))
        file = fdopen(fd, "r");
    if (!file) {
        close(fd);
        return false;
    }

    size_t best = 0;
    char line[512];
    while (fgets(line, sizeof(line), file)) {
        if (!strchr(line, '\n') && !feof(file)) {
            int c;
            while ((c = fgetc(file)) != '\n' && c != EOF)
                continue;
            continue;
        }
        line[strcspn(line, "#")] = '\0';
        const char *ws = " \t\r\n";
        char *save;
        char *domain = strtok_r(line, ws, &save);
        char *ip = strtok_r(NULL, ws, &save);
        if (!domain || !ip || strtok_r(NULL, ws, &save))
            continue;
        size_t n = strlen(domain);
        if (domain[n - 1] == '.')
            domain[--n] = '\0';
        if (n <= best || !matches(name, len, domain, n) || !res_hnok(domain))
            continue;

        union server candidate = {0};
        if (inet_pton(AF_INET, ip, &candidate.v4.sin_addr) == 1) {
            candidate.v4.sin_family = AF_INET;
            candidate.v4.sin_port = htons(DNS_EXCEPTIONS_PORT);
        } else if (inet_pton(AF_INET6, ip, &candidate.v6.sin6_addr) == 1) {
            candidate.v6.sin6_family = AF_INET6;
            candidate.v6.sin6_port = htons(DNS_EXCEPTIONS_PORT);
        } else {
            continue;
        }
        *server = candidate;
        best = n;
    }
    fclose(file);
    return best != 0;
}

// Use a private glibc resolver context. Never change the calling thread's _res,
// apply a search suffix or send a matched query to a second nameserver.
static int query(const union server *server, const char *name, ns_type type,
                 unsigned char *answer, int *herr)
{
    struct __res_state state = {0};
    if (res_ninit(&state) < 0) {
        *herr = TRY_AGAIN;
        return -1;
    }
    int count = state.nscount;
    state.retrans = 2;
    state.retry = 1;
    state.options = RES_INIT | RES_RECURSE;
    if (server->v4.sin_family == AF_INET) {
        state.nsaddr_list[0] = server->v4;
    } else {
        // glibc keeps IPv6 servers in separately allocated slots owned by res_nclose.
        struct sockaddr_in6 **slot = &state._u._ext.nsaddrs[0];
        if (!*slot)
            *slot = malloc(sizeof(**slot));
        if (!*slot) {
            res_nclose(&state);
            *herr = TRY_AGAIN;
            return -1;
        }
        **slot = server->v6;
        state.nsaddr_list[0].sin_family = 0;
    }
    state.nscount = 1;
    int len = res_nquery(&state, name, ns_c_in, type, answer, NS_MAXMSG);
    if (len < 0)
        *herr = state.res_h_errno ? state.res_h_errno : TRY_AGAIN;
    state.nscount = count; // Release all original nameserver slots, too.
    res_nclose(&state);
    return len;
}

// Accept only records belonging to the query or its CNAME chain. A recursive
// server normally supplies the target addresses in the same answer section.
static int parse_answer(const unsigned char *answer, int len, const char *name,
                        ns_type type, struct addresses *out)
{
    ns_msg msg;
    ns_rr rr;
    if (len > NS_MAXMSG || ns_initparse(answer, len, &msg) < 0 ||
        !ns_msg_getflag(msg, ns_f_qr) || ns_msg_getflag(msg, ns_f_tc) ||
        ns_msg_count(msg, ns_s_qd) != 1 || ns_parserr(&msg, ns_s_qd, 0, &rr) < 0 ||
        ns_rr_class(rr) != ns_c_in || ns_rr_type(rr) != type || strcasecmp(name, ns_rr_name(rr)))
        return NO_RECOVERY;

    size_t size = type == ns_t_a ? sizeof(struct in_addr) : sizeof(struct in6_addr);
    char target[NS_MAXDNAME];
    for (int depth = 0; depth < 16; ++depth) {
        bool alias = false;
        for (int i = 0; i < ns_msg_count(msg, ns_s_an); ++i) {
            if (ns_parserr(&msg, ns_s_an, i, &rr) < 0)
                return NO_RECOVERY;
            if (ns_rr_class(rr) != ns_c_in || strcasecmp(name, ns_rr_name(rr)))
                continue;
            if (ns_rr_type(rr) == ns_t_cname) {
                if (out->count || ns_name_uncompress(answer, answer + len, ns_rr_rdata(rr),
                        target, sizeof(target)) != ns_rr_rdlen(rr) || !res_hnok(target))
                    return NO_RECOVERY;
                name = target;
                alias = true;
                break;
            }
            if (ns_rr_type(rr) == type && ns_rr_rdlen(rr) == size) {
                memcpy(&out->values[out->count++], ns_rr_rdata(rr), size);
                if (out->count == sizeof(out->values) / sizeof(out->values[0]))
                    return 0;
            }
        }
        if (!alias)
            return out->count ? 0 : NO_DATA;
    }
    return NO_RECOVERY;
}

enum nss_status lookup_exception(const char *name, int af, struct addresses *out,
                                 int *err, int *herr)
{
    size_t len = strlen(name);
    if (len && name[len - 1] == '.')
        --len;
    union server server;
    if (!len || len > 253 || !find_server(name, len, &server) ||
        strchr(name, '\\') || !res_hnok(name)) {
        *herr = HOST_NOT_FOUND;
        return NSS_STATUS_UNAVAIL;
    }

    char host[254];
    memcpy(host, name, len);
    host[len] = '\0';
    ns_type type = af == AF_INET ? ns_t_a : ns_t_aaaa;
    unsigned char *answer = malloc(NS_MAXMSG);
    if (!answer) {
        *err = ENOMEM;
        *herr = TRY_AGAIN;
        return NSS_STATUS_TRYAGAIN;
    }
    int n = query(&server, host, type, answer, herr);
    if (n >= 0)
        *herr = parse_answer(answer, n, host, type, out);
    free(answer);
    if (*herr == TRY_AGAIN) {
        *err = EAGAIN;
        return NSS_STATUS_TRYAGAIN;
    }
    return n >= 0 && !*herr ? NSS_STATUS_SUCCESS : NSS_STATUS_NOTFOUND;
}
