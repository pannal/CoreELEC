// SPDX-License-Identifier: GPL-2.0-or-later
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
    char *addresses[2];
    struct in6_addr addr;
    char name[];
};

// glibc also uses gethostbyname2_r for getaddrinfo, once per requested family.
enum nss_status _nss_plexdirect_gethostbyname2_r(const char *name, int af,
        struct hostent *result, char *buffer, size_t buflen, int *err, int *herr)
{
    struct in6_addr addr;
    int family = decode_host(name, &addr);
    if (family == AF_UNSPEC) {
        *herr = HOST_NOT_FOUND;
        return NSS_STATUS_UNAVAIL;
    }
    if (af != family) {
        // [NOTFOUND=return] prevents an upstream lookup for the other family.
        *herr = NO_DATA;
        return NSS_STATUS_NOTFOUND;
    }

    size_t pad = -(uintptr_t)buffer % _Alignof(struct host_data);
    size_t len = strlen(name) + 1;
    if (buflen < pad + sizeof(struct host_data) + len) {
        *err = ERANGE;
        *herr = NETDB_INTERNAL;
        return NSS_STATUS_TRYAGAIN;
    }

    struct host_data *data = (void *)(buffer + pad);
    data->aliases[0] = NULL;
    data->addresses[0] = (char *)&data->addr;
    data->addresses[1] = NULL;
    result->h_length = af == AF_INET ? sizeof(struct in_addr) : sizeof(struct in6_addr);
    memcpy(&data->addr, &addr, result->h_length);
    result->h_name = memcpy(data->name, name, len);
    result->h_aliases = data->aliases;
    result->h_addrtype = af;
    result->h_addr_list = data->addresses;
    return NSS_STATUS_SUCCESS;
}

enum nss_status _nss_plexdirect_gethostbyname_r(const char *name, struct hostent *result,
        char *buffer, size_t buflen, int *err, int *herr)
{
    return _nss_plexdirect_gethostbyname2_r(name, AF_INET, result, buffer, buflen, err, herr);
}
