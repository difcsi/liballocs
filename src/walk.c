#define _GNU_SOURCE
#include <stdio.h>
#include <limits.h>
#include "liballocs.h"
#include "liballocs_private.h"

/* Ways to walk allocations:
 *
 * - each allocator may provide a walk_allocations function
 *   which walks (exactly) its allocations as contained within
 *   a given containment context (bigalloc, mostly -- see below about uniqtype).
 *      - if there are 'imposed child bigallocs', i.e. child
 *        bigallocs that are not allocated_by that allocator,
 *        it will *not* walk them.
 * - the *top-level* walk_allocations function, below, can walk
 *   allocations in any containment context, by walking the imposed
 *   children itself and delegating the rest to the appropriate allocator.
 * - iterating contained subobjects within a uniqtype is currently
 *   a separate case but should eventually become just another allocator.
 * Given a bigalloc, there are two kinds of allocation to walk:
 * child bigallocs, and suballocator chunks. If it's the suballocator,
 * we need to ask it to walk *its* allocations. The allocator API
 * also uses ALLOC_REFLECTIVE_API so we need the top-level API here
 * to be uniform.
 *
 * Is there an invariant that says we can't have both child allocs
 * and bigallocs? No, actually we CAN because a malloc chunk can be
 * promoted to a bigalloc if it gets suballocated-from. So we may
 * need to walk both.
 *
 * Now think ahead to a near future where we have __uniqtype_allocator.
 * Given a uniqtype, the allocations to walk are its subobjects.
 * There is no bigalloc; there is a uniqtype *and* a base address.
 */
struct walk_child
{
	struct big_allocation *b;
	void *begin;
	void *end;
};
static void maybe_add_child(struct big_allocation *c, void *begin, void *end,
	struct walk_child *batch, unsigned *p_n)
{
	if ((uintptr_t) c->begin < (uintptr_t) begin || (uintptr_t) c->begin >= (uintptr_t) end) return;
	unsigned i = *p_n;
	if (i < WALK_BATCH) ++*p_n;
	else if ((uintptr_t) c->begin >= (uintptr_t) batch[--i].begin) return;
	for (; i > 0 && (uintptr_t) batch[i-1].begin > (uintptr_t) c->begin; --i) batch[i] = batch[i-1];
	batch[i] = (struct walk_child) { c, c->begin, c->end };
}
#define IS_IMPOSED(c, parent) (!(parent)->suballocator || (c)->allocated_by != (parent)->suballocator)
/* Siblings are not kept in address order, so find the lowest ones each time.
 * The caller holds the lock. */
static unsigned get_children(struct big_allocation *b, _Bool imposed, void *begin, void *end,
	struct walk_child *batch)
{
	unsigned n = 0;
	if (!b)
	{
		for (struct big_allocation *c = &big_allocations[1]; c != &big_allocations[NBIGALLOCS]; ++c)
		{
			if (BIGALLOC_IN_USE(c) && !c->parent) maybe_add_child(c, begin, end, batch, &n);
		}
	}
	else for (struct big_allocation *c = BIDX(b->first_child); c; c = BIDX(c->next_sib))
	{
		if (IS_IMPOSED(c, b) == imposed) maybe_add_child(c, begin, end, batch, &n);
	}
	return n;
}
static int call_back_on_children(struct alloc_tree_pos *pos, struct walk_child *batch, unsigned n,
	walk_alloc_cb_t *cb, void *arg)
{
	int ret = 0;
	for (unsigned i = 0; i < n && !ret; ++i)
	{
		struct alloc_tree_link link = {
			.container = { pos->base, pos->bigalloc_or_uniqtype },
			.containee_coord = IDXB(batch[i].b),
			.containee_end = batch[i].end
		};
		ret = cb(batch[i].b, batch[i].begin, NULL /* FIXME: type */, NULL /* FIXME: allocsite */,
			&link, arg);
	}
	return ret;
}
int __liballocs_walk_child_bigallocs(struct alloc_tree_pos *pos,
	walk_alloc_cb_t *cb, void *arg, void *begin, void *end)
{
	struct big_allocation *b = BOU_BIGALLOC(pos->bigalloc_or_uniqtype);
	struct walk_child batch[WALK_BATCH];
	unsigned n;
	int ret = 0;
	do
	{
		__liballocs_lock();
		n = __liballocs_pos_is_live(pos) ? get_children(b, 0, begin, end, batch) : 0;
		__liballocs_unlock();
		ret = call_back_on_children(pos, batch, n, cb, arg);
		if (n) begin = (char*) batch[n-1].begin + 1;
	} while (n == WALK_BATCH && !ret);
	return ret;
}
/* Walk the imposed children, and get the suballocator (if any) to walk what
 * lies between them. If b is null, walk the top level. */
static int walk_bigalloc(struct alloc_tree_pos *pos, struct big_allocation *b,
	walk_alloc_cb_t *cb, void *arg, void *begin, void *end)
{
	struct walk_child batch[WALK_BATCH];
	int (*walk_suballocs)(struct alloc_tree_pos *, walk_alloc_cb_t *, void *, void *, void *) = NULL;
	const char *unwalkable = NULL;
	unsigned n = 0;
	_Bool started = 0;
	int ret;
	do
	{
		__liballocs_lock();
		if (b && !__liballocs_pos_is_live(pos)) { __liballocs_unlock(); return 0; }
		if (b && !started)
		{
			if (!end || (uintptr_t) end > (uintptr_t) b->end) end = b->end;
			if (b->suballocator)
			{
				walk_suballocs = b->suballocator->walk_allocations;
				if (!walk_suballocs)
				{
					unwalkable = b->suballocator->name;
					walk_suballocs = __liballocs_walk_child_bigallocs;
				}
			}
			for (struct big_allocation *c = BIDX(b->first_child); c; c = BIDX(c->next_sib))
			{
				if (IS_IMPOSED(c, b) && (uintptr_t) c->begin < (uintptr_t) begin
						&& (uintptr_t) c->end > (uintptr_t) begin) { begin = c->end; break; }
			}
		}
		started = 1;
		n = get_children(b, 1, begin, end, batch);
		__liballocs_unlock();
		if (unwalkable) debug_printf(0, "walk: allocator \"%s\" has no walk_allocations, "
			"so its smaller allocations are not listed\n", unwalkable);
		unwalkable = NULL;
		for (unsigned i = 0; i < n; ++i)
		{
			if (walk_suballocs && (uintptr_t) begin < (uintptr_t) batch[i].begin)
			{
				ret = walk_suballocs(pos, cb, arg, begin, batch[i].begin);
				if (ret) return ret;
			}
			ret = call_back_on_children(pos, &batch[i], 1, cb, arg);
			if (ret) return ret;
			begin = batch[i].end;
		}
	} while (n == WALK_BATCH);
	if (walk_suballocs && (uintptr_t) begin < (uintptr_t) end) return walk_suballocs(pos, cb, arg, begin, end);
	return 0;
}

int __liballocs_walk_allocations(
	struct alloc_tree_pos *scope,
	walk_alloc_cb_t *cb,
	void *arg,
	void *maybe_range_begin,
	void *maybe_range_end
)
{
	assert(scope);
	int ret = 0;
	if (!scope->bigalloc_or_uniqtype)
	{
		return walk_bigalloc(scope, NULL, cb, arg, maybe_range_begin,
			maybe_range_end ?: (void*) -1);
	}
	if (BOU_IS_BIGALLOC(scope->bigalloc_or_uniqtype))
	{
		return walk_bigalloc(scope, BOU_BIGALLOC(scope->bigalloc_or_uniqtype), cb, arg,
			maybe_range_begin ?: scope->base, maybe_range_end);
	}
	// if we get here, then
	// we're just a thing with a type, and want to walk its substructure
	// eventually: delegate to the uniqtype allocator (more uniform)
	// for now: use UNIQTYPE_FOR_EACH_SUBOBJECT
#if 0
	return __uniqtype_allocator_walk_allocations(...);
#else
	/* We've ruled out the bigalloc case, so we're being asked
	 * to iterate through subobjects given a uniqtype. */
	// for now, use our iteration macro
	struct alloc_tree_path path_to_child = (struct alloc_tree_path) {
		.to_here = (struct alloc_tree_link) {
			.container = { scope->base, scope->bigalloc_or_uniqtype },
			.containee_coord = 0 // will update
		},
		.encl = NULL,
		.encl_depth = 0
	};
#define suballoc_thing(_i, _t, _offs) do { \
	path_to_child.to_here.containee_coord = (_i) + 1; \
	void *base = (void*)(((uintptr_t) path_to_child.to_here.container.base) + (_offs)); \
	ret = cb(NULL, base, \
	   (_t), \
	   NULL /* allocsite */, \
	   &path_to_child.to_here, \
	   arg); \
	if (ret != 0) return ret; \
} while (0)
	struct uniqtype *u = BOU_UNIQTYPE(scope->bigalloc_or_uniqtype);
	if (UNIQTYPE_IS_ARRAY_TYPE(u) && UNIQTYPE_ARRAY_LENGTH(u) == UNIQTYPE_ARRAY_LENGTH_UNBOUNDED)
	{
		/* Only the range can tell us where to stop. */
		struct uniqtype *elem_t = UNIQTYPE_ARRAY_ELEMENT_TYPE(u);
		if (!maybe_range_end || !elem_t || !elem_t->pos_maxoff
			|| !UNIQTYPE_HAS_KNOWN_LENGTH(elem_t)) return 0;
		unsigned long nelems = ((uintptr_t) maybe_range_end - (uintptr_t) scope->base)
			/ elem_t->pos_maxoff;
		for (unsigned long i = 0; i < nelems; ++i) suballoc_thing(i, elem_t, i * elem_t->pos_maxoff);
	}
	else if (UNIQTYPE_HAS_SUBOBJECTS(u))
	{
		UNIQTYPE_FOR_EACH_SUBOBJECT(u, suballoc_thing);
	}
	return ret;
#endif
}

int
alloc_walk_allocations(struct alloc_tree_pos *cont,
	walk_alloc_cb_t *cb,
	void *arg,
	void *maybe_range_begin,
	void *maybe_range_end) __attribute__((alias("__liballocs_walk_allocations")));

struct walk_df_arg
{
	walk_alloc_cb_t *cb;
	void *arg;
	struct alloc_tree_path path_to_container;
	void *end; /* of the innermost allocation, as opposed to subobject, that we're in */
};
static int walk_one_df_cb(struct big_allocation *maybe_the_allocation,
	void *obj, struct uniqtype *t, const void *allocsite,
		struct alloc_tree_link *link, void *walk_df_arg_as_void)
{
	// NOT this: struct alloc_tree_path *path = (struct alloc_tree_path *) link; // downcast
	/* We can't do the downcast. We have to make it so that our
	 * callee cbs can do te downcast. */
	/* As a way to signal "skip this subtree" as distinct from
	 * "terminate the whole walk here", return values mean
	 *     0: carry on
	 *    -1: skip the subtree
	 *  else: return immediately
	 */
	// If the allocating allocator says there's no bigalloc, it doesn't
	// mean there isn't. It just means it doesn't know or care. We do
	// because we don't want to double-walk the substructure (once
	// with uniqtype, once with the bigalloc child structure).
	if (t && BOU_IS_BIGALLOC(link->container.bigalloc_or_uniqtype))
	{
		__liballocs_lock();
		for (struct big_allocation *child = BIDX(BOU_BIGALLOC(link->container.bigalloc_or_uniqtype)->first_child);
			child;
			child = BIDX(child->next_sib))
		{
			// does this child alloc actually describe the alloc
			// in question? e.g. if it was just hung on there.
			if (child->begin == obj)
			{
				maybe_the_allocation = child;
				// this will force us to pass a BOU_BIGALLOC not a BOU_UNIQTYPE
				// wheren we call __liballocs_walk_allocations below
				break;
			}
		}
		__liballocs_unlock();
	}

	struct walk_df_arg *arg = (struct walk_df_arg *) walk_df_arg_as_void;
	/*
	 * First, we call back for the present thing (i.e. we are pre-order).
	 * When we call a CB, we guarantee that we give it a path not just a link.
	 * Our arg gives us the path to the current position.
	 */
	struct alloc_tree_path *path_to_container = &arg->path_to_container;
	struct alloc_tree_path path_to_here = {
		.to_here = { .container = { link->container.base, link->container.bigalloc_or_uniqtype },
		             .containee_coord = link->containee_coord,
		             .containee_end = link->containee_end },
		.encl = path_to_container,
		.encl_depth = 1 + path_to_container->encl_depth
	};
	int ret = arg->cb(maybe_the_allocation, obj, t, allocsite, /* upcast */ &path_to_here.to_here,
		arg->arg);
	if (ret == -1) return 0; // tell the caller to carry on *its* traversal
	if (ret) return ret;     // stop immdiately
	/*
	 * Now... is this a thing that might contain things?
	 * We can exit early if not.
	 */
	if (!maybe_the_allocation && !t) return 0;
	/* A big chunk that nothing has been allocated from is just a thing with a type. */
	if (t && maybe_the_allocation && !maybe_the_allocation->suballocator
		&& !maybe_the_allocation->first_child) maybe_the_allocation = NULL;
	// It is, so set it as our new pos, under which we then walk.
	// We build the path to it, and pass that in our opaque arg.
	struct alloc_tree_pos new_pos = (struct alloc_tree_pos) {
		.base = obj,
		.bigalloc_or_uniqtype = (uintptr_t)((void*)maybe_the_allocation ?: (void*)t)
	};
	struct walk_df_arg new_arg = {
		.cb = arg->cb,
		.arg = arg->arg,
		.path_to_container = path_to_here,
		.end = link->containee_end ?: arg->end
	};
	return __liballocs_walk_allocations(&new_pos, walk_one_df_cb,
		&new_arg, NULL, maybe_the_allocation ? NULL : new_arg.end);
}
/* NOTE this is non-recursive. We only call this one at top level. */
int __liballocs_walk_allocations_df(
	struct alloc_tree_pos *under_here,
	walk_alloc_cb_t *cb,
	void *arg
)
{
	/* We walk the tree rooted at scope 'cont',
	 * by walking the allocations with a callback
	 * that walks deeper. */
	struct walk_df_arg walk_df_arg = {
		.cb = cb,
		.arg = arg,
		.path_to_container = { // initially empty
			.to_here = { .container = { .base = NULL, .bigalloc_or_uniqtype = 0UL },
			             .containee_coord = 0 },
			.encl = NULL,
			.encl_depth = 0
		}
	};
	return __liballocs_walk_allocations(
		under_here,
		walk_one_df_cb,
		&walk_df_arg,
		NULL,
		NULL
	);
}

int
__liballocs_walk_refs_cb(struct big_allocation *maybe_the_allocation,
	void *obj, struct uniqtype *t, const void *allocsite,
	struct alloc_tree_link *to_here, void *walk_refs_state_as_void)
{
	struct walk_refs_state *state = (struct walk_refs_state *) walk_refs_state_as_void;
	/* To walk references, we walk allocations (our caller is doing that) and
	 * - if they are a reference, run our cb on them
	 * - if they might contain references, recursively walk them with the same cb;
	 * - otherwise skip them.
	 */
	// 1. is this a reference?
	intptr_t how;
	if (0 != (how = state->interp->can_interp(obj, t, to_here)))
	{
		state->seen_how = how;
		int ret = state->ref_cb(maybe_the_allocation,
			obj, t, allocsite, to_here, walk_refs_state_as_void);
		state->seen_how = 0;
		// 'ret' tells us whether or not to keep walking references; non-zero means stop
		if (ret) return ret;
		// if we got 0, we still don't want to "continue" per se; we want to cut off
		// the subtree
		return -1;
	}
	// 2. Is this a thing that might contain references?
	// We really want our interpreter to help us here.
	// Even a simple scalar might be a reference, so we really need help.
	if (!state->interp->may_contain(obj, t, to_here)) return -1;

	return 0; // keep going with the depth-first thing
}

/* This cb can be given to a depth-first walk to enumerate environment elements,
 * using a given interpreter. */
int
__liballocs_walk_environ_cb(struct big_allocation *maybe_the_allocation,
	void *obj, struct uniqtype *t, const void *allocsite,
	struct alloc_tree_link *link, void *walk_environ_state_as_void)
{
	// downcast 'link' as we are always doing a depth-first walk
	struct alloc_tree_path *path = (struct alloc_tree_path *) link;
	struct walk_environ_state *state = (struct walk_environ_state *) walk_environ_state_as_void;
	/* To walk environment info, we walk allocations (our caller is doing that) and
	 * - if they are part of the environment, run our cb on them
	 * - if they might contain environment info, recursively walk them with the same cb;
	 * - otherwise skip them.
	 */
	// 1. is this a reference?
	uintptr_t maybe_environ_key = state->interp->is_environ(obj, t, &path->to_here);
	if (maybe_environ_key)
	{
		// we want to pass the key through to our callback; how?
		struct environ_elt_cb_arg arg = {
			.state = state,
			.key = maybe_environ_key
		};
		int ret = state->environ_cb(maybe_the_allocation,
			obj, t, allocsite, &path->to_here, &arg);
		// 'ret' tells us whether or not to keep walking environment; non-zero means stop
		if (ret) return ret;
		// if we got 0, we still don't want to "continue" per se; we want to cut off
		// the subtree
		return -1;
	}
	// 2. Is this a thing that might contain references?
	// We really want our interpreter to help us here.
	// Even a simple scalar might be a reference, so we really need help.
	if (!/*state->interp->may_contain(obj, t, cont)*/ 1) return -1;

	return 0; // keep going with the depth-first thing
}

// instantiate inline
extern inline _Bool 
__liballocs_find_matching_subobject(unsigned target_offset_within_uniqtype,
	struct uniqtype *cur_obj_uniqtype, struct uniqtype *test_uniqtype, 
	struct uniqtype **last_attempted_uniqtype, unsigned *last_uniqtype_offset,
		unsigned *p_cumulative_offset_searched,
		struct uniqtype **p_cur_containing_uniqtype,
		struct uniqtype_rel_info **p_cur_contained_pos);
