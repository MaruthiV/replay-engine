import argparse
import json
import tempfile
from pathlib import Path

from artifacts import digest, load_manifest, output_directory, verify_trace, write_json
from scenarios import fingerprint, packets, run_policy, schedule
from scoring import eligible, quote_series, read_rows, score


def study_window(core, manifest, audit, trace, window, directory):
    directory.mkdir(parents=True, exist_ok=True)
    identity = dict(version=1, binary_sha256=digest(core), manifest_sha256=fingerprint(manifest),
                    trace_sha256=audit["trace_sha256"], window=window,
                    driver_sha256=fingerprint({name:digest(Path(__file__).with_name(name)) for name in
                                               ("run_study.py", "scenarios.py", "scoring.py", "artifacts.py")}))
    lock = directory/"design.json"
    if lock.exists() and json.loads(lock.read_text()) != identity:
        raise ValueError(f"incompatible prior study at {directory}")
    write_json(lock, identity)
    available = packets(core, manifest, audit, trace, window)
    plans = [schedule(manifest, audit, window, available, "loss", seed, burst)
             for burst in manifest["burst_sizes"] for seed in manifest["seeds"]]
    plans.extend(schedule(manifest, audit, window, available, scenario)
                 for scenario in ["overlap", "reorder", "second-gap", "outage", "tail", "silent-tail"])
    clean_dir = directory/"clean"
    if not clean_dir.exists():
        run_policy(core, manifest, audit, trace, plans[0], "clean", clean_dir)
    clean_quotes = quote_series(clean_dir)
    if manifest.get("tick_price4"):
        for series in clean_quotes.values():
            if any(min(row["bid"][0], row["ask"][0]) < 10000 or row["bid"][0] % manifest["tick_price4"]
                   or row["ask"][0] % manifest["tick_price4"] for row in series if eligible(row)):
                raise ValueError("eligible displayed prices do not support the declared tick")
    all_rows = []
    for plan in plans:
        key = f"{plan['scenario']}-{plan['burst']}-{plan['seed']:02d}"
        case = directory/key
        if not case.exists():
            with output_directory(case) as work:
                write_json(work/"schedule.json", plan)
                rows = []
                for policy in ["skip", "stop", "recover"]:
                    with tempfile.TemporaryDirectory(dir=work) as scratch:
                        output = Path(scratch)/policy
                        result = run_policy(core, manifest, audit, trace, plan, policy, output)
                        if policy == "recover":
                            log = list(read_rows(output/"gaps.jsonl"))
                            kinds = {r["kind"] for r in log}
                            if plan["scenario"] == "second-gap" and "additional_gap" not in kinds:
                                raise ValueError("second hole did not arrive during the first repair")
                            if plan["scenario"] == "tail" and "detected" not in kinds:
                                raise ValueError("final heartbeat did not expose the tail")
                            if plan["scenario"] == "silent-tail" and "detected" in kinds:
                                raise ValueError("receiver detected an unobservable tail")
                        scores = score(clean_dir, output, manifest, plan, clean_quotes=clean_quotes)
                        for row in scores:
                            if not row["eligible"]:
                                raise ValueError("empty eligibility mask")
                            rows.append(result | row | dict(window=window, burst=plan["burst"],
                                                            quotes_sha256=digest(output/"quotes.jsonl"),
                                                            gaps_sha256=digest(output/"gaps.jsonl")))
                write_json(work/"scores.json", rows)
        saved = json.loads((case/"schedule.json").read_text())
        if fingerprint(saved) != fingerprint(plan):
            raise ValueError("saved schedule changed")
        all_rows.extend(json.loads((case/"scores.json").read_text()))
    write_json(directory/"scores.json", all_rows)
    return len(all_rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument("--build", type=Path, default=Path(__file__).resolve().parents[1]/"build")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--window")
    args = parser.parse_args()
    manifest = load_manifest(args.manifest)
    audit = verify_trace(args.trace, manifest)
    windows = [args.window] if args.window else list(manifest["windows"])
    for window in windows:
        count = study_window(args.build.resolve()/"replay-core", manifest, audit, args.trace, window, args.out/window)
        print(f"{manifest['session']} {window}: {count} paired policy/symbol rows", flush=True)


if __name__ == "__main__":
    main()
