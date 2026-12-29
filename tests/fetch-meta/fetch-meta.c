#include <string.h>
#include "liballocs.h"

extern struct fetched fetched_global;

int main(void)
{
	struct uniqtype *u = __liballocs_get_alloc_type(&fetched_global);
	assert(u);
	assert(0 == strcmp(UNIQTYPE_NAME(u), "fetched"));
	return 0;
}
