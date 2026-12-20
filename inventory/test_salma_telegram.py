"""Salma on Telegram: joining, automatic messages without writing first, privacy."""
import json
from datetime import datetime, timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from . import ai_office, salma_telegram as tg
from .models import AIConversation, AIEmployee, UnrecognizedPhoto, set_setting

OWNER, OTHER = "21697159750", "21626773820"


class SalmaTelegramTests(TestCase):
    def setUp(self):
        cache.clear()
        AIEmployee.objects.update(is_active=True)
        set_setting("SALMA_WHATSAPP_NUMBERS", "97159750, 26773820")
        set_setting("SALMA_PHOTOS_NUMBER", "97159750")
        self.calls, self.n = [], 0
        p = patch.object(tg, "api", side_effect=self.api)
        p.start(); self.addCleanup(p.stop)
        t = patch.object(tg.threading, "Thread", side_effect=lambda target, daemon, args:
                         type("T", (), {"start": lambda s: target(*args)})())
        t.start(); self.addCleanup(t.stop)

    def api(self, method, params):
        self.calls.append((method, params))
        return {"ok": True, "result": {"message_id": len(self.calls)}}

    def write(self, chat, text, secret=None, kind="private", **extra):
        self.n += 1
        return self.client.post(
            "/webhooks/telegram/", json.dumps({"update_id": self.n, "message": {
                "chat": {"id": chat, "type": kind}, "text": text, **extra}}),
            content_type="application/json",
            headers={"X-Telegram-Bot-Api-Secret-Token": tg._sign("webhook") if secret is None else secret})

    def join(self, number, chat):
        self.write(chat, "/start " + tg._sign(number))

    def to(self, chat):
        return [p for _m, p in self.calls if p.get("chat_id") == str(chat)]

    def test_strangers_and_forged_calls_get_nothing(self):
        self.assertEqual(self.write(5, "stock", secret="wrong").status_code, 403)
        self.write(5, "/start " + tg._sign(OWNER), kind="group")
        self.write(5, "stock"); self.write(5, "/start"); self.write(5, "/start " + "0" * 40)
        self.assertEqual(tg.links(), {})
        self.assertTrue(all("lien personnel" in p["text"] for _m, p in self.calls))

    def test_link_is_single_use(self):
        self.join(OWNER, 11)
        self.assertIn("photos clients", self.to(11)[0]["text"])
        self.join(OWNER, 66)                                    # someone else reuses it
        self.assertEqual(tg.links(), {OWNER: "11"})
        self.join(OTHER, 22)
        self.assertNotIn("photos clients", self.to(22)[0]["text"])

    def test_red_ads_at_19h_without_anyone_writing(self):
        self.join(OWNER, 11); self.join(OTHER, 22); self.calls.clear()
        at = datetime.combine(timezone.localdate(), datetime.min.time(),
                              tzinfo=timezone.get_current_timezone()) + timedelta(hours=19, minutes=1)
        with patch("inventory.ai_office.red_ads_message", return_value="🔴 *A & B <x>*"):
            self.assertEqual(ai_office.send_red_ads(at), [OWNER, OTHER] if OWNER < OTHER else [OTHER, OWNER])
            cache.delete("salma_red_ads_lock")
            self.assertEqual(ai_office.send_red_ads(at), [])    # once a day
        self.assertEqual(self.to(11)[0]["text"], "🔴 <b>A &amp; B &lt;x&gt;</b>")
        self.assertEqual(len(self.to(22)), 1)

    def test_urgent_stock_on_telegram_template_only_for_whatsapp(self):
        self.join(OWNER, 11); self.calls.clear()
        items = [{"product": "Veste", "colour": "noir", "size": "M", "status": "rupture", "important": True,
                  "days_left": 0, "reorder_units": 9}]
        with patch("inventory.views._whatsapp_send_template", return_value=True) as tpl:
            out = ai_office.urgent_stock_alert(now_items=items)
        self.assertEqual(sorted(out["sent_to"]), sorted([OWNER, OTHER]))
        self.assertEqual([c.args[0] for c in tpl.call_args_list], [OTHER])
        self.assertIn("Veste - noir", self.to(11)[0]["text"])

    def test_photo_goes_to_owner_and_his_reply_sorts_it(self):
        self.join(OWNER, 11); self.join(OTHER, 22); self.calls.clear()
        r = UnrecognizedPhoto.objects.create(conversation_id=1, sender_name="Bilel", image="unrecognized/x.jpg")
        noon = timezone.localtime().replace(hour=12)
        with patch("inventory.ai_office.timezone.localtime", return_value=noon):
            ai_office.push_unrecognized_photos()
        self.assertEqual([m for m, _p in self.calls], ["sendPhoto"])
        self.assertEqual(self.to(22), [])
        self.write(22, "non", reply_to_message={"message_id": 1})   # colleague cannot sort
        r.refresh_from_db(); self.assertEqual((r.status, r.wa_message_id), ("pending", "tg:11:1"))
        self.write(11, "non", reply_to_message={"message_id": 1})
        r.refresh_from_db(); self.assertEqual(r.status, "not_ours")

    def test_questions_are_answered_on_telegram(self):
        self.join(OTHER, 22); self.calls.clear()
        with patch("inventory.ai_office.red_ads_message", return_value="liste"):
            self.write(22, "pubs")
        with patch("inventory.ai_office.compute_stock", side_effect=ValueError), \
                patch("inventory.ai_office.chat", return_value=("Bonjour", "")):
            self.write(22, "ça va ?")
        self.assertEqual([p["text"] for p in self.to(22)], ["liste", "Bonjour"])
        self.assertTrue(AIConversation.objects.filter(wa_id="tg:22").exists())

    def test_setup_never_steals_a_bot_used_elsewhere(self):
        def api(method, params):
            self.calls.append((method, params))
            return {"ok": True, "result": {"username": "b", "url": "https://other.example/hook"}}
        with patch.object(tg, "api", side_effect=api):
            self.assertIn("error", tg.setup())
        self.assertNotIn("setWebhook", [m for m, _p in self.calls])

    def test_pasted_code_and_strangers_get_a_hint(self):
        self.write(7, "salut")
        self.assertIn("lien personnel", self.to(7)[0]["text"])
        self.write(8, "voilà " + tg._sign(OTHER))
        self.assertEqual(tg.links(), {OTHER: "8"})
        self.write(9, "/start " + tg._sign(OTHER))
        self.assertIn("déjà été utilisé", self.to(9)[0]["text"])
        self.assertEqual([x["outcome"] for x in cache.get("salma_tg_seen")],
                         ["sans code", "connecté", "lien déjà utilisé"])
