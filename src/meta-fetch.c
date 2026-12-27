#define _GNU_SOURCE

#include <stdio.h>
#include <stdlib.h>
#include <limits.h>
#include <unistd.h>
#include <sys/auxv.h>
#include <sys/stat.h>
#include "liballocs_private.h"
#include "meta-version.h"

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
		if (len > 0 && len < sizeof buf) dir = buf;
	}
	computed = 1;
	return dir;
}

__attribute__((visibility("hidden")))
_Bool is_only_ours(const struct stat *statbuf)
{
	return statbuf->st_uid == geteuid() && !(statbuf->st_mode & (S_IWGRP | S_IWOTH));
}
