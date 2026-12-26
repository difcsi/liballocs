#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <assert.h>
#include <dlfcn.h>
#include <link.h>
#include <sys/mman.h>
#include "liballocs.h"

typedef void *make_fn(void);

static char *expected; /* an address in the file being unloaded */
static unsigned ncalls;
static const char *last_begin, *last_end;

static void on_unload(const void *begin, const void *end)
{
	/* meta-DSOs may come and go too */
	if ((char*) begin > expected || (char*) end <= expected) return;
	++ncalls;
	last_begin = begin;
	last_end = end;
	/* If the munmap had been done, others could have the address by now
	 * and we would crash here. */
	assert(0 == memcmp(begin, "\177ELF", 4));
}

static void *load(const char *path, make_fn **out_make)
{
	void *handle = dlopen(path, RTLD_NOW);
	if (!handle) { fprintf(stderr, "%s\n", dlerror()); abort(); }
	*out_make = dlsym(handle, "make_node");
	assert(*out_make);
	return handle;
}

static char *end_of(void *handle)
{
	char *base = (char*) ((struct link_map *) handle)->l_addr;
	ElfW(Ehdr) *ehdr = (ElfW(Ehdr) *) base;
	ElfW(Phdr) *phdrs = (ElfW(Phdr) *) (base + ehdr->e_phoff);
	uintptr_t end = 0;
	for (int i = 0; i < ehdr->e_phnum; ++i)
	{
		if (phdrs[i].p_type == PT_LOAD) end = phdrs[i].p_vaddr + phdrs[i].p_memsz;
	}
	return base + ((end + 4095) & ~4095ul);
}

static void unload(void *handle, make_fn *make)
{
	char *begin = (char*) ((struct link_map *) handle)->l_addr;
	char *end = end_of(handle);
	expected = (char*) make;
	ncalls = 0;
	int ret = dlclose(handle);
	assert(ret == 0);
	assert(ncalls == 1);
	assert(last_begin == begin);
	assert(last_end == end);
	/* it really went */
	assert(msync(begin, 4096, MS_ASYNC) == -1);
}

static void check_type(void *obj, const char *name)
{
	struct uniqtype *t = __liballocs_get_alloc_type(obj);
	assert(t);
	if (UNIQTYPE_IS_ARRAY_TYPE(t)) t = UNIQTYPE_ARRAY_ELEMENT_TYPE(t);
	printf("%s: %s\n", name, NAME_FOR_UNIQTYPE(t));
	assert(0 == strcmp(NAME_FOR_UNIQTYPE(t), name));
}

int main(void)
{
	make_fn *first, *other;
	_Bool registered = __liballocs_register_file_unload_callback(on_unload);
	assert(registered);

	void *handle = load("./libfirst.so", &first);
	check_type(first(), "first");
	unload(handle, first);

	/* Another file in the same place gets a call of its own. */
	handle = load("./libother.so", &other);
	assert(other == first);
	check_type(other(), "other");
	size_t size = end_of(handle) - (char*) ((struct link_map *) handle)->l_addr;
	unload(handle, other);

	/* A guard region after a file joins its mapping sequence, which then survives
	 * the file's munmap. Get the file loaded just below a mapping we can replace. */
	for (int i = 0; ; ++i)
	{
		assert(i < 10);
		char *above = mmap(NULL, size, PROT_READ, MAP_PRIVATE|MAP_ANONYMOUS, -1, 0);
		assert(above != MAP_FAILED);
		handle = load("./libother.so", &other);
		if (end_of(handle) == above)
		{
			munmap(above, size);
			void *guard = mmap(above, size, PROT_NONE,
				MAP_PRIVATE|MAP_ANONYMOUS|MAP_FIXED_NOREPLACE, -1, 0);
			assert(guard == above);
			unload(handle, other);
			break;
		}
		unload(handle, other);
	}

	return 0;
}
