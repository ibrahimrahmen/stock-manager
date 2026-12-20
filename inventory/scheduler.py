"""Jobs the app runs by itself (started from inventory/apps.py).

Railway ignores the [[crons]] blocks of railway.toml: those jobs never ran.
Each job runs once per slot; the slot lives in the shared DB cache, so only ONE
of the web server processes does it. Every run leaves a line in the activity
log (user "system_cron"), failures included.
"""
from django.utils import timezone

NAVEX_HOURS = range(8, 21)      # hourly, 8h to 20h (Tunis)
TOKENS_FROM_HOUR = 5            # daily, first chance after 5h


def _log(action, description):
    from .models import AuditLog
    try:
        AuditLog.objects.create(user=None, username="system_cron", action=action,
                                description=description[:500])
    except Exception:
        pass


def job_refresh_tokens():
    from .models import AuditLog
    from .views import _refresh_meta_tokens
    r = _refresh_meta_tokens()
    _log(AuditLog.OTHER, f"Accès Meta (auto, quotidien): {r['refreshed']} Instagram renouvelé(s), "
                         f"{r['checked']} vérifié(s), {r['errors']} erreur(s)")


def job_navex():
    from .models import AuditLog
    from .views import _sync_navex_for_v2_orders
    attempted, updated = _sync_navex_for_v2_orders(only_pending=True)
    _log(AuditLog.NAVEX_SYNC, f"Sync auto Navex (horaire): {updated}/{attempted} mis à jour")


def run_due_jobs(now=None):
    """Run what is due now. Returns the names of the jobs started."""
    from django.core.cache import cache
    from .models import AuditLog
    now = timezone.localtime(now) if now else timezone.localtime()
    due = []
    if now.hour >= TOKENS_FROM_HOUR:
        due.append(("tokens", f"{now:%Y-%m-%d}", job_refresh_tokens))
    if now.hour in NAVEX_HOURS:
        due.append(("navex", f"{now:%Y-%m-%d-%H}", job_navex))
    started = []
    for name, slot, job in due:
        if not cache.add(f"app_job:{name}:{slot}", 1, 2 * 86400):
            continue
        started.append(name)
        try:
            job()
        except Exception as exc:
            _log(AuditLog.OTHER, f"Tâche auto « {name} » ÉCHOUÉE: {type(exc).__name__}: {exc}")
    return started
