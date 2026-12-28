#define _GNU_SOURCE

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <paths.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <time.h>
#include <unistd.h>
#include <link.h>
#include <poll.h>
#include <linux/fuse.h>
#include <linux/futex.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include "librunt.h"
#include "relf.h"
#include "liballocs.h"
#include "liballocs_private.h"
#include "allocfs.h"

#ifndef CLOSE_RANGE_UNSHARE
#define CLOSE_RANGE_UNSHARE (1u << 1)
#endif
#define STACK_SIZE (256 * 1024)
#define MAX_WRITE (64 * 1024)
#define REQUEST_SIZE (MAX_WRITE + 4096)
_Static_assert(REQUEST_SIZE >= FUSE_MIN_READ_BUFFER
	&& REQUEST_SIZE >= sizeof (struct fuse_in_header) + sizeof (struct fuse_write_in) + MAX_WRITE,
	"the kernel refuses to give requests to a smaller buffer");
#define REPLY_SIZE (16 * 1024)
#define MAX_READ (128 * 1024)
#define LONGEST_LINK 4095

/* Set before the thread starts, because the program may change its environment. */
static char common_dir[PATH_MAX - sizeof "/4194304"];
static char *shell_envp[] = { "_FUSE_COMMFD=3", /* PATH= */ NULL, NULL };
static int err_fd;
static struct timespec started;

static uid_t uid;
static gid_t gid;

/* Not strerror: that may load a translation. */
static const char *describe(int error)
{
	const char *description = NULL;
#if __GLIBC_PREREQ(2, 32)
	description = strerrordesc_np(error);
#endif
	return description ? description : "unknown error";
}

static int fail(const char *what, const char *which, const char *why)
{
	debug_printf(0, "no allocation filesystem: %s%s%s%s\n", what, which, why ? ": " : "", why ? why : "");
	return -1;
}

/* Our thread is in liballocs only while it holds this, and so does a fork while it copies memory: else the child
 * could wait for ever for a lock that our thread had. The memory is shared, so that the child can let go: the parent
 * of a vfork sleeps until its child has called execve, and that may need an answer from us first. */
static unsigned *gate; /* the holder's ticket, or 0 */
static unsigned last_ticket, nforks_waiting;
static pid_t server_pid;
static _Bool has_thread, program_made_threads, set_child_flag;
static char *single_threaded[2]; /* glibc's flag: the program's copy, which may be the same, and its own */
#define MAX_FORK_WAIT_MS 1000

static long milliseconds(void)
{
	struct timespec t = { 0, 0 };
	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec * 1000 + t.tv_nsec / 1000000;
}
/* Returns the ticket to release it with, or 0 if that took too long. */
static unsigned take_gate(long max_ms)
{
	static const struct timespec tick = { .tv_nsec = 1000000 };
	long begin = 0;
	unsigned ticket, holder;
	do ticket = __atomic_add_fetch(&last_ticket, 1, __ATOMIC_RELAXED); while (!ticket);
	while (holder = 0, !__atomic_compare_exchange_n(gate, &holder, ticket, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
	{
		if (!begin) begin = milliseconds();
		else if (milliseconds() - begin >= max_ms) return 0;
		own_syscall(SYS_futex, (long) gate, FUTEX_WAIT, holder, (long) &tick);
	}
	return ticket;
}
static void release_gate(unsigned ticket)
{
	if (__atomic_compare_exchange_n(gate, &ticket, 0, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
	{
		own_syscall(SYS_futex, (long) gate, FUTEX_WAKE, INT_MAX, 0);
	}
}
static unsigned take_gate_as_server(void)
{
	static const struct timespec tick = { .tv_nsec = 100000 };
	while (__atomic_load_n(&nforks_waiting, __ATOMIC_SEQ_CST)) own_syscall(SYS_nanosleep, (long) &tick, 0, 0, 0);
	return take_gate(LONG_MAX);
}

/* All but those that a fault of ours or a trapped system call raises. */
static unsigned long block_signals(void)
{
	unsigned long saved, mask = ~(1ul << (SIGILL - 1) | 1ul << (SIGBUS - 1) | 1ul << (SIGSEGV - 1)
		| 1ul << (SIGFPE - 1) | 1ul << (SIGTRAP - 1) | 1ul << (SIGSYS - 1));
	own_syscall(SYS_rt_sigprocmask, SIG_BLOCK, (long) &mask, (long) &saved, sizeof mask);
	return saved;
}
static void restore_signals(unsigned long mask)
{
	own_syscall(SYS_rt_sigprocmask, SIG_SETMASK, (long) &mask, 0, sizeof mask);
}

/* The depth is 2 where our fork() meets its own system call, or more if a signal handler forks between these two
 * functions. The ticket is 0 if the wait was too long, and then no inner fork waits again. */
static __thread unsigned fork_depth __attribute__((tls_model("initial-exec")));
static __thread unsigned fork_ticket __attribute__((tls_model("initial-exec")));
void __liballocs_fs_before_fork(void)
{
	if (!gate) return;
	unsigned long saved_mask = block_signals();
	if (fork_depth++ == 0 && server_pid && server_pid == own_syscall(SYS_getpid, 0, 0, 0, 0))
	{
		__atomic_add_fetch(&nforks_waiting, 1, __ATOMIC_SEQ_CST);
		fork_ticket = take_gate(MAX_FORK_WAIT_MS);
		__atomic_sub_fetch(&nforks_waiting, 1, __ATOMIC_SEQ_CST);
		if (!fork_ticket) debug_printf(0, "a fork waited %d ms for the allocation filesystem, which itself waits for a lock "
			"of the program, and went on: the child may hang. If this happens often, don't set LIBALLOCS_FS=1.\n", MAX_FORK_WAIT_MS);
	}
	restore_signals(saved_mask);
}
void __liballocs_fs_after_fork(_Bool in_child)
{
	if (!gate) return;
	unsigned long saved_mask = block_signals();
	if (fork_depth && --fork_depth == 0 && fork_ticket)
	{
		release_gate(fork_ticket);
		fork_ticket = 0;
	}
	if (in_child)
	{
		/* As it would be without our thread. This field of glibc's TCB, multiple_threads, makes malloc lock. */
		if (has_thread && !program_made_threads)
		{
			set_child_flag = 1;
			*single_threaded[0] = *single_threaded[1] = 1;
			__asm__ volatile ("movl $0, %%fs:0x18" : : : "memory");
		}
		has_thread = 0;
		server_pid = fork_depth = fork_ticket = 0;
	}
	restore_signals(saved_mask);
}

void __liballocs_fs_notify_new_thread(void)
{
	if (has_thread) program_made_threads = 1;
	/* glibc has done this itself, unless the fork was in the middle of its pthread_create. */
	if (set_child_flag) *single_threaded[0] = *single_threaded[1] = set_child_flag = 0;
}

/* glibc's fork takes no locks in a program that never made a thread, so that a signal handler can fork in the middle
 * of a malloc. Only for as long as a fork takes: by the same flag setuid decides whether to change all threads. */
int __liballocs_fs_hide_thread(void)
{
	if (!has_thread || program_made_threads) return -1;
	int old = *single_threaded[0];
	*single_threaded[0] = *single_threaded[1] = 1;
	return old;
}
void __liballocs_fs_unhide_thread(int old)
{
	if (old >= 0) *single_threaded[0] = *single_threaded[1] = old;
}

/* Its $1 is the common directory, $2 our process ID, and its descriptor 3 a socket to us. Whenever we end, be it
 * before there is a mount, it cleans up. After an exec there can be two of them: the lock and the mount's name keep
 * them apart. */
static const char mount_script[] =
	"trap '' PIPE\n"
	"command -v fusermount3 >/dev/null || { echo 'no fusermount3 in PATH; it comes with FUSE 3' >&2; exit; }\n"
	"command -v flock >/dev/null || { echo 'no flock in PATH; it comes with util-linux' >&2; exit; }\n"
	/* as /proc/self/mounts will name it */
	"common=$(cd -P \"$1\" && pwd -P) || exit\n"
	"dir=$common/$2 name=allocs-$$\n"
	"is_mounted() { while read -r source point rest; do\n"
	"	[ \"$source\" = $name ] && [ \"$(printf %b \"$point\")\" = \"$dir\" ] && return\n"
	"done </proc/self/mounts; false; }\n"
	"exec 9<\"$common\"\n"
	"flock -w 10 9 || { echo \"waited 10 s for the lock on $common, which the mounting for another program has\" >&2; exit; }\n"
	"[ -e \"$dir/tree\" ] && { echo \"$dir is in use, by a process of another pid namespace\" >&2; exit; }\n"
	/* a mount without a server is no directory */
	"mkdir -m 700 \"$dir\" 2>/dev/null || [ -d \"$dir\" ] || fusermount3 -u -z \"$dir\"\n"
	"if fusermount3 -o nosuid,nodev,noatime,ro,fsname=$name,subtype=allocs -- \"$dir\"; then\n"
	"	flock -u 9; exec 2>/dev/null\n"
	"	while read -r x; do :; done <&3\n"
	"	flock 9 || exit\n"
	"fi\n"
	"is_mounted && fusermount3 -u -z \"$dir\" 2>/dev/null\n"
	"rmdir \"$dir\" 2>/dev/null\n";

static int make_common_dir(void)
{
	long ret = own_syscall(SYS_mkdir, (long) common_dir, 0700, 0, 0);
	if (ret != 0 && ret != -EEXIST) return fail("cannot make ", common_dir, describe(-ret));
	struct stat statbuf;
	ret = own_syscall(SYS_lstat, (long) common_dir, (long) &statbuf, 0, 0);
	if (ret != 0) return fail("cannot look at ", common_dir, describe(-ret));
	if (!S_ISDIR(statbuf.st_mode) || statbuf.st_uid != uid || (statbuf.st_mode & 0777) != 0700)
	{
		return fail(common_dir, " must be a directory of the user's, with mode 0700", NULL);
	}
	return 0;
}

/* glibc ends the process with the last thread that it counts. Threads that end by the bare system call are the
 * kernel's to count, and that counts us too. Then the first one, a zombie, and ours are left, and its exit status is
 * the process's. */
static int stat_fd = -1;
static void end_if_last(void)
{
	char buf[1024];
	int fd = stat_fd;
	if (fd < 0)
	{
		/* The table may be the program's, so not before the first thread has ended: then this link leads nowhere. */
		if (-ENOENT != own_syscall(SYS_readlink, (long) "/proc/self/exe", (long) buf, sizeof buf, 0)) return;
		fd = own_syscall(SYS_open, (long) "/proc/self/stat", O_RDONLY | O_CLOEXEC, 0, 0);
	}
	long n = own_syscall(SYS_pread64, fd, (long) buf, sizeof buf - 1, 0);
	if (stat_fd < 0 && fd >= 0) own_syscall(SYS_close, fd, 0, 0, 0);
	if (n <= 0) return;
	buf[n] = '\0';
	/* see proc(5): the name is field 2, the state 3, the number of threads 20, the exit status the last one */
	const char *field = strrchr(buf, ')'), *last = strrchr(buf, ' ');
	if (!field || 0 != strncmp(field, ") Z ", 4)) return;
	for (int i = 2; i < 20 && field; ++i) field = strchr(field + 1, ' ');
	if (field && atoi(field) == 2) own_syscall(SYS_exit_group, atoi(last) >> 8, 0, 0, 0);
}

/* fusermount3 sends the /dev/fuse descriptor. What it and the shell say on standard error comes the same way. */
static int receive_fd(int from)
{
	char said[512], too_much[512];
	size_t len = 0;
	for (;;)
	{
		struct pollfd p = { .fd = from, .events = POLLIN };
		long ready; /* -EINTR is setuid's signal */
		while (0 == (ready = own_syscall(SYS_poll, (long) &p, 1, 1000, 0)) || ready == -EINTR) end_if_last();
		size_t room = sizeof said - 1 - len;
		union { struct cmsghdr header; char buf[CMSG_SPACE(sizeof (int))]; } control;
		struct iovec iov = { room ? said + len : too_much, room ?: sizeof too_much };
		struct msghdr msg = { .msg_iov = &iov, .msg_iovlen = 1,
			.msg_control = &control, .msg_controllen = sizeof control };
		long n = own_syscall(SYS_recvmsg, from, (long) &msg, MSG_CMSG_CLOEXEC, 0);
		if (n == -EINTR) continue;
		if (n <= 0) break;
		struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
		if (c && c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_RIGHTS)
		{
			int fd;
			memcpy(&fd, CMSG_DATA(c), sizeof fd);
			return fd;
		}
		if (room) len += n;
	}
	while (len > 0 && said[len - 1] == '\n') --len;
	said[len] = '\0';
	for (char *c = said; *c; ++c) if (*c == '\n') *c = ' ';
	return fail(len > 0 ? said : "the shell that should mount it ended without a word", "", NULL);
}

/* The other end of the socket stays open for as long as our thread lives. */
static int mount_by_shell(void)
{
	unsigned ticket = take_gate_as_server();
	const char *why_not = why_not_unnoticed();
	release_gate(ticket);
	if (why_not) return fail("cannot start " _PATH_BSHELL, "", why_not);
	int pair[2];
	long ret = own_syscall(SYS_socketpair, AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, (long) pair);
	if (ret != 0) return fail("cannot make a socket", "", describe(-ret));
	char pid[16];
	snprintf(pid, sizeof pid, "%d", (int) server_pid);
	char *argv[] = { _PATH_BSHELL, "-c", (char*) mount_script, "allocs-fs", common_dir, pid, NULL };
	int saved_stderr = own_syscall(SYS_fcntl, 2, F_DUPFD_CLOEXEC, 3, 0);
	if (saved_stderr >= 0) own_syscall(SYS_dup2, pair[1], 2, 0, 0);
	int error = run_unnoticed(_PATH_BSHELL, argv, shell_envp, pair[1]);
	if (saved_stderr >= 0)
	{
		own_syscall(SYS_dup2, saved_stderr, 2, 0, 0);
		own_syscall(SYS_close, saved_stderr, 0, 0, 0);
	}
	own_syscall(SYS_close, pair[1], 0, 0, 0);
	return error ? fail("cannot start ", _PATH_BSHELL, describe(error)) : receive_fd(pair[0]);
}

static _Bool has_own_table;
static int set_up(void)
{
	_Bool spare = err_fd > 2;
	long ret = own_syscall(SYS_close_range, spare ? err_fd + 1 : 3, ~0u, CLOSE_RANGE_UNSHARE, 0);
	if (ret != 0) return fail("cannot get a table of descriptors", "", describe(-ret));
	has_own_table = 1;
	if (err_fd > 3) own_syscall(SYS_close_range, 3, err_fd - 1, 0, 0);
	/* If the program has closed some of 0 to 2, nothing else may get those numbers. */
	int null_fd;
	do null_fd = own_syscall(SYS_open, (long) "/dev/null", O_RDWR, 0, 0); while (null_fd >= 0 && null_fd <= 2);
	if (null_fd < 0) return fail("cannot open /dev/null", "", describe(-null_fd));
	/* The same if it has closed the stream's. */
	if (spare && -EBADF == own_syscall(SYS_fcntl, err_fd, F_GETFD, 0, 0)) own_syscall(SYS_dup2, null_fd, err_fd, 0, 0);

	stat_fd = own_syscall(SYS_open, (long) "/proc/self/stat", O_RDONLY, 0, 0);
	uid = own_syscall(SYS_geteuid, 0, 0, 0, 0);
	gid = own_syscall(SYS_getegid, 0, 0, 0, 0);
	if (0 != make_common_dir()) return -1;
	int fd = mount_by_shell();
	if (fd < 0) return -1;
	/* Whoever reads the program's output waits until nobody can write to it. */
	for (int i = 0; i <= 2; ++i) own_syscall(SYS_dup2, null_fd, i, 0, 0);
	if (spare) own_syscall(SYS_dup2, null_fd, err_fd, 0, 0);
	if (null_fd != err_fd) own_syscall(SYS_close, null_fd, 0, 0, 0);
	return fd;
}

static uint64_t number_of(struct allocfs_node node)
{
	if (node.kind == ALLOCFS_ROOT) return FUSE_ROOT_ID;
	return (uint64_t) node.addr << 16 | node.kind << 8 | node.depth;
}
static struct allocfs_node node_of(uint64_t number)
{
	if (number == FUSE_ROOT_ID) return (struct allocfs_node) { .kind = ALLOCFS_ROOT };
	return (struct allocfs_node) { .addr = number >> 16, .kind = number >> 8, .depth = number };
}

static unsigned file_type(struct allocfs_node node)
{
	switch (node.kind)
	{
		case ALLOCFS_TYPE: case ALLOCFS_SIZE: case ALLOCFS_SITE: case ALLOCFS_DATA: return S_IFREG;
		case ALLOCFS_MALLOC_LINK: case ALLOCFS_STATIC_LINK: return S_IFLNK;
		default: return S_IFDIR;
	}
}

static long get_attr(struct allocfs_node node, struct fuse_attr *out)
{
	struct allocfs_attr attr;
	int ret = __liballocs_fs_getattr(node, &attr);
	if (ret != 0) return ret;
	*out = (struct fuse_attr) {
		.ino = number_of(node), .size = attr.size, .blocks = (attr.size + 511) / 512, .blksize = PAGE_SIZE,
		.mode = attr.mode, .nlink = 1, .uid = uid, .gid = gid,
		.atime = started.tv_sec, .mtime = started.tv_sec, .ctime = started.tv_sec,
		.atimensec = started.tv_nsec, .mtimensec = started.tv_nsec, .ctimensec = started.tv_nsec
	};
	return 0;
}

struct listing { char *buf; size_t used, size; };
static int add_entry(void *arg, const char *name, struct allocfs_node node, unsigned long cookie)
{
	struct listing *l = arg;
	size_t name_len = strlen(name), len = FUSE_DIRENT_ALIGN(FUSE_NAME_OFFSET + name_len);
	if (len > l->size - l->used) return 1;
	struct fuse_dirent *entry = (struct fuse_dirent *) (l->buf + l->used);
	memset(entry, 0, len);
	entry->ino = number_of(node);
	entry->off = cookie;
	entry->namelen = name_len;
	entry->type = file_type(node) >> 12;
	memcpy(entry->name, name, name_len);
	l->used += len;
	return 0;
}

static void reply(int fd, uint64_t unique, const void *data, long ret)
{
	struct fuse_out_header header = { .len = sizeof header + (ret > 0 ? ret : 0),
		.error = ret < 0 ? ret : 0, .unique = unique };
	struct iovec parts[2] = { { &header, sizeof header }, { (void*) data, ret > 0 ? ret : 0 } };
	/* If the data turns out to be unreadable, the kernel itself gives the reader EIO. */
	own_syscall(SYS_writev, fd, (long) parts, 2, 0);
}

static long read_own_memory(const struct iovec *to, const struct iovec *from, unsigned long nfrom)
{
	/* Not the process ID: that is the first thread's, which has no memory any more once it has ended. */
	long tid = own_syscall(SYS_gettid, 0, 0, 0, 0), ret = -ENOSYS;
#ifdef __x86_64__
	register long r10 __asm__("r10") = (long) from;
	register long r8 __asm__("r8") = nfrom;
	register long r9 __asm__("r9") = /* flags */ 0;
	__asm__ volatile ("syscall" : "=a"(ret)
		: "0"((long) SYS_process_vm_readv), "D"(tid), "S"(to), "d"(1l),
		  "r"(r10), "r"(r8), "r"(r9) : "rcx", "r11", "memory");
#endif
	return ret;
}
/* Up to the first page that can't be read. */
static long copy_readable(const char *begin, unsigned long len, const void **out_data)
{
	static char buf[MAX_READ];
	struct iovec pages[MAX_READ / PAGE_SIZE + 1];
	unsigned npages = 0;
	if (len > sizeof buf) len = sizeof buf;
	for (const char *pos = begin, *next; pos < begin + len; pos = next)
	{
		next = (const char *) ROUND_DOWN((uintptr_t) pos, PAGE_SIZE) + PAGE_SIZE;
		if (next > begin + len) next = begin + len;
		pages[npages++] = (struct iovec) { (void*) pos, next - pos };
	}
	long ret = read_own_memory(&(struct iovec) { buf, len }, pages, npages);
	/* Where that isn't allowed, the kernel can still take it from where it is, all or nothing. */
	*out_data = ret < 0 ? begin : buf;
	return ret == -EFAULT ? -EIO : ret < 0 ? len : ret;
}

static void answer(int fd, const struct fuse_in_header *in)
{
	union
	{
		struct fuse_init_out init;
		struct fuse_entry_out entry;
		struct fuse_attr_out attr;
		struct fuse_open_out open;
		struct fuse_statfs_out statfs;
		char bytes[REPLY_SIZE];
	} out;
	const void *arg = in + 1, *data = &out, *from = NULL;
	const struct fuse_read_in *read = arg;
	struct allocfs_node node = node_of(in->nodeid), found;
	long ret;
	if (in->opcode == FUSE_FORGET || in->opcode == FUSE_BATCH_FORGET || in->opcode == FUSE_INTERRUPT) return;
	unsigned ticket = take_gate_as_server();
	switch (in->opcode)
	{
		case FUSE_INIT:
			out.init = (struct fuse_init_out) { .major = 7, .minor = 31, .max_write = MAX_WRITE, .time_gran = 1,
				.max_readahead = ((const struct fuse_init_in *) arg)->max_readahead };
			ret = sizeof out.init;
			break;
		case FUSE_LOOKUP:
			memset(&out.entry, 0, sizeof out.entry);
			ret = __liballocs_fs_lookup(node, arg, &found);
			if (ret == 0) ret = get_attr(found, &out.entry.attr);
			if (ret == 0) { out.entry.nodeid = number_of(found); ret = sizeof out.entry; }
			break;
		case FUSE_GETATTR:
			memset(&out.attr, 0, sizeof out.attr);
			ret = get_attr(node, &out.attr.attr);
			if (ret == 0) ret = sizeof out.attr;
			break;
		case FUSE_READLINK:
			ret = __liballocs_fs_read(node, out.bytes, LONGEST_LINK, 0);
			break;
		case FUSE_READDIR:
		{
			struct listing l = { out.bytes, 0, read->size < sizeof out.bytes ? read->size : sizeof out.bytes };
			ret = __liballocs_fs_readdir(node, read->offset, add_entry, &l);
			if (ret >= 0) ret = l.used;
			break;
		}
		case FUSE_READ:
			if (node.kind == ALLOCFS_DATA) ret = __liballocs_fs_data(node, read->size, read->offset, &from);
			else ret = __liballocs_fs_read(node, out.bytes,
				read->size < sizeof out.bytes ? read->size : sizeof out.bytes, read->offset);
			break;
		case FUSE_OPEN:
		case FUSE_OPENDIR:
			out.open = (struct fuse_open_out) { .open_flags = FOPEN_DIRECT_IO };
			ret = sizeof out.open;
			break;
		case FUSE_STATFS:
			out.statfs = (struct fuse_statfs_out) { .st = { .bsize = PAGE_SIZE, .frsize = PAGE_SIZE, .namelen = NAME_MAX } };
			ret = sizeof out.statfs;
			break;
		case FUSE_RELEASE:
		case FUSE_RELEASEDIR:
		case FUSE_FLUSH:
		case FUSE_ACCESS:
			ret = 0;
			break;
		default:
			ret = -ENOSYS;
	}
	release_gate(ticket);
	if (from && ret > 0) ret = copy_readable(from, ret, &data);
	reply(fd, in->unique, data, ret);
}

static void serve(int fd)
{
	char request[REQUEST_SIZE] __attribute__((aligned(8)));
	own_syscall(SYS_fcntl, fd, F_SETFL, O_RDWR | O_NONBLOCK, 0);
	long last_look = milliseconds();
	for (;;)
	{
		if (milliseconds() - last_look >= 1000)
		{
			end_if_last();
			last_look = milliseconds();
		}
		struct pollfd p = { .fd = fd, .events = POLLIN };
		if (0 == own_syscall(SYS_poll, (long) &p, 1, 1000, 0)) continue;
		long n = own_syscall(SYS_read, fd, (long) request, sizeof request, 0);
		if (n >= (long) sizeof (struct fuse_in_header)) answer(fd, (struct fuse_in_header *) request);
		else if (n != -EINTR && n != -EAGAIN && n != /* the reader has given up */ -ENOENT) break;
	}
}

static void *serve_allocations(void *first_ticket)
{
	/* setns() refuses to change the mount namespace of threads that share their root and working directory. */
	if (0 == own_syscall(SYS_unshare, CLONE_FS, 0, 0, 0)) own_syscall(SYS_chdir, (long) "/", 0, 0, 0);
	release_gate((uintptr_t) first_ticket);
	own_syscall(SYS_prctl, PR_SET_NAME, (long) "allocs-fs", 0, 0);
	int fd = set_up();
	if (fd >= 0) serve(fd);
	/* Unmounted, or never mounted. But a thread that ends can be noticed: glibc would count us down again, and setuid
	 * can wait for ever for one that ends without glibc. */
	server_pid = 0;
	if (has_own_table)
	{
		if (stat_fd >= 0) own_syscall(SYS_close_range, 0, stat_fd - 1, 0, 0);
		own_syscall(SYS_close_range, stat_fd >= 0 ? stat_fd + 1 : 0, ~0u, 0, 0);
	}
	for (;;)
	{
		own_syscall(SYS_poll, 0, 0, 1000, 0);
		end_if_last();
	}
	return NULL;
}

static __attribute__((constructor)) void start_serving_allocations(void)
{
	const char *wanted = secure_getenv("LIBALLOCS_FS");
	if (!wanted || 0 != strcmp(wanted, "1")) return;
	/* A second library may have been linked with our objects. */
	void *first = fake_dlsym(RTLD_DEFAULT, "__liballocs_fs_lookup");
	if (first != (void*) -1 && first != (void*) __liballocs_fs_lookup) return;

	if (own_syscall(SYS_close_range, ~0u, ~0u, 0, 0) == -ENOSYS)
	{
		fail("the kernel has no close_range, which came with Linux 5.9", "", NULL);
		return;
	}
	clock_gettime(CLOCK_REALTIME, &started);
	/* Both remember their answers, so the thread will need neither the program's environment nor its getenv. */
	(void) get_exe_command_basename();
	err_fd = fileno(get_stream_err());
	const char *runtime_dir = secure_getenv("XDG_RUNTIME_DIR");
	struct stat statbuf;
	if (runtime_dir && 0 == own_syscall(SYS_stat, (long) runtime_dir, (long) &statbuf, 0, 0) && statbuf.st_uid != geteuid())
	{
		/* as after a plain su: what we made there would be in its owner's way */
		debug_printf(0, "the allocation filesystem is in /tmp/allocs-%u, as $XDG_RUNTIME_DIR (%s) belongs to another user\n",
			(unsigned) geteuid(), runtime_dir);
		runtime_dir = NULL;
	}
	int len = (runtime_dir && runtime_dir[0] == '/')
		? snprintf(common_dir, sizeof common_dir, "%s/allocs", runtime_dir)
		: snprintf(common_dir, sizeof common_dir, "/tmp/allocs-%u", (unsigned) geteuid());
	if (len >= sizeof common_dir) { fail("XDG_RUNTIME_DIR is too long", "", NULL); return; }
	const char *path = secure_getenv("PATH");
	if (!path) path = _PATH_DEFPATH;
	size_t path_len = sizeof "PATH=" + strlen(path);
	shell_envp[1] = __private_malloc(path_len);
	if (!shell_envp[1]) { fail("no memory", "", NULL); return; }
	snprintf(shell_envp[1], path_len, "PATH=%s", path);

	/* The program's thread-local variables go on every thread's stack, and only glibc knows how much that is. */
	size_t (*get_minstack)(const pthread_attr_t *) = fake_dlsym(RTLD_DEFAULT, "__pthread_get_minstack");
	if (get_minstack == (void*) -1) { fail("this libc has no __pthread_get_minstack", "", NULL); return; }
	/* glibc calls exit() in the last thread that it counts, and that must be one of the program's. */
	unsigned *nthreads = fake_dlsym(RTLD_DEFAULT, "__nptl_nthreads");
	if (nthreads == (void*) -1) { fail("this libc has no __nptl_nthreads, which takes glibc 2.34", "", NULL); return; }
	single_threaded[0] = fake_dlsym(RTLD_DEFAULT, "__libc_single_threaded");
	single_threaded[1] = fake_dlsym(RTLD_NEXT, "__libc_single_threaded");
	if (single_threaded[1] == (void*) -1) { fail("this libc has no __libc_single_threaded", "", NULL); return; }
	gate = mmap(NULL, PAGE_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
	if (gate == MAP_FAILED) { fail("cannot map a page", "", describe(errno)); return; }

	sigset_t mask, saved_mask;
	sigfillset(&mask);
	static const int faults[] = { SIGILL, SIGBUS, SIGSEGV, SIGFPE, SIGTRAP, SIGSYS };
	for (int i = 0; i < sizeof faults / sizeof faults[0]; ++i) sigdelset(&mask, faults[i]);
	pthread_t thread;
	pthread_attr_t attr;
	pthread_attr_init(&attr);
	pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
	pthread_attr_setstacksize(&attr, ROUND_UP(STACK_SIZE + get_minstack(&attr), PAGE_SIZE));
	program_made_threads = !*single_threaded[0];
	server_pid = getpid();
	unsigned ticket = take_gate(LONG_MAX); /* the thread is in liballocs before it gets to our function */
	pthread_sigmask(SIG_SETMASK, &mask, &saved_mask);
	int error = pthread_create(&thread, &attr, serve_allocations, (void*) (uintptr_t) ticket);
	pthread_sigmask(SIG_SETMASK, &saved_mask, NULL);
	pthread_attr_destroy(&attr);
	if (!error)
	{
		__atomic_sub_fetch(nthreads, 1, __ATOMIC_SEQ_CST);
		has_thread = 1;
		release_gate(take_gate(MAX_FORK_WAIT_MS)); /* until it shares neither with us */
	}
	else
	{
		server_pid = 0;
		fail("cannot start a thread", "", describe(error));
	}
}
