/*
 * Alaska lifetime-policy hooks.
 *
 * Alaska's heap allocator (__alaska_heap_allocator: base, size, type) lives in
 * libalaska. What stays here is the lifetime-policy side: the GC policy seeded
 * into each object's trailing insert, the manual policy's hijacked hfree, the
 * GC's pin query, and the free that libalaska's allocator hands back to us.
 * All of it finds an object's insert from its backing base and Alaska's own
 * size (alaska_object_size); nothing is recorded per object.
 *
 * The Alaska helpers are weak-imported so liballocs still links/runs when no
 * Alaska runtime is present.
 */

#define _GNU_SOURCE
#include <stdio.h>
#include <stddef.h>
#include <stdint.h>
#include <dlfcn.h>
#include "liballocs_private.h"
#include "relf.h"   /* fake_dlsym: lock-free symbol lookup (see alaska_resolve_syms) */

/* Alaska runtime exports (rt/liballocs_export.cpp, rt/halloc.cpp). Weak: absent
 * when no Alaska runtime is loaded. */
extern unsigned long  alaska_object_size(void *backing)  __attribute__((weak));
extern void          *alaska_translate(void *ptr) __attribute__((weak));
extern void           alaska_hfree_now(void *ptr) __attribute__((weak));
extern void          *alaska_heap_start(void) __attribute__((weak));
extern unsigned long  alaska_heap_size(void)  __attribute__((weak));
extern void			 *alaska_handle_for(void *ptr) __attribute__((weak));
/* liballocs is LD_PRELOADed, so it is relocated at process start -- BEFORE libalaska
 * is dlopened (as a DT_NEEDED of the first Alaska-transformed .so). Its weak
 * undefined references to the alaska_* symbols above therefore bind to 0 at load and
 * are never fixed up once libalaska later enters the (global) namespace. Fix:
 * resolve the symbols lazily on first use. If a weak ref *did* resolve at load
 * (e.g. a non-preload/static link), use it directly. */
static unsigned long  (*pf_alaska_object_size)(void *);
static void          *(*pf_alaska_heap_start)(void);
static unsigned long  (*pf_alaska_heap_size)(void);
static void          *(*pf_alaska_translate)(void *);
static void           (*pf_alaska_hfree_now)(void *);
static void           *(*pf_alaska_handle_for)(void *);
static _Bool alaska_syms_resolved;

/* Resolve a symbol in the global scope WITHOUT taking the dynamic-linker lock.
 * dlsym() would, and these hooks can run while ld.so holds its load lock (or with
 * Alaska's world stopped). librunt's fake_dlsym walks the link map directly (and
 * understands ifuncs); it returns (void*)-1 when not found. */
static void *alaska_lockfree_sym(const char *name)
{
	void *s = fake_dlsym(RTLD_DEFAULT, (char *) name);
	return (s == (void *) -1) ? NULL : s;
}

static void alaska_resolve_syms(void)
{
	if (alaska_syms_resolved) return;
	if (!pf_alaska_object_size)      pf_alaska_object_size      = &alaska_object_size      ? alaska_object_size      : alaska_lockfree_sym("alaska_object_size");
	if (!pf_alaska_heap_start)       pf_alaska_heap_start       = &alaska_heap_start       ? alaska_heap_start       : alaska_lockfree_sym("alaska_heap_start");
	if (!pf_alaska_heap_size)        pf_alaska_heap_size        = &alaska_heap_size        ? alaska_heap_size        : alaska_lockfree_sym("alaska_heap_size");
	if (!pf_alaska_translate)        pf_alaska_translate        = &alaska_translate        ? alaska_translate        : alaska_lockfree_sym("alaska_translate");
	if (!pf_alaska_hfree_now)        pf_alaska_hfree_now        = &alaska_hfree_now        ? alaska_hfree_now        : alaska_lockfree_sym("alaska_hfree_now");
	if (!pf_alaska_handle_for)       pf_alaska_handle_for       = &alaska_handle_for       ? alaska_handle_for       : alaska_lockfree_sym("alaska_handle_for");
	/* Latch only once the symbols the hooks need are in hand. */
	if (pf_alaska_object_size && pf_alaska_translate)
		alaska_syms_resolved = 1;
}

/* libalaska's allocator, once an object defining it is loaded; NULL before. A
 * miss is not remembered: every load notification looks again until it is found. */
struct allocator *__liballocs_alaska_heap_allocator_found;
void __liballocs_alaska_notice_load(void)
{
	if (__atomic_load_n(&__liballocs_alaska_heap_allocator_found, __ATOMIC_RELAXED)) return;
	struct allocator *a = &__alaska_heap_allocator ? &__alaska_heap_allocator
		: alaska_lockfree_sym("__alaska_heap_allocator");
	if (a) __atomic_store_n(&__liballocs_alaska_heap_allocator_found, a, __ATOMIC_RELAXED);
}

#ifdef LIFETIME_POLICIES
/* Alaska reserves exactly sizeof(struct insert) trailing bytes per sized object
 * (ALASKA_LIBALLOCS_INSERT_RESERVE in the Alaska build). Keep the two in lockstep. */
_Static_assert(sizeof(struct insert) == 8,
	"Alaska's ALASKA_LIBALLOCS_INSERT_RESERVE assumes an 8-byte struct insert");
#endif

/* ------------------------------------------------------------------------- */
/* Lifetime policies, driven by the Alaska runtime.                          */
/*                                                                           */
/* Alaska's halloc calls __liballocs_notify_alaska_alloc (weakly, so it       */
/* builds without liballocs) for each new object; we seed its trailing insert */
/* with the GC policy. libalaska writes the object's type into the same       */
/* insert afterwards, keeping these bits.                                    */
/* ------------------------------------------------------------------------- */

#ifdef LIFETIME_POLICIES
/* Pointer to the object's trailing liballocs insert (which carries its
 * lifetime-policy mask), or NULL if Alaska/this object can't host one. Alaska
 * reserves sizeof(struct insert) bytes at the end of every sized slot and folds
 * it into size_of(), so insert_for_chunk lands in that reserved tail -- never on
 * user data -- and the tail is copied with the object when the GC relocates it. */
static inline struct insert *alaska_lifetime_insert(void *base)
{
	alaska_resolve_syms();
	if (!pf_alaska_object_size || !base) return NULL;
	if (pf_alaska_object_size(base) < sizeof(struct insert)) return NULL;
	return insert_for_chunk(base, pf_alaska_object_size);
}

/* Alaska's native refcount+stackscan is the GC; liballocs need only model it as a
 * lifetime policy so the two-policy accounting (manual vs GC) holds. Register one
 * no-op GC policy lazily and reuse its id as the per-object "GC owns this" bit.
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
	(void) requested_size;
	if (!backing_base) return;
#ifdef LIFETIME_POLICIES
	/* Seed the trailing insert with the GC lifetime policy only; the manual policy
	 * is attached on demand through the liballocs API (__liballocs_attach_lifetime_
	 * policy / the ss_attach_manual_policy wrapper). The GC bit keeps the mask
	 * non-empty so a later manual detach (the hijacked hfree) never trips liballocs'
	 * free-on-empty path; the native Alaska GC is the sole performer of the free.
	 * Only the policy bits are set: the rest of the insert is libalaska's. The slot
	 * may be recycled, so the bits are set, not or'd: a former occupant's are gone. */
	int gcid = alaska_ensure_gc_policy();
	struct insert *ins = gcid ? alaska_lifetime_insert(backing_base) : NULL;
	if (ins) ins->common.lifetime_policies = LIFETIME_POLICY_FLAG(gcid);
#endif
}

/* Kept for Alaska runtimes that still call them. The insert moves with the data
 * on hrealloc, and libalaska deletes a huge object's bigalloc itself. */
void __liballocs_notify_alaska_realloc(void *old_base, void *new_base,
	unsigned long requested_size)
{
	(void) old_base; (void) new_base; (void) requested_size;
}

void __liballocs_notify_alaska_free(void *backing_base)
{
	(void) backing_base;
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

/* libalaska's __alaska_heap_allocator.free. NOT to be confused with hfree. */
void __liballocs_alaska_lifetime_free(struct allocated_chunk *start)
{
	alaska_resolve_syms();
	if(pf_alaska_translate && pf_alaska_hfree_now) {
		if (alaska_is_huge_base(start)) {
			pf_alaska_hfree_now(start);
		} else {
			/**
			 * The Alaska allocator's free on handles is a no-op.
			 * Start here is a raw backing pointer base, not a handle. Hfree needs to be called on a handle to work.
			 * 
			 * We would have to search the handle table, which is too expensive (and not exposed to us). Instead,
			 * we choose to live with some garbage temporarily.
			 * 
			 * Instead of calling hfree directly, we rely on the Alaska garbage collector to call it for us.
			 * Whenever Alaska thinks an object is unreachable, it will call hfree on the handle, ignoring lifetime policy flags.
			 * We then hijack it's hfree call (beloww), and unly actually dispatch to the real hfree if the object has no lp flags
			 */
			
			if(5 <= __liballocs_debug_level) {
				debug_printf(0, "alaska_free called for chunk at %p\n", (void *) start);
			} else {
				void *handle = pf_alaska_handle_for ? pf_alaska_handle_for(start) : NULL;
				debug_printf(0, "DEBUG MODE WARNING: alaska_free called for handle %p -> %p\n", (void *) handle, (void *) start);
				// alaska_hfree_now(handle); // HACK: This really shouldn't be triggered on debug level. 
				
			}
		}
	} else {
			debug_printf(0, "hfree called for %p but we are not ready yet\n", start);
			abort();
	}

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
int __liballocs_alaska_manual_pinned(void *base)
{
	struct insert *ins = alaska_lifetime_insert(base);
	if (!ins) return 0;
	if (getenv("RECLAIM_DEBUG"))
	{
		fprintf(stderr, "[pin?] base=%p ins=%p lp=%02x\n",
			base, (void*) ins, (unsigned) ins->common.lifetime_policies);
	}
	return (ins->common.lifetime_policies & MANUAL_DEALLOCATION_FLAG) != 0;
}

/* Hijack hfree 
 *
 *
 * HUGE objects are NOT handles and are NOT GC-managed (Alaska's refcount+stackscan
 * GC only ever sees handles), so detach-instead-of-free would leak them forever --
 * hfree is their only deallocator.
 * 
 */
void hfree(void *ptr)
{
	if (!ptr) return;
	alaska_resolve_syms();
	if (pf_alaska_translate)
	{
		void *base = pf_alaska_translate(ptr);
		if (base != ptr && base)
		{
			// We don't protect ourselves from wild hfrees.
			__liballocs_detach_lifetime_policy(MANUAL_DEALLOCATION_POLICY, base);
		}
	} else {
		debug_printf(0, "ERROR: hfree called but we can't figure out on whether it's a handle or not. We just caused a memory leak\n");
		abort();
	}
	
}
#endif
