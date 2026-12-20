"""Compare two synchronized paper ledgers without re-simulating either account."""

import json
from datetime import datetime
from decimal import Decimal

from app.services.copy_outcomes import (
    ENTRY_FILL_ACTIONS,
    MANUAL_CLOSE_FILL_ID_PREFIX,
    RECOVERY_CLOSE_FILL_ID_PREFIX,
    TIME_LIMIT_CLOSE_FILL_ID_PREFIX,
)
from app.services.copy_policy import policy_fingerprint
from app.services.decision_history import canonical, digest
from app.services.decision_study import number
from app.services.paired_study import RETAINED, ROUNDING, Row, variant
from app.services.paper_attribution import curve_stats, reconcile
from app.services.paper_experiments import EXPERIMENT_POLICY_PREFIX
from app.services.paper_opportunities import execution_stats
from app.services.retained_risk import retained_metrics

ZERO = Decimal(0)
type Key = tuple[str, str, int]
SIZING_OUTPUTS = {
    "policyFingerprint",
    "inputFingerprint",
    "targetPositionUsd",
    "targetOrderUsd",
    "wireNotionalUsd",
    "wireExcessUsd",
    "estimatedFeeUsd",
    "wireMarginFraction",
    "executedNotionalUsd",
    "executedExcessUsd",
    "executedMarginFraction",
}


def validate(protocol: Row, version: str) -> str:
    base = protocol["settings"]
    if protocol["version"] != version or any(
        name.startswith(EXPERIMENT_POLICY_PREFIX) for name in base
    ):
        raise ValueError("Invalid control protocol")
    pair = protocol["accounts"]
    role_name, experiment = variant(version, protocol.get("timeoutHours"))
    if set(pair) != {"control", role_name}:
        raise ValueError("Invalid study accounts")
    if (
        pair["control"]["id"] == pair[role_name]["id"]
        or pair["control"]["key"] == pair[role_name]["key"]
    ):
        raise ValueError("Two distinct accounts required")
    for role, rules in (("control", None), (role_name, experiment)):
        spec = pair[role]
        settings = base | (rules.policy_settings() if rules else {})
        if spec["rules"] != (rules.payload() if rules else None) or spec[
            "policy"
        ] != policy_fingerprint(protocol["engine"], settings):
            raise ValueError(f"Only {next(iter(experiment.payload()))} may differ")
    return role_name


def source_inputs(rows: list[Row], issues: set[str]) -> dict[Key, str]:
    inputs: dict[Key, str] = {}
    for row in rows:
        source_id = row["sourceId"]
        if source_id.startswith(MANUAL_CLOSE_FILL_ID_PREFIX):
            issues.add("manual_intervention")
        if source_id.startswith(
            (
                "liquidation:",
                "ioc-retry:",
                RECOVERY_CLOSE_FILL_ID_PREFIX,
                TIME_LIMIT_CLOSE_FILL_ID_PREFIX,
            )
        ):
            continue
        data = row.get("research") or {}
        if data.get("exitRetry"):
            continue
        trace = row.get("trace") or {}
        if data.get("sequence") is None or not source_id or not data.get("activation"):
            issues.add("missing_source_evidence")
            continue
        key = (row["source"], source_id, data["sequence"])
        if key in inputs:
            issues.add("duplicate_source_part")
        if not trace.get("exchangeMs") or (row["opening"] and not trace.get("firstReceivedAt")):
            issues.add("missing_source_clock")
        # Policies, account exposure and simulated fills can legitimately diverge.
        inputs[key] = digest(
            {
                "part": {
                    k: row[k]
                    for k in (
                        "coin",
                        "side",
                        "plan",
                        "opening",
                        "sourcePrice",
                        "start",
                        "closeRatio",
                        "bookHash",
                    )
                },
                "source": {k: v for k, v in data.items() if k != "sizing"},
                "exchange": trace.get("exchangeMs"),
                "received": trace.get("firstReceivedAt"),
            }
        )
    return inputs


def entries(rows: list[Row], issues: set[str]) -> tuple[Row, set[Key]]:
    openings = {r["id"]: r for r in rows if r["opening"]}
    waited = {key for key, row in openings.items() if row["reason"] == "waiting_for_minimum"}
    entered_after_wait = 0
    filled: set[Key] = set()
    delays = []
    late = 0
    excess = wire = max_margin = ZERO
    missing = 0
    for row in rows:
        if row["action"] not in ENTRY_FILL_ACTIONS:
            continue
        research = row.get("research") or {}
        sizing = research.get("sizing")
        if not sizing or not SIZING_OUTPUTS.issubset(sizing):
            missing += 1
        else:
            inputs = {k: v for k, v in sizing.items() if k not in SIZING_OUTPUTS}
            if sizing["policyFingerprint"] != row["policy"] or sizing[
                "inputFingerprint"
            ] != policy_fingerprint(row["policy"], inputs):
                issues.add("invalid_sizing_fingerprint")
            actual = number(row["notional"])
            extra = max(ZERO, actual - number(sizing["targetOrderUsd"]))
            if actual != number(sizing["executedNotionalUsd"]) or extra != number(
                sizing["executedExcessUsd"]
            ):
                issues.add("inconsistent_sizing")
            excess += extra
            wire += number(sizing["wireExcessUsd"])
            max_margin = max(max_margin, number(sizing["executedMarginFraction"]))
        opening = openings.get(row["lifecycle"])
        if not opening:
            issues.add("unlinked_entry")
            continue
        sequence = (opening.get("research") or {}).get("sequence")
        if sequence is None:
            issues.add("missing_source_evidence")
            continue
        key = (opening["source"], opening["sourceId"], sequence)
        if key in filled:
            continue
        filled.add(key)
        entered_after_wait += int(opening["id"] in waited)
        late += int(opening["id"] != row["id"])
        received = (opening.get("trace") or {}).get("firstReceivedAt")
        executed = (row.get("trace") or {}).get("simulatedAt")
        if received and executed:
            delta = datetime.fromisoformat(executed) - datetime.fromisoformat(received)
            if delta.total_seconds() >= 0:
                delays.append(delta.total_seconds() * 1000)
    if missing:
        issues.add("missing_sizing")
    return {
        "sourceOpenings": len(openings),
        "waitedForMinimum": len(waited),
        "enteredAfterWaiting": entered_after_wait,
        "unfilledAfterWaiting": len(waited) - entered_after_wait,
        "entered": len(filled),
        "unfilledAtCutoff": len(openings) - len(filled),
        "enteredOnLaterFill": late,
        "meanOpeningToEntryMs": sum(delays) / len(delays)
        if delays and len(delays) == len(filled)
        else None,
        "missingEntryClocks": len(filled) - len(delays),
        "executedExcessUsd": None if missing else excess,
        "wireExcessUsd": None if missing else wire,
        "maxEntryMarginFraction": None if missing or not filled else max_margin,
        "missingSizing": missing,
    }, filled


def account_result(protocol: Row, role: str, evidence: Row) -> tuple[Row, dict[Key, str], set[Key]]:
    spec = protocol["accounts"][role]
    points, rows = evidence["points"], evidence["events"]
    start, end = (datetime.fromisoformat(protocol[k]) for k in ("start", "end"))
    interval = int(protocol["settings"]["paper_copy_equity_snapshot_seconds"])
    if not points or interval <= 0 or end <= start:
        raise ValueError("Invalid sampling window")
    issues: set[str] = set()
    first, last = points[0]["state"], points[-1]["state"]
    amount = number(protocol["balance"])
    if (
        not points[0]["boundary"]
        or first["inventory"]
        or first.get("pending")
        or amount <= 0
        or first["equity"] is None
        or number(first["equity"]) != amount
        or number(first["cash"]) != amount
        or any(number(first[k]) for k in ("realized", "fees", "funding"))
    ):
        issues.add("invalid_baseline")
    path: list[tuple[datetime, Decimal | None]] = []
    for index, point in enumerate(points):
        at, state = datetime.fromisoformat(point["at"]), point["state"]
        if (index == 0 and at != start) or at > end or (path and at <= path[-1][0]):
            issues.add("invalid_clock")
        if point["policy"] != spec["policy"] or (index and point["boundary"]):
            issues.add("policy_changed")
        if state.get("copyStartedAt") != protocol["start"]:
            issues.add("activation_changed")
        if not state["enabled"] or state.get("issue") or state.get("ledgerBlocked"):
            issues.add("invalid_account_state")
        path.append((at, None if state["equity"] is None else number(state["equity"])))
    curve = curve_stats(path, interval)
    if curve["gaps"] or len(points) < 2 or (end - path[-1][0]).total_seconds() > 2 * interval:
        issues.add("incomplete_window")
    for row in rows:
        if role != "timeout" and row["sourceId"].startswith(TIME_LIMIT_CLOSE_FILL_ID_PREFIX):
            issues.add("unexpected_timeout")
        if row["policy"] != spec["policy"]:
            issues.add("policy_changed")
        if not start <= datetime.fromisoformat(row["recorded"]) <= path[-1][0]:
            issues.add("event_outside_window")
    result = reconcile(first, last)
    if not result or abs(result["residual"]) > Decimal("1e-8"):
        issues.add("unreconciled_equity")
    for key, field in (("fee", "fees"), ("realized", "realized")):
        total = sum((number(r[key] or 0) for r in rows), ZERO)
        if abs(total - number(last[field])) > Decimal("1e-8"):
            issues.add("unreconciled_orders")
    funding = evidence["funding"]
    if protocol["settings"]["paper_copy_funding_enabled"]:
        if any(f["status"] != "settled" or f["amount"] is None for f in funding) or abs(
            sum((number(f["amount"] or 0) for f in funding), ZERO) - number(last["funding"])
        ) > Decimal("1e-8"):
            issues.add("unsettled_funding")
    sources = source_inputs(rows, issues)
    metrics, filled = entries(rows, issues)
    if protocol["version"] == RETAINED:
        metrics.update(retained_metrics(evidence, protocol["timeoutHours"], issues))
    return (
        {
            "issues": sorted(issues),
            "samples": len(path),
            "lastSample": path[-1][0],
            "netReturn": result["return"] if result and not issues else None,
            "reconciliation": result,
            "curve": curve,
            "execution": execution_stats(rows),
            "inputsHash": digest(sorted(sources.items())),
            **metrics,
        },
        sources,
        filled,
    )


def report(study: Row, *, version: str = ROUNDING) -> Row:
    protocol = study["protocol"]
    role = validate(protocol, version)
    control, left, a = account_result(protocol, "control", study["control"])
    treatment, right, b = account_result(protocol, role, study[role])
    issues = set(control["issues"]) | set(treatment["issues"])
    if [p["at"] for p in study["control"]["points"]] != [p["at"] for p in study[role]["points"]]:
        issues.add("unaligned_samples")
    mismatches = [k for k in left.keys() & right.keys() if left[k] != right[k]]
    if left != right:
        issues.add("different_source_inputs")
    elif list(left) != list(right):
        issues.add("different_source_order")
    if not control["sourceOpenings"]:
        issues.add("no_source_openings")
    if version == RETAINED:
        for first, second in zip(study["control"]["points"], study[role]["points"], strict=False):
            x = first["state"].get("sourceActivity") or {}
            y = second["state"].get("sourceActivity") or {}
            if any(x[s] != y[s] for s in x.keys() & y.keys()):
                issues.add("different_selection")
        if not treatment["forcedExecutions"]:
            issues.add(
                "no_timeout_execution" if treatment["overdueSamples"] else "no_timeout_observed"
            )
        if any(result["curve"]["worst24h"] is None for result in (treatment, control)):
            issues.add("missing_24h_history")
    elif not treatment["waitedForMinimum"]:
        issues.add("no_minimum_wait_observed")
    difference = None
    if not issues:
        difference = {
            k: treatment[k] - control[k]
            for k in ("netReturn", "executedExcessUsd", "wireExcessUsd", "unfilledAtCutoff")
        }
        difference["maxDrawdown"] = (
            treatment["curve"]["maxDrawdown"] - control["curve"]["maxDrawdown"]
        )
        difference["partialExecutions"] = (
            treatment["execution"]["partialExecutions"] - control["execution"]["partialExecutions"]
        )
        if version == RETAINED:
            difference["worst24h"] = treatment["curve"]["worst24h"] - control["curve"]["worst24h"]
            for name in ("retainedPositionHours", "retainedNotionalHoursUsd", "forcedExitCostUsd"):
                difference[name] = treatment[name] - control[name]
    return json.loads(
        canonical(
            {
                "id": study["id"],
                "protocolHash": digest(protocol),
                "issues": sorted(issues),
                "control": control,
                role: treatment,
                f"{role}MinusControl": difference,
                **({"timeoutHours": protocol["timeoutHours"]} if version == RETAINED else {}),
                "sourceParts": {
                    "controlOnly": sorted(left.keys() - right.keys()),
                    f"{role}Only": sorted(right.keys() - left.keys()),
                    "different": sorted(mismatches),
                    "matched": len(left.keys() & right.keys()) - len(mismatches),
                },
                "entries": {
                    "controlOnly": sorted(a - b),
                    f"{role}Only": sorted(b - a),
                    "both": len(a & b),
                },
            }
        )
    )
