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
#include <unwind.h>
#include "relf.h"
#include "vas.h"
#include "liballocs_private.h"
#include "pageindex.h"

/* Beginning of main's stack frame. We snarf this as we walk the
 * stack and then use it for sanity checking.
 */
void *__liballocs_main_bp __attribute__((visibility("hidden")));

/* This is the allocator that knows about ABI-defined *stack frames*,
 * as distinct from the (machine/OS-defined) *stack mappings*. */

static liballocs_err_t get_info(void * obj, struct big_allocation *b,
	struct uniqtype **out_type, void **out_base, 
	unsigned long *out_size, const void **out_site);
	
struct allocator __stackframe_allocator = {
	.name = "stackframe",
	.is_cacheable = 0,
	.get_info = get_info
};

static _Bool trying_to_initialize;
static _Bool initialized;

static struct frame_uniqtype_and_offset
pc_to_frame_uniqtype(const void *addr);

void ( __attribute__((constructor(101))) __stackframe_allocator_init)(void)
{
	if (!initialized && !trying_to_initialize)
	{
		trying_to_initialize = 1;

#if 0
		// grab the start of main's stack frame -- we'll use this 
		// when walking the stack
		unw_cursor_t cursor;
		unw_context_t unw_context;
		int ret = unw_getcontext(&unw_context); assert(ret == 0);
		ret = unw_init_local(&cursor, &unw_context); assert(ret == 0);
		char buf[8];
		unw_word_t ip;
		unw_word_t sp;
		unw_word_t bp;
		_Bool have_bp;
		_Bool have_name;
		assert(ret == 0);
		do
		{
			// get bp, sp, ip and proc_name
			ret = unw_get_proc_name(&cursor, buf, sizeof buf, NULL); have_name = (ret == 0 || ret == -UNW_ENOMEM);
			buf[sizeof buf - 1] = '\0';
			// if (have_name) fprintf(get_stream_err(), "Saw frame %s\n", buf);

			ret = unw_get_reg(&cursor, UNW_REG_IP, &ip); assert(ret == 0);
			ret = unw_get_reg(&cursor, UNW_REG_SP, &sp); assert(ret == 0);
			ret = unw_get_reg(&cursor, UNW_TDEP_BP, &bp); have_bp = (ret == 0);
		} while ((!have_name || 0 != strcmp(buf, "main")) && 
			(ret = unw_step(&cursor)) > 0);

		// have we found main?
		if (have_name && 0 == strcmp(buf, "main"))
		{
			// did we get its bp?
			if (!have_bp)
			{
				// try stepping once more
				ret = unw_step(&cursor);
				if (ret == 0)
				{
					ret = unw_get_reg(&cursor, UNW_REG_SP, &bp);
				}

				if (ret == 0) have_bp = 1;
			}

			if (have_bp)
			{
				__liballocs_main_bp = (void*) (intptr_t) bp;
			}
			else
			{
				// underapproximate bp as the sp
				__liballocs_main_bp = (void*) (intptr_t) sp;
			}
		}
#endif
		if (__liballocs_main_bp == 0) 
		{
			// underapproximate bp as our current sp!
			debug_printf(1, "Warning: using egregious approximation for bp of main().\n");
			unw_word_t our_sp;
		#ifdef UNW_TARGET_X86
			__asm__ ("movl %%esp, %0\n" :"=r"(our_sp));
		#else // assume X86_64 for now
			__asm__("movq %%rsp, %0\n" : "=r"(our_sp));
		#endif
			__liballocs_main_bp = (void*) (intptr_t) our_sp;
		}
		assert(__liballocs_main_bp != 0);
		
		initialized = 1;
		trying_to_initialize = 0;
		
		/* NOTE: we don't add any mappings initially; we rely on the mmap allocator 
		 * to tell us about them. Similarly for new mappings, we rely on the 
		 * mmap trap logic to identify them, by their MAP_GROWSDOWN flag. */
	}
}

// Not declared in any header...
void __liballocs_sanity_check_bigalloc(struct big_allocation *b);

struct big_allocation *__stackframe_allocator_find_or_create_bigalloc(
		unsigned long *frame_counter, const void *caller, const void *frame_sp_at_caller, 
		const void *frame_bp_at_caller)
{
	/* Do we have a big allocation spanning the frame counter address? */
	void *existing_frame_start;
	struct big_allocation *found = __lookup_bigalloc_from_root(frame_counter,
		&__stackframe_allocator, &existing_frame_start);
	if (found) return found;

	void *begin = (void*) frame_sp_at_caller;
	void *end = (void*) frame_bp_at_caller;
	struct big_allocation *found_begin = __lookup_deepest_bigalloc(begin);
	/* Our deepest existing bigalloc should be a stack bigalloc. */
	assert(!found_begin || found_begin->allocated_by == &__stack_allocator);
	struct big_allocation *found_end = __lookup_deepest_bigalloc((char*) end - 1);
	assert(found_end);
	assert(found_end->allocated_by == &__stack_allocator);
	
	/* None found, so we have to promote the frame into a bigalloc. 
	 * So what are its dimensions? The caller has passed them to us.
	 * 
	 * PROBLEM: when the frame silently resizes itself, the begin/end will
	 * be wrong.
	 * HOPEFUL SOLUTION: for a frame doing alloca(), which is the only
	 * kind we care about, the compiler should not use any space *below* 
	 * the first alloca for anything except alloca space. HMM. There's
	 * no guarantee of that. 
	 * 
	 * FIXME: when the frame counter hits zero, the caller must be sure to delete
	 * this bigalloc!
	 */
	struct big_allocation *b = __liballocs_new_bigalloc(
		begin,
		(char*) end - (char*) begin,
		NULL, /* allocator_private */
		NULL, /* allocator_private_free */
		NULL, // filled in for us
		&__stackframe_allocator
	);
	__liballocs_sanity_check_bigalloc(b);
	if (!b) abort();
	return b;
}

#define BEGINNING_OF_STACK ((uintptr_t) MAXIMUM_USER_ADDRESS)
#ifdef __i386__
#define BP_REGNUM 5 /* DWARF numbering */
#else // assume X86_64 for now
#define BP_REGNUM 6
#endif
/* We walk with libgcc's unwinder. It hands us one frame at a time, giving
 * that frame's sp as its "CFA". We only know a frame's extent once we have
 * seen its caller's sp, so each frame is held in the state and processed
 * one callback later. */
struct stack_walk_state
{
	void *obj;
	uintptr_t sp, bp, ip; // the frame we have seen but not yet processed
	_Bool have_frame;
	_Bool at_or_above_main;
	_Bool stopped;
	_Bool reached_end;
	liballocs_err_t err;
	struct uniqtype **out_type;
	void **out_base;
	unsigned long *out_size;
	const void **out_site;
};

/* Returns nonzero if the walk should stop, i.e. we found obj or gave up. */
static int process_frame(struct stack_walk_state *s, uintptr_t higherframe_sp,
	uintptr_t higherframe_bp, _Bool got_higherframe_bp)
{
	/* NOTE: here we are doing one vaddr_to_uniqtype per frame.
	 * Can we optimise this, by ruling out some frames just by
	 * their bounding sps? YES, I'm sure we can. FIXME: do this!
	 * The difficulty is in the fact that frame offsets can be
	 * negative, i.e. arguments exist somewhere in the parent
	 * frame. */
	/* 0. if our target address is greater than higherframe_bp,
	 * -- i.e. *higher* in the stack than the top of the next frame 
	 * -- continue (it's in a frame we haven't yet reached!)
	 */
	if (got_higherframe_bp && (uintptr_t) s->obj > higherframe_bp) return 0;

	// (if our target address is *lower* than sp, we'll abandon the walk, below)

	// 1. get the frame uniqtype for frame_ip
	struct frame_uniqtype_and_offset fu = pc_to_frame_uniqtype((void *) s->ip);
	struct uniqtype *frame_desc = fu.u;
	if (!frame_desc)
	{
		// no frame descriptor for this frame; that's okay!
		// e.g. our liballocs frames should (normally) have no descriptor
		return 0;
	}
	// 2. what's the frame base? it's the higherframe stack pointer
	unsigned char *frame_base = (unsigned char *) higherframe_sp;
	// 2a. what's the frame *allocation* base? It's the frame_base *minus*
	// the amount that fu told us. 
	unsigned char *frame_allocation_base = frame_base - fu.o;
	// 3. is our candidate addr between frame_allocation_base and that+posoff?
	if ((unsigned char *) s->obj >= frame_allocation_base
		&& (unsigned char *) s->obj < frame_allocation_base + frame_desc->pos_maxoff)
	{
		if (s->out_base) *s->out_base = frame_allocation_base;
		if (s->out_type) *s->out_type = frame_desc;
		if (s->out_site) *s->out_site = (void*)(intptr_t) s->ip; // HMM -- is this the best way to represent this?
		if (s->out_size) *s->out_size = frame_desc->pos_maxoff;
		return 1;
	}
	// have we gone too far? we are going upwards in memory...
	// ... so if our current frame (not higher frame)'s 
	// numerically lowest (deepest) addr 
	// is still higher than our object's addr, we must have gone past it
	if (frame_allocation_base > (unsigned char *) s->obj)
	{
		/* Probably an alloca chunk, but we shouldn't have been called. */
		s->err = &__liballocs_err_stack_walk_reached_higher_frame;
		return 1;
	}
	return 0;
}

static _Unwind_Reason_Code walk_cb(struct _Unwind_Context *ctx, void *arg)
{
	struct stack_walk_state *s = arg;
	uintptr_t ip = _Unwind_GetIP(ctx);
	/* libgcc's last frame has ip 0 (_start and clone have no return address).
	 * Our held frame is then the outermost one. */
	if (!ip) { s->reached_end = 1; return _URC_NO_REASON; }
	uintptr_t sp = _Unwind_GetCFA(ctx);
	uintptr_t bp = _Unwind_GetGR(ctx, BP_REGNUM);
	// sanity check: the first frame is get_info's own, whose sp we noted
	if (!s->have_frame) assert(sp == s->sp);
	/* Otherwise sp and bp are the higher frame's, i.e. our held frame's caller's. */
	else if (process_frame(s, sp, bp, bp != 0 && bp >= s->bp))
	{
		s->stopped = 1;
		return _URC_NORMAL_STOP;
	}
	s->ip = ip;
	s->sp = sp;
	s->bp = bp;
	s->have_frame = 1;
	/* Also do a test about whether we're in main, above which we want to
	 * tolerate unwind failures more gracefully. NOTE: this is just for
	 * debugging; we don't normally pay any attention to this. 
	 */
	s->at_or_above_main |= 
		(
			(bp != 0 && bp >= (uintptr_t) __liballocs_main_bp)
		 || (sp >= (uintptr_t) __liballocs_main_bp) // NOTE: this misses the in-main case
		);
	return _URC_NO_REASON;
}

static liballocs_err_t get_info(void *obj, struct big_allocation *b,
	struct uniqtype **out_type, void **out_base, 
	unsigned long *out_size, const void** out_site)
{		
	++__liballocs_hit_stack_case;
	liballocs_err_t err;
	// we want to walk a sequence of vaddrs!
	// how do we know which is the one we want?
	// we can get a uniqtype for each one, including maximum posoff and negoff
	// -- yes, use those
	struct stack_walk_state s = {
		.obj = obj,
		.out_type = out_type,
		.out_base = out_base,
		.out_size = out_size,
		.out_site = out_site
	};
#ifdef __i386__
	__asm__ ("movl %%esp, %0\n" :"=r"(s.sp));
#else // assume X86_64 for now
	__asm__("movq %%rsp, %0\n" : "=r"(s.sp));
#endif
	_Unwind_Reason_Code ret = _Unwind_Backtrace(walk_cb, &s);
	if (s.stopped)
	{
		if (s.err) { err = s.err; goto abort_stack; }
		goto out_success;
	}
	/* libgcc also stops, without that ip-0 frame, at frames it has no unwind
	 * info for. Above main, treat that as the beginning of the stack too. */
	if (!s.have_frame || !((ret == _URC_END_OF_STACK && s.reached_end) || s.at_or_above_main))
	{
		// return value other than end-of-stack means error
		err = &__liballocs_err_stack_walk_step_failure;
		goto abort_stack;
	}
	if (process_frame(&s, BEGINNING_OF_STACK, BEGINNING_OF_STACK, 1))
	{
		if (s.err) { err = s.err; goto abort_stack; }
		goto out_success;
	}
	// if we hit the termination condition, we've failed
	err = &__liballocs_err_stack_walk_reached_top_of_stack;
	goto abort_stack;
out_success:
	return NULL;
abort_stack:
	if (!err) err = &__liballocs_err_unknown_stack_walk_problem;
	++__liballocs_aborted_stack;
	return err;
}

struct walk_stack_state
{
	int (*cb)(void *, void *, void *, void *);
	void *arg;
	uintptr_t first_sp;
	int ret;
	_Bool reached_end;
};
static _Unwind_Reason_Code walk_stack_cb(struct _Unwind_Context *ctx, void *arg)
{
	struct walk_stack_state *s = arg;
	uintptr_t sp = _Unwind_GetCFA(ctx);
	if (!_Unwind_GetIP(ctx)) { s->reached_end = 1; return _URC_NO_REASON; } // see walk_cb
	if (s->first_sp)
	{
		/* The first frame is our own; skip it. */
		assert(sp == s->first_sp);
		s->first_sp = 0;
		return _URC_NO_REASON;
	}
	s->ret = s->cb((void*) _Unwind_GetIP(ctx), (void*) sp,
		(void*) _Unwind_GetGR(ctx, BP_REGNUM), s->arg);
	return s->ret ? _URC_NORMAL_STOP : _URC_NO_REASON;
}
int __attribute__((noinline)) __liballocs_walk_stack(int (*cb)(void *, void *, void *, void *), void *arg)
{
	struct walk_stack_state s = { cb, arg, 0, 0, 0 };
#ifdef __i386__
	__asm__ ("movl %%esp, %0\n" :"=r"(s.first_sp));
#else // assume X86_64 for now
	__asm__("movq %%rsp, %0\n" : "=r"(s.first_sp));
#endif
	_Unwind_Reason_Code ret = _Unwind_Backtrace(walk_stack_cb, &s);
	if (s.ret) return s.ret;
	// step failure
	if (ret != _URC_END_OF_STACK || !s.reached_end) return -1;
	return 0;
}
#undef BP_REGNUM
#define maximum_vaddr_range_size (4*1024) // HACK

void init_frames_info(struct allocs_file_metadata *file)
{
	if (!file->meta_obj_handle) return;
	ElfW(Sym) *found = gnu_hash_lookup(
			get_gnu_hash(file->meta_obj_handle),
			get_dynsym(file->meta_obj_handle),
			get_dynstr(file->meta_obj_handle),
			"frame_vaddrs");
	if (found)
	{
		struct frame_allocsite_entry *first_entry = sym_to_addr(found);
		file->nframes =  found->st_size / sizeof (struct frame_allocsite_entry);
		file->frames_info = first_entry;
	}
}

static struct frame_uniqtype_and_offset
pc_to_frame_uniqtype(const void *addr)
{
	/* First find the file. */
	struct big_allocation *file_b = __lookup_bigalloc_from_root(addr,
		&__static_file_allocator, NULL);
	if (!file_b) goto fail;
	/* Now get its frame info. */
	struct allocs_file_metadata *afile
	 = (struct allocs_file_metadata *) file_b->allocator_private;
	assert(afile);
	if (!afile->frames_info) goto fail;
	uintptr_t target_vaddr = (uintptr_t) addr - afile->m.l->l_addr;
#define proj(p) ((p)->entry.allocsite_vaddr)
	struct frame_allocsite_entry *found = bsearch_leq_generic(
		struct frame_allocsite_entry, target_vaddr,
		/*  T*  */ afile->frames_info, /* unsigned */ afile->nframes,
		proj);
#undef proj
	if (found)
	{
		return (struct frame_uniqtype_and_offset) {
			found->entry.uniqtype,
			found->offset_from_frame_base
		};
	}
fail:
	return (struct frame_uniqtype_and_offset) { NULL, 0 };
}
#undef maximum_vaddr_range_size
#undef BEGINNING_OF_STACK
