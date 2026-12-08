import copy
from pathlib import Path
import subprocess
import tempfile
import unittest

import csv
import json
import shutil
import tarfile
from import_package import disassemble_v12_words, import_handoff_package, import_package, validate_dma, validate_host

ROOT = Path(__file__).resolve().parents[1]


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        # 范围校验单测：真指令字段与完整native包的对应另由producer validator把关。
        self.word = 0x00b5102b
        self.allocations = [{"allocation_id": "$compiler/scratch_arena", "line_offset": "10",
                             "line_count": "20", "read_only": "false", "kind": "scratch"}]
        self.dma = [{"instruction_index": "0", "dma_index": "0", "direction": "dstore",
                     "allocation_id": "$compiler/scratch_arena", "line_offset": "16", "line_count": "2",
                     "word_hex": hex(self.word), "operation_index": "0", "operation_id": "node_0",
                     "object_slot": "0", "type_or_release": "0", "flag": "0", "cp": "0"}]
        self.ops = [{"id": "node_0"}]

    def validate(self):
        return validate_dma([self.word], self.dma, self.allocations, self.ops, 40)

    def test_arena_subspan_is_allowed(self):
        writable, first = self.validate()
        self.assertEqual(writable, {16, 17})
        self.assertEqual(first, {16: "dstore", 17: "dstore"})

    def test_arena_overflow_is_rejected(self):
        self.dma[0]["line_offset"] = "29"
        with self.assertRaisesRegex(ValueError, "outside"):
            self.validate()

    def test_readonly_store_is_rejected(self):
        self.allocations[0]["read_only"] = "true"
        with self.assertRaisesRegex(ValueError, "readonly"):
            self.validate()

    def test_zero_length_is_rejected(self):
        self.dma[0]["line_count"] = "0"
        with self.assertRaisesRegex(ValueError, "outside"):
            self.validate()

    def test_instruction_register_mismatch_is_rejected(self):
        self.word = 0x5a80012b
        self.dma[0]["word_hex"] = hex(self.word)
        with self.assertRaisesRegex(ValueError, "register"):
            self.validate()

    def test_missing_dma_is_rejected(self):
        self.dma = []
        with self.assertRaisesRegex(ValueError, "order"):
            self.validate()

    def test_high_object_id_uses_all_six_bits(self):
        self.word |= 63 << 26
        self.dma[0].update(word_hex=hex(self.word), object_slot="63")
        self.validate()
        self.dma[0]["object_slot"] = "7"
        with self.assertRaisesRegex(ValueError, "v1.2"):
            self.validate()

    def test_cp_manifest_and_twiddle_policy_must_match_word(self):
        self.dma[0]["cp"] = "1"
        with self.assertRaisesRegex(ValueError, "v1.2"):
            self.validate()
        self.word |= 1 << 13
        self.dma[0]["word_hex"] = hex(self.word)
        with self.assertRaisesRegex(ValueError, "cache policy"):
            self.validate()

    def test_host_diagnostic_export_is_rejected(self):
        report = {key: True for key in ("oracle_verified", "golden_matches_oracle", "model_verified",
                  "raw_physical_words_equal", "host_instruction_model_verified", "optimization_equivalence_verified")}
        report.update({key: False for key in ("instruction_execution_verified", "rtl_verified", "hardware_verified")})
        report.update(overall_status="pass", host_instruction_model={
            "status": "pass", "required": True, "verified": True,
            "ntt_contract": "raw_bit_reversed_coefficients", "hardware_contract_verified": False})
        validate_host(report, require_optimization_equivalence=True)
        natural = copy.deepcopy(report)
        natural["host_instruction_model"]["ntt_contract"] = "natural_coefficient_boundaries"
        with self.assertRaisesRegex(ValueError, "raw-stage bit-reversed"):
            validate_host(natural, require_optimization_equivalence=False)
        broken = copy.deepcopy(report)
        broken["host_instruction_model"]["required"] = False
        with self.assertRaisesRegex(ValueError, "strict"):
            validate_host(broken, require_optimization_equivalence=False)
        report["host_instruction_model"]["hardware_contract_verified"] = True
        with self.assertRaisesRegex(ValueError, "hardware"):
            validate_host(report, require_optimization_equivalence=True)


    def test_compiler_package_host_report_keeps_strict_oracle_and_instruction_gates(self):
        report = {key: True for key in ("oracle_verified", "golden_matches_oracle", "model_verified",
                  "raw_physical_words_equal", "host_instruction_model_verified")}
        report.update({key: False for key in ("instruction_execution_verified", "rtl_verified", "hardware_verified")})
        report.update(overall_status="pass", host_instruction_model={
            "status": "pass", "required": True, "verified": True,
            "ntt_contract": "raw_bit_reversed_coefficients", "hardware_contract_verified": False})
        with self.assertRaisesRegex(ValueError, "equivalence"):
            validate_host(report, require_optimization_equivalence=True)
        validate_host(report, require_optimization_equivalence=False)
        broken = copy.deepcopy(report)
        broken["host_instruction_model_verified"] = False
        with self.assertRaisesRegex(ValueError, "oracle/model"):
            validate_host(broken, require_optimization_equivalence=False)
        claimed_hw = copy.deepcopy(report)
        claimed_hw["rtl_verified"] = True
        with self.assertRaisesRegex(ValueError, "hardware"):
            validate_host(claimed_hw, require_optimization_equivalence=False)


class RuntimeTests(unittest.TestCase):
    def test_memory_and_mmio_runtime(self):
        parent = ROOT / "build/host-tests"
        parent.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="runtime-", dir=parent))
        binary = directory / "runtime-test"
        try:
            for error_log in (False, True):
                with self.subTest(error_log=error_log):
                    subprocess.run(["gcc", "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror",
                                    "-DWORKLOAD_HOST_TEST", "-DWAIT_CYCLES=512",
                                    *(["-DWORKLOAD_HOST_ERROR_LOG"] if error_log else []),
                                    "-I" + str(ROOT / "test/host/include"), "-I" + str(ROOT / "include"),
                                    str(ROOT / "test/host/runtime_test.c"),
                                    *(str(ROOT / "runtime/native" / name) for name in ("image.c", "wait.c", "check.c")),
                                    "-o", str(binary)], check=True)
                    result = subprocess.run([binary], check=True, text=True, stdout=subprocess.PIPE)
                    if error_log:
                        self.assertIn("[FRONTEND][FAIL] host-runtime-test source=src/host-case.c source-line=321 phase=5", result.stdout)
                        self.assertIn("status=0x5 irq=0x1 fault=0x1", result.stdout)
                    else:
                        self.assertEqual(result.stdout, "")
        finally:
            # 只删除本测试明确创建且已运行结束的一个文件，不递归删除目录。
            if binary.exists():
                binary.unlink()
            directory.rmdir()



    def test_import_handoff_package_handles_alias_outputs_and_rejects_tampering(self):
        with (ROOT / "cases.tsv").open(encoding="utf-8", newline="") as stream:
            spec = next(row for row in csv.DictReader(stream, delimiter="\t")
                        if row["case_id"] == "06_07_bgv_modswitch_top_n128")
        entry = json.loads((ROOT / "compiler_packages.json").read_text(encoding="utf-8"))["packages"][spec["case_id"]]
        archive = ROOT / entry["archive"]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pkg_dir = tmp_path / "pkg"
            with tarfile.open(archive, "r:gz") as bundle:
                for member in bundle.getmembers():
                    parts = Path(member.name).parts
                    if len(parts) >= 2 and (parts[1] == entry["case_dir"] or
                                            (len(parts) == 2 and parts[1] in ("provenance.json", "target.json", "results.json"))):
                        target = pkg_dir / Path(*parts[1:])
                        if member.isdir():
                            target.mkdir(parents=True, exist_ok=True)
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            with bundle.extractfile(member) as src, target.open("wb") as dst:
                                shutil.copyfileobj(src, dst)
            import_spec = {**spec, "inline_asm_baseline": entry["inline_asm_baseline"],
                           "case_dir": entry["case_dir"], "compiler_patch_sha256": entry["compiler_patch_sha256"]}
            dest = tmp_path / "delivery"
            meta = import_handoff_package(pkg_dir, dest, import_spec, entry["commit"], verify_existing=False)
            self.assertEqual(meta["OUTPUT_COUNT"], 20)
            self.assertEqual(meta["physical_output_buffers"], 14)
            self.assertEqual(meta["GOLDEN_WORDS"], 2560)
            self.assertEqual(meta["exports"], ["result", "original", "alias"])
            self.assertIs(meta["hardware_verified"], False)
            self.assertEqual(meta["status"], "BUILD_READY_NOT_IT_PASS")
            # Idempotent re-verification succeeds without modifying files
            import_handoff_package(pkg_dir, dest, import_spec, entry["commit"], verify_existing=True)
            # Tampering readonly readback line must fail
            rb_path = pkg_dir / entry["case_dir"] / "compiled/readback.bin"
            rb = bytearray(rb_path.read_bytes())
            rb[0] ^= 0xFF
            rb_path.write_bytes(rb)
            with self.assertRaisesRegex(ValueError, "readonly line"):
                import_handoff_package(pkg_dir, tmp_path / "delivery_bad", import_spec, entry["commit"])


    def test_import_v1_compiler_package_without_external_validator(self):
        with (ROOT / "cases.tsv").open(encoding="utf-8", newline="") as stream:
            spec = next(row for row in csv.DictReader(stream, delimiter="\t")
                        if row["case_id"] == "06_01_ckks_chain_n8192")
        entry = json.loads((ROOT / "compiler_packages.json").read_text(encoding="utf-8"))["packages"][spec["case_id"]]
        archive = ROOT / entry["archive"]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pkg_dir = tmp_path / "pkg"
            with tarfile.open(archive, "r:gz") as bundle:
                for member in bundle.getmembers():
                    parts = Path(member.name).parts
                    if len(parts) >= 2:
                        target = pkg_dir / Path(*parts[1:])
                        if member.isdir():
                            target.mkdir(parents=True, exist_ok=True)
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            with bundle.extractfile(member) as src, target.open("wb") as dst:
                                shutil.copyfileobj(src, dst)
            import_spec = {**spec, "inline_asm_baseline": entry["inline_asm_baseline"]}
            dest = tmp_path / "delivery"
            meta = import_package(pkg_dir, dest, import_spec, entry["commit"], verify_existing=False)
            self.assertEqual(meta["OUTPUT_COUNT"], 6)
            self.assertEqual(meta["GOLDEN_WORDS"], 6 * 8192)
            self.assertIs(meta["hardware_verified"], False)
            import_package(pkg_dir, dest, import_spec, entry["commit"], verify_existing=True)

if __name__ == "__main__":
    unittest.main()
