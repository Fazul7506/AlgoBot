from datetime import timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core.models import Invoice, Payment, PaymentWebhookEvent, ReferralReward, Subscription
from apps.core.services.payment_service import PaymentService


class PaymentReconciler:
    """Persist provider callbacks using the canonical Payment model states."""

    SUCCESS = {"COMPLETE", "COMPLETED", "SUCCESS", "SUCCEEDED", "PAID"}
    FAILED = {"FAILED", "FAILURE", "INVALID", "REVERSED"}
    PROCESSING = {"PROCESSING", "IN_PROGRESS", "IN-PROGRESS"}

    @staticmethod
    def normalize_status(value):
        value = str(value or "").strip().upper()
        if value in PaymentReconciler.SUCCESS:
            return "COMPLETED"
        if value in PaymentReconciler.FAILED:
            return "FAILED"
        if value in PaymentReconciler.PROCESSING:
            return "PROCESSING"
        if value in {"CANCELLED", "CANCELED"}:
            return "CANCELLED"
        return "PENDING"

    @staticmethod
    def _minor_units(value):
        try:
            return int((Decimal(str(value or 0)) * Decimal("100")).quantize(Decimal("1")))
        except (InvalidOperation, ValueError, TypeError):
            return 0

    @staticmethod
    def _reference_parts(reference):
        parts = str(reference or "").split("-")
        if len(parts) < 3 or parts[0] not in {"IS", "PP", "PY"}:
            return None, ""
        try:
            user_id = int(parts[1])
        except (TypeError, ValueError):
            return None, ""
        return user_id, parts[2].upper()

    @classmethod
    def _resolve_user_and_plan(cls, metadata, invoice=None):
        metadata = metadata if isinstance(metadata, dict) else {}
        plan = str(metadata.get("plan") or metadata.get("plan_key") or "").upper()
        user_id = metadata.get("user_id") or metadata.get("userId")
        nested = metadata.get("metadata")
        if isinstance(nested, dict):
            nested_user, nested_plan = cls._resolve_user_and_plan(nested, invoice=invoice)
            user_id = user_id or nested_user
            plan = plan or nested_plan
        reference = metadata.get("api_ref") or metadata.get("reference") or metadata.get("merchant_reference") or metadata.get("OrderMerchantReference")
        ref_user, ref_plan = cls._reference_parts(reference)
        user_id = user_id or ref_user
        plan = plan or ref_plan
        if invoice:
            invoice_meta = invoice.metadata or {}
            invoice_user, invoice_plan = cls._resolve_user_and_plan(invoice_meta)
            user_id = user_id or invoice.user_id or invoice_user
            plan = plan or invoice_plan
        try:
            user_id = int(user_id) if user_id else None
        except (TypeError, ValueError):
            user_id = None
        return user_id, plan

    @classmethod
    def reconcile(cls, *, provider, external_id, status, amount=None, currency="USD", metadata=None, require_existing_invoice=False):
        metadata = metadata if isinstance(metadata, dict) else {}
        provider = str(provider or "").strip().lower()
        external_id = str(external_id or "").strip()
        if not external_id:
            return None
        user_id, plan_key = cls._resolve_user_and_plan(metadata)
        user = get_user_model().objects.filter(pk=user_id).first() if user_id else None
        if not user:
            return {"received": True, "provider": provider, "status": cls.normalize_status(status), "external_id": external_id, "unresolved_user": True}

        normalized = cls.normalize_status(status)
        amount_minor = cls._minor_units(amount)
        currency = str(currency or "USD").upper()
        with transaction.atomic():
            invoice = Invoice.objects.select_for_update().filter(external_id=external_id).first()
            if not invoice:
                reference = metadata.get("api_ref") or metadata.get("reference") or metadata.get("merchant_reference")
                if reference:
                    invoice = Invoice.objects.select_for_update().filter(metadata__reference=reference, user=user).first()
            if not invoice:
                if require_existing_invoice:
                    return {
                        "received": True,
                        "provider": provider,
                        "status": normalized,
                        "external_id": external_id,
                        "unresolved_invoice": True,
                        "retryable": True,
                    }
                invoice = Invoice.objects.create(
                    user=user,
                    external_id=external_id,
                    amount_cents=amount_minor,
                    currency=currency,
                    paid=False,
                    metadata={"provider": provider, "payment": metadata, "plan": plan_key},
                )
            elif invoice.user_id != user.id:
                return {"received": True, "provider": provider, "status": normalized, "external_id": external_id, "rejected": "invoice_owner_mismatch"}

            expected_amount = int(invoice.amount_cents or 0)
            expected_currency = str(invoice.currency or "USD").upper()
            received_currency = str(currency or "USD").upper()
            if amount_minor < 0:
                return {"received": True, "provider": provider, "status": normalized, "external_id": external_id, "rejected": "negative_amount"}
            if amount_minor and expected_amount and amount_minor != expected_amount:
                return {"received": True, "provider": provider, "status": normalized, "external_id": external_id, "rejected": "amount_mismatch", "expected_amount_cents": expected_amount, "received_amount_cents": amount_minor}
            if expected_currency and received_currency and expected_currency != received_currency:
                return {"received": True, "provider": provider, "status": normalized, "external_id": external_id, "rejected": "currency_mismatch", "expected_currency": expected_currency, "received_currency": received_currency}

            if not invoice.external_id:
                invoice.external_id = external_id
            if plan_key and not (invoice.metadata or {}).get("plan"):
                invoice.metadata = {**(invoice.metadata or {}), "plan": plan_key}
            invoice.metadata = {**(invoice.metadata or {}), "provider": provider, "payment": metadata}
            if amount_minor:
                invoice.amount_cents = amount_minor
            invoice.currency = currency

            payment = Payment.objects.select_for_update().filter(external_id=external_id).first()
            was_completed = bool(payment and (payment.status == "COMPLETED" or invoice.paid))
            if payment and cls._should_ignore_transition(payment.status, normalized):
                normalized = payment.status
            if not payment:
                payment = Payment.objects.create(user=user, invoice=invoice, external_id=external_id, amount_cents=amount_minor or invoice.amount_cents, currency=currency, status="PENDING")
            elif payment.user_id != user.id:
                return {"received": True, "provider": provider, "status": normalized, "external_id": external_id, "rejected": "payment_owner_mismatch"}

            payment.invoice = invoice
            payment.amount_cents = amount_minor or payment.amount_cents
            payment.currency = currency
            payment.status = normalized
            payment.save(update_fields=["invoice", "amount_cents", "currency", "status"])

            if normalized == "COMPLETED":
                invoice.paid = True
                invoice.save(update_fields=["external_id", "paid", "amount_cents", "currency", "metadata"])
                if not was_completed:
                    cls._activate_subscription_and_referral(user, invoice, plan_key)
            else:
                invoice.save(update_fields=["external_id", "amount_cents", "currency", "metadata"])

        return {"received": True, "provider": provider, "status": normalized, "external_id": external_id, "payment_id": payment.id}

    @staticmethod
    def _should_ignore_transition(current, incoming):
        current = str(current or "PENDING").upper()
        incoming = str(incoming or "PENDING").upper()
        if current in {"COMPLETED", "REFUNDED"} and incoming != current:
            return True
        if current in {"FAILED", "CANCELLED"} and incoming in {"PENDING", "PROCESSING"}:
            return True
        if current == "PROCESSING" and incoming == "PENDING":
            return True
        return False

    @staticmethod
    def _event_key(data, raw_payload):
        for key in ("event_id", "eventId", "event_uuid", "uuid", "id"):
            value = data.get(key) if isinstance(data, dict) else None
            if value:
                return str(value)[:255]
        raw = raw_payload if isinstance(raw_payload, bytes) else str(raw_payload).encode()
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _sanitize_provider_payload(value, key=""):
        if isinstance(value, dict):
            clean = {}
            for name, item in value.items():
                name_lower = str(name).lower()
                if name_lower in {"setup_url", "checkout_url", "payment_link", "authorization", "token", "access_token", "secret", "secret_key"}:
                    clean[str(name)] = "[REDACTED]"
                else:
                    clean[str(name)] = PaymentReconciler._sanitize_provider_payload(item, str(name))
            return clean
        if isinstance(value, list):
            return [PaymentReconciler._sanitize_provider_payload(item, key) for item in value[:100]]
        if isinstance(value, str):
            lowered = value.lower()
            if "subscriptions/charge/" in lowered or "authorization:" in lowered:
                return "[REDACTED]"
            return value[:1000]
        return value

    @classmethod
    def _record_webhook(cls, provider, data, raw_payload, external_id, received_status):
        safe_data = cls._sanitize_provider_payload(data)
        raw = raw_payload if isinstance(raw_payload, bytes) else json.dumps(data, sort_keys=True, default=str).encode()
        event_key = cls._event_key(data, raw)
        payload_hash = hashlib.sha256(raw).hexdigest()
        try:
            event, created = PaymentWebhookEvent.objects.get_or_create(
                provider=provider, event_key=event_key,
                defaults={"payload_hash": payload_hash, "external_id": str(external_id or ""),
                          "received_status": str(received_status or "")[:32], "payload": safe_data, "attempts": 1},
            )
        except IntegrityError:
            event = PaymentWebhookEvent.objects.get(provider=provider, event_key=event_key)
            created = False
        return event, created

    @staticmethod
    def _finish_webhook(event, status="", error=""):
        event.processed_status = str(status or "")[:32]
        event.last_error = str(error or "")[:500]
        event.processed_at = timezone.now() if not error else None
        event.attempts = (event.attempts or 0) + 1
        event.save(update_fields=["processed_status", "last_error", "processed_at", "attempts"])

    @classmethod
    def _activate_subscription_and_referral(cls, user, invoice, plan_key):
        plan = plan_key if plan_key in {choice[0] for choice in Subscription.PLAN_CHOICES} else ""
        subscription, _ = Subscription.objects.select_for_update().get_or_create(user=user)
        if plan:
            subscription.plan = plan
        subscription.price_cents = invoice.amount_cents
        subscription.currency = str(invoice.currency or "USD").upper()
        provider = str((invoice.metadata or {}).get("provider") or "").lower()
        provider_subscription_id = str((invoice.metadata or {}).get("subscription_id") or "").strip()
        subscription.provider = provider
        subscription.provider_subscription_id = provider_subscription_id
        subscription.recurring = plan != "FREE" and provider == "intasend" and bool(provider_subscription_id)
        subscription.is_active = True
        subscription.renewed_at = timezone.now()
        subscription.expires_at = (
            timezone.now() + timedelta(days=int(getattr(settings, "ALGOBOT_SUBSCRIPTION_PERIOD_DAYS", 30)))
            if plan and plan != "FREE" else None
        )
        subscription.save()

        profile = getattr(user, "trading_profile", None)
        referrer = getattr(profile, "referred_by", None) if profile else None
        if not referrer:
            return
        reward_amount = Decimal(str(getattr(settings, "REFERRAL_CREDIT_AMOUNT", "0") or "0"))
        if reward_amount <= 0:
            reward_amount = (Decimal(invoice.amount_cents or 0) / Decimal("100")) * Decimal("0.05")
        reward, created = ReferralReward.objects.get_or_create(referrer=referrer, referee=user, defaults={"amount_credits": reward_amount})
        if created:
            profile.referral_credits = (profile.referral_credits or Decimal("0")) + reward_amount
            profile.save(update_fields=["referral_credits"])

    @classmethod
    def handle_intasend_webhook(cls, payload):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload, sort_keys=True, default=str).encode()
        data = PaymentService._parse_payload(payload)
        configured = str(getattr(settings, "INTASEND_WEBHOOK_CHALLENGE", "") or "")
        if not configured or str(data.get("challenge", "")) != configured:
            return None
        if data.get("subscription_id") and isinstance(data.get("payments"), list):
            from apps.core.models import Subscription
            subscription = Subscription.objects.filter(provider_subscription_id=str(data["subscription_id"])).select_related("user").first()
            if not subscription:
                invoice = Invoice.objects.filter(metadata__subscription_id=str(data["subscription_id"])).select_related("user").order_by("-created_at").first()
                if invoice:
                    subscription = Subscription.objects.filter(user=invoice.user).first()
                    if subscription:
                        subscription.provider = "intasend"
                        subscription.provider_subscription_id = str(data["subscription_id"])[:255]
                        subscription.save(update_fields=["provider", "provider_subscription_id"])
            if not subscription:
                return {"received": True, "provider": "intasend", "unresolved_subscription": True, "retryable": True}
            event, created = cls._record_webhook("intasend", data, raw, str(data["subscription_id"]), data.get("status"))
            if not created and event.processed_at:
                return {"received": True, "duplicate": True, "provider": "intasend", "subscription_id": str(data["subscription_id"])}
            results = []
            for item in data["payments"]:
                invoice_data = item.get("invoice") if isinstance(item, dict) else {}
                invoice_data = invoice_data if isinstance(invoice_data, dict) else {}
                recurring_id = invoice_data.get("invoice_id") or item.get("transaction_id")
                if not recurring_id:
                    continue
                metadata = {"user_id": subscription.user_id, "plan": subscription.plan, "provider": "intasend", "subscription_id": str(data["subscription_id"]), "subscription_event": True, "provider_payload": cls._sanitize_provider_payload(data)}
                results.append(cls.reconcile(provider="intasend", external_id=str(recurring_id), status=invoice_data.get("state"), amount=invoice_data.get("value") or invoice_data.get("amount") or invoice_data.get("net_amount"), currency=invoice_data.get("currency", subscription.currency or "USD"), metadata=metadata))
            cls._finish_webhook(event, "RECURRING_PROCESSED")
            return {"received": True, "provider": "intasend", "subscription_id": str(data["subscription_id"]), "payments": results}
        invoice_id = data.get("invoice_id") or data.get("id")
        api_ref = data.get("api_ref") or data.get("reference")
        external_id = invoice_id or api_ref
        if not external_id:
            return None
        event, created = cls._record_webhook("intasend", data, raw, external_id, data.get("state"))
        if not created and event.processed_at:
            return {"received": True, "duplicate": True, "provider": "intasend", "external_id": str(external_id)}
        verified = PaymentService().get_intasend_payment_status(str(invoice_id)) if invoice_id else None
        if not verified:
            cls._finish_webhook(event, error="provider_status_unavailable")
            return {"received": True, "provider": "intasend", "external_id": str(external_id), "retryable": True}
        invoice_data = verified.get("invoice") if isinstance(verified, dict) else {}
        invoice_data = invoice_data if isinstance(invoice_data, dict) else verified
        matched_invoice = Invoice.objects.filter(metadata__reference=str(api_ref or "")).first() if api_ref else None
        matched_invoice = matched_invoice or Invoice.objects.filter(external_id=str(invoice_id or "")).first()
        verified_currency = invoice_data.get("currency") or (matched_invoice.currency if matched_invoice else "USD")
        result = cls.reconcile(
            provider="intasend",
            external_id=str(invoice_data.get("invoice_id") or invoice_data.get("id") or invoice_id),
            status=invoice_data.get("state"),
            amount=invoice_data.get("value") or invoice_data.get("amount") or invoice_data.get("net_amount"),
            currency=verified_currency,
            metadata=cls._sanitize_provider_payload({**data, **invoice_data}),
            require_existing_invoice=True,
        )
        if result is not None:
            cls._finish_webhook(event, result.get("status", ""))
        return result

    @classmethod
    def handle_paypal_webhook(cls, payload):
        """Reconcile verified PayPal capture events using server-fetched order data."""
        raw = payload if isinstance(payload, bytes) else json.dumps(payload, sort_keys=True, default=str).encode()
        data = PaymentService._parse_payload(payload)
        event_type = str(data.get("event_type") or "").upper()
        resource = data.get("resource") if isinstance(data.get("resource"), dict) else {}
        if event_type not in {"PAYMENT.CAPTURE.COMPLETED", "PAYMENT.CAPTURE.PENDING", "PAYMENT.CAPTURE.DENIED"}:
            return {"received": True, "provider": "paypal", "ignored": True, "event_type": event_type}
        capture_id = str(resource.get("id") or "").strip()
        related = resource.get("supplementary_data", {}).get("related_ids", {}) if isinstance(resource.get("supplementary_data"), dict) else {}
        order_id = str(related.get("order_id") or "").strip() if isinstance(related, dict) else ""
        if not capture_id or not order_id:
            return None
        event, created = cls._record_webhook("paypal", data, raw, capture_id, event_type)
        if not created and event.processed_at:
            return {"received": True, "duplicate": True, "provider": "paypal", "external_id": capture_id}
        order = PaymentService().get_paypal_order(order_id)
        if not order:
            cls._finish_webhook(event, error="paypal_order_lookup_unavailable")
            return {"received": True, "provider": "paypal", "retryable": True, "external_id": capture_id}
        units = order.get("purchase_units") if isinstance(order.get("purchase_units"), list) else []
        unit = units[0] if units and isinstance(units[0], dict) else {}
        reference = str(unit.get("custom_id") or unit.get("invoice_id") or "").strip()
        amount = resource.get("amount") if isinstance(resource.get("amount"), dict) else {}
        if not amount.get("value") or not amount.get("currency_code"):
            cls._finish_webhook(event, error="paypal_capture_amount_missing")
            return {"received": True, "provider": "paypal", "retryable": True, "external_id": capture_id}
        status = "COMPLETED" if event_type == "PAYMENT.CAPTURE.COMPLETED" and str(resource.get("status", "")).upper() == "COMPLETED" else ("FAILED" if event_type == "PAYMENT.CAPTURE.DENIED" else "PENDING")
        invoice = Invoice.objects.filter(metadata__reference=reference, metadata__provider="paypal").first() if reference else None
        if not invoice:
            cls._finish_webhook(event, error="matching_invoice_not_found")
            return {"received": True, "provider": "paypal", "retryable": True, "unresolved_invoice": True}
        result = cls.reconcile(provider="paypal", external_id=capture_id, status=status,
            amount=amount.get("value"), currency=amount.get("currency_code", invoice.currency),
            metadata={"reference": reference, "user_id": invoice.user_id, "plan": (invoice.metadata or {}).get("plan"), "order_id": order_id},
            require_existing_invoice=True)
        if result is not None:
            cls._finish_webhook(event, result.get("status", ""), "" if not result.get("retryable") else "invoice_reconciliation_retryable")
        return result

    @classmethod
    def handle_pesapal_webhook(cls, payload):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload, sort_keys=True, default=str).encode()
        data = PaymentService._parse_payload(payload)
        tracking_id = data.get("OrderTrackingId") or data.get("orderTrackingId") or data.get("order_tracking_id")
        merchant_reference = data.get("OrderMerchantReference") or data.get("orderMerchantReference") or data.get("merchant_reference") or ""
        if not tracking_id:
            return None
        verified = PaymentService().get_pesapal_transaction_status(str(tracking_id))
        if not verified:
            return {"received": True, "provider": "pesapal", "external_id": str(tracking_id), "retryable": True}
        event, created = cls._record_webhook("pesapal", data, raw, tracking_id, verified.get("payment_status_description"))
        ack = {"orderNotificationType": data.get("OrderNotificationType") or data.get("orderNotificationType") or "IPNCHANGE", "orderTrackingId": str(tracking_id), "orderMerchantReference": merchant_reference, "status": 200}
        if not created and event.processed_at:
            return {"received": True, "duplicate": True, "provider": "pesapal", "external_id": str(tracking_id), "ipn_ack": ack}
        matched_invoice = Invoice.objects.filter(metadata__reference=str(merchant_reference or "")).first() if merchant_reference else None
        verified_currency = verified.get("currency") or (matched_invoice.currency if matched_invoice else "USD")
        result = cls.reconcile(provider="pesapal", external_id=str(tracking_id), status=verified.get("payment_status_description"), amount=verified.get("amount"), currency=verified_currency, metadata={"merchant_reference": merchant_reference, "pesapal": verified},
            require_existing_invoice=True,
        )
        if result is not None:
            cls._finish_webhook(event, result.get("status", ""))
            result["ipn_ack"] = ack
        return result

    @classmethod
    def handle_pesapal_callback(cls, tracking_id, merchant_reference):
        if not tracking_id:
            return None
        status = PaymentService().get_pesapal_transaction_status(str(tracking_id))
        if not status:
            return None
        matched_invoice = Invoice.objects.filter(metadata__reference=str(merchant_reference or "")).first() if merchant_reference else None
        verified_currency = status.get("currency") or (matched_invoice.currency if matched_invoice else "USD")
        return cls.reconcile(provider="pesapal", external_id=str(tracking_id), status=status.get("payment_status_description"), amount=status.get("amount"), currency=verified_currency, metadata={"merchant_reference": merchant_reference, "pesapal": status})
