#define _GNU_SOURCE
#include <stdio.h>
#include <string.h>
#include <dlfcn.h>
#include "liballocs.h"

/* Check the heap objects that a dlopen()ed library's constructor, and a thread
 * it starts, allocate and query before liballocs is told of the library. */
static int check(const char *what, struct uniqtype *t, const char *expected)
{
	const char *name = t ? __liballocs_uniqtype_name(t) : "(none)";
	fprintf(stderr, "%s: %s\n", what, name);
	return t && strstr(name, expected) ? 0 : 1;
}

int main(void)
{
	void *h = dlopen("./lib.so", RTLD_NOW);
	if (!h) { fprintf(stderr, "%s\n", dlerror()); return 1; }
	void **p_from_ctor = dlsym(h, "from_ctor");
	void **p_from_thread = dlsym(h, "from_thread");
	struct uniqtype **p_type_in_ctor = dlsym(h, "type_in_ctor");
	int nfailed = 0;
	nfailed += check("in constructor", *p_type_in_ctor, "ctor_obj");
	nfailed += check("constructor's, after dlopen", __liballocs_get_alloc_type(*p_from_ctor), "ctor_obj");
	nfailed += check("thread's, after dlopen", __liballocs_get_alloc_type(*p_from_thread), "thread_obj");
	return nfailed;
}
