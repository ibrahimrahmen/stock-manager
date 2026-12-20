"""Tests for the AI office: finance figures, task running, API and daily cron."""
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from . import ai_office
from .models import (
    AIEmployee, AITask, Expense, OrderItem, Product, ProductUnit,
    ProductVariant, ShippingOrder, StockMovement,
)

DAY = date(2026, 11, 20)
NO_ADS = (Decimal("0"), False, [])
ADS_50 = (Decimal("50"), True, [{"name": "Camp A", "spend": 50.0}])


def _at(d, hour=12):
    return timezone.make_aware(datetime(d.year, d.month, d.day, hour))


class FinanceFiguresTests(TestCase):
    def setUp(self):
        self.p = Product.objects.create(name="Pull", code="PUL", buy_price=Decimal("20"),
                                        sell_price=Decimal("60"))
        self.v = ProductVariant.objects.create(product=self.p, color_name="BLK", color_label="Noir")
        self.n = 0

    def unit(self, status=ProductUnit.PAID):
        self.n += 1
        return ProductUnit.objects.create(variant=self.v, barcode=f"PUL-{self.n}", size="M", status=status)

    def paid_shipment(self, d, n_paid, n_returned=0, status=ShippingOrder.PAID, collected="127"):
        so = ShippingOrder.objects.create(bordereau_barcode=f"B{self.n}-{d}-{status}", status=status,
                                          paid_at=_at(d), amount_collected=Decimal(collected))
        for _ in range(n_paid):
            OrderItem.objects.create(order=so, unit=self.unit(), status_at_payment=ProductUnit.PAID)
        for _ in range(n_returned):
            OrderItem.objects.create(order=so, unit=self.unit(ProductUnit.RETURNED),
                                     status_at_payment=ProductUnit.RETURNED)
        return so

    def test_profit_formula(self):
        self.paid_shipment(DAY, 2, n_returned=1)                       # 2 sold
        self.paid_shipment(DAY, 1, status=ShippingOrder.PARTIAL_PAID, collected="67")  # partial counts
        self.paid_shipment(DAY - timedelta(days=3), 5)                 # outside period
        mv = StockMovement.objects.create(unit=self.unit(ProductUnit.RETURNED),
                                          movement_type=StockMovement.RETURNED)
        StockMovement.objects.filter(pk=mv.pk).update(moved_at=_at(DAY))
        Expense.objects.create(amount=Decimal("10"), category="loyer_pro", date=DAY)
        Expense.objects.create(amount=Decimal("99"), category="loyer_pro", date=DAY + timedelta(days=1))

        with patch.object(ai_office, "_ad_spend", return_value=ADS_50):
            d = ai_office.compute_finance(DAY, DAY)

        s = d["sales"]
        self.assertEqual(s["units_sold"], 3)
        self.assertEqual(s["paid_shipments"], 2)
        self.assertEqual(s["partially_paid_shipments"], 1)
        self.assertEqual(s["sales_catalog_price"], 180.0)
        self.assertEqual(s["purchase_cost"], 60.0)
        self.assertEqual(s["gross_margin"], 120.0)
        self.assertEqual(s["cash_collected_by_navex"], 194.0)
        self.assertEqual(d["returns"]["count"], 1)
        self.assertEqual(d["expenses"]["total"], 10.0)
        self.assertEqual(d["ads"]["spend_per_unit_sold"], round(50 / 3, 3))
        # 120 margin - 1 return fee - 50 ads - 10 expenses
        self.assertEqual(d["net_profit"], 59.0)
        self.assertEqual(d["products_most_returned"][0]["code"], "PUL")
        # previous period = the day before: nothing happened
        self.assertEqual(d["previous_period"]["net_profit"], -50.0)  # only the (mocked) ad spend
        json.dumps(d)  # must be JSON-safe for the JSONField

    def test_ads_unavailable_is_reported_not_guessed(self):
        self.paid_shipment(DAY, 1)
        with patch.object(ai_office, "_ad_spend", return_value=NO_ADS):
            d = ai_office.compute_finance(DAY, DAY, with_previous=False)
        self.assertFalse(d["ads"]["available"])
        self.assertIsNone(d["ads"]["spend_per_unit_sold"])
        self.assertEqual(d["net_profit"], 40.0)


class RunTaskTests(TestCase):
    def setUp(self):
        AIEmployee.objects.update(is_active=True)   # migration 0116 deactivated Sami/Nour live
        self.emp = AIEmployee.objects.get(slug="finance")   # hired by the migration

    def test_seeded_employee(self):
        self.assertEqual(self.emp.role, AIEmployee.ROLE_FINANCE)
        self.assertIn("JAMAIS", self.emp.job_description)

    @patch.object(ai_office, "_ad_spend", return_value=NO_ADS)
    def test_success(self, _ads):
        t = ai_office.create_finance_task(self.emp, DAY, DAY, "Hier", instruction="pourquoi ?")
        with patch("inventory.views._claude_generate", return_value="  الربح مليح  ") as gen:
            ai_office.run_task(t)
        t.refresh_from_db()
        self.assertEqual(t.status, AITask.DONE)
        self.assertEqual(t.result_text, "الربح مليح")
        self.assertIn("net_profit", t.result_data)
        kwargs = gen.call_args.kwargs
        self.assertEqual(kwargs["system"], self.emp.job_description)
        self.assertIn("pourquoi ?", gen.call_args.args[0])

    @patch.object(ai_office, "_ad_spend", return_value=NO_ADS)
    def test_ai_failure_keeps_numbers(self, _ads):
        t = ai_office.create_finance_task(self.emp, DAY, DAY, "Hier")
        with patch("inventory.views._claude_generate", return_value=None):
            ai_office.run_task(t)
        t.refresh_from_db()
        self.assertEqual(t.status, AITask.DONE)
        self.assertIn("net_profit", t.result_data)
        self.assertIn("échoué", t.error)

    def test_crash_marks_failed(self):
        t = ai_office.create_finance_task(self.emp, DAY, DAY, "Hier")
        with patch.object(ai_office, "compute_finance", side_effect=RuntimeError("boom")):
            ai_office.run_task(t)
        t.refresh_from_db()
        self.assertEqual(t.status, AITask.FAILED)
        self.assertIn("boom", t.error)

    def test_periods(self):
        today = date(2026, 11, 27)
        self.assertEqual(ai_office.period_for("yesterday", today)[:2], (date(2026, 11, 26),) * 2)
        self.assertEqual(ai_office.period_for("month", today)[:2], (date(2026, 11, 1), today))
        self.assertEqual(ai_office.period_for("last_month", today)[:2], (date(2026, 10, 1), date(2026, 10, 31)))


@patch.object(ai_office, "_ad_spend", return_value=NO_ADS)
@patch("inventory.views._claude_generate", return_value="rapport")
class OfficeApiTests(TestCase):
    def setUp(self):
        AIEmployee.objects.update(is_active=True)   # migration 0116 deactivated Sami/Nour live
        self.owner = User.objects.create_superuser("owner", "o@example.com", "pw")
        self.staff = User.objects.create_user("staff", "s@example.com", "pw", is_staff=True)
        for u in (self.owner, self.staff):   # skip the forced first-login password change
            prof = getattr(u, "profile", None)
            if prof is not None and prof.must_change_password:
                prof.must_change_password = False
                prof.save()

    def test_owner_only(self, *_):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get("/ai-office/").status_code, 403)
        self.assertEqual(self.client.post("/ai-office/api/employees/finance/task/",
                                          "{}", content_type="application/json").status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get("/ai-office/api/state/").status_code, 302)

    def test_page_and_state(self, *_):
        self.client.force_login(self.owner)
        r = self.client.get("/ai-office/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "three.module.js")
        st = self.client.get("/ai-office/api/state/").json()
        self.assertEqual(st["employees"][0]["slug"], "finance")
        self.assertEqual(st["employees"][0]["state"], "idle")

    def test_give_task(self, *_):
        self.client.force_login(self.owner)
        r = self.client.post("/ai-office/api/employees/finance/task/",
                             json.dumps({"period": "last7", "instruction": "q"}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "done")
        self.assertEqual(r.json()["result_text"], "rapport")
        bad = self.client.post("/ai-office/api/employees/finance/task/",
                               json.dumps({"period": "forever"}), content_type="application/json")
        self.assertEqual(bad.status_code, 400)

    def test_busy_employee_refuses_second_task(self, *_):
        emp = AIEmployee.objects.get(slug="finance")
        AITask.objects.create(employee=emp, title="x", status=AITask.WORKING)
        self.client.force_login(self.owner)
        r = self.client.post("/ai-office/api/employees/finance/task/", "{}",
                             content_type="application/json")
        self.assertEqual(r.status_code, 409)

    def test_stale_working_task_expires(self, *_):
        emp = AIEmployee.objects.get(slug="finance")
        t = AITask.objects.create(employee=emp, title="x", status=AITask.WORKING)
        AITask.objects.filter(pk=t.pk).update(created_at=timezone.now() - timedelta(minutes=10))
        self.client.force_login(self.owner)
        self.client.get("/ai-office/api/state/")
        t.refresh_from_db()
        self.assertEqual(t.status, AITask.FAILED)

    def test_update_employee(self, *_):
        self.client.force_login(self.owner)
        r = self.client.post("/ai-office/api/employees/finance/update/",
                             json.dumps({"name": "Amine", "color": "#ff0000", "job_description": "jd"}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 200)
        e = AIEmployee.objects.get(slug="finance")
        self.assertEqual((e.name, e.color, e.job_description), ("Amine", "#ff0000", "jd"))
        r = self.client.post("/ai-office/api/employees/finance/update/", json.dumps({"name": " "}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_cron_one_employee_per_call_once_per_day(self, gen, _ads):
        with patch("inventory.views._meta_fetch_spend_by_campaign", return_value={}),                 patch("inventory.views._openai_generate", return_value="stock ok"):
            rs = [self.client.get("/cron/ai-office-daily/").json() for _ in range(4)]
        self.assertEqual({r.get("employee") for r in rs[:3]}, {"finance", "marketing", "stock"})
        self.assertEqual(rs[3]["status"], "skipped")
        self.assertEqual(gen.call_count, 1)          # Claude only for finance (Nour + Salma = luna)
        mk = AITask.objects.get(triggered_by="cron", employee__slug="marketing")
        self.assertEqual((mk.period_to - mk.period_from).days, 6)   # last 7 days


class ClaudeTemperatureTests(TestCase):
    """The newest Claude models reject `temperature`; None must omit it."""

    def _sent_body(self, **kw):
        sent = {}

        class _Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"content":[{"type":"text","text":"ok"}]}'

        def fake_urlopen(req, timeout=None):
            sent["body"] = json.loads(req.data.decode("utf-8"))
            sent["timeout"] = timeout
            return _Resp()

        from . import views
        with patch.object(views, "_cfg", side_effect=lambda k, d="": "test-key" if k == "ANTHROPIC_API_KEY" else d), \
                patch("urllib.request.urlopen", fake_urlopen):
            self.assertEqual(views._claude_generate("hi", **kw), "ok")
        return sent

    def test_none_omits_temperature(self):
        sent = self._sent_body(temperature=None, timeout=60)
        self.assertNotIn("temperature", sent["body"])
        self.assertEqual(sent["timeout"], 60)

    def test_existing_callers_unchanged(self):
        sent = self._sent_body()
        self.assertEqual(sent["body"]["temperature"], 0.0)
        self.assertEqual(sent["timeout"], 15)



from .models import AIConversation, Ad, AdOfferLink, Customer, MessengerConversation, Offer, OfferProduct, Order, OrderLine, OrderOffer, SalesPage


class MarketingFiguresTests(TestCase):
    """Per-campaign real profit + verdict rules."""

    def setUp(self):
        self.p = Product.objects.create(name="Doudoune", code="DOU", buy_price=Decimal("40"),
                                        sell_price=Decimal("100"))
        self.v = ProductVariant.objects.create(product=self.p, color_name="BLK", color_label="Noir")
        self.cust = Customer.objects.create(phone="20000000", name="Test")
        self.page = SalesPage.objects.create(name="Arrow")
        self.offer = Offer.objects.create(name="Doudoune offre")
        OfferProduct.objects.create(offer=self.offer, product=self.p)
        self.good = Ad.objects.create(campaign_name="Good camp", campaign_id="C1", effective_status="ACTIVE")
        self.bad = Ad.objects.create(campaign_name="Bad camp", campaign_id="C2", effective_status="ACTIVE")
        AdOfferLink.objects.create(ad=self.good, offer=self.offer, sales_page=self.page)

    def order(self, status, campaign=None, total="107"):
        o = Order.objects.create(customer=self.cust, sales_page=self.page, status=status,
                                 total=Decimal(total), delivery_fee=Decimal("7"))
        Order.objects.filter(pk=o.pk).update(created_at=_at(DAY))
        oo = OrderOffer.objects.create(order=o, offer=self.offer, offer_name="Doudoune offre",
                                       bundle_price=Decimal("100"))
        OrderLine.objects.create(order=o, product=self.p, variant=self.v, size="M",
                                 quantity=1, unit_price=Decimal("100"), order_offer=oo)
        if campaign:
            MessengerConversation.objects.create(source_campaign_name=campaign, pending_order=o)
        return o

    def compute(self, spend):
        m = {"C1": {"name": "Good camp", "spend": spend.get("C1", 0)},
             "C2": {"name": "Bad camp", "spend": spend.get("C2", 0)}}
        with patch("inventory.views._meta_fetch_spend_by_campaign", return_value=m):
            return ai_office.compute_marketing(DAY, DAY, with_previous=False)

    def test_attribution_profit_and_verdicts(self):
        for _ in range(5):
            self.order("livree", "Good camp")       # direct (conversation) attribution
        self.order("en_cours")                       # via the offer link -> Good camp
        self.order("annulee", "Good camp")
        for _ in range(4):
            self.order("returned", "Bad camp")
        self.order("livree", "Bad camp")
        self.order("livree")                         # no link: but offer link -> Good
        d = self.compute({"C1": 100, "C2": 80})
        rows = {r["name"]: r for r in d["campaigns"]}
        g, b = rows["Good camp"], rows["Bad camp"]
        self.assertEqual((g["leads"], g["confirmed"], g["not_shipped"]), (8, 7, 1))
        # 7 shipped x (100 net - 40 cost) = 420 - 100 spend
        self.assertEqual(g["est_profit"], 320.0)
        self.assertEqual(g["verdict"], "scale")
        # 1 kept x 60 - 80 spend - 4 returns
        self.assertEqual(b["est_profit"], -24.0)
        self.assertEqual(b["return_rate_pct"], 80.0)
        self.assertEqual(b["verdict"], "stop")
        self.assertEqual(d["totals"]["stop"], 1)
        # low stock: the ad's product has 0 units in stock
        self.assertEqual(g["low_stock_products"][0]["product"], "Doudoune")
        json.dumps(d)

    def test_too_early_is_watch(self):
        self.order("en_cours", "Bad camp")
        d = self.compute({"C2": 10})
        b = {r["name"]: r for r in d["campaigns"]}["Bad camp"]
        self.assertEqual(b["verdict"], "watch")


class UntrackedCampaignTests(MarketingFiguresTests):
    def test_unlinked_campaign_with_no_orders_is_never_stop(self):
        d = self.compute({"C2": 400})           # Bad camp: no link, no order
        b = {r["name"]: r for r in d["campaigns"]}["Bad camp"]
        self.assertEqual(b["verdict"], "untracked")
        self.assertEqual(d["totals"]["untracked_spend"], 400.0)

    def test_linked_campaign_with_no_orders_can_be_stop(self):
        d = self.compute({"C1": 400})           # Good camp is linked to an offer
        g = {r["name"]: r for r in d["campaigns"]}["Good camp"]
        self.assertEqual(g["verdict"], "stop")


class ChatTests(TestCase):
    def setUp(self):
        AIEmployee.objects.update(is_active=True)   # migration 0116 deactivated Sami/Nour live
        self.owner = User.objects.create_superuser("owner2", "o2@example.com", "pw")
        prof = getattr(self.owner, "profile", None)
        if prof is not None and prof.must_change_password:
            prof.must_change_password = False
            prof.save()
        self.emp = AIEmployee.objects.get(slug="finance")
        AITask.objects.create(employee=self.emp, title="Bénéfice / pertes — Hier",
                              status=AITask.DONE, period_from=DAY, period_to=DAY,
                              result_data={"net_profit": 691.1}, result_text="ربحت 691")
        self.client.force_login(self.owner)

    def post(self, body):
        return self.client.post("/ai-office/api/employees/finance/chat/", json.dumps(body),
                                content_type="application/json")

    def test_conversation_remembers_and_uses_last_report(self):
        calls = []

        def fake(system, messages, model, **kw):
            calls.append((system, [dict(m) for m in messages]))
            return f"جواب {len(messages)}"

        with patch.object(ai_office, "_claude_chat", side_effect=fake):
            r1 = self.post({"message": "علاش؟"}).json()
            r2 = self.post({"message": "وشنوة نعمل؟"}).json()
        self.assertEqual(r1["reply"], "جواب 1")
        self.assertEqual(r2["reply"], "جواب 3")          # saw user, assistant, user
        self.assertEqual([m["role"] for m in r2["messages"]],
                         ["user", "assistant", "user", "assistant"])
        system = calls[0][0]
        self.assertIn("691.1", system)                    # last report figures
        self.assertIn("VOIX HAUTE", system)
        self.assertEqual(self.client.get("/ai-office/api/employees/finance/chat/").json()["messages"][-1]["text"], "جواب 3")

    def test_new_conversation_starts_empty(self):
        with patch.object(ai_office, "_claude_chat", return_value="ok"):
            self.post({"message": "salam"})
        self.assertEqual(self.post({"new": True}).json()["messages"], [])
        self.assertEqual(self.client.get("/ai-office/api/employees/finance/chat/").json()["messages"], [])

    def test_ai_failure_keeps_owner_message(self):
        with patch.object(ai_office, "_claude_chat", return_value=None):
            r = self.post({"message": "salam"})
        self.assertEqual(r.status_code, 502)
        self.assertEqual(r.json()["messages"][-1]["text"], "salam")

    def test_empty_message_and_owner_only(self):
        self.assertEqual(self.post({"message": "  "}).status_code, 400)
        self.client.logout()
        self.assertEqual(self.post({"message": "x"}).status_code, 302)


class PagesDailyTests(TestCase):
    """Sami's per-page, per-day view = the Statistiques > Pages numbers."""

    def setUp(self):
        self.p = Product.objects.create(name="Pull", code="PLL", buy_price=Decimal("40"),
                                        sell_price=Decimal("100"))
        self.v = ProductVariant.objects.create(product=self.p, color_name="RED", color_label="Rouge")
        self.cust = Customer.objects.create(phone="21000000", name="T")
        self.page, _ = SalesPage.objects.get_or_create(name="Arrow.tn")
        self.n = 0

    def order(self, day, status):
        self.n += 1
        o = Order.objects.create(customer=self.cust, sales_page=self.page, status=status,
                                 total=Decimal("107"), delivery_fee=Decimal("7"))
        Order.objects.filter(pk=o.pk).update(created_at=_at(day, 10))   # 10h = that business day
        OrderLine.objects.create(order=o, product=self.p, variant=self.v, size="M",
                                 quantity=1, unit_price=Decimal("100"))
        ShippingOrder.objects.create(bordereau_barcode=f"BX{self.n}", order=o,
                                     status=ShippingOrder.CLOSED)   # it went out (sortie)
        return o

    def test_closed_and_open_days(self):
        closed_day, open_day = DAY - timedelta(days=5), DAY
        self.order(closed_day, "payee"); self.order(closed_day, "payee")
        self.order(closed_day, "returned")
        self.order(open_day, "payee"); self.order(open_day, "en_cours")
        spend = {closed_day: ({"Arrow.tn": Decimal("30")}, {"Arrow.tn": 1}),
                 open_day: ({"Arrow.tn": Decimal("20")}, {"Arrow.tn": 1})}
        with patch.object(ai_office, "_prefetch_page_spend",
                          side_effect=lambda days: {d: spend.get(d, ({}, {})) for d in days}):
            d = ai_office.compute_pages_daily(closed_day, open_day)
        days = {x["day"]: x for x in d["days"]}
        c, o = days[closed_day.isoformat()], days[open_day.isoformat()]
        self.assertEqual(c["status"], "closed_exact")
        self.assertEqual(o["status"], "open_provisional")
        # closed: 2 paid x (100 - 40) - 30 pub = 90 ; cost/order on paid orders
        self.assertEqual(c["profit_day"], 90.0)
        self.assertEqual(c["cost_per_order_basis"], "payée+livrée")
        self.assertEqual(c["cost_per_order"], 15.0)
        self.assertEqual(c["pages"][0]["page"], "Arrow.tn")
        # open: 1 paid x 60 - 20 = 40, cost/order still on sortie (2 out)
        self.assertEqual(o["profit_day"], 40.0)
        self.assertEqual(o["cost_per_order_basis"], "sortie")
        self.assertEqual(o["cost_per_order"], 10.0)
        self.assertEqual((d["closed_days"], d["open_days"]), (1, 1))
        self.assertEqual(d["profit_closed_days_exact"], 90.0)
        json.dumps(d)

    def test_same_numbers_as_stats_page(self):
        self.order(DAY, "payee"); self.order(DAY, "returned")
        from . import views
        with patch.object(views, "_meta_spend_by_page", return_value=({"Arrow.tn": Decimal("25")}, {"Arrow.tn": 1})), \
                patch.object(views, "_cfg", side_effect=lambda k, d="": "tok" if k == "META_ACCESS_TOKEN" else d):
            page_ctx = views._stats_pages_data(DAY, DAY)
            d = ai_office.compute_pages_daily(DAY, DAY)
        self.assertEqual(d["days"][0]["benefit_pages"], float(page_ctx["totals"]["benefit"]))
        self.assertEqual(d["days"][0]["benefit_pages"], 35.0)   # 60 - 25



class StockAgentTests(TestCase):
    """Salma: stock forecast per product x colour x size, brain = luna."""

    def setUp(self):
        self.today = date(2026, 12, 3)
        self.p = Product.objects.create(name="Ensemble Velour", code="VEL", buy_price=Decimal("40"),
                                        sell_price=Decimal("89"))
        self.black = ProductVariant.objects.create(product=self.p, color_name="BLK", color_label="Noir")
        self.grey = ProductVariant.objects.create(product=self.p, color_name="GRY", color_label="Gris")
        self.cust = Customer.objects.create(phone="22000000", name="S")
        self.n = 0

    def units(self, variant, size, n, status=ProductUnit.IN_STOCK):
        for _ in range(n):
            self.n += 1
            ProductUnit.objects.create(variant=variant, barcode=f"U{self.n}", size=size, status=status)

    def order(self, variant, size, status, days_ago, qty=1):
        o = Order.objects.create(customer=self.cust, status=status, total=Decimal("96"))
        Order.objects.filter(pk=o.pk).update(created_at=_at(self.today - timedelta(days=days_ago)))
        OrderLine.objects.create(order=o, product=self.p, variant=variant, size=size,
                                 quantity=qty, unit_price=Decimal("89"))

    def test_forecast_colour_size(self):
        # paid rate from finished orders: 6 paid, 4 returned -> 60 %
        for i in range(6):
            self.order(self.grey, "M", "payee", 20 + i)
        for i in range(4):
            self.order(self.grey, "M", "returned", 20 + i)
        # black L: 14 ordered in the last 14 days, 5 still waiting to ship; 6 on the shelf
        for i in range(9):
            self.order(self.black, "L", "en_cours", 1 + i)
        for i in range(5):
            self.order(self.black, "L", "confirmee", 1 + (i % 3))
        self.units(self.black, "L", 6)
        self.units(self.black, "L", 2, ProductUnit.EARLY_RETURN)
        # grey M: plenty of stock, slow
        self.units(self.grey, "M", 80)
        self.order(self.grey, "M", "en_cours", 2)

        d = ai_office.compute_stock(today=self.today)
        rows = {(r["colour"], r["size"]): r for r in d["items"]}  # sizes as letters
        bl = rows[("Noir", "L")]
        self.assertEqual(bl["paid_rate_pct"], 60)
        self.assertEqual(bl["paid_rate_basis"], "produit")
        self.assertEqual(bl["on_shelf"], 6)
        self.assertEqual(bl["coming_back"], 2)
        self.assertEqual(bl["waiting_orders_units"], 5)
        self.assertEqual(bl["available"], 3.0)                 # 6 - 5 x 60 %
        # last 7 days: 12 ordered -> 12/7/day x 60 % ~ 1.03/day -> ~2.9 days left
        self.assertAlmostEqual(bl["real_sales_per_day"], 1.03, places=2)
        self.assertEqual(bl["status"], "rouge")
        self.assertEqual(bl["size"], "L")
        self.assertTrue(bl["important"])
        self.assertGreater(bl["reorder_units"], 20)
        self.assertEqual(rows[("Gris", "M")]["status"], "vert")
        self.assertEqual(d["items"][0]["colour"], "Noir")       # worst first
        # totals for the whole product (all colours/sizes) and per colour
        prod = d["products"][0]
        self.assertEqual(prod["product"], "Ensemble Velour")
        self.assertEqual(prod["ordered_14d"], 15)              # 14 black L + 1 grey M
        self.assertEqual(prod["on_shelf"], 86)                 # 6 black L + 80 grey M
        self.assertEqual(prod["colours"][0]["colour"], "Noir") # faster seller first
        json.dumps(d)

    def test_salma_uses_luna(self):
        emp = AIEmployee.objects.get(slug="stock")
        self.assertEqual(emp.role, AIEmployee.ROLE_STOCK)
        t = ai_office.create_task(emp, self.today, self.today, "Aujourd'hui")
        def fake(prompt, **kw):
            kw["usedbox"].append(kw["model"])
            return "  الفيلور الأسود L باش يوفى  "
        with patch("inventory.views._openai_generate", side_effect=fake) as og, \
                patch("inventory.views._claude_generate") as cg:
            ai_office.run_task(t)
        t.refresh_from_db()
        self.assertEqual(t.status, AITask.DONE)
        self.assertEqual(t.result_text, "الفيلور الأسود L باش يوفى")
        self.assertTrue(og.call_args.kwargs["model"].startswith("gpt"))
        self.assertGreaterEqual(og.call_args.kwargs["max_tokens"], 4000)   # reasoning model
        self.assertEqual(t.result_data["answered_by"], og.call_args.kwargs["model"])
        cg.assert_not_called()

    def test_salma_chat_uses_luna(self):
        emp = AIEmployee.objects.get(slug="stock")
        conv = AIConversation.objects.create(employee=emp)
        with patch("inventory.views._openai_generate", return_value="We have 3 left.") as og:
            reply, err = ai_office.chat(emp, conv, "قداش بقى؟")
        self.assertEqual(reply, "We have 3 left.")
        self.assertIn("TOTAUX par produit", og.call_args.kwargs["system"])   # fresh stock + totals
        self.assertIn("قداش بقى؟", og.call_args.args[0])


class VoiceTests(TestCase):
    """Natural voice via OpenAI text-to-speech (same key as luna)."""

    def setUp(self):
        self.owner = User.objects.create_superuser("owner3", "o3@example.com", "pw")
        prof = getattr(self.owner, "profile", None)
        if prof is not None and prof.must_change_password:
            prof.must_change_password = False
            prof.save()
        self.client.force_login(self.owner)
        self.emp = AIEmployee.objects.get(slug="stock")

    def _fake_urlopen(self, calls, fail_first=False):
        class _Resp:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def read(s): return b"ID3fake-mp3"
        def fake(req, timeout=None):
            calls.append(json.loads(req.data.decode("utf-8")))
            if fail_first and len(calls) == 1:
                raise OSError("model not found")
            return _Resp()
        return fake

    def test_tts_endpoint_returns_audio_in_salma_voice(self):
        calls = []
        from . import views
        with patch.object(views, "_cfg", side_effect=lambda k, d="": "sk-test" if k == "OPENAI_API_KEY" else d), \
                patch("urllib.request.urlopen", self._fake_urlopen(calls)):
            r = self.client.post("/ai-office/api/employees/stock/tts/",
                                 json.dumps({"text": "الفيلور الأسود L باش يوفى"}),
                                 content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "audio/mpeg")
        self.assertEqual(r.content, b"ID3fake-mp3")
        self.assertEqual(calls[0]["voice"], "coral")            # Salma = female voice
        self.assertIn("tunisien", calls[0]["instructions"])       # Arabic text -> darija

    def test_tts_falls_back_to_second_model(self):
        calls = []
        from . import views
        with patch.object(views, "_cfg", side_effect=lambda k, d="": "sk-test" if k == "OPENAI_API_KEY" else d), \
                patch("urllib.request.urlopen", self._fake_urlopen(calls, fail_first=True)):
            audio = ai_office.synthesize(self.emp, "hello")
        self.assertEqual(audio, b"ID3fake-mp3")
        self.assertEqual([c["model"] for c in calls], ["gpt-4o-mini-tts", "tts-1"])
        self.assertNotIn("instructions", calls[1])

    def test_tts_without_key_is_502(self):
        from . import views
        with patch.object(views, "_cfg", side_effect=lambda k, d="": d):
            r = self.client.post("/ai-office/api/employees/stock/tts/", json.dumps({"text": "x"}),
                                 content_type="application/json")
        self.assertEqual(r.status_code, 502)

    def test_salma_chat_prompt_is_darija(self):
        system = ai_office._chat_system(self.emp)
        self.assertIn("darija tunisienne parlée", system)
        self.assertNotIn("anglais simple", system)


class LiveCallTests(TestCase):
    """GPT-Live over WebRTC: the server swaps SDP and runs the stock tool."""

    def setUp(self):
        self.owner = User.objects.create_superuser("owner4", "o4@example.com", "pw")
        prof = getattr(self.owner, "profile", None)
        if prof is not None and prof.must_change_password:
            prof.must_change_password = False
            prof.save()
        self.client.force_login(self.owner)

    def test_session_created_with_tool_and_standby(self):
        sent = {}

        class _Resp:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def read(s): return json.dumps({"session": {"id": "sess_1"},
                                            "transport": {"type": "webrtc", "sdp": "v=0 answer"}}).encode()

        def fake(req, timeout=None):
            sent["url"] = req.full_url
            sent["auth"] = req.get_header("Authorization")
            sent["body"] = json.loads(req.data.decode("utf-8"))
            return _Resp()

        from . import views
        with patch.object(views, "_cfg", side_effect=lambda k, d="": "sk-test" if k == "OPENAI_API_KEY" else d), \
                patch("urllib.request.urlopen", fake):
            r = self.client.post("/ai-office/api/employees/stock/live/",
                                 json.dumps({"sdp": "v=0 offer"}), content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["sdp"], "v=0 answer" + chr(13) + chr(10))   # final CRLF kept
        self.assertEqual(r.json()["session_id"], "sess_1")
        self.assertTrue(r.json()["dialect_examples"])
        self.assertIn("شنوة", sent["body"]["session"]["instructions"])        # Tunisian words
        self.assertIn("الحين", sent["body"]["session"]["instructions"])       # khaliji banned
        first = sent["body"]["session"]["input"][0]
        self.assertEqual(first["role"], "user")
        self.assertEqual(first["content"][0]["type"], "input_text")
        self.assertEqual(sent["body"]["session"]["input"][1]["content"][0]["type"], "output_text")
        self.assertEqual(sent["url"], "https://api.openai.com/v1/live/sessions")
        self.assertEqual(sent["auth"], "Bearer sk-test")          # key only server-side
        s = sent["body"]["session"]
        self.assertEqual(s["model"], "gpt-live-1.1")
        self.assertEqual(s["idle_timeout_s"], 30)
        self.assertEqual(s["wake_policy"]["type"], "speech")
        self.assertEqual(s["delegation"]["type"], "responses")
        self.assertEqual(s["delegation"]["responses"]["tools"][0]["name"], "get_stock")
        self.assertEqual(sent["body"]["transport"], {"type": "webrtc", "sdp": "v=0 offer"})

    def test_bad_sdp_and_openai_error(self):
        r = self.client.post("/ai-office/api/employees/stock/live/", json.dumps({"sdp": "x"}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)
        from . import views
        with patch.object(views, "_cfg", side_effect=lambda k, d="": d):
            r = self.client.post("/ai-office/api/employees/stock/live/", json.dumps({"sdp": "v=0"}),
                                 content_type="application/json")
        self.assertEqual(r.status_code, 502)
        self.assertIn("OPENAI_API_KEY", r.json()["error"])

    def test_stock_tool_filters_by_product(self):
        fake = {"today": "2026-12-03", "overall_paid_rate_pct": 32, "rules": {"restock_days": 14},
                "products": [{"product": "Gillet capuche nk", "real_sales_per_day": 10},
                             {"product": "Veste Ferrari", "real_sales_per_day": 5}],
                "items": [{"product": "Veste Ferrari", "colour": "BLACK", "size": "M", "status": "rupture",
                           "available": 0, "real_sales_per_day": 1.7, "days_left": 0, "reorder_units": 51}]}
        with patch.object(ai_office, "compute_stock", return_value=fake):
            r = self.client.post("/ai-office/api/employees/stock/live-tool/",
                                 json.dumps({"name": "get_stock", "arguments": '{"product": "gillet"}'}),
                                 content_type="application/json")
        out = r.json()["output"]
        self.assertEqual([p["product"] for p in out["products"]], ["Gillet capuche nk"])
        self.assertEqual(out["alerts"], [])
        self.client.logout()
        self.assertEqual(self.client.post("/ai-office/api/employees/stock/live-tool/", "{}",
                                          content_type="application/json").status_code, 302)


class LiveDialectFallbackTests(TestCase):
    def test_retries_without_examples_if_refused(self):
        bodies = []

        class _Resp:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def read(s): return json.dumps({"session": {"id": "s2"}, "transport": {"sdp": "v=0 a"}}).encode()

        def fake(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            bodies.append(body)
            if "input" in body["session"]:
                raise ValueError("400 unknown field input")
            return _Resp()

        from . import views
        emp = AIEmployee.objects.get(slug="stock")
        notes = []
        with patch.object(views, "_cfg", side_effect=lambda k, d="": "sk" if k == "OPENAI_API_KEY" else d),                 patch("urllib.request.urlopen", fake):
            answer, sid = ai_office.create_live_session(emp, "v=0 offer", errbox=notes)
        self.assertEqual(sid, "s2")
        self.assertEqual(len(bodies), 2)
        self.assertNotIn("input", bodies[1]["session"])
        self.assertTrue(notes)


class AdsAgentTests(MarketingFiguresTests):
    """Nour (ads) judges on orders that will REALLY be paid, runs on luna, has a call tool."""

    def test_pending_orders_count_only_at_paid_rate(self):
        # Shop history: 1 paid out of 4 finished -> 25% (Bad camp's own orders).
        for _ in range(3):
            self.order("returned", "Bad camp")
        self.order("livree", "Bad camp")
        for _ in range(3):
            self.order("en_cours", "Good camp")     # too young: uses the shop rate
        d = self.compute({"C1": 100, "C2": 10})
        g = {r["name"]: r for r in d["campaigns"]}["Good camp"]
        self.assertEqual(g["paid_rate_source"], "boutique")
        self.assertEqual(g["paid_rate_pct"], 25.0)
        self.assertEqual(g["expected_paid_orders"], 0.8)        # 3 x 25 %, rounded
        # optimistic old figure: 3 x 60 - 100 = +80 ; real: 0.75 paid x 60 - 100 - 2.25 returns
        self.assertEqual(g["est_profit"], 80.0)
        self.assertAlmostEqual(g["expected_profit"], -57.25, places=2)
        self.assertEqual(g["verdict"], "stop")
        self.assertEqual(d["totals"]["shop_paid_rate_pct"], 25.0)

    def test_nour_is_luna_and_has_ads_tool(self):
        self.assertIn(AIEmployee.ROLE_MARKETING, ai_office.LUNA_ROLES)
        emp = AIEmployee.objects.get(slug="marketing")
        self.assertTrue(emp.is_active)                            # re-hired by 0123
        self.assertEqual(ai_office.ROLE_LIVE_TOOLS[emp.role][0]["name"], "get_ads")
        self.assertIn("get_ads", ai_office._live_instructions(emp))
        self.assertIn(emp.name, ai_office._example_turns(emp)[0]["content"])
        m = {"C1": {"name": "Arrow | Doudoune offre vid", "spend": 50}}
        with patch("inventory.views._meta_fetch_spend_by_campaign", return_value=m):
            out = ai_office.live_tool("get_ads", '{"period": "last7", "offer": "doudoune"}')
        self.assertEqual(out["period_label"], "7 derniers jours")
        self.assertEqual([o["offer"] for o in out["offers"]], ["Doudoune offre"])
        json.dumps(out)


class AdsByOfferTests(MarketingFiguresTests):
    """Owner's method: add up all the ads of one offer, divide by that offer's sales."""

    def test_match_campaign_to_offer_by_name(self):
        offers = ["Veste Ferrari Double Face", "veste nk double face", "Bombers Double Face TNF",
                  "Doudoune The North Face Classic Noir", "POLO TRICOTAGE LAINE",
                  "Gillet capuche nk", "Ensemble Velour"]
        m = ai_office.match_campaign_offer
        self.assertEqual(m("Converty | Veste Ferrari Double Face vid Rouge", offers), "Veste Ferrari Double Face")
        self.assertEqual(m("Traffic | Veste Ferrari Double Face noir", offers), "Veste Ferrari Double Face")
        self.assertEqual(m("Veste Ferrari Double Face Prospect Multi ads", offers), "Veste Ferrari Double Face")
        self.assertEqual(m("Handsome collection | PoloTricotage laine", offers), "POLO TRICOTAGE LAINE")
        self.assertEqual(m("Next Gen | Gillet capuche nk Sherpa", offers), "Gillet capuche nk")
        self.assertEqual(m("Handsome Collection | ENSEMBLE VELOUR", offers), "Ensemble Velour")
        self.assertEqual(m("Barats | tnf", offers), "Bombers Double Face TNF")
        self.assertIsNone(m("Arrow Sportwear |  tenue Adds", offers))
        self.assertIsNone(m("Arrow.tn | ensemble ads", offers))

    def test_three_ads_one_offer_cost_per_order(self):
        for _ in range(4):
            self.order("payee")
        self.order("returned")
        for _ in range(5):
            self.order("en_cours")
        m = {"A": {"name": "Converty | Doudoune offre rouge", "spend": 100},
             "B": {"name": "Traffic | Doudoune offre noir", "spend": 60},
             "C": {"name": "Doudoune offre Prospect Multi ads", "spend": 40},
             "D": {"name": "Arrow | tenue Adds", "spend": 25}}
        with patch("inventory.views._meta_fetch_spend_by_campaign", return_value=m):
            d = ai_office.compute_ads(DAY, DAY, with_previous=False)
        o = d["offers"][0]
        self.assertEqual(o["offer"], "Doudoune offre")
        self.assertEqual(len(o["campaigns"]), 3)
        self.assertEqual(o["spend"], 200.0)
        self.assertEqual(o["orders"], 10)
        self.assertEqual(o["cost_per_order"], 20.0)
        # paid rate 4/5 = 80% -> 4 paid + 5 en route x 0.8 = 8 really paid
        self.assertEqual(o["paid_rate_pct"], 80.0)
        self.assertEqual(o["expected_paid_orders"], 8.0)
        self.assertEqual(o["cost_per_paid_order"], 25.0)
        self.assertEqual(d["unmatched_campaigns"], [{"campaign": "Arrow | tenue Adds", "spend": 25.0}])
        self.assertEqual(d["totals"]["ad_spend"], 225.0)
        json.dumps(d)


class SalmaWhatsAppTests(TestCase):
    """Salma answers the owner on WhatsApp and writes first only when urgent."""

    def setUp(self):
        AIEmployee.objects.update(is_active=True)
        from .models import set_setting
        set_setting("SALMA_WHATSAPP_NUMBERS", "97159750, +216 22 333 444")

    def _item(self, product, colour, size, status, days=None, reorder=10, important=True):
        return {"product": product, "colour": colour, "size": size, "status": status,
                "important": important, "days_left": days, "reorder_units": reorder}

    def test_numbers_normalised(self):
        self.assertEqual(ai_office.salma_numbers(), {"21697159750", "21622333444"})

    def test_owner_message_goes_to_salma_not_inbox(self):
        from .models import MessengerConversation
        payload = {"entry": [{"changes": [{"value": {
            "messaging_product": "whatsapp", "metadata": {"phone_number_id": "1"},
            "messages": [{"id": "wamid.T1", "from": "21697159750", "type": "text",
                          "text": {"body": "stock ferrari?"}}]}}]}]}
        with patch("inventory.ai_office.whatsapp_reply") as rep, \
                patch("threading.Thread") as th:
            th.side_effect = lambda target, args, daemon: type("T", (), {"start": lambda s: target(*args)})()
            r = self.client.post("/webhooks/whatsapp/", json.dumps(payload),
                                 content_type="application/json")
        self.assertEqual(r.status_code, 200)
        rep.assert_called_once_with("21697159750", "stock ferrari?")
        self.assertFalse(MessengerConversation.objects.filter(platform="whatsapp").exists())

    def test_reply_sent_and_kept_apart_from_bureau(self):
        with patch("inventory.views._openai_generate", return_value="Ferrari noir: M rupture"), \
                patch("inventory.ai_office.compute_stock", side_effect=Exception("x")), \
                patch("inventory.views._whatsapp_send_text", return_value=True) as send:
            self.assertTrue(ai_office.whatsapp_reply("21697159750", "chnowa a7wel el ventes lyoum?"))
        send.assert_called_once_with("21697159750", "Ferrari noir: M rupture")
        conv = AIConversation.objects.get(wa_id="21697159750")
        self.assertEqual([m["role"] for m in conv.messages], ["user", "assistant"])

    def test_urgent_alert_only_new_items_and_template(self):
        from django.core.cache import cache
        cache.clear()
        items = [self._item("Veste Ferrari", "noir", "M", "rupture", reorder=30),
                 self._item("Veste Ferrari", "noir", "XL", "rouge", days=2.4, reorder=20),
                 self._item("Gillet", "gris", "L", "rouge", days=5),
                 self._item("Polo", "blanc", "S", "orange", days=18),           # not urgent
                 self._item("Pull", "vert", "M", "rupture", important=False)]   # small seller
        sent = []
        with patch("inventory.views._whatsapp_send_template",
                   side_effect=lambda to, name, lang, params: sent.append((to, name, params)) or True):
            out = ai_office.urgent_stock_alert(now_items=items)
            again = ai_office.urgent_stock_alert(now_items=items)
        self.assertEqual((out["urgent"], out["new"]), (3, 3))
        self.assertEqual(len(sent), 2)                          # both numbers
        to, name, params = sent[0]
        self.assertEqual(name, "alerte_stock")
        self.assertEqual(len(params), 4)
        self.assertEqual(params[1], "Veste Ferrari - noir : M rupture · XL 2 j · refaire ~50")
        self.assertEqual(params[3], "-")
        self.assertTrue(all("\n" not in p for p in params))     # Meta refuses newlines
        self.assertEqual(again["new"], 0)                       # no repeat within 3 days
        self.assertEqual(len(sent), 2)

    def test_template_payload(self):
        p = ai_office.alert_template_payload()
        self.assertEqual((p["category"], p["language"]), ("UTILITY", "fr"))
        self.assertEqual(len(p["components"][0]["example"]["body_text"][0]), 4)


class SalmaWhatsAppPhotoTests(TestCase):
    """'stock' -> 5 photo cards, then 'plus' for the next ones; a product name filters."""

    def setUp(self):
        AIEmployee.objects.update(is_active=True)
        from django.core.cache import cache
        cache.clear()
        self.items = []
        for i in range(7):
            self.items.append({"product": f"Veste {i}", "colour": "BLACK", "size": "M",
                               "status": "rupture", "important": True, "days_left": 0,
                               "reorder_units": 10 + i, "variant_id": None})
        self.items.append({"product": "Veste Ferrari", "colour": "RED", "size": "XL",
                           "status": "orange", "important": True, "days_left": 18,
                           "reorder_units": 5, "variant_id": None})

    def test_cards_layout_and_filter(self):
        cards = ai_office.wa_stock_groups(self.items)
        self.assertEqual(len(cards), 7)                       # orange not urgent
        self.assertEqual(cards[0]["caption"], "⛔ *Veste 0 – Black*\n   M : rupture → refaire 10")
        ferrari = ai_office.wa_stock_groups(self.items, query="ferrari ?")
        self.assertEqual([c["product"] for c in ferrari], ["Veste Ferrari"])
        self.assertIn("XL : 18 jours", ferrari[0]["caption"])

    def test_batches_of_five_then_plus(self):
        sent = []
        with patch("inventory.ai_office.compute_stock", return_value={"items": self.items}), \
                patch("inventory.ai_office._wa_send", side_effect=lambda p: sent.append(p) or True):
            ai_office.whatsapp_reply("21697159750", "Stock")
            first = list(sent)
            sent.clear()
            ai_office.whatsapp_reply("21697159750", "plus")
        # title + 5 cards (text: no photo) + footer
        self.assertEqual(len(first), 7)
        self.assertIn("7 produits en alerte", first[0]["text"]["body"])
        self.assertIn("Encore 2 produits", first[-1]["text"]["body"])
        self.assertEqual(len(sent), 3)                       # 2 cards + "C'est tout"
        self.assertIn("C'est tout", sent[-1]["text"]["body"])


class SalmaScheduleTests(TestCase):
    def test_once_per_slot_and_only_at_alert_hours(self):
        from django.core.cache import cache
        cache.clear()
        tz = timezone.get_current_timezone()

        def at(h, m=5):
            return datetime(2026, 12, 20, h, m, tzinfo=tz)
        with patch("inventory.ai_office.urgent_stock_alert", return_value={"new": 0}) as run:
            self.assertIsNone(ai_office.salma_scheduled_check(at(8)))
            self.assertIsNotNone(ai_office.salma_scheduled_check(at(9)))
            self.assertIsNone(ai_office.salma_scheduled_check(at(9, 10)))   # same slot
            self.assertIsNotNone(ai_office.salma_scheduled_check(at(13)))
            self.assertIsNone(ai_office.salma_scheduled_check(at(20)))
        self.assertEqual(run.call_count, 2)


class SalmaOneNumberTests(SalmaWhatsAppTests):
    def test_current_list_to_one_number_only(self):
        from django.core.cache import cache
        cache.clear()
        items = [self._item("Veste Ferrari", "noir", "M", "rupture")]
        sent = []
        with patch("inventory.views._whatsapp_send_template",
                   side_effect=lambda to, *a: sent.append(to) or True):
            ai_office.urgent_stock_alert(now_items=items, only="21622333444")
            self.assertEqual(sent, ["21622333444"])
            ai_office.urgent_stock_alert(now_items=items)          # automatic alert unaffected
            self.assertEqual(sent[1:], ["21622333444", "21697159750"])
            ai_office.urgent_stock_alert(now_items=items, only="21622333444")   # repeat allowed
            ai_office.urgent_stock_alert(now_items=items, only="21600000000")   # not in the list
        self.assertEqual(sent[3:], ["21622333444"])

    def test_delivery_receipt_is_logged(self):
        from django.core.cache import cache
        cache.clear()
        payload = {"entry": [{"changes": [{"value": {"messaging_product": "whatsapp", "statuses": [
            {"recipient_id": "21697159750", "status": "failed",
             "errors": [{"code": 131049, "title": "not delivered"}]},
            {"recipient_id": "21611111111", "status": "delivered"}]}}]}]}
        self.client.post("/webhooks/whatsapp/", json.dumps(payload), content_type="application/json")
        log = cache.get("salma_wa_log")
        self.assertEqual([(x["type"], x["error"]) for x in log], [("receipt:failed", "131049 not delivered")])


class SalmaUnknownPhotoTests(TestCase):
    """Unrecognised customer photos go to the owner only; his answer is saved."""
    OWNER, OTHER = "21697159750", "21626773820"

    def setUp(self):
        from django.core.cache import cache
        from .models import set_setting
        cache.clear()
        AIEmployee.objects.update(is_active=True)
        set_setting("SALMA_WHATSAPP_NUMBERS", "97159750, 26773820")
        set_setting("SALMA_PHOTOS_NUMBER", "97159750")
        self.ferrari = Offer.objects.create(name="Veste Ferrari Double Face")
        self.nk = Offer.objects.create(name="veste nk double face")
        self.sent = []
        p = patch("inventory.ai_office._wa_send",
                  side_effect=lambda x: self.sent.append(x) or f"wamid.{len(self.sent)}")
        p.start(); self.addCleanup(p.stop)
        self.noon = datetime.combine(timezone.localdate(), datetime.min.time(),
                                     tzinfo=timezone.get_current_timezone()) + timedelta(hours=12)

    def photo(self, **kw):
        from .models import UnrecognizedPhoto
        return UnrecognizedPhoto.objects.create(conversation_id=1, sender_name="Bilel", image="unrecognized/x.jpg",
                                                attempts=[{"guess": "Veste Ferrari Double Face", "score": 80}], **kw)

    def open_window(self):
        from django.core.cache import cache
        cache.set("salma_wa_open:" + self.OWNER, 1, 60)

    def push(self):
        with patch("inventory.ai_office.timezone.localtime", return_value=self.noon):
            return ai_office.push_unrecognized_photos()

    def test_owner_only_once_and_only_when_window_open(self):
        r = self.photo()
        self.push()
        self.assertEqual(self.sent, [])                     # he has not written in 24h: kept
        self.open_window()
        self.push(); self.push()
        self.assertEqual([m["to"] for m in self.sent], [self.OWNER])
        self.assertIn("Veste Ferrari Double Face (80 %)", self.sent[0]["image"]["caption"])
        r.refresh_from_db()
        self.assertEqual(r.wa_message_id, "wamid.1")

    def test_night_and_refused_send_keep_the_photo(self):
        r = self.photo(); self.open_window()
        with patch("inventory.ai_office.timezone.localtime", return_value=self.noon.replace(hour=3)):
            ai_office.push_unrecognized_photos()
        self.assertEqual(self.sent, [])
        with patch("inventory.ai_office._wa_send", return_value=False):
            self.push()
        r.refresh_from_db()
        self.assertEqual(r.wa_message_id, "")

    def test_reply_list_then_number_assigns(self):
        r = self.photo(wa_message_id="wamid.P")
        with patch("inventory.views._unrec_resolve", return_value=("", 200)) as save:
            ai_office.whatsapp_reply(self.OWNER, "veste", "wamid.P")
            self.assertIn("1. Veste Ferrari Double Face", self.sent[-1]["text"]["body"])
            self.assertFalse(save.called)
            ai_office.whatsapp_reply(self.OWNER, "2")
            self.assertEqual(save.call_args.kwargs["offer_id"], str(self.nk.id))
            ai_office.whatsapp_reply(self.OWNER, "oui", "wamid.P")      # = the guess
            self.assertEqual(save.call_args.kwargs["offer_id"], str(self.ferrari.id))
        self.assertIn("Enregistré", self.sent[-1]["text"]["body"])

    def test_no_means_not_ours_and_colleague_cannot_sort(self):
        r = self.photo(wa_message_id="wamid.P")
        self.assertEqual(ai_office.wa_photo_answer(self.OTHER, "non", "wamid.P"), "")
        ai_office.whatsapp_reply(self.OWNER, "Non", "wamid.P")
        r.refresh_from_db()
        self.assertEqual((r.status, r.resolved_by), ("not_ours", "WhatsApp (Salma)"))
        self.assertIn("déjà triée", ai_office.wa_photo_answer(self.OWNER, "ferrari", "wamid.P"))

    def test_normal_messages_untouched(self):
        self.photo(wa_message_id="wamid.P")
        self.assertEqual(ai_office.wa_photo_answer(self.OWNER, "ferrari"), "")
        self.assertEqual(ai_office.wa_photo_answer(self.OWNER, "OK", "wamid.ALERT"), "")

    def test_real_assign_saves_the_photo_for_the_offer(self):
        import io, tempfile
        from PIL import Image
        from django.core.files.base import ContentFile
        buf = io.BytesIO(); Image.new("RGB", (60, 60), "red").save(buf, "JPEG")
        with tempfile.TemporaryDirectory() as d, self.settings(MEDIA_ROOT=d):
            r = self.photo(wa_message_id="wamid.P")
            r.image.save("t.jpg", ContentFile(buf.getvalue()), save=True)
            out = ai_office.wa_photo_answer(self.OWNER, "ferrari", "wamid.P")
            r.refresh_from_db()
            self.assertIn("Enregistré", out)
            self.assertEqual((r.status, r.offer_id), ("assigned", self.ferrari.id))
            self.assertEqual(self.ferrari.fingerprint_images.count(), 1)


class SalmaRedAdsTests(TestCase):
    """19h: the campaigns in the red on /ads-offers/, to the owner AND his colleague."""

    def setUp(self):
        from django.core.cache import cache
        from .models import set_setting
        cache.clear()
        AIEmployee.objects.update(is_active=True)
        set_setting("SALMA_WHATSAPP_NUMBERS", "97159750, 26773820")
        self.sent = []
        p = patch("inventory.ai_office._wa_send", side_effect=lambda x: self.sent.append(x) or "wamid.1")
        p.start(); self.addCleanup(p.stop)
        self.day = timezone.localdate()
        c = patch("inventory.ads_manager.before_cutover", return_value=False)
        c.start(); self.addCleanup(c.stop)

    def at(self, h, m=2):
        return datetime(self.day.year, self.day.month, self.day.day, h, m, tzinfo=timezone.get_current_timezone())

    def row(self, name, spend, orders):
        spend = Decimal(str(spend))
        return {"ad": Ad(campaign_name=name), "spend": spend, "orders": orders,
                "cpo": spend / orders if orders else None}

    def rows(self, *rows, ok=True):
        return patch("inventory.views.ads_day_rows", return_value=(ok, list(rows)))

    def test_same_limit_as_the_dashboard(self):
        with self.rows(self.row("Converty | Prime", "76.82", 3), self.row("Exactly six", 12, 2),
                       self.row("Good", 10, 5), self.row("Arrow | tenue", "34.14", 0), self.row("Tiny", 2, 0)):
            msg = ai_office.red_ads_message()
        self.assertIn("🔴 *Converty | Prime*\n   25,6 DT par commande (76,8 DT ÷ 3 commandes)", msg)
        self.assertIn("Arrow | tenue : 34,1 DT dépensés", msg)
        for absent in ("Exactly six", "Good", "Tiny"):
            self.assertNotIn(absent, msg)

    def test_both_numbers_once_at_19h(self):
        from django.core.cache import cache
        for n in ("21697159750", "21626773820"):
            cache.set("salma_wa_open:" + n, 1, 60)
        with self.rows(self.row("Good", 10, 5)):
            self.assertEqual(ai_office.send_red_ads(self.at(18, 59)), [])
            self.assertEqual(len(ai_office.send_red_ads(self.at(19))), 2)
            cache.delete("salma_red_ads_lock")
            self.assertEqual(ai_office.send_red_ads(self.at(19, 7)), [])
        self.assertIn("Aucune pub en rouge", self.sent[0]["text"]["body"])

    def test_waits_for_closed_window_and_for_meta(self):
        from django.core.cache import cache
        with self.rows(self.row("Good", 10, 5)):
            self.assertEqual(ai_office.send_red_ads(self.at(19)), [])          # nobody wrote in 24h
        AIConversation.objects.create(employee=AIEmployee.objects.get(slug="stock"), wa_id="21626773820",
                                      messages=[{"role": "user", "text": "stock", "at": timezone.now().isoformat()}])
        with self.rows(ok=False):
            self.assertEqual(ai_office.send_red_ads(self.at(20)), [])          # Meta silent: no false "all good"
        cache.delete("salma_red_ads_lock")
        with self.rows(self.row("Good", 10, 5)):
            self.assertEqual(ai_office.send_red_ads(self.at(20, 10)), ["21626773820"])

    def test_pubs_on_request(self):
        with self.rows(self.row("Bad", 30, 2)):
            ai_office.whatsapp_reply("21626773820", "Pubs")
        self.assertIn("*Bad*", self.sent[-1]["text"]["body"])

    def test_real_page_calculation_runs_without_a_browser(self):
        from .views import ads_day_rows
        Ad.objects.create(campaign_id="9", campaign_name="Barats | Alone", effective_status="ACTIVE")
        with patch("inventory.views._meta_fetch_spend_by_campaign",
                   return_value={"9": {"name": "Barats | Alone", "spend": 20.0}}), \
                patch("inventory.views._meta_fetch_campaign_status", return_value={}):
            ok, rows = ads_day_rows(self.day)
        self.assertTrue(ok)
        self.assertEqual([(r["ad"].campaign_name, float(r["spend"]), r["orders"]) for r in rows],
                         [("Barats | Alone", 20.0, 0)])
        self.assertEqual(self.client.get("/ads-offers/").status_code, 302)      # page still needs a login
