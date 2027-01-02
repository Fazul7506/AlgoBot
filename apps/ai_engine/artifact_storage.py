"""Integrity-verified AI model artifact storage in Supabase PostgreSQL.

Model bytes and their signed manifests are stored in the existing relational
database. No object-storage provider, R2 credentials, or separate service is
required. Deserialization remains gated by HMAC, feature-schema, and package
version verification.
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.metadata
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


CHUNK_SIZE = 1024 * 1024
TRACKED_PACKAGES = ("numpy", "pandas", "scikit-learn", "joblib", "xgboost", "lightgbm")
ARTIFACT_SCHEME = "db"
ARTIFACT_NAMESPACE = "algobot-models"


def _signing_key() -> str:
    signing_key = os.environ.get("AI_MODEL_SIGNING_KEY", "").strip()
    if not signing_key:
        raise RuntimeError("AI_MODEL_SIGNING_KEY must be configured before model artifacts can be stored or loaded")
    return signing_key


def package_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    for package in TRACKED_PACKAGES:
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = "not-installed"
    return versions


def schema_document(feature_names: list[str] | tuple[str, ...]) -> dict[str, Any]:
    names = [str(name) for name in feature_names]
    return {
        "schema_version": 1,
        "features": [
            {"name": name, "dtype": "float64", "position": index}
            for index, name in enumerate(names)
        ],
        "feature_names": names,
        "input_dtype": "float64",
        "input_shape": [None, len(names)],
    }


def _signature(payload: bytes, signing_key: str) -> tuple[str, str]:
    digest = hashlib.sha256(payload).hexdigest()
    mac = hmac.new(signing_key.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return digest, mac


def _hash_file(path: Path, signing_key: str) -> tuple[str, str]:
    digest = hashlib.sha256()
    mac = hmac.new(signing_key.encode("utf-8"), digestmod=hashlib.sha256)
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(CHUNK_SIZE), b""):
            digest.update(chunk)
            mac.update(chunk)
    return digest.hexdigest(), mac.hexdigest()


def upload_model_artifacts(
    local_path: str | Path,
    metadata: dict[str, Any],
    object_stem: str,
) -> dict[str, str]:
    from .models import AIModelArtifact

    signing_key = _signing_key()
    source_path = Path(local_path)
    if not source_path.is_file():
        raise FileNotFoundError(f"Model artifact does not exist: {source_path}")
    digest, mac = _hash_file(source_path, signing_key)
    prefix = os.environ.get("AI_MODEL_PREFIX", "algobot/models").strip("/")
    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", object_stem).strip("._")
    if not safe_stem:
        raise ValueError("Model artifact object name is empty after sanitization")
    key = f"{prefix}/{safe_stem}.joblib" if prefix else f"{safe_stem}.joblib"
    feature_schema = metadata.get("feature_schema", {})
    envelope = {
        "artifact_key": key,
        "sha256": digest,
        "hmac_sha256": mac,
        "feature_schema": feature_schema,
        "feature_schema_sha256": hashlib.sha256(
            json.dumps(feature_schema, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "packages": package_versions(),
        "model_metadata": metadata,
    }
    manifest_bytes = json.dumps(
        envelope, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    envelope["manifest_hmac_sha256"] = hmac.new(
        signing_key.encode("utf-8"), manifest_bytes, hashlib.sha256
    ).hexdigest()

    # Persist bytes and signed metadata atomically in the existing database.
    payload = source_path.read_bytes()
    AIModelArtifact.objects.update_or_create(
        artifact_key=key,
        defaults={
            "content": payload,
            "manifest": envelope,
            "sha256": digest,
            "content_size": len(payload),
        },
    )
    uri = f"{ARTIFACT_SCHEME}://{ARTIFACT_NAMESPACE}/{key}"
    return {
        "artifact": uri,
        "artifact_metadata": uri,
        "sha256": digest,
        "hmac_sha256": mac,
        "feature_schema_sha256": envelope["feature_schema_sha256"],
    }


def _download_legacy_r2_artifact(
    uri: str,
    expected_features: list[str] | tuple[str, ...],
) -> str:
    """Read a legacy R2 artifact safely while the one-time migration runs."""
    parsed = urlparse(str(uri))
    account = os.environ.get("CLOUDFLARE_R2_ACCOUNT_ID", "").strip()
    access = os.environ.get("CLOUDFLARE_R2_ACCESS_KEY_ID", "").strip()
    secret = os.environ.get("CLOUDFLARE_R2_SECRET_ACCESS_KEY", "").strip()
    configured_bucket = os.environ.get("CLOUDFLARE_R2_BUCKET", "").strip()
    signing_key = _signing_key()
    if parsed.scheme != "r2" or not parsed.netloc or not parsed.path.strip("/"):
        raise ValueError("Legacy model artifact reference is not a valid r2:// URI")
    if not all((account, access, secret, configured_bucket)):
        raise RuntimeError("Legacy R2 model artifact exists but its migration credentials are unavailable")
    if parsed.netloc != configured_bucket:
        raise ValueError("Legacy model artifact bucket does not match the configured trusted bucket")
    try:
        import boto3
    except ImportError as exc:
        raise RuntimeError("boto3 is required only while legacy R2 model artifacts remain") from exc

    client = boto3.client(
        "s3",
        endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        aws_access_key_id=access,
        aws_secret_access_key=secret,
        region_name="auto",
    )
    key = parsed.path.lstrip("/")
    sidecar_response = client.get_object(Bucket=configured_bucket, Key=f"{key}.json")
    sidecar = json.loads(sidecar_response["Body"].read())
    supplied_manifest_mac = str(sidecar.pop("manifest_hmac_sha256", ""))
    manifest_bytes = json.dumps(
        sidecar, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    expected_manifest_mac = hmac.new(
        signing_key.encode("utf-8"), manifest_bytes, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(supplied_manifest_mac, expected_manifest_mac):
        raise ValueError("Legacy model artifact metadata manifest HMAC verification failed")
    if sidecar.get("artifact_key") != key:
        raise ValueError("Legacy model artifact key does not match its signed manifest")

    expected_schema = schema_document(expected_features)
    expected_schema_hash = hashlib.sha256(
        json.dumps(expected_schema, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    actual_schema_hash = hashlib.sha256(
        json.dumps(sidecar.get("feature_schema", {}), sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if not hmac.compare_digest(expected_schema_hash, actual_schema_hash):
        raise ValueError("Model feature schema does not match the live inference feature contract")

    handle = tempfile.NamedTemporaryFile(
        prefix="algobot-verified-legacy-model-", suffix=".joblib", delete=False
    )
    temp_path = Path(handle.name)
    digest = hashlib.sha256()
    mac = hmac.new(signing_key.encode("utf-8"), digestmod=hashlib.sha256)
    body = None
    try:
        response = client.get_object(Bucket=configured_bucket, Key=key)
        body = response["Body"]
        with handle:
            for chunk in iter(lambda: body.read(CHUNK_SIZE), b""):
                digest.update(chunk)
                mac.update(chunk)
                handle.write(chunk)
            handle.flush()
        if not hmac.compare_digest(digest.hexdigest(), str(sidecar.get("sha256", ""))):
            raise ValueError("Legacy model artifact SHA-256 verification failed")
        if not hmac.compare_digest(mac.hexdigest(), str(sidecar.get("hmac_sha256", ""))):
            raise ValueError("Legacy model artifact HMAC verification failed")
        installed = package_versions()
        recorded = sidecar.get("packages", {})
        for package in TRACKED_PACKAGES:
            trained_version = recorded.get(package)
            if trained_version not in (None, "not-installed") and installed.get(package) != trained_version:
                raise RuntimeError(
                    f"Model dependency mismatch for {package}: "
                    f"trained={trained_version}, runtime={installed.get(package)}"
                )
        return str(temp_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    finally:
        if body is not None:
            body.close()


def download_verified_artifact(
    uri: str,
    expected_features: list[str] | tuple[str, ...],
) -> str:
    from .models import AIModelArtifact

    parsed = urlparse(str(uri))
    if parsed.scheme == "r2":
        return _download_legacy_r2_artifact(uri, expected_features)
    if parsed.scheme != ARTIFACT_SCHEME or parsed.netloc != ARTIFACT_NAMESPACE or not parsed.path.strip("/"):
        raise ValueError("Model artifact reference is not a valid database artifact URI")
    key = parsed.path.lstrip("/")
    artifact = AIModelArtifact.objects.get(artifact_key=key)
    sidecar = dict(artifact.manifest or {})
    signing_key = _signing_key()

    supplied_manifest_mac = str(sidecar.pop("manifest_hmac_sha256", ""))
    manifest_bytes = json.dumps(
        sidecar, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    expected_manifest_mac = hmac.new(
        signing_key.encode("utf-8"), manifest_bytes, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(supplied_manifest_mac, expected_manifest_mac):
        raise ValueError("Model artifact metadata manifest HMAC verification failed")

    if sidecar.get("artifact_key") != key:
        raise ValueError("Model artifact key does not match its signed manifest")
    expected_schema = schema_document(expected_features)
    expected_schema_hash = hashlib.sha256(
        json.dumps(expected_schema, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    actual_schema_hash = hashlib.sha256(
        json.dumps(sidecar.get("feature_schema", {}), sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if not hmac.compare_digest(expected_schema_hash, actual_schema_hash):
        raise ValueError("Model feature schema does not match the live inference feature contract")

    payload = bytes(artifact.content)
    digest = hashlib.sha256(payload).hexdigest()
    mac = hmac.new(signing_key.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(digest, str(sidecar.get("sha256", ""))):
        raise ValueError("Model artifact SHA-256 verification failed")
    if not hmac.compare_digest(mac, str(sidecar.get("hmac_sha256", ""))):
        raise ValueError("Model artifact HMAC verification failed")
    if not hmac.compare_digest(digest, str(artifact.sha256)):
        raise ValueError("Stored model artifact digest does not match its database record")

    installed = package_versions()
    recorded = sidecar.get("packages", {})
    for package in TRACKED_PACKAGES:
        trained_version = recorded.get(package)
        if trained_version not in (None, "not-installed") and installed.get(package) != trained_version:
            raise RuntimeError(
                f"Model dependency mismatch for {package}: "
                f"trained={trained_version}, runtime={installed.get(package)}"
            )

    handle = tempfile.NamedTemporaryFile(
        prefix="algobot-verified-model-", suffix=".joblib", delete=False
    )
    temp_path = Path(handle.name)
    try:
        with handle:
            handle.write(payload)
            handle.flush()
        return str(temp_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
