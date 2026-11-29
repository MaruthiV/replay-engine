import collections
import json


def read_rows(path):
    with path.open() as stream:
        for row in stream:
            yield json.loads(row)


def usable(row):
    return row and row["validity"] == "valid" and row["bid"] is not None and row["ask"] is not None


def eligible(row):
    return usable(row) and row["hours"] and row["opened"] and row["trading"] == "T" and not (
        row["halted"] or row["circuit_breaker"])


def classify(clean, policy):
    if not policy:
        return "absent"
    if policy["validity"] != "valid":
        return policy["validity"]
    if not usable(policy):
        return "one_sided"
    if clean["bid"] != policy["bid"] or clean["ask"] != policy["ask"]:
        return "wrong"
    return "correct"


def score(clean_dir, policy_dir, manifest, plan, detail=False, clean_quotes=None):
    start, end = manifest["windows"][plan["window"]]
    step = manifest["grid_ns"]
    if step <= 0:
        raise ValueError("grid interval must be positive")
    gaps = list(read_rows(policy_dir / "gaps.jsonl"))
    detections = [e["at"] for e in gaps if e["kind"] == "detected"]
    detected = min(detections, default=end)
    repairs = [e for e in gaps if e["kind"] == "repaired"]
    failures = [e for e in gaps if e["kind"] == "failure"]
    clean_by_symbol = clean_quotes if clean_quotes is not None else quote_series(clean_dir)
    observed = quote_series(policy_dir)
    scores = []
    for symbol in manifest["symbols"]:
        clean = clean_by_symbol[symbol]
        policy = observed[symbol]
        boundaries = sorted({start, end, detected, *(r["at"] for r in clean), *(r["at"] for r in policy)})
        clean_i = policy_i = -1
        counts = collections.Counter()
        labels = []
        for t, following in zip(boundaries, boundaries[1:]):
            while clean_i + 1 < len(clean) and clean[clean_i + 1]["at"] <= t:
                clean_i += 1
            while policy_i + 1 < len(policy) and policy[policy_i + 1]["at"] <= t:
                policy_i += 1
            ref = clean[clean_i] if clean_i >= 0 else None
            obs = policy[policy_i] if policy_i >= 0 else None
            n = (following-start+step-1)//step - (t-start+step-1)//step
            if not eligible(ref):
                counts["ineligible"] += n
                continue
            flag = classify(ref, obs)
            counts[flag] += n
            counts["eligible"] += n
            if detail:
                labels.extend([flag] * n)
            if flag in {"correct", "wrong"}:
                difference = (obs["ask"][0] - obs["bid"][0]) - (ref["ask"][0] - ref["bid"][0])
                counts["abs_spread_error"] += n * abs(difference)
            if flag == "wrong":
                counts["wrong_pre" if t < detected else "wrong_post"] += n
                counts["wrong_duration_ns"] += following - t
        total = counts["eligible"]
        used = counts["correct"] + counts["wrong"]
        spread = counts["abs_spread_error"] / used if used else None
        tick = manifest.get("tick_price4")
        row = {k:counts[k] for k in ["eligible","ineligible","correct","wrong","wrong_pre","wrong_post","stale",
                                     "unavailable","absent","one_sided","abs_spread_error","wrong_duration_ns"]}
        row.update(symbol=symbol, usable=used, coverage=used / total if total else None,
                   incorrect_valid=counts["wrong"] / total if total else None,
                   spread_mae_price4=spread, spread_mae_ticks=spread/tick if spread is not None and tick else None,
                   detect_ns=detected-plan["onset_ns"] if detections else None,
                   observation_end_ns=end,
                   detection_censored=not detections and plan["scenario"] != "overlap",
                   undetected_observation_ns=end-plan["onset_ns"] if not detections and plan["scenario"] != "overlap" else None,
                   repairs=len(repairs), failures=len(failures),
                   failure_reason=failures[-1]["reason"] if failures else None)
        if detail:
            row["grid"] = labels
        episodes = []
        for detection in (e for e in gaps if e["kind"] == "detected"):
            episode = detection["episode"]
            repair = next((e for e in repairs if e["episode"] == episode), None)
            correct_at = None
            if repair:
                ci = -1
                for obs in policy:
                    if obs["at"] < repair["at"]:
                        continue
                    while ci + 1 < len(clean) and clean[ci + 1]["at"] <= obs["at"]:
                        ci += 1
                    if (ci >= 0 and eligible(clean[ci]) and classify(clean[ci], obs) == "correct"):
                        correct_at = obs["at"]
                        break
            episodes.append(dict(episode=episode, detected_at=detection["at"], repair_at=repair["at"] if repair else None,
                                 first_correct_at=correct_at, recovery_ns=correct_at-detection["at"] if correct_at is not None else None,
                                 observed_ns=(correct_at if correct_at is not None else end)-detection["at"]))
        row["episodes"] = episodes
        scores.append(row)
    return scores


def quote_series(directory):
    rows = collections.defaultdict(list)
    for row in read_rows(directory / "quotes.jsonl"):
        series = rows[row["symbol"]]
        if series and series[-1]["at"] == row["at"]:
            series[-1] = row
        else:
            series.append(row)
    return rows
