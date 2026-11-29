import argparse
import collections
import gzip
import json
import shutil
import statistics
from pathlib import Path

from artifacts import digest, output_directory, write_json
from reference import verify


def read(path):
    return json.loads(path.read_text())


def compress_rows(path, rows):
    with path.open("wb") as out:
        with gzip.GzipFile(filename="", fileobj=out, mode="wb", mtime=0) as zipped:
            for row in rows:
                text = json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False)
                zipped.write((text+"\n").encode())


def aggregate(rows):
    keys = ("eligible","usable","correct","wrong","wrong_pre","wrong_post","stale","unavailable",
            "one_sided","absent","abs_spread_error")
    total = {k:sum(row[k] for row in rows) for k in keys}
    n, v = total["eligible"], total["usable"]
    if n != v + sum(total[k] for k in ("stale","unavailable","one_sided","absent")):
        raise ValueError("scores do not partition eligible observations")
    runs = {r["schedule_sha256"]:r for r in rows}
    successes = [e["recovery_ns"] for r in rows for e in r["episodes"] if e["recovery_ns"] is not None]
    total.update(coverage=v/n, incorrect_valid=total["wrong"]/n,
                 spread_mae_cents=total["abs_spread_error"]/v/100 if v else None,
                 schedules=len(runs), failed_runs=sum(r["failures"] > 0 for r in runs.values()),
                 repaired_runs=sum(r["repairs"] > 0 for r in runs.values()),
                 peak_holdback_bytes=max(r["peak_holdback_bytes"] for r in runs.values()),
                 observed_correct_recoveries=len(successes),
                 median_recovery_ns=statistics.median(successes) if successes else None)
    return total


def summarize(rows):
    by_policy = collections.defaultdict(list)
    by_seed = collections.defaultdict(list)
    for r in rows:
        if r["scenario"] != "loss":
            continue
        by_policy[r["session"],r["policy"]].append(r)
        by_seed[r["session"],r["window"],r["burst"],r["seed"],r["policy"]].append(r)
    summary = [dict(session=s, policy=p, **aggregate(group)) for (s,p),group in sorted(by_policy.items())]
    paired = collections.defaultdict(list)
    for (session, window, burst, seed, policy), group in by_seed.items():
        if policy != "recover":
            continue
        index = session, window, burst, seed
        recover = aggregate(group)
        skip, stop = [aggregate(by_seed[(*index,p)]) for p in ("skip","stop")]
        paired[session,window,burst].append((100*(skip["incorrect_valid"]-recover["incorrect_valid"]),
                                             100*(recover["coverage"]-stop["coverage"])))
    differences = []
    for (session,window,burst), observations in sorted(paired.items()):
        reduction, gain = zip(*observations)
        def describe(x):
            return dict(median=statistics.median(x),minimum=min(x),maximum=max(x))
        differences.append(dict(session=session,window=window,burst=burst,seeds=len(observations),
                                incorrect_valid_reduction_pp=describe(reduction),coverage_gain_pp=describe(gain)))
    return dict(primary=summary, paired_differences=differences)


def comparable(row):
    return {k:v for k,v in row.items() if k != "binary_sha256"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--build", type=Path, default=Path(__file__).resolve().parents[1]/"build")
    parser.add_argument("--studies", nargs="+", type=Path, required=True)
    parser.add_argument("--repeats", nargs="+", type=Path, required=True)
    parser.add_argument("--extractions", nargs="+", type=Path, required=True)
    parser.add_argument("--episode", type=Path, required=True)
    parser.add_argument("--perf", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--file-bench", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    rows, plans, designs = [], [], []
    for study, repeat in zip(args.studies, args.repeats, strict=True):
        for window in sorted(path for path in study.iterdir() if (path/"scores.json").is_file()):
            data = read(window/"scores.json")
            again = read(repeat/window.name/"scores.json")
            if not data or list(map(comparable,data)) != list(map(comparable,again)):
                raise ValueError(f"repeat disagrees at {window}")
            control = read(window/"clean/summary.json")
            cases = collections.defaultdict(list)
            for row in data:
                cases[row["schedule_sha256"],row["symbol"]].append(row)
                if (row["policy"] == "recover" and row["final_validity"] == "valid"
                        and row["expected"] == control["expected"] and row["state_sha256"] != control["state_sha256"]):
                    raise ValueError("caught-up recovery disagrees with the clean final state")
            for group in cases.values():
                if {r["policy"] for r in group} != {"skip","stop","recover"} or len(group) != 3:
                    raise ValueError("incomplete paired policies")
                if len({(r["eligible"],r["wrong_pre"]) for r in group}) != 1:
                    raise ValueError("paired policies disagree before detection or on clean eligibility")
            for path in sorted(window.glob("*/schedule.json")):
                if path.parent.name != "clean":
                    plan = read(path)
                    if plan != read(repeat/window.name/path.parent.name/"schedule.json"):
                        raise ValueError("realized schedule changed")
                    plans.append(plan)
            designs.append(read(window/"design.json"))
            rows.extend(data)
    summary = summarize(rows)
    if len(designs) != 4 or len(plans) != 264 or len(rows) != 1584:
        raise ValueError("release requires both symbols, four windows, 240 seeded and 24 diagnostic schedules")
    if any(g["seeds"] != 20 for g in summary["paired_differences"]):
        raise ValueError("incomplete paired seed group")
    with output_directory(args.out) as out:
        write_json(out/"study.json", summary | dict(reproduced_rows=len(rows), realized_schedules=len(plans),
                                                    designs=designs))
        compress_rows(out/"scores.jsonl.gz", rows)
        compress_rows(out/"schedules.jsonl.gz", plans)
        sources = [read(p/"extraction.json") for p in args.extractions]
        write_json(out/"sources.json", sources)
        event = read(args.episode/"event.json")
        checks = []
        for root, audit in zip(args.extractions, sources, strict=True):
            trace = root/"selected.trace"
            if digest(trace) != audit["trace_sha256"]:
                raise ValueError("reference-check trace digest mismatch")
            settings = [(1,512)]
            if audit["trace_sha256"] == event["trace_sha256"]:
                settings.append((max(1,event["sequence"] - 64),128))
            for start, count in settings:
                result = verify(args.build.resolve()/"replay-core", trace, count, 100000, start)
                checks.append(result | dict(session=audit["session"], trace_sha256=audit["trace_sha256"]))
        write_json(out/"verification.json", dict(reference=checks, repeat_rows=len(rows),
                                               repeat_fields="all policy/symbol fields except binary_sha256",
                                               state_schema="ascending locate, order ID and price levels; next sequence and trading state"))
        write_json(out/"benchmarks.json", dict(paired=read(args.perf/"comparison.json"),
                                               file=read(args.file_bench/"summary.json"),
                                               profile=read(args.profile/"type-cost.json"),
                                               raw_latency_sha256={str(p.relative_to(args.perf)):digest(p)
                                                                   for p in sorted(args.perf.glob("latency-*/latency-ns.txt"))}))
        shutil.copyfile(args.episode/"episode.png", out/"episode.png")
        write_json(out/"episode.json", read(args.episode/"event.json") | {"schedule":read(args.episode/"schedule.json")})
    print(f"{len(rows)} reproducible policy/symbol scores across {len(plans)} schedules")


if __name__ == "__main__":
    main()
