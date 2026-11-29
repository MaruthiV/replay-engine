import gzip
import json
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(sys.argv.pop(1)).resolve()
ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/fixture.json"


def execute(*args, success=True):
    result = subprocess.run([CLI, *args], text=True, capture_output=True)
    if success and result.returncode:
        raise AssertionError(result.stderr)
    if not success and not result.returncode:
        raise AssertionError("invalid input passed")
    return json.loads(result.stdout) if success else result.stderr


def frame(raw):
    return struct.pack(">H", len(raw)) + raw


class Pipeline(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.output = self.work / "out"
        self.raw = [bytes.fromhex(line) for line in (ROOT / "fixtures/missing-delete.hex").read_text().splitlines()]
        self.manifest = self.work / "source.json"
        self.archive = self.work / "input.gz"
        manifest = json.loads(FIXTURE.read_text())
        manifest["source"] = {"format": "binaryfile-gzip", "path": "input.gz", "checksum_status": "test"}
        self.manifest.write_text(json.dumps(manifest))

    def extract(self, success=True):
        return execute("extract", "--manifest", self.manifest, "--out", self.output, success=success)

    def write(self, rows, tail=b"\x00\x00"):
        self.archive.write_bytes(gzip.compress(b"".join(map(frame, rows)) + tail))

    def test_golden_book(self):
        audit = execute("extract", "--manifest", FIXTURE, "--out", self.output)
        trace = self.output / "selected.trace"
        checked = execute("verify", "--manifest", FIXTURE, "--trace", trace, "--reference")
        self.assertEqual((audit["retained"], checked["matched_checkpoints"]), (11, 11))
        states = subprocess.check_output([CLI.with_name("replay-core"), "checkpoints", trace, "11", "0"], text=True)
        ending = json.loads(states.splitlines()[9])
        expected = json.loads((ROOT / "fixtures/missing-delete.expected.json").read_text())
        self.assertEqual(ending["stocks"][0][-2:], [[expected["final_bid_price4_size"]], [expected["final_ask_price4_size"]]])
        self.assertEqual(ending["orders"], [[1, 12, "S", 1000400, 75, 0], [1, 13, "B", 999800, 50, 0]])
        trace.write_bytes(trace.read_bytes()[:-2])
        self.assertIn("digest mismatch", execute("verify", "--manifest", FIXTURE, "--trace", trace, "--reference", success=False))

    def test_all_order_types(self):
        base = self.raw[5][:11]
        mpid = b"ABCD"
        add = b"F" + self.raw[5][1:] + mpid
        ref = struct.pack(">Q", 11)
        new = struct.pack(">Q", 42)
        def change(t, fields):
            return t + base[1:] + fields
        updates = [add, change(b"E", ref + struct.pack(">IQ", 20, 99)),
                   change(b"C", ref + struct.pack(">IQcI", 30, 100, b"N", 123456)),
                   change(b"X", ref + struct.pack(">I", 10)),
                   change(b"U", ref + new + struct.pack(">II", 15, 777777)),
                   change(b"D", new)]
        self.write(self.raw[:5] + updates + self.raw[-1:])
        audit = self.extract()
        trace = self.output / "selected.trace"
        execute("verify", "--manifest", self.manifest, "--trace", trace, "--reference")
        states = subprocess.check_output([CLI.with_name("replay-core"), "checkpoints", trace, "20", "0"], text=True)
        orders = [json.loads(line)["orders"] for line in states.splitlines()][5:11]
        self.assertEqual([rows[0][4] if rows else 0 for rows in orders], [100,80,50,40,15,0])
        self.assertEqual(orders[4], [[1,42,"B",777777,15,int.from_bytes(mpid,"big")]])
        self.assertEqual(audit["types"]["C"], [1,1])

    def test_structural_failures_leave_no_output(self):
        cases = [(self.raw, b""), (self.raw, b"\x00"), (self.raw, b"\x00\x00X"),
                 (self.raw[:5] + [self.raw[5][:-1]], b""), ([b"Z" * 12], b""),
                 (self.raw[:-1], b"\x00\x00")]
        for rows, tail in cases:
            with self.subTest(tail=tail, records=len(rows)):
                self.write(rows, tail)
                self.assertIn("ordinal", self.extract(False))
                self.assertFalse(self.output.exists())
        self.write(self.raw)
        self.archive.write_bytes(self.archive.read_bytes()[:-4])
        self.assertIn("gzip", self.extract(False))

    def test_unknown_reference(self):
        self.write(self.raw[:5] + [self.raw[8], self.raw[-1]])
        self.extract()
        error = execute("verify", "--manifest", self.manifest, "--trace", self.output / "selected.trace", "--reference", success=False)
        self.assertIn("ordinal", error)


if __name__ == "__main__":
    unittest.main()
