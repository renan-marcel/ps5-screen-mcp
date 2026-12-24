# SPDX-License-Identifier: GPL-3.0-only
# Uso normal: build.ps1 (roda isto no Docker).  Alvos: ps5, test-unit, clean
CORE    := src/pin.c src/avcap_config.c src/photo_watcher.c src/capture_backend.c src/main.c
HEADERS := $(wildcard src/*.h)
WARN    := -std=gnu11 -Wall -Wextra -Werror -O2
HOSTCC  ?= gcc
SAN     := -g -fsanitize=address,undefined -fno-omit-frame-pointer

PS5_SHOTD_PORT ?= 9095

ps5: ps5-shotd.elf
ps5-shotd.elf: $(CORE) $(HEADERS)
	$(PS5_PAYLOAD_SDK)/bin/prospero-clang $(WARN) -Isrc \
	  -DPS5_SHOTD_DEFAULT_PORT=$(PS5_SHOTD_PORT) \
	  -o $@ $(CORE) -lkernel_sys -lSceSysmodule

UNIT := tests/test_unit.c src/pin.c src/avcap_config.c src/photo_watcher.c
build/unit: $(UNIT) $(HEADERS)
	@mkdir -p build
	$(HOSTCC) $(WARN) $(SAN) -DPS5_SHOTD_HOST_TEST -Isrc -o $@ $(UNIT) -lpthread

test-unit: build/unit
	./build/unit

clean:
	rm -rf build ps5-shotd.elf

.PHONY: ps5 test-unit clean
