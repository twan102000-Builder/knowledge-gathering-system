import unittest
import tempfile
import os
import shutil
from src.store.db import MetadataDB
from src.store.vault import VaultManager
from src.pipeline.metadata import ContentClassifier
from src.storage_devices.sync import SDCardSyncPipeline

class TestKnowledgeSystem(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.test_dir, "test.db")
        self.db = MetadataDB(self.db_path)
        self.vault = VaultManager(self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_classifier(self):
        cat, title, meta = ContentClassifier.classify_text("https://example.com/research")
        self.assertEqual(cat, "url")

        cat, title, meta = ContentClassifier.classify_text("def my_func():\n    return 42")
        self.assertEqual(cat, "code")

        cat, title, meta = ContentClassifier.classify_text("Regular meeting notes on KGS architecture.")
        self.assertEqual(cat, "text")

    def test_db_and_deduplication(self):
        chash = ContentClassifier.compute_hash(b"hello world")
        self.assertFalse(self.db.item_exists(chash))
        
        self.db.record_item(
            content_hash=chash,
            source_type="clipboard",
            vault_rel_path="snippets/test.md",
            title="Hello World",
            category="text"
        )
        self.assertTrue(self.db.item_exists(chash))

        stats = self.db.stats()
        self.assertEqual(stats["total_items"], 1)
        self.assertEqual(stats["by_source"]["clipboard"], 1)

    def test_sd_sync_pipeline(self):
        # Create simulated SD card mount directory
        mock_sd = os.path.join(self.test_dir, "mock_sd")
        os.makedirs(mock_sd, exist_ok=True)
        with open(os.path.join(mock_sd, "photo.jpg"), "wb") as f:
            f.write(b"\xFF\xD8\xFF\xE0\x00\x10JFIFdummyphoto")
        with open(os.path.join(mock_sd, "notes.txt"), "w") as f:
            f.write("Field research notes from SD card.")

        pipeline = SDCardSyncPipeline(self.db, self.vault)
        summary = pipeline.sync_from_mount(mock_sd, device_label="mock_sd")
        self.assertEqual(summary["scanned"], 2)
        self.assertEqual(summary["imported"], 2)
        self.assertEqual(summary["skipped_duplicates"], 0)

        # Re-run to test idempotency and deduplication
        summary2 = pipeline.sync_from_mount(mock_sd, device_label="mock_sd")
        self.assertEqual(summary2["scanned"], 2)
        self.assertEqual(summary2["imported"], 0)
        self.assertEqual(summary2["skipped_duplicates"], 2)

    def test_repo_manager_security_hardening(self):
        from pathlib import Path
        import repo_manager

        # 1. URL scheme, metadata, and redirect SSRF validation
        import urllib.request
        with self.assertRaises(ValueError):
            repo_manager.validate_ingest_url("file:///etc/passwd")
        with self.assertRaises(ValueError):
            repo_manager.validate_ingest_url("javascript:alert(1)")
        with self.assertRaises(ValueError):
            repo_manager.validate_ingest_url("http://169.254.169.254/latest/meta-data/")
        with self.assertRaises(ValueError):
            repo_manager.validate_ingest_url("http://metadata.google.internal/computeMetadata/v1/")
        parsed = repo_manager.validate_ingest_url("https://example.com/guide.md")
        self.assertEqual(parsed.scheme, "https")
        # Redirect from external URL to file:// or loopback must be blocked
        redir_handler = repo_manager._SafeRedirectHandler(initial_is_loopback=False)
        ext_req = urllib.request.Request("https://example.com/start")
        with self.assertRaises(ValueError):
            redir_handler.redirect_request(ext_req, None, 302, "Found", {}, "file:///etc/passwd")
        with self.assertRaises(ValueError):
            redir_handler.redirect_request(ext_req, None, 302, "Found", {}, "http://127.0.0.1:11434/api/tags")

        # 2. Offline index.html must escape script breakout and XSS payloads
        vault_root = Path(self.test_dir) / "vault_sec"
        vault_root.mkdir()
        repo_manager.cmd_init(vault_root)
        evil_cat = vault_root / "07_Uncategorized_Inbox"
        (evil_cat / "sample.md").write_text("# Sample", encoding="utf-8")
        cat_json = vault_root / "00_Index_and_Manifests" / "catalog.json"
        import json
        cat_json.write_text(json.dumps({
            "files": [{
                "rel_path": "07_Uncategorized_Inbox/sample.md",
                "filename": "sample.md",
                "title": "</script><img src=x onerror=alert(1)>",
                "category": "07_Uncategorized_Inbox",
                "format": "MD",
                "size_bytes": 8,
                "size_human": "8 B",
                "mtime": "2026-11-20",
                "sha256": "0" * 64,
                "source_url": "https://example.com",
            }]
        }), encoding="utf-8")
        repo_manager.cmd_index(vault_root)
        html_out = (vault_root / "00_Index_and_Manifests" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("</script><img", html_out)
        self.assertIn("\\u003c/script\\u003e", html_out)
        self.assertIn("escapeHtml(", html_out)
        self.assertIn('rel="noopener noreferrer"', html_out)

        # 3. Manifest verification must reject path traversal outside repository root
        manifest = vault_root / "00_Index_and_Manifests" / "MANIFEST.sha256"
        manifest.write_text("0" * 64 + "  ../../../../../etc/passwd\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            repo_manager.cmd_verify(vault_root)
        self.assertEqual(ctx.exception.code, 1)

if __name__ == "__main__":
    unittest.main()
