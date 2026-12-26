#define _GNU_SOURCE
#include <stdlib.h>
#include <string.h>
#include <stddef.h>
#include <assert.h>
#include <liballocs.h>

/* sizeof (T) plus something is one T, not an array of them, even when it is a
 * multiple of T's size; n * sizeof (T) is an array. */

struct s { struct s *next; long v; };
struct flex { long n; struct s *elems[]; };
struct t { long v; struct flex *f; };

static const char *type_of(void *obj)
{
	struct uniqtype *u = __liballocs_get_alloc_type(obj);
	assert(u);
	return NAME_FOR_UNIQTYPE(u);
}
#define check(obj, name) assert(0 == strcmp(type_of(obj), (name)))
#define UNKNOWN "__ARR___uninterpreted_byte"

int main(int argc, char **argv)
{
	size_t len = 15 + argc;

	check(malloc(sizeof (struct s)), "__ARR_s");
	check(malloc(len * sizeof (struct s)), "__ARR_s");
	check(malloc(sizeof (struct s) + len * sizeof (struct s)), "__ARR_s");
	check(malloc(len * sizeof (void *)), "__ARR___PTR_void");

	check(malloc(sizeof (struct s) + 16), "s");
	check(malloc(sizeof (struct s) + len), "s");
	check(malloc(len * sizeof (struct s) + 16), "s");
	check(malloc(len * sizeof (struct s) + sizeof (struct s) + 16), "s");
	check(malloc(len * (sizeof (struct s) + 16)), "s");
	check(malloc(sizeof (void *) + len), "__PTR_void");
	size_t sz = sizeof (struct s);
	if (argc > 1) sz += len;
	check(malloc(sz), "s");

	/* What is at the start? */
	check(malloc(len + sizeof (struct s)), UNKNOWN);

	/* Extra bytes extend a flexible array, wherever we add them... */
	check(malloc(sizeof (struct flex) + len), "flex");
	check(malloc(len + sizeof (struct flex)), "flex");
	check(malloc(sizeof (struct flex) + len * sizeof (struct s *)), "flex");
	/* ... and there are no arrays of these. */
	check(malloc(len * sizeof (struct flex)), UNKNOWN);

	/* Which is the count? */
	check(malloc(sizeof (struct s) * sizeof (long)), UNKNOWN);
	/* The quotient is. */
	check(malloc(len * sizeof (struct t) / sizeof (long) * sizeof (struct s)), "__ARR_s");
	check(malloc(len * sizeof (struct s) / 2), UNKNOWN);

	/* Two different sizes are a sequence, and more bytes after them a third member. */
	struct uniqtype *u2 = __liballocs_get_alloc_type(
		malloc(sizeof (struct t) + len * sizeof (long)));
	assert(u2 && UNIQTYPE_COMPOSITE_MEMBER_COUNT(u2) == 2);
	struct uniqtype *u3 = __liballocs_get_alloc_type(
		malloc(sizeof (struct t) + sizeof (long) + 16));
	assert(u3 && u3 != u2 && 0 == strncmp(NAME_FOR_UNIQTYPE(u3), "dumpallocs_synthetic_", 21));

	return 0;
}
