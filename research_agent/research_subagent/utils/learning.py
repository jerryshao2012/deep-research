"""Pattern learning from eval history for data-driven improvement.

Read-only analysis module.  Reads JSONL eval history, identifies trends,
generates actionable improvement suggestions, and computes robust baselines
from historical data (improving on the single-run baseline in eval_tracking.py).

None of these functions auto-apply changes — they produce reports for
developer review.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import statistics
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from research_agent.research_subagent.utils.eval_tracking import (
    append_jsonl,
    get_git_sha,
    load_jsonl,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

# Default window for trend analysis.
_DEFAULT_WINDOW_DAYS = 30

# Number of recent runs to aggregate for a robust baseline.
_BASELINE_WINDOW_SIZE = 10

DEFAULT_SIM_LEDGER_PATH = Path("./output/eval_history/sim_ledger.jsonl")
FALLBACK_SIM_LEDGER_PATH = Path(".deepagents/sim_ledger.jsonl")
_VALID_SIM_STATUSES = frozenset({"active", "discarded", "superseded", "trial"})


# ---------------------------------------------------------------------------
# Trend analysis
# ---------------------------------------------------------------------------


def analyze_eval_trends(
        history_dir: Path,
        window_days: int = _DEFAULT_WINDOW_DAYS,
) -> dict[str, Any]:
    """Analyze eval history for quality trends over the given time window.

    Args:
        history_dir: Directory containing ``*.jsonl`` eval history files.
        window_days: How many days back to analyze.

    Returns:
        A dict with keys: ``window_days``, ``record_count``,
        ``avg_success_rate``, ``avg_token_efficiency``, ``avg_latency``,
        ``top_failure_patterns``, ``topic_failure_rates`` (only when
        ``EVAL_LOG_QUESTIONS`` was enabled), ``experiments`` (A/B test results
        when experiment_id is present).
    """
    cutoff = datetime.now(UTC) - timedelta(days=window_days)

    # Collect all records within the window.
    records: list[dict[str, Any]] = []
    for jsonl_path in sorted(history_dir.glob("*.jsonl")):
        for rec in load_jsonl(jsonl_path):
            ts = rec.get("timestamp_utc", "")
            try:
                rec_time = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if rec_time >= cutoff:
                    records.append(rec)
            except (ValueError, TypeError):
                # Records without valid timestamps are included (best effort).
                records.append(rec)

    if not records:
        return {
            "window_days": window_days,
            "record_count": 0,
            "message": "No records found in the analysis window.",
        }

    # ── Aggregate metrics ──────────────────────────────────────────────
    success_rates: list[float] = []
    total_tokens_list: list[int] = []
    latencies: list[float] = []
    correction_types: dict[str, int] = {}
    verification_root_causes: dict[str, int] = {}
    model_buckets: dict[str, dict[str, Any]] = {}
    topic_failures: dict[str, list[float]] = {}  # topic → list of success rates
    experiment_groups: dict[str, list[dict[str, Any]]] = {}

    for rec in records:
        metrics = rec.get("metrics", {})
        summary = rec.get("summary", {})
        family = normalize_model_family(str(rec.get("model_name", "") or ""))
        bucket = model_buckets.setdefault(
            family, {"runs": 0, "success_rates": [], "root_causes": {}}
        )
        bucket["runs"] += 1

        # Success rate
        sr = summary.get(
            "success_rate",
            metrics.get("tool_execution", {}).get("success_rate", 0),
        )
        if isinstance(sr, (int, float)):
            success_rates.append(float(sr))
            bucket["success_rates"].append(float(sr))

        # Token efficiency
        tt = summary.get(
            "total_tokens",
            metrics.get("token_efficiency", {}).get("total_tokens", 0),
        )
        if isinstance(tt, (int, float)) and tt > 0:
            total_tokens_list.append(int(tt))

        # Latency
        rt = rec.get("runtime_seconds", 0)
        if isinstance(rt, (int, float)) and rt > 0:
            latencies.append(float(rt))

        # Correction types (failure patterns)
        corrections = metrics.get("self_correction", {})
        for ctype in corrections.get("correction_types", []):
            correction_types[ctype] = correction_types.get(ctype, 0) + 1

        # Verification root causes (Step 1 -> Step 2 bridge)
        verif = metrics.get("verification", {})
        for rc in verif.get("root_causes", []):
            rc_str = str(rc)
            verification_root_causes[rc_str] = verification_root_causes.get(rc_str, 0) + 1
            bucket["root_causes"][rc_str] = bucket["root_causes"].get(rc_str, 0) + 1

        # Topic failure rates (only when questions were logged).
        ctx = rec.get("context", {})
        subject = ctx.get("subject", "")
        if subject and subject != "[REDACTED]":
            topic = _topic_bucket(subject)
            topic_failures.setdefault(topic, []).append(
                float(sr) if isinstance(sr, (int, float)) else 0.0
            )

        # Experiment groups.
        exp_id = rec.get("experiment_id")
        if exp_id:
            experiment_groups.setdefault(exp_id, []).append(rec)

    # ── Top failure patterns ──────────────────────────────────────────
    sorted_patterns = sorted(
        correction_types.items(), key=lambda x: x[1], reverse=True
    )
    top_failure_patterns = [
        {"pattern": p, "count": c} for p, c in sorted_patterns[:3]
    ]

    # ── Topic failure rates ───────────────────────────────────────────
    topic_failure_rates: dict[str, float] = {}
    for topic, rates in topic_failures.items():
        if rates:
            topic_failure_rates[topic] = 1.0 - (sum(rates) / len(rates))

    # ── Experiment comparisons ────────────────────────────────────────
    experiment_summaries: dict[str, dict[str, Any]] = {}
    for exp_id, exp_recs in experiment_groups.items():
        exp_srs = []
        exp_tokens = []
        for r in exp_recs:
            s = r.get("summary", {})
            sr_v = s.get("success_rate", 0)
            tt_v = s.get("total_tokens", 0)
            if isinstance(sr_v, (int, float)):
                exp_srs.append(float(sr_v))
            if isinstance(tt_v, (int, float)) and tt_v > 0:
                exp_tokens.append(int(tt_v))
        variants = set(
            r.get("variant", "default") for r in exp_recs
        )
        experiment_summaries[exp_id] = {
            "record_count": len(exp_recs),
            "variants": sorted(variants),
            "avg_success_rate": (
                sum(exp_srs) / len(exp_srs) if exp_srs else None
            ),
            "avg_tokens": (
                sum(exp_tokens) / len(exp_tokens) if exp_tokens else None
            ),
        }

    sorted_verif_causes = [
        {"root_cause": rc, "count": cnt}
        for rc, cnt in sorted(
            verification_root_causes.items(), key=lambda x: x[1], reverse=True
        )
    ]
    model_breakdown = {
        fam: {
            "runs": data["runs"],
            "avg_success_rate": (
                sum(data["success_rates"]) / len(data["success_rates"])
                if data["success_rates"]
                else None
            ),
            "root_causes": data["root_causes"],
        }
        for fam, data in model_buckets.items()
    }

    return {
        "window_days": window_days,
        "record_count": len(records),
        "avg_success_rate": (
            sum(success_rates) / len(success_rates) if success_rates else None
        ),
        "avg_total_tokens": (
            sum(total_tokens_list) / len(total_tokens_list)
            if total_tokens_list
            else None
        ),
        "avg_latency_seconds": (
            sum(latencies) / len(latencies) if latencies else None
        ),
        "top_failure_patterns": top_failure_patterns,
        "verification_root_causes": sorted_verif_causes,
        "model_breakdown": model_breakdown,
        "topic_failure_rates": topic_failure_rates,
        "experiments": experiment_summaries,
    }


def _topic_bucket(subject: str) -> str:
    """Heuristic topic bucketing for aggregation.

    Uses the first 3 words as a coarse bucket — sufficient for trend
    spotting without storing full questions.
    """
    words = subject.strip().split()[:3]
    return " ".join(words).lower() if words else "unknown"


# ---------------------------------------------------------------------------
# Improvement suggestions
# ---------------------------------------------------------------------------


def generate_improvement_suggestions(analysis: dict[str, Any]) -> str:
    """Generate human-readable improvement suggestions from trend analysis.

    Args:
        analysis: Result dict from ``analyze_eval_trends``.

    Returns:
        Markdown string with actionable suggestions.
    """
    if analysis.get("record_count", 0) == 0:
        return (
            "# Improvement Suggestions\n\n"
            "No eval records found. Enable eval tracking to collect data.\n"
        )

    lines: list[str] = [
        "# Improvement Suggestions",
        "",
        f"Based on {analysis['record_count']} runs over "
        f"the last {analysis['window_days']} days.",
        "",
    ]

    # Success rate check.
    avg_sr = analysis.get("avg_success_rate")
    if avg_sr is not None:
        if avg_sr < 0.80:
            lines.append(
                f"- **Low tool success rate ({avg_sr:.1%})**: "
                "Investigate tool failure logs. Consider increasing retry "
                "budget or adding fallback search providers."
            )
        elif avg_sr > 0.95:
            lines.append(
                f"- Tool success rate is healthy ({avg_sr:.1%})."
            )

    # Token efficiency.
    avg_tokens = analysis.get("avg_total_tokens")
    if avg_tokens is not None and avg_tokens > 50000:
        lines.append(
            f"- **High token usage ({avg_tokens:,.0f} avg)**: "
            "Review prompt length and sub-agent iteration limits. "
            "Consider reducing MAX_RESEARCHER_ITERATIONS."
        )

    # Latency.
    avg_lat = analysis.get("avg_latency_seconds")
    if avg_lat is not None and avg_lat > 120:
        lines.append(
            f"- **High latency ({avg_lat:.0f}s avg)**: "
            "Check for blocking operations in the research pipeline. "
            "Consider reducing wiki ingest timeout or citation spot-checks."
        )

    # Failure patterns.
    top_patterns = analysis.get("top_failure_patterns", [])
    if top_patterns:
        lines.append("")
        lines.append("## Top Failure Patterns")
        for p in top_patterns:
            lines.append(f"- `{p['pattern']}`: {p['count']} occurrences")

    # Verification root causes.
    verif_causes = analysis.get("verification_root_causes", [])
    if verif_causes:
        lines.append("")
        lines.append("## Top Verification Root Causes")
        for item in verif_causes[:5]:
            lines.append(f"- `{item['root_cause']}`: {item['count']} occurrences")

    # Topic failure rates.
    topic_rates = analysis.get("topic_failure_rates", {})
    if topic_rates:
        high_failure_topics = [
            (t, r) for t, r in topic_rates.items() if r > 0.3
        ]
        if high_failure_topics:
            lines.append("")
            lines.append("## High-Failure Topics")
            for topic, rate in sorted(
                    high_failure_topics, key=lambda x: x[1], reverse=True
            ):
                lines.append(f"- `{topic}`: {rate:.1%} failure rate")

    # Experiment comparisons.
    experiments = analysis.get("experiments", {})
    if len(experiments) > 1:
        lines.append("")
        lines.append("## Experiment Comparisons")
        for exp_id, summary in experiments.items():
            lines.append(
                f"- **{exp_id}** ({', '.join(summary['variants'])}): "
                f"SR={summary['avg_success_rate']:.1%}, "
                f"tokens={summary['avg_tokens']:,.0f}"
                if summary["avg_success_rate"] is not None
                else f"- **{exp_id}**: insufficient data"
            )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Robust baseline computation
# ---------------------------------------------------------------------------


def compute_baseline_from_history(
        history_dir: Path,
        manifest_hash_value: str | None = None,
        window_size: int = _BASELINE_WINDOW_SIZE,
) -> dict[str, Any] | None:
    """Compute a statistically robust baseline from the most recent N runs.

    Improves on ``latest_baseline`` (eval_tracking.py) which uses only a
    single run — median aggregation is more stable against outliers.

    Args:
        history_dir: Directory containing ``*.jsonl`` eval history files.
        manifest_hash_value: Optional filter — only aggregate runs with
            this manifest hash.  If None, aggregates ALL recent runs.
        window_size: Number of most recent matching runs to include.

    Returns:
        Dict with ``record_count``, ``median_success_rate``,
        ``median_total_tokens``, ``median_latency_seconds``, and
        ``record_count`` — or None if no matching records found.
    """
    records: list[dict[str, Any]] = []
    for jsonl_path in sorted(history_dir.glob("*.jsonl"), reverse=True):
        for rec in load_jsonl(jsonl_path):
            if manifest_hash_value is not None:
                if rec.get("manifest_hash") != manifest_hash_value:
                    continue
            records.append(rec)
            if len(records) >= window_size * 3:
                break
        if len(records) >= window_size * 3:
            break

    if not records:
        return None

    # Sort by timestamp descending, take the most recent N.
    records.sort(
        key=lambda r: r.get("timestamp_utc", ""), reverse=True
    )
    recent = records[:window_size]

    success_rates: list[float] = []
    total_tokens: list[int] = []
    latencies: list[float] = []

    for rec in recent:
        metrics = rec.get("metrics", {})
        summary = rec.get("summary", {})

        sr = summary.get(
            "success_rate",
            metrics.get("tool_execution", {}).get("success_rate", 0),
        )
        if isinstance(sr, (int, float)):
            success_rates.append(float(sr))

        tt = summary.get(
            "total_tokens",
            metrics.get("token_efficiency", {}).get("total_tokens", 0),
        )
        if isinstance(tt, (int, float)) and tt > 0:
            total_tokens.append(int(tt))

        rt = rec.get("runtime_seconds", 0)
        if isinstance(rt, (int, float)) and rt > 0:
            latencies.append(float(rt))

    return {
        "record_count": len(recent),
        "manifest_hash": manifest_hash_value,
        "median_success_rate": (
            statistics.median(success_rates) if success_rates else None
        ),
        "median_total_tokens": (
            statistics.median(total_tokens) if total_tokens else None
        ),
        "median_latency_seconds": (
            statistics.median(latencies) if latencies else None
        ),
    }


# ---------------------------------------------------------------------------
# Self-Improvement Memory (SIM) Ledger & Continual RSI (arXiv:2611.18856)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SIMEntry:
    """Structured record of one harness optimization attempt in SIM."""

    root_cause_id: str
    hypothesis: str
    target: str
    edit_summary: str
    rationale: str
    predicted_outcome: str
    observed_outcome: dict[str, Any]
    provenance: dict[str, Any]
    mutation_operator: str = "manual"
    lesson: str = ""
    status: str = "trial"


def normalize_model_family(model_name: str) -> str:
    """Map raw model identifiers to canonical model families for CRSI transfer."""
    # ponytail: prefix heuristic; upgrade to provider registry metadata if custom aliases proliferate
    raw = (model_name or "").strip().lower()
    if not raw or raw == "n/a":
        return "unknown"
    if raw == "*":
        return "*"
    if "claude" in raw or "anthropic" in raw:
        return "anthropic"
    if "gemini" in raw:
        return "gemini"
    if raw.startswith(("gpt-", "o1", "o3", "o4")) or "openai" in raw:
        return "openai"
    if ":" in raw or raw.startswith(("glm", "qwen", "llama", "mistral", "deepseek", "gemma", "phi")):
        return "ollama_local"
    return "other"


def record_sim_entry(
        ledger_path: Path,
        entry: SIMEntry | Mapping[str, Any],
) -> dict[str, Any]:
    """Validate, stamp provenance, and append one SIM attempt to the JSONL ledger."""
    payload = asdict(entry) if isinstance(entry, SIMEntry) else dict(entry)
    for req in ("root_cause_id", "hypothesis", "target", "edit_summary", "rationale"):
        if not str(payload.get(req, "")).strip():
            raise ValueError(f"SIM entry missing required field: {req}")

    status = str(payload.get("status", "trial")).strip().lower()
    if status not in _VALID_SIM_STATUSES:
        raise ValueError(f"Unsupported SIM status: {status}")
    payload["status"] = status
    payload.setdefault("predicted_outcome", "")
    payload.setdefault("observed_outcome", {})
    payload.setdefault("mutation_operator", "manual")
    payload.setdefault("lesson", "")

    prov = dict(payload.get("provenance") or {})
    model_name = str(prov.get("model_name") or os.environ.get("MODEL_NAME", "unknown"))
    prov["model_name"] = model_name
    prov.setdefault("model_family", normalize_model_family(model_name))
    prov.setdefault("skill", "*")
    prov.setdefault("git_sha", get_git_sha())
    prov.setdefault("timestamp_utc", utc_now_iso())
    payload["provenance"] = prov

    append_jsonl(ledger_path, payload)
    return payload


def _load_merged_sim_records(
        ledger_path: Path,
        extra_paths: Sequence[Path] = (),
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()
    for candidate in (*extra_paths, ledger_path):
        resolved = candidate.resolve() if candidate.exists() else candidate
        if resolved in seen_paths or not candidate.exists():
            continue
        seen_paths.add(resolved)
        records.extend(load_jsonl(candidate))
    return records


def group_sim_by_root_cause(
        ledger_path: Path,
        *,
        extra_ledger_paths: Sequence[Path] = (),
) -> dict[str, list[dict[str, Any]]]:
    """Group all historical SIM edits by root_cause_id while retaining failed attempts."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for rec in _load_merged_sim_records(ledger_path, extra_ledger_paths):
        rc_id = str(rec.get("root_cause_id", "")).strip()
        if rc_id:
            grouped.setdefault(rc_id, []).append(rec)
    return grouped


def format_sim_for_optimizer(
        ledger_path: Path,
        *,
        target: str | None = None,
        model_name: str | None = None,
) -> str:
    """Format grouped SIM history for Proposer/Selector prompts."""
    grouped = group_sim_by_root_cause(
        ledger_path, extra_ledger_paths=(FALLBACK_SIM_LEDGER_PATH,)
    )
    if not grouped:
        return "# Self-Improvement Memory (SIM)\n\nNo prior SIM entries recorded.\n"

    filter_family = normalize_model_family(model_name) if model_name else None
    lines = ["# Self-Improvement Memory (SIM)", ""]
    shown = 0
    for rc_id, attempts in grouped.items():
        filtered = [
            a for a in attempts
            if (target is None or target in str(a.get("target", "")))
            and (
                filter_family is None
                or a.get("provenance", {}).get("model_family") in {filter_family, "*"}
            )
        ]
        if not filtered:
            continue
        shown += 1
        lines.append(f"## Root Cause: `{rc_id}` ({len(filtered)} attempt(s))")
        for idx, att in enumerate(filtered, 1):
            prov = att.get("provenance", {})
            lines.append(
                f"{idx}. **[{att.get('status', 'trial')}]** target=`{att.get('target')}` "
                f"model=`{prov.get('model_name', 'unknown')}` ({prov.get('model_family', 'unknown')}) "
                f"op=`{att.get('mutation_operator', 'manual')}`"
            )
            lines.append(f"   - Hypothesis: {att.get('hypothesis')}")
            lines.append(f"   - Edit: {att.get('edit_summary')} (Rationale: {att.get('rationale')})")
            lines.append(
                f"   - Predicted: {att.get('predicted_outcome')} | "
                f"Observed: {json.dumps(att.get('observed_outcome', {}), sort_keys=True)}"
            )
            if att.get("lesson"):
                lines.append(f"   - Validated lesson: {att['lesson']}")
        lines.append("")

    if shown == 0:
        lines.append("No matching SIM entries for the requested filter.")
    return "\n".join(lines).rstrip() + "\n"


def resolve_active_harness_lessons(
        ledger_path: Path,
        *,
        model_name: str,
        skill: str | None = None,
        max_lessons: int = 5,
        fallback_paths: Sequence[Path] = (),
) -> list[str]:
    """Resolve active, non-superseded SIM lessons matching the current model family and skill."""
    family = normalize_model_family(model_name)
    active_skill = (skill or "research").strip()
    # Track latest winning/superseding state per (root_cause_id, scope_family)
    latest_by_scope: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in _load_merged_sim_records(ledger_path, fallback_paths):
        rc_id = str(rec.get("root_cause_id", "")).strip()
        status = str(rec.get("status", "")).strip().lower()
        if not rc_id or status not in {"active", "superseded"}:
            continue
        prov = rec.get("provenance") or {}
        rec_family = str(prov.get("model_family") or normalize_model_family(str(prov.get("model_name", ""))))
        rec_skill = str(prov.get("skill") or "*").strip()
        if rec_family not in {family, "*"}:
            continue
        if rec_skill not in {active_skill, "*"}:
            continue
        latest_by_scope[(rc_id, rec_family)] = rec

    lessons: list[str] = []
    superseded_ids = {
        rc_id
        for (rc_id, scope_fam), rec in latest_by_scope.items()
        if scope_fam == family and rec.get("status") == "superseded"
    }
    for (rc_id, _scope_fam), rec in latest_by_scope.items():
        if rc_id in superseded_ids or rec.get("status") != "active":
            continue
        lesson = str(rec.get("lesson", "")).strip()
        if lesson and lesson not in lessons:
            lessons.append(lesson)
            if len(lessons) >= max_lessons:
                break
    return lessons


# ---------------------------------------------------------------------------
# CLI Entrypoint (`python -m research_agent.research_subagent.utils.learning`)
# ---------------------------------------------------------------------------


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Analyze eval history trends and manage Self-Improvement Memory (SIM)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_trends = sub.add_parser("trends", help="Print improvement suggestions from eval history")
    p_trends.add_argument("--history-dir", default="./output/eval_history")
    p_trends.add_argument("--window-days", type=int, default=_DEFAULT_WINDOW_DAYS)

    p_show = sub.add_parser("sim-show", help="Display SIM ledger grouped by root cause")
    p_show.add_argument(
        "--ledger",
        default=os.environ.get("SIM_LEDGER_FILE", str(DEFAULT_SIM_LEDGER_PATH)),
    )
    p_show.add_argument("--target", default=None)
    p_show.add_argument("--model", default=None)

    p_rec = sub.add_parser("sim-record", help="Record an optimization attempt in SIM")
    p_rec.add_argument(
        "--ledger",
        default=os.environ.get("SIM_LEDGER_FILE", str(DEFAULT_SIM_LEDGER_PATH)),
    )
    p_rec.add_argument("--root-cause", required=True)
    p_rec.add_argument("--hypothesis", required=True)
    p_rec.add_argument("--target", required=True)
    p_rec.add_argument("--edit", required=True)
    p_rec.add_argument("--rationale", required=True)
    p_rec.add_argument("--predicted", default="")
    p_rec.add_argument("--observed-json", default="{}")
    p_rec.add_argument("--operator", default="manual")
    p_rec.add_argument("--model", default=os.environ.get("MODEL_NAME", "unknown"))
    p_rec.add_argument("--skill", default="*")
    p_rec.add_argument("--status", choices=sorted(_VALID_SIM_STATUSES), default="trial")
    p_rec.add_argument("--lesson", default="")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute CLI subcommands for trend analysis and SIM management."""
    args = _build_cli_parser().parse_args(argv)
    if args.command == "trends":
        analysis = analyze_eval_trends(Path(args.history_dir), window_days=args.window_days)
        sys.stdout.write(generate_improvement_suggestions(analysis))
        return 0
    if args.command == "sim-show":
        sys.stdout.write(
            format_sim_for_optimizer(
                Path(args.ledger), target=args.target, model_name=args.model
            )
        )
        return 0
    if args.command == "sim-record":
        observed = json.loads(args.observed_json)
        saved = record_sim_entry(
            Path(args.ledger),
            SIMEntry(
                root_cause_id=args.root_cause,
                hypothesis=args.hypothesis,
                target=args.target,
                edit_summary=args.edit,
                rationale=args.rationale,
                predicted_outcome=args.predicted,
                observed_outcome=observed if isinstance(observed, dict) else {"value": observed},
                provenance={"model_name": args.model, "skill": args.skill},
                mutation_operator=args.operator,
                lesson=args.lesson,
                status=args.status,
            ),
        )
        sys.stdout.write(json.dumps(saved, sort_keys=True) + "\n")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
