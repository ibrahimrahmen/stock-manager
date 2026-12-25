"""Ads Manager bot: 3-day cards, the 3 buttons, typed budget decrease, undo, safety."""
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from . import ads_manager as am, ai_office
from .models import Ad, AuditLog, set_setting

OWNER, OTHER = "21697159750", "21626773820"
REAL_RENDER = am.render_card      # the tests switch it off; this one draws for real


class AdsManagerTests(TestCase):
    def setUp(self):
        cache.clear()
        set_setting("SALMA_WHATSAPP_NUMBERS", "97159750, 26773820")
        set_setting(am.TOKEN_KEY, "123:abc")
        set_setting(am.LINKS_KEY, json.dumps({OWNER: "11", OTHER: "22"}))
        self.sent, self.edits, self.meta = [], [], []
        self.budget = {"daily_budget": "1000"}          # 10 USD, campaign level
        p = [patch.object(am, "_api", side_effect=self.api), patch.object(am, "_meta", side_effect=self.fake_meta),
             patch.object(am, "_rate", return_value=3.0),
             patch.object(am, "before_cutover", return_value=getattr(self, "early", False)),
             patch.object(am, "render_card", side_effect=getattr(self, "render", self.no_picture)),
             patch.object(am.threading, "Thread", side_effect=lambda target, args, daemon:
                          type("T", (), {"start": lambda s: target(*args)})())]
        for x in p:
            x.start(); self.addCleanup(x.stop)
        self.ad = Ad.objects.create(campaign_id="C1", campaign_name="Converty  | Prime", account_id="0959",
                                    effective_status="ACTIVE")
        self.good = Ad.objects.create(campaign_id="C2", campaign_name="Good", account_id="0959")
        self.today = timezone.localdate()

    def no_picture(self, *a):
        raise OSError("no picture: these tests read the text card")

    def api(self, method, params):
        self.all_calls = getattr(self, "all_calls", []) + [(method, params)]
        if method == "sendMessage":
            self.sent.append(params)
            return {"ok": True, "result": {"message_id": len(self.sent)}}
        if method == "editMessageText":
            self.edits.append(params)
        return {"ok": True, "result": {}}

    def fake_meta(self, method, path, account, data=None):
        self.meta.append((method, path, data))
        if method == "GET" and path.startswith("act_"):
            return {"currency": getattr(self, "account_currency", "USD")}
        if method == "GET":
            return dict(self.budget)
        if "daily_budget" in (data or {}):
            self.budget = {"daily_budget": str(data["daily_budget"])}
        return {"success": True}

    def rows(self, day):
        n = {0: 3, 1: 8, 2: 0}[(self.today - day).days]
        return True, [{"ad": self.ad, "spend": Decimal("75"), "orders": n, "cpo": Decimal("75") / n if n else None},
                      {"ad": self.good, "spend": Decimal("10"), "orders": 5, "cpo": Decimal("2")}]

    def send(self):
        with patch("inventory.views.ads_day_rows", side_effect=self.rows):
            return am.send_cards([OWNER, OTHER])

    def card_id(self):
        last = [m for m in self.sent if m.get("reply_markup", {}).get("inline_keyboard")][-1]
        return last["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")[1]

    def tap(self, chat, aid, action, name="Ibrahim"):
        self.n = getattr(self, "n", 0) + 1
        return self.client.post("/webhooks/telegram-ads/", json.dumps({"update_id": self.n, "callback_query": {
            "id": "q", "data": f"am:{aid}:{action}", "from": {"first_name": name},
            "message": {"chat": {"id": int(chat)}}}}), content_type="application/json",
            headers={"X-Telegram-Bot-Api-Secret-Token": am._sign("webhook")})

    def write(self, chat, text):
        self.n = getattr(self, "n", 0) + 1
        return self.client.post("/webhooks/telegram-ads/", json.dumps({"update_id": self.n, "message": {
            "chat": {"id": int(chat), "type": "private"}, "text": text, "from": {"first_name": "Ibrahim"}}}),
            content_type="application/json", headers={"X-Telegram-Bot-Api-Secret-Token": am._sign("webhook")})

    def test_card_shows_three_days_and_buttons_to_both(self):
        self.assertEqual(sorted(self.send()), sorted([OWNER, OTHER]))
        cards = [m for m in self.sent if m.get("reply_markup")]
        self.assertEqual(sorted(m["chat_id"] for m in cards), ["11", "22"])   # one card, both phones
        self.assertEqual(cards[0]["text"], "🔴 <b>Converty | Prime</b>\nAujourd'hui : 75,0 DT · 3 cmd · 25,0 DT/cmd\n"
                                           "Hier : 75,0 DT · 8 cmd · 9,4 DT/cmd\nAvant-hier : 75,0 DT · 0 cmd\n"
                                           "Budget : 30,0 DT/jour\n(1/1)")
        self.assertEqual([b["text"] for b in cards[0]["reply_markup"]["inline_keyboard"][0]],
                         ["⛔ Arrêter", "✅ Laisser", "➖ Baisser"])

    def test_stop_updates_both_phones_and_undo(self):
        self.send(); aid = self.card_id()
        self.tap("22", aid, "stop")
        self.assertIn(("POST", "C1", {"status": "PAUSED"}), self.meta)
        self.assertEqual({e["chat_id"] for e in self.edits}, {"11", "22"})
        self.assertIn("⛔ Arrêtée par Ibrahim", self.edits[-1]["text"])
        self.tap("11", aid, "stop")                                        # already stopped
        self.assertEqual(sum(1 for m in self.meta if m[2] == {"status": "PAUSED"}), 1)
        self.tap("11", aid, "undo", name="Patron")
        self.assertIn(("POST", "C1", {"status": "ACTIVE"}), self.meta)
        self.assertIn("↩️ Annulé par Patron", self.edits[-1]["text"])
        self.assertTrue(AuditLog.objects.filter(username="ads_manager", description__contains="arrêtée").exists())

    def test_lower_asks_amount_converts_dt_and_undo_restores(self):
        self.send(); aid = self.card_id()
        self.tap("11", aid, "lower")
        self.assertIn("Nouveau budget par jour, en dollars ? (actuel : 10 $/jour)", self.sent[-1]["text"])
        self.write("11", "beaucoup")
        self.assertIn("juste le nouveau budget", self.sent[-1]["text"])
        self.write("11", "8 $")                      # the NEW budget, in the account's currency
        self.assertIn(("POST", "C1", {"daily_budget": 800}), self.meta)
        self.assertIn("10 $ → 8 $/jour", self.edits[-1]["text"])
        self.tap("22", aid, "undo")
        self.assertIn(("POST", "C1", {"daily_budget": 1000}), self.meta)

    def test_lower_too_far_refused_and_adsets_split(self):
        self.send(); aid = self.card_id()
        self.tap("11", aid, "lower"); self.write("11", "0,5")
        self.assertIn("Trop bas", self.sent[-1]["text"])
        self.assertFalse([m for m in self.meta if m[0] == "POST"])
        self.budget = {"adsets": {"data": [{"id": "S1", "daily_budget": "600", "effective_status": "ACTIVE"},
                                           {"id": "S2", "daily_budget": "400", "effective_status": "ACTIVE"}]}}
        self.tap("11", aid, "lower"); self.write("11", "5")                # new 5 USD out of 10 -> half each
        self.assertIn(("POST", "S1", {"daily_budget": 300}), self.meta)
        self.assertIn(("POST", "S2", {"daily_budget": 200}), self.meta)

    def test_keep_and_strangers(self):
        self.send(); aid = self.card_id()
        self.assertEqual(self.tap("99", aid, "stop").status_code, 200)
        self.assertFalse([m for m in self.meta if m[0] == "POST"])          # not connected: nothing
        self.tap("11", aid, "keep")
        self.assertIn("✅ Laissée par", self.edits[-1]["text"])
        self.assertEqual(self.edits[-1]["reply_markup"], {"inline_keyboard": []})
        r = self.client.post("/webhooks/telegram-ads/", "{}", content_type="application/json")
        self.assertEqual(r.status_code, 403)

    def test_meta_refusal_is_shown_not_hidden(self):
        self.send(); aid = self.card_id()
        with patch.object(am, "_meta", return_value={"error": {"message": "Account disabled"}}):
            self.assertIn("Account disabled", am.act(aid, "stop", "X", "11"))
        self.assertEqual(cache.get("am_alert:" + aid)["state"], "open")

    def test_19h_goes_through_the_ads_bot(self):
        at = timezone.localtime().replace(hour=19, minute=1)
        with patch("inventory.views.ads_day_rows", side_effect=self.rows), \
                patch("inventory.ai_office.red_ads_message") as salma_text:
            self.assertEqual(sorted(ai_office.send_red_ads(at)), sorted([OWNER, OTHER]))
        self.assertFalse(salma_text.called)
        self.assertTrue(any(m.get("reply_markup") for m in self.sent))


class AdsManagerPhotoTests(AdsManagerTests):
    """Design C: one picture per red ad, buttons under it, caption updated after a tap."""

    def render(self, c, day):
        from PIL import Image
        import io
        png = am.__dict__["_real_render"](c, day)
        im = Image.open(io.BytesIO(png))
        self.assertEqual(im.size, (1080, 1080))
        self.pictures.append(c)
        return png

    def setUp(self):
        self.pictures, self.photos = [], []
        am._real_render = am.render_card
        super().setUp()
        p = patch.object(am, "_send_photo", side_effect=self.photo)
        p.start(); self.addCleanup(p.stop)

    def photo(self, chat, photo, caption, buttons):
        self.photos.append((chat, photo if isinstance(photo, str) else "bytes", caption, buttons))
        return 500 + len(self.photos), "FILEID"

    def test_one_picture_per_ad_reused_and_caption_after_tap(self):
        self.send()
        self.assertEqual([p for _c, p, _cap, _b in self.photos], ["bytes", "FILEID"])   # uploaded once
        self.assertEqual([d["orders"] for d in self.pictures[0]["days"]], [3, 8, 0])
        aid = self.photos[0][3][0][0]["callback_data"].split(":")[1]
        self.tap("11", aid, "stop")
        edits = [(m, p) for m, p in self.all_calls if m.startswith("edit")]
        self.assertEqual({m for m, _p in edits}, {"editMessageCaption"})
        self.assertIn("Arrêtée par", edits[-1][1]["caption"])

    def test_zero_order_ad_still_draws(self):
        self.ad.campaign_name = "Arrow | tenue"; self.ad.save()
        png = am._real_render({"name": "Arrow | tenue", "budget": None, "days": [
            {"label": "Aujourd'hui", "spend": 34.4, "orders": 0}, {"label": "Hier", "spend": 0.0, "orders": 0},
            {"label": "Avant-hier", "spend": 12.0, "orders": 4}]}, timezone.localdate())
        self.assertGreater(len(png), 5000)

    # the text-card tests above don't apply to pictures
    test_card_shows_three_days_and_buttons_to_both = None
    test_stop_updates_both_phones_and_undo = None
    test_lower_asks_amount_converts_dt_and_undo_restores = None
    test_lower_too_far_refused_and_adsets_split = None
    test_keep_and_strangers = None
    test_meta_refusal_is_shown_not_hidden = None
    test_19h_goes_through_the_ads_bot = None


class AdsManagerQueueTests(AdsManagerTests):
    """One card at a time, worst cost per order first; the next one after an answer."""

    def rows(self, day):
        mk = lambda ad, spend, n: {"ad": ad, "spend": Decimal(spend), "orders": n,
                                   "cpo": Decimal(spend) / n if n else None}
        return True, [mk(self.ad, "75", 3), mk(self.good, "40", 1), mk(self.zero, "20", 0), mk(self.fine, "10", 5)]

    def setUp(self):
        super().setUp()
        self.good.campaign_name = "Pire"; self.good.save()
        self.zero = Ad.objects.create(campaign_id="C3", campaign_name="Zero", account_id="0959")
        self.fine = Ad.objects.create(campaign_id="C4", campaign_name="Fine", account_id="0959")

    def cards(self):
        return [m for m in self.sent if m.get("reply_markup", {}).get("inline_keyboard")]

    def test_one_at_a_time_worst_first(self):
        self.send()
        self.assertEqual(sorted(m["chat_id"] for m in self.cards()), ["11", "22"])  # one card, both phones
        self.assertIn("Zero", self.cards()[0]["text"])                              # 0 orders = worst
        self.tap("11", self.card_id(), "keep")
        self.assertIn("Pire", self.cards()[-1]["text"])                             # 40 DT/cmd
        self.tap("22", self.card_id(), "stop")
        self.assertIn("Converty | Prime", self.cards()[-1]["text"])                  # 25 DT/cmd
        aid = self.card_id()
        self.tap("11", aid, "lower"); self.write("11", "7")
        self.assertIn("🟢 <b>Fine</b>", self.cards()[-1]["text"])                  # 2 DT/cmd: green, after
        self.tap("22", self.card_id(), "keep")
        self.assertTrue(any("C'est tout" in m["text"] for m in self.sent[-2:]))
        self.assertEqual(len(self.cards()), 8)                                      # 4 cards x 2 phones
        before = len(self.sent)
        self.tap("22", aid, "undo")                                                 # undo doesn't resend
        self.assertEqual(len(self.sent), before)

    def test_no_next_card_before_an_answer(self):
        self.send()
        self.tap("11", self.card_id(), "lower")                    # only asks the amount
        self.assertEqual(len(self.cards()), 2)

    # the single-ad tests above are for the 2-ad example
    test_card_shows_three_days_and_buttons_to_both = None
    test_stop_updates_both_phones_and_undo = None
    test_lower_asks_amount_converts_dt_and_undo_restores = None
    test_lower_too_far_refused_and_adsets_split = None
    test_keep_and_strangers = None
    test_meta_refusal_is_shown_not_hidden = None
    test_19h_goes_through_the_ads_bot = None


class CardFontTests(AdsManagerTests):
    def test_without_system_font_no_accent_boxes(self):
        with patch.object(am, "_font_path", return_value=None):
            self.assertEqual(am._plain("dépensés · Robe évasé"), "depenses · Robe evase")
            png = REAL_RENDER({"name": "coucou | Robe évasé", "budget": None, "days": [
                {"label": "Aujourd'hui", "spend": 20.0, "orders": 2}, {"label": "Hier", "spend": 0.0, "orders": 0},
                {"label": "Avant-hier", "spend": 9.0, "orders": 1}]}, timezone.localdate())
        self.assertGreater(len(png), 5000)

    test_card_shows_three_days_and_buttons_to_both = None
    test_stop_updates_both_phones_and_undo = None
    test_lower_asks_amount_converts_dt_and_undo_restores = None
    test_lower_too_far_refused_and_adsets_split = None
    test_keep_and_strangers = None
    test_meta_refusal_is_shown_not_hidden = None
    test_19h_goes_through_the_ads_bot = None


class AfterMidnightTests(AdsManagerTests):
    """00:10: Meta has nothing for the new day yet -> the cards are about yesterday."""

    def rows(self, day):
        if day == self.today:
            return False, []
        n = {1: 3, 2: 8, 3: 0}[(self.today - day).days]
        return True, [{"ad": self.ad, "spend": Decimal("75"), "orders": n, "cpo": Decimal("75") / n if n else None}]

    def test_yesterday_instead_of_false_error(self):
        self.assertEqual(sorted(self.send()), sorted([OWNER, OTHER]))
        self.assertIn(f"{self.today - timedelta(days=1):%d/%m}", self.sent[0]["text"])
        card = [m for m in self.sent if m.get("reply_markup")][0]["text"]
        self.assertIn("Hier : 75,0 DT · 3 cmd", card)
        self.assertIn("Avant-hier : 75,0 DT · 8 cmd", card)
        self.assertNotIn("Aujourd'hui", card)

    def test_salma_text_too(self):
        with patch("inventory.views.ads_day_rows", side_effect=self.rows):
            self.assertIn(f"{self.today - timedelta(days=1):%d/%m}", ai_office.red_ads_message())

    def test_meta_really_down_still_says_so(self):
        with patch("inventory.views.ads_day_rows", return_value=(False, [])):
            self.assertEqual(am.send_cards([OWNER]), [])
            self.assertIsNone(ai_office.red_ads_message())

    test_card_shows_three_days_and_buttons_to_both = None
    test_stop_updates_both_phones_and_undo = None
    test_lower_asks_amount_converts_dt_and_undo_restores = None
    test_lower_too_far_refused_and_adsets_split = None
    test_keep_and_strangers = None
    test_meta_refusal_is_shown_not_hidden = None
    test_19h_goes_through_the_ads_bot = None


class BeforeEightTests(AdsManagerTests):
    """Before 8h: yesterday even when today already has a little spend."""
    early = True

    def rows(self, day):
        n = 1 if day == self.today else {1: 3, 2: 8, 3: 0}[(self.today - day).days]
        return True, [{"ad": self.ad, "spend": Decimal("75"), "orders": n,
                       "cpo": Decimal("75") / n if n else None}]

    def test_yesterday_before_8(self):
        self.send()
        card = [m for m in self.sent if m.get("reply_markup")][0]["text"]
        self.assertTrue(card.splitlines()[1].startswith("Hier : 75,0 DT · 3 cmd"))
        with patch("inventory.views.ads_day_rows", side_effect=self.rows):
            self.assertIn(f"{self.today - timedelta(days=1):%d/%m}", ai_office.red_ads_message())

    test_card_shows_three_days_and_buttons_to_both = None
    test_stop_updates_both_phones_and_undo = None
    test_lower_asks_amount_converts_dt_and_undo_restores = None
    test_lower_too_far_refused_and_adsets_split = None
    test_keep_and_strangers = None
    test_meta_refusal_is_shown_not_hidden = None
    test_19h_goes_through_the_ads_bot = None


class GreenAdsTests(AdsManagerTests):
    """After the red ads, the green ones (< 4 DT/cmd), best first: Laisser / Augmenter."""

    def rows(self, day):
        mk = lambda ad, spend, n: {"ad": ad, "spend": Decimal(spend), "orders": n,
                                   "cpo": Decimal(spend) / n if n else None}
        return True, [mk(self.ad, "75", 3), mk(self.good, "10", 5), mk(self.best, "9", 9), mk(self.mid, "25", 5)]

    def setUp(self):
        super().setUp()
        self.best = Ad.objects.create(campaign_id="C5", campaign_name="Best", account_id="0959")
        self.mid = Ad.objects.create(campaign_id="C6", campaign_name="Yellow", account_id="0959")

    def cards(self):
        return [m for m in self.sent if m.get("reply_markup", {}).get("inline_keyboard")]

    def test_red_then_green_best_first_and_raise(self):
        self.send()
        self.assertIn("🔴 1 en rouge · 🟢 2 en vert", self.sent[0]["text"])
        self.tap("11", self.card_id(), "keep")                                 # red done
        self.assertTrue(any("pubs en vert" in m["text"] for m in self.sent))
        card = self.cards()[-1]
        self.assertIn("🟢 <b>Best</b>", card["text"])                           # 1 DT/cmd first
        self.assertEqual([b["text"] for b in card["reply_markup"]["inline_keyboard"][0]],
                         ["✅ Laisser", "➕ Augmenter"])
        aid = self.card_id()
        self.tap("22", aid, "raise"); self.write("22", "12")                   # new budget 12 USD
        self.assertIn(("POST", "C5", {"daily_budget": 1200}), self.meta)
        self.assertIn("➕ Budget augmenté par Ibrahim : 10 $ → 12 $/jour", self.edits[-1]["text"])
        self.assertIn("🟢 <b>Good</b>", self.cards()[-1]["text"])               # 2 DT/cmd next
        self.tap("11", self.card_id(), "keep")
        self.assertTrue(any("C'est tout" in m["text"] for m in self.sent[-2:]))
        self.assertFalse(any("Yellow" in m["text"] for m in self.sent))         # 5 DT/cmd: neither
        self.tap("11", aid, "undo")
        self.assertIn(("POST", "C5", {"daily_budget": 1000}), self.meta)

    def test_green_picture(self):
        png = REAL_RENDER({"name": "Converty | Best", "kind": "green", "budget": 30.0, "days": [
            {"label": "Aujourd'hui", "spend": 9.0, "orders": 9}, {"label": "Hier", "spend": 8.0, "orders": 4},
            {"label": "Avant-hier", "spend": 7.0, "orders": 2}]}, timezone.localdate())
        self.assertGreater(len(png), 5000)

    test_card_shows_three_days_and_buttons_to_both = None
    test_stop_updates_both_phones_and_undo = None
    test_lower_asks_amount_converts_dt_and_undo_restores = None
    test_lower_too_far_refused_and_adsets_split = None
    test_keep_and_strangers = None
    test_meta_refusal_is_shown_not_hidden = None
    test_19h_goes_through_the_ads_bot = None


class EuroAccountTests(AdsManagerTests):
    account_currency = "EUR"

    def test_asks_and_answers_in_euros(self):
        self.budget = {"daily_budget": "300"}
        self.send(); aid = self.card_id()
        self.tap("11", aid, "lower")
        self.assertIn("Nouveau budget par jour, en euros ? (actuel : 3 €/jour)", self.sent[-1]["text"])
        self.write("11", "2,5")
        self.assertIn(("POST", "C1", {"daily_budget": 250}), self.meta)
        self.assertIn("3 € → 2,5 €/jour", self.edits[-1]["text"])

    test_card_shows_three_days_and_buttons_to_both = None
    test_stop_updates_both_phones_and_undo = None
    test_lower_asks_amount_converts_dt_and_undo_restores = None
    test_lower_too_far_refused_and_adsets_split = None
    test_keep_and_strangers = None
    test_meta_refusal_is_shown_not_hidden = None
    test_19h_goes_through_the_ads_bot = None


class HandoverTests(AdsManagerQueueTests):
    """The other person hears who started the day's ads and who finished them."""

    def test_start_and_finish_told_to_the_other(self):
        self.send()
        self.tap("22", self.card_id(), "keep", name="Ibrahim")
        to_owner = [m["text"] for m in self.sent if m["chat_id"] == "11"]
        self.assertIn("👤 Ibrahim a commencé les pubs du jour.", to_owner)
        self.assertFalse(any("commencé" in m["text"] for m in self.sent if m["chat_id"] == "22"))
        self.tap("22", self.card_id(), "stop", name="Ibrahim")
        self.tap("22", self.card_id(), "keep", name="Ibrahim")
        self.tap("22", self.card_id(), "keep", name="Ibrahim")
        self.assertIn("✅ Ibrahim a terminé les pubs du jour.", [m["text"] for m in self.sent if m["chat_id"] == "11"])
        self.assertIn("✅ C'est tout pour aujourd'hui.", [m["text"] for m in self.sent if m["chat_id"] == "22"])
        self.assertEqual(sum("commencé" in m["text"] for m in self.sent), 1)      # told once

    def test_wrong_direction_is_refused(self):
        self.send(); aid = self.card_id()
        self.tap("11", aid, "lower"); self.write("11", "15")
        self.assertIn("Pour baisser, écrivez moins que 10 $", self.sent[-1]["text"])
        self.assertFalse([m for m in self.meta if m[0] == "POST"])

    test_card_shows_three_days_and_buttons_to_both = None
    test_stop_updates_both_phones_and_undo = None
    test_lower_asks_amount_converts_dt_and_undo_restores = None
    test_lower_too_far_refused_and_adsets_split = None
    test_keep_and_strangers = None
    test_meta_refusal_is_shown_not_hidden = None
    test_19h_goes_through_the_ads_bot = None
    test_one_at_a_time_worst_first = None
    test_no_next_card_before_an_answer = None
