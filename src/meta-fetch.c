#define _GNU_SOURCE

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <sched.h>
#include <signal.h>
#include <time.h>
#include <unistd.h>
#include <link.h>
#include <sys/auxv.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include "raw-syscalls-defs.h"
#include "librunt.h"
#include "relf.h"
#include "liballocs.h"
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

#ifndef SYS_close_range
#define SYS_close_range 436
#endif
#define MAX_FDS (1 << 20) /* the kernel's usual limit */
#define FAILURE_LIFETIME (7 * 24 * 60 * 60)

struct missing_meta
{
	struct missing_meta *next;
	char *path; /* NULL once it was given to the command */
	char build_id[20];
};
static struct missing_meta *missing;
static _Bool some_waiting;
static _Bool fetching;

/* This is the owner's pid, because nobody releases the copy that a fork's child has. */
static int fetch_lock;
static _Bool try_fetch_lock(void)
{
	__liballocs_lock_depth_inc();
	int me = raw_getpid(), owner = 0;
	if (__atomic_compare_exchange_n(&fetch_lock, &owner, me, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)
			|| (owner != me && __atomic_compare_exchange_n(&fetch_lock, &owner, me, 0,
				__ATOMIC_ACQUIRE, __ATOMIC_RELAXED))) return 1;
	__liballocs_lock_depth_dec();
	return 0;
}
static void release_fetch_lock(void)
{
	__atomic_store_n(&fetch_lock, 0, __ATOMIC_RELEASE);
	__liballocs_lock_depth_dec();
}

/* Not libc's: that may be trapped, and sets errno. */
static inline __attribute__((always_inline)) long own_syscall(long num, long arg0, long arg1, long arg2, long arg3)
{
	long ret = -ENOSYS;
#ifdef __x86_64__
	register long r10 __asm__("r10") = arg3;
	__asm__ volatile ("syscall" : "=a"(ret)
		: "0"(num), "D"(arg0), "S"(arg1), "d"(arg2), "r"(r10) : "rcx", "r11", "memory");
#endif
	return ret;
}

void init_meta_fetch(void)
{
	/* The first call is not thread-safe, so make it here, wanted or not. */
	const char *cache_dir = meta_user_cache_dir();
	const char *wanted = getenv("LIBALLOCS_FETCH_META");
	fetching = cache_dir && wanted && 0 == strcmp(wanted, "1");
}

static _Bool failed_recently(char build_id[20])
{
	static const char suffix[] = "-meta.failed";
	_Bool ret = 0;
	size_t len = PATH_MAX + sizeof suffix;
	char *path = __private_malloc(len);
	if (path && meta_libfile_name_by_build_id(meta_user_cache_dir(), build_id, path, PATH_MAX))
	{
		strcpy(path + strlen(path) - strlen(META_OBJ_SUFFIX), suffix);
		struct stat statbuf;
		if (0 == stat(path, &statbuf))
		{
			time_t age = time(NULL) - statbuf.st_mtime;
			ret = age >= 0 && age < FAILURE_LIFETIME;
		}
	}
	__private_free(path);
	return ret;
}

void note_missing_meta(struct allocs_file_metadata *meta)
{
	static const char no_build_id[sizeof meta->m.build_id];
	if (!fetching || 0 == memcmp(meta->m.build_id, no_build_id, sizeof no_build_id)
			|| !meta->m.filename || meta->m.filename[0] != '/') return;
	int saved_errno = errno;
	struct missing_meta *m = NULL;
	if (0 != access(meta->m.filename, R_OK) || failed_recently(meta->m.build_id)) goto out;
	m = __private_malloc(sizeof *m);
	if (!m) goto out;
	memcpy(m->build_id, meta->m.build_id, sizeof m->build_id);
	m->path = __private_strndup(meta->m.filename, strlen(meta->m.filename));
	if (!m->path) goto out;
	/* A start takes milliseconds. If it hangs, we don't. */
	for (int tries = 0; !try_fetch_lock(); ++tries)
	{
		struct timespec ms = { .tv_nsec = 1000000 };
		if (tries == 1000) goto out;
		own_syscall(SYS_nanosleep, (long) &ms, 0, 0, 0);
	}
	struct missing_meta *known = missing;
	while (known && 0 != memcmp(known->build_id, m->build_id, sizeof m->build_id)) known = known->next;
	if (!known)
	{
		m->next = missing;
		__atomic_store_n(&missing, m, __ATOMIC_RELEASE);
		__atomic_store_n(&some_waiting, 1, __ATOMIC_RELAXED);
		m = NULL;
	}
	release_fetch_lock();
out:
	if (m) __private_free(m->path);
	__private_free(m);
	errno = saved_errno;
}

#ifdef __x86_64__
struct command
{
	const char *path;
	char **argv;
	char **envp;
	volatile int error;
	unsigned long old_action[4]; /* kernel struct sigaction */
};
#define CHILD_STACK_SIZE 4096
static char child_stacks[2][CHILD_STACK_SIZE] __attribute__((aligned(16)));

/* The child shares our memory, and we wait until it has exited or called execve. */
static inline __attribute__((always_inline)) long clone_and_call(void (*fn)(struct command *),
	struct command *c, char *stack)
{
	long ret;
	__asm__ volatile (
		"syscall\n\t"
		"test %%rax, %%rax\n\t"
		"jnz 1f\n\t"
		"mov %[c], %%rdi\n\t"
		"call *%[fn]\n\t"
		"xor %%edi, %%edi\n\t"
		"mov %[exit], %%eax\n\t"
		"syscall\n"
		"1:"
		: "=a"(ret)
		: "0"((long) SYS_clone), "D"((long) (CLONE_VM|CLONE_VFORK)), "S"(stack + CHILD_STACK_SIZE),
		  [fn] "r"(fn), [c] "r"(c), [exit] "i"(SYS_exit)
		: "rcx", "r11", "memory");
	return ret;
}

/* This and the next function share our memory and TLS, so no libc in them, only own_syscall. */
static void exec_command(struct command *c)
{
	static const unsigned long ignore[4] = { (unsigned long) SIG_IGN }, dflt[4] = { (unsigned long) SIG_DFL };
	static const unsigned long no_signals;
	static const struct sched_param no_priority;
	static const char root[] = "/", null[] = "/dev/null";
	own_syscall(SYS_setsid, 0, 0, 0, 0);
	own_syscall(SYS_chdir, (long) root, 0, 0, 0);
	long null_fd = own_syscall(SYS_open, (long) null, O_RDWR, 0, 0);
	for (int fd = 0; fd <= 2; ++fd)
	{
		if (null_fd < 0) own_syscall(SYS_close, fd, 0, 0, 0);
		else own_syscall(SYS_dup2, null_fd, fd, 0, 0);
	}
	if (0 != own_syscall(SYS_close_range, 3, ~0u, 0, 0))
	{
		struct rlimit lim = { 0, 0 };
		own_syscall(SYS_getrlimit, RLIMIT_NOFILE, (long) &lim, 0, 0);
		if (lim.rlim_cur > MAX_FDS) lim.rlim_cur = MAX_FDS;
		for (long fd = 3; fd < lim.rlim_cur; ++fd) own_syscall(SYS_close, fd, 0, 0, 0);
	}
	own_syscall(SYS_sched_setscheduler, 0, SCHED_OTHER, (long) &no_priority, 0);
	own_syscall(SYS_setpriority, PRIO_PROCESS, 0, 19, 0);
	own_syscall(SYS_ioprio_set, /* IOPRIO_WHO_PROCESS */ 1, 0, /* IOPRIO_CLASS_IDLE */ 3 << 13, 0);
	/* Ignoring a pending signal discards it, else its handler would run here, in the program's memory. */
	for (int sig = 1; sig < _NSIG; ++sig)
	{
		c->old_action[0] = (unsigned long) SIG_DFL;
		own_syscall(SYS_rt_sigaction, sig, (long) ignore, (long) c->old_action, sizeof (unsigned long));
		if (c->old_action[0] != (unsigned long) SIG_IGN || sig == SIGCHLD || sig == SIGPIPE)
			own_syscall(SYS_rt_sigaction, sig, (long) dflt, 0, sizeof (unsigned long));
	}
	own_syscall(SYS_rt_sigprocmask, SIG_SETMASK, (long) &no_signals, 0, sizeof (unsigned long));
	c->error = -own_syscall(SYS_execve, (long) c->path, (long) c->argv, (long) c->envp, 0);
}
/* Two levels, because execve resets the exit signal to SIGCHLD: the command must not be the program's child. */
static void clone_again(struct command *c)
{
	static const unsigned long all_signals = ~0ul;
	own_syscall(SYS_rt_sigprocmask, SIG_SETMASK, (long) &all_signals, 0, sizeof all_signals);
	long pid = clone_and_call(exec_command, c, child_stacks[1]);
	if (pid < 0) c->error = -pid;
}
static int run_command(const char *path, char **argv, char **envp)
{
	struct command c = { .path = path, .argv = argv, .envp = envp };
	/* A seccomp filter may send SIGSYS for our clone, and its handler needs ours for the other two. */
	unsigned long to_block = ~(1ul << (SIGSYS - 1) | 1ul << (SIGILL - 1) | 1ul << (SIGBUS - 1)), saved_mask;
	long ret = own_syscall(SYS_rt_sigprocmask, SIG_BLOCK, (long) &to_block, (long) &saved_mask,
		sizeof saved_mask);
	if (ret < 0) return -ret;
	long pid = ret = clone_and_call(clone_again, &c, child_stacks[0]);
	if (pid > 0) do ret = own_syscall(SYS_wait4, pid, 0, __WALL, 0); while (ret == -EINTR);
	own_syscall(SYS_rt_sigprocmask, SIG_SETMASK, (long) &saved_mask, 0, sizeof saved_mask);
	/* ECHILD: another thread's wait4(-1, ..., __WALL) got it first. */
	if (ret < 0 && !(pid > 0 && ret == -ECHILD)) return -ret;
	return c.error;
}
#else
static int run_command(const char *path, char **argv, char **envp) { return ENOSYS; }
#endif

static char *command_path(void)
{
	const char *chosen = getenv("LIBALLOCS_FETCH_META_CMD");
	if (chosen) return __private_strndup(chosen, strlen(chosen));
	static const char *const relative[] = {
		"/liballocs/tools/allocs-fetch-meta", /* installed */
		"/../../tools/allocs-fetch-meta"      /* build tree */
	};
	struct file_metadata *us = __static_file_allocator_metadata_by_addr(command_path);
	const char *slash = us ? strrchr(us->filename, '/') : NULL;
	if (!slash) return NULL;
	size_t dir_len = slash - us->filename;
	char *path = __private_malloc(dir_len + strlen(relative[0]) + 1);
	if (!path) return NULL;
	memcpy(path, us->filename, dir_len);
	for (int i = 0; i < 2; ++i)
	{
		strcpy(path + dir_len, relative[i]);
		if (0 == access(path, F_OK)) return path;
	}
	__private_free(path);
	return NULL;
}

static char **command_environment(void)
{
	static const char *const left_out[] = { "LD_PRELOAD=", "LD_AUDIT=", "LIBALLOCS_FETCH_META=", "PYTHON" };
	char **env = environ;
	unsigned n = 0, nkept = 0;
	while (env && env[n]) ++n;
	char **ret = __private_malloc((n + 1) * sizeof *ret);
	if (!ret) return NULL;
	for (unsigned i = 0; i < n && env[i]; ++i)
	{
		_Bool keep = 1;
		for (int j = 0; j < sizeof left_out / sizeof left_out[0]; ++j) keep &= 0 != strncmp(env[i], left_out[j], strlen(left_out[j]));
		if (keep) ret[nkept++] = env[i];
	}
	ret[nkept] = NULL;
	return ret;
}

static const char *why_not_to_start(void)
{
	/* After unshare(CLONE_NEWPID) our child would be the new namespace's init, and after its exit no fork works. */
	struct stat ours, theirs;
	if (0 != stat("/proc/thread-self/ns/pid", &ours)
		|| 0 != stat("/proc/thread-self/ns/pid_for_children", &theirs)
		|| ours.st_dev != theirs.st_dev || ours.st_ino != theirs.st_ino)
	{
		return "the program's children go to another pid namespace";
	}
	int is_subreaper = 0;
	own_syscall(SYS_prctl, PR_GET_CHILD_SUBREAPER, (long) &is_subreaper, 0, 0);
	if (raw_getpid() == 1 || is_subreaper) return "the program would have to wait for it";
	return NULL;
}

void start_meta_fetch(void)
{
	static __thread _Bool starting __attribute__((tls_model("initial-exec")));
	if (!__atomic_load_n(&some_waiting, __ATOMIC_RELAXED) || starting) return;
	int saved_errno = errno;
	/* Not under the lock: the program may have its own getenv, and load a library in it. */
	starting = 1;
	char *path = command_path();
	char **envp = command_environment();
	const char *why_not = why_not_to_start();
	starting = 0;
	/* If it is taken, whoever has it will call us, or is in here already. */
	if (!try_fetch_lock()) goto out;
	unsigned n = 0;
	for (struct missing_meta *m = missing; m; m = m->next) n += !!m->path;
	int error = 0;
	if (n > 0 && !why_not)
	{
		char **argv = __private_malloc((3 + n + 1) * sizeof *argv);
		if (!path) error = ENOENT;
		else if (!envp || !argv) error = ENOMEM;
		else
		{
			argv[0] = path;
			argv[1] = "--background";
			argv[2] = "--only";
			char **arg = &argv[3 + n];
			*arg = NULL;
			/* the list has the newest first */
			for (struct missing_meta *m = missing; m; m = m->next) if (m->path) *--arg = m->path;
			error = run_command(path, argv, envp);
		}
		__private_free(argv);
	}
	__atomic_store_n(&some_waiting, 0, __ATOMIC_RELAXED);
	for (struct missing_meta *m = missing; m; m = m->next)
	{
		char *started = m->path;
		m->path = NULL;
		__private_free(started);
	}
	release_fetch_lock();
	if (n > 0 && (error || why_not)) debug_printf(0, "could not start allocs-fetch-meta: %s\n",
		why_not ? why_not : strerror(error));
	else if (n > 0) debug_printf(0, "no metadata for %u binaries; trying to make it in the background "
		"for the next run (see %s/worker.log)\n", n, meta_user_cache_dir());
out:
	__private_free(envp);
	__private_free(path);
	errno = saved_errno;
}
