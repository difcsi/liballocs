file-unload-callback: libfirst.so libother.so
file-unload-callback: LDLIBS += -ldl
libfirst.so libother.so: LDLIBS :=
# names of one length, so that the two are laid out alike
libfirst.so: CFLAGS += -DNODE=first
libother.so: CFLAGS += -DNODE=other
libfirst.so libother.so: lib.c
	$(CC) -shared -fPIC -o $@ $+ $(CFLAGS) $(LDFLAGS) $(LDLIBS)
