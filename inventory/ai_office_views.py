"""Views for the AI office (3D office page + its small JSON API).

Owner-only (superuser): the finance employee sees all the money figures.
The daily cron endpoint is unauthenticated like the other Railway crons, so it
is made idempotent (at most one automatic report per day) to cap AI cost.
"""
import json
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import ai_office
from .models import AIConversation, AIEmployee, AITask

# A task still "working" after this long was killed (worker restart): show it as failed.
STALE_AFTER = timedelta(minutes=5)
PERIOD_KEYS = ("yesterday", "last7", "last14", "month", "last_month")


def _owner_only(view):
    def wrapped(request, *args, **kwargs):
        if not request.user.is_superuser:
            return HttpResponseForbidden("Accès réservé au propriétaire.")
        return view(request, *args, **kwargs)
    wrapped.__name__ = view.__name__
    wrapped.__doc__ = view.__doc__
    return login_required(login_url="/login/")(wrapped)


def _expire_stale():
    AITask.objects.filter(
        status__in=[AITask.WORKING, AITask.QUEUED],
        created_at__lt=timezone.now() - STALE_AFTER,
    ).update(status=AITask.FAILED, error="Interrompu (le serveur a redémarré).",
             finished_at=timezone.now())


def _task_json(t, full=False):
    d = {
        "id": t.id, "title": t.title, "status": t.status,
        "status_label": t.get_status_display(),
        "period_from": t.period_from.isoformat() if t.period_from else None,
        "period_to": t.period_to.isoformat() if t.period_to else None,
        "triggered_by": t.triggered_by,
        "created_at": t.created_at.isoformat(),
        "finished_at": t.finished_at.isoformat() if t.finished_at else None,
        # Headline figure for the history list: net profit (finance) or the
        # ads' estimated profit (marketing).
        "net_profit": (t.result_data or {}).get(
            "net_profit", ((t.result_data or {}).get("totals") or {}).get("ad_est_profit")),
        "error": t.error,
    }
    if full:
        d.update({"instruction": t.instruction, "result_text": t.result_text,
                  "result_data": t.result_data})
    return d


def _employee_json(e):
    current = e.tasks.filter(status__in=[AITask.QUEUED, AITask.WORKING]).first()
    recent = list(e.tasks.all()[:8])
    return {
        "slug": e.slug, "name": e.name, "role": e.role,
        "role_label": e.get_role_display(), "title": e.title or e.get_role_display(),
        "job_description": e.job_description, "color": e.color,
        "desk_index": e.desk_index,
        "default_period": ai_office.ROLE_DAILY_PERIOD.get(e.role, "yesterday"),
        "state": "working" if current else "idle",
        "current_task": _task_json(current) if current else None,
        "recent_tasks": [_task_json(t) for t in recent],
    }


@_owner_only
def office(request):
    return render(request, "inventory/ai_office.html", {"period_keys": PERIOD_KEYS})


@_owner_only
def api_state(request):
    _expire_stale()
    emps = AIEmployee.objects.filter(is_active=True)
    return JsonResponse({"employees": [_employee_json(e) for e in emps],
                         "now": timezone.now().isoformat()})


@_owner_only
def api_task_detail(request, pk):
    return JsonResponse(_task_json(get_object_or_404(AITask, pk=pk), full=True))


@_owner_only
@require_POST
def api_give_task(request, slug):
    """Give the employee a task. Body: {"period": "yesterday|last7|month|last_month",
    "instruction": "optional question"}. Runs now and returns the finished task."""
    emp = get_object_or_404(AIEmployee, slug=slug, is_active=True)
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        body = {}
    period = body.get("period") or "yesterday"
    if period not in PERIOD_KEYS:
        return JsonResponse({"error": "période inconnue"}, status=400)
    _expire_stale()
    if emp.tasks.filter(status__in=[AITask.QUEUED, AITask.WORKING]).exists():
        return JsonResponse({"error": f"{emp.name} travaille déjà sur une tâche."}, status=409)
    d_from, d_to, label = ai_office.period_for(period)
    task = ai_office.create_task(
        emp, d_from, d_to, label, instruction=body.get("instruction", ""),
        user=request.user)
    ai_office.run_task(task)
    return JsonResponse(_task_json(task, full=True))


@_owner_only
@require_POST
def api_update_employee(request, slug):
    """Owner edits name / title / job description / shirt colour."""
    emp = get_object_or_404(AIEmployee, slug=slug)
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "JSON invalide"}, status=400)
    fields = []
    for f, maxlen in (("name", 60), ("title", 80), ("job_description", 8000)):
        if f in body:
            setattr(emp, f, str(body[f])[:maxlen].strip())
            fields.append(f)
    color = str(body.get("color", ""))
    if color.startswith("#") and len(color) in (4, 7):
        emp.color = color
        fields.append("color")
    if not emp.name:
        return JsonResponse({"error": "Le nom est obligatoire."}, status=400)
    if fields:
        emp.save(update_fields=fields)
    return JsonResponse(_employee_json(emp))


@csrf_exempt
def cron_ai_office_daily(request):
    """Railway cron, every morning: each active employee writes its report
    (finance: yesterday, marketing: last 7 days). At most one automatic report
    per employee per day, whoever calls this URL (caps the AI cost).
    Each call runs ONE employee (the next one not done today) so a call stays
    under the gunicorn timeout; railway.toml schedules a call per employee."""
    today = timezone.localdate()
    for emp in AIEmployee.objects.filter(is_active=True):
        period = ai_office.ROLE_DAILY_PERIOD.get(emp.role)
        if period is None:
            continue
        if emp.tasks.filter(triggered_by="cron", created_at__date=today).exists():
            continue
        d_from, d_to, label = ai_office.period_for(period, today)
        task = ai_office.create_task(emp, d_from, d_to, label, triggered_by="cron")
        ai_office.run_task(task)
        return JsonResponse({"status": task.status, "employee": emp.slug, "task": task.id})
    return JsonResponse({"status": "skipped", "reason": "all employees already done today"})


def _conversation_json(conv):
    return {"id": conv.id if conv else None,
            "messages": (conv.messages if conv else [])}


@_owner_only
def api_chat(request, slug):
    """GET: the current conversation. POST {"message": str} -> reply;
    POST {"new": true} -> start a fresh conversation."""
    emp = get_object_or_404(AIEmployee, slug=slug, is_active=True)
    conv = emp.conversations.filter(wa_id="").first()   # WhatsApp chats stay apart
    if request.method == "GET":
        return JsonResponse(_conversation_json(conv))
    if request.method != "POST":
        return JsonResponse({"error": "méthode non autorisée"}, status=405)
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "JSON invalide"}, status=400)
    if body.get("new"):
        conv = AIConversation.objects.create(employee=emp)
        return JsonResponse(_conversation_json(conv))
    text = str(body.get("message", "")).strip()
    if not text:
        return JsonResponse({"error": "Message vide."}, status=400)
    if conv is None:
        conv = AIConversation.objects.create(employee=emp)
    reply, err = ai_office.chat(emp, conv, text)
    data = _conversation_json(conv)
    data["reply"] = reply
    if err:
        data["error"] = "L'IA n'a pas pu répondre : " + err[:300]
    return JsonResponse(data, status=200 if reply else 502)


@_owner_only
@require_POST
def api_tts(request, slug):
    """Body {"text": "..."} -> audio/mpeg in the employee's natural voice."""
    from django.http import HttpResponse
    emp = get_object_or_404(AIEmployee, slug=slug)
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "JSON invalide"}, status=400)
    errbox = []
    audio = ai_office.synthesize(emp, body.get("text", ""), errbox)
    if not audio:
        return JsonResponse({"error": "Voix indisponible : " + "; ".join(errbox)[:400]}, status=502)
    resp = HttpResponse(audio, content_type="audio/mpeg")
    resp["Cache-Control"] = "no-store"
    return resp


@_owner_only
@require_POST
def api_live_session(request, slug):
    """Browser SDP offer in, OpenAI SDP answer out (the API key stays here)."""
    emp = get_object_or_404(AIEmployee, slug=slug, is_active=True)
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "JSON invalide"}, status=400)
    sdp = str(body.get("sdp") or "")
    if not sdp.startswith("v="):
        return JsonResponse({"error": "SDP manquant"}, status=400)
    notes = []
    try:
        answer, session_id = ai_office.create_live_session(emp, sdp, errbox=notes)
    except Exception as exc:
        return JsonResponse({"error": "Appel impossible : " + str(exc)[:600]}, status=502)
    # dialect_examples: whether OpenAI accepted the Tunisian example turns.
    return JsonResponse({"sdp": answer, "session_id": session_id,
                         "dialect_examples": not notes, "notes": notes[:2]})


@_owner_only
@require_POST
def api_live_tool(request, slug):
    """The live voice asked for a tool (e.g. get_stock): run it, return its output."""
    get_object_or_404(AIEmployee, slug=slug, is_active=True)
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "JSON invalide"}, status=400)
    try:
        out = ai_office.live_tool(str(body.get("name") or ""), body.get("arguments") or "{}")
    except Exception as exc:
        out = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    return JsonResponse({"output": out})


def _wa_graph(method, path, payload=None):
    """Raw WhatsApp Cloud API call; returns (http_status, json). Token stays server-side."""
    import urllib.request
    from .views import _cfg
    token = _cfg("WHATSAPP_TOKEN", "").strip()
    req = urllib.request.Request("https://graph.facebook.com/v21.0/" + path,
                                 data=json.dumps(payload).encode("utf-8") if payload else None,
                                 method=method)
    req.add_header("Authorization", "Bearer " + token)
    if payload:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        body = {}
        try:
            body = json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            body = {"error": str(e)[:300]}
        return getattr(e, "code", 0), body



def _meta_graph_get(path, token):
    """Read-only Graph API GET; the JSON, or {"error": ...}. The token never leaves the server."""
    import urllib.parse
    import urllib.request
    sep = "&" if "?" in path else "?"
    url = f"https://graph.facebook.com/v21.0/{path}{sep}access_token={urllib.parse.quote(token or '', safe='')}"
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:
            return json.loads(resp.read())
    except Exception as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"error": {"message": type(e).__name__}}


@_owner_only
@require_POST
def api_whatsapp_test(request):
    """Owner-only WhatsApp check: number status, then a test message to `to`.
    Free text works only if `to` wrote to the number in the last 24h; otherwise
    falls back to Meta's default 'hello_world' template. Returns Meta's raw answers."""
    from .views import _cfg, _wa_to
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        body = {}
    pnid = _cfg("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    if not pnid or not _cfg("WHATSAPP_TOKEN", "").strip():
        return JsonResponse({"error": "WHATSAPP_TOKEN / WHATSAPP_PHONE_NUMBER_ID manquant"}, status=400)
    out = {"phone_number_id": pnid}
    out["number"] = _wa_graph("GET", pnid + "?fields=display_phone_number,verified_name,"
                              "name_status,code_verification_status,quality_rating,"
                              "platform_type,status,account_mode")
    waba = str(body.get("waba") or "").strip() or _cfg("WHATSAPP_WABA_ID", "").strip()
    if waba and not waba.isdigit():
        return JsonResponse({"error": "waba invalide"}, status=400)
    if body.get("subscribed") and waba:
        out["subscribed_apps"] = _wa_graph("GET", waba + "/subscribed_apps")
    if body.get("templates") and waba:
        out["templates"] = _wa_graph("GET", waba + "/message_templates?fields=name,status,"
                                     "category,language,components&limit=50")
    if body.get("create_alert_template") and waba:
        out["create_alert_template"] = _wa_graph("POST", waba + "/message_templates",
                                                 ai_office.alert_template_payload())
    if body.get("salma_log"):
        from django.core.cache import cache
        out["salma_log"] = cache.get("salma_wa_log") or []
    if body.get("salma_history"):
        out["salma_history"] = [{"wa_id": c.wa_id[-4:], "messages": c.messages[-10:]}
                                for c in AIConversation.objects.exclude(wa_id="")
                                .order_by("-updated_at")[:3]]
    if body.get("salma_demo"):
        # Owner-only: run Salma's WhatsApp answer for one of HER numbers, e.g. "stock".
        demo_to = _wa_to(body.get("salma_demo_to") or "")
        if demo_to and demo_to in ai_office.salma_numbers():
            cards = ai_office.wa_stock_groups()
            out["salma_demo"] = {"cards": len(cards),
                                 "photos": sum(1 for c in cards[:5] if c.get("variant_id")
                                               and ai_office._wa_photo(c["variant_id"])),
                                 "first_photo": next((ai_office._wa_photo(c["variant_id"]) for c in cards[:5]
                                                       if c.get("variant_id") and ai_office._wa_photo(c["variant_id"])), None)}
            if body.get("send"):
                out["salma_demo"]["sent"] = ai_office.whatsapp_reply(demo_to, str(body.get("salma_demo")))
    if body.get("meta_write_check"):
        # READ-ONLY: what the Meta key may do, and where each campaign's budget sits.
        from .views import _cfg
        token = _cfg("META_ACCESS_TOKEN", "").strip()
        per = dict(p.strip().replace("act_", "").split(":", 1) for p in
                   _cfg("META_AD_ACCOUNT_TOKENS", "").split(",") if ":" in p)
        accounts = [a.strip().replace("act_", "") for a in _cfg("META_AD_ACCOUNT_ID", "").split(",") if a.strip()]
        report = {}
        for acc in accounts:
            tok = per.get(acc, token)
            perms = _meta_graph_get("me/permissions", tok)
            info = _meta_graph_get(f"act_{acc}?fields=currency,account_status", tok)
            camps = _meta_graph_get(f"act_{acc}/campaigns?fields=name,daily_budget,lifetime_budget,"
                                    "effective_status&effective_status=['ACTIVE']&limit=5", tok)
            report[acc[-4:]] = {
                "own_token": acc in per,
                "granted": sorted(p["permission"] for p in perms.get("data", []) if p.get("status") == "granted"),
                "perm_error": (perms.get("error") or {}).get("message", "")[:120],
                "currency": info.get("currency"), "account_status": info.get("account_status"),
                "sample": [{"cbo_daily": c.get("daily_budget"), "lifetime": c.get("lifetime_budget")}
                           for c in camps.get("data", [])],
                "camp_error": (camps.get("error") or {}).get("message", "")[:120]}
        out["meta_write_check"] = report
    if body.get("ads_setup"):
        from . import ads_manager
        out["ads_manager"] = ads_manager.setup()
    if body.get("telegram_setup"):
        from . import salma_telegram
        out["telegram"] = salma_telegram.setup()
        from django.core.cache import cache
        out["telegram_seen"] = cache.get("salma_tg_seen") or []
    if body.get("red_ads"):
        out["red_ads"] = ai_office.red_ads_message()
        out["window_open"] = {n[-4:]: ai_office.wa_window_open(n) for n in ai_office.salma_numbers()}
    if body.get("alert_to"):
        one = _wa_to(body["alert_to"])
        if one not in ai_office.salma_numbers():
            return JsonResponse({"error": "numéro absent de la liste de Salma"}, status=400)
        out["alert_to"] = ai_office.urgent_stock_alert(only=one)
    if body.get("alert_dry_run"):
        out["alert_dry_run"] = ai_office.urgent_stock_alert(send=False)
    to = _wa_to(body.get("to") or "")
    if to:
        text = (body.get("text") or "").strip() or "Salam ! C'est Salma (stock Barats). Test WhatsApp ✅"
        out["to"] = to
        out["text_send"] = _wa_graph("POST", pnid + "/messages", {
            "messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}})
        if out["text_send"][0] != 200:
            out["template_send"] = _wa_graph("POST", pnid + "/messages", {
                "messaging_product": "whatsapp", "to": to, "type": "template",
                "template": {"name": "hello_world", "language": {"code": "en_US"}}})
    return JsonResponse(out)


@csrf_exempt
def cron_salma_urgent(request):
    """Railway cron (a few times a day): Salma writes on WhatsApp ONLY if a product
    that sells is newly in rupture / red. Pure code + one template: no AI cost."""
    try:
        return JsonResponse(ai_office.urgent_stock_alert())
    except Exception as exc:
        return JsonResponse({"error": f"{type(exc).__name__}: {exc}"[:300]}, status=500)
