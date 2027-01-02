"""Move verified legacy R2 model artifacts into Supabase PostgreSQL.

The command is idempotent. Each verified database copy and model-reference
update commits before the R2 source is deleted. Failed source deletions remain
tracked on AIModelArtifact and are retried on the next deployment.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from urllib.parse import urlparse

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.ai_engine.models import AIModel, AIModelArtifact


class Command(BaseCommand):
    help = "Migrate verified legacy R2 model artifacts into PostgreSQL"

    def add_arguments(self, parser):
        parser.add_argument(
            "--delete-source",
            action="store_true",
            help="Delete R2 objects after their verified database copy and model references commit",
        )
        parser.add_argument(
            "--delete-bucket",
            action="store_true",
            help="Delete the dedicated model-artifact bucket after all model objects are migrated",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Verify and count R2 artifacts without changing database or object storage",
        )

    @staticmethod
    def _parse_uri(uri, configured_bucket):
        parsed = urlparse(str(uri))
        bucket, key = parsed.netloc, parsed.path.lstrip("/")
        if parsed.scheme != "r2" or not bucket or not key or bucket != configured_bucket:
            raise ValueError("invalid or untrusted R2 artifact reference")
        return bucket, key

    @staticmethod
    def _delete_source(client, bucket, key):
        client.delete_object(Bucket=bucket, Key=key)
        client.delete_object(Bucket=bucket, Key=f"{key}.json")

    def _purge_model_bucket(self, client, bucket):
        prefix = os.environ.get("AI_MODEL_PREFIX", "algobot/models").strip("/")
        model_keys = []
        unrelated_count = 0
        try:
            paginator = client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=bucket):
                for item in page.get("Contents", []):
                    key = item["Key"]
                    if key == prefix or key.startswith(f"{prefix}/"):
                        model_keys.append(key)
                    else:
                        unrelated_count += 1
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code in {"NoSuchBucket", "404", "NotFound"}:
                return {"bucket_deleted": True, "deleted_objects": 0, "already_absent": True}
            raise

        if unrelated_count:
            self.stderr.write(
                f"Preserved R2 bucket: {unrelated_count} object(s) exist outside the AlgoBot model prefix."
            )
            return {
                "bucket_deleted": False,
                "deleted_objects": 0,
                "unrelated_objects": unrelated_count,
            }

        deleted = 0
        for offset in range(0, len(model_keys), 1000):
            batch = model_keys[offset : offset + 1000]
            if not batch:
                continue
            response = client.delete_objects(
                Bucket=bucket,
                Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True},
            )
            errors = response.get("Errors", [])
            if errors:
                raise RuntimeError(f"R2 returned {len(errors)} object deletion error(s)")
            deleted += len(batch)

        remaining = client.list_objects_v2(Bucket=bucket, MaxKeys=1).get("Contents", [])
        if remaining:
            raise RuntimeError("R2 model-artifact bucket is not empty after cleanup")
        client.delete_bucket(Bucket=bucket)
        return {"bucket_deleted": True, "deleted_objects": deleted}

    def handle(self, *args, **options):
        candidates: dict[str, list[int]] = {}
        for model in AIModel.objects.exclude(metadata__artifact__isnull=True).only("id", "metadata").iterator():
            uri = str((model.metadata or {}).get("artifact") or "")
            if uri.startswith("r2://"):
                candidates.setdefault(uri, []).append(model.pk)

        pending_cleanup = list(
            AIModelArtifact.objects.exclude(legacy_source_uri="")
            .values_list("artifact_key", "legacy_source_uri")
        )
        if not candidates and (not options["delete_source"] or not pending_cleanup) and not options["delete_bucket"]:
            self.stdout.write(self.style.SUCCESS("No legacy R2 model artifacts remain."))
            return

        account = os.environ.get("CLOUDFLARE_R2_ACCOUNT_ID", "").strip()
        access = os.environ.get("CLOUDFLARE_R2_ACCESS_KEY_ID", "").strip()
        secret = os.environ.get("CLOUDFLARE_R2_SECRET_ACCESS_KEY", "").strip()
        configured_bucket = os.environ.get("CLOUDFLARE_R2_BUCKET", "").strip()
        signing_key = os.environ.get("AI_MODEL_SIGNING_KEY", "").strip()
        if not all((account, access, secret, configured_bucket, signing_key)):
            raise CommandError("Legacy R2 artifacts or cleanup records exist but migration credentials are incomplete.")

        try:
            import boto3
        except ImportError as exc:
            raise CommandError("boto3 is required only for the one-time R2 artifact migration.") from exc

        client = boto3.client(
            "s3",
            endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
            aws_access_key_id=access,
            aws_secret_access_key=secret,
            region_name="auto",
        )

        if options["delete_source"] and not options["dry_run"]:
            for artifact_key, source_uri in pending_cleanup:
                try:
                    bucket, key = self._parse_uri(source_uri, configured_bucket)
                    self._delete_source(client, bucket, key)
                    AIModelArtifact.objects.filter(
                        artifact_key=artifact_key, legacy_source_uri=source_uri
                    ).update(legacy_source_uri="")
                except Exception as exc:
                    raise CommandError(
                        f"Could not finish legacy artifact cleanup for {artifact_key}: {type(exc).__name__}"
                    ) from exc

        migrated = 0
        for uri, model_ids in candidates.items():
            model_id = model_ids[0]
            try:
                bucket, key = self._parse_uri(uri, configured_bucket)
                manifest_response = client.get_object(Bucket=bucket, Key=f"{key}.json")
                manifest = json.loads(manifest_response["Body"].read())
                supplied_manifest_mac = str(manifest.get("manifest_hmac_sha256") or "")
                unsigned_manifest = dict(manifest)
                unsigned_manifest.pop("manifest_hmac_sha256", None)
                manifest_bytes = json.dumps(
                    unsigned_manifest, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
                expected_manifest_mac = hmac.new(
                    signing_key.encode("utf-8"), manifest_bytes, hashlib.sha256
                ).hexdigest()
                if not hmac.compare_digest(supplied_manifest_mac, expected_manifest_mac):
                    raise ValueError("manifest HMAC mismatch")
                if str(manifest.get("artifact_key") or "") != key:
                    raise ValueError("manifest artifact key mismatch")

                artifact_response = client.get_object(Bucket=bucket, Key=key)
                payload = artifact_response["Body"].read()
                digest = hashlib.sha256(payload).hexdigest()
                artifact_mac = hmac.new(
                    signing_key.encode("utf-8"), payload, hashlib.sha256
                ).hexdigest()
                if not hmac.compare_digest(digest, str(manifest.get("sha256") or "")):
                    raise ValueError("artifact SHA-256 mismatch")
                if not hmac.compare_digest(artifact_mac, str(manifest.get("hmac_sha256") or "")):
                    raise ValueError("artifact HMAC mismatch")

                if options["dry_run"]:
                    migrated += 1
                    self.stdout.write(f"Verified model_id={model_id} bytes={len(payload)}")
                    continue

                database_uri = f"db://algobot-models/{key}"
                with transaction.atomic():
                    AIModelArtifact.objects.update_or_create(
                        artifact_key=key,
                        defaults={
                            "content": payload,
                            "manifest": manifest,
                            "sha256": digest,
                            "content_size": len(payload),
                            "legacy_source_uri": uri,
                        },
                    )
                    for related_model in AIModel.objects.filter(pk__in=model_ids).only("id", "metadata"):
                        metadata = dict(related_model.metadata or {})
                        metadata["artifact"] = database_uri
                        metadata["artifact_metadata"] = database_uri
                        related_model.metadata = metadata
                        related_model.save(update_fields=["metadata"])

                if options["delete_source"]:
                    self._delete_source(client, bucket, key)
                    AIModelArtifact.objects.filter(
                        artifact_key=key, legacy_source_uri=uri
                    ).update(legacy_source_uri="")
                migrated += 1
                self.stdout.write(f"Migrated model_id={model_id} bytes={len(payload)}")
            except Exception as exc:
                raise CommandError(
                    f"Migration stopped at model_id={model_id}: {type(exc).__name__}: {exc}"
                ) from exc

        if options["delete_bucket"]:
            remaining_model_refs = any(
                str((metadata or {}).get("artifact") or "").startswith("r2://")
                for metadata in AIModel.objects.values_list("metadata", flat=True).iterator()
            )
            pending_cleanup_exists = AIModelArtifact.objects.exclude(legacy_source_uri="").exists()
            if remaining_model_refs or pending_cleanup_exists:
                raise CommandError("R2 bucket deletion blocked while legacy model references or cleanup records remain.")
            if not options["delete_source"]:
                raise CommandError("--delete-bucket requires --delete-source.")
            result = self._purge_model_bucket(client, configured_bucket)
            self.stdout.write(f"Legacy R2 bucket cleanup result: {result}")

        self.stdout.write(self.style.SUCCESS(
            f"Verified and migrated {migrated} of {len(candidates)} unique legacy model artifact(s)."
        ))
