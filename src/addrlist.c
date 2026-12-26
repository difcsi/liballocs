#define _GNU_SOURCE
#include <unistd.h>
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>

#include "liballocs_private.h"

#include <stdlib.h>

int __liballocs_addrlist_contains(struct addrlist *l, void *addr) __attribute__((visibility("protected")));
/* Lists are shared between threads, and add reallocates: both take the pageindex lock. */
int __liballocs_addrlist_contains(struct addrlist *l, void *addr)
{
	int ret = 0;
	__liballocs_lock();
	for (unsigned i = 0; i < l->count; ++i)
	{
		if (l->addrs[i] == addr) { ret = 1 + i; break; }
	}
	__liballocs_unlock();
	return ret;
}
void __liballocs_addrlist_add(struct addrlist *l, void *addr) __attribute__((visibility("protected")));
void __liballocs_addrlist_add(struct addrlist *l, void *addr)
{
	__liballocs_lock();
	if (l->count == l->allocsz)
	{
		++(l->allocsz);
		l->allocsz *= 2;
		l->addrs = __private_realloc(
			l->addrs,
			l->allocsz * sizeof (void*));
	}
	l->addrs[l->count++] = addr;
	__liballocs_unlock();
}
