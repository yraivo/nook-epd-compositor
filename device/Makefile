# Cross-compile native ARMv7 binaries for NOOK Simple Touch (Android Bionic)
ARM_CC ?= arm-linux-androideabi-gcc
ANDROID_SYSROOT ?=
SYSROOT_FLAG := $(if $(ANDROID_SYSROOT),--sysroot=$(ANDROID_SYSROOT),)
CFLAGS := -std=gnu99 -Wall -Wextra -Werror -O2 -march=armv7-a -mfloat-abi=softfp

.PHONY: all clean

all: out/co_start_probe out/bfb_compositor

out:
	mkdir -p $@

out/%: %.c epd_board.h | out
	$(ARM_CC) $(SYSROOT_FLAG) $(CFLAGS) $< -o $@

clean:
	$(RM) -r out
