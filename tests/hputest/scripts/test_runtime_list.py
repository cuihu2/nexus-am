"""--list与实际构建共用筛选，且不触发构建或创建输出目录。"""
import contextlib
import csv
import importlib.util
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("runtime_list_probe", Path(__file__).with_name("build-runtime.py"))
runtime = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runtime)


class RuntimeListTests(unittest.TestCase):
    def test_list_does_not_create_output_or_run_build(self):
        with tempfile.TemporaryDirectory(prefix="hpu-runtime-list-") as temporary:
            output = Path(temporary) / "never-created"
            command = ["build-runtime.py", "--am-home", str(runtime.ROOT.parents[1]),
                       "--output", str(output), "--group", "06", "--scheme", "ckks", "--list"]
            stream = io.StringIO()
            with patch.object(runtime.sys, "argv", command), contextlib.redirect_stdout(stream), \
                    patch.object(runtime, "load_module", side_effect=AssertionError("lowlevel must not be prepared")), \
                    patch.object(runtime, "run", side_effect=AssertionError("no build command")):
                runtime.main()
            self.assertFalse(output.exists())
            rows = list(csv.DictReader(io.StringIO(stream.getvalue()), delimiter="\t"))
            expected = [row for row in runtime.catalog_specs() if row["group"] == "06" and row["scheme"] == "ckks"]
            self.assertEqual([r["case_id"] for r in rows], [r["case_id"] for r in expected])
            self.assertTrue(all(row["purpose"] and row["N"] for row in rows))

    def test_list_and_build_use_the_same_filter(self):
        args = SimpleNamespace(group="06", case=None, degree=128, level=None, scheme="bgv", list=True)
        listed = runtime.filtered_specs(args)
        args.list = False
        self.assertEqual(listed, runtime.filtered_specs(args))
        self.assertEqual(len(listed[1]), 1)
        self.assertEqual(listed[1][0]["case_id"], "06_07_bgv_modswitch_top_n128")

    def test_application_degree_filters_keep_n128_n1024_and_n8192(self):
        for degree in (128, 1024, 8192):
            args = SimpleNamespace(group="06", case=None, degree=degree, level=None, scheme=None, list=True)
            with self.subTest(degree=degree):
                _, rows = runtime.filtered_specs(args)
                self.assertTrue(rows)
                self.assertTrue(all(row["degree"] == degree for row in rows))


if __name__ == "__main__":
    unittest.main()
