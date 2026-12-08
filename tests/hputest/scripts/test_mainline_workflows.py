"""1127 工作流只发布单包且完全不拉取 inline-asm 子模块。"""
import csv
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT.parents[1] / ".github/workflows"
RUNTIME_WORKFLOW = "build-hpu.yml"
MANUAL_ALIASES = ("build-hpu-operator-perf.yml", "build-hpu-frontend.yml")


def block(text, key, indent):
    lines = text.splitlines()
    marker = " " * indent + key + ":"
    start = lines.index(marker) + 1
    end = next((index for index in range(start, len(lines))
                if lines[index].strip() and
                len(lines[index]) - len(lines[index].lstrip()) <= indent), len(lines))
    return "\n".join(lines[start:end])


def inline_list(text, key):
    match = re.search(r"^\s*" + re.escape(key) + r": \[([^\]]*)\]\s*$", text, re.M)
    if match is None:
        raise AssertionError("missing inline list: " + key)
    return [item.strip() for item in match.group(1).split(",")]


class MainlineWorkflowTests(unittest.TestCase):
    def test_cpu_workflow_keeps_cpu_build_and_no_legacy_hpu_jobs(self):
        text = (WORKFLOWS / "build.yml").read_text()
        jobs = block(text, "jobs", 0)
        self.assertEqual(re.findall(r"^  ([\w-]+):$", jobs, re.M), ["build"])
        for target in ("tests/cputest", "tests/softprefetchtest", "tests/dualcoretest",
                       "tests/cacheoptest/dcache", "tests/cacheoptest/icache",
                       "tests/cacheoptest/llc", "tests/aliastest", "tests/countertest",
                       "apps/microbench", "apps/coremark", "apps/loader", "tests/amtest"):
            self.assertIn(target, jobs)
        self.assertIn("name: nexus-am-workloads", jobs)

    def test_hpu_workflow_targets_1127_and_has_zero_inline_asm_dependency(self):
        text = (WORKFLOWS / RUNTIME_WORKFLOW).read_text()
        events = block(text, "on", 0)
        for event in ("push", "pull_request"):
            self.assertEqual(inline_list(block(events, event, 2), "branches"), ["1127"])
        self.assertIn("  workflow_dispatch:", events)
        self.assertEqual(re.findall(r"^  ([\w-]+):$", block(text, "jobs", 0), re.M), ["runtime"])
        self.assertNotIn("matrix:", text)
        self.assertIn("scripts/build-runtime.py", text)
        self.assertNotIn("inline-asm", text)
        self.assertNotIn("--producer", text)
        self.assertNotIn("cmake", text)
        self.assertFalse((ROOT / "third_party/inline-asm").exists())
        self.assertFalse((ROOT / "producer.json").exists())
        self.assertNotIn("inline-asm", (ROOT.parents[1] / ".gitmodules").read_text())

    def test_old_duplicate_hpu_workflows_are_removed(self):
        for name in MANUAL_ALIASES:
            self.assertFalse((WORKFLOWS / name).exists())

    def test_runtime_filters_cover_all_group_sources_and_shared_am_code(self):
        events = block((WORKFLOWS / RUNTIME_WORKFLOW).read_text(), "on", 0)
        expected = ["tests/hputest/**", "tests/hpu_frontend_workload/**", "am/**", "libs/klib/**",
                    "Makefile.app", ".github/workflows/" + RUNTIME_WORKFLOW, ".gitmodules"]
        for event in ("push", "pull_request"):
            with self.subTest(event=event):
                paths = block(block(events, event, 2), "paths", 4)
                self.assertEqual(re.findall(r"^      - '([^']+)'$", paths, re.M), expected)

    def test_runtime_upload_is_one_short_non_nested_elf_and_bin_package(self):
        text = (WORKFLOWS / RUNTIME_WORKFLOW).read_text()
        self.assertEqual(text.count("uses: actions/upload-artifact@"), 1)
        self.assertIn("          name: hpu\n", text)
        self.assertIn("${{ env.HPU_OUTPUT }}/runtime/**/*.elf", text)
        self.assertIn("${{ env.HPU_OUTPUT }}/runtime/**/*.bin", text)
        self.assertNotIn("${{ env.HPU_OUTPUT }}/hpu.zip", text)
        self.assertIn('--root "runtime=$HPU_OUTPUT/runtime" --check-tree --check-only', text)
        self.assertLess(text.index("--check-tree --check-only"), text.index("uses: actions/upload-artifact@"))

    def test_catalog_contains_only_lowlevel_and_hpu_compiler_cases(self):
        with (ROOT / "cases.tsv").open() as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        self.assertEqual({r["group"] for r in rows}, {"00", "01", "02", "06"})
        self.assertEqual(sum(r["kind"] == "lowlevel" for r in rows), 41)
        g06 = [r for r in rows if r["group"] == "06"]
        self.assertGreaterEqual(len(g06), 7)
        self.assertTrue(all(r["profile"] in ("compiler_package", "compiler_handoff") for r in g06))


if __name__ == "__main__":
    unittest.main()
