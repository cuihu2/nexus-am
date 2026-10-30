"""双核case覆盖及实际runtime的pthread隔离；不执行HPU或声称RTL通过。"""
import csv
import importlib.util
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
NO_ISSUE = {"00_02_mmio_rw", "00_10_return_0", "00_11_return_1", "02_02_window_write_order"}
IRQ_SMOKES = {"00_04_psync_irq", "00_05_dload_irq", "00_07_loopback_irq", "00_08_compute_irq"}
ISSUE = re.compile(r"\b(?:dload(?:_mod)?|raw_dload_[a-z0-9_]+|dstore(?:_release)?|psync|pmodld|op_[a-z_]+|hpu_(?:program|run)_[a-z0-9_]+)\s*\(")
MOCK_DUAL = """#ifndef HOST_DUAL_H
#define HOST_DUAL_H
#include <stdint.h>
#define HPU_TLS __thread
#define HPU_DUAL_DDR_STRIDE UINT64_C(0x04000000)
extern __thread unsigned hpu_dual_hart;
static inline uint64_t hpu_dual_mem_base(uint64_t base) { return base + hpu_dual_hart * HPU_DUAL_DDR_STRIDE; }
int hpu_dual_issue_barrier(void);
int hpu_dual_program_done(uint64_t, uint64_t);
int hpu_dual_log(const char *, ...) __attribute__((format(printf, 1, 2)));
#endif
"""

NATIVE = r"""
#include <assert.h>
#include <pthread.h>
#include <workload.h>
#include <hpu/trace.h>
_Static_assert(MEM_BASE_CONSTANT == EXPECTED_BASE, "base assertion must remain constant");
__thread unsigned hpu_dual_hart;
const uint32_t initial_image[IMAGE_LINES * LINE_WORDS] = {[0]=19U, [64]=UINT32_MAX, [128]=0xa5a55a5aU};
const uint32_t golden_words[GOLDEN_WORDS] = {5U, 10U};
const uint8_t writable_lines[IMAGE_LINES] = {0, 1, 0};
const struct output_span outputs[OUTPUT_COUNT] = {{1, 64, 0, 17, 0, 0, 0}};
static uint32_t ram[2][IMAGE_LINES * LINE_WORDS];
static uintptr_t trace_addresses[2], app_trace_addresses[2];
static pthread_barrier_t rendezvous;
static void meet(void) { int rc=pthread_barrier_wait(&rendezvous); assert(rc==0 || rc==PTHREAD_BARRIER_SERIAL_THREAD); }
uint32_t test_csr_read(uintptr_t address) { return address==CSR_STATUS ? STATUS_VALID : 0U; }
void test_csr_write(uintptr_t address, uint32_t value) { (void)address; (void)value; assert(!"not a target MMIO test"); }
uint64_t test_cycle(void) { return 1U; }
volatile uint32_t *test_line(unsigned line) { return ram[hpu_dual_hart] + line * LINE_WORDS; }
static void *lane(void *argument) {
    hpu_dual_hart=(unsigned)(uintptr_t)argument;
    const unsigned hart=hpu_dual_hart;
    assert(MEM_BASE == EXPECTED_BASE + (uint64_t)hart * UINT64_C(0x04000000));
    assert(CSR_BASE == UINT64_C(0x08000000) + (uint64_t)hart * UINT64_C(0x1000));
    assert(CSR_IRQ == UINT64_C(0x0800001c) + (uint64_t)hart * UINT64_C(0x1000));
    prepare_image();
    phase_mark(100U + hart);
    workload_trace.first_word=10U + hart;
    trace_phase(200U + hart);
    trace_addresses[hart]=(uintptr_t)&workload_trace;
    app_trace_addresses[hart]=(uintptr_t)&application_trace;
    ram[hart][0]=300U + hart;
    meet();
    assert(workload_trace.phase==100U+hart && workload_trace.first_word==10U+hart);
    assert(application_trace.phase==200U+hart && ram[hart][0]==300U+hart);
    assert(ram[hart ^ 1U][0]==300U+(hart ^ 1U));
    return NULL;
}
int main(void) {
    pthread_t threads[2];
    assert(pthread_barrier_init(&rendezvous,NULL,2U)==0);
    for (uintptr_t hart=0; hart<2; ++hart) assert(pthread_create(&threads[hart],NULL,lane,(void *)hart)==0);
    for (unsigned hart=0; hart<2; ++hart) assert(pthread_join(threads[hart],NULL)==0);
    assert(trace_addresses[0]!=trace_addresses[1] && app_trace_addresses[0]!=app_trace_addresses[1]);
    assert(pthread_barrier_destroy(&rendezvous)==0);
    return 0;
}
"""

LOW_STATE = r"""
#include <assert.h>
#include <pthread.h>
#include <stdio.h>
#include <string.h>
#include <hpu/it_v2.h>
#include <hpu/report.h>
#include <hpu/progress.h>
#include <hpu/trace.h>
__thread unsigned hpu_dual_hart;
uint32_t host_memory[2][WINDOW_LINES * WORDS_PER_LINE];
const uint32_t RNS_A[POLY_WORDS]={0U,1U,50061312U,7U};
const uint32_t RNS_B[POLY_WORDS]={1U,0U,3U,50061312U};
static pthread_barrier_t rendezvous;
static uintptr_t state_addresses[2][5];
static __thread unsigned clock_enabled;
static __thread uint64_t local_cycle;
static void meet(void) { int rc=pthread_barrier_wait(&rendezvous); assert(rc==0 || rc==PTHREAD_BARRIER_SERIAL_THREAD); }
int hpu_dual_log(const char *format, ...) { (void)format; return 0; }
volatile uint32_t *ddr_line(unsigned line) { return host_memory[hpu_dual_hart]+line*WORDS_PER_LINE; }
void clean_lines(unsigned line, unsigned count) { assert(line+count<=WINDOW_LINES); }
void invalidate_lines(unsigned line, unsigned count) { assert(line+count<=WINDOW_LINES); }
void mem_fence(void) {}
void hpu_fence(void) {}
const char *progress_host_mainargs(void) { return hpu_dual_hart ? "subcase=1" : "all"; }
void progress_host_enable_cycle(void) { ++clock_enabled; }
uint64_t progress_host_cycle(void) { local_cycle+=(hpu_dual_hart+1U)*100U; return local_cycle; }
@IMPLEMENTATIONS@
static void *lane(void *argument) {
    hpu_dual_hart=(unsigned)(uintptr_t)argument;
    const unsigned hart=hpu_dual_hart;
    assert(v2_prepare(hart,50061313U,50077697U)==0);
    assert(v2_allow_output(LINE_OUT+hart,1U)==0);
    assert(result_context(hart ? "lane1" : "lane0",hart+3U)==0);
    assert(progress_begin(hart ? "lane1" : "lane0",4U)==0);
    phase_mark(hart ? "lane1-phase" : "lane0-phase");
    trace_phase(70U+hart);
    state_addresses[hart][0]=(uintptr_t)shadow;
    state_addresses[hart][1]=(uintptr_t)output_allowed;
    state_addresses[hart][2]=(uintptr_t)&current_case;
    state_addresses[hart][3]=(uintptr_t)&started;
    state_addresses[hart][4]=(uintptr_t)&application_trace;
    meet();
    assert(prepared==1 && started==1 && total_subcases==4U && clock_enabled==1U);
    assert(selected_all==(hart==0U) && selected_subcase==(hart==0U ? 0U : 1U));
    assert(strcmp(current_case,hart ? "lane1" : "lane0")==0 && current_round==hart+3U && next_block==0U);
    assert(strcmp(previous_phase,hart ? "lane1-phase" : "lane0-phase")==0);
    assert(application_trace.phase==70U+hart);
    assert(output_allowed[LINE_OUT+hart]==1U && output_allowed[LINE_OUT+(hart^1U)]==0U);
    assert(v2_expected(LINE_A)[2]==(hart ? 50061312U : RNS_A[2]));
    assert(v2_expected(LINE_A)[3]==(hart ? 50061311U : 7U));
    assert(v2_check_memory("lane-private-guard")==0);
    assert(result_compare("oracle",ddr_line(LINE_A),v2_expected(LINE_A),POLY_WORDS,50061313U)==0);
    assert(next_block==1U);
    return NULL;
}
int main(void) {
    pthread_t threads[2];
    _Static_assert(sizeof(shadow)==131072U,"actual shadow size changed");
    assert(pthread_barrier_init(&rendezvous,NULL,2U)==0);
    for (uintptr_t hart=0; hart<2; ++hart) assert(pthread_create(&threads[hart],NULL,lane,(void *)hart)==0);
    for (unsigned hart=0; hart<2; ++hart) assert(pthread_join(threads[hart],NULL)==0);
    for (unsigned field=0;field<5;++field) assert(state_addresses[0][field]!=state_addresses[1][field]);
    assert(pthread_barrier_destroy(&rendezvous)==0);
    return 0;
}
"""


class DualCaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with (ROOT / "cases.tsv").open() as stream:
            cls.rows = list(csv.DictReader(stream, delimiter="\t"))

    def test_all_existing_cases_keep_numbers_and_checked_issue_barriers(self):
        self.assertEqual(len(self.rows), 115)
        self.assertEqual(sum(row["suite"] == "default" for row in self.rows), 109)
        for row in self.rows:
            with self.subTest(case=row["case_id"]):
                code = (ROOT / row["source"]).read_text()
                if row["case_id"] in NO_ISSUE:
                    self.assertNotIn("hpu_dual_issue_barrier", code)
                    continue
                self.assertEqual(code.count("if (hpu_dual_issue_barrier() != 0)"), 1)
                main = code.index("int main(void)")
                masked = re.sub(r"/\*.*?\*/|//[^\n]*", "", code[main:], flags=re.S)
                self.assertLess(masked.index("hpu_dual_issue_barrier"), ISSUE.search(masked).start())
                block = code.split("if (hpu_dual_issue_barrier() != 0)", 1)[1].split("#endif", 1)[0]
                self.assertIn("return case_fail", block)
                if row["kind"] != "lowlevel" or row["case_id"] in IRQ_SMOKES:
                    self.assertIn("irq_close();", block)

    def test_performance_window_and_pair_completion_are_not_redefined(self):
        for row in self.rows:
            code = (ROOT / row["source"]).read_text()
            if row["kind"] != "performance":
                self.assertNotIn("hpu_dual_program_done", code)
                continue
            self.assertIn('_Static_assert(MEM_BASE_CONSTANT == UINT64_C(0x90000000)', code)
            start = code.index("cycle_start = perf_cycle_read();")
            end = code.index("cycle_end = perf_cycle_read();")
            done = code.index("if (hpu_dual_program_done(cycle_start, cycle_end) != 0)")
            self.assertLess(code.index("hpu_dual_issue_barrier"), start)
            self.assertLess(end, done)
            self.assertIn(f"hpu_run_{row['program_stem']}();", code[start:end])
            self.assertIn("if (rc == 0) wait_rc = performance_wait();", code[start:end])
            self.assertNotIn("profiled", code)
            self.assertIn("metric=issue_to_irq_done_v1 completion=plic_irq", code)
            self.assertEqual(code.count("HPU_DUAL_LANE_ARGUMENT"), 1)
            self.assertIn("HPU_DUAL_LANE_FORMAT", code)
        prefix = (ROOT / "src/03_instructions/03_08_psync_l4_n1024.c").read_text()
        self.assertIn("scenario < 3U", prefix)
        self.assertIn("round < 2U", prefix)
        self.assertLess(prefix.index("arm_rc ="), prefix.index("hpu_dual_issue_barrier"))
        self.assertIn("for (;;)", (ROOT / "src/00_smoke/00_01_dload_hold.c").read_text())
        self.assertIn("return 1;", (ROOT / "src/00_smoke/00_11_return_1.c").read_text())

    def test_mutable_static_inventory_is_lane_local(self):
        expected = {
            "runtime/it_v2_memory.c": ("shadow", "output_allowed", "prepared"),
            "runtime/it_report.c": ("current_case", "current_round", "next_block"),
            "runtime/it_progress.c": ("total_subcases", "selected_subcase", "selected_all", "started", "previous_cycle", "previous_phase"),
            "src/01_connection/01_07_compute_writeback.c": ("golden",),
            "src/02_boundary/02_16_cpu_hpu_mem_branch_mix.c": ("cpu_scratch",),
        }
        for relative, names in expected.items():
            code = (ROOT / relative).read_text()
            for name in names:
                self.assertRegex(code, r"static HPU_TLS [^;\n]*\b" + name + r"\b[^;\n]*;")
        self.assertIn("HPU_TLS volatile struct hpu_trace_record application_trace;", (ROOT / "runtime/it_trace.c").read_text())
        self.assertIn("HPU_TLS volatile struct workload_progress workload_trace;", (ROOT / "runtime/native/image.c").read_text())

    def test_actual_native_trace_and_addresses_are_private_on_both_ddr_bases(self):
        with tempfile.TemporaryDirectory(prefix="dual-native-", dir=self.host_parent()) as temporary:
            directory = Path(temporary)
            (directory / "hpu_dual.h").write_text(MOCK_DUAL)
            source = directory / "native.c"
            source.write_text(NATIVE)
            for base in ("0x87000000ULL", "0x90000000ULL"):
                binary = directory / ("native-" + base)
                self.compile(directory, source, binary, [f"-DMEM_BASE={base}", f"-DEXPECTED_BASE={base}", "-DWORKLOAD_HOST_TEST"],
                             [ROOT / "runtime/native/image.c", ROOT / "runtime/it_trace.c"], host_headers=True)
                subprocess.run([str(binary)], check=True, capture_output=True)

    def test_actual_lowlevel_shadow_permissions_progress_report_and_trace_are_private(self):
        spec = importlib.util.spec_from_file_location("dual_v2_fixture", ROOT / "scripts/test-v2-memory.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory(prefix="dual-low-state-", dir=self.host_parent()) as temporary:
            directory = Path(temporary)
            (directory / "hpu").mkdir()
            (directory / "hpu_dual.h").write_text(MOCK_DUAL)
            steps = module.MOCK_STEPS.replace("#include <stdint.h>", "#include <stdint.h>\n#include <hpu/dual.h>")
            steps = steps.replace("extern uint32_t host_memory[WINDOW_LINES * WORDS_PER_LINE];", "extern uint32_t host_memory[2][WINDOW_LINES * WORDS_PER_LINE];")
            steps = steps.replace("((uintptr_t)host_memory)", "((uintptr_t)host_memory[hpu_dual_hart])")
            (directory / "hpu/steps.h").write_text(steps)
            (directory / "klib.h").write_text("#include <stdio.h>\n#include <string.h>\n")
            implementations = "\n".join(f'#include "{ROOT / "runtime" / name}"' for name in
                                         ("it_v2_memory.c", "it_report.c", "it_progress.c", "it_trace.c"))
            source = directory / "low.c"
            source.write_text(LOW_STATE.replace("@IMPLEMENTATIONS@", implementations))
            binary = directory / "low"
            self.compile(directory, source, binary, ["-DHPU_PROGRESS_HOST_TEST", "-DHPU_LOG_LEVEL=2"], [], host_headers=False)
            subprocess.run([str(binary)], check=True, capture_output=True)

    @staticmethod
    def host_parent():
        parent = ROOT / "build/host-tests"
        parent.mkdir(parents=True, exist_ok=True)
        return parent

    def test_actual_irq_driver_keeps_source_context_and_six_round_state_private(self):
        with tempfile.TemporaryDirectory(prefix="dual-irq-", dir=self.host_parent()) as temporary:
            directory = Path(temporary)
            headers = {
                "hpu_dual.h": MOCK_DUAL,
                "am.h": "#ifndef HOST_AM_H\n#define HOST_AM_H\ntypedef struct { int unused; } _Context;\n"
                        "typedef struct { int event; } _Event;\nenum { _EVENT_IRQ_IODEV=1 };\n"
                        "void _intr_write(int); int _cte_init(void *);\n#endif\n",
                "xsextra.h": "#include <am.h>\nvoid seip_handler_reg(_Context *(*)(_Event, _Context *));\n",
                "xs.h": "#define PLIC_BASE_ADDR 0x3c000000UL\n",
                "klib.h": "#include <stdio.h>\n",
            }
            for name, contents in headers.items():
                (directory / name).write_text(contents)
            irq = (ROOT / "src/common/hpu_irq.c").read_text()
            irq, reads = re.subn(r"static uint32_t mmio_read32\([^)]*\) \{.*?\n\}",
                                "static uint32_t mmio_read32(uint64_t a) { return host_read(a); }", irq, flags=re.S)
            irq, writes = re.subn(r"static void mmio_write32\([^)]*\) \{.*?\n\}",
                                 "static void mmio_write32(uint64_t a, uint32_t v) { host_write(a, v); }", irq, flags=re.S)
            irq, assembly = re.subn(r'__asm__ volatile\([^;]*\);', '(void)0;', irq)
            self.assertEqual((reads, writes, assembly), (1, 1, 5))
            preamble = r'''
#include <assert.h>
#include <pthread.h>
#include <stdint.h>
#include <am.h>
#include <platform.h>
__thread unsigned hpu_dual_hart;
int g_config_disable_timer=1;
static pthread_barrier_t rendezvous;
static uint32_t plic[2][4];
static __thread uint32_t test_level;
static __thread int clearing, enabled;
static __thread unsigned init_calls, claims, completes;
static __thread _Context *(*registered)(_Event, _Context *);
static void meet(void) { int rc=pthread_barrier_wait(&rendezvous); assert(rc==0 || rc==PTHREAD_BARRIER_SERIAL_THREAD); }
static unsigned cell_index(uintptr_t address) {
    const unsigned hart=hpu_dual_hart;
    const uintptr_t expected[4]={0x3c000404UL+hart*4U,0x3c0020a0UL+hart*0x100U,
                                0x3c201000UL+hart*0x2000U,0x3c201004UL+hart*0x2000U};
    for (unsigned index=0;index<4;++index) if (address==expected[index]) return index;
    assert(!"wrong lane/source/PLIC context address"); return 0;
}
static uint32_t host_read(uintptr_t address) {
    unsigned index=cell_index(address); if (index==3U) ++claims;
    return plic[hpu_dual_hart][index];
}
static void host_write(uintptr_t address,uint32_t value) {
    unsigned index=cell_index(address);
    if (index==3U) { assert(value==257U+hpu_dual_hart && test_level==0U); ++completes; value=0U; }
    plic[hpu_dual_hart][index]=value;
}
'''
            harness = r'''
void _intr_write(int value) { enabled=value; }
int _cte_init(void *unused) { (void)unused; assert(g_config_disable_timer==1 && ++init_calls==1U); return 0; }
void seip_handler_reg(_Context *(*callback)(_Event,_Context *)) { registered=callback; }
uint32_t test_csr_read(uintptr_t address) {
    if (address==CSR_STATUS) return STATUS_VALID;
    if (address==CSR_FAULT) return 0U;
    assert(address==CSR_IRQ); if (clearing) test_level=0U; return test_level;
}
void test_csr_write(uintptr_t address,uint32_t value) {
    assert(address==CSR_IRQ && (value==IRQ_LEVEL || value==0U)); clearing=value==IRQ_LEVEL;
}
static void *lane(void *argument) {
    hpu_dual_hart=(unsigned)(uintptr_t)argument; const unsigned hart=hpu_dual_hart;
    plic[hart][1]=8U; assert(irq_reset_events()==0);
    for (unsigned scenario=0;scenario<3;++scenario) {
        assert(irq_open()==0 && init_calls==1U && enabled==1);
        for (unsigned round=0;round<2;++round) {
            unsigned expected=scenario*2U+round;
            assert(irq_event_count()==expected && irq_handler_count()==expected && irq_poll()==0);
            meet(); plic[hart][3]=257U+hart; test_level=IRQ_LEVEL;
            _Context context={0}; assert(registered((_Event){_EVENT_IRQ_IODEV},&context)==&context); meet();
            assert(irq_poll()==1 && irq_event_count()==expected+1U && irq_handler_count()==expected+1U);
            assert(claims==expected+1U && completes==expected+1U && test_level==0U);
            if (round==0U) assert(irq_rearm()==0);
        }
        irq_close(); assert(enabled==0 && plic[hart][0]==0U && plic[hart][1]==8U);
    }
    assert(irq_event_count()==6U && irq_cte_init_count()==1U); return NULL;
}
int main(void) {
    pthread_t threads[2]; assert(pthread_barrier_init(&rendezvous,NULL,2U)==0);
    for (uintptr_t hart=0;hart<2;++hart) assert(pthread_create(&threads[hart],NULL,lane,(void *)hart)==0);
    for (unsigned hart=0;hart<2;++hart) assert(pthread_join(threads[hart],NULL)==0);
    assert(pthread_barrier_destroy(&rendezvous)==0); return 0;
}
'''
            source = directory / "irq.c"
            source.write_text(preamble + irq + harness)
            binary = directory / "irq"
            self.compile(directory, source, binary, ["-DHPU_NATIVE_IRQ", "-DWORKLOAD_HOST_TEST"], [], host_headers=True)
            subprocess.run([str(binary)], check=True, capture_output=True)

    @staticmethod
    def compile(directory, source, binary, flags, production, host_headers):
        subprocess.run(shlex.split(os.environ.get("HOST_CC", "cc")) + [
            "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror", "-D_GNU_SOURCE", "-DHPU_DUAL", "-pthread",
            "-I", str(directory), *(["-I", str(ROOT / "test/host/include")] if host_headers else []),
            "-I", str(ROOT / "include"), *flags, str(source), *(str(path) for path in production), "-o", str(binary)], check=True)


if __name__ == "__main__":
    unittest.main()
