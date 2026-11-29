import argparse
import json
import platform
import statistics
import subprocess
from pathlib import Path

from artifacts import digest, load_manifest, output_directory, verify_trace, write_json


def main():
    parser = argparse.ArgumentParser()
    for arg in ("baseline", "candidate", "manifest", "trace", "out"):
        parser.add_argument("--"+arg, type=Path, required=True)
    parser.add_argument("--cpu", required=True)
    parser.add_argument("--pairs", type=int, default=7)
    args = parser.parse_args()
    if args.pairs < 5:
        parser.error("use at least five paired repetitions")
    manifest = load_manifest(args.manifest)
    audit = verify_trace(args.trace, manifest)
    builds = {"baseline":args.baseline.resolve(), "candidate":args.candidate.resolve()}
    with output_directory(args.out) as work:
        rows = []
        state_hash = None
        for mode in ("predecoded", "latency"):
            for pair in range(args.pairs + 1):
                order = ["baseline","candidate"] if pair % 2 else ["candidate","baseline"]
                for label in order:
                    run = work/f"{mode}-{pair}-{label}"
                    run.mkdir()
                    core = builds[label]/"replay-core"
                    answer = subprocess.run([core, "bench", mode, args.trace, run, "strict", *manifest["symbols"]],
                                            stdout=subprocess.PIPE, check=True, text=True)
                    row = json.loads(answer.stdout)
                    row.update(variant=label, pair=pair, state_sha256=digest(run/"state.json"))
                    row["events_per_second"] = row["retained_events"] * 1e9 / row["elapsed_ns"]
                    if state_hash and row["state_sha256"] != state_hash:
                        raise ValueError("variants produced different final orders or levels")
                    state_hash = row["state_sha256"]
                    if pair:
                        rows.append(row)
        ratios = []
        for pair in range(1,args.pairs+1):
            rates = {r["variant"]:r["events_per_second"] for r in rows if r["pair"]==pair and r["mode"]=="predecoded"}
            ratios.append(rates["candidate"]/rates["baseline"])
        report = dict(cpu=args.cpu, platform=platform.platform(), trace_sha256=audit["trace_sha256"],
                      source_sha256=audit["source_sha256"], state_sha256=state_hash, pairs=args.pairs,
                      order="one warm-up pair per mode; alternating baseline and candidate",
                      quote_extraction=False, clock="std::chrono::steady_clock", event_mix=audit["types"],
                      builds={k:{"binary_sha256":digest(v/"replay-core"),"flags":(v/"build-info.txt").read_text().strip()}
                              for k,v in builds.items()}, throughput_ratios=ratios,
                      median_ratio=statistics.median(ratios), runs=rows)
        write_json(work/"comparison.json", report)
        print(json.dumps({"median_ratio":report["median_ratio"], "ratios":ratios}))


if __name__ == "__main__":
    main()
