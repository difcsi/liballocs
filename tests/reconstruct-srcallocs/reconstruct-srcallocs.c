#include <string.h>
#include "liballocs.h"

void *make_items(int n);
void *make_pair(void);
char *make_text(const char *s);

static const char *element_name(void *obj)
{
	struct uniqtype *u = __liballocs_get_alloc_type(obj);
	assert(u);
	return UNIQTYPE_NAME(UNIQTYPE_IS_ARRAY_TYPE(u) ? UNIQTYPE_ARRAY_ELEMENT_TYPE(u) : u);
}

static _Bool is_untyped(void *obj)
{
	return 0 == strcmp(element_name(obj), "__uninterpreted_byte");
}

int main(void)
{
	assert(0 == strcmp(element_name(make_items(3)), "item"));
	assert(0 == strcmp(element_name(make_pair()), "pair_t"));
	assert(is_untyped(make_text("abc")));
	return 0;
}
