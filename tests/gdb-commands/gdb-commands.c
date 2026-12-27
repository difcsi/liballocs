#include <stdlib.h>
#include <string.h>
#include <alloca.h>

/* check.py stops this program in stop() and asks the gdb commands about
 * these objects. Only one allocation per line, please. */
struct node { int key; struct node *next; double w[4]; };
union num { int i; float f; };
int glob[10];
unsigned long big[2];

__attribute__((noinline)) void stop(void) { __asm__ volatile ("" : : : "memory"); }

__attribute__((noinline)) void plain(void)
{
	struct node loc;
	memset(&loc, 0, sizeof loc);
	stop();
}

__attribute__((noinline)) void withalloca(int n)
{
	struct node loc;
	memset(&loc, 0, sizeof loc);
	int *a = alloca(n * sizeof (int));
	a[0] = 1;
	stop();
}

int main(void)
{
	struct node *n = malloc(3 * sizeof (struct node));
	int *a = alloca(12 * sizeof (int));
	union num *u = malloc(sizeof (union num));
	char *freed = malloc(64);
	a[0] = big[0] = glob[0] = u->i = n[0].key = freed[0] = 0;
	free(freed);
	stop();
	plain();
	withalloca(12);
	free(u);
	free(n);
	return 0;
}
