CC := cc
CACHE := $(CURDIR)/cache

# keep out of the real caches, and away from any metadata made earlier
override export META_BASE := $(CACHE)/meta
export HOME := $(CACHE)
export XDG_CACHE_HOME := $(CACHE)

reconstruct-srcallocs: LDLIBS += -lallocs -Wl,-rpath,$(CURDIR)
reconstruct-srcallocs: libplain.so

# readelf and objdump can be too old for a compiler's DWARF 5. If malloc is called with a jump, the run-time sees our caller
libplain.so: lib.c
	$(CC) -gdwarf-4 -O1 -fno-optimize-sibling-calls -shared -fPIC -Wl,--build-id=sha1 -o $@ $<

_onlyrun-reconstruct-srcallocs _onlygdbrun-reconstruct-srcallocs _onlyrrrun-reconstruct-srcallocs: metadata
.PHONY: metadata
metadata: libplain.so
	out=`$(LIBALLOCS)/tools/allocs-fetch-meta --sources $(CURDIR) $<`; echo "$$out"; echo "$$out" | \
		grep -q ': made, 2 source lines with typed allocations, 1 without a type, 0 could not be read$$'

clean: clean-cache
.PHONY: clean-cache
clean-cache:
	rm -rf $(CACHE)
