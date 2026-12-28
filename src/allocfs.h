#ifndef LIBALLOCS_ALLOCFS_H_
#define LIBALLOCS_ALLOCFS_H_

enum allocfs_kind { ALLOCFS_ROOT = 1, ALLOCFS_TREE, ALLOCFS_MALLOC, ALLOCFS_STATIC, ALLOCFS_LIBRARY,
	ALLOCFS_ALLOC, ALLOCFS_TYPE, ALLOCFS_SIZE, ALLOCFS_SITE, ALLOCFS_DATA,
	ALLOCFS_MALLOC_LINK, ALLOCFS_STATIC_LINK };
/* depth: how many regions an allocation is in. With its address, that is its place in the tree. */
struct allocfs_node { unsigned long addr; unsigned char kind; unsigned char depth; };
struct allocfs_attr { unsigned mode; unsigned long size; };
/* Nonzero means full: this entry comes again next time. The cookie resumes the listing behind the entry. */
typedef int allocfs_emit_t(void *arg, const char *name, struct allocfs_node node, unsigned long cookie);

/* These return 0 or a length, or -errno. */
int __liballocs_fs_lookup(struct allocfs_node dir, const char *name, struct allocfs_node *out) __attribute__((visibility("protected")));
int __liballocs_fs_getattr(struct allocfs_node node, struct allocfs_attr *out) __attribute__((visibility("protected")));
int __liballocs_fs_readdir(struct allocfs_node dir, unsigned long after, allocfs_emit_t *emit, void *arg) __attribute__((visibility("protected")));
long __liballocs_fs_read(struct allocfs_node node, char *buf, unsigned long len, unsigned long off) __attribute__((visibility("protected")));
/* Gives where to read the data itself, and how much is there. */
long __liballocs_fs_data(struct allocfs_node node, unsigned long len, unsigned long off, const void **out) __attribute__((visibility("protected")));

#endif
