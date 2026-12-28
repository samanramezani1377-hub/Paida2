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
        path = ROOT / ".github/workflows/paida2-main-index.yml"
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
        self.assertEqual(builder.count("while pending or (not exhausted and not shutdown_requested()):"), 2)
        self.assertEqual(builder.count("len(pending) < MAX_EMBED_PENDING_BATCHES"), 2)
        self.assertEqual(builder.count("len(inflight) < EMBED_WORKERS"), 2)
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

    def test_judge_is_a_manual_consumer_of_the_primary_index(self):
        path = ROOT / ".github/workflows/judge.yml"
        triggers = workflow_triggers(path)
        self.assertEqual(triggers, {"workflow_dispatch"})
        workflow = path.read_text(encoding="utf-8")
        self.assertIn("paida2-main-search-index-", workflow)
        self.assertIn("source-dataset.dump", workflow)
        self.assertIn("Retrieve all Judge variants in parallel", workflow)
        self.assertIn("--expected-snapshot-id", workflow)
        self.assertIn("retrieval-checkpoint.json", workflow)
        self.assertIn("metrics.json", workflow)
        self.assertIn('manifest.get("judge_schema_version") != 2', workflow)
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

    def test_ci_is_separate_and_runs_on_code_changes(self):
        triggers = workflow_triggers(ROOT / ".github/workflows/ci.yml")
        self.assertIn("push", triggers)
        self.assertIn("pull_request", triggers)
        self.assertNotIn("schedule", triggers)
        self.assertNotIn("workflow_run", triggers)


    def test_embedding_benchmark_tei_parser_is_covered_by_ci(self):
        benchmark = (ROOT / "tools/benchmark_embedding_workers.py").read_text(encoding="utf-8")
        parser = (ROOT / "tools/tei_log_parser.py").read_text(encoding="utf-8")
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("parse_server_timings", benchmark)
        self.assertIn("ANSI_ESCAPE", parser)
        self.assertIn("tools.test_tei_log_parser", workflow)


if __name__ == "__main__":
    unittest.main()
", workflow)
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

    def test_judge_is_a_manual_consumer_of_the_primary_index(self):
        path = ROOT / ".github/workflows/judge.yml"
        triggers = workflow_triggers(path)
        self.assertEqual(triggers, {"workflow_dispatch"})
        workflow = path.read_text(encoding="utf-8")
        self.assertIn("paida2-main-search-index-", workflow)
        self.assertIn("source-dataset.dump", workflow)
        self.assertIn("Retrieve all Judge variants in parallel", workflow)
        self.assertIn("--expected-snapshot-id", workflow)
        self.assertIn("retrieval-checkpoint.json", workflow)
        self.assertIn("metrics.json", workflow)
        self.assertIn('manifest.get("judge_schema_version") != 2', workflow)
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

    def test_ci_is_separate_and_runs_on_code_changes(self):
        triggers = workflow_triggers(ROOT / ".github/workflows/ci.yml")
        self.assertIn("push", triggers)
        self.assertIn("pull_request", triggers)
        self.assertNotIn("schedule", triggers)
        self.assertNotIn("workflow_run", triggers)


if __name__ == "__main__":
    unittest.main()
", workflow)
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

    def test_judge_is_a_manual_consumer_of_the_primary_index(self):
        path = ROOT / ".github/workflows/judge.yml"
        triggers = workflow_triggers(path)
        self.assertEqual(triggers, {"workflow_dispatch"})
        workflow = path.read_text(encoding="utf-8")
        self.assertIn("paida2-main-search-index-", workflow)
        self.assertIn("source-dataset.dump", workflow)
        self.assertIn("Retrieve all Judge variants in parallel", workflow)
        self.assertIn("--expected-snapshot-id", workflow)
        self.assertIn("retrieval-checkpoint.json", workflow)
        self.assertIn("metrics.json", workflow)
        self.assertIn('manifest.get("judge_schema_version") != 2', workflow)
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

    def test_ci_is_separate_and_runs_on_code_changes(self):
        triggers = workflow_triggers(ROOT / ".github/workflows/ci.yml")
        self.assertIn("push", triggers)
        self.assertIn("pull_request", triggers)
        self.assertNotIn("schedule", triggers)
        self.assertNotIn("workflow_run", triggers)


if __name__ == "__main__":
    unittest.main()
", workflow)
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

    def test_judge_is_a_manual_consumer_of_the_primary_index(self):
        path = ROOT / ".github/workflows/judge.yml"
        triggers = workflow_triggers(path)
        self.assertEqual(triggers, {"workflow_dispatch"})
        workflow = path.read_text(encoding="utf-8")
        self.assertIn("paida2-main-search-index-", workflow)
        self.assertIn("source-dataset.dump", workflow)
        self.assertIn("Retrieve all Judge variants in parallel", workflow)
        self.assertIn("--expected-snapshot-id", workflow)
        self.assertIn("retrieval-checkpoint.json", workflow)
        self.assertIn("metrics.json", workflow)
        self.assertIn('manifest.get("judge_schema_version") != 2', workflow)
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

    def test_ci_is_separate_and_runs_on_code_changes(self):
        triggers = workflow_triggers(ROOT / ".github/workflows/ci.yml")
        self.assertIn("push", triggers)
        self.assertIn("pull_request", triggers)
        self.assertNotIn("schedule", triggers)
        self.assertNotIn("workflow_run", triggers)


if __name__ == "__main__":
    unittest.main()
