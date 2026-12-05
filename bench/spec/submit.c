/* runcpu's submit command: run one benchmark command pinned to $BENCH_CORE
 * (a taskset -c list; under liballocs for label allocs), then append
 *   <benchmark> <label> <maxrss_kb> <exit_status>
 * to $BENCH_OUT/rss/rss.txt. <benchmark> is the NNN.name_r in the cwd
 * (runcpu's run dir), else "unknown". Exits with the command's status
 * (128+sig if killed, 127 if it can't be exec'd). Prints nothing else:
 * runcpu redirects our output into the benchmark's.
 * It is C, and small, because a child's maxrss starts at the RSS of the
 * process it was forked from: a python parent put ~10 MB under every run.
 * usage: submit <label> <command...>
 */
#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <sched.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <unistd.h>

static void die(const char *msg)
{
	fprintf(stderr, "submit: %s\n", msg);
	exit(2);
}

static const char *env(const char *name)
{
	const char *v = getenv(name);
	if (!v || !*v)
	{
		fprintf(stderr, "submit: %s is not set\n", name);
		exit(2);
	}
	return v;
}

/* taskset -c syntax: 3 or 2,5 or 4-7 */
static int parse_cpus(const char *s, cpu_set_t *set)
{
	CPU_ZERO(set);
	while (*s)
	{
		char *end;
		long lo = strtol(s, &end, 10), hi = lo;
		if (end == s || lo < 0) return -1;
		if (*end == '-')
		{
			s = end + 1;
			hi = strtol(s, &end, 10);
			if (end == s || hi < lo) return -1;
		}
		if (hi >= CPU_SETSIZE) return -1;
		for (long c = lo; c <= hi; ++c) CPU_SET(c, set);
		if (*end == ',') ++end;
		else if (*end) return -1;
		s = end;
	}
	return CPU_COUNT(set) ? 0 : -1;
}

/* the last NNN.name component of the cwd */
static const char *benchmark(char *cwd)
{
	const char *found = "unknown";
	for (char *c = strtok(cwd, "/"); c; c = strtok(NULL, "/"))
	{
		if (isdigit((unsigned char) c[0]) && isdigit((unsigned char) c[1])
				&& isdigit((unsigned char) c[2]) && c[3] == '.' && c[4]) found = c;
	}
	return found;
}

int main(int argc, char **argv)
{
	static char path[PATH_MAX], preload[PATH_MAX], meta[PATH_MAX], cwd[PATH_MAX], line[PATH_MAX + 64];
	if (argc < 3) die("usage: submit <label> <command...>");
	const char *label = argv[1];
	int allocs = !strcmp(label, "allocs");
	if (!allocs && strcmp(label, "base") && strcmp(label, "cil")) die("unknown label (base, cil or allocs)");
	const char *out = env("BENCH_OUT"), *core = env("BENCH_CORE");
	if (allocs)
	{
		const char *tree = env("BENCH_TREE");
		if (snprintf(preload, sizeof preload, "%s/lib/liballocs_preload.so", tree) >= (int) sizeof preload
				|| snprintf(meta, sizeof meta, "%s/meta", out) >= (int) sizeof meta) die("path too long");
	}
	if (snprintf(path, sizeof path, "%s/rss/rss.txt", out) >= (int) sizeof path) die("path too long");
	if (!getcwd(cwd, sizeof cwd)) die("can't get the cwd");

	/* inherited by the child */
	cpu_set_t set;
	if (parse_cpus(core, &set) == -1) die("BENCH_CORE is not a cpu list");
	if (sched_setaffinity(0, sizeof set, &set) == -1) die("can't pin to BENCH_CORE");

	pid_t pid = fork();
	if (pid == -1) die("can't fork");
	if (pid == 0)
	{
		if (allocs && (setenv("LD_PRELOAD", preload, 1) == -1 || setenv("META_BASE", meta, 1) == -1)) _exit(127);
		execvp(argv[2], argv + 2);
		_exit(127);
	}
	int st;
	struct rusage ru;
	while (wait4(pid, &st, 0, &ru) == -1)
	{
		if (errno != EINTR) die("wait4 failed");
	}
	int status = WIFSIGNALED(st) ? 128 + WTERMSIG(st) : WEXITSTATUS(st);

	/* one write on O_APPEND, so lines stay whole and in order */
	int n = snprintf(line, sizeof line, "%s %s %ld %d\n", benchmark(cwd), label, ru.ru_maxrss, status);
	if (n >= (int) sizeof line) die("line too long");
	int fd = open(path, O_WRONLY | O_APPEND | O_CREAT, 0644);
	if (fd == -1) die("can't open rss.txt");
	if (write(fd, line, n) != n) die("can't write rss.txt");
	if (close(fd) == -1) die("can't close rss.txt");
	return status;
}
