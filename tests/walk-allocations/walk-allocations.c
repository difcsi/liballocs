#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <assert.h>
#include "liballocs.h"
#include "allocmeta.h"
#include "pageindex.h"

static int in_data[4] = { 1, 2, 3, 4 };

static __attribute__((noinline)) int *alloc_small(void)
{
	int *p = malloc(12 * sizeof (int));
	__asm__ volatile ( "" : : : "memory" ); /* no tail call, so that the site is in here */
	return p;
}

struct order_state
{
	void *last;
	unsigned n;
	struct big_allocation *wanted;
	unsigned n_wanted;
};
static int order_cb(struct big_allocation *maybe_the_allocation,
	void *obj, struct uniqtype *t, const void *allocsite,
	struct alloc_tree_link *link, void *arg)
{
	struct order_state *s = arg;
	assert(!s->n || (char*) obj > (char*) s->last);
	s->last = obj;
	++s->n;
	if (maybe_the_allocation == s->wanted) { assert(obj == s->wanted->begin); ++s->n_wanted; }
	return 0;
}

struct want
{
	void *addr;
	_Bool big;
	unsigned n;
	struct uniqtype *t;
	const void *site;
	size_t nbytes;
	unsigned nelems;
};
static int find_cb(struct big_allocation *maybe_the_allocation,
	void *obj, struct uniqtype *t, const void *allocsite,
	struct alloc_tree_link *link, void *arg)
{
	_Bool in_bigalloc = !BOU_IS_UNIQTYPE(link->container.bigalloc_or_uniqtype);
	for (struct want *w = arg; w->addr; ++w)
	{
		if (!in_bigalloc)
		{
			if ((char*) obj >= (char*) w->addr && (char*) obj < (char*) w->addr + w->nbytes) ++w->nelems;
		}
		else if (obj == w->addr && (w->big ? (maybe_the_allocation
				&& maybe_the_allocation->allocated_by == &__default_lib_malloc_allocator)
				: !maybe_the_allocation))
		{
			++w->n;
			w->t = t;
			w->site = allocsite;
		}
	}
	return 0;
}

static int count_within_cb(struct big_allocation *maybe_the_allocation,
	void *obj, struct uniqtype *t, const void *allocsite,
	struct alloc_tree_link *link, void *arg)
{
	struct want *w = arg;
	if ((char*) obj >= (char*) w->addr && (char*) obj < (char*) w->addr + w->nbytes) ++w->n;
	return 0;
}

int main(void)
{
	struct big_allocation *sec = __lookup_bigalloc_from_root(in_data,
		&__static_section_allocator, NULL);
	assert(sec);
	struct big_allocation *seg = BIDX(sec->parent);
	struct big_allocation *mapping = seg;
	while (BIDX(mapping->parent)) mapping = BIDX(mapping->parent);

	/* the whole process */
	struct alloc_tree_pos top = { NULL, 0 };
	struct order_state s = { .wanted = mapping };
	assert(0 == __liballocs_walk_allocations(&top, order_cb, &s, NULL, NULL));
	assert(s.n > 1);
	assert(s.n_wanted == 1);

	/* one region */
	struct alloc_tree_pos pos = { seg->begin, (uintptr_t) seg };
	s = (struct order_state) { .wanted = sec };
	assert(0 == __liballocs_walk_allocations(&pos, order_cb, &s, NULL, NULL));
	assert(s.n_wanted == 1);

	/* the symbols in a section, but not again if we resume its segment from inside it */
	struct alloc_tree_pos sec_pos = { sec->begin, (uintptr_t) sec };
	struct want within = { sec->begin, .nbytes = (char*) sec->end - (char*) sec->begin };
	assert(0 == __liballocs_walk_allocations(&sec_pos, count_within_cb, &within, NULL, NULL));
	assert(within.n > 0);
	within.n = 0;
	assert(0 == __liballocs_walk_allocations(&pos, count_within_cb, &within, (char*) sec->begin + 1, NULL));
	assert(within.n == 0);

	/* a region that is no longer there */
	struct alloc_tree_pos stale = { (char*) seg->begin + 1, (uintptr_t) seg };
	s = (struct order_state) { .wanted = sec };
	assert(0 == __liballocs_walk_allocations(&stale, order_cb, &s, NULL, NULL));
	assert(s.n == 0);

	/* everything, depth first */
	int *small[3];
	for (int i = 0; i < 3; ++i) small[i] = alloc_small();
	int *big = malloc(50000 * sizeof (int));
	int *volatile freed = malloc(12 * sizeof (int));
	free(freed);
	struct want w[] = {
		{ small[0], .nbytes = 12 * sizeof (int) },
		{ small[1], .nbytes = 12 * sizeof (int) },
		{ small[2], .nbytes = 12 * sizeof (int) },
		{ big, .big = 1, .nbytes = 50000 * sizeof (int) },
		{ freed },
		{ in_data, .nbytes = sizeof in_data },
		{ NULL }
	};
	assert(__liballocs_get_alloc_type(small[0]));
	/* libc's own chunk has an unknown site: that counts as an aborted query, but not in a walk */
	assert(strdup("from an unknown site"));
	unsigned long naborted = __liballocs_aborted_unrecognised_allocsite;
	assert(0 == __liballocs_walk_allocations_df(&top, find_cb, w));
	assert(__liballocs_aborted_unrecognised_allocsite == naborted);
	for (int i = 0; i < 3; ++i)
	{
		assert(w[i].n == 1);
		assert(w[i].t);
		assert(w[i].nelems == 12);
	}
	assert(w[0].site && w[0].site == w[1].site);
	assert(w[3].n == 1);
	assert(w[3].t);
	assert(w[3].nelems == 50000);
	assert(w[4].n == 0);
	assert(w[5].n == 1);
	assert(w[5].t);
	assert(w[5].nelems == 4);

	return 0;
}
