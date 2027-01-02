"""Move verified legacy R2 model artifacts into Supabase PostgreSQL.

The command is idempotent. It verifies each R2 sidecar and model byte stream
before committing the database copy and updating AIModel metadata. Source R2
objects are deleted only after the database transaction succeeds.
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
    help = "Migrate verified legacy Cloudflare R2 model artifacts into PostgreSQL"

    def add_arguments(self, parser):
        parser.add_argument(
            "--delete-source",
            action="store_true",
            help="Delete R2 objects only after their verified database copy is committed",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Verify and count R2 artifacts without changing database or object storage",
        )

    def handle(self, *args, **options):
        candidates: dict[str, list[int]] = {}
        for model in AIModel.objects.exclude(metadata__artifact__isnull=True).only("id", "metadata").iterator():
            uri = str((model.metadata or {}).get("artifact") or "")
            if uri.startswith("r2://"):
                candidates.setdefault(uri, []).append(model.pk)

        if not candidates:
            self.stdout.write(self.style.SUCCESS("No legacy R2 model artifacts remain."))
            return

        account = os.environ.get("CLOUDFLARE_R2_ACCOUNT_ID", "").strip()
        access = os.environ.get("CLOUDFLARE_R2_ACCESS_KEY_ID", "").strip()
        secret = os.environ.get("CLOUDFLARE_R2_SECRET_ACCESS_KEY", "").strip()
        configured_bucket = os.environ.get("CLOUDFLARE_R2_BUCKET", "").strip()
        signing_key = os.environ.get("AI_MODEL_SIGNING_KEY", "").strip()
        if not all((account, access, secret, configured_bucket, signing_key)):
            raise CommandError("Legacy R2 artifacts exist but the migration credentials are incomplete.")

        try:
            import boto3
        except ImportError as exc:
            raise CommandError("boto3 is required only for the one-time R2 migration.") from exc

        client = boto3.client(
            "s3",
            endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
            aws_access_key_id=access,
            aws_secret_access_key=secret,
            region_name="auto",
        )
        migrated = 0
        for uri, model_ids in candidates.items():
            model_id = model_ids[0]
            parsed = urlparse(uri)
            bucket, key = parsed.netloc, parsed.path.lstrip("/")
            if not bucket or not key or bucket != configured_bucket:
                raise CommandError(f"Model {model_id} has an invalid or untrusted R2 artifact reference.")

            try:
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
                        },
                    )
                    for related_model in AIModel.objects.filter(pk__in=model_ids).only("id", "metadata"):
                        metadata = dict(related_model.metadata or {})
                        metadata["artifact"] = database_uri
                        metadata["artifact_metadata"] = database_uri
                        related_model.metadata = metadata
                        related_model.save(update_fields=["metadata"])

                # Never delete the source until the signed database copy and
                # the model's new reference have committed successfully.
                if options["delete_source"]:
                    client.delete_object(Bucket=bucket, Key=key)
                    client.delete_object(Bucket=bucket, Key=f"{key}.json")
                migrated += 1
                self.stdout.write(f"Migrated model_id={model_id} bytes={len(payload)}")
            except Exception as exc:
                raise CommandError(
                    f"Migration stopped at model_id={model_id}: {type(exc).__name__}: {exc}"
                ) from exc

        self.stdout.write(self.style.SUCCESS(
            f"Verified and migrated {migrated} of {len(candidates)} unique legacy model artifact(s)."
        ))
