#define _GNU_SOURCE
#include <assert.h>
#include <pthread.h>
#include <stdio.h>
#include "liballocs.h"
#include "allocmeta.h"

extern struct uniqtype __uniqtype__long$20int;

static long *volatile published;
static long *main_local;
static pthread_barrier_t barrier;

static void check_other_stack(long *local)
{
	assert(!__liballocs_get_alloc_type(local));
	assert(__liballocs_get_leaf_allocator(local) == &__stackframe_allocator);
	char *base = __liballocs_get_alloc_base(local);
	unsigned long size = __liballocs_get_alloc_size(local);
	assert(base <= (char*) local && (char*) local < base + size);
}

static void *f(void *arg)
{
	struct { long q1; long q2; long q3; } blah = { 1, 2, 3 };
	published = &blah.q2;
	assert(__liballocs_get_leaf_allocator(&blah.q2) == &__stackframe_allocator);
	assert(__liballocs_get_inner_type(&blah.q2, 0) == &__uniqtype__long$20int);
	check_other_stack(main_local);
	pthread_barrier_wait(&barrier);
	pthread_barrier_wait(&barrier);
	return NULL;
}

int main(void)
{
	long local = 0;
	main_local = &local;
	pthread_barrier_init(&barrier, NULL, 2);
	/* The second thread gets the first one's stack. */
	for (int i = 0; i < 2; ++i)
	{
		pthread_t t;
		int ret = pthread_create(&t, NULL, f, NULL);
		assert(ret == 0);
		pthread_barrier_wait(&barrier);
		check_other_stack(published);
		pthread_barrier_wait(&barrier);
		pthread_join(t, NULL);
		assert(__liballocs_get_leaf_allocator(published) != &__stackframe_allocator);
	}
	return 0;
}
