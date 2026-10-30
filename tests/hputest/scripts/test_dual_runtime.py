"""双核AM协调host测试与真实RV64 TLS/启动链接检查；不模拟HPU或RTL。"""
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
AM = ROOT / "am"
CACHE = Path(os.environ.get("HPU_DUAL_TEST_ROOT") or
             tempfile.mkdtemp(prefix="hpu-dual-runtime-test-"))
CACHE.mkdir(parents=True, exist_ok=True)
RUNTIME = AM / "src/xs/isa/riscv/hpu_dual.c"
START = AM / "src/xs/isa/riscv/boot/start_dual.S"
LINKER = AM / "src/xs/ldscript/hpu_dual.ld"


def run(command, **kwargs):
    result = subprocess.run([str(value) for value in command], text=True, capture_output=True,
                            timeout=20, **kwargs)
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout


@unittest.skipUnless(shutil.which("gcc"), "host gcc unavailable")
class DualCoordinationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = CACHE / "dual-host"
        run(["gcc", "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror", "-pthread",
             "-DHPU_DUAL=1", "-DHPU_DUAL_HOST_TEST=1", "-DHPU_DUAL_TIMEOUT=500000000",
             "-I" + str(AM / "include"), RUNTIME,
             ROOT / "tests/hputest/test/host/dual_runtime_test.c", "-o", cls.binary])

    def execute(self, mode):
        text = run([self.binary, mode])
        (CACHE / (mode + ".log")).write_text(text)
        self.assertNotIn("[PERF]", text)
        self.assertNotIn("verified=1", text)
        self.assertTrue(all("case=dual-host-unit" in line for line in text.splitlines()))
        return text

    def test_repeated_issue_and_program_done_barriers_and_local_clock_deltas(self):
        text = self.execute("success")
        self.assertEqual(text.count("[PASS]"), 1)
        self.assertIn("[DUAL][hart=0] [PASS]", text)
        self.assertIn("hart0_rc=0 hart1_rc=0 hart1_done=1", text)
        self.assertEqual(text.count("[HOST-PERF]"), 3)
        self.assertEqual(text.count("clock_source=host_ns hardware_verified=0 verified=0"), 3)
        self.assertIn("metric=release_to_both_irq_done_v1 nanoseconds=", text)

    def test_repeated_non_performance_barriers_do_not_fabricate_measurements(self):
        text = self.execute("repeat-no-metrics")
        self.assertEqual(text.count("[PASS]"), 1)
        self.assertNotIn("[HOST-PERF]", text)

    def test_main_return_zero_without_issue_still_requires_both_original_results(self):
        text = self.execute("no-issue")
        self.assertEqual(text.count("[PASS]"), 1)
        self.assertNotIn("[HOST-PERF]", text)

    def test_early_nonzero_result_aborts_the_other_waiter(self):
        text = self.execute("early-fail")
        self.assertNotIn("[PASS]", text)
        self.assertIn("[FAIL]", text)

    def test_early_zero_cannot_skip_a_required_later_barrier(self):
        text = self.execute("early-zero")
        self.assertNotIn("[PASS]", text)
        self.assertIn("[FAIL]", text)

    def test_published_nonzero_result_is_failure_even_before_abort_store(self):
        text = self.execute("published-failure-no-abort")
        self.assertNotIn("[PASS]", text)
        self.assertIn("hart0_rc=0 hart1_rc=7 hart1_done=1", text)
        self.assertIn("[FAIL]", text)

    def test_missing_peer_is_bounded_and_never_passes(self):
        text = self.execute("missing-peer")
        self.assertNotIn("[PASS]", text)
        self.assertIn("timeout stage=peer-issue-ready", text)

    def test_missing_program_done_and_post_measurement_check_failure_never_pass(self):
        for mode in ("missing-program-done", "fail-after-measurement"):
            with self.subTest(mode=mode):
                text = self.execute(mode)
                self.assertNotIn("[PASS]", text)
                self.assertNotIn("[HOST-PERF]", text)


PROBE = r'''
#include <xs.h>
#include <hpu_dual.h>
#ifndef PROBE_TLS_SIZE
#define PROBE_TLS_SIZE (148 * 1024)
#endif
__thread volatile unsigned char larger_shadow[PROBE_TLS_SIZE] __attribute__((aligned(256)));
volatile unsigned long bss_probe[8];
const char __am_mainargs[] = "dual-link-static";
int g_config_disable_timer;
int printf(const char *format, ...) { (void)format; return 0; }
int vprintf(const char *format, va_list args) { (void)format; (void)args; return 0; }
void __am_init_uartlite(void) {}
void __am_init_16550(void) {}
void __am_uartlite_putchar(char value) { (void)value; }
void __am_16550_putchar(char value) { (void)value; }
void plic_init(uint32_t sources, uint32_t contexts) { bss_probe[0] = sources + contexts; }
int main(const char *args) {
  (void)args;
  larger_shadow[PROBE_TLS_SIZE - 1] = (unsigned char)hpu_dual_hart;
  if (larger_shadow[0]) return 2;
  int rc = hpu_dual_issue_barrier();
  if (rc) return rc;
  return hpu_dual_program_done(1, 2);
}
'''


@unittest.skipUnless(shutil.which("riscv64-linux-gnu-gcc"), "RV64 cross compiler unavailable")
class DualStaticLinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cc = "riscv64-linux-gnu-gcc"
        cls.flags = ["-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror", "-Wno-main", "-ffreestanding",
                     "-fno-builtin", "-fno-stack-protector", "-fno-pic", "-mcmodel=medany", "-march=rv64gc",
                     "-mabi=lp64d", "-ftls-model=local-exec", "-mno-relax", "-ffunction-sections", "-fdata-sections",
                     "-DHPU_DUAL=1", "-DDUAL_CORE=1", "-D__ARCH_RISCV64_XS=1", "-DLINKNAN_HPU_IT=1",
                     '-DARCH_H="arch/riscv64-xs-hpu-dual.h"', '-DISA_H="riscv.h"',
                     *("-I" + str(path) for path in (AM, AM / "include", AM / "src/xs/include",
                                                   AM / "src/nemu/include", ROOT / "libs/klib/include"))]
        cls.probe = CACHE / "dual-probe.c"
        cls.probe.write_text(PROBE)
        cls.objects = []
        for name, source in (("start", START), ("runtime", RUNTIME), ("trm", AM / "src/noop/isa/riscv/trm.c")):
            target = CACHE / (name + ".o")
            run([cls.cc, *cls.flags, "-c", source, "-o", target])
            cls.objects.append(target)
        run([cls.cc, *cls.flags, "-c", cls.probe, "-o", CACHE / "probe.o"])
        cls.elf = CACHE / "dual-probe.elf"
        run([cls.cc, "-nostdlib", "-static", "-no-pie", "-Wl,--no-relax,--gc-sections,--build-id=none",
             "-Wl,-T," + str(LINKER), *cls.objects, CACHE / "probe.o", "-o", cls.elf])
        listing = run(["riscv64-linux-gnu-nm", "-n", cls.elf])
        cls.symbols = {fields[2]: int(fields[0], 16) for line in listing.splitlines()
                       if len(fields := line.split()) == 3}
        cls.start_disassembly = run(["riscv64-linux-gnu-objdump", "-d", "--disassemble=_start", cls.elf])

    def test_large_per_hart_tls_stack_and_ddr_ranges_are_disjoint(self):
        symbol = self.symbols
        self.assertGreater(symbol["_tls_size"], 148 * 1024)
        self.assertLessEqual(symbol["_tls_size"], symbol["_dual_tls_stride"])
        self.assertEqual(symbol["_dual_tls_stride"], 0x100000)
        self.assertEqual(symbol["_dual_tls_hart1"] - symbol["_dual_tls_begin"], 0x100000)
        self.assertEqual(symbol["_dual_tls_end"] - symbol["_dual_tls_hart1"], 0x100000)
        self.assertEqual(symbol["_dual_stack_hart0_top"] - symbol["_dual_stack_begin"], 0x40000)
        self.assertEqual(symbol["_dual_stack_hart1_top"] - symbol["_dual_stack_hart1_bottom"], 0x40000)
        self.assertLessEqual(symbol["_dual_tls_end"], symbol["_dual_stack_begin"])
        self.assertLess(symbol["_heap_start"], 0x87000000)
        self.assertTrue(all(symbol[name] % 16 == 0 for name in
                            ("_dual_tls_begin", "_dual_tls_hart1", "_dual_stack_hart0_top", "_dual_stack_hart1_top")))

    def test_startup_initializes_bss_tls_and_hart_id_before_first_c_call(self):
        source = START.read_text()
        self.assertLess(source.index("bnez a0, .Lwait_bss"), source.index(".Lclear_bss:"))
        self.assertLess(source.index(".Lcopy_tdata:"), source.index("call _trm_init"))
        self.assertLess(source.index(".Lzero_tbss:"), source.index("call _trm_init"))
        self.assertLess(source.index("sw a0, %tprel_lo(hpu_dual_hart)"), source.index("call _trm_init"))
        self.assertIn(".section .data.dual_boot", source)
        self.assertIn("_dual_bss_ready", self.start_disassembly)
        self.assertIn("tp", self.start_disassembly)
        relocations = run(["riscv64-linux-gnu-readelf", "-r", CACHE / "start.o"])
        self.assertIn("R_RISCV_TPREL", relocations)
        self.assertNotIn("R_RISCV_RELAX", relocations)

    def test_boot_release_is_loaded_zero_data_not_bss(self):
        symbol = self.symbols
        self.assertFalse(symbol["_bss_start"] <= symbol["_dual_bss_ready"] < symbol["_bss_end"])
        data = self.elf.read_bytes()
        phoff = struct.unpack_from("<Q", data, 32)[0]
        phsize, phcount = struct.unpack_from("<HH", data, 54)
        for index in range(phcount):
            kind, _, offset, address, _, filesz, _, _ = struct.unpack_from("<IIQQQQQQ", data, phoff + phsize * index)
            if kind == 1 and address <= symbol["_dual_bss_ready"] < address + filesz:
                at = offset + symbol["_dual_bss_ready"] - address
                self.assertEqual(data[at:at + 4], b"\0" * 4)
                return
        self.fail("BSS-ready flag is not part of a file-backed load segment")

    def test_actual_cte_and_machine_trap_compile_with_tls_and_no_shared_plic_reset(self):
        # Existing CTE is built with the project's -Wall -Werror policy; do not
        # turn unrelated legacy -Wextra diagnostics into AM/TLS regressions.
        cte_flags = [flag for flag in self.flags if flag != "-Wextra"]
        for name in ("cte.c", "cte64.c", "mtime.S"):
            run([self.cc, *cte_flags, "-c", AM / "src/nemu/isa/riscv" / name, "-o", CACHE / (name + ".o")])
        preprocessed = run([self.cc, *cte_flags, "-E", AM / "src/nemu/isa/riscv/cte64.c"])
        self.assertNotRegex(preprocessed, r"plic_init\s*\(\s*258")
        self.assertIn("__thread", preprocessed)
        machine = run(["riscv64-linux-gnu-objdump", "-dr", CACHE / "mtime.S.o"])
        self.assertIn("hpu_dual_abort_code", machine)
        self.assertIn("__am_machine_trap_fault", machine)

    def test_oversize_tls_is_rejected_instead_of_becoming_shared_or_overlapping(self):
        run([self.cc, *self.flags, "-DPROBE_TLS_SIZE=1048577", "-c", self.probe, "-o", CACHE / "oversize.o"])
        result = subprocess.run([self.cc, "-nostdlib", "-static", "-no-pie", "-Wl,--no-relax,--gc-sections,--build-id=none",
            "-Wl,-T," + str(LINKER), *map(str, self.objects), str(CACHE / "oversize.o"), "-o", str(CACHE / "oversize.elf")],
            capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dual TLS exceeds", result.stderr)


if __name__ == "__main__":
    unittest.main()
