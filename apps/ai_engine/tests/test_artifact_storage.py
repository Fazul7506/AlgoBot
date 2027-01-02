from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import TestCase

from apps.ai_engine.artifact_storage import (
    download_verified_artifact,
    schema_document,
    upload_model_artifacts,
)
from apps.ai_engine.models import AIModelArtifact


class DatabaseModelArtifactStorageTests(TestCase):
    def test_upload_and_verified_download_round_trip_through_database(self):
        payload = b"verified model artifact bytes"
        with TemporaryDirectory() as directory:
            source = Path(directory) / "model.joblib"
            source.write_bytes(payload)
            with patch.dict("os.environ", {"AI_MODEL_SIGNING_KEY": "test-model-signing-key"}):
                stored = upload_model_artifacts(
                    source,
                    {"feature_schema": schema_document(["open", "high", "low", "close"])},
                    "R_100_1m_rf_test",
                )
                self.assertTrue(stored["artifact"].startswith("db://algobot-models/"))
                artifact = AIModelArtifact.objects.get()
                self.assertEqual(bytes(artifact.content), payload)
                verified_path = download_verified_artifact(
                    stored["artifact"], ["open", "high", "low", "close"]
                )
            try:
                self.assertEqual(Path(verified_path).read_bytes(), payload)
            finally:
                Path(verified_path).unlink(missing_ok=True)

    def test_download_rejects_a_different_feature_contract(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "model.joblib"
            source.write_bytes(b"verified model artifact bytes")
            with patch.dict("os.environ", {"AI_MODEL_SIGNING_KEY": "test-model-signing-key"}):
                stored = upload_model_artifacts(
                    source,
                    {"feature_schema": schema_document(["open", "high"])},
                    "R_10_1m_rf_test",
                )
                with self.assertRaisesRegex(ValueError, "feature schema"):
                    download_verified_artifact(stored["artifact"], ["open", "close"])

    def test_download_rejects_tampered_database_bytes(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "model.joblib"
            source.write_bytes(b"verified model artifact bytes")
            with patch.dict("os.environ", {"AI_MODEL_SIGNING_KEY": "test-model-signing-key"}):
                stored = upload_model_artifacts(
                    source,
                    {"feature_schema": schema_document(["open", "high"])},
                    "R_25_1m_rf_test",
                )
                artifact = AIModelArtifact.objects.get()
                artifact.content = b"tampered bytes"
                artifact.save(update_fields=["content"])
                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    download_verified_artifact(stored["artifact"], ["open", "high"])
