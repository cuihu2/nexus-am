# Isolated dual-HPU build: never reuse the single-hart AM/klib archives.
include $(AM_HOME)/am/arch/riscv64-xs.mk
AM_SRCS := $(filter-out nemu/isa/riscv/boot/start.S,$(AM_SRCS)) \
           xs/isa/riscv/boot/start_dual.S xs/isa/riscv/hpu_dual.c
CFLAGS += -DHPU_DUAL=1 -DDUAL_CORE=1 -D__ARCH_RISCV64_XS=1 -DLINKNAN_HPU_IT=1 \
          -ftls-model=local-exec -mno-relax
ASFLAGS += -DHPU_DUAL=1 -mno-relax
LDFLAGS := $(filter-out -T $(AM_HOME)/am/src/nemu/isa/riscv/boot/loader64.ld,$(LDFLAGS))
LDFLAGS += -T $(AM_HOME)/am/src/xs/ldscript/hpu_dual.ld --no-relax -Map=$(BINARY).map
