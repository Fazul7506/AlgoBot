"""Ensure every supported broker is represented in the broker catalog."""

from django.test import TestCase

from apps.brokers.constants import BROKER_TYPES, PRODUCTION_BROKERS
from apps.brokers.models import Broker
from apps.brokers.services import BrokerManager


class BrokerCatalogCoverageTests(TestCase):
    def test_catalog_covers_every_supported_broker_type(self):
        self.assertSetEqual(set(BrokerManager.broker_catalog), set(BROKER_TYPES))

    def test_catalog_seed_is_idempotent_and_scaffolds_stay_non_live(self):
        manager = BrokerManager()
        manager.ensure_defaults()
        manager.ensure_defaults()

        self.assertEqual(Broker.objects.count(), len(BROKER_TYPES))
        for broker in Broker.objects.exclude(broker_type__in=PRODUCTION_BROKERS):
            self.assertEqual(broker.status, "coming_soon")
            self.assertFalse(broker.supports_live)
            self.assertEqual(broker.metadata.get("adapter_state"), "scaffold")
