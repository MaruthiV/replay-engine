import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from artifacts import digest, frame_fixture, load_manifest, output_directory, verify_trace, write_json
from reference import verify


def extract(core, args, manifest):
    source_spec = manifest["source"]
    source = args.archive or args.manifest.parent / source_spec["path"]
    before = source.stat()
    if source_spec.get("bytes") is not None and before.st_size != source_spec["bytes"]:
        raise ValueError(f"archive size mismatch at {source}")
    with output_directory(args.out) as work:
        source_hash = digest(source)
        if source_spec.get("sha256") and source_hash != source_spec["sha256"]:
            raise ValueError("source SHA-256 mismatch")
        publisher_md5 = source_spec.get("publisher_md5")
        if publisher_md5 and digest(source, "md5") != publisher_md5:
            raise ValueError("publisher MD5 mismatch")
        archive = source
        if source_spec["format"] == "hex-frames":
            archive = work / "fixture.gz"
            frame_fixture(source, archive)
        elif source_spec["format"] != "binaryfile-gzip":
            raise ValueError("unknown input format")
        trace = work / "selected.trace"
        mode = "allow-close" if source_spec.get("allow_missing_terminator") else "strict"
        result = subprocess.run([core, "extract", archive, trace, mode, *manifest["symbols"]],
                                check=True, text=True, stdout=subprocess.PIPE)
        audit = json.loads(result.stdout)
        after = source.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError("source changed during extraction")
        audit.update(version=1, parser="itch50-2019-v1", session=manifest["session"],
                     symbols=manifest["symbols"], source_url=source_spec.get("url"),
                     source_bytes=before.st_size, source_sha256=source_hash,
                     publisher_md5=publisher_md5, checksum_status=source_spec["checksum_status"],
                     trace_sha256=digest(trace), gzip_trailer_checked=True)
        write_json(work / "extraction.json", audit)
        if archive != source:
            archive.unlink()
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
    check.add_argument("--stride", type=int, default=100000)
    args = parser.parse_args()
    try:
        manifest = load_manifest(args.manifest)
        if args.command == "extract":
            result = extract(core, args, manifest)
        else:
            if min(args.prefix, args.stride) < 0:
                raise ValueError("checkpoint counts must be nonnegative")
            audit = verify_trace(args.trace, manifest)
            result = verify(core, args.trace, args.prefix, args.stride)
            result["trace_sha256"] = audit["trace_sha256"]
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"market-replay: {exc}\n")
