"""/ads-offers/ spend sync: « no spend yet » (0) is not « Meta didn't answer » (keep + warn)."""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from . import views
from .models import Ad


def meta(answered, spend_map):
    def fetch(start, end, status=None):
        if status is not None and answered:
            status["answered"] = True
        return spend_map
    return fetch


class AdsSyncTests(TestCase):
    def setUp(self):
        self.ad = Ad.objects.create(campaign_id="C1", campaign_name="Prime", spend=Decimal("971.52"))

    def sync(self, answered, spend_map):
        with patch.object(views, "_meta_fetch_spend_by_campaign", side_effect=meta(answered, spend_map)), \
                patch.object(views, "_meta_fetch_campaign_status", return_value={}):
            return views._sync_ads_from_meta("2026-12-21", "2026-12-21")

    def test_answered_without_spend_resets_to_zero(self):
        self.assertTrue(self.sync(True, {})[0])
        self.ad.refresh_from_db()
        self.assertEqual(self.ad.spend, Decimal("0"))

    def test_no_answer_keeps_figures_and_page_warns(self):
        self.assertFalse(self.sync(False, {})[0])
        self.ad.refresh_from_db()
        self.assertEqual(self.ad.spend, Decimal("971.52"))
        owner = User.objects.create_superuser("own", "o@x.tn", "pw")
        prof = getattr(owner, "profile", None)
        if prof is not None and getattr(prof, "must_change_password", False):
            prof.must_change_password = False
            prof.save()
        self.client.force_login(owner)
        with patch.object(views, "_meta_fetch_spend_by_campaign", side_effect=meta(False, {})), \
                patch.object(views, "_meta_fetch_campaign_status", return_value={}):
            page = self.client.get("/ads-offers/").content.decode()
        self.assertIn("Meta n'a pas répondu", page)
        with patch.object(views, "_meta_fetch_spend_by_campaign", side_effect=meta(True, {})), \
                patch.object(views, "_meta_fetch_campaign_status", return_value={}):
            page = self.client.get("/ads-offers/").content.decode()
        self.assertNotIn("Meta n'a pas répondu", page)

    def test_normal_spend_still_synced(self):
        self.assertTrue(self.sync(True, {"C1": {"name": "Prime", "spend": 12.5}})[0])
        self.ad.refresh_from_db()
        self.assertEqual(self.ad.spend, Decimal("12.5"))
