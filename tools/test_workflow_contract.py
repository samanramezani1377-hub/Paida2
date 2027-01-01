import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]


def workflow_triggers(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "on:")
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i] and not lines[i][0].isspace()),
        len(lines),
    )
    return {
        line.strip().removesuffix(":")
        for line in lines[start + 1 : end]
        if line.startswith("  ") and not line.startswith("   ")
        and not line.lstrip().startswith("#")
        and not line.lstrip().startswith("-")
    }


class WorkflowSafetyContractTests(unittest.TestCase):
    def test_primary_search_index_build_is_manual_only(self):
        path = ROOT / ".github/workflows/paida2-search-index.yml"
        triggers = workflow_triggers(path)
        self.assertEqual(triggers, {"workflow_dispatch"})
        workflow = path.read_text(encoding="utf-8") + "\n" + "\n".join(
            script.read_text(encoding="utf-8")
            for script in sorted((ROOT / ".github/scripts/search-index").glob("step-*.sh"))
        )
        self.assertIn("tools/build_main_search_index.py", workflow)
        self.assertIn("deploy/vespa-main-search", workflow)
        self.assertIn("paida2-main-search-index-", workflow)
        # Stay on the free hosted runner while reusing immutable DB and Vespa checkpoints.
        self.assertIn("runs-on: ubuntu-latest", workflow)
        self.assertIn('index_store="$RUNNER_TEMP/paida2-main-index"', workflow)
        self.assertIn("paida2-postgres19-", workflow)
        self.assertIn("paida2-index-", workflow)
        self.assertIn("actions/cache", workflow)
        self.assertIn("Automatically select the newest resumable or completed index artifact", workflow)
        self.assertIn("Upload resumable source + index bundle after cancellation or failure", workflow)
        self.assertIn("actions/upload-artifact@v4", workflow)
        self.assertIn("cancelled()", workflow)
        self.assertIn("continue-on-error: true", workflow)
        vespa_checkpoint = workflow.split("Measure and assemble complete resumable source + index handoff", 1)[1].split("Measure reusable PostgreSQL checkpoint size", 1)[0]
        self.assertNotIn("6442450944", vespa_checkpoint)
        self.assertFalse((ROOT / ".github/workflows/build-judge-index.yml").exists())
        builder = (ROOT / "tools/build_main_search_index.py").read_text(encoding="utf-8")
        self.assertIn("request_graceful_shutdown", builder)
        self.assertIn("os.fsync(handle.fileno())", builder)
        self.assertIn("shutdown_requested()", builder)
        # Pages and media share one pipeline that bounds memory and drains on shutdown.
        self.assertEqual(builder.count("lambda: not exhausted,"), 2)
        self.assertIn("while pending or feeding or (has_more() and not shutdown_requested()):", builder)
        self.assertIn("len(pending) < MAX_EMBED_PENDING_BATCHES", builder)
        self.assertIn("len(inflight) < EMBED_WORKERS", builder)
        self.assertIn("MAX_EMBED_PENDING_BATCHES", builder)
        self.assertIn("FIRST_COMPLETED", builder)
        self.assertIn("embedding_client_queue_wait_seconds", builder)
        self.assertIn("drain every", builder)
        self.assertIn("PAIDA_DATABASE_URL", builder)
        self.assertIn('"index_kind": "paida2-main-search"', builder)
        self.assertIn("legacy_spam_rank_factor", builder)
        self.assertIn("anchor_observations", builder)
        self.assertIn("inbound_sites", builder)
        self.assertNotIn("LIKE 'www.%%'", builder)
        self.assertIn("runner_resource_profile", builder)
        self.assertIn("EMBED_WORKERS", builder)
        self.assertIn("phase_timings_seconds", builder)
        self.assertIn('"source_document_counts": source_document_counts', builder)
        self.assertIn('"build_status": "complete"', builder)
        self.assertIn("--pagerank-file", workflow)
        self.assertIn("tools/build_host_pagerank.py", workflow)
        self.assertIn("pagerank.json", workflow)
        self.assertIn("pagerank-cache", workflow)
        self.assertIn("minimum_disk", workflow)
        self.assertIn("allow_initial_build", workflow)
        self.assertIn("ALLOW_INITIAL_BUILD", workflow)
        self.assertNotIn("database_run_id:", workflow)
        self.assertIn('REQUESTED_RUN_ID: ""', workflow)
        self.assertIn("Automatically select the newest valid source dataset", workflow)
        self.assertIn("Automatically select the newest resumable or completed index artifact", workflow)
        self.assertIn("artifact_id=$(jq -r .id", workflow)
        self.assertIn("Explicit first-build approval", workflow)
        self.assertIn("Checkpoint is incomplete", workflow)
        self.assertIn("source_snapshot_id", workflow)
        self.assertIn("source-dataset.dump", workflow)
        self.assertIn("index-state.json", workflow)
        self.assertIn("pagerank.json", workflow)
        self.assertIn("vespa-application.zip", workflow)
        self.assertIn("bundle-metadata.json", workflow)
        self.assertIn("BUNDLE_README.md", workflow)
        self.assertIn("tools/verify_main_search_bundle.py", workflow)
        self.assertIn("Download and independently verify the published bundle", workflow)
        self.assertIn("pg_restore --list", workflow)
        self.assertIn("unzip -t", workflow)
        self.assertIn("SOURCE_ARTIFACT_ID", workflow)
        self.assertIn("steps.database.outputs.artifact_id", workflow)
        self.assertIn("paida2-source-dataset-", workflow)
        self.assertIn("source_is_durable", workflow)
        self.assertIn("cache_name", workflow)
        self.assertLess(workflow.index("Preserve imported source dataset"), workflow.index("Start reusable PostgreSQL snapshot database"))
        self.assertLess(workflow.index("Preserve imported source dataset"), workflow.index("Automatically select the newest resumable or completed index artifact"))
        self.assertIn("retention-days: 90", workflow)
        self.assertIn("complete_name", workflow)
        self.assertIn("CHECKPOINT_KIND", workflow)
        self.assertIn("Restored completed index state", workflow)
        self.assertIn("resumable-manifest.json", workflow)
        self.assertIn("index-checkpoint.tar.zst.sha256", workflow)
        self.assertNotIn("PAIDA_INDEX_EMBED_WORKERS=8", workflow)
        self.assertIn("Verify packaged resumable source + index handoff", workflow)
        self.assertIn("grep -Eq '^paida2-main-index/vespa-var/?$'", workflow)
        self.assertIn("tools/verify_resumable_checkpoint.py", workflow)
        self.assertIn("eligible_host_links AS MATERIALIZED", builder)
        self.assertIn("max_connections=FEED_CONNECTIONS", builder)
        self.assertIn("FEED_CONNECTIONS", builder)
        self.assertIn("new docs/s", builder)
        self.assertIn("write_progress_metrics", builder)
        self.assertIn("index-progress-metrics.json", builder)
        self.assertIn("embedding_wait_seconds", builder)
        verifier = (ROOT / "tools/verify_resumable_checkpoint.py").read_text(encoding="utf-8")
        self.assertIn("source-dataset.sha256", verifier)
        self.assertIn("SOURCE_ARTIFACT_ID", verifier)
        self.assertIn("resumable-manifest.json", verifier)
        checkpoint_tool = (ROOT / "tools/index_checkpoint.sh").read_text(encoding="utf-8")
        pack_section = checkpoint_tool.split("  pack)", 1)[1].split("  unpack)", 1)[0]
        self.assertNotIn("snapshot/source-dataset.dump", pack_section)
        self.assertIn("snapshot/source-dataset.sha256", pack_section)
        preserve_workflow = ROOT / ".github/workflows/preserve-paida2-source.yml"
        self.assertEqual(workflow_triggers(preserve_workflow), {"workflow_dispatch"})
        self.assertIn("retention-days: 90", preserve_workflow.read_text(encoding="utf-8"))
        self.assertIn("paida2-source-dataset-", preserve_workflow.read_text(encoding="utf-8"))

    def test_human_search_test_is_manual_and_uses_the_latest_checkpoint(self):
        path = ROOT / ".github/workflows/human-search-test.yml"
        workflow = path.read_text(encoding="utf-8")
        self.assertEqual(workflow_triggers(path), {"workflow_dispatch"})
        self.assertIn("duration_minutes", workflow)
        self.assertIn("minutes < 1 || minutes > 300", workflow)
        self.assertIn("runs-on: ubuntu-latest", workflow)
        self.assertIn('GITHUB_REF" != "refs/heads/main"', workflow)
        self.assertIn("cancel-in-progress: true", workflow)
        self.assertIn("paida2-main-index-checkpoint-", workflow)
        self.assertIn("verify_human_search_checkpoint.py", workflow)
        self.assertIn("vespaengine/vespa:8.763.13", workflow)
        self.assertIn("text-embeddings-inference:cpu-1.10", workflow)
        self.assertIn("prepareandactivate", workflow)
        self.assertIn("totalCount > 0", workflow)
        self.assertIn('cloudflared\" tunnel --no-autoupdate', workflow)
        self.assertIn("source artifact is not imported", workflow)
        self.assertNotIn("pg_restore", workflow)
        self.assertNotIn("source-dataset.dump", workflow)
        self.assertNotIn("paida2-main-search-index-", workflow)
        verifier = (ROOT / "tools/verify_human_search_checkpoint.py").read_text(encoding="utf-8")
        self.assertIn("resumable-manifest.json", verifier)
        self.assertIn("index_build_fingerprint", verifier)
        self.assertIn("SHA256SUMS", verifier)
        self.assertIn("vespa-application.zip", verifier)

    def test_judge_is_a_manual_consumer_of_the_primary_index(self):
        path = ROOT / ".github/workflows/judge.yml"
        triggers = workflow_triggers(path)
        self.assertEqual(triggers, {"workflow_dispatch"})
        workflow = path.read_text(encoding="utf-8")
        self.assertIn("paida2-main-search-index-", workflow)
        self.assertIn("paida2-main-search-index-diagnostics-", workflow)
        self.assertIn('((.name|startswith("paida2-main-search-index-diagnostics-"))|not)', workflow)
        self.assertIn('.name==$n', workflow)
        self.assertIn('paida2-judge-${{ runner.os }}-${{ steps.files.outputs.id }}-${{ hashFiles(', workflow)
        self.assertIn("source-dataset.dump", workflow)
        self.assertIn("actions/artifacts?per_page=100", workflow)
        self.assertIn("select(.id == $id)", workflow)
        self.assertIn(".workflow_run.id", workflow)
        self.assertNotIn('gh api "repos/$GITHUB_REPOSITORY/actions/artifacts/$source_artifact_id"', workflow)
        self.assertIn("original Import run is provenance only", workflow)
        self.assertIn("Retrieve all Judge variants in parallel", workflow)
        index_workflow = (ROOT / ".github/workflows/paida2-search-index.yml").read_text(encoding="utf-8")
        self.assertIn("SOURCE_ARTIFACT_RUN_ID: ${{ steps.database.outputs.run_id }}", index_workflow)
        step16 = (ROOT / ".github/scripts/search-index/step-16.sh").read_text(encoding="utf-8")
        step20 = (ROOT / ".github/scripts/search-index/step-20.sh").read_text(encoding="utf-8")
        self.assertIn("artifact_workflow_run_id:$source_artifact_run_id", step16)
        self.assertIn("artifact_workflow_run_id", step20)
        self.assertIn("--expected-snapshot-id", workflow)
        self.assertIn("retrieval-checkpoint.json", workflow)
        self.assertIn("metrics.json", workflow)
        input_verifier = (ROOT / "tools/verify_judge_input.py").read_text(encoding="utf-8")
        self.assertIn('manifest.get("judge_schema_version") != 2', input_verifier)
        self.assertIn("ranking_profiles", input_verifier)
        self.assertIn("--jobs=4", workflow)
        self.assertIn("GITHUB_STEP_SUMMARY", (ROOT / "tools/judge.py").read_text(encoding="utf-8"))
        self.assertNotIn("build_main_search_index.py", workflow)

    def test_judge_ablation_profiles_exist_in_vespa_schema(self):
        schema = (ROOT / "deploy/vespa-main-search/schemas/paida.sd").read_text(encoding="utf-8")
        for profile in (
            "bm25_only", "bm25_pagerank", "hybrid_no_pagerank",
            "hybrid_full_no_pagerank", "hybrid_full_no_spam",
            "hybrid_full_no_quality", "hybrid_full_no_trust",
            "hybrid_full_no_authority", "hybrid_full",
        ):
            self.assertIn(f"rank-profile {profile}", schema)

    def test_direct_answer_evaluation_is_manual_only(self):
        path = ROOT / ".github/workflows/direct-answer.yml"
        workflow = path.read_text(encoding="utf-8")
        triggers = workflow_triggers(path)
        self.assertEqual(triggers, {"workflow_dispatch"})
        self.assertNotIn("push:", workflow)
        self.assertNotIn("pull_request:", workflow)
        self.assertIn("runs-on: ubuntu-latest", workflow)
        self.assertIn("inputs:", workflow)
        self.assertIn("paida direct-answer-eval", workflow)



    def test_direct_answer_fixed_mode_is_default_and_builds_offline_candidate_pools(self):
        workflow = (ROOT / ".github/workflows/direct-answer.yml").read_text(encoding="utf-8")
        self.assertIn("default: fixed", workflow)
        self.assertIn("Prepare fixed-input candidate pools (no Vespa or index artifact)", workflow)
        self.assertIn("tools/prepare_direct_answer_candidates.py", workflow)
        self.assertIn('--max-pages 20', workflow)
        self.assertIn('python3 tools/prepare_direct_answer_candidates.py --input queries/direct-answer.jsonl --output queries/direct-answer-fixed.jsonl --max-pages 20', workflow)
        self.assertIn('dataset="queries/direct-answer-fixed.jsonl"', workflow)
        self.assertIn('if: inputs.mode != \'fixed\'', workflow)
        self.assertIn('if: inputs.mode != \'fixed\'', workflow)

    def test_fixed_candidate_builder_is_deterministic_and_keeps_real_distractors(self):
        source = (ROOT / "tools/prepare_direct_answer_candidates.py").read_text(encoding="utf-8")
        self.assertIn("def build_candidates", source)
        self.assertIn("stable_key", source)
        self.assertIn("max_pages=20", source)
        self.assertIn("test_builds_deterministic_pools_with_positive_and_distractor_pages", (ROOT / "tools/test_direct_answer_candidates.py").read_text(encoding="utf-8"))

    def test_direct_answer_fixed_track_does_not_require_vespa_snapshot(self):
        workflow = (ROOT / ".github/workflows/direct-answer.yml").read_text(encoding="utf-8")
        evaluator = (ROOT / "src/direct_answer_eval.rs").read_text(encoding="utf-8")
        self.assertIn("if: inputs.mode != 'fixed'", workflow)
        self.assertIn("Start E5 embedding service", workflow)
        self.assertIn("Restore persistent Vespa data and launch Vespa", workflow)
        self.assertIn("serde_json::to_value(evaluate_fixed(embedding_url, &cases).await?)?", evaluator)
        self.assertNotIn("evaluate_fixed(&index", evaluator)
        self.assertIn("answer_semantic_scores(&client, embedding_url", evaluator)

    def test_direct_answer_evaluation_compares_only_e5_and_kalm_nano_r2(self):
        workflow = (ROOT / ".github/workflows/direct-answer.yml").read_text(encoding="utf-8")
        answer = (ROOT / "src/answer.rs").read_text(encoding="utf-8")
        comparison = (ROOT / "tools/compare_direct_answer_reports.py").read_text(encoding="utf-8")
        self.assertIn("KaLM-Embedding/KaLM-Reranker-V1-Nano-R2", workflow)
        self.assertIn("kalm_reranker_proxy.py", workflow)
        self.assertIn("run_track baseline-e5", workflow)
        self.assertIn("run_track kalm-nano-r2", workflow)
        self.assertIn("report/kalm-nano-r2/", workflow)
        self.assertNotIn("checkpoint_source", workflow)
        self.assertNotIn("Restore selected answer scorer checkpoint", workflow)
        self.assertNotIn("Start Method B scorer proxy", workflow)
        self.assertNotIn("run_track method-b", workflow)
        self.assertIn("PAIDA_RERANKER_THRESHOLD", answer)
        self.assertNotIn("PAIDA_METHOD_B_THRESHOLD", answer)
        self.assertIn('"kalm-nano-r2"', comparison)
        self.assertNotIn('"method-b"', comparison)

    def test_direct_answer_dataset_has_seven_hundred_unique_cases_and_documents(self):
        import json

        path = ROOT / "queries/direct-answer.jsonl"
        cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(cases), 700)
        self.assertEqual(len({case["id"] for case in cases}), 700)
        self.assertEqual(sum(case["answerable"] for case in cases), 560)
        self.assertEqual(sum(not case["answerable"] for case in cases), 140)
        self.assertGreaterEqual(len({case["category"] for case in cases}), 8)
        self.assertTrue(all(case["pages"] for case in cases))
        page_urls = [page["url"] for case in cases for page in case["pages"]]
        self.assertEqual(len(page_urls), 700)
        self.assertEqual(len(set(page_urls)), 700)
        self.assertEqual(len({case["query"] for case in cases}), 700)
        self.assertTrue(all(case["accepted_answers"] or case["expected_facts"] for case in cases if case["answerable"]))

    def test_method_b_training_is_manual_and_independent(self):
        path = ROOT / ".github/workflows/method-b-training.yml"
        workflow = path.read_text(encoding="utf-8")
        self.assertEqual(workflow_triggers(path), {"workflow_dispatch"})
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("if: github.event_name == 'workflow_dispatch'", workflow)
        self.assertIn("needs: validate", workflow)
        self.assertIn("paida2-method-b-checkpoint", workflow)
        self.assertIn("method-b-report.json", workflow)
        self.assertNotIn("src/answer.rs", workflow)
        self.assertNotIn("PAIDA_DATABASE_URL", workflow)

    def test_method_b_uses_public_labels_and_resumable_checkpoints(self):
        path = ROOT / ".github/workflows/method-b-training.yml"
        workflow = path.read_text(encoding="utf-8")
        self.assertEqual(workflow_triggers(path), {"workflow_dispatch"})
        self.assertIn('default: "public"', workflow)
        self.assertIn("prepare_public_data.py", workflow)
        self.assertIn("Upload public dataset stage checkpoint", workflow)
        self.assertIn("paida2-method-b-data-", workflow)
        self.assertIn("actions/runs/$RESUME_RUN_ID/artifacts", workflow)
        self.assertIn("gh run download", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("--time-budget-seconds 9000", workflow)
        self.assertIn("timeout-minutes: 180", workflow)
        self.assertIn("always() && hashFiles('artifacts/method-b-checkpoint.joblib')", workflow)
        self.assertIn("always() && hashFiles('report/method-b-report.json')", workflow)
        self.assertIn('.conclusion == "cancelled"', workflow)
        trainer = (ROOT / "experiments/method-b/train_eval.py").read_text(encoding="utf-8")
        self.assertIn("signal.SIGTERM", trainer)
        self.assertIn("signal.SIGINT", trainer)
        self.assertIn("atomic_checkpoint", trainer)
        self.assertIn('"phase":phase', trainer)
        self.assertIn("completed_epochs", trainer)
        pipeline = (ROOT / "experiments/method-b/data_pipeline.py").read_text(encoding="utf-8")
        self.assertIn('"label":score', pipeline)
        self.assertIn('if impossible', pipeline)
        prepare = (ROOT / "experiments/method-b/prepare_public_data.py").read_text(encoding="utf-8")
        self.assertIn('load_dataset("miracl/miracl", "fa"', prepare)
        self.assertIn('"negative_passages"', prepare)

    def test_ci_is_separate_and_runs_on_code_changes(self):
        triggers = workflow_triggers(ROOT / ".github/workflows/ci.yml")
        self.assertIn("push", triggers)
        self.assertIn("pull_request", triggers)
        self.assertNotIn("schedule", triggers)
        self.assertNotIn("workflow_run", triggers)


    def test_ci_embedding_benchmark_uses_only_two_workers(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("name: Benchmark embedding concurrency (2 workers)", workflow)
        self.assertIn("            --workers 2 \\", workflow)
        self.assertNotIn("--workers 2,4,6", workflow)
        self.assertIn("Controlled E5 embedding benchmark (2 workers)", workflow)

    def test_embedding_benchmark_tei_parser_is_covered_by_ci(self):
        benchmark = (ROOT / "tools/benchmark_embedding_workers.py").read_text(encoding="utf-8")
        parser = (ROOT / "tools/tei_log_parser.py").read_text(encoding="utf-8")
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("parse_server_timings", benchmark)
        self.assertIn("ANSI_ESCAPE", parser)
        self.assertIn("tools.test_tei_log_parser", workflow)


    def test_embedding_benchmark_tei_server_timings_are_covered_by_ci(self):
        benchmark = (ROOT / "tools/benchmark_embedding_workers.py").read_text(encoding="utf-8")
        parser = (ROOT / "tools/tei_log_parser.py").read_text(encoding="utf-8")
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("collect_server_timings", benchmark)
        self.assertIn("ANSI_ESCAPE", parser)
        self.assertIn("tools.test_tei_log_parser", workflow)


if __name__ == "__main__":
    unittest.main()
