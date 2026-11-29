import hashlib
import json
import random
import subprocess
import tempfile
from pathlib import Path

from artifacts import digest, output_directory, write_json


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def native_config(manifest, audit, window, policy, settings, controls=True, edits=()):
    start, end = manifest["windows"][window]
    fields = [manifest["session"], policy, start, end, settings["nominal_delay_ns"],
              settings["packet_messages"], settings["packet_bytes"], settings["heartbeat_ns"],
              settings["response_ns"], settings["retry_ns"], settings["deadline_ns"], settings["max_attempts"],
              settings["hold_messages"], settings["hold_bytes"], settings["history_messages"],
              settings["retention_messages"], settings.get("resend_limit", 16), 2 if settings.get("terminal_probe") else int(controls)]
    for field in fields[2:]:
        if type(field) is not int or field < 0 or field >= (1 << 52):
            raise ValueError("invalid nonnegative integer in simulation settings")
    if max(settings["hold_bytes"], settings["history_messages"] * 80) > 256 * 1024 * 1024:
        raise ValueError("receiver reservation exceeds 256 MiB")
    lines = [" ".join(map(str, fields)), str(len(audit["locates"]))]
    lines.extend(f"{locate} {name}" for name, locate in sorted(audit["locates"].items()))
    for item in edits:
        fields = [item["first"], item.get("offset", 0), item.get("count", 0), item.get("delay_ns", 0)]
        if any(type(v) is not int or v < 0 or v >= (1 << 52) for v in fields):
            raise ValueError("invalid packet edit")
        if item["kind"] not in {"drop", "delay", "copy"}:
            raise ValueError("unknown packet edit")
        lines.append(" ".join(map(str, [item["kind"], *fields])))
    return "\n".join(lines) + "\n"


def packets(core, manifest, audit, trace, window):
    config = native_config(manifest, audit, window, "clean", manifest)
    with tempfile.NamedTemporaryFile(mode="w") as f:
        f.write(config)
        f.flush()
        result = subprocess.run([core, "packets", trace, f.name], capture_output=True, check=True, text=True)
    return [tuple(map(int, row.split())) for row in result.stdout.splitlines()]


def schedule(manifest, audit, window, packet_list, scenario, seed=0, burst=1):
    if burst < 1 or burst > len(packet_list):
        raise ValueError("burst does not fit window")
    rng = random.Random(seed)
    controls = True
    overrides = {}
    edits = []
    idx = rng.randrange(len(packet_list) - burst + 1)
    selected = packet_list[idx:idx + burst]
    if scenario == "fixture":
        selected = [p for p in packet_list if p[0] == manifest["fixture_drop_sequence"]]
        if len(selected) != 1:
            raise ValueError("fixture deletion packet missing")
    elif scenario in ("tail", "silent-tail"):
        selected = packet_list[-burst:]
        controls = scenario == "tail"
        if controls:
            overrides["terminal_probe"] = True
    elif scenario == "reorder":
        if len(packet_list) < 2:
            raise ValueError("reorder needs two packets")
        idx = min(idx, len(packet_list) - 2)
        first, _, at = packet_list[idx]
        selected = [packet_list[idx]]
        edits.append(dict(kind="delay", first=first, delay_ns=packet_list[idx+1][2] - at + 1))
    elif scenario == "overlap":
        candidates = [p for p in packet_list if p[1] >= 2]
        selected = [rng.choice(candidates)] if candidates else [packet_list[idx]]
        first, count, _ = selected[0]
        edits.append(dict(kind="copy", first=first, count=count, delay_ns=1))
        edits.append(dict(kind="copy", first=first, offset=count // 2, count=count - count // 2, delay_ns=2))
    elif scenario == "second-gap":
        if len(packet_list) < 5:
            raise ValueError("second gap needs five packets")
        candidates = [i for i in range(len(packet_list) - 4)
                      if packet_list[i+3][2] - packet_list[i][2] < manifest["response_ns"]]
        if not candidates:
            raise ValueError("no pair of holes during the configured repair delay")
        idx = rng.choice(candidates)
        selected = [packet_list[idx], packet_list[idx+2]]
        overrides["resend_limit"] = max(1, selected[0][1] // 2)
    elif scenario == "outage":
        overrides["retention_messages"] = 0
    elif scenario != "loss":
        raise ValueError(f"unknown scenario {scenario}")
    if scenario not in {"reorder", "overlap"}:
        edits.extend(dict(kind="drop", first=p[0]) for p in selected)
    return dict(version=1, session=manifest["session"], trace_sha256=audit["trace_sha256"],
                window=window, generator="python-random-v1", scenario=scenario, seed=seed,
                burst=burst, onset_ns=selected[0][2], selected_packets=selected,
                edits=edits, controls=controls, overrides=overrides)


def repair_log(path):
    detections = {}
    repaired = []
    with path.open() as stream:
        for line in stream:
            event = json.loads(line)
            if event["kind"] == "detected":
                detections[event["episode"]] = event
            elif event["kind"] == "repaired":
                start = detections.pop(event["episode"])
                repaired.append(dict(episode=event["episode"], detected_at=start["at"], recovered_at=event["at"],
                                     first=start["expected"], end=event["expected"],
                                     messages_replayed=event["expected"]-start["expected"]))
    return repaired


def run_policy(core, manifest, audit, trace, plan, policy, destination):
    if plan["session"] != manifest["session"] or plan["trace_sha256"] != audit["trace_sha256"]:
        raise ValueError("schedule belongs to a different session or trace")
    if set(plan["overrides"]) - {"retention_messages", "resend_limit", "terminal_probe"}:
        raise ValueError("unsupported scenario override")
    settings = manifest | plan["overrides"]
    edits = [] if policy == "clean" else plan["edits"]
    config = native_config(manifest, audit, plan["window"], policy, settings, plan["controls"], edits)
    with output_directory(destination) as work:
        (work / "native.conf").write_text(config)
        result = subprocess.run([core, "replay", trace, work / "native.conf", work],
                                check=True, text=True, stdout=subprocess.PIPE)
        summary = json.loads(result.stdout)
        summary.update(session=manifest["session"], window=plan["window"], policy=policy,
                       scenario=plan["scenario"], seed=plan["seed"], trace_sha256=audit["trace_sha256"],
                       source_sha256=audit["source_sha256"], schedule_sha256=fingerprint(plan),
                       manifest_sha256=fingerprint(manifest), binary_sha256=digest(core),
                       state_sha256=digest(work / "state.json"), format_version=1)
        write_json(work / "manifest.json", manifest)
        write_json(work / "schedule.json", plan)
        write_json(work / "repairs.json", repair_log(work / "gaps.jsonl"))
        write_json(work / "summary.json", summary)
    return summary
