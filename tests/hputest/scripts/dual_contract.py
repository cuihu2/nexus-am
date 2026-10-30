"""双核目标合同；用例目录/参数和上游数据仍只有原有一份。"""
from pathlib import Path
import re
import struct
import subprocess

DUAL_ARCH = "riscv64-xs-hpu-dual"
SINGLE_ARCH = "riscv64-xs"
DDR_STRIDE = 0x04000000
RAM_BYTES = 0x20000000


def is_dual(arch):
    return arch == DUAL_ARCH


def package_name(arch):
    return "hpu-dual.zip" if is_dual(arch) else "hpu.zip"


def verify_memory(base, image_bytes):
    # 包含镜像末端guard；不能让hart0窗口悄悄覆盖hart1。
    if not 0 < image_bytes <= DDR_STRIDE or base not in (0x87000000, 0x90000000) or \
            base + DDR_STRIDE + image_bytes > 0x80000000 + RAM_BYTES:
        raise ValueError("dual image/guard exceeds per-hart 64MiB or shared 512MiB RAM contract")


def verify_elf(path, cross, meta=None, performance=False):
    """静态核对双核引导、TLS和leader汇合；不是双核硬件运行结论。"""
    path = Path(path)
    with path.open("rb") as stream:
        header = stream.read(64)
        if header[:6] != b"\x7fELF\x02\x01" or struct.unpack_from("<H", header, 18)[0] != 243:
            raise ValueError("dual target requires little-endian RV64 ELF")
        offset = struct.unpack_from("<Q", header, 32)[0]
        size, count = struct.unpack_from("<HH", header, 54)
        if size != 56:
            raise ValueError("invalid dual ELF program table")
        tls = []
        for index in range(count):
            stream.seek(offset + size * index)
            kind, flags, off, va, pa, filesz, memsz, align = struct.unpack("<IIQQQQQQ", stream.read(56))
            if kind == 7:
                tls.append((filesz, memsz, align, va, pa))
            if kind == 1 and memsz and pa + memsz > 0x87000000:
                raise ValueError("dual ELF/TLS/stacks overlap hart0 DDR")
        if len(tls) != 1 or not 0 < tls[0][0] <= tls[0][1] or \
                tls[0][2] < 8 or tls[0][2] & (tls[0][2] - 1):
            raise ValueError("dual ELF requires an initialized, aligned per-hart TLS template")
    symbols = subprocess.check_output([cross + "readelf", "-sW", path], text=True)
    required = ("hpu_dual_boot", "hpu_dual_finish", "hpu_dual_records")
    if performance:
        required += ("hpu_dual_issue_barrier", "hpu_dual_program_done")
    for name in required:
        kind = "OBJECT" if name == "hpu_dual_records" else "FUNC"
        if re.search(r"^\s*\d+:\s+[0-9a-fA-F]+\s+\d+\s+" + kind +
                     r"\s+\w+\s+\w+\s+\d+\s+" + name + r"$", symbols, re.M) is None:
            raise ValueError("missing dual target symbol: " + name)
    hart = re.search(r"^\s*\d+:\s+([0-9a-fA-F]+)\s+\d+\s+TLS\s+\w+\s+\w+\s+\d+\s+hpu_dual_hart$", symbols, re.M)
    if hart is None:
        raise ValueError("hpu_dual_hart is not a true TLS object")
    values = {}
    for match in re.finditer(r"^\s*\d+:\s+([0-9a-fA-F]+)\s+\d+\s+\w+\s+\w+\s+\w+\s+(?:\d+|ABS)\s+(\S+)$", symbols, re.M):
        values[match[2]] = int(match[1], 16)
    names = ("_tdata_begin", "_tdata_end", "_tbss_end", "_tls_size", "_bss_start", "_bss_end",
             "_dual_tls_begin", "_dual_tls_hart1", "_dual_tls_end", "_dual_tls_stride",
             "_dual_stack_begin", "_dual_stack_hart0_top", "_dual_stack_hart1_bottom",
             "_dual_stack_hart1_top", "_dual_stack_end", "_dual_stack_stride", "_dual_bss_ready")
    if not all(name in values for name in names):
        raise ValueError("missing dual TLS/stack linker boundaries")
    v = values
    alignment = tls[0][2]
    if not (tls[0][3] == tls[0][4] == v["_tdata_begin"] and
            all(v[name] % alignment == 0 for name in
                ("_tdata_begin", "_dual_tls_begin", "_dual_tls_hart1", "_dual_tls_end"))):
        raise ValueError("dual TLS template/arena alignment differs from the actual PT_TLS requirement")
    if not (v["_tdata_begin"] <= v["_tdata_end"] <= v["_tbss_end"] and
            v["_tls_size"] == v["_tbss_end"] - v["_tdata_begin"] == tls[0][1] and
            v["_tdata_end"] - v["_tdata_begin"] == tls[0][0] and
            0 < v["_tls_size"] <= v["_dual_tls_stride"] == 0x100000 and
            v["_dual_tls_hart1"] == v["_dual_tls_begin"] + v["_dual_tls_stride"] and
            v["_dual_tls_end"] == v["_dual_tls_hart1"] + v["_dual_tls_stride"]):
        raise ValueError("dual per-hart TLS ranges overlap or exceed their linker arenas")
    if not (v["_dual_stack_begin"] >= v["_dual_tls_end"] and v["_dual_stack_stride"] == 0x40000 and
            v["_dual_stack_hart0_top"] == v["_dual_stack_begin"] + v["_dual_stack_stride"] == v["_dual_stack_hart1_bottom"] and
            v["_dual_stack_hart1_top"] == v["_dual_stack_hart1_bottom"] + v["_dual_stack_stride"] == v["_dual_stack_end"] and
            v["_dual_stack_end"] <= 0x87000000):
        raise ValueError("dual TLS/stack regions overlap or reach hart0 DDR")
    if v["_bss_start"] <= v["_dual_bss_ready"] < v["_bss_end"]:
        raise ValueError("dual BSS release flag is inside the BSS being cleared")
    trm = subprocess.check_output([cross + "objdump", "-d", "--disassemble=_trm_init", path], text=True)
    finishes = "<hpu_dual_finish>" in trm
    if not finishes and "<_halt>" in trm:
        # AM统一_halt覆盖main返回及直接退出；必须核对真实委托体，不能只认名称。
        halt = subprocess.check_output([cross + "objdump", "-d", "--disassemble=_halt", path], text=True)
        finishes = "<hpu_dual_finish>" in halt
    if "<hpu_dual_boot>" not in trm or not finishes:
        raise ValueError("dual runtime bypasses per-hart boot or leader result aggregation")
    return {"target_arch": DUAL_ARCH, "hart_count": 2, "minimum_ram_bytes": RAM_BYTES,
            "ddr_stride_bytes": DDR_STRIDE, "hart_tls_offset": int(hart[1], 16),
            "dual_runtime_verified": True}
