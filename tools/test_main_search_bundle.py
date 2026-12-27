import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from verify_main_search_bundle import REQUIRED_FILES, validate_bundle


class MainSearchBundleValidationTests(unittest.TestCase):
    def make_bundle(self, root):
        for name in REQUIRED_FILES:
            (root / name).write_bytes(b"placeholder")
        (root / "source-dataset.dump").write_bytes(b"postgres custom dump")
        (root / "vespa-index.tar.zst").write_bytes(b"vespa archive")
        (root / "vespa-application.zip").write_bytes(b"application package")
        (root / "BUNDLE_README.md").write_text("restore guide", encoding="utf-8")
        manifest = {
            "snapshot_id": "snapshot-a",
            "build_status": "complete",
            "all_phases_completed": True,
            "final_checkpoint_sequence": 7,
            "source_document_counts": {"pages": 10, "images": 4, "videos": 2},
            "index_build_fingerprint": "fingerprint-a",
            "page_documents_fed": 10,
            "image_documents_fed": 4,
            "video_documents_fed": 2,
            "vespa_page_count": 10,
            "vespa_media_count": 6,
        }
        state = {
            "snapshot_id": "snapshot-a",
            "build_fingerprint": "fingerprint-a",
            "pages_processed": 10, "pages_last_url": "https://example.test/10",
            "images_processed": 4, "images_last_key": ["https://img.test/4", "https://example.test/4"],
            "videos_processed": 2, "videos_last_key": ["https://video.test/2", "https://example.test/2"],
            "checkpoint_sequence": 7,
        }
        pagerank = {"snapshot_id": "snapshot-a", "algorithm": "host-pagerank-v1", "scores": {"example.test": 1.0}}
        metadata = {"snapshot_id": "snapshot-a"}
        for name, payload in (("index-manifest.json", manifest), ("index-state.json", state),
                              ("pagerank.json", pagerank), ("bundle-metadata.json", metadata)):
            (root / name).write_text(json.dumps(payload), encoding="utf-8")
        (root / "snapshot-id.txt").write_text("snapshot-a\n", encoding="utf-8")
        lines = []
        for name in REQUIRED_FILES:
            lines.append(f"{hashlib.sha256((root / name).read_bytes()).hexdigest()}  {name}")
        (root / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_complete_bundle_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_bundle(root)
            result = validate_bundle(root)
            self.assertEqual(result["page_documents"], 10)
            self.assertEqual(result["image_documents"], 4)
            self.assertEqual(result["video_documents"], 2)

    def test_snapshot_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_bundle(root)
            (root / "pagerank.json").write_text(json.dumps({
                "snapshot_id": "other", "algorithm": "host-pagerank-v1", "scores": {"x": 1}
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "snapshot_id"):
                validate_bundle(root)

    def test_incomplete_vespa_index_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_bundle(root)
            manifest = json.loads((root / "index-manifest.json").read_text())
            manifest["vespa_media_count"] = 5
            (root / "index-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "media count"):
                validate_bundle(root)

    def test_checksum_corruption_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_bundle(root)
            (root / "source-dataset.dump").write_bytes(b"corrupted")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                validate_bundle(root)


if __name__ == "__main__":
    unittest.main()
