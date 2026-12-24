"""
Bot handlers para el webhook de Telegram.

Cada comando se resuelve consultando directamente la DB de promociones y la de
usuarios. La interacción es two-way: comandos en texto + inline keyboards para
paginación y selección.

Usa parse_mode=HTML (más robusto que Markdown para texto scrapeado).

Comandos:
  P0: /start /ayuda /hoy /mis /lunes…/domingo
  P1: /buscar /banco /super /combustible /stats
  P2: /medios /notify /hora

Atajos de consulta:
  /miercoles, /mis-miercoles, /carrefour, /carrefour-miercoles,
  /galicia-miercoles. También se acepta ``_`` en vez de ``-``.
"""
from __future__ import annotations

import html
import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Optional

import config
from database import UserDatabase
from notifier import TelegramNotifier, _strip_accents, _today_name, DAY_NAMES_ES
from payment_preferences import promotion_matches_payment_methods
from supermarket_tiers import TIER_BIG, TIER_SMALL, big_chain_ids, tier_sql

PAGE_SIZE = 8  # promos por página (Telegram tiene 4096 chars/msg)

# Telegram no permite tildes al registrar comandos en BotFather; los atajos
# usan la forma sin tilde, pero normalizamos ambas por si el usuario la escribe.
_DAY_ALIASES = {
    "lunes": "lunes",
    "martes": "martes",
    "miercoles": "miércoles",
    "jueves": "jueves",
    "viernes": "viernes",
    "sabado": "sábado",
    "domingo": "domingo",
}
_QUICK_COMMAND_RE = re.compile(r"^[a-z0-9_-]{1,48}$")


# ── DB helpers ────────────────────────────────────────────────────────────────
def _promos_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(config.DATABASE_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def _has_supermarket_category() -> bool:
    try:
        conn = _promos_conn()
        rows = conn.execute("PRAGMA table_info(supermarkets)").fetchall()
        conn.close()
        return any(row["name"] == "category" for row in rows)
    except Exception:
        return False


_HAS_SUPERMARKET_CATEGORY = _has_supermarket_category()


def _query_promotions(
    *,
    today_only: bool = False,
    day: Optional[str] = None,
    category: Optional[str] = None,
    bank_filter: Optional[str] = None,
    supermarket_filter: Optional[str] = None,
    chain_tier: Optional[str] = None,
    search: Optional[str] = None,
    payment_methods: Optional[list[dict]] = None,
    modality_filter: Optional[str] = None,
    discount_filter: Optional[str] = None,
    payment_filter: Optional[str] = None,
    limit: int = 200,
    starts_within_days: int = 0,
) -> list[dict]:
    """Single query helper para todos los comandos. Solo activas y vigentes."""
    conn = _promos_conn()
    today_iso = date.today().isoformat()
    where = [
        "p.is_active = 1",
        "(p.valid_until IS NULL OR p.valid_until = '' OR p.valid_until >= ?)",
        "(p.valid_from IS NULL OR p.valid_from = '' OR p.valid_from <= ?)",
    ]
    # starts_within_days > 0 suma las promos que todavía no empezaron (las
    # usa el asistente para planificar; los comandos muestran sólo vigentes).
    params: list = [today_iso, (date.today() + timedelta(days=starts_within_days)).isoformat()]

    if category:
        if _HAS_SUPERMARKET_CATEGORY:
            where.append("LOWER(COALESCE(s.category, 'supermarket')) = ?")
            params.append(category.lower())
        elif category.lower() != "supermarket":
            where.append("1 = 0")

    if bank_filter:
        where.append(
            "(LOWER(p.bank) LIKE ? OR LOWER(p.wallet) LIKE ? "
            "OR LOWER(COALESCE(p.payment_method,'')) LIKE ? "
            "OR LOWER(COALESCE(p.title,'')) LIKE ?)"
        )
        params.extend([f"%{bank_filter.lower()}%"] * 4)

    if supermarket_filter:
        where.append("LOWER(s.name) LIKE ?")
        params.append(f"%{supermarket_filter.lower()}%")

    if chain_tier:
        tier_clause, tier_params = tier_sql(chain_tier, "p.supermarket_id", big_chain_ids(conn))
        where.append(tier_clause)
        params.extend(tier_params)

    if search:
        where.append("(LOWER(p.title) LIKE ? OR LOWER(p.terms_raw) LIKE ?)")
        params.extend([f"%{search.lower()}%"] * 2)

    requested_day = day or (_today_name() if today_only else None)
    if requested_day:
        requested_day = _DAY_ALIASES.get(
            _strip_accents(requested_day).casefold(), requested_day,
        )
        day_norm = _strip_accents(requested_day).casefold()
        day_variants = [requested_day.casefold()]
        if day_norm not in day_variants:
            day_variants.append(day_norm)
        day_clauses = ["LOWER(p.valid_days) LIKE ?" for _ in day_variants]
        # Sin detalle de día se considera una promo utilizable todos los días,
        # como hasta ahora. Algunos sitios publican “Diario” en vez de
        # “Todos los días”.
        where.append(
            "(p.valid_days IS NULL OR p.valid_days = '' OR "
            + " OR ".join(day_clauses)
            + " OR LOWER(p.valid_days) LIKE '%todos los d%' "
            "OR LOWER(p.valid_days) LIKE '%diario%')"
        )
        params.extend([f"%{variant}%" for variant in day_variants])

    if payment_methods:
        method_clauses = []
        for m in payment_methods:
            name = (m.get("name") or "").lower()
            if name:
                method_clauses.append(
                    "(LOWER(p.bank) LIKE ? OR LOWER(p.wallet) LIKE ? "
                    "OR LOWER(COALESCE(p.payment_method,'')) LIKE ? "
                    "OR LOWER(COALESCE(p.title,'')) LIKE ?)"
                )
                params.extend([f"%{name}%"] * 4)
        if method_clauses:
            where.append("(" + " OR ".join(method_clauses) + ")")

    if modality_filter == "online":
        where.append("LOWER(COALESCE(p.store_types, '')) LIKE '%online%'")
    elif modality_filter == "presencial":
        where.append("LOWER(COALESCE(p.store_types, '')) LIKE '%presencial%'")

    if discount_filter == "descuento":
        where.append("(LOWER(COALESCE(p.discount, '')) LIKE '%descuento%' OR p.discount LIKE '%\\%%' ESCAPE '\\')")
    elif discount_filter == "cuotas":
        where.append("LOWER(COALESCE(p.discount, '')) LIKE '%cuota%'")

    # No todos los sitios publican si el pago es crédito, débito o saldo. El
    # filtro anterior además sólo buscaba "dinero en cuenta", aunque la fuente
    # dijera directamente "Mercado Pago", y no miraba banco/wallet. Eso hacía
    # desaparecer promociones válidas del perfil.
    payment_terms = {
        "credito": ("crédito", "credito", "Crédito", "CRÉDITO", "CREDITO"),
        "debito": ("débito", "debito", "Débito", "DÉBITO", "DEBITO"),
        "cuenta": (
            "dinero en cuenta", "Mercado Pago", "mercado pago", "MERCADO PAGO",
            "Cuenta DNI", "cuenta dni", "Personal Pay", "personal pay",
            "Ualá", "uala", "Naranja X", "naranja x",
        ),
    }
    payment_columns = (
        "p.card_type", "p.payment_method", "p.title", "p.terms_raw", "p.bank", "p.wallet",
    )
    if payment_filter in payment_terms:
        clauses = []
        for term in payment_terms[payment_filter]:
            clauses.append("(" + " OR ".join(
                f"COALESCE({column}, '') LIKE ?" for column in payment_columns
            ) + ")")
            params.extend([f"%{term}%"] * len(payment_columns))
        where.append("(" + " OR ".join(clauses) + ")")
    elif payment_filter == "sin_info":
        known_clauses = []
        for terms in payment_terms.values():
            for term in terms:
                known_clauses.append("(" + " OR ".join(
                    f"COALESCE({column}, '') LIKE ?" for column in payment_columns
                ) + ")")
                params.extend([f"%{term}%"] * len(payment_columns))
        where.append("NOT (" + " OR ".join(known_clauses) + ")")

    sql = f"""
        SELECT p.id, p.title, p.discount, p.bank, p.wallet, p.card_type,
               p.payment_method, p.store_types, p.valid_days,
               p.valid_from, p.valid_until, p.tope, p.min_purchase,
               p.terms_raw, p.exclusions, p.requirements, p.url, p.acumulable, p.mobility_kind, p.coverage,
               s.name AS supermarket_name,
               {"COALESCE(s.category, 'supermarket')" if _HAS_SUPERMARKET_CATEGORY else "'supermarket'"} AS category
        FROM promotions p
        JOIN supermarkets s ON p.supermarket_id = s.id
        WHERE {' AND '.join(where)}
        ORDER BY s.name, p.scraped_at DESC
        LIMIT ?
    """
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    promotions = [dict(r) for r in rows]
    return [
        promo for promo in promotions
        if not payment_methods or promotion_matches_payment_methods(promo, payment_methods)
    ]


# ── Render helpers (HTML) ─────────────────────────────────────────────────────
def _esc(value) -> str:
    """Escape seguro para parse_mode=HTML."""
    if value is None:
        return ""
    return html.escape(str(value), quote=False)


def _format_promo_html(p: dict) -> str:
    """Formatea una promo en HTML escapado."""
    discount = _esc(p.get("discount") or "")
    entity = _esc(p.get("bank") or p.get("wallet") or "N/A")
    parts = [f"💳 <b>{discount}</b> — {entity}"]

    details = []
    if p.get("valid_days"):
        details.append(f"📅 {_esc(p['valid_days'])}")
    if p.get("store_types"):
        details.append(f"🏪 {_esc(p['store_types'])}")
    if p.get("coverage"):
        details.append(f"📍 {_esc(p['coverage'])}")
    if p.get("tope"):
        details.append(f"⚠️ Tope {_esc(p['tope'])}")
    if p.get("min_purchase"):
        details.append(f"🛍️ Mínimo {_esc(p['min_purchase'])}")
    if details:
        parts.append("   " + " | ".join(details))
    exclusion_preview = _condition_preview(p.get("exclusions"), limit=260)
    if exclusion_preview:
        parts.append(f"⚠️ <b>Exclusiones:</b> {_esc(exclusion_preview)}")
    return "\n".join(parts)


def _condition_items(value) -> list[str]:
    """Normaliza listas JSON de terms_conditions y textos históricos."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    if not text or text == "[]":
        return []
    try:
        decoded = json.loads(text)
    except (TypeError, ValueError):
        decoded = None
    if isinstance(decoded, list):
        return [str(item).strip() for item in decoded if str(item).strip()]
    if isinstance(decoded, str) and decoded.strip():
        return [decoded.strip()]
    return [text]


def _condition_preview(value, limit: int) -> str:
    """Da un adelanto legible, sin llenar el listado de resultados con T&C."""
    items = _condition_items(value)
    if not items:
        return ""
    text = " ".join(items)
    text = re.sub(r"\s+", " ", text).strip()
    generic = {"aplican exclusiones", "aplica exclusiones", "ver condiciones"}
    if text.lower().strip(". ") in generic:
        return "Aplican exclusiones; abrí el detalle."
    if len(text) > limit:
        return text[:limit - 1].rstrip(" ,;.") + "…"
    return text


def _paginate(promos: list[dict], page: int) -> tuple[list[dict], int]:
    """Devuelve (slice, total_pages) — page es 1-indexed."""
    total_pages = max(1, (len(promos) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))
    start = (page - 1) * PAGE_SIZE
    return promos[start:start + PAGE_SIZE], total_pages


def _render_promos(promos: list[dict], header: str, page: int = 1) -> tuple[str, dict]:
    """Devuelve (texto formateado HTML, reply_markup). Vacío si no hay promos."""
    if not promos:
        return f"{header}\n\n<i>No se encontraron promociones.</i>", {}

    page_promos, total_pages = _paginate(promos, page)

    lines = [header, "─" * 28]
    for p in page_promos:
        sm = _esc(p.get("supermarket_name") or "")
        lines.append(f"🏷️ <b>{sm}</b>")
        lines.append(_format_promo_html(p))
        lines.append("")
    lines.append(f"<i>Página {page}/{total_pages} · {len(promos)} resultados</i>")
    return "\n".join(lines), {}


def _pagination_markup(callback_prefix: str, page: int, total_pages: int,
                        extra_args: str = "") -> dict:
    """Inline keyboard «1/N»."""
    if total_pages <= 1:
        return {}
    suffix = f":{extra_args}" if extra_args else ""
    buttons = []
    if page > 1:
        buttons.append({
            "text": "« Anterior",
            "callback_data": f"{callback_prefix}:{page - 1}{suffix}"[:64],
        })
    buttons.append({"text": f"{page}/{total_pages}", "callback_data": "noop"})
    if page < total_pages:
        buttons.append({
            "text": "Siguiente »",
            "callback_data": f"{callback_prefix}:{page + 1}{suffix}"[:64],
        })
    return {"inline_keyboard": [buttons]}


def _category_markup(scope: str) -> dict:
    """Selector inicial para no mezclar rubros con reglas distintas."""
    return {
        "inline_keyboard": [[
            {"text": "🛒 Supermercados", "callback_data": f"{scope}cat:supermarket"},
            {"text": "⛽ Combustible", "callback_data": f"{scope}cat:fuel"},
        ], [{"text": "🚇 Movilidad", "callback_data": f"{scope}cat:mobility"}]]
        + ([[
            {"text": "🏬 Cadenas grandes", "callback_data": "hoycat:grandes"},
            {"text": "🏪 Comercios chicos", "callback_data": "hoycat:chicos"},
        ], [{"text": "✈️ Viajes", "callback_data": "hoycat:travel"}]] if scope == "hoy" else [])
    }


def _results_markup(promos: list[dict], callback_prefix: str, page: int,
                    total_pages: int, scope: str, category_code: str,
                    filter_state: Optional[tuple[str, str]] = None) -> dict:
    """Paginación, acceso a condiciones y filtro guiado para un resultado."""
    if filter_state:
        filter_kind, filter_value = filter_state
        markup = _filtered_pagination_markup(scope, category_code, filter_kind, filter_value, page, total_pages)
    else:
        markup = _pagination_markup(callback_prefix, page, total_pages)
    rows = list(markup.get("inline_keyboard", []))
    page_promos, _ = _paginate(promos, page)
    for promo in page_promos:
        promo_id = promo.get("id")
        if isinstance(promo_id, int) and promo_id > 0:
            rows.append([{
                "text": _conditions_button_text(promo),
                "callback_data": f"terms:{promo_id}",
            }])
    rows.append([{"text": "⚙️ Filtrar resultados", "callback_data": f"f:{scope}:{category_code}"}])
    return {"inline_keyboard": rows}


def _quick_results_markup(promos: list[dict], command_slug: str, page: int,
                          total_pages: int) -> dict:
    """Paginación y legales para los atajos de texto con día/comercio.

    Los filtros guiados de /hoy guardan su estado en callbacks propios. Para
    estos atajos preservamos en cambio el comando completo, incluido el día
    solicitado, para que una página siguiente no vuelva accidentalmente a hoy.
    """
    markup = _pagination_markup("quick", page, total_pages, extra_args=command_slug)
    rows = list(markup.get("inline_keyboard", []))
    page_promos, _ = _paginate(promos, page)
    for promo in page_promos:
        promo_id = promo.get("id")
        if isinstance(promo_id, int) and promo_id > 0:
            rows.append([{
                "text": _conditions_button_text(promo),
                "callback_data": f"terms:{promo_id}",
            }])
    return {"inline_keyboard": rows} if rows else {}


def _conditions_button_text(promo: dict) -> str:
    """Etiqueta cada legal con el mismo contexto visible en su tarjeta."""
    supermarket = str(promo.get("supermarket_name") or "Promo").strip()
    discount = str(promo.get("discount") or "").strip()
    entity = str(promo.get("bank") or promo.get("wallet") or "").strip()
    title = str(promo.get("title") or "").strip()

    details = [supermarket]
    if discount:
        details.append(discount)
    if entity and entity.lower() not in discount.lower():
        details.append(entity)
    # Para promos sin descuento (por ejemplo MODO + BNA), el nombre permite
    # identificar el botón sin repetir una etiqueta genérica.
    if len(details) == 1 and title:
        details.append(title)
    label = " · ".join(details)
    return f"📋 {label}"[:64].rstrip(" ·")


def _filtered_pagination_markup(scope: str, category: str, filter_kind: str,
                                filter_value: str, page: int, total_pages: int) -> dict:
    if total_pages <= 1:
        return {}
    buttons = []
    if page > 1:
        buttons.append({"text": "« Anterior", "callback_data": f"pf:{scope}:{category}:{filter_kind}:{filter_value}:{page - 1}"})
    buttons.append({"text": f"{page}/{total_pages}", "callback_data": "noop"})
    if page < total_pages:
        buttons.append({"text": "Siguiente »", "callback_data": f"pf:{scope}:{category}:{filter_kind}:{filter_value}:{page + 1}"})
    return {"inline_keyboard": [buttons]}


# ── Comandos ──────────────────────────────────────────────────────────────────
def cmd_start(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    text = (
        "👋 <b>Hola! Soy el bot de PromoAR</b>\n\n"
        "Te muestro promos bancarias activas en supermercados y combustibles "
        "de Argentina.\n\n"
        "<b>Comandos públicos:</b>\n"
        "• /hoy — elegí promos de supermercados o combustible\n"
        "• /miercoles — promos que aplican ese día (también lunes…domingo)\n"
        "• /carrefour-miercoles — combiná comercio/banco y día\n"
        "• /buscar &lt;texto&gt; — buscar promos\n"
        "• /banco &lt;nombre&gt; — filtrar por banco/wallet\n"
        "• /super &lt;nombre&gt; — filtrar por super o marca\n"
        "• /combustible — promos de combustible hoy\n"
        "• Escribime una pregunta — ej. <i>¿Cuál es el mejor descuento en nafta el sábado?</i>\n"
        "• /stats — estadísticas\n\n"
        "<b>Comandos personalizados</b> (requieren cuenta):\n"
        "• /alerta &lt;producto&gt; — aviso cuando baje el precio (ver /alertas)\n"
        "• /lista — tus productos y supermercados habituales\n"
        "• /seguir &lt;super&gt; — agregar un supermercado a tu lista\n"
        "• /mis — promos para tus medios de pago\n"
        "• /mis-miercoles — tus promos para un día específico\n"
        "• /mis-dias-nafta — qué días hay promos de nafta con tus medios\n"
        "• /mis-dias-super — qué días hay promos de súper con tus medios\n"
        "• /medios — ver tus medios\n"
        "• /notify on|off — toggle notificaciones diarias\n"
        "• /hora &lt;0-23&gt; — hora del digest diario\n\n"
        "Para vincular tu cuenta, registrate en la web y agregá este chat_id "
        f"en tu perfil:\n<code>{_esc(chat_id)}</code>\n\n"
        "/ayuda — más detalles"
    )
    return text, {}


def cmd_ayuda(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    text = (
        "📖 <b>Ayuda — PromoAR Bot</b>\n\n"
        "<b>Comandos públicos</b>\n\n"
        "<code>/hoy</code> — Elegí supermercados o combustible y recibí solo esa categoría.\n\n"
        "<code>/miercoles</code> — Promos vigentes que aplican el miércoles. También "
        "<code>/lunes</code> a <code>/domingo</code>.\n"
        "<code>/mis-miercoles</code> — Lo mismo, filtrado por tus medios de pago.\n"
        "<code>/mis-dias-nafta</code> — Días con promos de combustible para tus medios.\n"
        "<code>/mis-dias-super</code> — Días con promos de supermercados para tus medios.\n"
        "<code>/carrefour</code> o <code>/galicia</code> — Atajo por supermercado, "
        "banco o billetera. Combiná: <code>/carrefour-miercoles</code>.\n"
        "Podés usar guión bajo si preferís: <code>/mis_miercoles</code>.\n\n"
        "<code>/buscar nafta</code> — Busca \"nafta\" en título y T&amp;C.\n\n"
        "<code>/banco galicia</code> — Promos del Banco Galicia.\n"
        "<code>/banco modo</code> — Promos pagando con MODO.\n\n"
        "<code>/super coto</code> — Promos en Coto.\n"
        "<code>/super ypf</code> — Promos en YPF.\n\n"
        "<code>/combustible</code> — Solo promos de combustible vigentes hoy.\n\n"
        "<b>Preguntas en lenguaje natural</b>\n\n"
        "También podés escribirme sin comando. Entiendo comercio, banco o "
        "billetera, día (hoy, mañana, sábado, finde), súper o nafta, QR/NFC y "
        "online o tiendas. Por ejemplo:\n"
        "<i>¿Qué promos hay hoy en Coto?</i>\n"
        "<i>¿Cuál es el mejor descuento en nafta el sábado?</i>\n"
        "<i>Promos con Cuenta DNI esta semana</i>\n"
        "<i>Descuentos con QR de Mercado Pago en Día</i>\n"
        "<i>¿El vino Alaris está excluido en Coto?</i>\n"
        "<i>¿Dónde está más barata la proteína Star Nutrition 2 lb?</i>\n\n"
        "Las recomendaciones usan tus medios vinculados si tenés cuenta y aclaran "
        "cuando los T&amp;C no permiten confirmar un producto.\n\n"
        "<b>Alertas de precio</b> (requieren cuenta)\n\n"
        "<code>/alerta leche la serenisima 1l</code> — te aviso ante una baja de $1000 y 10 %.\n"
        "<code>/alerta heladera samsung rt29k577j a $1000000</code> — te aviso al llegar a ese precio.\n"
        "<code>/alertas</code> — ver tus alertas. <code>/quitar 3</code> — borrar la #3.\n\n"
        "<code>/lista</code> — ver tus productos y supermercados habituales.\n"
        "<code>/seguir coto</code> — agregar un súper al digest.\n"
        "<code>/dejar coto</code> — dejar de seguirlo.\n\n"
        "<code>/stats</code> — Total de promos, supers y bancos.\n\n"
        "<b>Comandos privados</b> (requieren cuenta linkeada)\n\n"
        "<code>/mis</code> — Promos que matchean tus medios de pago.\n"
        "<code>/medios</code> — Ver tus medios. Editá desde la web.\n"
        "<code>/notify on</code> o <code>/notify off</code> — Toggle digest diario.\n"
        "<code>/hora 9</code> — Cambiar hora del digest (0-23).\n\n"
        "Para vincular: registrate en la web → perfil → "
        f"pegá <code>{_esc(chat_id)}</code> en \"Telegram chat_id\"."
    )
    return text, {}


def cmd_hoy(chat_id: str, args: str, user_db: UserDatabase, page: int = 1) -> tuple[str, dict]:
    today_label = datetime.now().strftime("%A %d/%m").capitalize()
    text = (
        f"📅 <b>Promos de hoy — {_esc(today_label)}</b>\n\n"
        "¿Qué promociones querés ver?"
    )
    return text, _category_markup("hoy")


def _cmd_hoy_category(category: str, header: str, callback_prefix: str,
                       page: int) -> tuple[str, dict]:
    promos = _query_promotions(today_only=True, category=category)
    text, _ = _render_promos(promos, header, page)
    _, total_pages = _paginate(promos, page)
    category_code = {"supermarket": "s", "fuel": "f", "mobility": "v", "travel": "t"}[category]
    return text, _results_markup(promos, callback_prefix, page, total_pages, "h", category_code)


def cmd_hoy_supermarkets(chat_id: str, args: str, user_db: UserDatabase,
                         page: int = 1) -> tuple[str, dict]:
    return _cmd_hoy_category(
        "supermarket", "🛒 <b>Promos de supermercados — hoy</b>", "hoysuper", page,
    )


def cmd_hoy_travel(chat_id: str, args: str, user_db: UserDatabase, page: int = 1) -> tuple[str, dict]:
    return _cmd_hoy_category(
        "travel", "✈️ <b>Promos de viajes — hoy</b>", "hoytravel", page,
    )


def _cmd_hoy_tier(tier: str, header: str, callback_prefix: str, page: int) -> tuple[str, dict]:
    promos = _query_promotions(today_only=True, category="supermarket", chain_tier=tier)
    text, _ = _render_promos(promos, header, page)
    _, total_pages = _paginate(promos, page)
    return text, _results_markup(promos, callback_prefix, page, total_pages, "h", "s")


def cmd_hoy_grandes(chat_id: str, args: str, user_db: UserDatabase,
                    page: int = 1) -> tuple[str, dict]:
    return _cmd_hoy_tier(
        TIER_BIG, "🏬 <b>Promos de cadenas grandes — hoy</b>", "hoygrandes", page,
    )


def cmd_hoy_chicos(chat_id: str, args: str, user_db: UserDatabase,
                   page: int = 1) -> tuple[str, dict]:
    return _cmd_hoy_tier(
        TIER_SMALL, "🏪 <b>Promos de comercios chicos — hoy</b>", "hoychicos", page,
    )


def cmd_hoy_fuel(chat_id: str, args: str, user_db: UserDatabase,
                 page: int = 1) -> tuple[str, dict]:
    return _cmd_hoy_category(
        "fuel", "⛽ <b>Promos de combustible — hoy</b>", "hoyfuel", page,
    )


def cmd_hoy_mobility(chat_id: str, args: str, user_db: UserDatabase,
                     page: int = 1) -> tuple[str, dict]:
    return _cmd_hoy_category(
        "mobility", "🚇 <b>Promos de movilidad — hoy</b>", "hoymobility", page,
    )


def _linked_payment_methods(chat_id: str, user_db: UserDatabase) -> tuple[Optional[str], list[dict]]:
    user = user_db.get_user_by_telegram_chat_id(chat_id)
    if not user:
        return (
            "🔒 <b>No tenés cuenta linkeada</b>\n\n"
            "Para usar /mis, registrate en la web y pegá este chat_id en tu perfil:\n"
            f"<code>{_esc(chat_id)}</code>",
            [],
        )

    methods = user_db.get_user_payment_methods(user["id"])
    if not methods:
        return (
            "💳 <b>Tu cuenta no tiene medios de pago</b>\n\n"
            "Configurá tus tarjetas/billeteras desde la web (perfil → medios de pago) "
            "y volvé a probar /mis.",
            [],
        )
    return None, methods


def _cmd_mis_category(chat_id: str, user_db: UserDatabase, category: str,
                      header: str, callback_prefix: str, page: int = 1,
                      modality_filter: Optional[str] = None,
                      discount_filter: Optional[str] = None,
                      payment_filter: Optional[str] = None) -> tuple[str, dict]:
    error, methods = _linked_payment_methods(chat_id, user_db)
    if error:
        return error, {}

    promos = _query_promotions(
        today_only=True,
        category=category,
        payment_methods=methods,
        modality_filter=modality_filter,
        discount_filter=discount_filter,
        payment_filter=payment_filter,
    )
    methods_str = _esc(", ".join(method["name"] for method in methods))
    text, _ = _render_promos(promos, f"{header}\n<i>Medios: {methods_str}</i>", page)
    _, total_pages = _paginate(promos, page)
    category_code = {"supermarket": "s", "fuel": "f", "mobility": "v", "travel": "t"}[category]
    return text, _results_markup(promos, callback_prefix, page, total_pages, "m", category_code)


def cmd_mis_supermarkets(chat_id: str, args: str, user_db: UserDatabase,
                         page: int = 1) -> tuple[str, dict]:
    return _cmd_mis_category(
        chat_id, user_db, "supermarket", "💳 <b>Tus promos de supermercados — hoy</b>",
        "missuper", page,
    )


def cmd_mis_fuel(chat_id: str, args: str, user_db: UserDatabase,
                 page: int = 1) -> tuple[str, dict]:
    return _cmd_mis_category(
        chat_id, user_db, "fuel", "⛽ <b>Tus promos de combustible — hoy</b>",
        "misfuel", page,
    )


def cmd_mis_mobility(chat_id: str, args: str, user_db: UserDatabase,
                     page: int = 1) -> tuple[str, dict]:
    return _cmd_mis_category(
        chat_id, user_db, "mobility", "🚇 <b>Tus promos de movilidad — hoy</b>",
        "mismobility", page,
    )


def _cmd_mis_dias_category(
    chat_id: str,
    user_db: UserDatabase,
    *,
    category: str,
    category_label: str,
    emoji: str,
) -> tuple[str, dict]:
    """Resume los días con promociones semanales para los medios vinculados."""
    error, methods = _linked_payment_methods(chat_id, user_db)
    if error:
        return error, {}

    promos = _query_promotions(category=category, payment_methods=methods, limit=1000)
    days_with_promos: dict[str, list[dict]] = {}
    for day_name in DAY_NAMES_ES:
        day_promos = [
            promo for promo in promos
            if _promo_applies_on_day(promo.get("valid_days"), day_name)
        ]
        if day_promos:
            days_with_promos[day_name] = day_promos

    if not days_with_promos:
        return (
            f"{emoji} <b>No encontré promos vigentes de {category_label} para tus medios de pago.</b>\n\n"
            "Probá más tarde: las promociones se actualizan cuando se renuevan las fuentes.",
            {},
        )

    lines = [f"{emoji} <b>Días con promos de {category_label} para tus medios</b>", ""]
    for day_name, day_promos in days_with_promos.items():
        lines.append(f"📅 <b>{_esc(day_name.capitalize())}</b> · {len(day_promos)} promo{'s' if len(day_promos) != 1 else ''}")
        for promo in day_promos[:3]:
            merchant = _esc(promo.get("supermarket_name") or "Comercio")
            discount = _esc(promo.get("discount") or "Beneficio")
            entity = _esc(promo.get("bank") or promo.get("wallet") or promo.get("payment_method") or "medio de pago")
            lines.append(f"  • {merchant}: {discount} con {entity}")
        if len(day_promos) > 3:
            lines.append(f"  • y {len(day_promos) - 3} más")
        lines.append("")

    methods_str = _esc(", ".join(method["name"] for method in methods if method.get("name")))
    lines.append(f"<i>Medios: {methods_str}</i>")
    return "\n".join(lines), {}


def cmd_mis_dias_nafta(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    return _cmd_mis_dias_category(
        chat_id, user_db, category="fuel", category_label="nafta", emoji="⛽",
    )


def cmd_mis_dias_super(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    return _cmd_mis_dias_category(
        chat_id, user_db, category="supermarket", category_label="supermercados", emoji="🛒",
    )


def _promo_applies_on_day(valid_days: Optional[str], day_name: str) -> bool:
    """Interpreta restricciones semanales y conserva promos sin días publicados."""
    value = _strip_accents(str(valid_days or "")).casefold()
    if not value or "todos los d" in value or "diario" in value:
        return True
    normalized_day = _strip_accents(day_name).casefold()
    return normalized_day in value


def cmd_movilidad(chat_id: str, args: str, user_db: UserDatabase,
                  page: int = 1) -> tuple[str, dict]:
    return cmd_hoy_mobility(chat_id, args, user_db, page)


def cmd_mis(chat_id: str, args: str, user_db: UserDatabase, page: int = 1) -> tuple[str, dict]:
    error, _ = _linked_payment_methods(chat_id, user_db)
    if error:
        return error, {}
    return (
        "💳 <b>Tus promos de hoy</b>\n\n"
        "¿Qué categoría querés revisar con tus medios de pago?",
        _category_markup("mis"),
    )


def cmd_buscar(chat_id: str, args: str, user_db: UserDatabase, page: int = 1) -> tuple[str, dict]:
    query = (args or "").strip()
    if not query:
        return "❓ Uso: <code>/buscar &lt;texto&gt;</code> — ej: <code>/buscar nafta</code>", {}
    promos = _query_promotions(search=query)
    header = f"🔍 <b>Búsqueda:</b> <code>{_esc(query)}</code>"
    text, _ = _render_promos(promos, header, page)
    _, total_pages = _paginate(promos, page)
    return text, _pagination_markup("buscar", page, total_pages, extra_args=query[:32])


def cmd_banco(chat_id: str, args: str, user_db: UserDatabase, page: int = 1) -> tuple[str, dict]:
    bank = (args or "").strip()
    if not bank:
        return "❓ Uso: <code>/banco &lt;nombre&gt;</code> — ej: <code>/banco galicia</code> o <code>/banco modo</code>", {}
    promos = _query_promotions(bank_filter=bank)
    header = f"🏦 <b>Promos de:</b> <code>{_esc(bank)}</code>"
    text, _ = _render_promos(promos, header, page)
    _, total_pages = _paginate(promos, page)
    return text, _pagination_markup("banco", page, total_pages, extra_args=bank[:32])


def cmd_super(chat_id: str, args: str, user_db: UserDatabase, page: int = 1) -> tuple[str, dict]:
    sm = (args or "").strip()
    if not sm:
        return "❓ Uso: <code>/super &lt;nombre&gt;</code> — ej: <code>/super coto</code> o <code>/super ypf</code>", {}
    promos = _query_promotions(supermarket_filter=sm)
    header = f"🏪 <b>Promos en:</b> <code>{_esc(sm)}</code>"
    text, _ = _render_promos(promos, header, page)
    _, total_pages = _paginate(promos, page)
    return text, _pagination_markup("super", page, total_pages, extra_args=sm[:32])


def cmd_combustible(chat_id: str, args: str, user_db: UserDatabase, page: int = 1) -> tuple[str, dict]:
    promos = _query_promotions(today_only=True, category="fuel")
    header = "⛽ <b>Promos de combustible — hoy</b>"
    text, _ = _render_promos(promos, header, page)
    _, total_pages = _paginate(promos, page)
    return text, _pagination_markup("combustible", page, total_pages)


def _command_key(value: str) -> str:
    """Clave corta, sin acentos ni separadores, para un comando de Telegram."""
    return re.sub(r"[^a-z0-9]", "", _strip_accents(value or "").casefold())


def _entity_keys(name: str) -> set[str]:
    """Alias previsibles de comercios y entidades para atajos como /galicia."""
    raw = _command_key(name)
    keys = {raw}
    for prefix in ("banco", "supermercado", "supermercados", "estaciondeservicio"):
        if raw.startswith(prefix) and len(raw) > len(prefix):
            keys.add(raw[len(prefix):])
    return keys


def _quick_entity_candidates() -> list[tuple[str, str]]:
    """Catálogo vivo de comercios, bancos y billeteras con promos activas."""
    conn = _promos_conn()
    today_iso = date.today().isoformat()
    try:
        active = (
            "p.is_active = 1 "
            "AND (p.valid_until IS NULL OR p.valid_until = '' OR p.valid_until >= ?) "
            "AND (p.valid_from IS NULL OR p.valid_from = '' OR p.valid_from <= ?)"
        )
        stores = conn.execute(
            f"SELECT DISTINCT s.name FROM supermarkets s JOIN promotions p ON p.supermarket_id = s.id "
            f"WHERE {active}",
            (today_iso, today_iso),
        ).fetchall()
        entities = conn.execute(
            f"SELECT DISTINCT p.bank AS name, 'bank' AS kind FROM promotions p WHERE {active} "
            "AND p.bank IS NOT NULL AND TRIM(p.bank) != '' "
            "UNION "
            f"SELECT DISTINCT p.wallet AS name, 'wallet' AS kind FROM promotions p WHERE {active} "
            "AND p.wallet IS NOT NULL AND TRIM(p.wallet) != ''",
            (today_iso, today_iso, today_iso, today_iso),
        ).fetchall()
    finally:
        conn.close()
    return [("supermarket", row["name"]) for row in stores] + [
        (row["kind"], row["name"]) for row in entities
    ]


def _resolve_quick_entity(command_part: str) -> tuple[Optional[tuple[str, str]], list[str]]:
    """Resuelve /carrefour o /galicia al comercio o entidad publicado.

    Se elige una coincidencia exacta (incluyendo alias sin "Banco") antes que
    una parcial. Ante un empate real se pide usar un nombre más específico.
    """
    wanted = _command_key(command_part.replace("-", " ").replace("_", " "))
    if len(wanted) < 2:
        return None, []

    ranked: list[tuple[int, str, str]] = []
    for kind, name in _quick_entity_candidates():
        keys = _entity_keys(name)
        if wanted in keys:
            score = 0
        elif any(key.startswith(wanted) or key.endswith(wanted) for key in keys):
            score = 1
        elif any(wanted in key for key in keys):
            score = 2
        else:
            continue
        ranked.append((score, kind, name))
    if not ranked:
        return None, []

    best_score = min(score for score, _, _ in ranked)
    best = [(kind, name) for score, kind, name in ranked if score == best_score]
    # Un banco y una wallet con el mismo nombre se consultan igual; no es una
    # ambigüedad para el usuario. Comercios sí se diferencian explícitamente.
    unique = {(kind, name) for kind, name in best}
    names = sorted({name for _, name in unique})
    if len(names) != 1:
        return None, names
    return next(iter(unique)), names


def _parse_quick_command(command: str) -> Optional[tuple[bool, Optional[str], Optional[str]]]:
    """Parsea /mis-carrefour-miercoles sin depender de comandos hardcodeados."""
    normalized = _strip_accents(command or "").casefold().replace("_", "-")
    normalized = re.sub(r"-+", "-", normalized).strip("-")
    if not _QUICK_COMMAND_RE.fullmatch(normalized):
        return None
    parts = normalized.split("-")
    personalized = parts[:1] == ["mis"]
    if personalized:
        parts = parts[1:]
    day_parts = [part for part in parts if part in _DAY_ALIASES]
    if len(day_parts) > 1:
        return None
    day = _DAY_ALIASES[day_parts[0]] if day_parts else None
    if day_parts:
        parts.remove(day_parts[0])
    entity = "-".join(parts) or None
    if not day and not entity:
        return None
    return personalized, day, entity


def _quick_command_reply(chat_id: str, command: str, user_db: UserDatabase,
                         page: int = 1) -> Optional[tuple[str, dict]]:
    """Ejecuta atajos públicos y personalizados de día, comercio o banco."""
    parsed = _parse_quick_command(command)
    if not parsed:
        return None
    personalized, day, entity_part = parsed
    entity: Optional[tuple[str, str]] = None
    if entity_part:
        entity, alternatives = _resolve_quick_entity(entity_part)
        if not entity:
            if alternatives:
                suggestions = ", ".join(f"<code>/{_esc(_strip_accents(name).casefold().replace(' ', '-'))}</code>" for name in alternatives[:4])
                return f"❓ Encontré varias opciones. Probá con: {suggestions}", {}
            return (
                f"❓ No encontré un supermercado, banco o billetera para "
                f"<code>{_esc(entity_part)}</code>.",
                {},
            )

    methods: list[dict] = []
    if personalized:
        error, methods = _linked_payment_methods(chat_id, user_db)
        if error:
            return error, {}

    query_kwargs: dict = {}
    if day:
        query_kwargs["day"] = day
    if methods:
        query_kwargs["payment_methods"] = methods
    if entity:
        kind, name = entity
        query_kwargs["supermarket_filter" if kind == "supermarket" else "bank_filter"] = name
    promos = _query_promotions(**query_kwargs)

    day_label = f" del {_esc(day)}" if day else ""
    if entity:
        kind, name = entity
        icon = "🏪" if kind == "supermarket" else "🏦"
        subject = f"Promos {'en' if kind == 'supermarket' else 'de'} {_esc(name)}"
        if personalized:
            subject = f"Tus promociones {'en' if kind == 'supermarket' else 'con'} {_esc(name)}"
        header = f"{icon} <b>{subject}{day_label}</b>"
    else:
        header = f"{'💳' if personalized else '📅'} <b>{'Tus promos' if personalized else 'Promos'}{day_label}</b>"
    if personalized:
        header += f"\n<i>Medios: {_esc(', '.join(method['name'] for method in methods))}</i>"

    text, _ = _render_promos(promos, header, page)
    _, total_pages = _paginate(promos, page)
    callback_slug = _strip_accents(command).casefold().replace("_", "-")
    return text, _quick_results_markup(promos, callback_slug, page, total_pages)


def cmd_quick(chat_id: str, args: str, user_db: UserDatabase,
              page: int = 1) -> tuple[str, dict]:
    """Handler interno para paginar los atajos de texto."""
    return _quick_command_reply(chat_id, args, user_db, page) or ("❓ Comando inválido.", {})


def cmd_stats(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    conn = _promos_conn()
    today_iso = date.today().isoformat()
    active_clause = (
        "p.is_active = 1 "
        "AND (p.valid_until IS NULL OR p.valid_until = '' OR p.valid_until >= ?) "
        "AND (p.valid_from IS NULL OR p.valid_from = '' OR p.valid_from <= ?)"
    )
    total = conn.execute(
        f"SELECT COUNT(*) FROM promotions p WHERE {active_clause}",
        (today_iso, today_iso),
    ).fetchone()[0]
    category_expr = "COALESCE(s.category, 'supermarket')" if _HAS_SUPERMARKET_CATEGORY else "'supermarket'"
    by_cat = conn.execute(f"""
        SELECT {category_expr} AS cat, COUNT(p.id) AS n
        FROM promotions p JOIN supermarkets s ON p.supermarket_id = s.id
        WHERE {active_clause} GROUP BY cat
    """, (today_iso, today_iso)).fetchall()
    super_n = conn.execute(
        "SELECT COUNT(DISTINCT s.id) FROM supermarkets s "
        f"JOIN promotions p ON p.supermarket_id = s.id WHERE {active_clause}",
        (today_iso, today_iso),
    ).fetchone()[0]
    bank_n = conn.execute(
        f"SELECT COUNT(DISTINCT bank) FROM promotions p WHERE {active_clause} "
        "AND bank IS NOT NULL AND bank != ''",
        (today_iso, today_iso),
    ).fetchone()[0]
    conn.close()

    cat_lines = [f"  • {_esc(r['cat'])}: {r['n']}" for r in by_cat]
    text = (
        "📊 <b>Estadísticas PromoAR</b>\n\n"
        f"🎯 Promos activas: <b>{total}</b>\n"
        f"🏪 Comercios con promos: <b>{super_n}</b>\n"
        f"🏦 Bancos/wallets distintos: <b>{bank_n}</b>\n\n"
        "<b>Por categoría:</b>\n" + "\n".join(cat_lines)
    )
    return text, {}


def cmd_medios(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    user = user_db.get_user_by_telegram_chat_id(chat_id)
    if not user:
        return "🔒 Linkea tu cuenta primero. Usá /start para ver cómo.", {}

    methods = user_db.get_user_payment_methods(user["id"])
    if not methods:
        text = (
            "💳 <b>No tenés medios de pago configurados</b>\n\n"
            "Editalos desde la web (perfil → medios de pago)."
        )
        return text, {}

    by_type: dict[str, list[str]] = {}
    for m in methods:
        by_type.setdefault(m["type"], []).append(m["name"])
    lines = ["💳 <b>Tus medios de pago</b>\n"]
    type_labels = {"bank": "🏦 Bancos", "wallet": "📱 Wallets", "club": "🎟️ Clubes"}
    for t, names in by_type.items():
        lines.append(f"<b>{type_labels.get(t, _esc(t))}:</b>")
        for n in names:
            lines.append(f"  • {_esc(n)}")
        lines.append("")
    lines.append("<i>Para editar, usá la web (perfil).</i>")
    return "\n".join(lines), {}


def cmd_notify(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    user = user_db.get_user_by_telegram_chat_id(chat_id)
    if not user:
        return "🔒 Linkea tu cuenta primero. Usá /start.", {}

    flag = (args or "").strip().lower()
    if flag not in ("on", "off"):
        current = "ON" if user.get("notify_daily") else "OFF"
        return f"🔔 Notificaciones: <b>{current}</b>\n\nUso: <code>/notify on</code> o <code>/notify off</code>", {}

    notify_on = flag == "on"
    user_db.update_user_telegram(
        user["id"],
        chat_id,
        notify_daily=notify_on,
        notify_hour=user.get("notify_hour") or 9,
    )
    return f"✅ Notificaciones diarias <b>{'activadas' if notify_on else 'desactivadas'}</b>", {}


def cmd_hora(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    user = user_db.get_user_by_telegram_chat_id(chat_id)
    if not user:
        return "🔒 Linkea tu cuenta primero. Usá /start.", {}

    raw = (args or "").strip()
    try:
        hour = int(raw)
        assert 0 <= hour <= 23
    except (ValueError, AssertionError):
        current = user.get("notify_hour") or 9
        return f"🕐 Hora actual del digest: <b>{current}:00</b>\n\nUso: <code>/hora 9</code> (entre 0 y 23)", {}

    user_db.update_user_telegram(
        user["id"],
        chat_id,
        notify_daily=bool(user.get("notify_daily")),
        notify_hour=hour,
    )
    return f"✅ Digest diario configurado a las <b>{hour}:00</b>", {}


# ── Filtros guiados de resultados ────────────────────────────────────────────
_FILTER_DIMENSIONS = {
    "m": ("Modalidad", [("o", "🌐 Online"), ("p", "🏪 Presencial")]),
    "b": ("Tipo de beneficio", [("d", "🏷️ Descuento"), ("q", "🧾 Cuotas")]),
    "p": (
        "Medio de pago",
        [
            ("c", "💳 Crédito"),
            ("d", "💳 Débito"),
            ("e", "💰 Dinero en cuenta"),
            ("u", "❔ No informado"),
        ],
    ),
}
_FILTER_VALUES = {
    ("m", "o"): ("modality_filter", "online", "Online"),
    ("m", "p"): ("modality_filter", "presencial", "Presencial"),
    ("b", "d"): ("discount_filter", "descuento", "Descuento"),
    ("b", "q"): ("discount_filter", "cuotas", "Cuotas"),
    ("p", "c"): ("payment_filter", "credito", "Crédito"),
    ("p", "d"): ("payment_filter", "debito", "Débito"),
    ("p", "e"): ("payment_filter", "cuenta", "Dinero en cuenta"),
    ("p", "u"): ("payment_filter", "sin_info", "Medio no informado"),
}
_SCOPE_LABELS = {"h": "Promos de hoy", "m": "Tus promos de hoy"}
_CATEGORY_VALUES = {"s": "supermarket", "f": "fuel", "v": "mobility", "t": "travel"}


def _filter_menu(scope: str, category_code: str) -> tuple[str, dict]:
    if scope not in _SCOPE_LABELS or category_code not in _CATEGORY_VALUES:
        return "❓ No pude reconocer ese filtro.", {}
    buttons = [
        [{"text": f"{label}", "callback_data": f"k:{scope}:{category_code}:{code}"}]
        for code, (label, _) in _FILTER_DIMENSIONS.items()
    ]
    buttons.append([{"text": "← Volver a resultados", "callback_data": f"r:{scope}:{category_code}"}])
    return "⚙️ <b>Filtrar resultados</b>\n\nElegí qué querés filtrar:", {"inline_keyboard": buttons}


def _filter_options(scope: str, category_code: str, kind: str) -> tuple[str, dict]:
    dimension = _FILTER_DIMENSIONS.get(kind)
    if scope not in _SCOPE_LABELS or category_code not in _CATEGORY_VALUES or not dimension:
        return "❓ No pude reconocer ese filtro.", {}
    label, options = dimension
    buttons = [
        [{"text": option_label, "callback_data": f"a:{scope}:{category_code}:{kind}:{option_code}"}]
        for option_code, option_label in options
    ]
    buttons.append([{"text": "← Otros filtros", "callback_data": f"f:{scope}:{category_code}"}])
    detail = ""
    if kind == "p":
        detail = (
            "\n\n<i>Se filtra por lo que publica cada promoción. Algunas aceptan "
            "más de un medio; “No informado” reúne las que no lo detallan.</i>"
        )
    return f"⚙️ <b>{_esc(label)}</b>\n\nElegí una opción:{detail}", {"inline_keyboard": buttons}


def _filtered_results(chat_id: str, user_db: UserDatabase, scope: str,
                      category_code: str, kind: str, value: str,
                      page: int = 1) -> tuple[str, dict]:
    category = _CATEGORY_VALUES.get(category_code)
    filter_config = _FILTER_VALUES.get((kind, value))
    if scope not in _SCOPE_LABELS or not category or not filter_config:
        return "❓ No pude reconocer ese filtro.", {}

    filter_name, filter_value, filter_label = filter_config
    query_kwargs = {"today_only": True, "category": category, filter_name: filter_value}
    header_prefix = "📅" if scope == "h" else "💳"
    if scope == "m":
        error, methods = _linked_payment_methods(chat_id, user_db)
        if error:
            return error, {}
        query_kwargs["payment_methods"] = methods

    promos = _query_promotions(**query_kwargs)
    category_label = {"supermarket": "supermercados", "fuel": "combustible", "mobility": "movilidad", "travel": "viajes"}[category]
    header = f"{header_prefix} <b>{_SCOPE_LABELS[scope]} · {category_label}</b>\n<i>Filtro: {_esc(filter_label)}</i>"
    text, _ = _render_promos(promos, header, page)
    _, total_pages = _paginate(promos, page)
    callback_prefix = {("h", "s"): "hoysuper", ("h", "f"): "hoyfuel", ("h", "v"): "hoymobility", ("h", "t"): "hoytravel", ("m", "s"): "missuper", ("m", "f"): "misfuel", ("m", "v"): "mismobility"}[(scope, category_code)]
    return text, _results_markup(
        promos, callback_prefix, page, total_pages, scope, category_code, (kind, value),
    )


def _promotion_conditions(promotion_id: int) -> Optional[dict]:
    """Lee solo una promo vigente para el callback de condiciones."""
    conn = _promos_conn()
    today_iso = date.today().isoformat()
    row = conn.execute(
        """
        SELECT p.id, p.title, p.discount, p.bank, p.wallet, p.card_type,
               p.payment_method, p.store_types, p.valid_days, p.valid_from,
               p.valid_until, p.tope, p.min_purchase, p.terms_raw, p.exclusions,
               p.requirements, p.acumulable, p.url, p.coverage, s.name AS supermarket_name,
               COALESCE(NULLIF((SELECT t.raw_text FROM terms_conditions t WHERE t.promotion_id = p.id LIMIT 1), ''), p.terms_raw) AS raw_text,
               COALESCE(NULLIF(NULLIF((SELECT t.exclusions FROM terms_conditions t WHERE t.promotion_id = p.id LIMIT 1), '[]'), ''), p.exclusions) AS terms_exclusions,
               COALESCE(NULLIF(NULLIF((SELECT t.requirements FROM terms_conditions t WHERE t.promotion_id = p.id LIMIT 1), '[]'), ''), p.requirements) AS terms_requirements
        FROM promotions p JOIN supermarkets s ON p.supermarket_id = s.id
        WHERE p.id = ? AND p.is_active = 1
          AND (p.valid_until IS NULL OR p.valid_until = '' OR p.valid_until >= ?)
          AND (p.valid_from IS NULL OR p.valid_from = '' OR p.valid_from <= ?)
        """,
        (promotion_id, today_iso, today_iso),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def _format_conditions_html(promo: dict) -> str:
    lines = [
        f"📋 <b>Condiciones · {_esc(promo.get('supermarket_name'))}</b>",
        f"<b>{_esc(promo.get('title'))}</b>",
    ]
    if promo.get("store_types"):
        lines.append(f"🏪 <b>Modalidad:</b> {_esc(promo['store_types'])}")
    if promo.get("coverage"):
        lines.append(f"📍 <b>Cobertura:</b> {_esc(promo['coverage'])}")
    if promo.get("payment_method"):
        lines.append(f"💳 <b>Medio:</b> {_esc(promo['payment_method'])}")
    if promo.get("tope"):
        lines.append(f"⚠️ <b>Tope:</b> {_esc(promo['tope'])}")
    requirements = _condition_preview(promo.get("terms_requirements"), limit=650)
    if requirements:
        lines.append(f"✅ <b>Condiciones:</b> {_esc(requirements)}")
    exclusions = _condition_preview(promo.get("terms_exclusions"), limit=1_650)
    if exclusions:
        lines.append(f"⛔ <b>Exclusiones:</b> {_esc(exclusions)}")
    raw_text = (promo.get("raw_text") or "").strip()
    if raw_text:
        # Priorizamos las exclusiones estructuradas y dejamos un extracto del
        # legal. Así el edit siempre queda dentro del máximo de Telegram.
        lines.append(f"\n<i>Extracto de T&C:</i> {_esc(_condition_preview(raw_text, limit=900))}")
    return "\n".join(lines)


# ── Dispatcher ────────────────────────────────────────────────────────────────
def _ars(value: float) -> str:
    return "$" + f"{round(value):,}".replace(",", ".")


def cmd_alerta(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    """/alerta <producto> [a $precio] — avisa cuando baje (o llegue al precio)."""
    from prices.alerts import create_alert, parse_alert_args

    user = user_db.get_user_by_telegram_chat_id(chat_id)
    if not user:
        return "🔒 Linkea tu cuenta primero. Usá /start.", {}
    query, target = parse_alert_args(args)
    if len(query) < 2:
        return (
            "🔔 <b>Alertas de precio</b>\n\n"
            "<code>/alerta leche la serenisima 1l</code> — te aviso ante una baja de $1000 y 10 %\n"
            "<code>/alerta heladera samsung rt29k577j a $1000000</code> — te aviso al llegar a ese precio\n\n"
            "<code>/alertas</code> — ver las tuyas · <code>/quitar &lt;n&gt;</code> — borrar una",
            {},
        )
    methods = user_db.get_user_payment_methods(user["id"])
    alert = create_alert(
        user_db,
        user["id"],
        query,
        target=target,
        promotions=user_db.get_promotions_for_user(user["id"], today_only=True),
        methods=methods,
    )
    if alert is None:
        return f"🔎 No encontré <b>{_esc(query)}</b> en las tiendas. Probá con marca y tamaño.", {}
    if alert.get("error") == "limit":
        return f"⚠️ Llegaste al máximo de {user_db.MAX_PRICE_ALERTS_PER_USER} alertas. Borrá alguna con /quitar.", {}
    when = (f"cuando llegue a <b>{_ars(target)}</b> o menos" if target else "ante una baja de $1000 y 10 %")
    return (
        f"🔔 Alerta #{alert['id']} creada: <b>{_esc(alert['name'])}</b>\n"
        f"Hoy el más barato es {_ars(alert['price'])} en {_esc(alert['store_name'])}. Te aviso {when}.",
        {},
    )


def cmd_alertas(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    user = user_db.get_user_by_telegram_chat_id(chat_id)
    if not user:
        return "🔒 Linkea tu cuenta primero. Usá /start.", {}
    alerts = user_db.list_price_alerts(user["id"])
    if not alerts:
        return "No tenés alertas. Creá una con <code>/alerta leche la serenisima 1l</code>", {}
    lines = ["🔔 <b>Tus alertas de precio</b>"]
    for alert in alerts:
        goal = f"≤ {_ars(alert['target_price'])}" if alert["target_price"] else "baja de $1000 y 10 %"
        lines.append(f"#{alert['id']} · {_esc(alert['product_name'])} — {goal} (último: {_ars(alert['baseline_price'])})")
    lines.append("\nBorrar: <code>/quitar &lt;n&gt;</code>")
    return "\n".join(lines), {}


def cmd_quitar(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    user = user_db.get_user_by_telegram_chat_id(chat_id)
    if not user:
        return "🔒 Linkea tu cuenta primero. Usá /start.", {}
    raw = (args or "").strip().lstrip("#")
    if not raw.isdigit():
        return "Uso: <code>/quitar 3</code> (el número está en /alertas)", {}
    if user_db.delete_price_alert(user["id"], int(raw)):
        return f"🗑️ Alerta #{raw} borrada.", {}
    return f"No encontré la alerta #{_esc(raw)}.", {}


def _supermarket_catalog() -> list[str]:
    conn = _promos_conn()
    category_clause = (
        "AND LOWER(COALESCE(category, 'supermarket')) = 'supermarket'"
        if _HAS_SUPERMARKET_CATEGORY else ""
    )
    try:
        rows = conn.execute(
            f"SELECT name FROM supermarkets WHERE enabled = 1 {category_clause} ORDER BY name"
        ).fetchall()
    finally:
        conn.close()
    return [row["name"] for row in rows]


def _find_supermarket_name(value: str) -> tuple[Optional[str], list[str]]:
    wanted = _strip_accents((value or "").strip()).casefold()
    if len(wanted) < 2:
        return None, []
    matches = [
        name for name in _supermarket_catalog()
        if wanted in _strip_accents(name).casefold()
    ]
    exact = next(
        (name for name in matches if _strip_accents(name).casefold() == wanted), None,
    )
    return exact or (matches[0] if len(matches) == 1 else None), matches


def cmd_lista(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    user = user_db.get_user_by_telegram_chat_id(chat_id)
    if not user:
        return "🔒 Linkea tu cuenta primero. Usá /start.", {}
    stores = user_db.get_user_favorite_stores(user["id"])
    products = user_db.list_price_alerts(user["id"])
    lines = ["🧺 <b>Tu lista habitual</b>"]
    lines.append("\n<b>Supermercados</b>")
    lines.extend(f"• {_esc(name)}" for name in stores)
    if not stores:
        lines.append("Todavía ninguno. Agregá uno con <code>/seguir coto</code>.")
    lines.append("\n<b>Productos</b>")
    for alert in products:
        goal = f"≤ {_ars(alert['target_price'])}" if alert["target_price"] else "si baja"
        lines.append(f"#{alert['id']} · {_esc(alert['product_name'])} — {goal}")
    if not products:
        lines.append("Todavía ninguno. Agregá uno con <code>/alerta leche 1l</code>.")
    lines.append("\nEditar: <code>/seguir &lt;super&gt;</code> · <code>/dejar &lt;super&gt;</code> · <code>/quitar &lt;id&gt;</code>")
    return "\n".join(lines), {}


def cmd_seguir(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    user = user_db.get_user_by_telegram_chat_id(chat_id)
    if not user:
        return "🔒 Linkea tu cuenta primero. Usá /start.", {}
    name, matches = _find_supermarket_name(args)
    if not name:
        if matches:
            return "Encontré varios. Sé más específico: " + ", ".join(_esc(item) for item in matches[:6]), {}
        return "Uso: <code>/seguir coto</code>. No encontré ese supermercado.", {}
    stores = user_db.get_user_favorite_stores(user["id"])
    if name not in stores:
        if len(stores) >= user_db.MAX_FAVORITE_STORES_PER_USER:
            return f"⚠️ Podés seguir hasta {user_db.MAX_FAVORITE_STORES_PER_USER} supermercados.", {}
        stores.append(name)
        user_db.set_user_favorite_stores(user["id"], stores)
    return f"✅ <b>{_esc(name)}</b> quedó en tu lista. El digest diario mostrará sólo tus supermercados habituales.", {}


def cmd_dejar(chat_id: str, args: str, user_db: UserDatabase) -> tuple[str, dict]:
    user = user_db.get_user_by_telegram_chat_id(chat_id)
    if not user:
        return "🔒 Linkea tu cuenta primero. Usá /start.", {}
    name, _ = _find_supermarket_name(args)
    stores = user_db.get_user_favorite_stores(user["id"])
    chosen = next(
        (store for store in stores if name and _strip_accents(store).casefold() == _strip_accents(name).casefold()),
        None,
    )
    if not chosen:
        return "Ese supermercado no está en tu lista. Mirala con /lista.", {}
    user_db.set_user_favorite_stores(user["id"], [store for store in stores if store != chosen])
    return f"🗑️ <b>{_esc(chosen)}</b> salió de tu lista.", {}


COMMANDS = {
    "alerta": cmd_alerta,
    "alertas": cmd_alertas,
    "quitar": cmd_quitar,
    "lista": cmd_lista,
    "seguir": cmd_seguir,
    "dejar": cmd_dejar,
    "start": cmd_start,
    "ayuda": cmd_ayuda,
    "help": cmd_ayuda,
    "hoy": cmd_hoy,
    "mis": cmd_mis,
    "buscar": cmd_buscar,
    "banco": cmd_banco,
    "super": cmd_super,
    "combustible": cmd_combustible,
    "mos-dias-nafta": cmd_mis_dias_nafta,
    "mis-dias-nafta": cmd_mis_dias_nafta,
    "mis-dias-super": cmd_mis_dias_super,
    "mis-dias-supermercados": cmd_mis_dias_super,
    "movilidad": cmd_movilidad,
    "transporte": cmd_movilidad,
    "stats": cmd_stats,
    "medios": cmd_medios,
    "notify": cmd_notify,
    "hora": cmd_hora,
}

# Callbacks internos: no se exponen como comandos de texto, solo para paginar
# la categoría elegida desde /hoy.
CALLBACK_COMMANDS = {
    **COMMANDS,
    "quick": cmd_quick,
    "hoysuper": cmd_hoy_supermarkets,
    "hoygrandes": cmd_hoy_grandes,
    "hoychicos": cmd_hoy_chicos,
    "hoyfuel": cmd_hoy_fuel,
    "hoymobility": cmd_hoy_mobility,
    "hoytravel": cmd_hoy_travel,
    "missuper": cmd_mis_supermarkets,
    "misfuel": cmd_mis_fuel,
    "mismobility": cmd_mis_mobility,
}

_CATEGORY_CALLBACKS = {
    "hoycat:supermarket": cmd_hoy_supermarkets,
    "hoycat:grandes": cmd_hoy_grandes,
    "hoycat:chicos": cmd_hoy_chicos,
    "hoycat:fuel": cmd_hoy_fuel,
    "hoycat:mobility": cmd_hoy_mobility,
    "hoycat:travel": cmd_hoy_travel,
    "miscat:supermarket": cmd_mis_supermarkets,
    "miscat:fuel": cmd_mis_fuel,
    "miscat:mobility": cmd_mis_mobility,
}


def handle_message(update: dict, user_db: UserDatabase, notifier: TelegramNotifier) -> None:
    """Procesa un message entrante. Idempotente — Telegram puede reentregar."""
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat_id = str(msg["chat"]["id"])
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        from promo_questions import answer_promo_question

        # Se pasan todas las promos vigentes: la pregunta decide el día
        # ("hoy", "el sábado", "esta semana"). Si el chat está vinculado, la
        # comparación usa sus medios de pago.
        user = user_db.get_user_by_telegram_chat_id(chat_id)
        methods = user_db.get_user_payment_methods(user["id"]) if user else []
        reply_text = answer_promo_question(
            text,
            _query_promotions(limit=1000, starts_within_days=14),
            methods,
        )
        if reply_text:
            notifier.send_message_to(chat_id, reply_text, parse_mode="HTML")
        return

    # Telegram permite /comando@botname — descartamos el sufijo
    head, _, args = text.partition(" ")
    cmd = head[1:].split("@", 1)[0].lower()

    handler = COMMANDS.get(cmd)
    if not handler:
        quick_reply = _quick_command_reply(chat_id, cmd, user_db)
        if quick_reply:
            reply_text, reply_markup = quick_reply
            notifier.send_message_to(
                chat_id, reply_text,
                reply_markup=reply_markup or None,
                parse_mode="HTML",
            )
            return
        notifier.send_message_to(
            chat_id,
            f"❓ Comando desconocido: <code>{_esc(cmd)}</code>\n\nUsá /ayuda",
            parse_mode="HTML",
        )
        return

    reply_text, reply_markup = handler(chat_id, args, user_db)
    notifier.send_message_to(
        chat_id, reply_text,
        reply_markup=reply_markup or None,
        parse_mode="HTML",
    )


def handle_callback_query(update: dict, user_db: UserDatabase, notifier: TelegramNotifier) -> None:
    """Procesa botones inline (paginación)."""
    cq = update.get("callback_query")
    if not cq:
        return
    chat_id = str(cq["message"]["chat"]["id"])
    message_id = cq["message"]["message_id"]
    data = cq.get("data") or ""
    callback_id = cq["id"]

    if data == "noop":
        notifier.answer_callback_query(callback_id)
        return

    category_handler = _CATEGORY_CALLBACKS.get(data)
    if category_handler:
        reply_text, reply_markup = category_handler(chat_id, "", user_db, page=1)
        notifier.edit_message_text(
            chat_id, message_id, reply_text,
            reply_markup=reply_markup or None,
            parse_mode="HTML",
        )
        notifier.answer_callback_query(callback_id)
        return

    filter_parts = data.split(":")
    if len(filter_parts) == 3 and filter_parts[0] == "f":
        reply_text, reply_markup = _filter_menu(filter_parts[1], filter_parts[2])
        notifier.edit_message_text(chat_id, message_id, reply_text, reply_markup=reply_markup or None, parse_mode="HTML")
        notifier.answer_callback_query(callback_id)
        return

    if len(filter_parts) == 4 and filter_parts[0] == "k":
        reply_text, reply_markup = _filter_options(filter_parts[1], filter_parts[2], filter_parts[3])
        notifier.edit_message_text(chat_id, message_id, reply_text, reply_markup=reply_markup or None, parse_mode="HTML")
        notifier.answer_callback_query(callback_id)
        return

    if len(filter_parts) == 3 and filter_parts[0] == "r":
        callback_handler = {
            ("h", "s"): cmd_hoy_supermarkets, ("h", "f"): cmd_hoy_fuel, ("h", "v"): cmd_hoy_mobility,
            ("h", "t"): cmd_hoy_travel,
            ("m", "s"): cmd_mis_supermarkets, ("m", "f"): cmd_mis_fuel, ("m", "v"): cmd_mis_mobility,
        }.get((filter_parts[1], filter_parts[2]))
        if callback_handler:
            reply_text, reply_markup = callback_handler(chat_id, "", user_db, page=1)
            notifier.edit_message_text(chat_id, message_id, reply_text, reply_markup=reply_markup or None, parse_mode="HTML")
        notifier.answer_callback_query(callback_id)
        return

    if len(filter_parts) == 5 and filter_parts[0] == "a":
        reply_text, reply_markup = _filtered_results(
            chat_id, user_db, filter_parts[1], filter_parts[2], filter_parts[3], filter_parts[4], page=1,
        )
        notifier.edit_message_text(chat_id, message_id, reply_text, reply_markup=reply_markup or None, parse_mode="HTML")
        notifier.answer_callback_query(callback_id)
        return

    if len(filter_parts) == 6 and filter_parts[0] == "pf":
        try:
            filtered_page = int(filter_parts[5])
        except ValueError:
            notifier.answer_callback_query(callback_id)
            return
        if filtered_page < 1 or filtered_page > 100:
            notifier.answer_callback_query(callback_id)
            return
        reply_text, reply_markup = _filtered_results(
            chat_id, user_db, filter_parts[1], filter_parts[2], filter_parts[3], filter_parts[4], page=filtered_page,
        )
        notifier.edit_message_text(chat_id, message_id, reply_text, reply_markup=reply_markup or None, parse_mode="HTML")
        notifier.answer_callback_query(callback_id)
        return

    if len(filter_parts) == 2 and filter_parts[0] == "terms":
        try:
            promotion_id = int(filter_parts[1])
        except ValueError:
            notifier.answer_callback_query(callback_id)
            return
        if promotion_id < 1 or promotion_id > 2_147_483_647:
            notifier.answer_callback_query(callback_id)
            return
        promo = _promotion_conditions(promotion_id)
        if promo:
            notifier.edit_message_text(chat_id, message_id, _format_conditions_html(promo), parse_mode="HTML")
        else:
            notifier.edit_message_text(chat_id, message_id, "ℹ️ Esta promoción ya no está vigente.", parse_mode="HTML")
        notifier.answer_callback_query(callback_id)
        return

    # Formato: "<cmd>:<page>[:<extra>]"
    parts = data.split(":", 2)
    if len(parts) < 2:
        notifier.answer_callback_query(callback_id)
        return

    cmd, page_str, *rest = parts
    try:
        page = int(page_str)
    except ValueError:
        notifier.answer_callback_query(callback_id)
        return
    extra = rest[0] if rest else ""

    handler = CALLBACK_COMMANDS.get(cmd)
    if not handler:
        notifier.answer_callback_query(callback_id)
        return

    # Solo los handlers paginables aceptan page kwarg
    try:
        reply_text, reply_markup = handler(chat_id, extra, user_db, page=page)
    except TypeError:
        reply_text, reply_markup = handler(chat_id, extra, user_db)

    notifier.edit_message_text(
        chat_id, message_id, reply_text,
        reply_markup=reply_markup or None,
        parse_mode="HTML",
    )
    notifier.answer_callback_query(callback_id)
