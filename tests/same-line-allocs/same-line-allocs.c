#define _GNU_SOURCE
#include <stdlib.h>
#include <string.h>
#include <assert.h>
#include <liballocs.h>

/* We tell allocation sites apart by source line. Where a line has allocations of
 * different types, we don't know which is which, and mustn't guess. */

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

#define NEW_PAIR(a, b) do { \
	(a) = malloc(sizeof *(a)); \
	(b) = malloc(sizeof *(b)); \
} while (0)

static void *(*volatile allocate)(size_t) = malloc;

int main(int argc, char **argv)
{
	struct s *s1, *s2, *s3;
	struct t *t1, *t2;
	void *v;

	/* different types */
	s1 = malloc(sizeof (struct s)); t1 = malloc(sizeof (struct t));
	check(s1, UNKNOWN);
	check(t1, UNKNOWN);
	NEW_PAIR(s2, t2);
	check(s2, UNKNOWN);
	check(t2, UNKNOWN);
	v = malloc(100 * argc); s3 = calloc(argc, sizeof (struct s));
	check(v, UNKNOWN);
	check(s3, UNKNOWN);
	v = allocate(100 * argc); s3 = malloc(sizeof (struct s));
	check(v, UNKNOWN);
	check(s3, UNKNOWN);

	/* the same type, whatever the function */
	s1 = malloc(sizeof (struct s)); s2 = calloc(argc, sizeof (struct s));
	check(s1, "__ARR_s");
	check(s2, "__ARR_s");
	NEW_PAIR(s1, s2);
	check(s1, "__ARR_s");
	check(s2, "__ARR_s");

	/* the lines around are not affected */
	t1 = malloc(sizeof (struct t));
	s1 = malloc(sizeof (struct s)), t2 = malloc(sizeof (struct t));
	s2 = malloc(sizeof (struct s));
	check(t1, "__ARR_t");
	check(s1, UNKNOWN);
	check(t2, UNKNOWN);
	check(s2, "__ARR_s");

	return 0;
}
