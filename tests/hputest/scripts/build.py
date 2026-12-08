"""统一原生用例的目标构建、机器字与只读嵌入镜像验证。"""
from pathlib import Path
import re
import struct
import subprocess

from import_package import require

ROOT = Path(__file__).resolve().parents[1]


def run(arguments, **kwargs):
    subprocess.run([str(arg) for arg in arguments], check=True, **kwargs)


def output(arguments):
    return subprocess.check_output([str(arg) for arg in arguments], text=True).strip()


def verify_elf(path, cross, meta):
    data = path.read_bytes()
    require(data[:6] == b"\x7fELF\x02\x01" and struct.unpack_from("<H", data, 18)[0] == 243,
            "expected little-endian RV64 ELF")
    base = int(meta.get("memory_base", "0x87000000"), 0)
    phoff = struct.unpack_from("<Q", data, 32)[0]
    size, count = struct.unpack_from("<HH", data, 54)
    for index in range(count):
        kind, flags, off, va, pa, filesz, memsz, alignment = struct.unpack_from("<IIQQQQQQ", data, phoff + index * size)
        if kind == 1 and memsz:
            require(pa + memsz <= base, "ELF LOAD segment overlaps workload DDR")
    # GCC会把大函数拆成.part.0或.constprop.0；按实际text符号查找，不能假定原名保留。
    symbols = output([cross + "nm", "-S", "--defined-only", path]).splitlines()
    for entry in ("hpu_run_", "hpu_program_"):
        prefix = entry + meta["program_stem"]
        names = [row.split()[-1] for row in symbols if len(row.split()) == 4 and
                 row.split()[-2] in ("T", "t") and
                 (row.split()[-1] == prefix or row.split()[-1].startswith(prefix + "."))]
        disassembly = "\n".join(output([cross + "objdump", "-d", "--disassemble=" + name, path]) for name in names)
        words = [int(word, 16) for word in re.findall(r"^\s*[0-9a-f]+:\s+([0-9a-f]{8})\s", disassembly, re.M)]
        actual = [word for word in words if word & 0x7f in (0x2b, 0x5b)]
        if actual:
            return actual
    raise ValueError("missing native HPU program text")


def verify_embedded(elf, data, meta, cross):
    listing = output([cross + "nm", "-S", "--defined-only", elf])
    with elf.open("rb") as stream:
        header = stream.read(64)
        require(header[:6] == b"\x7fELF\x02\x01" and struct.unpack_from("<H", header, 18)[0] == 243,
                "expected little-endian RV64 ELF")
        base, ram_end = int(meta["memory_base"], 0), 0x80000000 + int(meta["minimum_ram_bytes"])
        require(base + (data / "image.u32.bin").stat().st_size <= ram_end, "runtime image exceeds RAM")
        phoff, shoff = struct.unpack_from("<QQ", header, 32)
        phsize, phcount, shsize, shcount = struct.unpack_from("<HHHH", header, 54)
        require(phsize == 56 and shsize == 64, "invalid ELF table layout")
        for index in range(phcount):
            stream.seek(phoff + phsize * index)
            kind, flags, offset, va, pa, filesz, memsz, align = struct.unpack("<IIQQQQQQ", stream.read(56))
            require(kind != 1 or not memsz or pa + memsz <= base, "ELF LOAD overlaps DDR")
        for symbol, filename in (("initial_image", "image.u32.bin"), ("golden_words", "golden.u32.bin"),
                                 ("writable_lines", "writable.u8.bin")):
            matches = re.findall(r"^([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+[Rr]\s+" + symbol + r"$", listing, re.M)
            require(len(matches) == 1, "missing/duplicate readonly symbol: " + symbol)
            address, length = (int(value, 16) for value in matches[0])
            require(length == (data / filename).stat().st_size, "embedded size differs: " + symbol)
            found = False
            for index in range(shcount):
                stream.seek(shoff + shsize * index)
                _, kind, flags, start, offset, size, *_ = struct.unpack("<IIQQQQIIQQ", stream.read(64))
                if kind == 1 and flags & 2 and not flags & 1 and start <= address and address + length <= start + size:
                    stream.seek(offset + address - start)
                    with (data / filename).open("rb") as expected:
                        remaining = length
                        while remaining:
                            count = min(remaining, 1024 * 1024)
                            require(stream.read(count) == expected.read(count), "embedded data differs: " + symbol)
                            remaining -= count
                    found = True
                    break
            require(found, "symbol is not in a readonly PROGBITS section: " + symbol)


def build_case(args, spec, data, meta, mode):
    case_dir = args.output / "artifact" / mode / spec["case_id"]
    case_dir.mkdir(parents=True, exist_ok=True)
    binary = case_dir / spec["case_id"]
    objects = args.output / "objects" / mode / str(args.wait_cycles) / spec["case_id"]
    # AM共享库和mainargs.S不可并行改写，ELF逐个构建；多个ELF在IT外部可并行运行。
    run(["make", "-s", "-C", ROOT, "-f", "Makefile.native.case", "image",
         f"AM_HOME={args.am_home}", f"ARCH={args.arch}", f"CROSS_COMPILE={args.cross}",
         f'CASE_ID={spec["case_id"]}', f'CASE_SOURCE={ROOT / spec["source"]}',
         f"DATA_DIR={data}", f'PROGRAM_STEM={meta["program_stem"]}',
         f"LOG_LEVEL={int(mode != 'silent')}", f"WAIT_CYCLES={args.wait_cycles}",
         f"CASE_OBJ_DIR={objects}", f"CASE_BINARY={binary}"])
    run([args.cross + "strip", "--strip-debug", str(binary) + ".elf"])
    actual_words = verify_elf(Path(str(binary) + ".elf"), args.cross, meta)
    expected_words = [int(word, 2) for word in (data / (meta["program_stem"] + ".inst32")).read_text().split()]
    require(actual_words == expected_words, "ELF HPU words differ from compiler package")
    if mode == "silent":
        run(["python3", args.am_home / "tests/hputest/scripts/verify-silent-elf.py",
             "--elf", str(binary) + ".elf", "--cross-compile", args.cross])
    return {**meta, "mode": mode, "wait_cycle_budget": args.wait_cycles,
            "elf_instruction_words_verified": True,
            "elf": str((case_dir / (spec["case_id"] + ".elf")).relative_to(args.output / "artifact"))}
