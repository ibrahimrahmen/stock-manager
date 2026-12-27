"""Salma on Telegram (owner, 2026-12-20: « i dont want to write, i want it automatic »).

WhatsApp drops free messages to anyone who has not written in the last 24h.
Telegram has no such rule: each person presses Start once, with a personal
single-use link, and from then on Salma's messages go there by themselves.

A person is always identified by their WhatsApp number (the config list). Once
linked, their address becomes "tg:<chat id>", which ai_office._wa_send delivers
here, so every Salma feature works the same on both channels.
"""
import hashlib
import hmac
import html
import json
import re
import threading
import urllib.error
import urllib.request

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

LINKS_KEY = "SALMA_TELEGRAM_LINKS"      # {"216XXXXXXXX": "<chat id>"}


def _sign(text):
    return hmac.new(settings.SECRET_KEY.encode(), ("salma-telegram:" + text).encode(),
                    hashlib.sha256).hexdigest()[:40]


def links():
    from .views import _cfg
    try:
        return dict(json.loads(_cfg(LINKS_KEY, "") or "{}"))
    except ValueError:
        return {}


def dest(number):
    """Where to write to this person: Telegram once linked, else WhatsApp."""
    chat = links().get(number)
    return f"tg:{chat}" if chat else number


def person(address):
    """The person (WhatsApp number) behind an address; "" for an unknown chat."""
    if not str(address).startswith("tg:"):
        return address
    chat = address[3:]
    return next((n for n, c in links().items() if c == chat), "")


def api(method, params, token_key="TELEGRAM_BOT_TOKEN"):
    """Call the Telegram Bot API. Returns its JSON; never raises or shows the token.
    token_key picks the bot (Salma, or the Ads Manager)."""
    from .views import _cfg
    token = _cfg(token_key, "").strip()
    if not token:
        return {"ok": False, "description": token_key + " manquant"}
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 data=json.dumps(params).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"ok": False, "description": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "description": type(e).__name__}


def _html(text):
    """WhatsApp *bold* -> Telegram HTML, everything else shown as is."""
    return re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", html.escape(text, quote=False))


def send(payload):
    """Deliver a WhatsApp-style payload (text or image) on Telegram. Returns a
    message id "tg:<chat>:<id>" (so a reply to it can be recognised) or False."""
    from .ai_office import _wa_log
    chat = payload["to"][3:]
    if payload["type"] == "image":
        out = api("sendPhoto", {"chat_id": chat, "photo": payload["image"]["link"], "parse_mode": "HTML",
                                "caption": _html(payload["image"].get("caption", "")[:1000])})
    else:
        out = api("sendMessage", {"chat_id": chat, "text": _html(payload["text"]["body"][:4000]),
                                  "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}})
    _wa_log(payload, 200 if out.get("ok") else out.get("error_code", 0), str(out.get("description", ""))[:200])
    return f"tg:{chat}:{out['result']['message_id']}" if out.get("ok") else False


def setup():
    """Plug the bot into the app and return each person's private Start link."""
    from .ai_office import _wa_base_url, salma_numbers
    me = api("getMe", {})
    if not me.get("ok"):
        return {"error": me.get("description")}
    url = _wa_base_url() + "/webhooks/telegram/"
    current = (api("getWebhookInfo", {}).get("result") or {}).get("url", "")
    if current and current != url:
        return {"error": "Ce bot est déjà branché ailleurs", "bot": me["result"]["username"]}
    hook = api("setWebhook", {"url": url, "secret_token": _sign("webhook"),
                              "allowed_updates": ["message", "callback_query"]})  # + wall check buttons
    if not hook.get("ok"):
        return {"error": hook.get("description")}
    done, bot = links(), me["result"]["username"]
    info = api("getWebhookInfo", {}).get("result") or {}
    return {"bot": bot, "delivery": {k: info.get(k) for k in (
                "url", "pending_update_count", "last_error_date", "last_error_message",
                "allowed_updates", "ip_address")},
            "people": {n: "connecté" if n in done else f"https://t.me/{bot}?start={_sign(n)}"
                                   for n in sorted(salma_numbers())}}


def _seen(chat, text, outcome):
    """Last 20 messages the bot received (chat end + outcome) for the owner's check."""
    from django.core.cache import cache
    log = cache.get("salma_tg_seen") or []
    log.append({"chat": str(chat)[-4:], "text": text[:12], "outcome": outcome})
    cache.set("salma_tg_seen", log[-20:], 3 * 86400)


def _join(chat, code):
    """Someone opened their link. A link works once, for one person. Returns
    what happened."""
    from .ai_office import salma_numbers, salma_photo_number
    from .models import set_setting
    number = next((n for n in salma_numbers() if hmac.compare_digest(_sign(n), code)), "")
    known = links()
    if not number:
        return "code inconnu"
    if known.get(number, chat) != chat:
        return "lien déjà utilisé"
    known[number] = chat
    set_setting(LINKS_KEY, json.dumps(known))
    lines = ["✅ *C'est connecté !* Je suis Salma.", "", "Vous n'avez rien à faire, je vous écris ici :",
             "📣 chaque jour à 19h : les pubs en rouge", "⚠️ dès qu'un produit devient urgent : l'alerte stock"]
    if number == salma_photo_number():
        lines.append("📷 les photos clients non reconnues")
    lines += ["", "Et si vous voulez : écrivez *stock*, *pubs* ou le nom d'un produit."]
    send({"to": f"tg:{chat}", "type": "text", "text": {"body": "\n".join(lines)}})
    return "connecté"


@csrf_exempt
def webhook(request):
    """Messages written to the bot. Only Telegram knows the secret header; only
    people who joined with their own link get answers."""
    if not hmac.compare_digest(request.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode(),
                               _sign("webhook").encode()):
        return HttpResponse(status=403)
    from django.core.cache import cache
    from . import ai_office
    try:
        update = json.loads(request.body)
        # 🔎 wall check buttons ✅ / ❌ / 💬 (owner 2026-12-27) — taps on its
        # messages, and the owner's reply to « 💬 Votre idée ? »
        cq = update.get("callback_query")
        if cq:
            from . import wallcheck
            if cache.add(f"tg_seen:{update['update_id']}", 1, 86400):
                wallcheck.handle_reopen(cq) or wallcheck.handle_callback(cq)
            return JsonResponse({"ok": True})
        msg = update.get("message") or {}
        if msg.get("reply_to_message"):
            from . import wallcheck
            if wallcheck.handle_idea_reply(msg):
                return JsonResponse({"ok": True})
        chat, text = msg.get("chat") or {}, (msg.get("text") or "").strip()
        if chat.get("type") == "private" and text and cache.add(f"tg_seen:{update['update_id']}", 1, 86400):
            chat_id = str(chat["id"])
            code = re.search(r"\b[0-9a-f]{40}\b", text)      # "/start <code>", or the code pasted
            if person(f"tg:{chat_id}") in ai_office.salma_numbers() and not code:
                _seen(chat_id, text, "message")
                quoted = (msg.get("reply_to_message") or {}).get("message_id")
                threading.Thread(target=ai_office.whatsapp_reply, daemon=True,
                                 args=(f"tg:{chat_id}", text) + ((f"tg:{chat_id}:{quoted}",) if quoted else ())
                                 ).start()
            else:
                outcome = _join(chat_id, code.group(0)) if code else "sans code"
                _seen(chat_id, text, outcome)
                if outcome != "connecté":
                    send({"to": f"tg:{chat_id}", "type": "text", "text": {"body": (
                        "Ce lien a déjà été utilisé par quelqu'un d'autre." if outcome == "lien déjà utilisé"
                        else "Bonjour ! Pour me connecter, ouvrez votre lien personnel reçu du patron, "
                             "puis appuyez sur Démarrer (Start).")}})
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return JsonResponse({"ok": True})
