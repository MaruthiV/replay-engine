import argparse
import json
import subprocess
import tempfile
from pathlib import Path

from artifacts import load_manifest, verify_trace
from scenarios import packets, run_policy, schedule
from scoring import score

ROOT = Path(__file__).resolve().parents[1]


def run(binary, directory):
    source = ROOT / "examples/fixture.json"
    manifest = load_manifest(source)
    extraction = directory / "extract"
    subprocess.run([binary.with_name("market-replay"), "extract", "--manifest", source, "--out", extraction],
                   check=True, stdout=subprocess.DEVNULL)
    trace = extraction / "selected.trace"
    audit = verify_trace(trace, manifest)
    available = packets(binary, manifest, audit, trace, "demo")
    plan = schedule(manifest, audit, "demo", available, "fixture")
    expected = json.loads((ROOT / "fixtures/missing-delete.expected.json").read_text())
    print("policy   usable   wrong   consumer samples at 0, 10, 20, 30, 40 ms")
    for policy in ["clean","skip","stop","recover"]:
        report = run_policy(binary, manifest, audit, trace, plan, policy, directory / policy)
        row, = score(directory / "clean", directory / policy, manifest, plan, detail=True)
        if row["grid"] != expected[policy]:
            raise ValueError(f"{policy} disagrees with known timeline: {row}")
        print(f"{policy:7s}  {row['usable']}/5      {row['wrong']}/5     {'  '.join(row['grid'])}")
    clean_state = (directory / "clean/state.json").read_bytes()
    if clean_state != (directory / "recover/state.json").read_bytes():
        raise ValueError("repaired book disagrees with clean replay")
    print(f"repair at 40 ms, full-state SHA-256 {report['state_sha256']}")
    print("bid 99.98 × 50, ask 100.04 × 75")


def recorded_episode(path):
    event = json.loads(path.read_text())
    onset = event["packet"][2]
    before = (event["prior_ask"][0] - event["prior_bid"][0]) / 100
    after = (event["new_ask"][0] - event["new_bid"][0]) / 100
    detect_ms = (event["detection_ns"] - onset) / 1e6
    repair_ms = (event["repaired_ns"] - event["detection_ns"]) / 1e6
    execution = f"{event['executed_shares']}-share execution" if "executed_shares" in event else "execution"
    repair = event.get("repair")
    catchup = f"{repair['messages_replayed']} messages applied in order" if repair else "repair complete"
    print(f"Recorded December 2019 {event['symbol']} episode, file ordinal {event['ordinal']:,} (simulated time)")
    print(f"  0.000 ms   dropped {event['packet'][1]}-message packet due ({execution})")
    print(f"             clean spread {after:g}¢, previous spread {before:g}¢")
    print(f"{detect_ms:7.3f} ms   gap detected, quotes marked stale")
    print(f"{detect_ms + repair_ms:7.3f} ms   {catchup}, quotes valid again")
    if event.get("skip_ask_at_return"):
        price, shares = event["returned_ask"]
        skip_price, skip_shares = event["skip_ask_at_return"]
        print(f"             best ask: clean and recovered ${price/10000:.2f} × {shares}, skip ${skip_price/10000:.2f} × {skip_shares}")
    if event["clean_state"] != event["recovered_state"]:
        raise ValueError("recorded clean and recovered final states differ")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--build", type=Path, default=ROOT/"build")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    subprocess.run(["cmake", "-S", ROOT, "-B", args.build, "-DCMAKE_BUILD_TYPE=Release"], check=True)
    subprocess.run(["cmake", "--build", args.build, "--parallel", "4"], check=True)
    binary = args.build.resolve()/"replay-core"
    if args.out:
        args.out.mkdir(parents=True, exist_ok=False)
        run(binary, args.out)
    else:
        with tempfile.TemporaryDirectory() as scratch:
            run(binary, Path(scratch))
    episode = ROOT/"results/episode.json"
    if episode.is_file():
        recorded_episode(episode)


if __name__ == "__main__":
    main()
