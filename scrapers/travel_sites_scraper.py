"""Promociones de viajes publicadas en agregadores públicos (vuelos, hoteles, paquetes).

Fuentes: sitios de ofertas aéreas que listan las promos como texto HTML. No hay
banco ni billetera asociada: cada promo queda bajo la fuente con categoría
'travel'. Sólo se leen las páginas públicas de listado, sin cuentas ni login.

Advertencia: el parseo es heurístico (busca tarjetas con precio y un enlace
"Ver oferta"). No fue verificado contra el HTML en vivo de estos sitios; hay
que correr el scraper una vez y revisar las promos que devuelve.
"""
from __future__ import annotations

import re
from typing import Dict, List
from urllib.parse import urljoin

from travel_promos import TRAVEL_CATEGORY, is_travel_text

from .base_scraper import BaseScraper

_PRICE_RE = re.compile(r"(?:desde|hasta)?\s*(?:U\$D|US\$|USD|\$)\s*[\d.,]+", re.I)
_PCT_RE = re.compile(r"(\d{1,2})\s*%")
_OFF_RE = re.compile(r"hasta\s+(?:U\$D|US\$|USD)\s*[\d.,]+\s*OFF|OFF", re.I)


class TravelSitesScraper(BaseScraper):
    """Lee una página de listado de ofertas de viajes y devuelve promos de categoría 'travel'."""

    def __init__(self, name: str, url: str):
        super().__init__(name=name, url=url)

    async def scrape(self, page=None) -> List[Dict]:
        try:
            import requests
            from bs4 import BeautifulSoup
        except ImportError as exc:
            print(f"   ⚠️ {self.name}: falta una dependencia ({exc})")
            return []
        try:
            response = requests.get(
                self.url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; promotions-scraper/1.0)",
                    "Accept-Language": "es-AR,es;q=0.9",
                },
                timeout=30,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            print(f"   ⚠️ {self.name}: no se pudo descargar la página pública: {exc}")
            return []
        return self.parse_html(response.text, BeautifulSoup)

    def parse_html(self, html: str, soup_class=None) -> List[Dict]:
        if soup_class is None:
            from bs4 import BeautifulSoup as soup_class  # noqa: N806
        soup = soup_class(html, "html.parser")
        promotions: List[Dict] = []
        seen: set[str] = set()
        for link in soup.find_all("a", href=True):
            container = link.find_parent(["article", "li", "div"]) or link.parent
            if container is None:
                continue
            text = " ".join(container.get_text(" ", strip=True).split())
            if not _PRICE_RE.search(text) or not is_travel_text(text):
                continue
            url = urljoin(self.url, link["href"])
            if url in seen:
                continue
            seen.add(url)
            heading = container.find(["h1", "h2", "h3", "h4"])
            title = (heading.get_text(" ", strip=True) if heading else text[:120]).strip()
            discount = self._discount(text)
            promotions.append({
                "title": f"{title}" if not discount else f"{title} ({discount})",
                "merchant_brands": [],
                "merchant_category": TRAVEL_CATEGORY,
                "source_id": f"{self.name}:{url}",
                "discount": discount,
                "bank": None,
                "wallet": None,
                "card_type": None,
                "payment_method": None,
                "store_types": "Online",
                "valid_days": "Todos los días",
                "valid_from": None,
                "valid_until": None,
                "url": url,
                "image_url": None,
                "terms_raw": text[:3000],
                "tope": None,
            })
        return promotions

    @staticmethod
    def _discount(text: str) -> str:
        pct = _PCT_RE.search(text)
        if pct:
            return f"{pct.group(1)}%"
        off = _OFF_RE.search(text)
        return " ".join(off.group(0).split()) if off else ""
