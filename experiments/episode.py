import argparse
import bisect
import json
import tempfile
from pathlib import Path

from artifacts import load_manifest, output_directory, records, verify_trace, write_json
from scenarios import packets, run_policy, schedule
from scoring import eligible, quote_series, read_rows, score


def find_event(clean_dir, trace, symbol, packet_list):
    row_by_seq = {row["seq"]:row for row in read_rows(clean_dir/"quotes.jsonl")
                  if row["symbol"] == symbol and row["seq"] is not None}
    packet_starts = [p[0] for p in packet_list]
    prev = None
    for seq, (ordinal, raw) in enumerate(records(trace), 1):
        row = row_by_seq.get(seq)
        if row is None:
            continue
        if (prev and seq >= packet_starts[0] and eligible(prev) and eligible(row)
                and chr(raw[0]) in "DXEC" and (prev["bid"][0], prev["ask"][0]) != (row["bid"][0], row["ask"][0])):
            packet = packet_list[bisect.bisect_right(packet_starts, seq)-1]
            yield dict(symbol=symbol, ordinal=ordinal, sequence=seq, type=chr(raw[0]), packet=packet,
                       exchange_ns=int.from_bytes(raw[5:11], "big"), prior_bid=prev["bid"], prior_ask=prev["ask"],
                       new_bid=row["bid"], new_ask=row["ask"])
        prev = row


def draw(clean, skip, event, destination):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import MaxNLocator
    onset = event["packet"][2]
    detection = event["detection_ns"]
    repaired = event["repaired_ns"]
    span = max(repaired - onset, 5_000_000)
    start, end = onset - span // 4, repaired + span // 2
    fig, ax = plt.subplots(figsize=(8.5, 4.4), constrained_layout=True)
    for label, series, color, style in [("Clean", clean, "#154a79", "-"), ("Skip", skip, "#b44c22", "--")]:
        times = [r["at"] for r in series]
        a, b = max(bisect.bisect_right(times, start)-1, 0), bisect.bisect_right(times, end)
        selected = series[a:b]
        x = [(max(start,r["at"])-onset)/1e6 for r in selected]
        y = [(r["ask"][0]-r["bid"][0])/100 if r["ask"] and r["bid"] else float("nan") for r in selected]
        ax.step(x+[(end-onset)/1e6], y+[y[-1]], where="post", label=label, color=color, ls=style, lw=2)
    ax.axvspan((detection-onset)/1e6, (repaired-onset)/1e6, color="#e5c575", alpha=.38, label="Recover reports stale")
    returned = clean[bisect.bisect_right([r["at"] for r in clean], repaired)-1]
    ax.scatter([(repaired-onset)/1e6], [(returned["ask"][0]-returned["bid"][0])/100],
               color="#187147", s=35, zorder=4, label="Recovery valid")
    ax.axvline(0, color="#555", lw=.8)
    ax.set(xlabel="Simulated milliseconds since the dropped packet was due", ylabel="Displayed spread (cents)",
           title=f"{event['symbol']} spread around a missing Nasdaq packet", xlim=((start-onset)/1e6,(end-onset)/1e6))
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.legend(frameon=False, loc="best")
    ax.spines[["top","right"]].set_visible(False)
    fig.savefig(destination, dpi=160)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument("--clean", type=Path, required=True)
    parser.add_argument("--build", type=Path, default=Path("build"))
    parser.add_argument("--window", default="opening")
    parser.add_argument("--symbol", default="AAPL")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    core = args.build.resolve()/"replay-core"
    manifest = load_manifest(args.manifest)
    audit = verify_trace(args.trace, manifest)
    clean_summary = json.loads((args.clean/"summary.json").read_text())
    if (clean_summary["policy"], clean_summary["trace_sha256"], clean_summary["window"]) != ("clean", audit["trace_sha256"], args.window):
        raise ValueError("clean control mismatch")
    packet_list = packets(core, manifest, audit, args.trace, args.window)
    clean = quote_series(args.clean)
    with output_directory(args.out) as work:
        seen = set()
        for event in find_event(args.clean, args.trace, args.symbol, packet_list):
            first, count, onset = event["packet"]
            if first in seen:
                continue
            seen.add(first)
            plan = schedule(manifest, audit, args.window, packet_list, "loss")
            plan.update(scenario="illustration", onset_ns=onset, selected_packets=[event["packet"]],
                        edits=[dict(kind="drop", first=first)])
            with tempfile.TemporaryDirectory(dir=work) as trial:
                root = Path(trial)
                skip = run_policy(core, manifest, audit, args.trace, plan, "skip", root/"skip")
                recovery = run_policy(core, manifest, audit, args.trace, plan, "recover", root/"recover")
                gaps = list(read_rows(root/"recover/gaps.jsonl"))
                detected = next((g["at"] for g in gaps if g["kind"] == "detected"), None)
                repaired = next((g["at"] for g in gaps if g["kind"] == "repaired"), None)
                if detected is None or repaired is None:
                    continue
                skipped = quote_series(root/"skip")[args.symbol]
                nominal = clean[args.symbol]
                times = sorted({onset, detected, *(r["at"] for r in nominal if onset < r["at"] < repaired),
                                *(r["at"] for r in skipped if onset < r["at"] < repaired)})
                ct, st = [r["at"] for r in nominal], [r["at"] for r in skipped]
                diffs = []
                for t in times:
                    c = nominal[bisect.bisect_right(ct,t)-1]
                    s = skipped[bisect.bisect_right(st,t)-1]
                    if eligible(c) and s["bid"] and s["ask"]:
                        diffs.append(abs((s["ask"][0]-s["bid"][0])-(c["ask"][0]-c["bid"][0])))
                if not diffs or max(diffs) == 0:
                    continue
                event.update(detection_ns=detected, repaired_ns=repaired, checked_packets=len(seen),
                             max_spread_error_price4=max(diffs), clean_state=clean_summary["state_sha256"],
                             recovered_state=recovery["state_sha256"], canonical_checks=recovery["canonical_checks"],
                             source_sha256=audit["source_sha256"], trace_sha256=audit["trace_sha256"],
                             schedule_sha256=skip["schedule_sha256"])
                for p in ["skip", "recover"]:
                    rows = score(args.clean, root/p, manifest, plan, clean_quotes=clean)
                    event[p] = next(r for r in rows if r["symbol"] == args.symbol)
                returned = next(r for r in read_rows(root/"recover/quotes.jsonl")
                                if r["symbol"] == args.symbol and r["at"] == repaired and r["validity"] == "valid")
                clean_at_return = nominal[bisect.bisect_right(ct, repaired)-1]
                if (returned["bid"], returned["ask"]) != (clean_at_return["bid"], clean_at_return["ask"]):
                    raise ValueError("episode return quote differs from clean quote")
                event["returned_bid"] = returned["bid"]
                event["returned_ask"] = returned["ask"]
                draw(nominal, skipped, event, work/"episode.png")
                write_json(work/"event.json", event)
                write_json(work/"schedule.json", plan)
                print(json.dumps({k:event[k] for k in ["symbol","ordinal","sequence","type","canonical_checks","max_spread_error_price4"]}))
                return
        raise ValueError("no eligible price-changing illustration")


if __name__ == "__main__":
    main()
