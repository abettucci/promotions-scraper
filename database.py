"""
Gestión de base de datos SQLite
"""
import sqlite3
import re
import unicodedata
from datetime import datetime
from typing import List, Dict, Optional, Iterable
import json
import config
from payment_preferences import promotion_matches_payment_methods


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn")


_MONTH_ES = {
    'enero': '01', 'febrero': '02', 'marzo': '03', 'abril': '04',
    'mayo': '05', 'junio': '06', 'julio': '07', 'agosto': '08',
    'septiembre': '09', 'octubre': '10', 'noviembre': '11', 'diciembre': '12',
}

def _as_text(value) -> str:
    """Serializa listas/dicts para SQLite.

    Varios scrapers devuelven exclusions/requirements como listas; sqlite3 no
    acepta listas como parámetro y el INSERT fallaba en silencio, dejando la
    fuente con 0 promociones guardadas.
    """
    if isinstance(value, (list, tuple, dict)):
        if not value:
            return ''
        return json.dumps(list(value) if isinstance(value, tuple) else value, ensure_ascii=False)
    return value or ''


def _discount_signature(value: object) -> Optional[tuple[str, str]]:
    """Identifica el porcentaje/cuotas sin confundir, por ejemplo, 3 cuotas con 3%."""
    text = _strip_accents(str(value or '')).lower()
    percent = re.search(r'(?:hasta\s+)?(\d{1,3}(?:[.,]\d+)?)\s*%', text)
    if percent:
        number = percent.group(1).replace(',', '.')
        return ('percent', number.rstrip('0').rstrip('.') if '.' in number else number)
    installments = re.search(r'(\d{1,2})\s*cuotas?', text)
    if installments:
        return ('installments', installments.group(1))
    return None


def _money_signature(value: object) -> Optional[str]:
    match = re.search(r'\$\s*([\d.,]+)', str(value or ''))
    if not match:
        return None
    digits = re.sub(r'\D', '', match.group(1))
    return digits or None


def normalize_date_iso(value) -> Optional[str]:
    """Normaliza una fecha a formato ISO (YYYY-MM-DD) para que las comparaciones de strings funcionen.

    Acepta:
    - 'YYYY-MM-DD' o 'YYYY/MM/DD' → ya está OK
    - 'DD/MM/YYYY', 'DD-MM-YYYY', 'DD/MM/YY', 'D/M/YYYY' → convierte
    - 'DD de ENERO de YYYY' o 'DD de enero de YYYY' (español) → convierte
    - Otros formatos → devuelve '' (sin filtro de fecha)
    """
    if not value:
        return ''
    s = str(value).strip()
    if not s:
        return ''
    # ISO ya correcto
    m = re.match(r'^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$', s)
    if m:
        y, mo, d = m.groups()
        return f"{y}-{int(mo):02d}-{int(d):02d}"
    # DD/MM/YYYY, DD-MM-YYYY, D/M/YY, etc.
    m = re.match(r'^(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})$', s)
    if m:
        d, mo, y = m.groups()
        if len(y) == 2:
            y = f"20{y}"
        return f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"
    # "DD de ENERO de YYYY" (español, mayúsculas o minúsculas)
    m = re.match(r'^(\d{1,2})\s+de\s+(\w+)\s+de\s+(\d{4})$', s, re.I)
    if m:
        d, month_name, y = m.groups()
        mo = _MONTH_ES.get(month_name.lower())
        if mo:
            return f"{int(y):04d}-{mo}-{int(d):02d}"
    # No reconocemos el formato — devolver vacío para que no se filtre
    return ''

class Database:
    def __init__(self, db_path: str = None):
        self.db_path = db_path or config.DATABASE_PATH
        self.init_database()
    
    def get_connection(self):
        """Obtiene una conexión a la base de datos"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row  # Para acceder por nombre de columna
        return conn
    
    def init_database(self):
        """Inicializa las tablas de la base de datos"""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        # Tabla de supermercados / merchants
        # category: 'supermarket' | 'fuel' | 'mobility' | 'benefits'
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS supermarkets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                url TEXT NOT NULL,
                category TEXT DEFAULT 'supermarket',
                last_scraped TIMESTAMP,
                scrape_count INTEGER DEFAULT 0,
                enabled BOOLEAN DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Migración: agregar columna category si no existe
        try:
            cursor.execute("ALTER TABLE supermarkets ADD COLUMN category TEXT DEFAULT 'supermarket'")
            conn.commit()
        except Exception:
            pass
        
        # Tabla de promociones
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS promotions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supermarket_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                discount TEXT,
                bank TEXT,
                wallet TEXT,
                card_type TEXT,
                payment_method TEXT,
                store_types TEXT,
                valid_days TEXT,
                valid_from DATE,
                valid_until DATE,
                url TEXT,
                image_url TEXT,
                terms_raw TEXT,
                exclusions TEXT,
                requirements TEXT,
                tope TEXT,
                acumulable BOOLEAN,
                is_active BOOLEAN DEFAULT 1,
                scraped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (supermarket_id) REFERENCES supermarkets(id),
                UNIQUE(supermarket_id, title, bank)
            )
        """)
        
        # Tabla de términos y condiciones
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS terms_conditions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                promotion_id INTEGER NOT NULL UNIQUE,
                raw_text TEXT,
                exclusions TEXT,  -- JSON array
                requirements TEXT,  -- JSON array
                max_discount TEXT,
                min_purchase TEXT,
                valid_days TEXT,  -- JSON array
                payment_methods TEXT,  -- JSON array
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (promotion_id) REFERENCES promotions(id)
            )
        """)

        # Clean up duplicate terms_conditions rows from previous runs
        cursor.execute("""
            DELETE FROM terms_conditions
            WHERE id NOT IN (
                SELECT MIN(id) FROM terms_conditions GROUP BY promotion_id
            )
        """)
        conn.commit()
        
        # Tabla de historial de scraping
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS scrape_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supermarket_id INTEGER NOT NULL,
                status TEXT NOT NULL,  -- success, error
                promotions_found INTEGER DEFAULT 0,
                error_message TEXT,
                scraped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (supermarket_id) REFERENCES supermarkets(id)
            )
        """)
        
        # Add min_purchase column if it doesn't exist (safe migration)
        try:
            cursor.execute("ALTER TABLE promotions ADD COLUMN min_purchase TEXT")
            conn.commit()
        except Exception:
            pass  # Column already exists

        # Fuente que publicó la promo (clave de config.SUPERMARKETS). Permite
        # que un aggregator (MODO, Cuenta DNI...) y el scraper propio del
        # comercio escriban sobre el mismo comercio sin borrarse entre sí.
        try:
            cursor.execute("ALTER TABLE promotions ADD COLUMN source TEXT")
            conn.commit()
        except Exception:
            pass  # Column already exists

        # Datos de movilidad publicados por la fuente: separan apps de viaje
        # de transporte público y evitan presentar una promo regional como si
        # aplicara en todo el país.
        for column in ("mobility_kind TEXT", "coverage TEXT"):
            try:
                cursor.execute(f"ALTER TABLE promotions ADD COLUMN {column}")
                conn.commit()
            except Exception:
                pass

        # "Combustible (genérico)" lo creaba el ruteo de aggregators cuando la
        # IA no identificaba la marca; sus filas eran basura y ya nadie las
        # refresca, así que se apagan en vez de esperar al TTL.
        cursor.execute("""
            UPDATE promotions SET is_active = 0
            WHERE is_active = 1 AND supermarket_id IN (
                SELECT id FROM supermarkets WHERE name = 'Combustible (genérico)'
            )
        """)
        conn.commit()

        # Ensure one terms_conditions row per promotion (for existing DBs)
        try:
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_tc_promotion_id "
                "ON terms_conditions(promotion_id)"
            )
            conn.commit()
        except Exception:
            pass

        # Migración: normalizar valid_from/valid_until existentes a ISO (YYYY-MM-DD)
        try:
            rows = cursor.execute(
                "SELECT id, valid_from, valid_until FROM promotions "
                "WHERE valid_from IS NOT NULL OR valid_until IS NOT NULL"
            ).fetchall()
            updated = 0
            for r in rows:
                new_from = normalize_date_iso(r['valid_from'])
                new_until = normalize_date_iso(r['valid_until'])
                if new_from != (r['valid_from'] or '') or new_until != (r['valid_until'] or ''):
                    cursor.execute(
                        "UPDATE promotions SET valid_from = ?, valid_until = ? WHERE id = ?",
                        (new_from, new_until, r['id']),
                    )
                    updated += 1
            if updated:
                conn.commit()
                print(f"📅 Migración fechas: {updated} promos normalizadas a ISO")
        except Exception as e:
            print(f"⚠️ Migración fechas falló: {e}")

        # Normalizar valid_until/valid_from a ISO para que las comparaciones de strings funcionen.
        # Los scrapers históricos guardaban "28/02/2026" o "28 de febrero de 2026".
        try:
            rows_to_normalize = conn.execute(
                "SELECT id, valid_from, valid_until FROM promotions "
                "WHERE (valid_from IS NOT NULL AND valid_from NOT GLOB '[0-9][0-9][0-9][0-9]-*') "
                "   OR (valid_until IS NOT NULL AND valid_until NOT GLOB '[0-9][0-9][0-9][0-9]-*')"
            ).fetchall()
            normalized = 0
            for row in rows_to_normalize:
                new_from = normalize_date_iso(row["valid_from"]) if row["valid_from"] else ""
                new_until = normalize_date_iso(row["valid_until"]) if row["valid_until"] else ""
                conn.execute(
                    "UPDATE promotions SET valid_from = ?, valid_until = ? WHERE id = ?",
                    (new_from or row["valid_from"], new_until or row["valid_until"], row["id"]),
                )
                normalized += 1
            if normalized:
                conn.commit()
                print(f"📅 {normalized} fechas normalizadas a ISO")
        except Exception as e:
            print(f"⚠️ Normalización de fechas falló: {e}")

        # Desactivar promos vencidas (valid_until < hoy) sin esperar al próximo scrape
        try:
            today_iso = datetime.now().date().isoformat()
            res = cursor.execute(
                "UPDATE promotions SET is_active = 0 "
                "WHERE is_active = 1 AND valid_until IS NOT NULL "
                "AND valid_until != '' AND valid_until < ?",
                (today_iso,),
            )
            if res.rowcount:
                conn.commit()
                print(f"🗓️  {res.rowcount} promos vencidas desactivadas")
        except Exception as e:
            print(f"⚠️ Desactivación de vencidas falló: {e}")

        # Desactivar promos obsoletas por TTL (no actualizadas en >2 días por scrapes fallidos)
        try:
            res = cursor.execute(
                "UPDATE promotions SET is_active = 0 "
                "WHERE is_active = 1 AND scraped_at < datetime('now', '-2 days')"
            )
            if res.rowcount:
                conn.commit()
                print(f"🧹 {res.rowcount} promos obsoletas (>2d sin scrape) desactivadas al iniciar")
        except Exception as e:
            print(f"⚠️ Desactivación TTL falló: {e}")

        # ── Tabla de usuarios ────────────────────────────────────────────────
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                telegram_chat_id TEXT,
                notify_daily BOOLEAN DEFAULT 1,
                notify_hour INTEGER DEFAULT 9,
                whatsapp_phone_ciphertext TEXT,
                whatsapp_opt_in BOOLEAN DEFAULT 0,
                notify_whatsapp_daily BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # ── Métodos de pago por usuario ───────────────────────────────────────
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_payment_methods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                entity_name TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                card_mode TEXT NOT NULL DEFAULT 'both',
                tiers_json TEXT NOT NULL DEFAULT '[]',
                UNIQUE(user_id, entity_name)
            )
        """)
        try:
            cursor.execute("ALTER TABLE user_payment_methods ADD COLUMN card_mode TEXT NOT NULL DEFAULT 'both'")
        except sqlite3.OperationalError:
            pass

        conn.commit()
        conn.close()

        from promotion_history import init_history, bootstrap_history
        with self.get_connection() as history_conn:
            init_history(history_conn)
            bootstrap_history(history_conn)
        history_conn.close()

        print(f"✅ Base de datos inicializada: {self.db_path}")

    # ── User CRUD ─────────────────────────────────────────────────────────────

    def create_user(self, email: str, password_hash: str) -> Optional[int]:
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "INSERT INTO users (email, password_hash) VALUES (?, ?)",
                (email.lower().strip(), password_hash),
            )
            conn.commit()
            return cursor.lastrowid
        except sqlite3.IntegrityError:
            return None
        finally:
            conn.close()

    def get_user_by_email(self, email: str) -> Optional[Dict]:
        conn = self.get_connection()
        row = conn.execute(
            "SELECT * FROM users WHERE email = ?", (email.lower().strip(),)
        ).fetchone()
        conn.close()
        return dict(row) if row else None

    def get_user_by_id(self, user_id: int) -> Optional[Dict]:
        conn = self.get_connection()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        conn.close()
        return dict(row) if row else None

    def update_user_telegram(self, user_id: int, telegram_chat_id: str,
                             notify_daily: bool, notify_hour: int):
        conn = self.get_connection()
        conn.execute(
            """UPDATE users
               SET telegram_chat_id = ?, notify_daily = ?, notify_hour = ?,
                   updated_at = CURRENT_TIMESTAMP
               WHERE id = ?""",
            (telegram_chat_id or None, int(notify_daily), int(notify_hour), user_id),
        )
        conn.commit()
        conn.close()

    def set_user_payment_methods(self, user_id: int, methods: List[Dict]):
        """Reemplaza todos los métodos de pago del usuario."""
        conn = self.get_connection()
        conn.execute("DELETE FROM user_payment_methods WHERE user_id = ?", (user_id,))
        conn.executemany(
            "INSERT OR IGNORE INTO user_payment_methods (user_id, entity_name, entity_type, card_mode) VALUES (?, ?, ?, ?)",
            [
                (user_id, m["name"], m["type"], m.get("card_mode") if m.get("card_mode") in {"credit", "debit", "both"} else "both")
                for m in methods if m.get("name") and m.get("type")
            ],
        )
        conn.commit()
        conn.close()

    def get_user_payment_methods(self, user_id: int) -> List[Dict]:
        conn = self.get_connection()
        rows = conn.execute(
            "SELECT entity_name AS name, entity_type AS type, card_mode FROM user_payment_methods WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_users_for_notification(self) -> List[Dict]:
        """Usuarios con Telegram configurado y notify_daily activo."""
        conn = self.get_connection()
        rows = conn.execute(
            "SELECT * FROM users WHERE telegram_chat_id IS NOT NULL AND notify_daily = 1"
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_promotions_for_user(self, user_id: int, today_only: bool = True,
                                category: Optional[str] = None) -> List[Dict]:
        """Promociones activas que coinciden con los métodos de pago del usuario."""
        methods = self.get_user_payment_methods(user_id)
        if not methods:
            return []

        day_map = {
            "monday": "lunes", "tuesday": "martes", "wednesday": "miércoles",
            "thursday": "jueves", "friday": "viernes", "saturday": "sábado", "sunday": "domingo"
        }
        today_es = day_map.get(datetime.now().strftime("%A").lower(), "")

        entity_conditions = " OR ".join(
            ["(LOWER(p.bank) LIKE ? OR LOWER(p.wallet) LIKE ? "
             "OR LOWER(COALESCE(p.payment_method,'')) LIKE ? OR LOWER(COALESCE(p.title,'')) LIKE ?)"] * len(methods)
        )
        entity_params: list = []
        for m in methods:
            name = f"%{m['name'].lower()}%"
            entity_params.extend([name, name, name, name])

        day_clause = ""
        day_params: list = []
        if today_only and today_es:
            today_es_norm = _strip_accents(today_es).lower()
            if today_es_norm != today_es:
                day_clause = ("AND (p.valid_days IS NULL OR p.valid_days = '' "
                              "OR LOWER(p.valid_days) LIKE ? OR LOWER(p.valid_days) LIKE ? "
                              "OR LOWER(p.valid_days) LIKE ?)")
                day_params = [f"%{today_es}%", f"%{today_es_norm}%", "%todos los d%"]
            else:
                day_clause = ("AND (p.valid_days IS NULL OR p.valid_days = '' "
                              "OR LOWER(p.valid_days) LIKE ? OR LOWER(p.valid_days) LIKE ?)")
                day_params = [f"%{today_es}%", "%todos los d%"]

        category_clause = ""
        category_params: list = []
        if category:
            category_clause = "AND LOWER(COALESCE(s.category, 'supermarket')) = ?"
            category_params.append(category.lower())

        query = f"""
            SELECT p.id, p.title, p.discount, p.bank, p.wallet, p.card_type, p.payment_method, p.terms_raw,
                   p.valid_days, p.store_types, p.tope, p.min_purchase,
                   p.acumulable, p.mobility_kind, p.coverage, s.name AS supermarket_name,
                   COALESCE(s.category, 'supermarket') AS category
            FROM promotions p
            JOIN supermarkets s ON p.supermarket_id = s.id
            WHERE p.is_active = 1 AND ({entity_conditions}) {day_clause}
              {category_clause}
              AND (p.valid_until IS NULL OR p.valid_until = '' OR p.valid_until >= ?)
              AND (p.valid_from IS NULL OR p.valid_from = '' OR p.valid_from <= ?)
            ORDER BY s.name, p.discount DESC
        """
        today_iso = datetime.now().date().isoformat()
        conn = self.get_connection()
        rows = conn.execute(query, entity_params + day_params + category_params + [today_iso, today_iso]).fetchall()
        conn.close()
        return [promo for promo in (dict(r) for r in rows) if promotion_matches_payment_methods(promo, methods)]

    def insert_supermarket(self, name: str, url: str, category: str = 'supermarket',
                           update_existing: bool = True) -> int:
        """Inserta o actualiza un supermercado / merchant. category: 'supermarket' | 'fuel' | 'benefits'.

        update_existing=False lo usan los aggregators: si el comercio ya existe
        no le pisan la URL/categoría propias (p. ej. Cuenta DNI → Carrefour).
        """
        conn = self.get_connection()
        cursor = conn.cursor()

        if not update_existing:
            row = cursor.execute("SELECT id FROM supermarkets WHERE name = ?", (name,)).fetchone()
            if row:
                conn.close()
                return row[0]

        cursor.execute("""
            INSERT INTO supermarkets (name, url, category)
            VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET url=excluded.url, category=excluded.category
            WHERE supermarkets.url IS NOT excluded.url
               OR supermarkets.category IS NOT excluded.category
        """, (name, url, category))

        supermarket_id = cursor.lastrowid or cursor.execute(
            "SELECT id FROM supermarkets WHERE name = ?", (name,)
        ).fetchone()[0]

        conn.commit()
        conn.close()

        return supermarket_id

    def get_supermarket_id(self, name: str) -> Optional[int]:
        """Obtiene un merchant existente sin crearlo ni actualizar su metadata."""
        conn = self.get_connection()
        try:
            row = conn.execute("SELECT id FROM supermarkets WHERE name = ?", (name,)).fetchone()
            return int(row[0]) if row else None
        finally:
            conn.close()
    
    def update_supermarket_scraped(self, supermarket_id: int):
        """Actualiza última fecha de scraping"""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        cursor.execute("""
            UPDATE supermarkets
            SET last_scraped = ?,
                scrape_count = scrape_count + 1
            WHERE id = ?
        """, (datetime.now(), supermarket_id))
        
        conn.commit()
        conn.close()
    
    def insert_promotion(self, supermarket_id: int, promo_data: Dict, *, history_observed_at=None, history_provenance="scrape") -> Optional[int]:
        """Inserta una promoción"""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        try:
            # Normalize field aliases across scrapers
            store_types = promo_data.get('store_types') or promo_data.get('aplica_en', '')
            min_purchase = promo_data.get('min_purchase') or promo_data.get('monto_minimo', '')

            # Truncate title so near-identical long titles hit the UNIQUE constraint
            title = (promo_data.get('title', '') or '')[:200]

            # Normalizar fechas a ISO (YYYY-MM-DD) para que el filtro de vigencia funcione
            valid_from = normalize_date_iso(promo_data.get('valid_from'))
            valid_until = normalize_date_iso(promo_data.get('valid_until'))

            cursor.execute("""
                INSERT INTO promotions
                (supermarket_id, title, discount, bank, wallet, card_type,
                 payment_method, store_types, valid_days, valid_from, valid_until,
                 url, image_url, terms_raw, exclusions, requirements, tope, acumulable, min_purchase,
                 source, mobility_kind, coverage)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(supermarket_id, title, bank) DO UPDATE SET
                    discount = excluded.discount,
                    payment_method = excluded.payment_method,
                    store_types = excluded.store_types,
                    valid_days = excluded.valid_days,
                    valid_from = excluded.valid_from,
                    valid_until = excluded.valid_until,
                    terms_raw = excluded.terms_raw,
                    exclusions = excluded.exclusions,
                    requirements = excluded.requirements,
                    tope = excluded.tope,
                    acumulable = excluded.acumulable,
                    min_purchase = excluded.min_purchase,
                    wallet = excluded.wallet,
                    card_type = excluded.card_type,
                    url = excluded.url,
                    source = COALESCE(excluded.source, promotions.source),
                    mobility_kind = excluded.mobility_kind,
                    coverage = excluded.coverage,
                    is_active = 1,
                    scraped_at = CURRENT_TIMESTAMP
            """, (
                supermarket_id,
                title,
                promo_data.get('discount', '') or '',
                # Coerce None → '' so UNIQUE(supermarket_id, title, bank) works (SQLite NULL != NULL)
                promo_data.get('bank') or '',
                promo_data.get('wallet') or '',
                promo_data.get('card_type') or '',
                promo_data.get('payment_method', ''),
                store_types,
                promo_data.get('valid_days', ''),
                valid_from,
                valid_until,
                promo_data.get('url', ''),
                promo_data.get('image_url', ''),
                promo_data.get('terms_raw', ''),
                _as_text(promo_data.get('exclusions')),
                _as_text(promo_data.get('requirements')),
                promo_data.get('tope', ''),
                promo_data.get('acumulable'),
                min_purchase,
                promo_data.get('source'),
                promo_data.get('mobility_kind'),
                promo_data.get('coverage'),
            ))
            
            # lastrowid no identifica de forma confiable la fila de un UPSERT.
            result = cursor.execute("""
                SELECT id FROM promotions WHERE supermarket_id=? AND title=? AND bank=?
            """, (supermarket_id, title, promo_data.get('bank') or '')).fetchone()
            promotion_id = result[0] if result else None
            if promotion_id:
                from promotion_history import capture_promotion
                capture_promotion(conn, promotion_id, with_terms=False,
                                  observed_at=history_observed_at, provenance=history_provenance)
            
            conn.commit()
            return promotion_id
            
        except Exception as e:
            print(f"Error insertando promoción: {e}")
            import traceback
            traceback.print_exc()
            return None
        finally:
            conn.close()
    
    def insert_terms(self, promotion_id: int, terms_data: Dict, *, history_observed_at=None, history_provenance="scrape"):
        """Inserta términos y condiciones (one row per promotion)"""
        def as_list(value):
            """Mantiene separados los requisitos/exclusiones en la API.

            Los scrapers históricos entregan strings; los nuevos separan items
            con `` | `` para no partir comas internas de una condición legal.
            """
            if isinstance(value, list):
                return value
            if isinstance(value, str):
                # Algunos scrapers ya entregan la lista serializada como JSON.
                # Sin esto la UI mostraba el array crudo ('["a", "b"]').
                if value.strip().startswith('['):
                    try:
                        parsed = json.loads(value)
                        if isinstance(parsed, list):
                            return [str(item).strip() for item in parsed if str(item).strip()]
                    except json.JSONDecodeError:
                        pass
                return [item.strip() for item in value.split("|") if item.strip()]
            return []

        conn = self.get_connection()
        cursor = conn.cursor()

        cursor.execute(
            "DELETE FROM terms_conditions WHERE promotion_id = ?",
            (promotion_id,),
        )
        cursor.execute("""
            INSERT INTO terms_conditions
            (promotion_id, raw_text, exclusions, requirements, 
             max_discount, min_purchase, valid_days, payment_methods)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            promotion_id,
            terms_data.get('raw_text', ''),
            json.dumps(as_list(terms_data.get('exclusions'))),
            json.dumps(as_list(terms_data.get('requirements'))),
            terms_data.get('max_discount', ''),
            terms_data.get('min_purchase', ''),
            json.dumps(terms_data.get('valid_days', [])),
            json.dumps(terms_data.get('payment_methods', []))
        ))

        from promotion_history import capture_promotion
        capture_promotion(conn, promotion_id, observed_at=history_observed_at, provenance=history_provenance)

        conn.commit()
        conn.close()
    
    def insert_scrape_history(self, supermarket_id: int, status: str, 
                            promotions_found: int = 0, error_message: str = None):
        """Registra historial de scraping"""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        cursor.execute("""
            INSERT INTO scrape_history
            (supermarket_id, status, promotions_found, error_message)
            VALUES (?, ?, ?, ?)
        """, (supermarket_id, status, promotions_found, error_message))
        
        conn.commit()
        conn.close()
    
    def get_active_promotions(self, supermarket_name: str = None) -> List[Dict]:
        """Obtiene promociones activas"""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        query = """
            SELECT 
                p.*,
                s.name as supermarket_name,
                t.raw_text as terms_raw,
                t.exclusions,
                t.requirements,
                t.max_discount,
                t.min_purchase
            FROM promotions p
            JOIN supermarkets s ON p.supermarket_id = s.id
            LEFT JOIN terms_conditions t ON p.id = t.promotion_id
            WHERE p.is_active = 1
              AND (p.valid_until IS NULL OR p.valid_until = '' OR p.valid_until >= ?)
              AND (p.valid_from IS NULL OR p.valid_from = '' OR p.valid_from <= ?)
        """
        
        today_iso = datetime.now().date().isoformat()
        params = [today_iso, today_iso]
        if supermarket_name:
            query += " AND s.name = ?"
            params.append(supermarket_name)
        
        query += " ORDER BY p.scraped_at DESC"
        
        cursor.execute(query, params)
        
        promotions = []
        for row in cursor.fetchall():
            promo = dict(row)
            # Parse JSON fields - manejar None y strings vacíos
            exclusions = promo.get('exclusions')
            requirements = promo.get('requirements')
            
            # Parsear exclusions
            if exclusions and isinstance(exclusions, str) and exclusions.strip():
                try:
                    promo['exclusions'] = json.loads(exclusions)
                except json.JSONDecodeError:
                    promo['exclusions'] = []
            else:
                promo['exclusions'] = []
            
            # Parsear requirements
            if requirements and isinstance(requirements, str) and requirements.strip():
                try:
                    promo['requirements'] = json.loads(requirements)
                except json.JSONDecodeError:
                    promo['requirements'] = []
            else:
                promo['requirements'] = []
            
            promotions.append(promo)
        
        conn.close()
        return promotions
    
    def get_supermarket_stats(self) -> List[Dict]:
        """Obtiene estadísticas por supermercado"""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT 
                s.name,
                s.last_scraped,
                s.scrape_count,
                COUNT(p.id) as active_promotions
            FROM supermarkets s
            LEFT JOIN promotions p ON s.id = p.supermarket_id
                AND p.is_active = 1
                AND (p.valid_until IS NULL OR p.valid_until = '' OR p.valid_until >= ?)
                AND (p.valid_from IS NULL OR p.valid_from = '' OR p.valid_from <= ?)
            GROUP BY s.id
            ORDER BY active_promotions DESC
        """, (datetime.now().date().isoformat(), datetime.now().date().isoformat()))
        
        stats = [dict(row) for row in cursor.fetchall()]
        conn.close()
        
        return stats
    
    def deactivate_all_for_supermarket(self, supermarket_id: int):
        """Desactiva todas las promociones de un supermercado antes de re-insertar"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE promotions SET is_active = 0 WHERE supermarket_id = ?", (supermarket_id,))
        conn.commit()
        conn.close()

    def has_equivalent_promotion(
        self, supermarket_id: int, source: str, promo: Dict, strict: bool = False,
    ) -> bool:
        """¿Otra fuente ya publicó esta promo en el comercio?

        Cuenta DNI, Personal Pay o MODO repiten promos que el súper/estación
        ya publica con más detalle; mismo comercio + entidad + número del
        beneficio + días se considera la misma promo. ``strict`` además evita
        deduplicar cuando hay topes, mínimos, canales, tarjetas o requisitos
        explícitamente distintos (se usa con agregadores-resumen como Clash).
        """
        entities = {e.strip().lower() for e in (promo.get('bank'), promo.get('wallet')) if e}
        signature = _discount_signature(promo.get('discount'))
        if not entities or not signature:
            return False
        days = (promo.get('valid_days') or '').strip().lower()
        conn = self.get_connection()
        rows = conn.execute("""
            SELECT bank, wallet, discount, valid_days, tope, min_purchase,
                   store_types, card_type, payment_method, title, terms_raw, requirements
            FROM promotions
            WHERE supermarket_id = ? AND is_active = 1 AND COALESCE(source, '') != ?
        """, (supermarket_id, source)).fetchall()
        conn.close()
        for row in rows:
            row_entities = {str(e).strip().lower() for e in (row['bank'], row['wallet']) if e}
            row_signature = _discount_signature(row['discount'])
            if not (entities & row_entities and row_signature == signature
                    and (row['valid_days'] or '').strip().lower() == days):
                continue
            if strict and not self._equivalent_promotion_conditions(row, promo):
                continue
            return True
        return False

    @staticmethod
    def _equivalent_promotion_conditions(existing, incoming: Dict) -> bool:
        """Only collapse a summarized offer when its explicit qualifiers agree."""
        existing_terms = ' '.join(str(existing[field] or '') for field in (
            'title', 'terms_raw', 'requirements', 'card_type', 'payment_method', 'store_types',
        ))
        existing_folded = _strip_accents(existing_terms).lower()
        incoming_terms = ' '.join(str(incoming.get(field) or '') for field in (
            'title', 'terms_raw', 'requirements', 'card_type', 'payment_method', 'store_types',
        ))
        incoming_folded = _strip_accents(incoming_terms).lower()

        # Un tope o mínimo distinto representa una condición material distinta.
        incoming_cap = _money_signature(incoming.get('tope'))
        existing_cap = _money_signature(existing['tope'])
        if (incoming_cap or existing_cap) and incoming_cap != existing_cap:
            return False
        incoming_min = _money_signature(incoming.get('min_purchase') or incoming.get('monto_minimo'))
        existing_min = _money_signature(existing['min_purchase'])
        if (incoming_min or existing_min) and incoming_min != existing_min:
            return False

        # Un canal o nivel que sólo aparece en una fuente puede distinguir
        # otra oferta; ambos lados deben coincidir antes de deduplicarlas.
        for marker in (
            'online', 'presencial', 'nfc', 'qr', 'modo', 'nave',
            'black', 'platinum', 'signature', 'gold', 'plan sueldo',
            'cartera plus', 'singular', 'plan ultra', 'santa fe',
        ):
            if (marker in incoming_folded) != (marker in existing_folded):
                return False

        return True

    def deactivate_for_source(self, supermarket_id: int, source: str, include_legacy: bool = False) -> int:
        """Desactiva sólo las promos que publicó `source` en este comercio.

        include_legacy=True también desactiva filas sin source (creadas antes
        de existir la columna); lo usa el scraper propio del comercio.
        """
        conn = self.get_connection()
        cursor = conn.cursor()
        query = "UPDATE promotions SET is_active = 0 WHERE supermarket_id = ? AND is_active = 1 AND (source = ?"
        query += " OR source IS NULL)" if include_legacy else ")"
        cursor.execute(query, (supermarket_id, source))
        deactivated = cursor.rowcount
        conn.commit()
        conn.close()
        return deactivated

    def observe_verified_source(self, supermarket_id: int, source: str):
        """Una respuesta recién verificada e idéntica también aporta evidencia diaria."""
        from promotion_history import capture_promotion
        conn = self.get_connection()
        try:
            rows = conn.execute("SELECT id FROM promotions WHERE supermarket_id=? AND source=? AND is_active=1",
                                (supermarket_id, source)).fetchall()
            for row in rows:
                capture_promotion(conn, row["id"])
            conn.commit()
        finally:
            conn.close()

    def active_promotions_for_source_count(self, supermarket_id: int, source: str) -> int:
        """Cantidad activa que una fuente realmente dejó en la base.

        El fingerprint del cache sólo dice que la respuesta remota no cambió;
        no garantiza que la DB publicada siga teniendo esas filas (por ejemplo
        luego de un merge de ``promotions.db``). Se usa antes de omitir una
        reescritura.
        """
        conn = self.get_connection()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM promotions WHERE supermarket_id = ? AND is_active = 1 AND source = ?",
                (supermarket_id, source),
            ).fetchone()
            return int(row[0] if row else 0)
        finally:
            conn.close()

    def deactivate_old_promotions(self, supermarket_id: int, current_titles: List[str]):
        """Desactiva promociones que ya no están en el sitio"""
        conn = self.get_connection()
        cursor = conn.cursor()

        placeholders = ','.join('?' * len(current_titles))
        cursor.execute(f"""
            UPDATE promotions
            SET is_active = 0
            WHERE supermarket_id = ?
            AND title NOT IN ({placeholders})
            AND is_active = 1
        """, [supermarket_id] + current_titles)

        deactivated = cursor.rowcount
        conn.commit()
        conn.close()

        return deactivated

    def deactivate_stale_promotions(
        self, max_age_days: int = 2, verified_supermarket_ids: Optional[Iterable[int]] = None,
    ) -> int:
        """Desactiva promociones que no fueron actualizadas en los últimos N días.

        Cubre el caso donde un scrape falla o retorna 0 resultados: sin este TTL,
        los datos viejos quedan activos indefinidamente.
        Con scraping diario, 2 días de antigüedad = al menos 1 ciclo fallido → stale.
        """
        conn = self.get_connection()
        cursor = conn.cursor()
        verified_ids = sorted({int(value) for value in (verified_supermarket_ids or [])})
        query = "UPDATE promotions SET is_active = 0 WHERE is_active = 1 AND scraped_at < datetime('now', ?)"
        params: list[object] = [f"-{max_age_days} days"]
        # Si esta misma ejecución comprobó que la fuente sigue idéntica, sus
        # promos siguen vigentes aunque no reescribamos scraped_at. Así el
        # cache no convierte información actual en información obsoleta.
        if verified_ids:
            query += f" AND supermarket_id NOT IN ({','.join('?' * len(verified_ids))})"
            params.extend(verified_ids)
        cursor.execute(query, params)
        deactivated = cursor.rowcount
        conn.commit()
        conn.close()
        if deactivated:
            print(f"🧹 {deactivated} promociones obsoletas (>{max_age_days}d sin scrape) desactivadas")
        return deactivated

# ── UserDatabase — DB separada para usuarios (Railway Volume) ─────────────────
class UserDatabase:
    """
    Base de datos exclusiva para usuarios y métodos de pago.
    Se persiste en Railway Volume (/app/userdata/users.db) y NO se sobreescribe
    en cada deploy, a diferencia de promotions.db que viene del repo.
    """

    def __init__(self, db_path: str = None):
        self.db_path = str(db_path or config.USERS_DB_PATH)
        self._init()

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init(self):
        conn = self._conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                telegram_chat_id TEXT,
                notify_daily BOOLEAN DEFAULT 1,
                notify_hour INTEGER DEFAULT 9,
                whatsapp_phone_ciphertext TEXT,
                whatsapp_opt_in BOOLEAN DEFAULT 0,
                notify_whatsapp_daily BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS user_payment_methods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                entity_name TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                card_mode TEXT NOT NULL DEFAULT 'both',
                tiers_json TEXT NOT NULL DEFAULT '[]',
                UNIQUE(user_id, entity_name)
            );
            CREATE TABLE IF NOT EXISTS user_favorite_stores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                store_name TEXT NOT NULL COLLATE NOCASE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, store_name)
            );
            CREATE TABLE IF NOT EXISTS password_resets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                expires_at TIMESTAMP NOT NULL,
                used_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_password_resets_token ON password_resets(token_hash);
            CREATE INDEX IF NOT EXISTS idx_password_resets_user ON password_resets(user_id);
            CREATE TABLE IF NOT EXISTS assistant_rate_limits (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                window_started_at INTEGER NOT NULL,
                request_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS assistant_public_rate_limits (
                identity_hash TEXT PRIMARY KEY,
                window_started_at INTEGER NOT NULL,
                request_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                rating TEXT NOT NULL,
                comment TEXT NOT NULL DEFAULT '',
                page TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS price_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                product_key TEXT NOT NULL,
                product_name TEXT NOT NULL,
                query TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '',
                target_price REAL,
                baseline_price REAL NOT NULL,
                last_notified_price REAL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, product_key)
            );
        """)
        try:
            conn.execute("ALTER TABLE user_payment_methods ADD COLUMN card_mode TEXT NOT NULL DEFAULT 'both'")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("ALTER TABLE user_payment_methods ADD COLUMN tiers_json TEXT NOT NULL DEFAULT '[]'")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("ALTER TABLE price_alerts ADD COLUMN category TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        for column, definition in (
            ("whatsapp_phone_ciphertext", "TEXT"),
            ("whatsapp_opt_in", "BOOLEAN DEFAULT 0"),
            ("notify_whatsapp_daily", "BOOLEAN DEFAULT 0"),
        ):
            try:
                conn.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
            except sqlite3.OperationalError:
                pass
        conn.commit()
        conn.close()
        from purchases import init_purchases
        with self._conn() as purchases_conn:
            init_purchases(purchases_conn)
        purchases_conn.close()
        print(f"✅ Users DB inicializada: {self.db_path}")

    def create_user(self, email: str, password_hash: str) -> Optional[int]:
        conn = self._conn()
        try:
            cursor = conn.execute(
                "INSERT INTO users (email, password_hash) VALUES (?, ?)",
                (email.lower().strip(), password_hash),
            )
            conn.commit()
            return cursor.lastrowid
        except sqlite3.IntegrityError:
            return None
        finally:
            conn.close()

    def get_user_by_email(self, email: str) -> Optional[Dict]:
        conn = self._conn()
        row = conn.execute(
            "SELECT * FROM users WHERE email = ?", (email.lower().strip(),)
        ).fetchone()
        conn.close()
        return dict(row) if row else None

    def get_user_by_id(self, user_id: int) -> Optional[Dict]:
        conn = self._conn()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        conn.close()
        return dict(row) if row else None

    def get_user_by_telegram_chat_id(self, chat_id: str) -> Optional[Dict]:
        conn = self._conn()
        row = conn.execute(
            "SELECT * FROM users WHERE telegram_chat_id = ?", (str(chat_id),)
        ).fetchone()
        conn.close()
        return dict(row) if row else None

    def link_telegram_chat_id(self, user_id: int, chat_id: str):
        """Vincula un chat_id a un user (sin tocar notify settings)."""
        conn = self._conn()
        conn.execute(
            "UPDATE users SET telegram_chat_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (str(chat_id), user_id),
        )
        conn.commit()
        conn.close()

    def update_user_telegram(self, user_id: int, telegram_chat_id: str,
                             notify_daily: bool, notify_hour: int):
        conn = self._conn()
        conn.execute(
            """UPDATE users
               SET telegram_chat_id = ?, notify_daily = ?, notify_hour = ?,
                   updated_at = CURRENT_TIMESTAMP
               WHERE id = ?""",
            (telegram_chat_id or None, int(notify_daily), int(notify_hour), user_id),
        )
        conn.commit()
        conn.close()

    def update_user_whatsapp(self, user_id: int, phone_ciphertext: str, opt_in: bool, notify_daily: bool):
        conn = self._conn()
        conn.execute(
            """UPDATE users SET whatsapp_phone_ciphertext = ?, whatsapp_opt_in = ?,
               notify_whatsapp_daily = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
            (phone_ciphertext or None, int(opt_in), int(notify_daily and opt_in), user_id),
        )
        conn.commit()
        conn.close()

    def set_user_payment_methods(self, user_id: int, methods: List[Dict]):
        conn = self._conn()
        conn.execute("DELETE FROM user_payment_methods WHERE user_id = ?", (user_id,))
        conn.executemany(
            "INSERT OR IGNORE INTO user_payment_methods (user_id, entity_name, entity_type, card_mode, tiers_json) VALUES (?, ?, ?, ?, ?)",
            [
                (
                    user_id, m["name"], m["type"],
                    m.get("card_mode") if m.get("card_mode") in {"credit", "debit", "both"} else "both",
                    json.dumps(m.get("tiers") if isinstance(m.get("tiers"), list) else [], ensure_ascii=False),
                )
                for m in methods if m.get("name") and m.get("type")
            ],
        )
        conn.commit()
        conn.close()

    def get_user_payment_methods(self, user_id: int) -> List[Dict]:
        conn = self._conn()
        rows = conn.execute(
            "SELECT entity_name AS name, entity_type AS type, card_mode, tiers_json FROM user_payment_methods WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        conn.close()
        methods = []
        for row in rows:
            method = dict(row)
            try:
                method["tiers"] = json.loads(method.pop("tiers_json") or "[]")
            except (TypeError, json.JSONDecodeError):
                method["tiers"] = []
            methods.append(method)
        return methods

    MAX_FAVORITE_STORES_PER_USER = 12

    def set_user_favorite_stores(self, user_id: int, stores: List[str]) -> List[str]:
        """Reemplaza los supermercados habituales del usuario.

        La API valida además que pertenezcan al catálogo vigente; esta capa
        mantiene límites y normalización aunque se la invoque desde otro flujo.
        """
        clean: list[str] = []
        seen: set[str] = set()
        for value in stores:
            name = " ".join(str(value or "").strip().split())
            key = _strip_accents(name).casefold()
            if not name or len(name) > 80 or any(ord(char) < 32 for char in name) or key in seen:
                continue
            clean.append(name)
            seen.add(key)
            if len(clean) >= self.MAX_FAVORITE_STORES_PER_USER:
                break

        conn = self._conn()
        conn.execute("DELETE FROM user_favorite_stores WHERE user_id = ?", (user_id,))
        conn.executemany(
            "INSERT INTO user_favorite_stores (user_id, store_name) VALUES (?, ?)",
            [(user_id, name) for name in clean],
        )
        conn.commit()
        conn.close()
        return clean

    def get_user_favorite_stores(self, user_id: int) -> List[str]:
        conn = self._conn()
        rows = conn.execute(
            "SELECT store_name FROM user_favorite_stores WHERE user_id = ? ORDER BY store_name COLLATE NOCASE",
            (user_id,),
        ).fetchall()
        conn.close()
        return [row["store_name"] for row in rows]

    def get_users_for_notification(self) -> List[Dict]:
        conn = self._conn()
        rows = conn.execute(
            """SELECT * FROM users WHERE (telegram_chat_id IS NOT NULL AND notify_daily = 1)
               OR (whatsapp_phone_ciphertext IS NOT NULL AND whatsapp_opt_in = 1 AND notify_whatsapp_daily = 1)"""
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    # ── Alertas de precio ─────────────────────────────────────────────────────
    MAX_PRICE_ALERTS_PER_USER = 100

    def add_feedback(self, user_id: Optional[int], rating: str, comment: str, page: str) -> None:
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO feedback (user_id, rating, comment, page) VALUES (?, ?, ?, ?)",
                (user_id, rating, comment[:500], page[:200]),
            )
            conn.commit()
        finally:
            conn.close()

    def add_price_alert(self, user_id: int, product_key: str, product_name: str, query: str,
                        baseline_price: float, target_price: Optional[float] = None,
                        category: str = "") -> Optional[int]:
        """Crea (o actualiza el objetivo de) la alerta. None si superó el máximo."""
        conn = self._conn()
        try:
            existing = conn.execute(
                "SELECT id FROM price_alerts WHERE user_id = ? AND product_key = ?", (user_id, product_key),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE price_alerts SET target_price = ?, baseline_price = ?, category = ?, last_notified_price = NULL "
                    "WHERE id = ?", (target_price, baseline_price, category[:120], existing["id"]),
                )
                conn.commit()
                return existing["id"]
            total = conn.execute(
                "SELECT COUNT(*) FROM price_alerts WHERE user_id = ?", (user_id,)).fetchone()[0]
            if total >= self.MAX_PRICE_ALERTS_PER_USER:
                return None
            cursor = conn.execute(
                "INSERT INTO price_alerts (user_id, product_key, product_name, query, category, target_price, baseline_price) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, product_key, product_name[:200], query[:120], category[:120], target_price, baseline_price),
            )
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    def list_price_alerts(self, user_id: int) -> List[Dict]:
        conn = self._conn()
        rows = conn.execute(
            "SELECT * FROM price_alerts WHERE user_id = ? ORDER BY id DESC", (user_id,)).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def delete_price_alert(self, user_id: int, alert_id: int) -> bool:
        conn = self._conn()
        deleted = conn.execute(
            "DELETE FROM price_alerts WHERE id = ? AND user_id = ?", (alert_id, user_id)).rowcount
        conn.commit()
        conn.close()
        return bool(deleted)

    def alerts_to_check(self) -> List[Dict]:
        """Alertas con al menos un canal de aviso configurado y consentido."""
        conn = self._conn()
        rows = conn.execute(
            """SELECT a.*, u.telegram_chat_id, u.whatsapp_phone_ciphertext, u.whatsapp_opt_in
               FROM price_alerts a JOIN users u ON u.id = a.user_id
               WHERE (u.telegram_chat_id IS NOT NULL AND u.telegram_chat_id != '')
                  OR (u.whatsapp_phone_ciphertext IS NOT NULL AND u.whatsapp_opt_in = 1)"""
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def update_price_alert_state(self, alert_id: int, baseline_price: float,
                                 last_notified_price: Optional[float]) -> None:
        conn = self._conn()
        conn.execute(
            "UPDATE price_alerts SET baseline_price = ?, last_notified_price = ? WHERE id = ?",
            (baseline_price, last_notified_price, alert_id),
        )
        conn.commit()
        conn.close()

    # ── Password reset ────────────────────────────────────────────────────────
    def create_password_reset(self, user_id: int, token_hash: str, expires_at: str):
        """Inserta un nuevo password reset. expires_at es ISO timestamp."""
        conn = self._conn()
        conn.execute(
            "INSERT INTO password_resets (user_id, token_hash, expires_at) VALUES (?, ?, ?)",
            (user_id, token_hash, expires_at),
        )
        conn.commit()
        conn.close()

    def get_password_reset_by_token_hash(self, token_hash: str) -> Optional[Dict]:
        """Devuelve el reset si existe y NO está usado/vencido."""
        conn = self._conn()
        row = conn.execute(
            """SELECT * FROM password_resets
               WHERE token_hash = ?
                 AND used_at IS NULL
                 AND expires_at > CURRENT_TIMESTAMP""",
            (token_hash,),
        ).fetchone()
        conn.close()
        return dict(row) if row else None

    def mark_password_reset_used(self, reset_id: int):
        conn = self._conn()
        conn.execute(
            "UPDATE password_resets SET used_at = CURRENT_TIMESTAMP WHERE id = ?",
            (reset_id,),
        )
        conn.commit()
        conn.close()

    def update_user_password(self, user_id: int, new_password_hash: str):
        conn = self._conn()
        conn.execute(
            """UPDATE users SET password_hash = ?, updated_at = CURRENT_TIMESTAMP
               WHERE id = ?""",
            (new_password_hash, user_id),
        )
        conn.commit()
        conn.close()

    def count_recent_password_resets(self, user_id: int, within_seconds: int = 3600) -> int:
        """Cuenta resets pedidos por este user en las últimas N segundos (rate limit)."""
        conn = self._conn()
        row = conn.execute(
            """SELECT COUNT(*) AS c FROM password_resets
               WHERE user_id = ?
                 AND created_at > datetime('now', ?)""",
            (user_id, f'-{within_seconds} seconds'),
        ).fetchone()
        conn.close()
        return row["c"] if row else 0

    def consume_assistant_quota(self, user_id: int, max_requests: int, window_seconds: int) -> int:
        """Consume una cuota por usuario de forma persistente y devuelve espera.

        No guarda ni registra el contenido de la pregunta. ``0`` significa que
        la consulta puede continuar; otro valor es el número de segundos a
        esperar para no exceder el límite.
        """
        now = int(datetime.now().timestamp())
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT window_started_at, request_count FROM assistant_rate_limits WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if not row or now - row["window_started_at"] >= window_seconds:
                conn.execute(
                    "INSERT INTO assistant_rate_limits (user_id, window_started_at, request_count) VALUES (?, ?, 1) "
                    "ON CONFLICT(user_id) DO UPDATE SET window_started_at = excluded.window_started_at, request_count = 1",
                    (user_id, now),
                )
                conn.commit()
                return 0
            if row["request_count"] >= max_requests:
                conn.commit()
                return max(1, window_seconds - (now - row["window_started_at"]))
            conn.execute(
                "UPDATE assistant_rate_limits SET request_count = request_count + 1 WHERE user_id = ?",
                (user_id,),
            )
            conn.commit()
            return 0
        except sqlite3.Error:
            conn.rollback()
            # Fail closed: ante un problema con el control de cuota no se sirve
            # la consulta, para no abrir una vía de abuso.
            return window_seconds
        finally:
            conn.close()

    def consume_public_assistant_quota(
        self, identity_hash: str, max_requests: int, window_seconds: int,
    ) -> int:
        """Consume una cuota pública persistente sin almacenar IPs ni preguntas.

        ``identity_hash`` debe ser un HMAC SHA-256 generado en la capa HTTP.
        Se valida de forma estricta antes de usarlo como clave de base de datos.
        """
        if not re.fullmatch(r"[0-9a-f]{64}", identity_hash or ""):
            return window_seconds
        now = int(datetime.now().timestamp())
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT window_started_at, request_count FROM assistant_public_rate_limits WHERE identity_hash = ?",
                (identity_hash,),
            ).fetchone()
            if not row or now - row["window_started_at"] >= window_seconds:
                conn.execute(
                    "INSERT INTO assistant_public_rate_limits (identity_hash, window_started_at, request_count) VALUES (?, ?, 1) "
                    "ON CONFLICT(identity_hash) DO UPDATE SET window_started_at = excluded.window_started_at, request_count = 1",
                    (identity_hash, now),
                )
                conn.commit()
                return 0
            if row["request_count"] >= max_requests:
                conn.commit()
                return max(1, window_seconds - (now - row["window_started_at"]))
            conn.execute(
                "UPDATE assistant_public_rate_limits SET request_count = request_count + 1 WHERE identity_hash = ?",
                (identity_hash,),
            )
            conn.commit()
            return 0
        except sqlite3.Error:
            conn.rollback()
            return window_seconds
        finally:
            conn.close()

    def get_promotions_for_user(
        self, user_id: int, today_only: bool = True, favorite_stores_only: bool = False,
        category: Optional[str] = None,
    ) -> List[Dict]:
        """Promociones activas que coinciden con los métodos de pago del usuario.
        Lee desde promotions.db (separada)."""
        methods = self.get_user_payment_methods(user_id)
        if not methods:
            return []

        day_map = {
            "monday": "lunes", "tuesday": "martes", "wednesday": "miércoles",
            "thursday": "jueves", "friday": "viernes", "saturday": "sábado", "sunday": "domingo"
        }
        today_es = day_map.get(datetime.now().strftime("%A").lower(), "")

        entity_conditions = " OR ".join(
            ["(LOWER(p.bank) LIKE ? OR LOWER(p.wallet) LIKE ? "
             "OR LOWER(COALESCE(p.payment_method,'')) LIKE ? OR LOWER(COALESCE(p.title,'')) LIKE ?)"] * len(methods)
        )
        entity_params: list = []
        for m in methods:
            name = f"%{m['name'].lower()}%"
            entity_params.extend([name, name, name, name])

        day_clause = ""
        day_params: list = []
        if today_only and today_es:
            today_es_norm = _strip_accents(today_es).lower()
            if today_es_norm != today_es:
                day_clause = ("AND (p.valid_days IS NULL OR p.valid_days = '' "
                              "OR LOWER(p.valid_days) LIKE ? OR LOWER(p.valid_days) LIKE ? "
                              "OR LOWER(p.valid_days) LIKE ?)")
                day_params = [f"%{today_es}%", f"%{today_es_norm}%", "%todos los d%"]
            else:
                day_clause = ("AND (p.valid_days IS NULL OR p.valid_days = '' "
                              "OR LOWER(p.valid_days) LIKE ? OR LOWER(p.valid_days) LIKE ?)")
                day_params = [f"%{today_es}%", "%todos los d%"]

        today_iso = datetime.now().date().isoformat()
        category_clause = ""
        category_params: list = []
        if category:
            category_clause = "AND LOWER(COALESCE(s.category, 'supermarket')) = ?"
            category_params.append(category.lower())

        query = f"""
            SELECT p.id, p.title, p.discount, p.bank, p.wallet, p.card_type, p.payment_method, p.terms_raw,
                   p.valid_days, p.store_types, p.tope, p.min_purchase,
                   p.acumulable, p.mobility_kind, p.coverage, s.name AS supermarket_name,
                   COALESCE(s.category, 'supermarket') AS category
            FROM promotions p
            JOIN supermarkets s ON p.supermarket_id = s.id
            WHERE p.is_active = 1 AND ({entity_conditions}) {day_clause}
              {category_clause}
              AND (p.valid_until IS NULL OR p.valid_until = '' OR p.valid_until >= ?)
              AND (p.valid_from IS NULL OR p.valid_from = '' OR p.valid_from <= ?)
            ORDER BY s.name, p.discount DESC
        """
        # Lee desde promotions.db (distinta a esta DB de usuarios)
        promo_conn = sqlite3.connect(str(config.DATABASE_PATH))
        promo_conn.row_factory = sqlite3.Row
        rows = promo_conn.execute(
            query, entity_params + day_params + category_params + [today_iso, today_iso]
        ).fetchall()
        promo_conn.close()
        from supermarket_tiers import is_allowed_supermarket

        promos = [promo for promo in (dict(r) for r in rows) if promotion_matches_payment_methods(promo, methods)]
        # Por defecto sólo cadenas grandes; los comercios chicos se envían si se habilitan a mano.
        promos = [p for p in promos if is_allowed_supermarket(p["supermarket_name"], p["category"])]
        if favorite_stores_only:
            favorites = {
                _strip_accents(name).casefold() for name in self.get_user_favorite_stores(user_id)
            }
            if favorites:
                promos = [
                    promo for promo in promos
                    if _strip_accents(promo.get("supermarket_name") or "").casefold() in favorites
                ]
        return promos


# Inicializar base de datos al importar
if __name__ == "__main__":
    db = Database()
    print("Base de datos inicializada correctamente")
