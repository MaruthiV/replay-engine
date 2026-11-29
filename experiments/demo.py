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


if __name__ == "__main__":
    main()
