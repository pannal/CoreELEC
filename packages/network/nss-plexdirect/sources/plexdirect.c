// SPDX-License-Identifier: GPL-2.0-or-later
#include "dns-exceptions.h"

#include <arpa/inet.h>
#include <errno.h>
#include <netdb.h>
#include <nss.h>
#include <stdint.h>
#include <string.h>
#include <strings.h>

// Match <dash-encoded IP>.<server ID>.plex.direct, optionally absolute.
// Leave unrelated names, including other plex.direct services, to DNS.
static int decode_host(const char *name, void *addr)
{
    const char *dot = strchr(name, '.');
    if (!dot || dot == name || dot - name >= INET6_ADDRSTRLEN)
        return AF_UNSPEC;

    const char *id = dot + 1;
    size_t len = strspn(id, "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-");
    if (!len || len > 63 || id[0] == '-' || id[len - 1] == '-' ||
        (strcasecmp(id + len, ".plex.direct") && strcasecmp(id + len, ".plex.direct.")))
        return AF_UNSPEC;

    char ip[INET6_ADDRSTRLEN];
    len = dot - name;
    if (strspn(name, "0123456789abcdefABCDEF-") != len)
        return AF_UNSPEC;

    // Compressed IPv6 can have fewer dashes than IPv4. Validate both forms.
    for (size_t i = 0; i < len; ++i)
        ip[i] = name[i] == '-' ? '.' : name[i];
    ip[len] = '\0';
    if (inet_pton(AF_INET, ip, addr) == 1)
        return AF_INET;
    for (size_t i = 0; i < len; ++i)
        if (ip[i] == '.')
            ip[i] = ':';
    return inet_pton(AF_INET6, ip, addr) == 1 ? AF_INET6 : AF_UNSPEC;
}

struct host_data {
    char *aliases[1];
    char *addresses[];
};

// glibc also uses gethostbyname2_r for getaddrinfo, once per requested family.
enum nss_status _nss_plexdirect_gethostbyname2_r(const char *name, int af,
        struct hostent *result, char *buffer, size_t buflen, int *err, int *herr)
{
    if (af != AF_INET && af != AF_INET6) {
        *herr = NO_DATA;
        return NSS_STATUS_UNAVAIL;
    }

    struct addresses addrs = {0};
    int family = decode_host(name, &addrs.values[0]);
    if (family == AF_UNSPEC) {
        enum nss_status status = lookup_exception(name, af, &addrs, err, herr);
        if (status != NSS_STATUS_SUCCESS)
            return status;
    } else if (af != family) {
        // [NOTFOUND=return] prevents an upstream lookup for the other family.
        *herr = NO_DATA;
        return NSS_STATUS_NOTFOUND;
    } else {
        addrs.count = 1;
    }

    // Pack the pointer list, address bytes and original name into the NSS buffer.
    size_t pad = -(uintptr_t)buffer % _Alignof(struct host_data);
    size_t size = af == AF_INET ? sizeof(struct in_addr) : sizeof(struct in6_addr);
    size_t pointers = (addrs.count + 1) * sizeof(char *);
    size_t len = strlen(name) + 1;
    if (buflen < pad + sizeof(struct host_data) + pointers + addrs.count * size + len) {
        *err = ERANGE;
        *herr = NETDB_INTERNAL;
        return NSS_STATUS_TRYAGAIN;
    }

    struct host_data *data = (void *)(buffer + pad);
    data->aliases[0] = NULL;
    char *next = (char *)(data->addresses + addrs.count + 1);
    for (size_t i = 0; i < addrs.count; ++i) {
        data->addresses[i] = memcpy(next, &addrs.values[i], size);
        next += size;
    }
    data->addresses[addrs.count] = NULL;
    result->h_name = memcpy(next, name, len);
    result->h_aliases = data->aliases;
    result->h_addrtype = af;
    result->h_length = size;
    result->h_addr_list = data->addresses;
    return NSS_STATUS_SUCCESS;
}

enum nss_status _nss_plexdirect_gethostbyname_r(const char *name, struct hostent *result,
        char *buffer, size_t buflen, int *err, int *herr)
{
    return _nss_plexdirect_gethostbyname2_r(name, AF_INET, result, buffer, buflen, err, herr);
}
