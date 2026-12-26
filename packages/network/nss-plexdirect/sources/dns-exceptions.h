// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <netinet/in.h>
#include <nss.h>
#include <stddef.h>

// Keep per-lookup storage bounded even for large DNS responses.
struct addresses {
    size_t count;
    struct in6_addr values[32];
};

enum nss_status lookup_exception(const char *name, int af, struct addresses *out,
                                 int *err, int *herr);
