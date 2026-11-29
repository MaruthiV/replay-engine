import argparse
import json
import hashlib
import subprocess
import sys
from pathlib import Path

from artifacts import digest, frame_fixture, load_manifest, output_directory, verify_trace, write_json
from benchmark import benchmark
from reference import verify
from scenarios import packets, run_policy, schedule


def extract(core, args, manifest):
    source_spec = manifest["source"]
    source = args.archive or args.manifest.parent / source_spec["path"]
    streaming = str(source) == "-"
    if streaming and source_spec["format"] != "binaryfile-gzip":
        raise ValueError("stdin requires a gzip BinaryFILE source")
    with output_directory(args.out) as work:
        trace = work / "selected.trace"
        mode = "allow-close" if source_spec.get("allow_missing_terminator") else "strict"
        publisher_md5 = source_spec.get("publisher_md5")
        if streaming:
            sha = hashlib.sha256()
            md5 = hashlib.md5() if publisher_md5 else None
            size = 0
            with subprocess.Popen([core, "extract", "/dev/stdin", trace, mode, *manifest["symbols"]],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as native:
                try:
                    for block in iter(lambda: sys.stdin.buffer.read(1024 * 1024), b""):
                        native.stdin.write(block)
                        sha.update(block)
                        if md5:
                            md5.update(block)
                        size += len(block)
                    native.stdin.close()
                    body = native.stdout.read()
                    if native.wait():
                        raise ValueError("streaming extraction failed")
                finally:
                    if native.poll() is None:
                        native.kill()
            source_hash = sha.hexdigest()
            if md5 and md5.hexdigest() != publisher_md5:
                raise ValueError("publisher MD5 mismatch")
            audit = json.loads(body)
        else:
            before = source.stat()
            size = before.st_size
            if source_spec.get("bytes") is not None and size != source_spec["bytes"]:
                raise ValueError(f"archive size mismatch at {source}")
            source_hash = digest(source)
            if publisher_md5 and digest(source, "md5") != publisher_md5:
                raise ValueError("publisher MD5 mismatch")
            archive = source
            if source_spec["format"] == "hex-frames":
                archive = work / "fixture.gz"
                frame_fixture(source, archive)
            elif source_spec["format"] != "binaryfile-gzip":
                raise ValueError("unknown input format")
            result = subprocess.run([core, "extract", archive, trace, mode, *manifest["symbols"]],
                                    check=True, text=True, stdout=subprocess.PIPE)
            audit = json.loads(result.stdout)
            after = source.stat()
            if (before.st_ino, size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                raise ValueError("source changed during extraction")
            if archive != source:
                archive.unlink()
        if source_spec.get("bytes") is not None and size != source_spec["bytes"]:
            raise ValueError(f"archive size mismatch at {source}")
        if source_spec.get("sha256") and source_hash != source_spec["sha256"]:
            raise ValueError("source SHA-256 mismatch")
        audit.update(version=1, parser="itch50-2019-v1", session=manifest["session"],
                     symbols=manifest["symbols"], source_url=source_spec.get("url"),
                     source_bytes=size, source_sha256=source_hash,
                     publisher_md5=publisher_md5, checksum_status=source_spec["checksum_status"],
                     trace_sha256=digest(trace), gzip_trailer_checked=True)
        write_json(work / "extraction.json", audit)
    return audit


def main(core):
    parser = argparse.ArgumentParser(prog="market-replay")
    sub = parser.add_subparsers(dest="command", required=True)
    acquire = sub.add_parser("extract")
    acquire.add_argument("--manifest", type=Path, required=True)
    acquire.add_argument("--archive", type=Path)
    acquire.add_argument("--out", required=True, type=Path)
    check = sub.add_parser("verify")
    check.add_argument("--manifest", type=Path, required=True)
    check.add_argument("--trace", type=Path, required=True)
    check.add_argument("--reference", action="store_true", required=True)
    check.add_argument("--prefix", type=int, default=512)
    check.add_argument("--dense-start", type=int, default=1, help="first sequence for event-by-event checks after warm-up")
    check.add_argument("--stride", type=int, default=100000)
    replay = sub.add_parser("replay")
    replay.add_argument("--manifest", type=Path, required=True)
    replay.add_argument("--trace", type=Path, required=True)
    replay.add_argument("--out", type=Path, required=True)
    replay.add_argument("--policy", choices=["clean","skip","stop","recover"], required=True)
    replay.add_argument("--window")
    replay.add_argument("--scenario", default="loss")
    replay.add_argument("--schedule", type=Path)
    replay.add_argument("--seed", type=int, default=0)
    replay.add_argument("--burst", type=int, default=1)
    bench = sub.add_parser("bench")
    bench.add_argument("--manifest", type=Path, required=True)
    bench.add_argument("--trace", type=Path, required=True)
    bench.add_argument("--archive", type=Path)
    bench.add_argument("--out", type=Path, required=True)
    bench.add_argument("--mode", choices=["file","predecoded","latency"], required=True)
    bench.add_argument("--cpu", help="CPU model if platform discovery is restricted")
    bench.add_argument("--repetitions", type=int, default=5)
    args = parser.parse_args()
    try:
        manifest = load_manifest(args.manifest)
        if args.command == "extract":
            result = extract(core, args, manifest)
        elif args.command == "bench":
            result = benchmark(core, args, manifest, verify_trace(args.trace, manifest))
        elif args.command == "replay":
            audit = verify_trace(args.trace, manifest)
            window = args.window or next(iter(manifest["windows"]))
            if args.schedule:
                plan = json.loads(args.schedule.read_text())
            else:
                available = packets(core, manifest, audit, args.trace, window)
                plan = schedule(manifest, audit, window, available, args.scenario, args.seed, args.burst)
            result = run_policy(core, manifest, audit, args.trace, plan, args.policy, args.out)
        else:
            if args.dense_start < 1 or min(args.prefix, args.stride) < 0:
                raise ValueError("checkpoint counts must be nonnegative")
            audit = verify_trace(args.trace, manifest)
            result = verify(core, args.trace, args.prefix, args.stride, args.dense_start)
            result["trace_sha256"] = audit["trace_sha256"]
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"market-replay: {exc}\n")
