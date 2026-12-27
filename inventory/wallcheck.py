"""🔎 Hourly WALL CHECK by a cloud Claude agent (owner 2026-12-27: « do the
wall check every hour and send me the report on my phone without my PC »).

  GET  /api/wallcheck/feed/    (header X-Wallcheck-Key)  → waiting chats, read-only,
       phones masked, links removed, each with luna's own note + last messages.
  POST /api/wallcheck/report/  (same key)  → saves the report (same JSON shape as
       luna_audits/make_report.py) and sends the owner a Telegram message with
       a short summary + the link to the page.
  /wall-check/                 (superuser)  → list of reports + « 🔑 clé » setup.
  /wall-check/<stamp>/         (superuser)  → one report (chat bubbles + fixes).

The key lives in the app config (WALLCHECK_KEY, encrypted). It can only READ
the waiting chats and POST a report — nothing is ever sent to a customer.
"""
import copy
import hmac
import html
import json
import re
import secrets

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse, QueryDict
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

KEY_NAME = "WALLCHECK_KEY"
REPORT_PREFIX = "wallcheck:report:"
REPORTED_KEY = "wallcheck:reported"
KEEP_REPORTS = 60

_PHONE_RE = re.compile(r"(?<!\d)(?:\+?216\s?)?\d{2}\s?\d{3}\s?\d{3}(?!\d)")
_URL_RE = re.compile(r"https?://\S+")
_META_NOTE_RE = re.compile(
    r"a répondu à une|a répondu à votre message|Dites-nous comment|prospect|"
    r"a transféré", re.I)


def _mask(s, n=300):
    s = _URL_RE.sub("", str(s or ""))
    s = _PHONE_RE.sub("########", s)
    return " ".join(s.split())[:n]


def _key_ok(request):
    from .models import get_setting
    k = (get_setting(KEY_NAME, "") or "").strip()
    got = (request.headers.get("X-Wallcheck-Key") or "").strip()
    return len(k) >= 24 and bool(got) and hmac.compare_digest(k, got)


def _as_superuser(request, params):
    """A copy of the request seen as the owner (superuser) with these GET params,
    to reuse the wall's own read-only views. Never saved, never sent."""
    from django.contrib.auth import get_user_model
    su = (get_user_model().objects.filter(is_superuser=True, is_active=True)
          .order_by("id").first())
    if su is None:
        return None
    sub = copy.copy(request)
    sub.user = su
    q = QueryDict(mutable=True)
    for k, v in params.items():
        q[k] = str(v)
    sub.GET = q
    sub.method = "GET"
    return sub


def _clean_msgs(conv, last=10):
    out, ours, prev = [], set(), ""
    for m in (conv.get("messages") or []):
        if not isinstance(m, dict) or m.get("from") == "system":
            continue
        t = _mask(m.get("text"), 260)
        if _META_NOTE_RE.search(t):
            continue
        img = "📷 photo" if [u for u in (m.get("images") or []) if u and u != "local"] else ""
        if m.get("from") == "user":
            s = " ".join(x for x in (img, t) if x)
            if s:
                out.append(["c", s])
                prev = ""
            continue
        if not t:
            continue
        auto = any(m.get(k) for k in ("faq", "autoreply", "greeting", "bot",
                                      "addr_followup", "phonefix", "carousel"))
        if auto:
            ours.add(t)
            if t != prev:
                out.append(["l", t])
            prev = t
            continue
        if t in ours or t == prev:
            continue
        out.append(["t", t])
        prev = t
    return out[-last:]


def _last_customer_key(conv):
    """Identity of the customer's latest message (so a chat already reported is
    not reported again until he writes something new)."""
    for m in reversed(conv.get("messages") or []):
        if isinstance(m, dict) and m.get("from") == "user":
            return str(m.get("mid") or m.get("ts") or (m.get("text") or "")[:40])
    return ""


def _reported():
    from .models import AppKeyValue
    row = AppKeyValue.objects.filter(key=REPORTED_KEY).first()
    try:
        return json.loads(row.value) if row and row.value else {}
    except Exception:
        return {}


@csrf_exempt
def api_wallcheck_feed(request):
    """Waiting chats for the cloud agent. ?min_wait=10 (minutes) ?max=40."""
    if not _key_ok(request):
        return JsonResponse({"status": "error", "message": "clé invalide"}, status=403)
    from . import views as V
    try:
        min_wait = max(0, int(request.GET.get("min_wait") or 10))
    except ValueError:
        min_wait = 10
    try:
        cap = max(1, min(60, int(request.GET.get("max") or 40)))
    except ValueError:
        cap = 40
    sub = _as_superuser(request, {"waiting": 1, "days": 1})
    if sub is None:
        return JsonResponse({"status": "error", "message": "pas de superuser"}, status=500)
    try:
        wall = json.loads(V.api_conversations_live(sub).content.decode("utf-8"))
    except Exception as e:
        return JsonResponse({"status": "error", "message": "mur: %s" % str(e)[:150]}, status=500)
    rows = [r for r in (wall.get("rows") or []) if r.get("waiting")
            and (r.get("mins_ago") or 0) >= min_wait]
    rows.sort(key=lambda r: r.get("mins_ago") or 0)
    done = _reported()
    out = []
    for r in rows[:cap]:
        try:
            d = json.loads(V.api_debug_conv(_as_superuser(request, {"pk": r["id"]}))
                           .content.decode("utf-8")).get("conv") or {}
        except Exception:
            d = {}
        tp = d.get("test_product") or {}
        out.append({
            "id": r.get("id"),
            "customer": (str(d.get("sender_name") or r.get("name") or "").split(" ") or [""])[0][:30],
            "page": r.get("brand") or "",
            "ad": _mask(d.get("source_campaign_name") or r.get("ad") or "", 80),
            "waiting_min": r.get("mins_ago"),
            "wall_intent": r.get("intent") or "",
            "luna_note": _mask(d.get("luna_last_outcome"), 260),
            "identified_product": _mask(d.get("identified_offer"), 80),
            "test_product": _mask(tp.get("conv_test_product") if isinstance(tp, dict) else "", 80),
            "product_facts": _mask(d.get("product_facts"), 400),
            "customer_memory": _mask(d.get("customer_memory"), 400),
            "msgs": _clean_msgs(d) if d else [],
            "already_reported": done.get(str(r.get("id"))) == _last_customer_key(d),
        })
    openai = "OK"
    try:
        diag = json.loads(V.api_openai_diag(_as_superuser(request, {})).content.decode("utf-8"))
        if re.search(r"credit|insufficient_quota|429", json.dumps(diag), re.I):
            openai = "EMPTY"
    except Exception:
        pass
    return JsonResponse({"status": "ok", "now": timezone.localtime().strftime("%d/%m/%Y %H:%M"),
                         "waiting_total": len(rows), "openai": openai, "chats": out,
                         # the owner's answers to earlier fixes (✅ / ❌ / 💬 idea)
                         "owner_decisions": _decisions()[-40:]})


@csrf_exempt
def api_wallcheck_report(request):
    """Save the agent's report + Telegram the owner. Body = the make_report JSON
    shape + "conv_ids": [ids reported]. Empty problems → saved, no Telegram."""
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "POST"}, status=405)
    if not _key_ok(request):
        return JsonResponse({"status": "error", "message": "clé invalide"}, status=403)
    from .models import AppKeyValue
    from . import views as V
    try:
        data = json.loads((request.body or b"").decode("utf-8") or "{}")
    except Exception:
        return JsonResponse({"status": "error", "message": "JSON invalide"}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"status": "error", "message": "JSON invalide"}, status=400)
    # never store raw links / phone numbers, whatever the agent wrote
    for p in (data.get("problems") or []):
        if isinstance(p, dict):
            for k in ("customer", "page", "ad", "waiting", "wrong", "reply", "after"):
                if k in p:
                    p[k] = _mask(p.get(k), 1200)
            p["msgs"] = [[str(m[0])[:1], _mask(m[1], 400)] for m in (p.get("msgs") or [])
                         if isinstance(m, (list, tuple)) and len(m) >= 2]
    stamp = timezone.localtime().strftime("%Y%m%d%H%M%S")  # seconds: no overwrite
    _base, _i = stamp, 1
    while AppKeyValue.objects.filter(key=REPORT_PREFIX + stamp).exists():
        _i += 1
        stamp = "%s-%d" % (_base, _i)
    AppKeyValue.objects.update_or_create(
        key=REPORT_PREFIX + stamp, defaults={"value": json.dumps(data, ensure_ascii=False)[:900000]})
    # keep the last KEEP_REPORTS
    old = list(AppKeyValue.objects.filter(key__startswith=REPORT_PREFIX)
               .order_by("-key").values_list("id", flat=True)[KEEP_REPORTS:])
    if old:
        AppKeyValue.objects.filter(id__in=old).delete()
    # remember what was reported (per chat: the customer's latest message)
    done = _reported()
    sub_ok = _as_superuser(request, {})
    for cid in (data.get("conv_ids") or [])[:100]:
        try:
            d = json.loads(V.api_debug_conv(_as_superuser(request, {"pk": int(cid)}))
                           .content.decode("utf-8")).get("conv") or {}
            done[str(int(cid))] = _last_customer_key(d)
        except Exception:
            continue
    if len(done) > 800:
        done = dict(list(done.items())[-500:])
    AppKeyValue.objects.update_or_create(key=REPORTED_KEY,
                                         defaults={"value": json.dumps(done)})
    probs = [p for p in (data.get("problems") or []) if isinstance(p, dict)]
    sent = False
    if probs and sub_ok is not None:
        try:
            sent = _telegram_one_by_one(data, probs, stamp)
        except Exception:
            sent = False
    return JsonResponse({"status": "ok", "stamp": stamp, "telegram": sent,
                         "problems": len(probs)})


# ------------------------------------------- Telegram, one chat per message
# Owner 2026-12-27: « like the ads, one by one: the conv, the picture, the fix,
# and I say fix or not or suggest another thing ». Buttons are signed LINKS
# (no bot webhook needed): tapping one records the owner's decision.
SITE = "https://app.barats.tn"
DECISIONS_KEY = "wallcheck:decisions"
MAX_ITEMS = 10          # per run; the rest stays on the report page
_CHOICES = {"fix": "✅ Fix", "no": "❌ Non", "idea": "💬 Autre idée"}


def _sign(stamp, n, choice):
    from django.conf import settings
    msg = ("%s:%s:%s" % (stamp, n, choice)).encode()
    return hmac.new(settings.SECRET_KEY.encode(), msg, "sha256").hexdigest()[:20]


def _decision_url(stamp, n, choice):
    return "%s/wall-check/d/%s/%s/%s/%s/" % (SITE, stamp, n, choice, _sign(stamp, n, choice))


def _tg_api(method, params):
    import urllib.request
    from . import views as V
    token = V._cfg("TELEGRAM_BOT_TOKEN", "")
    chat_ids = [c.strip() for c in (V._cfg("TELEGRAM_CHAT_ID", "") or "").split(",") if c.strip()]
    if not token or not chat_ids:
        return False
    ok_any = False
    for cid in chat_ids:
        body = dict(params, chat_id=cid)
        req = urllib.request.Request(
            "https://api.telegram.org/bot%s/%s" % (token, method),
            data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                ok_any = bool(json.loads(r.read().decode()).get("ok")) or ok_any
        except Exception:
            continue
    return ok_any


def _customer_photo_url(conv_id):
    """The customer's newest photo in that chat (Meta link, sent straight to
    Telegram — never stored in the report)."""
    from .models import MessengerConversation
    from . import views as V
    try:
        c = MessengerConversation.objects.filter(pk=int(conv_id)).first()
        if c is None:
            return ""
        _l, urls = V._capture_images_for_conv(c)
        return (urls or [""])[0]
    except Exception:
        return ""


def _kb(stamp, n):
    return {"inline_keyboard": [[{"text": lbl, "callback_data": "wc:%s:%s:%s" % (stamp, n, ch)}
                                 for ch, lbl in _CHOICES.items()]]}


def _owner_chats():
    from . import views as V
    return {c.strip() for c in (V._cfg("TELEGRAM_CHAT_ID", "") or "").split(",") if c.strip()}


def _ensure_callbacks_on():
    """The bot's webhook (Salma's, /webhooks/telegram/) must also receive button
    taps. Re-registers it with callback_query added — same URL, same secret."""
    try:
        from . import salma_telegram as S
        info = S.api("getWebhookInfo", {}).get("result") or {}
        url = info.get("url") or ""
        if not url.endswith("/webhooks/telegram/"):
            return False
        allowed = info.get("allowed_updates") or ["message"]
        if "callback_query" in allowed:
            return True
        return bool(S.api("setWebhook", {
            "url": url, "secret_token": S._sign("webhook"),
            "allowed_updates": sorted(set(allowed) | {"message", "callback_query"})}).get("ok"))
    except Exception:
        return False


def handle_callback(cq):
    """A tap on ✅ / ❌ / 💬 (called from the bot webhook). True if it was ours."""
    from . import salma_telegram as S
    data = str((cq or {}).get("data") or "")
    if not data.startswith("wc:"):
        return False
    msg = cq.get("message") or {}
    chat = str((msg.get("chat") or {}).get("id") or "")
    try:
        _p, stamp, n, choice = data.split(":", 3)
    except ValueError:
        return True
    if chat not in _owner_chats() or choice not in _CHOICES:
        S.api("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "—"})
        return True
    if choice == "idea":
        S.api("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "💬 Écrivez votre idée"})
        out = S.api("sendMessage", {
            "chat_id": chat, "text": "💬 Votre idée pour le fix %s ? Répondez à ce message." % n,
            "reply_markup": {"force_reply": True, "input_field_placeholder": "Votre idée…"}})
        mid = ((out or {}).get("result") or {}).get("message_id")
        if mid:
            from django.core.cache import cache
            cache.set("wc_idea:%s:%s" % (chat, mid), {"stamp": stamp, "n": n,
                      "item": msg.get("message_id")}, 7 * 86400)
        return True
    _save_decision(stamp, n, choice)
    S.api("answerCallbackQuery", {"callback_query_id": cq.get("id"),
                                  "text": "✅ Fix %s noté" % n if choice == "fix" else "❌ Noté"})
    S.api("editMessageReplyMarkup", {"chat_id": chat, "message_id": msg.get("message_id"),
                                     "reply_markup": {"inline_keyboard": [[{
                                         "text": ("✅ Fix choisi — modifier ?" if choice == "fix"
                                                  else "❌ Non choisi — modifier ?"),
                                         "callback_data": "wc:%s:%s:reopen" % (stamp, n)}]]}})
    return True


def handle_reopen(cq):
    """« modifier ? » under a chosen answer -> the 3 buttons again."""
    from . import salma_telegram as S
    data = str((cq or {}).get("data") or "")
    if not (data.startswith("wc:") and data.endswith(":reopen")):
        return False
    msg = cq.get("message") or {}
    chat = str((msg.get("chat") or {}).get("id") or "")
    if chat in _owner_chats():
        _p, stamp, n, _c = data.split(":", 3)
        S.api("editMessageReplyMarkup", {"chat_id": chat, "message_id": msg.get("message_id"),
                                         "reply_markup": _kb(stamp, n)})
    S.api("answerCallbackQuery", {"callback_query_id": cq.get("id")})
    return True


def handle_idea_reply(msg):
    """The owner's reply to « 💬 Votre idée pour le fix N ? ». True if it was one."""
    from django.core.cache import cache
    from . import salma_telegram as S
    rt = (msg or {}).get("reply_to_message") or {}
    chat = str(((msg or {}).get("chat") or {}).get("id") or "")
    if not rt or chat not in _owner_chats():
        return False
    key = "wc_idea:%s:%s" % (chat, rt.get("message_id"))
    ctx = cache.get(key)
    if not ctx:
        return False
    idea = " ".join(str(msg.get("text") or "").split())[:1000]
    if not idea:
        return True
    _save_decision(ctx["stamp"], ctx["n"], "idea", idea)
    cache.delete(key)
    S.api("sendMessage", {"chat_id": chat, "text": "💬 Noté pour le fix %s : « %s »" % (ctx["n"], idea[:200]),
                          "reply_to_message_id": ctx.get("item")})
    if ctx.get("item"):
        S.api("editMessageReplyMarkup", {"chat_id": chat, "message_id": ctx["item"],
                                         "reply_markup": {"inline_keyboard": [[{
                                             "text": "💬 Idée envoyée — modifier ?",
                                             "callback_data": "wc:%s:%s:reopen" % (ctx["stamp"], ctx["n"])}]]}})
    return True


def _telegram_one_by_one(data, probs, stamp):
    _ensure_callbacks_on()
    fixes = {f.get("n"): f for f in (data.get("fixes") or []) if isinstance(f, dict)}
    who = {"c": "👤", "l": "🤖", "t": "🧑"}
    head = "🔎 Wall check %s — %d conversation(s)\n%s" % (
        timezone.localtime().strftime("%d/%m %H:%M"), len(probs), _mask(data.get("summary"), 300))
    ok_any = _tg_api("sendMessage", {"text": head, "disable_web_page_preview": True,
                                     "reply_markup": {"inline_keyboard": [[{
                                         "text": "📄 Rapport complet",
                                         "url": "%s/wall-check/%s/" % (SITE, stamp)}]]}})
    for i, p in enumerate(probs[:MAX_ITEMS], 1):
        f = fixes.get(p.get("fix"), {})
        n = p.get("fix") if p.get("fix") is not None else 0
        lines = ["%d/%d — %s · %s%s" % (i, min(len(probs), MAX_ITEMS), _mask(p.get("customer"), 40),
                                        _mask(p.get("page"), 40),
                                        (" · ⏱ " + _mask(p.get("waiting"), 20)) if p.get("waiting") else "")]
        if p.get("ad"):
            lines.append("📣 " + _mask(p["ad"], 80))
        lines.append("")
        for m in (p.get("msgs") or [])[-8:]:
            if isinstance(m, (list, tuple)) and len(m) >= 2:
                lines.append("%s %s" % (who.get(m[0], "👤"), _mask(m[1], 220)))
        if p.get("wrong"):
            lines += ["", "❌ " + _mask(p["wrong"], 400)]
        if f.get("title") or f.get("how"):
            lines += ["", "🔧 Fix %s : %s" % (n, _mask(f.get("title"), 160))]
            if f.get("how"):
                lines.append(_mask(f.get("how"), 400))
        if p.get("reply"):
            lines += ["", "✍️ À répondre : " + _mask(p["reply"], 400)]
        text = "\n".join(lines)[:4000]
        # real Telegram buttons (owner 2026-12-27: « the fix button must not send
        # me to app.barats.tn ») — the tap comes back through the bot's webhook
        kb = _kb(stamp, n)
        photo = _customer_photo_url(p.get("conv_id")) if p.get("conv_id") else ""
        if photo:
            # the photo first (caption max 1024), then the text with the buttons
            _tg_api("sendPhoto", {"photo": photo, "caption": "%d/%d — photo du client" % (
                i, min(len(probs), MAX_ITEMS))})
        ok_any = _tg_api("sendMessage", {"text": text, "disable_web_page_preview": True,
                                         "reply_markup": kb}) or ok_any
    return ok_any


def _decisions():
    from .models import AppKeyValue
    row = AppKeyValue.objects.filter(key=DECISIONS_KEY).first()
    try:
        return json.loads(row.value) if row and row.value else []
    except Exception:
        return []


def _save_decision(stamp, n, choice, idea=""):
    from .models import AppKeyValue
    data = {}
    row = AppKeyValue.objects.filter(key=REPORT_PREFIX + stamp).first()
    try:
        data = json.loads(row.value) if row else {}
    except Exception:
        data = {}
    fx = next((f for f in (data.get("fixes") or []) if str(f.get("n")) == str(n)), {})
    ds = [d for d in _decisions() if not (d.get("stamp") == stamp and str(d.get("n")) == str(n))]
    ds.append({"stamp": stamp, "n": n, "choice": choice, "idea": idea[:1000],
               "title": fx.get("title", ""), "how": fx.get("how", ""),
               "at": timezone.localtime().strftime("%d/%m/%Y %H:%M"), "done": False})
    AppKeyValue.objects.update_or_create(key=DECISIONS_KEY,
                                         defaults={"value": json.dumps(ds[-300:], ensure_ascii=False)})
    return fx


@csrf_exempt
def wallcheck_decide(request, stamp, n, choice, sig):
    """Tapped from a Telegram button (signed link, no login needed)."""
    if choice not in _CHOICES or not hmac.compare_digest(_sign(stamp, n, choice), sig):
        return HttpResponse("Lien invalide.", status=403)
    page = ('<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><title>Wall check</title><style>%s'
            '</style></head><body><div class="wrap">%s</div></body></html>')
    if choice == "idea" and request.method != "POST":
        return HttpResponse(page % (CSS, (
            '<h1>💬 Autre idée — fix %s</h1><form method="post"><textarea name="idea" rows="6" '
            'style="width:100%%;font:inherit;padding:10px;border-radius:10px" placeholder="Votre '
            'idée pour ce problème…" required></textarea><p><button class="btn">Envoyer</button>'
            '</p></form>') % _e(n)))
    idea = (request.POST.get("idea") or "").strip() if choice == "idea" else ""
    fx = _save_decision(stamp, n, choice, idea)
    msg = {"fix": "✅ Noté : <b>fix %s</b> sera fait par Claude." % _e(n),
           "no": "❌ Noté : on ne fait pas le fix %s." % _e(n),
           "idea": "💬 Noté : votre idée pour le fix %s est enregistrée." % _e(n)}[choice]
    return HttpResponse(page % (CSS, "<h1>%s</h1><p>%s</p><p><a href='/wall-check/'>Voir tous les "
                                     "rapports</a></p>" % (msg, _e(fx.get("title", "")))))


# ----------------------------------------------------------------- pages
CSS = """
:root{--bg:#f6f4ef;--card:#fff;--ink:#1d1c1a;--muted:#77736b;--line:#e6e1d6;
--cust:#eceae4;--luna:#ece4ff;--lunaInk:#3b2a7a;--team:#dff0ff;--teamInk:#0b4a7a;
--bad:#b42318;--badBg:#fdecea;--fix:#0b6b3a;--fixBg:#e7f6ee;--rep:#7a4b00;--repBg:#fff4de;--acc:#5b3fd6}
@media (prefers-color-scheme:dark){:root{--bg:#121211;--card:#1c1b19;--ink:#efece6;--muted:#a19c92;
--line:#2e2c28;--cust:#2a2926;--luna:#2c2547;--lunaInk:#d7ccff;--team:#16324a;--teamInk:#bfe0ff;
--bad:#ff8a80;--badBg:#3a1c1a;--fix:#7fe0a8;--fixBg:#16301f;--rep:#ffd27a;--repBg:#33280f;--acc:#a996ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;padding:20px max(16px,env(safe-area-inset-left))}
.wrap{max-width:1000px;margin:0 auto}h1{font-size:22px;margin:0 0 4px}a{color:var(--acc)}
.sum{color:var(--muted);margin-bottom:14px}.credit{display:inline-block;padding:3px 10px;border-radius:20px;
font-weight:600;font-size:12px;margin-bottom:14px}.ok{background:var(--fixBg);color:var(--fix)}
.empty{background:var(--badBg);color:var(--bad)}
.toc{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px 16px;margin-bottom:22px}
.toc a{text-decoration:none}.toc li{margin:4px 0}
.fixhead{font-size:17px;margin:26px 0 8px;padding-top:6px;border-top:2px solid var(--line)}
.fixhead .n{display:inline-block;background:var(--acc);color:#fff;border-radius:8px;padding:1px 9px;margin-right:6px}
.fixhow{background:var(--fixBg);color:var(--fix);border-radius:10px;padding:8px 12px;margin-bottom:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px;margin-bottom:14px}
.who{font-weight:650}.meta{color:var(--muted);font-size:12px;margin-bottom:10px}
.chat{display:flex;flex-direction:column;gap:5px;background:var(--bg);border-radius:12px;padding:10px;margin-bottom:10px}
.b{max-width:78%;padding:7px 11px;border-radius:16px;white-space:pre-wrap;word-wrap:break-word}
.c{align-self:flex-start;background:var(--cust);border-bottom-left-radius:4px}
.l{align-self:flex-end;background:var(--luna);color:var(--lunaInk);border-bottom-right-radius:4px}
.t{align-self:flex-end;background:var(--team);color:var(--teamInk);border-bottom-right-radius:4px}
.tag{display:block;font-size:10px;opacity:.7;margin-bottom:1px}
.box{border-radius:10px;padding:8px 12px;margin-top:6px}.wrong{background:var(--badBg);color:var(--bad)}
.reply{background:var(--repBg);color:var(--rep)}.after{background:var(--fixBg);color:var(--fix)}
.box b{display:block;font-size:11px;text-transform:uppercase;letter-spacing:.04em;margin-bottom:2px;opacity:.85}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(320px,100%),1fr));gap:14px}
.row{display:flex;justify-content:space-between;gap:10px;padding:9px 0;border-top:1px solid var(--line)}
.btn{background:var(--acc);color:#fff;border:0;border-radius:10px;padding:9px 14px;font-weight:600;cursor:pointer}
code{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px;display:block;word-break:break-all;user-select:all}
"""


def _e(s):
    return html.escape(str(s or ""))


def render_report(data):
    fixes = {f.get("n"): f for f in (data.get("fixes") or []) if isinstance(f, dict)}
    probs = [p for p in (data.get("problems") or []) if isinstance(p, dict)]
    out = ['<!doctype html><html><head><meta charset="utf-8">'
           '<meta name="viewport" content="width=device-width,initial-scale=1">'
           '<title>%s</title><style>%s</style></head><body><div class="wrap">'
           % (_e(data.get("title") or "Wall check"), CSS),
           '<p><a href="/wall-check/">← tous les rapports</a></p>',
           "<h1>%s</h1>" % _e(data.get("title") or "Wall check")]
    cr = str(data.get("openai") or "OK").upper()
    out.append('<div class="credit %s">OpenAI : %s</div>'
               % ("ok" if cr == "OK" else "empty",
                  "OK" if cr == "OK" else "VIDE — luna répond avec la sauvegarde faible"))
    out.append('<div class="sum">%s</div>' % _e(data.get("summary")))
    order = sorted({p.get("fix") for p in probs}, key=lambda x: (x is None, x or 0))
    if order:
        out.append('<div class="toc"><b>Corrections proposées</b> — dites à Claude « fix 1, 3… »'
                   '<ol style="margin:6px 0 0 18px;padding:0">')
        for n in order:
            cnt = sum(1 for p in probs if p.get("fix") == n)
            out.append('<li value="%s"><a href="#fix%s">%s</a> <span style="color:var(--muted)">'
                       '(%d chat%s)</span></li>' % (_e(n), _e(n), _e(fixes.get(n, {}).get("title")),
                                                    cnt, "s" if cnt > 1 else ""))
        out.append("</ol></div>")
    tags = {"c": "client", "l": "luna 🤖", "t": "équipe 🧑"}
    for n in order:
        f = fixes.get(n, {})
        out.append('<div class="fixhead" id="fix%s"><span class="n">%s</span>%s</div>'
                   % (_e(n), _e(n), _e(f.get("title"))))
        if f.get("how"):
            out.append('<div class="fixhow">🔧 <b>Correction :</b> %s</div>' % _e(f["how"]))
        out.append('<div class="grid">')
        for p in [p for p in probs if p.get("fix") == n]:
            out.append('<div class="card"><div class="who">%s</div><div class="meta">%s%s%s</div>'
                       % (_e(p.get("customer")), _e(p.get("page")),
                          (" · 📣 " + _e(p["ad"])) if p.get("ad") else "",
                          (" · ⏱ " + _e(p["waiting"])) if p.get("waiting") else ""))
            out.append('<div class="chat">%s</div>' % "".join(
                '<div class="b %s"><span class="tag">%s</span>%s</div>'
                % (m[0] if m[0] in tags else "c", tags.get(m[0], ""), _e(m[1]))
                for m in (p.get("msgs") or []) if isinstance(m, (list, tuple)) and len(m) >= 2))
            if p.get("wrong"):
                out.append('<div class="box wrong"><b>Ce qui ne va pas</b>%s</div>' % _e(p["wrong"]))
            if p.get("reply"):
                out.append('<div class="box reply"><b>À répondre maintenant</b>%s</div>' % _e(p["reply"]))
            out.append("</div>")
        out.append("</div>")
    if not probs:
        out.append("<p>✅ Rien à signaler.</p>")
    out.append("</div></body></html>")
    return "\n".join(out)


@login_required(login_url="/login/")
def wallcheck_page(request, stamp=None):
    if not request.user.is_superuser:
        return redirect("home")
    from .models import AppKeyValue, get_setting, set_setting
    if stamp:
        row = AppKeyValue.objects.filter(key=REPORT_PREFIX + str(stamp)).first()
        if not row:
            return HttpResponse("Rapport introuvable.", status=404)
        try:
            data = json.loads(row.value)
        except Exception:
            data = {}
        return HttpResponse(render_report(data))
    new_key = ""
    if request.method == "POST" and request.POST.get("action") == "newkey":
        new_key = secrets.token_urlsafe(32)
        set_setting(KEY_NAME, new_key)
    has_key = bool(get_setting(KEY_NAME, ""))
    rows = list(AppKeyValue.objects.filter(key__startswith=REPORT_PREFIX).order_by("-key")[:KEEP_REPORTS])
    from django.middleware.csrf import get_token
    out = ['<!doctype html><html><head><meta charset="utf-8">'
           '<meta name="viewport" content="width=device-width,initial-scale=1">'
           '<title>🔎 Wall check</title><style>%s</style></head><body><div class="wrap">' % CSS,
           '<p><a href="/">🏠 Accueil</a></p><h1>🔎 Wall check</h1>',
           '<div class="sum">Claude lit le mur chaque heure (dans le cloud) et vous envoie un '
           'message Telegram seulement s\'il y a un problème.</div>']
    out.append('<div class="card"><b>🔑 Clé d\'accès pour Claude</b><div class="meta">%s</div>'
               % ("Une clé est enregistrée." if has_key else "Aucune clé — Claude ne peut pas lire le mur."))
    if new_key:
        out.append('<p>Nouvelle clé (affichée <b>une seule fois</b>) — copiez-la dans les variables '
                   'de l\'environnement cloud de Claude sous le nom <b>WALLCHECK_KEY</b> :</p>'
                   '<code>%s</code>' % _e(new_key))
    out.append('<form method="post" style="margin-top:10px"><input type="hidden" '
               'name="csrfmiddlewaretoken" value="%s"><input type="hidden" name="action" '
               'value="newkey"><button class="btn" onclick="return confirm(\'Créer une nouvelle '
               'clé ? L\\\'ancienne ne marchera plus.\')">%s</button></form></div>'
               % (_e(get_token(request)), "Remplacer la clé" if has_key else "Créer la clé"))
    ds = list(reversed(_decisions()))[:30]
    out.append('<div class="card"><b>Vos réponses aux fixes</b>')
    for d in ds:
        out.append('<div class="row"><span>%s — fix %s : %s%s</span><span>%s</span></div>'
                   % (_e(d.get("at")), _e(d.get("n")), _e(d.get("title")),
                      (" — « %s »" % _e(d.get("idea"))) if d.get("idea") else "",
                      _e(_CHOICES.get(d.get("choice"), d.get("choice")))
                      + (" · fait" if d.get("done") else "")))
    if not ds:
        out.append('<div class="meta">Aucune réponse pour l\'instant.</div>')
    out.append('</div>')
    out.append('<div class="card"><b>Rapports</b>')
    for r in rows:
        st = r.key[len(REPORT_PREFIX):]
        try:
            d = json.loads(r.value)
        except Exception:
            d = {}
        n = len(d.get("problems") or [])
        lbl = "%s/%s %s:%s" % (st[6:8], st[4:6], st[8:10], st[10:12]) if len(st) >= 12 else st
        out.append('<div class="row"><a href="/wall-check/%s/">%s</a><span>%s</span></div>'
                   % (_e(st), _e(lbl), ("%d problème(s)" % n) if n else "✅ rien"))
    if not rows:
        out.append('<div class="meta">Aucun rapport pour l\'instant.</div>')
    out.append("</div></div></body></html>")
    return HttpResponse("\n".join(out))
