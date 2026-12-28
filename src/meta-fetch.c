#define _GNU_SOURCE

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <limits.h>
#include <unistd.h>
#include <sys/auxv.h>
#include <sys/stat.h>
#include "liballocs_private.h"
#include "meta-version.h"

static _Bool usable_now;

/* Whoever controls a directory can swap a file in it between our check and the dlopen. */
static __attribute__((noinline)) _Bool is_controlled_by_others(char *cache_dir)
{
	enum { VERSIONED, LIBALLOCS, BASE, ABOVE_BASE } level = VERSIONED;
	char *end = cache_dir + strlen(cache_dir), *problem = NULL;
	_Bool cache_exists = 0, others_can_make_it = 0;
	for (char *cut = end; cut; cut = strrchr(cache_dir, '/'))
	{
		*cut = '\0';
		struct stat statbuf;
		_Bool exists = (0 == stat(cut == cache_dir ? "/" : cache_dir, &statbuf));
		if (!exists && (errno != ENOENT || 0 == lstat(cache_dir, &statbuf))) problem = cut;
		if (exists && statbuf.st_uid != geteuid() && statbuf.st_uid != 0) problem = cut;
		if (exists && level < BASE)
		{
			cache_exists = 1;
			if (statbuf.st_mode & (S_IWGRP | S_IWOTH)) problem = cut;
		}
		if (exists && level >= BASE)
		{
			if ((statbuf.st_mode & S_IWOTH) && !(statbuf.st_mode & S_ISVTX)) problem = cut;
			others_can_make_it = (statbuf.st_mode & S_IWOTH) && !cache_exists;
			break;
		}
		if (level < ABOVE_BASE) ++level;
	}
	for (char *c = cache_dir; c < end; ++c) if (!*c) *c = '/';
	if (problem) debug_printf(cache_exists ? 0 : 1, "Ignoring the metadata cache: `%.*s' belongs to another user, "
		"others can write to it (chmod -R go-w), or it is a dangling link\n", problem == cache_dir ? 1 : (int) (problem - cache_dir), cache_dir);
	else if (others_can_make_it) debug_printf(1, "Not using the metadata cache in this run: `%s' doesn't exist yet, "
		"and others could make it\n", cache_dir);
	usable_now = !problem && !others_can_make_it;
	return !!problem;
}

__attribute__((visibility("hidden")))
const char *meta_user_cache_dir(void)
{
	static _Bool computed;
	static const char *dir;
	static char buf[PATH_MAX];
	if (computed) return dir;
	const char *base = getenv("XDG_CACHE_HOME");
	const char *subdir = "";
	if (!base || base[0] != '/')
	{
		base = getenv("HOME");
		subdir = "/.cache";
	}
	if (base && base[0] == '/' && !getauxval(AT_SECURE))
	{
		int len = snprintf(buf, sizeof buf, "%s%s/liballocs/meta-%d",
			base, subdir, LIBALLOCS_META_VERSION);
		if (len > 0 && len < sizeof buf && !is_controlled_by_others(buf)) dir = buf;
	}
	computed = 1;
	return dir;
}

__attribute__((visibility("hidden")))
const char *meta_user_cache_dir_to_read(void)
{
	const char *dir = meta_user_cache_dir();
	return usable_now ? dir : NULL;
}

__attribute__((visibility("hidden")))
_Bool is_only_ours(const struct stat *statbuf)
{
	return statbuf->st_uid == geteuid() && !(statbuf->st_mode & (S_IWGRP | S_IWOTH));
}
