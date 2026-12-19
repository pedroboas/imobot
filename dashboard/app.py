import os
import asyncio
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional, List
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, Response, Depends, HTTPException, status, Query
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from sqlalchemy import desc, asc, func, or_, text
from database import Base, Property, PriceHistory, ScrapeLog, RunSummary, get_session
from analytics.backfill import run_backfill

app = FastAPI(title="ImoBot Real Estate Intelligence")

# Setup paths
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")

LOG_FILE = os.getenv("LOG_FILE", "/app/scraper.log" if os.path.exists("/app") else "scraper.log")
TRIGGER_FILE = os.getenv("TRIGGER_FILE", "/app/trigger.flag" if os.path.exists("/app") else "trigger.flag")

# Authentication credentials
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123")
AUTH_SECRET_TOKEN = os.getenv("SESSION_SECRET", secrets.token_hex(24))

LIVE_WINDOW_DAYS = 7

SITE_NORMALIZATION = {
    "www.factorvalor.pt": "factorvalor",
    "factorvalor.pt": "factorvalor",
    "www.decisoesesolucoes.com": "decisoesesolucoes",
    "decisoesesolucoes.com": "decisoesesolucoes",
    "www.h-urb.com": "h-urb",
    "h-urb.com": "h-urb",
    "www.lardesonho.pt": "lardesonho",
    "lardesonho.pt": "lardesonho",
    "franciscofaria.pt": "franciscofaria",
    "www.franciscofaria.pt": "franciscofaria",
    "www.barcelcasa.pt": "barcelcasa",
    "barcelcasa.pt": "barcelcasa",
    "www.concretaimobiliaria.pt": "concretaimobiliaria",
    "concretaimobiliaria.pt": "concretaimobiliaria",
    "www.haconchego.pt": "haconchego",
    "haconchego.pt": "haconchego",
    "www.remax.pt": "remax",
    "remax.pt": "remax",
    "www.era.pt": "era",
    "era.pt": "era",
    "www.zome.pt": "zome",
    "zome.pt": "zome",
    "www.olx.pt": "olx",
    "olx.pt": "olx",
    "www.imovirtual.com": "imovirtual",
    "imovirtual.com": "imovirtual",
    "www.idealista.pt": "idealista",
    "idealista.pt": "idealista",
    "www.custojusto.pt": "custojusto",
    "custojusto.pt": "custojusto",
    "www.century21.pt": "century21",
    "century21.pt": "century21",
    "www.iadportugal.pt": "iadportugal",
    "iadportugal.pt": "iadportugal",
    "www.grupomerito.pt": "grupomerito",
    "grupomerito.pt": "grupomerito",
}

SITE_LABELS = {
    "olx": "OLX",
    "imovirtual": "Imovirtual",
    "idealista": "Idealista",
    "custojusto": "CustoJusto",
    "remax": "RE/MAX",
    "era": "ERA",
    "century21": "Century 21",
    "zome": "Zome",
    "iadportugal": "iad Portugal",
    "grupomerito": "Grupo Mérito",
    "factorvalor": "Factor Valor",
    "decisoesesolucoes": "Decisões & Soluções",
    "h-urb": "H-Urb",
    "lardesonho": "Lar de Sonho",
    "franciscofaria": "Francisco Faria",
    "barcelcasa": "Barcelcasa",
    "concretaimobiliaria": "Concreta",
    "haconchego": "H-Aconchego",
}


def normalize_site(site: Optional[str]) -> str:
    if not site:
        return "outro"
    s = site.strip().lower()
    return SITE_NORMALIZATION.get(s, s.replace("www.", "").split(".")[0])


def site_display_name(site_key: str) -> str:
    return SITE_LABELS.get(site_key, site_key.capitalize())


def normalize_parish(parish: Optional[str]) -> str:
    if not parish:
        return "Barcelos (Geral)"
    p = parish.strip()
    if p in ("Barcelos", "Barcelos (Geral)"):
        return "Barcelos (Geral)"
    if p in ("São Veríssimo", "Tamel São Veríssimo", "Tamel (São Veríssimo)"):
        return "Tamel"
    return p


def infer_property_type(title: Optional[str], url: Optional[str]) -> str:
    text_str = f"{title or ''} {url or ''}".lower()
    if any(k in text_str for k in ["terreno", "lote", "quintinha", "quinta", "rústico", "rustico"]):
        return "terreno"
    if any(k in text_str for k in ["moradia", "vivenda", "andar de moradia", "casa rústica", "casa para recuperar", "moradias"]):
        return "moradia"
    if any(k in text_str for k in ["apartamento", "apartamentos", "andar", "duplex", "penthouse", "estúdio", "estudio", "t0", "t1", "t2", "t3", "t4"]):
        return "apartamento"
    return "outro"


def compute_percentile(sorted_vals: List[float], pct: float) -> float:
    if not sorted_vals:
        return 0
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = (pct / 100.0) * (n - 1)
    lower = int(pos)
    upper = min(lower + 1, n - 1)
    weight = pos - lower
    return sorted_vals[lower] * (1 - weight) + sorted_vals[upper] * weight


def _to_naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if not dt:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def format_relative_age(dt: Optional[datetime]) -> str:
    dt_naive = _to_naive_utc(dt)
    if not dt_naive:
        return "recente"
    now = datetime.utcnow()
    diff = now - dt_naive
    hours = int(diff.total_seconds() // 3600)
    if hours < 1:
        mins = max(1, int(diff.total_seconds() // 60))
        return f"há {mins} min"
    if hours < 24:
        return f"há {hours} h"
    days = diff.days
    if days == 1:
        return "há 1 dia"
    return f"há {days} dias"


def is_recently_seen(dt: Optional[datetime], now_naive: datetime, days: int = LIVE_WINDOW_DAYS) -> bool:
    d = _to_naive_utc(dt)
    if not d:
        return False
    return (now_naive - d).total_seconds() <= days * 86400


def check_auth(request: Request) -> bool:
    token = request.cookies.get("imobot_session")
    if token and token == AUTH_SECRET_TOKEN:
        return True

    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Basic "):
        import base64
        try:
            decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
            u, p = decoded.split(":", 1)
            if u == ADMIN_USER and p == ADMIN_PASSWORD:
                return True
        except Exception:
            pass
    return False


def require_admin(request: Request):
    if not check_auth(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticação de Administrador necessária para esta operação."
        )
    return True


# --- PUBLIC ENDPOINTS ---

@app.get("/")
async def get_dashboard(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"}
    )


@app.get("/api/auth/status")
async def get_auth_status(request: Request):
    is_auth = check_auth(request)
    return {"authenticated": is_auth, "user": ADMIN_USER if is_auth else None}


@app.post("/api/auth/login")
async def login(request: Request, response: Response):
    try:
        body = await request.json()
        username = body.get("username", "").strip()
        password = body.get("password", "").strip()
    except Exception:
        raise HTTPException(status_code=400, detail="Formato JSON inválido")

    if username == ADMIN_USER and password == ADMIN_PASSWORD:
        response.set_cookie(
            key="imobot_session",
            value=AUTH_SECRET_TOKEN,
            httponly=True,
            samesite="lax",
            max_age=86400 * 7
        )
        return {"success": True, "message": "Autenticado com sucesso como Administrador"}

    raise HTTPException(status_code=401, detail="Utilizador ou palavra-passe incorretos")


@app.post("/api/auth/logout")
async def logout(response: Response):
    response.delete_cookie(key="imobot_session")
    return {"success": True, "message": "Sessão terminada"}


@app.get("/api/stats")
async def get_stats():
    with get_session() as session:
        total = session.query(Property).count()
        sites = session.query(Property.site, func.count(Property.id)).group_by(Property.site).all()
        by_site = {}
        for site, cnt in sites:
            norm = normalize_site(site)
            by_site[norm] = by_site.get(norm, 0) + cnt
        by_site = dict(sorted(by_site.items(), key=lambda x: x[1], reverse=True))

        return {
            "total_properties": total,
            "by_site": by_site,
            "status": "Online"
        }


@app.get("/api/filters")
async def get_filters():
    """
    Returns dynamic filter lists with normalized portal names and counts.
    """
    with get_session() as session:
        all_props = session.query(
            Property.site, Property.typology, Property.parish, Property.title, Property.url
        ).all()

        site_counts = {}
        typo_counts = {}
        parish_counts = {}
        type_counts = {"apartamento": 0, "moradia": 0, "terreno": 0}

        for s, ty, par, title, url in all_props:
            ns = normalize_site(s)
            site_counts[ns] = site_counts.get(ns, 0) + 1
            if ty:
                typo_counts[ty] = typo_counts.get(ty, 0) + 1
            np = normalize_parish(par)
            parish_counts[np] = parish_counts.get(np, 0) + 1
            pt = infer_property_type(title, url)
            if pt in type_counts:
                type_counts[pt] += 1

        return {
            "sites": [
                {"site": s, "label": site_display_name(s), "count": c}
                for s, c in sorted(site_counts.items(), key=lambda x: x[1], reverse=True)
            ],
            "typologies": [
                {"typology": t, "count": c}
                for t, c in sorted(typo_counts.items(), key=lambda x: x[0])
            ],
            "parishes": [
                {"parish": p, "count": c}
                for p, c in sorted(parish_counts.items(), key=lambda x: x[1], reverse=True)
            ],
            "types": [
                {"type": "apartamento", "label": "Apartamentos", "count": type_counts["apartamento"]},
                {"type": "moradia", "label": "Moradias", "count": type_counts["moradia"]},
                {"type": "terreno", "label": "Terrenos / Quintas", "count": type_counts["terreno"]},
            ]
        }


@app.get("/api/properties")
async def get_properties(
    q: Optional[str] = None,
    site: Optional[str] = None,
    property_type: Optional[str] = None,
    typology: Optional[str] = None,
    parish: Optional[str] = None,
    min_price: Optional[int] = None,
    max_price: Optional[int] = None,
    status_filter: str = "live",
    sort: str = "newest",
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=36, le=200)
):
    """
    Search and filter properties with sorting and pagination.
    status_filter: 'live' (seen in last 7 days), 'active' (DB flag), 'removed' (not seen in 7+ days), 'all'.
    """
    with get_session() as session:
        query = session.query(Property)
        cutoff_7d = datetime.now(timezone.utc) - timedelta(days=LIVE_WINDOW_DAYS)

        if status_filter == "live":
            query = query.filter(Property.last_seen_at >= cutoff_7d)
        elif status_filter == "active":
            query = query.filter(Property.is_active == True)
        elif status_filter == "removed":
            query = query.filter(or_(Property.is_active == False, Property.last_seen_at < cutoff_7d))

        if q:
            term = f"%{q.strip()}%"
            query = query.filter(
                or_(
                    Property.title.ilike(term),
                    Property.parish.ilike(term),
                    Property.site.ilike(term),
                    Property.id.ilike(term)
                )
            )

        if site and site not in ("Todos", ""):
            matching_raw = [k for k, v in SITE_NORMALIZATION.items() if v == site.lower()]
            matching_raw.append(site)
            matching_raw.append(site.lower())
            query = query.filter(Property.site.in_(list(set(matching_raw))))

        if property_type and property_type not in ("Todos", ""):
            pt = property_type.lower()
            if pt == "moradia":
                query = query.filter(or_(
                    Property.title.ilike("%moradia%"),
                    Property.title.ilike("%vivenda%"),
                    Property.url.ilike("%moradia%")
                ))
            elif pt == "apartamento":
                query = query.filter(or_(
                    Property.title.ilike("%apartamento%"),
                    Property.title.ilike("%andar%"),
                    Property.title.ilike("%duplex%"),
                    Property.url.ilike("%apartamento%")
                ))
            elif pt == "terreno":
                query = query.filter(or_(
                    Property.title.ilike("%terreno%"),
                    Property.title.ilike("%lote%"),
                    Property.title.ilike("%quinta%"),
                    Property.url.ilike("%terreno%")
                ))

        if typology and typology not in ("Todos", ""):
            query = query.filter(Property.typology == typology)

        if parish and parish not in ("Todas", ""):
            if parish == "Barcelos (Geral)":
                query = query.filter(or_(Property.parish.in_(["Barcelos", "Barcelos (Geral)"]), Property.parish.is_(None)))
            elif parish == "Tamel":
                query = query.filter(Property.parish.in_(["Tamel", "São Veríssimo", "Tamel São Veríssimo", "Tamel (São Veríssimo)"]))
            else:
                query = query.filter(Property.parish == parish)

        if min_price is not None and min_price > 0:
            query = query.filter(Property.numeric_price >= min_price)

        if max_price is not None and max_price > 0:
            query = query.filter(Property.numeric_price <= max_price)

        total_matching = query.count()

        if sort == "price_asc":
            query = query.filter(Property.numeric_price > 0).order_by(asc(Property.numeric_price))
        elif sort == "price_desc":
            query = query.filter(Property.numeric_price > 0).order_by(desc(Property.numeric_price))
        elif sort == "score_desc":
            query = query.order_by(desc(Property.opportunity_score), desc(Property.found_at))
        elif sort == "oldest":
            query = query.order_by(asc(Property.found_at))
        else:
            query = query.order_by(desc(Property.found_at))

        props = query.offset(offset).limit(limit).all()
        now_naive = datetime.utcnow()

        items = []
        for p in props:
            found_naive = _to_naive_utc(p.found_at)
            is_new = False
            days_on_market = 0
            if found_naive:
                diff_hours = (now_naive - found_naive).total_seconds() / 3600.0
                is_new = diff_hours <= 24
                last_naive = _to_naive_utc(p.last_seen_at) or found_naive
                days_on_market = max(0, (last_naive - found_naive).days)

            live_flag = is_recently_seen(p.last_seen_at, now_naive)
            norm_site = normalize_site(p.site)

            items.append({
                "id": p.id,
                "site": norm_site,
                "site_label": site_display_name(norm_site),
                "title": p.title,
                "url": p.url,
                "price": p.price,
                "numeric_price": p.numeric_price,
                "typology": p.typology or "T2",
                "parish": normalize_parish(p.parish),
                "area_m2": p.area_m2,
                "price_per_m2": p.price_per_m2,
                "condition": p.condition,
                "has_garage": p.has_garage,
                "has_elevator": p.has_elevator,
                "opportunity_score": p.opportunity_score or 50,
                "image_url": p.image_url,
                "is_active": live_flag,
                "is_new": is_new,
                "days_on_market": days_on_market,
                "property_type": infer_property_type(p.title, p.url),
                "age_label": format_relative_age(p.found_at),
                "last_seen_label": format_relative_age(p.last_seen_at),
                "found_at": p.found_at.isoformat() if p.found_at else None
            })

        return {
            "total": total_matching,
            "offset": offset,
            "limit": limit,
            "items": items
        }


@app.get("/api/property/{prop_id:path}")
async def get_property_detail(prop_id: str):
    """
    Returns full property details, price history, cross-portal matches,
    and market positioning distribution (p10, p25, median, p75, p90).
    """
    with get_session() as session:
        prop = session.query(Property).filter(Property.id == prop_id).first()
        if not prop:
            raise HTTPException(status_code=404, detail="Imóvel não encontrado")

        ptype = infer_property_type(prop.title, prop.url)
        typo = prop.typology or "T2"
        now_naive = datetime.utcnow()

        comp_query = session.query(Property).filter(
            Property.numeric_price > 10000,
            Property.numeric_price < 1500000,
            Property.typology == typo
        ).all()

        comp_prices = sorted([c.numeric_price for c in comp_query if c.numeric_price])
        comp_m2 = sorted([c.price_per_m2 for c in comp_query if c.price_per_m2 and 200 <= c.price_per_m2 <= 10000])
        comp_areas = sorted([c.area_m2 for c in comp_query if c.area_m2 and c.area_m2 >= 15])

        def build_distribution(vals: List[float], target_val: Optional[float]):
            if not vals or len(vals) < 3:
                return None
            p10 = int(round(compute_percentile(vals, 10)))
            p25 = int(round(compute_percentile(vals, 25)))
            med = int(round(compute_percentile(vals, 50)))
            p75 = int(round(compute_percentile(vals, 75)))
            p90 = int(round(compute_percentile(vals, 90)))
            min_v = int(round(vals[0]))
            max_v = int(round(vals[-1]))

            span_min = max(1, int(p10 * 0.85))
            span_max = max(span_min + 1, int(p90 * 1.15))

            def norm_x(v):
                clamped = max(span_min, min(span_max, v))
                return round(12 + ((clamped - span_min) / (span_max - span_min)) * 296, 1)

            step = max(1, len(vals) // 60)
            sampled_dots = [norm_x(vals[i]) for i in range(0, len(vals), step)]

            target_info = None
            if target_val and target_val > 0:
                diff = int(round(target_val - med))
                diff_pct = round(((target_val - med) / med) * 100, 1) if med else 0
                cheaper_count = sum(1 for v in vals if v < target_val)
                pct_rank = int(round((cheaper_count / len(vals)) * 100))
                if diff_pct <= -12:
                    label = "bem abaixo do mercado"
                    tone = "success"
                elif diff_pct <= -3:
                    label = "abaixo do mercado"
                    tone = "success"
                elif diff_pct <= 5:
                    label = "dentro da mediana"
                    tone = "neutral"
                else:
                    label = "acima da mediana"
                    tone = "warning"

                target_info = {
                    "value": int(round(target_val)),
                    "x": norm_x(target_val),
                    "diff": diff,
                    "diff_pct": diff_pct,
                    "percentile_rank": pct_rank,
                    "label": label,
                    "tone": tone
                }

            return {
                "count": len(vals),
                "min": min_v,
                "p10": p10,
                "p25": p25,
                "median": med,
                "p75": p75,
                "p90": p90,
                "max": max_v,
                "x_p10": norm_x(p10),
                "x_p25": norm_x(p25),
                "x_median": norm_x(med),
                "x_p75": norm_x(p75),
                "x_p90": norm_x(p90),
                "dots": sampled_dots,
                "target": target_info
            }

        price_dist = build_distribution(comp_prices, prop.numeric_price)
        m2_dist = build_distribution(comp_m2, prop.price_per_m2)
        median_area = int(round(compute_percentile(comp_areas, 50))) if comp_areas else None

        history_rows = session.query(PriceHistory).filter(
            PriceHistory.property_id == prop.id
        ).order_by(asc(PriceHistory.detected_at)).all()

        history = [
            {
                "old_price": h.old_price,
                "new_price": h.new_price,
                "change_amount": h.change_amount,
                "change_pct": h.change_pct,
                "detected_at": h.detected_at.strftime("%d/%m/%Y %H:%M") if h.detected_at else ""
            }
            for h in history_rows
        ]

        similar_rows = []
        if prop.numeric_price and prop.numeric_price > 10000:
            low_p = int(prop.numeric_price * 0.97)
            high_p = int(prop.numeric_price * 1.03)
            candidates = session.query(Property).filter(
                Property.id != prop.id,
                Property.typology == prop.typology,
                Property.parish == prop.parish,
                Property.numeric_price.between(low_p, high_p)
            ).limit(6).all()
            for c in candidates:
                ns = normalize_site(c.site)
                similar_rows.append({
                    "id": c.id,
                    "site": site_display_name(ns),
                    "title": c.title,
                    "price": c.price,
                    "area_m2": c.area_m2,
                    "url": c.url,
                    "found_at": c.found_at.strftime("%d/%m/%Y") if c.found_at else ""
                })

        norm_site = normalize_site(prop.site)
        return {
            "id": prop.id,
            "site": site_display_name(norm_site),
            "site_key": norm_site,
            "title": prop.title,
            "url": prop.url,
            "price": prop.price,
            "numeric_price": prop.numeric_price,
            "typology": typo,
            "parish": normalize_parish(prop.parish),
            "property_type": ptype,
            "area_m2": prop.area_m2,
            "price_per_m2": int(round(prop.price_per_m2)) if prop.price_per_m2 else None,
            "condition": prop.condition or "Usado",
            "has_garage": bool(prop.has_garage),
            "has_elevator": bool(prop.has_elevator),
            "opportunity_score": prop.opportunity_score or 50,
            "image_url": prop.image_url,
            "is_active": is_recently_seen(prop.last_seen_at, now_naive),
            "found_at_str": prop.found_at.strftime("%d/%m/%Y às %H:%M") if prop.found_at else "N/A",
            "found_age": format_relative_age(prop.found_at),
            "last_seen_age": format_relative_age(getattr(prop, "last_seen_at", None)),
            "comparables": {
                "typology": typo,
                "sample_count": len(comp_prices),
                "median_area": median_area,
                "price_distribution": price_dist,
                "m2_distribution": m2_dist
            },
            "price_history": history,
            "similar_listings": similar_rows
        }


@app.get("/api/analytics/overview")
async def get_analytics_overview():
    with get_session() as session:
        total = session.query(Property).count()
        avg_price = session.query(func.avg(Property.numeric_price)).filter(
            Property.numeric_price.between(10000, 1500000)
        ).scalar() or 0
        avg_m2 = session.query(func.avg(Property.price_per_m2)).filter(
            Property.price_per_m2.between(200, 10000)
        ).scalar() or 0
        total_drops = session.query(PriceHistory).filter(PriceHistory.change_amount < 0).count()
        total_deals = session.query(Property).filter(Property.opportunity_score >= 78).count()
        prices = [
            r[0] for r in session.query(Property.numeric_price)
            .filter(Property.numeric_price.between(10000, 1500000))
            .order_by(Property.numeric_price).all()
        ]
        median_price = int(round(compute_percentile(prices, 50))) if prices else 0

        return {
            "total_properties": total,
            "avg_price": int(round(avg_price)),
            "median_price": median_price,
            "avg_price_per_m2": int(round(avg_m2)),
            "total_price_drops": total_drops,
            "total_deals": total_deals
        }


@app.get("/api/analytics/full")
async def get_analytics_full(
    scope: str = Query(default="all", pattern="^(live|30d|all)$"),
    price_cap: str = Query(default="all", pattern="^(310k|all)$"),
):
    """
    Comprehensive real estate intelligence endpoint for Barcelos:
    - Live stock (7d) vs 30d vs full 12-month historical scope
    - Optional <= 310k budget cap toggle
    - 12-month monthly price evolution (Overall, Apartamentos, Moradias, T2, T3 + volume)
    - Monthly price drops vs hikes
    - Parish x Typology median heatmap matrix
    - Stale active listings ("encalhados" with negotiation leverage)
    - Normalized portal share, median prices, and 7-day scraper health metrics
    """
    with get_session() as session:
        now_naive = datetime.utcnow()
        all_rows = session.query(Property).all()
        all_ph = session.query(PriceHistory).order_by(asc(PriceHistory.detected_at)).all()

        # Pre-compute live vs historical counts across entire DB
        live_7d_rows = [p for p in all_rows if is_recently_seen(p.last_seen_at, now_naive, 7)]
        live_24h_new = [
            p for p in all_rows
            if _to_naive_utc(p.found_at) and (now_naive - _to_naive_utc(p.found_at)).total_seconds() <= 86400
        ]
        seen_30d_rows = [p for p in all_rows if is_recently_seen(p.last_seen_at, now_naive, 30)]

        # Apply scope filter
        if scope == "live":
            scoped_rows = live_7d_rows
        elif scope == "30d":
            scoped_rows = seen_30d_rows
        else:
            scoped_rows = all_rows

        max_cap_val = 310000 if price_cap == "310k" else 1500000

        # Clean valid sale properties (excluding symbolic/rent <= 10k and extreme data errors > 1.5M)
        sale_props = [
            p for p in scoped_rows
            if p.numeric_price and 10000 <= p.numeric_price <= max_cap_val
        ]
        rent_or_low = [p for p in scoped_rows if p.numeric_price and 0 < p.numeric_price < 10000]
        no_price = [p for p in scoped_rows if not p.numeric_price or p.numeric_price <= 0]
        with_area = [
            p for p in sale_props
            if p.area_m2 and p.area_m2 >= 15 and p.price_per_m2 and 200 <= p.price_per_m2 <= 10000
        ]
        no_area = [p for p in sale_props if not p.area_m2 or p.area_m2 < 15]

        all_prices = sorted([p.numeric_price for p in sale_props])
        all_m2 = sorted([p.price_per_m2 for p in with_area])
        all_areas = sorted([p.area_m2 for p in with_area])

        median_price = int(round(compute_percentile(all_prices, 50))) if all_prices else 0
        p25_price = int(round(compute_percentile(all_prices, 25))) if all_prices else 0
        p75_price = int(round(compute_percentile(all_prices, 75))) if all_prices else 0
        avg_price = int(round(sum(all_prices) / len(all_prices))) if all_prices else 0

        median_m2 = int(round(compute_percentile(all_m2, 50))) if all_m2 else 0
        avg_m2 = int(round(sum(all_m2) / len(all_m2))) if all_m2 else 0
        median_area = int(round(compute_percentile(all_areas, 50))) if all_areas else 0

        # Price history stats
        drops_all = [h for h in all_ph if h.change_amount and h.change_amount < 0]
        hikes_all = [h for h in all_ph if h.change_amount and h.change_amount > 0]
        drops_30d = [
            h for h in drops_all
            if _to_naive_utc(h.detected_at) and (now_naive - _to_naive_utc(h.detected_at)).days <= 30
        ]
        avg_drop_pct = round(
            sum(float(h.change_pct) for h in drops_all if h.change_pct is not None) / len(drops_all), 1
        ) if drops_all else 0.0

        drop_prop_ids = set(h.property_id for h in drops_all)
        total_deals = sum(1 for p in sale_props if (p.opportunity_score or 0) >= 78)

        # --- 1. MONTHLY EVOLUTION (always across full 12-month history, respecting price_cap) ---
        monthly_buckets = {}
        for p in all_rows:
            if not p.numeric_price or not (10000 <= p.numeric_price <= max_cap_val):
                continue
            dt = _to_naive_utc(p.found_at)
            if not dt:
                continue
            ym = dt.strftime("%Y-%m")
            b = monthly_buckets.setdefault(ym, {
                "all": [], "apt": [], "mor": [], "t2": [], "t3": []
            })
            b["all"].append(p.numeric_price)
            pt = infer_property_type(p.title, p.url)
            if pt == "apartamento":
                b["apt"].append(p.numeric_price)
            elif pt == "moradia":
                b["mor"].append(p.numeric_price)
            if p.typology == "T2":
                b["t2"].append(p.numeric_price)
            elif p.typology == "T3":
                b["t3"].append(p.numeric_price)

        month_names_pt = {
            "01": "Jan", "02": "Fev", "03": "Mar", "04": "Abr", "05": "Mai", "06": "Jun",
            "07": "Jul", "08": "Ago", "09": "Set", "10": "Out", "11": "Nov", "12": "Dez"
        }

        monthly_trend = []
        for ym in sorted(monthly_buckets.keys()):
            b = monthly_buckets[ym]
            y_str, m_str = ym.split("-")
            label = f"{month_names_pt.get(m_str, m_str)} {y_str[2:]}"
            s_all = sorted(b["all"])
            s_apt = sorted(b["apt"])
            s_mor = sorted(b["mor"])
            s_t2 = sorted(b["t2"])
            s_t3 = sorted(b["t3"])
            monthly_trend.append({
                "month": ym,
                "label": label,
                "count": len(s_all),
                "median_all": int(round(compute_percentile(s_all, 50))) if s_all else None,
                "p25_all": int(round(compute_percentile(s_all, 25))) if len(s_all) >= 4 else None,
                "p75_all": int(round(compute_percentile(s_all, 75))) if len(s_all) >= 4 else None,
                "median_apt": int(round(compute_percentile(s_apt, 50))) if len(s_apt) >= 5 else None,
                "median_mor": int(round(compute_percentile(s_mor, 50))) if len(s_mor) >= 5 else None,
                "median_t2": int(round(compute_percentile(s_t2, 50))) if len(s_t2) >= 5 else None,
                "median_t3": int(round(compute_percentile(s_t3, 50))) if len(s_t3) >= 5 else None,
            })

        # YoY / Period median growth %
        price_growth_pct = None
        if len(monthly_trend) >= 2 and monthly_trend[0]["median_all"] and monthly_trend[-1]["median_all"]:
            first_m = monthly_trend[0]["median_all"]
            last_m = monthly_trend[-1]["median_all"]
            price_growth_pct = round(((last_m - first_m) / first_m) * 100, 1)

        # --- 2. MONTHLY PRICE DROPS VS HIKES ---
        ph_buckets = {}
        for h in all_ph:
            dt = _to_naive_utc(h.detected_at)
            if not dt:
                continue
            ym = dt.strftime("%Y-%m")
            pb = ph_buckets.setdefault(ym, {"drops": 0, "hikes": 0, "drop_pcts": []})
            if h.change_amount and h.change_amount < 0:
                pb["drops"] += 1
                if h.change_pct is not None:
                    pb["drop_pcts"].append(float(h.change_pct))
            elif h.change_amount and h.change_amount > 0:
                pb["hikes"] += 1

        price_changes_monthly = []
        for ym in sorted(ph_buckets.keys()):
            pb = ph_buckets[ym]
            y_str, m_str = ym.split("-")
            avg_d = round(sum(pb["drop_pcts"]) / len(pb["drop_pcts"]), 1) if pb["drop_pcts"] else 0.0
            price_changes_monthly.append({
                "month": ym,
                "label": f"{month_names_pt.get(m_str, m_str)} {y_str[2:]}",
                "drops": pb["drops"],
                "hikes": pb["hikes"],
                "avg_drop_pct": avg_d
            })

        # --- 3. BY TYPOLOGY ---
        typo_groups = {}
        for p in sale_props:
            t = p.typology or "N/D"
            typo_groups.setdefault(t, []).append(p)

        by_typology = []
        max_typo_price = 1
        for t in ["T0", "T1", "T2", "T3", "T4", "T5"]:
            plist = typo_groups.get(t, [])
            if not plist:
                continue
            p_vals = sorted([x.numeric_price for x in plist])
            m2_vals = sorted([x.price_per_m2 for x in plist if x.price_per_m2 and 200 <= x.price_per_m2 <= 10000])
            med_p = int(round(compute_percentile(p_vals, 50)))
            p25_p = int(round(compute_percentile(p_vals, 25)))
            p75_p = int(round(compute_percentile(p_vals, 75)))
            avg_p = int(round(sum(p_vals) / len(p_vals)))
            med_m2_v = int(round(compute_percentile(m2_vals, 50))) if m2_vals else None
            max_typo_price = max(max_typo_price, med_p)
            by_typology.append({
                "typology": t,
                "count": len(plist),
                "median_price": med_p,
                "p25_price": p25_p,
                "p75_price": p75_p,
                "avg_price": avg_p,
                "min_price": p_vals[0],
                "max_price": p_vals[-1],
                "median_m2": med_m2_v,
                "is_robust": len(plist) >= 10
            })
        for row in by_typology:
            row["bar_pct"] = int(round((row["median_price"] / max_typo_price) * 100))

        # --- 4. BY PROPERTY TYPE ---
        type_groups = {"Apartamento": [], "Moradia": [], "Terreno / Quinta": []}
        for p in sale_props:
            pt = infer_property_type(p.title, p.url)
            if pt == "apartamento":
                type_groups["Apartamento"].append(p)
            elif pt == "moradia":
                type_groups["Moradia"].append(p)
            elif pt == "terreno":
                type_groups["Terreno / Quinta"].append(p)

        by_type = []
        max_type_count = max([len(v) for v in type_groups.values()] + [1])
        for label, plist in type_groups.items():
            if not plist:
                continue
            p_vals = sorted([x.numeric_price for x in plist])
            m2_vals = sorted([x.price_per_m2 for x in plist if x.price_per_m2 and 200 <= x.price_per_m2 <= 10000])
            by_type.append({
                "type": label,
                "count": len(plist),
                "median_price": int(round(compute_percentile(p_vals, 50))),
                "p25_price": int(round(compute_percentile(p_vals, 25))),
                "p75_price": int(round(compute_percentile(p_vals, 75))),
                "avg_price": int(round(sum(p_vals) / len(p_vals))),
                "median_m2": int(round(compute_percentile(m2_vals, 50))) if m2_vals else None,
                "bar_pct": int(round((len(plist) / max_type_count) * 100))
            })

        # --- 5. BY PARISH + PARISH x TYPOLOGY HEATMAP MATRIX ---
        parish_groups = {}
        for p in sale_props:
            par = normalize_parish(p.parish)
            parish_groups.setdefault(par, []).append(p)

        by_parish = []
        for par, plist in parish_groups.items():
            p_vals = sorted([x.numeric_price for x in plist])
            m2_vals = sorted([x.price_per_m2 for x in plist if x.price_per_m2 and 200 <= x.price_per_m2 <= 10000])
            live_cnt = sum(1 for x in plist if is_recently_seen(x.last_seen_at, now_naive))
            drops_cnt = sum(1 for x in plist if x.id in drop_prop_ids)
            by_parish.append({
                "parish": par,
                "count": len(plist),
                "live_count": live_cnt,
                "drops_count": drops_cnt,
                "median_price": int(round(compute_percentile(p_vals, 50))),
                "p25_price": int(round(compute_percentile(p_vals, 25))),
                "p75_price": int(round(compute_percentile(p_vals, 75))),
                "avg_price": int(round(sum(p_vals) / len(p_vals))),
                "min_price": p_vals[0],
                "max_price": p_vals[-1],
                "median_m2": int(round(compute_percentile(m2_vals, 50))) if m2_vals else None,
                "is_robust": len(plist) >= 10
            })
        by_parish.sort(key=lambda x: (x["count"], x["median_price"]), reverse=True)
        max_parish_price = max([x["median_price"] for x in by_parish] + [1])
        for row in by_parish:
            row["bar_pct"] = int(round((row["median_price"] / max_parish_price) * 100))

        # Heatmap matrix for Top 12 parishes (excluding generic fallback if specific parishes exist)
        specific_parishes = [r for r in by_parish if r["parish"] != "Barcelos (Geral)"][:12]
        matrix_typos = ["T1", "T2", "T3", "T4+"]
        parish_matrix = []
        all_cell_medians = []
        for row in specific_parishes:
            par = row["parish"]
            plist = parish_groups.get(par, [])
            cells = {}
            for mt in matrix_typos:
                if mt == "T4+":
                    sub = [x.numeric_price for x in plist if x.typology in ("T4", "T5", "T6")]
                else:
                    sub = [x.numeric_price for x in plist if x.typology == mt]
                sub.sort()
                if sub:
                    med = int(round(compute_percentile(sub, 50)))
                    all_cell_medians.append(med)
                    cells[mt] = {"median": med, "count": len(sub)}
                else:
                    cells[mt] = None
            parish_matrix.append({
                "parish": par,
                "total": row["count"],
                "live_count": row["live_count"],
                "overall_median": row["median_price"],
                "cells": cells
            })
        matrix_min = min(all_cell_medians) if all_cell_medians else 100000
        matrix_max = max(all_cell_medians) if all_cell_medians else 310000

        # --- 6. BY PORTAL (normalized) + 7-DAY SCRAPE HEALTH ---
        site_groups = {}
        for p in scoped_rows:
            ns = normalize_site(p.site)
            site_groups.setdefault(ns, []).append(p)

        # Fetch 7-day scrape health from scrape_logs
        health_map = {}
        try:
            cutoff_health = datetime.now(timezone.utc) - timedelta(days=7)
            h_rows = session.execute(text("""
                SELECT site,
                       COUNT(*) AS runs,
                       COUNT(*) FILTER (WHERE status = 'success') AS ok_runs,
                       COUNT(*) FILTER (WHERE status = 'blocked') AS blocked_runs,
                       COUNT(*) FILTER (WHERE status = 'error') AS error_runs,
                       COUNT(*) FILTER (WHERE status = 'empty') AS empty_runs,
                       AVG(found_count) AS avg_found,
                       AVG(duration_seconds) AS avg_sec
                FROM scrape_logs
                WHERE created_at >= :cutoff
                GROUP BY site
            """), {"cutoff": cutoff_health}).fetchall()

            for r in h_rows:
                ns = normalize_site(r[0])
                hm = health_map.setdefault(ns, {
                    "runs": 0, "ok": 0, "blocked": 0, "error": 0, "empty": 0,
                    "found_sum": 0.0, "sec_sum": 0.0
                })
                runs = int(r[1] or 0)
                hm["runs"] += runs
                hm["ok"] += int(r[2] or 0)
                hm["blocked"] += int(r[3] or 0)
                hm["error"] += int(r[4] or 0)
                hm["empty"] += int(r[5] or 0)
                hm["found_sum"] += float(r[6] or 0) * runs
                hm["sec_sum"] += float(r[7] or 0) * runs
        except Exception:
            pass

        by_site = []
        total_scoped = max(1, len(scoped_rows))
        max_site_count = max([len(v) for v in site_groups.values()] + [1])
        for s, plist in sorted(site_groups.items(), key=lambda x: len(x[1]), reverse=True):
            p_vals = sorted([x.numeric_price for x in plist if x.numeric_price and 10000 <= x.numeric_price <= max_cap_val])
            live_cnt = sum(1 for x in plist if is_recently_seen(x.last_seen_at, now_naive))
            hm = health_map.get(s)
            success_rate = None
            avg_sec = None
            health_status = "unknown"
            if hm and hm["runs"] > 0:
                success_rate = round((hm["ok"] / hm["runs"]) * 100, 1)
                avg_sec = round(hm["sec_sum"] / hm["runs"], 1)
                if success_rate >= 80:
                    health_status = "healthy"
                elif hm["blocked"] > hm["ok"]:
                    health_status = "blocked"
                elif success_rate >= 30:
                    health_status = "degraded"
                else:
                    health_status = "empty"

            by_site.append({
                "site": s,
                "label": site_display_name(s),
                "count": len(plist),
                "live_count": live_cnt,
                "with_price": len(p_vals),
                "share_pct": round((len(plist) / total_scoped) * 100, 1),
                "median_price": int(round(compute_percentile(p_vals, 50))) if p_vals else 0,
                "avg_price": int(round(sum(p_vals) / len(p_vals))) if p_vals else 0,
                "bar_pct": int(round((len(plist) / max_site_count) * 100)),
                "success_rate": success_rate,
                "avg_sec": avg_sec,
                "health_status": health_status,
            })

        # --- 7. PRICE BRACKETS ---
        bracket_defs = [
            ("< 125k €", 0, 125000),
            ("125k – 175k €", 125000, 175000),
            ("175k – 225k €", 175000, 225000),
            ("225k – 260k €", 225000, 260000),
            ("260k – 290k €", 260000, 290000),
            ("290k – 310k €", 290000, 310001),
            ("310k – 400k €", 310001, 400000),
            ("400k € +", 400000, 999999999),
        ]
        price_brackets = []
        total_sale = max(1, len(sale_props))
        for label, low, high in bracket_defs:
            if price_cap == "310k" and low > 310000:
                continue
            cnt = sum(1 for v in all_prices if low <= v < high)
            price_brackets.append({
                "label": label,
                "count": cnt,
                "pct": round((cnt / total_sale) * 100, 1)
            })
        max_bracket_cnt = max([b["count"] for b in price_brackets] + [1])
        for b in price_brackets:
            b["bar_pct"] = int(round((b["count"] / max_bracket_cnt) * 100))

        # --- 8. TIME ON MARKET / AGE DISTRIBUTION & STALE ACTIVE LISTINGS ("ENCALHADOS") ---
        ages_days = []
        stale_candidates = []
        for p in sale_props:
            f_dt = _to_naive_utc(p.found_at)
            l_dt = _to_naive_utc(p.last_seen_at) or f_dt
            if not f_dt:
                continue
            is_live_now = is_recently_seen(p.last_seen_at, now_naive)
            end_dt = now_naive if is_live_now else l_dt
            days = max(0, (end_dt - f_dt).days)
            ages_days.append(days)
            if is_live_now and days >= 30:
                ns = normalize_site(p.site)
                stale_candidates.append({
                    "id": p.id,
                    "title": p.title,
                    "price": p.price,
                    "numeric_price": p.numeric_price,
                    "typology": p.typology or "T2",
                    "parish": normalize_parish(p.parish),
                    "site": site_display_name(ns),
                    "url": p.url,
                    "days_on_market": days,
                    "has_dropped": p.id in drop_prop_ids,
                    "score": p.opportunity_score or 50,
                })

        stale_candidates.sort(key=lambda x: x["days_on_market"], reverse=True)
        ages_days.sort()
        median_age = int(round(compute_percentile(ages_days, 50))) if ages_days else 0
        p25_age = int(round(compute_percentile(ages_days, 25))) if ages_days else 0
        p75_age = int(round(compute_percentile(ages_days, 75))) if ages_days else 0

        age_defs = [
            ("Hoje (< 24h)", 0, 1),
            ("1 – 7 dias", 1, 7),
            ("1 – 4 semanas", 7, 30),
            ("1 – 3 meses", 30, 90),
            ("3+ meses", 90, 99999),
        ]
        age_brackets = []
        total_aged = max(1, len(ages_days))
        for label, low_d, high_d in age_defs:
            cnt = sum(1 for d in ages_days if low_d <= d < high_d)
            age_brackets.append({
                "label": label,
                "count": cnt,
                "pct": round((cnt / total_aged) * 100, 1)
            })
        max_age_cnt = max([b["count"] for b in age_brackets] + [1])
        for b in age_brackets:
            b["bar_pct"] = int(round((b["count"] / max_age_cnt) * 100))

        # Latest run info
        latest_run = session.query(RunSummary).order_by(desc(RunSummary.created_at)).first()
        total_runs = session.query(RunSummary).count()

        return {
            "meta": {
                "scope": scope,
                "price_cap": price_cap,
                "total_db": len(all_rows),
                "live_7d": len(live_7d_rows),
                "seen_30d": len(seen_30d_rows),
                "removed_est": max(0, len(all_rows) - len(live_7d_rows)),
                "new_24h": len(live_24h_new),
                "total_runs": total_runs,
                "last_run_at": latest_run.created_at.isoformat() if latest_run and latest_run.created_at else None,
            },
            "sample": {
                "total_active": len(scoped_rows),
                "sale_with_price": len(sale_props),
                "with_area": len(with_area),
                "no_price": len(no_price),
                "no_area": len(no_area),
                "rent_or_low": len(rent_or_low),
            },
            "kpis": {
                "median_price": median_price,
                "p25_price": p25_price,
                "p75_price": p75_price,
                "avg_price": avg_price,
                "price_growth_pct": price_growth_pct,
                "median_m2": median_m2,
                "avg_m2": avg_m2,
                "n_m2": len(with_area),
                "median_area": median_area,
                "total_price_drops": len(drops_all),
                "total_price_hikes": len(hikes_all),
                "drops_30d": len(drops_30d),
                "avg_drop_pct": avg_drop_pct,
                "total_deals": total_deals,
                "median_age_days": median_age,
                "p25_age_days": p25_age,
                "p75_age_days": p75_age,
                "stale_30d_count": len(stale_candidates),
            },
            "monthly_trend": monthly_trend,
            "price_changes_monthly": price_changes_monthly,
            "by_typology": by_typology,
            "by_type": by_type,
            "by_site": by_site,
            "by_parish": by_parish,
            "parish_matrix": {
                "typologies": matrix_typos,
                "min_median": matrix_min,
                "max_median": matrix_max,
                "rows": parish_matrix,
            },
            "price_brackets": price_brackets,
            "age_brackets": age_brackets,
            "stale_active": stale_candidates[:20],
        }


@app.get("/api/analytics/by-typology")
async def get_analytics_by_typology():
    with get_session() as session:
        rows = session.query(
            Property.typology,
            func.count(Property.id).label("count"),
            func.avg(Property.numeric_price).label("avg_price"),
            func.min(Property.numeric_price).label("min_price"),
            func.max(Property.numeric_price).label("max_price"),
            func.avg(Property.price_per_m2).label("avg_m2")
        ).filter(
            Property.numeric_price.between(10000, 1500000),
            Property.typology.isnot(None)
        ).group_by(Property.typology).order_by(Property.typology).all()

        return [
            {
                "typology": r.typology,
                "count": r.count,
                "avg_price": int(round(r.avg_price)) if r.avg_price else 0,
                "min_price": r.min_price or 0,
                "max_price": r.max_price or 0,
                "avg_price_per_m2": int(round(r.avg_m2)) if r.avg_m2 else None
            } for r in rows if r.typology in ["T1", "T2", "T3", "T4", "T5"]
        ]


@app.get("/api/analytics/by-parish")
async def get_analytics_by_parish():
    with get_session() as session:
        rows = session.query(
            Property.parish,
            func.count(Property.id).label("count"),
            func.avg(Property.numeric_price).label("avg_price"),
            func.avg(Property.price_per_m2).label("avg_m2")
        ).filter(
            Property.numeric_price.between(10000, 1500000),
            Property.parish.isnot(None)
        ).group_by(Property.parish).order_by(desc("count")).limit(15).all()

        return [
            {
                "parish": r.parish,
                "count": r.count,
                "avg_price": int(round(r.avg_price)) if r.avg_price else 0,
                "avg_price_per_m2": int(round(r.avg_m2)) if r.avg_m2 else None
            } for r in rows
        ]


@app.get("/api/analytics/deals")
async def get_top_deals(only_live: bool = True):
    with get_session() as session:
        cutoff_7d = datetime.now(timezone.utc) - timedelta(days=LIVE_WINDOW_DAYS)
        q = session.query(Property).filter(
            Property.opportunity_score >= 70,
            Property.numeric_price.between(10000, 350000)
        )
        if only_live:
            q = q.filter(Property.last_seen_at >= cutoff_7d)
        deals = q.order_by(desc(Property.opportunity_score), desc(Property.found_at)).limit(30).all()

        return [
            {
                "id": d.id,
                "title": d.title,
                "price": d.price,
                "numeric_price": d.numeric_price,
                "typology": d.typology or "T2",
                "parish": normalize_parish(d.parish),
                "area_m2": d.area_m2,
                "score": d.opportunity_score,
                "site": site_display_name(normalize_site(d.site)),
                "url": d.url,
                "image_url": d.image_url,
                "age_label": format_relative_age(d.found_at),
            } for d in deals
        ]


@app.get("/api/analytics/price-drops")
async def get_price_drops():
    with get_session() as session:
        now_naive = datetime.utcnow()
        drops = session.query(
            PriceHistory, Property
        ).outerjoin(
            Property, PriceHistory.property_id == Property.id
        ).filter(
            PriceHistory.change_amount < 0
        ).order_by(desc(PriceHistory.detected_at)).limit(40).all()

        return [
            {
                "id": ph.id,
                "property_id": ph.property_id,
                "title": prop.title if prop else "Imóvel",
                "url": prop.url if prop else "#",
                "site": site_display_name(normalize_site(prop.site)) if prop else "",
                "parish": normalize_parish(prop.parish) if prop else "Barcelos",
                "typology": prop.typology if prop else "",
                "old_price": ph.old_price,
                "new_price": ph.new_price,
                "change_amount": ph.change_amount,
                "change_pct": ph.change_pct,
                "is_live": is_recently_seen(prop.last_seen_at, now_naive) if prop else False,
                "detected_at": ph.detected_at.isoformat() if ph.detected_at else None,
                "detected_label": format_relative_age(ph.detected_at),
            } for ph, prop in drops
        ]


# --- PROTECTED ADMIN ENDPOINTS ---

@app.get("/api/health")
async def get_health(admin: bool = Depends(require_admin)):
    with get_session() as session:
        latest_run = session.query(RunSummary).order_by(desc(RunSummary.created_at)).first()
        if not latest_run:
            return {"latest_run": None, "site_health": []}

        site_logs = session.query(ScrapeLog).filter(ScrapeLog.run_id == latest_run.run_id).all()

        site_health = []
        for log in site_logs:
            site_health.append({
                "site": log.site,
                "status": log.status,
                "found": log.found_count,
                "valid": log.valid_count,
                "new": log.new_count,
                "error": log.error_message,
                "duration": log.duration_seconds
            })

        return {
            "latest_run": {
                "id": latest_run.run_id,
                "created_at": latest_run.created_at.isoformat(),
                "duration": latest_run.duration_seconds,
                "success": latest_run.success_count,
                "error": latest_run.error_count,
                "blocked": latest_run.blocked_count,
                "total_found": latest_run.total_found
            },
            "site_health": site_health
        }


@app.post("/api/trigger")
async def trigger_scan(admin: bool = Depends(require_admin)):
    with open(TRIGGER_FILE, "w") as f:
        f.write("1")
    return {"message": "Varrimento manual iniciado pelo Administrador"}


@app.post("/api/admin/backfill")
async def trigger_backfill(admin: bool = Depends(require_admin)):
    asyncio.create_task(asyncio.to_thread(run_backfill))
    return {"message": "Processo de backfill analítico iniciado em segundo plano"}


@app.websocket("/ws/logs")
async def websocket_logs(websocket: WebSocket):
    cookie_token = websocket.cookies.get("imobot_session")
    query_token = websocket.query_params.get("token")

    if cookie_token != AUTH_SECRET_TOKEN and query_token != AUTH_SECRET_TOKEN:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    try:
        if os.path.exists(LOG_FILE):
            with open(LOG_FILE, "r") as f:
                lines = f.readlines()[-50:]
                for line in lines:
                    await websocket.send_text(line.strip())

        while True:
            if os.path.exists(LOG_FILE):
                with open(LOG_FILE, "r") as f:
                    f.seek(0, os.SEEK_END)
                    while True:
                        line = f.readline()
                        if not line:
                            await asyncio.sleep(1)
                            continue
                        await websocket.send_text(line.strip())
            else:
                await asyncio.sleep(2)
    except WebSocketDisconnect:
        pass


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)
