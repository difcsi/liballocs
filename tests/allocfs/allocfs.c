#define _GNU_SOURCE
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <dlfcn.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include "liballocs.h"
#include "allocmeta.h"
#include "allocfs.h"

static int in_data[4] = { 1, 2, 3, 4 };

static __typeof__(__liballocs_fs_lookup) *lookup;
static __typeof__(__liballocs_fs_getattr) *getattr;
static __typeof__(__liballocs_fs_readdir) *readdir;
static __typeof__(__liballocs_fs_read) *read_text;
static __typeof__(__liballocs_fs_data) *data;

static const struct allocfs_node root = { .kind = ALLOCFS_ROOT };

static int find_from(struct allocfs_node from, const char *path, struct allocfs_node *out)
{
	struct allocfs_node nodes[32] = { from };
	unsigned n = 0;
	char copy[512];
	assert(strlen(path) < sizeof copy);
	strcpy(copy, path);
	for (char *name = strtok(copy, "/"); name; name = strtok(NULL, "/"))
	{
		if (0 == strcmp(name, "..")) { assert(n > 0); --n; continue; }
		assert(n < 31);
		int ret = lookup(nodes[n], name, &nodes[n + 1]);
		if (ret) return ret;
		++n;
	}
	*out = nodes[n];
	return 0;
}
static _Bool same(struct allocfs_node n1, struct allocfs_node n2)
{
	return n1.addr == n2.addr && n1.kind == n2.kind && n1.depth == n2.depth;
}
static int find(const char *path, struct allocfs_node *out)
{
	return find_from(root, path, out);
}

struct listing
{
	struct allocfs_node nodes[10000];
	char names[10000][256];
	unsigned n;
	unsigned long last_cookie;
	unsigned room; /* for this call */
};
static int list_cb(void *arg, const char *name, struct allocfs_node node, unsigned long cookie)
{
	struct listing *l = arg;
	if (!l->room) return 1;
	--l->room;
	assert(cookie > l->last_cookie);
	l->last_cookie = cookie;
	assert(l->n < sizeof l->nodes / sizeof l->nodes[0]);
	assert(strlen(name) < sizeof l->names[0]);
	strcpy(l->names[l->n], name);
	l->nodes[l->n++] = node;
	return 0;
}
static struct listing *list(struct allocfs_node dir, unsigned per_call)
{
	static struct listing l;
	unsigned n_before;
	l.n = 0;
	l.last_cookie = 0;
	do
	{
		n_before = l.n;
		l.room = per_call;
		assert(0 == readdir(dir, l.last_cookie, list_cb, &l));
	} while (l.n != n_before);
	return &l;
}

/* The innermost allocation at addr. */
static struct allocfs_node descend(const void *addr)
{
	struct allocfs_node cur;
	assert(0 == find("tree", &cur));
	_Bool deeper;
	do
	{
		struct listing *l = list(cur, 100);
		deeper = 0;
		for (unsigned i = 0; i < l->n; ++i)
		{
			if (l->nodes[i].kind != ALLOCFS_ALLOC || l->nodes[i].addr > (unsigned long) addr) continue;
			cur = l->nodes[i];
			deeper = 1;
		}
	} while (deeper);
	return cur;
}

static const char *text(struct allocfs_node dir, const char *name)
{
	static char buf[1024];
	struct allocfs_node n;
	assert(0 == find_from(dir, name, &n));
	long len = read_text(n, buf, sizeof buf - 1, 0);
	assert(len > 1 && buf[len - 1] == '\n');
	buf[len] = '\0';
	struct allocfs_attr a;
	assert(0 == getattr(n, &a));
	assert(a.mode == (S_IFREG|0400));
	assert(a.size == len);
	char tail[2];
	assert(2 == read_text(n, tail, 2, len - 2) && 0 == memcmp(tail, buf + len - 2, 2));
	assert(0 == read_text(n, tail, 2, len));
	return buf;
}

static void check(struct allocfs_node dir, const void *addr, unsigned long size)
{
	struct allocfs_attr a;
	assert(dir.addr == (unsigned long) addr);
	assert(0 == getattr(dir, &a) && a.mode == (S_IFDIR|0500));
	assert(strtoul(text(dir, "size"), NULL, 10) == size);
	struct allocfs_node d;
	const void *where;
	assert(0 == lookup(dir, "data", &d));
	assert(0 == getattr(d, &a) && a.mode == (S_IFREG|0400) && a.size == size);
	assert(data(d, size + 1, 0, &where) == size && where == addr);
	assert(data(d, 4, size - 1, &where) == 1 && where == (char*) addr + size - 1);
	assert(data(d, 4, size, &where) == 0);
}

/* Where the link leads, from the directory that it is in. */
static struct allocfs_node follow(const char *dir, const char *name)
{
	char path[512], target[400];
	struct allocfs_node n;
	struct allocfs_attr a;
	snprintf(path, sizeof path, "%s/%s", dir, name);
	assert(0 == find(path, &n));
	long len = read_text(n, target, sizeof target - 1, 0);
	assert(len > 0);
	target[len] = '\0';
	assert(0 == getattr(n, &a) && a.mode == (S_IFLNK|0777) && a.size == len);
	snprintf(path, sizeof path, "%s/%s", dir, target);
	assert(0 == find(path, &n));
	return n;
}

static int *first(void)
{
	static int same_name = 1;
	return &same_name;
}
int *second(void);

static void check_no_data(struct allocfs_node dir, unsigned long size)
{
	struct allocfs_node n;
	struct allocfs_attr a;
	const void *where;
	assert(strtoul(text(dir, "size"), NULL, 10) == size);
	assert(-ENOENT == lookup(dir, "data", &n));
	n = dir;
	n.kind = ALLOCFS_DATA;
	assert(-ENOENT == getattr(n, &a));
	assert(-ENOENT == data(n, 1, 0, &where));
	struct listing *l = list(dir, 100);
	for (unsigned i = 0; i < l->n; ++i) assert(l->nodes[i].kind != ALLOCFS_DATA);
}

struct mappings { void *begin[1000]; unsigned n; };
static int mapping_cb(struct big_allocation *b, void *obj, struct uniqtype *t, const void *allocsite,
	struct alloc_tree_link *link, void *arg)
{
	struct mappings *m = arg;
	assert(m->n < 1000);
	m->begin[m->n++] = obj;
	return 0;
}

/* Every malloc chunk is listed once. */
static void test_all_chunks(void)
{
	struct allocfs_node n;
	static void *many[200];
	for (int i = 0; i < 200; ++i) many[i] = malloc(40);
	assert(0 == find("malloc", &n));
	struct listing *l = list(n, 3);
	for (int i = 0; i < 200; ++i)
	{
		unsigned times = 0;
		for (unsigned j = 0; j < l->n; ++j) times += (l->nodes[j].addr == (unsigned long) many[i]);
		assert(times == 1);
	}
	for (int i = 0; i < 200; ++i) free(many[i]);
}

static void test_static(void)
{
	struct allocfs_node dir = descend(in_data);
	check(dir, in_data, sizeof in_data);
	assert(0 == strcmp(text(dir, "size"), "16\n"));
	assert(0 == strncmp(text(dir, "type"), "int", 3));
	assert(strstr(text(dir, "type"), "[4]"));
	assert(same(follow("static/allocfs", "in_data"), dir));

	/* two static variables with one name */
	char name[32];
	struct allocfs_node n;
	int *same_names[2] = { first(), second() };
	int lower = same_names[1] < same_names[0];
	snprintf(name, sizeof name, "same_name.%lx", (unsigned long) same_names[!lower]);
	assert(same(follow("static/allocfs", "same_name"), descend(same_names[lower])));
	assert(same(follow("static/allocfs", name), descend(same_names[!lower])));
	assert(0 == find("static/allocfs", &n));
	struct listing *l = list(n, 3);
	unsigned n_plain = 0, n_long = 0, n_in_data = 0;
	for (unsigned i = 0; i < l->n; ++i)
	{
		n_plain += (0 == strcmp(l->names[i], "same_name"));
		n_long += (0 == strcmp(l->names[i], name));
		n_in_data += (0 == strcmp(l->names[i], "in_data"));
	}
	assert(n_plain == 1 && n_long == 1 && n_in_data == 1);

	/* another library's variable of that name */
	void *lib = dlopen("./libthird.so", RTLD_NOW);
	assert(lib);
	int *third = ((int *(*)(void)) dlsym(lib, "third"))();
	char path[64];
	assert(same(follow("static/libthird.so", "same_name"), descend(third)));
	snprintf(path, sizeof path, "static/libthird.so/%s", name);
	assert(-ENOENT == find(path, &n));
	snprintf(path, sizeof path, "static/allocfs/same_name.%lx", (unsigned long) third);
	assert(-ENOENT == find(path, &n));
}

static void test_top_level(void)
{
	struct allocfs_node n, tree;
	char path[64];
	assert(0 == find("tree", &tree));
	static struct mappings m;
	struct alloc_tree_pos top = { NULL, 0 };
	struct listing *l = list(tree, 3);
	assert(0 == __liballocs_walk_allocations(&top, mapping_cb, &m, NULL, NULL));
	assert(m.n > 1 && l->n == m.n);
	for (unsigned i = 0; i < m.n; ++i)
	{
		assert(l->nodes[i].addr == (unsigned long) m.begin[i] && l->nodes[i].addr < 1ul<<47);
		snprintf(path, sizeof path, "tree/%lx", l->nodes[i].addr);
		assert(0 == find(path, &n) && same(n, l->nodes[i]));
	}

	static struct listing none;
	none.room = 1;
	assert(0 == readdir(tree, -1ul, list_cb, &none) && none.n == 0);
	assert(0 == readdir(n, -1ul, list_cb, &none) && none.n == 0);
}

/* Somewhere with a free page on either side. */
static char *find_room(size_t size)
{
	char *area = mmap(NULL, size + 2 * 4096, PROT_NONE, MAP_PRIVATE|MAP_ANONYMOUS, -1, 0);
	assert(area != MAP_FAILED);
	assert(0 == munmap(area, size + 2 * 4096));
	return area + 4096;
}

/* A region that grows. */
static void test_growth(void)
{
	size_t sz = 4 * 4096;
	char *room = find_room(2 * sz);
	struct allocfs_node dir, n;
	struct allocfs_attr a;
	char path[64];
	char *region = mmap(room, sz, PROT_READ|PROT_WRITE,
		MAP_PRIVATE|MAP_ANONYMOUS|MAP_FIXED_NOREPLACE, -1, 0);
	assert(region == room);
	snprintf(path, sizeof path, "tree/%lx", (unsigned long) region);
	assert(0 == find(path, &dir));
	check(dir, region, sz);
	assert(region + sz == mmap(region + sz, sz, PROT_READ|PROT_WRITE,
		MAP_PRIVATE|MAP_ANONYMOUS|MAP_FIXED_NOREPLACE, -1, 0));
	check(dir, region, 2 * sz);
	assert(0 == find(path, &n) && same(n, dir));

	/* only one name leads to an entry */
	static const char *const formats[] = { "tree/0x%lx", "tree/0%lx", "tree/%lX", "tree/+%lx", "tree/%lxg",
		"tree/1%016lx" };
	for (int i = 0; i < 6; ++i)
	{
		snprintf(path, sizeof path, formats[i], (unsigned long) region);
		assert(-ENOENT == find(path, &n));
	}
	assert(-ENOENT == find("tree/ffffffffffffffff", &n));
	assert(-ENOENT == find("nothing", &n));
	assert(-ENOENT == find("static/allocfs/nothing", &n));
	assert(0 == munmap(region, 2 * sz));
	assert(-ENOENT == getattr(dir, &a));
}

/* Reading a device can have effects. Try one alone, over the start of a reservation, and in its middle. */
static void test_device(void)
{
	size_t sz = 4 * 4096;
	char *room = find_room(sz);
	struct allocfs_node dir;
	char path[64];
	int fd = open("/dev/zero", O_RDWR);
	assert(fd != -1);
	char *dev = mmap(room, 4096, PROT_READ, MAP_PRIVATE|MAP_FIXED_NOREPLACE, fd, 0);
	assert(dev == room);
	check_no_data(descend(dev), 4096);
	assert(3 == list(descend(dev), 1)->n);
	assert(0 == munmap(dev, 4096));
	snprintf(path, sizeof path, "tree/%lx", (unsigned long) dev);
	for (int pages_before = 0; pages_before < 3; pages_before += 2)
	{
		char *region = mmap(room, sz, PROT_READ|PROT_WRITE,
			MAP_PRIVATE|MAP_ANONYMOUS|MAP_FIXED_NOREPLACE, -1, 0);
		assert(region == room);
		assert(0 == find(path, &dir));
		check(dir, region, sz);
		dev = region + pages_before * 4096;
		assert(dev == mmap(dev, 4096, PROT_READ, MAP_SHARED|MAP_FIXED, fd, 0));
		check_no_data(dir, sz);
		if (pages_before) check_no_data(descend(dev), 4096);
		assert(0 == munmap(region, sz));
	}
}

int main(void)
{
#define GET(var, name) assert((var = dlsym(RTLD_DEFAULT, name)))
	GET(lookup, "__liballocs_fs_lookup");
	GET(getattr, "__liballocs_fs_getattr");
	GET(readdir, "__liballocs_fs_readdir");
	GET(read_text, "__liballocs_fs_read");
	GET(data, "__liballocs_fs_data");
	struct allocfs_node n;
	struct allocfs_attr a;
	const void *where;
	char path[64], buf[16];

	/* a malloc chunk */
	int *volatile chunk = malloc(12 * sizeof (int));
	struct allocfs_node dir = descend(chunk);
	check(dir, chunk, 48);
	assert(0 == strcmp(text(dir, "size"), "48\n"));
	assert(0 == strncmp(text(dir, "type"), "int", 3));
	assert(strstr(text(dir, "type"), "[12]"));
	assert(strstr(text(dir, "site"), "`main+"));
	/* the same once its type has been looked up */
	assert(__liballocs_get_alloc_type(chunk));
	assert(strstr(text(dir, "type"), "[12]"));
	assert(strstr(text(dir, "site"), "`main+"));

	char name[32];
	snprintf(name, sizeof name, "%lx", (unsigned long) chunk);
	snprintf(path, sizeof path, "malloc/%s", name);
	struct allocfs_node link;
	assert(0 == find(path, &link));
	assert(same(follow("malloc", name), dir));

	/* gone */
	static const char *const files[] = { "type", "size", "site", "data" };
	struct allocfs_node nodes[4];
	for (int i = 0; i < 4; ++i) assert(0 == lookup(dir, files[i], &nodes[i]));
	free(chunk);
	assert(-ENOENT == getattr(dir, &a));
	assert(-ENOENT == lookup(dir, "size", &n));
	assert(-ENOENT == readdir(dir, 0, list_cb, NULL));
	for (int i = 0; i < 4; ++i) assert(-ENOENT == getattr(nodes[i], &a));
	for (int i = 0; i < 3; ++i) assert(-ENOENT == read_text(nodes[i], buf, sizeof buf, 0));
	assert(-ENOENT == data(nodes[3], 1, 0, &where));
	assert(-ENOENT == find(path, &n));
	assert(-ENOENT == getattr(link, &a));
	assert(-ENOENT == read_text(link, buf, sizeof buf, 0));

	/* a chunk so big that it is a region */
	int *volatile big = malloc(50000 * sizeof (int));
	dir = descend(big);
	check(dir, big, 50000 * sizeof (int));
	assert(strstr(text(dir, "type"), "[50000]"));
	snprintf(name, sizeof name, "%lx", (unsigned long) big);
	assert(same(follow("malloc", name), dir));
	free(big);

	test_all_chunks();
	test_static();
	test_top_level();
	test_growth();
	test_device();
	return 0;
}
