build := ../.deps/wayland-pointer
protocol := wlr-virtual-pointer-unstable-v1

$(build)/pointer-device: pointer-device.c $(protocol).xml
	mkdir -p $(build)
	wayland-scanner client-header $(protocol).xml $(build)/$(protocol)-client-protocol.h
	wayland-scanner private-code $(protocol).xml $(build)/$(protocol)-protocol.c
	$(CC) $(CPPFLAGS) $(CFLAGS) -O2 -I$(build) pointer-device.c $(build)/$(protocol)-protocol.c $(LDFLAGS) -lwayland-client -o $@
