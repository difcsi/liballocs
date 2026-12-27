#define _GNU_SOURCE
#include <assert.h>
#include <sys/types.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdlib.h>
#include <stdio.h>
#include <unistd.h>
#include <stdint.h>
#include <string.h>
#include <dlfcn.h>
#include <link.h>
#include <sys/time.h>
#include <sys/resource.h>
#include <sys/mman.h>
#include "relf.h"
#include "vas.h"
#include "raw-syscalls-defs.h"
#include "liballocs_private.h"
#include "pageindex.h"

static liballocs_err_t get_info(void * obj, struct big_allocation *b,
	struct uniqtype **out_type, void **out_base, 
	unsigned long *out_size, const void **out_site);
	
struct allocator __stack_allocator = {
	.name = "stack",
	.min_alignment = PAGE_SIZE, /* should be MIN_PAGE_SIZE */
	.is_cacheable = 0,
	.get_info = get_info
};

static _Bool trying_to_initialize;
static _Bool initialized;

rlim_t __stack_lim_cur __attribute__((visibility("protected")));
rlim_t __stack_lim_max __attribute__((visibility("protected")));

static struct big_allocation *initial_stack_bigalloc;

void (__attribute__((constructor(101))) __stack_allocator_init)(void)
{
	if (!initialized && !trying_to_initialize)
	{
		trying_to_initialize = 1;
		
		// grab the maximum stack size
		struct rlimit rlim;
		int rlret = getrlimit(RLIMIT_STACK, &rlim);
		if (rlret == 0)
		{
			__stack_lim_cur = rlim.rlim_cur;
			__stack_lim_max = rlim.rlim_max;
		} else abort();
		
		initialized = 1;
		trying_to_initialize = 0;
		
		/* NOTE: we don't add any mappings initially; we rely on the mmap allocator 
		 * to tell us about them. Similarly for new mappings, we rely on the 
		 * mmap trap logic to identify them, by their MAP_GROWSDOWN flag. */
	}
}

void __stack_allocator_notify_init_stack_region(void *begin, void *end)
{
	initial_stack_bigalloc = __liballocs_new_bigalloc(
		begin,
		(char*) end - (char*) begin,
		NULL /* allocator_private */,  /* TODO: thread a list of *all* stacks through here */
		NULL /* allocator_private_free */,
		NULL, /* Will fill in auxv bigalloc */
		&__stack_allocator
	);
	if (!initial_stack_bigalloc) abort();
	if (!BIDX(initial_stack_bigalloc->parent) || BIDX(initial_stack_bigalloc->parent)->allocated_by
				!= &__auxv_allocator) abort();
	
	/* FIXME: is this necessarily right? a GROWSDOWN mapping might actually 
	 * be managed some other way. */
	initial_stack_bigalloc->suballocator = &__stackframe_allocator;
}

/* Thread stacks. Each has an entry from just before the clone until the thread
 * exits. Its allocator_private is the thread's tid, once the thread has started. */
#define NOT_STARTED ((void*) -1)
static unsigned nthread_stacks;
/* Not our tid if we have no entry, or if we share the TLS of a thread that does. */
static __thread int tid_with_stack __attribute__((tls_model("initial-exec")));

static void thread_stack_deleted(void *owner)
{
	--nthread_stacks;
}
static _Bool is_thread_stack(struct big_allocation *b)
{
	return b->allocated_by == &__stack_allocator
		&& b->allocator_private_free == thread_stack_deleted;
}
static void delete_thread_stack(struct big_allocation *b)
{
	__liballocs_uncache_all(b->begin, (char*) b->end - (char*) b->begin);
	__liballocs_delete_bigalloc_at(b->begin, &__stack_allocator);
}

static _Bool overlaps(struct big_allocation *b, const void *begin, const void *end)
{
	return (char*) b->begin < (char*) end && (char*) b->end > (char*) begin;
}

void __stack_allocator_delete_thread_stacks_under(struct big_allocation *b,
	const void *begin, const void *end)
{
	if (!nthread_stacks) return;
	for (struct big_allocation *child = BIDX(b->first_child), *next; child; child = next)
	{
		next = BIDX(child->next_sib);
		if (!overlaps(child, begin, end)) continue;
		if (is_thread_stack(child)) delete_thread_stack(child);
		else __stack_allocator_delete_thread_stacks_under(child, begin, end);
	}
}

/* Returns why we can't add the entry, or null if we did. A plain clone() doesn't
 * say where the stack begins. */
static const char *add_thread_stack(void *begin, void *top)
{
	if (!begin)
	{
		struct big_allocation *mapping = __lookup_bigalloc_from_root((char*) top - 1,
			&__mmap_allocator, NULL);
		struct mapping_entry *ent = (mapping && mapping->allocator_private) ?
			__mmap_allocator_find_entry((char*) top - 1, mapping->allocator_private) : NULL;
		if (!ent || !(ent->flags & MAP_STACK)) return "clone() didn't say where it begins";
		begin = ent->begin;
	}
	begin = ROUND_UP_PTR(begin, PAGE_SIZE);
	if ((char*) begin >= (char*) top) return "it is too small";
	/* A stack in use has frames above anything carved out of it. */
	struct big_allocation *outer = __lookup_bigalloc_from_root(begin, &__stack_allocator, NULL);
	if (outer && (char*) outer->end > (char*) top) return "it is inside another stack";
	struct big_allocation *toplevel = __lookup_bigalloc_top_level(begin);
	if (!toplevel) return "its memory is unknown";
	/* Any still here belonged to a thread whose exit we missed. */
	__stack_allocator_delete_thread_stacks_under(toplevel, begin, top);
	struct big_allocation *parent = __lookup_deepest_bigalloc(begin);
	if (!parent || (char*) parent->end < (char*) top) return "it spans several allocations";
	for (struct big_allocation *child = BIDX(parent->first_child); child; child = BIDX(child->next_sib))
	{
		if (overlaps(child, begin, top)) return "it contains other allocations";
	}
	struct big_allocation *b = __liballocs_new_bigalloc(begin, (char*) top - (char*) begin,
		NOT_STARTED, thread_stack_deleted, parent, &__stack_allocator);
	if (!b) abort();
	b->suballocator = &__stackframe_allocator;
	++nthread_stacks;
	__liballocs_uncache_all(begin, (char*) top - (char*) begin);
	return NULL;
}

void __stack_allocator_notify_clone(void *begin, void *top)
{
	static _Bool warned;
	__liballocs_lock();
	const char *problem = add_thread_stack(begin, top);
	if (problem && !warned)
	{
		warned = 1;
		debug_printf(0, "Warning: thread stack ending at %p is not indexed (%s), "
			"so its locals have no types\n", top, problem);
	}
	__liballocs_unlock();
}

/* The thread stack at addr, if it is owner's. The lock is held. */
static struct big_allocation *thread_stack_of(void *owner, void *addr)
{
	struct big_allocation *b = __lookup_bigalloc_from_root(addr, &__stack_allocator, NULL);
	return (b && is_thread_stack(b) && b->allocator_private == owner) ? b : NULL;
}

void __stack_allocator_notify_clone_failed(void *in_stack)
{
	__liballocs_lock();
	struct big_allocation *b = thread_stack_of(NOT_STARTED, in_stack);
	if (b) delete_thread_stack(b);
	__liballocs_unlock();
}

void __stack_allocator_notify_thread_start(void)
{
	__liballocs_lock();
	struct big_allocation *b = thread_stack_of(NOT_STARTED, __builtin_frame_address(0));
	if (b)
	{
		tid_with_stack = raw_gettid();
		b->allocator_private = (void*) (uintptr_t) tid_with_stack;
	}
	__liballocs_unlock();
}

void __stack_allocator_notify_thread_exit(void)
{
	if (!tid_with_stack || tid_with_stack != raw_gettid()) return;
	__liballocs_lock();
	struct big_allocation *b = thread_stack_of((void*) (uintptr_t) tid_with_stack,
		__builtin_frame_address(0));
	if (b) delete_thread_stack(b);
	__liballocs_unlock();
}

/* Only the forking thread exists in the child. If another thread had the lock,
 * nobody will release it. */
void __stack_allocator_notify_fork_child(void)
{
	tid_with_stack = 0;
	if (!nthread_stacks || !__liballocs_trylock()) return;
	void *sp = __builtin_frame_address(0);
	unsigned nleft = nthread_stacks;
	for (struct big_allocation *b = &big_allocations[1];
			nleft && b < &big_allocations[NBIGALLOCS]; ++b)
	{
		if (!BIGALLOC_IN_USE(b) || !is_thread_stack(b)) continue;
		--nleft;
		if (overlaps(b, sp, (char*) sp + 1))
		{
			tid_with_stack = raw_gettid();
			b->allocator_private = (void*) (uintptr_t) tid_with_stack;
		}
		else delete_thread_stack(b);
	}
	__liballocs_unlock();
}

static liballocs_err_t get_info(void *obj, struct big_allocation *b,
	struct uniqtype **out_type, void **out_base, 
	unsigned long *out_size, const void** out_site)
{
	return &__liballocs_err_unrecognised_alloc_site;
}

static size_t guess_sane_max_stack_size(void)
{
	if (__stack_lim_cur == -1 && __stack_lim_max == -1)
	{
		/* No limit set at all. 16MB? */
		return 16 * 1024 * 1024;
	}
	else if (__stack_lim_cur == -1)
	{
		// use max
		return __stack_lim_max;
	} else return __stack_lim_cur;
}

static size_t guess_sane_max_stack_delta(void)
{
	if (__stack_lim_cur == -1 && __stack_lim_max == -1)
	{
		/* No limit set at all. 256kB? */
		return 256 * 1024;
	}
	// else a sensible delta is the max size
	else return guess_sane_max_stack_size();
}

_Bool __stack_allocator_notify_unindexed_address(const void *ptr)
{
	/* Do we claim it? */
	for (struct big_allocation *b = initial_stack_bigalloc;
				b;
				b = (struct big_allocation *) b->allocator_private)
	{
		/* Is the address within a sensible distance of the highest addr of this stack,
		 * with no intervening mapping between it and 
		 * HMM. It's possible that __stack_lim_cur is not set, or is -1. */
		ptrdiff_t diff_from_lowest_stack_addr = (char*) b->begin - (char*) ptr;
		ptrdiff_t diff_from_highest_stack_addr = (char*) b->end - (char*) ptr;
		
		if (	(
				(diff_from_lowest_stack_addr > 0 && 
				 diff_from_lowest_stack_addr < guess_sane_max_stack_delta())
			||  (diff_from_highest_stack_addr > 0 && 
				 diff_from_highest_stack_addr < guess_sane_max_stack_size())
				)
			&& __pages_unused(
					ROUND_UP_PTR(ptr, PAGE_SIZE),
					b->begin
				)
		)
		{
			/* Okay, claim it. CHECK if our parent is the auxv (initial stack)
			 * allocation. If so, then before we pre-extend ourselves, pre-extend
			 * the auxv bigalloc and its mmap parent. FIXME: should be a bigalloc
			 * utility call for this. */
			__liballocs_pre_extend_bigalloc_recursive(b, ROUND_DOWN_PTR(ptr, PAGE_SIZE));
			// FIXME: this might mess with alloca bitmaps
			debug_printf(0, "Warning: unsafe extension of stack bigalloc\n");
			return 1;
		}
	}
	return 0;
}
