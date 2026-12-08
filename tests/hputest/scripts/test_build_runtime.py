"""1127 单运行包构建调度、恢复与 hpu-compiler 接收合同测试（无 inline-asm 依赖）。"""
import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location("build_runtime", Path(__file__).with_name("build-runtime.py"))
runtime = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runtime)


class RuntimeBuildTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="hpu-runtime-build-test-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.args = SimpleNamespace(
            output=self.directory / "output",
            am_home=runtime.ROOT.parents[1],
            arch="riscv64-xs",
            cross="riscv64-linux-gnu-",
            wait_cycles=25000000,
            jobs=4,
            group=None,
            case=None,
            log_level=1,
            resume=False,
            reuse_native_from=None,
        )
        (self.args.output / "logs").mkdir(parents=True)

    @staticmethod
    def row(spec):
        identity = spec["case_id"]
        return dict(group=identity[:2], case_id=identity, producer="runtime",
                    elf=f"{identity[:2]}/{identity}.elf", bin=f"{identity[:2]}/{identity}.bin",
                    degree=spec.get("degree", 0), level=spec.get("level", ""),
                    qualifier=spec.get("qualifier", "software-self-check"))

    def invoke_main(self, filters, output):
        low = Mock(side_effect=lambda args, specs: [self.row(spec) for spec in specs])
        functional = Mock(side_effect=lambda args, spec: self.row(spec))
        command = ["build-runtime.py", "--am-home", str(self.args.am_home),
                   "--output", str(output), *filters]
        with patch.object(runtime.sys, "argv", command), patch.object(runtime, "build_lowlevel", low), \
                patch.object(runtime, "build_functional", functional), patch.object(runtime, "run") as run, \
                patch.object(runtime, "target_recipe", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()):
            runtime.main()
        return low, functional, run

    def test_default_schedules_all_lowlevel_and_hpu_compiler_cases_with_single_zip(self):
        low, functional, run = self.invoke_main([], self.directory / "default")
        expected = runtime.catalog_specs()
        low_expected = [r for r in expected if r["kind"] == "lowlevel"]
        g06_expected = [r for r in expected if r["kind"] == "native"]
        self.assertEqual(len(low_expected), 41)
        self.assertGreaterEqual(len(g06_expected), 7)
        self.assertEqual(len(low.call_args.args[1]), len(low_expected))
        self.assertEqual(functional.call_count, len(g06_expected))
        rows = runtime.read_catalog(self.directory / "default/runtime-cases.tsv")
        self.assertEqual(len(rows), len(expected))
        self.assertEqual({row["group"] for row in rows}, {"00", "01", "02", "06"})
        self.assertEqual(run.call_count, 1)
        self.assertIn("--check-tree", run.call_args.args[0])
        self.assertEqual(Path(run.call_args.args[0][-1]).name, "hpu.zip")

    def test_group_and_case_filters_never_schedule_other_groups(self):
        low, functional, _ = self.invoke_main(["--group", "06"], self.directory / "g06")
        low.assert_not_called()
        self.assertGreaterEqual(functional.call_count, 7)
        low, functional, _ = self.invoke_main(["--case", "00_02_mmio_rw"], self.directory / "c00")
        self.assertEqual([r["case_id"] for r in low.call_args.args[1]], ["00_02_mmio_rw"])
        functional.assert_not_called()

    def test_conflicting_group_and_case_stop_before_build(self):
        with self.assertRaisesRegex(ValueError, "未选中任何用例"):
            self.invoke_main(["--group", "00", "--case", "06_01_ckks_chain_n8192"], self.directory / "conflict")

    def test_resume_requires_identical_contract_and_rejects_partial_or_extra_files(self):
        spec = next(row for row in runtime.catalog_specs() if row["case_id"] == "00_02_mmio_rw")
        with patch.object(runtime, "target_recipe", return_value={"a": "1"}):
            runtime.prepare_export(self.args, [spec], [])
            self.args.resume = True
            runtime.prepare_export(self.args, [spec], [])
            group = self.args.output / "runtime/00"
            group.mkdir(parents=True)
            (group / "00_02_mmio_rw.elf").write_bytes(b"partial")
            with self.assertRaisesRegex(ValueError, r"完整ELF\+BIN"):
                runtime.prepare_export(self.args, [spec], [])
            (group / "00_02_mmio_rw.bin").write_bytes(b"pair")
            (group / "unexpected.c").write_text("bad")
            with self.assertRaisesRegex(ValueError, "清单外文件"):
                runtime.prepare_export(self.args, [spec], [])

    def test_staging_reuses_only_byte_identical_pairs_without_overwriting(self):
        spec = dict(case_id="00_02_probe", degree=0)
        elf, binary = self.directory / "probe.elf", self.directory / "probe.bin"
        elf.write_bytes(b"verified-elf")
        binary.write_bytes(b"verified-bin")
        row = runtime.stage_runtime(self.args, spec, elf, binary)
        self.args.resume = True
        with patch.object(runtime.shutil, "copyfile") as copy:
            self.assertEqual(runtime.stage_runtime(self.args, spec, elf, binary), row)
            copy.assert_not_called()
        binary.write_bytes(b"different-bin")
        with self.assertRaisesRegex(ValueError, "拒绝覆盖不同"):
            runtime.stage_runtime(self.args, spec, elf, binary)
        self.assertEqual((self.args.output / "runtime" / row["bin"]).read_bytes(), b"verified-bin")

    def test_compiler_package_and_handoff_never_invoke_external_validator_or_cmake(self):
        g06 = [row for row in runtime.catalog_specs() if row["group"] == "06"]
        self.assertEqual(g06[0]["case_id"], "06_01_ckks_chain_n8192")
        self.assertTrue(runtime.is_compiler_package(g06[0]))
        for spec in g06[1:]:
            self.assertTrue(runtime.is_compiler_handoff(spec))
        for spec in (g06[0], g06[-1]):
            archive, entry = runtime.compiler_package_pin(spec)
            self.assertTrue(archive.is_file())
            self.assertEqual(entry["repository"], "hpu-compiler")
            events = []
            with patch.object(runtime, "ensure_compiler_package", side_effect=lambda *args: events.append("extract")), \
                    patch.object(runtime, "run", side_effect=lambda *args, **kwargs: events.append("external-run")), \
                    patch.object(runtime, "verify_case_program", side_effect=lambda *args: events.append("program")), \
                    patch.object(runtime, "import_package", side_effect=lambda *args, **kwargs: events.append(args[3]) or {}), \
                    patch.object(runtime.functional, "build_case", side_effect=lambda *args: events.append(args[-1])), \
                    patch.object(runtime.functional, "verify_embedded", side_effect=lambda *args: events.append("embedded")), \
                    patch.object(runtime, "stage_runtime", side_effect=lambda *args: events.append("stage")):
                runtime.build_functional(self.args, spec)
            self.assertEqual(events, ["extract", "program", entry["commit"], "minimal", "embedded", "stage"])


if __name__ == "__main__":
    unittest.main()
