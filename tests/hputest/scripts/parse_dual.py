#!/usr/bin/env python3
"""核对双核UART完整结果；单核PASS绝不等价于双核整体PASS。

默认一个日志对应一个ELF/case，可含该case的多轮执行。旧leader不含case名时，
禁止在同一日志混入不同case。无真实非零计时的用例仅导出结果，不生成性能值。
这里只验证UART协议，不能证明仿真进程exit0；RTL验收还必须检查外部退出状态。
"""

import argparse
from collections import defaultdict
import csv
from pathlib import Path
import re
import statistics

from parse_performance import (COMPLETION, MARKER, METRIC, SAMPLE_FIELDS, SUMMARY_FIELDS,
                               find_catalog, parse_record, summarize, write_csv)


PAIR_METRIC = "release_to_both_irq_done_v1"
PREFIX = re.compile(r"\[DUAL\]\[hart=([01])\] (.*)$")
BOOT = re.compile(r"\[BOOT\] csr=(0x[0-9a-fA-F]+) irq=(\d+) context=(\d+) "
                  r"ddr_stride=(0x[0-9a-fA-F]+)(?: case=(\S+))?$")
RESULT = re.compile(r"\[RESULT\] hart0_rc=(-?\d+) hart1_rc=(-?\d+)"
                    r"(?: hart1_done=(?P<peer_done>[01]))?(?: case=(?P<case>\S+))?$")
FINISH = re.compile(r"\[(PASS|FAIL)\] both_harts_checked=1(?: case=(\S+))?$")
HART_PERF = re.compile(r"\[PERF\] hart=([01]) metric=issue_to_irq_done_v1 cycles=(\d+) verified=1(?: case=(\S+))?$")
PAIR_PERF = re.compile(r"\[PERF\] jobs=2 metric=release_to_both_irq_done_v1 cycles=(\d+) verified=1(?: case=(\S+))?$")
START = re.compile(r"\[HPU\]\[START\] (\S+)(?: .*)?$")
PERF_START = re.compile(r"\[HPU\]\[NEWAPI-PERF\]\[START\] case=(\S+)(?: .*)?$")
PASS = re.compile(r"(?:\[HPU\]\[PASS\] (\S+) rc=0|\[FRONTEND\]\[PASS\] (\S+) outputs=\d+ wait-cycles=\d+)$")
LANE = re.compile(r" lane=([01]) pair_jobs=2$")
# 独立于双核前缀扫描，包括整体PASS之后的模拟器/运行时致命错误。
FATAL = re.compile(r"\bHIT\s+BAD\s+TRAP\b|\bFATAL\b|\bAssertion\s+failed\b|"
                   r"\bAssertion\s+['\"`].*?['\"`]\s+failed\b|"
                   r"\bEXCEEDED\s+MAX\s+CYCLES?\b|\bUnknown\s+trap\s+code:\s*[1-9]\d*\b|"
                   r"\bSegmentation\s+fault\b|\bAborted\s*\(core dumped\)", re.I)
CASE_FIELDS = ["case_id", "round", "status", "hart0_status", "hart1_status", "hart0_rc", "hart1_rc",
               "performance_verified", "log", "line", "revision"]
PAIR_FIELDS = ["case_id", "variant", "degree", "level", "jobs", "metric", "completion", "cycles",
               "log", "line", "revision"]
PAIR_SUMMARY_FIELDS = ["case_id", "variant", "degree", "level", "jobs", "metric", "completion", "rounds",
                       "average_cycles", "minimum_cycles", "maximum_cycles", "spread_cycles",
                       "noopt_over_optimized", "revision"]
UINT64_LIMIT = 1 << 64


def load_catalog(path):
    """读取全部组，不把非07的degree=0等非FHE参数当作性能参数。"""
    with Path(path).open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t")
        if not {"case_id", "degree", "level", "kind"}.issubset(reader.fieldnames or []):
            raise ValueError("dual catalog lacks case_id/degree/level/kind")
        result = {}
        for row in reader:
            name = row["case_id"]
            if not re.fullmatch(r"\d\d_\d\d_[A-Za-z0-9_]+", name) or name in result:
                raise ValueError(f"duplicate or invalid case in catalog: {name}")
            result[name] = dict(degree=int(row["degree"]), level=int(row["level"]), kind=row["kind"])
    if not result:
        raise ValueError("empty dual catalog")
    return result


def _case_name(token, catalog):
    name = Path(token.replace("\\", "/")).stem
    if name not in catalog:
        raise ValueError(f"unknown case in canonical catalog: {token}")
    return name


def _new_run():
    return dict(boot={}, started={}, passed={}, failures=set(), perf={}, hart_cycles={}, pair=None, result=None)


def parse(logs, catalog, revision, *, case_id=None):
    if not revision.strip():
        raise ValueError("revision must describe this batch's actual AM/RTL versions")
    if case_id is not None and case_id not in catalog:
        raise ValueError(f"unknown explicit case: {case_id}")
    output = dict(cases=[], samples=[], pairs=[])
    performance_catalog = {name: {key: row[key] for key in ("degree", "level")}
                           for name, row in catalog.items()}
    rounds = defaultdict(int)
    for path in map(Path, logs):
        run = _new_run()
        names = set()
        legacy_leader = False
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line_number, line in enumerate(stream, 1):
                try:
                    if FATAL.search(line):
                        raise ValueError("fatal simulator/runtime record; UART PASS cannot override it")
                    match = PREFIX.search(line.strip())
                    if match is None:
                        if "[DUAL]" in line:
                            raise ValueError("invalid or unsupported dual hart prefix")
                        if any(marker in line for marker in (MARKER, "[FRONTEND][PASS]", "[HPU][PASS]", "[HPU][START]")):
                            raise ValueError("unprefixed single-hart record in dual log")
                        continue
                    hart, payload = int(match[1]), match[2]
                    boot = BOOT.fullmatch(payload)
                    if boot:
                        if hart in run["boot"]:
                            raise ValueError("duplicate BOOT for one hart in the same dual run")
                        actual = (int(boot[1], 16), int(boot[2]), int(boot[3]), int(boot[4], 16))
                        expected = (0x08000000 + hart * 0x1000, 257 + hart, 1 + 2 * hart, 0x04000000)
                        if actual != expected:
                            raise ValueError("BOOT CSR/IRQ source/context/DDR stride differs from hart identity")
                        name = _case_name(boot[5], catalog) if boot[5] else None
                        if case_id is not None and name is not None and name != case_id:
                            raise ValueError("BOOT case differs from explicit --case")
                        run["boot"][hart] = name
                        continue
                    if payload.startswith("[BOOT]"):
                        raise ValueError("malformed BOOT identity record")
                    start = START.fullmatch(payload) or PERF_START.fullmatch(payload)
                    passed = PASS.fullmatch(payload)
                    if start or passed:
                        token = start[1] if start else next(value for value in passed.groups() if value is not None)
                        name = _case_name(token, catalog)
                        if case_id is not None and name != case_id:
                            raise ValueError("case differs from explicit --case")
                        names.add(name)
                        if start:
                            if hart not in run["boot"]:
                                raise ValueError("case START is missing this hart's BOOT")
                            if run["boot"][hart] not in (None, name):
                                raise ValueError("BOOT case differs from this hart's started case")
                            if hart in run["started"]:
                                raise ValueError("duplicate START or truncated previous dual run")
                            run["started"][hart] = name
                        else:
                            if run["started"].get(hart) != name or hart in run["passed"]:
                                raise ValueError("PASS without matching unique per-hart START")
                            run["passed"][hart] = name
                        continue
                    if MARKER + " " in payload:
                        if hart in run["perf"]:
                            raise ValueError("duplicate per-hart NEWAPI-PERF")
                        lane = LANE.search(payload)
                        if lane:
                            if int(lane[1]) != hart:
                                raise ValueError("NEWAPI-PERF lane differs from enclosing dual hart")
                            payload = payload[:lane.start()]
                        elif "lane=" in payload or "pair_jobs=" in payload:
                            raise ValueError("invalid NEWAPI-PERF lane/pair_jobs metadata")
                        row = parse_record(payload, performance_catalog, revision, path, line_number, hart)
                        if run["started"].get(hart) != row["case_id"] or hart in run["passed"]:
                            raise ValueError("NEWAPI-PERF outside its started, not-yet-passed case")
                        run["perf"][hart] = row
                        continue
                    result = RESULT.fullmatch(payload)
                    finish = FINISH.fullmatch(payload)
                    measured_hart = HART_PERF.fullmatch(payload)
                    pair = PAIR_PERF.fullmatch(payload)
                    if result or finish or measured_hart or pair:
                        if hart != 0:
                            raise ValueError("only leader hart0 may emit aggregate results")
                        if result:
                            if run["result"] is not None:
                                raise ValueError("duplicate leader RESULT")
                            if result["peer_done"] == "0":
                                raise ValueError("leader RESULT reports hart1_done=0; incomplete peer")
                            run["result"] = (int(result[1]), int(result[2]))
                            if result["case"]:
                                if set(run["started"].values()) != {_case_name(result["case"], catalog)}:
                                    raise ValueError("leader RESULT case differs from per-hart case")
                            else:
                                legacy_leader = True
                            continue
                        if measured_hart or pair:
                            if run["result"] is None:
                                raise ValueError("leader PERF precedes RESULT")
                            declared_case = measured_hart[3] if measured_hart else pair[2]
                            if declared_case:
                                if set(run["started"].values()) != {_case_name(declared_case, catalog)}:
                                    raise ValueError("leader PERF case differs from per-hart case")
                            else:
                                legacy_leader = True
                            cycles = int(measured_hart[2] if measured_hart else pair[1])
                            if cycles >= UINT64_LIMIT:
                                raise ValueError("leader cycles outside unsigned 64-bit range")
                            if measured_hart:
                                target = int(measured_hart[1])
                                if target in run["hart_cycles"]:
                                    raise ValueError("duplicate leader per-hart PERF")
                                run["hart_cycles"][target] = cycles
                            else:
                                if run["pair"] is not None:
                                    raise ValueError("duplicate leader pair PERF")
                                run["pair"] = (cycles, line_number)
                            continue
                        if set(run["boot"]) != {0, 1}:
                            raise ValueError("overall result requires unique BOOT records from both harts")
                        if set(run["started"]) != {0, 1} or len(set(run["started"].values())) != 1:
                            raise ValueError("overall result requires both harts running the same case")
                        name = run["started"][0]
                        if finish[2] and _case_name(finish[2], catalog) != name:
                            raise ValueError("leader final case differs from per-hart case")
                        if not finish[2]:
                            legacy_leader = True
                        if run["result"] is None:
                            raise ValueError("overall result is missing leader RESULT")
                        successful = finish[1] == "PASS"
                        if successful and (run["result"] != (0, 0) or set(run["passed"]) != {0, 1} or run["failures"]):
                            raise ValueError("leader PASS contradicts per-hart PASS/return codes/failures")
                        if not successful and run["result"] == (0, 0):
                            raise ValueError("leader FAIL contradicts zero per-hart return codes")
                        is_performance = catalog[name].get("kind", "performance" if name.startswith("07_") else "") == "performance"
                        has_metrics = bool(run["hart_cycles"] or run["pair"] or run["perf"])
                        valid_metrics = False
                        if has_metrics:
                            if not successful:
                                raise ValueError("failed dual run cannot contain verified performance")
                            if set(run["hart_cycles"]) != {0, 1} or run["pair"] is None:
                                raise ValueError("incomplete leader per-hart/pair PERF triplet")
                            valid_metrics = all(run["hart_cycles"].values()) and run["pair"][0] > 0
                        if successful and is_performance:
                            if not valid_metrics or set(run["perf"]) != {0, 1}:
                                raise ValueError("07 requires both NEWAPI-PERF endpoints and nonzero leader PERF triplet")
                            variants = {row["variant"] for row in run["perf"].values()}
                            if len(variants) != 1:
                                raise ValueError("different optimization variants on the two harts")
                            if any(run["perf"][i]["cycles"] != run["hart_cycles"][i] for i in (0, 1)):
                                raise ValueError("leader cycles differ from per-hart NEWAPI-PERF")
                        elif run["perf"]:
                            raise ValueError("NEWAPI-PERF for a non-performance catalog case")
                        if valid_metrics:
                            variant = run["perf"][0]["variant"] if is_performance else ""
                            for i in (0, 1):
                                output["samples"].append(run["perf"][i] if is_performance else dict(
                                    case_id=name, hart=i, variant=variant, degree=catalog[name]["degree"],
                                    level=catalog[name]["level"], metric=METRIC, completion=COMPLETION,
                                    start=None, end=None, cycles=run["hart_cycles"][i], log=str(path),
                                    line=line_number, revision=revision))
                            output["pairs"].append(dict(case_id=name, variant=variant, degree=catalog[name]["degree"],
                                level=catalog[name]["level"], jobs=2, metric=PAIR_METRIC, completion=COMPLETION,
                                cycles=run["pair"][0], log=str(path), line=run["pair"][1], revision=revision))
                        rounds[name] += 1
                        output["cases"].append(dict(case_id=name, round=rounds[name], status=finish[1],
                            hart0_status="PASS" if 0 in run["passed"] else "FAIL",
                            hart1_status="PASS" if 1 in run["passed"] else "FAIL",
                            hart0_rc=run["result"][0], hart1_rc=run["result"][1],
                            performance_verified=int(bool(valid_metrics)), log=str(path), line=line_number,
                            revision=revision))
                        run = _new_run()
                        continue
                    if payload.startswith(("[RESULT]", "[PERF]", "[PASS] both_harts_checked", "[FAIL] both_harts_checked")):
                        raise ValueError("malformed, unverified or incompatible aggregate record")
                    if "[FAIL]" in payload or "-FAIL]" in payload:
                        run["failures"].add(hart)
                except ValueError as error:
                    raise ValueError(f"{path}:{line_number}: {error}") from error
        if any(run.values()):
            raise ValueError(f"{path}: incomplete dual run; missing leader overall result")
        if legacy_leader and len(names) > 1:
            raise ValueError(f"{path}: legacy leader lacks case ID; only one unique case per log is allowed")
    if not output["cases"]:
        raise ValueError("no complete dual runs with leader overall result")
    return output


def summarize_pairs(pairs):
    """pair共享计时单独汇总，不与任一hart或二者cycle之和混算。"""
    groups = defaultdict(list)
    for row in pairs:
        groups[(row["case_id"], row["variant"])].append(row)
    result = []
    for (name, variant), group in sorted(groups.items()):
        metadata = {(r["degree"], r["level"], r["jobs"], r["metric"], r["completion"], r["revision"]) for r in group}
        if len(metadata) != 1 or any(r["metric"] != PAIR_METRIC or r["jobs"] != 2 for r in group):
            raise ValueError(f"mixed or invalid pair metadata: {name}/{variant}")
        values = [row["cycles"] for row in group]
        other = groups.get((name, "noopt"))
        ratio = None
        if variant == "optimized" and other:
            if {(r["degree"], r["level"], r["jobs"], r["metric"], r["completion"], r["revision"]) for r in other} != metadata:
                raise ValueError(f"optimized/noopt pair parameters or revisions differ: {name}")
            ratio = statistics.mean(row["cycles"] for row in other) / statistics.mean(values)
        result.append(dict(case_id=name, variant=variant, degree=group[0]["degree"], level=group[0]["level"],
            jobs=2, metric=PAIR_METRIC, completion=COMPLETION, rounds=len(values), average_cycles=statistics.mean(values),
            minimum_cycles=min(values), maximum_cycles=max(values), spread_cycles=max(values) - min(values),
            noopt_over_optimized=ratio, revision=group[0]["revision"]))
    return result


def export(logs, catalog_path, revision, output, *, case_id=None):
    result = parse(logs, load_catalog(catalog_path), revision, case_id=case_id)
    tables = [("cases.csv", result["cases"], CASE_FIELDS),
              ("samples.csv", result["samples"], SAMPLE_FIELDS),
              ("summary.csv", summarize(result["samples"]), SUMMARY_FIELDS),
              ("pairs.csv", result["pairs"], PAIR_FIELDS),
              ("pair_summary.csv", summarize_pairs(result["pairs"]), PAIR_SUMMARY_FIELDS)]
    output = Path(output)
    if any((output / name).exists() for name, _, _ in tables):
        raise ValueError("output already contains dual results; choose a new output directory")
    output.mkdir(parents=True, exist_ok=True)
    for name, rows, fields in tables:
        write_csv(output / name, rows, fields)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", nargs="+", type=Path)
    parser.add_argument("--case", dest="case_id", help="一个ELF的canonical case_id；日志中两核必须一致")
    parser.add_argument("--catalog", type=Path, default=None)
    parser.add_argument("--revision", required=True, help="本批实际AM/RTL版本")
    parser.add_argument("--output", type=Path, required=True)
    parser.epilog = "UART协议成功不证明仿真进程exit0；RTL通过还需外部退出状态及环境验收。"
    args = parser.parse_args()
    try:
        result = export(args.logs, args.catalog or find_catalog(), args.revision, args.output, case_id=args.case_id)
    except (OSError, ValueError, csv.Error) as error:
        parser.exit(2, f"dual HPU result parse failed: {error}\n")
    passed = sum(row["status"] == "PASS" for row in result["cases"])
    print(f"{passed}/{len(result['cases'])} dual runs PASS; {len(result['samples'])} hart samples, "
          f"{len(result['pairs'])} pair samples")
    if passed != len(result["cases"]):
        parser.exit(1, "one or more complete dual runs failed; see cases.csv\n")


if __name__ == "__main__":
    main()
