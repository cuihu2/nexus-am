"""仅使用合成UART协议数据验证解析，不代表真实HPU或FPGA结果。"""

import csv
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from parse_dual import PAIR_METRIC, export, load_catalog, parse, summarize_pairs
from parse_performance import parse as parse_performance, summarize
from test_parse_performance import record


ROOT = Path(__file__).resolve().parents[1]
CASE = "07_02_ckks_hadd_l4_n1024"
RAW_CASE = "00_04_psync_irq"
NATIVE_CASE = "03_01_padd_l4_n1024"
REVISION = "synthetic-parser-unit-test;not-hardware"


def line(hart, payload):
    return f"[DUAL][hart={hart}] {payload.rstrip()}\n"


def boot_line(hart, case=None):
    suffix = f" case={case}" if case is not None else ""
    return line(hart, f"[BOOT] csr=0x{0x08000000 + 4096 * hart:x} irq={257+hart} "
                f"context={1+2*hart} ddr_stride=0x4000000{suffix}")


def run(case=CASE, *, variant="optimized", cycles=(80, 90), pair_cycles=105, perf=True, native=True,
        measured=True, rcs=(0, 0), final="PASS", leader_case=False, current_api=False):
    text = ""
    for hart in (0, 1):
        text += boot_line(hart, case if current_api else None)
        text += line(hart, f"[HPU][START] {case} N=1024 level=4")
    for hart in (1, 0):
        if perf:
            measurement = record(case=case, variant=variant, end=100+cycles[hart], cycles=cycles[hart]).rstrip()
            if current_api:
                measurement += f" lane={hart} pair_jobs=2"
            text += line(hart, measurement)
        if rcs[hart] == 0:
            text += line(hart, f"[FRONTEND][PASS] {case} outputs=1 wait-cycles=11" if native else
                         f"[HPU][PASS] /unit/worktree/src/00_smoke/{case}.c rc=0")
        else:
            text += line(hart, f"[HPU][FAIL] {case}.c:42 rc=1")
    suffix = f" case={case}" if leader_case else ""
    done = " hart1_done=1" if current_api else ""
    text += line(0, f"[RESULT] hart0_rc={rcs[0]} hart1_rc={rcs[1]}{done}{suffix}")
    if measured:
        for hart in (0, 1):
            text += line(0, f"[PERF] hart={hart} metric=issue_to_irq_done_v1 cycles={cycles[hart]} verified=1{suffix}")
        text += line(0, f"[PERF] jobs=2 metric={PAIR_METRIC} cycles={pair_cycles} verified=1{suffix}")
    return text + line(0, f"[{final}] both_harts_checked=1{suffix}")


class DualParserTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="hpu-dual-parser-unit-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.log = self.directory / "synthetic.log"
        self.catalog = load_catalog(ROOT / "cases.tsv")

    def read(self, text, **kwargs):
        self.log.write_text(text)
        return parse([self.log], self.catalog, REVISION, **kwargs)

    def test_complete_07_exports_both_harts_and_pair_without_summing_cycles(self):
        result = self.read(run())
        self.assertEqual(len(result["cases"]), 1)
        self.assertEqual(result["cases"][0]["status"], "PASS")
        self.assertEqual(result["cases"][0]["performance_verified"], 1)
        self.assertEqual([(row["hart"], row["cycles"]) for row in result["samples"]], [(0, 80), (1, 90)])
        self.assertEqual(result["pairs"][0]["cycles"], 105)
        self.assertEqual(result["pairs"][0]["metric"], PAIR_METRIC)
        self.assertNotEqual(result["pairs"][0]["cycles"], sum(row["cycles"] for row in result["samples"]))

    def test_current_boot_done_and_lane_metadata_are_accepted_and_checked(self):
        result = self.read(run(current_api=True, leader_case=True))
        self.assertEqual([row["hart"] for row in result["samples"]], [0, 1])
        for before, after, message in (("hart1_done=1", "hart1_done=0", "hart1_done=0"),
                                       ("lane=1 pair_jobs=2", "lane=0 pair_jobs=2", "lane differs"),
                                       ("lane=1 pair_jobs=2", "lane=1 pair_jobs=1", "lane/pair_jobs")):
            with self.subTest(after=after), self.assertRaisesRegex(ValueError, message):
                self.read(run(current_api=True, leader_case=True).replace(before, after))

    def test_both_unique_boot_records_are_required_even_with_explicit_case(self):
        for text in (run().replace(boot_line(0), ""), run().replace(boot_line(1), ""),
                     run().replace(boot_line(0), "").replace(boot_line(1), ""),
                     run().replace(boot_line(0), boot_line(0)*2),
                     run().replace(boot_line(1), boot_line(0))):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "BOOT"):
                self.read(text, case_id=CASE)

    def test_boot_identity_csr_source_context_stride_and_case_must_match_hart(self):
        for hart in (0, 1):
            good = boot_line(hart, CASE)
            changes = ((f"csr=0x{0x08000000+4096*hart:x}", "csr=0x4000000"),
                       (f"irq={257+hart}", "irq=256"), (f"context={1+2*hart}", "context=0"),
                       ("ddr_stride=0x4000000", "ddr_stride=0x2000000"), ("case="+CASE, "case="+RAW_CASE))
            for before, after in changes:
                with self.subTest(hart=hart, after=after), self.assertRaisesRegex(ValueError, "BOOT"):
                    self.read(run(current_api=True).replace(good, good.replace(before, after)))
        with self.assertRaisesRegex(ValueError, "BOOT case differs from explicit"):
            self.read(run(current_api=True), case_id=RAW_CASE)

    def test_global_fatal_before_or_after_uart_pass_invalidates_entire_export(self):
        diagnostics = ("HIT BAD TRAP at pc = 0x80000100", "Assertion failed: unexpected HPU state",
                       "test: Assertion 'done != 0' failed.", "%Fatal: top.sv:42: aborting",
                       "FATAL: PLIC unexpected interrupt", "EXCEEDED MAX CYCLE", "Unknown trap code: 1")
        for diagnostic in diagnostics:
            for text in (diagnostic+"\n"+run(), run()+diagnostic+"\n",
                         run()+line(1, diagnostic)):
                with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(ValueError, "fatal simulator/runtime"):
                    self.read(text)
        self.log.write_text(run()+"FATAL: failure after both-hart PASS\n")
        output = self.directory / "must-not-export"
        with self.assertRaisesRegex(ValueError, "fatal simulator/runtime"):
            export([self.log], ROOT / "cases.tsv", REVISION, output)
        self.assertFalse(output.exists())

    def test_zero_fault_status_and_uart_only_run_do_not_require_exit_marker(self):
        result = self.read("status=0x1 fault=0 irq=0\n" + run(current_api=True, leader_case=True) +
                           "status=0x1 fault=0x0 irq=0 cause=0\n")
        self.assertEqual(result["cases"][0]["status"], "PASS")

    def test_lowlevel_case_without_timing_never_invents_performance(self):
        result = self.read(run(RAW_CASE, perf=False, native=False, measured=False))
        self.assertEqual(result["cases"][0]["status"], "PASS")
        self.assertEqual(result["cases"][0]["performance_verified"], 0)
        self.assertFalse(result["samples"] or result["pairs"])

    def test_dummy_zero_cycles_are_not_exported_as_measurements(self):
        result = self.read(run(RAW_CASE, perf=False, native=False, cycles=(0, 0), pair_cycles=0))
        self.assertEqual(result["cases"][0]["performance_verified"], 0)
        self.assertFalse(result["samples"] or result["pairs"])
        with self.assertRaisesRegex(ValueError, "nonzero leader"):
            self.read(run(pair_cycles=0))

    def test_non07_leader_cycles_are_real_but_endpoints_remain_blank(self):
        result = self.read(run(NATIVE_CASE, perf=False))
        self.assertEqual(len(result["samples"]), 2)
        self.assertEqual(result["samples"][0]["cycles"], 80)
        self.assertIsNone(result["samples"][0]["start"])
        self.assertIsNone(result["samples"][0]["end"])
        self.assertEqual(result["samples"][0]["variant"], "")
        self.assertEqual(len(summarize(result["samples"])), 2)

    def test_per_hart_rounds_and_optimization_ratios_are_separate(self):
        result = self.read(run() + run(cycles=(100, 110), pair_cycles=125) +
                           run(variant="noopt", cycles=(180, 300), pair_cycles=330))
        self.assertEqual([row["round"] for row in result["cases"]], [1, 2, 3])
        summary = summarize(result["samples"])
        optimized = {row["hart"]: row for row in summary if row["variant"] == "optimized"}
        self.assertEqual(optimized[0]["noopt_over_optimized"], 2)
        self.assertEqual(optimized[1]["noopt_over_optimized"], 3)
        self.assertEqual(optimized[0]["rounds"], 2)
        pair_summary = summarize_pairs(result["pairs"])
        optimized_pair = next(row for row in pair_summary if row["variant"] == "optimized")
        self.assertAlmostEqual(optimized_pair["noopt_over_optimized"], 330/115)
        self.assertEqual(optimized_pair["metric"], PAIR_METRIC)

    def test_single_hart_pass_or_two_passes_without_leader_is_not_overall_pass(self):
        for text in (boot_line(0) + line(0, f"[HPU][START] {RAW_CASE}") + line(0, f"[HPU][PASS] {RAW_CASE}.c rc=0"),
                     "\n".join(item for item in run().splitlines() if not any(
                         marker in item for marker in ("[RESULT]", "[PERF]", "[PASS] both_harts")))):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "incomplete dual run"):
                self.read(text)

    def test_missing_hart_pass_or_nonzero_rc_cannot_be_hidden_by_leader_pass(self):
        for text in (run().replace(line(1, f"[FRONTEND][PASS] {CASE} outputs=1 wait-cycles=11"), ""),
                     run().replace("hart1_rc=0", "hart1_rc=1"),
                     run().replace("[RESULT]", "[HPU][FAIL] unit-diagnostic\n[DUAL][hart=0] [RESULT]")):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "leader PASS contradicts"):
                self.read(text)

    def test_leader_only_result_and_performance_records(self):
        for marker in ("[RESULT]", "[PERF] hart=0", "[PERF] jobs=2", "[PASS] both_harts"):
            lines = run().splitlines(keepends=True)
            text = "".join(item.replace("[DUAL][hart=0]", "[DUAL][hart=1]", 1)
                           if marker in item else item for item in lines)
            with self.subTest(marker=marker), self.assertRaisesRegex(ValueError, "only leader"):
                self.read(text)

    def test_both_harts_must_run_same_catalog_case(self):
        text = "".join(item.replace(CASE, "07_03_ckks_hmul_reline_l4_n1024")
                       if "[DUAL][hart=1]" in item else item for item in run().splitlines(keepends=True))
        with self.assertRaisesRegex(ValueError, "same case"):
            self.read(text)
        with self.assertRaisesRegex(ValueError, "explicit --case"):
            self.read(run(), case_id=RAW_CASE)
        with self.assertRaisesRegex(ValueError, "unknown explicit"):
            self.read(run(), case_id="missing")

    def test_mismatched_cycles_missing_triplet_and_duplicate_metrics_are_rejected(self):
        removed = line(0, f"[PERF] jobs=2 metric={PAIR_METRIC} cycles=105 verified=1")
        duplicated = line(0, "[PERF] hart=0 metric=issue_to_irq_done_v1 cycles=80 verified=1")
        for text, message in ((run().replace("hart=0 metric=issue_to_irq_done_v1 cycles=80",
                                             "hart=0 metric=issue_to_irq_done_v1 cycles=81"), "cycles differ"),
                              (run().replace(removed, ""), "incomplete leader"),
                              (run().replace(duplicated, duplicated * 2), "duplicate leader"),
                              (run().replace("jobs=2 metric="+PAIR_METRIC, "jobs=2 metric=wrong"), "incompatible aggregate")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.read(text)

    def test_07_requires_both_native_perf_records_and_same_variant(self):
        for text, message in ((run(perf=False), "both NEWAPI-PERF"),
                              (run().replace(line(1, record(end=190, cycles=90)), ""), "both NEWAPI-PERF"),
                              (run().replace("variant=optimized N=1024 level=4", "variant=noopt N=1024 level=4", 1),
                               "different optimization")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.read(text)

    def test_endpoints_and_metric_are_still_strictly_validated(self):
        for text, message in ((run().replace("start=100 end=180 cycles=80", "start=100 end=181 cycles=80"), "64-bit"),
                              (run().replace("metric=issue_to_irq_done_v1 completion=plic_irq", "metric=issue_to_done_v2"),
                               "retired polling metric"),
                              (run().replace("cycles=105 verified=1", f"cycles={1<<64} verified=1"), "64-bit range")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.read(text)

    def test_failed_both_hart_result_is_preserved_without_success_or_performance(self):
        result = self.read(run(RAW_CASE, perf=False, native=False, measured=False, rcs=(0, 1), final="FAIL"))
        self.assertEqual(result["cases"][0]["status"], "FAIL")
        self.assertEqual(result["cases"][0]["hart0_status"], "PASS")
        self.assertEqual(result["cases"][0]["hart1_status"], "FAIL")
        self.assertFalse(result["samples"] or result["pairs"])
        with self.assertRaisesRegex(ValueError, "cannot contain verified performance"):
            self.read(run(rcs=(0, 1), final="FAIL"))

    def test_legacy_case_less_leader_cannot_join_different_cases_in_one_log(self):
        with self.assertRaisesRegex(ValueError, "only one unique case"):
            self.read(run() + run(RAW_CASE, perf=False, native=False, measured=False))
        result = self.read(run(leader_case=True) + run(RAW_CASE, perf=False, native=False,
                                                     measured=False, leader_case=True))
        self.assertEqual(len(result["cases"]), 2)

    def test_all_leader_case_suffixes_are_checked_including_hart_and_pair_perf(self):
        result = self.read(run(leader_case=True))
        self.assertEqual(result["pairs"][0]["case_id"], CASE)
        for marker in ("[RESULT]", "[PERF] hart=0", "[PERF] jobs=2", "[PASS] both_harts"):
            text = "".join(item.replace("case="+CASE, "case="+RAW_CASE)
                           if marker in item else item for item in run(leader_case=True).splitlines(keepends=True))
            with self.subTest(marker=marker), self.assertRaisesRegex(ValueError, "case differs"):
                self.read(text)

    def test_mixed_single_records_bad_hart_prefix_and_trailing_incomplete_run_fail(self):
        for text, message in ((run()+record(), "unprefixed single-hart"),
                              (run().replace("[DUAL][hart=1]", "[DUAL][hart=2]", 1), "hart prefix"),
                              (run()+boot_line(0)+line(0, f"[HPU][START] {CASE}"), "incomplete dual run")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.read(text)

    def test_cli_defaults_to_dual_and_keeps_hart_and_pair_csv_separate(self):
        self.log.write_text(run())
        output = self.directory / "csv"
        subprocess.run([sys.executable, str(ROOT / "scripts/parse_performance.py"), str(self.log),
                        "--revision", REVISION, "--output", str(output)], check=True, capture_output=True, text=True)
        with (output / "samples.csv").open() as stream:
            samples = list(csv.DictReader(stream))
        self.assertEqual([row["hart"] for row in samples], ["0", "1"])
        with (output / "pairs.csv").open() as stream:
            pairs = list(csv.DictReader(stream))
        self.assertEqual(pairs[0]["metric"], PAIR_METRIC)
        self.assertEqual(pairs[0]["jobs"], "2")
        with (output / "cases.csv").open() as stream:
            self.assertEqual(next(csv.DictReader(stream))["status"], "PASS")

    def test_export_never_writes_partial_csv_for_incomplete_logs_or_overwrites_results(self):
        self.log.write_text(run().replace(line(0, "[PASS] both_harts_checked=1"), ""))
        output = self.directory / "csv"
        with self.assertRaisesRegex(ValueError, "incomplete dual run"):
            export([self.log], ROOT / "cases.tsv", REVISION, output)
        self.assertFalse(output.exists())
        self.log.write_text(run())
        export([self.log], ROOT / "cases.tsv", REVISION, output)
        with self.assertRaisesRegex(ValueError, "already contains"):
            export([self.log], ROOT / "cases.tsv", REVISION, output)

    def test_cli_reports_nonzero_status_for_complete_failed_dual_run_but_keeps_csv(self):
        self.log.write_text(run(RAW_CASE, perf=False, native=False, measured=False, rcs=(0, 1), final="FAIL"))
        for script in ("parse_performance.py", "parse_dual.py"):
            output = self.directory / script
            result = subprocess.run([sys.executable, str(ROOT / "scripts" / script), str(self.log),
                                     "--revision", REVISION, "--output", str(output)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stderr)
            with (output / "cases.csv").open() as stream:
                self.assertEqual(next(csv.DictReader(stream))["status"], "FAIL")

    def test_default_python_performance_entry_rejects_single_and_accepts_full_dual(self):
        self.log.write_text(run())
        samples = parse_performance([self.log], self.catalog, REVISION)
        self.assertEqual([row["hart"] for row in samples], [0, 1])
        self.log.write_text(record())
        with self.assertRaisesRegex(ValueError, "unprefixed single-hart"):
            parse_performance([self.log], self.catalog, REVISION)


if __name__ == "__main__":
    unittest.main()
