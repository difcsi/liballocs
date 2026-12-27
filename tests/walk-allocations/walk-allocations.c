#include <stdlib.h>
#include <stdio.h>
#include <assert.h>
#include "liballocs.h"
#include "allocmeta.h"
#include "pageindex.h"

static int in_data[4] = { 1, 2, 3, 4 };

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

	/* a region that is no longer there */
	struct alloc_tree_pos stale = { (char*) seg->begin + 1, (uintptr_t) seg };
	s = (struct order_state) { .wanted = sec };
	assert(0 == __liballocs_walk_allocations(&stale, order_cb, &s, NULL, NULL));
	assert(s.n == 0);

	return 0;
}
