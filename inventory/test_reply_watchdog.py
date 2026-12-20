"""A customer's photo / shared reel must never be forgotten.

Wall check 2026-12-19: 12 customers sent a photo or a reel and got no answer.
"""
import time
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings

from inventory import views
from inventory.models import MessengerConversation, TeamTask

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                      "LOCATION": "watchdog-tests"}}


@override_settings(CACHES=LOCMEM)
class PhotoWatchdogTest(TestCase):
    PAGE = "page-test"

    def setUp(self):
        cache.clear()
        for name, kw in {
            "_barats_page_ids": {"return_value": [self.PAGE]},
            "_team_active": {"return_value": False},
            "_price_only_enabled": {"return_value": True},
            "_delayed_price_autoreply": {},
            "_delayed_brain_autoreply": {},
        }.items():
            p = mock.patch.object(views, name, **kw)
            setattr(self, name.strip("_"), p.start())
            self.addCleanup(p.stop)

    def chat(self, minutes, text="", **extra):
        m = {"from": "user", "text": text, "mid": "m1",
             "ts": str(int((time.time() - minutes * 60) * 1000))}
        m.update(extra)
        return MessengerConversation.objects.create(
            page_id=self.PAGE, sender_id="s%s" % time.time(), messages=[m])

    def photo(self, minutes, text=""):
        return self.chat(minutes, text, images=["https://x/p.jpg"])

    def tick(self, later_s=0):
        cache.delete("reply_watchdog_tick")
        if later_s:
            real = time.time()
            with mock.patch("time.time", return_value=real + later_s):
                return views._reply_watchdog()
        return views._reply_watchdog()

    def test_photo_two_hours_old_is_still_analysed(self):
        self.photo(120, "Prix")
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.delayed_price_autoreply.call_count, 1)

    def test_limits(self):
        self.photo(200)                  # photo over 3 h
        self.chat(120, "Li9mech kifech")  # text over 1 h: unchanged
        self.photo(2)                    # its own worker is still running
        self.assertEqual(self.tick(), 0)
        self.delayed_price_autoreply.assert_not_called()
        self.delayed_brain_autoreply.assert_not_called()

    def test_text_still_goes_to_luna(self):
        self.chat(10, "Li9mech kifech")
        self.tick()
        self.delayed_brain_autoreply.assert_called_once()
        self.delayed_price_autoreply.assert_not_called()

    def test_shared_reel_goes_to_the_price_worker(self):
        self.chat(10, "🎬 Reel partagé", kind="shared_reel")
        self.tick()
        self.assertEqual(self.delayed_price_autoreply.call_count, 1)
        self.delayed_brain_autoreply.assert_not_called()

    def test_reel_saved_without_a_time_is_found(self):
        c = self.chat(0, "🎬 Reel partagé : x", kind="shared_reel", ts="", mid="")
        self.assertEqual(self.tick(60), 0)       # too recent
        self.assertEqual(self.tick(300), 1)
        self.assertEqual(self.delayed_price_autoreply.call_count, 1)
        c.refresh_from_db()
        c.messages = c.messages + [{"from": "page", "text": "119 Dt", "ts": "", "mid": ""}]
        c.save()
        self.assertFalse(views._only_untimed_reel(c))
        self.assertEqual(self.tick(600), 0)

    def test_reel_next_to_a_text_is_not_a_reel_only_chat(self):
        c = self.chat(1, "Prix")
        c.messages = c.messages + [{"from": "user", "kind": "shared_reel", "ts": "",
                                    "mid": "", "text": "🎬 Reel partagé : x"}]
        self.assertFalse(views._only_untimed_reel(c))

    def test_plain_video_goes_to_luna(self):
        self.chat(10, "🎥 Vidéo", video=["https://x/v.mp4"])
        self.tick()
        self.delayed_price_autoreply.assert_not_called()
        self.delayed_brain_autoreply.assert_called_once()

    def test_lost_relaunch_is_retried_once_then_given_to_the_team(self):
        c = self.photo(10)
        self.tick()
        self.tick(60)     # analysis may still be running
        self.assertEqual(self.delayed_price_autoreply.call_count, 1)
        self.tick(200)
        self.assertEqual(self.delayed_price_autoreply.call_count, 2)
        self.assertFalse(TeamTask.objects.filter(conversation_id=c.pk).exists())
        self.tick(600)
        self.tick(900)
        self.assertEqual(self.delayed_price_autoreply.call_count, 2)
        self.assertEqual(TeamTask.objects.filter(conversation_id=c.pk).count(), 1)
        self.delayed_brain_autoreply.assert_not_called()

    def test_answered_photo_is_left_alone(self):
        c = self.photo(30)
        c.messages = c.messages + [{"from": "page", "text": "119 Dt", "ts": "", "mid": ""}]
        c.save()
        self.assertEqual(self.tick(), 0)
        self.delayed_price_autoreply.assert_not_called()

    def test_photo_held_for_a_person_is_not_reanalysed(self):
        c = self.photo(10)
        views._brain_outcome(c.pk, "prix : photo reconnue « X » mais seulement à 70%")
        self.tick(200)
        self.delayed_price_autoreply.assert_not_called()


class _NowThread:
    def __init__(self, target=None, **kw):
        self.target = target

    def start(self):
        self.target()


@override_settings(CACHES=LOCMEM)
class PriceWorkerTraceTest(TestCase):
    """The real price worker, run in line, when the send or the analysis fails."""

    def setUp(self):
        cache.clear()
        self.c = MessengerConversation.objects.create(
            page_id="page-test", sender_id="s1",
            messages=[{"from": "user", "text": "Prix", "mid": "m1",
                       "images": ["https://x/p.jpg"],
                       "ts": str(int((time.time() - 600) * 1000))}])
        for p in (mock.patch("threading.Thread", _NowThread),
                  mock.patch("time.sleep"),
                  mock.patch.object(views, "_price_only_enabled", return_value=True),
                  mock.patch.object(views, "_human_replied_live", return_value=False)):
            p.start()
            self.addCleanup(p.stop)

    def run_worker(self, sent=True, crash=False):
        trace = {"resolved_by": "fingerprint", "reply": "VESTE 99 Dt + 7 dt livraison",
                 "identified_product": ""}
        kw = {"side_effect": ValueError("boom")} if crash else {"return_value": trace}
        with mock.patch.object(views, "_price_agent_trace", **kw), \
                mock.patch.object(views, "_messenger_send_text",
                                  return_value=sent) as send:
            views._delayed_price_autoreply(self.c.pk, "page-test", "s1", "messenger")
        return send.call_count, str(cache.get("brain_out:%s" % self.c.pk) or "")

    def test_refused_send_can_be_retried_and_is_not_sent_twice(self):
        n, out = self.run_worker(sent=False)
        self.assertEqual(n, 1)
        self.assertIn(views._PHOTO_FAIL_MARK, out)
        n, out = self.run_worker(sent=True)
        self.assertEqual(n, 1)
        self.assertIn("prix envoyé", out)
        n, _ = self.run_worker(sent=True)
        self.assertEqual(n, 0)

    def test_crash_leaves_a_trace(self):
        n, out = self.run_worker(crash=True)
        self.assertEqual(n, 0)
        self.assertIn(views._PHOTO_FAIL_MARK, out)
