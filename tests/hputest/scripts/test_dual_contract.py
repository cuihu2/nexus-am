"""用合成RV64 ELF及工具输出验证双核静态合同；不构建AM或运行硬件。"""

from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

import dual_contract as contract


CROSS = "synthetic-rv64-"


def symbol_table(*, missing=(), hart_type="TLS", hart_index="3", hart_offset=0x120,
                 tls_files=8, tls_memory=0x2000, layout=None):
    names = ("hpu_dual_boot", "hpu_dual_finish", "hpu_dual_records",
             "hpu_dual_issue_barrier", "hpu_dual_program_done")
    lines = [f"{i}: 0000000080000100 32 {'OBJECT' if name.endswith('records') else 'FUNC'} GLOBAL DEFAULT 1 {name}"
             for i, name in enumerate(names, 1) if name not in missing]
    if "hpu_dual_hart" not in missing:
        lines.append(f"9: {hart_offset:016x} 4 {hart_type} GLOBAL DEFAULT {hart_index} hpu_dual_hart")
    bounds = dict(_tdata_begin=0x80000180, _tdata_end=0x80000180 + tls_files,
                  _tbss_end=0x80000180 + tls_memory, _tls_size=tls_memory,
                  _bss_start=0x80000100, _bss_end=0x80000180,
                  _dual_tls_begin=0x80010000, _dual_tls_hart1=0x80110000,
                  _dual_tls_end=0x80210000, _dual_tls_stride=0x100000,
                  _dual_stack_begin=0x80210000, _dual_stack_hart0_top=0x80250000,
                  _dual_stack_hart1_bottom=0x80250000, _dual_stack_hart1_top=0x80290000,
                  _dual_stack_end=0x80290000, _dual_stack_stride=0x40000,
                  _dual_bss_ready=0x800000E0)
    bounds.update(layout or {})
    for index, (name, value) in enumerate(bounds.items(), 10):
        if name not in missing:
            kind, section = ("OBJECT", "2") if name == "_dual_bss_ready" else ("NOTYPE", "ABS")
            lines.append(f"{index}: {value:016x} 0 {kind} GLOBAL DEFAULT {section} {name}")
    return "\n".join(lines) + "\n"


def disassembly(*, boot=True, finish=True):
    text = "0000000080000000 <_trm_init>:\n"
    if boot:
        text += "80000008: 000000ef jal ra,80000100 <hpu_dual_boot>\n"
    if finish:
        text += "80000010: 000000ef jal ra,80000120 <hpu_dual_finish>\n"
    return text


def elf_bytes(*, tls=((8, 0x2000, 16),), load_address=0x80000000,
              load_memory=0x290000, machine=243, elf_class=2, byte_order=1, entry_size=56):
    """构造ELF64头、PT_LOAD和可选择的PT_TLS；模板数据保持很小。"""
    header = bytearray(64)
    header[:7] = b"\x7fELF" + bytes((elf_class, byte_order, 1))
    struct.pack_into("<HHIQQQIHHHHHH", header, 16,
                     2, machine, 1, load_address, 64, 0, 0, 64, entry_size, 1 + len(tls), 0, 0, 0)
    table = struct.pack("<IIQQQQQQ", 1, 5, 0, load_address, load_address, 0x200, load_memory, 0x1000)
    for filesz, memsz, alignment in tls:
        table += struct.pack("<IIQQQQQQ", 7, 4, 0x180, 0x80000180, 0x80000180, filesz, memsz, alignment)
    image = bytes(header) + table
    return image + bytes(max(0, 0x200 - len(image)))


class DualMemoryContractTests(unittest.TestCase):
    def test_architecture_and_package_names_keep_old_single_target_explicit(self):
        self.assertEqual(contract.DUAL_ARCH, "riscv64-xs-hpu-dual")
        self.assertTrue(contract.is_dual(contract.DUAL_ARCH))
        self.assertFalse(contract.is_dual(contract.SINGLE_ARCH))
        self.assertEqual(contract.package_name(contract.DUAL_ARCH), "hpu-dual.zip")
        self.assertEqual(contract.package_name(contract.SINGLE_ARCH), "hpu.zip")

    def test_exact_stride_and_ram_contract_allow_both_current_ddr_bases(self):
        self.assertEqual(contract.DDR_STRIDE, 64 * 1024 * 1024)
        self.assertEqual(contract.RAM_BYTES, 512 * 1024 * 1024)
        for base in (0x87000000, 0x90000000):
            for size in (1, contract.DDR_STRIDE):
                with self.subTest(base=base, size=size):
                    self.assertIsNone(contract.verify_memory(base, size))

    def test_zero_negative_oversized_and_unsupported_ddr_bases_are_rejected(self):
        for base, size in ((0x87000000, 0), (0x90000000, -1),
                           (0x87000000, contract.DDR_STRIDE + 1),
                           (0x90000000, contract.DDR_STRIDE + 1),
                           (0x80000000, 1), (0xC0000000, 1)):
            with self.subTest(base=base, size=size), self.assertRaisesRegex(ValueError, "64MiB|512MiB"):
                contract.verify_memory(base, size)

    def test_shared_ram_limit_is_checked_independently_of_window_stride(self):
        # 缩小mock容量使第二核窗口恰好越过末端，证明没有遗漏RAM末端判据。
        with mock.patch.object(contract, "RAM_BYTES", 0x14000000):
            with self.assertRaisesRegex(ValueError, "shared 512MiB"):
                contract.verify_memory(0x90000000, 1)


class DualElfContractTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="hpu-dual-contract-unit-")
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "synthetic.elf"

    def verify(self, *, image=None, symbols=None, code=None, performance=False):
        self.path.write_bytes(elf_bytes() if image is None else image)
        with mock.patch.object(contract.subprocess, "check_output", side_effect=[
                symbol_table() if symbols is None else symbols,
                disassembly() if code is None else code]) as tool:
            result = contract.verify_elf(self.path, CROSS, performance=performance)
        return result, tool

    def test_complete_dual_elf_returns_hart_tls_offset_and_two_hart_memory_metadata(self):
        result, tool = self.verify(performance=True)
        self.assertEqual(result, dict(target_arch=contract.DUAL_ARCH, hart_count=2,
            minimum_ram_bytes=512 * 1024 * 1024, ddr_stride_bytes=64 * 1024 * 1024,
            hart_tls_offset=0x120, dual_runtime_verified=True))
        self.assertEqual(tool.call_args_list, [
            mock.call([CROSS + "readelf", "-sW", self.path], text=True),
            mock.call([CROSS + "objdump", "-d", "--disassemble=_trm_init", self.path], text=True)])

    def test_tls_larger_than_old_32k_cap_is_accepted_and_offset_is_not_assumed_zero(self):
        result, _ = self.verify(image=elf_bytes(tls=((8, 0x20000, 64),)),
                                symbols=symbol_table(hart_offset=0x10010, tls_memory=0x20000))
        self.assertEqual(result["hart_tls_offset"], 0x10010)

    def test_actual_eight_byte_tls_alignment_is_accepted(self):
        result, _ = self.verify(image=elf_bytes(tls=((8, 12, 8),)),
                                symbols=symbol_table(hart_offset=8, tls_memory=12))
        self.assertEqual(result["hart_tls_offset"], 8)

    def test_tls_alignment_must_be_power_of_two_and_match_template_and_arenas(self):
        with self.assertRaisesRegex(ValueError, "TLS template"):
            self.verify(image=elf_bytes(tls=((8, 0x2000, 12),)))
        for changed in ({"_tdata_begin": 0x80000184, "_tdata_end": 0x8000018c,
                         "_tbss_end": 0x80002184},
                        {"_dual_tls_begin": 0x80010004, "_dual_tls_hart1": 0x80110004,
                         "_dual_tls_end": 0x80210004}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "template/arena alignment"):
                self.verify(image=elf_bytes(tls=((8, 0x2000, 8),)), symbols=symbol_table(layout=changed))

    def test_tls_template_cannot_exceed_the_per_hart_one_mib_stride(self):
        with self.assertRaisesRegex(ValueError, "TLS ranges"):
            self.verify(image=elf_bytes(tls=((8, 0x100010, 16),)),
                        symbols=symbol_table(tls_memory=0x100010))

    def test_two_hart_tls_and_stack_offsets_must_match_the_declared_strides(self):
        for changed in ({"_dual_tls_hart1": 0x80110040},
                        {"_dual_stack_hart1_bottom": 0x80250040}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "TLS ranges|TLS/stack regions"):
                self.verify(symbols=symbol_table(layout=changed))

    def test_stack_arena_cannot_overlap_the_reserved_tls_arena(self):
        # 只移动完整栈区，保持每核栈stride合法，单独触发TLS/stack重叠判据。
        overlap = dict(_dual_stack_begin=0x80200000, _dual_stack_hart0_top=0x80240000,
                       _dual_stack_hart1_bottom=0x80240000, _dual_stack_hart1_top=0x80280000,
                       _dual_stack_end=0x80280000)
        with self.assertRaisesRegex(ValueError, "TLS/stack regions overlap"):
            self.verify(symbols=symbol_table(layout=overlap))

    def test_bad_machine_endianness_class_or_magic_never_calls_external_tools(self):
        images = (elf_bytes(machine=62), elf_bytes(elf_class=1), elf_bytes(byte_order=2),
                  b"BAD!" + elf_bytes()[4:])
        for image in images:
            with self.subTest(header=image[:20]), mock.patch.object(contract.subprocess, "check_output") as tool:
                self.path.write_bytes(image)
                with self.assertRaisesRegex(ValueError, "little-endian RV64"):
                    contract.verify_elf(self.path, CROSS)
                tool.assert_not_called()

    def test_wrong_program_header_size_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "program table"):
            self.verify(image=elf_bytes(entry_size=48))

    def test_missing_duplicate_uninitialized_or_under_aligned_tls_is_rejected(self):
        bad_templates = ((), ((32, 64, 16), (32, 64, 16)), ((0, 64, 16),),
                         ((32, 0, 16),), ((65, 64, 16),), ((32, 64, 4),))
        for tls in bad_templates:
            with self.subTest(tls=tls), self.assertRaisesRegex(ValueError, "TLS template"):
                self.verify(image=elf_bytes(tls=tls))

    def test_load_ending_at_ddr_boundary_is_allowed_but_one_byte_overlap_fails(self):
        self.verify(image=elf_bytes(load_address=0x86FFC000, load_memory=0x4000))
        with self.assertRaisesRegex(ValueError, "overlap hart0 DDR"):
            self.verify(image=elf_bytes(load_address=0x86FFC000, load_memory=0x4001))

    def test_each_required_boot_finish_shared_record_or_perf_symbol_must_exist(self):
        for name in ("hpu_dual_boot", "hpu_dual_finish", "hpu_dual_records",
                     "hpu_dual_issue_barrier", "hpu_dual_program_done"):
            with self.subTest(symbol=name), self.assertRaisesRegex(ValueError, "missing dual target symbol: " + name):
                self.verify(symbols=symbol_table(missing=(name,)), performance=True)

    def test_non_performance_elf_does_not_require_perf_barrier_symbols(self):
        self.verify(symbols=symbol_table(missing=("hpu_dual_issue_barrier", "hpu_dual_program_done")))

    def test_required_symbols_must_have_defined_section_and_correct_function_or_object_type(self):
        for name in ("hpu_dual_boot", "hpu_dual_finish", "hpu_dual_records",
                     "hpu_dual_issue_barrier", "hpu_dual_program_done"):
            kind = "OBJECT" if name == "hpu_dual_records" else "FUNC"
            wrong_kind = "FUNC" if kind == "OBJECT" else "OBJECT"
            original = f"{kind} GLOBAL DEFAULT 1 {name}"
            for replacement in (f"{kind} GLOBAL DEFAULT UND {name}",
                                f"{wrong_kind} GLOBAL DEFAULT 1 {name}",
                                f"NOTYPE GLOBAL DEFAULT UND {name}"):
                with self.subTest(symbol=name, replacement=replacement), self.assertRaisesRegex(
                        ValueError, "missing dual target symbol: " + name):
                    self.verify(symbols=symbol_table().replace(original, replacement), performance=True)

    def test_hart_symbol_must_be_present_defined_and_true_tls_not_plain_object(self):
        for symbols in (symbol_table(missing=("hpu_dual_hart",)), symbol_table(hart_type="OBJECT"),
                        symbol_table(hart_index="UND"), symbol_table().replace("hpu_dual_hart", "not_hpu_dual_hart")):
            with self.subTest(symbols=symbols), self.assertRaisesRegex(ValueError, "true TLS object"):
                self.verify(symbols=symbols)

    def test_runtime_must_call_both_dual_boot_and_leader_finish(self):
        for code in (disassembly(boot=False), disassembly(finish=False), disassembly(boot=False, finish=False)):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, "bypasses per-hart boot or leader"):
                self.verify(code=code)

    def test_shared_halt_delegate_must_call_the_actual_leader_finish(self):
        self.path.write_bytes(elf_bytes())
        trm = disassembly(finish=False) + "80000010: 000000ef jal ra,80000140 <_halt>\n"
        halt = "80000140 <_halt>:\n80000144: 000000ef jal ra,80000120 <hpu_dual_finish>\n"
        with mock.patch.object(contract.subprocess, "check_output", side_effect=[symbol_table(), trm, halt]) as tool:
            self.assertTrue(contract.verify_elf(self.path, CROSS)["dual_runtime_verified"])
            self.assertEqual(tool.call_args, mock.call([CROSS + "objdump", "-d", "--disassemble=_halt", self.path], text=True))
        with mock.patch.object(contract.subprocess, "check_output", side_effect=[symbol_table(), trm, "80000140 <_halt>:\n80000144: 00008067 ret\n"]):
            with self.assertRaisesRegex(ValueError, "bypasses per-hart boot or leader"):
                contract.verify_elf(self.path, CROSS)


if __name__ == "__main__":
    unittest.main()
