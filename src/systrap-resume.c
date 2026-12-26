/* Kept apart from systrap.c: libsystrap's sigframe header clashes with libc's. */
#include "raw-syscalls-impl.h"
#include "systrap.h"

void __liballocs_systrap_resume(struct generic_syscall *s, long ret) __attribute__((visibility("hidden")));
void __liballocs_systrap_resume(struct generic_syscall *s, long ret)
{
	fixup_sigframe_for_return(s->saved_context, ret,
		trap_len(&s->saved_context->uc.uc_mcontext), (void *) 0);
}
