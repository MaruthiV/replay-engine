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
sys.path.insert(0, str(ROOT / "experiments"))
from scoring import score
from episode import find_event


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

    def test_execution_uses_source_ordinal(self):
        self.raw[8] = b"E" + self.raw[8][1:] + struct.pack(">IQ", 100, 1)
        other_symbol = bytearray(self.raw[1])
        other_symbol[1:3] = struct.pack(">H", 2)
        other_symbol[11:19] = b"OTHER   "
        self.raw.insert(2, other_symbol)
        self.write(self.raw)
        self.extract()
        trace = self.output / "selected.trace"
        clean = self.work / "clean"
        execute("replay", "--manifest", self.manifest, "--trace", trace, "--out", clean,
                "--policy", "clean", "--scenario", "fixture")
        dropped = json.loads((clean / "schedule.json").read_text())["selected_packets"]
        event, = find_event(clean, trace, "TEST", dropped, target_ordinal=10)
        self.assertEqual((event["ordinal"], event["sequence"], event["executed_shares"]), (10, 9, 100))
        self.assertEqual(list(find_event(clean, trace, "TEST", dropped, target_ordinal=9)), [])

    def test_timed_policy_grid(self):
        execute("extract", "--manifest", FIXTURE, "--out", self.output)
        trace = self.output / "selected.trace"
        expected = json.loads((ROOT / "fixtures/missing-delete.expected.json").read_text())
        manifest = json.loads(FIXTURE.read_text())
        for policy in ["clean", "skip", "stop", "recover"]:
            directory = self.work / policy
            summary = execute("replay", "--manifest", FIXTURE, "--trace", trace, "--out", directory,
                              "--policy", policy, "--scenario", "fixture")
            plan = json.loads((directory / "schedule.json").read_text())
            row, = score(self.work / "clean", directory, manifest, plan, detail=True)
            self.assertEqual(row["grid"], expected[policy])
            if policy == "recover":
                self.assertEqual(row["wrong_pre"], 1)
                self.assertEqual(row["wrong_post"], 0)
                self.assertEqual(row["episodes"][0]["recovery_ns"], 20_000_000)
                self.assertEqual(summary["repairs"], 1)
                self.assertEqual(json.loads((directory/"repairs.json").read_text())[0]["messages_replayed"], 2)
        self.assertEqual((self.work / "recover/state.json").read_bytes(), (self.work / "clean/state.json").read_bytes())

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

    def test_tail_with_and_without_a_watermark(self):
        execute("extract", "--manifest", FIXTURE, "--out", self.output)
        for scenario in ("tail", "silent-tail", "outage"):
            directory = self.work / scenario
            summary = execute("replay", "--manifest", FIXTURE, "--trace", self.output/"selected.trace",
                              "--out", directory, "--policy", "recover", "--scenario", scenario, "--seed", "3")
            log = [json.loads(line) for line in (directory/"gaps.jsonl").read_text().splitlines()]
            if scenario == "tail":
                self.assertEqual(summary["final_validity"], "stale")
                self.assertEqual(log[0]["at"], 149999999)
            elif scenario == "silent-tail":
                self.assertEqual(log, [])
                self.assertEqual(summary["final_validity"], "valid")
            else:
                self.assertEqual(summary["final_validity"], "unavailable")
                self.assertEqual(log[-1]["reason"], "retention_miss")

    def test_continued_publication_after_repair(self):
        def cancel(at, qty):
            return self.raw[9][:5] + at.to_bytes(6, "big") + self.raw[9][11:19] + struct.pack(">I", qty)
        self.write(self.raw[:-1] + [cancel(142_000_000, 10), cancel(145_000_000, 20), self.raw[-1]])
        self.extract()
        def suffix(policy):
            dest = self.work/policy
            execute("replay", "--manifest", self.manifest, "--trace", self.output/"selected.trace", "--out", dest,
                    "--scenario", "fixture", "--policy", policy)
            rows = [json.loads(line) for line in (dest/"quotes.jsonl").read_text().splitlines()]
            return [(r["at"], r["seq"], r["bid"], r["ask"], r["validity"]) for r in rows if r["at"] > 140_000_000]
        restored = suffix("recover")
        self.assertEqual(len(restored), 2)
        self.assertEqual(restored, suffix("clean"))

    def test_empty_eligibility(self):
        rows = self.raw[:4] + self.raw[5:]
        self.write(rows)
        self.extract()
        execute("replay", "--manifest", self.manifest, "--trace", self.output/"selected.trace",
                "--out", self.work/"clean", "--policy", "clean", "--scenario", "loss")
        plan = json.loads((self.work/"clean/schedule.json").read_text())
        row, = score(self.work/"clean", self.work/"clean", json.loads(self.manifest.read_text()), plan)
        self.assertEqual(row["eligible"], 0)
        self.assertIsNone(row["coverage"])
        self.assertIsNone(row["spread_mae_price4"])

    def test_information_and_trading_controls(self):
        header = self.raw[2][:11]
        def control(kind, body):
            return kind + header[1:] + body
        name = b"TEST    "
        no_locate = b"K" + bytes(2) + header[3:] + name + bytes(9)
        halt = control(b"h", name + b"QH")
        resume = control(b"h", name + b"QT")
        foreign_halt = control(b"h", name + b"BH")
        rows = self.raw[:7] + [no_locate, foreign_halt, halt, resume, control(b"H", name+b"P     "),
                                control(b"H", name+b"T     ")] + self.raw[-1:]
        self.write(rows)
        result = self.extract()
        self.assertEqual(result["types"]["K"], [1,1])
        trace = self.output / "selected.trace"
        execute("verify", "--manifest", self.manifest, "--trace", trace, "--reference")
        states = [json.loads(line) for line in subprocess.check_output(
            [CLI.with_name("replay-core"), "checkpoints", trace, "20", "0"], text=True).splitlines()]
        self.assertEqual([state["stocks"][0][3] for state in states[8:11]], [0,1,0])
        self.assertEqual(states[11]["stocks"][0][1], "P")

    def test_directory_refresh_preserves_orders(self):
        rows = self.raw[:8] + [self.raw[1]] + self.raw[8:]
        self.write(rows)
        audit = self.extract()
        self.assertEqual(audit["locates"], {"TEST": 1})
        self.assertEqual(audit["types"]["R"], [2,2])
        execute("verify", "--manifest", self.manifest, "--trace", self.output/"selected.trace", "--reference")
        rows[8] = rows[8][:11] + b"OTHER   " + rows[8][19:]
        self.output = self.work/"conflict"
        self.write(rows)
        self.assertIn("locate reassigned", self.extract(False))

    def test_missing_add_and_size_only(self):
        manifest = json.loads(self.manifest.read_text())
        for kind in ["add", "size"]:
            output = self.work/kind
            m = self.raw.copy()
            if kind == "add":
                m[8] = b"A" + m[8][1:11] + struct.pack(">QcI8sI", 42, b"B", 40, b"TEST    ", 1000000)
                m[9] = b"E" + m[9][1:11] + struct.pack(">QIQ", 42, 10, 7)
            else:
                m[8] = b"X" + m[8][1:] + struct.pack(">I", 25)
            self.write(m)
            execute("extract", "--manifest", self.manifest, "--out", output)
            reports = {}
            for policy in ["clean", "skip", "recover"]:
                reports[policy] = execute("replay", "--manifest", self.manifest, "--trace", output/"selected.trace",
                                          "--out", output/policy, "--scenario", "fixture", "--policy", policy)
            plan = json.loads((output/"skip/schedule.json").read_text())
            row, = score(output/"clean", output/"skip", manifest, plan)
            self.assertGreater(row["wrong"], 0)
            self.assertEqual(row["spread_mae_price4"], 0)
            self.assertEqual(reports["skip"]["invalid_updates"], int(kind=="add"))
            self.assertEqual(reports["recover"]["state_sha256"], reports["clean"]["state_sha256"])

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

    def test_benchmark_modes_agree(self):
        execute("extract", "--manifest", FIXTURE, "--out", self.output)
        trace = self.output/"selected.trace"
        digests = set()
        for mode in ["predecoded", "file", "latency"]:
            dest = self.work/mode
            result = execute("bench", "--manifest", FIXTURE, "--trace", trace, "--out", dest,
                             "--mode", mode, "--repetitions", "1", "--cpu", "fixture")
            digests.add(result["state_sha256"])
            self.assertEqual(result["runs"][0]["retained_events"], 11)
            if mode == "latency":
                self.assertEqual(len((dest/"rep-1/latency-ns.txt").read_text().splitlines()), 11)
        self.assertEqual(len(digests), 1)

    def test_unknown_reference(self):
        self.write(self.raw[:5] + [self.raw[8], self.raw[-1]])
        self.extract()
        error = execute("verify", "--manifest", self.manifest, "--trace", self.output / "selected.trace",
                        "--reference", "--prefix", "0", "--stride", "0", success=False)
        self.assertIn("market-replay: reference book at sequence 6, file ordinal 6: unknown order 11", error)


if __name__ == "__main__":
    unittest.main()
