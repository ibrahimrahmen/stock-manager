"""Ads Manager — a second Telegram bot (owner, 2026-12-20).

Every evening at 19h it sends each ad in the red on /ads-offers/ as its own card:
spend, orders and cost per order for today, yesterday and the day before, plus
three buttons. Either of the two people may press them:
  ⛔ Arrêter   pause the campaign in Meta
  ✅ Laisser   leave it as it is
  ➖ Baisser   lower its daily budget by the DT amount the person then types
After a change the card says who did what, on both phones, with ↩️ Annuler.

Same principles as Salma on Telegram (salma_telegram.py): a person is their
WhatsApp number from Salma's list, joins once with a personal single-use link,
and only joined chats are listened to. Meta budgets are in the ad account's
currency (EUR, USD...) in cents; the DT the person types is converted with the
same META_ACCOUNT_RATES as the dashboard.
"""
import hmac
import json
import os
import re
import secrets
import threading
import urllib.parse
import urllib.request

from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import salma_telegram as tg

TOKEN_KEY = "ADS_TELEGRAM_BOT_TOKEN"
LINKS_KEY = "ADS_TELEGRAM_LINKS"
RED_CPO = 6                       # DT per order, the red of /ads-offers/
GREEN_CPO = 4                     # below this: the green of /ads-offers/
ALERT_TTL = 4 * 86400
WAIT_TTL = 15 * 60
ADS_WORDS = {"pub", "pubs", "ads", "publicité", "publicités", "publicite", "publicites"}


# ---------------------------------------------------------------- telegram ---
def _api(method, params):
    return tg.api(method, params, token_key=TOKEN_KEY)


def _sign(text):
    return tg._sign("ads:" + text)


def links():
    from .views import _cfg
    try:
        return dict(json.loads(_cfg(LINKS_KEY, "") or "{}"))
    except ValueError:
        return {}


def ready():
    from .views import _cfg
    return bool(_cfg(TOKEN_KEY, "").strip())


def linked(number):
    return ready() and number in links()


def _who(chat):
    return next((n for n, c in links().items() if c == str(chat)), "")


def _send(chat, text, buttons=None, force_reply=False):
    params = {"chat_id": chat, "text": tg._html(text)[:4000], "parse_mode": "HTML",
              "link_preview_options": {"is_disabled": True}}
    if buttons:
        params["reply_markup"] = {"inline_keyboard": buttons}
    elif force_reply:
        params["reply_markup"] = {"force_reply": True}
    out = _api("sendMessage", params)
    return out["result"]["message_id"] if out.get("ok") else None


def _edit(chat, message_id, text, buttons=None):
    _api("editMessageText", {"chat_id": chat, "message_id": message_id, "text": tg._html(text)[:4000],
                             "parse_mode": "HTML", "reply_markup": {"inline_keyboard": buttons or []}})


def _buttons(aid, state, kind="red"):
    if state == "open" and kind == "green":
        return [[{"text": "✅ Laisser", "callback_data": f"am:{aid}:keep"},
                 {"text": "➕ Augmenter", "callback_data": f"am:{aid}:raise"}]]
    if state == "open":
        return [[{"text": "⛔ Arrêter", "callback_data": f"am:{aid}:stop"},
                 {"text": "✅ Laisser", "callback_data": f"am:{aid}:keep"},
                 {"text": "➖ Baisser", "callback_data": f"am:{aid}:lower"}]]
    if state in ("stopped", "lowered", "raised"):
        return [[{"text": "↩️ Annuler", "callback_data": f"am:{aid}:undo"}]]
    return []


# -------------------------------------------------------------------- meta ---
def _meta_token(account):
    from .views import _cfg
    per = dict(p.strip().replace("act_", "").split(":", 1)
               for p in _cfg("META_AD_ACCOUNT_TOKENS", "").split(",") if ":" in p)
    return (per.get(account) or _cfg("META_ACCESS_TOKEN", "")).strip()


def _meta(method, path, account, data=None):
    """One Graph API call with that ad account's token. JSON, or {"error":...}."""
    token = _meta_token(account)
    url = f"https://graph.facebook.com/v21.0/{path}"
    body = None
    if method == "GET":
        url += ("&" if "?" in url else "?") + "access_token=" + urllib.parse.quote(token, safe="")
    else:
        body = urllib.parse.urlencode({**(data or {}), "access_token": token}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=body, method=method), timeout=25) as r:
            return json.loads(r.read())
    except Exception as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"error": {"message": type(e).__name__}}


def _rate(account):
    """DT for 1 unit of the account's currency (same setting as the dashboard)."""
    for pair in os.environ.get("META_ACCOUNT_RATES", "").split(","):
        parts = [p.strip() for p in pair.split(":")]
        if len(parts) >= 2 and parts[0].replace("act_", "") == account:
            try:
                return float(parts[-1]) or 1.0
            except ValueError:
                pass
    return 1.0


CURRENCIES = {"USD": ("dollars", "$"), "EUR": ("euros", "€"), "TND": ("dinars", "DT")}


def currency(account):
    """The ad account's currency code (USD, EUR...), asked to Meta once a day."""
    key = f"am_currency:{account}"
    code = cache.get(key)
    if not code:
        code = str(_meta("GET", f"act_{account}?fields=currency", account).get("currency") or "")
        if code:
            cache.set(key, code, 86400)
    return code or "USD"


def _money(units, code):
    """10 $ · 2,5 € · 30 DT (budgets are in the account's own currency)."""
    txt = f"{units:.2f}".rstrip("0").rstrip(".").replace(".", ",")
    return f"{txt} {CURRENCIES.get(code, (code, code))[1]}"


def budget(campaign_id, account):
    """Where the daily budget sits: {"level", "items": [[object id, cents]], "cents",
    "dt", "error"}. level = campaign | adsets | lifetime | none."""
    d = _meta("GET", f"{campaign_id}?fields=daily_budget,lifetime_budget,"
                     "adsets.limit(50){id,daily_budget,lifetime_budget,effective_status}", account)
    if d.get("error"):
        return {"level": "none", "items": [], "cents": 0, "dt": 0, "error": d["error"].get("message", "")}
    if d.get("daily_budget"):
        items, level = [[campaign_id, int(d["daily_budget"])]], "campaign"
    else:
        sets = [s for s in (d.get("adsets") or {}).get("data", []) if s.get("effective_status") == "ACTIVE"]
        items = [[s["id"], int(s["daily_budget"])] for s in sets if s.get("daily_budget")]
        level = "adsets" if items else ("lifetime" if d.get("lifetime_budget") or any(
            s.get("lifetime_budget") for s in sets) else "none")
    cents = sum(c for _i, c in items)
    return {"level": level, "items": items, "cents": cents, "dt": cents / 100 * _rate(account), "error": ""}


# ------------------------------------------------------------------- cards ---
def _dt(x):
    return f"{float(x):.1f}".replace(".", ",") + " DT"


def _day_line(label, r):
    if not r or (not r["spend"] and not r["orders"]):
        return f"{label} : —"
    n = r["orders"]
    cpo = f"{_dt(r['spend'] / n)}/cmd" if n else "0 cmd"
    return f"{label} : {_dt(r['spend'])} · {n} cmd · {cpo}" if n else f"{label} : {_dt(r['spend'])} · 0 cmd"


YESTERDAY_UNTIL = 8          # owner: « show yesterday until 8 am »


def before_cutover():
    """Before 8h the day has barely started: the figures shown are yesterday's."""
    return timezone.localtime().hour < YESTERDAY_UNTIL


def _label(d, today):
    return {0: "Aujourd'hui", 1: "Hier", 2: "Avant-hier"}.get((today - d).days, f"{d:%d/%m}")


def red_cards(today=None):
    """(day, [{campaign, account, name, text, days, budget}]) for the ads in the red
    on the most recent day Meta has figures for, or (None, None) when Meta gives
    nothing. Just after midnight the new day has no spend yet: the cards are then
    about yesterday (and say so) instead of a false « Meta ne répond pas »."""
    from .views import ads_day_rows
    asked = today
    today = today or timezone.localdate()
    yesterday = today - timedelta(days=1)
    for main in ((yesterday,) if asked is None and before_cutover() else (today, yesterday)):
        days = [main - timedelta(days=k) for k in (2, 1, 0)]     # main day last: the page keeps it
        by_day, ok = {}, False
        for d in days:
            ok, rows = ads_day_rows(d)
            by_day[d] = {r["ad"].id: r for r in rows}
        if ok:
            break
    else:
        return None, None
    order = [main, main - timedelta(days=1), main - timedelta(days=2)]
    red = [r for r in by_day[main].values()
           if (r["cpo"] and r["cpo"] > RED_CPO) or (not r["orders"] and r["spend"] > RED_CPO)]
    red.sort(key=lambda r: (r["orders"] > 0, -(r["spend"] / r["orders"] if r["orders"] else r["spend"])))
    # then the green ones (owner: « after the red ones, the green ones »), best first
    green = sorted((r for r in by_day[main].values() if r["orders"] and r["cpo"] and r["cpo"] < GREEN_CPO),
                   key=lambda r: r["cpo"])
    cards = []
    for r in red + green:
        kind = "red" if r in red else "green"
        ad = r["ad"]
        name = " ".join((ad.campaign_name or "").split())
        b = budget(ad.campaign_id, ad.account_id) if ad.campaign_id else {"level": "none", "dt": 0}
        lines = [f"{'🔴' if kind == 'red' else '🟢'} *{name}*"] + [_day_line(_label(d, today), by_day[d].get(ad.id)) for d in order]
        if b["level"] in ("campaign", "adsets"):
            lines.append(f"Budget : {_dt(b['dt'])}/jour")
        cards.append({"campaign": ad.campaign_id, "account": ad.account_id, "name": name, "kind": kind,
                      "text": "\n".join(lines),
                      "days": [{"label": _label(d, today), "spend": float(by_day[d][ad.id]["spend"])
                                if ad.id in by_day[d] else 0.0,
                                "orders": by_day[d][ad.id]["orders"] if ad.id in by_day[d] else 0}
                               for d in order],
                      "budget": b["dt"] if b["level"] in ("campaign", "adsets") else None})
    return main, cards


def send_cards(numbers, today=None):
    """Start today's red ads for these people: a header, then ONE card. The next
    card comes only once someone has answered this one (owner: « i have to
    interfere first with the one you send me »). Returns the numbers reached."""
    today, cards = red_cards(today)
    if cards is None:
        return []
    chats = {n: links()[n] for n in numbers if n in links()}
    reached = set()
    n_red = sum(1 for c in cards if c["kind"] == "red")
    n_green = len(cards) - n_red
    head = (f"📣 *Pubs – {today:%d/%m}* : 🔴 {n_red} en rouge · 🟢 {n_green} en vert" if cards
            else f"📣 *Pubs – {today:%d/%m}* : ni rouge ni vert.")
    for n, chat in chats.items():
        if _send(chat, head):
            reached.add(n)
    if cards and reached:
        qid = secrets.token_hex(4)
        cache.set("am_queue:" + qid, {"cards": cards, "chats": [chats[n] for n in sorted(reached)],
                                      "day": today.isoformat(), "total": len(cards)}, ALERT_TTL)
        _send_next(qid)
    return sorted(reached)


def _send_next(qid):
    """Send the next card of this batch, or say it's finished."""
    from datetime import date
    q = cache.get("am_queue:" + qid)
    if not q:
        return
    if not q["cards"]:
        last = q.get("last_by") or {}
        for chat in q["chats"]:
            if last and str(chat) != last["chat"]:
                _send(chat, f"✅ {last['who']} a terminé les pubs du jour.")
            else:
                _send(chat, "✅ C'est tout pour aujourd'hui.")
        cache.delete("am_queue:" + qid)
        return
    c = q["cards"].pop(0)
    kind = c.get("kind", "red")
    if kind == "green" and not q.get("green_started"):
        q["green_started"] = True
        for chat in q["chats"]:
            _send(chat, "🟢 *Maintenant les pubs en vert* : garder ou augmenter.")
    cache.set("am_queue:" + qid, q, ALERT_TTL)
    same = [x for x in q["cards"] if x.get("kind", "red") == kind]
    total = q.get("totals", {}).get(kind) or (len(same) + 1)
    q.setdefault("totals", {})[kind] = total
    cache.set("am_queue:" + qid, q, ALERT_TTL)
    c = {**c, "name_tag": f"{total - len(same)}/{total}"}
    aid = secrets.token_hex(4)
    try:
        png = render_card(c, date.fromisoformat(q["day"]))
    except Exception:
        png = None                                  # the text card still goes out
    msgs, photo = [], png
    for chat in q["chats"]:
        if png:
            sent = _send_photo(chat, photo, f"{c['name']}  ({c['name_tag']})", _buttons(aid, "open", kind))
            if sent:
                mid, photo = sent               # Telegram's id of the picture: no re-upload
                msgs.append([chat, mid])
                continue
        mid = _send(chat, f"{c['text']}\n({c['name_tag']})", _buttons(aid, "open", kind))
        if mid:
            msgs.append([chat, mid])
    if msgs:
        cache.set("am_alert:" + aid, {**{k: v for k, v in c.items() if k != "days"}, "msgs": msgs,
                                      "photo": bool(png), "state": "open", "undo": None,
                                      "queue": qid}, ALERT_TTL)
    else:
        _send_next(qid)                             # could not be sent at all: go on


def _answered(alert, chat="", who=""):
    """This card got its answer: send the next one, once. The first answer of the
    day's batch tells the other person who started (owner: « if Ibrahim starts,
    send me a message »); the last one is reported when the batch ends."""
    if not alert.get("queue") or alert.get("next_sent"):
        return
    alert["next_sent"] = True
    key = "am_queue:" + alert["queue"]
    q = cache.get(key)
    if q and chat:
        if not q.get("started_by"):
            q["started_by"] = {"chat": str(chat), "who": who}
            for other in q["chats"]:
                if str(other) != str(chat):
                    _send(other, f"👤 {who} a commencé les pubs du jour.")
        q["last_by"] = {"chat": str(chat), "who": who}
        cache.set(key, q, ALERT_TTL)
    threading.Thread(target=_send_next, args=(alert["queue"],), daemon=True).start()


# ------------------------------------------------------------- photo card ---
_SYSTEM_FONTS = ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                 "/usr/share/fonts/dejavu/DejaVuSans.ttf",
                 "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                 "C:/Windows/Fonts/segoeui.ttf")


def _font_path():
    return next((p for p in _SYSTEM_FONTS if os.path.exists(p)), None)


def _font(size):
    """A system font with accents if the server has one, else Pillow's built-in one."""
    from PIL import ImageFont
    path = _font_path()
    return ImageFont.truetype(path, size) if path else ImageFont.load_default(size=size)


def _plain(t):
    """Pillow's built-in font has no accents: write « depenses », never boxes."""
    if _font_path():
        return t
    import unicodedata
    t = unicodedata.normalize("NFKD", t)
    return "".join(ch for ch in t if not unicodedata.combining(ch) and (ord(ch) < 128 or ch == "·"))


def render_card(c, day):
    """The red ad as a picture (owner's design « C »): name, today's cost per order
    in big, the 3 days as bars with the 6 DT limit. PNG bytes."""
    import io
    from PIL import Image, ImageDraw
    W = H = 1080
    BG, CARD, TXT, MUTED = (14, 17, 23), (24, 28, 37), (240, 242, 246), (140, 148, 163)
    RED, AMBER, GREEN, GREY = (248, 92, 92), (245, 180, 70), (70, 200, 130), (90, 96, 110)
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)

    def text(xy, t, size, fill, bold=False, anchor="la"):
        t = _plain(t)
        d.text(xy, t, font=_font(size), fill=fill, anchor=anchor,
               stroke_width=max(1, size // 28) if bold else 0, stroke_fill=fill)

    def fit(t, size, width):
        t = _plain(t)
        while size > 30 and d.textlength(t, font=_font(size)) > width:
            size -= 4
        return size

    page, _, product = c["name"].rpartition("|")
    product, page = (product or c["name"]).strip(), page.strip()
    today = c["days"][0]
    d.rounded_rectangle((40, 40, W - 40, H - 40), 44, fill=CARD)
    green_card = c.get("kind") == "green"
    TONE = GREEN if green_card else RED
    d.rounded_rectangle((90, 95, 310, 150), 28, fill=(20, 56, 40) if green_card else (60, 24, 28))
    text((200, 123), "EN VERT" if green_card else "EN ROUGE", 32, TONE, True, "mm")
    text((90, 175), product, fit(product, 70, W - 180), TXT, True)
    text((92, 265), "  ·  ".join(x for x in (page, f"{day:%d/%m}") if x), 36, MUTED)
    if today["orders"]:
        hero, unit, sub = _dt(today["spend"] / today["orders"])[:-3], "DT", "par commande"
    else:
        hero, unit, sub = _dt(today["spend"])[:-3], "DT", "sans commande"
    text((90, 330), hero, 190, TONE, True)
    hx = 90 + d.textlength(hero, font=_font(190)) + 40
    text((hx, 420), unit, 60, TONE, True)
    text((hx, 492), sub, 36, MUTED)
    line = f"{_dt(today['spend'])} dépensés  ·  {today['orders']} commande{'s' if today['orders'] > 1 else ''}"
    if c.get("budget"):
        line += f"  ·  budget {_dt(c['budget'])}/j"
    text((92, 560), line, fit(line, 36, W - 180), TXT)

    top, base = 690, 930
    vals = [x["spend"] / x["orders"] if x["orders"] else None for x in reversed(c["days"])]
    maxv = max([v for v in vals if v] + [RED_CPO]) * 1.12
    x0, bw, gap = 110, 190, 90
    y6 = base - RED_CPO / maxv * (base - top)
    # limit line first: the bar values are written on top of it
    end = x0 + 3 * bw + 2 * gap
    for xs in range(x0 - 20, end + 20, 28):
        d.line((xs, y6, min(xs + 14, end + 20), y6), fill=AMBER, width=4)
    text((end + 34, y6 - 34), "limite", 28, AMBER)
    text((end + 34, y6 - 2), f"{RED_CPO} DT", 30, AMBER, True)
    for i, (x, v) in enumerate(zip(reversed(c["days"]), vals)):
        bx = x0 + i * (bw + gap)
        if v is None:                                  # no order that day
            h, col, val = (base - top) * (0.92 if x["spend"] else 0.04), GREY, "0 cmd" if x["spend"] else "—"
        else:
            h = max(8, v / maxv * (base - top))
            col, val = (RED if v > RED_CPO else GREEN), _dt(v)[:-3]
        if i < 2:
            col = tuple(int(k * .55) for k in col)
        d.rounded_rectangle((bx, base - h, bx + bw, base), 18, fill=col)
        box = d.textbbox((bx + bw / 2, base - h - 30), _plain(val), font=_font(40), anchor="mm")
        d.rounded_rectangle((box[0] - 10, box[1] - 6, box[2] + 10, box[3] + 6), 10, fill=CARD)
        text((bx + bw / 2, base - h - 30), val, 40, TXT, True, "mm")
        text((bx + bw / 2, base + 32), x["label"], 32, MUTED, anchor="mm")
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    return out.getvalue()


def _send_photo(chat, photo, caption, buttons):
    """Send the picture (PNG bytes, or Telegram's id of one already sent).
    Returns (message id, Telegram photo id) or None."""
    from .views import _cfg
    token = _cfg(TOKEN_KEY, "").strip()
    fields = {"chat_id": str(chat), "caption": tg._html(f"*{caption}*")[:1000], "parse_mode": "HTML",
              "reply_markup": json.dumps({"inline_keyboard": buttons})}
    if isinstance(photo, str):
        out = _api("sendPhoto", {**fields, "reply_markup": {"inline_keyboard": buttons}, "photo": photo})
    else:
        boundary = "----am" + secrets.token_hex(8)
        body = b"".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            for k, v in fields.items())
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="pub.png"\r\n'
                 f"Content-Type: image/png\r\n\r\n").encode() + photo + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendPhoto", data=body, method="POST")
        req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                out = json.loads(r.read())
        except Exception as e:
            try:
                out = json.loads(e.read())
            except Exception:
                out = {"ok": False}
    if not out.get("ok"):
        return None
    res = out["result"]
    return res["message_id"], (res.get("photo") or [{}])[-1].get("file_id") or photo


# ----------------------------------------------------------------- actions ---
def _log(text):
    from .models import AuditLog
    try:
        AuditLog.objects.create(user=None, username="ads_manager", action=AuditLog.OTHER, description=text[:500])
    except Exception:
        pass


def _update_cards(aid, alert, status):
    alert["status_line"] = status
    cache.set("am_alert:" + aid, alert, ALERT_TTL)
    for chat, mid in alert["msgs"]:
        if alert.get("photo"):
            _api("editMessageCaption", {"chat_id": chat, "message_id": mid, "parse_mode": "HTML",
                                        "caption": tg._html(f"*{alert['name']}*\n{status}")[:1000],
                                        "reply_markup": {"inline_keyboard": _buttons(
                                            aid, alert["state"], alert.get("kind", "red"))}})
        else:
            _edit(chat, mid, alert["text"] + "\n\n" + status, _buttons(aid, alert["state"], alert.get("kind", "red")))


def _ok(resp):
    return bool(resp.get("success")) or bool(resp.get("id"))


def _err(resp):
    return "⚠️ Meta refuse : " + (resp.get("error") or {}).get("message", "erreur inconnue")[:150]


def act(aid, action, who, chat):
    """A button was pressed. Returns the short toast shown to the person."""
    alert = cache.get("am_alert:" + aid)
    if not alert:
        return "Carte trop ancienne. Écrivez « pubs »."
    if not cache.add("am_lock:" + aid, 1, 30):
        return "Un instant…"
    try:
        now = f"{timezone.localtime():%H:%M}"
        cid, acc = alert["campaign"], alert["account"]
        if action == "stop" and alert["state"] == "open":
            r = _meta("POST", cid, acc, {"status": "PAUSED"})
            if not _ok(r):
                return _err(r)
            alert.update(state="stopped", undo={"status": "ACTIVE"})
            _answered(alert, chat, who)
            _update_cards(aid, alert, f"⛔ Arrêtée par {who} à {now}")
            _log(f"Ads Manager : « {alert['name']} » arrêtée par {who}")
            return "Pub arrêtée"
        if action == "keep" and alert["state"] == "open":
            alert["state"] = "kept"
            _answered(alert, chat, who)
            _update_cards(aid, alert, f"✅ Laissée par {who} à {now}")
            return "OK"
        if action in ("lower", "raise") and alert["state"] == "open":
            b = budget(cid, acc)
            if b["level"] not in ("campaign", "adsets"):
                return ("Budget « à vie » : à changer dans Ads Manager." if b["level"] == "lifetime"
                        else _err({"error": {"message": b.get("error") or "budget introuvable"}}))
            code = currency(acc)
            cache.set("am_wait:" + str(chat), {"aid": aid, "mode": action}, WAIT_TTL)
            _send(chat, f"Nouveau budget par jour, en {CURRENCIES.get(code, (code,))[0]} ? "
                        f"(actuel : {_money(b['cents'] / 100, code)}/jour)\n"
                        f"*{alert['name']}*", force_reply=True)
            return "Écrivez le nouveau budget"
        if action == "undo" and alert["state"] in ("stopped", "lowered", "raised"):
            undo = alert["undo"] or {}
            if "status" in undo:
                r = _meta("POST", cid, acc, {"status": undo["status"]})
            else:
                r = {"success": True}
                for obj, cents in undo.get("budgets", []):
                    r = _meta("POST", obj, acc, {"daily_budget": cents})
                    if not _ok(r):
                        break
            if not _ok(r):
                return _err(r)
            alert.update(state="open", undo=None)
            _update_cards(aid, alert, f"↩️ Annulé par {who} à {now}")
            _log(f"Ads Manager : « {alert['name']} » remise comme avant par {who}")
            return "Annulé"
        return "Déjà fait"
    finally:
        cache.delete("am_lock:" + aid)


def lower(aid, amount, who, raise_it=False, chat=""):
    """Set the daily budget TO `amount` (owner: « how much it will become », not
    by how much), in the ad account's own currency. Lower for a red ad, raise for
    a green one. Returns the answer for the person."""
    alert = cache.get("am_alert:" + aid)
    if not alert or alert["state"] != "open":
        return "Cette pub a déjà été traitée."
    cid, acc = alert["campaign"], alert["account"]
    b = budget(cid, acc)
    if b["level"] not in ("campaign", "adsets") or not b["cents"]:
        return "Je ne trouve pas son budget par jour : changez-le dans Ads Manager."
    code = currency(acc)
    new_total = round(amount * 100)
    now_money = _money(b["cents"] / 100, code)
    if raise_it and new_total <= b["cents"]:
        return f"Pour augmenter, écrivez plus que {now_money} (le budget actuel)."
    if not raise_it and new_total >= b["cents"]:
        return f"Pour baisser, écrivez moins que {now_money} (le budget actuel)."
    if new_total < 100:
        return (f"Trop bas : le budget est de {_money(b['cents'] / 100, code)}/jour et Meta demande au "
                f"moins {_money(1, code)}/jour. Arrêtez plutôt la pub.")
    changes = ([[cid, new_total]] if b["level"] == "campaign"
               else [[obj, max(100, round(c * new_total / b["cents"]))] for obj, c in b["items"]])
    done = []
    for obj, cents in changes:
        r = _meta("POST", obj, acc, {"daily_budget": cents})
        if not _ok(r):
            for o, c in b["items"]:            # put back what was already changed
                if o in done:
                    _meta("POST", o, acc, {"daily_budget": c})
            return _err(r)
        done.append(obj)
    alert.update(state="raised" if raise_it else "lowered", undo={"budgets": b["items"]})
    _answered(alert, chat, who)
    old, new = _money(b["cents"] / 100, code), _money(sum(c for _o, c in changes) / 100, code)
    _update_cards(aid, alert, f"{'➕ Budget augmenté' if raise_it else '➖ Budget baissé'} par {who} : "
                              f"{old} → {new}/jour ({timezone.localtime():%H:%M})")
    _log(f"Ads Manager : « {alert['name']} » budget {old} → {new}/jour par {who}")
    return f"✅ Fait : {new}/jour."


# ----------------------------------------------------------------- joining ---
def setup():
    """Plug the bot in; each person's private Start link."""
    from .ai_office import _wa_base_url, salma_numbers
    me = _api("getMe", {})
    if not me.get("ok"):
        return {"error": me.get("description")}
    url = _wa_base_url() + "/webhooks/telegram-ads/"
    current = (_api("getWebhookInfo", {}).get("result") or {}).get("url", "")
    if current and current != url:
        return {"error": "Ce bot est déjà branché ailleurs", "bot": me["result"]["username"]}
    hook = _api("setWebhook", {"url": url, "secret_token": _sign("webhook"),
                               "allowed_updates": ["message", "callback_query"]})
    if not hook.get("ok"):
        return {"error": hook.get("description")}
    bot, done = me["result"]["username"], links()
    return {"bot": bot, "people": {n: "connecté" if n in done else f"https://t.me/{bot}?start={_sign(n)}"
                                   for n in sorted(salma_numbers())}}


def _join(chat, code):
    from .ai_office import salma_numbers
    from .models import set_setting
    number = next((n for n in salma_numbers() if hmac.compare_digest(_sign(n), code)), "")
    known = links()
    if not number:
        return "code inconnu"
    if known.get(number, chat) != chat:
        return "lien déjà utilisé"
    known[number] = chat
    set_setting(LINKS_KEY, json.dumps(known))
    _send(chat, "✅ *Ads Manager connecté.*\nChaque jour à 19h : les pubs en rouge, avec 3 boutons.\n"
                "Écrivez *pubs* pour les voir maintenant.")
    return "connecté"


def _amount(text):
    m = re.fullmatch(r"\s*[-+]?\s*(\d+(?:[.,]\d+)?)\s*(\$|€|usd|eur|dollars?|euros?|dt|tnd|d)?\s*", text.lower())
    return float(m.group(1).replace(",", ".")) if m else None


def _on_message(chat, text, who):
    wait = cache.get("am_wait:" + chat)
    if isinstance(wait, str):
        wait = {"aid": wait, "mode": "lower"}
    amount = _amount(text)
    if wait and amount:
        cache.delete("am_wait:" + chat)
        _send(chat, lower(wait["aid"], amount, who, raise_it=wait["mode"] == "raise", chat=chat)
              if amount > 0 else "Montant invalide.")
    elif wait:
        _send(chat, "Écrivez juste le nouveau budget, par exemple : 8", force_reply=True)
    elif text.strip().lower().strip("!?. ") in ADS_WORDS:
        number = _who(chat)
        if not send_cards([number]):
            _send(chat, "⚠️ Meta ne répond pas. Réessayez dans quelques minutes.")
    else:
        _send(chat, "Écrivez *pubs* pour voir les pubs en rouge et en vert.")


@csrf_exempt
def webhook(request):
    if not hmac.compare_digest(request.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode(),
                               _sign("webhook").encode()):
        return HttpResponse(status=403)
    try:
        update = json.loads(request.body)
        if not cache.add(f"am_seen:{update['update_id']}", 1, 86400):
            return JsonResponse({"ok": True})
        cq = update.get("callback_query")
        if cq:
            chat = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
            toast = "Réservé aux personnes connectées."
            data = str(cq.get("data") or "").split(":")
            if _who(chat) and len(data) == 3 and data[0] == "am":
                who = (cq.get("from") or {}).get("first_name") or "?"
                toast = act(data[1], data[2], who, chat)
            _api("answerCallbackQuery", {"callback_query_id": cq["id"], "text": toast[:190]})
            return JsonResponse({"ok": True})
        msg = update.get("message") or {}
        chat, text = msg.get("chat") or {}, (msg.get("text") or "").strip()
        if chat.get("type") != "private" or not text:
            return JsonResponse({"ok": True})
        chat_id = str(chat["id"])
        code = re.search(r"\b[0-9a-f]{40}\b", text)
        if _who(chat_id) and not code:
            who = (msg.get("from") or {}).get("first_name") or "?"
            threading.Thread(target=_on_message, args=(chat_id, text, who), daemon=True).start()
        else:
            outcome = _join(chat_id, code.group(0)) if code else "sans code"
            if outcome != "connecté":
                _send(chat_id, "Ce lien a déjà été utilisé." if outcome == "lien déjà utilisé"
                      else "Ouvrez votre lien personnel reçu du patron, puis appuyez sur Démarrer.")
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return JsonResponse({"ok": True})
