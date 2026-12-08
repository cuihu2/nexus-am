"""逐用例源码必须能直接审阅、定位失败，不退化成共享 main 转发壳。"""
import csv
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SeparatedFunctionalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with (ROOT / "cases.tsv").open(encoding="utf-8") as stream:
            cls.rows = [row for row in csv.DictReader(stream, delimiter="\t") if row["kind"] == "native"]

    def sources(self):
        for row in self.rows:
            path = Path("src/06_applications") / (row["case_id"] + ".c")
            yield row, path, (ROOT / path).read_text(encoding="utf-8")

    def test_every_case_has_a_unique_named_main_and_catalog_source(self):
        self.assertGreaterEqual(len(self.rows), 7)
        self.assertTrue(all(row["group"] == "06" for row in self.rows))
        self.assertEqual(len({row["case_id"] for row in self.rows}), len(self.rows))
        for row, path, source in self.sources():
            with self.subTest(case=row["case_id"]):
                self.assertEqual(row["source"], path.as_posix())
                self.assertEqual(path.stem, row["case_id"])
                self.assertTrue((ROOT / path).with_suffix(".asm").is_file())
                self.assertEqual(source.count("int main(void)"), 1)
                self.assertGreater(len(source.splitlines()), 60, "不得仅转发共享主函数")
                self.assertNotIn("native_case_run", source)
                self.assertNotIn("WORKLOAD_RUN", source)

    def test_parameters_program_and_reference_are_case_specific(self):
        for row, _, source in self.sources():
            with self.subTest(case=row["case_id"]):
                self.assertIn(f"用例：{row['case_id']}", source)
                self.assertIn(row["purpose"], source)
                self.assertIn(f"_Static_assert(DEGREE == {row['degree']}U,", source)
                self.assertIn(f"_Static_assert(LEVEL == {row['level']}U,", source)
                self.assertIn(f"hpu_run_{row['program_stem']}();", source)
                self.assertIn(f"{row['case_id']}.asm", source)
                self.assertIn("参考：", source)

    def test_stages_checks_and_failure_locations_are_explicit(self):
        expected_order = (
            "phase_mark(PHASE_PREPARE);", "prepare_image();",
            "phase_mark(PHASE_CONFIGURE);", "csr_write(CSR_FAULT, FAULT_VALID);",
            "csr_write(CSR_BASE_LO,", "csr_write(CSR_BASE_HI,",
            "csr_write(CSR_SIZE_LO,", "csr_write(CSR_SIZE_HI,",
            "csr_write(CSR_COMMIT, COMMIT);", "if (wait_window() != 0)",
            "if (irq_reset_events() != 0)", "if (irq_open() != 0)",
            "if (irq_event_count() != 0U)", "if (irq_handler_count() != 0U)",
            "phase_mark(PHASE_ISSUE);", "phase_mark(PHASE_WAIT);",
            "const int wait_rc = wait_program();", "if (wait_rc != 0)",
            "if (irq_event_count() != 1U)", "if (irq_handler_count() != 1U)",
            "if ((csr_read(CSR_IRQ) & IRQ_LEVEL) != 0U)", "phase_mark(PHASE_COMPARE);",
            "const int data_rc = check_results();",
            "const int memory_rc = check_memory();", "return case_pass();",
        )
        for row, _, source in self.sources():
            with self.subTest(case=row["case_id"]):
                offsets = [source.index(step) for step in expected_order]
                self.assertEqual(offsets, sorted(offsets))
                self.assertEqual(source.count("if (clear_completion() != 0)"), 1)
                self.assertLess(source.index("clear_completion()"), source.index("csr_write(CSR_COMMIT, COMMIT);"))
                wait = source.index("const int wait_rc = wait_program();")
                close = source.index("irq_close();", wait)
                self.assertLess(close, source.index("if (wait_rc != 0)"))
                self.assertLess(close, source.index('irq_diagnose("program-wait", 0U);'))
                self.assertEqual(source.count("irq_open()"), 1)
                self.assertEqual(source.count("irq_close();"), 5)
                self.assertIn("if (program_rc != 0) {\n        irq_close();", source)
                for register in ("CSR_BASE_LO", "CSR_BASE_HI", "CSR_SIZE_LO", "CSR_SIZE_HI"):
                    self.assertIn(f"if (expect_csr({register},", source)
                self.assertIn("if (data_rc != 0)\n        return case_fail_at(__FILE__, __LINE__);", source)
                self.assertIn("if (memory_rc != 0)\n        return case_fail_at(__FILE__, __LINE__);", source)
                failures = re.findall(r"return (case_fail[^;]*);", source)
                self.assertEqual(len(failures), 17)
                self.assertEqual(set(failures), {"case_fail_at(__FILE__, __LINE__)"})
                self.assertNotIn(" || ", source, "多个失败判据不能再压在同一行")
                self.assertNotRegex(source, r"\bpsync\s*\(", "主程序不得额外插入PSYNC")


if __name__ == "__main__":
    unittest.main()
