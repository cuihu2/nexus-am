#!/usr/bin/env python3
"""构建 1127 分支（00～02 底层 + 06 hpu-compiler 应用/ST）运行包，完全不依赖 inline-asm。"""
import argparse
import csv
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace

import build as functional
from case_program import case_program_path, verify_case_program
from import_package import DEGREES, import_package, read_json, require

ROOT = Path(__file__).resolve().parents[1]
FIELDS = ("group", "case_id", "producer", "elf", "bin", "degree", "level", "qualifier")
GROUPS = ("00", "01", "02", "06")


def run(command, **kwargs):
    subprocess.run([str(value) for value in command], check=True, **kwargs)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_catalog(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def selected(args, case_id):
    return (args.group is None or case_id[:2] == args.group) and \
        (args.case is None or case_id == args.case)


def source_snapshot(paths, base):
    return {path.relative_to(base).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted(set(paths))}


def is_compiler_package(spec):
    return spec.get("profile") == "compiler_package"


def is_compiler_handoff(spec):
    return spec.get("profile") == "compiler_handoff"


def is_external_compiler_case(spec):
    return spec.get("profile") in ("compiler_package", "compiler_handoff")


def compiler_package_pin(spec):
    manifest = read_json(ROOT / "compiler_packages.json")
    require(manifest.get("schema_version") in (1, 2) and isinstance(manifest.get("packages"), dict),
            "compiler_packages.json 格式无效")
    entry = manifest["packages"].get(spec["case_id"])
    require(isinstance(entry, dict), f"compiler_packages.json 缺少用例：{spec['case_id']}")
    expected_format = "hpu-standalone-kernel" if is_compiler_handoff(spec) else "hpu-application-package"
    actual_format = entry.get("format", "hpu-application-package")
    require(actual_format == expected_format and
            entry.get("archive") == spec["target"] and entry.get("repository") == "hpu-compiler" and
            isinstance(entry.get("commit"), str) and re.fullmatch(r"[0-9a-f]{40}", entry["commit"]) and
            isinstance(entry.get("root"), str) and re.fullmatch(r"[A-Za-z0-9._-]+", entry["root"]),
            f"compiler_packages.json 条目不合法：{spec['case_id']}")
    if "inline_asm_baseline" in entry:
        require(isinstance(entry["inline_asm_baseline"], str) and
                re.fullmatch(r"[0-9a-f]{40}", entry["inline_asm_baseline"]),
                f"compiler_packages.json inline_asm_baseline 不合法：{spec['case_id']}")
    if is_compiler_handoff(spec):
        require(isinstance(entry.get("case_dir"), str) and
                re.fullmatch(r"[A-Za-z0-9._-]+", entry["case_dir"]),
                f"compiler_packages.json 交接条目缺少合法 case_dir：{spec['case_id']}")
        if "compiler_patch_sha256" in entry:
            require(isinstance(entry["compiler_patch_sha256"], str) and
                    re.fullmatch(r"[0-9a-f]{64}", entry["compiler_patch_sha256"]),
                    f"compiler_packages.json 补丁摘要不合法：{spec['case_id']}")
    rel = Path(entry["archive"])
    require(not rel.is_absolute() and ".." not in rel.parts, "外部编译器包路径越界")
    archive = ROOT
    for part in rel.parts:
        archive /= part
        require(not archive.is_symlink(), f"外部编译器包路径含软链：{archive}")
    require(archive.is_file() and archive.stat().st_size > 0, f"外部编译器包缺失或为空：{archive}")
    return archive, entry


def archive_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def extract_compiler_package(archive, root_name, destination, case_dir=None):
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=destination.name + ".tmp-", dir=destination.parent))
    try:
        with tarfile.open(archive, "r:gz") as bundle:
            members = bundle.getmembers()
            require(members, f"外部编译器包为空：{archive.name}")
            seen = set()
            handoff_meta = {"provenance.json", "target.json", "results.json", "HANDOFF.txt"}
            for member in members:
                rel = Path(member.name)
                require(not rel.is_absolute() and ".." not in rel.parts and len(rel.parts) >= 1 and
                        rel.parts[0] == root_name, f"外部编译器包成员路径越界或根目录不匹配：{member.name}")
                require(not member.issym() and not member.islnk() and (member.isdir() or member.isfile()),
                        f"外部编译器包包含非法文件类型：{member.name}")
                if case_dir is not None and len(rel.parts) >= 2:
                    if rel.parts[1] != case_dir and not (len(rel.parts) == 2 and rel.parts[1] in handoff_meta):
                        continue
                target = (staging / rel).resolve()
                require(target.is_relative_to(staging.resolve()), f"外部编译器包解压越界：{member.name}")
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    require(rel.as_posix() not in seen, f"外部编译器包存在重复文件：{member.name}")
                    seen.add(rel.as_posix())
                    target.parent.mkdir(parents=True, exist_ok=True)
                    extracted = bundle.extractfile(member)
                    require(extracted is not None, f"无法读取外部编译器包文件：{member.name}")
                    with extracted, target.open("wb") as out:
                        shutil.copyfileobj(extracted, out)
        extracted_root = staging / root_name
        if case_dir is None:
            require((extracted_root / "package.json").is_file(), f"外部编译器包缺少package.json：{archive.name}")
        else:
            require((extracted_root / "provenance.json").is_file() and
                    (extracted_root / case_dir / "compiled/manifest.json").is_file(),
                    f"外部编译器交接包缺少元数据或manifest：{archive.name}/{case_dir}")
        extracted_root.rename(destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def compiler_import_spec(spec, entry):
    merged = dict(spec)
    for key in ("inline_asm_baseline", "case_dir", "compiler_patch_sha256"):
        if key in entry:
            merged[key] = entry[key]
    return merged


def ensure_compiler_package(spec, archive, entry, directory):
    marker = directory.parent / (directory.name + ".request.json")
    request = {
        "producer_repository": entry["repository"],
        "producer_commit": entry["commit"],
        "archive": entry["archive"],
        "archive_size": archive.stat().st_size,
        "archive_digest": archive_digest(archive),
        "case": spec,
        "source_recipe": native_recipe(spec),
    }
    for key in ("inline_asm_baseline", "case_dir", "compiler_patch_sha256"):
        if key in entry:
            request[key] = entry[key]
    if directory.exists():
        require(marker.is_file() and read_json(marker) == request,
                f"现有外部编译器包不完整或参数不同，请换输出目录：{directory}")
        return
    extract_compiler_package(archive, entry["root"], directory, case_dir=entry.get("case_dir"))
    with marker.open("x") as stream:
        json.dump(request, stream, indent=2)
        stream.write("\n")


def native_sources(spec):
    require(is_external_compiler_case(spec), f"1127仅接受hpu-compiler原生用例：{spec['case_id']}")
    return [ROOT / "compiler_packages.json"]


def native_recipe(spec):
    return source_snapshot(native_sources(spec), ROOT.parents[1])


def target_recipe(args, low_specs, groups):
    """只记录参与本次生成/接收/目标程序的源码，不把README或测试纳入缓存合同。"""
    baseline = args.am_home / "tests/hputest"
    paths = [args.am_home / name for name in (
        "Makefile.app", "Makefile.lib", "am/Makefile",
        "am/arch/riscv64-xs.mk", "am/arch/isa/riscv64.mk", "libs/klib/Makefile",
    )]
    for directory in (args.am_home / "am/src/xs", args.am_home / "libs/klib/src"):
        paths.extend(path for path in directory.rglob("*")
                     if path.is_file() and path.suffix in (".c", ".h", ".S", ".ld"))
    paths.extend(args.am_home / "am/src/nemu/isa/riscv" / name for name in ("cte.c", "cte64.c", "mtime.S"))
    paths.extend((args.am_home / "am/include").glob("*.h"))
    paths.append(args.am_home / "am/include/arch/riscv64-xs.h")
    paths.extend((args.am_home / "libs/klib/include").glob("*.h"))
    paths.extend((baseline / "include").rglob("*.h"))
    if low_specs:
        paths.extend(baseline / row["source"] for row in low_specs if row.get("source"))
        paths.extend(baseline / name for name in (
            "Makefile.case", "scripts/build-lowlevel.py", "scripts/prepare-lowlevel.py",
            "scripts/hpu_isa_v12.py", "scripts/hpu_ntt_layout.py",
            "src/common/hpu_rns_fixture.S", "src/common/hpu_mm_fixture.S", "src/common/hpu_irq.c",
        ))
        paths.extend((baseline / "runtime").glob("*.c"))
    if groups:
        paths.extend(ROOT / name for name in (
            "Makefile.native.case", "scripts/import_package.py", "scripts/hpu_isa_v12.py",
            "scripts/case_program.py", "scripts/build.py", "src/common/hpu_irq.c",
            "runtime/native/fixture.S", "runtime/native/image.c", "runtime/native/wait.c", "runtime/native/check.c",
        ))
        paths.extend((ROOT / "include").glob("*.h"))
        for row in groups:
            paths.append(ROOT / row["source"])
            paths.append(ROOT / case_program_path(row))
            paths.extend(native_sources(row))
    return source_snapshot(paths, args.am_home)


def build_request(args, low_specs, groups):
    request = {
        "schema_version": 2,
        "lowlevel_encoder": "hpu-objects64-v1.2-builtin",
        "am_home": str(args.am_home),
        "arch": args.arch,
        "cross": args.cross,
        "wait_cycles": args.wait_cycles,
        "log_level": getattr(args, "log_level", 1),
        "reuse_native_from": str(args.reuse_native_from) if getattr(args, "reuse_native_from", None) else None,
        "source_recipe": target_recipe(args, low_specs, groups),
        "cases": [{"kind": "lowlevel", **row} for row in low_specs] + [dict(row) for row in groups],
    }
    if groups:
        request["compiler_packages"] = {
            row["case_id"]: {**entry, "archive_digest": archive_digest(archive)}
            for row in groups for archive, entry in (compiler_package_pin(row),)
        }
    return request


def prepare_export(args, low_specs, groups):
    """恢复只接受同一清单和构建合同；既有运行文件仍须在本轮重新验证。"""
    require(not (args.output / "hpu.zip").exists() and not (args.output / "hpu.zip").is_symlink(),
            "运行包已存在，请使用新的运行导出目录")
    request = build_request(args, low_specs, groups)
    marker = args.output / "RUNTIME_BUILD_REQUEST.json"
    if args.resume:
        require(marker.is_file() and not marker.is_symlink() and read_json(marker) == request,
                "resume的清单、编译器包或构建参数不同，请使用新的运行导出目录")
    else:
        require(not marker.exists() and not marker.is_symlink() and
                not (args.output / "runtime").exists() and not (args.output / "runtime").is_symlink() and
                not (args.output / "runtime-cases.tsv").exists(),
                "请使用新的运行导出目录，或显式使用--resume恢复同一任务")
        with marker.open("x") as stream:
            json.dump(request, stream, indent=2)
            stream.write("\n")
    runtime = args.output / "runtime"
    expected = {runtime / row["case_id"][:2] / (row["case_id"] + extension)
                for row in low_specs + groups for extension in (".elf", ".bin")}
    if runtime.exists() or runtime.is_symlink():
        require(runtime.is_dir() and not runtime.is_symlink(), "runtime必须是普通目录")
        for path in runtime.rglob("*"):
            require(not path.is_symlink() and (path.is_dir() or path.is_file()),
                    f"runtime含软链或特殊文件：{path}")
            require(path.is_dir() or path in expected, f"runtime含清单外文件：{path}")
        for row in low_specs + groups:
            stem = runtime / row["case_id"][:2] / row["case_id"]
            require(Path(str(stem) + ".elf").exists() == Path(str(stem) + ".bin").exists(),
                    f"resume需要完整ELF+BIN，不能复用半成品：{stem}")


def same_bytes(left, right):
    if left.stat().st_size != right.stat().st_size:
        return False
    with left.open("rb") as first, right.open("rb") as second:
        while True:
            block = first.read(1024 * 1024)
            if block != second.read(1024 * 1024):
                return False
            if not block:
                return True


def reuse_file(root, relative):
    """复用入口只读已完成交付的明确文件，拒绝软链、越界和空产物。"""
    path = Path(relative)
    require(not path.is_absolute() and ".." not in path.parts, "复用文件越出源交付")
    current = root
    for part in path.parts:
        current /= part
        require(not current.is_symlink(), f"复用路径包含软链：{current}")
    require(current.is_file() and current.stat().st_size > 0, f"复用文件缺失或为空：{current}")
    return current


def prepare_native_reuse(args, groups):
    """只复用目标源码、编译器包和构建参数完全相同的06组用例；低层变更仍须重新构建。"""
    source = getattr(args, "reuse_native_from", None)
    if source is None:
        return None
    require(bool(groups), "--reuse-native-from不能复用低层用例")
    require(source.is_dir() and not source.is_symlink() and source != args.output and
            not args.output.is_relative_to(source) and not source.is_relative_to(args.output),
            "复用源和新输出必须是互不重叠的独立目录")
    old = read_json(reuse_file(source, "RUNTIME_BUILD_REQUEST.json"))
    reuse_file(source, "hpu.zip")
    current = build_request(args, [], groups)
    fields = ("schema_version", "am_home", "arch", "cross", "wait_cycles", "log_level")
    require(all(old.get(key) == current[key] for key in fields) and
            old.get("compiler_packages") == current.get("compiler_packages"),
            "native复用的编译器包或构建参数不同")
    old_recipe = old.get("source_recipe", {})
    shared = ("am/src/xs/", "libs/klib/src/", "am/include/", "libs/klib/include/", "tests/hputest/include/")
    old_component = {name: content for name, content in old_recipe.items()
                     if name in current["source_recipe"] or name.startswith(shared)}
    require(set(old_component) == set(current["source_recipe"]), "native组件依赖集合不同，存在新增或删除的共享源码")
    for name, content in current["source_recipe"].items():
        require(old_recipe.get(name) == content, f"native组件源码不同：{name}")
    old_cases = old.get("cases", [])
    require(isinstance(old_cases, list) and len({row["case_id"] for row in old_cases}) == len(old_cases),
            "复用源请求清单重复或无效")
    by_id = {row["case_id"]: row for row in old_cases}
    catalog = read_catalog(reuse_file(source, "runtime-cases.tsv"))
    require(len(catalog) == len(by_id) and {row["case_id"] for row in catalog} == set(by_id) and
            all(set(row) == set(FIELDS) for row in catalog), "复用源不是完整交付清单")
    catalog = {row["case_id"]: row for row in catalog}
    for spec in groups:
        case_id = spec["case_id"]
        require(spec["kind"] == "native" and
                re.fullmatch(r"06_\d{2}_[a-z0-9_]+", case_id) is not None and
                by_id.get(case_id) == spec, f"native复用的用例参数不同：{case_id}")
        expected = dict(group=case_id[:2], case_id=case_id, producer="runtime",
                        elf=f"{case_id[:2]}/{case_id}.elf", bin=f"{case_id[:2]}/{case_id}.bin",
                        degree=str(spec["degree"]), level=str(spec["level"]),
                        qualifier=spec.get("qualifier", "software-self-check"))
        require(catalog[case_id] == expected, f"native复用的运行清单参数不同：{case_id}")
    return {"source": source}


def reuse_native_case(args, spec, plan):
    require(spec["kind"] == "native", "禁止复用低层ELF")
    source, case_id = plan["source"], spec["case_id"]
    mode = "silent" if getattr(args, "log_level", 1) == 0 else "minimal"
    package = source / "packages/functional" / case_id
    data = source / "generated/functional" / case_id
    _, entry = compiler_package_pin(spec)
    import_spec = compiler_import_spec(spec, entry)
    if is_compiler_handoff(spec):
        reuse_file(source, (package.relative_to(source) / "provenance.json").as_posix())
        reuse_file(source, (package.relative_to(source) / entry["case_dir"] / "compiled/manifest.json").as_posix())
    else:
        reuse_file(source, (package.relative_to(source) / "package.json").as_posix())
    verify_case_program(package, import_spec)
    reuse_file(source, (data.relative_to(source) / "delivery.json").as_posix())
    meta = import_package(package, data, import_spec, entry["commit"], verify_existing=True)
    artifact = Path("functional-build/artifact") / mode / case_id / case_id
    elf, binary = (reuse_file(source, str(artifact) + suffix) for suffix in (".elf", ".bin"))
    for suffix, original in ((".elf", elf), (".bin", binary)):
        published = reuse_file(source, f"runtime/{case_id[:2]}/{case_id}{suffix}")
        require(same_bytes(published, original), f"复用运行文件与已验证原产物不同：{case_id}{suffix}")
    actual = functional.verify_elf(elf, args.cross, meta)
    expected = [int(word, 2) for word in (data / (spec["program_stem"] + ".inst32")).read_text().split()]
    require(actual == expected, f"复用ELF机器字不同：{case_id}")
    functional.verify_embedded(elf, data, spec, args.cross)
    if mode == "silent":
        run([sys.executable, ROOT / "scripts/verify-silent-elf.py", "--elf", elf, "--cross-compile", args.cross])
    return stage_runtime(args, spec, elf, binary)


def catalog_specs(validate_sources=True):
    rows = read_catalog(ROOT / "cases.tsv")
    require(rows and len({row["case_id"] for row in rows}) == len(rows), "canonical清单为空或case_id重复")
    for row in rows:
        for key in ("degree", "level", "minimum_ram_bytes"):
            row[key] = int(row[key] or 0)
        require(row["kind"] in ("lowlevel", "native") and row["suite"] == "default", "清单kind/suite无效")
        group = row["group"]
        require(group in GROUPS and re.fullmatch(r"0[0126]_\d{2}_[a-z0-9_]+", row["case_id"]) is not None and
                row["case_id"][:2] == group, "清单仅接受00～02低层及06组hpu-compiler用例")
        if group in ("00", "01", "02"):
            require(row["kind"] == "lowlevel", "00～02必须为低层定向用例")
        else:
            require(row["kind"] == "native" and is_external_compiler_case(row),
                    "06必须为hpu-compiler原生用例")
            if validate_sources:
                compiler_package_pin(row)
        source = Path(row["source"])
        require(not source.is_absolute() and ".." not in source.parts and
                (not validate_sources or (ROOT / source).is_file()),
                "清单source缺失或越出项目")
        require(row["kind"] == "lowlevel" or source.name == row["case_id"] + ".c",
                "每个原生用例必须使用同名独立C源码")
        require(0 <= row["degree"] <= 65536 and 0 <= row["level"] <= 16,
                "清单N/L超过当前支持范围")
    return rows


def filtered_specs(args):
    rows = catalog_specs(validate_sources=not getattr(args, "list", False))
    selected_rows = []
    for row in rows:
        if not selected(args, row["case_id"]):
            continue
        if getattr(args, "degree", None) is not None and row["degree"] != args.degree:
            continue
        if getattr(args, "level", None) is not None and row["level"] != args.level:
            continue
        if getattr(args, "scheme", None) is not None and row["scheme"] != args.scheme:
            continue
        selected_rows.append(row)
    low = [row for row in selected_rows if row["kind"] == "lowlevel"]
    groups = [row for row in selected_rows if row["kind"] == "native"]
    return low, groups


def stage_runtime(args, spec, elf, binfile):
    group, case_id = spec["case_id"][:2], spec["case_id"]
    destination = args.output / "runtime" / group
    destination.mkdir(parents=True, exist_ok=True)
    sources = (elf, binfile)
    targets = tuple(destination / (case_id + extension) for extension in (".elf", ".bin"))
    for path in sources:
        require(path.is_file() and not path.is_symlink() and path.stat().st_size > 0,
                f"已验证的运行文件缺失或为空：{path}")
    require(not any(path.is_symlink() for path in targets), "拒绝覆盖运行文件软链")
    if any(path.exists() for path in targets):
        require(args.resume and all(path.is_file() for path in targets) and
                all(same_bytes(source, target) for source, target in zip(sources, targets)),
                f"拒绝覆盖不同的运行文件或半成品：{case_id}")
    else:
        for source, target in zip(sources, targets):
            shutil.copyfile(source, target)
    return dict(group=group, case_id=case_id, producer="runtime", elf=f"{group}/{case_id}.elf",
                bin=f"{group}/{case_id}.bin", degree=spec["degree"], level=spec.get("level", ""),
                qualifier=spec.get("qualifier", "software-self-check"))


def build_functional(args, spec):
    source = args.output / "packages/functional" / spec["case_id"]
    archive, entry = compiler_package_pin(spec)
    ensure_compiler_package(spec, archive, entry, source)
    import_spec = compiler_import_spec(spec, entry)
    verify_case_program(source, import_spec)
    data = args.output / "generated/functional" / spec["case_id"]
    meta = import_package(source, data, import_spec, entry["commit"], verify_existing=True)
    context = SimpleNamespace(**vars(args))
    context.output = args.output / "functional-build"
    context.packages = args.output / "packages/functional"
    log = args.output / "logs" / (spec["case_id"] + "-build.log")
    mode = "silent" if getattr(args, "log_level", 1) == 0 else "minimal"
    original_run = functional.run
    with log.open("w") as stream:
        functional.run = lambda cmd, **kwargs: run(cmd, stdout=stream, stderr=subprocess.STDOUT, **kwargs)
        try:
            functional.build_case(context, spec, data, meta, mode)
        finally:
            functional.run = original_run
    binary = context.output / "artifact" / mode / spec["case_id"] / spec["case_id"]
    functional.verify_embedded(Path(str(binary) + ".elf"), data, spec, args.cross)
    return stage_runtime(args, spec, Path(str(binary) + ".elf"), Path(str(binary) + ".bin"))


def build_lowlevel(args, specs):
    lowlevel = load_module("hpu_lowlevel", ROOT / "scripts/build-lowlevel.py")
    low_dir = args.output / "lowlevel"
    low_args = SimpleNamespace(
        am_home=args.am_home,
        output=low_dir,
        generated=low_dir / "generated",
        jobs=args.jobs,
        cross=args.cross,
        arch=args.arch,
        log_level=getattr(args, "log_level", 1),
    )
    low_dir.mkdir(parents=True, exist_ok=True)
    (low_dir / "logs").mkdir(exist_ok=True)
    allowed = lowlevel.prepare(low_args)
    rows = []
    for spec in specs:
        row, _ = lowlevel.build_case(low_args, spec, allowed)
        case_id = spec["case_id"]
        binary = low_dir / "objects-lowlevel" / case_id / case_id
        rows.append(stage_runtime(args, spec, Path(str(binary) + ".elf"), Path(str(binary) + ".bin")))
        print(f"[RUNTIME] {case_id} ELF/BIN ready (RTL not run)", flush=True)
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--am-home", required=True, type=lambda value: Path(value).resolve())
    parser.add_argument("--output", required=True, type=lambda value: Path(value).resolve())
    parser.add_argument("--reuse-native-from", type=lambda value: Path(value).resolve())
    parser.add_argument("--group", choices=GROUPS)
    parser.add_argument("--case")
    parser.add_argument("--degree", type=int, choices=DEGREES)
    parser.add_argument("--level", type=int, choices=range(0, 17))
    parser.add_argument("--scheme", choices=("raw", "ckks", "bfv", "bgv"))
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--log-level", type=int, choices=(0, 1), default=1)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--arch", default="riscv64-xs", choices=("riscv64-xs",))
    parser.add_argument("--cross", default="riscv64-linux-gnu-")
    parser.add_argument("--wait-cycles", type=int, default=25000000)
    args = parser.parse_args(argv)
    require(args.jobs > 0 and args.wait_cycles > 0, "jobs和wait-cycles必须为正整数")
    low_specs, groups = filtered_specs(args)
    if args.list:
        print("group\tcase_id\tkind\tprofile\tscheme\toperation\tN\tlevel\tsource\tpurpose")
        for row in low_specs + groups:
            print("\t".join(str(row[key]) for key in (
                "group", "case_id", "kind", "profile", "scheme", "operation", "degree", "level", "source", "purpose")))
        return
    require(low_specs or groups, "未选中任何用例")
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "logs").mkdir(exist_ok=True)
    reuse = prepare_native_reuse(args, groups)
    prepare_export(args, low_specs, groups)
    rows = build_lowlevel(args, low_specs) if low_specs else []
    for spec in groups:
        if reuse is not None:
            rows.append(reuse_native_case(args, spec, reuse))
            print(f"[RUNTIME][REUSE] {spec['case_id']} 编译器包/ELF/嵌入数据/字节重验通过 (RTL not run)", flush=True)
        else:
            rows.append(build_functional(args, spec))
            print(f"[RUNTIME] {spec['case_id']} model/ELF/BIN ready (RTL not run)", flush=True)
    catalog = args.output / "runtime-cases.tsv"
    with catalog.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS, delimiter="\t")
        writer.writeheader()
        writer.writerows(rows)
    archive = args.output / "hpu.zip"
    run([sys.executable, ROOT / "scripts/package-runtime.py", "--catalog", catalog,
         "--root", f"runtime={args.output / 'runtime'}", "--check-tree", "--output", archive])
    print(f"Runtime package: {archive}; {len(rows)} cases, ELF + BIN only; hardware not verified", flush=True)


if __name__ == "__main__":
    main()
