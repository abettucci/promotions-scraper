import unittest

from travel_promos import TRAVEL_CATEGORY, is_travel_promo, is_travel_text


class TravelClassifierTests(unittest.TestCase):
    def test_flights_hotels_and_airlines_are_travel(self):
        for text in ["Vuelos a Orlando 20% OFF con Visa", "Hotel en Cancún 3 cuotas",
                     "Aerolíneas Argentinas 25%", "Millas Smiles x2", "Paquetes turísticos 10%"]:
            self.assertTrue(is_travel_text(text), text)

    def test_urban_mobility_is_not_travel(self):
        for text in ["Viajá en SUBE con 10% de descuento", "Uber viajes 15%", "Colectivos con descuento"]:
            self.assertFalse(is_travel_text(text), text)

    def test_supermarket_and_fuel_are_not_travel(self):
        self.assertFalse(is_travel_text("Carrefour 20% de descuento"))
        self.assertFalse(is_travel_text("YPF 15% en combustible"))

    def test_promo_dict_uses_fields_and_existing_category(self):
        self.assertTrue(is_travel_promo({"title": "Hotel", "merchant_brands": ["Despegar"]}))
        self.assertTrue(is_travel_promo({"title": "x", "merchant_category": TRAVEL_CATEGORY}))
        self.assertFalse(is_travel_promo({"title": "Carrefour 20%", "merchant_brands": ["Carrefour"]}))


class TravelSitesParserTests(unittest.TestCase):
    HTML = """
    <html><body>
      <article>
        <h3>Vuelos a Orlando desde U$D 720</h3>
        <p>Hasta U$D 200 OFF con cupón</p>
        <a href="/oferta/orlando">Ver oferta</a>
      </article>
      <article>
        <h3>Carrefour 20% de descuento</h3>
        <p>Desde $1000</p>
        <a href="/oferta/carrefour">Ver oferta</a>
      </article>
      <article>
        <h3>Hotel en Bariloche desde USD 150</h3>
        <a href="/oferta/bariloche">Ver oferta</a>
      </article>
    </body></html>
    """

    def test_parses_only_travel_cards_with_price(self):
        from scrapers.travel_sites_scraper import TravelSitesScraper

        scraper = TravelSitesScraper(name="Test", url="https://example.com/")
        promos = scraper.parse_html(self.HTML)
        titles = [p["title"] for p in promos]
        self.assertEqual(len(promos), 2)
        self.assertTrue(all(p["merchant_category"] == TRAVEL_CATEGORY for p in promos))
        self.assertTrue(any("Orlando" in t for t in titles))
        self.assertTrue(any("Bariloche" in t for t in titles))
        self.assertFalse(any("Carrefour" in t for t in titles))
        self.assertTrue(all(p["url"].startswith("https://example.com/oferta/") for p in promos))


if __name__ == "__main__":
    unittest.main()
