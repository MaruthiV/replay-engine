import argparse
import bisect
import json
import tempfile
from pathlib import Path

from artifacts import load_manifest, output_directory, records, verify_trace, write_json
from scenarios import fingerprint, packets, run_policy, schedule
from scoring import eligible, quote_series, read_rows, score


def find_event(clean_dir, trace, symbol, packet_list, target_ordinal=None):
    row_by_seq = {row["seq"]:row for row in read_rows(clean_dir/"quotes.jsonl")
                  if row["symbol"] == symbol and row["seq"] is not None}
    packet_starts = [p[0] for p in packet_list]
    prev = None
    for seq, (ordinal, raw) in enumerate(records(trace), 1):
        if target_ordinal is not None and ordinal > target_ordinal:
            break
        row = row_by_seq.get(seq)
        if row is None:
            continue
        if (prev and (target_ordinal is None or ordinal == target_ordinal)
                and seq >= packet_starts[0] and eligible(prev) and eligible(row)
                and chr(raw[0]) in "DXEC" and (prev["bid"][0], prev["ask"][0]) != (row["bid"][0], row["ask"][0])):
            packet = packet_list[bisect.bisect_right(packet_starts, seq)-1]
            event = dict(symbol=symbol, ordinal=ordinal, sequence=seq, type=chr(raw[0]), packet=packet,
                         exchange_ns=int.from_bytes(raw[5:11], "big"), prior_bid=prev["bid"], prior_ask=prev["ask"],
                         new_bid=row["bid"], new_ask=row["ask"])
            if event["type"] in {"E", "C"}:
                event["executed_shares"] = int.from_bytes(raw[19:23], "big")
            yield event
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
    fig, ax = plt.subplots(figsize=(8.6, 3.65), constrained_layout=True)
    for label, series, color, style in [("Clean feed", clean, "#185b86", "-"), ("Skip the gap", skip, "#af4526", "--")]:
        times = [r["at"] for r in series]
        a, b = max(bisect.bisect_right(times, start)-1, 0), bisect.bisect_right(times, end)
        selected = series[a:b]
        x = [(max(start,r["at"])-onset)/1e6 for r in selected]
        y = [(r["ask"][0]-r["bid"][0])/100 if r["ask"] and r["bid"] else float("nan") for r in selected]
        ax.step(x+[(end-onset)/1e6], y+[y[-1]], where="post", label=label, color=color, ls=style, lw=2)
    ax.axvspan((detection-onset)/1e6, (repaired-onset)/1e6, facecolor="#f3dfac", label="Marked stale", zorder=0)
    recovered_spread = (event["returned_ask"][0] - event["returned_bid"][0]) / 100
    ax.scatter([(repaired-onset)/1e6], [recovered_spread], color="#187147", edgecolor="white",
               linewidth=1, s=60, zorder=4, label="Recovery complete")
    ax.axvline(0, color="#74818a", lw=.8)
    ax.set(xlabel="Time since the dropped packet was due (simulated ms)", ylabel="Bid–ask spread (¢)",
           xlim=((start-onset)/1e6,(end-onset)/1e6))
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_axisbelow(True)
    ax.grid(axis="y", color="#dce4e8", linewidth=.7)
    ax.margins(y=.16)
    ax.legend(frameon=False, loc="lower left", bbox_to_anchor=(0, 1.01), ncol=4,
              borderaxespad=0, columnspacing=1.6, fontsize=9.5)
    ax.spines[["left","top","right"]].set_visible(False)
    ax.spines["bottom"].set_color("#9ca8af")
    ax.tick_params(axis="y", length=0)
    fig.savefig(destination, dpi=160)
    plt.close(fig)


def write_episode(args, core, manifest, audit, packet_list, clean_dir):
    clean_summary = json.loads((clean_dir/"summary.json").read_text())
    if (clean_summary["policy"] != "clean" or clean_summary["trace_sha256"] != audit["trace_sha256"]
            or clean_summary["window"] != args.window or clean_summary["manifest_sha256"] != fingerprint(manifest)):
        raise ValueError("clean control mismatch")
    clean = quote_series(clean_dir)
    with output_directory(args.out) as work:
        seen = set()
        for event in find_event(clean_dir, args.trace, args.symbol, packet_list, args.ordinal):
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
                    rows = score(clean_dir, root/p, manifest, plan, clean_quotes=clean)
                    event[p] = next(r for r in rows if r["symbol"] == args.symbol)
                returned = next(r for r in read_rows(root/"recover/quotes.jsonl")
                                if r["symbol"] == args.symbol and r["at"] == repaired and r["validity"] == "valid")
                clean_at_return = nominal[bisect.bisect_right(ct, repaired)-1]
                if (returned["bid"], returned["ask"]) != (clean_at_return["bid"], clean_at_return["ask"]):
                    raise ValueError("episode return quote differs from clean quote")
                event["returned_bid"] = returned["bid"]
                event["returned_ask"] = returned["ask"]
                skipped_at_return = skipped[bisect.bisect_right(st, repaired)-1]
                event["skip_bid_at_return"] = skipped_at_return["bid"]
                event["skip_ask_at_return"] = skipped_at_return["ask"]
                event["repair"] = next(r for r in json.loads((root/"recover/repairs.json").read_text())
                                       if r["recovered_at"] == repaired)
                if event["clean_state"] != event["recovered_state"]:
                    raise ValueError("episode ended with different clean and recovered books")
                draw(nominal, skipped, event, work/"episode.png")
                write_json(work/"event.json", event)
                write_json(work/"schedule.json", plan)
                print(json.dumps({k:event[k] for k in ["symbol","ordinal","sequence","type","canonical_checks","max_spread_error_price4"]}))
                return
        raise ValueError(f"no eligible price-changing illustration for {args.symbol}, file ordinal {args.ordinal}")


def main():
    parser = argparse.ArgumentParser(description="Replay a quote-changing event with one dropped packet.")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument("--clean", type=Path, help="reuse an existing clean run for the same manifest and window")
    parser.add_argument("--ordinal", type=int, help="select this exact source file record")
    parser.add_argument("--build", type=Path, default=Path("build"))
    parser.add_argument("--window", default="opening")
    parser.add_argument("--symbol", default="AAPL")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    core = args.build.resolve()/"replay-core"
    manifest = load_manifest(args.manifest)
    audit = verify_trace(args.trace, manifest)
    packet_list = packets(core, manifest, audit, args.trace, args.window)
    if args.clean:
        write_episode(args, core, manifest, audit, packet_list, args.clean)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            clean_dir = Path(tmp)/"clean"
            plan = schedule(manifest, audit, args.window, packet_list, "loss")
            run_policy(core, manifest, audit, args.trace, plan, "clean", clean_dir)
            write_episode(args, core, manifest, audit, packet_list, clean_dir)


if __name__ == "__main__":
    main()
