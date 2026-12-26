heap-ctor-queries: | lib.so
heap-ctor-queries: LDLIBS += -ldl
lib.so: LDLIBS := -lpthread
lib.so: CFLAGS += -fPIC
lib.so: lib.c
	$(CC) -shared -o $@ $+ $(CFLAGS) $(LDFLAGS) $(LDLIBS)
