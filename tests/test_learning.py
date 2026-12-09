"""Tests for pattern learning from eval history."""

from __future__ import annotations

import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from research_agent.research_subagent.utils.learning import (
    _topic_bucket,
    analyze_eval_trends,
    compute_baseline_from_history,
    generate_improvement_suggestions,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_record(
        timestamp: str,
        success_rate: float = 0.9,
        total_tokens: int = 10000,
        runtime_seconds: float = 60.0,
        experiment_id: str | None = None,
        variant: str | None = None,
        subject: str | None = None,
) -> dict:
    """Build a synthetic eval record for testing."""
    return {
        "timestamp_utc": timestamp,
        "model_name": "test-model",
        "context": {"subject": subject or "[REDACTED]"},
        "runtime_seconds": runtime_seconds,
        "summary": {
            "success_rate": success_rate,
            "total_tokens": total_tokens,
        },
        "metrics": {
            "tool_execution": {"success_rate": success_rate},
            "token_efficiency": {"total_tokens": total_tokens},
        },
        "experiment_id": experiment_id,
        "variant": variant,
    }


@pytest.fixture
def history_dir():
    """Create a temporary directory with synthetic eval history."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        now = datetime.now(timezone.utc)
        records = [
            _make_record(
                (now - timedelta(days=4)).isoformat(), 0.85, 12000, 55.0
            ),
            _make_record(
                (now - timedelta(days=3)).isoformat(), 0.90, 11000, 50.0
            ),
            _make_record(
                (now - timedelta(days=2)).isoformat(), 0.88, 13000, 65.0
            ),
            _make_record(
                (now - timedelta(days=1)).isoformat(), 0.92, 10000, 48.0
            ),
            _make_record(now.isoformat(), 0.95, 9000, 42.0),
        ]
        jsonl_path = tmp_path / "server_runs.jsonl"
        with jsonl_path.open("w") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
        yield tmp_path


@pytest.fixture
def history_dir_with_experiments():
    """Synthetic history with A/B experiment data."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        now = datetime.now(timezone.utc)
        records = [
            _make_record(
                (now - timedelta(days=3)).isoformat(), 0.80, 15000, 70.0,
                experiment_id="prompt-v2", variant="control",
            ),
            _make_record(
                (now - timedelta(days=2)).isoformat(), 0.82, 14800, 68.0,
                experiment_id="prompt-v2", variant="control",
            ),
            _make_record(
                (now - timedelta(days=1)).isoformat(), 0.90, 12000, 55.0,
                experiment_id="prompt-v2", variant="treatment",
            ),
            _make_record(
                now.isoformat(), 0.91, 11800, 52.0,
                experiment_id="prompt-v2", variant="treatment",
            ),
        ]
        jsonl_path = tmp_path / "server_runs.jsonl"
        with jsonl_path.open("w") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
        yield tmp_path


# ---------------------------------------------------------------------------
# _topic_bucket
# ---------------------------------------------------------------------------


class TestTopicBucket:
    def test_short_subject(self):
        assert _topic_bucket("What is AI") == "what is ai"

    def test_long_subject_truncated(self):
        result = _topic_bucket("Compare Python vs JavaScript for web development")
        assert result == "compare python vs"

    def test_empty_subject(self):
        assert _topic_bucket("") == "unknown"


# ---------------------------------------------------------------------------
# analyze_eval_trends
# ---------------------------------------------------------------------------


class TestAnalyzeEvalTrends:
    def test_basic_analysis(self, history_dir):
        analysis = analyze_eval_trends(history_dir, window_days=30)
        assert analysis["record_count"] == 5
        assert analysis["avg_success_rate"] is not None
        assert 0.85 <= analysis["avg_success_rate"] <= 0.95
        assert analysis["avg_total_tokens"] is not None

    def test_empty_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            analysis = analyze_eval_trends(Path(tmp), window_days=30)
            assert analysis["record_count"] == 0
            assert "message" in analysis

    def test_respects_window(self, history_dir):
        # Only 1 day window — should only see the last record.
        analysis = analyze_eval_trends(history_dir, window_days=1)
        assert analysis["record_count"] == 1

    def test_experiment_groups(self, history_dir_with_experiments):
        analysis = analyze_eval_trends(
            history_dir_with_experiments, window_days=30
        )
        assert "experiments" in analysis
        assert "prompt-v2" in analysis["experiments"]
        exp = analysis["experiments"]["prompt-v2"]
        assert exp["record_count"] == 4


# ---------------------------------------------------------------------------
# generate_improvement_suggestions
# ---------------------------------------------------------------------------


class TestGenerateImprovementSuggestions:
    def test_empty_analysis(self):
        text = generate_improvement_suggestions({
            "window_days": 30,
            "record_count": 0,
        })
        assert "No eval records found" in text

    def test_with_failure_patterns(self):
        analysis = {
            "window_days": 30,
            "record_count": 50,
            "avg_success_rate": 0.75,
            "avg_total_tokens": 60000,
            "avg_latency_seconds": 150,
            "top_failure_patterns": [
                {"pattern": "retry_same_tool", "count": 12},
            ],
            "topic_failure_rates": {},
            "experiments": {},
        }
        text = generate_improvement_suggestions(analysis)
        assert "Low tool success rate" in text
        assert "High token usage" in text
        assert "High latency" in text
        assert "retry_same_tool" in text

    def test_healthy_metrics(self):
        analysis = {
            "window_days": 30,
            "record_count": 50,
            "avg_success_rate": 0.97,
            "avg_total_tokens": 8000,
            "avg_latency_seconds": 30,
            "top_failure_patterns": [],
            "topic_failure_rates": {},
            "experiments": {},
        }
        text = generate_improvement_suggestions(analysis)
        assert "healthy" in text.lower()


# ---------------------------------------------------------------------------
# compute_baseline_from_history
# ---------------------------------------------------------------------------


class TestComputeBaselineFromHistory:
    def test_median_baseline(self, history_dir):
        result = compute_baseline_from_history(
            history_dir, window_size=5
        )
        assert result is not None
        assert result["record_count"] == 5
        # Median of [0.85, 0.88, 0.90, 0.92, 0.95] = 0.90
        assert result["median_success_rate"] == pytest.approx(0.90)

    def test_empty_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = compute_baseline_from_history(Path(tmp))
            assert result is None

    def test_smaller_window(self, history_dir):
        result = compute_baseline_from_history(
            history_dir, window_size=3
        )
        assert result is not None
        assert result["record_count"] == 3
        # Median of [0.92, 0.95, 0.88] = 0.92
        assert result["median_success_rate"] == pytest.approx(0.92)


# ---------------------------------------------------------------------------
# SIM Step 2 & Step 3a: Verification Trends, SIM Ledger, CRSI & CLI
# ---------------------------------------------------------------------------


class TestSelfImprovementMemory:
    def test_analyze_eval_trends_aggregates_verification_root_causes_and_models(
        self, tmp_path: Path
    ) -> None:
        now = datetime.now(timezone.utc)
        records = [
            {
                **_make_record(now.isoformat(), 0.90, 10000, 40.0),
                "model_name": "glm-4.7-flash:latest",
                "metrics": {
                    "tool_execution": {"success_rate": 0.90},
                    "token_efficiency": {"total_tokens": 10000},
                    "verification": {
                        "rounds": 2,
                        "passed_first_try": False,
                        "root_causes": ["citation:placeholder_source", "sufficiency:low_score"],
                    },
                },
            },
            {
                **_make_record(now.isoformat(), 0.95, 8000, 35.0),
                "model_name": "claude-3-5-sonnet",
                "metrics": {
                    "tool_execution": {"success_rate": 0.95},
                    "token_efficiency": {"total_tokens": 8000},
                    "verification": {
                        "rounds": 1,
                        "passed_first_try": True,
                        "root_causes": [],
                    },
                },
            },
        ]
        (tmp_path / "runs.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
        )
        analysis = analyze_eval_trends(tmp_path, window_days=30)
        rc_map = {
            item["root_cause"]: item["count"]
            for item in analysis["verification_root_causes"]
        }
        assert rc_map["citation:placeholder_source"] == 1
        assert rc_map["sufficiency:low_score"] == 1
        assert "ollama_local" in analysis["model_breakdown"]
        assert "anthropic" in analysis["model_breakdown"]

        suggestions = generate_improvement_suggestions(analysis)
        assert "citation:placeholder_source" in suggestions

    def test_sim_ledger_groups_kept_and_discarded_and_resolves_crsi_supersession(
        self, tmp_path: Path
    ) -> None:
        from research_agent.research_subagent.utils.learning import (
            SIMEntry,
            format_sim_for_optimizer,
            group_sim_by_root_cause,
            normalize_model_family,
            record_sim_entry,
            resolve_active_harness_lessons,
        )

        assert normalize_model_family("claude-3-7-sonnet") == "anthropic"
        assert normalize_model_family("gemini-2.5-pro") == "gemini"
        assert normalize_model_family("gpt-4.1") == "openai"
        assert normalize_model_family("glm-4.7-flash:latest") == "ollama_local"

        ledger = tmp_path / "sim_ledger.jsonl"

        # 1. Failed attempt (must be retained for Proposer memory!)
        record_sim_entry(
            ledger,
            SIMEntry(
                root_cause_id="premature_synthesis",
                hypothesis="Model stops after subagent task without write_file",
                target="prompts.py",
                edit_summary="Moved write_file mention to footer",
                rationale="Recency bias",
                predicted_outcome="+10% completion",
                observed_outcome={"verdict": "discard", "score_delta": -1},
                provenance={"model_name": "glm-4.7-flash:latest", "skill": "*"},
                mutation_operator="restructure",
                status="discarded",
            ),
        )
        # 2. Winning attempt on ollama_local
        record_sim_entry(
            ledger,
            SIMEntry(
                root_cause_id="premature_synthesis",
                hypothesis="Model outputs narrative chat before write_file",
                target="prompts.py",
                edit_summary="Forbid narrative transition before write_file",
                rationale="Eliminate chat turn trap",
                predicted_outcome="+25% completion",
                observed_outcome={"verdict": "keep", "score_delta": 3},
                provenance={"model_name": "glm-4.7-flash:latest", "skill": "*"},
                mutation_operator="add_constraint",
                lesson="Call write_file('/final_report.md') immediately without narrative preamble.",
                status="active",
            ),
        )
        # 3. Universal active lesson across all models for golden-dataset
        record_sim_entry(
            ledger,
            {
                "root_cause_id": "missing_rag_context_column",
                "hypothesis": "Groundedness judge scores 1/5 when Context column is blank",
                "target": "golden-dataset/SKILL.md",
                "edit_summary": "Require verbatim passage in Context column",
                "rationale": "Judge requires grounding passage",
                "predicted_outcome": "Groundedness +1.5",
                "observed_outcome": {"verdict": "keep", "score_delta": 2},
                "provenance": {"model_name": "*", "model_family": "*", "skill": "golden-dataset"},
                "lesson": "Populate every CSV Context cell with the supporting source passage.",
                "status": "active",
            },
        )

        grouped = group_sim_by_root_cause(ledger)
        assert len(grouped["premature_synthesis"]) == 2
        assert grouped["premature_synthesis"][0]["status"] == "discarded"
        assert grouped["premature_synthesis"][1]["status"] == "active"

        formatted = format_sim_for_optimizer(ledger, target="prompts.py")
        assert "premature_synthesis" in formatted
        assert "Moved write_file mention to footer" in formatted
        assert "discarded" in formatted

        # Ollama gets both the ollama_local lesson and the universal golden-dataset lesson
        ollama_lessons = resolve_active_harness_lessons(
            ledger, model_name="glm-4.7-flash:latest", skill="golden-dataset"
        )
        assert len(ollama_lessons) == 2

        # Gemini only gets the universal golden-dataset lesson
        gemini_lessons = resolve_active_harness_lessons(
            ledger, model_name="gemini-2.5-pro", skill="golden-dataset"
        )
        assert gemini_lessons == [
            "Populate every CSV Context cell with the supporting source passage."
        ]

        # CRSI Supersession: if a later run supersedes premature_synthesis on ollama_local, it drops out
        record_sim_entry(
            ledger,
            {
                "root_cause_id": "premature_synthesis",
                "hypothesis": "Newer local model handles write_file natively",
                "target": "prompts.py",
                "edit_summary": "Retired redundant preamble constraint",
                "rationale": "Save prompt tokens on upgraded model",
                "predicted_outcome": "Same score, -5% tokens",
                "observed_outcome": {"verdict": "keep", "score_delta": 0},
                "provenance": {"model_name": "qwen3:32b", "skill": "*"},
                "status": "superseded",
            },
        )
        ollama_after = resolve_active_harness_lessons(
            ledger, model_name="qwen3:32b", skill="golden-dataset"
        )
        assert ollama_after == [
            "Populate every CSV Context cell with the supporting source passage."
        ]

    def test_learning_cli_sim_record_and_show_roundtrip(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from research_agent.research_subagent.utils.learning import (
            main as learning_main,
        )

        ledger = tmp_path / "cli_sim.jsonl"
        rc = learning_main(
            [
                "sim-record",
                "--ledger",
                str(ledger),
                "--root-cause",
                "citation:missing_url",
                "--hypothesis",
                "Subagent omitted URLs in summary",
                "--target",
                "prompts.py",
                "--edit",
                "Require verbatim URLs in subagent return",
                "--rationale",
                "Preserve URLs for synthesizer",
                "--predicted",
                "+15% citation pass",
                "--observed-json",
                '{"verdict": "keep", "score_delta": 2}',
                "--model",
                "claude-3-5-sonnet",
                "--skill",
                "research",
                "--status",
                "active",
                "--lesson",
                "Always return verbatim HTTP(S) URLs from subagent findings.",
            ]
        )
        assert rc == 0
        capsys.readouterr()

        rc_show = learning_main(["sim-show", "--ledger", str(ledger)])
        assert rc_show == 0
        out = capsys.readouterr().out
        assert "citation:missing_url" in out
        assert "Always return verbatim HTTP(S) URLs from subagent findings." in out

