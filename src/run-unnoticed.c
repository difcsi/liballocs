#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <signal.h>
#include <unistd.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include "raw-syscalls-defs.h"
#include "liballocs_private.h"

#ifdef __x86_64__
#define CHILD_STACK_SIZE 4096
#define MAX_FDS (1 << 20) /* the kernel's usual limit */
struct command
{
	const char *path;
	char **argv;
	char **envp;
	int fd;
	volatile int error;
	unsigned long old_action[4]; /* kernel struct sigaction */
	char stacks[2][CHILD_STACK_SIZE] __attribute__((aligned(16)));
};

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
	static const char root[] = "/", null[] = "/dev/null";
	own_syscall(SYS_setsid, 0, 0, 0, 0);
	own_syscall(SYS_chdir, (long) root, 0, 0, 0);
	if (c->fd == 3) own_syscall(SYS_fcntl, 3, F_SETFD, 0, 0);
	else if (c->fd >= 0) own_syscall(SYS_dup2, c->fd, 3, 0, 0);
	int first_to_close = (c->fd >= 0) ? 4 : 3;
	long null_fd = own_syscall(SYS_open, (long) null, O_RDWR, 0, 0);
	for (int fd = 0; fd <= 1; ++fd)
	{
		if (null_fd < 0) own_syscall(SYS_close, fd, 0, 0, 0);
		else own_syscall(SYS_dup2, null_fd, fd, 0, 0);
	}
	if (0 != own_syscall(SYS_close_range, first_to_close, ~0u, 0, 0))
	{
		struct rlimit lim = { 0, 0 };
		own_syscall(SYS_getrlimit, RLIMIT_NOFILE, (long) &lim, 0, 0);
		if (lim.rlim_cur > MAX_FDS) lim.rlim_cur = MAX_FDS;
		for (long fd = first_to_close; fd < lim.rlim_cur; ++fd) own_syscall(SYS_close, fd, 0, 0, 0);
	}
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
	long pid = clone_and_call(exec_command, c, c->stacks[1]);
	if (pid < 0) c->error = -pid;
}
int run_unnoticed(const char *path, char **argv, char **envp, int fd)
{
	struct command c = { .path = path, .argv = argv, .envp = envp, .fd = fd };
	/* A seccomp filter may send SIGSYS for our clone, and its handler needs ours for the other two. */
	unsigned long to_block = ~(1ul << (SIGSYS - 1) | 1ul << (SIGILL - 1) | 1ul << (SIGBUS - 1)), saved_mask;
	long ret = own_syscall(SYS_rt_sigprocmask, SIG_BLOCK, (long) &to_block, (long) &saved_mask,
		sizeof saved_mask);
	if (ret < 0) return -ret;
	long pid = ret = clone_and_call(clone_again, &c, c.stacks[0]);
	if (pid > 0) do ret = own_syscall(SYS_wait4, pid, 0, __WALL, 0); while (ret == -EINTR);
	own_syscall(SYS_rt_sigprocmask, SIG_SETMASK, (long) &saved_mask, 0, sizeof saved_mask);
	/* ECHILD: another thread's wait4(-1, ..., __WALL) got it first. */
	if (ret < 0 && !(pid > 0 && ret == -ECHILD)) return -ret;
	return c.error;
}
#else
int run_unnoticed(const char *path, char **argv, char **envp, int fd) { return ENOSYS; }
#endif

const char *why_not_unnoticed(void)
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
