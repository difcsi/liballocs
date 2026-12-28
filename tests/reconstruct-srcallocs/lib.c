#include <stdlib.h>
#include <string.h>

#define NEW_ARRAY(type, n) ((type *) malloc((n) * sizeof (type)))

struct item
{
	int a;
	double b;
};

typedef struct
{
	long first;
	char *second;
} pair_t;

void *make_items(int n)
{
	return NEW_ARRAY(struct item, n);
}

void *make_pair(void)
{
	pair_t *p = calloc(1, sizeof *p);
	return p;
}

char *make_text(const char *s)
{
	char *copy = malloc(strlen(s) + 1);
	return copy ? strcpy(copy, s) : NULL;
}
