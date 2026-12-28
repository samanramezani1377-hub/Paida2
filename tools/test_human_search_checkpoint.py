import hashlib
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
import zipfile


ROOT = pathlib.Path(__file__).resolve().parents[1]
VERIFIER = ROOT / "tools" / "verify_human_search_checkpoint.py"


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True), encoding="utf-8")


class HumanSearchCheckpointVerifierTests(unittest.TestCase):
    def make_checkpoint(self, root):
        snapshot = root / "snapshot"
        vespa = root / "paida2-main-index" / "vespa-var"
        snapshot.mkdir(parents=True)
        vespa.mkdir(parents=True)
        (vespa / "vespa-data.bin").write_bytes(b"synthetic-vespa-data")

        snapshot_id = "paida2-synthetic-snapshot"
        source = {
            "artifact_name": "paida2-source-dataset-123-paida2-synthetic-snapshot",
            "artifact_id": 456,
            "sha256": "a" * 64,
            "snapshot_id": snapshot_id,
        }
        state = {
            "build_fingerprint": "synthetic-fingerprint",
            "checkpoint_sequence": 7,
            "pages_processed": 1,
            "images_processed": 0,
            "videos_processed": 0,
        }
        pagerank = {
            "snapshot_id": snapshot_id,
            "algorithm": "host-pagerank-v1",
            "scores": {"example.test": 1.0},
        }
        manifest = {
            "snapshot_id": snapshot_id,
            "build_status": "incomplete",
            "all_phases_completed": False,
            "index_build_fingerprint": "synthetic-fingerprint",
            "final_checkpoint_sequence": 7,
            "page_documents_fed": 1,
            "image_documents_fed": 0,
            "video_documents_fed": 0,
            "source_dataset": source,
        }
        metadata = {"snapshot_id": snapshot_id, "source": source}

        (snapshot / "snapshot-id.txt").write_text(snapshot_id + "\n", encoding="utf-8")
        (snapshot / "source-dataset.sha256").write_text(source["sha256"] + "  source-dataset.dump\n", encoding="utf-8")
        write_json(snapshot / "resumable-manifest.json", manifest)
        write_json(snapshot / "bundle-metadata.json", metadata)
        write_json(snapshot / "index-state.json", state)
        write_json(snapshot / "pagerank.json", pagerank)
        write_json(root / "index-state.json", state)
        write_json(root / "pagerank.json", pagerank)
        (snapshot / "BUNDLE_README.md").write_text("Synthetic checkpoint fixture.\n", encoding="utf-8")

        with zipfile.ZipFile(snapshot / "vespa-application.zip", "w") as archive:
            archive.writestr("services.xml", "<services/>")
            archive.writestr("hosts.xml", "<hosts/>")
            archive.writestr("schemas/paida.sd", "schema paida {}")

        checksummed = [
            "snapshot-id.txt",
            "source-dataset.sha256",
            "resumable-manifest.json",
            "bundle-metadata.json",
            "index-state.json",
            "pagerank.json",
            "vespa-application.zip",
            "BUNDLE_README.md",
        ]
        lines = []
        for name in checksummed:
            digest = hashlib.sha256((snapshot / name).read_bytes()).hexdigest()
            lines.append(f"{digest}  {name}")
        (snapshot / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_accepts_valid_partial_checkpoint_and_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self.make_checkpoint(root)

            valid = subprocess.run(
                [sys.executable, str(VERIFIER), str(root)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(valid.returncode, 0, valid.stderr)
            report = json.loads(valid.stdout)
            self.assertTrue(report["valid"])
            self.assertEqual(report["evaluation_scope"], "partial_index_checkpoint")
            self.assertEqual(report["pages"], 1)

            (root / "index-state.json").write_text("{}", encoding="utf-8")
            invalid = subprocess.run(
                [sys.executable, str(VERIFIER), str(root)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(invalid.returncode, 0)
            self.assertIn("index-state copies differ", invalid.stderr)


if __name__ == "__main__":
    unittest.main()
