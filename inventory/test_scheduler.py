"""Jobs the app runs by itself: Instagram access renewal and Navex statuses."""
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from . import scheduler, views
from .models import AuditLog, Customer, MetaToken, Order, SalesPage


def at(h, m=5, day=20):
    return datetime(2026, 12, day, h, m, tzinfo=timezone.get_current_timezone())


class ScheduleTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_slots(self):
        with patch.object(scheduler, "job_refresh_tokens") as tok, \
                patch.object(scheduler, "job_navex") as nav:
            self.assertEqual(scheduler.run_due_jobs(at(3)), [])
            self.assertEqual(scheduler.run_due_jobs(at(6)), ["tokens"])
            self.assertEqual(scheduler.run_due_jobs(at(8)), ["navex"])
            self.assertEqual(scheduler.run_due_jobs(at(8, 40)), [])          # same hour
            self.assertEqual(scheduler.run_due_jobs(at(20)), ["navex"])
            self.assertEqual(scheduler.run_due_jobs(at(21)), [])
            self.assertEqual(scheduler.run_due_jobs(at(9, day=21)), ["tokens", "navex"])
        self.assertEqual((tok.call_count, nav.call_count), (2, 3))

    def test_one_failure_is_logged_and_does_not_block_the_other(self):
        with patch.object(views, "_refresh_meta_tokens", side_effect=ValueError("boom")), \
                patch.object(views, "_sync_navex_for_v2_orders", return_value=(7, 5)):
            self.assertEqual(scheduler.run_due_jobs(at(9)), ["tokens", "navex"])
        logs = list(AuditLog.objects.filter(username="system_cron").values_list("description", flat=True))
        self.assertTrue(any("boom" in d for d in logs))
        self.assertTrue(any("5/7" in d for d in logs))


class TokenRenewalTests(TestCase):
    def test_renews_30_days_ahead_and_keeps_failure_visible(self):
        soon = MetaToken(account_id="A", platform="instagram", expires_at=timezone.now() + timedelta(days=21))
        soon.set_token("a"); soon.save()
        far = MetaToken(account_id="B", platform="instagram", expires_at=timezone.now() + timedelta(days=48))
        far.set_token("b"); far.save()
        with patch("urllib.request.urlopen", side_effect=OSError("meta down")) as call, \
                patch.object(views, "_meta_probe_token", return_value=("instagram", "x", "1", "")):
            out = views._refresh_meta_tokens()
        self.assertEqual(call.call_count, 1)                    # only the one near expiry
        self.assertEqual((out["refreshed"], out["checked"], out["errors"]), (0, 2, 1))
        soon.refresh_from_db()
        self.assertEqual(soon.get_token(), "a")                 # old access untouched
        self.assertIn("meta down", soon.last_error)


class NavexConcurrentEditTests(TestCase):
    def test_order_changed_during_the_sync_is_left_alone(self):
        cust = Customer.objects.create(phone="20000001", name="T")
        page = SalesPage.objects.create(name="Sched page")
        mk = lambda bc: Order.objects.create(customer=cust, sales_page=page, total=Decimal("50"),
                                             status=Order.CONFIRMEE, bordereau_barcode=bc)
        kept, cancelled = mk("BC1"), mk("BC2")

        def fetch(_barcodes):
            Order.objects.filter(pk=cancelled.pk).update(status=Order.ANNULEE)   # staff cancels meanwhile
            return True, {"BC1": {"etat": "En cours"}, "BC2": {"etat": "En cours"}}, ""
        with patch.object(views, "_navex_fetch_many", side_effect=fetch):
            self.assertEqual(views._sync_navex_for_v2_orders(), (2, 1))
        kept.refresh_from_db(); cancelled.refresh_from_db()
        self.assertEqual((kept.status, cancelled.status), (Order.EN_COURS, Order.ANNULEE))
