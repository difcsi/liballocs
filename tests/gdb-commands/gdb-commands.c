#define _GNU_SOURCE
#include <stdlib.h>
#include <string.h>
#include <alloca.h>
#include <pthread.h>

/* check.py stops this program in stop() and asks the gdb commands about
 * these objects. Only one allocation per line, please. */
struct node { int key; struct node *next; double w[4]; };
union num { int i; float f; };
int glob[10];
unsigned long big[2];
struct wrap { int only; } wrapped;
volatile long ticks;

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

/* its locals are below sp, in the red zone (no array, or the stack protector
 * makes it call something) */
struct pair { long a, b; };
__attribute__((noinline)) long leaf(int x)
{
	struct pair loc;
	loc.a = loc.b = x;
	return loc.a + loc.b;
}

/* the return address of its last call is in the next function */
__attribute__((noinline,noreturn)) void aborts(void)
{
	struct node loc;
	memset(&loc, 0, sizeof loc);
	abort();
}

__attribute__((noinline)) int after_aborts(int x)
{
	float other[30];
	other[x] = x;
	stop();
	return other[x];
}

static void *spin(void *arg) { for (;;) ++ticks; return arg; }

int main(void)
{
	pthread_t spinner;
	pthread_create(&spinner, NULL, spin, NULL);
	struct node *n = malloc(3 * sizeof (struct node));
	int *a = alloca(12 * sizeof (int));
	union num *u = malloc(sizeof (union num));
	char *freed = malloc(64);
	struct node *one = malloc(sizeof (struct node));
	char *untyped = strdup("hello");
	a[0] = big[0] = glob[0] = u->i = n[0].key = one->key = wrapped.only = freed[0] = 0;
	free(freed);
	stop();
	plain();
	withalloca(12);
	leaf(1);
	free(untyped);
	free(one);
	free(u);
	free(n);
	aborts();
	return after_aborts(1);
}
