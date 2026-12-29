#define _GNU_SOURCE

#include <string.h>
#include <unistd.h>
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <errno.h>
#include <pthread.h>
#include "liballocs.h"
#include "liballocs_private.h"
#include "allocsites.h"
#include "relf.h"
/* This alias needs to go before generic_malloc_index.h because of
 * the aliasing HACK in that file, which will #define __liballocs_free_arena_bitmap_and_info. */
void __liballocs_free_arena_bitmap_and_info(void *info)
__attribute__((alias("__free_arena_bitmap_and_info")));

#include "generic_malloc_index.h" /* FIXME: want to remove this */

/* These definitions need to go somewhere. But they are used mostly by our
 * hooks, not by the allocsites routines in the rest of this file. */
#ifndef NO_TLS
__thread void *__current_allocsite;
__thread void *__current_allocfn;
__thread size_t __current_allocsz;
__thread int __currently_freeing;
__thread int __currently_allocating;
#else
void *__current_allocsite;
void *__current_allocfn;
size_t __current_allocsz;
int __currently_freeing;
int __currently_allocating;
#endif
// ditto this!
#include "allocmeta.h"
__attribute__((visibility("hidden")))
void __free_arena_bitmap_and_info(void *info /* really struct arena_bitmap_info * */)
{
	struct arena_bitmap_info *the_info = info;
	if (the_info && the_info->bitmap) __private_free(the_info->bitmap);
	if (the_info) __private_free(the_info);
}

/* Each allocsite is logically assigned a contiguous
 * ID, defined as the sum of its index in the allocsite array
 * and its file's "base ID" (or start_id). The lookup
 * allocsites_vectors_by_base_id
 * is a "spine" for these per-DSO arrays, sorted by "start_id". */
struct allocsites_vectors_by_base_id_entry
allocsites_vectors_by_base_id[ALLOCSITES_INDEX_SIZE];

/* Positions in the id array are issued sequentially */
allocsite_id_t allocsites_id_entry_slot_next_free  __attribute__((visibility("hidden")));

/* We maintain a linear spine of allocation site lists, so that
 * every allocation site has a smallish integer index that is issued
 * sequentially. A file's slot is never given to another file, because
 * chunks may still have its IDs, but the file gets it back if it is
 * loaded again. It is the same file if its build ID and table are the
 * same; without a build ID we can't tell. */
static struct allocsites_vectors_by_base_id_entry *get_slot(struct allocs_file_metadata *file,
	struct allocsite_entry *first_entry, unsigned count)
{
	static pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER;
	static _Bool warned;
	static const char zero_build_id[sizeof file->m.build_id];
	_Bool have_build_id = (0 != memcmp(zero_build_id, file->m.build_id, sizeof zero_build_id));
	struct allocsites_vectors_by_base_id_entry *slot = NULL;
	unsigned start_id = 0;
	pthread_mutex_lock(&mutex);
	unsigned nslots = allocsites_id_entry_slot_next_free;
	for (unsigned i = 0; i < nslots; ++i)
	{
		struct allocsites_vectors_by_base_id_entry *e = &allocsites_vectors_by_base_id[i];
		if (have_build_id && e->ptr == first_entry && e->count == count
			&& 0 == memcmp(e->build_id, file->m.build_id, sizeof e->build_id)
			&& __atomic_load_n(&e->file_base_addr, __ATOMIC_ACQUIRE) == ALLOCSITES_NOT_LOADED)
		{
			slot = e;
			__atomic_store_n(&slot->file_base_addr, file->m.l->l_addr, __ATOMIC_RELEASE);
			break;
		}
		start_id = e->start_id + e->count;
	}
	if (!slot && nslots < ALLOCSITES_INDEX_SIZE && count <= ALLOCSITES_MAX_IDS - start_id)
	{
		slot = &allocsites_vectors_by_base_id[nslots];
		*slot = (struct allocsites_vectors_by_base_id_entry) {
			.start_id = start_id,
			.count = count,
			.file_base_addr = file->m.l->l_addr,
			.ptr = first_entry
		};
		memcpy(slot->build_id, file->m.build_id, sizeof slot->build_id);
		__atomic_store_n(&allocsites_id_entry_slot_next_free, nslots + 1, __ATOMIC_RELEASE);
	}
	pthread_mutex_unlock(&mutex);
	if (!slot && !__atomic_exchange_n(&warned, 1, __ATOMIC_RELAXED))
	{
		debug_printf(0, "Out of allocation site IDs: `%s' has %u sites, but %u of %u files and %u of %u IDs "
			"are taken; its sites, and maybe later files', can't be looked up by ID\n",
			file->m.filename, count, nslots, ALLOCSITES_INDEX_SIZE, start_id, ALLOCSITES_MAX_IDS);
	}
	return slot;
}

void init_allocsites_info(struct allocs_file_metadata *file)
{
	if (!file->meta_obj_handle) return;
	ElfW(Sym) *found = gnu_hash_lookup(
			get_gnu_hash(file->meta_obj_handle),
			get_dynsym(file->meta_obj_handle),
			get_dynstr(file->meta_obj_handle),
			"allocsites");
	if (found)
	{
		struct allocsite_entry *first_entry = sym_to_addr(found);
		unsigned count = found->st_size / sizeof (struct allocsite_entry);
		if (count == 0) return;
		file->allocsites_info = get_slot(file, first_entry, count);
		file->allocsites = first_entry;
		__atomic_store_n(&file->nallocsites, count, __ATOMIC_RELEASE);
	}
}

void deinit_allocsites_info(struct allocs_file_metadata *file)
{
	struct allocsites_vectors_by_base_id_entry *slot = __atomic_exchange_n(
		&file->allocsites_info, NULL, __ATOMIC_ACQ_REL);
	if (slot) __atomic_store_n(&slot->file_base_addr, ALLOCSITES_NOT_LOADED, __ATOMIC_RELEASE);
}

static struct allocs_file_metadata *get_file(const void *allocsite)
{
	struct big_allocation *file_bigalloc = __lookup_bigalloc_from_root(allocsite,
		&__static_file_allocator, NULL);
	if (!file_bigalloc) return NULL;
	struct allocs_file_metadata *file = file_bigalloc->allocator_private;
	return file;
}

struct allocsite_entry *__liballocs_find_allocsite_entry_at(
	const void *allocsite)
{
	struct allocs_file_metadata *file = get_file(allocsite);
	if (!file) return NULL;
	uintptr_t allocsite_vaddr = (uintptr_t) allocsite - file->m.l->l_addr;
	unsigned nallocsites = __atomic_load_n(&file->nallocsites, __ATOMIC_ACQUIRE);
	if (nallocsites == 0) return NULL;
	/* Now we do a binary search inside the allocsites array. */
#define proj(p) ((p)->allocsite_vaddr)
	struct allocsite_entry *found
	= bsearch_leq_generic(struct allocsite_entry,
		/* target */ allocsite_vaddr,
		file->allocsites,
		/* n */ nallocsites,
		proj);
#undef proj
	if (found && found->allocsite_vaddr != allocsite_vaddr) return NULL;
	return found;
}

allocsite_id_t __liballocs_allocsite_id(const void *allocsite)
{
	struct allocs_file_metadata *file = get_file(allocsite);
	if (!file) return (allocsite_id_t) -1;
	struct allocsite_entry *found_entry
	 = __liballocs_find_allocsite_entry_at(allocsite);
	if (!found_entry) return (allocsite_id_t) -1;
	struct allocsites_vectors_by_base_id_entry *slot = __atomic_load_n(&file->allocsites_info,
		__ATOMIC_ACQUIRE);
	if (!slot) return (allocsite_id_t) -1;
	return slot->start_id + (found_entry - file->allocsites);
}

struct allocsite_entry *__liballocs_allocsite_entry_by_id(allocsite_id_t id,
	uintptr_t *out_file_base_addr)
{
	if (id == (allocsite_id_t) -1) return NULL; /* -1 means unknown; zero is a valid ID */
	unsigned nslots = __atomic_load_n(&allocsites_id_entry_slot_next_free, __ATOMIC_ACQUIRE);
	if (nslots == 0) return NULL;
#define proj(p) (p)->start_id
	struct allocsites_vectors_by_base_id_entry *found_id_entry
	 = bsearch_leq_generic(struct allocsites_vectors_by_base_id_entry,
		id,
		allocsites_vectors_by_base_id,
		nslots,
		proj);
#undef proj
	if (!found_id_entry) return NULL;
	assert(found_id_entry->start_id <= id);
	if (id - found_id_entry->start_id >= found_id_entry->count) return NULL;
	uintptr_t file_base_addr = __atomic_load_n(&found_id_entry->file_base_addr, __ATOMIC_ACQUIRE);
	if (file_base_addr == ALLOCSITES_NOT_LOADED) return NULL;
	if (out_file_base_addr) *out_file_base_addr = file_base_addr;
	return found_id_entry->ptr + (id - found_id_entry->start_id);
}
const void *__liballocs_allocsite_by_id(allocsite_id_t id)
{
	uintptr_t file_base_addr;
	struct allocsite_entry *entry = __liballocs_allocsite_entry_by_id(id, &file_base_addr);
	if (!entry) return NULL;
	return (void*)(file_base_addr + entry->allocsite_vaddr);
}
