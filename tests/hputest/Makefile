.DEFAULT_GOAL := all
AM_HOME ?= $(abspath ../..)
ARCH ?= riscv64-xs
CROSS_COMPILE ?= riscv64-linux-gnu-
OUTPUT_ROOT ?= $(CURDIR)/build/runtime
JOBS ?= 4
WAIT_CYCLES ?= 25000000
LOG_LEVEL ?= 1
CASE_ID ?= $(CASE)
FILTERS = $(if $(GROUP),--group "$(GROUP)") $(if $(CASE_ID),--case "$(CASE_ID)") \
          $(if $(N),--degree "$(N)") $(if $(LEVEL),--level "$(LEVEL)") \
          $(if $(SCHEME),--scheme "$(SCHEME)")
BUILD = python3 scripts/build-runtime.py --am-home "$(AM_HOME)" --arch "$(ARCH)" \
        --cross "$(CROSS_COMPILE)" --output "$(OUTPUT_ROOT)" \
        --jobs "$(JOBS)" --wait-cycles "$(WAIT_CYCLES)" \
        --log-level "$(LOG_LEVEL)" $(FILTERS)
.PHONY: all st compiler lowlevel group one silent list audit test help
all:
	$(BUILD) $(if $(filter 1,$(RESUME)),--resume)
st compiler:
	$(MAKE) --no-print-directory group GROUP=06
lowlevel:
	python3 scripts/build-lowlevel.py --am-home "$(AM_HOME)" --arch "$(ARCH)" \
	  --cross "$(CROSS_COMPILE)" --output "$(OUTPUT_ROOT)" \
	  --jobs "$(JOBS)" --log-level "$(LOG_LEVEL)"
group:
	@test -n "$(GROUP)" || { echo '需要GROUP=00/01/02/06'; exit 2; }
	$(BUILD) $(if $(filter 1,$(RESUME)),--resume)
one:
	@test -n "$(CASE_ID)" || { echo '需要CASE_ID=用例编号'; exit 2; }
	$(BUILD) $(if $(filter 1,$(RESUME)),--resume)
silent:
	$(MAKE) --no-print-directory all LOG_LEVEL=0
list:
	@$(BUILD) --list
audit:
	python3 scripts/audit_sources.py --repo "$(AM_HOME)" --report "$(OUTPUT_ROOT)/source-audit.tsv"
test:
	python3 -m unittest discover -s scripts -p 'test_*.py'
help:
	@printf '%s\n' \
	  'all：构建全部48项用例（00～02底层41项 + 06组hpu-compiler 7项），导出hpu.zip（ELF+BIN）' \
	  'st / compiler：仅构建06组hpu-compiler应用与ST用例' \
	  'lowlevel：仅构建00～02底层定向用例（自包含v1.2编码器，无inline-asm依赖）' \
	  'group GROUP=06：按组构建（00/01/02/06）' \
	  'one CASE_ID=06_01_ckks_chain_n8192：只编一项' \
	  'list：只读清单，不生成文件；可按GROUP/N/LEVEL/SCHEME筛选' \
	  'silent：关闭UART静默版；test/audit：契约单测与源码/清单检查' \
	  'OUTPUT_ROOT使用新目录；失败后RESUME=1恢复同一源码和参数'
