#!/usr/bin/env python3
import argparse
import json
from pathlib import Path

METRICS = (
    "cases",
    "answer_coverage",
    "answer_accuracy",
    "abstention_precision",
    "false_answer_rate",
    "mean_latency_ms",
)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reports", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    reports = {}
    for path in Path(args.reports).rglob("direct-answer-metrics.json"):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            model = report.get("metadata", {}).get("evaluation_model")
            if model in ("baseline-e5", "kalm-nano-r2"):
                reports[model] = report
        except (OSError, ValueError):
            continue

    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    comparison = {"available_models": sorted(reports), "tracks": {}}
    lines = ["# Direct Answer: E5 vs KaLM Nano-R2", ""]
    if len(reports) != 2:
        lines.append("Both reports are not available. Missing results are not treated as zero.")
    else:
        baseline_meta = reports["baseline-e5"]["metadata"]
        kalm_meta = reports["kalm-nano-r2"]["metadata"]
        comparable = all(
            baseline_meta.get(key) == method_meta.get(key)
            for key in ("snapshot_id", "evaluation_scope", "mode", "dataset_sha256")
        )
        comparison["comparable"] = comparable
        if not comparable:
            lines.append("The two reports do not share identical snapshot, mode, scope, and dataset SHA-256; metric comparison is suppressed.")
        common_tracks = sorted(
            set(reports["baseline-e5"].get("tracks", {}))
            & set(reports["kalm-nano-r2"].get("tracks", {}))
        ) if comparable else []
        for track in common_tracks:
            comparison["tracks"][track] = {}
            lines.extend([
                f"## {track}",
                "",
                "| Metric | Baseline E5 | KaLM Nano-R2 |",
                "|---|---:|---:|",
            ])
            for metric in METRICS:
                baseline = reports["baseline-e5"]["tracks"][track].get(metric)
                kalm = reports["kalm-nano-r2"]["tracks"][track].get(metric)
                comparison["tracks"][track][metric] = {
                    "baseline_e5": baseline,
                    "kalm_nano_r2": kalm,
                }
                lines.append(f"| {metric} | {baseline} | {kalm} |")
            lines.append("")
        lines.extend([
            "## Provenance",
            "",
            f"- Snapshot ID: `{baseline_meta.get('snapshot_id')}`",
            f"- KaLM model: `{kalm_meta.get('reranker_model')}`",
            f"- KaLM revision: `{kalm_meta.get('reranker_revision')}`",
            f"- KaLM P(yes) threshold: `{kalm_meta.get('reranker_threshold')}`",
        ])
    (output / "direct-answer-comparison.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    (output / "direct-answer-comparison.json").write_text(
        json.dumps(comparison, ensure_ascii=False, indent=2), encoding="utf-8"
    )

if __name__ == "__main__":
    main()
