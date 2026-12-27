CFLAGS += -O0
LDLIBS += -lallocs -ldl -lpthread

_onlyrun-gdb-commands:
	$(GDB) -nx -q -batch -ex 'set exec-wrapper env LD_PRELOAD=$(LIBALLOCS_LIB)' -x check.py ./gdb-commands
