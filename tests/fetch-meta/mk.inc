CC := cc
SRV := $(CURDIR)/srv
CACHE := $(CURDIR)/cache

# keep out of the real caches, and away from any metadata made earlier
override export META_BASE := $(CACHE)/meta
export HOME := $(CACHE)
export XDG_CACHE_HOME := $(CACHE)
export DEBUGINFOD_CACHE_PATH := $(CACHE)/debuginfod
export DEBUGINFOD_URLS := file://$(SRV)

# PIC, or the global would be copied into the executable
fetch-meta: CFLAGS := $(filter-out -save-temps,$(CFLAGS)) -pie -fPIC
fetch-meta: LDLIBS += -lallocs -Wl,-rpath,$(CURDIR)
fetch-meta: libfetched.so

libfetched.so: lib.c
	$(CC) -g -shared -fPIC -Wl,--build-id=sha1 -o $@ $<
	id=`LC_ALL=C readelf -n $@ | sed -n 's/.*Build ID: //p'` && mkdir -p $(SRV)/buildid/$$id && \
		objcopy --only-keep-debug $@ $(SRV)/buildid/$$id/debuginfo
	strip $@

_onlyrun-fetch-meta _onlygdbrun-fetch-meta _onlyrrrun-fetch-meta: fetch
.PHONY: fetch
fetch: libfetched.so
	$(LIBALLOCS)/tools/allocs-fetch-meta --only $<

clean: clean-fetched
.PHONY: clean-fetched
clean-fetched:
	rm -rf $(SRV) $(CACHE)
