#!/usr/bin/env python3
"""使用自包含 64-object v1.2 编码器与 K=8 NTT 模型准备 00～02 组低层数据，无 inline-asm 依赖。"""
import argparse
import ctypes
import json
import os
from pathlib import Path
import shlex
import struct
import subprocess

from hpu_isa_v12 import (
    assemble_line,
    assemble_source,
    expand_stage_twiddles,
    format_word_hex,
    pack_stage_twiddles,
)
from hpu_ntt_layout import expected_twiddles, stage_reference

ROOT = Path(__file__).resolve().parents[1]
SPEC_ID = "hpu-objects64-v1.2-builtin"
K_N = 4096
K_Q = 50061313


def run(arguments):
    subprocess.run([str(value) for value in arguments], check=True)


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_words(path, words):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(struct.pack(f"<{len(words)}I", *words))


def read_words(path):
    data = path.read_bytes()
    return struct.unpack(f"<{len(data) // 4}I", data)


def deterministic_input(profile, second):
    edge_a = (0, 1, K_Q - 1, K_Q - 2, 0, 1, K_Q - 1, K_Q - 2)
    edge_b = (0, 1, 1, K_Q - 1, K_Q - 1, K_Q - 2, K_Q - 1, K_Q - 2)
    state = 0x48505542 if second else 0x48505541
    values = []
    for index in range(K_N):
        state = (state * 1664525 + 1013904223) & 0xFFFFFFFF
        values.append((edge_b if second else edge_a)[index % 8] if profile else state % K_Q)
    return values


def primitive_psi_for_omega():
    """找到 4096 阶本原根 omega（与原 lowlevel 夹具一致）及其对应 2N 阶根 psi。"""
    omega = None
    for candidate in range(2, K_Q):
        w = pow(candidate, (K_Q - 1) // K_N, K_Q)
        if pow(w, K_N, K_Q) == 1 and pow(w, K_N // 2, K_Q) == K_Q - 1:
            omega = w
            break
    if omega is None:
        raise RuntimeError("找不到4096阶本原根")
    # 找满足 psi^2 == omega (mod K_Q) 的 2N 阶本原根（expected_twiddles 仅依赖 omega = psi^2 mod q）
    psi = None
    for candidate in range(2, K_Q):
        p = pow(candidate, (K_Q - 1) // (2 * K_N), K_Q)
        if (p * p) % K_Q == omega:
            psi = p
            break
    if psi is None:
        raise RuntimeError("找不到8192阶本原根")
    return omega, psi


def render_mm_header():
    return (
        "#ifndef HPU_PROGRAM_MM_H\n"
        "#define HPU_PROGRAM_MM_H\n\n"
        "#include <stddef.h>\n"
        "#include <stdint.h>\n\n"
        "#ifndef HPU_DMA_SPAN_T_DEFINED\n"
        "#define HPU_DMA_SPAN_T_DEFINED\n"
        "typedef struct hpu_dma_span {\n"
        "    uint32_t line_offset;\n"
        "    uint32_t line_count;\n"
        "} hpu_dma_span_t;\n"
        "#endif\n\n"
        "#ifdef __cplusplus\n"
        'extern "C" {\n'
        "#endif\n\n"
        "enum { HPU_PROGRAM_MM_DMA_COUNT = 4 };\n"
        "int hpu_program_mm(const hpu_dma_span_t *spans, size_t span_count);\n\n"
        "#ifdef __cplusplus\n"
        "}\n"
        "#endif\n\n"
        "#endif\n"
    )


def render_mm_source(program):
    lines = [
        "/* Generated file: fixed HPU instruction words plus per-DMA relocation. */",
        '#include "mm.h"',
        "",
        "#define HPU_MEM_LINE_COUNT UINT64_C(256)",
        "enum { HPU_SMALL_BANK_LINE_COUNT = 32 };",
        "",
        "int hpu_program_mm(const hpu_dma_span_t *spans, size_t span_count) {",
        "    if (span_count != HPU_PROGRAM_MM_DMA_COUNT || (span_count != 0 && spans == NULL)) return -1;",
        "    volatile uint32_t hpu_obj_len[64];",
        "    for (size_t i = 0; i < 64; ++i) hpu_obj_len[i] = 0;",
        "    for (size_t i = 0; i < span_count; ++i) {",
        "        if (spans[i].line_count == 0 ||",
        "            spans[i].line_offset >= HPU_MEM_LINE_COUNT ||",
        "            spans[i].line_count > HPU_MEM_LINE_COUNT - spans[i].line_offset)",
        "            return -2;",
        "    }",
    ]
    dma_idx = 0
    mod_obj = -1
    for idx, (word, normalized) in enumerate(program):
        lines.append(f"    /* {idx}: {normalized} */")
        opc = word & 0x7F
        hex_w = format_word_hex(word)
        if opc == 0x2B:
            obj = (word >> 26) & 63
            typ = (word >> 14) & 1
            is_store = bool((word >> 12) & 1)
            if not is_store:
                limit = 4 if typ == 1 else 1024
                lines.append(f"    if (spans[{dma_idx}].line_count > {limit}) return -3;")
                lines.append(f"    hpu_obj_len[{obj}] = spans[{dma_idx}].line_count;")
                if typ == 1:
                    mod_obj = obj
            else:
                lines.append(
                    f"    if (hpu_obj_len[{obj}] == 0 || spans[{dma_idx}].line_count != hpu_obj_len[{obj}]) return -5;"
                )
            lines += [
                "#if defined(__riscv)",
                "    {",
                f'        register uintptr_t hpu_rs1 __asm__("x10") = (uintptr_t)spans[{dma_idx}].line_offset;',
                f'        register uintptr_t hpu_rs2 __asm__("x11") = (uintptr_t)spans[{dma_idx}].line_count;',
                f'        __asm__ volatile(".word {hex_w}" : : "r"(hpu_rs1), "r"(hpu_rs2) : "memory");',
                "    }",
                "#endif",
            ]
            if is_store and typ == 1:
                lines.append(f"    hpu_obj_len[{obj}] = 0;")
                if mod_obj == obj:
                    mod_obj = -1
            dma_idx += 1
        else:
            op4 = (word >> 28) & 0xF
            if op4 in (0, 1, 2, 3):
                pdst = (word >> 22) & 63
                psrc1 = (word >> 16) & 63
                psrc2 = (word >> 8) & 63
                lines.append(
                    f"    if (hpu_obj_len[{psrc1}] == 0 || hpu_obj_len[{psrc1}] != hpu_obj_len[{psrc2}]) return -6;"
                )
                lines.append(f"    hpu_obj_len[{pdst}] = hpu_obj_len[{psrc1}];")
            elif op4 == 6:
                mod_id = (word >> 8) & 0xFF
                lines.append(f"    if (UINT32_C({mod_id >> 4}) >= hpu_obj_len[{mod_obj}]) return -8;")
            elif op4 == 8:
                obj = (word >> 16) & 63
                lines.append(f"    hpu_obj_len[{obj}] = 0;")
                if mod_obj == obj:
                    mod_obj = -1
            lines += [
                "#if defined(__riscv)",
                f'    __asm__ volatile(".word {hex_w}" : : : "memory");',
                "#endif",
            ]
    lines += [
        "#if !defined(__riscv)",
        "    return -4;",
        "#else",
        "    return 0;",
        "#endif",
        "}",
        "",
    ]
    return "\n".join(lines)


def generate_lowlevel(output_root):
    mm = output_root / "inline-asm/mm"
    header_lines = [
        "#ifndef HPU_INLINE_ASM_MM_DELIVERY_H",
        "#define HPU_INLINE_ASM_MM_DELIVERY_H",
        "#include <stdint.h>",
        "/* 由自包含64对象v1.2编码器生成，不依赖inline-asm子模块。 */",
        "#define HPU_INLINE_ASM_ISA_VERSION 12",
        f'#define HPU_INLINE_ASM_SOURCE_COMMIT "{SPEC_ID}"',
        "#define HPU_MM_COEFFICIENTS 4096U",
        "#define HPU_MM_MODULUS UINT32_C(50061313)",
        "#define HPU_MM_REQUIRED_WINDOW_LINES 193U",
        "#define HPU_MM_LINE_BYTES 256U",
        "#define HPU_MM_WORDS_PER_LINE 64U",
    ]
    for name, value in (
        ("SRC_A", 0), ("SRC_B", 64), ("OUTPUT", 128), ("MOD", 192),
        ("LINES_SRC_A", 64), ("LINES_SRC_B", 64), ("LINES_OUTPUT", 64), ("LINES_MOD", 1),
    ):
        macro = f"HPU_MM_{name}" if name.startswith("LINES_") else f"HPU_MM_LINE_{name}"
        header_lines.append(f"#define {macro} {value}U")

    encoding_rows = ["macro_name\tword_hex\tnormalized_asm"]

    def add(macro, assembly):
        word, normalized = assemble_line(assembly)
        hx = format_word_hex(word)
        header_lines.append(f"/* {normalized} */")
        header_lines.append(f"#define {macro} UINT32_C({hx})")
        encoding_rows.append(f"{macro}\t{hx}\t{normalized}")

    for obj in range(8):
        p = f"P{obj}"
        op = f"p{obj}"
        add(f"HPU_INSN_DLOAD_{p}_POLY", f"dload x10, x11, {op}, 0, 0, 0")
        for release in (0, 1):
            suffix = "_RELEASE" if release else "_KEEP"
            add(f"HPU_INSN_DSTORE_{p}{suffix}", f"dstore x10, x11, {op}, {release}, 0")
        add(f"HPU_INSN_PFREE_{p}", f"pfree {op}")

    add("HPU_INSN_DLOAD_P4_MOD", "dload x10, x11, p4, 1, 0, 0x20")
    add("HPU_INSN_DLOAD_P1_TWIDDLE", "dload x10, x11, p1, 0, 1, 0x20")
    add("HPU_INSN_DLOAD_P3_TWIDDLE", "dload x10, x11, p3, 0, 1, 0x20")
    for context in range(7):
        add(f"HPU_INSN_PMODLD_{context}", f"pmodld {context}")

    for operation in ("padd", "psub", "pmul", "pmac"):
        upper = operation.upper()
        for operands in ((2, 0, 1), (0, 0, 1), (1, 0, 1), (2, 1, 0), (7, 0, 1), (2, 2, 0), (2, 2, 1)):
            macro = f"HPU_INSN_{upper}_P{operands[0]}_P{operands[1]}_P{operands[2]}"
            add(macro, f"{operation} p{operands[0]}, p{operands[1]}, p{operands[2]}")
        if operation in ("pmul", "pmac"):
            for dst in (0, 2):
                for imm in (0, 1, 7, 255):
                    add(f"HPU_INSN_{upper}_IMM{imm}_P{dst}_P0", f"{operation} p{dst}, p0, {imm}")

    for operation in ("pntt", "pintt"):
        upper = operation.upper()
        for data in (0, 2):
            param = 1 if data == 0 else 3
            for stage in range(12):
                add(f"HPU_INSN_{upper}_P{data}_P{param}_STAGE{stage}",
                    f"{operation} p{data}, p{param}, {stage}, 0, 0")

    # General IT review extensions (Q2/Q3/Q4/Q7/Q8)
    for obj in (8, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 31, 32, 62, 63):
        p = f"P{obj}"
        op = f"p{obj}"
        add(f"HPU_INSN_DLOAD_{p}_POLY", f"dload x10, x11, {op}, 0, 0, 0")
        for release in (0, 1):
            suffix = "_RELEASE" if release else "_KEEP"
            add(f"HPU_INSN_DSTORE_{p}{suffix}", f"dstore x10, x11, {op}, {release}, 0")
        add(f"HPU_INSN_PFREE_{p}", f"pfree {op}")

    add("HPU_INSN_DLOAD_P0_MOD", "dload x10, x11, p0, 1, 0, 0x20")
    add("HPU_INSN_DLOAD_P0_CP1", "dload x10, x11, p0, 0, 1, 0")
    add("HPU_INSN_DSTORE_P0_KEEP_CP1", "dstore x10, x11, p0, 0, 1")
    add("HPU_INSN_DSTORE_P0_RELEASE_CP1", "dstore x10, x11, p0, 1, 1")
    add("HPU_INSN_DSTORE_P10_RELEASE_CP1", "dstore x10, x11, p10, 1, 1")
    for bank in range(5):
        add(f"HPU_INSN_DLOAD_P0_BANK{bank}", f"dload x10, x11, p0, 0, 0, {1 << bank}")
    for obj in range(9):
        add(f"HPU_INSN_DLOAD_P{obj}_BANK0", f"dload x10, x11, p{obj}, 0, 0, 1")
    for obj in range(10, 25):
        add(f"HPU_INSN_DLOAD_P{obj}_SMALL", f"dload x10, x11, p{obj}, 0, 1, 0x20")
    add("HPU_INSN_PADD_P63_P31_P32", "padd p63, p31, p32")
    add("HPU_INSN_PSUB_P62_P63_P32", "psub p62, p63, p32")
    add("HPU_INSN_PMUL_P8_P31_P32", "pmul p8, p31, p32")
    for imm in (64, 127, 192):
        add(f"HPU_INSN_PMUL_IMM{imm}_P2_P0", f"pmul p2, p0, {imm}")
        add(f"HPU_INSN_PMAC_IMM{imm}_P2_P0", f"pmac p2, p0, {imm}")
    add("HPU_INSN_PSYNC", "psync")
    header_lines.append("#endif")

    write_text(output_root / "include/hpu/inline_asm_mm_delivery.h", "\n".join(header_lines) + "\n")
    write_text(output_root / "lowlevel-encodings.tsv", "\n".join(encoding_rows) + "\n")

    mm_program = assemble_source(
        "dload x10,x11,p4,1,0,0x20\npmodld 0\ndload x10,x11,p0,0,0,0\n"
        "dload x10,x11,p1,0,0,0\npmul p2,p0,p1\npfree p0\npfree p1\n"
        "dstore x10,x11,p2,1,0\npfree p4\npsync\n"
    )
    write_text(mm / "mm.h", render_mm_header())
    write_text(mm / "mm.c", render_mm_source(mm_program))

    a = deterministic_input(0, False)
    b = deterministic_input(0, True)
    expected = [(x * y) % K_Q for x, y in zip(a, b)]
    hardware = mm / "test_data/hardware"
    write_words(hardware / "images/input_a.u32.bin", a)
    write_words(hardware / "images/input_b.u32.bin", b)
    write_words(hardware / "images/expected.u32.bin", expected)
    mu = ((1 << 64) - 1) // K_Q
    modulus = [0] * 64
    modulus[0] = K_Q
    modulus[1] = mu & 0xFFFFFFFF
    modulus[2] = (mu >> 32) & 0xFFFFFFFF
    write_words(hardware / "constants/mod_ctx.u32.bin", modulus)

    _, psi = primitive_psi_for_omega()
    tables = expected_twiddles(K_N, K_Q, psi)
    for inverse, direction in enumerate(("ntt", "intt")):
        for stage in (0, 1, 11):
            stem = f"{direction}_stage_{stage:02d}"
            full = tables[direction][stage]
            packed = pack_stage_twiddles(full, K_Q, K_N)
            if expand_stage_twiddles(packed, K_Q, K_N) != full:
                raise RuntimeError("K8展开与完整表不一致")
            write_words(output_root / "instruction-data" / f"{stem}.u32.bin", packed)
            write_words(output_root / "instruction-data" / f"{stem}_full.u32.bin", full)
            for profile in (0, 1):
                data = deterministic_input(profile, False)
                oracle = stage_reference(data, full, K_Q, stage, inverse=bool(inverse))
                write_words(output_root / "stage-model" / f"{stem}_profile{profile}.u32.bin", oracle)
    write_words(output_root / "stage-model/edge_a.u32.bin", deterministic_input(1, False))
    write_text(output_root / "lowlevel-producer.txt", SPEC_ID + "\n")


def verify_reference(generated, library):
    # 实际目标端C参考与独立Python参考逐字对拍，不将主机通过冒充RTL通过。
    model = ctypes.CDLL(str(library)).stage_golden
    ptr = ctypes.POINTER(ctypes.c_uint32)
    model.argtypes = [ptr, ptr, ptr, ctypes.c_uint, ctypes.c_uint32, ctypes.c_uint, ctypes.c_uint]
    model.restype = ctypes.c_int
    data_type = ctypes.c_uint32 * K_N
    full_type = ctypes.c_uint32 * (K_N // 2)
    inputs = [
        read_words(generated / "inline-asm/mm/test_data/hardware/images/input_a.u32.bin"),
        read_words(generated / "stage-model/edge_a.u32.bin"),
    ]
    for inverse, direction in enumerate(("ntt", "intt")):
        for stage in (0, 1, 11):
            stem = f"{direction}_stage_{stage:02d}"
            full = full_type(*read_words(generated / "instruction-data" / f"{stem}_full.u32.bin"))
            for profile, values in enumerate(inputs):
                actual = data_type()
                if model(data_type(*values), full, actual, K_N, K_Q, stage, inverse) != 0:
                    raise RuntimeError(f"独立C参考拒绝{stem}/profile{profile}")
                expected = read_words(generated / "stage-model" / f"{stem}_profile{profile}.u32.bin")
                if tuple(actual) != expected:
                    raise RuntimeError(f"独立C参考与模型不一致：{stem}/profile{profile}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=lambda value: Path(value).resolve())
    parser.add_argument("--native-build", required=True, type=lambda value: Path(value).resolve())
    args = parser.parse_args()
    args.native_build.mkdir(parents=True, exist_ok=True)
    args.output.mkdir(parents=True, exist_ok=True)
    generate_lowlevel(args.output)
    library = args.native_build / "lowlevel-stage-reference.so"
    run([
        *shlex.split(os.environ.get("CC", "cc")),
        "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
        "-I" + str(ROOT / "include"),
        ROOT / "runtime/it_stage_reference.c",
        "-o", library,
    ])
    verify_reference(args.output, library)
    metadata = {
        "encoder": SPEC_ID,
        "isa": "64-object-v1.2",
        "twiddle": "hpu-twiddle-k8-v1",
        "fixture": "AM确定性输入；MM逐项模乘；单stage独立C与Python参考对拍",
        "single_stage_rounds_verified": 12,
        "status": "BUILD_READY_NOT_IT_PASS",
    }
    (args.output / "lowlevel.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")
    print("00～02组低层数据已生成：自包含64对象v1.2编码器，12个单stage参考轮次通过；未运行RTL。")


if __name__ == "__main__":
    main()
