#!/usr/bin/env python3
"""将新的 hpu-compiler ST/内核交接压缩包一键登记到 06 组（cases.tsv、compiler_packages.json、C/ASM）。"""
import argparse
import csv
import json
from pathlib import Path
import re
import struct
import tarfile

from hpu_isa_v12 import disassemble_v12_words

ROOT = Path(__file__).resolve().parents[1]

C_TEMPLATE = """#include <workload.h>
#include <program.h>
#include <hpu/log.h>
#include <hpu/irq.h>
/*
 * 用例：{case_id}
 * 目的：{purpose}
 * 参数：{param_note}
 * 参考：{ref_note}
 * 发令：具体HPU指令、对象和DMA参数见同目录{case_id}.asm。
 * 顺序：准备数据 -> 提交窗口 -> PLIC武装 -> 发令（原程序末尾唯一PSYNC）-> ISR同步 -> 自检。
 * 此处不插入额外PSYNC，不改变上游算术、对象分配或DMA布局。
 */
int main(void) {{
    _Static_assert(DEGREE == {degree}U, "case degree differs from generated layout");
    _Static_assert(LEVEL == {level}U, "case level differs from generated layout");
    LOG_EVENT("[HPU][START] %s N=%u level=%u inst=%u dma=%u lines=%u\\n",
              CASE_ID, DEGREE, LEVEL, INSTRUCTION_COUNT, DMA_COUNT, WINDOW_LINES);
    LOG_DEBUG("[HPU][PURPOSE] %s\\n", CASE_PURPOSE);
    /* 1. 准备本例输入、golden布局和guard，不计作HPU运算。 */
    phase_mark(PHASE_PREPARE);
    prepare_image();
    /* 2. 清旧故障/完成状态，配置并逐项读回DDR窗口。 */
    phase_mark(PHASE_CONFIGURE);
    csr_write(CSR_FAULT, FAULT_VALID);
    if (clear_completion() != 0)
        return case_fail_at(__FILE__, __LINE__);
    csr_write(CSR_BASE_LO, (uint32_t)MEM_BASE);
    csr_write(CSR_BASE_HI, (uint32_t)(MEM_BASE >> 32U));
    csr_write(CSR_SIZE_LO, WINDOW_LINES);
    csr_write(CSR_SIZE_HI, 0U);
    if (expect_csr(CSR_BASE_LO, (uint32_t)MEM_BASE) != 0)
        return case_fail_at(__FILE__, __LINE__);
    if (expect_csr(CSR_BASE_HI, (uint32_t)(MEM_BASE >> 32U)) != 0)
        return case_fail_at(__FILE__, __LINE__);
    if (expect_csr(CSR_SIZE_LO, WINDOW_LINES) != 0)
        return case_fail_at(__FILE__, __LINE__);
    if (expect_csr(CSR_SIZE_HI, 0U) != 0)
        return case_fail_at(__FILE__, __LINE__);
    csr_write(CSR_COMMIT, COMMIT);
    if (wait_window() != 0)
        return case_fail_at(__FILE__, __LINE__);
    /* 3. 准备完成后才首次进入CTE/武装source257；发令前必须没有旧ISR事件。 */
    if (irq_reset_events() != 0)
        return case_fail_at(__FILE__, __LINE__);
    if (irq_open() != 0) {{
        irq_close();
        return case_fail_at(__FILE__, __LINE__);
    }}
    if (irq_event_count() != 0U) {{
        irq_close();
        return case_fail_at(__FILE__, __LINE__);
    }}
    if (irq_handler_count() != 0U) {{
        irq_close();
        return case_fail_at(__FILE__, __LINE__);
    }}
    /* 4. 只调用本例的具体程序；完整指令序列在同名.asm。 */
    phase_mark(PHASE_ISSUE);
    const int program_rc = hpu_run_{stem}();
    if (program_rc != 0) {{
        irq_close();
        LOG_ERROR("[HPU][PROGRAM] %s rc=%d\\n", CASE_ID, program_rc);
        return case_fail_at(__FILE__, __LINE__);
    }}
    /* 5. 等source257的ISR清除/complete及HPU空闲；MMIO电平不能冒充ISR。 */
    phase_mark(PHASE_WAIT);
    const int wait_rc = wait_program();
    irq_close();
    if (wait_rc != 0) {{
        irq_diagnose("program-wait", 0U);
        return case_fail_at(__FILE__, __LINE__);
    }}
    if (irq_event_count() != 1U)
        return case_fail_at(__FILE__, __LINE__);
    if (irq_handler_count() != 1U)
        return case_fail_at(__FILE__, __LINE__);
    if ((csr_read(CSR_IRQ) & IRQ_LEVEL) != 0U)
        return case_fail_at(__FILE__, __LINE__);
    /* 6. 两项检查都执行，分别定位计算结果与只读区/guard破坏。 */
    phase_mark(PHASE_COMPARE);
    const int data_rc = check_results();
    const int memory_rc = check_memory();
    if (data_rc != 0)
        return case_fail_at(__FILE__, __LINE__);
    if (memory_rc != 0)
        return case_fail_at(__FILE__, __LINE__);
    return case_pass();
}}
"""


def sanitize_stem(name):
    stem = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    if not stem or not stem[0].isalpha():
        stem = "case_" + stem
    return stem


def sync_handoff(archive_rel, dry_run=False):
    archive = (ROOT / archive_rel).resolve()
    if not archive.is_file():
        raise FileNotFoundError(f"missing archive: {archive}")
    rel_posix = Path(archive_rel).as_posix()
    with tarfile.open(archive, "r:gz") as bundle:
        names = [m.name for m in bundle.getmembers() if m.name]
        roots = {Path(name).parts[0] for name in names}
        if len(roots) != 1:
            raise ValueError(f"handoff archive must have a single top-level directory, got {roots}")
        root_name = next(iter(roots))
        provenance = json.loads(bundle.extractfile(f"{root_name}/provenance.json").read())
        results = json.loads(bundle.extractfile(f"{root_name}/results.json").read())
        commit = provenance.get("hpu_compiler_commit") or provenance.get("hpu_compiler_base_commit")
        if not commit or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError("provenance.json missing valid 40-hex hpu_compiler commit")
        pkg_path = ROOT / "compiler_packages.json"
        pkg_doc = json.loads(pkg_path.read_text(encoding="utf-8"))
        existing_by_dir = {
            (v.get("archive"), v.get("case_dir")): k
            for k, v in pkg_doc["packages"].items()
            if v.get("format") == "hpu-standalone-kernel"
        }
        with (ROOT / "cases.tsv").open(newline="", encoding="utf-8") as stream:
            reader = csv.DictReader(stream, delimiter="\t")
            fieldnames = reader.fieldnames
            rows = list(reader)
        rows_by_id = {row["case_id"]: row for row in rows}
        next_num = max((int(r["case_id"].split("_")[1]) for r in rows if r["group"] == "06"), default=0) + 1
        actions = []
        for summary in results:
            case_dir = summary["case"]
            scheme = summary["scheme"]
            degree = int(summary["degree"])
            manifest = json.loads(bundle.extractfile(f"{root_name}/{case_dir}/compiled/manifest.json").read())
            in_levels = {item["scheme_port"]["level"] for item in manifest.get("inputs", [])
                         if isinstance(item.get("scheme_port"), dict)}
            level = next(iter(in_levels)) if len(in_levels) == 1 else 0
            raw = bundle.extractfile(f"{root_name}/{case_dir}/compiled/program.inst32").read()
            words = [w for w, in struct.iter_unpack("<I", raw)]
            asm_text = "\n".join(disassemble_v12_words(words)) + "\n"
            case_id = existing_by_dir.get((rel_posix, case_dir))
            if case_id is None:
                stem = sanitize_stem(case_dir)
                case_id = f"06_{next_num:02d}_{stem}"
                next_num += 1
                purpose = f"hpu-compiler ST用例：{case_dir}（{scheme} N={degree} L={level}）；逐word golden自检"
                row = {
                    "group": "06", "case_id": case_id, "suite": "default", "kind": "native",
                    "profile": "compiler_handoff", "scheme": scheme, "operation": stem,
                    "degree": str(degree), "level": str(level), "program_stem": stem,
                    "target": rel_posix, "source": f"src/06_applications/{case_id}.c",
                    "qualifier": "software-self-check", "memory_base": "0x87000000",
                    "minimum_ram_bytes": "268435456", "metric": "", "purpose": purpose,
                }
                rows.append(row)
                rows_by_id[case_id] = row
                actions.append(("add", case_id, case_dir))
            else:
                row = rows_by_id[case_id]
                stem = row["program_stem"]
                purpose = row["purpose"]
                actions.append(("update", case_id, case_dir))
            entry = {
                "format": "hpu-standalone-kernel",
                "archive": rel_posix,
                "root": root_name,
                "case_dir": case_dir,
                "repository": "hpu-compiler",
                "commit": commit,
            }
            if provenance.get("compiler_patch_sha256"):
                entry["compiler_patch_sha256"] = provenance["compiler_patch_sha256"]
            if provenance.get("inline_asm_baseline_commit"):
                entry["inline_asm_baseline"] = provenance["inline_asm_baseline_commit"]
            pkg_doc["packages"][case_id] = entry
            if not dry_run:
                c_path = ROOT / row["source"]
                asm_path = c_path.with_suffix(".asm")
                asm_path.write_text(asm_text, encoding="utf-8")
                if not c_path.exists():
                    c_path.write_text(C_TEMPLATE.format(
                        case_id=case_id, purpose=purpose,
                        param_note=f"N={degree}（多项式长度），输入level={level}。",
                        ref_note=f"hpu-compiler@{commit[:12]}导出的主机回放逐word golden。",
                        degree=degree, level=level, stem=stem,
                    ), encoding="utf-8")
        if not dry_run:
            pkg_path.write_text(json.dumps(pkg_doc, indent=2) + "\n", encoding="utf-8")
            with (ROOT / "cases.tsv").open("w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=fieldnames, delimiter="\t", lineterminator="\n")
                writer.writeheader()
                writer.writerows(rows)
        return actions


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, help="Relative path under tests/hputest/ (e.g. external/hpu-compiler/foo.tar.gz)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    actions = sync_handoff(args.archive, dry_run=args.dry_run)
    for verb, case_id, case_dir in actions:
        print(f"[{verb}] {case_id} <- {case_dir}")


if __name__ == "__main__":
    main()
