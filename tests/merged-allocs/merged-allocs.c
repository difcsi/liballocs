#define _GNU_SOURCE
#include <stdlib.h>
#include <string.h>
#include <assert.h>
#include <liballocs.h>

/* The compiler can merge two identical calls into one, although the sources
 * allocate different types. Each object must still have its own type. */

struct s { struct s *next; long v; };
struct t { long v; struct t *next; };

#define noinline __attribute__((noinline))

static void *checked(void *obj)
{
	if (!obj) abort();
	return obj;
}
static noinline void check(void *obj, _Bool is_s)
{
	struct uniqtype *u = __liballocs_get_alloc_type(obj);
	assert(u);
	assert(0 == strcmp(NAME_FOR_UNIQTYPE(u), is_s ? "__ARR_s" : "__ARR_t"));
}

noinline void *xmalloc(size_t size) { return checked(malloc(size)); }

static noinline void *branches(_Bool is_s)
{
	void *obj;
	if (is_s) obj = malloc(sizeof (struct s));
	else obj = malloc(sizeof (struct t));
	return checked(obj);
}
static noinline void *zeroed(_Bool is_s, size_t n)
{
	void *obj;
	if (is_s) obj = calloc(n, sizeof (struct s));
	else obj = calloc(n, sizeof (struct t));
	return checked(obj);
}
static noinline void *resized(_Bool is_s, void *old, size_t n)
{
	void *obj;
	if (is_s) obj = realloc(old, n * sizeof (struct s));
	else obj = realloc(old, n * sizeof (struct t));
	return checked(obj);
}
static noinline void *wrapped(_Bool is_s)
{
	void *obj;
	if (is_s) obj = xmalloc(sizeof (struct s));
	else obj = xmalloc(sizeof (struct t));
	return checked(obj);
}
static noinline void *indirect(_Bool is_s, void *(*allocate)(size_t))
{
	void *obj;
	if (is_s) obj = allocate(sizeof (struct s));
	else obj = allocate(sizeof (struct t));
	return checked(obj);
}
static noinline void looped(void **objs, int n)
{
	for (int i = 0; i < n; ++i)
	{
		if (i & 1) objs[i] = malloc(sizeof (struct s));
		else objs[i] = malloc(sizeof (struct t));
	}
}

static inline struct s *new_s(void)
{
	struct s *obj = malloc(sizeof *obj);
	return checked(obj);
}
static inline struct t *new_t(void)
{
	struct t *obj = malloc(sizeof *obj);
	return checked(obj);
}
static noinline void *inlined(_Bool is_s) { return is_s ? (void*) new_s() : (void*) new_t(); }

/* these can become one function */
static noinline struct s *new_ss(int n)
{
	struct s *objs = malloc(n * sizeof *objs);
	return checked(objs);
}
static noinline struct t *new_ts(int n)
{
	struct t *objs = malloc(n * sizeof *objs);
	return checked(objs);
}

int main(int argc, char **argv)
{
	void *objs[4];
	for (int is_s = 0; is_s < 2; ++is_s)
	{
		check(branches(is_s), is_s);
		check(zeroed(is_s, argc), is_s);
		check(resized(is_s, NULL, argc), is_s);
		check(wrapped(is_s), is_s);
		check(indirect(is_s, malloc), is_s);
		check(inlined(is_s), is_s);
	}
	looped(objs, 4);
	for (int i = 0; i < 4; ++i) check(objs[i], i & 1);
	check(new_ss(argc), 1);
	check(new_ts(argc), 0);
	return 0;
}
