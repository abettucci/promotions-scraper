"""Clasifica promociones de viajes (vuelos, hoteles, paquetes) para la categoría 'travel'.

Se usa para separar las promos de viaje que publican bancos y billeteras del
resto de sus beneficios. Los términos "fuertes" (vuelos, hoteles, aerolíneas)
alcanzan por sí solos. Los "débiles" (viajes, millas) sólo cuentan si la promo
no menciona movilidad urbana (SUBE, colectivo, Uber): así "Viajá en SUBE" no
se toma como viaje.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable

TRAVEL_CATEGORY = "travel"

_STRONG_TERMS = (
    r"vuelos?", r"aereos?", r"aereas?", r"aerolineas?", r"aerolineas argentinas",
    r"hotel(?:es)?", r"hospedaje", r"alojamiento", r"paquetes? de viaje", r"paquetes? turisticos?",
    r"despegar", r"turismocity", r"smiles", r"latam", r"jetsmart", r"copa airlines",
    r"avianca", r"arajet", r"cruceros?", r"alquiler de autos?", r"rent a car",
)
_WEAK_TERMS = (r"viajes?", r"viaja", r"millas")
_MOBILITY_TERMS = (
    r"sube", r"subte", r"colectivos?", r"trenes?", r"uber", r"cabify", r"taxis?",
    r"estacionamientos?", r"peajes?", r"monopatines?", r"bicis?", r"transporte publico",
)

_STRONG_RE = re.compile(r"\b(?:" + "|".join(_STRONG_TERMS) + r")\b")
_WEAK_RE = re.compile(r"\b(?:" + "|".join(_WEAK_TERMS) + r")\b")
_MOBILITY_RE = re.compile(r"\b(?:" + "|".join(_MOBILITY_TERMS) + r")\b")

_TEXT_FIELDS = ("title", "discount", "terms_raw", "merchant_brands", "merchant_brand", "store_types", "category")


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.casefold().split())


def _text_of(promo: dict, fields: Iterable[str]) -> str:
    parts = []
    for field in fields:
        value = promo.get(field)
        if isinstance(value, (list, tuple)):
            parts.extend(str(v) for v in value)
        elif value:
            parts.append(str(value))
    return _fold(" ".join(parts))


def is_travel_text(text: str) -> bool:
    folded = _fold(text)
    if _STRONG_RE.search(folded):
        return True
    return bool(_WEAK_RE.search(folded)) and not _MOBILITY_RE.search(folded)


def is_travel_promo(promo: dict) -> bool:
    """True si la promo es de viajes (vuelos, hoteles, paquetes)."""
    if (promo.get("merchant_category") or "") == TRAVEL_CATEGORY:
        return True
    return is_travel_text(_text_of(promo, _TEXT_FIELDS))
