#include <stdio.h>
#include <stdlib.h>
#include <assert.h>
#include "liballocs.h"
#include "allocmeta.h"

struct s { int a; double b; };

int main(void)
{
	struct s *obj = malloc(sizeof (struct s));
	assert(obj);
	const char *site = __liballocs_get_alloc_site(obj);
	assert(site);
	struct allocsite_entry *entry = __liballocs_find_allocsite_entry_at(site);
	assert(entry);
	assert(entry->uniqtype);
	assert(__liballocs_allocsite_id(site) != (allocsite_id_t) -1);
	/* A site not in the table is unknown, not the nearest one below. */
	assert(!__liballocs_find_allocsite_entry_at(site + 1));
	assert(__liballocs_allocsite_id(site + 1) == (allocsite_id_t) -1);
	assert(!__liballocs_find_allocsite_entry_at(site - 1));
	return 0;
}
