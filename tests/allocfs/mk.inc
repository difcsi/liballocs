CFLAGS += -I../../src
allocfs: other.o | libthird.so
libthird.so: lib.c
	$(CC) -shared -fPIC -o $@ $< $(CFLAGS) $(LDFLAGS)
