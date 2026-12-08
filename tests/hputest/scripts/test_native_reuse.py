"""组件复用仅接受同合同的 06 组 hpu-compiler 用例，低层必须重编。"""
import contextlib
import copy
import csv
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location("native_reuse_probe", Path(__file__).with_name("build-runtime.py"))
runtime = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runtime)


class NativeReuseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="hpu-native-reuse-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "completed"
        self.source.mkdir()
        self.args = SimpleNamespace(
            am_home=runtime.ROOT.parents[1], output=self.root / "fresh", arch="riscv64-xs",
            cross="riscv64-linux-gnu-", wait_cycles=25000000, log_level=1,
            reuse_native_from=self.source, resume=False,
        )
        self.spec = next(row for row in runtime.catalog_specs() if row["case_id"] == "06_07_bgv_modswitch_top_n128")
        self.main_key = "tests/hputest/" + self.spec["source"]
        self.recipe = {self.main_key: "main unchanged", str(Path(self.main_key).with_suffix(".asm")): "asm unchanged"}
        with patch.object(runtime, "target_recipe", return_value=self.recipe):
            request = runtime.build_request(self.args, [], [self.spec])
        request["source_recipe"]["tests/hputest/runtime/it_progress.c"] = "old lowlevel source"
        (self.source / "RUNTIME_BUILD_REQUEST.json").write_text(json.dumps(request))
        (self.source / "hpu.zip").write_bytes(b"completed bundle fixture")
        identity = self.spec["case_id"]
        self.row = dict(group="06", case_id=identity, producer="runtime", elf=f"06/{identity}.elf",
                        bin=f"06/{identity}.bin", degree=str(self.spec["degree"]), level=str(self.spec["level"]),
                        qualifier=self.spec["qualifier"])
        with (self.source / "runtime-cases.tsv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=runtime.FIELDS, delimiter="\t")
            writer.writeheader()
            writer.writerow(self.row)

    def plan(self):
        recipe = {key: value for key, value in self.recipe.items() if "it_progress" not in key}
        with patch.object(runtime, "target_recipe", return_value=recipe):
            return runtime.prepare_native_reuse(self.args, [self.spec])

    def test_unchanged_native_accepts_lowlevel_only_delta_without_editing_receipt(self):
        path = self.source / "RUNTIME_BUILD_REQUEST.json"
        original = path.read_bytes()
        self.assertEqual(self.plan()["source"], self.source)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(self.args.output.exists())

    def test_parameter_package_source_and_case_changes_are_rejected(self):
        path = self.source / "RUNTIME_BUILD_REQUEST.json"
        original = json.loads(path.read_text())
        for field, value in (("wait_cycles", 17), ("log_level", 0)):
            changed = copy.deepcopy(original)
            changed[field] = value
            path.write_text(json.dumps(changed))
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "构建参数不同"):
                self.plan()
        changed = copy.deepcopy(original)
        changed["compiler_packages"][self.spec["case_id"]]["archive_digest"] = "0" * 64
        path.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "编译器包或构建参数不同"):
            self.plan()
        changed = copy.deepcopy(original)
        changed["source_recipe"][self.main_key] = "modified native"
        path.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "native组件源码不同"):
            self.plan()
        changed = copy.deepcopy(original)
        changed["cases"][0]["level"] = 2
        path.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "用例参数不同"):
            self.plan()

    def test_lowlevel_reuse_and_incomplete_bundle_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "不能复用低层"):
            runtime.prepare_native_reuse(self.args, [])
        (self.source / "hpu.zip").unlink()
        with self.assertRaisesRegex(ValueError, "缺失或为空"):
            self.plan()

    def test_reuse_asm_mismatch_stops_before_import(self):
        identity = self.spec["case_id"]
        for relative in (f"packages/functional/{identity}/provenance.json",
                         f"packages/functional/{identity}/bgv-mod-switch-top/compiled/manifest.json"):
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}")
        with patch.object(runtime, "verify_case_program", side_effect=ValueError("program asm differs")), \
                patch.object(runtime, "import_package") as importer, \
                patch.object(runtime, "stage_runtime") as stage:
            with self.assertRaisesRegex(ValueError, "program asm differs"):
                runtime.reuse_native_case(self.args, self.spec, {"source": self.source})
            importer.assert_not_called()
            stage.assert_not_called()

    def test_main_rebuilds_lowlevel_and_never_invokes_build_functional_in_reuse_mode(self):
        def result(spec):
            name = spec["case_id"]
            return dict(group=spec["group"], case_id=name, producer="runtime", elf=f"{name[:2]}/{name}.elf",
                        bin=f"{name[:2]}/{name}.bin", degree=spec["degree"], level=spec["level"],
                        qualifier=spec["qualifier"])
        command = ["build-runtime.py", "--am-home", str(self.args.am_home),
                   "--output", str(self.args.output), "--reuse-native-from", str(self.source)]
        low = Mock(side_effect=lambda args, specs: [result(row) for row in specs])
        reused = Mock(side_effect=lambda args, spec, plan: result(spec))
        with patch.object(runtime.sys, "argv", command), contextlib.redirect_stdout(io.StringIO()), \
                patch.object(runtime, "prepare_native_reuse", return_value={"source": self.source}), \
                patch.object(runtime, "prepare_export"), patch.object(runtime, "build_lowlevel", low), \
                patch.object(runtime, "reuse_native_case", reused), \
                patch.object(runtime, "build_functional") as functional, \
                patch.object(runtime, "run") as run:
            runtime.main()
        rows = runtime.catalog_specs()
        self.assertEqual(len(low.call_args.args[1]), sum(row["kind"] == "lowlevel" for row in rows))
        self.assertEqual(reused.call_count, sum(row["kind"] == "native" for row in rows))
        functional.assert_not_called()
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
