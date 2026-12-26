#include <stdlib.h>

struct NODE { long a, b; };

void *make_node(void)
{
	struct NODE *n = malloc(sizeof (struct NODE));
	if (n) n->a = 1; /* no tail call: we want a site in this file */
	return n;
}
