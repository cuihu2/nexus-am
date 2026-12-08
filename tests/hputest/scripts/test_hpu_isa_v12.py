"""自包含 hpu-objects64-v1.2 编码/反汇编、K=8 twiddle 打包及交接同步单测。"""
from pathlib import Path
import unittest

from hpu_isa_v12 import (
    assemble_line,
    disassemble_v12_word,
    expand_stage_twiddles,
    pack_stage_twiddles,
)
from hpu_ntt_layout import expected_twiddles
from sync_compiler_handoff import sync_handoff

ROOT = Path(__file__).resolve().parents[1]


class HpuIsaV12Tests(unittest.TestCase):
    def test_roundtrip_all_instruction_formats(self):
        samples = [
            "dload x10, x11, p0, 1, 0, 32",
            "dload x10, x11, p63, 0, 1, 1",
            "dstore x10, x11, p62, 1, 1",
            "dstore x10, x11, p8, 0, 0",
            "padd p63, p31, p32",
            "psub p62, p63, p32",
            "pmul p8, p31, p32",
            "pmul p8, p31, p32, 1",
            "pmul p2, p0, 192",
            "pmac p2, p0, 255",
            "pntt p8, p2, 12, 0, 0",
            "pintt p12, p2, 3, 1, 1",
            "pmodld 6",
            "pfree p63",
            "psync",
        ]
        for line in samples:
            with self.subTest(line=line):
                word, norm = assemble_line(line)
                self.assertEqual(norm, line)
                self.assertEqual(disassemble_v12_word(word), line)

    def test_roundtrip_all_checked_in_hpu_compiler_programs(self):
        asm_files = sorted((ROOT / "src/06_applications").glob("06_*.asm"))
        self.assertGreaterEqual(len(asm_files), 7)
        for path in asm_files:
            with self.subTest(asm=path.name):
                lines = path.read_text(encoding="utf-8").splitlines()
                self.assertTrue(lines)
                for line in lines:
                    word, norm = assemble_line(line)
                    self.assertEqual(norm, line)
                    self.assertEqual(disassemble_v12_word(word), line)

    def test_invalid_v12_encodings_are_rejected(self):
        for bad in (
            "padd p0, p1, 7",
            "pmul p0, p0, p0, 1",
            "dload x10, x11, p0, 1, 0, 1",
            "dstore x10, x11, p0, 0, 0, 1",
            "pfree p64",
            "psync p0",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                assemble_line(bad)
        with self.assertRaises(ValueError):
            disassemble_v12_word(0x7000015B)  # non-zero reserved bit on psync
        with self.assertRaises(ValueError):
            disassemble_v12_word(0x00B510AB)  # DSTORE non-zero mask

    def test_k8_stage_twiddle_pack_and_expand_roundtrip(self):
        q, n = 50061313, 4096
        psi = next(pow(c, (q - 1) // (2 * n), q) for c in range(2, q)
                   if pow(pow(c, (q - 1) // (2 * n), q), n, q) == q - 1)
        tables = expected_twiddles(n, q, psi)
        for direction in ("ntt", "intt"):
            for stage in (0, 1, 11):
                full = tables[direction][stage]
                packed = pack_stage_twiddles(full, q, n)
                self.assertEqual(len(packed), 128)
                self.assertEqual(expand_stage_twiddles(packed, q, n), full)

    def test_sync_compiler_handoff_dry_run_matches_existing_cases(self):
        actions = sync_handoff("external/hpu-compiler/hpu-st-case-handoff-cf2c66ab070f.tar.gz", dry_run=True)
        self.assertEqual(len(actions), 6)
        self.assertTrue(all(verb == "update" for verb, _, _ in actions))


if __name__ == "__main__":
    unittest.main()
