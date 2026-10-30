#!/usr/bin/env python3
"""默认核对双核完整结果；--mode single仅用于旧单核UART性能记录。

UART协议成功不证明仿真进程exit0；RTL验收还必须检查外部退出状态。
"""

import argparse
from collections import defaultdict
import csv
from pathlib import Path
import re
import statistics


METRIC = "issue_to_irq_done_v1"
COMPLETION = "plic_irq"
MARKER = "[HPU][NEWAPI-PERF]"
PATTERN = re.compile(
    r"\[HPU\]\[NEWAPI-PERF\] case=([A-Za-z0-9_]+) variant=(optimized|noopt) "
    r"N=(\d+) level=(\d+) metric=issue_to_irq_done_v1 completion=plic_irq "
    r"start=(\d+) end=(\d+) cycles=(\d+) verified=1$")
SAMPLE_FIELDS = ["case_id", "hart", "variant", "degree", "level", "metric", "completion", "start", "end",
                 "cycles", "log", "line", "revision"]
SUMMARY_FIELDS = ["case_id", "hart", "variant", "degree", "level", "metric", "completion", "rounds",
                  "average_cycles", "minimum_cycles", "maximum_cycles", "spread_cycles",
                  "noopt_over_optimized", "revision"]


def find_catalog(script=__file__):
    directory = Path(script).resolve().parent
    for path in (directory / "cases.tsv", directory.parent / "cases.tsv"):
        if path.is_file():
            return path
    raise ValueError("canonical cases.tsv not found beside the script or in the workload root")


def load_catalog(path):
    with Path(path).open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t")
        if not {"case_id", "degree", "level", "metric"}.issubset(reader.fieldnames or []):
            raise ValueError("performance catalog lacks case_id/degree/level/metric")
        result = {}
        for row in reader:
            if "kind" in row and row["kind"] != "performance":
                continue
            name = row["case_id"]
            if not name or name in result or row["metric"] != METRIC:
                raise ValueError(f"duplicate or invalid performance catalog entry: {name}")
            degree, level = int(row["degree"]), int(row["level"])
            if degree not in (1024, 8192) or level != 4 or not name.endswith(f"_l{level}_n{degree}"):
                raise ValueError(f"inconsistent performance catalog parameters: {name}")
            result[name] = dict(degree=degree, level=level)
    if not result:
        raise ValueError("empty performance catalog")
    return result


def parse_record(line, catalog, revision, path, line_number, hart=None):
    """核对一条完整性能记录；双核入口另外验证整体结果和leader计数。"""
    if "metric=issue_to_done" in line:
        raise ValueError(f"{path}:{line_number}: retired polling metric; IRQ and polling results cannot be mixed")
    match = PATTERN.search(line.strip())
    if match is None:
        raise ValueError(f"{path}:{line_number}: invalid, unverified or incomplete NEWAPI-PERF record")
    name, variant, degree, level, start, end, cycles = match.groups()
    degree, level, start, end, cycles = map(int, (degree, level, start, end, cycles))
    if name not in catalog or catalog[name] != dict(degree=degree, level=level):
        raise ValueError(f"{path}:{line_number}: case/N/level differs from canonical cases.tsv")
    if any(value >= 1 << 64 for value in (start, end, cycles)) or cycles == 0 or \
            ((end - start) & ((1 << 64) - 1)) != cycles:
        raise ValueError(f"{path}:{line_number}: inconsistent unsigned 64-bit cycle endpoints")
    return dict(case_id=name, hart=hart, variant=variant, degree=degree, level=level,
                metric=METRIC, completion=COMPLETION, start=start, end=end, cycles=cycles,
                log=str(path), line=line_number, revision=revision)


def parse(logs, catalog, revision, *, mode="dual", case_id=None):
    if not revision.strip():
        raise ValueError("revision must describe this batch's actual AM/RTL versions")
    if mode == "dual":
        from parse_dual import parse as parse_dual
        result = parse_dual(logs, catalog, revision, case_id=case_id)
        if not result["samples"]:
            raise ValueError("no verified dual performance samples")
        return result["samples"]
    if mode != "single":
        raise ValueError(f"unknown parser mode: {mode}")
    samples = []
    for path in map(Path, logs):
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line_number, line in enumerate(stream, 1):
                if "[DUAL]" in line:
                    raise ValueError(f"{path}:{line_number}: dual log requires --mode dual")
                if MARKER + " " not in line:
                    continue
                samples.append(parse_record(line, catalog, revision, path, line_number))
    if not samples:
        raise ValueError("no verified NEWAPI-PERF samples")
    return samples


def summarize(samples):
    groups = defaultdict(list)
    for row in samples:
        groups[(row["case_id"], row.get("hart"), row["variant"])].append(row)
    result = []
    for name, hart in sorted({key[:2] for key in groups}, key=lambda key: (key[0], str(key[1]))):
        for variant in ("optimized", "noopt", ""):
            group = groups.get((name, hart, variant))
            if not group:
                continue
            metadata = {(r["degree"], r["level"], r["metric"], r["completion"], r["revision"]) for r in group}
            if len(metadata) != 1:
                raise ValueError(f"mixed parameters or revisions in one sample group: {name}/{variant}")
            if any(row["metric"] != METRIC or row["completion"] != COMPLETION for row in group):
                raise ValueError("only real PLIC IRQ completion samples are accepted")
            values = [row["cycles"] for row in group]
            ratio = None
            other = groups.get((name, hart, "noopt"))
            if variant == "optimized" and other:
                other_metadata = {(r["degree"], r["level"], r["metric"], r["completion"], r["revision"]) for r in other}
                if other_metadata != metadata:
                    raise ValueError(f"optimized/noopt comparison has different parameters or revisions: {name}")
                ratio = statistics.mean(row["cycles"] for row in other) / statistics.mean(values)
            result.append(dict(case_id=name, hart=hart, variant=variant, degree=group[0]["degree"],
                               level=group[0]["level"], metric=METRIC, completion=COMPLETION, rounds=len(values),
                               average_cycles=statistics.mean(values), minimum_cycles=min(values),
                               maximum_cycles=max(values), spread_cycles=max(values) - min(values),
                               noopt_over_optimized=ratio, revision=group[0]["revision"]))
    return result


def write_csv(path, rows, fields):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", nargs="+", type=Path)
    parser.add_argument("--output", required=True, type=Path, help="保存samples.csv和summary.csv的新结果目录")
    parser.add_argument("--revision", required=True, help="本批实际AM/RTL版本；不同版本分别运行，不混合平均")
    parser.add_argument("--mode", choices=("dual", "single"), default="dual", help="默认要求双核及leader整体通过")
    parser.add_argument("--case", dest="case_id", help="显式指定单ELF日志的canonical case_id")
    args = parser.parse_args()
    if args.mode == "dual":
        from parse_dual import export
        try:
            result = export(args.logs, find_catalog(), args.revision, args.output, case_id=args.case_id)
        except (ValueError, OSError, csv.Error) as error:
            parser.exit(2, f"dual HPU result parse failed: {error}\n")
        print(f"{len(result['cases'])} complete dual runs, {len(result['samples'])} hart samples, "
              f"{len(result['pairs'])} pair samples")
        if any(row["status"] != "PASS" for row in result["cases"]):
            parser.exit(1, "one or more complete dual runs failed; see cases.csv\n")
        return
    try:
        samples = parse(args.logs, load_catalog(find_catalog()), args.revision, mode="single")
        summary = summarize(samples)
        args.output.mkdir(parents=True, exist_ok=True)
        targets = [args.output / "samples.csv", args.output / "summary.csv"]
        if any(path.exists() for path in targets):
            raise ValueError("output already contains performance results; choose a new output directory")
        write_csv(targets[0], samples, SAMPLE_FIELDS)
        write_csv(targets[1], summary, SUMMARY_FIELDS)
    except (ValueError, OSError, csv.Error) as error:
        parser.exit(2, f"new API performance parse failed: {error}\n")
    pairs = sum(row["noopt_over_optimized"] is not None for row in summary)
    print(f"{len(samples)} verified samples, {len(summary)} case/variant groups, {pairs} paired comparisons")


if __name__ == "__main__":
    main()
