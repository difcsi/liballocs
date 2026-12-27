#define _GNU_SOURCE

#include <stdio.h>
#include <errno.h>
#include "liballocs.h"
#include "liballocs_private.h"

struct addrlist __liballocs_unrecognised_heap_alloc_sites = { 0, 0, NULL };

struct liballocs_err __liballocs_err_stack_walk_step_failure 
 = { "stack walk reached higher frame" };
struct liballocs_err __liballocs_err_stack_walk_reached_higher_frame 
 = { "stack walk reached higher frame" };
struct liballocs_err __liballocs_err_stack_walk_reached_top_of_stack 
 = { "stack walk reached top-of-stack" };
struct liballocs_err __liballocs_err_unknown_stack_walk_problem 
 = { "unknown stack walk problem" };
struct liballocs_err __liballocs_err_unindexed_heap_object
 = { "unindexed heap object" };
struct liballocs_err __liballocs_err_unindexed_alloca_object
 = { "unindexed alloca object" };
struct liballocs_err __liballocs_err_unrecognised_alloc_site
 = { "unrecognised alloc site" };
struct liballocs_err __liballocs_err_unrecognised_static_object
 = { "unrecognised static object" };
struct liballocs_err __liballocs_err_object_of_unknown_storage
 = { "object of unknown storage" };

/* Counters -- these are mostly liballocs-internal and therefore hidden,
 * but the ones to do with heap allocation might get ref'd from other
 * DSOs. Also we may find that we want ot inline some paths
 * into clients, in which case others may have to become more visible. */
unsigned long __liballocs_aborted_stack __attribute__((visibility("hidden")));;
unsigned long __liballocs_aborted_static __attribute__((visibility("hidden")));;
unsigned long __liballocs_aborted_unknown_storage __attribute__((visibility("hidden")));;
unsigned long __liballocs_hit_heap_case __attribute__((visibility("protected")));
unsigned long __liballocs_hit_alloca_case __attribute__((visibility("hidden")));;
unsigned long __liballocs_hit_stack_case __attribute__((visibility("hidden")));;
unsigned long __liballocs_hit_static_case __attribute__((visibility("hidden")));;
unsigned long __liballocs_aborted_unindexed_heap __attribute__((visibility("protected")));;
unsigned long __liballocs_aborted_unindexed_alloca __attribute__((visibility("hidden")));;
unsigned long __liballocs_aborted_unrecognised_allocsite __attribute__((visibility("protected")));;

#define MAX_ALLOCATORS 64
static struct allocator *allocators[MAX_ALLOCATORS];

void __liballocs_register_allocator(struct allocator *a)
{
	for (unsigned i = 0; i < MAX_ALLOCATORS; ++i)
	{
		struct allocator *expected = NULL;
		if (__atomic_compare_exchange_n(&allocators[i], &expected, a, 0,
			__ATOMIC_RELEASE, __ATOMIC_RELAXED)) return;
	}
	debug_printf(0, "too many allocators: %s won't be in the summary\n", a->name);
}

void __liballocs_forget_allocators(const void *begin, const void *end)
{
	for (unsigned i = 0; i < MAX_ALLOCATORS; ++i)
	{
		struct allocator *a = __atomic_load_n(&allocators[i], __ATOMIC_RELAXED);
		if ((char*) a >= (char*) begin && (char*) a < (char*) end)
		{
			__atomic_store_n(&allocators[i], NULL, __ATOMIC_RELAXED);
		}
	}
}

static _Bool has_counts(struct allocator *a)
{
	if (!a || !a->get_count) return 0;
	for (unsigned c = 0; c < ALLOC_NCOUNTERS; ++c)
	{
		unsigned long count = a->get_count(c);
		if (count != 0 && count != (unsigned long) -1) return 1;
	}
	return 0;
}

static _Bool any_has_counts(void)
{
	for (unsigned i = 0; i < MAX_ALLOCATORS; ++i)
	{
		if (has_counts(__atomic_load_n(&allocators[i], __ATOMIC_ACQUIRE))) return 1;
	}
	return 0;
}

static void print_count(const char *what, const char *name, unsigned long count)
{
	int len = fprintf(get_stream_err(), "%s%s:", what, name);
	int width = (len < 42) ? 52 - len : 10;
	if (count == (unsigned long) -1) fprintf(get_stream_err(), " %*s\n", width - 1, "(not counted)");
	else fprintf(get_stream_err(), " %*lu\n", width - 1, count);
}

static void print_allocator_counts(void)
{
	for (unsigned i = 0; i < MAX_ALLOCATORS; ++i)
	{
		struct allocator *a = __atomic_load_n(&allocators[i], __ATOMIC_ACQUIRE);
		if (!has_counts(a)) continue;
		unsigned long aborted = a->get_count(ALLOC_QUERIES_ABORTED);
		print_count("queries handled by ", a->name, a->get_count(ALLOC_QUERIES_RECEIVED));
		print_count("queries aborted by ", a->name, aborted);
		if (aborted) print_count("    of which for unknown allocsite", "",
			a->get_count(ALLOC_QUERIES_ABORTED_ALLOCSITE));
	}
}

__attribute__((visibility("hidden")))
void print_exit_summary(void)
{
	if (any_has_counts() || __liballocs_aborted_unknown_storage + __liballocs_hit_static_case + __liballocs_hit_stack_case
			 + __liballocs_hit_heap_case + __liballocs_hit_alloca_case > 0)
	{
		fprintf(get_stream_err(), "====================================================\n");
		fprintf(get_stream_err(), "liballocs summary: \n");
		fprintf(get_stream_err(), "----------------------------------------------------\n");
		fprintf(get_stream_err(), "queries aborted for unknown storage:       % 9ld\n", __liballocs_aborted_unknown_storage);
		fprintf(get_stream_err(), "queries handled by static case:            % 9ld\n", __liballocs_hit_static_case);
		fprintf(get_stream_err(), "queries handled by stack case:             % 9ld\n", __liballocs_hit_stack_case);
		fprintf(get_stream_err(), "queries handled by heap case:              % 9ld\n", __liballocs_hit_heap_case);
		fprintf(get_stream_err(), "queries handled by alloca case:            % 9ld\n", __liballocs_hit_alloca_case);
		fprintf(get_stream_err(), "----------------------------------------------------\n");
		fprintf(get_stream_err(), "queries aborted for unindexed heap:        % 9ld\n", __liballocs_aborted_unindexed_heap);
		fprintf(get_stream_err(), "queries aborted for unknown heap allocsite:% 9ld\n", __liballocs_aborted_unrecognised_allocsite);
		fprintf(get_stream_err(), "queries aborted for unindexed alloca:      % 9ld\n", __liballocs_aborted_unindexed_alloca);
		fprintf(get_stream_err(), "queries aborted for unknown stackframes:   % 9ld\n", __liballocs_aborted_stack);
		fprintf(get_stream_err(), "queries aborted for unknown static obj:    % 9ld\n", __liballocs_aborted_static);
		print_allocator_counts();
		fprintf(get_stream_err(), "====================================================\n");
		for (unsigned i = 0; i < __liballocs_unrecognised_heap_alloc_sites.count; ++i)
		{
			if (i == 0)
			{
				fprintf(get_stream_err(), "Saw the following unrecognised heap alloc sites: \n");
			}
			fprintf(get_stream_err(), "%p (%s)\n", __liballocs_unrecognised_heap_alloc_sites.addrs[i], 
					format_symbolic_address(__liballocs_unrecognised_heap_alloc_sites.addrs[i]));
		}
	}
	
	if (getenv("LIBALLOCS_DUMP_SMAPS_AT_EXIT"))
	{
		char buffer[4096];
		size_t bytes;
		FILE *smaps = fopen("/proc/self/smaps", "r");
		if (smaps)
		{
			while (0 < (bytes = fread(buffer, 1, sizeof(buffer), smaps)))
			{
				fwrite(buffer, 1, bytes, get_stream_err());
			}
		}
		else fprintf(get_stream_err(), "Couldn't read from smaps!\n");
	}
}
