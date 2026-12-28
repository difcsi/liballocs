#define _GNU_SOURCE

#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <limits.h>
#include <link.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include "librunt.h"
#include "relf.h"
#include "liballocs.h"
#include "liballocs_private.h"
#include "allocfs.h"

#define TEXT_SIZE 512
#define LIBRARY_DEPTH 1 /* a library is directly in its mapping */
#define MAX_DEPTH 16 /* each level takes about 6 kB of stack */

static const char *const file_names[] = { "type", "size", "site", "data" };
#define NFILES (sizeof file_names / sizeof file_names[0])
static const char *const root_names[] = { "tree", "malloc", "static" };
#define NROOTS (sizeof root_names / sizeof root_names[0])

/* The caller holds the lock. */
static struct big_allocation *top_level_region(const void *addr)
{
	if ((uintptr_t) addr >= (uintptr_t) MAXIMUM_USER_ADDRESS) return NULL;
	struct big_allocation *b = BIDX(pageindex[PAGENUM(addr)]);
	while (b && BIDX(b->parent)) b = BIDX(b->parent);
	return b;
}
/* The regions that addr is in are counted from the outermost, which is 1. */
static unsigned count_regions_at(unsigned long addr)
{
	unsigned n = 0;
	if (!top_level_region((void*) addr)) return 0;
	for (struct big_allocation *b = __lookup_deepest_bigalloc((void*) addr); b; b = BIDX(b->parent)) ++n;
	return n;
}
static struct big_allocation *region_at(unsigned long addr, unsigned n)
{
	unsigned nregions = count_regions_at(addr);
	if (!n || nregions < n) return NULL;
	struct big_allocation *b = __lookup_deepest_bigalloc((void*) addr);
	for (; nregions > n; --nregions) b = BIDX(b->parent);
	return b;
}
static _Bool starts_with(const char *s, const char *prefix)
{
	return 0 == strncmp(s, prefix, strlen(prefix));
}
static _Bool is_device(struct big_allocation *b)
{
	struct mapping_sequence *seq = (b->allocated_by == &__mmap_allocator) ? b->allocator_private : NULL;
	if (!seq) return 0;
	if (seq->filename) return (starts_with(seq->filename, "/dev/") && !starts_with(seq->filename, "/dev/shm/"))
		|| starts_with(seq->filename, "/sys/") || starts_with(seq->filename, "anon_inode:");
	/* The name of a file mapped over anonymous memory is not recorded. */
	for (unsigned i = 0; i < seq->nused; ++i) if (!seq->mappings[i].is_anon) return 1;
	return 0;
}
static _Bool overlaps_device(struct big_allocation *b, unsigned long begin, unsigned long end)
{
	if (begin >= (unsigned long) b->end || end <= (unsigned long) b->begin) return 0;
	if (is_device(b)) return 1;
	for (struct big_allocation *c = BIDX(b->first_child); c; c = BIDX(c->next_sib))
	{
		if (overlaps_device(c, begin, end)) return 1;
	}
	return 0;
}

/* Not dladdr(): the thread that waits for us may hold ld.so's lock.
 * The caller holds ours, and munmap() takes it, so what is mapped stays mapped. */
struct loaded_object
{
	uintptr_t load_addr;
	uintptr_t begin;
	uintptr_t end;
	const ElfW(Phdr) *phdrs;
	unsigned nphdrs;
};
static _Bool find_loaded_object(const void *addr, struct loaded_object *out)
{
	struct big_allocation *top = top_level_region(addr);
	if (!top || top->allocated_by != &__mmap_allocator || is_device(top)) return 0;
	struct mapping_sequence *seq = top->allocator_private;
	if (!seq || !seq->filename || !seq->nused || seq->mappings[0].begin != top->begin
		|| !(seq->mappings[0].prot & PROT_READ)) return 0;
	unsigned long len = (char*) seq->mappings[0].end - (char*) seq->mappings[0].begin;
	const ElfW(Ehdr) *ehdr = top->begin;
	if (len < sizeof *ehdr || 0 != memcmp(ehdr->e_ident, ELFMAG, SELFMAG)
		|| ehdr->e_phentsize != sizeof (ElfW(Phdr)) || ehdr->e_phoff > len
		|| ehdr->e_phnum * sizeof (ElfW(Phdr)) > len - ehdr->e_phoff) return 0;
	out->phdrs = (const void*)((char*) top->begin + ehdr->e_phoff);
	out->nphdrs = ehdr->e_phnum;
	for (unsigned i = 0; i < out->nphdrs; ++i)
	{
		if (out->phdrs[i].p_type != PT_LOAD) continue;
		out->begin = (uintptr_t) top->begin;
		out->end = (uintptr_t) top->end;
		out->load_addr = (uintptr_t) top->begin - ROUND_DOWN(out->phdrs[i].p_vaddr, PAGE_SIZE);
		return 1;
	}
	return 0;
}
static _Bool is_readable(const struct loaded_object *o, const void *begin, unsigned long size)
{
	uintptr_t vaddr = (uintptr_t) begin - o->load_addr;
	if ((uintptr_t) begin < o->begin || (uintptr_t) begin > o->end || size > o->end - (uintptr_t) begin) return 0;
	for (unsigned i = 0; i < o->nphdrs; ++i)
	{
		const ElfW(Phdr) *ph = &o->phdrs[i];
		if (ph->p_type == PT_LOAD && (ph->p_flags & PF_R) && vaddr >= ph->p_vaddr
			&& vaddr - ph->p_vaddr <= ph->p_memsz
			&& size <= ph->p_memsz - (vaddr - ph->p_vaddr)) return 1;
	}
	return 0;
}

struct symbols
{
	uintptr_t load_addr;
	const ElfW(Sym) *syms;
	unsigned long nsyms;
	const char *strs;
	unsigned long strs_size;
};
static unsigned long count_by_gnu_hash(const struct loaded_object *o, const ElfW(Word) *hash)
{
	if (!is_readable(o, hash, 4 * sizeof *hash)) return 0;
	unsigned long nbuckets = hash[0], first_hashed = hash[1];
	const ElfW(Word) *buckets = (const void*)((const ElfW(Addr) *) &hash[4] + hash[2]);
	if (!is_readable(o, buckets, nbuckets * sizeof *buckets)) return 0;
	unsigned long last = 0;
	for (unsigned long i = 0; i < nbuckets; ++i) if (buckets[i] > last) last = buckets[i];
	if (last < first_hashed) return first_hashed;
	const ElfW(Word) *chain = &buckets[nbuckets + last - first_hashed];
	for (; is_readable(o, chain, sizeof *chain); ++chain, ++last) if (*chain & 1) return last + 1;
	return 0;
}
static _Bool get_dynamic_symbols(const void *addr, struct symbols *out)
{
	struct loaded_object o;
	if (!find_loaded_object(addr, &o)) return 0;
	const ElfW(Dyn) *dyn = NULL;
	unsigned long ndyn = 0;
	for (unsigned i = 0; i < o.nphdrs; ++i)
	{
		if (o.phdrs[i].p_type != PT_DYNAMIC) continue;
		dyn = (const void*)(o.load_addr + o.phdrs[i].p_vaddr);
		ndyn = o.phdrs[i].p_memsz / sizeof *dyn;
	}
	if (!dyn || !is_readable(&o, dyn, ndyn * sizeof *dyn)) return 0;
	const ElfW(Word) *hash = NULL, *gnu_hash = NULL;
	*out = (struct symbols) { .load_addr = o.load_addr };
	for (unsigned long i = 0; i < ndyn && dyn[i].d_tag != DT_NULL; ++i)
	{
		uintptr_t val = dyn[i].d_un.d_val;
		/* ld.so has relocated these, but not always */
		const void *ptr = (const void*)(val < o.load_addr ? o.load_addr + val : val);
		switch (dyn[i].d_tag)
		{
			case DT_SYMTAB:   out->syms = ptr; break;
			case DT_STRTAB:   out->strs = ptr; break;
			case DT_STRSZ:    out->strs_size = val; break;
			case DT_HASH:     hash = ptr; break;
			case DT_GNU_HASH: gnu_hash = ptr; break;
		}
	}
	if (hash) out->nsyms = is_readable(&o, hash, 2 * sizeof *hash) ? hash[1] : 0;
	else if (gnu_hash) out->nsyms = count_by_gnu_hash(&o, gnu_hash);
	return out->syms && out->strs && is_readable(&o, out->syms, out->nsyms * sizeof *out->syms)
		&& is_readable(&o, out->strs, out->strs_size);
}
/* The full table, which has the static functions too. */
static _Bool get_static_symbols(const struct file_metadata *fm, struct symbols *out)
{
	if (!fm->symtab || !fm->strtab || !fm->shdrs) return 0;
	*out = (struct symbols) {
		.load_addr = fm->l->l_addr,
		.syms = fm->symtab,
		.nsyms = fm->shdrs[fm->symtabndx].sh_size / sizeof *out->syms,
		.strs = (const char*) fm->strtab,
		.strs_size = fm->shdrs[fm->strtabndx].sh_size
	};
	return 1;
}
/* The name is good for as long as the caller holds the lock. */
static const char *symbol_containing(const struct symbols *s, const void *addr, const void **out_begin)
{
	uintptr_t vaddr = (uintptr_t) addr - s->load_addr;
	for (const ElfW(Sym) *sym = s->syms; sym != s->syms + s->nsyms; ++sym)
	{
		if (vaddr < sym->st_value || vaddr - sym->st_value >= sym->st_size) continue;
		*out_begin = (const void*)(s->load_addr + sym->st_value);
		unsigned long name = sym->st_name;
		return (name < s->strs_size && memchr(s->strs + name, '\0', s->strs_size - name))
			? s->strs + name : NULL;
	}
	return NULL;
}

static _Bool can_read_type(const struct uniqtype *t, unsigned nrelated)
{
	struct loaded_object o;
	return t && find_loaded_object(t, &o)
		&& is_readable(&o, t, offsetof(struct uniqtype, related) + nrelated * sizeof t->related[0]);
}
/* As __liballocs_uniqtype_name() would say, or NULL. */
static const char *type_name(const struct uniqtype *t)
{
	struct symbols s;
	const void *begin;
	/* Aliases without the code have size 1. */
	const char *name = get_dynamic_symbols(t, &s) ? symbol_containing(&s, (char*) t + 1, &begin) : NULL;
	if (!name || begin != t) return NULL;
	if (0 == strncmp(name, "__uniqtype__", sizeof "__uniqtype__" - 1)) return name + sizeof "__uniqtype__" - 1;
	if (0 == strncmp(name, "__uniqtype_", sizeof "__uniqtype_" - 1))
	{
		size_t prefix_len = sizeof "__uniqtype_" - 1 + /* code + underscore */ 9;
		return strlen(name) > prefix_len ? name + prefix_len : NULL;
	}
	return name;
}

struct container
{
	struct alloc_tree_pos pos;
	const struct allocator *suballocator;
	_Bool is_malloc;
};
/* The caller holds the lock. */
static void get_container(struct alloc_tree_pos pos, struct container *out)
{
	*out = (struct container) { .pos = pos };
	if (!pos.bigalloc_or_uniqtype || !__liballocs_pos_is_live(&pos)) return;
	out->suballocator = BOU_BIGALLOC(pos.bigalloc_or_uniqtype)->suballocator;
	out->is_malloc = out->suballocator && out->suballocator->free;
}
/* Of which kind is the entry outside tree/ for this allocation? 0 if it has none. */
static unsigned char kind_outside_tree(const struct container *c, const void *obj, struct big_allocation *b)
{
	const struct allocator *allocated_by = c->suballocator;
	if (b)
	{
		__liballocs_lock();
		allocated_by = (BIGALLOC_IN_USE(b) && b->begin == obj) ? b->allocated_by : NULL;
		__liballocs_unlock();
	}
	if (b && allocated_by == &__static_file_allocator) return ALLOCFS_LIBRARY;
	if (!b && allocated_by == &__static_symbol_allocator) return ALLOCFS_STATIC_LINK;
	return (c->is_malloc && allocated_by == c->suballocator) ? ALLOCFS_MALLOC_LINK : 0;
}

struct entry
{
	unsigned long addr;
	unsigned long size;
	struct big_allocation *b; /* null if nothing can be inside */
	const struct uniqtype *t;
	const void *site;
	struct container in;
	unsigned char kind_outside_tree;
	_Bool found;
};
static int find_cb(struct big_allocation *maybe_the_allocation, void *obj, struct uniqtype *t,
	const void *allocsite, struct alloc_tree_link *link, void *arg)
{
	struct entry *e = arg;
	if ((unsigned long) obj != e->addr) return 0;
	e->size = link->containee_end ? (char*) link->containee_end - (char*) obj : 0;
	e->b = maybe_the_allocation;
	e->t = t;
	e->site = allocsite;
	e->kind_outside_tree = kind_outside_tree(&e->in, obj, maybe_the_allocation);
	e->found = 1;
	return 1;
}
static int find_entry(unsigned long addr, unsigned depth, struct entry *e)
{
	*e = (struct entry) { .addr = addr };
	__liballocs_lock();
	struct big_allocation *container = region_at(addr, depth);
	struct alloc_tree_pos pos = { container ? container->begin : NULL, (uintptr_t) container };
	get_container(pos, &e->in);
	__liballocs_unlock();
	if (depth && !container) return -ENOENT;
	__liballocs_walk_allocations(&pos, find_cb, e, (void*) addr, (void*)(addr + 1));
	return e->found ? 0 : -ENOENT;
}
/* Reading a device can have effects, and reading the run-time types' sparse file fills it. */
static _Bool has_data(const struct entry *e)
{
	__liballocs_lock();
	struct big_allocation *top = top_level_region((void*) e->addr);
	_Bool ret = top && top != top_level_region(__liballocs_rt_uniqtypes_base)
		&& !overlaps_device(top, e->addr, e->addr + (e->size ? e->size : 1));
	__liballocs_unlock();
	return ret;
}

static int print_type(const struct entry *e, char *buf)
{
	int ret = 0;
	__liballocs_lock();
	const struct uniqtype *t = e->t;
	if (!can_read_type(t, 0)) goto out;
	if (!UNIQTYPE_IS_ARRAY_TYPE(t))
	{
		const char *name = type_name(t);
		if (name) ret = snprintf(buf, TEXT_SIZE, "%s\n", name);
	}
	else if (can_read_type(t, 1))
	{
		const struct uniqtype *elem_t = UNIQTYPE_ARRAY_ELEMENT_TYPE(t);
		const char *name = can_read_type(elem_t, 0) ? type_name(elem_t) : NULL;
		unsigned long nelems = UNIQTYPE_ARRAY_LENGTH(t);
		if (!name) goto out;
		if (nelems == UNIQTYPE_ARRAY_LENGTH_UNBOUNDED)
		{
			nelems = (elem_t->pos_maxoff && UNIQTYPE_HAS_KNOWN_LENGTH(elem_t))
				? e->size / elem_t->pos_maxoff : 0;
		}
		ret = snprintf(buf, TEXT_SIZE, "%.*s[%lu]\n", TEXT_SIZE - 32, name, nelems);
	}
out:
	__liballocs_unlock();
	return ret;
}
/* As format_symbolic_address() would say. */
static int print_site(const struct entry *e, char *buf)
{
	int ret = 0;
	__liballocs_lock();
	struct file_metadata *fm = top_level_region(e->site) ? __static_file_allocator_metadata_by_addr(e->site) : NULL;
	if (fm)
	{
		struct symbols s;
		const void *begin;
		const char *name = get_dynamic_symbols(e->site, &s) ? symbol_containing(&s, e->site, &begin) : NULL;
		if (!name && get_static_symbols(fm, &s)) name = symbol_containing(&s, e->site, &begin);
		ret = snprintf(buf, TEXT_SIZE, "%s`%s+%p\n", fm->filename ? basename(fm->filename) : "unknown",
			name ?: "unknown", name ? (void*)((char*) e->site - (char*) begin) : NULL);
	}
	__liballocs_unlock();
	return ret;
}
static int print_link(struct allocfs_node node, char *buf)
{
	int len = snprintf(buf, TEXT_SIZE, node.kind == ALLOCFS_MALLOC_LINK ? "../tree" : "../../tree");
	__liballocs_lock();
	for (unsigned i = 1; i <= node.depth && len > 0 && len < TEXT_SIZE; ++i)
	{
		struct big_allocation *b = region_at(node.addr, i);
		if (b) len += snprintf(buf + len, TEXT_SIZE - len, "/%lx", (unsigned long) b->begin);
		else len = -ENOENT;
	}
	__liballocs_unlock();
	if (len < 0) return len;
	if (len < TEXT_SIZE) len += snprintf(buf + len, TEXT_SIZE - len, "/%lx", node.addr);
	return len < TEXT_SIZE ? len : -ENAMETOOLONG;
}
static long make_text(struct allocfs_node node, char *buf)
{
	struct entry e;
	int ret = find_entry(node.addr, node.depth, &e);
	if (ret) return ret;
	if (node.kind == ALLOCFS_MALLOC_LINK || node.kind == ALLOCFS_STATIC_LINK)
	{
		return e.kind_outside_tree == node.kind ? print_link(node, buf) : -ENOENT;
	}
	switch (node.kind)
	{
		case ALLOCFS_TYPE: ret = print_type(&e, buf); break;
		case ALLOCFS_SIZE: ret = snprintf(buf, TEXT_SIZE, "%lu\n", e.size); break;
		case ALLOCFS_SITE: ret = print_site(&e, buf); break;
	}
	if (ret <= 0) ret = snprintf(buf, TEXT_SIZE, "?\n");
	if (ret < TEXT_SIZE) return ret;
	buf[TEXT_SIZE - 2] = '\n';
	return TEXT_SIZE - 1;
}

/* The one name of an address is lower-case hex. 0 if this isn't one. */
static unsigned long parse_addr(const char *name)
{
	unsigned long addr = 0;
	if (*name == '0') return 0;
	for (const char *c = name; *c; ++c)
	{
		if (c - name == 2 * sizeof addr) return 0;
		if (*c >= '0' && *c <= '9') addr = addr << 4 | (*c - '0');
		else if (*c >= 'a' && *c <= 'f') addr = addr << 4 | (*c - 'a' + 10);
		else return 0;
	}
	return addr;
}

/* What malloc/, static/ and a library list lies anywhere below some region. */
struct subtree
{
	struct alloc_tree_pos root;
	unsigned depth; /* of what is directly in the root */
	unsigned char kind; /* of what is listed */
};
typedef int visit_t(void *arg, struct allocfs_node node);
struct descent
{
	struct container in;
	unsigned depth;
	unsigned char kind;
	visit_t *visit;
	void *arg;
};
static int descend_cb(struct big_allocation *maybe_the_allocation, void *obj, struct uniqtype *t,
	const void *allocsite, struct alloc_tree_link *link, void *arg);
static int descend(struct alloc_tree_pos pos, unsigned depth, unsigned long after, const struct descent *outer)
{
	if (depth > MAX_DEPTH) return 0;
	struct descent d = *outer;
	d.depth = depth;
	__liballocs_lock();
	get_container(pos, &d.in);
	__liballocs_unlock();
	if (d.kind == ALLOCFS_LIBRARY && d.in.is_malloc) return 0;
	return __liballocs_walk_allocations(&pos, descend_cb, &d, after ? (void*)(after + 1) : NULL, NULL);
}
static int descend_cb(struct big_allocation *maybe_the_allocation, void *obj, struct uniqtype *t,
	const void *allocsite, struct alloc_tree_link *link, void *arg)
{
	struct descent *d = arg;
	if (kind_outside_tree(&d->in, obj, maybe_the_allocation) == d->kind)
	{
		int ret = d->visit(d->arg, (struct allocfs_node) { (unsigned long) obj, d->kind, d->depth });
		if (ret) return ret;
	}
	if (!maybe_the_allocation || (d->kind == ALLOCFS_LIBRARY && d->depth == LIBRARY_DEPTH)) return 0;
	return descend((struct alloc_tree_pos) { obj, (uintptr_t) maybe_the_allocation }, d->depth + 1, 0, d);
}
static int find_subtree(struct allocfs_node dir, struct subtree *out)
{
	struct entry e;
	switch (dir.kind)
	{
		case ALLOCFS_MALLOC: *out = (struct subtree) { .kind = ALLOCFS_MALLOC_LINK }; return 0;
		case ALLOCFS_STATIC: *out = (struct subtree) { .kind = ALLOCFS_LIBRARY }; return 0;
		case ALLOCFS_LIBRARY:
			if (0 != find_entry(dir.addr, dir.depth, &e)
				|| e.kind_outside_tree != ALLOCFS_LIBRARY) return -ENOENT;
			*out = (struct subtree) { { (void*) dir.addr, (uintptr_t) e.b }, dir.depth + 1, ALLOCFS_STATIC_LINK };
			return 0;
		default: return -ENOTDIR;
	}
}
/* In address order, from behind 'after'. */
static int walk_subtree(const struct subtree *t, unsigned long after, visit_t *visit, void *arg)
{
	struct descent d = { .kind = t->kind, .visit = visit, .arg = arg };
	__liballocs_lock();
	unsigned depth = after ? count_regions_at(after) : 0;
	if ((uintptr_t) region_at(after, t->depth) != t->root.bigalloc_or_uniqtype) depth = 0;
	__liballocs_unlock();
	if (t->kind == ALLOCFS_LIBRARY && depth > LIBRARY_DEPTH) depth = LIBRARY_DEPTH;
	/* What is left of the regions that 'after' is in, innermost first. */
	for (; depth > t->depth; --depth)
	{
		__liballocs_lock();
		struct big_allocation *b = region_at(after, depth);
		struct alloc_tree_pos pos = { b ? b->begin : NULL, (uintptr_t) b };
		__liballocs_unlock();
		int ret = b ? descend(pos, depth, after, &d) : 0;
		if (ret) return ret;
	}
	return descend(t->root, t->depth, after, &d);
}

/* A name that is too long, or that a lower library or symbol has, gets the address added. */
#define NAME_SIZE (NAME_MAX + 2) /* one more than allowed, to notice longer ones */
static _Bool get_name(struct allocfs_node node, char *buf)
{
	buf[0] = '\0';
	if (node.kind == ALLOCFS_STATIC_LINK) static_symbol_name((void*) node.addr, buf, NAME_SIZE);
	else
	{
		__liballocs_lock();
		struct file_metadata *fm = top_level_region((void*) node.addr)
			? __static_file_allocator_metadata_by_addr((void*) node.addr) : NULL;
		if (fm && fm->filename) snprintf(buf, NAME_SIZE, "%s", basename(fm->filename));
		__liballocs_unlock();
	}
	return buf[0] && !strchr(buf, '/') && 0 != strcmp(buf, ".") && 0 != strcmp(buf, "..");
}
static void add_address(char *name, unsigned long addr)
{
	char suffix[2 * sizeof addr + 2];
	size_t suffix_len = snprintf(suffix, sizeof suffix, ".%lx", addr);
	size_t len = strlen(name);
	strcpy(name + (len > NAME_MAX - suffix_len ? NAME_MAX - suffix_len : len), suffix);
}
static unsigned long hash_name(const char *name)
{
	unsigned long hash = 0xcbf29ce484222325ul; /* FNV-1a */
	for (; *name; ++name) hash = (hash ^ (unsigned char) *name) * 0x100000001b3ul;
	return hash;
}

struct named_node
{
	struct allocfs_node node;
	unsigned long hash;
	_Bool needs_address;
};
struct name_batch
{
	struct named_node nodes[128];
	unsigned n;
};
#define NAME_BATCH (sizeof ((struct name_batch *) 0)->nodes / sizeof (struct named_node))
static int collect_names_cb(void *arg, struct allocfs_node node)
{
	struct name_batch *batch = arg;
	char name[NAME_SIZE];
	if (!get_name(node, name)) return 0;
	batch->nodes[batch->n++] = (struct named_node) { node, hash_name(name), strlen(name) > NAME_MAX };
	return batch->n == NAME_BATCH;
}
static int find_taken_names_cb(void *arg, struct allocfs_node node)
{
	struct name_batch *batch = arg;
	char name[NAME_SIZE];
	if (node.addr >= batch->nodes[batch->n - 1].node.addr) return 1;
	if (!get_name(node, name) || strlen(name) > NAME_MAX) return 0;
	unsigned long hash = hash_name(name);
	for (unsigned i = 0; i < batch->n; ++i)
	{
		struct named_node *n = &batch->nodes[i];
		if (n->hash == hash && n->node.addr > node.addr) n->needs_address = 1;
	}
	return 0;
}
static int find_first_named_cb(void *arg, struct allocfs_node node)
{
	struct named_node *wanted = arg;
	char name[NAME_SIZE];
	if (!get_name(node, name) || strlen(name) > NAME_MAX || hash_name(name) != wanted->hash) return 0;
	wanted->node = node;
	return 1;
}
static int find_first_cb(void *arg, struct allocfs_node node)
{
	*(struct allocfs_node *) arg = node;
	return 1;
}
static int lookup_name(const struct subtree *t, const char *name, struct allocfs_node *out)
{
	char found_name[NAME_SIZE];
	struct named_node first = { .hash = hash_name(name) };
	if (walk_subtree(t, 0, find_first_named_cb, &first)
		&& get_name(first.node, found_name) && 0 == strcmp(found_name, name))
	{
		*out = first.node;
		return 0;
	}
	const char *dot = strrchr(name, '.');
	unsigned long addr = dot ? parse_addr(dot + 1) : 0;
	struct allocfs_node node;
	if (!addr || !walk_subtree(t, addr - 1, find_first_cb, &node) || node.addr != addr
		|| !get_name(node, found_name)) return -ENOENT;
	if (strlen(found_name) <= NAME_MAX)
	{
		first = (struct named_node) { .hash = hash_name(found_name) };
		if (!walk_subtree(t, 0, find_first_named_cb, &first) || first.node.addr == addr) return -ENOENT;
	}
	add_address(found_name, addr);
	if (0 != strcmp(found_name, name)) return -ENOENT;
	*out = node;
	return 0;
}
static int readdir_names(const struct subtree *t, unsigned long after, allocfs_emit_t *emit, void *arg)
{
	struct name_batch batch;
	do
	{
		batch.n = 0;
		walk_subtree(t, after, collect_names_cb, &batch);
		if (batch.n) walk_subtree(t, 0, find_taken_names_cb, &batch);
		for (unsigned i = 0; i < batch.n; ++i)
		{
			char name[NAME_SIZE];
			after = batch.nodes[i].node.addr;
			if (!get_name(batch.nodes[i].node, name)) continue;
			if (batch.nodes[i].needs_address || strlen(name) > NAME_MAX) add_address(name, after);
			if (emit(arg, name, batch.nodes[i].node, after)) return 0;
		}
	} while (batch.n == NAME_BATCH);
	return 0;
}

__attribute__((visibility("protected")))
int __liballocs_fs_lookup(struct allocfs_node dir, const char *name, struct allocfs_node *out)
{
	struct entry e;
	int ret;
	if (dir.kind == ALLOCFS_ROOT)
	{
		for (unsigned i = 0; i < NROOTS; ++i)
		{
			if (0 != strcmp(name, root_names[i])) continue;
			*out = (struct allocfs_node) { .kind = ALLOCFS_TREE + i };
			return 0;
		}
		return -ENOENT;
	}
	if (dir.kind == ALLOCFS_STATIC || dir.kind == ALLOCFS_LIBRARY)
	{
		struct subtree t;
		ret = find_subtree(dir, &t);
		return ret ? ret : lookup_name(&t, name, out);
	}
	if (dir.kind != ALLOCFS_TREE && dir.kind != ALLOCFS_MALLOC && dir.kind != ALLOCFS_ALLOC) return -ENOTDIR;
	if (dir.kind == ALLOCFS_ALLOC) for (unsigned i = 0; i < NFILES; ++i)
	{
		if (0 != strcmp(name, file_names[i])) continue;
		ret = find_entry(dir.addr, dir.depth, &e);
		if (ret) return ret;
		if (ALLOCFS_TYPE + i == ALLOCFS_DATA && !has_data(&e)) return -ENOENT;
		*out = (struct allocfs_node) { dir.addr, ALLOCFS_TYPE + i, dir.depth };
		return 0;
	}
	unsigned long addr = parse_addr(name);
	if (!addr) return -ENOENT;
	if (dir.kind == ALLOCFS_MALLOC)
	{
		/* A chunk may begin where the one that it is in does. The outer one has the name. */
		for (unsigned depth = 1; ; ++depth)
		{
			ret = find_entry(addr, depth, &e);
			if (!e.in.pos.bigalloc_or_uniqtype) return -ENOENT;
			if (ret || e.kind_outside_tree != ALLOCFS_MALLOC_LINK) continue;
			*out = (struct allocfs_node) { addr, ALLOCFS_MALLOC_LINK, depth };
			return 0;
		}
	}
	unsigned depth = (dir.kind == ALLOCFS_TREE) ? 0 : dir.depth + 1;
	ret = find_entry(addr, depth, &e);
	if (ret) return ret;
	if ((unsigned long) e.in.pos.base != dir.addr) return -ENOENT;
	*out = (struct allocfs_node) { addr, ALLOCFS_ALLOC, depth };
	return 0;
}

__attribute__((visibility("protected")))
int __liballocs_fs_getattr(struct allocfs_node node, struct allocfs_attr *out)
{
	struct entry e;
	char buf[TEXT_SIZE];
	long ret;
	switch (node.kind)
	{
		case ALLOCFS_ROOT:
		case ALLOCFS_TREE:
		case ALLOCFS_MALLOC:
		case ALLOCFS_STATIC:
			*out = (struct allocfs_attr) { .mode = S_IFDIR|0500 };
			return 0;
		case ALLOCFS_LIBRARY:
		case ALLOCFS_ALLOC:
			ret = find_entry(node.addr, node.depth, &e);
			if (ret) return ret;
			if (node.kind == ALLOCFS_LIBRARY && e.kind_outside_tree != ALLOCFS_LIBRARY) return -ENOENT;
			*out = (struct allocfs_attr) { .mode = S_IFDIR|0500 };
			return 0;
		case ALLOCFS_TYPE:
		case ALLOCFS_SIZE:
		case ALLOCFS_SITE:
		case ALLOCFS_MALLOC_LINK:
		case ALLOCFS_STATIC_LINK:
			ret = make_text(node, buf);
			if (ret < 0) return ret;
			*out = (struct allocfs_attr) {
				.mode = node.kind < ALLOCFS_MALLOC_LINK ? S_IFREG|0400 : S_IFLNK|0777,
				.size = ret
			};
			return 0;
		case ALLOCFS_DATA:
			ret = find_entry(node.addr, node.depth, &e);
			if (ret) return ret;
			if (!has_data(&e)) return -ENOENT;
			*out = (struct allocfs_attr) { .mode = S_IFREG|0400, .size = e.size };
			return 0;
		default: return -ENOENT;
	}
}

struct readdir_state
{
	allocfs_emit_t *emit;
	void *arg;
	unsigned depth;
	unsigned long last;
};
static int readdir_malloc_cb(void *arg, struct allocfs_node node)
{
	struct readdir_state *s = arg;
	if (node.addr <= s->last) return 0;
	char name[2 * sizeof (unsigned long) + 1];
	snprintf(name, sizeof name, "%lx", node.addr);
	if (s->emit(s->arg, name, node, node.addr)) return 1;
	s->last = node.addr;
	return 0;
}
static int readdir_cb(struct big_allocation *maybe_the_allocation, void *obj, struct uniqtype *t,
	const void *allocsite, struct alloc_tree_link *link, void *arg)
{
	struct readdir_state *s = arg;
	char name[2 * sizeof (unsigned long) + 1];
	snprintf(name, sizeof name, "%lx", (unsigned long) obj);
	return 0 != s->emit(s->arg, name,
		(struct allocfs_node) { (unsigned long) obj, ALLOCFS_ALLOC, s->depth }, (unsigned long) obj);
}
__attribute__((visibility("protected")))
int __liballocs_fs_readdir(struct allocfs_node dir, unsigned long after, allocfs_emit_t *emit, void *arg)
{
	struct readdir_state s = { emit, arg };
	struct alloc_tree_pos pos = { NULL, 0 };
	if (after >= (uintptr_t) MAXIMUM_USER_ADDRESS) return 0;
	if (dir.kind == ALLOCFS_ROOT)
	{
		for (unsigned long i = after; i < NROOTS; ++i)
		{
			if (emit(arg, root_names[i], (struct allocfs_node) { .kind = ALLOCFS_TREE + i }, i + 1)) break;
		}
		return 0;
	}
	if (dir.kind == ALLOCFS_MALLOC || dir.kind == ALLOCFS_STATIC || dir.kind == ALLOCFS_LIBRARY)
	{
		struct subtree t;
		int ret = find_subtree(dir, &t);
		if (ret) return ret;
		if (dir.kind != ALLOCFS_MALLOC) return readdir_names(&t, after, emit, arg);
		s.last = after;
		walk_subtree(&t, after, readdir_malloc_cb, &s);
		return 0;
	}
	if (dir.kind == ALLOCFS_ALLOC)
	{
		struct entry e;
		int ret = find_entry(dir.addr, dir.depth, &e);
		if (ret) return ret;
		for (unsigned long i = after; i < NFILES; ++i)
		{
			if (ALLOCFS_TYPE + i == ALLOCFS_DATA && !has_data(&e)) continue;
			if (emit(arg, file_names[i], (struct allocfs_node) { dir.addr, ALLOCFS_TYPE + i, dir.depth },
				i + 1)) return 0;
		}
		if (!e.b) return 0;
		pos = (struct alloc_tree_pos) { (void*) dir.addr, (uintptr_t) e.b };
		s.depth = dir.depth + 1;
	}
	else if (dir.kind != ALLOCFS_TREE) return -ENOTDIR;
	__liballocs_walk_allocations(&pos, readdir_cb, &s, after > NFILES ? (void*)(after + 1) : NULL, NULL);
	return 0;
}

__attribute__((visibility("protected")))
long __liballocs_fs_read(struct allocfs_node node, char *buf, unsigned long len, unsigned long off)
{
	char text[TEXT_SIZE];
	if (node.kind < ALLOCFS_TYPE || node.kind == ALLOCFS_DATA) return -EINVAL;
	long text_len = make_text(node, text);
	if (text_len < 0) return text_len;
	if (off >= text_len) return 0;
	if (len > text_len - off) len = text_len - off;
	memcpy(buf, text + off, len);
	return len;
}

__attribute__((visibility("protected")))
long __liballocs_fs_data(struct allocfs_node node, unsigned long len, unsigned long off, const void **out)
{
	struct entry e;
	if (node.kind != ALLOCFS_DATA) return -EINVAL;
	int ret = find_entry(node.addr, node.depth, &e);
	if (ret) return ret;
	if (!has_data(&e)) return -ENOENT;
	if (off >= e.size) return 0;
	*out = (const char*) node.addr + off;
	return len < e.size - off ? len : e.size - off;
}
