#define _GNU_SOURCE
#include <stdlib.h>
#include <string.h>
#include <assert.h>
#include <liballocs.h>

/* A sum of different sizeofs is a sequence, for which dumpallocs makes up a struct.
 * What it refers to might be nowhere else in the program. */

struct s { int a, b, c; };
typedef int (*fn)(struct undefined *, const char *, ...);

#define check(size, name1, name2) do { \
	struct uniqtype *u = __liballocs_get_alloc_type(malloc(size)); \
	assert(u); \
	assert(0 == strncmp(NAME_FOR_UNIQTYPE(u), "dumpallocs_synthetic_", 21)); \
	assert(UNIQTYPE_COMPOSITE_MEMBER_COUNT(u) == 2); \
	assert(0 == strcmp(NAME_FOR_UNIQTYPE(u->related[0].un.memb.ptr), (name1))); \
	assert(0 == strcmp(NAME_FOR_UNIQTYPE(u->related[1].un.memb.ptr), (name2))); \
	assert(u->related[0].un.memb.off == 0); \
	assert(u->related[1].un.memb.off == u->related[0].un.memb.ptr->pos_maxoff); \
} while (0)

int main(int argc, char **argv)
{
	/* pointers */
	check(sizeof (struct s) + argc * sizeof (void *), "s", "__ARR___PTR_void");
	check(sizeof (void *) + argc * sizeof (struct s), "__PTR_void", "__ARR_s");
	check(sizeof (struct s) + argc * sizeof (struct undefined *), "s", "__ARR___PTR_undefined");
	check(sizeof (struct s) + argc * sizeof (long *), "s", "__ARR___PTR_int$$64");
	/* base types */
	check(sizeof (long) + argc * sizeof (void *), "int$$64", "__ARR___PTR_void");
	check(sizeof (struct s) + argc * sizeof (unsigned short), "s", "__ARR_uint$$16");
	/* function pointers */
	assert(__liballocs_get_alloc_type(malloc(sizeof (struct s) + argc * sizeof (fn))));
	/* GNU C gives void a size */
	check(sizeof (struct s) + argc * sizeof (void), "s", "__ARR_signed_char$$8");

	/* the others still have a type */
	struct uniqtype *u = __liballocs_get_alloc_type(malloc(argc * sizeof (struct s)));
	assert(u && 0 == strcmp(NAME_FOR_UNIQTYPE(u), "__ARR_s"));

	return 0;
}
