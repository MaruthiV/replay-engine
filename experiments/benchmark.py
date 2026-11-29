import collections
import json
import platform
import statistics
import subprocess

from artifacts import digest, frame_fixture, output_directory, records, write_json


def latency_profile(trace, raw):
    counts = collections.Counter()
    duration = collections.Counter()
    with raw.open() as timings:
        for (_, payload), ns in zip(records(trace), timings, strict=True):
            kind = chr(payload[0])
            counts[kind] += 1
            duration[kind] += int(ns)
    total = sum(duration.values())
    return {kind:dict(count=counts[kind], ns=ns, fraction=ns/total if total else None)
            for kind, ns in sorted(duration.items())}


def benchmark(core, args, manifest, audit):
    if args.repetitions < 1:
        raise ValueError("choose at least one repetition")
    symbols = manifest["symbols"]
    spec = manifest["source"]
    with output_directory(args.out) as work:
        source = args.archive or args.manifest.parent / spec["path"]
        if args.mode == "file":
            if digest(source) != audit["source_sha256"]:
                raise ValueError("benchmark input does not match extracted source")
            if spec["format"] == "hex-frames":
                archive = work / "fixture.gz"
                frame_fixture(source, archive)
                source = archive
        else:
            source = args.trace
        rows = []
        state_hash = None
        for repeat in range(args.repetitions + 1):
            run = work / ("warmup" if repeat == 0 else f"rep-{repeat}")
            run.mkdir()
            outcome = subprocess.run([core, "bench", args.mode, source, run,
                                      "allow-close" if spec.get("allow_missing_terminator") else "strict", *symbols],
                                     check=True, text=True, stdout=subprocess.PIPE)
            row = json.loads(outcome.stdout)
            row["state_sha256"] = digest(run/"state.json")
            if state_hash is not None and row["state_sha256"] != state_hash:
                raise ValueError("benchmark final state changed between repetitions")
            state_hash = row["state_sha256"]
            row["events_per_second"] = row["retained_events"] * 1e9 / row["elapsed_ns"]
            write_json(run/"timing.json", row)
            if repeat:
                rows.append(row)
        cpu = args.cpu or platform.processor()
        if not args.cpu and platform.system() == "Darwin":
            model = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], text=True, capture_output=True)
            if model.returncode == 0:
                cpu = model.stdout.strip()
        report = dict(mode=args.mode, cpu=cpu, platform=platform.platform(), machine=platform.machine(),
                      build=(core.parent/"build-info.txt").read_text().strip(),
                      binary_sha256=digest(core), trace_sha256=audit["trace_sha256"], source_sha256=audit["source_sha256"],
                      repetitions=args.repetitions, warmup=1, cache="one untimed process run, OS caches retained",
                      clock="std::chrono::steady_clock", quote_extraction=False, event_mix=audit["types"],
                      state_sha256=state_hash, runs=rows,
                      median_events_per_second=statistics.median(r["events_per_second"] for r in rows))
        if args.mode == "latency":
            write_json(work/"type-cost.json", latency_profile(args.trace, work/"rep-1/latency-ns.txt"))
        write_json(work/"summary.json", report)
    return report
