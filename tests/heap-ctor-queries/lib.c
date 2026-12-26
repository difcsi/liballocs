#include <stdlib.h>
#include <pthread.h>
#include "liballocs.h"

struct ctor_obj { int x; double y; };
struct thread_obj { long z; char *s; };
struct ctor_obj *from_ctor;
struct thread_obj *from_thread;
struct uniqtype *type_in_ctor;

static void *query_in_thread(void *arg)
{
	from_thread = malloc(sizeof (struct thread_obj));
	/* We're not known to liballocs yet, and only the thread in dlopen may
	 * change that, so this can fail. It must not make later queries fail. */
	__liballocs_get_alloc_type(from_thread);
	return NULL;
}

static void __attribute__((constructor)) init(void)
{
	pthread_t t;
	if (0 != pthread_create(&t, NULL, query_in_thread, NULL)) abort();
	if (0 != pthread_join(t, NULL)) abort();

	from_ctor = malloc(sizeof (struct ctor_obj));
	type_in_ctor = __liballocs_get_alloc_type(from_ctor);
}
