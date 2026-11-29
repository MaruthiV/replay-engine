import gzip
import hashlib
import json
import os
import shutil
import struct
import tempfile
from contextlib import contextmanager
from pathlib import Path


def digest(path, algorithm="sha256"):
    result = hashlib.new(algorithm)
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n")


@contextmanager
def output_directory(destination):
    destination = destination.resolve()
    if destination.exists():
        raise ValueError(f"output already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(dir=destination.parent, prefix=f".{destination.name}-"))
    try:
        yield scratch
        scratch.rename(destination)
    finally:
        if scratch.exists():
            shutil.rmtree(scratch)


def frame_fixture(source, archive):
    with source.open() as lines, archive.open("wb") as output:
        with gzip.GzipFile(filename="", mode="wb", fileobj=output, mtime=0) as packed:
            for line in lines:
                payload = bytes.fromhex(line)
                if payload:
                    packed.write(struct.pack(">H", len(payload)) + payload)
            packed.write(b"\x00\x00")


def load_manifest(path):
    manifest = json.loads(path.read_text())
    if manifest["version"] != 1 or len(manifest["session"].encode("ascii")) != 10:
        raise ValueError("expected schema 1 and a ten-byte session id")
    symbols = manifest["symbols"]
    if not symbols or len(set(symbols)) != len(symbols):
        raise ValueError("choose distinct symbols")
    for symbol in symbols:
        if not symbol.isascii() or not symbol.isalnum() or not 1 <= len(symbol) <= 8:
            raise ValueError(f"invalid symbol {symbol!r}")
    return manifest


def verify_trace(path, manifest):
    metadata = json.loads((path.parent / "extraction.json").read_text())
    if (metadata["session"] != manifest["session"] or metadata["symbols"] != manifest["symbols"]
            or metadata["source_url"] != manifest["source"].get("url")):
        raise ValueError("trace does not belong to this session and symbol selection")
    expected = manifest["source"].get("sha256")
    if expected and metadata["source_sha256"] != expected:
        raise ValueError("trace source hash differs from manifest")
    if digest(path) != metadata["trace_sha256"]:
        raise ValueError("trace digest mismatch")
    return metadata


def records(path):
    with path.open("rb") as trace:
        if trace.read(8) != b"RPLY001\n":
            raise ValueError("bad trace header")
        previous = 0
        while True:
            head = trace.read(10)
            if len(head) != 10:
                raise ValueError("missing trace footer")
            ordinal, size = struct.unpack(">QH", head)
            if ordinal == 0 and size == 0:
                if trace.read(1):
                    raise ValueError("data after trace footer")
                return
            payload = trace.read(size)
            if ordinal <= previous or not size or len(payload) != size:
                raise ValueError(f"bad trace record after ordinal {previous}")
            yield ordinal, payload
            previous = ordinal
