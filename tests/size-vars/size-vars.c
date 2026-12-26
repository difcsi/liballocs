#define _GNU_SOURCE
#include <stdlib.h>
#include <string.h>
#include <assert.h>
#include <liballocs.h>

/* A size kept in a variable: the type is that of the assignments which reach the
 * allocation, if they agree. */

struct s { struct s *next; long v; };
struct t { long v; struct t *next; };

static const char *type_of(void *obj)
{
	struct uniqtype *u = __liballocs_get_alloc_type(obj);
	assert(u);
	return NAME_FOR_UNIQTYPE(u);
}
#define check(obj, name) assert(0 == strcmp(type_of(obj), (name)))
#define UNKNOWN "__ARR___uninterpreted_byte"

__attribute__((noinline)) static size_t round_up(size_t sz) { return (sz + 63) & ~63ul; }
__attribute__((noinline)) static void grow(size_t *sz) { *sz += 64; }

int main(int argc, char **argv)
{
	size_t sz;

	/* one or the other */
	if (argc > 1) sz = sizeof (struct s); else sz = sizeof (struct t);
	check(malloc(sz), UNKNOWN);
	check(malloc(argc > 1 ? sizeof (struct s) : sizeof (struct t)), UNKNOWN);

	/* the same type on both paths */
	if (argc > 1) sz = sizeof (struct s); else sz = 10 * sizeof (struct s);
	check(malloc(sz), "__ARR_s");

	/* a type on one path, a number on the other */
	sz = 100;
	if (argc > 1) sz = sizeof (struct s);
	check(malloc(sz), UNKNOWN);

	/* one variable, one use after the other */
	sz = argc * sizeof (struct s);
	void *s = malloc(sz);
	sz = argc * sizeof (struct t);
	void *t = malloc(sz);
	check(s, "__ARR_s");
	check(t, "__ARR_t");

	/* around a loop */
	sz = sizeof (struct s);
	for (int i = 0; i < 2; ++i)
	{
		check(malloc(sz), UNKNOWN);
		sz = sizeof (struct t);
	}

	/* set by a call: its result, or through its address */
	sz = sizeof (struct s);
	sz = round_up(sz);
	check(malloc(sz), UNKNOWN);
	size_t sz2 = sizeof (struct s);
	grow(&sz2);
	check(malloc(sz2), UNKNOWN);

	/* one field isn't another */
	struct { size_t a, b; } szs;
	szs.a = 100;
	szs.b = sizeof (struct s);
	check(malloc(szs.a), UNKNOWN);

	return 0;
}
