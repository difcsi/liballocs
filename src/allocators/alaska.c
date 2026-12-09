/*
 * Alaska backing-heap allocator.
 *
 * Lets liballocs answer metadata queries (base / size / type) for objects that
 * live in Alaska's handle-based heap. liballocs stays *handle-agnostic*: this
 * allocator only ever sees raw backing pointers (the kind stackscan's
 * translate-then-index already hands to liballocs). It owns the one contiguous
 * region Alaska mmaps for its sized heap and resolves:
 *
 *   - base/size from Alaska's page table (alaska_object_base / alaska_object_size),
 *   - type   from the recorded allocsite of the object via the normal liballocs
 *            allocsite -> uniqtype machinery (__liballocs_find_allocsite_entry_at).
 *
 * The Alaska helpers are weak-imported so liballocs still links/runs when no
 * Alaska runtime is present (queries then simply never route here).
 *
 * Registration is lazy: liballocs deliberately leaves Alaska's heap mmap
 * un-indexed, so the first query for a backing address misses and reaches
 * __alaska_allocator_notify_unindexed_address (below), which claims the
 * containing Alaska page as a bigalloc owned by this allocator. Doing this from
 * liballocs' own query path -- not Alaska's runtime -- avoids the re-entrancy the
 * mmap allocator guards against.
 */

#define _GNU_SOURCE
#include <stdio.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include <pthread.h>
#include <dlfcn.h>
#include "liballocs_private.h"
#include "relf.h"   /* fake_dlsym: lock-free symbol lookup (see alaska_resolve_syms) */

/* Alaska runtime exports (rt/liballocs_export.cpp, rt/halloc.cpp). Weak: absent
 * when no Alaska runtime is loaded. */
extern void          *alaska_object_base(void *backing) __attribute__((weak));
extern unsigned long  alaska_object_size(void *backing)  __attribute__((weak));
extern int            alaska_heap_page_extent(void *backing, void **out_base,
                          unsigned long *out_size) __attribute__((weak));
extern void          *alaska_translate(void *ptr) __attribute__((weak));
extern void           alaska_hfree_now(void *ptr) __attribute__((weak));
extern void          *alaska_heap_start(void) __attribute__((weak));
extern unsigned long  alaska_heap_size(void)  __attribute__((weak));
extern void			 *alaska_handle_for(void *ptr) __attribute__((weak));
extern unsigned long  alaska_liballocs_insert_reserve(void) __attribute__((weak));
/* Newer Alaska: its real free, for liballocs to call once no policy holds an
 * object, and the program's free, which our hfree hands on to. */
extern int            alaska_liballocs_free(void *backing_base, unsigned long how) __attribute__((weak));
extern void           alaska_program_free(void *ptr) __attribute__((weak));
/* Is the calling thread the one that has stopped (or is stopping) the world for a
 * barrier? Lock-free and async-signal-safe. */
extern int            alaska_world_stopped_by_me(void) __attribute__((weak));
/* liballocs is LD_PRELOADed, so it is relocated at process start -- BEFORE libalaska
 * is dlopened (as a DT_NEEDED of the first Alaska-transformed .so). Its weak
 * undefined references to the alaska_* symbols above therefore bind to 0 at load and
 * are never fixed up once libalaska later enters the (global) namespace: every
 * `&alaska_object_base` etc. stays NULL and the whole allocator silently disables
 * itself (queries for Alaska backing pointers all abort as "unknown storage"). Fix:
 * resolve the symbols lazily through dlsym(RTLD_DEFAULT) on first use -- by the time
 * any backing pointer is queried, libalaska is loaded and in the global scope. If a
 * weak ref *did* resolve at load (e.g. a non-preload/static link), use it directly. */
static void          *(*pf_alaska_object_base)(void *);
static unsigned long  (*pf_alaska_object_size)(void *);
static int            (*pf_alaska_heap_page_extent)(void *, void **, unsigned long *);
static void          *(*pf_alaska_heap_start)(void);
static unsigned long  (*pf_alaska_heap_size)(void);
static void          *(*pf_alaska_translate)(void *);
static void           (*pf_alaska_hfree_now)(void *);
static void           *(*pf_alaska_handle_for)(void *);
static unsigned long  (*pf_alaska_liballocs_insert_reserve)(void);
static int            (*pf_alaska_liballocs_free)(void *, unsigned long);
static void           (*pf_alaska_program_free)(void *);
static int            (*pf_alaska_world_stopped_by_me)(void);
/* alaska::is_initialized() -- reads a plain volatile bool, so it is safe to call at
 * any moment (even while libalaska is still loading). Called from HERE (the preload)
 * through a fake_dlsym-resolved pointer -- a direct call, NOT libalaska's lazy PLT --
 * so it can't crash mid-load the way a cross-DSO PLT call inside libalaska would.
 * C++ mangled name of `bool alaska::is_initialized(void)`. */
static _Bool          (*pf_alaska_is_initialized)(void);
static _Bool alaska_syms_resolved;

/* Resolve a symbol in the global scope WITHOUT taking the dynamic-linker lock.
 * dlsym() would: liballocs indexes objects as they are loaded, so a metadata query
 * (which reaches this allocator) can fire while ld.so already holds its load lock --
 * re-entering it via dlsym deadlocks/crashes. librunt's fake_dlsym walks the link
 * map directly (and understands ifuncs); it returns (void*)-1 when not found. */
static void *alaska_lockfree_sym(const char *name)
{
	void *s = fake_dlsym(RTLD_DEFAULT, (char *) name);
	return (s == (void *) -1) ? NULL : s;
}

/* Files mapped so far: loading an object maps its file. A search that found no
 * libalaska is not repeated until another file is mapped. Plus one (0: never)
 * is the count at the last such search. */
static unsigned long alaska_files_mapped;
static unsigned long alaska_searched_at_plus1;

void __alaska_allocator_notify_file_mapped(void)
{
	__atomic_add_fetch(&alaska_files_mapped, 1, __ATOMIC_RELEASE);
}

static void alaska_resolve_syms(void)
{
	if (__atomic_load_n(&alaska_syms_resolved, __ATOMIC_ACQUIRE)) return;
	/* fake_dlsym reads every object on the link map, so search only while ld.so
	 * says it is consistent: a dlclose unmaps an object before unlisting it, and
	 * a dlopen lists one before relocating it. Mid-load, libalaska's code has not
	 * run yet, so there is nothing to find. */
	if (find_r_debug()->r_state != RT_CONSISTENT) return;
	/* Mappings are seen only once systrap is up; before, always search. */
	_Bool counting = __liballocs_systrap_is_initialized;
	unsigned long mapped = __atomic_load_n(&alaska_files_mapped, __ATOMIC_ACQUIRE);
	if (counting && __atomic_load_n(&alaska_searched_at_plus1, __ATOMIC_RELAXED) == mapped + 1)
		return;
	if (!pf_alaska_object_base)      pf_alaska_object_base      = &alaska_object_base      ? alaska_object_base      : alaska_lockfree_sym("alaska_object_base");
	if (!pf_alaska_object_size)      pf_alaska_object_size      = &alaska_object_size      ? alaska_object_size      : alaska_lockfree_sym("alaska_object_size");
	if (!pf_alaska_heap_page_extent) pf_alaska_heap_page_extent = &alaska_heap_page_extent ? alaska_heap_page_extent : alaska_lockfree_sym("alaska_heap_page_extent");
	if (!pf_alaska_heap_start)       pf_alaska_heap_start       = &alaska_heap_start       ? alaska_heap_start       : alaska_lockfree_sym("alaska_heap_start");
	if (!pf_alaska_heap_size)        pf_alaska_heap_size        = &alaska_heap_size        ? alaska_heap_size        : alaska_lockfree_sym("alaska_heap_size");
	if (!pf_alaska_translate)        pf_alaska_translate        = &alaska_translate        ? alaska_translate        : alaska_lockfree_sym("alaska_translate");
	if (!pf_alaska_hfree_now)        pf_alaska_hfree_now        = &alaska_hfree_now         ? alaska_hfree_now         : alaska_lockfree_sym("alaska_hfree_now");
	if (!pf_alaska_handle_for)        pf_alaska_handle_for        = &alaska_handle_for         ? alaska_handle_for         : alaska_lockfree_sym("alaska_handle_for");
	if (!pf_alaska_liballocs_insert_reserve) pf_alaska_liballocs_insert_reserve = &alaska_liballocs_insert_reserve ? alaska_liballocs_insert_reserve : alaska_lockfree_sym("alaska_liballocs_insert_reserve");
	if (!pf_alaska_liballocs_free)   pf_alaska_liballocs_free   = &alaska_liballocs_free   ? alaska_liballocs_free   : alaska_lockfree_sym("alaska_liballocs_free");
	if (!pf_alaska_program_free)     pf_alaska_program_free     = &alaska_program_free     ? alaska_program_free     : alaska_lockfree_sym("alaska_program_free");
	if (!pf_alaska_world_stopped_by_me) pf_alaska_world_stopped_by_me = &alaska_world_stopped_by_me ? alaska_world_stopped_by_me : alaska_lockfree_sym("alaska_world_stopped_by_me");
	if (!pf_alaska_is_initialized)   pf_alaska_is_initialized   = alaska_lockfree_sym("_ZN6alaska14is_initializedEv"); // HACK
	/* Latch only once the symbols the query path needs are in hand. */
	if (pf_alaska_object_base && pf_alaska_object_size && pf_alaska_heap_page_extent
			&& pf_alaska_is_initialized)
		__atomic_store_n(&alaska_syms_resolved, 1, __ATOMIC_RELEASE);
	else if (counting) __atomic_store_n(&alaska_searched_at_plus1, mapped + 1, __ATOMIC_RELAXED);
}

/* Identify the Alaska runtime by its exported-symbol contract rather than its SO
 * name. Cache libalaska's link_map (the object defining the Alaska exports) and
 * test a PC by object identity. Robust to renaming/relocation; inert until the
 * runtime is mapped (its dynsym enters the link map the moment it is). Used by the
 * mmap allocator to skip indexing mappings the runtime makes for its own use. */
static struct link_map *alaska_runtime_lm;   /* NULL until identified */

/* Has this thread stopped the world (Alaska's barrier)? Then a stopped thread may
 * hold any of our locks, so we must take none. Lock-free; only once Alaska's
 * symbols are resolved (its notifications do that before any barrier). */
_Bool __alaska_world_stopped_here(void)
{
	if (!__atomic_load_n(&alaska_syms_resolved, __ATOMIC_ACQUIRE)) return 0;
	return pf_alaska_world_stopped_by_me && pf_alaska_world_stopped_by_me();
}

_Bool __alaska_is_runtime_caller(const void *caller)
{
	if (!caller) return 0;
	if (!alaska_runtime_lm)
	{
		alaska_resolve_syms();
		/* Any resolved Alaska export anchors us inside libalaska's mapping. */
		void *anchor = (void *) pf_alaska_heap_start;
		if (!anchor) anchor = (void *) pf_alaska_object_base;
		if (anchor)
		{
			struct link_map *lm = get_highest_loaded_object_below(anchor);
			/* Require a named shared object: in a (non-default) static link the
			 * anchor lands in the main exe (empty l_name); don't claim that whole
			 * mapping as "Alaska". Stays inert in that case, like the old check. */
			if (lm && lm->l_name && lm->l_name[0]) alaska_runtime_lm = lm;
		}
		if (!alaska_runtime_lm) return 0;   /* not resolvable yet */
	}
	return get_highest_loaded_object_below(caller) == alaska_runtime_lm;
}


#ifdef LIFETIME_POLICIES
/* An Alaska build with ALASKA_LIBALLOCS_INSERT_RESERVE >= sizeof(struct insert)
 * leaves room for our insert at each object's end; see alaska_insert_reserve. */
_Static_assert(sizeof(struct insert) == 8,
	"Alaska's ALASKA_LIBALLOCS_INSERT_RESERVE assumes an 8-byte struct insert");
#endif

/* Bytes Alaska reserves at the end of each object for our insert. Newer Alaska
 * says; older Alaska does not, and always reserves sizeof (struct insert).
 * Cached (plus one, so 0 means not yet) once libalaska has answered. */
static unsigned long alaska_insert_reserve_plus1;
static unsigned long alaska_insert_reserve(void)
{
	unsigned long r = __atomic_load_n(&alaska_insert_reserve_plus1, __ATOMIC_RELAXED);
	if (r) return r - 1;
	alaska_resolve_syms();
	if (pf_alaska_liballocs_insert_reserve) r = pf_alaska_liballocs_insert_reserve();
	else if (alaska_syms_resolved) r = sizeof (struct insert);
	else return sizeof (struct insert); /* libalaska not loaded yet: don't cache */
	/* Racing first users all store the same value. */
	__atomic_store_n(&alaska_insert_reserve_plus1, r + 1, __ATOMIC_RELAXED);
	return r;
}

_Bool __alaska_allocator_hosts_insert(void)
{
	return alaska_insert_reserve() >= sizeof (struct insert);
}

/* ------------------------------------------------------------------------- */
/* Per-object side table.                                                    */
/*                                                                           */
/* Alaska objects carry no liballocs trailer, so we keep per-object metadata  */
/* in a side table: the allocation site (caller PC, for typing) and the        */
/* caller's *requested* size (so get_info reports the exact size, not Alaska's */
/* rounded-up size class -- giving exact heap-array lengths, mirroring the     */
/* generic-malloc padding mechanism). Populated/cleared from the halloc/hfree  */
/* path (__liballocs_notify_alaska_*).                                         */
/*                                                                           */
/* The table is keyed by the object's identity, not by where it is. Alaska    */
/* moves objects: compaction slides them within a page, and hrealloc gives a  */
/* handle new backing. Each move keeps the handle and changes the backing     */
/* base, so a record keyed by base was lost at the first move (the object fell */
/* back to no type and the slot's size). Keyed by handle, it needs no telling. */
/* The handle is only a key here -- liballocs never dereferences it -- and an  */
/* object without one (a huge object, which never moves) is keyed by base.    */
/* Every entry point below still takes the backing base.                      */
/* ------------------------------------------------------------------------- */

#define ALASKA_SITE_TABLE_BITS 16
#define ALASKA_SITE_TABLE_SIZE (1u << ALASKA_SITE_TABLE_BITS)
#define ALASKA_SITE_TABLE_MASK (ALASKA_SITE_TABLE_SIZE - 1)

struct alaska_site_entry
{
	void *key;         /* alaska_object_key() of the object; NULL == empty slot */
	const void *site;  /* recorded allocation site (caller PC) */
	unsigned long size; /* caller-requested size in bytes (may be 0: halloc(0)) */
};

static struct alaska_site_entry alaska_site_table[ALASKA_SITE_TABLE_SIZE];
static pthread_mutex_t alaska_site_lock = PTHREAD_MUTEX_INITIALIZER;

/* A forgotten record leaves a tombstone, not an empty slot: an empty slot ends
 * every probe chain through it, and the records past it would be lost. Lookups
 * pass over tombstones; a new record takes the first one on its chain. Keys are
 * handles or 8-aligned bases, never 1. Too many tombstones make every chain long:
 * then the table is rebuilt without them. */
#define ALASKA_SITE_TOMBSTONE ((void *) 1)
static long alaska_site_tombstones;
static struct alaska_site_entry alaska_site_scratch[ALASKA_SITE_TABLE_SIZE];

static inline void *alaska_site_key(struct alaska_site_entry *e)
{ return __atomic_load_n(&e->key, __ATOMIC_RELAXED); }

/* The key of the object at backing base `base`: its handle when it has one
 * (the handle with offset 0, which is the same however far the object has
 * moved), else the base itself. Takes no lock, so it is safe wherever the
 * notifications are made, including the in-barrier reclaim. Must be asked while
 * the object is live: once its slot is freed there is no handle to find. */
static void *alaska_object_key(void *base)
{
	alaska_resolve_syms();
	void *handle = pf_alaska_handle_for ? pf_alaska_handle_for(base) : NULL;
	return handle ? handle : base;
}

static unsigned alaska_site_hash(void *key)
{
	/* Handles differ in their middle bits (the handle id), bases in the low
	 * ones within a page; mix both down. Fibonacci hashing keeps the
	 * linear-probe clusters short. */
	uintptr_t x = (uintptr_t) key;
	x ^= x >> 21;
	x *= 0x9E3779B97F4A7C15ull;
	return (unsigned) (x >> (64 - ALASKA_SITE_TABLE_BITS)) & ALASKA_SITE_TABLE_MASK;
}

/* Under alaska_site_lock. */
static void alaska_site_rebuild(void)
{
	memcpy(alaska_site_scratch, alaska_site_table, sizeof alaska_site_table);
	memset(alaska_site_table, 0, sizeof alaska_site_table);
	__atomic_store_n(&alaska_site_tombstones, 0, __ATOMIC_RELAXED);
	for (unsigned j = 0; j < ALASKA_SITE_TABLE_SIZE; ++j)
	{
		struct alaska_site_entry *s = &alaska_site_scratch[j];
		if (s->key == NULL || s->key == ALASKA_SITE_TOMBSTONE) continue;
		unsigned h = alaska_site_hash(s->key);
		for (unsigned i = 0; i < ALASKA_SITE_TABLE_SIZE; ++i)
		{
			struct alaska_site_entry *e = &alaska_site_table[(h + i) & ALASKA_SITE_TABLE_MASK];
			if (e->key == NULL) { *e = *s; break; }
		}
	}
}

void __alaska_allocator_record_object(void *base, const void *site, unsigned long size)
{
	if (!base) return;
	void *key = alaska_object_key(base);
	pthread_mutex_lock(&alaska_site_lock);
	if (__atomic_load_n(&alaska_site_tombstones, __ATOMIC_RELAXED) > ALASKA_SITE_TABLE_SIZE / 4)
		alaska_site_rebuild();
	unsigned h = alaska_site_hash(key);
	struct alaska_site_entry *slot = NULL;
	for (unsigned i = 0; i < ALASKA_SITE_TABLE_SIZE; ++i)
	{
		struct alaska_site_entry *e = &alaska_site_table[(h + i) & ALASKA_SITE_TABLE_MASK];
		void *k = alaska_site_key(e);
		if (k == key) { slot = e; break; }
		if (k == ALASKA_SITE_TOMBSTONE && !slot) slot = e;
		if (k == NULL) { if (!slot) slot = e; break; }
	}
	/* slot NULL: table full. Drop the record; get_info degrades to type=NULL
	 * and the (rounded-up) size class. */
	if (slot)
	{
		if (alaska_site_key(slot) == ALASKA_SITE_TOMBSTONE)
			__atomic_fetch_sub(&alaska_site_tombstones, 1, __ATOMIC_RELAXED);
		slot->site = site;
		slot->size = size;
		__atomic_store_n(&slot->key, key, __ATOMIC_RELEASE);
	}
	pthread_mutex_unlock(&alaska_site_lock);
}

static void alaska_site_forget_key(void *key)
{
	pthread_mutex_lock(&alaska_site_lock);
	unsigned h = alaska_site_hash(key);
	for (unsigned i = 0; i < ALASKA_SITE_TABLE_SIZE; ++i)
	{
		struct alaska_site_entry *e = &alaska_site_table[(h + i) & ALASKA_SITE_TABLE_MASK];
		void *k = alaska_site_key(e);
		if (k == NULL) break;       /* end of probe chain */
		if (k == key)
		{
			__atomic_store_n(&e->key, ALASKA_SITE_TOMBSTONE, __ATOMIC_RELAXED);
			__atomic_fetch_add(&alaska_site_tombstones, 1, __ATOMIC_RELAXED);
			break;
		}
	}
	pthread_mutex_unlock(&alaska_site_lock);
}

void __alaska_allocator_forget_object(void *base)
{
	if (base) alaska_site_forget_key(alaska_object_key(base));
}

/* The same with the world stopped (Alaska's barrier), where the lock may be
 * held by a stopped thread: lock-free. A stopped thread that was writing the
 * table was writing some other object's slot (this one's key is live, so no
 * record of it is being made). A rebuild stopped halfway may have copied the
 * slot already; the record then stays, unused, until the key is recorded again. */
static void alaska_site_forget_key_stopped(void *key)
{
	unsigned h = alaska_site_hash(key);
	for (unsigned i = 0; i < ALASKA_SITE_TABLE_SIZE; ++i)
	{
		struct alaska_site_entry *e = &alaska_site_table[(h + i) & ALASKA_SITE_TABLE_MASK];
		void *k = alaska_site_key(e);
		if (k == NULL) break;
		if (k == key)
		{
			if (__atomic_compare_exchange_n(&e->key, &k, ALASKA_SITE_TOMBSTONE, 0,
					__ATOMIC_RELAXED, __ATOMIC_RELAXED))
				__atomic_fetch_add(&alaska_site_tombstones, 1, __ATOMIC_RELAXED);
			break;
		}
	}
}

/* Look up the object at base; on hit fill *out_site/*out_size and return 1,
 * else return 0. */
static _Bool alaska_lookup_object(void *base, const void **out_site, unsigned long *out_size)
{
	_Bool found = 0;
	void *key = alaska_object_key(base);
	pthread_mutex_lock(&alaska_site_lock);
	unsigned h = alaska_site_hash(key);
	for (unsigned i = 0; i < ALASKA_SITE_TABLE_SIZE; ++i)
	{
		struct alaska_site_entry *e = &alaska_site_table[(h + i) & ALASKA_SITE_TABLE_MASK];
		void *k = alaska_site_key(e);
		if (k == NULL) break;
		if (k == key)
		{
			if (out_site) *out_site = e->site;
			if (out_size) *out_size = e->size;
			found = 1;
			break;
		}
	}
	pthread_mutex_unlock(&alaska_site_lock);
	return found;
}

/* ------------------------------------------------------------------------- */
/* Allocation-site capture, driven by the Alaska runtime.                    */
/*                                                                           */
/* allocscc instruments each halloc call site to stash the caller PC in       */
/* liballocs' __current_allocsite TLS before calling halloc -- but Alaska      */
/* allocates from its own heap, so the libc-malloc hook that would normally    */
/* consume __current_allocsite never fires. Instead, Alaska's halloc/hfree     */
/* call these hooks (weakly, so it builds without liballocs); we read the      */
/* pending allocsite and bind it to the object's backing base. get_info then   */
/* resolves the type through the ordinary allocsite -> uniqtype table.         */
/* ------------------------------------------------------------------------- */

#ifdef LIFETIME_POLICIES
/* Pointer to the object's trailing liballocs insert (which carries its
 * lifetime-policy mask), or NULL if Alaska/this object can't host one. Alaska
 * reserves alaska_insert_reserve() bytes at the end of every object (handle or
 * raw) and folds them into its size, so insert_for_chunk lands in that reserved
 * tail -- never on user data -- and the tail moves with the object. */
static inline struct insert *alaska_lifetime_insert(void *base)
{
	alaska_resolve_syms();
	if (!pf_alaska_object_size || !base) return NULL;
	if (!__alaska_allocator_hosts_insert()) return NULL; /* no room: it would land on user data */
	if (pf_alaska_object_size(base) < sizeof(struct insert)) return NULL;
	return insert_for_chunk(base, pf_alaska_object_size);
}

/* Alaska's native refcount+stackscan is the GC; liballocs need only model it as a
 * lifetime policy so the two-policy accounting (manual vs GC) holds. Register one
 * no-op GC policy at load (below) and reuse its id as the per-object "GC owns this" bit.
 * The callbacks do nothing -- the native GC performs the real reclamation. */
static void alaska_gc_noop_cb(const void *target, const void **from) { (void)target; (void)from; }
static int alaska_gc_policy_id;  /* 0 until registered (0 is the MANUAL id, never a GC id) */
static int alaska_ensure_gc_policy(void)
{
	int id = __atomic_load_n(&alaska_gc_policy_id, __ATOMIC_ACQUIRE);
	if (id) return id;
	id = __liballocs_register_gc_policy(alaska_gc_noop_cb, alaska_gc_noop_cb);
	if (id <= 0) return 0;
	int expected = 0;
	if (!__atomic_compare_exchange_n(&alaska_gc_policy_id, &expected, id, 0,
			__ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
		return expected;  /* lost the race; another thread registered (ours leaks a slot) */
	return id;
}
#endif

void __liballocs_notify_alaska_alloc(void *backing_base, unsigned long requested_size)
{
	/* __current_allocsite is the pending halloc site (may be NULL for an
	 * un-instrumented caller); record the object either way so the exact
	 * requested size is still available even when the type isn't. */
	if (!backing_base) return;
	__alaska_allocator_record_object(backing_base, __current_allocsite, requested_size);
#ifdef LIFETIME_POLICIES
	/* Seed the trailing insert with the GC lifetime policy only; the manual policy
	 * is attached on demand through the liballocs API (__liballocs_attach_lifetime_
	 * policy / the ss_attach_manual_policy wrapper). The GC bit keeps the mask
	 * non-empty so a later manual detach (the hijacked hfree) never trips liballocs'
	 * free-on-empty path; the native Alaska GC is the sole performer of the free. */
	int gcid = alaska_ensure_gc_policy();
	struct insert *ins = gcid ? alaska_lifetime_insert(backing_base) : NULL;
	if (ins)
	{
		memset(ins, 0, sizeof *ins);
		ins->common.lifetime_policies = LIFETIME_POLICY_FLAG(gcid);
	}
#endif
}

/* A handle was resized and kept: hrealloc() gave it a new backing, of
 * `requested_size` bytes, at `new_base` (which may be `old_base`). The record is
 * keyed by the handle, so it is already the object's; only its size changes.
 * Nothing is done to the trailing insert: Alaska carries it across with the
 * data, lifetime policies and all, which is the point of keeping the handle.
 *
 * `old_base` is not looked at. Its slot is free by now, and may already be some
 * other object's: the record found or dropped through it would be that one's.
 *
 * The object takes the realloc site's type, as a malloc chunk does on realloc,
 * when that site has one. A site that says nothing -- `hrealloc(p, 1024)`, or a
 * caller that allocscc did not instrument -- leaves the object the type it had. */
void __liballocs_notify_alaska_realloc(void *old_base, void *new_base,
	unsigned long requested_size)
{
	(void) old_base;
	if (!new_base) return;
	const void *site = __current_allocsite;
	if (site)
	{
		struct allocsite_entry *entry = __liballocs_find_allocsite_entry_at(site);
		if (!entry || !entry->uniqtype) site = NULL;
	}
	if (!site) alaska_lookup_object(new_base, &site, NULL);
	__alaska_allocator_record_object(new_base, site, requested_size);
}

/* Is `base` a huge object? Huge objects live in their own mmap, outside Alaska's
 * one permanent sized-heap reservation [heap_start, heap_start+heap_size). */
static _Bool alaska_is_huge_base(void *base)
{
	alaska_resolve_syms();
	if (!pf_alaska_heap_start || !pf_alaska_heap_size) return 0;
	uintptr_t start = (uintptr_t) pf_alaska_heap_start();
	if (!start) return 0;
	uintptr_t b = (uintptr_t) base;
	return b < start || b >= start + pf_alaska_heap_size();
}

/* How Alaska is asked to free (alaska_liballocs_free), and how it lets go
 * (__liballocs_alaska_release). */
#define ALASKA_REL_IF_LAST  1ul  /* GC: only if Alaska's policy is the last one */
#define ALASKA_REL_BARRIER  2ul  /* Alaska's barrier thread, the world stopped */
#define ALASKA_REL_NO_DEC   4ul  /* a cycle member: its out-edges are gone already */
#define ALASKA_REL_PROGRAM  8ul  /* the program's free */

/* Forget the object keyed `key` at `base`: its record and, for a huge object, our
 * bigalloc over it. With the world stopped no lock may be taken, and only
 * handles are freed there, which have no bigalloc of their own. */
static void alaska_drop_object(void *base, void *key, unsigned long how)
{
	if (how & ALASKA_REL_BARRIER) { alaska_site_forget_key_stopped(key); return; }
	alaska_site_forget_key(key);
	/* A huge object's backing mmap is handed back to the OS by Alaska right after
	 * this call (hfree -> huge_allocator.free -> munmap). The bigalloc we lazily
	 * claimed over that region (see __alaska_allocator_notify_unindexed_address)
	 * is NOT torn down by liballocs' munmap path -- that only deletes bigallocs
	 * owned by the mmap allocator, and this one is owned by __alaska_heap_allocator
	 * -- so it would dangle over an address the kernel may reissue to an unrelated
	 * mapping. Delete it here. Sized-heap pages are deliberately left claimed: that
	 * reservation is permanent and its pages are recycled within Alaska. */
	if (alaska_is_huge_base(base))
	{
		__liballocs_lock();
		struct big_allocation *b =
			__lookup_bigalloc_from_root(base, &__alaska_heap_allocator, NULL);
		if (b) __liballocs_delete_bigalloc_at(b->begin, &__alaska_heap_allocator);
		__liballocs_unlock();
	}
}

void __liballocs_notify_alaska_free(void *backing_base)
{
	if (backing_base) alaska_drop_object(backing_base, alaska_object_key(backing_base), 0);
}

/* No policy holds the object at `base` any more: forget it and have Alaska free
 * it. Forgotten first, while the object still leads to its key and nothing new
 * can be at its address. Alaska may refuse (a handle referenced again): then its
 * record is put back, and the caller re-attaches Alaska's policy. */
static int alaska_hand_over(void *base, unsigned long how)
{
	void *key = alaska_object_key(base);
	const void *site = NULL;
	unsigned long size = 0;
	_Bool had = !(how & ALASKA_REL_BARRIER) && alaska_lookup_object(base, &site, &size);
	alaska_drop_object(base, key, how);
	if (pf_alaska_liballocs_free(base, how) == 1) return 1;
	if (had) __alaska_allocator_record_object(base, site, size);
	return 0;
}

/* An Alaska runtime without alaska_liballocs_free: our old behaviour, said once. */
static void alaska_warn_old_runtime(void)
{
	static int said;
	if (__atomic_exchange_n(&said, 1, __ATOMIC_RELAXED)) return;
	debug_printf(0, "liballocs: this Alaska runtime has no alaska_liballocs_free: free() of an "
		"Alaska object only detaches the manual policy and frees nothing while liballocs is "
		"loaded (memory grows). Fix: rebuild Alaska from a version with the liballocs release "
		"hand-off.\n");
}

/* ------------------------------------------------------------------------- */
/* Re-entrancy guard.                                                        */
/*                                                                           */
/* Querying Alaska for an object's base/size can make Alaska allocate (grow   */
/* its page table, lazily create a thread cache, ...). Those allocations are  */
/* hooked by liballocs and trigger fresh metadata queries which, for an       */
/* un-indexed Alaska address, would re-enter this allocator -- an unbounded   */
/* recursion (stack overflow). While we are talking to Alaska we therefore    */
/* short-circuit any nested entry: the nested query simply reports the address */
/* as not-ours, exactly like liballocs' mmap allocator skips libalaska maps.  */
/* ------------------------------------------------------------------------- */
static __thread int in_alaska_allocator;

/* ------------------------------------------------------------------------- */
/* The allocator vtable.                                                     */
/* ------------------------------------------------------------------------- */

static liballocs_err_t get_info(void *obj, struct big_allocation *maybe_bigalloc,
	struct uniqtype **out_type, void **out_base,
	unsigned long *out_size, const void **out_site)
{
	alaska_resolve_syms();
	if (!pf_alaska_object_base || !pf_alaska_object_size || in_alaska_allocator
			|| !pf_alaska_is_initialized || !pf_alaska_is_initialized())
	{
		return &__liballocs_err_unindexed_heap_object;
	}
	in_alaska_allocator = 1;

	liballocs_err_t err = NULL;
	void *base = pf_alaska_object_base(obj);
	if (!base)
	{
		/* Not in Alaska's sized heap (e.g. a huge object in a separate mmap). */
		++__liballocs_aborted_unindexed_heap;
		err = &__liballocs_err_unindexed_heap_object;
		goto out;
	}
	/* Prefer the caller's recorded *requested* size (exact array lengths); fall
	 * back to Alaska's rounded-up size class for un-recorded objects. A recorded
	 * size of zero is an answer like any other: it is what halloc(0) asked for,
	 * and the object is an empty array, as malloc(0)'s is. */
	const void *site = NULL;
	unsigned long rec_size = 0;
	_Bool recorded = alaska_lookup_object(base, &site, &rec_size);
	unsigned long size;
	if (recorded) size = rec_size;
	else
	{
		size = pf_alaska_object_size(base);
#ifdef LIFETIME_POLICIES
		/* Alaska's size is the slot's, and the slot ends in our own insert (see
		 * alaska_lifetime_insert). Those bytes are not the object's: reported as
		 * such, a client that takes the size for an array's extent reads the
		 * lifetime-policy mask as elements and, writing them, destroys it. */
		unsigned long reserve = alaska_insert_reserve();
		if (size >= reserve) size -= reserve;
#endif
	}

	if (out_base) *out_base = base;
	if (out_size) *out_size = size;
	if (out_site) *out_site = site;

	if (out_type)
	{
		struct uniqtype *t = NULL;
		if (site)
		{
			struct allocsite_entry *entry = __liballocs_find_allocsite_entry_at(site);
			t = entry ? entry->uniqtype : NULL;
			if (!t && !__liballocs_addrlist_contains(
					&__liballocs_unrecognised_heap_alloc_sites, (void*) site))
			{
				__liballocs_addrlist_add(&__liballocs_unrecognised_heap_alloc_sites,
					(void*) site);
			}
		}
		*out_type = t;
		if (!t)
		{
			++__liballocs_aborted_unrecognised_allocsite;
			err = &__liballocs_err_unrecognised_alloc_site;
		}
	}
out:
	in_alaska_allocator = 0;
	return err;
}

static unsigned long get_size(void *obj)
{
	alaska_resolve_syms();
	if (!pf_alaska_object_base || !pf_alaska_object_size) return 0;
	void *base = pf_alaska_object_base(obj);
	return base ? pf_alaska_object_size(base) : 0;
}


// NOT to be confused with hfree
static void alaska_free(struct allocated_chunk *start)
{
	alaska_resolve_syms();
	/* A client's detach took the last policy: Alaska frees it, or refuses and
	 * takes it back. */
	if (pf_alaska_liballocs_free)
	{
		if (alaska_hand_over(start, 0)) return;
#ifdef LIFETIME_POLICIES
		struct insert *ins = alaska_lifetime_insert(start);
		int gcid = __atomic_load_n(&alaska_gc_policy_id, __ATOMIC_ACQUIRE);
		if (ins && gcid) lifetime_policies_set(ins, LIFETIME_POLICY_FLAG(gcid));
#endif
		return;
	}
	alaska_warn_old_runtime();
	if(pf_alaska_translate && pf_alaska_hfree_now) {
		if (alaska_is_huge_base(start)) {
			pf_alaska_hfree_now(start);
		} else {
			/* An older Alaska cannot be asked to free a handle by its backing base:
			 * its GC frees it (and our hfree does not). */
			if(5 <= __liballocs_debug_level) {
				void *handle = pf_alaska_handle_for ? pf_alaska_handle_for(start) : NULL;
				debug_printf(5, "alaska_free called for handle %p -> %p\n", (void *) handle, (void *) start);
			}
		}
	} else {
			debug_printf(0, "hfree called for %p but we are not ready yet\n", start);
			abort();
	}

}

struct allocator __alaska_heap_allocator = {
	.name = "alaska",
	.min_alignment = 8, /* newer Alaska aligns objects to 8 bytes only (16 before) */
	/* NOT cacheable: Alaska's GC compacts/relocates objects, so a cached
	 * base/size would go stale after a collection. */
	.is_cacheable = 0,
	.get_info = get_info,
	.get_size = get_size,
	.free = alaska_free,
};

/* ------------------------------------------------------------------------- */
/* Lazy region claim, driven by liballocs' own query path.                   */
/*                                                                           */
/* liballocs deliberately does NOT index Alaska's heap mmap (its mmap         */
/* allocator skips libalaska-made mappings to avoid an init-time re-entrancy  */
/* loop), so there is no bigalloc covering backing pointers until we make one.*/
/* When a query for an un-indexed address arrives, __liballocs_get_alloc_info */
/* calls __liballocs_notify_unindexed_address, which dispatches here. We claim */
/* the containing Alaska page, or the granule around it (alaska_claim_granule) */
/* as a bigalloc owned by this allocator                                      */
/* and return 1; the query then retries and routes to get_info. Doing this at */
/* query time -- not from Alaska's runtime context -- keeps us clear of the    */
/* re-entrancy the mmap allocator guards against. Page-granular claims also    */
/* stay well under liballocs' max-bigalloc size (~4 GiB; Alaska's heap is     */
/* 8 GiB, or 32 GiB in the newer runtime).                                    */
/* ------------------------------------------------------------------------- */

/* What we claim at a time: 2 MiB (older Alaska's page size), or 1/4096 of the
 * heap if that is more, so a full heap (up to 4 TiB) needs at most 4096 of the
 * NBIGALLOCS.
 * A power of two, so a multiple of Alaska's page; capped well below the
 * max-bigalloc size. */
static unsigned long alaska_claim_granule(unsigned long heap_size)
{
	unsigned long g = 2ul << 20;
	while (g < heap_size / 4096 && g < (1ul << 30)) g <<= 1;
	return g;
}

_Bool __alaska_allocator_notify_unindexed_address(const void *ptr)
{
	alaska_resolve_syms();
	if (!pf_alaska_heap_page_extent) return 0;     /* no Alaska runtime loaded */
	/* The Alaska runtime may not be up yet: libalaska's symbols enter the link map
	 * (so fake_dlsym resolves them) the moment it is mapped, but its Runtime/heap are
	 * constructed later. Calling any heap-touching accessor before then crashes -- and
	 * liballocs reaches here while libalaska's own segments are still being mmap'd.
	 * is_initialized() only reads a volatile bool, so it is safe in that window. */
	if (!pf_alaska_is_initialized || !pf_alaska_is_initialized()) return 0;

	/* liballocs calls us for EVERY unindexed mmap -- library segments, the Python
	 * heap, anything. Addresses inside Alaska's reserved sized heap are ours. So,
	 * with a newer Alaska (it has alaska_liballocs_free), are its raw objects: they
	 * live outside the heap, and their policies need a claim as much as a handle's
	 * do. An older Alaska's page_extent is not robust to arbitrary non-Alaska
	 * addresses (it crashed on a library mapping): there only the heap is asked
	 * about, and huge objects fall back to "unknown storage". heap_start() is
	 * is_initialized()-gated, returning NULL until the heap is reserved, which
	 * covers the still-initialising window. */
	_Bool in_heap;
	{
		void *hs = pf_alaska_heap_start ? pf_alaska_heap_start() : NULL;
		unsigned long hz = pf_alaska_heap_size ? pf_alaska_heap_size() : 0;
		if (!hs) return 0;
		in_heap = (uintptr_t) ptr >= (uintptr_t) hs && (uintptr_t) ptr < (uintptr_t) hs + hz;
		if (!in_heap && !pf_alaska_liballocs_free) return 0;
	}
	/* Don't recurse: a nested query raised while we are already talking to
	 * Alaska (e.g. Alaska allocating page-table nodes) -- or while we create the
	 * bigalloc below -- is not ours to claim. Hold the guard across the whole
	 * handler so any such nested entry short-circuits. */
	if (in_alaska_allocator) return 0;
	in_alaska_allocator = 1;

	_Bool ret = 0;
	void *page_base = NULL;
	unsigned long page_size = 0;
	if (pf_alaska_heap_page_extent((void *) ptr, &page_base, &page_size))
	{
		/* Newer Alaska's pages are 64 KiB: claimed one by one, they use up
		 * NBIGALLOCS after 2 GiB. Claim the whole granule around the page. A raw
		 * object's run or mapping is claimed as it is; its bigalloc goes when it
		 * is freed (alaska_drop_object). */
		unsigned long hz = pf_alaska_heap_size();
		unsigned long g = alaska_claim_granule(hz);
		if (in_heap && page_size < g)
		{
			uintptr_t hs = (uintptr_t) pf_alaska_heap_start();
			uintptr_t he = hs + hz;
			uintptr_t b = (uintptr_t) ptr & ~(uintptr_t) (g - 1);
			uintptr_t e = b + g;
			if (b < hs) b = hs;
			if (e > he) e = he;
			page_base = (void *) b;
			page_size = e - b;
		}
		/* Already claimed (e.g. by an earlier query into the same page)? Then the
		 * leaf lookup simply hadn't been retried yet; report success. Under the
		 * pageindex lock, so two threads cannot both claim it. FIXME: the extent
		 * was asked outside it (no Alaska call under our lock), so a huge object
		 * freed since can still leave this claim over an unmapped range. */
		__liballocs_lock();
		if (__lookup_deepest_bigalloc(ptr)) ret = 1;
		else ret = (NULL != __liballocs_new_bigalloc(
			page_base,
			(size_t) page_size,
			NULL, /* allocator_private */
			NULL, /* allocator_private_free */
			NULL, /* maybe_parent -- top-level; Alaska pages are page-aligned */
			&__alaska_heap_allocator));
		__liballocs_unlock();
	}

	in_alaska_allocator = 0;
	return ret;
}

#ifdef LIFETIME_POLICIES
/* ------------------------------------------------------------------------- */
/* Manual lifetime policy: hijacked hfree + the GC's pin query.              */
/* ------------------------------------------------------------------------- */

/* Is the manual lifetime policy attached to the Alaska object based at `base`?
 * Read straight from the object's own trailing insert -- no lock and no Alaska
 * heap query -- so the in-barrier GC reclaim (rt/refcount.cpp) can call it with
 * the world stopped. Weak-imported there, so Alaska built without liballocs just
 * reclaims as before. */
/* Read once, here: getenv and stdio are not safe with the world stopped. */
static _Bool alaska_reclaim_debug;
static void __attribute__((constructor)) alaska_read_reclaim_debug(void)
{
	alaska_reclaim_debug = getenv("RECLAIM_DEBUG") != NULL;
	/* Alaska's policy id first, before any client can fill the table. Taken in
	 * every process, Alaska or not: other clients have the 2 ids left. */
	alaska_ensure_gc_policy();
}

int __liballocs_alaska_manual_pinned(void *base)
{
	struct insert *ins = alaska_lifetime_insert(base);
	if (!ins) return 0;
	if (alaska_reclaim_debug)
	{
		debug_printf(0, "[pin?] base=%p ins=%p lp=%02x\n",
			base, (void*) ins, (unsigned) ins->common.lifetime_policies);
	}
	return (lifetime_policies_load(ins) & MANUAL_DEALLOCATION_FLAG) != 0;
}

/* Does a policy other than Alaska's hold the object at `base`? For the cycle
 * collector, with the world stopped: it reads the insert only. */
int __liballocs_alaska_held_by_others(void *base)
{
	struct insert *ins = alaska_lifetime_insert(base);
	if (!ins) return 0;
	int gcid = __atomic_load_n(&alaska_gc_policy_id, __ATOMIC_ACQUIRE);
	return (lifetime_policies_load(ins) & ~(unsigned) LIFETIME_POLICY_FLAG(gcid)) != 0;
}

/* Alaska lets go of the object at `base`: its policy is detached, and if that
 * was the last one, liballocs forgets the object and has Alaska free it (the
 * same as a client's last detach). Returns 1 freed, 0 still held (with
 * ALASKA_REL_IF_LAST Alaska's policy stays attached), -1 not ours to say: no
 * policy id or no room for the insert (then we forget the object, and the caller
 * frees it itself), or no object of Alaska's at `base`.
 * With ALASKA_REL_BARRIER the world is stopped: lock-free, no malloc, no stdio. */
int __liballocs_alaska_release(void *base, unsigned long how)
{
	alaska_resolve_syms();
	int gcid = __atomic_load_n(&alaska_gc_policy_id, __ATOMIC_ACQUIRE);
	if (!gcid || !pf_alaska_liballocs_free || !__alaska_allocator_hosts_insert())
	{
		static int said;
		if (!__atomic_exchange_n(&said, 1, __ATOMIC_RELAXED) && pf_alaska_liballocs_free)
			debug_printf(0, "liballocs: Alaska objects carry no lifetime policies here (%s), so "
				"Alaska frees them without asking. Fix: build Alaska with "
				"ALASKA_LIBALLOCS_INSERT_RESERVE=8, or let fewer clients register policies.\n",
				gcid ? "Alaska leaves no room for the insert" : "no policy id was left for Alaska");
		alaska_drop_object(base, alaska_object_key(base), how);
		return -1;
	}
	struct insert *ins = alaska_lifetime_insert(base);
	if (!ins) return -1; /* no object of Alaska's there */
	unsigned flag = LIFETIME_POLICY_FLAG(gcid);
	if (how & ALASKA_REL_IF_LAST)
	{
		/* Only {Alaska} -> {}: the GC never leaves an object whose policies
		 * someone else may still detach. */
		unsigned char *b = lifetime_policies_byte(ins);
		unsigned char old = __atomic_load_n(b, __ATOMIC_ACQUIRE);
		do if ((unsigned) (old >> 4) != flag) return 0;
		while (!__atomic_compare_exchange_n(b, &old, old & 0x0f, 0,
				__ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE));
	}
	/* Not ours (freed twice), or another policy holds it: that one's last
	 * detach frees it. */
	else if (lifetime_policies_clear(ins, flag) != flag) return 0;
	if (alaska_hand_over(base, how)) return 1;
	lifetime_policies_set(ins, flag);
	return 0;
}

/* Hijack hfree. A newer Alaska decides: alaska_program_free lets go of the
 * object as the program's, and we free it once no policy holds it. An older one
 * has only our old way: for a handle, detach the manual policy; Alaska's GC
 * frees it. FIXME: there raw (non-handle) objects are left allocated: no GC
 * frees them, and we can't tell whether a proxy still holds one, so freeing
 * would risk use-after-free. */
static void alaska_hijacked_hfree(void *ptr)
{
	if (!ptr) return;
	alaska_resolve_syms();
	if (pf_alaska_program_free) { pf_alaska_program_free(ptr); return; }
	alaska_warn_old_runtime();
	if (pf_alaska_translate)
	{
		void *base = pf_alaska_translate(ptr);
		if (base != ptr && base)
		{
			// We don't protect ourselves from wild hfrees. Calling pf_alaska_object_base(base) to check might be smart
			__liballocs_detach_lifetime_policy(MANUAL_DEALLOCATION_POLICY, base);
		}
	} else {
		debug_printf(0, "ERROR: hfree called but we can't figure out on whether it's a handle or not. We just caused a memory leak\n");
		abort();
	}
	
}
/* Alaska's free is hfree, or alaska_hfree in the newer runtime: take both. */
void hfree(void *ptr) { alaska_hijacked_hfree(ptr); }
void alaska_hfree(void *ptr) { alaska_hijacked_hfree(ptr); }
#endif
