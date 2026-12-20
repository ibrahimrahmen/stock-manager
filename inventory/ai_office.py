"""AI office — the work done by the AI "employees".

Golden rule: every NUMBER is computed here, by code, from the database (and
Meta for ad spend). Claude only receives those finished numbers and explains
them to the owner in plain Tunisian Arabic. It never calculates or invents.

Public entry points:
    compute_finance(date_from, date_to)  -> dict of figures (JSON-safe)
    run_task(task)                        -> executes an AITask end to end
    create_finance_task(...)              -> builds a finance AITask for a period
"""
import json
from datetime import timedelta
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from .models import (
    Ad, AIConversation, AIEmployee, AITask, Expense, Order, OrderItem, ProductUnit,
    ShippingOrder, StockMovement,
)

# Same per-return cost the revenue page uses, so both pages agree.
RETURN_FEE = Decimal("1")
DEFAULT_MODEL = "claude-sonnet-5-5"


def _f(x):
    """Decimal/None -> float rounded to the millime, for JSON."""
    return round(float(x or 0), 3)


# ---------------------------------------------------------------------------
# Finance figures
# ---------------------------------------------------------------------------
def _ad_spend(date_from, date_to):
    """(total, available, top_campaigns). Best-effort: Meta can fail."""
    try:
        from .views import _meta_fetch_spend_by_campaign
        spend_map = _meta_fetch_spend_by_campaign(date_from, date_to) or {}
    except Exception:
        spend_map = {}
    if not spend_map:
        return Decimal("0"), False, []
    total = Decimal("0")
    rows = []
    for v in spend_map.values():
        s = Decimal(str(v.get("spend", 0) or 0))
        total += s
        rows.append({"name": v.get("name", "?"), "spend": _f(s)})
    rows.sort(key=lambda r: -r["spend"])
    return total, True, rows[:8]


def compute_finance(date_from, date_to, with_ads=True, with_previous=True):
    """Profit & loss for [date_from, date_to] (inclusive dates).

    Sales  = units marked PAID inside shipments paid (fully or partly) in the
             period, valued at the catalogue sell price; cost = buy price.
    Returns = return scans (StockMovement RETURNED) in the period, 1 TND each.
    Net profit = sales - purchase cost - return fees - ad spend - expenses.
    """
    paid_ships = ShippingOrder.objects.filter(
        status__in=ShippingOrder.PAID_STATUSES,
        paid_at__date__gte=date_from, paid_at__date__lte=date_to,
    )
    n_shipments = paid_ships.count()
    n_partial = paid_ships.filter(status=ShippingOrder.PARTIAL_PAID).count()
    cash_collected = paid_ships.aggregate(s=Sum("amount_collected"))["s"] or Decimal("0")

    products = {}

    def prod_row(p):
        r = products.get(p.id)
        if r is None:
            r = products[p.id] = {
                "name": p.name, "code": p.code, "sold": 0, "returned": 0,
                "sales": Decimal("0"), "cost": Decimal("0"),
            }
        return r

    total_sell = Decimal("0")
    total_buy = Decimal("0")
    units_sold = 0
    items = (OrderItem.objects.filter(order__in=paid_ships)
             .select_related("unit__variant__product"))
    for it in items:
        if it.display_status != ProductUnit.PAID:
            continue
        p = it.unit.variant.product
        r = prod_row(p)
        r["sold"] += 1
        r["sales"] += p.sell_price
        r["cost"] += p.buy_price
        total_sell += p.sell_price
        total_buy += p.buy_price
        units_sold += 1

    returns = (StockMovement.objects.filter(
        movement_type=StockMovement.RETURNED,
        moved_at__date__gte=date_from, moved_at__date__lte=date_to,
    ).select_related("unit__variant__product"))
    n_returns = 0
    for mv in returns:
        prod_row(mv.unit.variant.product)["returned"] += 1
        n_returns += 1
    return_fees = RETURN_FEE * n_returns

    if with_ads:
        ad_spend, ads_ok, top_campaigns = _ad_spend(date_from, date_to)
    else:
        ad_spend, ads_ok, top_campaigns = Decimal("0"), False, []

    exp_qs = Expense.objects.filter(date__gte=date_from, date__lte=date_to)
    total_expenses = exp_qs.aggregate(s=Sum("amount"))["s"] or Decimal("0")
    by_main = {}
    for row in exp_qs.values("category").annotate(t=Sum("amount")):
        main = Expense.SUB_TO_MAIN.get(row["category"], "divers")
        label = Expense.MAIN_LABELS.get(main, main)
        by_main[label] = by_main.get(label, Decimal("0")) + (row["t"] or 0)

    gross_margin = total_sell - total_buy
    net_profit = gross_margin - return_fees - ad_spend - total_expenses

    prod_list = []
    for r in products.values():
        handled = r["sold"] + r["returned"]
        prod_list.append({
            "name": r["name"], "code": r["code"],
            "sold": r["sold"], "returned": r["returned"],
            "return_rate_pct": round(100 * r["returned"] / handled, 1) if handled else 0,
            "sales": _f(r["sales"]), "margin": _f(r["sales"] - r["cost"]),
        })
    top_margin = sorted(prod_list, key=lambda r: -r["margin"])[:6]
    most_returned = sorted([r for r in prod_list if r["returned"]],
                           key=lambda r: -r["returned"])[:6]

    data = {
        "period": {"from": date_from.isoformat(), "to": date_to.isoformat(),
                   "days": (date_to - date_from).days + 1},
        "sales": {
            "paid_shipments": n_shipments,
            "partially_paid_shipments": n_partial,
            "units_sold": units_sold,
            "sales_catalog_price": _f(total_sell),
            "cash_collected_by_navex": _f(cash_collected),
            "purchase_cost": _f(total_buy),
            "gross_margin": _f(gross_margin),
            "margin_pct": round(float(gross_margin / total_sell * 100), 1) if total_sell else 0,
        },
        "returns": {"count": n_returns, "fees": _f(return_fees),
                    "fee_per_return": _f(RETURN_FEE)},
        "ads": {
            "available": ads_ok,
            "spend": _f(ad_spend),
            "spend_per_unit_sold": _f(ad_spend / units_sold) if (ads_ok and units_sold) else None,
            "top_campaigns": top_campaigns,
        },
        "expenses": {"total": _f(total_expenses),
                     "by_category": {k: _f(v) for k, v in
                                     sorted(by_main.items(), key=lambda kv: -kv[1])}},
        "net_profit": _f(net_profit),
        "products_top_margin": top_margin,
        "products_most_returned": most_returned,
    }

    if with_previous:            # main period only: the owner's per-page, per-day view
        try:
            data["pages_by_day"] = compute_pages_daily(date_from, date_to)
        except Exception as exc:  # never lose the rest of the report
            data["pages_by_day"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        length = date_to - date_from
        prev_to = date_from - timedelta(days=1)
        prev_from = prev_to - length
        prev = compute_finance(prev_from, prev_to, with_ads=with_ads, with_previous=False)
        data["previous_period"] = {
            "period": prev["period"],
            "net_profit": prev["net_profit"],
            "units_sold": prev["sales"]["units_sold"],
            "gross_margin": prev["sales"]["gross_margin"],
            "returns": prev["returns"]["count"],
            "ad_spend": prev["ads"]["spend"],
            "ads_available": prev["ads"]["available"],
            "expenses": prev["expenses"]["total"],
        }
    return data


# ---------------------------------------------------------------------------
# Finance per page, per day — the owner's own method (Statistiques > Pages)
# ---------------------------------------------------------------------------
MAX_PAGE_DAYS = 31


def _prefetch_page_spend(days):
    """J-1 Meta spend per page for each day, fetched in parallel (one Meta
    call per day). Returns {day: (spend_by_name, count_by_name) | None}."""
    from concurrent.futures import ThreadPoolExecutor
    from django.db import connection
    from .views import _cfg, _meta_spend_by_page
    if not (_cfg("META_ACCESS_TOKEN", "").strip() or _cfg("META_AD_ACCOUNT_TOKENS", "").strip()):
        return {d: None for d in days}

    def fetch(d):
        prev = (d - timedelta(days=1)).isoformat()
        try:
            return d, _meta_spend_by_page(prev, prev)
        except Exception:
            return d, ({}, {})
        finally:
            connection.close()          # threads open their own DB connection

    with ThreadPoolExecutor(max_workers=6) as ex:
        return dict(ex.map(fetch, days))


def compute_pages_daily(date_from, date_to):
    """For each business day: the Statistiques > Pages table (same code as the
    page), and whether the day is CLOSED (no order en cours / livrée-not-paid:
    everything paid or returned -> the profit is exact) or still OPEN."""
    from .views import _stats_pages_data
    days = []
    d = date_to
    while d >= date_from and len(days) < MAX_PAGE_DAYS:
        days.append(d)
        d -= timedelta(days=1)
    spends = _prefetch_page_spend(days)
    out, closed_profit, open_profit = [], Decimal("0"), Decimal("0")
    closed_n = open_n = 0
    for day in days:
        sp = spends.get(day)
        data = _stats_pages_data(day, day, "all", spend=sp if sp is not None else None)
        t = data["totals"]
        if not t.get("total"):
            continue
        closed = t.get("encours", 0) == 0 and t.get("livree", 0) == 0
        extra = (data.get("test_spend") or Decimal("0")) + (data.get("unassigned_spend") or Decimal("0"))
        day_profit = (t.get("benefit") or Decimal("0")) - extra
        if closed:
            closed_n += 1; closed_profit += day_profit
        else:
            open_n += 1; open_profit += day_profit
        out.append({
            "day": day.isoformat(),
            "status": "closed_exact" if closed else "open_provisional",
            "orders": t.get("total", 0), "sortie": t.get("sortie", 0),
            "payee": t.get("payee", 0), "livree": t.get("livree", 0),
            "retour": t.get("retour", 0), "encours": t.get("encours", 0),
            "ad_spend_pages": _f(t.get("ad_spend")),
            "ad_spend_test": _f(data.get("test_spend")),
            "ad_spend_unassigned": _f(data.get("unassigned_spend")),
            "cost_per_order": _f(t["cpo"]) if t.get("cpo") is not None else None,
            "cost_per_order_basis": t.get("cpo_basis"),
            "benefit_pages": _f(t.get("benefit")),
            "profit_day": _f(day_profit),
            "pages": [{
                "page": r["page"], "orders": r["total"], "sortie": r["sortie"],
                "payee": r["payee"], "livree": r["livree"], "retour": r["retour"],
                "encours": r["encours"], "retour_pct": r["retour_pct"],
                "ad_spend": _f(r.get("ad_spend")),
                "cost_per_order": _f(r["cpo"]) if r.get("cpo") is not None else None,
                "cost_per_order_basis": r.get("cpo_basis"),
                "benefit": _f(r.get("benefit")),
            } for r in data["per_page"] if r["total"] or r.get("ad_spend")],
        })
    return {
        "method": "Statistiques > Pages, jour par jour (journée 17h->17h, pub de la veille J-1)",
        "closed_days": closed_n, "open_days": open_n,
        "profit_closed_days_exact": _f(closed_profit),
        "profit_open_days_provisional": _f(open_profit),
        "days": out,
    }


# ---------------------------------------------------------------------------
# Stock agent: will what we sell right now run out? (product x colour x size)
# ---------------------------------------------------------------------------
STOCK_LEAD_DAYS = 14        # time to restock (owner: ~2 weeks)
STOCK_COVER_DAYS = 14       # a reorder should also cover 2 weeks after it arrives
STOCK_RATE_WINDOW = 30      # days of finished orders used to measure the paid rate
STOCK_MIN_FINISHED = 10     # below this, a product uses the overall paid rate
STOCK_MIN_SPEED = 0.15      # paid units/day; slower sizes are "petites ventes"
SIZE_LETTERS = {"1": "S", "2": "M", "3": "L", "4": "XL", "5": "XXL", "6": "XXXL"}
PAID = ("payee", "livree")
FAILED = ("returned", "returning", "annulee", "pas_serieux", "supprime_navex")
NOT_SHIPPED_ALIVE = ("non_confirmee", "confirmee", "rappeler_plus_tard", "injoignable")


def _root(product):
    return product.parent_product or product


def compute_stock(date_from=None, date_to=None, today=None):
    """Stock forecast per (product family, colour, size) for what sells NOW.

    paid rate   = share of recent FINISHED orders of the product that end payée/livrée
                  (a confirmed order is not a sale: many come back or cancel)
    real speed  = units ordered per day (max of last 7 / last 14 days) x paid rate
    reserved    = units in orders not shipped yet x paid rate
    available   = units on the shelf (en stock + retourné) - reserved
    days left   = available / real speed ; status vs the 2-week restock time
    reorder     = units to cover restock time + 2 weeks, minus available.
    """
    import math
    from collections import defaultdict
    from .models import OrderLine, Product
    today = today or timezone.localdate()
    d14 = today - timedelta(days=14)
    d7 = today - timedelta(days=7)
    d_rate = today - timedelta(days=STOCK_RATE_WINDOW)

    base = (Order.objects.filter(exchange_of__isnull=True, sent_to_test__isnull=True))

    # 1) paid rate per product family, from finished orders of the last 30 days
    fin = defaultdict(lambda: [0, 0])          # root_id -> [paid, failed]
    rate_lines = (OrderLine.objects
                  .filter(order__in=base.filter(created_at__date__gte=d_rate,
                                                created_at__date__lt=today,
                                                status__in=PAID + FAILED))
                  .select_related("product__parent_product", "order"))
    seen = set()
    for ln in rate_lines:
        key = (_root(ln.product).id, ln.order_id)
        if key in seen:                         # one order counts once per product
            continue
        seen.add(key)
        fin[key[0]][0 if ln.order.status in PAID else 1] += 1
    tot_paid = sum(v[0] for v in fin.values())
    tot_fin = sum(v[0] + v[1] for v in fin.values())
    overall_rate = (tot_paid / tot_fin) if tot_fin else 0.5

    def rate_for(root_id):
        paid, failed = fin.get(root_id, (0, 0))
        n = paid + failed
        if n >= STOCK_MIN_FINISHED:
            return paid / n, n, "produit"
        return overall_rate, n, "global"

    # 2) demand: units ordered in the last 14 days (and 7), per family/colour/size
    def units(ln):
        mult = (ln.order_offer.quantity or 1) if ln.order_offer_id else 1
        return (ln.quantity or 1) * mult

    q14 = defaultdict(int); q7 = defaultdict(int); pending = defaultdict(int)
    info = {}
    no_detail = defaultdict(int)               # lines without colour/size
    recent = (OrderLine.objects
              .filter(order__in=base.filter(created_at__date__gte=d14, created_at__date__lt=today))
              .select_related("product__parent_product", "variant", "order", "order_offer"))
    for ln in recent:
        root = _root(ln.product)
        if not ln.variant_id or not (ln.size or "").strip():
            no_detail[root.id] += units(ln)
            info.setdefault(("p", root.id), root)
            continue
        key = (root.id, (ln.variant.color_name or "").upper(), ln.size.strip().upper())
        info.setdefault(key, (root, ln.variant))
        q14[key] += units(ln)
        if ln.order.created_at.date() >= d7:
            q7[key] += units(ln)
    # orders still waiting to ship (any age) reserve stock
    waiting = (OrderLine.objects
               .filter(order__in=base.filter(status__in=NOT_SHIPPED_ALIVE),
                       variant__isnull=False)
               .exclude(size="")
               .select_related("product__parent_product", "variant", "order_offer"))
    for ln in waiting:
        key = (_root(ln.product).id, (ln.variant.color_name or "").upper(), ln.size.strip().upper())
        pending[key] += units(ln)

    # 3) shelf stock per family/colour/size (+ units on their way back)
    shelf = defaultdict(int); coming_back = defaultdict(int)
    roots = {k[0] for k in q14}
    if roots:
        fam_ids = list(Product.objects.filter(models_Q_family(roots)).values_list("id", flat=True))
        for u in (ProductUnit.objects.filter(variant__product_id__in=fam_ids)
                  .exclude(status__in=(ProductUnit.SHIPPED, ProductUnit.PAID))
                  .select_related("variant__product__parent_product")):
            key = (_root(u.variant.product).id, (u.variant.color_name or "").upper(),
                   (u.size or "").strip().upper())
            if u.status in (ProductUnit.IN_STOCK, ProductUnit.RETURNED):
                shelf[key] += 1
            else:                               # early return / at Navex depot
                coming_back[key] += 1

    items = []
    for key, n14 in q14.items():
        root, variant = info[key]
        rate, n_fin, rate_basis = rate_for(root.id)
        ordered_per_day = max(n14 / 14.0, q7.get(key, 0) / 7.0)
        speed = ordered_per_day * rate
        reserved = pending.get(key, 0) * rate
        available = shelf.get(key, 0) - reserved
        days_left = (max(0.0, available) / speed) if speed > 0 else None
        if available <= 0:
            status = "rupture"
        elif days_left is not None and days_left < STOCK_LEAD_DAYS:
            status = "rouge"
        elif days_left is not None and days_left < STOCK_LEAD_DAYS + 7:
            status = "orange"
        else:
            status = "vert"
        need = speed * (STOCK_LEAD_DAYS + STOCK_COVER_DAYS) - available
        reorder = max(0, math.ceil(need)) if status != "vert" else 0
        items.append({
            "product": root.name, "code": root.code, "variant_id": variant.id,
            "colour": variant.color_label or variant.color_name,
            "size": SIZE_LETTERS.get(key[2], key[2]),
            "status": status,
            "important": speed >= STOCK_MIN_SPEED,
            "on_shelf": shelf.get(key, 0), "coming_back": coming_back.get(key, 0),
            "waiting_orders_units": pending.get(key, 0),
            "reserved_expected": round(reserved, 1),
            "available": round(available, 1),
            "ordered_14d": n14, "ordered_7d": q7.get(key, 0),
            "paid_rate_pct": round(rate * 100), "paid_rate_basis": rate_basis,
            "real_sales_per_day": round(speed, 2),
            "days_left": round(days_left, 1) if days_left is not None else None,
            "runs_out_on": (today + timedelta(days=int(days_left))).isoformat()
                           if days_left is not None else None,
            "reorder_units": reorder,
        })
    order_rank = {"rupture": 0, "rouge": 1, "orange": 2, "vert": 3}
    # Worst status first; inside a status the BIG sellers first (a size that
    # sold once in 2 weeks matters less than one selling 2 a day).
    items.sort(key=lambda r: (not r["important"], order_rank[r["status"]],
                              -r["real_sales_per_day"]))
    counts = {k: sum(1 for r in items if r["status"] == k) for k in order_rank}

    # Totals per product (all colours and sizes) and per product + colour, so
    # "how many Gillet do we sell a day?" has an answer.
    def _total(rows):
        speed = sum(r["real_sales_per_day"] for r in rows)
        avail = sum(max(0.0, r["available"]) for r in rows)
        return {
            "ordered_14d": sum(r["ordered_14d"] for r in rows),
            "ordered_7d": sum(r["ordered_7d"] for r in rows),
            "ordered_per_day_7d": round(sum(r["ordered_7d"] for r in rows) / 7.0, 1),
            "real_sales_per_day": round(speed, 1),
            "on_shelf": sum(r["on_shelf"] for r in rows),
            "available": round(avail, 1),
            "days_left_all_sizes": round(avail / speed, 1) if speed > 0 else None,
            "sizes_in_rupture": sum(1 for r in rows if r["status"] == "rupture"),
            "reorder_units": sum(r["reorder_units"] for r in rows),
        }
    by_prod = defaultdict(list); by_colour = defaultdict(list)
    for r in items:
        by_prod[r["product"]].append(r)
        by_colour[(r["product"], r["colour"])].append(r)
    products = []
    for name, rows in by_prod.items():
        entry = {"product": name, **_total(rows), "colours": []}
        for (pn, colour), crow in by_colour.items():
            if pn == name:
                entry["colours"].append({"colour": colour, **_total(crow)})
        entry["colours"].sort(key=lambda c: -c["real_sales_per_day"])
        products.append(entry)
    products.sort(key=lambda p: -p["real_sales_per_day"])

    return {
        "today": today.isoformat(),
        "products": products,
        "rules": {"restock_days": STOCK_LEAD_DAYS, "cover_after_restock_days": STOCK_COVER_DAYS,
                  "paid_rate_window_days": STOCK_RATE_WINDOW,
                  "red_if_days_left_below": STOCK_LEAD_DAYS,
                  "orange_if_days_left_below": STOCK_LEAD_DAYS + 7},
        "overall_paid_rate_pct": round(overall_rate * 100),
        "counts": counts,
        "items": items,
        "units_without_colour_or_size": sum(no_detail.values()),
    }


def models_Q_family(root_ids):
    from django.db.models import Q
    return Q(id__in=root_ids) | Q(parent_product_id__in=root_ids)


def _stock_prompt(task, data):
    urgent = [{k: r[k] for k in ("product", "colour", "size", "status", "available",
                                  "real_sales_per_day", "days_left", "reorder_units")}
              for r in data["items"] if r["status"] != "vert" and r["important"]][:25]
    minor = sum(1 for r in data["items"] if r["status"] != "vert" and not r["important"])
    parts = [
        "Voici l'état du stock calculé par le logiciel, par produit x couleur x taille, "
        "pour ce qui se vend en ce moment. Ce sont les seuls chiffres que tu peux citer.",
        "Définitions : paid_rate_pct = part des commandes récentes de ce produit qui finissent "
        "PAYÉES (les autres reviennent ou sont annulées) ; real_sales_per_day = commandes par jour "
        "x ce taux = pièces qui partent vraiment ; available = stock en rayon − commandes pas "
        "encore expédiées x ce taux ; days_left = jours avant rupture ; reorder_units = pièces "
        "à produire/commander pour couvrir le délai de réassort (2 semaines) + 2 semaines.",
        "status : rupture = plus rien de disponible ; rouge = sera en rupture AVANT qu'un "
        "réassort lancé aujourd'hui arrive (urgent) ; orange = à lancer cette semaine ; vert = ok.",
        "CHIFFRES (JSON) — seulement les articles qui se vendent vraiment, déjà triés "
        "du plus vendu au moins vendu :",
        json.dumps({"today": data["today"], "overall_paid_rate_pct": data["overall_paid_rate_pct"],
                    "top_products_totals": [{k: v for k, v in pr.items() if k != "colours"}
                                            for pr in data.get("products", [])[:10]],
                    "items": urgent, "petites_ventes_en_alerte": minor,
                    "articles_ok": data["counts"].get("vert", 0)}, ensure_ascii=False),
    ]
    parts += _common_prompt_tail(task)
    parts.append(
        "Écris un message court comme un WhatsApp au patron, 8 lignes maximum : "
        "une ligne par produit + couleur, avec ses tailles regroupées. Exemple de forme : "
        "« Veste Ferrari noire : M et XXL déjà en rupture, XL reste 2 jours. Refaire ~50 M, ~22 XXL. » "
        "Utilise le NOM COMPLET du produit (jamais un code), les tailles en lettres (S, M, L, XL), "
        "jamais de chiffres négatifs (dis « déjà en rupture »), arrondis les jours. Commence par "
        "les plus vendus. Termine par une ligne : combien de petites ventes en alerte et "
        "« le reste est ok ».")
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Marketing figures: real profit per Meta campaign
# ---------------------------------------------------------------------------
# Order status buckets (v2 Order) for ad performance.
NOT_SHIPPED = ("non_confirmee", "injoignable", "pas_serieux", "rappeler_plus_tard",
               "annulee", "supprime_navex")
PENDING = ("confirmee", "en_cours", "au_magasin")
DELIVERED = ("livree", "payee")
RETURNED = ("returning", "returned")

# Verdict rules (computed by code, so the AI never decides on a whim).
MIN_SPEND_TO_JUDGE = Decimal("30")    # below this, too early to judge
MIN_ORDERS_TO_SCALE = 5
STOP_RETURN_RATE = 50.0               # % of finished orders returned
SCALE_MAX_RETURN_RATE = 30.0
MIN_FINISHED_FOR_RATE = 4             # finished orders needed to trust a return rate
PAID_RATE_LOOKBACK_DAYS = 45          # window for the shop-wide "really paid" rate


def _shop_success_rate(date_to):
    """Share of SHIPPED orders that end delivered/paid (vs returned), measured on
    finished orders of the last weeks. Used for campaigns too young to have their
    own rate. None if there is no history."""
    from django.db.models import Count, Q
    agg = (Order.objects.filter(created_at__date__gt=date_to - timedelta(days=PAID_RATE_LOOKBACK_DAYS),
                                created_at__date__lte=date_to, exchange_of__isnull=True)
           .aggregate(ok=Count("id", filter=Q(status__in=DELIVERED)),
                      ko=Count("id", filter=Q(status__in=RETURNED))))
    n = (agg["ok"] or 0) + (agg["ko"] or 0)
    return (agg["ok"] / n) if n >= MIN_FINISHED_FOR_RATE else None


def _verdict(c):
    """scale / watch / stop / untracked + the reason, from the campaign figures."""
    spend = Decimal(str(c["spend"]))
    if c["leads"] == 0 and not c["tracked"]:
        # We simply cannot see this campaign's orders (e.g. Converty orders carry
        # no campaign name and the ad has no offer link). Never call it a loser.
        return "untracked", ("aucune commande rattachée : liez cette pub à son "
                             "offre dans « Ads & offres » pour la juger")
    rr = c["return_rate_pct"]
    rr_known = c["finished"] >= MIN_FINISHED_FOR_RATE
    if spend < MIN_SPEND_TO_JUDGE and c["confirmed"] < 3:
        return "watch", "trop tôt pour juger (peu de dépense et de commandes)"
    if rr_known and rr >= STOP_RETURN_RATE:
        return "stop", f"{rr:.0f}% des commandes terminées reviennent en retour"
    # Judge on the EXPECTED profit: orders still on the way only count for the
    # share that really ends up paid (owner: "confirmée" is not a sale).
    profit = c.get("expected_profit", c["est_profit"])
    if profit < 0 and spend >= MIN_SPEND_TO_JUDGE:
        return "stop", "la pub coûte plus que la marge des commandes qui seront vraiment payées"
    if (profit > 0 and c["confirmed"] >= MIN_ORDERS_TO_SCALE
            and (not rr_known or rr < SCALE_MAX_RETURN_RATE)):
        return "scale", "rentable avec assez de commandes et peu de retours"
    return "watch", "résultat moyen ou pas encore assez clair"


def _in_stock_by_product(product_ids):
    from django.db.models import Count
    rows = (ProductUnit.objects.filter(variant__product_id__in=product_ids,
                                       status=ProductUnit.IN_STOCK)
            .values("variant__product_id").annotate(n=Count("id")))
    return {r["variant__product_id"]: r["n"] for r in rows}


def compute_marketing(date_from, date_to, with_previous=True):
    """Per-campaign performance for orders CREATED in [date_from, date_to].

    Each order is attributed to ONE campaign: the campaign the customer came
    from (captured on the Messenger/Instagram conversation), else the ad linked
    to an offer in the order (same rule as the Ads & offres page), else Barats.tn
    carousel ads for orders on the Barats.tn page, else "organic".
    est_profit = (net sales − purchase cost) of shipped orders not returned
                 − ad spend − 1 TND per return.
    Orders still on the way may yet be returned: the return rate is measured
    only on finished orders (delivered or returned).
    """
    try:
        from .views import _meta_fetch_spend_by_campaign
        spend_map = _meta_fetch_spend_by_campaign(date_from, date_to) or {}
        ads_ok = bool(spend_map)
    except Exception:
        spend_map, ads_ok = {}, False

    ads = list(Ad.objects.prefetch_related("links__offer__products").all())
    ad_by_cid = {a.campaign_id: a for a in ads if a.campaign_id}

    camps = {}   # key -> row

    def camp(key, name, status=""):
        c = camps.get(key)
        if c is None:
            c = camps[key] = {
                "name": name, "status": status, "spend": Decimal("0"),
                "leads": 0, "not_shipped": 0, "pending": 0, "delivered": 0,
                "returned": 0, "net_sales": Decimal("0"), "cost": Decimal("0"),
                "product_ids": set(),
            }
        return c

    barats_key = "barats_carousel"
    for cid, v in spend_map.items():
        a = ad_by_cid.get(cid)
        if a is not None and a.attribution == Ad.ATTR_BARATS:
            c = camp(barats_key, "Barats.tn (carrousel, toutes pubs)")
        else:
            c = camp(cid, v.get("name") or (a.campaign_name if a else cid),
                     a.effective_status if a else "")
        c["spend"] += Decimal(str(v.get("spend", 0) or 0))

    # Attribution maps.
    name_to_key, adid_to_key = {}, {}
    offer_page_to_key, offer_any_to_key = {}, {}
    for a in ads:
        key = barats_key if a.attribution == Ad.ATTR_BARATS else (a.campaign_id or f"ad{a.id}")
        adid_to_key[a.id] = key
        if a.campaign_name:
            name_to_key.setdefault(a.campaign_name.strip().lower(), key)
        if a.attribution == Ad.ATTR_BARATS:
            continue
        for lk in a.links.all():
            if lk.sales_page_id:
                offer_page_to_key.setdefault((lk.offer_id, lk.sales_page_id), key)
            else:
                offer_any_to_key.setdefault(lk.offer_id, key)
    for cid, v in spend_map.items():
        if v.get("name"):
            name_to_key.setdefault(v["name"].strip().lower(),
                                   adid_to_key.get(getattr(ad_by_cid.get(cid), "id", None), cid))
    key_names = {adid_to_key[a.id]: a.campaign_name for a in ads}
    key_status = {adid_to_key[a.id]: a.effective_status for a in ads}
    key_products = {}
    for a in ads:
        ps = key_products.setdefault(adid_to_key[a.id], set())
        for lk in a.links.all():
            ps.update(op.product_id for op in lk.offer.products.all())

    orders = (Order.objects
              .filter(created_at__date__gte=date_from, created_at__date__lte=date_to,
                      exchange_of__isnull=True)
              .select_related("sales_page")
              .prefetch_related("order_offers", "lines__product",
                                "messenger_conversations"))
    organic = camp("organic", "Sans pub (organique / non attribué)")
    for o in orders:
        key = None
        for cv in o.messenger_conversations.all():
            for nm in (cv.source_campaign_name, cv.source_campaign):
                nm = (nm or "").strip().lower()
                if nm and nm in name_to_key:
                    key = name_to_key[nm]
                    break
            if key is None and cv.matched_ad_id in adid_to_key:
                key = adid_to_key[cv.matched_ad_id]
            if key:
                break
        if key is None:
            for oo in o.order_offers.all():
                key = (offer_page_to_key.get((oo.offer_id, o.sales_page_id))
                       or offer_any_to_key.get(oo.offer_id))
                if key:
                    break
        if key is None and o.sales_page and o.sales_page.name.strip().lower() == "barats.tn" \
                and barats_key in camps:
            key = barats_key
        c = camps.get(key) if key else organic
        if c is None:   # attributed to an ad with no spend in the period
            c = camp(key, key_names.get(key, key), key_status.get(key, ""))
        c["leads"] += 1
        if o.status in NOT_SHIPPED:
            c["not_shipped"] += 1
            continue
        if o.status in RETURNED:
            c["returned"] += 1
            continue
        c["delivered" if o.status in DELIVERED else "pending"] += 1
        c["net_sales"] += (o.total or Decimal("0")) - (o.delivery_fee or Decimal("0"))
        c["cost"] += sum((ln.product.buy_price * ln.quantity for ln in o.lines.all()),
                         Decimal("0"))

    all_pids = set().union(*key_products.values()) if key_products else set()
    stock = _in_stock_by_product(all_pids) if all_pids else {}
    from .models import Product
    prod_info = {p.id: p for p in Product.objects.filter(id__in=all_pids)}

    shop_rate = _shop_success_rate(date_to)
    rows = []
    for key, c in camps.items():
        if c["spend"] <= 0 and c["leads"] == 0:
            continue
        confirmed = c["pending"] + c["delivered"] + c["returned"]
        finished = c["delivered"] + c["returned"]
        margin = c["net_sales"] - c["cost"]
        est_profit = margin - c["spend"] - RETURN_FEE * c["returned"]
        # Orders still on the way: only the share that really gets paid counts.
        if finished >= MIN_FINISHED_FOR_RATE:
            rate, rate_src = c["delivered"] / finished, "campagne"
        elif shop_rate is not None:
            rate, rate_src = shop_rate, "boutique"
        else:
            rate, rate_src = (c["delivered"] / finished if finished else 1.0), "campagne"
        shipped_kept = c["pending"] + c["delivered"]
        unit_margin = (margin / shipped_kept) if shipped_kept else Decimal("0")
        r = Decimal(str(round(rate, 4)))
        exp_lost = c["pending"] * (1 - r)
        expected_profit = (margin - unit_margin * exp_lost - c["spend"]
                           - RETURN_FEE * (c["returned"] + exp_lost))
        expected_paid = c["delivered"] + c["pending"] * r
        low_stock = []
        for pid in sorted(key_products.get(key, ())):
            p = prod_info.get(pid)
            n = stock.get(pid, 0)
            if p and not p.archived and n <= max(p.alert_threshold, 3):
                low_stock.append({"product": p.name, "in_stock": n})
        row = {
            "name": c["name"], "meta_status": c["status"] or "",
            # Can we see this campaign's orders at all? Yes if it is the Barats
            # carousel pool, or the ad is linked to an offer, or it already got
            # at least one order through the captured conversation campaign.
            "tracked": key == barats_key or bool(key_products.get(key)) or c["leads"] > 0,
            "spend": _f(c["spend"]), "leads": c["leads"],
            "not_shipped": c["not_shipped"], "confirmed": confirmed,
            "pending": c["pending"], "delivered": c["delivered"],
            "returned": c["returned"], "finished": finished,
            "return_rate_pct": round(100 * c["returned"] / finished, 1) if finished else 0,
            "confirm_rate_pct": round(100 * confirmed / c["leads"], 1) if c["leads"] else 0,
            "cost_per_confirmed": _f(c["spend"] / confirmed) if confirmed else None,
            "net_sales": _f(c["net_sales"]), "margin": _f(margin),
            "est_profit": _f(est_profit), "low_stock_products": low_stock[:5],
            "paid_rate_pct": round(100 * rate, 1), "paid_rate_source": rate_src,
            "expected_paid_orders": round(float(expected_paid), 1),
            "expected_profit": _f(expected_profit),
            "cost_per_paid_order": (_f(c["spend"] / expected_paid)
                                    if expected_paid > 0 else None),
            "is_organic": key == "organic",
        }
        if key == "organic":
            row["verdict"], row["reason"] = None, ""
        else:
            row["verdict"], row["reason"] = _verdict(row)
        rows.append(row)
    rows.sort(key=lambda r: (r["is_organic"], -r["spend"]))

    paid = [r for r in rows if not r["is_organic"]]
    tot_spend = sum(r["spend"] for r in paid)
    tot_conf = sum(r["confirmed"] for r in paid)
    data = {
        "period": {"from": date_from.isoformat(), "to": date_to.isoformat(),
                   "days": (date_to - date_from).days + 1},
        "ads_available": ads_ok,
        "totals": {
            "ad_spend": round(tot_spend, 3),
            "ad_orders_confirmed": tot_conf,
            "cost_per_confirmed": round(tot_spend / tot_conf, 3) if tot_conf else None,
            "ad_est_profit": round(sum(r["est_profit"] for r in paid), 3),
            "ad_expected_profit": round(sum(r["expected_profit"] for r in paid), 3),
            "ad_expected_paid_orders": round(sum(r["expected_paid_orders"] for r in paid), 1),
            "cost_per_paid_order": (round(tot_spend / sum(r["expected_paid_orders"] for r in paid), 3)
                                    if sum(r["expected_paid_orders"] for r in paid) > 0 else None),
            "shop_paid_rate_pct": round(100 * shop_rate, 1) if shop_rate is not None else None,
            "campaigns": len(paid),
            "scale": sum(1 for r in paid if r["verdict"] == "scale"),
            "watch": sum(1 for r in paid if r["verdict"] == "watch"),
            "stop": sum(1 for r in paid if r["verdict"] == "stop"),
            "untracked": sum(1 for r in paid if r["verdict"] == "untracked"),
            "untracked_spend": round(sum(r["spend"] for r in paid
                                         if r["verdict"] == "untracked"), 3),
        },
        "rules": {
            "min_spend_to_judge": _f(MIN_SPEND_TO_JUDGE),
            "stop_if_return_rate_pct_at_least": STOP_RETURN_RATE,
            "scale_needs_orders": MIN_ORDERS_TO_SCALE,
            "scale_max_return_rate_pct": SCALE_MAX_RETURN_RATE,
        },
        "campaigns": rows[:25],
    }
    if with_previous:
        length = date_to - date_from
        prev_to = date_from - timedelta(days=1)
        prev = compute_marketing(prev_to - length, prev_to, with_previous=False)
        data["previous_period"] = {"period": prev["period"], **prev["totals"]}
    return data


# ---------------------------------------------------------------------------
# Ads by OFFER (owner's method, 2026-12-03): every campaign name contains the
# offer it sells ("Converty | Veste Ferrari Double Face vid Rouge"). Nour adds up
# the spend of all the ads of one offer, takes that offer's sales from
# Statistiques > Offres, and gets the real cost per order. No manual links.
# ---------------------------------------------------------------------------
ADS_HIGH_COST_FACTOR = 1.5     # cost per paid order > 1.5x the average -> "trop cher"
ADS_CHEAP_FACTOR = 0.75        # < 0.75x the average -> "pas cher"


def _compact(s):
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(ch for ch in s.lower() if ch.isalnum() and ord(ch) < 128)


def _words(s):
    import re
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return set(re.findall(r"[a-z0-9]+", s))


def match_campaign_offer(campaign_name, offer_names):
    """Which offer a campaign advertises, read from its name. Returns the offer
    name or None.
    1) the offer name (spaces/accents/case ignored) appears inside the campaign
       name -> the longest such offer wins ("Veste Ferrari Double Face" inside
       "Traffic | Veste Ferrari Double Face noir");
    2) else every word after the last "|" belongs to exactly one offer
       ("Barats | tnf" -> "Bombers Double Face TNF")."""
    cc = _compact(campaign_name)
    hits = [n for n in offer_names if len(_compact(n)) >= 4 and _compact(n) in cc]
    if hits:
        return max(hits, key=lambda n: len(_compact(n)))
    tail = _words((campaign_name or "").split("|")[-1])
    if tail:
        owners = [n for n in offer_names if tail <= _words(n)]
        if len(owners) == 1:
            return owners[0]
    return None


def compute_ads(date_from, date_to, with_previous=True):
    """Spend of all the ads of each offer, against that offer's sales on
    Statistiques > Offres over the same days."""
    from .models import Offer
    from .views import _meta_fetch_spend_by_campaign, _stats_offres_data
    try:
        spend_map = _meta_fetch_spend_by_campaign(date_from, date_to) or {}
    except Exception:
        spend_map = {}
    per_offer, _tot = _stats_offres_data(date_from, date_to)

    # One group per offer NAME (duplicate offers with the same name merge).
    groups = {}

    def group(name):
        key = _compact(name)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"offer": name, "campaigns": [], "spend": 0.0,
                               "orders": 0, "sortie": 0, "payee": 0, "livree": 0,
                               "retour": 0, "encours": 0, "annulee": 0, "injrap": 0}
        return g

    for r in per_offer:
        g = group(r["offer"])
        for k in ("sortie", "payee", "livree", "retour", "encours", "annulee", "injrap"):
            g[k] += r.get(k, 0)
        g["orders"] += r.get("total", 0)

    offer_names = sorted({g["offer"] for g in groups.values()}
                         | set(Offer.objects.values_list("name", flat=True)))
    unmatched = []
    for cid, v in spend_map.items():
        name = (v.get("name") or cid).strip()
        spend = float(v.get("spend") or 0)
        if spend <= 0:
            continue
        hit = match_campaign_offer(name, offer_names)
        if hit is None:
            unmatched.append({"campaign": name, "spend": round(spend, 3)})
            continue
        g = group(hit)
        g["campaigns"].append({"campaign": name, "spend": round(spend, 3)})
        g["spend"] += spend

    shop_rate = _shop_success_rate(date_to)
    rows = []
    for g in groups.values():
        if g["spend"] <= 0:
            continue
        ok = g["payee"] + g["livree"]
        finished = ok + g["retour"]
        if finished >= MIN_FINISHED_FOR_RATE:
            rate, src = ok / finished, "offre"
        elif shop_rate is not None:
            rate, src = shop_rate, "boutique"
        else:
            rate, src = (ok / finished if finished else 1.0), "offre"
        expected_paid = ok + g["encours"] * rate
        g["campaigns"].sort(key=lambda c: -c["spend"])
        rows.append({
            **g, "spend": round(g["spend"], 3),
            "paid_rate_pct": round(100 * rate, 1), "paid_rate_source": src,
            "retour_pct": round(100 * g["retour"] / g["sortie"], 1) if g["sortie"] else 0.0,
            "expected_paid_orders": round(expected_paid, 1),
            "cost_per_order": round(g["spend"] / g["orders"], 2) if g["orders"] else None,
            "cost_per_sortie": round(g["spend"] / g["sortie"], 2) if g["sortie"] else None,
            "cost_per_paid_order": round(g["spend"] / expected_paid, 2) if expected_paid > 0 else None,
        })
    rows.sort(key=lambda r: -r["spend"])

    tot_spend = sum(r["spend"] for r in rows)
    tot_paid = sum(r["expected_paid_orders"] for r in rows)
    avg_paid = (tot_spend / tot_paid) if tot_paid else None
    for r in rows:
        cpp = r["cost_per_paid_order"]
        if r["orders"] == 0 and r["spend"] >= float(MIN_SPEND_TO_JUDGE):
            r["flag"] = "aucune_commande"
        elif cpp is None or avg_paid is None:
            r["flag"] = "pas_assez_de_donnees"
        elif cpp > ADS_HIGH_COST_FACTOR * avg_paid:
            r["flag"] = "trop_cher"
        elif cpp < ADS_CHEAP_FACTOR * avg_paid:
            r["flag"] = "pas_cher"
        else:
            r["flag"] = "normal"
    unmatched.sort(key=lambda c: -c["spend"])
    data = {
        "period": {"from": date_from.isoformat(), "to": date_to.isoformat(),
                   "days": (date_to - date_from).days + 1},
        "ads_available": bool(spend_map),
        "totals": {
            "ad_spend": round(tot_spend + sum(c["spend"] for c in unmatched), 3),
            "matched_spend": round(tot_spend, 3),
            "unmatched_spend": round(sum(c["spend"] for c in unmatched), 3),
            "orders": sum(r["orders"] for r in rows),
            "expected_paid_orders": round(tot_paid, 1),
            "avg_cost_per_order": (round(tot_spend / sum(r["orders"] for r in rows), 2)
                                   if sum(r["orders"] for r in rows) else None),
            "avg_cost_per_paid_order": round(avg_paid, 2) if avg_paid else None,
            "shop_paid_rate_pct": round(100 * shop_rate, 1) if shop_rate is not None else None,
            "offers_with_ads": len(rows),
        },
        "rules": {"trop_cher_if_cost_per_paid_above_x_avg": ADS_HIGH_COST_FACTOR,
                  "pas_cher_if_below_x_avg": ADS_CHEAP_FACTOR,
                  "aucune_commande_if_spend_at_least": float(MIN_SPEND_TO_JUDGE)},
        "offers": rows[:30],
        "unmatched_campaigns": unmatched[:20],
    }
    if with_previous:
        length = date_to - date_from
        prev_to = date_from - timedelta(days=1)
        prev = compute_ads(prev_to - length, prev_to, with_previous=False)
        data["previous_period"] = {"period": prev["period"], **prev["totals"]}
    return data


def _ads_offer_prompt(task, data):
    parts = [
        "Voici les pubs Meta regroupées PAR OFFRE, calculées par le logiciel (montants en "
        "TND). Ce sont les seuls chiffres que tu as le droit d'utiliser.",
        "Méthode du patron : toutes les pubs d'une même offre (ex. les 3 pubs Veste Ferrari) "
        "sont additionnées (spend, et la liste 'campaigns'), puis comparées aux ventes de "
        "cette offre dans Statistiques > Offres sur les mêmes jours. orders = commandes "
        "reçues ; sortie = expédiées ; payee/livree = vraiment réussies ; retour ; encours = "
        "en route. paid_rate_pct = part des commandes terminées vraiment payées (de l'offre, "
        "ou de toute la boutique si l'offre a trop peu de commandes terminées). "
        "cost_per_order = pub / commandes reçues ; cost_per_paid_order = pub / commandes qui "
        "seront vraiment payées (LE chiffre clé). flag : trop_cher = coût par commande payée "
        "bien au-dessus de la moyenne, pas_cher = bien en dessous, aucune_commande = de la "
        "pub sans aucune commande. unmatched_campaigns = pubs dont le nom ne contient aucun "
        "nom d'offre : dis au patron de les renommer « Page | Nom de l'offre ».",
        "CHIFFRES (JSON):",
        json.dumps(data, ensure_ascii=False),
    ]
    parts += _common_prompt_tail(task)
    parts.append(
        "Écris un message court comme un WhatsApp au patron, 10 lignes maximum. Ligne 1 : "
        "pub totale, commandes, coût moyen par commande et par commande payée (compare à la "
        "période d'avant si elle est là). Puis une ligne par offre, de la plus grosse dépense "
        "à la plus petite : nom de l'offre, nombre de pubs, pub totale, commandes, coût par "
        "commande et par commande payée, et ⛔ si trop_cher ou aucune_commande, 🚀 si "
        "pas_cher. Termine par les pubs non reconnues (montant total). Arrondis. Tu "
        "RECOMMANDES seulement : le patron décide et agit dans Ads Manager.")
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Running tasks
# ---------------------------------------------------------------------------
def period_for(key, today=None):
    """Named periods used by the office buttons and the daily cron."""
    today = today or timezone.localdate()
    if key == "yesterday":
        d = today - timedelta(days=1)
        return d, d, "Hier"
    if key == "last7":
        return today - timedelta(days=7), today - timedelta(days=1), "7 derniers jours"
    if key == "last14":
        return today - timedelta(days=14), today - timedelta(days=1), "14 derniers jours"
    if key == "month":
        return today.replace(day=1), today, "Ce mois-ci"
    if key == "last_month":
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last, "Le mois dernier"
    raise ValueError(f"unknown period {key!r}")


ROLE_TASK_TITLES = {
    AIEmployee.ROLE_FINANCE: "Bénéfice / pertes",
    AIEmployee.ROLE_MARKETING: "Pubs : garder / surveiller / arrêter",
    AIEmployee.ROLE_STOCK: "Stock : ruptures à venir",
}
# The period each employee reports on in the automatic morning run.
ROLE_DAILY_PERIOD = {
    # 14 days: recent days are still open (orders en cours), older ones are
    # closed, so the report shows both the exact and the provisional profit.
    AIEmployee.ROLE_FINANCE: "last14",
    AIEmployee.ROLE_MARKETING: "last7",   # one day is too little to judge an ad
    AIEmployee.ROLE_STOCK: "last14",      # the stock forecast uses its own windows
}


def create_task(employee, date_from, date_to, label, instruction="",
                user=None, triggered_by="owner"):
    title = ROLE_TASK_TITLES.get(employee.role, "Tâche")
    return AITask.objects.create(
        employee=employee,
        title=f"{title} — {label}",
        instruction=(instruction or "")[:2000],
        period_from=date_from, period_to=date_to,
        triggered_by=triggered_by, requested_by=user,
    )


# Back-compat name used by the first version.
create_finance_task = create_task


def _common_prompt_tail(task):
    parts = []
    if task.instruction:
        parts.append("QUESTION DU PATRON : " + task.instruction)
    parts.append(
        f"La période analysée s'appelle « {task.title} » "
        f"(du {task.period_from} au {task.period_to}) ; nous sommes le "
        f"{timezone.localdate()}. Nomme-la correctement (ex. البارح pour hier, "
        "ce n'est pas اليوم).")
    parts.append(
        "Langue : darija TUNISIENNE uniquement (برشة، شنوة، علاش، البارح، اليوم، "
        "توة). Jamais de mots égyptiens (النهارده، إمبارح، دلوقتي، كده).")
    return parts


def _finance_prompt(task, data):
    parts = [
        "Voici les chiffres calculés par le logiciel pour la période demandée "
        "(montants en dinars tunisiens, TND). Ce sont les seuls chiffres "
        "que tu as le droit d'utiliser.",
        "Définitions : sales_catalog_price = ventes au prix catalogue ; "
        "cash_collected_by_navex = argent réellement encaissé par Navex (inclut "
        "les frais de livraison payés par le client et les réductions) ; "
        "net_profit = marge brute − frais de retour − publicité − dépenses.",
        "pages_by_day = LA MÉTHODE DU PATRON (sa page Statistiques > Pages), jour par "
        "jour : pour chaque page de vente, commandes (sortie, payée, livrée, retour, "
        "en cours), pub de la veille (J-1), coût par commande (sur la base indiquée : "
        "'sortie' tant qu'il reste des commandes en cours, 'payée+livrée' quand tout "
        "est réglé) et bénéfice (commandes payées − livraison − prix d'achat − pub). "
        "status 'closed_exact' = plus aucune commande en cours ni livrée non payée : "
        "le bénéfice de ce jour est EXACT. 'open_provisional' = encore des commandes en "
        "route : bénéfice provisoire (il montera quand elles seront payées). "
        "profit_day = bénéfice des pages − pub test − pub non assignée. Donne d'abord "
        "le bénéfice EXACT des jours fermés, puis les jours encore ouverts, puis quelle "
        "page gagne et laquelle perd, et le coût par commande de chaque page.",
        "CHIFFRES (JSON):",
        json.dumps(data, ensure_ascii=False, indent=1),
    ]
    parts += _common_prompt_tail(task)
    parts.append("Écris ton rapport maintenant (max ~200 mots) et termine-le "
                 "complètement, avec les actions de la semaine.")
    return "\n\n".join(parts)


def _ads_brief(data, limit=25):
    """The campaign figures an ads report / chat / call needs, without noise."""
    keep = ("name", "meta_status", "verdict", "reason", "spend", "leads", "confirmed",
            "not_shipped", "pending", "delivered", "returned", "return_rate_pct",
            "paid_rate_pct", "paid_rate_source", "expected_paid_orders",
            "cost_per_paid_order", "expected_profit", "low_stock_products")
    return {
        "period": data["period"], "ads_available": data["ads_available"],
        "totals": data["totals"], "rules": data["rules"],
        "previous_period": data.get("previous_period"),
        "campaigns": [{k: r.get(k) for k in keep} for r in data["campaigns"][:limit]],
    }


def _marketing_prompt(task, data):
    parts = [
        "Voici la performance de chaque campagne Meta, calculée par le logiciel "
        "(montants en TND). Ce sont les seuls chiffres que tu as le droit d'utiliser.",
        "Définitions : leads = commandes reçues ; not_shipped = annulées / injoignables / "
        "pas sérieux ; pending = en route (peuvent encore revenir) ; delivered = livrées "
        "ou payées ; returned = retours. paid_rate_pct = part des commandes expédiées qui "
        "finissent VRAIMENT payées (de la campagne si elle a assez de commandes terminées, "
        "sinon celle de toute la boutique : paid_rate_source). expected_paid_orders = "
        "livrées + en route x ce taux. cost_per_paid_order = pub / commandes qui seront "
        "vraiment payées (LE chiffre clé). expected_profit = marge des commandes qui seront "
        "vraiment payées − pub − 1 DT par retour. Une commande confirmée n'est PAS une vente.",
        "verdict = décision calculée par des règles fixes (scale = augmenter, watch = "
        "surveiller, stop = arrêter, untracked = on ne voit pas ses commandes) avec sa "
        "raison : explique-la, ne la change pas. Une campagne 'untracked' n'est PAS une "
        "mauvaise pub : dis au patron de la lier à son offre dans « Ads & offres », ne "
        "recommande jamais de l'arrêter.",
        "CHIFFRES (JSON):",
        json.dumps(_ads_brief(data), ensure_ascii=False),
    ]
    parts += _common_prompt_tail(task)
    parts.append(
        "Écris un message court comme un WhatsApp au patron, 10 lignes maximum. "
        "Ligne 1 : pub dépensée, commandes qui seront vraiment payées, coût par commande "
        "payée et bénéfice attendu (compare à la période d'avant si elle est là). Puis "
        "« ⛔ à arrêter » (combien chacune fait perdre), « 🚀 à augmenter », « 👀 à "
        "surveiller » : une ligne par campagne avec son nom tel quel et la raison en "
        "quelques mots. Signale une pub qui pousse un produit presque en rupture "
        "(low_stock_products). Pas de chiffres négatifs bruts (dis « perd 24 DT »), "
        "arrondis. Tu RECOMMANDES seulement : le patron décide et agit lui-même dans "
        "Ads Manager.")
    return "\n\n".join(parts)


WORKERS = {
    AIEmployee.ROLE_FINANCE: (compute_finance, _finance_prompt),
    AIEmployee.ROLE_MARKETING: (compute_ads, _ads_offer_prompt),
    AIEmployee.ROLE_STOCK: (compute_stock, _stock_prompt),
}
# Employees whose brain is luna (OpenAI, cheap) instead of Claude.
LUNA_ROLES = {AIEmployee.ROLE_STOCK, AIEmployee.ROLE_MARKETING}


def _uses_luna(role):
    """Every employee runs on luna when OpenAI is set up (owner 2026-12-10:
    no more Claude Sonnet for the finance employee either). Claude only when
    the agent is switched back to Claude / no OpenAI key."""
    if role in LUNA_ROLES:
        return True
    try:
        from .views import _agent_on
        return bool(_agent_on())
    except Exception:
        return False


def _luna_model():
    from .views import _cfg, _openai_model
    return (_cfg("AI_OFFICE_STOCK_MODEL", "") or _openai_model() or "gpt-6-luna").strip()


def _luna(prompt, system, errbox):
    """luna is a reasoning model: it needs a big max_tokens or it answers empty.
    Returns (text, model_that_answered); _openai_generate falls back to Claude
    on any OpenAI failure, and usedbox says which one really answered."""
    from .views import _openai_generate
    used = []
    text = _openai_generate(prompt, max_tokens=8000, system=system or None,
                            model=_luna_model(), errbox=errbox, timeout=80, usedbox=used)
    return text, (used[-1] if used else _luna_model())


def run_task(task):
    """Execute a task synchronously. Never raises: errors land on the task."""
    from .views import _cfg, _claude_generate

    task.status = AITask.WORKING
    task.started_at = timezone.now()
    task.error = ""
    task.save(update_fields=["status", "started_at", "error"])
    try:
        worker = WORKERS.get(task.employee.role)
        if worker is None:
            raise ValueError(f"no worker for role {task.employee.role}")
        compute, build_prompt = worker
        data = compute(task.period_from, task.period_to)
        task.result_data = data
        task.save(update_fields=["result_data"])

        errbox = []
        if _uses_luna(task.employee.role):
            text, answered_by = _luna(build_prompt(task, data),
                                      task.employee.job_description, errbox)
            task.result_data = {**data, "answered_by": answered_by}
            task.save(update_fields=["result_data"])
        else:
            model = (_cfg("AI_OFFICE_MODEL", "") or DEFAULT_MODEL).strip()
            text = _claude_generate(
                build_prompt(task, data), max_tokens=3000, temperature=None,
                system=task.employee.job_description or None, model=model,
                errbox=errbox, timeout=60,
            )
        if text:
            task.result_text = text.strip()
        else:
            task.error = ("Les chiffres sont prêts, mais l'explication IA a échoué. "
                          + "; ".join(errbox))[:2000]
        task.status = AITask.DONE
    except Exception as exc:  # keep the office alive whatever happens
        task.status = AITask.FAILED
        task.error = f"{type(exc).__name__}: {exc}"[:2000]
    task.finished_at = timezone.now()
    task.save()
    return task


# ---------------------------------------------------------------------------
# Conversation (chat) with an employee
# ---------------------------------------------------------------------------
CHAT_MAX_TURNS = 20          # messages of history sent to Claude
CHAT_MAX_CHARS = 2000        # per owner message


def _claude_chat(system, messages, model, max_tokens=4000, timeout=60, errbox=None):
    """Multi-turn Claude call (the shared helper only sends one user turn).
    messages = [{"role": "user"|"assistant", "content": str}]. Returns text or None."""
    import urllib.request
    from .views import _cfg
    api_key = _cfg("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        if errbox is not None:
            errbox.append("ANTHROPIC_API_KEY manquant")
        return None
    body = {"model": model, "max_tokens": max_tokens, "messages": messages,
            "system": [{"type": "text", "text": system,
                        "cache_control": {"type": "ephemeral"}}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages",
                                 data=json.dumps(body).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("x-api-key", api_key)
    req.add_header("anthropic-version", "2023-06-01")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            rd = json.loads(resp.read().decode("utf-8"))
        text = "".join(b.get("text", "") for b in rd.get("content") or []
                       if b.get("type") == "text").strip()
        # max_tokens also covers the model's own reasoning on newer models, so
        # an answer can be cut: say so instead of ending mid-word silently.
        if text and rd.get("stop_reason") == "max_tokens":
            text += " …"
        return text or None
    except Exception as e:
        msg = str(e)
        try:
            if hasattr(e, "read"):
                msg += " | " + e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        if errbox is not None:
            errbox.append(msg[:400])
        return None


def _chat_system(employee):
    last = employee.tasks.filter(status=AITask.DONE).exclude(result_data={}).first()
    parts = [employee.job_description or "",
             "\n--- MODE DISCUSSION ---",
             "Le patron te parle directement, comme à un collègue. Tes réponses "
             "seront LUES À VOIX HAUTE par une voix anglaise automatique.",
             "LANGUE EN MODE DISCUSSION : réponds TOUJOURS en anglais simple et "
             "parlé, même si le patron écrit en arabe, en darija ou en français. "
             "Cette règle remplace la consigne de langue de ta fiche de poste. "
             "Comprends bien la darija tunisienne du patron (la reconnaissance "
             "vocale peut déformer quelques mots : devine le sens). Quand le "
             f"patron commence par ton nom (« {employee.name} … », ou son écriture "
             "arabe) ou dit « إجا لهنا », il s'adresse simplement à toi : ne parle "
             "pas de toi à la troisième personne.",
             "STYLE : parle comme un vrai collègue humain au téléphone, pas comme "
             "un robot qui lit un rapport. Naturel et chaleureux, contractions "
             "anglaises (it's, we're, don't), petites réactions naturelles (Yeah, "
             "Honestly, Good question, Hmm), phrases courtes. 1 à 4 phrases, jamais "
             "de liste. Pas plus de 2 ou 3 chiffres par réponse : choisis les plus "
             "importants. Si c'est utile, termine par une courte question pour "
             "continuer la conversation. Pas de symboles, pas de markdown.",
             "Montants arrondis en dinars (ex. 691 dinars, pas 691.141), "
             "pourcentages arrondis. Le patron peut te couper la parole : s'il "
             "change de sujet, suis-le.",
             "ZÉRO mot français ou arabe dans ta réponse (la voix anglaise les "
             "prononce mal). Ne lis JAMAIS le nom exact d'une campagne ou d'un "
             "produit s'il est en français : décris-le en anglais simple (ex. "
             "« Converty | Ferrari vid Rouge » -> the red Ferrari video ad ; "
             "« Ensemble Velour » -> the velour tracksuit ; « doudoune » -> the "
             "puffer jacket ; « retours » -> returns). Les noms de marque (Nike, "
             "Ferrari, Barats, Arrow) restent tels quels.",
             f"Nous sommes le {timezone.localdate()}."]
    if _uses_luna(employee.role):
        # luna employees are read by the natural OpenAI voice, which speaks
        # Arabic well -> talk Tunisian like a colleague instead of English.
        parts = [employee.job_description or "",
                 "\n--- MODE DISCUSSION ---",
                 "Le patron te parle directement, comme à un collègue. Tes réponses "
                 "seront LUES À VOIX HAUTE par une voix naturelle.",
                 "LANGUE : darija tunisienne parlée, en lettres arabes, comme un vrai "
                 "message vocal entre collègues (برشة، شنوة، توة، باهي، يزي). Les mots "
                 "qu'on dit en français en Tunisie restent en français (stock, taille, "
                 "commande, rupture). Les noms de produits tels quels. Jamais de mots "
                 "égyptiens.",
                 "Comprends bien la darija du patron (la dictée vocale peut déformer "
                 f"quelques mots : devine le sens). Quand il commence par ton nom (« {employee.name} … ») "
                 "ou dit « إجا لهنا », il s'adresse à toi : ne parle pas de toi à la "
                 "troisième personne. S'il te coupe ou change de sujet, suis-le.",
                 "STYLE : naturel et chaleureux, phrases courtes, 1 à 4 phrases, jamais "
                 "de liste, pas de symboles ni de markdown. 2 ou 3 chiffres maximum, "
                 "arrondis. Si c'est utile, termine par une courte question.",
                 f"Nous sommes le {timezone.localdate()}."]
    if employee.role == AIEmployee.ROLE_STOCK:
        # Always talk about the stock as it is NOW (pure code, ~1 s, no AI cost).
        try:
            now = compute_stock()
            small = {
                "today": now["today"], "overall_paid_rate_pct": now["overall_paid_rate_pct"],
                "products": now["products"][:40],
                "alerts": [{k: r[k] for k in ("product", "colour", "size", "status",
                                              "available", "real_sales_per_day",
                                              "days_left", "reorder_units")}
                           for r in now["items"] if r["status"] != "vert"][:40],
                "counts": now["counts"], "rules": now["rules"],
            }
            parts += [
                "STOCK EN CE MOMENT (calculé par le logiciel à l'instant, les seuls chiffres "
                "que tu peux citer). 'products' = TOTAUX par produit, toutes couleurs et "
                "tailles (avec le détail par couleur), triés du plus vendu ; 'alerts' = les "
                "couleurs/tailles en rupture, rouge ou orange. Quand le patron demande un "
                "produit en général, réponds avec le TOTAL du produit, pas taille par taille.",
                json.dumps(small, ensure_ascii=False),
            ]
            return "\n".join(parts)
        except Exception as exc:
            parts.append(f"(Calcul du stock impossible à l'instant : {type(exc).__name__}.)")
    if employee.role == AIEmployee.ROLE_MARKETING:
        # Fresh figures of the last 7 days (code + one Meta call, no AI cost).
        try:
            d_from, d_to, _ = period_for("last7")
            now = compute_ads(d_from, d_to, with_previous=False)
            parts += [
                "PUBS DES 7 DERNIERS JOURS PAR OFFRE (calculé par le logiciel à l'instant, les "
                "seuls chiffres que tu peux citer). Toutes les pubs d'une offre sont "
                "additionnées et comparées aux ventes de l'offre (Statistiques > Offres). "
                "cost_per_order = pub / commandes ; cost_per_paid_order = pub / commandes qui "
                "seront vraiment payées ; flag trop_cher / pas_cher / aucune_commande. Tu "
                "recommandes seulement, le patron agit dans Ads Manager.",
                json.dumps(now, ensure_ascii=False),
            ]
            return "\n".join(parts)
        except Exception as exc:
            parts.append(f"(Calcul des pubs impossible à l'instant : {type(exc).__name__}.)")
    if last:
        parts += [
            f"Ton dernier rapport : « {last.title} » (du {last.period_from} au "
            f"{last.period_to}). Chiffres calculés par le logiciel (les seuls que "
            "tu peux citer) :",
            json.dumps(last.result_data, ensure_ascii=False),
            "Ce que tu as écrit au patron :", last.result_text or "(pas de texte)",
            "Si le patron demande une autre période, dis-lui de te donner la tâche "
            "dans l'onglet « Tâche » : tu n'as pas ces chiffres-là.",
        ]
    else:
        parts.append("Tu n'as encore fait aucun rapport : propose au patron de te "
                     "donner une tâche dans l'onglet « Tâche » pour avoir des chiffres.")
    return "\n".join(parts)


def chat(employee, conversation, text, extra_system=""):
    """Add the owner's message, get the employee's reply, save both.
    Returns (reply_text or None, error)."""
    from .views import _cfg
    text = (text or "").strip()[:CHAT_MAX_CHARS]
    now = timezone.now().isoformat()
    msgs = list(conversation.messages or [])
    msgs.append({"role": "user", "text": text, "at": now})
    history = [{"role": m["role"], "content": m["text"]}
               for m in msgs[-CHAT_MAX_TURNS:]]
    if history[0]["role"] != "user":       # the API needs to start with a user turn
        history = history[1:]
    errbox = []
    if _uses_luna(employee.role):
        # Chat Completions takes the history as one conversation transcript.
        transcript = chr(10).join(
            ("PATRON : " if m["role"] == "user" else "TOI : ") + m["content"] for m in history)
        reply, _ = _luna("Conversation jusqu'ici :" + chr(10) + transcript + chr(10) * 2
                         + "Réponds au dernier message du PATRON.",
                         _chat_system(employee) + (extra_system or ""), errbox)
        reply = (reply or "").strip() or None
    else:
        model = (_cfg("AI_OFFICE_MODEL", "") or DEFAULT_MODEL).strip()
        reply = _claude_chat(_chat_system(employee), history, model, errbox=errbox)
    if reply:
        msgs.append({"role": "assistant", "text": reply, "at": timezone.now().isoformat()})
    conversation.messages = msgs
    conversation.save()
    return reply, ("; ".join(errbox) if not reply else "")


# ---------------------------------------------------------------------------
# Natural voice (OpenAI text-to-speech, same OPENAI_API_KEY as luna)
# ---------------------------------------------------------------------------
TTS_MAX_CHARS = 1500
TTS_MODELS = ("gpt-4o-mini-tts", "tts-1")      # first one takes speaking instructions
FEMALE_VOICE_NAMES = {"salma", "nour", "amira", "yasmine", "sarra", "mariem", "ines",
                      "rania", "layla", "nada", "emna", "asma"}


def tts_voice_for(employee):
    from .views import _cfg
    custom = _cfg(f"AI_OFFICE_VOICE_{employee.slug.upper()}", "").strip()
    if custom:
        return custom
    return "coral" if employee.name.strip().lower() in FEMALE_VOICE_NAMES else "ash"


def synthesize(employee, text, errbox=None):
    """Return MP3 bytes of `text` spoken in the employee's voice, or None."""
    import urllib.request
    from .views import _cfg
    key = _cfg("OPENAI_API_KEY", "").strip()
    text = (text or "").strip()[:TTS_MAX_CHARS]
    if not key or not text:
        if errbox is not None:
            errbox.append("OPENAI_API_KEY manquant" if not key else "texte vide")
        return None
    arabic = any("\u0600" <= ch <= "\u06ff" for ch in text)
    instructions = ("Parle en dialecte tunisien (darija), naturel et chaleureux, comme une "
                    "collègue au téléphone, rythme normal." if arabic else
                    "Speak naturally and warmly, like a colleague on a phone call.")
    configured = _cfg("AI_OFFICE_TTS_MODEL", "").strip()
    models = ((configured,) if configured else ()) + TTS_MODELS
    for model in models:
        body = {"model": model, "voice": tts_voice_for(employee), "input": text,
                "response_format": "mp3"}
        if model != "tts-1":
            body["instructions"] = instructions
        req = urllib.request.Request("https://api.openai.com/v1/audio/speech",
                                     data=json.dumps(body).encode("utf-8"), method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer " + key)
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                audio = resp.read()
            if audio:
                return audio
        except Exception as e:
            msg = f"{model}: {e}"
            try:
                if hasattr(e, "read"):
                    msg += " | " + e.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            if errbox is not None:
                errbox.append(msg[:300])
    return None


# ---------------------------------------------------------------------------
# Live voice call (OpenAI GPT-Live over WebRTC). The browser sends its SDP offer
# to our server; the server (which holds the API key) creates the session and
# returns OpenAI's SDP answer. GPT-Live talks; a delegated Responses backend
# reasons and calls our get_stock tool for real figures.
# ---------------------------------------------------------------------------
LIVE_MODEL_DEFAULT = "gpt-live-1.1"
LIVE_IDLE_TIMEOUT_S = 30        # back to cheap standby after 30 s of silence

LIVE_TOOLS = [{
    "type": "function",
    "name": "get_stock",
    "description": ("Stock as it is right now, computed by the shop's software: totals per "
                    "product (all colours and sizes) with a per-colour breakdown, and the "
                    "colour/size alerts (rupture, rouge, orange). Optional 'product' filters "
                    "by product name (partial, any case). Always call this before giving a "
                    "number; never invent figures."),
    "parameters": {"type": "object",
                   "properties": {"product": {"type": "string",
                                              "description": "Part of a product name, e.g. 'gillet', 'ferrari'. Empty = everything."}},
                   "required": [], "additionalProperties": False},
}]


ADS_TOOL = {
    "type": "function",
    "name": "get_ads",
    "description": ("Meta ads grouped PER OFFER, computed by the shop's software: the spend of "
                    "all the ads of one offer added up, against that offer's sales (orders, "
                    "shipped, paid, returns) -> cost per order and cost per really-paid order, "
                    "with a flag (trop_cher / pas_cher / aucune_commande). Also lists ads whose "
                    "name matches no offer. 'period' = yesterday, last7 (default) or last14. "
                    "Optional 'offer' filters by offer or ad name (partial, any case). Always "
                    "call this before giving a number; never invent figures."),
    "parameters": {"type": "object",
                   "properties": {
                       "period": {"type": "string", "enum": ["yesterday", "last7", "last14"]},
                       "offer": {"type": "string",
                                 "description": "Part of an offer or ad name, e.g. 'ferrari'. Empty = all."}},
                   "required": [], "additionalProperties": False},
}
ROLE_LIVE_TOOLS = {AIEmployee.ROLE_STOCK: LIVE_TOOLS, AIEmployee.ROLE_MARKETING: [ADS_TOOL]}


def _ads_tool(args):
    key = args.get("period") if args.get("period") in ("yesterday", "last7", "last14") else "last7"
    d_from, d_to, label = period_for(key)
    data = compute_ads(d_from, d_to, with_previous=False)
    q = str(args.get("offer") or args.get("campaign") or "").strip().lower()
    if q:
        data["offers"] = [o for o in data["offers"]
                          if q in o["offer"].lower()
                          or any(q in c["campaign"].lower() for c in o["campaigns"])]
    data["period_label"] = label
    return data


def live_tool(name, arguments):
    """Run a tool the live voice asked for. Returns a JSON-able dict."""
    try:
        args = json.loads(arguments or "{}") if isinstance(arguments, str) else (arguments or {})
    except ValueError:
        args = {}
    if name == "get_ads":
        return _ads_tool(args)
    if name != "get_stock":
        return {"error": f"unknown tool {name}"}
    q = str(args.get("product") or "").strip().lower()
    data = compute_stock()
    products = data["products"]
    alerts = [{k: r[k] for k in ("product", "colour", "size", "status", "available",
                                 "real_sales_per_day", "days_left", "reorder_units")}
              for r in data["items"] if r["status"] != "vert"]
    if q:
        products = [p for p in products if q in p["product"].lower()]
        alerts = [a for a in alerts if q in a["product"].lower()]
    return {"today": data["today"], "overall_paid_rate_pct": data["overall_paid_rate_pct"],
            "restock_days": data["rules"]["restock_days"],
            "products": products[:25], "alerts": alerts[:30],
            "note": "real_sales_per_day = pieces really paid per day; reorder_units covers "
                    "restock time + 2 weeks."}


TUNISIAN_DIALECT_RULES = (
    "LANGUE — TRÈS IMPORTANT : tu parles UNIQUEMENT le dialecte TUNISIEN (darija de Tunis/Sfax), "
    "comme une Tunisienne au téléphone, avec l'accent tunisien. "
    "Utilise les mots tunisiens : شنوة (quoi), علاش (pourquoi), وقتاش (quand), كيفاش (comment), "
    "قداش (combien), وين (où), برشة (beaucoup), شوية (un peu), توة (maintenant), باهي (ok/bien), "
    "يزي (assez), فما (il y a), ما فماش (il n'y a pas), نجم/تنجم (pouvoir), نحب/تحب (vouloir), "
    "يعطيك الصحة (merci), لاباس (ça va), بالحق (vraiment), زادة (aussi), كان (seulement/si), "
    "برك (seulement), هاكا (comme ça), مازال (encore), عاد (alors). "
    "INTERDIT — jamais de khaliji : وش، شلون، زين، الحين، وايد، أبغى، ابي، يبي، حيل، هالحين، "
    "إيش، ليش، عشان. Jamais d'égyptien : عايز، دلوقتي، كده، ازاي، إمتى، بتاع، النهارده، أوي. "
    "Jamais d'arabe littéraire : سوف، لماذا، ماذا، هل، لقد، إنّ. "
    "Comme en Tunisie, mélange naturellement des mots français (stock, taille, commande, "
    "rupture, d'accord, bon). Si tu ne sais pas dire quelque chose en tunisien, dis-le en "
    "FRANÇAIS, jamais dans un autre dialecte arabe.")

# Example turns given at the start of each call so the voice copies the dialect.
TUNISIAN_EXAMPLE_TURNS = [
    {"role": "user", "content": "سلمى، لاباس؟"},
    {"role": "assistant", "content": "لاباس الحمد لله، وإنتي؟ شنوة نعاونك توة؟"},
    {"role": "user", "content": "قداش بقى من الفيلور؟"},
    {"role": "assistant", "content": "باهي، نشوفلك الستوك توة… فما شوية برك في taille M، "
                                     "لازم نعاودو منو برشة قبل ما يوفى."},
    {"role": "user", "content": "علاش الجيلي ما عادش يتباع كيف قبل؟"},
    {"role": "assistant", "content": "بالحق هبط شوية هالجمعة، أما مازال يتباع تقريب عشرة في النهار. "
                                     "تحب نعطيك التفاصيل بالـcouleur؟"},
]


ADS_EXAMPLE_TURNS = [
    {"role": "user", "content": "{name}، لاباس؟"},
    {"role": "assistant", "content": "لاباس الحمد لله، وإنتي؟ شنوة نشوفلك في الpubs توة؟"},
    {"role": "user", "content": "شنوة الpub اللي لازم نسكرها؟"},
    {"role": "assistant", "content": "باهي، نشوف الأرقام توة… فما وحدة تخسر فينا: الcommande "
                                     "المخلصة توصلنا بالغالي برشة و الretours كثار. أنا ننصحك تسكرها، "
                                     "و القرار ليك."},
    {"role": "user", "content": "و شكون اللي تمشي مليح؟"},
    {"role": "assistant", "content": "اللي متاع الدودون ماشية مليح بالحق، الcommandes تتخلص و الcoût "
                                     "معقول. تنجم تزيدلها شوية فالbudget. تحب نقلك قداش بالضبط؟"},
]


def _example_turns(employee):
    if employee.role == AIEmployee.ROLE_MARKETING:
        return [{**t, "content": t["content"].replace("{name}", employee.name)}
                for t in ADS_EXAMPLE_TURNS]
    return TUNISIAN_EXAMPLE_TURNS


def _live_instructions(employee):
    if employee.role == AIEmployee.ROLE_MARKETING:
        return (
            f"Tu es {employee.name}, {employee.title or employee.get_role_display()} de Barats "
            "et Arrow.tn (vêtements vendus en ligne en Tunisie, pubs Meta, paiement à la "
            "livraison). Tu parles AU PATRON, à voix haute, comme une collègue au téléphone. "
            + TUNISIAN_DIALECT_RULES + " "
            "Réponses courtes (1 à 3 phrases), chaleureuses, jamais de liste. S'il te coupe, "
            "arrête-toi et écoute. Pour TOUT chiffre de pub, utilise l'outil get_ads : "
            "n'invente jamais un chiffre. Les pubs sont regroupées PAR OFFRE : toutes les pubs "
            "d'une offre additionnées, comparées aux ventes de l'offre. Donne le coût par "
            "commande et le coût par commande VRAIMENT payée (une commande confirmée n'est pas "
            "une vente). Tu recommandes seulement : c'est le "
            "patron qui décide et agit dans Ads Manager. Arrondis les chiffres.")
    return (
        f"Tu es {employee.name}, {employee.title or employee.get_role_display()} de Barats "
        "et Arrow.tn (vêtements vendus en ligne en Tunisie). Tu parles AU PATRON, à voix "
        "haute, comme une collègue au téléphone. " + TUNISIAN_DIALECT_RULES + " "
        "Réponses courtes (1 à 3 phrases), chaleureuses, jamais de liste. S'il te coupe, "
        "arrête-toi et écoute. Pour TOUT chiffre de stock ou de ventes, utilise l'outil "
        "get_stock : n'invente jamais un chiffre. Si on te demande un produit en général, donne "
        "le TOTAL du produit. Arrondis les chiffres.")


def create_live_session(employee, sdp, errbox=None):
    """POST /v1/live/sessions with the browser's SDP offer. Returns (answer_sdp, session_id)."""
    import urllib.request
    from .views import _cfg
    key = _cfg("OPENAI_API_KEY", "").strip()
    if not key:
        raise ValueError("OPENAI_API_KEY manquant")
    backend = (_cfg("AI_LIVE_BACKEND_MODEL", "") or _luna_model()).strip()
    session = {
        "model": (_cfg("AI_LIVE_MODEL", "") or LIVE_MODEL_DEFAULT).strip(),
        "instructions": _live_instructions(employee),
        "delegation": {"type": "responses", "responses": {
            "model": backend,
            "instructions": (employee.job_description or "") + "\n\n" + _live_instructions(employee),
            "tools": ROLE_LIVE_TOOLS.get(employee.role, LIVE_TOOLS),
            "tool_choice": "auto",
        }},
        "wake_policy": {"type": "speech"},
        "idle_timeout_s": LIVE_IDLE_TIMEOUT_S,
    }
    voice = _cfg(f"AI_LIVE_VOICE_{employee.slug.upper()}", "").strip()
    if voice:
        session["audio"] = {"output": {"voice": voice}}

    def post(sess):
        body = {"session": sess, "transport": {"type": "webrtc", "sdp": sdp}}
        req = urllib.request.Request("https://api.openai.com/v1/live/sessions",
                                     data=json.dumps(body).encode("utf-8"), method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer " + key)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            msg = str(e)
            try:
                if hasattr(e, "read"):
                    msg += " | " + e.read().decode("utf-8", "replace")[:500]
            except Exception:
                pass
            raise ValueError(msg[:700])

    # Tunisian example turns anchor the dialect; if this API version refuses
    # the `input` format, the call still starts without them.
    try:
        # GPT-Live wants each message's content as a list of typed parts.
        turns = [{"role": t["role"], "content": [{
                    "type": "input_text" if t["role"] == "user" else "output_text",
                    "text": t["content"]}]} for t in _example_turns(employee)]
        out = post({**session, "input": turns})
    except ValueError as first:
        if errbox is not None:
            errbox.append("sans exemples: " + str(first)[:200])
        out = post(session)
    answer = (out.get("transport") or {}).get("sdp") or ""
    if not answer.strip():
        raise ValueError("réponse sans SDP : " + json.dumps(out)[:300])
    # Browsers only accept SDP with CRLF line endings AND a final CRLF: never
    # strip it (that broke setRemoteDescription on the last a=ice-pwd line).
    lines = answer.replace("\r\n", "\n").strip("\n").split("\n")
    answer = chr(13) + chr(10)
    answer = answer.join(lines) + answer
    return answer, (out.get("session") or {}).get("id") or out.get("id")


# ---------------------------------------------------------------------------
# Salma on WhatsApp (owner, 2026-12-08): she answers when the owner (or a
# colleague) writes to the Barats WhatsApp number, and writes FIRST only when
# a product that sells is in rupture / red. Never a daily report.
# Writing first needs an approved template (no 24h limit); replies are free text.
# ---------------------------------------------------------------------------
SALMA_ALERT_TEMPLATE_DEFAULT = "alerte_stock"
SALMA_ALERT_REPEAT_DAYS = 3      # same product/colour/size/status re-alerted at most every 3 days
SALMA_WA_THREAD_HOURS = 48       # a WhatsApp chat older than this starts fresh
SALMA_WA_SYSTEM = (
    "\n--- CANAL : WHATSAPP ---\n"
    "Cette fois tu réponds par MESSAGE WHATSAPP ÉCRIT (pas de voix). Écris en FRANÇAIS simple "
    "(ou en darija en lettres latines si le patron écrit comme ça), jamais en lettres arabes "
    "mélangées au français (illisible sur WhatsApp). Mise en forme WhatsApp : *gras* pour les "
    "noms de produits, une ligne par taille sous le produit, ex.\n"
    "*Veste Ferrari – Noir*\n   M : rupture → refaire 54\n   XL : 1 jour → refaire 36\n"
    "Court : 4 produits maximum, phrases courtes, pas de # ni de tableaux.")
WA_STOCK_WORDS = {"stock", "ok", "rapport", "etat", "état", "alerte", "alertes", "urgent",
                  "ruptures", "rupture", "detail", "détail"}
WA_SIZE_ORDER = {"XS": 0, "S": 1, "M": 2, "L": 3, "XL": 4, "XXL": 5, "XXXL": 6}


def _wa_days(r):
    if r["status"] == "rupture":
        return "rupture"
    d = r.get("days_left")
    if d is None:
        return "?"
    d = round(d)
    return "moins d'1 jour" if d < 1 else ("1 jour" if d == 1 else f"{d} jours")


WA_BATCH = 5                      # product+colour cards per WhatsApp batch
WA_MORE_WORDS = {"plus", "encore", "suite", "next", "zid", "nzid", "baqi", "ba9i", "+"}
WA_PAGE_TTL = 6 * 3600


def _wa_base_url():
    import os
    from .views import _cfg
    return (_cfg("PUBLIC_BASE_URL", "") or os.environ.get("PUBLIC_BASE_URL", "")
            or "https://app.barats.tn").rstrip("/")


def _wa_photo(variant_id):
    """Public URL of the colour's photo (this variant, else another size/variant of
    the same product and colour). None when there is no photo."""
    from .models import ProductVariant
    v = ProductVariant.objects.filter(id=variant_id).select_related("product").first()
    if v is None:
        return None
    if not v.image:
        v = (ProductVariant.objects.filter(product=v.product, color_name=v.color_name)
             .exclude(image="").exclude(image__isnull=True).first())
    if v is None or not v.image:
        return None
    return _wa_base_url() + v.image.url


def _wa_card(product, colour, rows):
    """Caption under the photo: product + colour in bold, one line per size."""
    icon = "⛔" if any(r["status"] == "rupture" for r in rows) else (
        "🔴" if any(r["status"] == "rouge" for r in rows) else "🟠")
    lines = [f"{icon} *{product} – {str(colour).capitalize()}*"]
    for r in sorted(rows, key=lambda r: WA_SIZE_ORDER.get(str(r["size"]).upper(), 9)):
        refaire = f" → refaire {r['reorder_units']}" if r.get("reorder_units") else ""
        lines.append(f"   {r['size']} : {_wa_days(r)}{refaire}")
    return "\n".join(lines)


def wa_stock_groups(items=None, query=""):
    """Cards to send, most important first: [{product, colour, variant_id, caption}].
    No query = urgent items (selling + rupture/red). With a product name = every
    alert (rupture/red/orange) of that product."""
    items = items if items is not None else compute_stock()["items"]
    q = _words(query) - WA_STOCK_WORDS - WA_MORE_WORDS
    q = {w for w in q if len(w) >= 3}
    if q:
        rows = [r for r in items if r["status"] in ("rupture", "rouge", "orange")
                and q & _words(r["product"])]
    else:
        rows = [r for r in items if r["important"] and r["status"] in ("rupture", "rouge")]
    groups = {}
    for r in rows:
        groups.setdefault((r["product"], r["colour"]), []).append(r)
    return [{"product": pr, "colour": co, "variant_id": rs[0].get("variant_id"),
             "caption": _wa_card(pr, co, rs)} for (pr, co), rs in groups.items()]


def _wa_send(payload):
    """Raw WhatsApp Cloud API send; the message id (or True) on 200, else False."""
    if str(payload.get("to", "")).startswith("tg:"):
        from . import salma_telegram
        return salma_telegram.send(payload)
    import urllib.request
    from .views import _cfg
    token, pnid = _cfg("WHATSAPP_TOKEN", "").strip(), _cfg("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    if not token or not pnid:
        return False
    req = urllib.request.Request(f"https://graph.facebook.com/v21.0/{pnid}/messages",
                                 data=json.dumps({"messaging_product": "whatsapp", **payload}).encode("utf-8"),
                                 method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            ok = resp.status == 200
            _wa_log(payload, resp.status, "")
            try:    # the message id, so a reply to this message can be recognised
                return ok and (json.loads(resp.read())["messages"][0]["id"] or True)
            except Exception:
                return ok
    except Exception as e:
        detail = str(e)[:200]
        try:
            if hasattr(e, "read"):
                detail = e.read().decode("utf-8", "replace")[:400]
        except Exception:
            pass
        _wa_log(payload, getattr(e, "code", 0), detail)
        return False


def _wa_log(payload, status, detail):
    """Keep the last 20 WhatsApp sends (type, status, Meta error) for the owner's check."""
    try:
        from django.core.cache import cache
        log = cache.get("salma_wa_log") or []
        log.append({"at": timezone.now().isoformat()[11:19], "type": payload.get("type"),
                    "to": str(payload.get("to", ""))[-4:], "status": status, "error": detail})
        cache.set("salma_wa_log", log[-20:], 86400)
    except Exception:
        pass


def wa_delivery_status(st):
    """Meta's receipt for a message to one of Salma's numbers: sent, delivered,
    read or failed (with the reason). Accepted by Meta is not delivered."""
    to = str(st.get("recipient_id") or "")
    if to not in salma_numbers():
        return
    err = (st.get("errors") or [{}])[0]
    _wa_log({"type": "receipt:" + str(st.get("status")), "to": to}, 200,
            f'{err.get("code", "")} {err.get("title", "")}'.strip()[:200])


def wa_send_batch(wa_id, cards, title=""):
    """Send the next WhatsApp batch: one photo (caption = details) per card, then a
    footer telling how many are left. The rest waits for "plus". Returns the text
    kept in the conversation history."""
    from django.core.cache import cache
    batch, rest = cards[:WA_BATCH], cards[WA_BATCH:]
    if title:
        _wa_send({"to": wa_id, "type": "text", "text": {"body": title}})
    for c in batch:
        url = _wa_photo(c["variant_id"]) if c.get("variant_id") else None
        sent = url and _wa_send({"to": wa_id, "type": "image",
                                 "image": {"link": url, "caption": c["caption"]}})
        if not sent:
            _wa_send({"to": wa_id, "type": "text", "text": {"body": c["caption"]}})
    if rest:
        n = len(rest)
        footer = (f"➕ Encore {n} produit{'s' if n > 1 else ''} en alerte.\n"
                  f"Écrivez *plus* pour les {min(n, WA_BATCH)} suivants.")
        cache.set("salma_wa_page:" + wa_id, rest, WA_PAGE_TTL)
    else:
        footer = "✅ C'est tout."
        cache.delete("salma_wa_page:" + wa_id)
    _wa_send({"to": wa_id, "type": "text", "text": {"body": footer}})
    return "\n\n".join([title] + [c["caption"] for c in batch] + [footer]).strip()


def salma_numbers():
    """WhatsApp ids (216XXXXXXXX) allowed to talk to Salma, from the config."""
    from .views import _cfg, _wa_to
    raw = _cfg("SALMA_WHATSAPP_NUMBERS", "") or ""
    return {n for n in (_wa_to(x) for x in raw.replace(";", ",").split(",")) if n}


def salma_dest(number):
    """Where Salma writes to this person: Telegram once connected, else WhatsApp."""
    from .salma_telegram import dest
    return dest(number)


def salma_person(address):
    """Whose address is it? Always their WhatsApp number from the config."""
    from .salma_telegram import person
    return person(address)


def _salma():
    return AIEmployee.objects.filter(role=AIEmployee.ROLE_STOCK, is_active=True).first()


def _wa_conversation(emp, wa_id):
    cutoff = timezone.now() - timedelta(hours=SALMA_WA_THREAD_HOURS)
    conv = (AIConversation.objects.filter(employee=emp, wa_id=wa_id, updated_at__gte=cutoff)
            .order_by("-updated_at").first())
    return conv or AIConversation.objects.create(employee=emp, wa_id=wa_id)


def whatsapp_reply(wa_id, text, reply_to=""):
    """The owner wrote to Salma on WhatsApp: get her answer and send it back.
    Runs in a background thread (luna can take ~30 s). Never raises."""
    from .views import _whatsapp_send_text
    try:
        emp = _salma()
        if emp is None:
            return False
        from django.core.cache import cache
        cache.set("salma_wa_open:" + wa_id, 1, WA_WINDOW_S)
        t = text.strip().lower().strip("!?. ")
        answer = wa_photo_answer(wa_id, text, reply_to)
        if answer:
            return bool(_wa_send({"to": wa_id, "type": "text", "text": {"body": answer}}))
        if t in WA_ADS_WORDS:
            return bool(_wa_send({"to": wa_id, "type": "text", "text": {
                "body": red_ads_message() or "⚠️ Meta ne répond pas. Réessayez dans quelques minutes."}}))
        if t in WA_PHOTO_WORDS and salma_person(wa_id) == salma_photo_number():
            left = push_unrecognized_photos(asked=True)
            return bool(_wa_send({"to": wa_id, "type": "text", "text": {"body": (
                f"📷 Encore {left} photo{'s' if left > 1 else ''}. Écrivez *photos* pour la suite."
                if left else "✅ Plus de photos à reconnaître.")}}))
        conv = _wa_conversation(emp, wa_id)
        sent_text = None
        if t in WA_MORE_WORDS:
            rest = cache.get("salma_wa_page:" + wa_id)
            sent_text = (wa_send_batch(wa_id, rest) if rest else
                         wa_send_batch(wa_id, [], "Rien de plus 👍 Écrivez *stock* pour tout revoir."))
        elif t in WA_STOCK_WORDS:
            # "stock", "OK" after an alert: urgent products, 5 photos at a time.
            cards = wa_stock_groups()
            date = timezone.localdate().strftime("%d/%m")
            title = (f"📦 *Stock urgent – {date}* : {len(cards)} produits en alerte"
                     if cards else f"📦 *Stock – {date}*\n✅ Rien d'urgent.")
            sent_text = wa_send_batch(wa_id, cards, title)
        else:
            try:
                cards = wa_stock_groups(query=text)
            except Exception:
                cards = []
            if cards:   # a product name: that product's alerts with photos
                sent_text = wa_send_batch(wa_id, cards, f"🔎 *{text.strip()[:40]}*")
        if sent_text is not None:
            now = timezone.now().isoformat()
            conv.messages = list(conv.messages or []) + [
                {"role": "user", "text": text, "at": now},
                {"role": "assistant", "text": sent_text, "at": now}]
            conv.save()
            return True
        reply, err = chat(emp, conv, text, extra_system=SALMA_WA_SYSTEM)
        reply = reply or "سامحني، ما نجمتش نجاوب توة. عاود بعد شوية 🙏"
        if wa_id.startswith("tg:"):
            return bool(_wa_send({"to": wa_id, "type": "text", "text": {"body": reply}}))
        return _whatsapp_send_text(wa_id, reply)
    except Exception:
        return False


# --- Ads in the red zone, every evening at 19h to ALL of Salma's numbers ---
ADS_RED_CPO = 6                 # DT per order: same limit as the red of /ads-offers/
ADS_HOUR = 19
ADS_LAST_HOUR = 23              # someone who writes later that evening still gets it
WA_ADS_WORDS = {"pub", "pubs", "ads", "publicité", "publicités", "publicite", "publicites"}


def wa_window_open(wa_id):
    """Did this number write to Salma in the last 24h? (else Meta drops free messages)"""
    from django.core.cache import cache
    if wa_id.startswith("tg:") or cache.get("salma_wa_open:" + wa_id):   # Telegram: no such rule
        return True
    since = timezone.now() - timedelta(seconds=WA_WINDOW_S)
    for c in AIConversation.objects.filter(wa_id=wa_id, updated_at__gte=since):
        if any(m.get("role") == "user" and (m.get("at") or "") >= since.isoformat()
               for m in c.messages or []):
            return True
    return False


def red_ads_message(day=None):
    """Active campaigns whose cost per order is in the red on /ads-offers/, plus
    those that spent more than that without a single order. None when Meta gave no
    figures: never pretend that everything is fine."""
    from .views import ads_day_rows
    from .ads_manager import before_cutover
    asked = day
    day = day or timezone.localdate()
    if asked is None and before_cutover():   # owner: yesterday until 8h
        day = day - timedelta(days=1)
        asked = day
    meta_ok, rows = ads_day_rows(day)
    if not meta_ok and asked is None:      # just after midnight: no spend yet today
        day = day - timedelta(days=1)
        meta_ok, rows = ads_day_rows(day)
    if not meta_ok:
        return None

    def dt(x):
        return f"{x:.1f}".replace(".", ",") + " DT"

    red = sorted((r for r in rows if r["cpo"] and r["cpo"] > ADS_RED_CPO), key=lambda r: -r["spend"])
    none = [r for r in rows if not r["orders"] and r["spend"] > ADS_RED_CPO]
    when = f"{day:%d/%m}" + (f" à {timezone.localtime():%Hh%M}" if day == timezone.localdate() else "")
    if not red and not none:
        return f"📣 *Pubs – {when}*\n✅ Aucune pub en rouge (toutes à {ADS_RED_CPO} DT par commande ou moins)."
    out = [f"📣 *Pubs en rouge – {when}*", f"(plus de {ADS_RED_CPO} DT par commande)"]
    for r in red[:15]:
        n = r["orders"]
        out += ["", f"🔴 *{' '.join(r['ad'].campaign_name.split())}*",
                f"   {dt(r['cpo'])} par commande ({dt(r['spend'])} ÷ {n} commande{'s' if n > 1 else ''})"]
    if len(red) > 15:
        out += ["", f"➕ {len(red) - 15} autres en rouge."]
    if none:
        out += ["", "⚫ *Aucune commande*"]
        out += [f"   {' '.join(r['ad'].campaign_name.split())} : {dt(r['spend'])} dépensés" for r in none[:15]]
        if len(none) > 15:
            out.append(f"   ➕ {len(none) - 15} autres.")
    return "\n".join(out)[:4000]


def send_red_ads(now=None):
    """Every evening from 19h, once per number and per day. Someone who has not
    written to Salma for 24h gets it as soon as they do (until 23h)."""
    from django.core.cache import cache
    now = timezone.localtime(now) if now else timezone.localtime()
    if not ADS_HOUR <= now.hour < ADS_LAST_HOUR:
        return []

    def key(n):
        return f"salma_red_ads:{now:%Y-%m-%d}:{n}"
    from . import ads_manager
    todo = [n for n in sorted(salma_numbers()) if not cache.get(key(n))
            and (ads_manager.linked(n) or wa_window_open(salma_dest(n)))]
    if not todo or not cache.add("salma_red_ads_lock", 1, 240):     # one server process
        return []
    sent = []
    # people on the Ads Manager bot get one card per red ad, with its buttons
    for n in ads_manager.send_cards([n for n in todo if ads_manager.linked(n)], now.date()):
        cache.set(key(n), 1, 2 * 86400)
        sent.append(n)
    todo = [n for n in todo if not ads_manager.linked(n)]
    text = red_ads_message(now.date()) if todo else None
    for n in todo if text else []:
        if _wa_send({"to": salma_dest(n), "type": "text", "text": {"body": text}}):
            cache.set(key(n), 1, 2 * 86400)
            sent.append(n)
    return sent


# --- Customer photos nobody recognised: Salma shows them to the OWNER only ---
WA_WINDOW_S = int(23.5 * 3600)      # Meta: pictures only within 24h of their last message
WA_PHOTO_WORDS = {"photo", "photos"}
WA_PHOTO_BATCH = 5
WA_NOT_OURS = {"non", "no", "pas nous", "pas chez nous", "لا", "mouch 3andna", "mch 3andna"}
WA_YES = {"oui", "yes", "ey", "eyy", "ok", "اي"}


def salma_photo_number():
    """The one number that gets these photos; it must also be one of Salma's."""
    from .views import _cfg, _wa_to
    raw = (_cfg("SALMA_PHOTOS_NUMBER", "") or "").strip()
    n = _wa_to(raw) if raw else ""
    return n if n and n in salma_numbers() else ""


def _photo_guess(r):
    """(name, score) of the best idea the models had, or ("", None)."""
    best = ("", None)
    for a in r.attempts or []:
        if a.get("guess") and (best[1] is None or (a.get("score") or 0) > best[1]):
            best = (a["guess"], a.get("score") or 0)
    return best


def _photo_caption(r):
    from .models import SalesPage
    page = (SalesPage.objects.filter(pk=r.sales_page_id).values_list("name", flat=True).first()
            if r.sales_page_id else "") or r.platform
    name, score = _photo_guess(r)
    lines = ["📷 *Photo non reconnue*", "👤 " + " – ".join(x for x in (r.sender_name or "client", page) if x)]
    if name:
        lines.append(f"🤔 Peut-être : {name}" + (f" ({round(score)} %)" if score else ""))
    lines += ["", "↩️ *Répondez à cette photo* avec le nom du produit"
              + (", *oui* si c'est bien ça," if name else "") + " ou *non* si ce n'est pas chez nous."]
    return chr(10).join(lines)


def push_unrecognized_photos(asked=False, now=None):
    """Send the owner the customer photos still waiting for a name. Automatic
    (every few minutes): last 24h only, 8h-23h, and only while WhatsApp lets us
    send pictures. asked=True (he wrote "photos"): older ones too.
    Returns how many are left."""
    from django.core.cache import cache
    from .models import UnrecognizedPhoto
    to = salma_photo_number()
    to = to and salma_dest(to)
    now = timezone.localtime(now) if now else timezone.localtime()
    if not to or not wa_window_open(to) or not (asked or 8 <= now.hour < 23):
        return 0
    qs = UnrecognizedPhoto.objects.filter(status=UnrecognizedPhoto.PENDING, wa_message_id="")
    if not asked:
        qs = qs.filter(created_at__gte=now - timedelta(hours=24))
    for r in list(qs.order_by("-created_at")[:WA_PHOTO_BATCH])[::-1]:
        # claim it first: three server processes run this
        if not UnrecognizedPhoto.objects.filter(pk=r.pk, wa_message_id="").update(wa_message_id="sending"):
            continue
        sent = _wa_send({"to": to, "type": "image", "image": {
            "link": _wa_base_url() + r.image.url, "caption": _photo_caption(r)}})
        UnrecognizedPhoto.objects.filter(pk=r.pk).update(
            wa_message_id=sent if isinstance(sent, str) else ("sent" if sent else ""))
        if not sent:
            break       # Meta refuses right now: keep the others for later
    return qs.count()


def _photo_products(text):
    """Products (offers + tests) matching what the owner typed: [(id, name)]."""
    from .models import Offer
    from .views import _active_tests_for_photos
    every = ([(str(o.id), o.name) for o in Offer.objects.filter(is_active=True).order_by("name")]
             + [(f"t{t.id}", f"🧪 {t.name} (test)") for t in _active_tests_for_photos()])
    typed = _compact(text)
    exact = [x for x in every if typed and _compact(x[1].replace("(test)", "")) == typed]
    words = _words(text)
    return exact if len(exact) == 1 else [x for x in every if words and words <= _words(x[1])]


def wa_photo_answer(wa_id, text, reply_to=""):
    """The owner answered a photo (or picked a number from Salma's list): save the
    product like the « Photos non reconnues » page does. Returns Salma's answer,
    or "" when the message is about something else."""
    from django.core.cache import cache
    from .models import UnrecognizedPhoto
    from .views import _unrec_resolve
    if not salma_photo_number() or salma_person(wa_id) != salma_photo_number():
        return ""
    t = text.strip().lower().strip("!?. ")
    choice = cache.get("salma_photo_choice:" + wa_id) or {}
    r = (UnrecognizedPhoto.objects.filter(wa_message_id=reply_to).first()
         if reply_to and reply_to not in ("sent", "sending") else None)
    picked = None
    if t.isdigit() and choice and (r is None or r.pk == choice["photo"]):
        r = UnrecognizedPhoto.objects.filter(pk=choice["photo"]).first()
        if r and 1 <= int(t) <= len(choice["products"]):
            picked = choice["products"][int(t) - 1]
        elif r:
            return f"Choisissez un numéro entre 1 et {len(choice['products'])}."
    if r is None:
        return ""
    if r.status != UnrecognizedPhoto.PENDING:
        return "👍 Cette photo est déjà triée."
    if t in WA_NOT_OURS:
        err, _ = _unrec_resolve(r, UnrecognizedPhoto.NOT_OURS, who="WhatsApp (Salma)")
        return "⚠️ " + err if err else "👍 Noté : ce n'est pas chez nous."
    if not picked:
        found = _photo_products(_photo_guess(r)[0] if t in WA_YES else text)
        if not found:
            return "❓ Je ne trouve pas ce produit. Répondez à la photo avec son nom comme dans le stock manager."
        if len(found) > 1:
            found = found[:9]
            cache.set("salma_photo_choice:" + wa_id, {"photo": r.pk, "products": found}, 3600)
            return chr(10).join(["Lequel ? Répondez avec le numéro :"]
                                + [f"{i}. {name}" for i, (_id, name) in enumerate(found, 1)])
        picked = found[0]
    err, _ = _unrec_resolve(r, "assign", offer_id=picked[0], who="WhatsApp (Salma)")
    if err:
        return "⚠️ " + err
    cache.delete("salma_photo_choice:" + wa_id)
    return f"✅ Enregistré : *{picked[1]}*. Cette photo sera reconnue la prochaine fois."


def _alert_line(product, colour, rows):
    """'Veste Ferrari - noir : M, XXL rupture · XL 2 j · refaire ~72' (one line, no newline)."""
    rup = [r["size"] for r in rows if r["status"] == "rupture"]
    red = [f'{r["size"]} {round(r["days_left"] or 0)} j' for r in rows if r["status"] == "rouge"]
    parts = []
    if rup:
        parts.append(", ".join(rup) + " rupture")
    if red:
        parts.append(", ".join(red))
    total = sum(r.get("reorder_units") or 0 for r in rows)
    if total:
        parts.append(f"refaire ~{total}")
    line = f"{product} - {colour} : " + " · ".join(parts)
    return " ".join(line.split())[:180]


def urgent_stock_alert(send=True, now_items=None, only=None):
    """Find NEW urgent items (sold well + rupture/red, not alerted for the same
    status in the last 3 days); if any, send the template to Salma's numbers.
    Pure code + a WhatsApp template: no AI cost. Returns a summary dict.
    only=<wa_id>: the owner asked to send the CURRENT urgent list to that one
    number - repeats allowed, and the automatic alerts are not affected."""
    from django.core.cache import cache
    from .views import _cfg, _whatsapp_send_template
    items = now_items if now_items is not None else compute_stock()["items"]
    urgent = [r for r in items if r["important"] and r["status"] in ("rupture", "rouge")]

    def ck(r):
        return "salma_alerted:" + _compact(f'{r["product"]}|{r["colour"]}|{r["size"]}|{r["status"]}')
    new = urgent if only else [r for r in urgent if not cache.get(ck(r))]
    out = {"urgent": len(urgent), "new": len(new), "sent_to": []}
    if not new:
        return out
    groups = {}
    for r in new:      # items are already sorted: biggest sellers first
        groups.setdefault((r["product"], r["colour"]), []).append(r)
    lines = [_alert_line(p, c, rows) for (p, c), rows in groups.items()]
    shown = lines[:3]
    if len(lines) > 3:
        shown[2] = (shown[2] + f" (+{len(lines) - 3} autres)")[:200]
    while len(shown) < 3:
        shown.append("-")
    out["lines"] = lines
    if not send:
        return out
    numbers = sorted(n for n in salma_numbers() if not only or n == only)
    if not numbers:
        out["error"] = "SALMA_WHATSAPP_NUMBERS vide"
        return out
    template = (_cfg("SALMA_ALERT_TEMPLATE", "") or SALMA_ALERT_TEMPLATE_DEFAULT).strip()
    date = timezone.localdate().strftime("%d/%m")
    emp = _salma()
    for number in numbers:
        wa_id = salma_dest(number)
        if wa_id.startswith("tg:"):      # free text: the whole list, no Meta template
            body = [f"⚠️ *Stock urgent – {date}*", ""] + ["🔴 " + x for x in lines[:20]]
            if len(lines) > 20:
                body.append(f"➕ {len(lines) - 20} autres.")
            ok = _wa_send({"to": wa_id, "type": "text", "text": {
                "body": "\n".join(body + ["", "Écrivez *stock* pour les photos et les quantités."])}})
        else:
            ok = _whatsapp_send_template(wa_id, template, "fr", [date] + shown)
        if ok:
            out["sent_to"].append(number)
            if emp is not None:   # so an "OK" reply has the alert as context
                conv = _wa_conversation(emp, wa_id)
                conv.messages = list(conv.messages or []) + [{
                    "role": "assistant", "at": timezone.now().isoformat(),
                    "text": "⚠️ Stock urgent - " + date + "\n" + "\n".join("🔴 " + x for x in lines)}]
                conv.save()
    if out["sent_to"] and not only:
        for r in new:
            cache.set(ck(r), 1, SALMA_ALERT_REPEAT_DAYS * 86400)
    return out


SALMA_ALERT_HOURS = (9, 13, 17)     # Tunis time


def salma_scheduled_check(now=None):
    """Called every few minutes by the in-app loop (inventory/apps.py): runs the
    urgent alert once per slot (9h, 13h, 17h). The cache lock makes sure only one
    server process does it. Returns the alert summary, or None when not due."""
    from django.core.cache import cache
    now = timezone.localtime(now) if now else timezone.localtime()
    if now.hour not in SALMA_ALERT_HOURS:
        return None
    if not cache.add(f"salma_slot:{now:%Y-%m-%d}:{now.hour}", 1, 86400):
        return None
    return urgent_stock_alert()


ALERT_TEMPLATE_BODY = ("⚠️ Stock urgent - {{1}}\n🔴 {{2}}\n🔴 {{3}}\n🔴 {{4}}\n"
                       "Répondez OK pour le détail.")


def alert_template_payload(name=SALMA_ALERT_TEMPLATE_DEFAULT):
    """The WhatsApp template Salma uses to write first (create once via the API)."""
    return {
        "name": name, "language": "fr", "category": "UTILITY",
        "components": [
            {"type": "BODY", "text": ALERT_TEMPLATE_BODY,
             "example": {"body_text": [[
                 "08/12", "Veste Ferrari - noir : M, XXL rupture · refaire ~50",
                 "Gillet capuche nk - gris : L 3 j · refaire ~30",
                 "Ensemble Velour - marron : XL 5 j · refaire ~20"]]}},
            {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "OK"}]},
        ],
    }
