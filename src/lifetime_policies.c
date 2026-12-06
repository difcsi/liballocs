#define _GNU_SOURCE
#include <stdio.h>   /* FILE, used via liballocs_private.h */
#include "liballocs_private.h"

#ifndef LIFETIME_POLICIES
#error "This file can only be compiled if LIFETIME_POLICIES is set"
#endif

enum lifetime_policy_type
{
	LIFETIME_POLICY_MANUAL,
	LIFETIME_POLICY_GC
};

struct lifetime_policy
{
	enum lifetime_policy_type type;
	// This could be extended in the future to allow other types of policies
	union {
		struct {
			__gc_callback_t addref;
			__gc_callback_t delref;
		} gc;
		struct {} manual; // Placeholder
	} policy;
};

static unsigned __last_free_lifetime_policy_id = 1;
static struct lifetime_policy __lifetime_policies[LIFETIME_POLICIES];

int __liballocs_register_gc_policy(__gc_callback_t addref, __gc_callback_t delref)
{
	/* Clients register from any thread: take the id atomically. */
	unsigned id = __atomic_fetch_add(&__last_free_lifetime_policy_id, 1, __ATOMIC_RELAXED);
	if (id >= LIFETIME_POLICIES) return -1;

	__lifetime_policies[id] = (struct lifetime_policy)
	{
		.type = LIFETIME_POLICY_GC,
		.policy = {
			.gc = {
				.addref = addref,
				.delref = delref
			}
		}
	};

	return (int) id;
}

/* The leaf allocator for obj, as __liballocs_leaf_allocator_for, except that a
 * miss is not final. The object may live in a lazily-indexed region (e.g.
 * Alaska's heap, which is only claimed as a bigalloc on first query); trigger
 * the same lazy claim __liballocs_get_alloc_info does, then retry. Everything
 * here that asks about an object goes through this: any of them can be the
 * first to touch a freshly-allocated handle's page, and without the claim it is
 * a silent no-op -- a policy that is not attached, a copy whose pointers are not
 * counted, a free that is not noticed. */
static inline struct allocator *leaf_allocator_claiming(const void *obj,
		struct big_allocation **out_bigalloc)
{
	struct allocator *a = __liballocs_leaf_allocator_for(obj, out_bigalloc);
	if (!a && __liballocs_notify_unindexed_address(obj))
		a = __liballocs_leaf_allocator_for(obj, out_bigalloc);
	return a;
}

static inline INSERT_TYPE *get_lifetime_insert_info(const void *obj,
		const void **out_allocstart, void (**out_free_fn)(struct allocated_chunk *),
		struct allocator **out_allocator)
{
	if ((char *) obj < MINIMUM_USER_ADDRESS || (char *) obj > MAXIMUM_USER_ADDRESS)
		return NULL;

	struct big_allocation *maybe_the_allocation;
	struct allocator *a = leaf_allocator_claiming(obj, &maybe_the_allocation);
	if (!a || !ALLOCATOR_HANDLE_LIFETIME_INSERT(a)) return NULL;

	void *allocstart;
	struct liballocs_err *err = a->get_info((void *) obj, maybe_the_allocation,
		NULL, &allocstart, NULL, NULL);
	if (err) return NULL;
	if (out_allocstart) *out_allocstart = allocstart;
	if (out_free_fn) *out_free_fn = a->free;
	if (out_allocator) *out_allocator = a;


	return lifetime_insert_for_chunk(allocstart, a->get_size);
}

void __liballocs_attach_lifetime_policy(int policy_id, const void *obj)
{
	assert(policy_id >= 0);

	INSERT_TYPE *lti = get_lifetime_insert_info(obj, NULL, NULL, NULL);
	if (lti) lifetime_policies_set(lti, LIFETIME_POLICY_FLAG(policy_id));
}

void __liballocs_detach_lifetime_policy(int policy_id, const void *obj)
{
	assert(policy_id >= 0);

	const void *allocstart;
	void (*free_fn)(struct allocated_chunk *);
	struct allocator *a;
	INSERT_TYPE *lti = get_lifetime_insert_info(obj, &allocstart, &free_fn, &a);
	if (lti)
	{
		unsigned flag = LIFETIME_POLICY_FLAG(policy_id);
		unsigned before = lifetime_policies_clear(lti, flag);
		/* Exactly one detach empties the mask. An Alaska object is freed only by
		 * the detach that took its last policy: one that held nothing must not
		 * free what another thread's detach is freeing. */
		if (a == &__alaska_heap_allocator ? before == flag : !(before & ~flag))
			free_fn((struct allocated_chunk *) allocstart);
	}
}

void __notify_ptr_write(const void **dest, const void *val)
{
	// Called for *dest = val;
	// Override version in liballocs.c
	const void *old_val = *dest;
	const void *old_allocstart;
	INSERT_TYPE *old_lti = get_lifetime_insert_info(old_val, &old_allocstart, NULL, NULL);
	if (old_lti && HAS_LIFETIME_POLICIES_ATTACHED(old_lti->with_type.lifetime_policies))
	{
		// Must be saved on stack to prevent use after free of old_lti
		INSERT_TYPE policies_attached = *old_lti;
		for (unsigned i = 1; i < LIFETIME_POLICIES; ++i)
		{
			if (policies_attached.with_type.lifetime_policies & LIFETIME_POLICY_FLAG(i))
			{
				switch (__lifetime_policies[i].type)
				{
					case LIFETIME_POLICY_GC:
						// old_allocstart destination cannot have been freed if we are here
						__lifetime_policies[i].policy.gc.delref(old_allocstart, dest);
						break;

					default:
						abort(); // Unknown policy type
						break;
				}
				
			}
		}
	}

	const void *new_allocstart;
	INSERT_TYPE *new_lti = get_lifetime_insert_info(val, &new_allocstart, NULL, NULL);
	if (new_lti && HAS_LIFETIME_POLICIES_ATTACHED(new_lti->with_type.lifetime_policies))
	{
		for (unsigned i = 1; i < LIFETIME_POLICIES; ++i)
		{
			if (new_lti->with_type.lifetime_policies & LIFETIME_POLICY_FLAG(i))
			{
				switch(__lifetime_policies[i].type)
				{
					case LIFETIME_POLICY_GC:
						__lifetime_policies[i].policy.gc.addref(new_allocstart, dest);
						break;
					default:
						abort(); // Unknown policy type
				}
			}
		}
	}
}

static _Bool need_copy_notification(struct uniqtype *type)
{
	switch (UNIQTYPE_KIND(type))
	{
		case ADDRESS:
			return 1;
		case ARRAY:
			return need_copy_notification(UNIQTYPE_ARRAY_ELEMENT_TYPE(type));
		case COMPOSITE:
			for (int i = 0; i < UNIQTYPE_COMPOSITE_MEMBER_COUNT(type); ++i)
			{
				if (need_copy_notification(type->related[i].un.t.ptr)) return 1;
			}
			return 0;
		default:
			return 0;
	}
}

// Return the size of processed data
static unsigned long notify_copy_for_type(void *dest, const void *src, unsigned long size, struct uniqtype *type)
{
	if (!need_copy_notification(type)) return UNIQTYPE_SIZE_IN_BYTES(type);
	switch (UNIQTYPE_KIND(type))
	{
		case ADDRESS:
			if (size < sizeof(void *)) return size;
			if (src) __notify_ptr_write((const void **)dest, *(const void **)src);
			else __notify_ptr_write((const void **)dest, NULL);
			return sizeof(void *);
		case ARRAY:
		{
			struct uniqtype *elemtyp = UNIQTYPE_ARRAY_ELEMENT_TYPE(type);
			unsigned long elemsize = UNIQTYPE_SIZE_IN_BYTES(elemtyp);
			unsigned nelems = UNIQTYPE_ARRAY_LENGTH(type);
			unsigned long remainsize = size;
			while (remainsize && nelems)
			{
				unsigned long cursize = remainsize > elemsize ? elemsize : remainsize;
				notify_copy_for_type(dest, src, cursize, elemtyp);
				dest += cursize;
				if(src) src += cursize;
				remainsize -= cursize;
				--nelems;
			}
			return size - remainsize;
		}
		case COMPOSITE:
		{
			unsigned nmemb = UNIQTYPE_COMPOSITE_MEMBER_COUNT(type);
			for (int i = 0; i < nmemb; ++i)
			{
				struct uniqtype *membtyp = type->related[i].un.memb.ptr;
				unsigned long memboffset = type->related[i].un.memb.off;
				unsigned long membsize = UNIQTYPE_SIZE_IN_BYTES(membtyp);

				unsigned long maxmembsize = size - memboffset;
				if (maxmembsize < membsize) membsize = maxmembsize;

				notify_copy_for_type(dest + memboffset,
					src ? src + memboffset : NULL, membsize, membtyp);
			}
			return UNIQTYPE_SIZE_IN_BYTES(type) < size ?
				UNIQTYPE_SIZE_IN_BYTES(type) : size;
		}
		default:
			abort();
	}
}

// Similar to __liballocs_get_alloc_type but should not generate any errors
static struct uniqtype *try_get_alloc_type(void *obj)
{
	struct big_allocation *maybe_the_allocation;
	struct allocator *a = leaf_allocator_claiming(obj, &maybe_the_allocation);
	if (!a) return NULL;

	// HACK: We want to avoid generating unrecognized heap alloc site errors
	// FIXME: We are still counting aborted queries...
	unsigned unrecognized_heap_alloc_site_count =
		__liballocs_unrecognised_heap_alloc_sites.count;

	struct uniqtype *type;
	struct liballocs_err *err = a->get_info((void *) obj, maybe_the_allocation,
		&type, NULL, NULL, NULL);

	__liballocs_unrecognised_heap_alloc_sites.count = unrecognized_heap_alloc_site_count;
	if (err) return NULL;

	return type;
}

void __notify_copy(void *dest, const void *src, unsigned long n)
{
	// override liballocs.c's version & also wrapped by libcrunch
	if (!__liballocs_is_initialized) return; // Do nothing until initialized
	// Is it too expansive ?? Do we really need to loop ?
	while (n >= sizeof(void *))
	{
		struct uniqtype *typ = try_get_alloc_type(dest);
		if (!typ)
		{
			debug_printf(1, "No type information for copied memory at %p\n", dest);
			return;
		}
		unsigned long handled = notify_copy_for_type(dest, src, n, typ);
		dest += handled;
		src += handled;
		n -= handled;
	}
}

void __notify_free(void *dest)
{
	if (!__liballocs_is_initialized) return; // Do nothing until initialized

	/* Resolve the type AND the real allocated extent in one query. Heap allocations
	 * are typed as unbounded arrays (UNIQTYPE_SIZE_IN_BYTES == (unsigned)-1), so we
	 * must bound the walk by the chunk's caller-usable size (get_info's out_size);
	 * otherwise notify_copy_for_type walks ~4GB of arbitrary heap. */
	struct big_allocation *maybe_the_allocation;
	struct allocator *a = leaf_allocator_claiming(dest, &maybe_the_allocation);
	if (!a) return;
	unsigned unrecognized_heap_alloc_site_count =
		__liballocs_unrecognised_heap_alloc_sites.count;
	struct uniqtype *typ = NULL;
	unsigned long objsz = 0;
	struct liballocs_err *err = a->get_info(dest, maybe_the_allocation,
		&typ, NULL, &objsz, NULL);
	__liballocs_unrecognised_heap_alloc_sites.count = unrecognized_heap_alloc_site_count;
	if (err || !typ) return;

	unsigned long walksz = UNIQTYPE_SIZE_IN_BYTES(typ);
	if (walksz > objsz) walksz = objsz; // clamp unbounded/oversized array types
	notify_copy_for_type(dest, NULL, walksz, typ);
}

