import concurrent.futures
import csv
import hashlib
import io
import json
import os
import secrets
import ssl
import time as _time
import uuid
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse

import pg8000
import requests
from flask import Flask, Response, flash, g, jsonify, make_response, redirect, render_template, request, send_from_directory, session, stream_with_context, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from gardenpal.plant_lookup import extract_plant_name_from_label_image, extract_plant_name_from_text, extract_text_from_image, fetch_photos_for_suggestion, generate_plant_suggestion, generate_plant_suggestions_batch, identify_plant_from_image, lookup_plant_details, lookup_plant_image, lookup_plant_photos, resolve_scientific_name
from gardenpal.ai_usage import estimate_cost as _estimate_ai_cost, flush_ai_usage as _flush_ai_usage, metered_client as _metered_client
from gardenpal import emailer as _emailer
from gardenpal.fertilization_logic import compute_next_fertilization_date as _compute_fert_date, is_planned_stale as _is_planned_stale_fn, note_implies_not_needed as _note_implies_not_needed_fn, parse_ai_fertilization_response as _parse_ai_fert_response, resolve_effective_fert_date as _resolve_eff_fert_date

# When this server process started, so slow tip refreshes on a cold start can be told apart.
_PROCESS_STARTED = _time.monotonic()

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}
DEFAULT_CATEGORIES = ["Love this", "Front porch", "Backyard", "Wishlist", "Pollinator friendly"]

TAG_COLORS = [
    "#5B8A5F",
    "#8B6D9C",
    "#C4765A",
    "#4A7C95",
    "#B5803A",
    "#6B9E8A",
    "#C26B7E",
    "#7A8E5F",
]


def tag_color_for(name: str) -> str:
    digest = hashlib.md5(name.strip().lower().encode()).hexdigest()
    return TAG_COLORS[int(digest, 16) % len(TAG_COLORS)]


# Static edible plant suggestions: plant name -> list of common variety names.
PLANT_SUGGESTIONS = {
    "Tomato": ["Cherry", "Grape", "Roma", "Beefsteak", "San Marzano", "Celebrity", "Better Boy",
               "Early Girl", "Black Krim", "Brandywine", "Cherokee Purple", "Sungold", "Juliet",
               "Sweet 100", "Mortgage Lifter", "Yellow Pear"],
    "Cherry Tomato": ["Sungold", "Sweet 100", "Black Cherry", "Chocolate Cherry", "Yellow Pear", "Sun Gold"],
    "Pepper": ["Bell", "Jalapeño", "Serrano", "Habanero", "Banana", "Anaheim", "Poblano",
               "Cayenne", "Sweet Italian", "Shishito", "Cubanelle"],
    "Bell Pepper": ["California Wonder", "King of the North", "Red Knight", "Yolo Wonder"],
    "Hot Pepper": ["Jalapeño", "Serrano", "Habanero", "Ghost Pepper", "Carolina Reaper", "Thai Bird"],
    "Eggplant": ["Black Beauty", "Ichiban", "Fairytale", "Graffiti", "Thai", "White", "Listada de Gandia"],
    "Cucumber": ["Pickling", "Slicing", "English", "Armenian", "Lemon", "Marketmore",
                 "Straight Eight", "Muncher", "Spacemaster"],
    "Zucchini": ["Black Beauty", "Costata Romanesco", "Golden", "Cocozelle", "Patio Star"],
    "Summer Squash": ["Yellow Crookneck", "Pattypan", "Eight Ball", "Zephyr", "Scallopini"],
    "Winter Squash": ["Butternut", "Acorn", "Spaghetti", "Delicata", "Kabocha", "Hubbard", "Red Kuri", "Carnival"],
    "Butternut Squash": ["Waltham", "Hunter", "Butterscotch", "Honeynut"],
    "Pumpkin": ["Jack o' Lantern", "Sugar Pie", "Cinderella", "Baby Boo", "Atlantic Giant", "Howden"],
    "Watermelon": ["Sugar Baby", "Crimson Sweet", "Charleston Gray", "Jubilee", "Mini Seedless"],
    "Cantaloupe": ["Honey Rock", "Ambrosia", "Hale's Best", "Hearts of Gold", "Athena"],
    "Corn": ["Sweet", "Peaches & Cream", "Silver Queen", "Bodacious", "Honey Select", "Candy Corn"],
    "Green Bean": ["Bush", "Pole", "Kentucky Wonder", "Blue Lake", "Provider", "Dragon Tongue", "Romano", "Contender"],
    "Pea": ["Sugar Snap", "Snow", "Shelling", "Lincoln", "Little Marvel", "Sugar Ann", "Oregon Sugar Pod"],
    "Edamame": ["Midori Giant", "Chiba Green", "Beer Friend"],
    "Lima Bean": ["Fordhook", "Henderson", "King of the Garden", "Christmas"],
    "Lettuce": ["Romaine", "Butterhead", "Iceberg", "Looseleaf", "Red Leaf", "Green Leaf", "Bibb", "Little Gem", "Buttercrunch"],
    "Spinach": ["Baby", "Bloomsdale", "Savoy", "Regiment", "Tyee", "Catalina"],
    "Kale": ["Curly", "Lacinato", "Dinosaur", "Red Russian", "Redbor", "Siberian", "Winterbor"],
    "Swiss Chard": ["Rainbow", "Ruby Red", "Bright Lights", "Fordhook Giant", "Peppermint"],
    "Arugula": ["Astro", "Wild", "Slow Bolt", "Sylvetta"],
    "Bok Choy": ["Baby", "Shanghai", "Joi Choi"],
    "Collard Greens": ["Georgia Southern", "Flash", "Champion", "Vates"],
    "Mustard Greens": ["Red Giant", "Southern Giant", "Tendergreen"],
    "Radicchio": ["Chioggia", "Treviso", "Palla Rossa"],
    "Carrot": ["Nantes", "Chantenay", "Danvers", "Imperator", "Purple", "Rainbow", "Bolero", "Scarlet Nantes"],
    "Beet": ["Detroit Dark Red", "Chioggia", "Golden", "Bull's Blood", "Red Ace", "Cylindra"],
    "Radish": ["French Breakfast", "Cherry Belle", "Daikon", "Watermelon", "Easter Egg"],
    "Turnip": ["Purple Top White Globe", "Hakurei", "Tokyo Market"],
    "Parsnip": ["Hollow Crown", "Harris Model", "Javelin"],
    "Kohlrabi": ["Early White Vienna", "Purple Vienna", "Gigante"],
    "Sweet Potato": ["Beauregard", "Jewel", "Covington", "Purple", "Japanese"],
    "Potato": ["Yukon Gold", "Russet", "Red Pontiac", "Fingerling", "Blue", "Kennebec", "All Blue"],
    "Onion": ["Yellow", "White", "Red", "Vidalia", "Walla Walla", "Sweet", "Bunching", "Cipollini"],
    "Garlic": ["Hardneck", "Softneck", "Elephant", "Rocambole", "Silverskin", "Porcelain", "Music", "Russian Red"],
    "Green Onion": ["Evergreen", "Tokyo Long White", "Parade", "Guardsman"],
    "Shallot": ["French Red", "Banana", "Dutch Yellow"],
    "Leek": ["Giant Musselburgh", "King Richard", "Autumn Giant", "Lancelot"],
    "Chives": ["Common", "Garlic Chive"],
    "Broccoli": ["Calabrese", "Romanesco", "Di Cicco", "Belstar", "Green Magic", "Waltham 29"],
    "Cauliflower": ["White", "Purple", "Orange", "Romanesco", "Snowball", "Graffiti", "Cheddar"],
    "Cabbage": ["Green", "Red", "Savoy", "Napa", "Pointed", "January King"],
    "Brussels Sprouts": ["Long Island", "Jade Cross", "Churchill", "Diablo"],
    "Celery": ["Utah", "Tango", "Pascal", "Golden Self-Blanching"],
    "Fennel": ["Florence", "Bronze", "Sweet", "Perfection"],
    "Basil": ["Sweet", "Genovese", "Purple", "Thai", "Lemon", "Cinnamon", "Dark Opal", "Spicy Globe"],
    "Parsley": ["Flat-leaf", "Italian", "Curly", "Hamburg"],
    "Cilantro": ["Santo", "Calypso", "Leisure", "Slow Bolt"],
    "Dill": ["Fernleaf", "Bouquet", "Mammoth", "Hera"],
    "Mint": ["Spearmint", "Peppermint", "Apple", "Chocolate", "Mojito", "Lemon"],
    "Thyme": ["English", "French", "Lemon", "Creeping", "German Winter"],
    "Rosemary": ["Tuscan Blue", "Arp", "Prostratus", "Barbecue"],
    "Oregano": ["Greek", "Italian", "Mexican", "Hot & Spicy"],
    "Sage": ["Common", "Purple", "Berggarten", "Tricolor", "Pineapple"],
    "Tarragon": ["French", "Russian"],
    "Lavender": ["English", "French", "Hidcote", "Munstead", "Provence"],
    "Chamomile": ["German", "Roman"],
    "Lemongrass": [],
    "Lemon Balm": [],
    "Stevia": [],
    "Strawberry": ["Chandler", "Albion", "Seascape", "Earliglow", "Honeoye", "Fort Laramie", "Alexandria"],
    "Raspberry": ["Red", "Black", "Yellow", "Heritage", "Anne", "Fall Gold", "Caroline", "Nova"],
    "Blueberry": ["Highbush", "Lowbush", "Duke", "Bluecrop", "Patriot", "Sunshine Blue", "Top Hat"],
    "Blackberry": ["Thornless", "Triple Crown", "Apache", "Chester", "Prime-Ark", "Ouachita"],
    "Rhubarb": ["Victoria", "Canada Red", "Crimson Red"],
    "Currant": ["Red Lake", "Perfection", "Titania", "Black"],
    "Fig": ["Brown Turkey", "Celeste", "Chicago Hardy", "Black Mission", "Kadota"],
    "Grape": ["Concord", "Thompson Seedless", "Red Flame", "Niagara", "Marquette", "Reliance"],
    "Asparagus": ["Jersey Knight", "Jersey Giant", "Mary Washington", "Purple Passion"],
    "Artichoke": ["Green Globe", "Imperial Star", "Purple of Romagna"],
    "Okra": ["Clemson Spineless", "Burgundy", "Emerald"],
    "Tomatillo": ["Verde", "Purple", "Pineapple", "Grande Rio Verde"],
    "Ground Cherry": ["Cossack Pineapple", "Aunt Molly's"],
    "Sunflower": ["Mammoth", "Autumn Beauty", "Teddy Bear", "Lemon Queen"],
    "Sorrel": ["French", "Red-veined", "Garden"],
    "Nasturtium": ["Alaska", "Jewel Mix", "Empress of India", "Climbing"],
    "Rutabaga": ["American Purple Top", "Laurentian"],
}


class _Row:
    """Dict- and attribute-accessible row, like sqlite3.Row."""

    def __init__(self, description, values):
        object.__setattr__(self, "_data", dict(zip([d[0] for d in description], values)))

    def __getitem__(self, key):
        return self._data[key]

    def __getattr__(self, key):
        try:
            return self._data[key]
        except KeyError:
            raise AttributeError(key)

    def get(self, key, default=None):
        return self._data.get(key, default)

    def keys(self):
        return self._data.keys()

    def __contains__(self, key):
        return key in self._data


class _PgCursor:
    def __init__(self, cur):
        self._cur = cur

    def __iter__(self):
        for row in self._cur:
            yield _Row(self._cur.description, row)

    def fetchone(self):
        row = self._cur.fetchone()
        return None if row is None else _Row(self._cur.description, row)

    def fetchall(self):
        return [_Row(self._cur.description, row) for row in self._cur.fetchall()]


class _PgDB:
    """Thin adapter giving pg8000 a SQLite-like execute() interface."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, query, params=()):
        cur = self._conn.cursor()
        cur.execute(query.replace("?", "%s"), params or ())
        return _PgCursor(cur)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def _connect(database_url: str) -> _PgDB:
    parsed = urlparse(database_url)
    if not parsed.hostname or not parsed.username:
        raise ValueError(
            f"DATABASE_URL could not be parsed (scheme={parsed.scheme!r}, "
            f"host={parsed.hostname!r}, user={parsed.username!r}). "
            f"It must be a URI in the form: "
            f"postgresql://postgres:YOUR_PASSWORD@db.PROJECT.supabase.co:5432/postgres"
        )
    is_local = parsed.hostname in ('localhost', '127.0.0.1', '::1')
    ssl_disabled = "sslmode=disable" in (parsed.query or "")
    ssl_ctx = None
    if not is_local and not ssl_disabled:
        # Supabase uses its own CA for database TLS certificates, which is not
        # in the system bundle, so full chain verification fails. We still use
        # SSL (connection is encrypted in transit) but skip cert verification —
        # equivalent to PostgreSQL's sslmode=require.
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
    conn = pg8000.connect(
        host=parsed.hostname,
        port=parsed.port or 5432,
        database=parsed.path.lstrip("/"),
        user=parsed.username,
        password=parsed.password or None,
        ssl_context=ssl_ctx,
    )
    return _PgDB(conn)


def _parse_date_to_iso(value: str, today: str) -> str | None:
    """Normalize a date string to YYYY-MM-DD; returns None if blank or unparseable."""
    if not value:
        return None
    v = value.strip()
    if not v:
        return None
    # Already ISO
    import re
    if re.match(r"^\d{4}-\d{2}-\d{2}$", v):
        return v
    # Try common natural-language formats
    for fmt in ("%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y",
                "%B %d", "%b %d", "%m/%d/%Y", "%m/%d/%y", "%d %B %Y", "%d %b %Y"):
        try:
            parsed = datetime.strptime(v, fmt)
            # Formats without a year default to the current year
            if "%Y" not in fmt and "%y" not in fmt:
                parsed = parsed.replace(year=datetime.strptime(today, "%Y-%m-%d").year)
            return parsed.strftime("%Y-%m-%d")
        except ValueError:
            continue
    # Unknown format — store as-is and let the DB reject if invalid
    return v


def _log_chat_error(db, user_id, username, user_message, error_type, error_detail=""):
    try:
        db.execute(
            """INSERT INTO chat_error_log (user_id, username, user_message, error_type, error_detail, logged_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, username, (user_message or "")[:500], error_type, (error_detail or "")[:500],
             datetime.utcnow().isoformat(timespec="seconds")),
        )
        db.commit()
    except Exception:
        pass  # never let logging break the response


def _log_app_error(path, method, user_id, username, error_type, error_detail=""):
    try:
        from flask import current_app as _ca
        db = _connect(_ca.config["DATABASE_URL"])
        row = db.execute(
            """INSERT INTO app_error_log (path, method, user_id, username, error_type, error_detail, logged_at)
               VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            (path, method, user_id, username, error_type, (error_detail or "")[:2000],
             datetime.utcnow().isoformat(timespec="seconds")),
        ).fetchone()
        db.commit()
        return row["id"]
    except Exception:
        return None


def _log_ai_chat(db, user_id, username, context, user_message, plant_name=None):
    """Log a successful AI chat message for admin visibility."""
    try:
        db.execute(
            "INSERT INTO ai_chat_log (user_id, username, context, plant_name, user_message, logged_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, username, context, plant_name, (user_message or "")[:1000],
             datetime.utcnow().isoformat(timespec="seconds")),
        )
        db.commit()
    except Exception:
        pass


# Home-screen tips get a new batch this often (the refresh button gets one any time).
TIPS_MAX_AGE_HOURS = 72


def create_app() -> Flask:
    # Newest first. Add a new entry at the top when releasing a feature.
    # WHATS_NEW_VERSION is the newest published (non-draft) entry, so drafts never count as "seen".
    WHATS_NEW_CHANGELOG = [
        {
            "version": "2027-01-a",
            "title": "Ready for a new season",
            "body": "As your first frost nears, a card on Home helps you wrap up the season: mark what's finished in one go (perennials and fall garlic are left growing) and note whether you'd plant each one again. Edibles now shows one season at a time: use the Season picker at the top to look back at last year. Beds show what's growing this season, with what grew there before listed underneath. Your diary keeps every season too, with your plant-again notes: pick the year at the top of the diary, or open past seasons from Settings.",
            "draft": False,
        },
        {
            "version": "2026-12-c",
            "title": "Tell us what's broken, or what you'd like",
            "body": "GardenPal is in beta and your feedback shapes it. Tap Feedback at the top of any page, or use Send feedback in Settings, to report a bug or suggest an idea. You can attach a screenshot, and we'll reply by email if you leave your address.",
            "draft": False,
        },
        {
            "version": "2026-11-a",
            "title": "Track the beds and containers in each zone",
            "body": "Open any zone in the Yard tab to see its beds and containers. Record the type, size, sun exposure, soil and amendments for each one, and add dated notes that also show up in the growth log of every plant in that bed.",
            "draft": False,
        },
        {
            "version": "2026-09-a",
            "title": "Garden tips, updated throughout the season",
            "body": "GardenPal now generates personalised tips based on exactly what you're growing — harvest timing, seasonal care, what to do this week.",
            "draft": False,
        },
        {
            "version": "2026-08-b",
            "title": "Mark edible plants done for the season",
            "body": "Tap any edible plant's detail page and toggle \"Done for the season\" to mark it finished. Done plants are dimmed in your list so you can see at a glance what's still growing.",
            "draft": False,
        },
        {
            "version": "2026-08-a",
            "title": "Growing season weather on your home screen",
            "body": "See how your season is tracking — temperature and rainfall vs. your 10-year average, in plain English. Tap Details for a full monthly breakdown. Also appears in your Season Diary export.",
            "draft": False,
        },
        {
            "version": "2026-07-a",
            "title": "Season Diary — your garden in print",
            "body": "Export a beautifully formatted garden diary from Settings. It captures your zones, every edible plant's growth log with photos, and your full ornamentals library — ready to view, share, or print as a PDF.",
            "draft": False,
        },
        {
            "version": "2026-06-f",
            "title": "Fertilization tracking for your whole garden",
            "body": "See in-app alerts when it's time to fertilize and easily log when you're done. Available across your whole garden — turn it on in Settings under 'Help me track my fertilization.'",
            "draft": False,
        },
        {
            "version": "2026-06-e",
            "title": "Your garden assistant, on the home screen",
            "body": "Tap \u201cAsk your garden assistant\u201d to get instant help with your whole garden \u2014 ask care questions, log notes, or make changes hands-free. Try things like \u201cWhen should I fertilize my tomatoes?\u201d or \u201cAdd zucchini to the Front Bed, planted today.\u201d",
        },
        {
            "version": "2026-06-d",
            "title": "Plant suggestions on your home screen",
            "body": "GardenPal now suggests an ornamental plant each time you log in, tailored to your location and existing collection. Tap to see photos, care details, and a one-tap add to your library.",
        },
        {
            "version": "2026-06-c",
            "title": "Ask AI about any ornamental plant",
            "body": "Every ornamental plant detail page now has an Ask AI panel at the bottom. Ask care questions, pruning tips, or anything about the plant — it knows your location and any notes you've logged.",
        },
        {
            "version": "2026-06-b",
            "title": "Edible plants in zones, now AI-assignable",
            "body": "Assign edible plants to a yard zone from any plant's detail page or the Yard tab. The garden assistant can also move plants between zones — try: \"Put my tomatoes in the Front Bed.\"",
        },
        {
            "version": "2026-06-a",
            "title": "Impersonate users (admin)",
            "body": "Admins can now tap View As on any user's profile to see the app exactly as they see it, without logging out.",
            "admin_only": True,
        },
    ]
    WHATS_NEW_VERSION = next(e["version"] for e in WHATS_NEW_CHANGELOG if not e.get("draft"))

    app = Flask(__name__, instance_relative_config=True)
    upload_dir = Path("/tmp/gardenpal/uploads") if os.environ.get("VERCEL") else Path(app.instance_path) / "uploads"
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev"),
        DATABASE_URL=os.environ.get("DATABASE_URL"),
        UPLOAD_FOLDER=str(upload_dir),
        MAX_CONTENT_LENGTH=10 * 1024 * 1024,
        PERMANENT_SESSION_LIFETIME=timedelta(days=90),
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_SAMESITE="Lax",
        _DB_READY=False,
    )

    os.makedirs(upload_dir, exist_ok=True)

    @app.template_filter("media_url")
    def media_url_filter(path):
        if not path:
            return ""
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return url_for("uploads", filename=path)

    @app.template_filter("first_photo")
    def first_photo_filter(photo_urls_json):
        if not photo_urls_json:
            return None
        try:
            urls = json.loads(photo_urls_json)
            return urls[0] if urls else None
        except Exception:
            return None

    @app.template_filter("photos_list")
    def photos_list_filter(photo_urls_json, count=3):
        if not photo_urls_json:
            return []
        try:
            urls = json.loads(photo_urls_json)
            return urls[:count] if urls else []
        except Exception:
            return []

    @app.template_filter("month_day")
    def month_day_filter(date_str):
        if not date_str:
            return ""
        try:
            from datetime import date
            d = date.fromisoformat(str(date_str)[:10])
            return d.strftime("%B %-d")
        except Exception:
            return str(date_str)

    @app.template_filter("full_date")
    def full_date_filter(date_str):
        """'Jun 1, 2026'."""
        try:
            return date.fromisoformat(str(date_str)[:10]).strftime("%b %-d, %Y")
        except Exception:
            return str(date_str or "")

    @app.template_filter("planted_date")
    def planted_date_filter(date_str):
        if not date_str:
            return ""
        try:
            from datetime import date
            d = date.fromisoformat(str(date_str)[:10])
            today = date.today()
            one_year_ago = today.replace(year=today.year - 1)
            if d >= one_year_ago:
                return d.strftime("%b %-d")
            else:
                return d.strftime("%b %Y")
        except Exception:
            return date_str

    @app.template_filter("relative_login")
    def relative_login_filter(dt_str):
        if not dt_str:
            return "never"
        try:
            dt = datetime.fromisoformat(str(dt_str)[:19])
            today = datetime.utcnow().date()
            days = (today - dt.date()).days
            if days <= 0:
                return "today"
            if days == 1:
                return "yesterday"
            if days < 7:
                return f"{days}d ago"
            if days < 14:
                return "last week"
            weeks = days // 7
            if weeks < 5:
                return f"{weeks}w ago"
            return "over a month ago"
        except Exception:
            return str(dt_str)[:10]

    @app.after_request
    def save_ai_usage(response):
        """Store the tokens any Claude call used during this request (admin cost view)."""
        if g.get("_ai_usage"):
            try:
                _flush_ai_usage(get_db())
            except Exception:
                pass
        return response

    @app.after_request
    def set_cache_headers(response):
        if request.path.startswith("/static/"):
            response.cache_control.max_age = 31536000
            response.cache_control.public = True
            response.cache_control.immutable = True
        elif "text/html" in (response.content_type or ""):
            response.cache_control.no_store = True
            response.cache_control.no_cache = True
            response.cache_control.must_revalidate = True
        return response

    _SW_JS = """\
self.addEventListener('install', function() { self.skipWaiting(); });
self.addEventListener('activate', function(e) {
  e.waitUntil(
    caches.keys().then(function(names) {
      return Promise.all(names.map(function(n) { return caches.delete(n); }));
    }).then(function() { return clients.claim(); })
  );
});
// Force navigation requests (HTML page loads) to always go to the network,
// bypassing the iOS PWA disk cache which ignores Cache-Control headers.
// Non-navigate requests (API, static assets) are left to the browser default.
self.addEventListener('fetch', function(e) {
  if (e.request.mode === 'navigate') {
    e.respondWith(fetch(e.request, { cache: 'no-store' }));
  }
});
"""

    @app.route("/sw.js")
    def service_worker():
        resp = make_response(_SW_JS)
        resp.content_type = "application/javascript"
        resp.cache_control.no_store = True
        return resp

    @app.before_request
    def ensure_db_ready():
        if request.endpoint in ("service_worker", "static"):
            return
        if not app.config["_DB_READY"]:
            db_url = app.config.get("DATABASE_URL")
            if not db_url:
                return "<pre>Error: DATABASE_URL environment variable is not set.</pre>", 500
            try:
                init_db()
                app.config["_DB_READY"] = True
            except Exception as exc:
                return f"<pre>Database connection failed:\n{exc}</pre>", 500

    @app.before_request
    def load_logged_in_user():
        user_id = session.get("user_id")
        g.user = None
        g.real_admin = None
        # These skip ensure_db_ready, so right after a deploy the schema may not be updated yet;
        # they never need the user anyway.
        if request.endpoint in ("service_worker", "static"):
            return
        if user_id is not None:
            db = get_db()
            real_user = db.execute("SELECT id, username, api_token, is_admin, photo_id_provider, location, location_confirmed, email, whats_new_seen, fertilization_tracking, pretend_date FROM users WHERE id = ?", (user_id,)).fetchone()
            impersonating_id = session.get("impersonating_id")
            if impersonating_id and real_user and real_user["is_admin"]:
                impersonated = db.execute("SELECT id, username, api_token, is_admin, photo_id_provider, location, location_confirmed, email, whats_new_seen, fertilization_tracking, pretend_date FROM users WHERE id = ?", (impersonating_id,)).fetchone()
                if impersonated:
                    g.real_admin = real_user
                    g.user = impersonated
                else:
                    session.pop("impersonating_id", None)
                    g.user = real_user
            else:
                g.user = real_user
                # Auto-detect location from Vercel headers on first login (no manual override)
                if g.user and not g.user["location"]:
                    detected = _location_from_vercel_headers()
                    if detected:
                        db.execute("UPDATE users SET location = ? WHERE id = ?", (detected, g.user["id"]))
                        db.commit()
                        g.user = db.execute("SELECT id, username, api_token, is_admin, photo_id_provider, location, location_confirmed, email, whats_new_seen, fertilization_tracking, pretend_date FROM users WHERE id = ?", (g.user["id"],)).fetchone()

        # Compute What's New entries now (before render) and immediately mark seen in DB.
        # This prevents the dialog re-appearing on refresh when the client-side dismiss fetch fails.
        g.whats_new_entries = []
        if g.user and not g.real_admin:
            seen = g.user.get("whats_new_seen")
            seen_idx = next(
                (i for i, e in enumerate(WHATS_NEW_CHANGELOG) if e["version"] == seen),
                len(WHATS_NEW_CHANGELOG),
            )
            entries = [e for e in WHATS_NEW_CHANGELOG[:seen_idx] if not e.get("admin_only") and not e.get("draft")][:5]
            if entries:
                g.whats_new_entries = entries
                if seen != WHATS_NEW_VERSION:
                    db = get_db()
                    db.execute("UPDATE users SET whats_new_seen = ? WHERE id = ?", (WHATS_NEW_VERSION, g.user["id"]))
                    db.commit()

    app.jinja_env.globals["TIPS_MAX_AGE_HOURS"] = TIPS_MAX_AGE_HOURS

    @app.context_processor
    def inject_auth_user():
        user = g.get("user")
        real_admin = g.get("real_admin")
        whats_new_entries = g.get("whats_new_entries") or []
        return {
            "current_user": user,
            "show_whats_new": bool(whats_new_entries),
            "whats_new_entries": whats_new_entries,
            "real_admin": real_admin,
            "pretend_date": _pretend_date(),
        }

    @app.route("/auth/signup", methods=["GET", "POST"])
    def signup():
        if g.user:
            return redirect(url_for("dashboard"))

        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            confirm_password = request.form.get("confirm_password", "")
            email = request.form.get("email", "").strip()
            db = get_db()

            email_error = _email_problem(db, email)
            if email_error:
                flash(email_error)
                return render_template("signup.html")
            if len(username) < 3:
                flash("Username must be at least 3 characters.")
                return render_template("signup.html")
            if len(password) < 8:
                flash("Password must be at least 8 characters.")
                return render_template("signup.html")
            if password != confirm_password:
                flash("Passwords do not match.")
                return render_template("signup.html")

            exists = db.execute("SELECT id FROM users WHERE lower(username) = lower(?)", (username,)).fetchone()
            if exists:
                flash("That username is already taken.")
                return render_template("signup.html")

            db.execute(
                "INSERT INTO users (username, password_hash, email, whats_new_seen, created_at) VALUES (?, ?, ?, ?, ?)",
                (username, generate_password_hash(password), email.lower() or None, WHATS_NEW_VERSION, datetime.utcnow().isoformat(timespec="seconds")),
            )
            db.commit()

            user = db.execute("SELECT id, username FROM users WHERE lower(username) = lower(?)", (username,)).fetchone()
            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            db.execute(
                "INSERT INTO login_log (user_id, logged_in_at) VALUES (?, ?)",
                (user["id"], datetime.utcnow().isoformat(timespec="seconds")),
            )
            db.commit()
            return redirect(url_for("dashboard"))

        return render_template("signup.html")

    @app.route("/auth/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("dashboard"))

        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            db = get_db()
            user = db.execute(
                "SELECT id, username, password_hash FROM users WHERE lower(username) = lower(?)",
                (username,),
            ).fetchone()

            if user is None or not check_password_hash(user["password_hash"], password):
                flash("Invalid username or password.")
                return render_template("login.html")

            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            db.execute(
                "INSERT INTO login_log (user_id, logged_in_at) VALUES (?, ?)",
                (user["id"], datetime.utcnow().isoformat(timespec="seconds")),
            )
            db.commit()
            return redirect(url_for("dashboard"))

        return render_template("login.html")

    _EMAIL_RE = __import__("re").compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    _RESET_LINK_HOURS = 1
    _RESETS_PER_HOUR = 3

    def _email_problem(db, email, user_id=None):
        """A message saying why `email` can't be saved, or None if it's fine (blank is fine)."""
        if not email:
            return None
        if len(email) > 254 or not _EMAIL_RE.match(email):
            return "That doesn't look like an email address."
        clash = db.execute(
            "SELECT id FROM users WHERE lower(email) = lower(?) AND id != ?", (email, user_id or 0)
        ).fetchone()
        if clash:
            return "That email address is already used by another account."
        return None

    def _hash_reset_token(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def _external_url(endpoint, **values):
        base = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
        if base:
            return base + url_for(endpoint, **values)
        return url_for(endpoint, _external=True, _scheme="https" if os.environ.get("VERCEL") else None, **values)

    def _valid_reset(db, token):
        if not token or len(token) > 200:
            return None
        return db.execute(
            "SELECT r.id, r.user_id, u.username FROM password_resets r JOIN users u ON u.id = r.user_id"
            " WHERE r.token_hash = ? AND r.used_at IS NULL AND r.expires_at > ?",
            (_hash_reset_token(token), datetime.utcnow().isoformat(timespec="seconds")),
        ).fetchone()

    @app.route("/auth/forgot", methods=["GET", "POST"])
    def forgot_password():
        if g.user:
            return redirect(url_for("tools"))
        if request.method == "GET":
            return render_template("forgot_password.html", sent=False)
        who = request.form.get("who", "").strip()[:254]
        if not who:
            flash("Enter your username or email address.")
            return render_template("forgot_password.html", sent=False)
        db = get_db()
        user = db.execute(
            "SELECT id, username, email FROM users WHERE lower(username) = lower(?) OR lower(email) = lower(?)"
            " ORDER BY CASE WHEN lower(username) = lower(?) THEN 0 ELSE 1 END LIMIT 1",
            (who, who, who),
        ).fetchone()
        now = datetime.utcnow()
        if user:
            recent = db.execute(
                "SELECT COUNT(*) AS n FROM password_resets WHERE user_id = ? AND created_at > ?",
                (user["id"], (now - timedelta(hours=1)).isoformat(timespec="seconds")),
            ).fetchone()["n"]
            sent = False
            if user["email"] and _emailer.user_email_enabled() and recent < _RESETS_PER_HOUR:
                token = secrets.token_urlsafe(32)
                db.execute(
                    "INSERT INTO password_resets (user_id, token_hash, created_at, expires_at) VALUES (?, ?, ?, ?)",
                    (user["id"], _hash_reset_token(token), now.isoformat(timespec="seconds"),
                     (now + timedelta(hours=_RESET_LINK_HOURS)).isoformat(timespec="seconds")),
                )
                db.commit()
                link = _external_url("reset_password", token=token)
                sent = _emailer.send_to_user(
                    user["email"],
                    "Reset your GardenPal password",
                    f"Hi {user['username']},\n\n"
                    f"Use this link to choose a new GardenPal password. It works once, for the next hour:\n\n"
                    f"{link}\n\n"
                    "If you didn't ask for this, ignore this email and your password stays the same.\n",
                )
            logged = db.execute(
                "SELECT COUNT(*) AS n FROM activity_log WHERE user_id = ? AND action LIKE 'password_reset_%'"
                " AND logged_at > ?",
                (user["id"], (now - timedelta(hours=1)).isoformat(timespec="seconds")),
            ).fetchone()["n"]
            if sent:
                outcome = "email sent"
            elif not user["email"]:
                outcome = "no email on account"
            elif not _emailer.user_email_enabled():
                outcome = "email not set up (SMTP_USER and SMTP_PASSWORD aren't set on this deployment)"
            elif recent >= _RESETS_PER_HOUR:
                outcome = "too many requests this hour"
            else:
                outcome = "send failed: " + (_emailer.last_error or "unknown error")
            if logged < _RESETS_PER_HOUR:
                _log_activity(db, user["id"], "password_reset_email" if sent else "password_reset_request",
                              outcome[:300])
                db.commit()
        return render_template("forgot_password.html", sent=True)

    @app.route("/auth/reset/<token>", methods=["GET", "POST"])
    def reset_password(token):
        db = get_db()
        reset = _valid_reset(db, token)
        if reset is None:
            return render_template("reset_password.html", invalid=True), 400
        if request.method == "POST":
            password = request.form.get("password", "")
            if len(password) < 8:
                flash("Password must be at least 8 characters.")
            elif password != request.form.get("confirm_password", ""):
                flash("Passwords do not match.")
            else:
                now = datetime.utcnow().isoformat(timespec="seconds")
                db.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                           (generate_password_hash(password), reset["user_id"]))
                db.execute("UPDATE password_resets SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
                           (now, reset["user_id"]))
                _log_activity(db, reset["user_id"], "password_reset_done", reset["username"])
                db.commit()
                session.clear()
                flash("Password updated. Log in with your new password.")
                return redirect(url_for("login"))
        return render_template("reset_password.html", invalid=False, username=reset["username"])

    @app.route("/admin/clear-reset-log", methods=["POST"])
    @login_required
    def admin_clear_reset_log():
        if not g.user.get("is_admin"):
            return redirect(url_for("tools"))
        db = get_db()
        removed = len(db.execute(
            "DELETE FROM activity_log WHERE action IN"
            " ('password_reset_request', 'password_reset_email', 'password_reset_done') RETURNING id"
        ).fetchall())
        db.commit()
        flash(f"Cleared {removed} password reset {'entry' if removed == 1 else 'entries'}.")
        return redirect(url_for("tools") + "#admin-account-activity")

    @app.route("/admin/pretend-date", methods=["POST"])
    @login_required
    def admin_pretend_date():
        """Let an admin see the app as it will be on another day. Affects only their own requests."""
        me = g.get("real_admin") or g.user
        if not me.get("is_admin"):
            return redirect(url_for("tools"))
        db = get_db()
        back = _safe_from(request.form.get("from")) or (url_for("tools") + "#admin-pretend-date")
        if request.form.get("action") == "off":
            # Start the new-year pop-up afresh, so testing doesn't use up the real one.
            db.execute("UPDATE users SET pretend_date = NULL, diary_prompt = NULL WHERE id = ?", (me["id"],))
            db.commit()
            flash("Back to today's date.")
            return redirect(back)
        value = (request.form.get("pretend_date") or "").strip()
        try:
            day = date.fromisoformat(value)
        except ValueError:
            flash("Pick a date to pretend it is.")
            return redirect(url_for("tools") + "#admin-pretend-date")
        if not (2020 <= day.year <= 2100):
            flash("Pick a date between 2020 and 2100.")
            return redirect(url_for("tools") + "#admin-pretend-date")
        db.execute("UPDATE users SET pretend_date = ?, diary_prompt = NULL WHERE id = ?", (day.isoformat(), me["id"]))
        _log_activity(db, me["id"], "admin_pretend_date", day.isoformat())
        db.commit()
        flash(f"Pretending it's {day.strftime('%-d %B %Y')}. Open Home to see the app as it will be then.")
        return redirect(url_for("tools") + "#admin-pretend-date")

    @app.route("/admin/test-email", methods=["POST"])
    @login_required
    def admin_test_email():
        if not g.user.get("is_admin"):
            return redirect(url_for("tools"))
        if not _emailer.admin_email_enabled():
            flash("Email isn't set up on this deployment: add SMTP_USER and SMTP_PASSWORD in Vercel, then redeploy.")
        elif _emailer.send_to_admin("GardenPal test email",
                                    "This is a test from the GardenPal admin tab. Email is working.\n"):
            flash(f"Test email sent to {_emailer.admin_address()}. Check its inbox (and spam).")
        else:
            flash("Test email failed: " + (_emailer.last_error or "unknown error"))
        return redirect(url_for("tools") + "#admin-account-activity")

    _FEEDBACK_KINDS = {"bug": "Something's broken", "idea": "Idea or request"}
    _FEEDBACK_PER_HOUR = 10

    def _safe_from(path):
        path = (path or "").strip()[:300]
        return path if path.startswith("/") and not path.startswith("//") else ""

    def _device_summary(form):
        parts = []
        mode = form.get("display_mode", "")
        if mode in ("home-screen app", "browser"):
            parts.append(mode)
        viewport = form.get("viewport", "")
        if __import__("re").fullmatch(r"\d{2,5}x\d{2,5}", viewport):
            parts.append(f"screen {viewport}")
        ua = request.headers.get("User-Agent", "")[:300]
        if ua:
            parts.append(ua)
        return " · ".join(parts)

    @app.route("/feedback", methods=["GET", "POST"])
    @login_required
    def feedback():
        db = get_db()
        if request.method == "GET":
            kind = request.args.get("kind", "bug")
            error_id = request.args.get("error", type=int)
            return render_template(
                "feedback.html", kinds=_FEEDBACK_KINDS, sent=False,
                form={"kind": kind if kind in _FEEDBACK_KINDS else "bug",
                      "from": _safe_from(request.args.get("from")),
                      "error": error_id or "",
                      "contact_email": g.user["email"] or ""},
            )
        form = request.form
        kind = form.get("kind", "")
        message = form.get("message", "").strip()
        contact = form.get("contact_email", "").strip()
        page = _safe_from(form.get("from"))
        error_id = form.get("error", type=int)
        state = {"kind": kind, "message": message, "contact_email": contact, "from": page, "error": error_id or ""}
        problem = None
        if kind not in _FEEDBACK_KINDS:
            problem = "Choose whether something's broken or it's an idea."
        elif not message:
            problem = "Tell us what happened or what you'd like."
        elif len(message) > 4000:
            problem = "Please keep it under 4,000 characters."
        elif contact and (len(contact) > 254 or not _EMAIL_RE.match(contact)):
            problem = "That doesn't look like an email address."
        if problem is None:
            recent = db.execute(
                "SELECT COUNT(*) AS n FROM feedback_reports WHERE user_id = ? AND created_at > ?",
                (g.user["id"], (datetime.utcnow() - timedelta(hours=1)).isoformat(timespec="seconds")),
            ).fetchone()["n"]
            if recent >= _FEEDBACK_PER_HOUR:
                flash("That's a lot of feedback in one hour, thank you! Please try again a bit later.")
                return render_template("feedback.html", kinds=_FEEDBACK_KINDS, sent=False, form=state), 429
        screenshot = request.files.get("screenshot")
        screenshot_path = ""
        if problem is None and screenshot and screenshot.filename:
            if not allowed_file(screenshot.filename):
                problem = "The screenshot needs to be a photo (JPG, PNG, HEIC or similar)."
            else:
                screenshot_path = save_upload(screenshot, app.config["UPLOAD_FOLDER"], g.user["id"], "feedback")
        if problem:
            flash(problem)
            return render_template("feedback.html", kinds=_FEEDBACK_KINDS, sent=False, form=state), 400

        device = _device_summary(form)
        now = datetime.utcnow().isoformat(timespec="seconds")
        contact = contact or (g.user["email"] or "")
        row = db.execute(
            "INSERT INTO feedback_reports (user_id, username, contact_email, kind, message, page, device,"
            " screenshot_path, error_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (g.user["id"], g.user["username"], contact or None, kind, message, page or None, device or None,
             screenshot_path or None, error_id, now),
        ).fetchone()
        _log_activity(db, g.user["id"], "feedback_sent", _FEEDBACK_KINDS[kind])
        db.commit()

        screenshot_link = ""
        if screenshot_path:
            screenshot_link = (screenshot_path if screenshot_path.startswith("http")
                               else _external_url("uploads", filename=screenshot_path))
        emailed = _emailer.send_to_admin(
            f"GardenPal {'bug report' if kind == 'bug' else 'idea'} from {g.user['username']}",
            f"{_FEEDBACK_KINDS[kind]}\n"
            f"From: {g.user['username']}" + (f" <{contact}>" if contact else " (no email, so no reply possible)") + "\n"
            f"Page: {page or '(not known)'}\n"
            f"Device: {device or '(not known)'}\n"
            + (f"Error log entry: #{error_id}\n" if error_id else "")
            + (f"Screenshot: {screenshot_link}\n" if screenshot_link else "")
            + f"Sent: {now} UTC\n\n{message}\n\n"
            "Reply to this email to answer them. It's also in the admin tab under Feedback.\n",
            reply_to=contact or None,
        )
        if emailed:
            db.execute("UPDATE feedback_reports SET emailed = 1 WHERE id = ?", (row["id"],))
            db.commit()
        return render_template("feedback.html", kinds=_FEEDBACK_KINDS, sent=True, form=state, kind=kind)

    @app.route("/settings/email", methods=["POST"])
    @login_required
    def set_email():
        email = request.form.get("email", "").strip()
        db = get_db()
        problem = _email_problem(db, email, g.user["id"])
        if problem:
            flash(problem)
        else:
            db.execute("UPDATE users SET email = ? WHERE id = ?", (email.lower() or None, g.user["id"]))
            db.commit()
            flash("Email saved." if email else "Email removed.")
        return redirect(url_for("tools"))

    _PRIVACY_KINDS = {
        "question": "Question",
        "export": "Send me a copy of my data",
        "delete": "Delete my account and data",
    }

    @app.route("/privacy", methods=["GET", "POST"])
    def privacy():
        if request.method == "GET":
            return render_template("privacy.html", kinds=_PRIVACY_KINDS, sent=False)
        kind = request.form.get("kind", "question")
        message = request.form.get("message", "").strip()
        contact = request.form.get("contact_email", "").strip()
        user = g.get("user")
        if user and not contact:
            contact = user["email"] or ""
        error = None
        if kind not in _PRIVACY_KINDS:
            error = "Choose what you'd like to ask."
        elif not message and kind == "question":
            error = "Write your question."
        elif len(message) > 4000:
            error = "Please keep the message under 4,000 characters."
        elif contact and (len(contact) > 254 or not _EMAIL_RE.match(contact)):
            error = "That doesn't look like an email address."
        elif not user and not contact:
            error = "Add an email address so we can reply."
        if error:
            flash(error)
            return render_template("privacy.html", kinds=_PRIVACY_KINDS, sent=False,
                                   form={"kind": kind, "message": message, "contact_email": contact}), 400
        db = get_db()
        now = datetime.utcnow().isoformat(timespec="seconds")
        ip_hash = _client_ip_hash()
        recent = db.execute(
            "SELECT COUNT(*) AS n FROM privacy_requests WHERE (user_id = ? OR (user_id IS NULL AND ip_hash = ?))"
            " AND created_at > ?",
            (user["id"] if user else 0, ip_hash, (datetime.utcnow() - timedelta(hours=1)).isoformat(timespec="seconds")),
        ).fetchone()["n"]
        if recent >= 5:
            flash("Too many requests in the last hour. Please try again later.")
            return render_template("privacy.html", kinds=_PRIVACY_KINDS, sent=False), 429
        username = user["username"] if user else None
        row = db.execute(
            "INSERT INTO privacy_requests (user_id, username, contact_email, kind, message, created_at, ip_hash)"
            " VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (user["id"] if user else None, username, contact or None, kind, message, now, ip_hash),
        ).fetchone()
        if user:
            _log_activity(db, user["id"], "privacy_request", _PRIVACY_KINDS[kind])
        db.commit()
        emailed = _emailer.send_to_admin(
            f"GardenPal privacy request: {_PRIVACY_KINDS[kind]}",
            f"From: {username or '(not signed in)'}\n"
            f"Reply to: {contact or '(no email given)'}\n"
            f"Request: {_PRIVACY_KINDS[kind]}\n"
            f"Sent: {now} UTC\n\n"
            f"{message or '(no message)'}\n\n"
            "It's also listed in the admin tab under Privacy requests.\n",
            reply_to=contact or None,
        )
        if emailed:
            db.execute("UPDATE privacy_requests SET emailed = 1 WHERE id = ?", (row["id"],))
            db.commit()
        return render_template("privacy.html", kinds=_PRIVACY_KINDS, sent=True)

    def _client_ip_hash():
        ip = (request.headers.get("X-Forwarded-For", "") or request.remote_addr or "").split(",")[0].strip()
        return hashlib.sha256((app.config["SECRET_KEY"] + ip).encode()).hexdigest()[:24]

    @app.route("/whats-new/dismiss", methods=["POST"])
    @login_required
    def whats_new_dismiss():
        get_db().execute(
            "UPDATE users SET whats_new_seen = ? WHERE id = ?",
            (WHATS_NEW_VERSION, g.user["id"]),
        )
        get_db().commit()
        return ("", 204)

    @app.route("/auth/logout", methods=["POST"])
    def logout():
        session.clear()
        flash("You have been logged out.")
        return redirect(url_for("login"))

    @app.route("/")
    @login_required
    def dashboard():
        db = get_db()
        user_id = g.user["id"]
        ids = _shared_user_ids(db, user_id)
        ph, id_args = _in_ids(ids)
        idea_count = db.execute(f"SELECT COUNT(*) AS count FROM plants WHERE user_id IN {ph}", id_args).fetchone()["count"]
        zone_count = db.execute(
            f"SELECT COUNT(*) AS count FROM yard_zones WHERE user_id IN {ph}",
            id_args,
        ).fetchone()["count"]
        yard_plant_count = db.execute(
            f"SELECT COUNT(*) AS count FROM yard_plants WHERE user_id IN {ph}",
            id_args,
        ).fetchone()["count"]
        garden_count = db.execute(
            f"SELECT COUNT(*) AS count FROM garden_entries WHERE user_id IN {ph}",
            id_args,
        ).fetchone()["count"]

        today = _local_today()
        fert_alerts = []
        ff_fert = _feature_fertilization(g.user)
        if ff_fert:
            deadline = _local_date_plus(3)
            user_location = g.user.get("location", "")

            # --- Edible candidates ---
            edible_candidates = db.execute(
                f"SELECT id, plant_name AS name, variety, next_fertilization_date, planned_fertilization_date,"
                f" last_fertilized_date, last_fertilizer_type, next_fertilization_note, never_fertilize,"
                f" next_fertilization_generated_at,"
                f" fertilization_cutoff_date, fertilization_frequency_days"
                f" FROM garden_entries WHERE user_id IN {ph}"
                f" AND (never_fertilize IS NULL OR never_fertilize = 0)"
                f" AND (next_fertilization_not_needed IS NULL OR next_fertilization_not_needed = 0)"
                f" AND next_fertilization_date IS NOT NULL"
                f" AND COALESCE(planned_fertilization_date, next_fertilization_date) <= ?",
                id_args + [deadline],
            ).fetchall()
            # Batch-fetch the latest fertilization photo per candidate (one query vs N).
            _cand_ids = [r["id"] for r in edible_candidates]
            _fert_photo_map = {}
            if _cand_ids:
                _id_ph = "(" + ",".join(["?"] * len(_cand_ids)) + ")"
                for _row in db.execute(
                    f"SELECT DISTINCT ON (entry_id) entry_id,"
                    f" COALESCE(fertilization_date, photo_date) AS fert_date, fertilizer_type"
                    f" FROM garden_photos WHERE entry_id IN {_id_ph} AND is_fertilization = 1"
                    f" ORDER BY entry_id, COALESCE(fertilization_date, photo_date) DESC NULLS LAST, created_at DESC",
                    _cand_ids,
                ).fetchall():
                    _fert_photo_map[_row["entry_id"]] = _row

            for r in edible_candidates:
                # Use stored data only — stale suggestions are refreshed on the detail page visit,
                # not here, to avoid blocking the dashboard with synchronous Claude API calls.
                last_fert_photo_row = _fert_photo_map.get(r["id"])
                last_fert_explicit = r["last_fertilized_date"] or None
                photo_fert_date = (last_fert_photo_row["fert_date"] or None) if last_fert_photo_row else None
                if last_fert_explicit and (not photo_fert_date or last_fert_explicit >= photo_fert_date):
                    effective_last_fert = last_fert_explicit
                    effective_fert_type = r["last_fertilizer_type"]
                elif photo_fert_date:
                    effective_last_fert = photo_fert_date
                    effective_fert_type = last_fert_photo_row["fertilizer_type"]
                else:
                    effective_last_fert = None
                    effective_fert_type = None
                planned = r["planned_fertilization_date"]
                planned_stale = _is_planned_stale_fn(planned, effective_last_fert)
                eff = _resolve_eff_fert_date(planned, r["next_fertilization_date"], effective_last_fert)
                if not eff or eff > deadline:
                    continue
                cutoff = r["fertilization_cutoff_date"]
                if cutoff and today > cutoff:
                    continue
                gen_at = r["next_fertilization_generated_at"]
                stale_threshold = _local_date_plus(-7)
                gen_fresh = bool(gen_at and gen_at[:10] >= stale_threshold)
                if eff < today and not (planned and not planned_stale) and not gen_fresh:
                    continue
                fert_alerts.append({
                    "kind": "edible", "id": r["id"], "name": r["name"],
                    "variety": r["variety"] or None,
                    "date": eff, "overdue": eff < today,
                    "last_fertilized_date": effective_last_fert,
                    "last_fertilizer_type": effective_fert_type,
                    "next_fertilization_note": r["next_fertilization_note"],
                    "planned_date": r["planned_fertilization_date"],
                    "never": bool(r["never_fertilize"]),
                })

            # --- Ornamental candidates ---
            ornamental_candidates = db.execute(
                f"SELECT id, name, next_fertilization_date, planned_fertilization_date,"
                f" last_fertilized_date, last_fertilizer_type, next_fertilization_note, never_fertilize,"
                f" fertilization_cutoff_date"
                f" FROM plants WHERE user_id IN {ph}"
                f" AND (never_fertilize IS NULL OR never_fertilize = 0)"
                f" AND (next_fertilization_not_needed IS NULL OR next_fertilization_not_needed = 0)"
                f" AND next_fertilization_date IS NOT NULL"
                f" AND COALESCE(planned_fertilization_date, next_fertilization_date) <= ?"
                f" AND lower(name) IN (SELECT lower(plant_name) FROM yard_plants WHERE user_id IN {ph})",
                id_args + [deadline] + id_args,
            ).fetchall()
            for r in ornamental_candidates:
                # Use stored data only — detail page handles stale regeneration on visit.
                eff = _resolve_eff_fert_date(r["planned_fertilization_date"], r["next_fertilization_date"], r["last_fertilized_date"])
                if not eff or eff > deadline:
                    continue
                cutoff = r["fertilization_cutoff_date"]
                if cutoff and today > cutoff:
                    continue
                fert_alerts.append({
                    "kind": "ornamental", "id": r["id"], "name": r["name"],
                    "date": eff, "overdue": eff < today,
                    "last_fertilized_date": r["last_fertilized_date"],
                    "last_fertilizer_type": r["last_fertilizer_type"],
                    "next_fertilization_note": r["next_fertilization_note"],
                    "planned_date": r["planned_fertilization_date"],
                    "never": bool(r["never_fertilize"]),
                })

            fert_alerts.sort(key=lambda x: (0, x["name"].lower()) if x["overdue"] else (1, x["date"], x["name"].lower()))

        watering_alerts = []
        ff_water = _feature_watering(g.user)
        if ff_water:
            water_today = today
            water_deadline = _local_date_plus(1)
            water_edible_rows = db.execute(
                f"SELECT id, plant_name AS name, last_watered_date, next_watering_date,"
                f" watering_note, watering_frequency_days"
                f" FROM garden_entries WHERE user_id IN {ph}"
                f" AND (never_water IS NULL OR never_water = 0)"
                f" AND watering_frequency_days IS NOT NULL"
                f" AND next_watering_date IS NOT NULL"
                f" AND next_watering_date <= ?",
                id_args + [water_deadline],
            ).fetchall()
            for r in water_edible_rows:
                watering_alerts.append({
                    "kind": "edible", "id": r["id"], "name": r["name"],
                    "date": r["next_watering_date"],
                    "overdue": r["next_watering_date"] < water_today,
                    "last_watered_date": r["last_watered_date"],
                    "watering_note": r["watering_note"],
                    "frequency_days": r["watering_frequency_days"],
                })
            water_ornamental_rows = db.execute(
                f"SELECT id, name, last_watered_date, next_watering_date,"
                f" watering_note, watering_frequency_days"
                f" FROM plants WHERE user_id IN {ph}"
                f" AND (never_water IS NULL OR never_water = 0)"
                f" AND watering_frequency_days IS NOT NULL"
                f" AND next_watering_date IS NOT NULL"
                f" AND next_watering_date <= ?"
                f" AND lower(name) IN (SELECT lower(plant_name) FROM yard_plants WHERE user_id IN {ph})",
                id_args + [water_deadline] + id_args,
            ).fetchall()
            for r in water_ornamental_rows:
                watering_alerts.append({
                    "kind": "ornamental", "id": r["id"], "name": r["name"],
                    "date": r["next_watering_date"],
                    "overdue": r["next_watering_date"] < water_today,
                    "last_watered_date": r["last_watered_date"],
                    "watering_note": r["watering_note"],
                    "frequency_days": r["watering_frequency_days"],
                })
            watering_alerts.sort(key=lambda x: (0, x["name"].lower()) if x["overdue"] else (1, x["date"], x["name"].lower()))

        return render_template(
            "dashboard.html",
            idea_count=idea_count,
            zone_count=zone_count,
            yard_plant_count=yard_plant_count,
            garden_count=garden_count,
            feature_home_assistant=_feature_home_assistant(g.user),
            ff_fert=ff_fert,
            fert_alerts=fert_alerts,
            ff_water=ff_water,
            watering_alerts=watering_alerts,
            ff_weather=True,
            today=today,
            diary_prompt_year=_diary_prompt_due(db, user_id, ids, today),
            wrapup=_wrapup_due(db, user_id, ids, today),
        )

    @app.route("/weather/data")
    @login_required
    def weather_data():
        try:
            return _weather_data_inner()
        except Exception as exc:
            import traceback
            return jsonify(error="server_error", detail=traceback.format_exc()[-500:]), 500

    def _weather_data_inner():
        user_id = g.user["id"]
        location_str = (g.user.get("location") or "").strip()
        db = get_db()
        return jsonify(_weather_payload(db, user_id, location_str))

    @app.route("/fert-never", methods=["POST"])
    @login_required
    def fert_never():
        kind = request.form.get("kind", "")
        item_id = request.form.get("id", "")
        if not item_id.isdigit():
            return redirect(url_for("dashboard"))
        item_id = int(item_id)
        db = get_db()
        user_id = g.user["id"]
        ids = _shared_user_ids(db, user_id)
        ph, id_args = _in_ids(ids)
        if kind == "edible":
            db.execute(
                f"UPDATE garden_entries SET never_fertilize = 1, planned_fertilization_date = NULL,"
                f" next_fertilization_date = NULL, next_fertilization_note = NULL,"
                f" next_fertilization_generated_at = NULL"
                f" WHERE id = ? AND user_id IN {ph}",
                [item_id] + id_args,
            )
        elif kind == "ornamental":
            db.execute(
                f"UPDATE plants SET never_fertilize = 1, planned_fertilization_date = NULL,"
                f" next_fertilization_date = NULL, next_fertilization_note = NULL,"
                f" next_fertilization_generated_at = NULL"
                f" WHERE id = ? AND user_id IN {ph}",
                [item_id] + id_args,
            )
        db.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": True})
        return redirect(url_for("dashboard"))

    @app.route("/ideas")
    @login_required
    def ideas_index():
        db = get_db()
        user_id = g.user["id"]
        ids = _shared_user_ids(db, user_id)
        ph, id_args = _in_ids(ids)
        shared_names = _shared_user_names(db, user_id)
        q = request.args.get("q", "").strip()
        sun = request.args.get("sun", "").strip()
        lifecycle = request.args.get("lifecycle", "").strip()
        evergreen = request.args.get("evergreen", "").strip()
        plant_form = request.args.get("plant_form", "").strip()
        height_category = request.args.get("height_category", "").strip()
        water_needs = request.args.get("water_needs", "").strip()
        category_id = request.args.get("category", "").strip()
        tag_id = request.args.get("tag", "").strip()

        query = f"""
            SELECT p.*
            FROM plants p
            WHERE p.user_id IN {ph}
        """
        params = list(id_args)

        if q:
            query += " AND (p.name LIKE ? OR p.notes LIKE ? OR p.source_note LIKE ?)"
            like_q = f"%{q}%"
            params.extend([like_q, like_q, like_q])
        if sun:
            query += " AND p.sun_exposure = ?"
            params.append(sun)
        if lifecycle:
            query += " AND p.lifecycle = ?"
            params.append(lifecycle)
        if evergreen:
            query += " AND p.evergreen_status = ?"
            params.append(evergreen)
        if plant_form:
            query += " AND p.plant_form = ?"
            params.append(plant_form)
        if height_category:
            query += " AND p.height_category = ?"
            params.append(height_category)
        if water_needs:
            if water_needs == "average":
                query += " AND lower(p.water_needs) IN ('average', 'moderate', 'medium', 'regular')"
            elif water_needs == "minimal":
                query += " AND lower(p.water_needs) IN ('minimal', 'low', 'drought tolerant', 'drought-tolerant', 'xeric', 'dry')"
            elif water_needs == "frequent":
                query += " AND lower(p.water_needs) IN ('frequent', 'high', 'moist', 'wet')"
            else:
                query += " AND lower(p.water_needs) = lower(?)"
                params.append(water_needs)
        if category_id:
            query += " AND EXISTS (SELECT 1 FROM plant_categories WHERE plant_id = p.id AND category_id = ?)"
            params.append(category_id)
        query += " ORDER BY p.created_at DESC"
        plants = db.execute(query, params).fetchall()

        # Build tags map: plant_id → list of tag dicts
        tags_map = {}
        if plants:
            plant_ids = [p["id"] for p in plants]
            placeholders = ",".join("?" * len(plant_ids))
            tag_rows = db.execute(
                f"SELECT pt.plant_id, t.id, t.name, t.color FROM plant_tags pt JOIN tags t ON t.id = pt.tag_id WHERE pt.plant_id IN ({placeholders}) ORDER BY t.name ASC",
                plant_ids,
            ).fetchall()
            for row in tag_rows:
                pid = row["plant_id"]
                if pid not in tags_map:
                    tags_map[pid] = []
                tags_map[pid].append({"id": row["id"], "name": row["name"], "color": row["color"]})

        # Tags that exist on any visible plant (for filter bar)
        user_tags = [
            {"id": t["id"], "name": t["name"], "color": t["color"]}
            for t in db.execute(
                f"""
                SELECT DISTINCT t.id, t.name, t.color
                FROM tags t
                JOIN plant_tags pt ON pt.tag_id = t.id
                JOIN plants p ON p.id = pt.plant_id
                WHERE p.user_id IN {ph}
                ORDER BY t.name ASC
                """,
                id_args,
            ).fetchall()
        ]

        categories = db.execute(
            f"""
            SELECT DISTINCT c.*
            FROM categories c
            JOIN plant_categories pc ON c.id = pc.category_id
            JOIN plants p ON p.id = pc.plant_id
            WHERE p.user_id IN {ph}
            ORDER BY c.name ASC
            """,
            id_args,
        ).fetchall()
        _today_str = _local_today()
        _fert_deadline = _local_date_plus(3)
        _water_deadline = _local_date_plus(1)
        zoned_plant_names = set()
        if plants:
            _zoned = db.execute(
                f"SELECT DISTINCT lower(plant_name) AS pn FROM yard_plants WHERE user_id IN {ph}",
                list(id_args),
            ).fetchall()
            zoned_plant_names = {r["pn"] for r in _zoned}
        _fert_pill_map = {}
        if _feature_fertilization(g.user):
            for _p in plants:
                _fert_pill_map[_p["id"]] = _fert_pill_date(_p, _today_str)
        return render_template(
            "ideas_index.html",
            plants=plants,
            tags_map=tags_map,
            user_tags=user_tags,
            categories=categories,
            shared_names=shared_names,
            active_filters={"q": q, "sun": sun, "lifecycle": lifecycle, "evergreen": evergreen, "plant_form": plant_form, "height_category": height_category, "water_needs": water_needs, "category": category_id, "tag": tag_id},
            today=_today_str,
            fert_deadline=_fert_deadline,
            fert_pill_map=_fert_pill_map,
            ff_fert=_feature_fertilization(g.user),
            water_deadline=_water_deadline,
            ff_water=_feature_watering(g.user),
            zoned_plant_names=zoned_plant_names,
        )

    @app.route("/ideas/new", methods=["GET", "POST"])
    @login_required
    def new_idea():
        db = get_db()
        user_id = g.user["id"]
        _lib_rows = db.execute(
            "SELECT DISTINCT name, scientific_name FROM plants WHERE user_id = ? ORDER BY name ASC",
            (user_id,),
        ).fetchall()
        plant_names    = [r["name"] for r in _lib_rows]
        library_plants = [{"name": r["name"], "sci": r["scientific_name"] or ""} for r in _lib_rows]

        form_values = {
            "name": "",
            "scientific_name": "",
            "lookup_query": "",
            "source_type": "world",
            "source_note": "",
            "image_url": "",
            "size_info": "",
            "flowering_schedule": "",
            "sun_exposure": "",
            "lifecycle": "",
            "notes": "",
            "lookup_status": "not-started",
            "pnw_native": None,
            "photo_urls": "",
            "evergreen_status": "",
            "plant_form": "",
            "height_category": "",
            "description": "",
            "water_needs": "",
            "deadheading": "",
            "deer_resistant": "",
            "active_mode": "name",
            "photo_id_suggestions": "",
        }

        # ?mock_id=Plant+Name — skip plant ID API, pre-fill suggestion for testing photo loading
        mock_id = request.args.get("mock_id", "").strip()
        if mock_id:
            form_values["photo_id_suggestions"] = json.dumps([
                {"common_name": mock_id, "scientific_name": mock_id, "confidence": "mock"}
            ])
            form_values["active_mode"] = "photo"

        if request.method == "POST":
            form_action = request.form.get("form_action", "save")
            pnw_raw = request.form.get("pnw_native", "")
            form_values = {
                "name": request.form.get("name", "").strip() or (
                    request.form.get("label_plant_name", "").strip()
                    if request.form.get("active_mode") == "label" else ""
                ),
                "scientific_name": request.form.get("scientific_name", "").strip(),
                "lookup_query": request.form.get("lookup_query", "").strip(),
                "source_type": request.form.get("source_type", "world").strip(),
                "source_note": request.form.get("source_note", "").strip(),
                "image_url": request.form.get("image_url", "").strip(),
                "size_info": request.form.get("size_info", "").strip(),
                "flowering_schedule": request.form.get("flowering_schedule", "").strip(),
                "sun_exposure": request.form.get("sun_exposure", "").strip(),
                "lifecycle": request.form.get("lifecycle", "").strip(),
                "notes": request.form.get("notes", "").strip(),
                "lookup_status": request.form.get("lookup_status", "not-started").strip(),
                "pnw_native": True if pnw_raw == "1" else (False if pnw_raw == "0" else None),
                "photo_urls": request.form.get("photo_urls", "").strip(),
                "evergreen_status": request.form.get("evergreen_status", "").strip(),
                "plant_form": request.form.get("plant_form", "").strip(),
                "height_category": request.form.get("height_category", "").strip(),
                "description": request.form.get("description", "").strip(),
                "water_needs": request.form.get("water_needs", "").strip(),
                "deadheading": request.form.get("deadheading", "").strip(),
                "deer_resistant": request.form.get("deer_resistant", "").strip(),
                "active_mode": request.form.get("active_mode", "name").strip(),
                "pre_uploaded_image_path": request.form.get("pre_uploaded_image_path", "").strip(),
                "photo_id_suggestions": request.form.get("photo_id_suggestions", "").strip(),
            }

            if form_action == "autofill_name":
                details, error = lookup_plant_details(form_values["lookup_query"] or form_values["name"], location=g.user.get("location"))
                if error:
                    flash(error)
                else:
                    apply_lookup_to_form(form_values, details, use_common_name=True)
                    flash("Plant details autofilled.")
                return render_template("idea_new.html", form_values=form_values, plant_names=plant_names, library_plants=library_plants)

            if form_action == "autofill_label":
                text, error = extract_text_from_image(request.files.get("label_photo"))
                if error:
                    flash(error)
                else:
                    guessed = infer_query_from_text(text)
                    if guessed:
                        if not form_values["name"]:
                            form_values["name"] = guessed
                        form_values["lookup_query"] = guessed
                        form_values["active_mode"] = "name"
                        flash(f"Label read: \"{guessed}\" — review the name then save.")
                    else:
                        flash("Could not extract a plant name from that label.")
                return render_template("idea_new.html", form_values=form_values, plant_names=plant_names, library_plants=library_plants)

            if form_action == "autofill_photo":
                photo_file = request.files.get("photo")
                if not photo_file or not photo_file.filename:
                    flash("Please choose a photo first.")
                    return render_template("idea_new.html", form_values=form_values, plant_names=plant_names, library_plants=library_plants)
                suggestions, error = identify_plant_from_image(photo_file, provider=g.user.get("photo_id_provider") or "plantid", location=g.user.get("location"))
                if error:
                    flash(error)
                elif suggestions:
                    top = suggestions[0]
                    if top.get("common_name") and not form_values["name"]:
                        form_values["name"] = top["common_name"]
                    if top.get("scientific_name"):
                        form_values["scientific_name"] = top["scientific_name"]
                        form_values["lookup_query"] = top["scientific_name"]
                    form_values["photo_id_suggestions"] = json.dumps(suggestions)
                    details, lookup_error = lookup_plant_details(form_values["lookup_query"] or form_values["name"], location=g.user.get("location"))
                    if not lookup_error:
                        apply_lookup_to_form(form_values, details, use_common_name=not form_values["name"])
                # Save photo now so it survives the round-trip (identify already seeked stream back to 0)
                if not form_values["pre_uploaded_image_path"]:
                    saved_path = save_upload(photo_file, app.config["UPLOAD_FOLDER"], user_id, "idea")
                    if saved_path:
                        form_values["pre_uploaded_image_path"] = saved_path
                form_values["image_url"] = ""  # keep user's own photo, not API images
                return render_template("idea_new.html", form_values=form_values, plant_names=plant_names, library_plants=library_plants)

            if not form_values["name"]:
                flash("Plant name is required.")
                return render_template("idea_new.html", form_values=form_values, plant_names=plant_names, library_plants=library_plants)

            # Auto-fill details on save if not already done via an explicit autofill action
            if form_values["lookup_status"] != "draft":
                details, lookup_err = lookup_plant_details(form_values["lookup_query"] or form_values["name"], location=g.user.get("location"))
                if details:
                    apply_lookup_to_form(form_values, details, use_common_name=False)
                elif lookup_err:
                    flash(f"Plant details could not be fetched: {lookup_err}")

            image_path = save_upload(request.files.get("photo"), app.config["UPLOAD_FOLDER"], user_id, "idea")
            if not image_path:
                image_path = form_values.get("pre_uploaded_image_path", "")
            label_photo_path = save_upload(
                request.files.get("label_photo"),
                app.config["UPLOAD_FOLDER"],
                user_id,
                "label",
            )
            plant_id = db.execute(
                """
                INSERT INTO plants
                (user_id, name, scientific_name, lookup_query, source_type, source_note, image_path, label_photo_path,
                 image_url, size_info, flowering_schedule, sun_exposure, lifecycle, lookup_status, notes, pnw_native, photo_urls, evergreen_status, plant_form, height_category, description, water_needs, deadheading, deer_resistant, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (
                    user_id,
                    form_values["name"],
                    form_values["scientific_name"],
                    form_values["lookup_query"],
                    form_values["source_type"],
                    form_values["source_note"],
                    image_path,
                    label_photo_path,
                    form_values["image_url"],
                    form_values["size_info"],
                    form_values["flowering_schedule"],
                    form_values["sun_exposure"],
                    form_values["lifecycle"],
                    form_values["lookup_status"],
                    form_values["notes"],
                    1 if form_values["pnw_native"] is True else (0 if form_values["pnw_native"] is False else None),
                    form_values["photo_urls"] or None,
                    form_values["evergreen_status"] or None,
                    form_values["plant_form"] or None,
                    form_values["height_category"] or None,
                    form_values["description"] or None,
                    form_values["water_needs"] or None,
                    form_values["deadheading"] or None,
                    form_values["deer_resistant"] or None,
                    datetime.utcnow().isoformat(timespec="seconds"),
                ),
            ).fetchone()["id"]

            tag_names_raw = request.form.get("tag_names", "").strip()
            if tag_names_raw:
                for tn in [t.strip() for t in tag_names_raw.split(",") if t.strip()]:
                    tn = tn[:50]
                    color = tag_color_for(tn)
                    et = db.execute(
                        "SELECT id, name FROM tags WHERE user_id = ? AND lower(name) = lower(?)",
                        (user_id, tn),
                    ).fetchone()
                    if et:
                        tid = et["id"]
                    else:
                        tid = db.execute(
                            "INSERT INTO tags (user_id, name, color) VALUES (?, ?, ?) RETURNING id",
                            (user_id, tn, color),
                        ).fetchone()["id"]
                    db.execute(
                        "INSERT INTO plant_tags (plant_id, tag_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
                        (plant_id, tid),
                    )
            _add_method = form_values.get("active_mode", "name") or "name"
            _log_activity(db, user_id, f"plant_added_{_add_method}", form_values["name"])
            db.commit()
            flash("Plant idea added.")
            return redirect(url_for("idea_detail", plant_id=plant_id))

        return render_template("idea_new.html", form_values=form_values, plant_names=plant_names, library_plants=library_plants)

    @app.route("/ideas/<int:plant_id>")
    @login_required
    def idea_detail(plant_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        plant = db.execute(f"SELECT * FROM plants WHERE id = ? AND user_id IN {ph}", (plant_id, *id_args)).fetchone()
        if plant is None:
            flash("Plant was not found.")
            return redirect(url_for("ideas_index"))
        is_owner = plant["user_id"] in ids

        zone_id = request.args.get("zone_id", type=int)
        yard_plant_id = request.args.get("yard_plant_id", type=int)
        zone = None
        if zone_id:
            zone = db.execute(
                f"SELECT id, name FROM yard_zones WHERE id = ? AND user_id IN {ph}",
                (zone_id, *id_args),
            ).fetchone()

        categories = db.execute(
            """
            SELECT c.*
            FROM categories c
            JOIN plant_categories pc ON c.id = pc.category_id
            WHERE pc.plant_id = ?
            ORDER BY c.name ASC
            """,
            (plant_id,),
        ).fetchall()
        plant_tags = [
            {"id": t["id"], "name": t["name"], "color": t["color"]}
            for t in db.execute(
                """
                SELECT t.id, t.name, t.color
                FROM tags t JOIN plant_tags pt ON pt.tag_id = t.id
                WHERE pt.plant_id = ?
                ORDER BY t.name ASC
                """,
                (plant_id,),
            ).fetchall()
        ]
        user_tags = [
            {"id": t["id"], "name": t["name"], "color": t["color"]}
            for t in db.execute(
                "SELECT id, name, color FROM tags WHERE user_id = ? ORDER BY name ASC",
                (g.user["id"],),
            ).fetchall()
        ]
        all_zones = db.execute(
            f"SELECT id, name FROM yard_zones WHERE user_id IN {ph} ORDER BY name ASC",
            id_args,
        ).fetchall()
        shared_names = _shared_user_names(db, g.user["id"])
        pz_rows = db.execute(
            f"""
            SELECT yp.id, yp.bed_id, z.id AS zone_id, z.name AS zone_name, b.name AS bed_name
            FROM yard_plants yp
            JOIN yard_zones z ON z.id = yp.zone_id
            LEFT JOIN yard_beds b ON b.id = yp.bed_id
            WHERE yp.user_id IN {ph} AND lower(yp.plant_name) = lower(?)
            ORDER BY z.name ASC
            """,
            (*id_args, plant["name"]),
        ).fetchall()
        plant_zones = [{"id": r["id"], "zone_id": r["zone_id"], "zone_name": r["zone_name"], "yard_notes": [],
                        "bed_id": r["bed_id"], "bed_name": r["bed_name"], "beds": []} for r in pz_rows]
        if plant_zones:
            ph2, pz_id_args = _in_ids([pz["id"] for pz in plant_zones])
            note_rows = db.execute(
                f"SELECT * FROM yard_plant_notes WHERE yard_plant_id IN {ph2} ORDER BY note_date DESC NULLS LAST, created_at DESC",
                pz_id_args,
            ).fetchall()
            notes_by_pz: dict = {}
            for n in note_rows:
                notes_by_pz.setdefault(n["yard_plant_id"], []).append(n)
            beds_by_zone = _zone_beds_by_zone(db, {pz["zone_id"] for pz in plant_zones})
            for pz in plant_zones:
                notes = [dict(n, is_bed_note=False) for n in notes_by_pz.get(pz["id"], [])]
                if pz["bed_id"]:
                    for bn in _bed_notes_for_log(db, {"id": pz["bed_id"], "name": pz["bed_name"]}):
                        notes.append({"note_date": bn["date"], "notes": bn["notes"], "is_bed_note": True,
                                      "bed_id": bn["bed_id"], "bed_name": bn["bed_name"]})
                notes.sort(key=lambda n: n.get("note_date") or "", reverse=True)
                pz["yard_notes"] = notes
                pz["beds"] = beds_by_zone.get(str(pz["zone_id"]), [])
        today = _local_today()

        ff_fert = _feature_fertilization(g.user)
        last_fertilized = None
        next_fertilization = None
        fert_deadline = _local_date_plus(3)
        if ff_fert:
            last_fert_date = plant["last_fertilized_date"] if plant.get("last_fertilized_date") else None
            last_fertilized = {"date": last_fert_date, "type": plant.get("last_fertilizer_type")}
            never = bool(plant.get("never_fertilize"))
            if not never:
                gen_at = plant.get("next_fertilization_generated_at") or None
                needs_regen = (
                    not gen_at
                    or (last_fert_date and last_fert_date > gen_at[:10])
                    or (plant.get("next_fertilization_date") and plant["next_fertilization_date"] < today)
                    or (gen_at and gen_at[:10] < _local_date_plus(-7))
                    or (plant.get("next_fertilization_not_needed") and gen_at and gen_at[:10] < today)
                )
                if needs_regen:
                    fert_allowed, _ = _check_api_rate(db, g.user["id"], "fertilization")
                    if fert_allowed:
                        user_location = g.user.get("location", "")
                        _suggest_next_fertilization_ornamental(db, plant, user_location, last_fert_date)
                        plant = db.execute(
                            f"SELECT * FROM plants WHERE id = ? AND user_id IN {ph}",
                            (plant_id, *id_args),
                        ).fetchone()
                next_fertilization = {
                    "date": plant.get("next_fertilization_date"),
                    "note": plant.get("next_fertilization_note"),
                    "planned_date": plant.get("planned_fertilization_date"),
                    "never": False,
                    "not_needed": bool(plant.get("next_fertilization_not_needed")),
                }
            else:
                next_fertilization = {"date": None, "note": None, "planned_date": None, "never": True, "not_needed": False}

        ff_water = _feature_watering(g.user)
        last_watered = None
        next_watering = None
        water_deadline = _local_date_plus(1)
        if ff_water and plant_zones:
            last_watered_date = plant.get("last_watered_date") or None
            last_watered = {"date": last_watered_date}
            if plant.get("never_water"):
                next_watering = {"date": None, "note": None, "frequency_days": None, "never": True}
            else:
                needs_regen = not plant.get("watering_generated_at")
                if needs_regen:
                    water_allowed, _ = _check_api_rate(db, g.user["id"], "watering")
                    if water_allowed:
                        _suggest_watering_frequency_ornamental(db, plant, g.user.get("location", ""), last_watered_date)
                        plant = db.execute(f"SELECT * FROM plants WHERE id = ? AND user_id IN {ph}", (plant_id, *id_args)).fetchone()
                next_watering = {
                    "date": plant.get("next_watering_date"),
                    "note": plant.get("watering_note"),
                    "frequency_days": plant.get("watering_frequency_days"),
                    "never": False,
                }

        plant_notes = db.execute(
            "SELECT * FROM plant_notes WHERE plant_id = ? AND user_id = ? ORDER BY note_date DESC NULLS LAST, created_at DESC",
            (plant_id, g.user["id"]),
        ).fetchall()

        return render_template("idea_detail.html", plant=plant, categories=categories,
                               zone=zone, yard_plant_id=yard_plant_id,
                               plant_tags=plant_tags, user_tags=user_tags,
                               all_zones=all_zones, is_owner=is_owner,
                               zone_beds_all=_zone_beds_by_zone(db, [z["id"] for z in all_zones]),
                               shared_names=shared_names, today=today,
                               plant_zones=plant_zones,
                               ff_fert=ff_fert, last_fertilized=last_fertilized,
                               next_fertilization=next_fertilization,
                               fert_deadline=fert_deadline,
                               ff_water=ff_water, last_watered=last_watered,
                               next_watering=next_watering, water_deadline=water_deadline,
                               plant_notes=plant_notes)

    @app.route("/ideas/<int:plant_id>/share-token")
    @login_required
    def idea_share_token(plant_id: int):
        import uuid as _uuid
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        plant = db.execute(
            f"SELECT id, share_token FROM plants WHERE id = ? AND user_id IN {ph}",
            (plant_id, *id_args),
        ).fetchone()
        if plant is None:
            return jsonify({"error": "not found"}), 404
        token = plant["share_token"]
        if not token:
            token = _uuid.uuid4().hex
            db.execute("UPDATE plants SET share_token = ? WHERE id = ?", (token, plant_id))
            db.commit()
        return jsonify({"token": token})

    @app.route("/p/<token>")
    def plant_public(token: str):
        db = get_db()
        plant = db.execute(
            "SELECT * FROM plants WHERE share_token = ?", (token,)
        ).fetchone()
        if plant is None:
            return "Plant not found", 404
        tags = db.execute(
            """SELECT t.name, t.color FROM tags t
               JOIN plant_tags pt ON pt.tag_id = t.id
               WHERE pt.plant_id = ? ORDER BY t.name ASC""",
            (plant["id"],),
        ).fetchall()
        zones = db.execute(
            """SELECT DISTINCT z.name FROM yard_plants yp
               JOIN yard_zones z ON z.id = yp.zone_id
               WHERE lower(yp.plant_name) = lower(?) AND yp.user_id = ?
               ORDER BY z.name ASC""",
            (plant["name"], plant["user_id"]),
        ).fetchall()
        # Pre-compute photo URL for Open Graph meta tags (can't use Jinja filters in <head>)
        og_photo_url = None
        if plant["photo_urls"]:
            try:
                _urls = json.loads(plant["photo_urls"])
                og_photo_url = _urls[0] if _urls else None
            except Exception:
                pass
        if not og_photo_url and plant["image_path"]:
            _p = plant["image_path"]
            if _p.startswith("http://") or _p.startswith("https://"):
                og_photo_url = _p
            else:
                og_photo_url = url_for("uploads", filename=_p, _external=True)
        if not og_photo_url:
            og_photo_url = plant["image_url"] or None
        return render_template("plant_public.html", plant=plant, tags=tags, zones=zones, og_photo_url=og_photo_url)

    @app.route("/ideas/<int:plant_id>/add-to-zone", methods=["POST"])
    @login_required
    def idea_add_to_zone(plant_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        plant = db.execute(
            f"SELECT * FROM plants WHERE id = ? AND user_id IN {ph}",
            (plant_id, *id_args),
        ).fetchone()
        if plant is None:
            flash("Plant not found.")
            return redirect(url_for("ideas_index"))
        zone_id = request.form.get("zone_id", "").strip()
        if not zone_id:
            flash("Please choose a zone.")
            return redirect(url_for("idea_detail", plant_id=plant_id))
        zone_ids = _shared_user_ids(db, g.user["id"])
        zph, z_id_args = _in_ids(zone_ids)
        zone = db.execute(
            f"SELECT id FROM yard_zones WHERE id = ? AND user_id IN {zph}",
            (zone_id, *z_id_args),
        ).fetchone()
        if zone is None:
            flash("Zone not found.")
            return redirect(url_for("idea_detail", plant_id=plant_id))
        db.execute(
            """
            INSERT INTO yard_plants
            (user_id, zone_id, plant_name, scientific_name, lookup_query, image_path, location_x, location_y,
             size_info, watering_needs, sun_needs, flowering_schedule, lifecycle, spreads, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                g.user["id"],
                int(zone_id),
                plant["name"],
                plant["scientific_name"] or "",
                plant["lookup_query"] or plant["name"],
                plant["image_path"],
                50,
                50,
                plant["size_info"] or "",
                "",
                plant["sun_exposure"] or "",
                plant["flowering_schedule"] or "",
                plant["lifecycle"] or "",
                "",
                "",
                datetime.utcnow().isoformat(timespec="seconds"),
            ),
        )
        _log_activity(db, g.user["id"], "yard_plant_added", plant["name"])
        db.commit()
        flash("Added to zone.")
        return redirect(url_for("idea_detail", plant_id=plant_id))

    @app.route("/ideas/<int:plant_id>/plan-fertilize", methods=["POST"])
    @login_required
    def idea_plan_fertilize(plant_id: int):
        db = get_db()
        plant = db.execute(
            "SELECT id, name, user_id, last_fertilized_date FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, g.user["id"]),
        ).fetchone()
        if plant is None:
            flash("Plant not found.")
            return redirect(url_for("ideas_index"))
        clear_planned = bool(request.form.get("clear_planned_date"))
        planned_date = "" if clear_planned else request.form.get("planned_date", "").strip()
        never_fertilize = 1 if request.form.get("never_fertilize") else 0
        last_fertilized_date = request.form.get("last_fertilized_date", "").strip()
        last_fertilizer_type = request.form.get("last_fertilizer_type", "").strip() or None
        clear_fertilized = bool(request.form.get("clear_fertilized"))
        if planned_date and not _ISO_DATE_RE.match(planned_date):
            planned_date = ""
        if last_fertilized_date and not _ISO_DATE_RE.match(last_fertilized_date):
            last_fertilized_date = ""
        if clear_fertilized:
            last_fertilized_date = ""
            last_fertilizer_type = None
        invalidate = (
            (bool(last_fertilized_date) and last_fertilized_date != (plant["last_fertilized_date"] or ""))
            or clear_planned
            or (clear_fertilized and bool(plant["last_fertilized_date"]))
        )
        # If the new last-fertilized date is on/after the planned date, the planned date is stale.
        if planned_date and last_fertilized_date and last_fertilized_date >= planned_date:
            planned_date = ""
            clear_planned = True
            invalidate = True
        db.execute(
            "UPDATE plants SET planned_fertilization_date = ?, never_fertilize = ?,"
            " next_fertilization_not_needed = 0,"
            " last_fertilized_date = ?, last_fertilizer_type = COALESCE(?, last_fertilizer_type)"
            + (", next_fertilization_generated_at = NULL" if invalidate else "")
            + " WHERE id = ?",
            (planned_date or None, never_fertilize, last_fertilized_date or None, last_fertilizer_type, plant_id),
        )
        if clear_fertilized:
            db.execute("UPDATE plants SET last_fertilizer_type = NULL WHERE id = ?", (plant_id,))
        if invalidate:
            _log_activity(db, g.user["id"], "fertilized", plant["name"])
        db.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": True, "last_date": last_fertilized_date or None,
                            "cleared": bool(clear_fertilized)})
        if request.form.get("from_dashboard"):
            return redirect(url_for("dashboard"))
        return redirect(url_for("idea_detail", plant_id=plant_id))

    @app.route("/ideas/<int:plant_id>/fertilizer-type", methods=["POST"])
    @login_required
    def idea_set_fertilizer_type(plant_id: int):
        db = get_db()
        plant = db.execute(
            "SELECT id FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, g.user["id"]),
        ).fetchone()
        if plant is None:
            return jsonify({"error": "Not found"}), 404
        ftype = (request.form.get("fertilizer_type") or "").strip() or None
        db.execute("UPDATE plants SET last_fertilizer_type = ? WHERE id = ?", (ftype, plant_id))
        db.commit()
        return jsonify({"ok": True})

    @app.route("/ideas/<int:plant_id>/never-fertilize", methods=["POST"])
    @login_required
    def idea_set_never_fertilize(plant_id: int):
        db = get_db()
        plant = db.execute(
            "SELECT id FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, g.user["id"]),
        ).fetchone()
        if plant is None:
            return jsonify({"error": "Not found"}), 404
        never = 1 if request.form.get("never_fertilize") else 0
        if never:
            db.execute(
                "UPDATE plants SET never_fertilize = 1, planned_fertilization_date = NULL,"
                " next_fertilization_date = NULL, next_fertilization_generated_at = NULL WHERE id = ?",
                (plant_id,),
            )
        else:
            db.execute("UPDATE plants SET never_fertilize = 0 WHERE id = ?", (plant_id,))
        db.commit()
        return jsonify({"ok": True})

    @app.route("/ideas/<int:plant_id>/plan-watering", methods=["POST"])
    @login_required
    def idea_plan_watering(plant_id: int):
        db = get_db()
        plant = db.execute(
            "SELECT id, name, user_id, watering_frequency_days FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, g.user["id"]),
        ).fetchone()
        if plant is None:
            flash("Plant not found.")
            return redirect(url_for("ideas_index"))
        if "has_tracking_update" in request.form:
            never_water = 1 if request.form.get("never_water") else 0
            if never_water:
                db.execute(
                    "UPDATE plants SET never_water = 1, next_watering_date = NULL, watering_generated_at = NULL WHERE id = ?",
                    (plant_id,),
                )
                db.commit()
                return redirect(url_for("idea_detail", plant_id=plant_id))
            else:
                db.execute("UPDATE plants SET never_water = 0 WHERE id = ?", (plant_id,))
        raw_date = request.form.get("last_watered_date", "").strip()
        if not raw_date:
            raw_date = _local_today()
        if not _ISO_DATE_RE.match(raw_date):
            raw_date = _local_today()
        freq = plant["watering_frequency_days"]
        if freq:
            next_date = (date.fromisoformat(raw_date) + timedelta(days=freq)).isoformat()
        else:
            next_date = None
        db.execute(
            "UPDATE plants SET last_watered_date = ?, next_watering_date = ? WHERE id = ?",
            (raw_date, next_date, plant_id),
        )
        _log_activity(db, g.user["id"], "watered", plant["name"])
        db.commit()
        if request.form.get("from_dashboard"):
            return redirect(url_for("dashboard"))
        return redirect(url_for("idea_detail", plant_id=plant_id))

    @app.route("/ideas/<int:plant_id>/never-water", methods=["POST"])
    @login_required
    def idea_set_never_water(plant_id: int):
        db = get_db()
        plant = db.execute(
            "SELECT id FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, g.user["id"]),
        ).fetchone()
        if plant is None:
            return jsonify({"error": "Not found"}), 404
        never = 1 if request.form.get("never_water") else 0
        if never:
            db.execute(
                "UPDATE plants SET never_water = 1, next_watering_date = NULL, watering_generated_at = NULL WHERE id = ?",
                (plant_id,),
            )
        else:
            db.execute("UPDATE plants SET never_water = 0 WHERE id = ?", (plant_id,))
        db.commit()
        return jsonify({"ok": True})

    @app.route("/ideas/<int:plant_id>/watered-today", methods=["POST"])
    @login_required
    def idea_watered_today(plant_id: int):
        db = get_db()
        plant = db.execute(
            "SELECT id, name, watering_frequency_days FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, g.user["id"]),
        ).fetchone()
        if plant is None:
            return jsonify({"error": "Not found"}), 404
        today = _local_today()
        freq = plant["watering_frequency_days"]
        next_date = (date.fromisoformat(today) + timedelta(days=freq)).isoformat() if freq else None
        db.execute(
            "UPDATE plants SET last_watered_date = ?, next_watering_date = ?, never_water = 0 WHERE id = ?",
            (today, next_date, plant_id),
        )
        _log_activity(db, g.user["id"], "watered", plant["name"])
        db.commit()
        return jsonify({"ok": True, "today": today, "next_date": next_date})

    @app.route("/ideas/<int:plant_id>/fertilized-today", methods=["POST"])
    @login_required
    def idea_fertilized_today(plant_id: int):
        db = get_db()
        plant = db.execute(
            "SELECT id, name, scientific_name, plant_form, lifecycle, flowering_schedule,"
            " sun_exposure, water_needs FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, g.user["id"]),
        ).fetchone()
        if plant is None:
            return jsonify({"error": "Not found"}), 404
        today = _local_today()
        fertilizer_type = (request.form.get("fertilizer_type") or "").strip() or None
        db.execute(
            "UPDATE plants SET last_fertilized_date = ?, last_fertilizer_type = COALESCE(?, last_fertilizer_type),"
            " planned_fertilization_date = NULL, next_fertilization_generated_at = NULL WHERE id = ?",
            (today, fertilizer_type, plant_id),
        )
        _log_activity(db, g.user["id"], "fertilized", plant["name"])
        db.commit()
        user_location = g.user.get("location") if g.user else None
        result = _suggest_next_fertilization_ornamental(db, plant, user_location, today)
        next_date = result.get("date") if result else None
        next_note = result.get("note") if result else None
        return jsonify({"ok": True, "today": today, "next_date": next_date, "next_note": next_note})

    @app.route("/yard")
    @login_required
    def yard_index():
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        zones = db.execute(
            f"""
            SELECT z.*,
                   COUNT(DISTINCT yp.id) + COUNT(DISTINCT ge.id) AS plant_count
            FROM yard_zones z
            LEFT JOIN yard_plants yp ON yp.zone_id = z.id
            LEFT JOIN garden_entries ge ON ge.zone_id = z.id
            WHERE z.user_id IN {ph}
            GROUP BY z.id
            ORDER BY z.created_at DESC
            """,
            id_args,
        ).fetchall()
        # For zones with no photo, gather up to 4 edible plant names for a thumbnail collage
        zone_edible_plants = {}
        if _feature_garden_zones(g.user):
            no_photo_ids = [z["id"] for z in zones if not z["reference_image_path"]]
            if no_photo_ids:
                ph2 = ",".join("?" * len(no_photo_ids))
                for row in db.execute(
                    f"SELECT zone_id, plant_name FROM garden_entries"
                    f" WHERE zone_id IN ({ph2}) ORDER BY id ASC",
                    no_photo_ids,
                ).fetchall():
                    bucket = zone_edible_plants.setdefault(row["zone_id"], [])
                    if len(bucket) < 4:
                        bucket.append(row["plant_name"])
        return render_template("yard_index.html", zones=zones, zone_edible_plants=zone_edible_plants)

    @app.route("/yard/zones/new", methods=["GET", "POST"])
    @login_required
    def yard_zone_new():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            if not name:
                flash("Zone name is required.")
                return render_template("yard_zone_new.html")
            ref_image = save_upload(request.files.get("reference_photo"), app.config["UPLOAD_FOLDER"], g.user["id"], "zone")
            db = get_db()
            db.execute(
                """
                INSERT INTO yard_zones (user_id, name, description, reference_image_path, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (g.user["id"], name, description, ref_image, datetime.utcnow().isoformat(timespec="seconds")),
            )
            _log_activity(db, g.user["id"], "zone_added", name)
            db.commit()
            flash("Yard zone created.")
            return redirect(url_for("yard_index"))
        return render_template("yard_zone_new.html")

    @app.route("/yard/zones/<int:zone_id>/photo", methods=["POST"])
    @login_required
    def yard_zone_update_photo(zone_id: int):
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        zone = db.execute(f"SELECT id FROM yard_zones WHERE id = ? AND user_id IN {ph}", [zone_id] + id_args).fetchone()
        if zone is None:
            if is_ajax:
                return jsonify(error="Yard zone not found."), 404
            flash("Yard zone not found.")
            return redirect(url_for("yard_index"))
        image_path = save_upload(request.files.get("reference_photo"), app.config["UPLOAD_FOLDER"], g.user["id"], "zone")
        if not image_path:
            if is_ajax:
                return jsonify(error="Please select a photo."), 400
            flash("Please select a photo.")
            return redirect(url_for("yard_zone_detail", zone_id=zone_id))
        db.execute(f"UPDATE yard_zones SET reference_image_path = ? WHERE id = ? AND user_id IN {ph}", [image_path, zone_id] + id_args)
        db.commit()
        if is_ajax:
            return jsonify(ok=True, url=image_path)
        flash("Zone photo updated.")
        return redirect(url_for("yard_zone_detail", zone_id=zone_id))

    @app.route("/yard/zones/<int:zone_id>/edit", methods=["GET", "POST"])
    @login_required
    def yard_zone_edit(zone_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        zone = db.execute(f"SELECT * FROM yard_zones WHERE id = ? AND user_id IN {ph}", [zone_id] + id_args).fetchone()
        if zone is None:
            flash("Yard zone not found.")
            return redirect(url_for("yard_index"))
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            if not name:
                flash("Zone name is required.")
            else:
                db.execute(
                    f"UPDATE yard_zones SET name = ?, description = ? WHERE id = ? AND user_id IN {ph}",
                    [name, description, zone_id] + id_args,
                )
                db.commit()
                flash("Zone updated.")
                return redirect(url_for("yard_zone_detail", zone_id=zone_id))
        return render_template("yard_zone_edit.html", zone=zone)

    @app.route("/yard/zones/<int:zone_id>")
    @login_required
    def yard_zone_detail(zone_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        zone = db.execute(f"SELECT * FROM yard_zones WHERE id = ? AND user_id IN {ph}", [zone_id] + id_args).fetchone()
        if zone is None:
            flash("Yard zone not found.")
            return redirect(url_for("yard_index"))
        plants = db.execute(
            f"""SELECT yp.*,
                      p.id                          AS lib_plant_id,
                      p.photo_urls                  AS lib_photo_urls,
                      p.image_path                  AS lib_image_path,
                      p.image_url                   AS lib_image_url,
                      p.next_watering_date          AS next_watering_date,
                      p.never_water                 AS never_water,
                      p.next_fertilization_date              AS next_fertilization_date,
                      p.planned_fertilization_date           AS planned_fertilization_date,
                      p.never_fertilize                      AS never_fertilize,
                      p.next_fertilization_generated_at      AS next_fertilization_generated_at,
                      p.fertilization_frequency_days AS fertilization_frequency_days,
                      p.fertilization_cutoff_date    AS fertilization_cutoff_date,
                      p.last_fertilized_date         AS last_fertilized_date,
                      yb.name                        AS bed_name
               FROM yard_plants yp
               LEFT JOIN plants p ON p.name = yp.plant_name AND p.user_id = yp.user_id
               LEFT JOIN yard_beds yb ON yb.id = yp.bed_id
               WHERE yp.zone_id = ? AND yp.user_id IN {ph}
               ORDER BY yp.created_at DESC""",
            [zone_id] + id_args,
        ).fetchall()
        lib_plant_ids = [p["lib_plant_id"] for p in plants if p["lib_plant_id"]]
        tags_map = {}
        user_ph = ph  # preserve before possible overwrite below
        if lib_plant_ids:
            ph = ",".join("?" * len(lib_plant_ids))
            for row in db.execute(
                f"SELECT pt.plant_id, t.id, t.name, t.color FROM plant_tags pt JOIN tags t ON t.id = pt.tag_id WHERE pt.plant_id IN ({ph}) ORDER BY t.name ASC",
                lib_plant_ids,
            ).fetchall():
                tags_map.setdefault(row["plant_id"], []).append({"id": row["id"], "name": row["name"], "color": row["color"]})
        shared_names = _shared_user_names(db, g.user["id"])
        feature_gz = _feature_garden_zones(g.user)
        garden_entries = []
        if feature_gz:
            garden_entries = db.execute(
                f"SELECT id, plant_name, variety, location_name, bed_spot, planted_date,"
                f"       next_watering_date, never_water,"
                f"       next_fertilization_date, planned_fertilization_date, never_fertilize,"
                f"       next_fertilization_generated_at,"
                f"       fertilization_frequency_days, fertilization_cutoff_date,"
                f"       last_fertilized_date"
                f"       , done_for_season"
                f" FROM garden_entries"
                f" WHERE zone_id = ? AND user_id IN {user_ph} ORDER BY plant_name ASC",
                [zone_id] + id_args,
            ).fetchall()
        # This season's edibles only; earlier ones are listed as history.
        garden_entries, grown_before = _split_by_season(db, garden_entries, int(_local_today()[:4]))
        ff_water = _feature_watering(g.user)
        ff_fert = _feature_fertilization(g.user)
        today = _local_today()
        water_deadline = _local_date_plus(1)
        fert_deadline = _local_date_plus(3)
        plant_pill_map = {}
        ge_pill_map = {}
        if ff_fert:
            for _p in plants:
                plant_pill_map[_p["id"]] = _fert_pill_date(_p, today)
            for _ge in garden_entries:
                ge_pill_map[_ge["id"]] = _fert_pill_date(_ge, today)
        _ensure_beds_for_zones(db, [zone_id])
        beds = _zone_beds(db, zone_id)
        return render_template("yard_zone_detail.html", zone=zone, plants=plants, tags_map=tags_map,
                               shared_names=shared_names, feature_garden_zones=feature_gz,
                               garden_entries=garden_entries, grown_before=grown_before,
                               ff_water=ff_water, ff_fert=ff_fert,
                               today=today, water_deadline=water_deadline, fert_deadline=fert_deadline,
                               plant_pill_map=plant_pill_map, ge_pill_map=ge_pill_map,
                               beds=beds, sun_options=BED_SUN_OPTIONS, type_options=BED_TYPE_OPTIONS,
                               bed_name_max=BED_NAME_MAX,
                               selected_bed=(request.args.get("bed") or "").strip().lower())

    @app.route("/yard/zones/<int:zone_id>/add-edible")
    @login_required
    def yard_zone_add_edible(zone_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        zone = db.execute(f"SELECT * FROM yard_zones WHERE id = ? AND user_id IN {ph}", [zone_id] + id_args).fetchone()
        if zone is None:
            flash("Yard zone not found.")
            return redirect(url_for("yard_index"))
        all_entries = db.execute(
            f"SELECT id, plant_name, variety, location_name,"
            f" CASE WHEN zone_id = ? THEN 1 ELSE 0 END AS in_this_zone"
            f" FROM garden_entries WHERE user_id IN {ph} ORDER BY in_this_zone ASC, plant_name ASC",
            [zone_id] + id_args,
        ).fetchall()
        return render_template("yard_zone_add_edible.html", zone=zone, all_entries=all_entries)

    @app.route("/yard/zones/<int:zone_id>/beds", methods=["POST"])
    @login_required
    def yard_bed_new(zone_id: int):
        db = get_db()
        ph, id_args = _in_ids(_shared_user_ids(db, g.user["id"]))
        zone = db.execute(f"SELECT * FROM yard_zones WHERE id = ? AND user_id IN {ph}", [zone_id] + id_args).fetchone()
        if zone is None:
            flash("Yard zone not found.")
            return redirect(url_for("yard_index"))
        name = request.form.get("name", "").strip()
        if not name:
            flash("Bed name is required.")
            return redirect(url_for("yard_zone_detail", zone_id=zone_id))
        if len(name) > BED_NAME_MAX:
            flash(f"Bed names can be up to {BED_NAME_MAX} characters.")
            return redirect(url_for("yard_zone_detail", zone_id=zone_id))
        existing = db.execute(
            "SELECT id FROM yard_beds WHERE zone_id = ? AND lower(name) = lower(?)", (zone_id, name)
        ).fetchone()
        if existing:
            flash(f"{name} is already in this zone.")
            return redirect(url_for("yard_bed_detail", bed_id=existing["id"]))
        row = db.execute(
            "INSERT INTO yard_beds (zone_id, user_id, name, created_at) VALUES (?, ?, ?, ?) RETURNING id",
            (zone_id, zone["user_id"], name, datetime.utcnow().isoformat(timespec="seconds")),
        ).fetchone()
        _log_activity(db, g.user["id"], "bed_added", f"{name} ({zone['name']})")
        db.commit()
        return redirect(url_for("yard_bed_detail", bed_id=row["id"]))

    @app.route("/yard/beds/<int:bed_id>")
    @login_required
    def yard_bed_detail(bed_id: int):
        db = get_db()
        bed = _get_bed(db, bed_id)
        if bed is None:
            flash("Bed not found.")
            return redirect(url_for("yard_index"))
        plants = db.execute(
            "SELECT id, plant_name, variety, planted_date, done_for_season, bed_spot FROM garden_entries"
            " WHERE zone_id = ? AND lower(TRIM(location_name)) = lower(?) ORDER BY plant_name ASC",
            (bed["zone_id"], bed["name"]),
        ).fetchall()
        # This season's edibles; what grew here in earlier seasons is the bed's history.
        plants, grown_before = _split_by_season(db, plants, int(_local_today()[:4]))
        # Other beds in the zone this one could be merged into. A bed whose name this bed's name
        # starts with ("Raised bed 1" for "Raised bed 1 – north end") is suggested first.
        merge_targets = [
            {"id": b["id"], "name": b["name"], "spot": _spot_from_bed_name(bed["name"], b["name"]),
             "suggested": bed["name"].lower().startswith(b["name"].lower())}
            for b in db.execute(
                "SELECT id, name FROM yard_beds WHERE zone_id = ? AND id != ? ORDER BY lower(name)",
                (bed["zone_id"], bed_id),
            ).fetchall()
        ]
        suggested = max((t for t in merge_targets if t["suggested"]), key=lambda t: len(t["name"]), default=None)
        for t in merge_targets:
            t["suggested"] = t is suggested
        ornamentals = db.execute(
            "SELECT yp.id, yp.plant_name, yp.scientific_name, p.id AS lib_plant_id FROM yard_plants yp"
            " LEFT JOIN plants p ON p.name = yp.plant_name AND p.user_id = yp.user_id"
            " WHERE yp.bed_id = ? ORDER BY yp.plant_name ASC",
            (bed_id,),
        ).fetchall()
        notes = db.execute(
            "SELECT n.*, u.username FROM yard_bed_notes n JOIN users u ON u.id = n.user_id"
            " WHERE n.bed_id = ? ORDER BY n.note_date DESC NULLS LAST, n.created_at DESC",
            (bed_id,),
        ).fetchall()
        return render_template("yard_bed_detail.html", bed=bed, plants=plants, grown_before=grown_before,
                               ornamentals=ornamentals, notes=notes,
                               merge_targets=merge_targets, spot_max=BED_SPOT_MAX, sun_max=BED_SUN_MAX,
                               sun_options=BED_SUN_OPTIONS, type_options=BED_TYPE_OPTIONS,
                               today=_local_today(), name_max=BED_NAME_MAX, size_max=BED_SIZE_MAX)

    @app.route("/yard/beds/<int:bed_id>/edit", methods=["POST"])
    @login_required
    def yard_bed_edit(bed_id: int):
        db = get_db()
        bed = _get_bed(db, bed_id)
        if bed is None:
            flash("Bed not found.")
            return redirect(url_for("yard_index"))
        name = request.form.get("name", "").strip()
        sun = request.form.get("sun_exposure", "").strip()[:BED_SUN_MAX] or None
        soil = request.form.get("soil_notes", "").strip() or None
        bed_type = request.form.get("bed_type", "").strip() or None
        size = (request.form.get("size", "").strip() or None)
        if bed_type is not None and bed_type not in BED_TYPE_OPTIONS:
            bed_type = bed.get("bed_type")
        if size:
            size = size[:BED_SIZE_MAX]
        if not name:
            flash("Bed name is required.")
            return redirect(url_for("yard_bed_detail", bed_id=bed_id))
        if len(name) > BED_NAME_MAX:
            flash(f"Bed names can be up to {BED_NAME_MAX} characters.")
            return redirect(url_for("yard_bed_detail", bed_id=bed_id))
        if name.lower() != bed["name"].lower():
            clash = db.execute(
                "SELECT id FROM yard_beds WHERE zone_id = ? AND lower(name) = lower(?) AND id != ?",
                (bed["zone_id"], name, bed_id),
            ).fetchone()
            if clash:
                flash(f"There's already a bed called {name} in this zone.")
                return redirect(url_for("yard_bed_detail", bed_id=bed_id))
        if name != bed["name"]:
            # Plants link to a bed by name, so carry them over to the new name.
            db.execute(
                "UPDATE garden_entries SET location_name = ? WHERE zone_id = ? AND lower(TRIM(location_name)) = lower(?)",
                (name, bed["zone_id"], bed["name"]),
            )
        db.execute(
            "UPDATE yard_beds SET name = ?, sun_exposure = ?, soil_notes = ?, bed_type = ?, size = ?, updated_at = ?"
            " WHERE id = ?",
            (name, sun, soil, bed_type, size, datetime.utcnow().isoformat(timespec="seconds"), bed_id),
        )
        if bed_type:
            # The type belongs to the bed, so its plants' location type follows it.
            db.execute(
                "UPDATE garden_entries SET location_type = ? WHERE zone_id = ? AND lower(TRIM(location_name)) = lower(?)",
                (bed_type, bed["zone_id"], name),
            )
        _log_activity(db, g.user["id"], "bed_updated", name)
        db.commit()
        flash("Bed updated.")
        return redirect(url_for("yard_bed_detail", bed_id=bed_id))

    @app.route("/yard/beds/<int:bed_id>/notes", methods=["POST"])
    @login_required
    def yard_bed_add_note(bed_id: int):
        db = get_db()
        bed = _get_bed(db, bed_id)
        if bed is None:
            flash("Bed not found.")
            return redirect(url_for("yard_index"))
        notes = request.form.get("notes", "").strip()
        if not notes:
            flash("Write a note first.")
            return redirect(url_for("yard_bed_detail", bed_id=bed_id))
        raw_date = request.form.get("note_date", "").strip()
        note_date = raw_date if _ISO_DATE_RE.match(raw_date) else _local_today()
        db.execute(
            "INSERT INTO yard_bed_notes (bed_id, user_id, note_date, notes, created_at) VALUES (?, ?, ?, ?, ?)",
            (bed_id, g.user["id"], note_date, notes, datetime.utcnow().isoformat(timespec="seconds")),
        )
        _log_activity(db, g.user["id"], "bed_note_added", bed["name"])
        db.commit()
        return redirect(url_for("yard_bed_detail", bed_id=bed_id))

    @app.route("/yard/bed-notes/<int:note_id>/delete", methods=["POST"])
    @login_required
    def yard_bed_note_delete(note_id: int):
        db = get_db()
        note = db.execute("SELECT id, bed_id FROM yard_bed_notes WHERE id = ?", (note_id,)).fetchone()
        if note is None or _get_bed(db, note["bed_id"]) is None:
            flash("Note not found.")
            return redirect(url_for("yard_index"))
        db.execute("DELETE FROM yard_bed_notes WHERE id = ?", (note_id,))
        db.commit()
        return redirect(url_for("yard_bed_detail", bed_id=note["bed_id"]))

    @app.route("/yard/beds/<int:bed_id>/delete", methods=["POST"])
    @login_required
    def yard_bed_delete(bed_id: int):
        db = get_db()
        bed = _get_bed(db, bed_id)
        if bed is None:
            flash("Bed not found.")
            return redirect(url_for("yard_index"))
        in_use = db.execute(
            "SELECT (SELECT COUNT(*) FROM garden_entries WHERE zone_id = ? AND lower(TRIM(location_name)) = lower(?))"
            " + (SELECT COUNT(*) FROM yard_plants WHERE bed_id = ?) AS n",
            (bed["zone_id"], bed["name"], bed_id),
        ).fetchone()["n"]
        if in_use:
            flash(f"{bed['name']} still has {in_use} plant{'s' if in_use != 1 else ''} — move them to another bed first.")
            return redirect(url_for("yard_bed_detail", bed_id=bed_id))
        db.execute("DELETE FROM yard_beds WHERE id = ?", (bed_id,))
        db.commit()
        flash(f"{bed['name']} deleted.")
        return redirect(url_for("yard_zone_detail", zone_id=bed["zone_id"]))

    def _spot_from_bed_name(old_name, target_name):
        """Suggested 'spot in bed' text when old_name is merged into target_name: what's left of
        the old name after the target's name ("Raised bed 1 – north end" → "north end"), else all of it."""
        old, target = old_name.strip(), target_name.strip()
        if target and old.lower().startswith(target.lower()):
            rest = old[len(target):].strip(" \t-–—:,;/|()[]")
            if rest:
                return rest[:BED_SPOT_MAX]
        return old[:BED_SPOT_MAX]

    @app.route("/yard/beds/<int:bed_id>/merge", methods=["POST"])
    @login_required
    def yard_bed_merge(bed_id: int):
        """Fold a bed into another bed of the same zone: its plants and notes move across, each
        edible keeps a 'spot in bed' label, and the merged bed is removed."""
        db = get_db()
        bed = _get_bed(db, bed_id)
        if bed is None:
            flash("Bed not found.")
            return redirect(url_for("yard_index"))
        target_id = request.form.get("target_bed_id", type=int)
        target = db.execute(
            "SELECT * FROM yard_beds WHERE id = ? AND zone_id = ? AND id != ?", (target_id, bed["zone_id"], bed_id)
        ).fetchone() if target_id else None
        if target is None:
            flash("Choose another bed in this zone to merge into.")
            return redirect(url_for("yard_bed_detail", bed_id=bed_id))
        if "spot" in request.form:
            spot = request.form.get("spot", "").strip()[:BED_SPOT_MAX] or None
        else:
            spot = _spot_from_bed_name(bed["name"], target["name"])
        moved = db.execute(
            "UPDATE garden_entries SET location_name = ?, location_type = COALESCE(?, location_type),"
            " bed_spot = CASE WHEN bed_spot IS NULL OR TRIM(bed_spot) = '' THEN ? ELSE bed_spot END"
            " WHERE zone_id = ? AND lower(TRIM(location_name)) = lower(?) RETURNING id",
            (target["name"], target["bed_type"], spot, bed["zone_id"], bed["name"]),
        ).fetchall()
        moved_orn = db.execute(
            "UPDATE yard_plants SET bed_id = ? WHERE bed_id = ? RETURNING id", (target["id"], bed_id)
        ).fetchall()
        db.execute("UPDATE yard_bed_notes SET bed_id = ? WHERE bed_id = ?", (target["id"], bed_id))
        # Keep any details the target doesn't have yet.
        db.execute(
            "UPDATE yard_beds SET sun_exposure = COALESCE(sun_exposure, ?), soil_notes = COALESCE(soil_notes, ?),"
            " bed_type = COALESCE(bed_type, ?), size = COALESCE(size, ?), updated_at = ? WHERE id = ?",
            (bed["sun_exposure"], bed["soil_notes"], bed["bed_type"], bed["size"],
             datetime.utcnow().isoformat(timespec="seconds"), target["id"]),
        )
        db.execute("DELETE FROM yard_beds WHERE id = ?", (bed_id,))
        _log_activity(db, g.user["id"], "bed_merged", f"{bed['name']} → {target['name']}")
        db.commit()
        n = len(moved) + len(moved_orn)
        flash(f"Merged {bed['name']} into {target['name']}" + (f" — {n} plant{'s' if n != 1 else ''} moved." if n else "."))
        return redirect(url_for("yard_bed_detail", bed_id=target["id"]))

    def _resolve_bed_choice(db, zone, choice, new_name):
        """Turn a bed picker value into (bed_id, error). '' = no bed, '<id>' = a bed in this zone,
        '__new' = create (or reuse) the bed called new_name in this zone."""
        choice = (choice or "").strip()
        if not choice:
            return None, None
        if choice == "__new":
            name = (new_name or "").strip()
            if not name:
                return None, "Enter a name for the new bed."
            if len(name) > BED_NAME_MAX:
                return None, f"Bed names can be up to {BED_NAME_MAX} characters."
            row = db.execute(
                "SELECT id FROM yard_beds WHERE zone_id = ? AND lower(name) = lower(?)", (zone["id"], name)
            ).fetchone()
            if row:
                return row["id"], None
            row = db.execute(
                "INSERT INTO yard_beds (zone_id, user_id, name, created_at) VALUES (?, ?, ?, ?) RETURNING id",
                (zone["id"], zone["user_id"], name, datetime.utcnow().isoformat(timespec="seconds")),
            ).fetchone()
            _log_activity(db, g.user["id"], "bed_added", f"{name} ({zone['name']})")
            return row["id"], None
        try:
            bed_id = int(choice)
        except ValueError:
            return None, "Choose a bed from the list."
        row = db.execute("SELECT id FROM yard_beds WHERE id = ? AND zone_id = ?", (bed_id, zone["id"])).fetchone()
        if row is None:
            return None, "That bed isn't in this zone."
        return row["id"], None

    @app.route("/yard/plants/<int:yard_plant_id>/bed", methods=["POST"])
    @login_required
    def yard_plant_set_bed(yard_plant_id: int):
        db = get_db()
        ph, id_args = _in_ids(_shared_user_ids(db, g.user["id"]))
        yp = db.execute(
            f"SELECT * FROM yard_plants WHERE id = ? AND user_id IN {ph}", [yard_plant_id] + id_args
        ).fetchone()
        back_plant = request.form.get("plant_id", type=int)
        if yp is None:
            flash("Plant not found.")
            return redirect(url_for("yard_index"))
        zone = db.execute("SELECT * FROM yard_zones WHERE id = ?", (yp["zone_id"],)).fetchone()
        # Optionally move the plant to another zone at the same time; its notes stay with it.
        new_zone_id = request.form.get("zone_id", type=int)
        if new_zone_id and new_zone_id != yp["zone_id"]:
            zone = db.execute(
                f"SELECT * FROM yard_zones WHERE id = ? AND user_id IN {ph}", [new_zone_id] + id_args
            ).fetchone()
            if zone is None:
                flash("Zone not found.")
                return redirect(url_for("idea_detail", plant_id=back_plant) if back_plant
                                else url_for("yard_zone_detail", zone_id=yp["zone_id"]))
        bed_id, error = _resolve_bed_choice(db, zone, request.form.get("bed_choice"), request.form.get("new_bed_name"))
        if error:
            flash(error)
        else:
            db.execute("UPDATE yard_plants SET zone_id = ?, bed_id = ? WHERE id = ?", (zone["id"], bed_id, yard_plant_id))
            if zone["id"] != yp["zone_id"]:
                _log_activity(db, g.user["id"], "yard_plant_moved", f"{yp['plant_name']} → {zone['name']}")
            db.commit()
        if back_plant:
            return redirect(url_for("idea_detail", plant_id=back_plant))
        return redirect(url_for("yard_zone_detail", zone_id=yp["zone_id"]))

    @app.route("/yard/plants/new", methods=["GET", "POST"])
    @login_required
    def yard_plant_new():
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        zones = db.execute(f"SELECT * FROM yard_zones WHERE user_id IN {ph} ORDER BY name ASC", id_args).fetchall()
        plant_names = sorted(set(
            [r["name"] for r in db.execute(f"SELECT DISTINCT name FROM plants WHERE user_id IN {ph} ORDER BY name ASC", id_args).fetchall()]
            + [r["plant_name"] for r in db.execute(f"SELECT DISTINCT plant_name FROM yard_plants WHERE user_id IN {ph} ORDER BY plant_name ASC", id_args).fetchall()]
        ))
        library_plants = db.execute(
            f"SELECT id, name, scientific_name, image_path, image_url, photo_urls, sun_exposure, lifecycle, size_info, flowering_schedule, description FROM plants WHERE user_id IN {ph} ORDER BY name ASC",
            id_args,
        ).fetchall()
        library_plants_json = [{"name": r["name"], "sci": r["scientific_name"] or "", "description": r["description"] or ""} for r in library_plants]

        prefill_name = request.args.get("plant_name", "").strip()
        form_values = {
            "zone_id": request.args.get("zone_id", ""),
            "plant_name": prefill_name,
            "scientific_name": "",
            "lookup_query": "",
            "watering_needs": "",
            "sun_needs": "",
            "flowering_schedule": "",
            "lifecycle": "",
            "size_info": "",
            "spreads": "",
            "description": "",
            "source_note": "",
            "notes": "",
            "image_url": "",
            "active_mode": "library",
            "yard_input_mode": "name",
            "photo_id_suggestions": "",
        }

        # ?mock_id=Plant+Name — skip plant ID API, pre-fill suggestion for testing photo loading
        mock_id = request.args.get("mock_id", "").strip()
        if mock_id:
            form_values["photo_id_suggestions"] = json.dumps([
                {"common_name": mock_id, "scientific_name": mock_id, "confidence": "mock"}
            ])
            form_values["yard_input_mode"] = "photo"
            form_values["active_mode"] = "new"

        if request.method == "POST":
            form_action = request.form.get("form_action", "save")
            form_values = {
                "zone_id": request.form.get("zone_id", "").strip(),
                "plant_name": request.form.get("plant_name", "").strip() or (
                    request.form.get("label_plant_name", "").strip()
                    if request.form.get("yard_input_mode") == "label" else ""
                ),
                "scientific_name": request.form.get("scientific_name", "").strip(),
                "lookup_query": request.form.get("lookup_query", "").strip(),
                "watering_needs": request.form.get("watering_needs", "").strip(),
                "sun_needs": request.form.get("sun_needs", "").strip(),
                "flowering_schedule": request.form.get("flowering_schedule", "").strip(),
                "lifecycle": request.form.get("lifecycle", "").strip(),
                "size_info": request.form.get("size_info", "").strip(),
                "spreads": request.form.get("spreads", "").strip(),
                "description": request.form.get("description", "").strip(),
                "source_note": request.form.get("source_note", "").strip(),
                "notes": request.form.get("notes", "").strip(),
                "image_url": request.form.get("image_url", "").strip(),
                "photo_urls_json": request.form.get("photo_urls_json", "").strip(),
                "active_mode": request.form.get("active_mode", "library"),
                "yard_input_mode": request.form.get("yard_input_mode", "name"),
                "photo_id_suggestions": request.form.get("photo_id_suggestions", "").strip(),
            }

            if form_action == "autofill_name":
                details, error = lookup_plant_details(form_values["lookup_query"] or form_values["plant_name"], location=g.user.get("location"))
                if error:
                    flash(error)
                else:
                    apply_lookup_to_yard_form(form_values, details)
                    flash("Planted item details autofilled from name lookup.")
                return render_template("yard_plant_new.html", zones=zones, zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones]), form_values=form_values, plant_names=plant_names, library_plants=library_plants, library_plants_json=library_plants_json)

            if form_action == "autofill_photo":
                suggestions, error = identify_plant_from_image(request.files.get("photo"), provider=g.user.get("photo_id_provider") or "plantid", location=g.user.get("location"))
                if error:
                    flash(error)
                elif suggestions:
                    top = suggestions[0]
                    if top.get("common_name") and not form_values["plant_name"]:
                        form_values["plant_name"] = top["common_name"]
                    if top.get("scientific_name"):
                        form_values["scientific_name"] = top["scientific_name"]
                        form_values["lookup_query"] = top["scientific_name"]
                    details, lookup_error = lookup_plant_details(form_values["lookup_query"] or form_values["plant_name"], location=g.user.get("location"))
                    if not lookup_error:
                        apply_lookup_to_yard_form(form_values, details)
                    form_values["photo_id_suggestions"] = json.dumps(suggestions)
                return render_template("yard_plant_new.html", zones=zones, zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones]), form_values=form_values, plant_names=plant_names, library_plants=library_plants, library_plants_json=library_plants_json)

            if form_action == "autofill_label":
                text, error = extract_text_from_image(request.files.get("label_photo"))
                if error:
                    flash(error)
                else:
                    query = infer_query_from_text(text)
                    if query:
                        if not form_values.get("plant_name"):
                            form_values["plant_name"] = query
                        form_values["yard_input_mode"] = "name"
                        flash(f"Label read: \"{query}\" — review the name then save.")
                    else:
                        flash("Could not extract a plant name from that label.")
                return render_template("yard_plant_new.html", zones=zones, zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones]), form_values=form_values, plant_names=plant_names, library_plants=library_plants, library_plants_json=library_plants_json)

            if not form_values["zone_id"] or not form_values["plant_name"]:
                flash("Zone and plant name are required.")
                return render_template("yard_plant_new.html", zones=zones, zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones]), form_values=form_values, plant_names=plant_names, library_plants=library_plants, library_plants_json=library_plants_json)

            zone = db.execute(
                f"SELECT id FROM yard_zones WHERE id = ? AND user_id IN {ph}",
                [form_values["zone_id"]] + id_args,
            ).fetchone()
            if zone is None:
                flash("Please choose a valid zone.")
                return render_template("yard_plant_new.html", zones=zones, zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones]), form_values=form_values, plant_names=plant_names, library_plants=library_plants, library_plants_json=library_plants_json)
            zone_row = db.execute("SELECT * FROM yard_zones WHERE id = ?", (zone["id"],)).fetchone()
            bed_id, bed_error = _resolve_bed_choice(db, zone_row, request.form.get("bed_choice"), request.form.get("new_bed_name"))
            if bed_error:
                flash(bed_error)
                return render_template("yard_plant_new.html", zones=zones, zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones]), form_values=form_values, plant_names=plant_names, library_plants=library_plants, library_plants_json=library_plants_json)

            image_path = save_upload(request.files.get("photo"), app.config["UPLOAD_FOLDER"], g.user["id"], "yardplant")
            db.execute(
                """
                INSERT INTO yard_plants
                (user_id, zone_id, plant_name, scientific_name, lookup_query, image_path, location_x, location_y,
                 size_info, watering_needs, sun_needs, flowering_schedule, lifecycle, spreads, notes, created_at, bed_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    g.user["id"],
                    form_values["zone_id"],
                    form_values["plant_name"],
                    form_values["scientific_name"],
                    form_values["lookup_query"],
                    image_path,
                    50,
                    50,
                    form_values["size_info"],
                    form_values["watering_needs"],
                    form_values["sun_needs"],
                    form_values["flowering_schedule"],
                    form_values["lifecycle"],
                    form_values["spreads"],
                    form_values["notes"],
                    datetime.utcnow().isoformat(timespec="seconds"),
                    bed_id,
                ),
            )
            # Add to library if not already there; enrich existing record if it is
            existing = db.execute(
                "SELECT id FROM plants WHERE user_id = ? AND name = ?",
                (g.user["id"], form_values["plant_name"]),
            ).fetchone()
            if existing is None:
                library_plant_id = db.execute(
                    """
                    INSERT INTO plants
                    (user_id, name, scientific_name, lookup_query, source_type, source_note, image_path,
                     label_photo_path, image_url, size_info, flowering_schedule, sun_exposure, lifecycle,
                     lookup_status, notes, pnw_native, photo_urls, evergreen_status, plant_form, height_category,
                     description, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    RETURNING id
                    """,
                    (
                        g.user["id"],
                        form_values["plant_name"],
                        form_values["scientific_name"],
                        form_values["lookup_query"],
                        "yard",
                        form_values.get("source_note") or None,
                        image_path,
                        None,
                        form_values.get("image_url") or None,
                        form_values["size_info"],
                        form_values["flowering_schedule"],
                        normalize_sun_value(form_values["sun_needs"] or ""),
                        form_values["lifecycle"],
                        None,
                        form_values["notes"],
                        None,
                        form_values.get("photo_urls_json") or None,
                        None,
                        None,
                        None,
                        form_values.get("description") or None,
                        datetime.utcnow().isoformat(timespec="seconds"),
                    ),
                ).fetchone()["id"]
            else:
                library_plant_id = existing["id"]
                updates = {k: v for k, v in [
                    ("scientific_name",    form_values["scientific_name"] or None),
                    ("lookup_query",       form_values["lookup_query"] or None),
                    ("image_url",          form_values.get("image_url") or None),
                    ("photo_urls",         form_values.get("photo_urls_json") or None),
                    ("sun_exposure",       normalize_sun_value(form_values.get("sun_needs") or "") or None),
                    ("lifecycle",          form_values["lifecycle"] or None),
                    ("size_info",          form_values["size_info"] or None),
                    ("flowering_schedule", form_values["flowering_schedule"] or None),
                    ("description",        form_values.get("description") or None),
                    ("source_note",        form_values.get("source_note") or None),
                ] if v}
                if updates:
                    set_clause = ", ".join(
                        f"{col} = COALESCE(NULLIF({col}, ''), ?)" for col in updates
                    )
                    db.execute(
                        f"UPDATE plants SET {set_clause} WHERE id = ?",
                        [*updates.values(), existing["id"]],
                    )
            # Associate tags with the library plant record
            tag_names_raw = request.form.get("tag_names", "").strip()
            if tag_names_raw:
                for tn in [t.strip() for t in tag_names_raw.split(",") if t.strip()]:
                    tn = tn[:50]
                    color = tag_color_for(tn)
                    et = db.execute(
                        "SELECT id FROM tags WHERE user_id = ? AND lower(name) = lower(?)",
                        (g.user["id"], tn),
                    ).fetchone()
                    if et:
                        tid = et["id"]
                    else:
                        tid = db.execute(
                            "INSERT INTO tags (user_id, name, color) VALUES (?, ?, ?) RETURNING id",
                            (g.user["id"], tn, color),
                        ).fetchone()["id"]
                    db.execute(
                        "INSERT INTO plant_tags (plant_id, tag_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
                        (library_plant_id, tid),
                    )
            _yard_method = "library" if form_values.get("active_mode") == "library" else (form_values.get("yard_input_mode") or "name")
            _log_activity(db, g.user["id"], f"yard_plant_added_{_yard_method}", form_values["plant_name"])
            db.commit()
            flash("Planted item saved.")
            return redirect(url_for("yard_zone_detail", zone_id=form_values["zone_id"]))
        return render_template("yard_plant_new.html", zones=zones, zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones]), form_values=form_values, plant_names=plant_names, library_plants=library_plants, library_plants_json=library_plants_json)

    @app.route("/yard/plants/<int:yard_plant_id>/remove", methods=["POST"])
    @login_required
    def yard_plant_remove(yard_plant_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        row = db.execute(
            f"SELECT zone_id FROM yard_plants WHERE id = ? AND user_id IN {ph}",
            [yard_plant_id] + id_args,
        ).fetchone()
        if row:
            db.execute(
                f"DELETE FROM yard_plants WHERE id = ? AND user_id IN {ph}",
                [yard_plant_id] + id_args,
            )
            db.commit()
            flash("Plant removed from zone.")
            back = request.args.get("back", type=int)
            if back:
                return redirect(url_for("idea_detail", plant_id=back))
            return redirect(url_for("yard_zone_detail", zone_id=row["zone_id"]))
        flash("Plant not found.")
        return redirect(url_for("yard_index"))

    @app.route("/yard/plants/<int:yard_plant_id>/update-notes", methods=["POST"])
    @login_required
    def yard_plant_update_notes(yard_plant_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        row = db.execute(
            f"SELECT zone_id FROM yard_plants WHERE id = ? AND user_id IN {ph}",
            [yard_plant_id] + id_args,
        ).fetchone()
        if row is None:
            flash("Plant entry not found.")
            return redirect(url_for("yard_index"))
        notes = request.form.get("notes", "").strip() or None
        db.execute(
            f"UPDATE yard_plants SET notes = ? WHERE id = ? AND user_id IN {ph}",
            [notes, yard_plant_id] + id_args,
        )
        db.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": True})
        back = request.args.get("back", type=int)
        if back:
            return redirect(url_for("idea_detail", plant_id=back))
        return redirect(url_for("yard_zone_detail", zone_id=row["zone_id"]))

    @app.route("/yard/plants/<int:yard_plant_id>/notes", methods=["POST"])
    @login_required
    def yard_plant_add_note(yard_plant_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        row = db.execute(
            f"SELECT yp.id, yp.plant_name FROM yard_plants yp"
            f" WHERE yp.id = ? AND yp.user_id IN {ph}",
            (yard_plant_id, *id_args),
        ).fetchone()
        if row is None:
            flash("Plant not found.")
            return redirect(url_for("yard_index"))
        notes = request.form.get("notes", "").strip()
        note_date = request.form.get("note_date", "").strip() or _local_today()
        if notes:
            db.execute(
                "INSERT INTO yard_plant_notes (yard_plant_id, user_id, note_date, notes, created_at) VALUES (?, ?, ?, ?, ?)",
                (yard_plant_id, g.user["id"], note_date, notes, datetime.utcnow().isoformat(timespec="seconds")),
            )
            _log_activity(db, g.user["id"], "yard_note_added", row["plant_name"])
            db.commit()
        back = request.form.get("plant_id", type=int)
        if back:
            return redirect(url_for("idea_detail", plant_id=back))
        return redirect(url_for("yard_index"))

    @app.route("/yard/plant-notes/<int:note_id>/delete", methods=["POST"])
    @login_required
    def yard_plant_note_delete(note_id: int):
        db = get_db()
        row = db.execute(
            "SELECT id FROM yard_plant_notes WHERE id = ? AND user_id = ?",
            (note_id, g.user["id"]),
        ).fetchone()
        if row is None:
            flash("Note not found.")
            return redirect(url_for("yard_index"))
        db.execute("DELETE FROM yard_plant_notes WHERE id = ?", (note_id,))
        db.commit()
        back = request.form.get("plant_id", type=int)
        if back:
            return redirect(url_for("idea_detail", plant_id=back))
        return redirect(url_for("yard_index"))

    @app.route("/ideas/<int:plant_id>/add-note", methods=["POST"])
    @login_required
    def plant_add_note(plant_id: int):
        db = get_db()
        plant = db.execute(
            "SELECT id, name FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, g.user["id"]),
        ).fetchone()
        if plant is None:
            flash("Plant not found.")
            return redirect(url_for("ideas_index"))
        notes = request.form.get("notes", "").strip()
        note_date = request.form.get("note_date", "").strip() or _local_today()
        if notes:
            db.execute(
                "INSERT INTO plant_notes (plant_id, user_id, note_date, notes, created_at) VALUES (?, ?, ?, ?, ?)",
                (plant_id, g.user["id"], note_date, notes, datetime.utcnow().isoformat(timespec="seconds")),
            )
            _log_activity(db, g.user["id"], "plant_note_added", plant["name"])
            db.commit()
        return redirect(url_for("idea_detail", plant_id=plant_id))

    @app.route("/ideas/notes/<int:note_id>/delete", methods=["POST"])
    @login_required
    def plant_note_delete(note_id: int):
        db = get_db()
        row = db.execute(
            "SELECT id, plant_id FROM plant_notes WHERE id = ? AND user_id = ?",
            (note_id, g.user["id"]),
        ).fetchone()
        if row is None:
            flash("Note not found.")
            return redirect(url_for("ideas_index"))
        plant_id = row["plant_id"]
        db.execute("DELETE FROM plant_notes WHERE id = ?", (note_id,))
        db.commit()
        return redirect(url_for("idea_detail", plant_id=plant_id))

    # ── Tools (settings + exports) ───────────────────────────────────────────

    @app.route("/settings")
    def settings_redirect():
        return redirect(url_for("tools"))

    def _ai_cost_summary(db, days=30):
        """Estimated Claude spend over the last `days`, overall, per user and per feature."""
        cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat(timespec="seconds")
        rows = db.execute(
            "SELECT a.user_id, u.username, a.feature, a.model, COUNT(*) AS calls,"
            " SUM(a.input_tokens) AS input_tokens, SUM(a.output_tokens) AS output_tokens,"
            " SUM(a.cache_read_tokens) AS cache_read_tokens, SUM(a.cache_write_tokens) AS cache_write_tokens"
            " FROM ai_usage_log a LEFT JOIN users u ON u.id = a.user_id"
            " WHERE a.logged_at >= ?"
            " GROUP BY a.user_id, u.username, a.feature, a.model",
            (cutoff,),
        ).fetchall()
        users, features = {}, {}
        total_cost, total_calls, unpriced = 0.0, 0, set()
        for r in rows:
            cost = _estimate_ai_cost(r["model"], r["input_tokens"], r["output_tokens"],
                                     r["cache_read_tokens"], r["cache_write_tokens"])
            if cost is None:
                unpriced.add(r["model"])
                cost = 0.0
            total_cost += cost
            total_calls += r["calls"]
            u = users.setdefault(r["user_id"], {"username": r["username"] or "(no user)", "calls": 0,
                                                "cost": 0.0, "by_feature": {}})
            u["calls"] += r["calls"]
            u["cost"] += cost
            u["by_feature"][r["feature"]] = u["by_feature"].get(r["feature"], 0.0) + cost
            f = features.setdefault(r["feature"], {"feature": r["feature"], "calls": 0, "cost": 0.0,
                                                   "input_tokens": 0, "output_tokens": 0})
            f["calls"] += r["calls"]
            f["cost"] += cost
            f["input_tokens"] += r["input_tokens"] or 0
            f["output_tokens"] += r["output_tokens"] or 0
        for u in users.values():
            u["top_feature"] = max(u["by_feature"], key=u["by_feature"].get) if u["by_feature"] else ""
        for f in features.values():
            f["avg_input"] = f["input_tokens"] // f["calls"] if f["calls"] else 0
            f["avg_output"] = f["output_tokens"] // f["calls"] if f["calls"] else 0
            f["cost_per_call"] = f["cost"] / f["calls"] if f["calls"] else 0.0
        real_users = [u for uid, u in users.items() if uid is not None]
        return {
            "days": days,
            "total_cost": total_cost,
            "total_calls": total_calls,
            "user_count": len(real_users),
            "cost_per_user": (sum(u["cost"] for u in real_users) / len(real_users)) if real_users else None,
            "users": sorted(users.values(), key=lambda u: -u["cost"])[:25],
            "features": sorted(features.values(), key=lambda f: -f["cost"]),
            "unpriced_models": sorted(unpriced),
        }

    def _log_activity(db, user_id, action, item_name):
        db.execute(
            "INSERT INTO activity_log (user_id, action, item_name, logged_at) VALUES (?, ?, ?, ?)",
            (user_id, action, item_name, datetime.utcnow().isoformat(timespec="seconds")),
        )

    def _shared_user_ids(db, user_id):
        rows = db.execute(
            "SELECT CASE WHEN user_a_id = ? THEN user_b_id ELSE user_a_id END AS pid "
            "FROM garden_shares WHERE (user_a_id = ? OR user_b_id = ?) AND confirmed = 1",
            (user_id, user_id, user_id),
        ).fetchall()
        return [user_id] + [r["pid"] for r in rows]

    def _in_ids(ids):
        return "({})".format(",".join("?" * len(ids))), ids

    def _set_done_for_season(db, user_id, entry_id, plant_name, done):
        """Mark an edible done (or not) for the season. Callers check access and commit."""
        v = 1 if done else 0
        db.execute(
            "UPDATE garden_entries SET done_for_season = ?, never_fertilize = ?, never_water = ?, updated_at = ?,"
            " done_for_season_at = ? WHERE id = ?",
            (v, v, v, datetime.utcnow().isoformat(timespec="seconds"), _local_today() if done else None, entry_id),
        )
        if done:
            # Clear pending alert dates so no alerts fire while done
            db.execute(
                "UPDATE garden_entries SET next_fertilization_date = NULL, planned_fertilization_date = NULL,"
                " next_watering_date = NULL WHERE id = ?",
                (entry_id,),
            )
        _log_activity(db, user_id, "garden_done_season" if done else "garden_undone_season", plant_name)

    _DONE_FOR_SEASON_TOOL = {
        "name": "set_done_for_season",
        "description": "Mark one or more edible garden entries as done for the season (finished, harvested out, "
                       "pulled) or undo that. Done plants are dimmed in the list and stop getting watering and "
                       "fertilization reminders.",
        "input_schema": {
            "type": "object",
            "properties": {
                "entry_ids": {"type": "array", "items": {"type": "integer"}},
                "done": {"type": "boolean", "description": "true = done for the season, false = still growing"},
            },
            "required": ["entry_ids", "done"],
        },
    }

    def _tool_set_done_for_season(db, user_id, inp):
        entry_ids, done = inp.get("entry_ids"), inp.get("done")
        if not isinstance(entry_ids, list) or not entry_ids or not isinstance(done, bool):
            return {"error": "entry_ids (list) and done (true/false) are required"}
        visible = set(_shared_user_ids(db, user_id))
        updated, problems = [], []
        for eid in entry_ids:
            row = db.execute("SELECT id, user_id, plant_name FROM garden_entries WHERE id = ?", (eid,)).fetchone()
            if not row or row["user_id"] not in visible:
                problems.append(f"Entry {eid} not found")
            elif row["user_id"] != user_id:
                problems.append(f"Entry {eid} belongs to your garden partner and is read-only")
            else:
                _set_done_for_season(db, user_id, eid, row["plant_name"], done)
                updated.append(row["plant_name"])
        db.commit()
        if not updated:
            return {"error": "; ".join(problems)}
        return {"ok": True, "updated": updated, "skipped": problems}

    # ── Beds / containers inside yard zones ──────────────────────────────────
    # An edible is "in" a bed when its zone matches and its location_name matches the bed name
    # (trimmed, case-insensitive). Bed rows hold the extra details and notes.
    # Sun exposure is free text. These are the three fixed choices it used to be, kept so a
    # value saved back then still reads properly.
    BED_SUN_OPTIONS = {"full_sun": "Full sun", "part_sun": "Part sun", "shade": "Shade"}
    BED_SUN_MAX = 80
    # Same choices as an edible's location type.
    BED_TYPE_OPTIONS = {"raised_bed": "Raised bed", "container": "Container", "in_ground": "In ground",
                        "greenhouse": "Greenhouse", "grow_bag": "Grow bag", "other": "Other"}
    BED_NAME_MAX = 80
    BED_SIZE_MAX = 60
    BED_SPOT_MAX = 80

    def _zone_beds_by_zone(db, zone_ids):
        """{zone_id: [bed names]} for bed pickers."""
        if not zone_ids:
            return {}
        _ensure_beds_for_zones(db, zone_ids)
        ph, args = _in_ids(list(zone_ids))
        out = {}
        for r in db.execute(
            f"SELECT id, zone_id, name, bed_type FROM yard_beds WHERE zone_id IN {ph} ORDER BY lower(name)", args
        ).fetchall():
            out.setdefault(str(r["zone_id"]), []).append({"id": r["id"], "name": r["name"], "type": r["bed_type"] or ""})
        return out

    def _bed_notes_for_log(db, bed, done_since=None):
        """Bed notes to show in a plant's growth log: all of them, except ones dated on or after
        the day the plant was marked done for the season."""
        if not bed:
            return []
        notes = db.execute(
            "SELECT id, note_date, notes, created_at FROM yard_bed_notes WHERE bed_id = ?", (bed["id"],)
        ).fetchall()
        out = []
        for n in notes:
            when = n["note_date"] or (n["created_at"] or "")[:10]
            if done_since and when >= done_since:
                continue
            out.append({"id": n["id"], "date": when, "notes": n["notes"], "bed_id": bed["id"], "bed_name": bed["name"]})
        return out

    def _ensure_beds_for_zones(db, zone_ids):
        """Keep bed rows in step with the bed names edibles use in these zones: create rows for
        new names (taking the plant's location type as the bed type), and drop auto-created rows
        that are empty again and were never edited."""
        if not zone_ids:
            return
        ph, args = _in_ids([int(z) for z in zone_ids])
        valid_types = ", ".join(f"'{k}'" for k in BED_TYPE_OPTIONS)
        db.execute(
            f"DELETE FROM yard_beds b WHERE b.zone_id IN {ph} AND b.auto_created = 1 AND b.updated_at IS NULL"
            f" AND NOT EXISTS (SELECT 1 FROM yard_bed_notes n WHERE n.bed_id = b.id)"
            f" AND NOT EXISTS (SELECT 1 FROM yard_plants yp WHERE yp.bed_id = b.id)"
            f" AND NOT EXISTS (SELECT 1 FROM garden_entries ge WHERE ge.zone_id = b.zone_id"
            f"                 AND lower(TRIM(ge.location_name)) = lower(b.name))",
            args,
        )
        db.execute(
            f"INSERT INTO yard_beds (zone_id, user_id, name, created_at, auto_created, bed_type)"
            f" SELECT DISTINCT ON (ge.zone_id, lower(TRIM(ge.location_name)))"
            f"        ge.zone_id, z.user_id, left(TRIM(ge.location_name), {BED_NAME_MAX}), ?, 1,"
            f"        CASE WHEN ge.location_type IN ({valid_types}) THEN ge.location_type END"
            f" FROM garden_entries ge JOIN yard_zones z ON z.id = ge.zone_id"
            f" WHERE ge.zone_id IN {ph} AND ge.location_name IS NOT NULL AND TRIM(ge.location_name) != ''"
            # Same bed spelled differently ("Peas bed" / "peas BED"): keep the earliest plant's spelling.
            f" ORDER BY ge.zone_id, lower(TRIM(ge.location_name)), ge.created_at, ge.id"
            f" ON CONFLICT (zone_id, lower(name)) DO NOTHING",
            [datetime.utcnow().isoformat(timespec="seconds")] + args,
        )
        # Beds that came from a location name before beds had a type, and were never edited:
        # take the type from their earliest plant that has one.
        db.execute(
            f"UPDATE yard_beds b SET bed_type = ("
            f"   SELECT ge.location_type FROM garden_entries ge WHERE ge.zone_id = b.zone_id"
            f"   AND lower(TRIM(ge.location_name)) = lower(b.name) AND ge.location_type IN ({valid_types})"
            f"   ORDER BY ge.created_at, ge.id LIMIT 1)"
            f" WHERE b.zone_id IN {ph} AND b.bed_type IS NULL AND b.auto_created = 1 AND b.updated_at IS NULL"
            f" AND EXISTS (SELECT 1 FROM garden_entries ge WHERE ge.zone_id = b.zone_id"
            f"             AND lower(TRIM(ge.location_name)) = lower(b.name) AND ge.location_type IN ({valid_types}))",
            args,
        )
        db.commit()

    def _location_type_for(db, zone_id, location_name, submitted):
        """An edible's location type: its bed's type when the bed already has one, else what was submitted."""
        submitted = (submitted or "").strip() or None
        name = (location_name or "").strip()
        if zone_id and name:
            bed = db.execute(
                "SELECT bed_type FROM yard_beds WHERE zone_id = ? AND lower(name) = lower(?)", (zone_id, name)
            ).fetchone()
            if bed and bed["bed_type"]:
                return bed["bed_type"]
        return submitted

    def _zone_beds(db, zone_id):
        """The zone's beds, each with plant_count = this season's edibles + its ornamentals."""
        beds = [dict(b) for b in db.execute(
            "SELECT b.*,"
            " (SELECT COUNT(*) FROM yard_plants yp WHERE yp.bed_id = b.id) AS plant_count,"
            " (SELECT COUNT(*) FROM yard_bed_notes n WHERE n.bed_id = b.id) AS note_count"
            " FROM yard_beds b WHERE b.zone_id = ? ORDER BY lower(b.name)",
            (zone_id,),
        ).fetchall()]
        edibles = db.execute(
            "SELECT id, planted_date, done_for_season, lower(TRIM(location_name)) AS bed_key"
            " FROM garden_entries WHERE zone_id = ? AND location_name IS NOT NULL",
            (zone_id,),
        ).fetchall()
        current, _ = _split_by_season(db, edibles, int(_local_today()[:4]))
        per_bed = {}
        for e in current:
            per_bed[e["bed_key"]] = per_bed.get(e["bed_key"], 0) + 1
        for b in beds:
            b["plant_count"] += per_bed.get(b["name"].lower(), 0)
        return beds

    def _get_bed(db, bed_id):
        """The bed if the current user (or their garden partner) owns its zone, else None."""
        ph, id_args = _in_ids(_shared_user_ids(db, g.user["id"]))
        return db.execute(
            f"SELECT b.*, z.name AS zone_name FROM yard_beds b JOIN yard_zones z ON z.id = b.zone_id"
            f" WHERE b.id = ? AND z.user_id IN {ph}",
            [bed_id] + id_args,
        ).fetchone()

    def _bed_summary(db, bed, max_notes=5):
        """One line describing a bed for the AI assistants, or None if it has no details."""
        parts = []
        if bed.get("bed_type"):
            parts.append(BED_TYPE_OPTIONS.get(bed["bed_type"], bed["bed_type"]))
        if bed.get("size"):
            parts.append(f"size {bed['size']}")
        if bed["sun_exposure"]:
            parts.append(BED_SUN_OPTIONS.get(bed["sun_exposure"], bed["sun_exposure"]))
        if bed["soil_notes"]:
            parts.append(f"soil/amendments: {bed['soil_notes']}")
        notes = db.execute(
            "SELECT note_date, notes FROM yard_bed_notes WHERE bed_id = ?"
            " ORDER BY note_date DESC NULLS LAST, created_at DESC LIMIT ?",
            (bed["id"], max_notes),
        ).fetchall()
        if notes:
            parts.append("bed notes: " + "; ".join(
                (f"({n['note_date']}) " if n["note_date"] else "") + n["notes"] for n in notes))
        return "; ".join(parts) or None

    def _beds_context_text(db, owner_ids):
        """Every bed in the user's (and partner's) zones, with ids so the assistants can edit them."""
        ensure_ph, ensure_args = _in_ids(owner_ids)
        zone_ids = [r["id"] for r in db.execute(
            f"SELECT id FROM yard_zones WHERE user_id IN {ensure_ph}", ensure_args).fetchall()]
        _ensure_beds_for_zones(db, zone_ids)
        ph, args = _in_ids(owner_ids)
        beds = db.execute(
            f"SELECT b.*, z.name AS zone_name FROM yard_beds b JOIN yard_zones z ON z.id = b.zone_id"
            f" WHERE z.user_id IN {ph} ORDER BY lower(z.name), lower(b.name)",
            args,
        ).fetchall()
        lines = []
        for b in beds:
            summary = _bed_summary(db, b, max_notes=3) or "no details yet"
            lines.append(f"  - ID {b['id']}: {b['name']} (zone {b['zone_name']}): {summary}")
        return "\n".join(lines)

    _BED_TOOLS = [
        {
            "name": "update_beds",
            "description": "Update details of one or more beds/containers (use bed IDs from the beds list). "
                           "Only the fields you pass change; an empty string clears that field. For soil_notes, "
                           "soil_mode 'append' (default) adds to what's there, 'replace' overwrites it.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "bed_ids": {"type": "array", "items": {"type": "integer"}},
                    "bed_type": {"type": "string", "enum": [""] + list(BED_TYPE_OPTIONS)},
                    "size": {"type": "string", "description": "e.g. '4x8 ft', '15 gal'"},
                    "sun_exposure": {"type": "string", "description": "Free text, e.g. 'Full sun', 'morning sun only'"},
                    "soil_notes": {"type": "string", "description": "Soil type, compost or amendments"},
                    "soil_mode": {"type": "string", "enum": ["append", "replace"]},
                },
                "required": ["bed_ids"],
            },
        },
        {
            "name": "add_bed_note",
            "description": "Add a dated note to one or more beds/containers, e.g. 'Added 2in compost'. "
                           "Bed notes also show in the growth log of every plant in that bed.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "bed_ids": {"type": "array", "items": {"type": "integer"}},
                    "note": {"type": "string"},
                    "note_date": {"type": "string", "description": "YYYY-MM-DD, defaults to today"},
                },
                "required": ["bed_ids", "note"],
            },
        },
    ]

    def _visible_beds(db, user_id, bed_ids):
        """{id: bed row} for the requested beds the user (or their garden partner) can edit, plus problems."""
        ph, args = _in_ids(_shared_user_ids(db, user_id))
        found, problems = {}, []
        for bid in bed_ids:
            row = db.execute(
                f"SELECT b.* FROM yard_beds b JOIN yard_zones z ON z.id = b.zone_id WHERE b.id = ? AND z.user_id IN {ph}",
                [bid] + args,
            ).fetchone() if isinstance(bid, int) else None
            if row:
                found[bid] = row
            else:
                problems.append(f"Bed {bid} not found")
        return found, problems

    def _tool_update_beds(db, user_id, inp):
        bed_ids = inp.get("bed_ids")
        if not isinstance(bed_ids, list) or not bed_ids:
            return {"error": "bed_ids (list) is required"}
        fields = {k: inp[k] for k in ("bed_type", "size", "sun_exposure", "soil_notes") if isinstance(inp.get(k), str)}
        if not fields:
            return {"error": "Nothing to update: pass bed_type, size, sun_exposure or soil_notes"}
        if "bed_type" in fields and fields["bed_type"] and fields["bed_type"] not in BED_TYPE_OPTIONS:
            return {"error": f"bed_type must be one of: {', '.join(BED_TYPE_OPTIONS)}"}
        beds, problems = _visible_beds(db, user_id, bed_ids)
        append = inp.get("soil_mode", "append") != "replace"
        now = datetime.utcnow().isoformat(timespec="seconds")
        updated = []
        for bed in beds.values():
            vals = {
                "bed_type": fields["bed_type"] or None if "bed_type" in fields else bed["bed_type"],
                "size": (fields["size"].strip()[:BED_SIZE_MAX] or None) if "size" in fields else bed["size"],
                "sun_exposure": (fields["sun_exposure"].strip()[:BED_SUN_MAX] or None)
                                if "sun_exposure" in fields else bed["sun_exposure"],
                "soil_notes": bed["soil_notes"],
            }
            if "soil_notes" in fields:
                new_soil = fields["soil_notes"].strip()
                old_soil = (bed["soil_notes"] or "").strip()
                if append and new_soil and old_soil:
                    vals["soil_notes"] = old_soil if new_soil.lower() in old_soil.lower() else f"{old_soil}; {new_soil}"
                else:
                    vals["soil_notes"] = new_soil or None
            db.execute(
                "UPDATE yard_beds SET bed_type = ?, size = ?, sun_exposure = ?, soil_notes = ?, updated_at = ? WHERE id = ?",
                (vals["bed_type"], vals["size"], vals["sun_exposure"], vals["soil_notes"], now, bed["id"]),
            )
            if vals["bed_type"] and vals["bed_type"] != bed["bed_type"]:
                db.execute(
                    "UPDATE garden_entries SET location_type = ? WHERE zone_id = ? AND lower(TRIM(location_name)) = lower(?)",
                    (vals["bed_type"], bed["zone_id"], bed["name"]),
                )
            _log_activity(db, user_id, "bed_updated", bed["name"])
            updated.append(bed["name"])
        db.commit()
        if not updated:
            return {"error": "; ".join(problems)}
        return {"ok": True, "updated": updated, "skipped": problems}

    def _tool_add_bed_note(db, user_id, inp):
        bed_ids, note = inp.get("bed_ids"), (inp.get("note") or "").strip()
        if not isinstance(bed_ids, list) or not bed_ids or not note:
            return {"error": "bed_ids (list) and note are required"}
        raw_date = (inp.get("note_date") or "").strip()
        note_date = raw_date if _ISO_DATE_RE.match(raw_date) else _local_today()
        beds, problems = _visible_beds(db, user_id, bed_ids)
        now = datetime.utcnow().isoformat(timespec="seconds")
        for bed in beds.values():
            db.execute(
                "INSERT INTO yard_bed_notes (bed_id, user_id, note_date, notes, created_at) VALUES (?, ?, ?, ?, ?)",
                (bed["id"], user_id, note_date, note, now),
            )
            _log_activity(db, user_id, "bed_note_added", bed["name"])
        db.commit()
        if not beds:
            return {"error": "; ".join(problems)}
        return {"ok": True, "added_to": [b["name"] for b in beds.values()], "skipped": problems}

    def _bed_for_entry(db, entry):
        if not entry["zone_id"] or not (entry["location_name"] or "").strip():
            return None
        return db.execute(
            "SELECT * FROM yard_beds WHERE zone_id = ? AND lower(name) = lower(?)",
            (entry["zone_id"], entry["location_name"].strip()),
        ).fetchone()

    def _shared_user_names(db, user_id):
        """Return {partner_user_id: username} for all confirmed garden-share partners."""
        rows = db.execute(
            "SELECT CASE WHEN gs.user_a_id = ? THEN gs.user_b_id ELSE gs.user_a_id END AS pid, u.username "
            "FROM garden_shares gs "
            "JOIN users u ON u.id = CASE WHEN gs.user_a_id = ? THEN gs.user_b_id ELSE gs.user_a_id END "
            "WHERE (gs.user_a_id = ? OR gs.user_b_id = ?) AND gs.confirmed = 1",
            (user_id, user_id, user_id, user_id),
        ).fetchall()
        return {r["pid"]: r["username"] for r in rows}

    def _user_stats(db, user_id, created_at_str):
        plants  = db.execute("SELECT COUNT(*) AS n FROM plants WHERE user_id = ?",        (user_id,)).fetchone()["n"]
        zones   = db.execute("SELECT COUNT(*) AS n FROM yard_zones WHERE user_id = ?",    (user_id,)).fetchone()["n"]
        garden  = db.execute("SELECT COUNT(*) AS n FROM garden_entries WHERE user_id = ?",(user_id,)).fetchone()["n"]
        log_row = db.execute(
            "SELECT COUNT(*) AS n, MAX(logged_in_at) AS last FROM login_log WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        login_count = log_row["n"] or 0
        last_login  = log_row["last"]
        try:
            created = datetime.fromisoformat(created_at_str)
            weeks   = max(1.0, (datetime.utcnow() - created).days / 7.0)
        except Exception:
            weeks = 1.0
        avg_per_week = round(login_count / weeks, 1)
        week_since = (datetime.utcnow() - timedelta(days=7)).isoformat(timespec="seconds")
        activity_rows = db.execute(
            "SELECT action, item_name, logged_at FROM activity_log"
            " WHERE user_id = ? AND logged_at >= ? ORDER BY logged_at ASC",
            (user_id, week_since),
        ).fetchall()
        login_rows = db.execute(
            "SELECT logged_in_at FROM login_log"
            " WHERE user_id = ? AND logged_in_at >= ? ORDER BY logged_in_at ASC",
            (user_id, week_since),
        ).fetchall()

        _METHOD_LABELS = {
            "name": "by name", "photo": "from photo", "label": "from label",
            "url": "by URL", "library": "from library",
        }
        day_data: dict = {}

        def _day(day_str):
            return day_data.setdefault(day_str, {
                "logins": 0, "plant_entries": [], "yard_entries": [],
                "zones": [], "garden_entries": [], "chat_queries": [],
                "garden_notes": [], "tags": [], "suggestion_adds": [],
                "notes": [], "edits": [], "deletions": [], "photos": [],
                "done_season": [],
                "watering": [], "watered_all": None,
                "fertilization": [], "diary_opens": 0, "diary_prints": 0,
                "_sp": set(), "_sy": set(),
            })

        for row in login_rows:
            _day(row["logged_in_at"][:10])["logins"] += 1

        for row in activity_rows:
            d = _day(row["logged_at"][:10])
            act = row["action"]
            name = (row["item_name"] or "").strip()
            if not name:
                continue
            if act.startswith("plant_added"):
                if name not in d["_sp"]:
                    d["_sp"].add(name)
                    suffix = act[len("plant_added"):].lstrip("_")
                    d["plant_entries"].append({"name": name, "method_label": _METHOD_LABELS.get(suffix, "")})
            elif act.startswith("yard_plant_added"):
                if name not in d["_sy"]:
                    d["_sy"].add(name)
                    suffix = act[len("yard_plant_added"):].lstrip("_")
                    d["yard_entries"].append({"name": name, "method_label": _METHOD_LABELS.get(suffix, "")})
            elif act == "zone_added" and name not in d["zones"]:
                d["zones"].append(name)
            elif act == "garden_entry_added" and name not in d["garden_entries"]:
                d["garden_entries"].append(name)
            elif act in ("garden_chat", "plant_chat", "home_chat"):
                d["chat_queries"].append(name)
            elif act == "tag_applied":
                d["tags"].append(name)
            elif act == "suggestion_added" and name not in d.get("suggestion_adds", []):
                d.setdefault("suggestion_adds", []).append(name)
            elif act in ("plant_note_added", "yard_note_added"):
                d["notes"].append(name)
            elif act in ("garden_entry_edited",):
                if name not in d["edits"]:
                    d["edits"].append(name)
            elif act in ("plant_deleted", "garden_entry_deleted"):
                d["deletions"].append(name)
            elif act == "photo_uploaded":
                d["photos"].append(name)
            elif act == "garden_entry_duplicated":
                if name not in d["garden_entries"]:
                    d["garden_entries"].append(name)
            elif act == "garden_done_season":
                d["done_season"].append({"name": name, "action": "done"})
            elif act == "garden_undone_season":
                d["done_season"].append({"name": name, "action": "undone"})
            elif act == "watered":
                d["watering"].append(name)
            elif act == "watered_all":
                d["watered_all"] = name
            elif act == "fertilized":
                d["fertilization"].append(name)
            elif act == "diary_opened":
                d["diary_opens"] += 1
            elif act == "diary_print":
                d["diary_prints"] += 1

        note_rows = db.execute(
            "SELECT gp.created_at, gp.image_path, gp.is_fertilization, gp.fertilizer_type,"
            " gp.fertilization_date, gp.notes, ge.plant_name"
            " FROM garden_photos gp JOIN garden_entries ge ON ge.id = gp.entry_id"
            " WHERE gp.user_id = ? AND gp.created_at >= ? ORDER BY gp.created_at ASC",
            (user_id, week_since),
        ).fetchall()
        for row in note_rows:
            _day(row["created_at"][:10])["garden_notes"].append({
                "plant_name": row["plant_name"],
                "has_photo": bool(row["image_path"]),
                "is_fertilization": bool(row["is_fertilization"]),
                "fertilizer_type": row["fertilizer_type"],
                "fertilization_date": row["fertilization_date"],
                "note_text": (row["notes"] or "")[:120],
            })

        today = date.fromisoformat(_local_today())
        week_activity = []
        for day_str in sorted(day_data.keys(), reverse=True):
            try:
                day_date = datetime.strptime(day_str, "%Y-%m-%d").date()
            except Exception:
                continue
            diff = (today - day_date).days
            if diff <= 0:
                date_label = "Today"
            elif diff == 1:
                date_label = "Yesterday"
            else:
                date_label = day_date.strftime("%a %b %-d")
            entry = {k: v for k, v in day_data[day_str].items() if not k.startswith("_")}
            entry["date_label"] = date_label
            entry["day_str"] = day_str
            week_activity.append(entry)

        return {
            "plants": plants, "zones": zones, "garden": garden,
            "login_count": login_count, "last_login": last_login,
            "avg_per_week": avg_per_week,
            "week_activity": week_activity,
        }

    def _user_stats_batch(db, users):
        """Like _user_stats but fetches all users in 7 queries instead of 7 per user."""
        if not users:
            return {}
        uids = [u["id"] for u in users]
        ph = "({})".format(",".join(["?"] * len(uids)))
        week_since = (datetime.utcnow() - timedelta(days=7)).isoformat(timespec="seconds")

        plant_counts = {r["user_id"]: r["n"] for r in db.execute(
            f"SELECT user_id, COUNT(*) AS n FROM plants WHERE user_id IN {ph} GROUP BY user_id", uids)}
        zone_counts = {r["user_id"]: r["n"] for r in db.execute(
            f"SELECT user_id, COUNT(*) AS n FROM yard_zones WHERE user_id IN {ph} GROUP BY user_id", uids)}
        garden_counts = {r["user_id"]: r["n"] for r in db.execute(
            f"SELECT user_id, COUNT(*) AS n FROM garden_entries WHERE user_id IN {ph} GROUP BY user_id", uids)}
        login_agg = {}
        for r in db.execute(
            f"SELECT user_id, COUNT(*) AS n, MAX(logged_in_at) AS last FROM login_log WHERE user_id IN {ph} GROUP BY user_id", uids
        ):
            login_agg[r["user_id"]] = {"n": r["n"], "last": r["last"]}

        act_by_uid = {uid: [] for uid in uids}
        for r in db.execute(
            f"SELECT user_id, action, item_name, logged_at FROM activity_log"
            f" WHERE user_id IN {ph} AND logged_at >= ? ORDER BY logged_at ASC",
            uids + [week_since],
        ):
            act_by_uid[r["user_id"]].append(r)

        login_by_uid = {uid: [] for uid in uids}
        for r in db.execute(
            f"SELECT user_id, logged_in_at FROM login_log"
            f" WHERE user_id IN {ph} AND logged_in_at >= ? ORDER BY logged_in_at ASC",
            uids + [week_since],
        ):
            login_by_uid[r["user_id"]].append(r)

        notes_by_uid = {uid: [] for uid in uids}
        try:
            for r in db.execute(
                f"SELECT gp.user_id, gp.created_at, gp.image_path, gp.is_fertilization,"
                " gp.fertilizer_type, gp.fertilization_date, gp.notes, ge.plant_name"
                " FROM garden_photos gp JOIN garden_entries ge ON ge.id = gp.entry_id"
                f" WHERE gp.user_id IN {ph} AND gp.created_at >= ? ORDER BY gp.created_at ASC",
                uids + [week_since],
            ):
                notes_by_uid[r["user_id"]].append(r)
        except Exception:
            # fertilization columns may not exist yet; rollback aborted txn so subsequent
            # queries in the same request can still run, then skip garden notes
            try:
                db.rollback()
            except Exception:
                pass

        _METHOD_LABELS = {
            "name": "by name", "photo": "from photo", "label": "from label",
            "url": "by URL", "library": "from library",
        }
        today_local = date.fromisoformat(_local_today())
        result = {}
        for u in users:
            uid = u["id"]
            lg = login_agg.get(uid, {"n": 0, "last": None})
            login_count = lg["n"]
            try:
                created = datetime.fromisoformat(u["created_at"])
                weeks = max(1.0, (datetime.utcnow() - created).days / 7.0)
            except Exception:
                weeks = 1.0
            day_data = {}

            def _day(ds, _dd=day_data):
                return _dd.setdefault(ds, {
                    "logins": 0, "plant_entries": [], "yard_entries": [],
                    "zones": [], "garden_entries": [], "chat_queries": [],
                    "garden_notes": [], "tags": [], "suggestion_adds": [],
                    "notes": [], "edits": [], "deletions": [], "photos": [],
                    "done_season": [],
                    "watering": [], "watered_all": None,
                    "fertilization": [], "diary_opens": 0, "diary_prints": 0,
                    "_sp": set(), "_sy": set(),
                })

            for row in login_by_uid[uid]:
                _day(row["logged_in_at"][:10])["logins"] += 1
            for row in act_by_uid[uid]:
                d = _day(row["logged_at"][:10])
                act = row["action"]
                name = (row["item_name"] or "").strip()
                if not name:
                    continue
                if act.startswith("plant_added"):
                    if name not in d["_sp"]:
                        d["_sp"].add(name)
                        suffix = act[len("plant_added"):].lstrip("_")
                        d["plant_entries"].append({"name": name, "method_label": _METHOD_LABELS.get(suffix, "")})
                elif act.startswith("yard_plant_added"):
                    if name not in d["_sy"]:
                        d["_sy"].add(name)
                        suffix = act[len("yard_plant_added"):].lstrip("_")
                        d["yard_entries"].append({"name": name, "method_label": _METHOD_LABELS.get(suffix, "")})
                elif act == "zone_added" and name not in d["zones"]:
                    d["zones"].append(name)
                elif act == "garden_entry_added" and name not in d["garden_entries"]:
                    d["garden_entries"].append(name)
                elif act in ("garden_chat", "plant_chat", "home_chat"):
                    d["chat_queries"].append(name)
                elif act == "tag_applied":
                    d["tags"].append(name)
                elif act == "suggestion_added" and name not in d.get("suggestion_adds", []):
                    d.setdefault("suggestion_adds", []).append(name)
                elif act in ("plant_note_added", "yard_note_added"):
                    d["notes"].append(name)
                elif act == "garden_entry_edited" and name not in d["edits"]:
                    d["edits"].append(name)
                elif act in ("plant_deleted", "garden_entry_deleted"):
                    d["deletions"].append(name)
                elif act == "photo_uploaded":
                    d["photos"].append(name)
                elif act == "garden_entry_duplicated" and name not in d["garden_entries"]:
                    d["garden_entries"].append(name)
                elif act == "garden_done_season":
                    d["done_season"].append({"name": name, "action": "done"})
                elif act == "garden_undone_season":
                    d["done_season"].append({"name": name, "action": "undone"})
                elif act == "watered":
                    d["watering"].append(name)
                elif act == "watered_all":
                    d["watered_all"] = name
                elif act == "fertilized":
                    d["fertilization"].append(name)
                elif act == "diary_opened":
                    d["diary_opens"] += 1
                elif act == "diary_print":
                    d["diary_prints"] += 1
            for row in notes_by_uid[uid]:
                _day(row["created_at"][:10])["garden_notes"].append({
                    "plant_name": row["plant_name"],
                    "has_photo": bool(row["image_path"]),
                    "is_fertilization": bool(row["is_fertilization"]),
                    "fertilizer_type": row["fertilizer_type"],
                    "fertilization_date": row["fertilization_date"],
                    "note_text": (row["notes"] or "")[:120],
                })

            week_activity = []
            for day_str in sorted(day_data.keys(), reverse=True):
                try:
                    day_date = datetime.strptime(day_str, "%Y-%m-%d").date()
                except Exception:
                    continue
                diff = (today_local - day_date).days
                if diff <= 0:
                    date_label = "Today"
                elif diff == 1:
                    date_label = "Yesterday"
                else:
                    date_label = day_date.strftime("%a %b %-d")
                entry = {k: v for k, v in day_data[day_str].items() if not k.startswith("_")}
                entry["date_label"] = date_label
                entry["day_str"] = day_str
                week_activity.append(entry)

            result[uid] = {
                "plants": plant_counts.get(uid, 0),
                "zones": zone_counts.get(uid, 0),
                "garden": garden_counts.get(uid, 0),
                "login_count": login_count,
                "last_login": lg["last"],
                "avg_per_week": round(login_count / weeks, 1),
                "week_activity": week_activity,
            }
        return result

    @app.route("/tools")
    @login_required
    def tools():
        users_with_stats = []
        perenual_log = []
        db = get_db()
        chat_error_log = []
        if g.user.get("is_admin"):
            rows = db.execute(
                "SELECT id, username, is_admin, created_at FROM users ORDER BY created_at ASC"
            ).fetchall()
            stats_by_uid = _user_stats_batch(db, rows)
            for u in rows:
                users_with_stats.append({"user": u, "stats": stats_by_uid[u["id"]]})
            users_with_stats.sort(key=lambda x: x["stats"].get("last_login") or "", reverse=True)
            perenual_log = db.execute(
                "SELECT pl.query, pl.result_count, pl.logged_at, u.username"
                " FROM perenual_log pl LEFT JOIN users u ON u.id = pl.user_id"
                " ORDER BY pl.logged_at DESC LIMIT 200"
            ).fetchall()
            chat_error_log = db.execute(
                "SELECT username, user_message, error_type, error_detail, logged_at"
                " FROM chat_error_log ORDER BY logged_at DESC LIMIT 200"
            ).fetchall()
            app_error_log = db.execute(
                "SELECT path, method, username, error_type, error_detail, logged_at"
                " FROM app_error_log ORDER BY logged_at DESC LIMIT 200"
            ).fetchall()
            ai_chat_entries = db.execute(
                "SELECT username, context, plant_name, user_message, logged_at"
                " FROM ai_chat_log ORDER BY logged_at DESC LIMIT 300"
            ).fetchall()
            suggestion_adds = db.execute(
                "SELECT al.item_name, al.logged_at, u.username"
                " FROM activity_log al JOIN users u ON u.id = al.user_id"
                " WHERE al.action = 'suggestion_added'"
                " ORDER BY al.logged_at DESC LIMIT 100"
            ).fetchall()
            care_activity = db.execute(
                "SELECT al.action, al.item_name, al.logged_at, u.username"
                " FROM activity_log al JOIN users u ON u.id = al.user_id"
                " WHERE al.action IN ('watered', 'watered_all', 'fertilized', 'garden_done_season', 'garden_undone_season')"
                " ORDER BY al.logged_at DESC LIMIT 300"
            ).fetchall()
            diary_activity = db.execute(
                "SELECT al.action, al.item_name, al.logged_at, u.username"
                " FROM activity_log al JOIN users u ON u.id = al.user_id"
                " WHERE al.action IN ('diary_opened', 'diary_print', 'diary_prompt_shown', 'edibles_past_season',"
                " 'season_wrapup_opened', 'season_wrapup_done', 'season_wrapup_dismissed', 'plant_again')"
                " ORDER BY al.logged_at DESC LIMIT 200"
            ).fetchall()
            bed_activity = db.execute(
                "SELECT al.action, al.item_name, al.logged_at, u.username"
                " FROM activity_log al JOIN users u ON u.id = al.user_id"
                " WHERE al.action IN ('bed_added', 'bed_updated', 'bed_note_added', 'bed_merged')"
                " ORDER BY al.logged_at DESC LIMIT 200"
            ).fetchall()
            ai_cost = _ai_cost_summary(db)
            feedback_reports = db.execute(
                "SELECT id, username, contact_email, kind, message, page, device, screenshot_path, error_id,"
                " created_at, emailed FROM feedback_reports ORDER BY id DESC LIMIT 100"
            ).fetchall()
            account_activity = db.execute(
                "SELECT al.action, al.item_name, al.logged_at, u.username"
                " FROM activity_log al JOIN users u ON u.id = al.user_id"
                " WHERE al.action IN ('password_reset_request', 'password_reset_email', 'password_reset_done',"
                " 'location_confirmed', 'location_changed_home')"
                " ORDER BY al.logged_at DESC LIMIT 200"
            ).fetchall()
            tip_questions = db.execute(
                "SELECT al.item_name, al.logged_at, u.username"
                " FROM activity_log al JOIN users u ON u.id = al.user_id"
                " WHERE al.action = 'tip_question'"
                " ORDER BY al.logged_at DESC LIMIT 200"
            ).fetchall()
        else:
            ai_chat_entries = []
            suggestion_adds = []
            app_error_log = []
            care_activity = []
            diary_activity = []
            bed_activity = []
            tip_questions = []
            ai_cost = None
            account_activity = []
            feedback_reports = []
        uid = g.user["id"]
        share_rows = db.execute(
            "SELECT gs.id, gs.confirmed, gs.requested_by, u.username AS partner_name "
            "FROM garden_shares gs "
            "JOIN users u ON u.id = CASE WHEN gs.user_a_id = ? THEN gs.user_b_id ELSE gs.user_a_id END "
            "WHERE gs.user_a_id = ? OR gs.user_b_id = ?",
            (uid, uid, uid),
        ).fetchall()
        garden_shares        = [{"id": r["id"], "partner_name": r["partner_name"]} for r in share_rows if r["confirmed"]]
        garden_shares_in     = [{"id": r["id"], "partner_name": r["partner_name"]} for r in share_rows if not r["confirmed"] and r["requested_by"] != uid]
        garden_shares_out    = [{"id": r["id"], "partner_name": r["partner_name"]} for r in share_rows if not r["confirmed"] and r["requested_by"] == uid]
        this_year = int(_local_today()[:4])
        past_diary_years = [y for y in _diary_years(db, _shared_user_ids(db, uid), this_year) if y != this_year]
        return render_template("settings.html", user=g.user, all_users=users_with_stats,
                               past_diary_years=past_diary_years,
                               perenual_log=perenual_log,
                               chat_error_log=chat_error_log,
                               app_error_log=app_error_log,
                               care_activity=care_activity,
                               diary_activity=diary_activity,
                               bed_activity=bed_activity,
                               tip_questions=tip_questions,
                               ai_cost=ai_cost,
                               feedback_reports=feedback_reports,
                               feedback_kinds=_FEEDBACK_KINDS,
                               account_activity=account_activity,
                               privacy_kinds=_PRIVACY_KINDS,
                               user_email_enabled=_emailer.user_email_enabled(),
                               admin_email_enabled=_emailer.admin_email_enabled(),
                               ai_chat_entries=ai_chat_entries,
                               suggestion_adds=suggestion_adds,
                               garden_shares=garden_shares,
                               garden_shares_in=garden_shares_in,
                               garden_shares_out=garden_shares_out,
                               plantid_configured=bool(os.environ.get("PLANT_ID_API_KEY", "").strip()),
                               gemini_configured=bool(os.environ.get("GEMINI_API_KEY", "").strip()),
                               claude_configured=bool(os.environ.get("ANTHROPIC_API_KEY", "").strip()),
                               changelog=WHATS_NEW_CHANGELOG)

    @app.route("/admin/users/<int:target_id>", methods=["GET", "POST"])
    @login_required
    def admin_user_detail(target_id):
        if not g.user.get("is_admin"):
            return redirect(url_for("tools"))
        db = get_db()
        target = db.execute(
            "SELECT id, username, is_admin, created_at FROM users WHERE id = ?", (target_id,)
        ).fetchone()
        if target is None:
            flash("User not found.")
            return redirect(url_for("tools"))
        if request.method == "POST":
            new_password = request.form.get("new_password", "").strip()
            if not new_password:
                flash("New password is required.")
            elif len(new_password) < 8:
                flash("Password must be at least 8 characters.")
            else:
                db.execute(
                    "UPDATE users SET password_hash = ? WHERE id = ?",
                    (generate_password_hash(new_password), target_id),
                )
                db.commit()
                flash(f"Password reset for {target['username']}.")
            return redirect(url_for("admin_user_detail", target_id=target_id))
        stats = _user_stats(db, target_id, target["created_at"])
        return render_template("admin_user_detail.html", target=target, stats=stats)

    @app.route("/admin/impersonate/<int:target_id>", methods=["POST"])
    @login_required
    def admin_impersonate(target_id):
        if not g.user.get("is_admin") or g.real_admin:
            return redirect(url_for("dashboard"))
        db = get_db()
        target = db.execute("SELECT id FROM users WHERE id = ?", (target_id,)).fetchone()
        if target is None:
            flash("User not found.")
            return redirect(url_for("tools"))
        session["impersonating_id"] = target_id
        return redirect(url_for("dashboard"))

    @app.route("/admin/impersonate/stop", methods=["POST"])
    @login_required
    def admin_impersonate_stop():
        session.pop("impersonating_id", None)
        return redirect(url_for("tools"))

    @app.route("/admin/reset-password", methods=["POST"])
    @login_required
    def admin_reset_password():
        if not g.user.get("is_admin"):
            return jsonify(error="Forbidden"), 403
        user_id = request.form.get("user_id", "").strip()
        new_password = request.form.get("new_password", "").strip()
        if not user_id or not new_password:
            flash("User and new password are required.")
            return redirect(url_for("tools"))
        if len(new_password) < 8:
            flash("Password must be at least 8 characters.")
            return redirect(url_for("tools"))
        db = get_db()
        target = db.execute("SELECT id, username FROM users WHERE id = ?", (user_id,)).fetchone()
        if target is None:
            flash("User not found.")
            return redirect(url_for("tools"))
        db.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(new_password), user_id),
        )
        db.commit()
        flash(f"Password reset for {target['username']}.")
        return redirect(url_for("tools"))

    @app.route("/export/library.csv")
    @login_required
    def export_library_csv():
        db = get_db()
        uid = g.user["id"]
        plants = db.execute(
            "SELECT * FROM plants WHERE user_id = ? ORDER BY name ASC", (uid,)
        ).fetchall()
        tags_map = {}
        notes_map = {}
        if plants:
            pids = [p["id"] for p in plants]
            ph = ",".join("?" * len(pids))
            for row in db.execute(
                f"SELECT pt.plant_id, t.name FROM plant_tags pt JOIN tags t ON t.id = pt.tag_id WHERE pt.plant_id IN ({ph}) ORDER BY t.name ASC",
                pids,
            ).fetchall():
                tags_map.setdefault(row["plant_id"], []).append(row["name"])
            for row in db.execute(
                f"SELECT plant_id, note_date, notes FROM plant_notes WHERE plant_id IN ({ph}) ORDER BY note_date ASC NULLS LAST, created_at ASC",
                pids,
            ).fetchall():
                entry = f"{str(row['note_date'])[:10]}: {row['notes']}" if row["note_date"] else row["notes"]
                notes_map.setdefault(row["plant_id"], []).append(entry)
        out = io.StringIO()
        w = csv.writer(out)

        def _yn(val):
            if val is None or val == "":
                return ""
            s = str(val).strip().lower()
            if s in ("1", "true", "yes"):
                return "Yes"
            if s in ("0", "false", "no"):
                return "No"
            return str(val)

        w.writerow([
            "Name", "Scientific Name", "Sun", "Lifecycle", "Evergreen Status",
            "Plant Form", "Height Category", "Size", "Flowering Schedule",
            "Water Needs", "Deadheading", "Deer Resistant", "PNW Native",
            "Tags", "Description", "Notes", "Notes Log", "Source",
            "Last Fertilized", "Fertilizer Type", "Next Fertilization Date",
            "Last Watered", "Next Watering Date",
            "Added Date",
        ])
        for p in plants:
            w.writerow([
                p["name"], p["scientific_name"] or "", p["sun_exposure"] or "",
                p["lifecycle"] or "", p["evergreen_status"] or "",
                p["plant_form"] or "", p["height_category"] or "", p["size_info"] or "",
                p["flowering_schedule"] or "",
                p["water_needs"] or "", _yn(p["deadheading"]) if p["deadheading"] is not None else "",
                _yn(p["deer_resistant"]) if p["deer_resistant"] is not None else "",
                _yn(p["pnw_native"]) if p["pnw_native"] is not None else "",
                ", ".join(tags_map.get(p["id"], [])),
                p["description"] or "", p["notes"] or "",
                "\n".join(notes_map.get(p["id"], [])),
                p["source_note"] or "",
                str(p["last_fertilized_date"])[:10] if p.get("last_fertilized_date") else "",
                p["last_fertilizer_type"] or "" if p.get("last_fertilizer_type") else "",
                str(p["next_fertilization_date"])[:10] if p.get("next_fertilization_date") else "",
                str(p["last_watered_date"])[:10] if p.get("last_watered_date") else "",
                str(p["next_watering_date"])[:10] if p.get("next_watering_date") else "",
                str(p["created_at"])[:10] if p["created_at"] else "",
            ])
        return Response(
            "﻿" + out.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition": 'attachment; filename="gardenpal-library.csv"'},
        )

    @app.route("/export/yard.csv")
    @login_required
    def export_yard_csv():
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        rows = db.execute(
            f"""
            SELECT yp.id, z.name AS zone_name, z.description AS zone_desc,
                   yp.plant_name, yp.scientific_name, yp.sun_needs, yp.lifecycle,
                   yp.size_info, yp.flowering_schedule, yp.watering_needs,
                   yp.spreads, yp.notes, yp.created_at
            FROM yard_plants yp
            JOIN yard_zones z ON z.id = yp.zone_id
            WHERE yp.user_id IN {ph}
            ORDER BY z.name ASC, yp.plant_name ASC
            """,
            id_args,
        ).fetchall()
        yard_notes_map = {}
        if rows:
            yp_ids = [r["id"] for r in rows]
            yph = ",".join("?" * len(yp_ids))
            for row in db.execute(
                f"SELECT yard_plant_id, note_date, notes FROM yard_plant_notes WHERE yard_plant_id IN ({yph}) ORDER BY note_date ASC NULLS LAST, created_at ASC",
                yp_ids,
            ).fetchall():
                entry = f"{str(row['note_date'])[:10]}: {row['notes']}" if row["note_date"] else row["notes"]
                yard_notes_map.setdefault(row["yard_plant_id"], []).append(entry)
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow([
            "Zone", "Zone Description", "Plant", "Scientific Name",
            "Sun", "Lifecycle", "Size", "Flowering Schedule",
            "Watering Needs", "Spreads", "Notes", "Notes Log", "Added Date",
        ])
        for r in rows:
            w.writerow([
                r["zone_name"], r["zone_desc"] or "", r["plant_name"],
                r["scientific_name"] or "", r["sun_needs"] or "", r["lifecycle"] or "",
                r["size_info"] or "", r["flowering_schedule"] or "",
                r["watering_needs"] or "", r["spreads"] or "", r["notes"] or "",
                "\n".join(yard_notes_map.get(r["id"], [])),
                str(r["created_at"])[:10] if r["created_at"] else "",
            ])
        return Response(
            "﻿" + out.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition": 'attachment; filename="gardenpal-yard.csv"'},
        )

    @app.route("/export/garden.csv")
    @login_required
    def export_garden_csv():
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entries = db.execute(
            f"""
            SELECT id, plant_name, variety, location_type, location_name, bed_spot,
                   planted_date, planting_method, notes, created_at,
                   last_fertilized_date, last_fertilizer_type, next_fertilization_date,
                   last_watered_date, next_watering_date
            FROM garden_entries WHERE user_id IN {ph}
            ORDER BY planted_date ASC NULLS LAST, plant_name ASC
            """,
            id_args,
        ).fetchall()
        growth_log_map = {}
        if entries:
            eids = [e["id"] for e in entries]
            eph = ",".join("?" * len(eids))
            for row in db.execute(
                f"SELECT entry_id, photo_date, notes FROM garden_photos WHERE entry_id IN ({eph}) AND (is_fertilization IS NULL OR is_fertilization = 0) AND notes IS NOT NULL AND notes != '' ORDER BY photo_date ASC NULLS LAST, created_at ASC",
                eids,
            ).fetchall():
                entry = f"{str(row['photo_date'])[:10]}: {row['notes']}" if row["photo_date"] else row["notes"]
                growth_log_map.setdefault(row["entry_id"], []).append(entry)
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow([
            "Plant", "Variety", "Location Type", "Location Name", "Spot in Bed",
            "Planted Date", "Planting Method", "Notes", "Growth Log",
            "Last Fertilized", "Fertilizer Type", "Next Fertilization Date",
            "Last Watered", "Next Watering Date",
            "Added Date",
        ])
        for e in entries:
            w.writerow([
                e["plant_name"], e["variety"] or "",
                e["location_type"] or "", e["location_name"] or "", e["bed_spot"] or "",
                str(e["planted_date"])[:10] if e["planted_date"] else "",
                e["planting_method"] or "" if e["planting_method"] else "",
                e["notes"] or "",
                "\n".join(growth_log_map.get(e["id"], [])),
                str(e["last_fertilized_date"])[:10] if e.get("last_fertilized_date") else "",
                e["last_fertilizer_type"] or "" if e.get("last_fertilizer_type") else "",
                str(e["next_fertilization_date"])[:10] if e.get("next_fertilization_date") else "",
                str(e["last_watered_date"])[:10] if e.get("last_watered_date") else "",
                str(e["next_watering_date"])[:10] if e.get("next_watering_date") else "",
                str(e["created_at"])[:10] if e["created_at"] else "",
            ])
        return Response(
            "﻿" + out.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition": 'attachment; filename="gardenpal-garden.csv"'},
        )

    # ── Seasons ─────────────────────────────────────────────────────────────
    # A season is a calendar year. An edible belongs to the seasons it was planted in or has
    # growth-log notes in; this season also keeps anything from earlier that's still growing.
    def _entry_note_years(db, entry_ids):
        """{entry id: {years with growth-log notes}}."""
        found = {}
        entry_ids = list(entry_ids)
        if not entry_ids:
            return found
        id_ph = "(" + ",".join(["?"] * len(entry_ids)) + ")"
        for row in db.execute(
            f"SELECT DISTINCT entry_id, substr(photo_date, 1, 4) AS y FROM garden_photos"
            f" WHERE entry_id IN {id_ph} AND photo_date IS NOT NULL AND plant_again IS NULL",
            entry_ids,
        ).fetchall():
            if (row["y"] or "").isdigit():
                found.setdefault(row["entry_id"], set()).add(int(row["y"]))
        return found

    def _entry_years(entry, note_years):
        ys = set(note_years.get(entry["id"], ()))
        py = str(entry["planted_date"] or "")[:4]
        if py.isdigit():
            ys.add(int(py))
        return ys

    def _entry_in_season(entry, note_years, season, this_year):
        ys = _entry_years(entry, note_years)
        if not ys:
            return season == this_year  # no planting date and no notes: this season
        if season in ys:
            return True
        return season == this_year and not entry["done_for_season"] and min(ys) < season

    def _split_by_season(db, entries, this_year):
        """(this season's entries, [(year, [entries]) grown before, newest year first])."""
        note_years = _entry_note_years(db, [e["id"] for e in entries])
        current, before = [], {}
        for e in entries:
            if _entry_in_season(e, note_years, this_year, this_year):
                current.append(e)
            else:
                before.setdefault(max(_entry_years(e, note_years)), []).append(e)
        return current, sorted(before.items(), reverse=True)

    # ── Would I plant it again? ────────────────────────────────────────────
    # Saved as a growth-log note ("Would plant again: Yes — great yield") with the answer also
    # in garden_photos.plant_again, one per plant. It doesn't place a plant in a season.
    PLANT_AGAIN = {"yes": "Yes", "maybe": "Maybe", "no": "No"}

    def _plant_again_map(db, entry_ids):
        """{entry id: {"answer", "note", "date"}} for plants with a would-plant-again answer."""
        entry_ids = list(entry_ids)
        if not entry_ids:
            return {}
        id_ph = "(" + ",".join(["?"] * len(entry_ids)) + ")"
        found = {}
        for row in db.execute(
            f"SELECT id, entry_id, plant_again, notes, photo_date FROM garden_photos"
            f" WHERE entry_id IN {id_ph} AND plant_again IS NOT NULL ORDER BY created_at ASC, id ASC",
            entry_ids,
        ).fetchall():
            text = row["notes"] or ""
            note = text.split(" — ", 1)[1] if " — " in text else ""
            found[row["entry_id"]] = {"answer": PLANT_AGAIN.get(row["plant_again"], row["plant_again"]),
                                      "key": row["plant_again"], "note": note, "date": row["photo_date"]}
        return found

    def _save_plant_again(db, user_id, entry, answer, note):
        """Record (or replace) a plant's would-plant-again answer. Callers check access and commit."""
        note = " ".join((note or "").split())[:500]
        text = f"Would plant again: {PLANT_AGAIN[answer]}" + (f" — {note}" if note else "")
        existing = db.execute(
            "SELECT id FROM garden_photos WHERE entry_id = ? AND plant_again IS NOT NULL ORDER BY id DESC",
            (entry["id"],),
        ).fetchone()
        if existing:
            db.execute("UPDATE garden_photos SET plant_again = ?, notes = ? WHERE id = ?", (answer, text, existing["id"]))
        else:
            db.execute(
                "INSERT INTO garden_photos (entry_id, user_id, photo_date, notes, plant_again, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (entry["id"], user_id, _local_today(), text, answer, datetime.utcnow().isoformat(timespec="seconds")),
            )
        _log_activity(db, user_id, "plant_again", f"{entry['plant_name']}: {PLANT_AGAIN[answer]}")

    # ── End-of-season wrap-up ──────────────────────────────────────────────
    # Two chances a year to mark finished plants done and say what you'd grow again:
    #  • fall: from about 2 weeks before the typical first frost where the user gardens
    #    (from the cached weather history), for this season's plants still marked growing;
    #  • new year: plants from earlier seasons still marked growing.
    # Either card only appears while some plant the catalog thinks is finished is still
    # marked growing. users.wrapup_dismissed holds "fall:2026" / "new:2027" once saved or skipped.
    WRAPUP_RECENT_DAYS = 45
    WRAPUP_FALLBACK_START = (10, 15)       # no location or weather yet (northern hemisphere)
    WRAPUP_NO_FROST_START = (11, 15)       # places where it rarely freezes
    WRAPUP_SOUTH_START = (4, 15)           # southern hemisphere autumn

    def _typical_first_frost(db, user_id, this_year):
        """(month, day) of the median first fall frost over the cached weather years,
        'none' where most years have no frost, 'south' in the southern hemisphere, or None."""
        geo = db.execute("SELECT lat FROM weather_geocache WHERE user_id = ?", (user_id,)).fetchone()
        if geo and geo["lat"] is not None and geo["lat"] < 0:
            return "south"
        days, frostless = [], 0
        for row in db.execute(
            "SELECT year, data_json FROM weather_cache WHERE user_id = ? AND year < ?", (user_id, this_year)
        ).fetchall():
            try:
                first = json.loads(row["data_json"])["frost"]["first_fall"]
            except Exception:
                continue
            if first:
                d = date.fromisoformat(first[:10])
                days.append((d.month, d.day))
            else:
                frostless += 1
        if len(days) + frostless < 3:
            return None
        if frostless > len(days):
            return "none"
        days.sort()
        return days[len(days) // 2]

    def _this_years_first_frost(db, user_id, this_year):
        row = db.execute("SELECT data_json FROM weather_cache WHERE user_id = ? AND year = ?",
                         (user_id, this_year)).fetchone()
        try:
            first = json.loads(row["data_json"])["frost"]["first_fall"] if row else None
            return date.fromisoformat(first[:10]) if first else None
        except Exception:
            return None

    def _wrapup_fall_start(db, user_id, this_year):
        """(date the fall wrap-up starts, typical first frost date or None, southern hemisphere?)."""
        frost = _typical_first_frost(db, user_id, this_year)
        typical = None
        if frost == "south":
            start = date(this_year, *WRAPUP_SOUTH_START)
        elif frost == "none":
            start = date(this_year, *WRAPUP_NO_FROST_START)
        elif frost:
            typical = date(this_year, *frost)
            start = max(date(this_year, 9, 1), min(typical - timedelta(days=14), date(this_year, 12, 1)))
        else:
            start = date(this_year, *WRAPUP_FALLBACK_START)
        early = _this_years_first_frost(db, user_id, this_year) if frost != "south" else None
        if early and early < start:
            start = early   # an early frost this year
        return start, typical, frost == "south"

    def _wrapup_state(db, user_id, ids, today_str):
        """What the wrap-up covers today: {"phase", "season", "start", "typical_frost", "candidates"}.
        Each candidate has `stays`: 'perennial', 'overwinters', 'recent' or None (probably finished)."""
        from gardenpal.edible_kinds import stays_in_ground
        today = date.fromisoformat(today_str)
        this_year = today.year
        start, typical, south = _wrapup_fall_start(db, user_id, this_year)
        phase = "fall" if today >= start else "new"
        ph, id_args = _in_ids(ids)
        rows = db.execute(
            f"SELECT ge.id, ge.user_id, ge.plant_name, ge.variety, ge.planted_date, ge.location_name,"
            f" ge.done_for_season, yz.name AS zone_name"
            f" FROM garden_entries ge LEFT JOIN yard_zones yz ON yz.id = ge.zone_id"
            f" WHERE ge.user_id IN {ph} AND (ge.done_for_season IS NULL OR ge.done_for_season = 0)"
            f" ORDER BY ge.planted_date ASC NULLS LAST, lower(ge.plant_name) ASC",
            id_args,
        ).fetchall()
        note_years = _entry_note_years(db, [r["id"] for r in rows])
        found = []
        for r in rows:
            years = _entry_years(r, note_years)
            if phase == "fall":
                if not _entry_in_season(r, note_years, this_year, this_year):
                    continue
            elif not years or max(years) >= this_year:
                continue
            stays = stays_in_ground(r["plant_name"], r["variety"], r["planted_date"])
            if not stays and r["planted_date"]:
                try:
                    if (today - date.fromisoformat(str(r["planted_date"])[:10])).days < WRAPUP_RECENT_DAYS:
                        stays = "recent"
                except ValueError:
                    pass
            found.append({**r._data, "stays": stays, "last_year": max(years) if years else this_year})
        season = this_year if phase == "fall" else max((e["last_year"] for e in found), default=this_year - 1)
        return {"phase": phase, "season": season, "start": start, "typical_frost": typical, "south": south,
                "candidates": found, "key": f"{phase}:{this_year}"}

    def _wrapup_due(db, user_id, ids, today_str):
        """The Home card's details, or None: only while a plant the catalog thinks is finished
        is still marked growing, and not after this phase's wrap-up was saved or skipped."""
        try:
            state = _wrapup_state(db, user_id, ids, today_str)
            row = db.execute("SELECT wrapup_dismissed FROM users WHERE id = ?", (user_id,)).fetchone()
            dismissed = (row["wrapup_dismissed"] or "") if row else ""
            if dismissed.isdigit():
                dismissed = f"new:{dismissed}"     # stored before the fall wrap-up existed
            if dismissed == state["key"]:
                return None
            if state["south"] and state["phase"] == "new":
                return None     # January is mid-summer there: only the autumn wrap-up
            if not any(e["stays"] is None for e in state["candidates"]):
                return None
            return {**state, "count": len(state["candidates"])}
        except Exception:
            db.rollback()
            return None

    # ── Earlier seasons in AI context ──────────────────────────────────────
    # The assistants and tips get this season's edibles in full and earlier seasons as a short
    # summary; the assistants can fetch a past season's full notes with look_up_past_season.
    PAST_SEASONS_IN_CONTEXT = 3

    def _clip(text, n):
        text = " ".join(str(text or "").split())
        return text if len(text) <= n else text[: n - 1].rstrip() + "…"

    def _last_log_notes(db, entry_ids):
        """{entry id: (date, text)} of each entry's latest growth-log note."""
        entry_ids = list(entry_ids)
        if not entry_ids:
            return {}
        id_ph = "(" + ",".join(["?"] * len(entry_ids)) + ")"
        last = {}
        for row in db.execute(
            f"SELECT entry_id, photo_date, notes FROM garden_photos"
            f" WHERE entry_id IN {id_ph} AND notes IS NOT NULL AND notes <> '' AND plant_again IS NULL"
            f" ORDER BY photo_date ASC NULLS FIRST, created_at ASC",
            entry_ids,
        ).fetchall():
            last[row["entry_id"]] = (row["photo_date"], row["notes"])
        return last

    def _past_seasons_text(db, past, user_id, years=PAST_SEASONS_IN_CONTEXT, with_notes=True, with_ids=True):
        """Summary of earlier seasons from _split_by_season: what grew where, and each plant's last note."""
        if not past:
            return ""
        shown = past[:years]
        shown_ids = [e["id"] for _, es in shown for e in es]
        last = _last_log_notes(db, shown_ids) if with_notes else {}
        again = _plant_again_map(db, shown_ids) if with_notes else {}
        lines = []
        for year, ents in shown:
            lines.append(f"  {year}:")
            for e in sorted(ents, key=lambda e: (e["planted_date"] or "9999", e["plant_name"].lower())):
                ln = f"    - {'ID ' + str(e['id']) + ': ' if with_ids else ''}{e['plant_name']}"
                if e.get("variety"):
                    ln += f" ({e['variety']})"
                where = ", ".join(x for x in (e.get("zone_name"), e.get("location_name")) if x)
                if where:
                    ln += f" in {where}"
                if e["planted_date"]:
                    ln += f", planted {e['planted_date']}"
                if e.get("user_id") is not None and e["user_id"] != user_id:
                    ln += " [partner's — read only]"
                note = last.get(e["id"])
                if note:
                    ln += f". Last note{' (' + note[0] + ')' if note[0] else ''}: {_clip(note[1], 140)}"
                verdict = again.get(e["id"])
                if verdict:
                    ln += f". Would plant again: {verdict['answer']}"
                    if verdict["note"]:
                        ln += f" ({_clip(verdict['note'], 100)})"
                lines.append(ln)
        older = past[years:]
        if older:
            lines.append("  Earlier: " + ", ".join(
                f"{y} ({len(es)} plant{'s' if len(es) != 1 else ''})" for y, es in older))
        return "\n".join(lines)

    PAST_SEASON_TOOL = {
        "name": "look_up_past_season",
        "description": "Full details of edibles from an earlier season: notes, every growth-log entry, where they "
                       "grew and when they were planted. Earlier seasons are only summarised in your context, so call "
                       "this before answering questions about a past year (what was planted, what it was fed, how it did).",
        "input_schema": {
            "type": "object",
            "properties": {
                "year": {"type": "integer", "description": "The season, e.g. 2026"},
                "plant_name": {"type": "string", "description": "Optional: only plants whose name or variety contains this"},
            },
            "required": ["year"],
        },
    }

    def _tool_look_up_past_season(db, user_id, inp):
        try:
            year = int(inp.get("year"))
        except (TypeError, ValueError):
            return {"error": "year must be a number, e.g. 2026"}
        this_year = int(_local_today()[:4])
        ids = _shared_user_ids(db, user_id)
        ph, args = _in_ids(ids)
        rows = db.execute(
            f"SELECT ge.*, yz.name AS zone_name FROM garden_entries ge"
            f" LEFT JOIN yard_zones yz ON yz.id = ge.zone_id"
            f" WHERE ge.user_id IN {ph} ORDER BY ge.planted_date ASC NULLS LAST, ge.id ASC",
            args,
        ).fetchall()
        note_years = _entry_note_years(db, [r["id"] for r in rows])
        found = [r for r in rows if _entry_in_season(r, note_years, year, this_year)]
        q = (inp.get("plant_name") or "").strip().lower()
        if q:
            found = [r for r in found if q in r["plant_name"].lower() or q in (r["variety"] or "").lower()]
        found = found[:40]
        if not found:
            return {"ok": True, "year": year, "plants": [], "note": "Nothing recorded for that season."}
        logs = {}
        id_ph = "(" + ",".join(["?"] * len(found)) + ")"
        for row in db.execute(
            f"SELECT entry_id, photo_date, notes FROM garden_photos"
            f" WHERE entry_id IN {id_ph} AND notes IS NOT NULL AND notes <> ''"
            f" ORDER BY photo_date ASC NULLS LAST, created_at ASC",
            [r["id"] for r in found],
        ).fetchall():
            logs.setdefault(row["entry_id"], []).append(f"{row['photo_date'] or 'undated'}: {_clip(row['notes'], 400)}")
        again = _plant_again_map(db, [r["id"] for r in found])
        plants = []
        for r in found:
            item = {"id": r["id"], "plant": r["plant_name"], "done_for_season": bool(r["done_for_season"])}
            for key, val in (("variety", r["variety"]), ("zone", r["zone_name"]), ("location", r["location_name"]),
                             ("spot", r["bed_spot"]), ("planted", r["planted_date"]),
                             ("notes", _clip(r["notes"], 600) if r["notes"] else None)):
                if val:
                    item[key] = val
            if r["user_id"] != user_id:
                item["partner"] = True
            if logs.get(r["id"]):
                item["growth_log"] = logs[r["id"]][-30:]
            if again.get(r["id"]):
                item["would_plant_again"] = again[r["id"]]["answer"] + (
                    f" ({again[r['id']]['note']})" if again[r["id"]]["note"] else "")
            plants.append(item)
        return {"ok": True, "year": year, "plants": plants}

    # ── New-year diary pop-up ───────────────────────────────────────────────
    # On the first visit to Home on each of the first 2 days someone opens the app in a new
    # year (January to March), offer last season's diary. Opening it from the pop-up stops it for good.
    # users.diary_prompt holds {"year": 2026, "days": ["2027-01-02", ...], "opened": false}.
    DIARY_PROMPT_DAYS = 2
    DIARY_PROMPT_LAST_MONTH = 3   # only offered January to March

    def _diary_prompt_state(db, user_id, year):
        row = db.execute("SELECT diary_prompt FROM users WHERE id = ?", (user_id,)).fetchone()
        try:
            state = json.loads(row["diary_prompt"]) if row and row["diary_prompt"] else {}
        except Exception:
            state = {}
        if not isinstance(state, dict) or state.get("year") != year:
            state = {"year": year, "days": [], "opened": False}
        return state

    def _diary_prompt_due(db, user_id, ids, today):
        """The past season to offer in the pop-up on this Home visit, or None. Records the showing."""
        try:
            if g.get("real_admin") or g.get("whats_new_entries"):
                return None  # not while an admin views as someone, and never on top of What's New
            if int(today[5:7]) > DIARY_PROMPT_LAST_MONTH:
                return None  # too late in the year to call it "your last season's diary is ready"
            year = int(today[:4]) - 1
            if year not in _diary_years(db, ids, year + 1):
                return None  # nothing from last season to put in a diary
            state = _diary_prompt_state(db, user_id, year)
            days = state.get("days") or []
            if state.get("opened") or today in days or len(days) >= DIARY_PROMPT_DAYS:
                return None
            state["days"] = days + [today]
            db.execute("UPDATE users SET diary_prompt = ? WHERE id = ?", (json.dumps(state), user_id))
            _log_activity(db, user_id, "diary_prompt_shown", str(year))
            db.commit()
            return year
        except Exception:
            db.rollback()
            return None

    def _diary_prompt_opened(db, user_id, year):
        """Opening the diary from the pop-up: don't offer it again. The caller commits."""
        state = _diary_prompt_state(db, user_id, year)
        state["opened"] = True
        db.execute("UPDATE users SET diary_prompt = ? WHERE id = ?", (json.dumps(state), user_id))

    def _diary_years(db, ids, this_year):
        """Seasons that have something for the diary (edibles planted, growth-log entries,
        ornamental notes), newest first. This year is always offered."""
        ph, id_args = _in_ids(ids)
        found = {this_year}
        for sql in (
            f"SELECT DISTINCT substr(planted_date, 1, 4) AS y FROM garden_entries WHERE user_id IN {ph}",
            f"SELECT DISTINCT substr(photo_date, 1, 4) AS y FROM garden_photos WHERE user_id IN {ph} AND plant_again IS NULL",
            f"SELECT DISTINCT substr(note_date, 1, 4) AS y FROM plant_notes WHERE user_id IN {ph}",
        ):
            for row in db.execute(sql, id_args).fetchall():
                y = row["y"] or ""
                if len(y) == 4 and y.isdigit() and 1900 < int(y) <= this_year:
                    found.add(int(y))
        return sorted(found, reverse=True)

    def _diary_year_arg(years, this_year):
        """The ?year= asked for, if it's one of the diary's seasons; otherwise this year."""
        try:
            y = int(request.args.get("year", ""))
        except ValueError:
            return this_year
        return y if y in years else this_year

    def _diary_data(db, ids, year):
        """Everything the diary page and PDF show for one season (a calendar year)."""
        ph, id_args = _in_ids(ids)
        season_start, season_end = f"{year}-01-01", f"{year + 1}-01-01"

        # ── Zones ──────────────────────────────────────────────────────────
        zones = db.execute(
            f"SELECT id, name, description FROM yard_zones WHERE user_id IN {ph} ORDER BY name ASC",
            id_args,
        ).fetchall()

        # ── Edibles: the same season rule as the Edibles page. This season also keeps plants
        # from earlier years not marked done (still growing) and plants with no dates. ──
        edibles = db.execute(
            f"""SELECT ge.id, ge.plant_name, ge.variety, ge.location_type, ge.location_name,
                       ge.planted_date, ge.planting_method, ge.notes, ge.zone_id,
                       ge.last_fertilized_date, ge.last_fertilizer_type,
                       ge.done_for_season,
                       yz.name AS zone_name
                FROM garden_entries ge
                LEFT JOIN yard_zones yz ON yz.id = ge.zone_id
                WHERE ge.user_id IN {ph}
                ORDER BY ge.zone_id NULLS LAST, ge.plant_name ASC, ge.variety ASC NULLS LAST""",
            id_args,
        ).fetchall()
        _note_years = _entry_note_years(db, [e["id"] for e in edibles])
        _this_year = int(_local_today()[:4])
        edibles = [e for e in edibles if _entry_in_season(e, _note_years, year, _this_year)]

        # ── Growth log for those edibles ────────────────────────────────────
        growth_log = {}
        if edibles:
            eids = [e["id"] for e in edibles]
            eid_ph = "({})".format(",".join(["?"] * len(eids)))
            for row in db.execute(
                f"""SELECT gp.entry_id, gp.image_path, gp.photo_date, gp.notes,
                           gp.is_fertilization, gp.fertilizer_type, gp.fertilization_date
                    FROM garden_photos gp
                    WHERE gp.entry_id IN {eid_ph}
                    AND (gp.image_path IS NOT NULL OR (gp.notes IS NOT NULL AND gp.notes != ''))
                    AND (gp.photo_date IS NULL OR gp.photo_date < ?)
                    AND gp.plant_again IS NULL
                    ORDER BY gp.photo_date ASC NULLS LAST, gp.created_at ASC""",
                eids + [season_end],
            ).fetchall():
                growth_log.setdefault(row["entry_id"], []).append(row)

        # ── Done-for-season dates (most recent per plant name) ──────────────
        done_season_dates = {}
        for row in db.execute(
            f"SELECT item_name, MAX(logged_at) AS logged_at FROM activity_log"
            f" WHERE user_id IN {ph} AND action = 'garden_done_season'"
            f" AND logged_at >= ? AND logged_at < ?"
            f" GROUP BY item_name",
            id_args + [season_start, season_end],
        ).fetchall():
            done_season_dates[(row["item_name"] or "").lower()] = row["logged_at"][:10]

        # ── Zone membership maps (for overview) ─────────────────────────────
        zone_ornamentals = {}  # zone_id -> [plant_name, ...]
        for row in db.execute(
            f"SELECT plant_name, zone_id FROM yard_plants WHERE user_id IN {ph} ORDER BY plant_name ASC",
            id_args,
        ).fetchall():
            zone_ornamentals.setdefault(row["zone_id"], []).append(row["plant_name"])

        zone_edibles_overview = {}  # zone_id -> [garden_entry_row, ...]
        for e in edibles:
            if e["zone_id"]:
                zone_edibles_overview.setdefault(e["zone_id"], []).append(e)

        # ── Ornamentals ─────────────────────────────────────────────────────
        ornamentals = db.execute(
            f"""SELECT id, name, scientific_name, description, notes,
                       photo_urls, image_path, image_url,
                       last_fertilized_date, last_fertilizer_type, next_fertilization_date,
                       sun_exposure, water_needs, lifecycle, evergreen_status,
                       plant_form, height_category, size_info,
                       flowering_schedule, deadheading, deer_resistant
                FROM plants WHERE user_id IN {ph}
                ORDER BY name ASC""",
            id_args,
        ).fetchall()

        tags_map = {}
        orn_zones = {}
        plant_notes_map = {}
        if ornamentals:
            oids = [p["id"] for p in ornamentals]
            oid_ph = "({})".format(",".join(["?"] * len(oids)))
            for row in db.execute(
                f"""SELECT pt.plant_id, t.name, t.color
                    FROM plant_tags pt JOIN tags t ON t.id = pt.tag_id
                    WHERE pt.plant_id IN {oid_ph}
                    ORDER BY t.name ASC""",
                oids,
            ).fetchall():
                tags_map.setdefault(row["plant_id"], []).append({"name": row["name"], "color": row["color"]})

            for row in db.execute(
                f"""SELECT plant_id, note_date, notes FROM plant_notes
                    WHERE plant_id IN {oid_ph}
                    AND (note_date IS NULL OR (note_date >= ? AND note_date < ?))
                    ORDER BY note_date ASC NULLS LAST, created_at ASC""",
                oids + [season_start, season_end],
            ).fetchall():
                plant_notes_map.setdefault(row["plant_id"], []).append(row)

        for row in db.execute(
            f"""SELECT lower(yp.plant_name) AS pname, z.name AS zone_name
                FROM yard_plants yp JOIN yard_zones z ON z.id = yp.zone_id
                WHERE yp.user_id IN {ph}
                ORDER BY yp.plant_name ASC, z.name ASC""",
            id_args,
        ).fetchall():
            if row["zone_name"] not in orn_zones.get(row["pname"], []):
                orn_zones.setdefault(row["pname"], []).append(row["zone_name"])

        return dict(
            zones=zones,
            edibles=edibles,
            growth_log=growth_log,
            done_season_dates=done_season_dates,
            zone_ornamentals=zone_ornamentals,
            zone_edibles_overview=zone_edibles_overview,
            ornamentals=ornamentals,
            tags_map=tags_map,
            orn_zones=orn_zones,
            plant_notes_map=plant_notes_map,
            plant_again_map=_plant_again_map(db, [e["id"] for e in edibles]),
        )

    @app.route("/export/diary")
    @login_required
    def export_diary():
        db = get_db()
        user_id = g.user["id"]
        ids = _shared_user_ids(db, user_id)
        today = _local_today()
        years = _diary_years(db, ids, int(today[:4]))
        year = _diary_year_arg(years, int(today[:4]))
        from_prompt = request.args.get("from") == "prompt"
        _log_activity(db, user_id, "diary_opened", f"{year} (from new-year pop-up)" if from_prompt else str(year))
        if from_prompt:
            _diary_prompt_opened(db, user_id, year)
        db.commit()

        # Weather summary for diary header
        weather_json = None
        try:
            import json as _json
            location_str = (g.user.get("location") or "").strip()
            payload = _weather_payload(db, user_id, location_str, year=year)
            if "error" not in payload:
                weather_json = _json.dumps(payload)
        except Exception:
            pass

        data = _diary_data(db, ids, year)
        return render_template(
            "diary_export.html",
            **data,
            diary_years=years,
            current_year=str(year),
            is_this_year=year == int(today[:4]),
            today=today,
            weather_json=weather_json,
        )

    @app.route("/export/diary.pdf")
    @login_required
    def export_diary_pdf():
        try:
            from xhtml2pdf import pisa
        except ImportError:
            return "PDF generation unavailable (xhtml2pdf not installed)", 500

        import io as _io

        db = get_db()
        user_id = g.user["id"]
        ids = _shared_user_ids(db, user_id)
        today = _local_today()
        year = _diary_year_arg(_diary_years(db, ids, int(today[:4])), int(today[:4]))
        current_year = str(year)
        data = _diary_data(db, ids, year)
        ornamentals = data["ornamentals"]

        # Collect HTTP photo URLs for ornamentals (local paths not reliable on Vercel)
        import base64 as _b64
        import concurrent.futures as _cf
        import requests as _req

        def _fetch_b64(url):
            try:
                r = _req.get(url, timeout=4, stream=True)
                if r.ok:
                    data = b"".join(r.iter_content(65536))[:400_000]
                    mime = r.headers.get("content-type", "image/jpeg").split(";")[0]
                    return url, f"data:{mime};base64,{_b64.b64encode(data).decode()}"
            except Exception:
                pass
            return url, None

        orn_photo_urls = {}  # plant.id -> http url
        for plant in ornamentals:
            url = None
            raw_urls = plant["photo_urls"]
            if raw_urls:
                try:
                    parsed = json.loads(raw_urls)
                    url = parsed[0] if parsed else None
                except Exception:
                    pass
            if not url and plant["image_url"] and plant["image_url"].startswith("http"):
                url = plant["image_url"]
            if url and url.startswith("http"):
                orn_photo_urls[plant["id"]] = url

        # Fetch all photos concurrently; hard cap 12 seconds total
        photos_b64 = {}
        if orn_photo_urls:
            with _cf.ThreadPoolExecutor(max_workers=8) as executor:
                futs = {executor.submit(_fetch_b64, u): pid for pid, u in orn_photo_urls.items()}
                try:
                    for fut in _cf.as_completed(futs, timeout=12):
                        pid = futs[fut]
                        _, data_uri = fut.result()
                        if data_uri:
                            photos_b64[pid] = data_uri
                except _cf.TimeoutError:
                    pass

        html = render_template(
            "diary_pdf.html",
            **data,
            current_year=current_year,
            today=today,
            photos_b64=photos_b64,
        )

        buf = _io.BytesIO()
        result = pisa.CreatePDF(_io.StringIO(html), dest=buf)
        if result.err:
            return "PDF generation failed", 500
        buf.seek(0)
        return Response(
            buf.read(),
            mimetype="application/pdf",
            headers={"Content-Disposition": f'inline; filename="garden-diary-{current_year}.pdf"'},
        )

    @app.route("/export/diary/log", methods=["POST"])
    @login_required
    def export_diary_log():
        db = get_db()
        _log_activity(db, g.user["id"], "diary_print", "diary")
        db.commit()
        return "", 204

    @app.route("/settings/photo-id-provider", methods=["POST"])
    @login_required
    def set_photo_id_provider():
        provider = request.form.get("provider", "plantid").strip()
        if provider not in ("plantid", "gemini", "claude"):
            provider = "plantid"
        db = get_db()
        db.execute("UPDATE users SET photo_id_provider = ? WHERE id = ?", (provider, g.user["id"]))
        db.commit()
        flash("Plant photo identification method updated.")
        return redirect(url_for("tools"))

    @app.route("/settings/location", methods=["POST"])
    @login_required
    def set_location():
        location = request.form.get("location", "").strip()[:120]
        db = get_db()
        db.execute("UPDATE users SET location = ?, location_confirmed = ? WHERE id = ?",
                   (location or None, 1 if location else 0, g.user["id"]))
        if request.form.get("source") == "home":
            _log_activity(db, g.user["id"], "location_changed_home", location)
        db.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(ok=True, location=location or None)
        flash("Location updated." if location else "Location cleared.")
        return redirect(url_for("tools"))

    @app.route("/settings/location/confirm", methods=["POST"])
    @login_required
    def confirm_location():
        db = get_db()
        if not g.user["location"]:
            return jsonify(ok=False, error="No location to confirm."), 400
        db.execute("UPDATE users SET location_confirmed = 1 WHERE id = ?", (g.user["id"],))
        _log_activity(db, g.user["id"], "location_confirmed", g.user["location"])
        db.commit()
        return jsonify(ok=True)

    @app.route("/settings/fertilization-tracking", methods=["POST"])
    @login_required
    def set_fertilization_tracking():
        enabled = request.form.get("enabled") == "1"
        db = get_db()
        db.execute("UPDATE users SET fertilization_tracking = ? WHERE id = ?", (1 if enabled else 0, g.user["id"]))
        db.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(ok=True, enabled=enabled)
        return redirect(url_for("tools"))

    @app.route("/settings/share-garden", methods=["POST"])
    @login_required
    def share_garden():
        partner_username = request.form.get("partner_username", "").strip()
        db = get_db()
        partner = db.execute(
            "SELECT id, username FROM users WHERE lower(username) = lower(?)",
            (partner_username,),
        ).fetchone()
        if partner is None:
            flash("No account found with that username.")
            return redirect(url_for("tools"))
        if partner["id"] == g.user["id"]:
            flash("You can't share a garden with yourself.")
            return redirect(url_for("tools"))
        a_id = min(g.user["id"], partner["id"])
        b_id = max(g.user["id"], partner["id"])
        existing = db.execute(
            "SELECT id, confirmed, requested_by FROM garden_shares WHERE user_a_id = ? AND user_b_id = ?",
            (a_id, b_id),
        ).fetchone()
        if existing:
            if existing["confirmed"]:
                flash(f"You're already sharing a garden with {partner['username']}.")
            elif existing["requested_by"] == g.user["id"]:
                flash(f"You've already sent an invite to {partner['username']} — waiting for them to add you back.")
            else:
                # Partner already invited us — confirm the share
                db.execute("UPDATE garden_shares SET confirmed = 1 WHERE id = ?", (existing["id"],))
                db.commit()
                flash(f"Garden sharing with {partner['username']} is now active.")
            return redirect(url_for("tools"))
        db.execute(
            "INSERT INTO garden_shares (user_a_id, user_b_id, created_at, confirmed, requested_by) VALUES (?, ?, ?, 0, ?)",
            (a_id, b_id, datetime.utcnow().isoformat(timespec="seconds"), g.user["id"]),
        )
        db.commit()
        flash(f"Partner added. Sharing becomes active once {partner['username']} adds you back in their settings.")
        return redirect(url_for("tools"))

    @app.route("/settings/unshare-garden/<int:share_id>", methods=["POST"])
    @login_required
    def unshare_garden(share_id):
        db = get_db()
        row = db.execute(
            "SELECT confirmed FROM garden_shares WHERE id = ? AND (user_a_id = ? OR user_b_id = ?)",
            (share_id, g.user["id"], g.user["id"]),
        ).fetchone()
        if row:
            db.execute("DELETE FROM garden_shares WHERE id = ?", (share_id,))
            db.commit()
            flash("Invite cancelled." if not row["confirmed"] else "Garden sharing removed.")
        return redirect(url_for("tools"))

    @app.route("/settings/generate-token", methods=["POST"])
    @login_required
    def generate_api_token():
        db = get_db()
        token = secrets.token_urlsafe(32)
        db.execute("UPDATE users SET api_token = ? WHERE id = ?", (token, g.user["id"]))
        db.commit()
        flash("New API token generated.")
        return redirect(url_for("tools"))

    @app.route("/settings/revoke-token", methods=["POST"])
    @login_required
    def revoke_api_token():
        db = get_db()
        db.execute("UPDATE users SET api_token = NULL WHERE id = ?", (g.user["id"],))
        db.commit()
        flash("API token revoked.")
        return redirect(url_for("tools"))

    # ── Garden tracker (UI) ─────────────────────────────────────────────────

    @app.route("/garden")
    @login_required
    def garden_index():
        from datetime import date, timedelta
        from collections import defaultdict
        db = get_db()
        uid = g.user["id"]
        ids = _shared_user_ids(db, uid)
        ph, id_args = _in_ids(ids)
        today_str = _local_today()
        current_year = date.fromisoformat(today_str).year
        fert_deadline = _local_date_plus(3)

        # One season at a time. A season holds what was planted that year or has growth-log
        # notes that year; this year also keeps anything from earlier that's still growing.
        all_dated = db.execute(
            f"SELECT * FROM garden_entries WHERE user_id IN {ph} AND planted_date IS NOT NULL"
            " ORDER BY planted_date ASC, plant_name ASC",
            id_args,
        ).fetchall()
        note_years = _entry_note_years(db, [e["id"] for e in all_dated])

        season_years = sorted({y for e in all_dated for y in _entry_years(e, note_years) if y <= current_year}
                              | {current_year}, reverse=True)
        try:
            season = int(request.args.get("year", ""))
        except ValueError:
            season = current_year
        if season not in season_years:
            season = current_year

        entries = [e for e in all_dated if _entry_in_season(e, note_years, season, current_year)]
        if season != current_year:
            _log_activity(db, uid, "edibles_past_season", str(season))
            db.commit()

        # Undated entries belong to this season
        unscheduled = db.execute(
            f"SELECT * FROM garden_entries WHERE user_id IN {ph} AND planted_date IS NULL"
            " ORDER BY plant_name ASC",
            id_args,
        ).fetchall() if season == current_year else []

        # Group by (year, month)
        grouped = defaultdict(list)
        for entry in entries:
            pd = entry.planted_date
            yr = pd.year if hasattr(pd, "year") else int(str(pd)[:4])
            mo = pd.month if hasattr(pd, "month") else int(str(pd)[5:7])
            grouped[(yr, mo)].append(entry)

        grouped_entries = sorted(grouped.items())  # [((yr, mo), [entries]), ...]

        shared_names = _shared_user_names(db, uid)
        ff_fert = _feature_fertilization(g.user)
        ff_water = _feature_watering(g.user)
        water_deadline = _local_date_plus(1)
        today_for_pill = today_str
        fert_pill_map = {}
        if ff_fert:
            for _e in list(entries) + list(unscheduled):
                fert_pill_map[_e["id"]] = _fert_pill_date(_e, today_for_pill)
        return render_template(
            "garden_index.html",
            grouped_entries=grouped_entries,
            unscheduled=unscheduled,
            current_year=season,
            this_year=current_year,
            season_years=season_years,
            shared_names=shared_names,
            today=today_str,
            fert_deadline=fert_deadline,
            fert_pill_map=fert_pill_map,
            ff_fert=ff_fert,
            ff_water=ff_water,
            water_deadline=water_deadline,
        )

    @app.route("/garden/new", methods=["GET", "POST"])
    @login_required
    def garden_new():
        db = get_db()
        feature_gz = _feature_garden_zones(g.user)
        zones_json = []
        if feature_gz:
            zones_json = [{"id": r["id"], "name": r["name"]} for r in
                          db.execute("SELECT id, name FROM yard_zones WHERE user_id = ? ORDER BY name ASC",
                                     (g.user["id"],)).fetchall()]
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        if request.method == "POST":
            plant_name = request.form.get("plant_name", "").strip()
            if not plant_name:
                flash("Plant name is required.")
                location_names = [r["location_name"] for r in db.execute(f"SELECT DISTINCT location_name FROM garden_entries WHERE user_id IN {ph} AND location_name IS NOT NULL ORDER BY location_name ASC", id_args).fetchall()]
                plant_names, plant_varieties = _build_plant_autocomplete_data(db, ids)
                return render_template("garden_entry_new.html", zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones_json]), form_values=request.form,
                                       feature_garden_zones=feature_gz, zones_json=zones_json,
                                       location_names=location_names,
                                       plant_names=plant_names, plant_varieties=plant_varieties)
            zone_id_to_save = None
            if feature_gz:
                zone_name_input = request.form.get("zone_name", "").strip()
                zone_id_input = request.form.get("zone_id", "").strip()
                if zone_name_input:
                    if zone_id_input:
                        try:
                            zid = int(zone_id_input)
                            zrow = db.execute("SELECT id FROM yard_zones WHERE id = ? AND user_id = ?", (zid, g.user["id"])).fetchone()
                            if zrow:
                                zone_id_to_save = zrow["id"]
                        except (ValueError, TypeError):
                            pass
                    if zone_id_to_save is None:
                        zrow = db.execute("SELECT id FROM yard_zones WHERE user_id = ? AND lower(name) = lower(?)", (g.user["id"], zone_name_input)).fetchone()
                        if zrow:
                            zone_id_to_save = zrow["id"]
                        else:
                            now_z = datetime.utcnow().isoformat(timespec="seconds")
                            zone_id_to_save = db.execute(
                                "INSERT INTO yard_zones (user_id, name, created_at) VALUES (?, ?, ?) RETURNING id",
                                (g.user["id"], zone_name_input, now_z),
                            ).fetchone()["id"]
            now = datetime.utcnow().isoformat(timespec="seconds")
            entry_id = db.execute(
                """INSERT INTO garden_entries
                   (user_id, plant_name, variety, location_type, location_name, planted_date, planting_method, notes, zone_id, created_at, updated_at, bed_spot)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
                (
                    g.user["id"],
                    plant_name,
                    request.form.get("variety", "").strip() or None,
                    _location_type_for(db, zone_id_to_save, request.form.get("location_name"),
                                       request.form.get("location_type")),
                    request.form.get("location_name", "").strip() or None,
                    request.form.get("planted_date", "").strip() or None,
                    request.form.get("planting_method", "").strip() or None,
                    request.form.get("notes", "").strip() or None,
                    zone_id_to_save,
                    now, now,
                    request.form.get("bed_spot", "").strip()[:BED_SPOT_MAX] or None,
                ),
            ).fetchone()["id"]
            _log_activity(db, g.user["id"], "garden_entry_added", plant_name)
            db.commit()
            flash("Entry added to your garden tracker.")
            return redirect(url_for("garden_detail", entry_id=entry_id))
        today = _local_today()
        location_names = [
            r["location_name"] for r in db.execute(
                f"SELECT DISTINCT location_name FROM garden_entries WHERE user_id IN {ph} AND location_name IS NOT NULL ORDER BY location_name ASC",
                id_args,
            ).fetchall()
        ]
        plant_names, plant_varieties = _build_plant_autocomplete_data(db, ids)
        # Pre-populate zone if navigated from a zone page
        prefill_zone_id = request.args.get("zone_id", type=int)
        prefill_zone_name = ""
        if feature_gz and prefill_zone_id:
            zrow = db.execute(
                "SELECT name FROM yard_zones WHERE id = ? AND user_id = ?",
                (prefill_zone_id, g.user["id"]),
            ).fetchone()
            if zrow:
                prefill_zone_name = zrow["name"]
        return render_template("garden_entry_new.html", zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones_json]),
                               form_values={"planted_date": today,
                                            "zone_name": prefill_zone_name,
                                            "zone_id": str(prefill_zone_id) if prefill_zone_name else ""},
                               feature_garden_zones=feature_gz, zones_json=zones_json,
                               location_names=location_names,
                               plant_names=plant_names, plant_varieties=plant_varieties)

    @app.route("/garden/<int:entry_id>")
    @login_required
    def garden_detail(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT * FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            flash("Entry not found.")
            return redirect(url_for("garden_index"))
        photos = db.execute(
            "SELECT * FROM garden_photos WHERE entry_id = ? ORDER BY photo_date DESC NULLS LAST, created_at DESC",
            (entry_id,),
        ).fetchall()
        today = _local_today()

        # Determine last fertilized: most recent of explicit entry field vs detected growth-log note
        # fertilization_date is the AI-inferred actual date; falls back to photo_date if not set
        last_fert_photo = db.execute(
            "SELECT COALESCE(fertilization_date, photo_date) AS fert_date, fertilizer_type"
            " FROM garden_photos WHERE entry_id = ? AND is_fertilization = 1"
            " ORDER BY COALESCE(fertilization_date, photo_date) DESC NULLS LAST, created_at DESC LIMIT 1",
            (entry_id,),
        ).fetchone()
        explicit_date = (entry["last_fertilized_date"] or "") if entry["last_fertilized_date"] else ""
        photo_fert_date = (last_fert_photo["fert_date"] or "") if last_fert_photo else ""
        if explicit_date and (not photo_fert_date or explicit_date >= photo_fert_date):
            last_fertilized = {"date": explicit_date, "type": entry["last_fertilizer_type"]}
        elif last_fert_photo:
            last_fertilized = {"date": photo_fert_date or None, "type": last_fert_photo["fertilizer_type"]}
        else:
            last_fertilized = None

        # Refresh next-fertilization suggestion when stale (skip if plant is never-fertilize)
        if not entry["never_fertilize"]:
            gen_at = entry["next_fertilization_generated_at"] if entry["next_fertilization_generated_at"] else None
            last_fert_date = last_fertilized["date"] if last_fertilized else None
            last_note_row = db.execute(
                "SELECT created_at FROM garden_photos WHERE entry_id = ? AND (is_fertilization IS NULL OR is_fertilization = 0) ORDER BY created_at DESC LIMIT 1",
                (entry_id,),
            ).fetchone()
            last_note_at = last_note_row["created_at"] if last_note_row else None
            needs_regen = (
                not gen_at
                or (last_fert_date and last_fert_date > gen_at[:10])
                or (entry["next_fertilization_date"] and entry["next_fertilization_date"] < today and not last_fert_date)
                or (last_note_at and gen_at and last_note_at > gen_at)
                or (gen_at and gen_at[:10] < _local_date_plus(-7))
                or (entry.get("next_fertilization_not_needed") and gen_at and gen_at[:10] < today)
            )
            if needs_regen:
                growth_notes = [
                    (r["photo_date"], r["notes"])
                    for r in db.execute(
                        "SELECT photo_date, notes FROM garden_photos WHERE entry_id = ? AND notes IS NOT NULL"
                        " ORDER BY photo_date ASC NULLS LAST, created_at ASC",
                        (entry_id,),
                    ).fetchall()
                ]
                user_location = g.user.get("location", "")
                fert_allowed, _ = _check_api_rate(db, g.user["id"], "fertilization")
                suggestion = _suggest_next_fertilization(db, entry, user_location, last_fertilized, growth_notes) if fert_allowed else None
                if suggestion:
                    entry = db.execute("SELECT * FROM garden_entries WHERE id = ?", (entry_id,)).fetchone()
            next_fertilization = {
                "date": entry["next_fertilization_date"],
                "note": entry["next_fertilization_note"],
                "planned_date": entry["planned_fertilization_date"],
                "never": False,
                "not_needed": bool(entry.get("next_fertilization_not_needed")),
            }
        else:
            next_fertilization = {"date": None, "note": None, "planned_date": None, "never": True, "not_needed": False}

        fert_deadline = _local_date_plus(3)
        ff_fert = _feature_fertilization(g.user)

        ff_water = _feature_watering(g.user)
        last_watered = None
        next_watering = None
        water_deadline = _local_date_plus(1)
        if ff_water:
            last_watered_date = entry.get("last_watered_date") or None
            last_watered = {"date": last_watered_date}
            if entry.get("never_water"):
                next_watering = {"date": None, "note": None, "frequency_days": None, "never": True}
            else:
                needs_regen = not entry.get("watering_generated_at")
                if needs_regen:
                    water_allowed, _ = _check_api_rate(db, g.user["id"], "watering")
                    if water_allowed:
                        water_growth_notes = [
                            (r["photo_date"], r["notes"])
                            for r in db.execute(
                                "SELECT photo_date, notes FROM garden_photos WHERE entry_id = ?"
                                " AND notes IS NOT NULL ORDER BY photo_date ASC NULLS LAST, created_at ASC",
                                (entry_id,),
                            ).fetchall()
                        ]
                        _suggest_watering_frequency(db, entry, g.user.get("location", ""), last_watered_date, water_growth_notes)
                        entry = db.execute("SELECT * FROM garden_entries WHERE id = ?", (entry_id,)).fetchone()
                next_watering = {
                    "date": entry.get("next_watering_date"),
                    "note": entry.get("watering_note"),
                    "frequency_days": entry.get("watering_frequency_days"),
                    "never": False,
                }

        feature_gz = _feature_garden_zones(g.user)
        entry_zone = None
        if feature_gz and entry["zone_id"]:
            zone_row = db.execute(
                "SELECT id, name FROM yard_zones WHERE id = ?", (entry["zone_id"],)
            ).fetchone()
            if zone_row:
                entry_zone = {"id": zone_row["id"], "name": zone_row["name"]}
        from_zone_id = request.args.get("from_zone", type=int)
        if feature_gz and from_zone_id:
            back_href = url_for("yard_zone_detail", zone_id=from_zone_id)
            back_label = "Zone"
        else:
            from_year = request.args.get("from_year", type=int)
            back_href = url_for("garden_index", year=from_year) if from_year else url_for("garden_index")
            back_label = "Edibles"
        entry_bed = _bed_for_entry(db, entry)
        bed_notes = _bed_notes_for_log(db, entry_bed, entry["done_for_season_at"] if entry["done_for_season"] else None)
        # Growth log = the plant's own notes plus its bed's notes, newest first (photos keep their order).
        log_items = [{"kind": "photo", "photo": ph_row, "date": ph_row["photo_date"] or ""} for ph_row in photos]
        log_items += [{"kind": "bed", **bn} for bn in bed_notes]
        log_items.sort(key=lambda item: item["date"] or "", reverse=True)
        return render_template("garden_entry_detail.html", entry=entry, photos=photos, today=today,
                               plant_again=_plant_again_map(db, [entry["id"]]).get(entry["id"]),
                               log_items=log_items, entry_bed=entry_bed,
                               last_fertilized=last_fertilized, next_fertilization=next_fertilization,
                               fert_deadline=fert_deadline, ff_fert=ff_fert,
                               ff_water=ff_water, last_watered=last_watered, next_watering=next_watering,
                               water_deadline=water_deadline,
                               feature_gz=feature_gz, entry_zone=entry_zone,
                               back_href=back_href, back_label=back_label)

    @app.route("/garden/<int:entry_id>/photos", methods=["POST"])
    @login_required
    def garden_add_photo(entry_id):
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT id FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            if is_ajax:
                return jsonify(error="Entry not found."), 404
            flash("Entry not found.")
            return redirect(url_for("garden_index"))
        image_path = save_upload(request.files.get("photo"), app.config["UPLOAD_FOLDER"], g.user["id"], "garden")
        note_text = request.form.get("photo_notes", "").strip() or None
        if not image_path and not note_text:
            if is_ajax:
                return jsonify(error="Please add a photo or write a note."), 400
            flash("Please add a photo or write a note.")
            return redirect(url_for("garden_detail", entry_id=entry_id))
        photo_date = request.form.get("photo_date", "").strip() or None
        planted_row = db.execute("SELECT planted_date FROM garden_entries WHERE id = ?", (entry_id,)).fetchone()
        planted_date = planted_row["planted_date"] if planted_row else None
        is_fert, fert_type, fert_date = _detect_fertilization(note_text)
        if is_fert and _has_date_hint(note_text):
            fert_date = _extract_fertilization_date(note_text, photo_date, planted_date)
        elif not is_fert and note_text:
            is_fert, fert_type, fert_date = _ai_detect_fertilization(note_text, photo_date, planted_date)
        photo_row = db.execute(
            "INSERT INTO garden_photos (entry_id, user_id, image_path, photo_date, notes, created_at, is_fertilization, fertilizer_type, fertilization_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (
                entry_id,
                g.user["id"],
                image_path,
                photo_date,
                note_text,
                datetime.utcnow().isoformat(timespec="seconds"),
                is_fert,
                fert_type,
                fert_date,
            ),
        ).fetchone()
        new_photo_id = photo_row["id"] if photo_row else None
        if is_fert:
            effective_date = fert_date or photo_date or _local_today()
            db.execute(
                "UPDATE garden_entries SET next_fertilization_generated_at = NULL,"
                " planned_fertilization_date = CASE"
                " WHEN planned_fertilization_date IS NOT NULL AND planned_fertilization_date <= ? THEN NULL"
                " ELSE planned_fertilization_date END WHERE id = ?",
                (effective_date, entry_id),
            )
        db.commit()
        if is_ajax:
            photo_url = url_for("uploads", filename=image_path) if image_path else None
            return jsonify(ok=True, photo_id=new_photo_id, photo_date=photo_date, note_text=note_text, photo_url=photo_url)
        flash("Note added.")
        return redirect(url_for("garden_detail", entry_id=entry_id))

    @app.route("/garden/photos/<int:photo_id>/edit", methods=["GET", "POST"])
    @login_required
    def garden_photo_edit(photo_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        photo = db.execute(
            f"SELECT gp.*, ge.id AS entry_id, ge.plant_name, ge.planted_date"
            f" FROM garden_photos gp JOIN garden_entries ge ON ge.id = gp.entry_id"
            f" WHERE gp.id = ? AND ge.user_id IN {ph}",
            [photo_id] + id_args,
        ).fetchone()
        if photo is None:
            flash("Note not found.")
            return redirect(url_for("garden_index"))
        if request.method == "POST":
            notes = request.form.get("notes", "").strip() or None
            photo_date = request.form.get("photo_date", "").strip() or None
            planted_date = photo["planted_date"]
            is_fert, fert_type, fert_date = _detect_fertilization(notes)
            if is_fert and _has_date_hint(notes):
                fert_date = _extract_fertilization_date(notes, photo_date, planted_date)
            elif not is_fert and notes:
                is_fert, fert_type, fert_date = _ai_detect_fertilization(notes, photo_date, planted_date)
            new_image_path = save_upload(request.files.get("photo"), app.config["UPLOAD_FOLDER"], g.user["id"], "garden")
            update_fields = [notes, photo_date, is_fert, fert_type, fert_date]
            if new_image_path:
                db.execute(
                    "UPDATE garden_photos SET notes = ?, photo_date = ?, is_fertilization = ?,"
                    " fertilizer_type = ?, fertilization_date = ?, image_path = ? WHERE id = ?",
                    update_fields + [new_image_path, photo_id],
                )
            else:
                db.execute(
                    "UPDATE garden_photos SET notes = ?, photo_date = ?, is_fertilization = ?,"
                    " fertilizer_type = ?, fertilization_date = ? WHERE id = ?",
                    update_fields + [photo_id],
                )
            db.commit()
            return redirect(url_for("garden_detail", entry_id=photo["entry_id"]))
        return render_template("garden_photo_edit.html", photo=photo)

    @app.route("/garden/photos/<int:photo_id>/delete", methods=["POST"])
    @login_required
    def garden_photo_delete(photo_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        photo = db.execute(
            f"SELECT gp.entry_id FROM garden_photos gp"
            f" JOIN garden_entries ge ON ge.id = gp.entry_id"
            f" WHERE gp.id = ? AND ge.user_id IN {ph}",
            [photo_id] + id_args,
        ).fetchone()
        if photo is None:
            flash("Note not found.")
            return redirect(url_for("garden_index"))
        entry_id = photo["entry_id"]
        db.execute("DELETE FROM garden_photos WHERE id = ?", (photo_id,))
        db.commit()
        return redirect(url_for("garden_detail", entry_id=entry_id))

    @app.route("/garden/photos/<int:photo_id>/update", methods=["POST"])
    @login_required
    def garden_photo_update(photo_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        photo = db.execute(
            f"SELECT id FROM garden_photos WHERE id = ? AND user_id IN {ph}",
            [photo_id] + id_args,
        ).fetchone()
        if photo is None:
            return jsonify(error="Not found"), 404
        notes = request.form.get("notes", "").strip() or None
        photo_date = request.form.get("photo_date", "").strip() or None
        planted_row = db.execute(
            "SELECT ge.planted_date FROM garden_photos gp"
            " JOIN garden_entries ge ON ge.id = gp.entry_id WHERE gp.id = ?",
            (photo_id,),
        ).fetchone()
        planted_date = planted_row["planted_date"] if planted_row else None
        is_fert, fert_type, fert_date = _detect_fertilization(notes)
        if is_fert and _has_date_hint(notes):
            fert_date = _extract_fertilization_date(notes, photo_date, planted_date)
        elif not is_fert and notes:
            is_fert, fert_type, fert_date = _ai_detect_fertilization(notes, photo_date, planted_date)
        db.execute(
            "UPDATE garden_photos SET notes = ?, photo_date = ?, is_fertilization = ?, fertilizer_type = ?, fertilization_date = ? WHERE id = ?",
            [notes, photo_date, is_fert, fert_type, fert_date, photo_id],
        )
        db.commit()
        return jsonify(ok=True)

    @app.route("/garden/<int:entry_id>/edit", methods=["GET", "POST"])
    @login_required
    def garden_edit(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT * FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            flash("Entry not found.")
            return redirect(url_for("garden_index"))
        feature_gz = _feature_garden_zones(g.user)
        zones_json = []
        current_zone_name = ""
        current_zone_id = ""
        if feature_gz:
            zones_json = [{"id": r["id"], "name": r["name"]} for r in
                          db.execute("SELECT id, name FROM yard_zones WHERE user_id = ? ORDER BY name ASC",
                                     (g.user["id"],)).fetchall()]
            if entry["zone_id"]:
                zrow = db.execute("SELECT id, name FROM yard_zones WHERE id = ?", (entry["zone_id"],)).fetchone()
                if zrow:
                    current_zone_name = zrow["name"]
                    current_zone_id = str(zrow["id"])
        plant_names, plant_varieties = _build_plant_autocomplete_data(db, ids)
        if request.method == "POST":
            plant_name = request.form.get("plant_name", "").strip()
            if not plant_name:
                flash("Plant name is required.")
                _loc_names = [r["location_name"] for r in db.execute(f"SELECT DISTINCT location_name FROM garden_entries WHERE user_id IN {ph} AND location_name IS NOT NULL ORDER BY location_name ASC", id_args).fetchall()]
                return render_template("garden_entry_edit.html", zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones_json]), entry=entry, form_values=request.form,
                                       feature_garden_zones=feature_gz, zones_json=zones_json,
                                       zone_name=request.form.get("zone_name", ""),
                                       zone_id=request.form.get("zone_id", ""),
                                       location_names=_loc_names,
                                       plant_names=plant_names, plant_varieties=plant_varieties)
            zone_id_to_save = entry["zone_id"]  # default: keep existing
            if feature_gz:
                zone_name_input = request.form.get("zone_name", "").strip()
                zone_id_input = request.form.get("zone_id", "").strip()
                if zone_name_input:
                    resolved = None
                    if zone_id_input:
                        try:
                            zid = int(zone_id_input)
                            zrow = db.execute("SELECT id FROM yard_zones WHERE id = ? AND user_id = ?", (zid, g.user["id"])).fetchone()
                            if zrow:
                                resolved = zrow["id"]
                        except (ValueError, TypeError):
                            pass
                    if resolved is None:
                        zrow = db.execute("SELECT id FROM yard_zones WHERE user_id = ? AND lower(name) = lower(?)", (g.user["id"], zone_name_input)).fetchone()
                        if zrow:
                            resolved = zrow["id"]
                        else:
                            now_z = datetime.utcnow().isoformat(timespec="seconds")
                            resolved = db.execute(
                                "INSERT INTO yard_zones (user_id, name, created_at) VALUES (?, ?, ?) RETURNING id",
                                (g.user["id"], zone_name_input, now_z),
                            ).fetchone()["id"]
                    zone_id_to_save = resolved
                else:
                    zone_id_to_save = None  # user cleared the zone field
            never_fertilize = 1 if request.form.get("never_fertilize") else 0
            db.execute(
                f"""UPDATE garden_entries
                   SET bed_spot = ?, plant_name = ?, variety = ?, location_type = ?, location_name = ?,
                       planted_date = ?, planting_method = ?, notes = ?, last_fertilized_date = ?, last_fertilizer_type = ?,
                       never_fertilize = ?, zone_id = ?, updated_at = ?
                   WHERE id = ? AND user_id IN {ph}""",
                [
                    (request.form.get("bed_spot", "").strip()[:BED_SPOT_MAX] or None)
                    if "bed_spot" in request.form else entry["bed_spot"],
                    plant_name,
                    request.form.get("variety", "").strip() or None,
                    _location_type_for(db, zone_id_to_save, request.form.get("location_name"),
                                       request.form.get("location_type")),
                    request.form.get("location_name", "").strip() or None,
                    request.form.get("planted_date", "").strip() or None,
                    request.form.get("planting_method", "").strip() or None,
                    request.form.get("notes", "").strip() or None,
                    request.form.get("last_fertilized_date", "").strip() or None,
                    request.form.get("last_fertilizer_type", "").strip() or None,
                    never_fertilize,
                    zone_id_to_save,
                    datetime.utcnow().isoformat(timespec="seconds"),
                    entry_id,
                ] + id_args,
            )
            new_fert_date = request.form.get("last_fertilized_date", "").strip() or None
            new_fert_type = request.form.get("last_fertilizer_type", "").strip() or None
            old_fert_date = entry["last_fertilized_date"] if entry["last_fertilized_date"] else None
            if never_fertilize:
                db.execute(
                    "UPDATE garden_entries SET next_fertilization_date = NULL, next_fertilization_note = NULL,"
                    " next_fertilization_generated_at = NULL, planned_fertilization_date = NULL WHERE id = ?",
                    (entry_id,),
                )
            elif new_fert_date and new_fert_date != old_fert_date:
                note_text = "Fertilized" + (f" with {new_fert_type}" if new_fert_type else "")
                db.execute(
                    "INSERT INTO garden_photos (entry_id, user_id, photo_date, notes, created_at, is_fertilization, fertilizer_type, fertilization_date)"
                    " VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                    (entry_id, g.user["id"], new_fert_date, note_text,
                     datetime.utcnow().isoformat(timespec="seconds"), new_fert_type, new_fert_date),
                )
            if not never_fertilize and new_fert_date != old_fert_date:
                if new_fert_date:
                    db.execute(
                        "UPDATE garden_entries SET next_fertilization_generated_at = NULL,"
                        " planned_fertilization_date = CASE"
                        " WHEN planned_fertilization_date IS NOT NULL AND planned_fertilization_date <= ? THEN NULL"
                        " ELSE planned_fertilization_date END WHERE id = ?",
                        (new_fert_date, entry_id),
                    )
                else:
                    db.execute(
                        "UPDATE garden_entries SET next_fertilization_generated_at = NULL WHERE id = ?",
                        (entry_id,),
                    )
            _log_activity(db, g.user["id"], "garden_entry_edited", plant_name)
            db.commit()
            flash("Entry updated.")
            return redirect(url_for("garden_detail", entry_id=entry_id))
        location_names = [r["location_name"] for r in db.execute(f"SELECT DISTINCT location_name FROM garden_entries WHERE user_id IN {ph} AND location_name IS NOT NULL ORDER BY location_name ASC", id_args).fetchall()]
        last_fert_photo = db.execute(
            "SELECT COALESCE(fertilization_date, photo_date) AS fert_date, fertilizer_type"
            " FROM garden_photos WHERE entry_id = ? AND is_fertilization = 1"
            " ORDER BY COALESCE(fertilization_date, photo_date) DESC NULLS LAST, created_at DESC LIMIT 1",
            (entry_id,),
        ).fetchone()
        explicit_date = (entry["last_fertilized_date"] or "") if entry["last_fertilized_date"] else ""
        photo_fert_date = (last_fert_photo["fert_date"] or "") if last_fert_photo else ""
        if explicit_date and (not photo_fert_date or explicit_date >= photo_fert_date):
            last_fertilized = {"date": explicit_date, "type": entry["last_fertilizer_type"]}
        elif last_fert_photo:
            last_fertilized = {"date": photo_fert_date or None, "type": last_fert_photo["fertilizer_type"]}
        else:
            last_fertilized = None
        next_fertilization = {
            "date": entry["next_fertilization_date"],
            "note": entry["next_fertilization_note"],
            "planned_date": entry["planned_fertilization_date"],
            "never": bool(entry["never_fertilize"]),
        }
        _today = _local_today()
        _fert_deadline = _local_date_plus(3)
        return render_template("garden_entry_edit.html", zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones_json]), entry=entry, form_values=entry,
                               feature_garden_zones=feature_gz, zones_json=zones_json,
                               zone_name=current_zone_name, zone_id=current_zone_id,
                               location_names=location_names, last_fertilized=last_fertilized,
                               next_fertilization=next_fertilization,
                               today=_today, fert_deadline=_fert_deadline,
                               plant_names=plant_names, plant_varieties=plant_varieties)

    @app.route("/garden/wrap-up", methods=["GET", "POST"])
    @login_required
    def garden_wrapup():
        """Review plants still marked growing: mark the finished ones done and say whether
        you'd plant each again. In the fall this covers this season; otherwise earlier ones."""
        db = get_db()
        user_id = g.user["id"]
        ids = _shared_user_ids(db, user_id)
        today = _local_today()
        this_year = int(today[:4])
        state = _wrapup_state(db, user_id, ids, today)
        candidates = state["candidates"]
        if request.method == "POST":
            done_n = kept_n = again_n = 0
            for e in candidates:
                eid = e["id"]
                if request.form.get(f"done_{eid}") == "1":
                    _set_done_for_season(db, user_id, eid, e["plant_name"], True)
                    done_n += 1
                else:
                    kept_n += 1
                answer = (request.form.get(f"again_{eid}") or "").strip().lower()
                if answer in PLANT_AGAIN:
                    _save_plant_again(db, user_id, e, answer, request.form.get(f"again_note_{eid}"))
                    again_n += 1
            db.execute("UPDATE users SET wrapup_dismissed = ? WHERE id = ?", (state["key"], user_id))
            if candidates:
                _log_activity(db, user_id, "season_wrapup_done",
                              f"{done_n} done, {kept_n} kept growing, {again_n} plant-again answers ({state['phase']})")
            db.commit()
            carry = f"kept growing into {this_year}" if state["phase"] == "new" else "still growing"
            if done_n and kept_n:
                flash(f"Marked {done_n} done for the season. {kept_n} {carry}.")
            elif done_n:
                flash(f"Marked {done_n} done for the season."
                      + (f" Ready for {this_year}!" if state["phase"] == "new" else ""))
            else:
                flash(f"All {kept_n} {carry}.")
            return redirect(url_for("dashboard"))
        _log_activity(db, user_id, "season_wrapup_opened", f"{len(candidates)} plants ({state['phase']})")
        db.commit()
        from gardenpal.edible_kinds import REASONS
        return render_template(
            "garden_wrapup.html",
            finished=[e for e in candidates if not e["stays"]],
            staying=[e for e in candidates if e["stays"]],
            reasons=REASONS, this_year=this_year, phase=state["phase"],
            again=_plant_again_map(db, [e["id"] for e in candidates]),
            season_label=str(state["season"]),
        )

    @app.route("/garden/wrap-up/dismiss", methods=["POST"])
    @login_required
    def garden_wrapup_dismiss():
        db = get_db()
        user_id = g.user["id"]
        state = _wrapup_state(db, user_id, _shared_user_ids(db, user_id), _local_today())
        db.execute("UPDATE users SET wrapup_dismissed = ? WHERE id = ?", (state["key"], user_id))
        _log_activity(db, user_id, "season_wrapup_dismissed", state["key"])
        db.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(ok=True)
        return redirect(url_for("dashboard"))

    @app.route("/garden/<int:entry_id>/plant-again", methods=["POST"])
    @login_required
    def garden_plant_again(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT id, plant_name FROM garden_entries WHERE id = ? AND user_id IN {ph}", [entry_id] + id_args
        ).fetchone()
        if entry is None:
            return jsonify(error="not found"), 404
        data = request.get_json(silent=True) or request.form
        answer = str(data.get("answer") or "").strip().lower()
        if answer not in PLANT_AGAIN:
            return jsonify(error="Choose Yes, Maybe or No."), 400
        _save_plant_again(db, g.user["id"], entry, answer, data.get("note"))
        db.commit()
        return jsonify(ok=True, **_plant_again_map(db, [entry_id])[entry_id])

    @app.route("/garden/<int:entry_id>/toggle-done", methods=["POST"])
    @login_required
    def garden_toggle_done(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT id, plant_name, done_for_season FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            return jsonify({"error": "not found"}), 404
        new_val = 0 if entry["done_for_season"] else 1
        _set_done_for_season(db, g.user["id"], entry_id, entry["plant_name"], bool(new_val))
        db.commit()
        return jsonify({"ok": True, "done_for_season": new_val})

    @app.route("/garden/<int:entry_id>/delete", methods=["POST"])
    @login_required
    def garden_delete(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT plant_name FROM garden_entries WHERE id = ? AND user_id IN {ph}", [entry_id] + id_args
        ).fetchone()
        db.execute(f"DELETE FROM garden_entries WHERE id = ? AND user_id IN {ph}", [entry_id] + id_args)
        if entry:
            _log_activity(db, g.user["id"], "garden_entry_deleted", entry["plant_name"])
        db.commit()
        flash("Entry deleted.")
        return redirect(url_for("garden_index"))

    @app.route("/garden/<int:entry_id>/plan-fertilize", methods=["POST"])
    @login_required
    def garden_plan_fertilize(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT * FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            flash("Entry not found.")
            return redirect(url_for("garden_index"))
        clear_planned = bool(request.form.get("clear_planned_date"))
        planned_date = None if clear_planned else (request.form.get("planned_date", "").strip() or None)
        never = 1 if request.form.get("never_fertilize") else 0
        clear_fertilized = bool(request.form.get("clear_fertilized"))
        last_fert_date = request.form.get("last_fertilized_date", "").strip() or None
        last_fert_type = request.form.get("last_fertilizer_type", "").strip() or None
        if last_fert_date and not _ISO_DATE_RE.match(last_fert_date):
            last_fert_date = None
        if clear_fertilized:
            last_fert_date = None
            last_fert_type = None
        fert_date_changed = last_fert_date != (entry["last_fertilized_date"] or None)
        # If the user moved last-fertilized to a date on/after the planned date, the
        # planned date is now stale — clear it so the system recalculates.
        if planned_date and last_fert_date and last_fert_date >= planned_date:
            planned_date = None
            clear_planned = True
        if never:
            db.execute(
                "UPDATE garden_entries SET never_fertilize = 1, planned_fertilization_date = NULL,"
                " next_fertilization_date = NULL, next_fertilization_note = NULL,"
                " next_fertilization_generated_at = NULL, next_fertilization_not_needed = 0,"
                " last_fertilized_date = ?, last_fertilizer_type = ? WHERE id = ?",
                (last_fert_date, last_fert_type, entry_id),
            )
        else:
            db.execute(
                "UPDATE garden_entries SET planned_fertilization_date = ?, never_fertilize = 0,"
                " next_fertilization_not_needed = 0,"
                " last_fertilized_date = ?,"
                " last_fertilizer_type = COALESCE(?, last_fertilizer_type)"
                + (", next_fertilization_generated_at = NULL" if (fert_date_changed or clear_planned) else "")
                + " WHERE id = ?",
                (planned_date, last_fert_date, last_fert_type, entry_id),
            )
        if clear_fertilized:
            db.execute(
                "UPDATE garden_entries SET last_fertilizer_type = NULL WHERE id = ?",
                (entry_id,),
            )
            db.execute(
                "UPDATE garden_photos SET is_fertilization = 0, fertilization_date = NULL, fertilizer_type = NULL"
                " WHERE entry_id = ? AND is_fertilization = 1",
                (entry_id,),
            )
        if fert_date_changed and not clear_fertilized:
            _log_activity(db, g.user["id"], "fertilized", entry["plant_name"])
        db.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            next_date = None
            next_note = None
            if fert_date_changed and not clear_fertilized and not never:
                growth_notes_rows = db.execute(
                    "SELECT photo_date, notes FROM garden_photos WHERE entry_id = ? ORDER BY photo_date",
                    (entry_id,),
                ).fetchall()
                growth_notes_list = [(r["photo_date"], r["notes"]) for r in growth_notes_rows]
                user_location = g.user.get("location") if g.user else None
                lf = {"date": last_fert_date, "type": last_fert_type}
                result = _suggest_next_fertilization(db, entry, user_location, lf, growth_notes_list)
                next_date = result.get("date") if result else None
                next_note = result.get("note") if result else None
            return jsonify({"ok": True, "last_date": last_fert_date or None,
                            "cleared": bool(clear_fertilized),
                            "next_date": next_date, "next_note": next_note})
        if request.form.get("from_dashboard"):
            return redirect(url_for("dashboard"))
        return redirect(url_for("garden_detail", entry_id=entry_id))

    @app.route("/garden/<int:entry_id>/fertilizer-type", methods=["POST"])
    @login_required
    def garden_set_fertilizer_type(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT id FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            return jsonify({"error": "Not found"}), 404
        ftype = (request.form.get("fertilizer_type") or "").strip() or None
        db.execute(
            "UPDATE garden_entries SET last_fertilizer_type = ? WHERE id = ?",
            (ftype, entry_id),
        )
        db.execute(
            "UPDATE garden_photos SET fertilizer_type = ? WHERE entry_id = ?"
            " AND is_fertilization = 1 AND photo_date = (SELECT MAX(photo_date)"
            " FROM garden_photos WHERE entry_id = ? AND is_fertilization = 1)",
            (ftype, entry_id, entry_id),
        )
        db.commit()
        return jsonify({"ok": True})

    @app.route("/garden/<int:entry_id>/log-fertilization", methods=["POST"])
    @login_required
    def garden_log_fertilization(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT id FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            return jsonify({"error": "Not found"}), 404
        fert_date = (request.form.get("date") or "").strip() or None
        fertilizer_type = (request.form.get("fertilizer_type") or "").strip() or None
        if not fert_date or not _ISO_DATE_RE.match(fert_date):
            return jsonify({"error": "Invalid date"}), 400
        note_text = "Fertilized" + (f" — {fertilizer_type}" if fertilizer_type else "")
        photo_row = db.execute(
            "INSERT INTO garden_photos"
            " (entry_id, user_id, photo_date, notes, created_at, is_fertilization, fertilizer_type, fertilization_date)"
            " VALUES (?, ?, ?, ?, ?, 1, ?, ?)"
            " RETURNING id",
            (entry_id, g.user["id"], fert_date, note_text,
             datetime.utcnow().isoformat(timespec="seconds"), fertilizer_type, fert_date),
        ).fetchone()
        photo_id = photo_row["id"] if photo_row else None
        if fertilizer_type:
            db.execute(
                "UPDATE garden_entries SET last_fertilizer_type = COALESCE(?, last_fertilizer_type) WHERE id = ?",
                (fertilizer_type, entry_id),
            )
        db.commit()
        return jsonify({"ok": True, "date": fert_date, "note_text": note_text, "photo_id": photo_id})

    @app.route("/garden/<int:entry_id>/never-fertilize", methods=["POST"])
    @login_required
    def garden_set_never_fertilize(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT id FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            return jsonify({"error": "Not found"}), 404
        never = 1 if request.form.get("never_fertilize") else 0
        if never:
            db.execute(
                "UPDATE garden_entries SET never_fertilize = 1, planned_fertilization_date = NULL,"
                " next_fertilization_date = NULL, next_fertilization_note = NULL,"
                " next_fertilization_generated_at = NULL WHERE id = ?",
                (entry_id,),
            )
        else:
            db.execute("UPDATE garden_entries SET never_fertilize = 0 WHERE id = ?", (entry_id,))
        db.commit()
        return jsonify({"ok": True})

    @app.route("/garden/<int:entry_id>/plan-watering", methods=["POST"])
    @login_required
    def garden_plan_watering(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT id, plant_name, watering_frequency_days FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            flash("Entry not found.")
            return redirect(url_for("garden_index"))
        if "has_tracking_update" in request.form:
            never_water = 1 if request.form.get("never_water") else 0
            if never_water:
                db.execute(
                    "UPDATE garden_entries SET never_water = 1, next_watering_date = NULL, watering_generated_at = NULL WHERE id = ?",
                    (entry_id,),
                )
                db.commit()
                return redirect(url_for("garden_detail", entry_id=entry_id))
            else:
                db.execute("UPDATE garden_entries SET never_water = 0 WHERE id = ?", (entry_id,))
        raw_date = request.form.get("last_watered_date", "").strip()
        if not raw_date:
            raw_date = _local_today()
        if not _ISO_DATE_RE.match(raw_date):
            raw_date = _local_today()
        freq = entry["watering_frequency_days"]
        if freq:
            next_date = (date.fromisoformat(raw_date) + timedelta(days=freq)).isoformat()
        else:
            next_date = None
        db.execute(
            "UPDATE garden_entries SET last_watered_date = ?, next_watering_date = ? WHERE id = ?",
            (raw_date, next_date, entry_id),
        )
        _log_activity(db, g.user["id"], "watered", entry["plant_name"])
        db.commit()
        if request.form.get("from_dashboard"):
            return redirect(url_for("dashboard"))
        return redirect(url_for("garden_detail", entry_id=entry_id))

    @app.route("/garden/<int:entry_id>/never-water", methods=["POST"])
    @login_required
    def garden_set_never_water(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT id FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            return jsonify({"error": "Not found"}), 404
        never = 1 if request.form.get("never_water") else 0
        if never:
            db.execute(
                "UPDATE garden_entries SET never_water = 1, next_watering_date = NULL, watering_generated_at = NULL WHERE id = ?",
                (entry_id,),
            )
        else:
            db.execute("UPDATE garden_entries SET never_water = 0 WHERE id = ?", (entry_id,))
        db.commit()
        return jsonify({"ok": True})

    @app.route("/garden/<int:entry_id>/watered-today", methods=["POST"])
    @login_required
    def garden_watered_today(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT id, plant_name, watering_frequency_days FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            return jsonify({"error": "Not found"}), 404
        today = _local_today()
        freq = entry["watering_frequency_days"]
        next_date = (date.fromisoformat(today) + timedelta(days=freq)).isoformat() if freq else None
        db.execute(
            "UPDATE garden_entries SET last_watered_date = ?, next_watering_date = ?, never_water = 0 WHERE id = ?",
            (today, next_date, entry_id),
        )
        _log_activity(db, g.user["id"], "watered", entry["plant_name"])
        db.commit()
        return jsonify({"ok": True, "today": today, "next_date": next_date})

    @app.route("/garden/<int:entry_id>/fertilized-today", methods=["POST"])
    @login_required
    def garden_fertilized_today(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT * FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            return jsonify({"error": "Not found"}), 404
        today = _local_today()
        fertilizer_type = (request.form.get("fertilizer_type") or "").strip() or None
        db.execute(
            "UPDATE garden_entries SET last_fertilized_date = ?, last_fertilizer_type = COALESCE(?, last_fertilizer_type),"
            " planned_fertilization_date = NULL, next_fertilization_generated_at = NULL WHERE id = ?",
            (today, fertilizer_type, entry_id),
        )
        note_text = "Fertilized" + (f" — {fertilizer_type}" if fertilizer_type else "")
        photo_row = db.execute(
            "INSERT INTO garden_photos"
            " (entry_id, user_id, photo_date, notes, created_at, is_fertilization, fertilizer_type, fertilization_date)"
            " VALUES (?, ?, ?, ?, ?, 1, ?, ?)"
            " RETURNING id",
            (entry_id, g.user["id"], today, note_text,
             datetime.utcnow().isoformat(timespec="seconds"), fertilizer_type, today),
        ).fetchone()
        photo_id = photo_row["id"] if photo_row else None
        _log_activity(db, g.user["id"], "fertilized", entry["plant_name"])
        db.commit()
        entry = db.execute("SELECT * FROM garden_entries WHERE id = ?", [entry_id]).fetchone()
        growth_notes = db.execute(
            "SELECT photo_date, notes FROM garden_photos WHERE entry_id = ? ORDER BY photo_date",
            (entry_id,),
        ).fetchall()
        growth_notes_list = [(r["photo_date"], r["notes"]) for r in growth_notes]
        user_location = g.user.get("location") if g.user else None
        last_fertilized = {"date": today, "type": fertilizer_type}
        result = _suggest_next_fertilization(db, entry, user_location, last_fertilized, growth_notes_list)
        next_date = result.get("date") if result else None
        next_note = result.get("note") if result else None
        next_not_needed = bool(result.get("not_needed")) if result else False
        return jsonify({"ok": True, "today": today, "next_date": next_date, "next_note": next_note, "next_not_needed": next_not_needed, "photo_id": photo_id})

    @app.route("/watering/mark-all-today", methods=["POST"])
    @login_required
    def watering_mark_all_today():
        db = get_db()
        user_id = g.user["id"]
        ids = _shared_user_ids(db, user_id)
        ph, id_args = _in_ids(ids)
        today = _local_today()
        items = request.form.getlist("item")
        for item in items:
            try:
                kind, raw_id = item.split(":", 1)
                eid = int(raw_id)
            except (ValueError, AttributeError):
                continue
            if kind == "edible":
                row = db.execute(
                    f"SELECT id, watering_frequency_days FROM garden_entries WHERE id = ? AND user_id IN {ph}",
                    [eid] + id_args,
                ).fetchone()
                if row:
                    freq = row["watering_frequency_days"]
                    next_date = (date.fromisoformat(today) + timedelta(days=freq)).isoformat() if freq else None
                    db.execute(
                        "UPDATE garden_entries SET last_watered_date = ?, next_watering_date = ? WHERE id = ?",
                        (today, next_date, eid),
                    )
            elif kind == "ornamental":
                row = db.execute(
                    "SELECT id, watering_frequency_days FROM plants WHERE id = ? AND user_id = ?",
                    (eid, user_id),
                ).fetchone()
                if row:
                    freq = row["watering_frequency_days"]
                    next_date = (date.fromisoformat(today) + timedelta(days=freq)).isoformat() if freq else None
                    db.execute(
                        "UPDATE plants SET last_watered_date = ?, next_watering_date = ? WHERE id = ?",
                        (today, next_date, eid),
                    )
        if items:
            _log_activity(db, g.user["id"], "watered_all", f"{len(items)} plants")
        db.commit()
        return redirect(url_for("dashboard"))

    @app.route("/garden/<int:entry_id>/duplicate")
    @login_required
    def garden_duplicate(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        src = db.execute(
            f"SELECT * FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if src is None:
            flash("Entry not found.")
            return redirect(url_for("garden_index"))
        feature_gz = _feature_garden_zones(g.user)
        zones_json = []
        zone_name = ""
        zone_id = ""
        if feature_gz:
            zones_json = [{"id": r["id"], "name": r["name"]} for r in
                          db.execute("SELECT id, name FROM yard_zones WHERE user_id = ? ORDER BY name ASC",
                                     (g.user["id"],)).fetchall()]
            if src["zone_id"]:
                zrow = db.execute("SELECT id, name FROM yard_zones WHERE id = ?", (src["zone_id"],)).fetchone()
                if zrow:
                    zone_name = zrow["name"]
                    zone_id = str(zrow["id"])
        location_names = [r["location_name"] for r in db.execute(
            f"SELECT DISTINCT location_name FROM garden_entries WHERE user_id IN {ph} AND location_name IS NOT NULL ORDER BY location_name ASC",
            id_args,
        ).fetchall()]
        plant_names, plant_varieties = _build_plant_autocomplete_data(db, ids)
        form_values = {
            "plant_name": src["plant_name"],
            "variety": src["variety"] or "",
            "location_type": src["location_type"] or "",
            "location_name": src["location_name"] or "",
            "bed_spot": src["bed_spot"] or "",
            "planted_date": src["planted_date"] or "",
            "planting_method": src["planting_method"] or "",
            "notes": src["notes"] or "",
            "zone_name": zone_name,
            "zone_id": zone_id,
        }
        return render_template("garden_entry_new.html", zone_beds=_zone_beds_by_zone(db, [z["id"] for z in zones_json]),
                               form_values=form_values,
                               feature_garden_zones=feature_gz, zones_json=zones_json,
                               location_names=location_names,
                               plant_names=plant_names, plant_varieties=plant_varieties)

    @app.route("/garden/<int:entry_id>/assign-zone", methods=["POST"])
    @login_required
    def garden_assign_zone(entry_id):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        entry = db.execute(
            f"SELECT id FROM garden_entries WHERE id = ? AND user_id IN {ph}",
            [entry_id] + id_args,
        ).fetchone()
        if entry is None:
            flash("Entry not found.")
            return redirect(url_for("garden_index"))
        zone_id = request.form.get("zone_id", type=int)
        if zone_id:
            zone = db.execute(
                "SELECT id FROM yard_zones WHERE id = ? AND user_id = ?",
                (zone_id, g.user["id"]),
            ).fetchone()
            if zone is None:
                flash("Zone not found.")
                return redirect(url_for("garden_index"))
        db.execute("UPDATE garden_entries SET zone_id = ? WHERE id = ?", (zone_id, entry_id))
        db.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(ok=True)
        return_zone = request.form.get("return_zone_id", type=int) or zone_id
        if return_zone:
            return redirect(url_for("yard_zone_detail", zone_id=return_zone))
        return redirect(url_for("garden_index"))

    @app.route("/api/plant-chat", methods=["POST"])
    @login_required
    def plant_chat():
        try:
            import anthropic as _anthropic
        except ImportError:
            return jsonify(error="Chat assistant not available."), 503

        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            return jsonify(error="Chat assistant not configured."), 503

        data = request.get_json(silent=True) or {}
        message = (data.get("message") or "").strip()
        plant_id = data.get("plant_id")
        history = (data.get("history") or [])[-10:]

        if not message or not plant_id:
            return jsonify(error="Message and plant_id are required."), 400

        db = get_db()
        user_id = g.user["id"]
        ids = _shared_user_ids(db, user_id)
        ph, id_args = _in_ids(ids)

        plant = db.execute(
            f"SELECT * FROM plants WHERE id = ? AND user_id IN {ph}",
            (plant_id, *id_args),
        ).fetchone()
        if plant is None:
            return jsonify(error="Plant not found."), 404

        allowed, reason = _check_api_rate(db, user_id, "chat")
        if not allowed:
            return jsonify(error=reason), 429

        _log_activity(db, user_id, "plant_chat", message[:200])
        db.commit()

        today = _local_today()
        user_location = (g.user.get("location") or "").strip()

        # Build plant context
        lines = [f"Plant: {plant['name']}"]
        if plant["scientific_name"]: lines.append(f"Scientific name: {plant['scientific_name']}")
        if plant["description"]:     lines.append(f"Description: {plant['description']}")
        if plant["plant_form"]:      lines.append(f"Form: {plant['plant_form']}")
        if plant["height_category"]: lines.append(f"Height: {plant['height_category']}")
        if plant["size_info"]:       lines.append(f"Size: {plant['size_info']}")
        if plant["flowering_schedule"]: lines.append(f"Flowering: {plant['flowering_schedule']}")
        if plant["sun_exposure"]:    lines.append(f"Sun: {plant['sun_exposure']}")
        if plant["lifecycle"]:       lines.append(f"Lifecycle: {plant['lifecycle']}")
        if plant["evergreen_status"]: lines.append(f"Evergreen status: {plant['evergreen_status']}")
        if plant["pnw_native"]:      lines.append("Native to the user's region: yes")

        # Zone placements and yard notes
        pz_rows = db.execute(
            f"""SELECT yp.id, z.name AS zone_name, z.description AS zone_description
                FROM yard_plants yp JOIN yard_zones z ON z.id = yp.zone_id
                WHERE yp.user_id IN {ph} AND lower(yp.plant_name) = lower(?)
                ORDER BY z.name ASC""",
            (*id_args, plant["name"]),
        ).fetchall()
        if pz_rows:
            pz_ids = [r["id"] for r in pz_rows]
            ph2, pz_id_args = _in_ids(pz_ids)
            note_rows = db.execute(
                f"SELECT yard_plant_id, note_date, notes FROM yard_plant_notes"
                f" WHERE yard_plant_id IN {ph2} ORDER BY note_date ASC NULLS LAST, created_at ASC",
                pz_id_args,
            ).fetchall()
            notes_by_pz = {}
            for n in note_rows:
                notes_by_pz.setdefault(n["yard_plant_id"], []).append(n)
            for r in pz_rows:
                lines.append(f"Yard zone: {r['zone_name']}")
                if r["zone_description"]:
                    lines.append(f"  Zone notes: {r['zone_description']}")
                for n in notes_by_pz.get(r["id"], []):
                    date_part = f" ({n['note_date']})" if n["note_date"] else ""
                    lines.append(f"  Note{date_part}: {n['notes']}")

        plant_context = "\n".join(lines)

        note_zone = pz_rows[0]["zone_name"] if pz_rows else None
        system = (
            f"You are a knowledgeable gardening assistant helping with a specific ornamental plant. Today is {today}.\n"
            + (f"The user's location: {user_location}\n" if user_location else "")
            + f"\nPlant details and notes:\n{plant_context}\n\n"
            "Answer questions about this plant — care, pruning, pests, companion planting, seasonal needs, etc. "
            "Use the notes and location to give specific, relevant advice. "
            "Keep replies concise and practical. "
            "Never use markdown bold (**text**) or other markdown formatting in your replies."
            + (f" When the user wants to save an observation or care note, use the save_note tool (saves to zone: {note_zone})." if note_zone else "")
        )

        tools = []
        if pz_rows:
            tools = [
                {
                    "name": "save_note",
                    "description": "Save an observation, care note, or milestone about this plant. Call this when the user wants to record something they've done or noticed.",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "note_text": {"type": "string", "description": "The text of the note to save"},
                            "note_date": {"type": "string", "description": "Date in YYYY-MM-DD format. Defaults to today if omitted."},
                        },
                        "required": ["note_text"],
                    },
                }
            ]

        messages = [{"role": m["role"], "content": m["content"]} for m in history if m.get("role") in ("user", "assistant")]
        messages.append({"role": "user", "content": message})

        note_saved = None
        client = _metered_client(api_key=api_key)

        try:
            for _ in range(4):
                create_kwargs = dict(
                    model="claude-sonnet-5-5",
                    max_tokens=512,
                    system=system,
                    messages=messages,
                )
                if tools:
                    create_kwargs["tools"] = tools
                resp = client.messages.create(**create_kwargs)
                messages.append({"role": "assistant", "content": resp.content})

                if resp.stop_reason != "tool_use":
                    reply = next((b.text for b in resp.content if hasattr(b, "text")), "").strip()
                    _log_ai_chat(db, user_id, g.user["username"], "ornamental", message, plant_name=plant["name"])
                    result = {"reply": reply}
                    if note_saved:
                        result["note_saved"] = note_saved
                    return jsonify(result)

                tool_results = []
                for block in resp.content:
                    if not hasattr(block, "type") or block.type != "tool_use":
                        continue
                    inp = block.input
                    if block.name == "save_note" and pz_rows:
                        note_text = (inp.get("note_text") or "").strip()
                        raw_date = (inp.get("note_date") or today).strip()
                        note_date = raw_date if _ISO_DATE_RE.match(raw_date) else today
                        if note_text:
                            db.execute(
                                "INSERT INTO yard_plant_notes (yard_plant_id, user_id, note_date, notes, created_at) VALUES (?, ?, ?, ?, ?)",
                                (pz_rows[0]["id"], g.user["id"], note_date, note_text, datetime.utcnow().isoformat(timespec="seconds")),
                            )
                            db.commit()
                            note_saved = {"text": note_text, "date": note_date, "zone": pz_rows[0]["zone_name"]}
                            tool_result = "Note saved."
                        else:
                            tool_result = "Error: note text was empty."
                    else:
                        tool_result = "Unknown tool."
                    tool_results.append({"type": "tool_result", "tool_use_id": block.id, "content": tool_result})

                messages.append({"role": "user", "content": tool_results})

            _log_ai_chat(db, user_id, g.user["username"], "ornamental", message, plant_name=plant["name"])
            result = {"reply": "Done."}
            if note_saved:
                result["note_saved"] = note_saved
            return jsonify(result)

        except Exception as exc:
            try:
                db.execute(
                    "INSERT INTO chat_error_log (user_id, error_type, error_message, logged_at) VALUES (?, ?, ?, ?)",
                    (user_id, type(exc).__name__, str(exc)[:500], datetime.utcnow().isoformat(timespec="seconds")),
                )
                db.commit()
            except Exception:
                pass
            return jsonify(error="Assistant unavailable — please try again."), 503

    @app.route("/api/entry-chat", methods=["POST"])
    @login_required
    def entry_chat():
        try:
            import anthropic as _anthropic
        except ImportError:
            return jsonify(error="Chat assistant not available."), 503
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            return jsonify(error="Chat assistant not configured."), 503

        data = request.get_json(silent=True) or {}
        message = (data.get("message") or "").strip()
        entry_id = data.get("entry_id")
        history = (data.get("history") or [])[-10:]
        if not message or not entry_id:
            return jsonify(error="message and entry_id are required."), 400

        db = get_db()
        user_id = g.user["id"]
        ids = _shared_user_ids(db, user_id)
        ph, id_args = _in_ids(ids)

        entry = db.execute(
            f"SELECT ge.*, yz.name AS zone_name, yz.description AS zone_description"
            f" FROM garden_entries ge"
            f" LEFT JOIN yard_zones yz ON yz.id = ge.zone_id"
            f" WHERE ge.id = ? AND ge.user_id IN {ph}",
            (entry_id, *id_args),
        ).fetchone()
        if entry is None:
            return jsonify(error="Entry not found."), 404

        allowed, reason = _check_api_rate(db, user_id, "chat")
        if not allowed:
            return jsonify(error=reason), 429

        _log_activity(db, user_id, "garden_chat", message[:200])
        db.commit()

        today = _local_today()
        user_location = (g.user.get("location") or "").strip()

        # Build entry context
        lines = [f"Plant: {entry['plant_name']}"]
        if entry["variety"]:       lines.append(f"Variety: {entry['variety']}")
        if entry["location_type"]: lines.append(f"Location type: {entry['location_type'].replace('_', ' ')}")
        if entry["location_name"]: lines.append(f"Location name: {entry['location_name']}")
        if entry["bed_spot"]:      lines.append(f"Spot within the bed: {entry['bed_spot']}")
        if entry["zone_name"]:     lines.append(f"Yard zone: {entry['zone_name']}")
        if entry.get("zone_description"): lines.append(f"Zone notes: {entry['zone_description']}")
        bed = _bed_for_entry(db, entry)
        if bed:
            bed_summary = _bed_summary(db, bed)
            if bed_summary:
                lines.append(f"Bed/container '{bed['name']}': {bed_summary}")
        if entry["planted_date"]:  lines.append(f"Planted: {entry['planted_date']}")
        if entry["notes"]:         lines.append(f"Entry notes: {entry['notes']}")
        lines.append("Status: done for the season" if entry["done_for_season"] else "Status: still growing")

        # Last fertilization
        last_fert_photo = db.execute(
            "SELECT COALESCE(fertilization_date, photo_date) AS fert_date, fertilizer_type"
            " FROM garden_photos WHERE entry_id = ? AND is_fertilization = 1"
            " ORDER BY COALESCE(fertilization_date, photo_date) DESC NULLS LAST, created_at DESC LIMIT 1",
            (entry_id,),
        ).fetchone()
        explicit_date = (entry["last_fertilized_date"] or "") if entry["last_fertilized_date"] else ""
        photo_fert_date = (last_fert_photo["fert_date"] or "") if last_fert_photo else ""
        if explicit_date and (not photo_fert_date or explicit_date >= photo_fert_date):
            fert_str = explicit_date
            fert_type = entry["last_fertilizer_type"]
        elif last_fert_photo:
            fert_str = photo_fert_date or None
            fert_type = last_fert_photo["fertilizer_type"]
        else:
            fert_str = None
            fert_type = None
        if fert_str:
            ft = f" ({fert_type})" if fert_type else ""
            lines.append(f"Last fertilized: {fert_str}{ft}")

        # Growth log notes
        note_rows = db.execute(
            "SELECT photo_date, notes FROM garden_photos"
            " WHERE entry_id = ? AND notes IS NOT NULL"
            " ORDER BY photo_date ASC NULLS LAST, created_at ASC",
            (entry_id,),
        ).fetchall()
        if note_rows:
            lines.append("Growth log:")
            for r in note_rows:
                date_part = f" ({r['photo_date']})" if r["photo_date"] else ""
                lines.append(f"  Log{date_part}: {r['notes']}")

        entry_context = "\n".join(lines)

        system = (
            f"You are a knowledgeable gardening assistant helping with a specific edible plant. Today is {today}.\n"
            + (f"The user's location: {user_location}\n" if user_location else "")
            + f"\nPlant details:\n{entry_context}\n\n"
            "Answer questions about this plant — care, watering, fertilizing, pests, harvesting, companion planting, seasonal needs, etc. "
            "Use the growth log notes and location to give specific, relevant advice. "
            "Keep replies concise and practical. "
            "When the user wants to record an observation or care note, use the save_note tool. "
            "When the user says this plant is finished for the year (harvested out, pulled, died back) or asks to "
            "mark it done for the season, use set_done_for_season; use it with done=false to undo. "
            "Never use markdown bold (**text**) or other markdown formatting. "
            "Always format dates as 'Month Day' (e.g. 'May 17'), never as YYYY-MM-DD."
        )

        tools = [
            {
                "name": "save_note",
                "description": "Save an observation, care note, or milestone to this plant's growth log.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "note_text": {"type": "string", "description": "The note to save"},
                        "note_date": {"type": "string", "description": "Date in YYYY-MM-DD format, defaults to today"},
                    },
                    "required": ["note_text"],
                },
            },
            {
                "name": "set_done_for_season",
                "description": "Mark this plant as done for the season (finished, harvested out, pulled) or undo "
                               "that. Done plants are dimmed in the list and stop getting watering and "
                               "fertilization reminders.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "done": {"type": "boolean", "description": "true = done for the season, false = still growing"},
                    },
                    "required": ["done"],
                },
            },
        ]

        messages = [{"role": m["role"], "content": m["content"]} for m in history if m.get("role") in ("user", "assistant")]
        messages.append({"role": "user", "content": message})

        note_saved = None
        done_state = None
        client = _metered_client(api_key=api_key)
        try:
            for _ in range(4):
                resp = client.messages.create(
                    model="claude-sonnet-5-5",
                    max_tokens=512,
                    system=system,
                    tools=tools,
                    messages=messages,
                )
                messages.append({"role": "assistant", "content": resp.content})

                if resp.stop_reason != "tool_use":
                    reply = next((b.text for b in resp.content if hasattr(b, "text")), "").strip()
                    _log_ai_chat(db, user_id, g.user["username"], "edible", message, plant_name=entry["plant_name"])
                    result = {"reply": reply}
                    if note_saved:
                        result["note_saved"] = note_saved
                    if done_state is not None:
                        result["done_for_season"] = done_state
                    return jsonify(result)

                tool_results = []
                for block in resp.content:
                    if not hasattr(block, "type") or block.type != "tool_use":
                        continue
                    inp = block.input
                    if block.name == "save_note":
                        note_text = (inp.get("note_text") or "").strip()
                        raw_date = (inp.get("note_date") or today).strip()
                        note_date = raw_date if _ISO_DATE_RE.match(raw_date) else today
                        if note_text and entry["user_id"] == user_id:
                            planted_date = entry["planted_date"]
                            is_fert, fert_type_det, fert_date_det = _detect_fertilization(note_text)
                            db.execute(
                                "INSERT INTO garden_photos"
                                " (entry_id, user_id, image_path, photo_date, notes, created_at, is_fertilization, fertilizer_type, fertilization_date)"
                                " VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?)",
                                (entry_id, user_id, note_date, note_text,
                                 datetime.utcnow().isoformat(timespec="seconds"),
                                 is_fert, fert_type_det, fert_date_det),
                            )
                            db.commit()
                            note_saved = {"text": note_text, "date": note_date}
                            tool_result = "Note saved."
                        else:
                            tool_result = "Error: note text was empty or entry is read-only."
                    elif block.name == "set_done_for_season":
                        done = inp.get("done")
                        if not isinstance(done, bool):
                            tool_result = "Error: done must be true or false."
                        elif entry["user_id"] != user_id:
                            tool_result = "Error: this plant belongs to your garden partner and is read-only."
                        else:
                            _set_done_for_season(db, user_id, entry_id, entry["plant_name"], done)
                            db.commit()
                            done_state = 1 if done else 0
                            tool_result = "Marked done for the season." if done else "Marked as still growing."
                    else:
                        tool_result = "Unknown tool."
                    tool_results.append({"type": "tool_result", "tool_use_id": block.id, "content": tool_result})

                messages.append({"role": "user", "content": tool_results})

            _log_ai_chat(db, user_id, g.user["username"], "edible", message, plant_name=entry["plant_name"])
            result = {"reply": "Done."}
            if note_saved:
                result["note_saved"] = note_saved
            if done_state is not None:
                result["done_for_season"] = done_state
            return jsonify(result)

        except Exception as exc:
            _log_chat_error(db, user_id, g.user["username"], message, type(exc).__name__, str(exc)[:500])
            return jsonify(error="Assistant unavailable — please try again."), 503

    @app.route("/api/garden-chat", methods=["POST"])
    @login_required
    def garden_chat():
        try:
            import anthropic as _anthropic
        except ImportError:
            return jsonify(error="Chat assistant not available."), 503

        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            return jsonify(error="Chat assistant not configured."), 503

        data = request.get_json(silent=True) or {}
        message = (data.get("message") or "").strip()
        history = (data.get("history") or [])[-10:]  # cap at last 10 messages

        if not message:
            return jsonify(error="Message is required."), 400

        db = get_db()
        user_id = g.user["id"]

        allowed, reason = _check_api_rate(db, user_id, "chat")
        if not allowed:
            return jsonify(error=reason), 429

        _log_activity(db, user_id, "garden_chat", message[:200])
        db.commit()
        today = _local_today()
        ids = _shared_user_ids(db, user_id)
        ph, id_args = _in_ids(ids)

        entries = db.execute(
            f"""SELECT ge.id, ge.plant_name, ge.variety, ge.location_type, ge.location_name, ge.bed_spot,
                       ge.planted_date, ge.notes, ge.user_id, ge.zone_id, yz.name AS zone_name,
                       yz.description AS zone_description, ge.planting_method, ge.done_for_season
            FROM garden_entries ge
            LEFT JOIN yard_zones yz ON yz.id = ge.zone_id
            WHERE ge.user_id IN {ph}
            ORDER BY CASE WHEN ge.planted_date IS NULL THEN 1 ELSE 0 END, ge.planted_date DESC""",
            id_args,
        ).fetchall()
        # This season in full; earlier seasons as a summary (look_up_past_season has the rest).
        entries, past_seasons = _split_by_season(db, entries, int(today[:4]))
        past_text = _past_seasons_text(db, past_seasons, user_id)

        zones = db.execute(
            f"SELECT id, name, description FROM yard_zones WHERE user_id IN {ph} ORDER BY name ASC",
            id_args,
        ).fetchall()

        # Fetch all growth-log notes grouped by entry
        growth_notes: dict = {}
        if entries:
            eids = [e["id"] for e in entries]
            eid_ph = "(" + ",".join(["?"] * len(eids)) + ")"
            for row in db.execute(
                f"SELECT entry_id, photo_date, notes FROM garden_photos"
                f" WHERE entry_id IN {eid_ph} AND notes IS NOT NULL"
                f" ORDER BY photo_date ASC NULLS LAST, created_at ASC",
                eids,
            ).fetchall():
                growth_notes.setdefault(row["entry_id"], []).append(
                    (row["photo_date"], row["notes"])
                )

        if entries:
            lines = []
            for e in entries:
                ln = f"  ID {e['id']}: {e['plant_name']}"
                if e["user_id"] != user_id: ln += " [partner's — read only]"
                if e["done_for_season"]: ln += " [done for the season]"
                if e["variety"]: ln += f"\n    Variety: {e['variety']}"
                if e["location_type"] or e["location_name"]:
                    loc = e["location_type"].replace("_", " ") if e["location_type"] else ""
                    if e["location_name"]:
                        loc = f"{loc} — {e['location_name']}" if loc else e["location_name"]
                    if e["bed_spot"]:
                        loc += f" (spot: {e['bed_spot']})"
                    ln += f"\n    Location: {loc}"
                if e["zone_name"]:
                    ln += f"\n    Zone: {e['zone_name']}"
                    if e.get("zone_description"): ln += f"\n    Zone notes: {e['zone_description']}"
                if e["planted_date"]: ln += f"\n    Planted: {e['planted_date']}"
                if e.get("planting_method"):
                    _pm_labels = {"direct_sow": "Direct sow", "seed_transplant": "Seed transplant", "young_plant": "Young plant / starts"}
                    ln += f"\n    Started from: {_pm_labels.get(e['planting_method'], e['planting_method'])}"
                if e["notes"]: ln += f"\n    Notes: {e['notes']}"
                for note_date, note_text in growth_notes.get(e["id"], []):
                    date_part = f" ({note_date})" if note_date else ""
                    ln += f"\n    Log{date_part}: {note_text}"
                lines.append(ln)
            entries_text = "\n".join(lines)
        else:
            entries_text = "  (nothing this season yet)" if past_text else "  (no entries yet)"

        zones_text = "\n".join(
            f"  - {z['name']} (ID {z['id']})" + (f": {z['description']}" if z.get("description") else "")
            for z in zones
        ) or "  (no zones yet)"
        beds_text = _beds_context_text(db, ids)
        system = (
            f"You are a concise assistant for an edible garden tracker. Today is {today}.\n\n"
            f"This season's garden entries (includes notes, log entries, location types, dates, and yard zone):\n{entries_text}\n\n"
            + (f"Earlier seasons (summary only; call look_up_past_season for their full notes and logs):\n{past_text}\n\n" if past_text else "")
            + f"Available yard zones:\n{zones_text}\n\n"
            + (f"Beds and containers (an entry is in a bed when its Location name matches the bed in the same zone):\n{beds_text}\n\n" if beds_text else "")
            +
            "Answer questions using all the information provided above — notes and log entries contain details like "
            "soil amendments, fertilizers, observations, and other specifics the user has recorded. "
            "If the answer is in the notes or logs, use it. Only say you don't know something if it genuinely "
            "isn't recorded anywhere in the data above or in look_up_past_season. "
            "Earlier seasons are only summarised: when the user asks about a past year, call look_up_past_season first. "
            "When the user names a plant without a year, they mean this season's unless they say otherwise. "
            "Help the user add plants, add notes, update details, assign or change yard zones, mark plants done for the season, or answer questions about their garden. "
            "Use set_done_for_season when the user says plants are finished for the year (harvested out, pulled, died back); pass every matching entry in one call. "
            "You can edit beds and containers: use update_beds to set type, size, sun exposure or soil/amendments "
            "(pass every matching bed in one call; for soil, append to what's there unless the user asks to replace it), "
            "and add_bed_note for dated events like adding compost. If a bed has no type set, judge from its name and the "
            "location type of the plants in it, and ask if unsure. "
            "Entries marked [partner's — read only] belong to a shared garden partner — answer questions about them but do NOT call any tool on them. "
            "For bulk changes call the relevant tool once per entry. "
            "If a tool returns an error, skip that entry silently and continue with the remaining ones — do NOT apologise or stop early. "
            "Only mention a failure at the end if every single attempt failed. "
            "Keep replies short — just confirm what was done. "
            "If a plant name is ambiguous (multiple matches), list the options and ask which one. "
            "Never mention entry IDs or zone IDs to the user — they are internal only. "
            "Always format dates for the user as 'Month Day' (e.g. 'May 17', never '2026-05-17'). "
            "Never use markdown bold (**text**) or other markdown in your replies."
        )

        tools = [
            {
                "name": "add_garden_entry",
                "description": "Add a new plant to the user's edible garden.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "plant_name": {"type": "string"},
                        "variety": {"type": "string"},
                        "location_type": {"type": "string", "enum": ["raised_bed", "in_ground", "container", "greenhouse", "grow_bag", "other"]},
                        "location_name": {"type": "string", "description": "e.g. 'Raised bed 1'"},
                        "planted_date": {"type": "string", "description": "YYYY-MM-DD"},
                        "planting_method": {"type": "string", "enum": ["direct_sow", "seed_transplant", "young_plant"], "description": "How the plant was started: direct sow, seed transplant, or young plant/starts"},
                        "notes": {"type": "string"},
                        "zone_name": {"type": "string", "description": "Name of an existing yard zone to assign this plant to"},
                    },
                    "required": ["plant_name"],
                },
            },
            {
                "name": "add_garden_note",
                "description": "Add a text note or observation to an existing garden entry.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_id": {"type": "integer"},
                        "note": {"type": "string"},
                        "note_date": {"type": "string", "description": "YYYY-MM-DD, defaults to today"},
                    },
                    "required": ["entry_id", "note"],
                },
            },
            {
                "name": "update_garden_entry",
                "description": "Update fields of an existing garden entry (variety, location, planted date, etc.).",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_id": {"type": "integer"},
                        "plant_name": {"type": "string"},
                        "variety": {"type": "string"},
                        "location_type": {"type": "string", "enum": ["raised_bed", "in_ground", "container", "greenhouse", "grow_bag", "other"]},
                        "location_name": {"type": "string"},
                        "bed_spot": {"type": "string", "description": "Where in its bed the plant sits, e.g. 'north end'. Empty string clears it."},
                        "planted_date": {"type": "string", "description": "YYYY-MM-DD"},
                        "planting_method": {"type": "string", "enum": ["direct_sow", "seed_transplant", "young_plant"]},
                        "notes": {"type": "string"},
                    },
                    "required": ["entry_id"],
                },
            },
            {
                "name": "set_entry_zone",
                "description": "Assign or change the yard zone for an existing garden entry. Use zone_name to identify the zone, or omit it to remove the zone assignment.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_id": {"type": "integer"},
                        "zone_name": {"type": "string", "description": "Name of the yard zone to assign. Omit or pass null to clear the zone."},
                    },
                    "required": ["entry_id"],
                },
            },
            _DONE_FOR_SEASON_TOOL,
            *_BED_TOOLS,
            PAST_SEASON_TOOL,
        ]

        messages = list(history) + [{"role": "user", "content": message}]
        changed = False
        client = _metered_client(api_key=api_key)

        try:
            for _ in range(10):
                response = client.messages.create(
                    model="claude-sonnet-5-5",
                    max_tokens=1024,
                    system=system,
                    tools=tools,
                    messages=messages,
                )
                messages.append({"role": "assistant", "content": response.content})

                if response.stop_reason != "tool_use":
                    text = next((b.text for b in response.content if hasattr(b, "text")), "Done.")
                    _log_ai_chat(db, user_id, g.user["username"], "edible", message)
                    return jsonify(reply=text, changed=changed)

                # Execute tool calls
                tool_results = []
                for block in response.content:
                    if not hasattr(block, "type") or block.type != "tool_use":
                        continue
                    inp = block.input
                    result = {}
                    try:
                        if block.name == "add_garden_entry":
                            pname = (inp.get("plant_name") or "").strip()
                            if not pname:
                                result = {"error": "plant_name is required"}
                            else:
                                zone_id_val = None
                                zname = (inp.get("zone_name") or "").strip()
                                if zname:
                                    zrow = db.execute(
                                        f"SELECT id FROM yard_zones WHERE user_id IN {ph} AND lower(name) = lower(?)",
                                        (*id_args, zname),
                                    ).fetchone()
                                    if zrow:
                                        zone_id_val = zrow["id"]
                                now = datetime.utcnow().isoformat(timespec="seconds")
                                row = db.execute(
                                    """INSERT INTO garden_entries
                                    (user_id, plant_name, variety, location_type, location_name, planted_date, planting_method, notes, zone_id, created_at, updated_at)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
                                    (
                                        user_id, pname,
                                        (inp.get("variety") or "").strip() or None,
                                        (inp.get("location_type") or "").strip() or None,
                                        (inp.get("location_name") or "").strip() or None,
                                        _parse_date_to_iso((inp.get("planted_date") or "").strip(), today),
                                        (inp.get("planting_method") or "").strip() or None,
                                        (inp.get("notes") or "").strip() or None,
                                        zone_id_val,
                                        now, now,
                                    ),
                                ).fetchone()
                                _log_activity(db, user_id, "garden_entry_added", pname)
                                db.commit()
                                changed = True
                                result = {"ok": True, "entry_id": row["id"]}

                        elif block.name == "add_garden_note":
                            eid = inp.get("entry_id")
                            note = (inp.get("note") or "").strip()
                            if not eid or not note:
                                result = {"error": "entry_id and note are required"}
                            else:
                                entry = db.execute(
                                    "SELECT id, user_id, planted_date FROM garden_entries WHERE id = ?",
                                    (eid,),
                                ).fetchone()
                                if not entry:
                                    result = {"error": f"Entry {eid} not found — skip it and continue with others"}
                                elif entry["user_id"] != user_id:
                                    result = {"error": f"Entry {eid} belongs to your garden partner and is read-only — skip it and continue with the user's own entries"}
                                else:
                                    note_date = _parse_date_to_iso(inp.get("note_date") or today, today)
                                    planted_date = entry["planted_date"]
                                    is_fert, fert_type, fert_date = _detect_fertilization(note)
                                    if is_fert and _has_date_hint(note):
                                        fert_date = _extract_fertilization_date(note, note_date, planted_date)
                                    elif not is_fert:
                                        is_fert, fert_type, fert_date = _ai_detect_fertilization(note, note_date, planted_date)
                                    db.execute(
                                        """INSERT INTO garden_photos
                                        (entry_id, user_id, image_path, photo_date, notes, created_at, is_fertilization, fertilizer_type, fertilization_date)
                                        VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?)""",
                                        (eid, user_id, note_date, note,
                                         datetime.utcnow().isoformat(timespec="seconds"),
                                         is_fert, fert_type, fert_date),
                                    )
                                    if is_fert and fert_date:
                                        db.execute(
                                            "UPDATE garden_entries SET last_fertilized_date = ?, last_fertilizer_type = COALESCE(?, last_fertilizer_type),"
                                            " next_fertilization_date = NULL, next_fertilization_note = NULL,"
                                            " next_fertilization_generated_at = NULL, planned_fertilization_date = NULL"
                                            " WHERE id = ? AND (last_fertilized_date IS NULL OR last_fertilized_date <= ?)",
                                            (fert_date, fert_type or None, eid, fert_date),
                                        )
                                    db.commit()
                                    changed = True
                                    result = {"ok": True}

                        elif block.name == "update_garden_entry":
                            eid = inp.get("entry_id")
                            if not eid:
                                result = {"error": "entry_id is required"}
                            else:
                                entry = db.execute(
                                    "SELECT id, user_id FROM garden_entries WHERE id = ?",
                                    (eid,),
                                ).fetchone()
                                if not entry:
                                    result = {"error": f"Entry {eid} not found — skip it and continue with others"}
                                elif entry["user_id"] != user_id:
                                    result = {"error": f"Entry {eid} belongs to your garden partner and is read-only — skip it and continue with the user's own entries"}
                                else:
                                    fields = ["plant_name", "variety", "location_type", "location_name", "bed_spot", "planted_date", "planting_method", "notes"]
                                    sets, params = [], []
                                    for f in fields:
                                        if f in inp:
                                            val = (inp[f] or "").strip() or None
                                            if f == "planted_date" and val:
                                                val = _parse_date_to_iso(val, today)
                                            sets.append(f"{f} = ?")
                                            params.append(val)
                                    if sets:
                                        sets.append("updated_at = ?")
                                        params.append(datetime.utcnow().isoformat(timespec="seconds"))
                                        params += [eid, user_id]
                                        db.execute(
                                            f"UPDATE garden_entries SET {', '.join(sets)} WHERE id = ? AND user_id = ?",
                                            params,
                                        )
                                        db.commit()
                                        changed = True
                                        result = {"ok": True, "updated": [f for f in fields if f in inp]}
                                    else:
                                        result = {"error": "No fields to update"}
                        elif block.name == "set_entry_zone":
                            eid = inp.get("entry_id")
                            if not eid:
                                result = {"error": "entry_id is required"}
                            else:
                                entry = db.execute(
                                    "SELECT id, user_id FROM garden_entries WHERE id = ?", (eid,)
                                ).fetchone()
                                if not entry:
                                    result = {"error": f"Entry {eid} not found"}
                                elif entry["user_id"] != user_id:
                                    result = {"error": f"Entry {eid} belongs to your garden partner and is read-only"}
                                else:
                                    zname = (inp.get("zone_name") or "").strip()
                                    zone_id_val = None
                                    if zname:
                                        zrow = db.execute(
                                            f"SELECT id FROM yard_zones WHERE user_id IN {ph} AND lower(name) = lower(?)",
                                            (*id_args, zname),
                                        ).fetchone()
                                        if not zrow:
                                            result = {"error": f"Zone '{zname}' not found — available zones: {', '.join(z['name'] for z in zones)}"}
                                        else:
                                            zone_id_val = zrow["id"]
                                    if zone_id_val is not None or not zname:
                                        db.execute(
                                            "UPDATE garden_entries SET zone_id = ?, updated_at = ? WHERE id = ?",
                                            (zone_id_val, datetime.utcnow().isoformat(timespec="seconds"), eid),
                                        )
                                        db.commit()
                                        changed = True
                                        result = {"ok": True, "zone_id": zone_id_val}

                        elif block.name == "set_done_for_season":
                            result = _tool_set_done_for_season(db, user_id, inp)
                            changed = changed or "ok" in result

                        elif block.name == "update_beds":
                            result = _tool_update_beds(db, user_id, inp)
                            changed = changed or "ok" in result

                        elif block.name == "add_bed_note":
                            result = _tool_add_bed_note(db, user_id, inp)
                            changed = changed or "ok" in result

                        elif block.name == "look_up_past_season":
                            result = _tool_look_up_past_season(db, user_id, inp)

                        else:
                            result = {"error": f"Unknown tool: {block.name}"}
                    except Exception as exc:
                        result = {"error": str(exc)}

                    if "error" in result:
                        _log_chat_error(db, user_id, g.user["username"], message,
                                        f"tool_{block.name}", result["error"])

                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": json.dumps(result),
                    })
                messages.append({"role": "user", "content": tool_results})

            return jsonify(reply="Something went wrong — please try again.", changed=False)

        except _anthropic.AuthenticationError as exc:
            _log_chat_error(db, user_id, g.user["username"], message, "billing_auth", str(exc))
            return jsonify(reply="The garden assistant is currently unavailable.", changed=False), 503
        except _anthropic.RateLimitError as exc:
            _log_chat_error(db, user_id, g.user["username"], message, "rate_limit", str(exc))
            return jsonify(reply="The assistant is busy right now — please try again in a moment.", changed=False), 429
        except _anthropic.APIStatusError as exc:
            if exc.status_code == 402:
                _log_chat_error(db, user_id, g.user["username"], message, "billing_credits", str(exc))
                return jsonify(reply="The garden assistant is currently unavailable.", changed=False), 503
            if exc.status_code in (529, 503):
                _log_chat_error(db, user_id, g.user["username"], message, "overloaded", str(exc))
                return jsonify(reply="The assistant is temporarily overloaded — please try again in a moment.", changed=False), 503
            _log_chat_error(db, user_id, g.user["username"], message, f"api_{exc.status_code}", str(exc))
            return jsonify(reply="The assistant encountered an error — please try again.", changed=False), 502
        except Exception as exc:
            _log_chat_error(db, user_id, g.user["username"], message, "unknown", str(exc))
            return jsonify(reply="Something went wrong — please try again.", changed=False), 500

    # ── Garden Tips ─────────────────────────────────────────────────────────

    def _garden_tips_prompt(db, user_id, user_location, today_str, existing_tips=None):
        """The prompt for a new batch of tips, or None when tips can't be made
        (no API key, or nothing planted yet)."""
        try:
            import anthropic as _anthropic  # noqa: F401
        except ImportError:
            return None
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return None

        ids = _shared_user_ids(db, user_id)
        ph, id_args = _in_ids(ids)

        # Gather edible garden entries
        entries = db.execute(
            f"""SELECT ge.id, ge.user_id, ge.plant_name, ge.variety, ge.planted_date, ge.notes,
                       ge.location_type, ge.location_name, yz.name AS zone_name,
                       ge.done_for_season
                FROM garden_entries ge
                LEFT JOIN yard_zones yz ON yz.id = ge.zone_id
                WHERE ge.user_id IN {ph}
                ORDER BY ge.planted_date DESC""",
            id_args,
        ).fetchall()

        # Gather ALL library plants (Claude will decide what's seasonally relevant)
        lib_plants = db.execute(
            f"""SELECT p.name, p.scientific_name, p.lifecycle, p.plant_form, p.notes, c.name AS category
                FROM plants p
                LEFT JOIN plant_categories pc ON pc.plant_id = p.id
                LEFT JOIN categories c ON c.id = pc.category_id
                WHERE p.user_id IN {ph}
                ORDER BY p.name ASC""",
            id_args,
        ).fetchall()

        if not entries and not lib_plants:
            return None  # nothing to tip on
        # Tips are about this season; last season only matters for rotation and planning.
        entries, past_seasons = _split_by_season(db, entries, int(today_str[:4]))
        last_season = _past_seasons_text(db, past_seasons, user_id, years=1, with_notes=False, with_ids=False)
        last_season = "\n".join(l for l in last_season.splitlines() if not l.startswith("  Earlier:"))

        edible_lines = []
        for e in entries:
            ln = e["plant_name"]
            if e["variety"]: ln += f" ({e['variety']})"
            parts = []
            if e["planted_date"]: parts.append(f"planted {e['planted_date']}")
            if e["location_type"]: parts.append(e["location_type"].replace("_", " "))
            if e["zone_name"]: parts.append(f"zone: {e['zone_name']}")
            if e["done_for_season"]: parts.append("done for season")
            if parts: ln += " — " + ", ".join(parts)
            edible_lines.append(ln)

        lib_lines = [p["name"] + (f" [{p['lifecycle']}]" if p["lifecycle"] else "") + (f" ({p['category']})" if p.get("category") else "") for p in lib_plants]

        all_plants = edible_lines + lib_lines
        plants_block = "\n".join(f"  - {l}" for l in all_plants) if all_plants else "  (garden not yet set up)"
        already_seen = ""
        if existing_tips:
            titles = [t.get("title", "") for t in existing_tips if t.get("title")]
            if titles:
                already_seen = (
                    "\n\nThe gardener has already received these tips recently — "
                    "do NOT repeat the same advice, even if worded differently:\n"
                    + "\n".join(f"  - {tl}" for tl in titles[:20])
                )

        return (
            f"Today is {today_str}. Location: {user_location or "not set (give advice that holds in most temperate climates, and say when timing depends on the region)"}.\n\n"
            f"This gardener is actively growing:\n{plants_block}"
            + (f"\n\nLast season they grew (finished; use only for crop rotation and planning, not care tips):\n{last_season}" if last_season else "")
            + f"{already_seen}\n\n"
            "Give 2-3 practical gardening tips for exactly this moment in the growing season. "
            "Plants marked 'done for season' have finished producing — focus tips on what comes next for those (bed cleanup, soil prep, cover cropping, succession planting). "
            "For plants still actively growing, focus on what to do this week: harvest timing, extending the season, ripening, pruning, protecting from first frost, etc. "
            "Be specific to the plants listed and the time of year. "
            "You MUST return at least 2 tips — if you can't think of highly specific ones, give the most useful seasonal advice for these plants. "
            "Each tip: a short title (≤15 words) and one concrete detail sentence. "
            "Write each tip as one JSON object on its own line, like this:\n"
            "{\"title\": \"...\", \"detail\": \"...\"}\n"
            "{\"title\": \"...\", \"detail\": \"...\"}\n"
            "No array brackets, no markdown, no explanation."
        )

    def _parse_tip_line(line):
        """One tip from a line of model output, or None. Tolerates the model wrapping
        its lines in a JSON array or code fence anyway."""
        line = line.strip()
        if line.startswith("["):
            line = line[1:].strip()
        if line.endswith("]"):
            line = line[:-1].strip()
        line = line.rstrip(",").strip()
        if not line.startswith("{"):
            return None
        try:
            tip = json.loads(line)
        except ValueError:
            return None
        if not isinstance(tip, dict) or not str(tip.get("title") or "").strip():
            return None
        return {"title": str(tip["title"]).strip(), "detail": str(tip.get("detail") or "").strip()}

    def _stream_garden_tips(prompt, timing):
        """Yield each tip as soon as the model finishes writing its line.
        Records ai_first_ms and ai_total_ms in `timing`."""
        import anthropic as _anthropic
        client = _metered_client(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        started = _time.monotonic()
        buf, raw, yielded = "", "", 0

        def _tip_out(tip):
            if "ai_first_ms" not in timing:
                timing["ai_first_ms"] = int((_time.monotonic() - started) * 1000)
            return tip

        with client.messages.stream(
            model="claude-sonnet-5-5",
            max_tokens=600,
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            for text in stream.text_stream:
                raw += text
                buf += text
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    tip = _parse_tip_line(line)
                    if tip:
                        yielded += 1
                        yield _tip_out(tip)
        tip = _parse_tip_line(buf)
        if tip:
            yielded += 1
            yield _tip_out(tip)
        if not yielded:
            # Fallback: the model returned a JSON array on a single line.
            body = raw.strip()
            if body.startswith("```"):
                body = body.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
            try:
                arr = json.loads(body)
            except ValueError:
                arr = []
            for item in arr if isinstance(arr, list) else []:
                tip = _parse_tip_line(json.dumps(item)) if isinstance(item, dict) else None
                if tip:
                    yield _tip_out(tip)
        timing["ai_total_ms"] = int((_time.monotonic() - started) * 1000)

    def _load_tip_history(db, user_id):
        """Tips from the last 30 days, newest first (max 40)."""
        from datetime import timezone
        row = db.execute("SELECT garden_tips FROM users WHERE id = ?", (user_id,)).fetchone()
        history = []
        if row and row["garden_tips"]:
            try:
                history = json.loads(row["garden_tips"])
            except Exception:
                history = []
            if not isinstance(history, list):
                history = []
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        pruned = []
        for t in history:
            ts_str = t.get("generated_at", "") if isinstance(t, dict) else ""
            if not ts_str:
                continue  # drop old-format tips without a timestamp
            try:
                ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= cutoff:
                    pruned.append(t)
            except Exception:
                pass  # drop unparseable entries
        return pruned[:40]

    def _tips_are_fresh(history):
        """True when the newest tip is under TIPS_MAX_AGE_HOURS old."""
        from datetime import timezone
        if not history:
            return False
        try:
            newest = datetime.fromisoformat(history[0]["generated_at"].replace("Z", "+00:00"))
            if newest.tzinfo is None:
                newest = newest.replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - newest).total_seconds() < TIPS_MAX_AGE_HOURS * 3600
        except Exception:
            return False

    def _record_tips_timing(db, user_id, timing):
        """Store one refresh's timings for the admin view; returns the row id."""
        try:
            row = db.execute(
                "INSERT INTO garden_tips_timing (user_id, logged_at, forced, streamed, process_age_ms,"
                " prep_ms, ai_first_ms, ai_total_ms, server_ms, tip_count, error)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (user_id, datetime.utcnow().isoformat(timespec="seconds"),
                 1 if timing.get("forced") else 0, 1 if timing.get("streamed") else 0,
                 timing.get("process_age_ms"), timing.get("prep_ms"), timing.get("ai_first_ms"),
                 timing.get("ai_total_ms"), timing.get("server_ms"), timing.get("tip_count", 0),
                 (timing.get("error") or None) and str(timing["error"])[:500]),
            ).fetchone()
            db.commit()
            return row["id"]
        except Exception:
            db.rollback()
            return None

    def _save_new_tips(db, user_id, history, new_tips, now_iso):
        """Put a new batch at the front of the history and store it."""
        history = new_tips + history
        db.execute(
            "UPDATE users SET garden_tips = ?, garden_tips_generated_at = ? WHERE id = ?",
            (json.dumps(history), now_iso, user_id),
        )
        _log_activity(db, user_id, "garden_tips_refresh", "")
        db.commit()
        return history

    @app.route("/api/garden-tips")
    @login_required
    def garden_tips():
        """Tips for the home screen. A new batch is written when the newest is over
        TIPS_MAX_AGE_HOURS old, or on ?refresh=1. With ?stream=1 a new batch arrives as
        newline-delimited JSON: one {"type": "tip"} line per tip as the model writes it,
        then {"type": "done", "tips": [...full history...]}."""
        request_started = _time.monotonic()
        try:
            db = get_db()
            user_id = g.user["id"]
            force = request.args.get("refresh") == "1"
            history = _load_tip_history(db, user_id)
            if not force and _tips_are_fresh(history):
                return jsonify(tips=history)
            prompt = _garden_tips_prompt(db, user_id, (g.user.get("location") or "").strip(),
                                         _local_today(), existing_tips=history)
            if prompt is None:
                return jsonify(tips=history)
        except Exception as exc:
            return jsonify(tips=[], error=str(exc)), 200

        timing = {
            "forced": force,
            "streamed": request.args.get("stream") == "1",
            "process_age_ms": int((request_started - _PROCESS_STARTED) * 1000),
            "prep_ms": int((_time.monotonic() - request_started) * 1000),
        }
        now_iso = datetime.utcnow().isoformat() + "Z"

        def _run(save_db=None):
            """Yield ("tip", tip) for each new tip, then ("done", payload). Without
            save_db it opens its own connection: the request's one is closed by the
            time a streamed response finishes."""
            new_tips, error = [], None
            try:
                for tip in _stream_garden_tips(prompt, timing):
                    tip = {**tip, "generated_at": now_iso}
                    new_tips.append(tip)
                    yield "tip", tip
            except Exception as exc:
                error = str(exc)
            done = {"tips": history}
            own_db = save_db is None
            try:
                sdb = _connect(app.config["DATABASE_URL"]) if own_db else save_db
            except Exception as exc:
                yield "done", {**done, "gen_error": error or str(exc)}
                return
            try:
                try:
                    if new_tips:
                        done["tips"] = _save_new_tips(sdb, user_id, history, new_tips, now_iso)
                except Exception as exc:
                    sdb.rollback()
                    error = error or str(exc)
                timing.update(tip_count=len(new_tips), error=error,
                              server_ms=int((_time.monotonic() - request_started) * 1000))
                done["timing_id"] = _record_tips_timing(sdb, user_id, timing)
                # A streamed response finishes after the request's after_request hooks.
                _flush_ai_usage(sdb)
            finally:
                if own_db:
                    sdb.close()
            if error:
                done["gen_error"] = error
            yield "done", done

        if not timing["streamed"]:
            result = {}
            for kind, payload in _run(db):
                if kind == "done":
                    result = payload
            return jsonify(**result)

        def _ndjson():
            for kind, payload in _run():
                line = {"type": "tip", "tip": payload} if kind == "tip" else {"type": "done", **payload}
                yield json.dumps(line) + "\n"

        return Response(
            stream_with_context(_ndjson()),
            mimetype="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.route("/api/garden-tips/timing", methods=["POST"])
    @login_required
    def garden_tips_timing():
        """The browser reports how long it waited for the first tip and the whole batch."""
        data = request.get_json(silent=True, force=True) or {}

        def _ms(v):
            try:
                v = int(v)
            except (TypeError, ValueError):
                return None
            return v if 0 <= v <= 600000 else None

        try:
            timing_id = int(data.get("id"))
        except (TypeError, ValueError):
            return jsonify(ok=False), 400
        db = get_db()
        db.execute(
            "UPDATE garden_tips_timing SET client_first_ms = ?, client_total_ms = ?"
            " WHERE id = ? AND user_id = ? AND client_total_ms IS NULL",
            (_ms(data.get("first_ms")), _ms(data.get("total_ms")), timing_id, g.user["id"]),
        )
        db.commit()
        return jsonify(ok=True)

    # ── Garden API (token-authenticated) ────────────────────────────────────

    def token_required(view):
        @wraps(view)
        def wrapped(**kwargs):
            db = get_db()
            auth = request.headers.get("Authorization", "").strip()
            token = auth[7:] if auth.startswith("Bearer ") else auth
            if not token:
                return jsonify({"error": "missing token"}), 401
            user = db.execute("SELECT * FROM users WHERE api_token = ?", (token,)).fetchone()
            if user is None:
                return jsonify({"error": "invalid token"}), 401
            g.user = user
            return view(**kwargs)
        return wrapped

    @app.route("/api/garden/entries", methods=["GET"])
    @token_required
    def api_garden_list():
        db = get_db()
        entries = db.execute(
            "SELECT * FROM garden_entries WHERE user_id = ? ORDER BY planted_date DESC NULLS LAST, created_at DESC",
            (g.user["id"],),
        ).fetchall()
        return jsonify({"entries": [dict(e) for e in entries]})

    @app.route("/api/garden/entries", methods=["POST"])
    @token_required
    def api_garden_create():
        db = get_db()
        data = request.get_json(force=True) or {}
        plant_name = (data.get("plant_name") or "").strip()
        if not plant_name:
            return jsonify({"error": "plant_name is required"}), 400
        now = datetime.utcnow().isoformat(timespec="seconds")
        entry_id = db.execute(
            """INSERT INTO garden_entries
               (user_id, plant_name, variety, location_type, location_name, planted_date, notes, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            (
                g.user["id"],
                plant_name,
                (data.get("variety") or "").strip() or None,
                (data.get("location_type") or "").strip() or None,
                (data.get("location_name") or "").strip() or None,
                (data.get("planted_date") or "").strip() or None,
                (data.get("notes") or "").strip() or None,
                now, now,
            ),
        ).fetchone()["id"]
        db.commit()
        entry = db.execute("SELECT * FROM garden_entries WHERE id = ?", (entry_id,)).fetchone()
        return jsonify({"entry": dict(entry)}), 201

    @app.route("/api/garden/entries/<int:entry_id>", methods=["PATCH"])
    @token_required
    def api_garden_update(entry_id):
        db = get_db()
        entry = db.execute(
            "SELECT * FROM garden_entries WHERE id = ? AND user_id = ?",
            (entry_id, g.user["id"]),
        ).fetchone()
        if entry is None:
            return jsonify({"error": "not found"}), 404
        data = request.get_json(force=True) or {}
        allowed = {"plant_name", "variety", "location_type", "location_name", "planted_date", "notes"}
        updates = {k: v for k, v in data.items() if k in allowed and v is not None}
        if not updates:
            return jsonify({"error": "no valid fields"}), 400
        updates["updated_at"] = datetime.utcnow().isoformat(timespec="seconds")
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        db.execute(f"UPDATE garden_entries SET {set_clause} WHERE id = ?", [*updates.values(), entry_id])
        db.commit()
        entry = db.execute("SELECT * FROM garden_entries WHERE id = ?", (entry_id,)).fetchone()
        return jsonify({"entry": dict(entry)})

    @app.route("/api/plant-search")
    @login_required
    def api_plant_search():
        q = request.args.get("q", "").strip()
        if len(q) < 2:
            return jsonify(results=[])

        # Library matching is done client-side (data already in page).
        # This endpoint only handles external API lookup.

        _PLANT_ICONIC_TAXA = {"Plantae", "Fungi", "Chromista"}
        _EXCLUDED_RANKS = {
            "stateofmatter", "kingdom", "phylum", "subphylum", "superclass",
            "class", "subclass", "infraclass", "superorder", "order",
            "suborder", "infraorder", "parvorder", "superfamily",
        }

        def _parse_inat(raw_taxa, matched_term_override=None):
            results = []
            for t in raw_taxa:
                if t.get("iconic_taxon_name") not in _PLANT_ICONIC_TAXA:
                    continue
                if (t.get("rank") or "species") in _EXCLUDED_RANKS:
                    continue
                photo = t.get("default_photo") or {}
                taxon_photos = []
                for tp in (t.get("taxon_photos") or [])[:6]:
                    p = (tp.get("photo") or {})
                    url = p.get("medium_url") or p.get("square_url") or ""
                    if url:
                        taxon_photos.append(url)
                if not taxon_photos:
                    default_url = photo.get("medium_url") or photo.get("square_url")
                    if default_url:
                        taxon_photos = [default_url]
                results.append({
                    "common_name": t.get("preferred_common_name") or t.get("name") or "",
                    "scientific_name": t.get("name") or "",
                    "matched_term": matched_term_override or t.get("matched_term") or "",
                    "photo_url": photo.get("medium_url") or photo.get("square_url"),
                    "taxon_photos": taxon_photos,
                    "taxon_id": t.get("id"),
                    "rank": t.get("rank") or "species",
                    "from_library": False,
                })
            return results

        def _fetch_perenual():
            key = os.environ.get("PERENUAL_API_KEY", "").strip()
            if not key:
                return None
            resp = requests.get(
                "https://perenual.com/api/species-list",
                params={"key": key, "q": q},
                timeout=5,
            )
            resp.raise_for_status()
            data = resp.json().get("data", [])
            results = []
            for plant in data[:12]:
                sci_list = plant.get("scientific_name") or []
                img = plant.get("default_image") or {}
                photo_url = (img.get("medium_url") or img.get("regular_url")
                             or img.get("original_url") or None)
                results.append({
                    "common_name": plant.get("common_name") or "",
                    "scientific_name": sci_list[0] if sci_list else "",
                    "rank": "species",
                    "from_library": False,
                    "photo_url": photo_url,
                })
            return results or None

        def _fetch_inat():
            resp = requests.get(
                "https://api.inaturalist.org/v1/taxa",
                params={"q": q, "is_active": "true", "iconic_taxa": "Plantae", "per_page": 12},
                timeout=5,
            )
            resp.raise_for_status()
            return _parse_inat(resp.json().get("results", []))

        # ── Run Perenual + iNaturalist in parallel ──
        api_key = os.environ.get("PERENUAL_API_KEY", "").strip()
        perenual_results = None
        inat_results = None
        try:
            if api_key:
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                    per_fut = ex.submit(_fetch_perenual)
                    inat_fut = ex.submit(_fetch_inat)
                    try:
                        perenual_results = per_fut.result(timeout=5)
                    except Exception:
                        pass
                    try:
                        inat_results = inat_fut.result(timeout=5)
                    except Exception:
                        pass
            else:
                inat_results = _fetch_inat()
        except Exception:
            pass

        if perenual_results:
            try:
                _db = get_db()
                _db.execute(
                    "INSERT INTO perenual_log (query, result_count, logged_at, user_id) VALUES (?, ?, ?, ?)",
                    (q, len(perenual_results), datetime.utcnow().isoformat(timespec="seconds"), g.user["id"] if g.get("user") else None),
                )
                _db.commit()
            except Exception:
                pass
            return jsonify(results=perenual_results)

        if inat_results:
            return jsonify(results=inat_results)

        # Nothing found — the query may be a regional/informal common name.
        # Ask Claude to resolve it to a scientific name and retry iNaturalist once.
        try:
            sci = resolve_scientific_name(q)
            if sci and sci.lower() != q.lower():
                resp2 = requests.get(
                    "https://api.inaturalist.org/v1/taxa",
                    params={"q": sci, "is_active": "true", "iconic_taxa": "Plantae", "per_page": 8},
                    timeout=8,
                )
                resp2.raise_for_status()
                results = _parse_inat(resp2.json().get("results", []), matched_term_override=q)
                return jsonify(results=results)
        except Exception:
            pass
        return jsonify(results=[])

    @app.route("/api/plant-photo")
    @login_required
    def api_plant_photo():
        q = request.args.get("q", "").strip()
        if not q:
            return jsonify(photo_url=None)
        return jsonify(photo_url=lookup_plant_image(q))

    @app.route("/api/plant-photos")
    @login_required
    def api_plant_photos():
        q = request.args.get("q", "").strip()
        count = min(int(request.args.get("count", "3")), 15)
        taxon_id_raw = request.args.get("taxon_id", "").strip()
        taxon_id = int(taxon_id_raw) if taxon_id_raw.isdigit() else None
        if not q and not taxon_id:
            return jsonify(photos=[])
        return jsonify(photos=lookup_plant_photos(q, count, taxon_id=taxon_id))

    @app.route("/api/plant-details")
    @login_required
    def api_plant_details():
        q = request.args.get("q", "").strip()
        if not q:
            return jsonify(error="No query provided"), 400
        result, error = lookup_plant_details(q, location=g.user.get("location") if g.user else None)
        if error:
            return jsonify(error=error), 200
        return jsonify(result)

    def _clean_chat_tip(raw):
        """A home-screen tip the person is asking about, as sent by the page, or None."""
        if not isinstance(raw, dict):
            return None
        title = str(raw.get("title") or "").strip()[:200]
        detail = str(raw.get("detail") or "").strip()[:1000]
        return {"title": title, "detail": detail} if title else None

    def _with_tip_context(message, tip):
        """The person's message, prefixed with the tip they're asking about."""
        if not tip:
            return message
        quoted = tip["title"] + (f" — {tip['detail']}" if tip["detail"] else "")
        return f"(I'm asking about this garden tip you gave me: \"{quoted}\")\n\n{message}"

    def _chat_history_with_tips(raw):
        """Earlier turns sent by the page, reduced to role and text, with any tip a
        question was about folded back into that question."""
        out = []
        for h in (raw if isinstance(raw, list) else [])[-14:]:
            if not isinstance(h, dict) or h.get("role") not in ("user", "assistant"):
                continue
            content = h.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            if h["role"] == "user":
                content = _with_tip_context(content, _clean_chat_tip(h.get("tip")))
            out.append({"role": h["role"], "content": content})
        return out

    @app.route("/api/home-chat", methods=["POST"])
    @login_required
    def home_chat():
        try:
            import anthropic as _anthropic
        except ImportError:
            return jsonify(error="Chat assistant not available."), 503
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            return jsonify(error="Chat assistant not configured."), 503

        data = request.get_json(silent=True) or {}
        message = (data.get("message") or "").strip()
        history = _chat_history_with_tips(data.get("history"))
        tip = _clean_chat_tip(data.get("tip"))
        if not message:
            return jsonify(error="Message is required."), 400

        db = get_db()
        user_id = g.user["id"]
        ids = _shared_user_ids(db, user_id)
        ph, id_args = _in_ids(ids)

        allowed, reason = _check_api_rate(db, user_id, "chat")
        if not allowed:
            return jsonify(error=reason), 429

        _log_activity(db, user_id, "home_chat", message[:200])
        if tip:
            _log_activity(db, user_id, "tip_question", tip["title"][:200])
        db.commit()

        today = _local_today()
        user_location = (g.user.get("location") or "").strip()

        # ── Edibles ───────────────────────────────────────────────────────────
        entries = db.execute(
            f"""SELECT ge.id, ge.plant_name, ge.variety, ge.location_type, ge.location_name, ge.bed_spot,
                       ge.planted_date, ge.notes, ge.user_id, ge.zone_id, yz.name AS zone_name,
                       ge.planting_method, ge.never_water, ge.never_fertilize,
                       ge.last_watered_date, ge.next_watering_date, ge.watering_frequency_days,
                       ge.last_fertilized_date, ge.last_fertilizer_type, ge.next_fertilization_date,
                       ge.done_for_season
                FROM garden_entries ge
                LEFT JOIN yard_zones yz ON yz.id = ge.zone_id
                WHERE ge.user_id IN {ph}
                ORDER BY CASE WHEN ge.planted_date IS NULL THEN 1 ELSE 0 END, ge.planted_date DESC""",
            id_args,
        ).fetchall()
        # This season in full; earlier seasons as a summary (look_up_past_season has the rest).
        entries, past_seasons = _split_by_season(db, entries, int(today[:4]))
        past_text = _past_seasons_text(db, past_seasons, user_id)
        growth_notes: dict = {}
        if entries:
            eids = [e["id"] for e in entries]
            eid_ph = "({})".format(",".join(["?"] * len(eids)))
            for row in db.execute(
                f"SELECT entry_id, photo_date, notes FROM garden_photos"
                f" WHERE entry_id IN {eid_ph} AND notes IS NOT NULL"
                f" ORDER BY photo_date ASC NULLS LAST, created_at ASC",
                eids,
            ).fetchall():
                growth_notes.setdefault(row["entry_id"], []).append((row["photo_date"], row["notes"]))

        if entries:
            edible_lines = []
            for e in entries:
                ln = f"  ID {e['id']}: {e['plant_name']}"
                if e["user_id"] != user_id: ln += " [partner's — read only]"
                if e["done_for_season"]: ln += " [done for the season]"
                if e["variety"]: ln += f"\n    Variety: {e['variety']}"
                if e["location_type"] or e["location_name"]:
                    loc = e["location_type"].replace("_", " ") if e["location_type"] else ""
                    if e["location_name"]:
                        loc = f"{loc} — {e['location_name']}" if loc else e["location_name"]
                    if e["bed_spot"]:
                        loc += f" (spot: {e['bed_spot']})"
                    ln += f"\n    Location: {loc}"
                if e["zone_name"]: ln += f"\n    Zone: {e['zone_name']}"
                if e["planted_date"]: ln += f"\n    Planted: {e['planted_date']}"
                if e.get("planting_method"):
                    _pm_labels = {"direct_sow": "Direct sow", "seed_transplant": "Seed transplant", "young_plant": "Young plant / starts"}
                    ln += f"\n    Started from: {_pm_labels.get(e['planting_method'], e['planting_method'])}"
                if e["never_water"]:
                    ln += "\n    [watering tracking: off]"
                else:
                    if e["last_watered_date"]: ln += f"\n    Last watered: {e['last_watered_date']}"
                    if e["next_watering_date"]: ln += f"\n    Next watering: {e['next_watering_date']}"
                if e["never_fertilize"]:
                    ln += "\n    [fertilization tracking: off]"
                else:
                    if e["last_fertilized_date"]:
                        ln += f"\n    Last fertilized: {e['last_fertilized_date']}"
                        if e["last_fertilizer_type"]: ln += f" ({e['last_fertilizer_type']})"
                    if e["next_fertilization_date"]: ln += f"\n    Next fertilization: {e['next_fertilization_date']}"
                if e["notes"]: ln += f"\n    Notes: {e['notes']}"
                for nd, nt in growth_notes.get(e["id"], []):
                    ln += f"\n    Log{' (' + nd + ')' if nd else ''}: {nt}"
                edible_lines.append(ln)
            edibles_text = "\n".join(edible_lines)
        else:
            edibles_text = "  (nothing this season yet)" if past_text else "  (none yet)"

        # ── Zones ─────────────────────────────────────────────────────────────
        zones = db.execute(
            f"SELECT id, name FROM yard_zones WHERE user_id IN {ph} ORDER BY name ASC",
            id_args,
        ).fetchall()
        zones_text = "\n".join(f"  - {z['name']} (ID {z['id']})" for z in zones) or "  (none yet)"

        # ── Ornamentals (library + zone placements + notes) ───────────────────
        orn_plants = db.execute(
            f"SELECT * FROM plants WHERE user_id IN {ph} ORDER BY name ASC",
            id_args,
        ).fetchall()
        yard_placements = db.execute(
            f"""SELECT yp.id, yp.plant_name, z.name AS zone_name
                FROM yard_plants yp JOIN yard_zones z ON z.id = yp.zone_id
                WHERE yp.user_id IN {ph} ORDER BY yp.plant_name ASC""",
            id_args,
        ).fetchall()
        yp_notes: dict = {}
        if yard_placements:
            yp_ids = [r["id"] for r in yard_placements]
            yp_ph = "({})".format(",".join(["?"] * len(yp_ids)))
            for row in db.execute(
                f"SELECT yard_plant_id, note_date, notes FROM yard_plant_notes"
                f" WHERE yard_plant_id IN {yp_ph} ORDER BY note_date ASC NULLS LAST, created_at ASC",
                yp_ids,
            ).fetchall():
                yp_notes.setdefault(row["yard_plant_id"], []).append((row["note_date"], row["notes"]))

        placements_by_name: dict = {}
        for r in yard_placements:
            placements_by_name.setdefault(r["plant_name"].lower(), []).append(r)

        # Build tags map for ornamentals
        orn_tags_map: dict = {}
        if orn_plants:
            orn_ids = [p["id"] for p in orn_plants]
            orn_ph = "({})".format(",".join(["?"] * len(orn_ids)))
            for row in db.execute(
                f"SELECT pt.plant_id, t.name FROM plant_tags pt JOIN tags t ON t.id = pt.tag_id WHERE pt.plant_id IN {orn_ph} ORDER BY t.name ASC",
                orn_ids,
            ).fetchall():
                orn_tags_map.setdefault(row["plant_id"], []).append(row["name"])

        orn_lines = []
        for p in orn_plants:
            added = (p["created_at"] or "")[:10]
            ln = f"  plant_id={p['id']}: {p['name']}"
            if added: ln += f" [added {added}]"
            if p["scientific_name"]: ln += f" ({p['scientific_name']})"
            if p["lifecycle"]: ln += f" [{p['lifecycle']}]"
            if p["sun_exposure"]: ln += f" [sun: {p['sun_exposure']}]"
            if p["never_fertilize"]:
                ln += " [fertilization tracking: off]"
            else:
                if p["last_fertilized_date"]:
                    ln += f"\n    Last fertilized: {p['last_fertilized_date']}"
                    if p["last_fertilizer_type"]: ln += f" ({p['last_fertilizer_type']})"
                if p["next_fertilization_date"]: ln += f"\n    Next fertilization: {p['next_fertilization_date']}"
            if p["never_water"]:
                ln += " [watering tracking: off]"
            else:
                if p["last_watered_date"]: ln += f"\n    Last watered: {p['last_watered_date']}"
                if p["next_watering_date"]: ln += f"\n    Next watering: {p['next_watering_date']}"
            if p["source_type"] == "chat": ln += " [added via assistant — deletable]"
            ptags = orn_tags_map.get(p["id"])
            if ptags: ln += f" [tags: {', '.join(ptags)}]"
            pls = placements_by_name.get(p["name"].lower(), [])
            if pls:
                for pl in pls:
                    ln += f"\n    Zone: {pl['zone_name']} (yard_plant_id={pl['id']})"
                    for nd, nt in yp_notes.get(pl["id"], []):
                        ln += f"\n      Note{' (' + nd + ')' if nd else ''}: {nt}"
            else:
                ln += " [library only — not planted in any zone]"
            orn_lines.append(ln)
        ornamentals_text = "\n".join(orn_lines) if orn_lines else "  (none yet)"

        suggestion = session.get("plant_suggestion") or {}
        suggestion_text = ""
        if suggestion.get("name"):
            suggestion_text = (
                f"\n=== SUGGESTED PLANT (shown to user this session) ===\n"
                f"  {suggestion['name']}"
                + (f" ({suggestion['scientific_name']})" if suggestion.get("scientific_name") else "")
                + (f": {suggestion['description']}" if suggestion.get("description") else "")
                + (f" Suggested because: {suggestion['why']}" if suggestion.get("why") else "")
                + "\n"
            )

        beds_text = _beds_context_text(db, ids)
        system = (
            f"You are a comprehensive garden assistant for GardenPal. Today is {today}.\n"
            + (f"The user's location: {user_location}\n" if user_location else "")
            + f"\n=== EDIBLES THIS SEASON (tracked plants) ===\n{edibles_text}\n"
            + (f"\n=== EDIBLES IN EARLIER SEASONS (summary only; call look_up_past_season for full notes and logs) ===\n{past_text}\n" if past_text else "")
            + f"\n=== YARD ZONES ===\n{zones_text}\n"
            + (f"\n=== BEDS & CONTAINERS (an edible is in a bed when its Location matches the bed in the same zone) ===\n{beds_text}\n" if beds_text else "")
            + f"\n=== ORNAMENTALS (library + yard placements) ===\n{ornamentals_text}\n"
            + suggestion_text + "\n"
            "You can answer questions about any plant across both edibles and ornamentals. "
            "Earlier seasons' edibles are only summarised: when the user asks about a past year, call look_up_past_season first. "
            "When the user names an edible without a year, they mean this season's unless they say otherwise. "
            "You can also act: add notes, update edible entries, change zones, mark edibles done for the season, save ornamental notes, add new plants to the ornamentals library, and update watering and fertilization dates. "
            "Use set_done_for_season when the user says edibles are finished for the year (harvested out, pulled, died back); pass every matching entry in one call. "
            "You can edit beds and containers: use update_beds to set type, size, sun exposure or soil/amendments "
            "(pass every matching bed in one call; for soil, append to what's there unless the user asks to replace it), "
            "and add_bed_note for dated events like adding compost. If a bed has no type set, judge from its name and the "
            "location type of the plants in it, and ask if unsure. "
            "To add a new ornamental: call search_ornamental first to get iNaturalist candidates (taxon_id, scientific name, observation counts), then pick the best match using the user's location, conversation context, and observation counts — only ask the user if genuinely ambiguous. Then call add_ornamental. "
            "IMPORTANT: if search_ornamental fails or returns an error (network issue, no results, etc.), DO NOT give up — call add_ornamental immediately with just the name. add_ornamental works without a taxon_id and will still fetch full plant details. Never tell the user the search failed and stop there; always fall through to add_ornamental. "
            "You can also delete ornamentals you added via this assistant (those show source_type=chat in the context) using delete_ornamental — always confirm with the user before deleting. You cannot delete plants the user added manually. "
            "To tag an ornamental: first call get_user_tags to see existing tags, then call set_ornamental_tags — reuse existing tag names exactly (preserves colors and avoids duplicates). Only create a new tag name if none of the existing ones fit. Tags are shown in [tags: ...] in the ornamentals list. "
            "Entries marked [partner's — read only] are read-only. "
            "IMPORTANT: If the user refers to a plant by name but there are multiple entries with that name "
            "(e.g. two spinach entries in different zones), always list the options and ask which one they mean "
            "BEFORE taking any action. Never guess — ambiguity must be resolved first. "
            "For bulk watering/fertilization changes across multiple edible entries, use the _bulk tools (pass all IDs in one call). "
            "Ornamentals also support fertilization tracking via set_ornamental_fertilization_tracking(_bulk) using plant_id. "
            "For other bulk changes, call the relevant tool once per item. "
            "If a tool returns an error, skip and continue — only mention if everything failed. "
            "Keep replies short. Don't mention internal IDs to the user. "
            "Always format dates as 'Month Day' (e.g. 'May 17'). "
            "Never use markdown bold (**text**) or other markdown in your replies."
        )

        tools = [
            {
                "name": "add_garden_entry",
                "description": "Add a new plant to the user's edible garden.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "plant_name": {"type": "string"},
                        "variety": {"type": "string"},
                        "location_type": {"type": "string", "enum": ["raised_bed", "in_ground", "container", "greenhouse", "grow_bag", "other"]},
                        "location_name": {"type": "string"},
                        "planted_date": {"type": "string", "description": "YYYY-MM-DD"},
                        "planting_method": {"type": "string", "enum": ["direct_sow", "seed_transplant", "young_plant"], "description": "How the plant was started: direct sow, seed transplant, or young plant/starts"},
                        "notes": {"type": "string"},
                        "zone_name": {"type": "string", "description": "Name of an existing yard zone"},
                    },
                    "required": ["plant_name"],
                },
            },
            {
                "name": "add_garden_note",
                "description": "Add a text note or observation to an existing edible garden entry.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_id": {"type": "integer"},
                        "note": {"type": "string"},
                        "note_date": {"type": "string", "description": "YYYY-MM-DD, defaults to today"},
                    },
                    "required": ["entry_id", "note"],
                },
            },
            {
                "name": "update_garden_entry",
                "description": "Update fields of an existing edible garden entry.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_id": {"type": "integer"},
                        "plant_name": {"type": "string"},
                        "variety": {"type": "string"},
                        "location_type": {"type": "string", "enum": ["raised_bed", "in_ground", "container", "greenhouse", "grow_bag", "other"]},
                        "location_name": {"type": "string"},
                        "bed_spot": {"type": "string", "description": "Where in its bed the plant sits, e.g. 'north end'. Empty string clears it."},
                        "planted_date": {"type": "string", "description": "YYYY-MM-DD"},
                        "planting_method": {"type": "string", "enum": ["direct_sow", "seed_transplant", "young_plant"]},
                        "notes": {"type": "string"},
                    },
                    "required": ["entry_id"],
                },
            },
            {
                "name": "set_entry_zone",
                "description": "Assign or change the yard zone for an edible garden entry.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_id": {"type": "integer"},
                        "zone_name": {"type": "string", "description": "Zone name, or omit to clear."},
                    },
                    "required": ["entry_id"],
                },
            },
            {
                "name": "set_fertilization_tracking",
                "description": "Turn fertilization tracking on or off for a single edible garden entry.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_id": {"type": "integer"},
                        "track_fertilization": {"type": "boolean", "description": "true = track fertilization, false = don't track"},
                    },
                    "required": ["entry_id", "track_fertilization"],
                },
            },
            {
                "name": "set_fertilization_tracking_bulk",
                "description": "Turn fertilization tracking on or off for multiple edible garden entries at once. Use this whenever changing tracking for more than one entry.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_ids": {"type": "array", "items": {"type": "integer"}, "description": "List of entry IDs to update"},
                        "track_fertilization": {"type": "boolean", "description": "true = track fertilization, false = don't track"},
                    },
                    "required": ["entry_ids", "track_fertilization"],
                },
            },
            {
                "name": "set_watering_tracking",
                "description": "Turn watering tracking on or off for a single edible garden entry.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_id": {"type": "integer"},
                        "track_watering": {"type": "boolean", "description": "true = track watering, false = don't track"},
                    },
                    "required": ["entry_id", "track_watering"],
                },
            },
            {
                "name": "set_watering_tracking_bulk",
                "description": "Turn watering tracking on or off for multiple edible garden entries at once. Use this whenever changing tracking for more than one entry.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_ids": {"type": "array", "items": {"type": "integer"}, "description": "List of entry IDs to update"},
                        "track_watering": {"type": "boolean", "description": "true = track watering, false = don't track"},
                    },
                    "required": ["entry_ids", "track_watering"],
                },
            },
            {
                "name": "save_ornamental_note",
                "description": "Save an observation or care note about an ornamental plant in a yard zone. Use yard_plant_id from the plant's zone placement.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "yard_plant_id": {"type": "integer", "description": "The yard_plant_id from the ornamental's zone placement"},
                        "note_text": {"type": "string"},
                        "note_date": {"type": "string", "description": "YYYY-MM-DD, defaults to today"},
                    },
                    "required": ["yard_plant_id", "note_text"],
                },
            },
            {
                "name": "set_ornamental_fertilization_tracking",
                "description": "Turn fertilization tracking on or off for a single ornamental plant. Use plant_id from the ornamentals list.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "plant_id": {"type": "integer", "description": "The plant_id from the ornamentals list"},
                        "track_fertilization": {"type": "boolean", "description": "true = track fertilization, false = don't track"},
                    },
                    "required": ["plant_id", "track_fertilization"],
                },
            },
            {
                "name": "set_ornamental_fertilization_tracking_bulk",
                "description": "Turn fertilization tracking on or off for multiple ornamental plants at once. Use this whenever changing tracking for more than one ornamental.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "plant_ids": {"type": "array", "items": {"type": "integer"}, "description": "List of plant_ids from the ornamentals list"},
                        "track_fertilization": {"type": "boolean", "description": "true = track fertilization, false = don't track"},
                    },
                    "required": ["plant_ids", "track_fertilization"],
                },
            },
            {
                "name": "search_ornamental",
                "description": "Search iNaturalist for ornamental plant candidates by name. Returns up to 5 matches with taxon_id, common name, scientific name, and observation count. Use this BEFORE add_ornamental to find the best match — use the user's location, conversation context, and observation counts to pick intelligently, or ask the user if genuinely ambiguous.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Plant name (common or scientific) to search for"},
                    },
                    "required": ["name"],
                },
            },
            {
                "name": "delete_ornamental",
                "description": "Delete a plant from the ornamentals library. Only works on plants added via this assistant (source_type=chat) — never on plants the user added manually. Use plant_id from the ornamentals list. Confirm with the user before deleting.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "plant_id": {"type": "integer", "description": "plant_id of the ornamental to delete"},
                    },
                    "required": ["plant_id"],
                },
            },
            {
                "name": "add_ornamental",
                "description": "Add a plant to the user's ornamentals library with full details (description, care info, photo). Provide taxon_id and scientific_name from search_ornamental for best results. If the plant already exists, returns the existing record.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Plant common name"},
                        "scientific_name": {"type": "string", "description": "Scientific name (from search_ornamental)"},
                        "taxon_id": {"type": "integer", "description": "iNaturalist taxon ID (from search_ornamental)"},
                    },
                    "required": ["name"],
                },
            },
            {
                "name": "get_user_tags",
                "description": "Return all tag names the user has created across their ornamentals library. Call this before set_ornamental_tags to check for existing tags and reuse them rather than creating duplicates.",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            },
            {
                "name": "set_ornamental_tags",
                "description": "Assign tags to an ornamental plant. Reuses existing tags by name (case-insensitive). Creates new tags only when none with that name exist. Use plant_id from the ornamentals list.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "plant_id": {"type": "integer", "description": "plant_id from the ornamentals list"},
                        "add_tags": {"type": "array", "items": {"type": "string"}, "description": "Tag names to add to this plant"},
                        "remove_tags": {"type": "array", "items": {"type": "string"}, "description": "Tag names to remove from this plant"},
                    },
                    "required": ["plant_id"],
                },
            },
            {
                "name": "set_edible_watering_dates",
                "description": "Update last watered date and/or next watering date for an edible garden entry. If last_watered_date is set without next_watering_date, the next date is computed from the plant's watering frequency.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_id": {"type": "integer"},
                        "last_watered_date": {"type": "string", "description": "YYYY-MM-DD date the plant was last watered"},
                        "next_watering_date": {"type": "string", "description": "YYYY-MM-DD planned next watering date (optional — computed from frequency if omitted)"},
                    },
                    "required": ["entry_id"],
                },
            },
            {
                "name": "set_edible_fertilization_dates",
                "description": "Update last fertilized date and/or next fertilization date for an edible garden entry. Setting last_fertilized_date also creates a growth log entry. Provide next_fertilization_date if you know it; otherwise the system will recalculate it.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "entry_id": {"type": "integer"},
                        "last_fertilized_date": {"type": "string", "description": "YYYY-MM-DD date the plant was last fertilized"},
                        "fertilizer_type": {"type": "string", "description": "What fertilizer was used (e.g. 'Worm castings', 'Fish emulsion')"},
                        "next_fertilization_date": {"type": "string", "description": "YYYY-MM-DD planned next fertilization date (optional)"},
                    },
                    "required": ["entry_id"],
                },
            },
            {
                "name": "set_ornamental_watering_dates",
                "description": "Update last watered date and/or next watering date for an ornamental plant. Use plant_id from the ornamentals list.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "plant_id": {"type": "integer"},
                        "last_watered_date": {"type": "string", "description": "YYYY-MM-DD date the plant was last watered"},
                        "next_watering_date": {"type": "string", "description": "YYYY-MM-DD planned next watering date (optional)"},
                    },
                    "required": ["plant_id"],
                },
            },
            {
                "name": "set_ornamental_fertilization_dates",
                "description": "Update last fertilized date and/or next fertilization date for an ornamental plant. Use plant_id from the ornamentals list. Provide next_fertilization_date if you know it; otherwise the system will recalculate it.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "plant_id": {"type": "integer"},
                        "last_fertilized_date": {"type": "string", "description": "YYYY-MM-DD date the plant was last fertilized"},
                        "fertilizer_type": {"type": "string", "description": "What fertilizer was used"},
                        "next_fertilization_date": {"type": "string", "description": "YYYY-MM-DD planned next fertilization date (optional)"},
                    },
                    "required": ["plant_id"],
                },
            },
            _DONE_FOR_SEASON_TOOL,
            *_BED_TOOLS,
            PAST_SEASON_TOOL,
        ]

        messages = list(history) + [{"role": "user", "content": _with_tip_context(message, tip)}]
        changed = False
        client = _metered_client(api_key=api_key)

        try:
            for _ in range(10):
                response = client.messages.create(
                    model="claude-sonnet-5-5",
                    max_tokens=4096,
                    system=system,
                    tools=tools,
                    messages=messages,
                )
                messages.append({"role": "assistant", "content": response.content})

                if response.stop_reason != "tool_use":
                    text = next((b.text for b in response.content if hasattr(b, "text")), "Done.")
                    _log_ai_chat(db, user_id, g.user["username"], "home", message)
                    return jsonify(reply=text, changed=changed)

                tool_results = []
                for block in response.content:
                    if not hasattr(block, "type") or block.type != "tool_use":
                        continue
                    inp = block.input
                    result = {}
                    try:
                        if block.name == "add_garden_entry":
                            pname = (inp.get("plant_name") or "").strip()
                            if not pname:
                                result = {"error": "plant_name is required"}
                            else:
                                zone_id_val = None
                                zname = (inp.get("zone_name") or "").strip()
                                if zname:
                                    zrow = db.execute(
                                        f"SELECT id FROM yard_zones WHERE user_id IN {ph} AND lower(name) = lower(?)",
                                        (*id_args, zname),
                                    ).fetchone()
                                    if zrow:
                                        zone_id_val = zrow["id"]
                                now = datetime.utcnow().isoformat(timespec="seconds")
                                row = db.execute(
                                    "INSERT INTO garden_entries (user_id, plant_name, variety, location_type, location_name, planted_date, planting_method, notes, zone_id, created_at, updated_at)"
                                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                                    (
                                        user_id, pname,
                                        (inp.get("variety") or "").strip() or None,
                                        (inp.get("location_type") or "").strip() or None,
                                        (inp.get("location_name") or "").strip() or None,
                                        _parse_date_to_iso((inp.get("planted_date") or "").strip(), today),
                                        (inp.get("planting_method") or "").strip() or None,
                                        (inp.get("notes") or "").strip() or None,
                                        zone_id_val, now, now,
                                    ),
                                ).fetchone()
                                _log_activity(db, user_id, "garden_entry_added", pname)
                                db.commit()
                                changed = True
                                result = {"ok": True, "entry_id": row["id"]}

                        elif block.name == "add_garden_note":
                            eid = inp.get("entry_id")
                            note = (inp.get("note") or "").strip()
                            if not eid or not note:
                                result = {"error": "entry_id and note are required"}
                            else:
                                entry = db.execute(
                                    "SELECT id, user_id, planted_date FROM garden_entries WHERE id = ?", (eid,)
                                ).fetchone()
                                if not entry:
                                    result = {"error": f"Entry {eid} not found"}
                                elif entry["user_id"] != user_id:
                                    result = {"error": f"Entry {eid} is read-only (partner's)"}
                                else:
                                    note_date = _parse_date_to_iso(inp.get("note_date") or today, today)
                                    planted_date = entry["planted_date"]
                                    is_fert, fert_type, fert_date = _detect_fertilization(note)
                                    if is_fert and _has_date_hint(note):
                                        fert_date = _extract_fertilization_date(note, note_date, planted_date)
                                    elif not is_fert:
                                        is_fert, fert_type, fert_date = _ai_detect_fertilization(note, note_date, planted_date)
                                    db.execute(
                                        "INSERT INTO garden_photos (entry_id, user_id, photo_date, notes, created_at) VALUES (?, ?, ?, ?, ?)",
                                        (eid, user_id, note_date, note, datetime.utcnow().isoformat(timespec="seconds")),
                                    )
                                    if is_fert and fert_date:
                                        db.execute(
                                            "UPDATE garden_entries SET last_fertilized_date = ?, last_fertilizer_type = COALESCE(?, last_fertilizer_type),"
                                            " next_fertilization_date = NULL, next_fertilization_note = NULL,"
                                            " next_fertilization_generated_at = NULL, planned_fertilization_date = NULL"
                                            " WHERE id = ? AND (last_fertilized_date IS NULL OR last_fertilized_date <= ?)",
                                            (fert_date, fert_type or None, eid, fert_date),
                                        )
                                    db.commit()
                                    changed = True
                                    result = {"ok": True}

                        elif block.name == "update_garden_entry":
                            eid = inp.get("entry_id")
                            if not eid:
                                result = {"error": "entry_id is required"}
                            else:
                                entry = db.execute(
                                    "SELECT id, user_id FROM garden_entries WHERE id = ?", (eid,)
                                ).fetchone()
                                if not entry:
                                    result = {"error": f"Entry {eid} not found"}
                                elif entry["user_id"] != user_id:
                                    result = {"error": f"Entry {eid} is read-only (partner's)"}
                                else:
                                    fields, vals = [], []
                                    for col in ("plant_name", "variety", "location_type", "location_name", "bed_spot", "planting_method", "notes"):
                                        if col in inp and inp[col] is not None:
                                            fields.append(f"{col} = ?")
                                            vals.append((inp[col] or "").strip() or None)
                                    if "planted_date" in inp:
                                        fields.append("planted_date = ?")
                                        vals.append(_parse_date_to_iso((inp["planted_date"] or "").strip(), today))
                                    if fields:
                                        now = datetime.utcnow().isoformat(timespec="seconds")
                                        fields.append("updated_at = ?")
                                        vals.append(now)
                                        db.execute(f"UPDATE garden_entries SET {', '.join(fields)} WHERE id = ?", (*vals, eid))
                                        db.commit()
                                        changed = True
                                    result = {"ok": True}

                        elif block.name == "set_entry_zone":
                            eid = inp.get("entry_id")
                            if not eid:
                                result = {"error": "entry_id is required"}
                            else:
                                entry = db.execute(
                                    "SELECT id, user_id FROM garden_entries WHERE id = ?", (eid,)
                                ).fetchone()
                                if not entry:
                                    result = {"error": f"Entry {eid} not found"}
                                elif entry["user_id"] != user_id:
                                    result = {"error": f"Entry {eid} is read-only (partner's)"}
                                else:
                                    zname = (inp.get("zone_name") or "").strip()
                                    zone_id_val = None
                                    if zname:
                                        zrow = db.execute(
                                            f"SELECT id FROM yard_zones WHERE user_id IN {ph} AND lower(name) = lower(?)",
                                            (*id_args, zname),
                                        ).fetchone()
                                        if zrow:
                                            zone_id_val = zrow["id"]
                                        else:
                                            result = {"error": f"Zone '{zname}' not found"}
                                    if "error" not in result:
                                        db.execute("UPDATE garden_entries SET zone_id = ? WHERE id = ?", (zone_id_val, eid))
                                        db.commit()
                                        changed = True
                                        result = {"ok": True}

                        elif block.name == "save_ornamental_note":
                            yp_id = inp.get("yard_plant_id")
                            note_text = (inp.get("note_text") or "").strip()
                            if not yp_id or not note_text:
                                result = {"error": "yard_plant_id and note_text are required"}
                            else:
                                yp_row = db.execute(
                                    f"SELECT id FROM yard_plants WHERE id = ? AND user_id IN {ph}",
                                    (yp_id, *id_args),
                                ).fetchone()
                                if not yp_row:
                                    result = {"error": f"yard_plant_id {yp_id} not found"}
                                else:
                                    raw_date = (inp.get("note_date") or today).strip()
                                    note_date = raw_date if _ISO_DATE_RE.match(raw_date) else today
                                    db.execute(
                                        "INSERT INTO yard_plant_notes (yard_plant_id, user_id, note_date, notes, created_at) VALUES (?, ?, ?, ?, ?)",
                                        (yp_id, user_id, note_date, note_text, datetime.utcnow().isoformat(timespec="seconds")),
                                    )
                                    db.commit()
                                    changed = True
                                    result = {"ok": True}

                        elif block.name == "set_fertilization_tracking":
                            eid = inp.get("entry_id")
                            track = inp.get("track_fertilization")
                            if eid is None or track is None:
                                result = {"error": "entry_id and track_fertilization are required"}
                            else:
                                entry = db.execute(
                                    "SELECT id, user_id FROM garden_entries WHERE id = ?", (eid,)
                                ).fetchone()
                                if not entry:
                                    result = {"error": f"Entry {eid} not found"}
                                elif entry["user_id"] != user_id:
                                    result = {"error": f"Entry {eid} is read-only (partner's)"}
                                else:
                                    if track:
                                        db.execute("UPDATE garden_entries SET never_fertilize = 0 WHERE id = ?", (eid,))
                                    else:
                                        db.execute(
                                            "UPDATE garden_entries SET never_fertilize = 1, next_fertilization_date = NULL, next_fertilization_generated_at = NULL WHERE id = ?",
                                            (eid,),
                                        )
                                    db.commit()
                                    changed = True
                                    result = {"ok": True}

                        elif block.name == "set_watering_tracking":
                            eid = inp.get("entry_id")
                            track = inp.get("track_watering")
                            if eid is None or track is None:
                                result = {"error": "entry_id and track_watering are required"}
                            else:
                                entry = db.execute(
                                    "SELECT id, user_id FROM garden_entries WHERE id = ?", (eid,)
                                ).fetchone()
                                if not entry:
                                    result = {"error": f"Entry {eid} not found"}
                                elif entry["user_id"] != user_id:
                                    result = {"error": f"Entry {eid} is read-only (partner's)"}
                                else:
                                    if track:
                                        db.execute(
                                            "UPDATE garden_entries SET never_water = 0 WHERE id = ?", (eid,)
                                        )
                                    else:
                                        db.execute(
                                            "UPDATE garden_entries SET never_water = 1, next_watering_date = NULL, watering_generated_at = NULL WHERE id = ?",
                                            (eid,),
                                        )
                                    db.commit()
                                    changed = True
                                    result = {"ok": True}

                        elif block.name == "set_watering_tracking_bulk":
                            eids = inp.get("entry_ids") or []
                            track = inp.get("track_watering")
                            if not eids or track is None:
                                result = {"error": "entry_ids and track_watering are required"}
                            else:
                                safe_ids = [e for e in eids if isinstance(e, int)]
                                if safe_ids:
                                    id_ph2 = "({})".format(",".join(["?"] * len(safe_ids)))
                                    if track:
                                        db.execute(
                                            f"UPDATE garden_entries SET never_water = 0 WHERE id IN {id_ph2} AND user_id = ?",
                                            (*safe_ids, user_id),
                                        )
                                    else:
                                        db.execute(
                                            f"UPDATE garden_entries SET never_water = 1, next_watering_date = NULL, watering_generated_at = NULL WHERE id IN {id_ph2} AND user_id = ?",
                                            (*safe_ids, user_id),
                                        )
                                    db.commit()
                                    changed = True
                                result = {"ok": True, "updated": len(safe_ids)}

                        elif block.name == "set_fertilization_tracking_bulk":
                            eids = inp.get("entry_ids") or []
                            track = inp.get("track_fertilization")
                            if not eids or track is None:
                                result = {"error": "entry_ids and track_fertilization are required"}
                            else:
                                safe_ids = [e for e in eids if isinstance(e, int)]
                                if safe_ids:
                                    id_ph2 = "({})".format(",".join(["?"] * len(safe_ids)))
                                    if track:
                                        db.execute(
                                            f"UPDATE garden_entries SET never_fertilize = 0 WHERE id IN {id_ph2} AND user_id = ?",
                                            (*safe_ids, user_id),
                                        )
                                    else:
                                        db.execute(
                                            f"UPDATE garden_entries SET never_fertilize = 1, next_fertilization_date = NULL, next_fertilization_generated_at = NULL WHERE id IN {id_ph2} AND user_id = ?",
                                            (*safe_ids, user_id),
                                        )
                                    db.commit()
                                    changed = True
                                result = {"ok": True, "updated": len(safe_ids)}

                        elif block.name == "set_ornamental_fertilization_tracking":
                            pid = inp.get("plant_id")
                            track = inp.get("track_fertilization")
                            if pid is None or track is None:
                                result = {"error": "plant_id and track_fertilization are required"}
                            else:
                                plant = db.execute(
                                    f"SELECT id, user_id FROM plants WHERE id = ? AND user_id IN {ph}",
                                    (pid, *id_args),
                                ).fetchone()
                                if not plant:
                                    result = {"error": f"Plant {pid} not found"}
                                elif plant["user_id"] != user_id:
                                    result = {"error": f"Plant {pid} is read-only (partner's)"}
                                else:
                                    if track:
                                        db.execute("UPDATE plants SET never_fertilize = 0 WHERE id = ?", (pid,))
                                    else:
                                        db.execute(
                                            "UPDATE plants SET never_fertilize = 1, planned_fertilization_date = NULL,"
                                            " next_fertilization_date = NULL, next_fertilization_generated_at = NULL WHERE id = ?",
                                            (pid,),
                                        )
                                    db.commit()
                                    changed = True
                                    result = {"ok": True}

                        elif block.name == "set_ornamental_fertilization_tracking_bulk":
                            pids = inp.get("plant_ids") or []
                            track = inp.get("track_fertilization")
                            if not pids or track is None:
                                result = {"error": "plant_ids and track_fertilization are required"}
                            else:
                                safe_ids = [p for p in pids if isinstance(p, int)]
                                if safe_ids:
                                    id_ph2 = "({})".format(",".join(["?"] * len(safe_ids)))
                                    if track:
                                        db.execute(
                                            f"UPDATE plants SET never_fertilize = 0 WHERE id IN {id_ph2} AND user_id = ?",
                                            (*safe_ids, user_id),
                                        )
                                    else:
                                        db.execute(
                                            f"UPDATE plants SET never_fertilize = 1, planned_fertilization_date = NULL,"
                                            f" next_fertilization_date = NULL, next_fertilization_generated_at = NULL"
                                            f" WHERE id IN {id_ph2} AND user_id = ?",
                                            (*safe_ids, user_id),
                                        )
                                    db.commit()
                                    changed = True
                                result = {"ok": True, "updated": len(safe_ids)}

                        elif block.name == "search_ornamental":
                            name_query = (inp.get("name") or "").strip()
                            if not name_query:
                                result = {"error": "name is required"}
                            else:
                                _PLANT_ICONIC_TAXA_S = {"Plantae", "Fungi", "Chromista"}
                                _EXCLUDED_RANKS_S = {"stateofmatter","kingdom","phylum","subphylum","superclass","class","subclass","infraclass","superorder","order","suborder","infraorder","parvorder","superfamily"}
                                try:
                                    inat_resp = requests.get(
                                        "https://api.inaturalist.org/v1/taxa",
                                        params={"q": name_query, "is_active": "true", "iconic_taxa": "Plantae", "per_page": 10},
                                        timeout=6,
                                    )
                                    inat_resp.raise_for_status()
                                    candidates = []
                                    for t in inat_resp.json().get("results", []):
                                        if t.get("iconic_taxon_name") not in _PLANT_ICONIC_TAXA_S:
                                            continue
                                        if (t.get("rank") or "species") in _EXCLUDED_RANKS_S:
                                            continue
                                        candidates.append({
                                            "taxon_id": t.get("id"),
                                            "common_name": t.get("preferred_common_name") or t.get("name") or "",
                                            "scientific_name": t.get("name") or "",
                                            "rank": t.get("rank") or "species",
                                            "observations_count": t.get("observations_count", 0),
                                        })
                                        if len(candidates) >= 5:
                                            break
                                    result = {"candidates": candidates}
                                except Exception as e:
                                    result = {"error": str(e)[:200], "fallback": "Search unavailable — call add_ornamental with just the name to proceed"}

                        elif block.name == "delete_ornamental":
                            pid = inp.get("plant_id")
                            if not pid:
                                result = {"error": "plant_id is required"}
                            else:
                                plant = db.execute(
                                    "SELECT id, name, source_type, user_id FROM plants WHERE id = ? AND user_id = ?",
                                    (pid, user_id),
                                ).fetchone()
                                if not plant:
                                    result = {"error": f"Plant {pid} not found"}
                                elif plant["source_type"] != "chat":
                                    result = {"error": f"Cannot delete '{plant['name']}' — only plants added via this assistant can be deleted here"}
                                else:
                                    db.execute("DELETE FROM plants WHERE id = ?", (pid,))
                                    db.commit()
                                    changed = True
                                    result = {"ok": True, "deleted": plant["name"]}

                        elif block.name == "add_ornamental":
                            name_query = (inp.get("name") or "").strip()
                            sci_input = (inp.get("scientific_name") or "").strip()
                            taxon_id = inp.get("taxon_id")
                            if not name_query:
                                result = {"error": "name is required"}
                            else:
                                existing = db.execute(
                                    "SELECT id, name FROM plants WHERE user_id = ? AND (LOWER(name) = LOWER(?) OR (scientific_name IS NOT NULL AND LOWER(scientific_name) = LOWER(?)))",
                                    (user_id, name_query, sci_input or name_query),
                                ).fetchone()
                                if existing:
                                    result = {"ok": True, "already_exists": True, "plant_id": existing["id"], "name": existing["name"]}
                                else:
                                    lookup_q = sci_input or name_query
                                    details, _ = lookup_plant_details(lookup_q, location=user_location or None)
                                    matched_name = name_query
                                    matched_sci = sci_input or None
                                    matched_image = None
                                    if details:
                                        matched_name = details.get("name") or name_query
                                        matched_sci = details.get("scientific_name") or sci_input or None
                                        matched_image = details.get("photo_url") or None
                                    if not matched_image:
                                        try:
                                            if taxon_id:
                                                tr = requests.get(
                                                    f"https://api.inaturalist.org/v1/taxa/{taxon_id}",
                                                    timeout=5,
                                                )
                                                tr.raise_for_status()
                                                tr_data = tr.json().get("results", [])
                                            else:
                                                # fallback: search by name to get photo + confirm scientific name
                                                _PLANT_ICONIC_TAXA_S = {"Plantae", "Fungi", "Chromista"}
                                                _EXCLUDED_RANKS_S = {"stateofmatter","kingdom","phylum","subphylum","superclass","class","subclass","infraclass","superorder","order","suborder","infraorder","parvorder","superfamily"}
                                                sr = requests.get(
                                                    "https://api.inaturalist.org/v1/taxa",
                                                    params={"q": matched_sci or name_query, "is_active": "true", "iconic_taxa": "Plantae", "per_page": 5},
                                                    timeout=5,
                                                )
                                                sr.raise_for_status()
                                                tr_data = [
                                                    t for t in sr.json().get("results", [])
                                                    if t.get("iconic_taxon_name") in _PLANT_ICONIC_TAXA_S
                                                    and (t.get("rank") or "species") not in _EXCLUDED_RANKS_S
                                                ]
                                            if tr_data:
                                                ph = tr_data[0].get("default_photo") or {}
                                                matched_image = ph.get("medium_url") or ph.get("square_url") or None
                                                if not matched_sci:
                                                    matched_sci = tr_data[0].get("name") or None
                                        except Exception:
                                            pass
                                    sun_exp = normalize_sun_value(details.get("sun_needs") or "") if details else None
                                    lifecycle = normalize_lifecycle(details.get("lifecycle") or "") if details else None
                                    _VALID_PF = {"tree","shrub","perennial","annual","climber","ground-cover","grass","fern","bulb","succulent","herb","bamboo"}
                                    pf = (details.get("plant_form") or "").strip().lower() if details else ""
                                    plant_form = pf if pf in _VALID_PF else None
                                    hc = (details.get("height_category") or "").strip().lower() if details else ""
                                    height_cat = hc if hc in {"low","medium","tall","large"} else None
                                    pnw_native = details.get("pnw_native") if details else None
                                    pnw_native_val = 1 if pnw_native is True else (0 if pnw_native is False else None)
                                    plant_id = db.execute(
                                        "INSERT INTO plants"
                                        " (user_id, name, scientific_name, lookup_query, source_type, image_url, lookup_status, created_at,"
                                        "  description, sun_exposure, water_needs, flowering_schedule, lifecycle, size_info,"
                                        "  evergreen_status, plant_form, height_category, deadheading, deer_resistant, pnw_native)"
                                        " VALUES (?,?,?,?,'chat',?,'ok',?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
                                        (
                                            user_id, matched_name, matched_sci, name_query, matched_image,
                                            datetime.utcnow().isoformat(timespec="seconds"),
                                            (details.get("description") or None) if details else None,
                                            sun_exp or None,
                                            (details.get("watering_needs") or None) if details else None,
                                            (details.get("flowering_schedule") or None) if details else None,
                                            lifecycle or None,
                                            (details.get("size_info") or None) if details else None,
                                            (details.get("evergreen_status") or None) if details else None,
                                            plant_form,
                                            height_cat,
                                            (details.get("deadheading") or None) if details else None,
                                            (details.get("deer_resistant") or None) if details else None,
                                            pnw_native_val,
                                        ),
                                    ).fetchone()[0]
                                    db.commit()
                                    changed = True
                                    result = {
                                        "ok": True, "plant_id": plant_id,
                                        "name": matched_name, "scientific_name": matched_sci or "",
                                        "details_fetched": details is not None,
                                    }

                        elif block.name == "get_user_tags":
                            tag_rows = db.execute(
                                "SELECT name FROM tags WHERE user_id = ? ORDER BY name ASC",
                                (user_id,),
                            ).fetchall()
                            result = {"tags": [r["name"] for r in tag_rows]}

                        elif block.name == "set_ornamental_tags":
                            pid = inp.get("plant_id")
                            if not pid:
                                result = {"error": "plant_id is required"}
                            else:
                                plant = db.execute(
                                    "SELECT id FROM plants WHERE id = ? AND user_id = ?",
                                    (pid, user_id),
                                ).fetchone()
                                if not plant:
                                    result = {"error": f"Plant {pid} not found"}
                                else:
                                    added, removed = [], []
                                    for tn in [t.strip() for t in (inp.get("add_tags") or []) if t.strip()]:
                                        color = tag_color_for(tn)
                                        existing = db.execute(
                                            "SELECT id, name, color FROM tags WHERE user_id = ? AND lower(name) = lower(?)",
                                            (user_id, tn),
                                        ).fetchone()
                                        if existing:
                                            tag_id = existing["id"]
                                        else:
                                            tag_id = db.execute(
                                                "INSERT INTO tags (user_id, name, color) VALUES (?, ?, ?) RETURNING id",
                                                (user_id, tn, color),
                                            ).fetchone()[0]
                                        db.execute(
                                            "INSERT INTO plant_tags (plant_id, tag_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
                                            (pid, tag_id),
                                        )
                                        added.append(tn)
                                    for tn in [t.strip() for t in (inp.get("remove_tags") or []) if t.strip()]:
                                        existing = db.execute(
                                            "SELECT t.id FROM tags t WHERE t.user_id = ? AND lower(t.name) = lower(?)",
                                            (user_id, tn),
                                        ).fetchone()
                                        if existing:
                                            db.execute(
                                                "DELETE FROM plant_tags WHERE plant_id = ? AND tag_id = ?",
                                                (pid, existing["id"]),
                                            )
                                            removed.append(tn)
                                    db.commit()
                                    changed = True
                                    result = {"ok": True, "added": added, "removed": removed}

                        elif block.name == "set_edible_watering_dates":
                            eid = inp.get("entry_id")
                            if not eid:
                                result = {"error": "entry_id is required"}
                            else:
                                entry = db.execute(
                                    "SELECT id, user_id, plant_name, watering_frequency_days FROM garden_entries WHERE id = ?", (eid,)
                                ).fetchone()
                                if not entry:
                                    result = {"error": f"Entry {eid} not found"}
                                elif entry["user_id"] != user_id:
                                    result = {"error": f"Entry {eid} is read-only (partner's)"}
                                else:
                                    last_w = _parse_date_to_iso((inp.get("last_watered_date") or "").strip(), today) if inp.get("last_watered_date") else None
                                    next_w = _parse_date_to_iso((inp.get("next_watering_date") or "").strip(), today) if inp.get("next_watering_date") else None
                                    if last_w and not next_w:
                                        freq = entry["watering_frequency_days"]
                                        if freq:
                                            next_w = (date.fromisoformat(last_w) + timedelta(days=freq)).isoformat()
                                    fields, vals = [], []
                                    if last_w: fields.append("last_watered_date = ?"); vals.append(last_w)
                                    if next_w: fields.append("next_watering_date = ?"); vals.append(next_w)
                                    if fields:
                                        db.execute(f"UPDATE garden_entries SET {', '.join(fields)} WHERE id = ?", (*vals, eid))
                                        if last_w:
                                            _log_activity(db, user_id, "watered", entry["plant_name"])
                                        db.commit()
                                        changed = True
                                    result = {"ok": True, "last_watered_date": last_w, "next_watering_date": next_w}

                        elif block.name == "set_edible_fertilization_dates":
                            eid = inp.get("entry_id")
                            if not eid:
                                result = {"error": "entry_id is required"}
                            else:
                                entry = db.execute(
                                    "SELECT id, user_id, plant_name FROM garden_entries WHERE id = ?", (eid,)
                                ).fetchone()
                                if not entry:
                                    result = {"error": f"Entry {eid} not found"}
                                elif entry["user_id"] != user_id:
                                    result = {"error": f"Entry {eid} is read-only (partner's)"}
                                else:
                                    last_f = _parse_date_to_iso((inp.get("last_fertilized_date") or "").strip(), today) if inp.get("last_fertilized_date") else None
                                    ftype = (inp.get("fertilizer_type") or "").strip() or None
                                    next_f = _parse_date_to_iso((inp.get("next_fertilization_date") or "").strip(), today) if inp.get("next_fertilization_date") else None
                                    now_iso = datetime.utcnow().isoformat(timespec="seconds")
                                    fields, vals = [], []
                                    if last_f:
                                        fields.append("last_fertilized_date = ?"); vals.append(last_f)
                                        if ftype: fields.append("last_fertilizer_type = ?"); vals.append(ftype)
                                        fields.append("planned_fertilization_date = NULL")
                                    if next_f:
                                        fields.append("next_fertilization_date = ?"); vals.append(next_f)
                                        fields.append("next_fertilization_generated_at = ?"); vals.append(now_iso)
                                    elif last_f:
                                        # Clear stale date so plant drops off the dashboard fert list
                                        # immediately; fert-refresh will recalculate in the background.
                                        fields.append("next_fertilization_date = NULL")
                                        fields.append("next_fertilization_note = NULL")
                                        fields.append("next_fertilization_generated_at = NULL")
                                    if fields:
                                        db.execute(f"UPDATE garden_entries SET {', '.join(fields)} WHERE id = ?", (*vals, eid))
                                    if last_f:
                                        note_text = "Fertilized" + (f" — {ftype}" if ftype else "")
                                        db.execute(
                                            "INSERT INTO garden_photos"
                                            " (entry_id, user_id, photo_date, notes, created_at, is_fertilization, fertilizer_type, fertilization_date)"
                                            " VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                                            (eid, user_id, last_f, note_text, now_iso, ftype, last_f),
                                        )
                                        _log_activity(db, user_id, "fertilized", entry["plant_name"])
                                    db.commit()
                                    changed = True
                                    result = {"ok": True, "last_fertilized_date": last_f, "next_fertilization_date": next_f}

                        elif block.name == "set_ornamental_watering_dates":
                            pid = inp.get("plant_id")
                            if not pid:
                                result = {"error": "plant_id is required"}
                            else:
                                plant = db.execute(
                                    "SELECT id, name, watering_frequency_days FROM plants WHERE id = ? AND user_id = ?", (pid, user_id)
                                ).fetchone()
                                if not plant:
                                    result = {"error": f"Plant {pid} not found"}
                                else:
                                    last_w = _parse_date_to_iso((inp.get("last_watered_date") or "").strip(), today) if inp.get("last_watered_date") else None
                                    next_w = _parse_date_to_iso((inp.get("next_watering_date") or "").strip(), today) if inp.get("next_watering_date") else None
                                    if last_w and not next_w:
                                        freq = plant["watering_frequency_days"]
                                        if freq:
                                            next_w = (date.fromisoformat(last_w) + timedelta(days=freq)).isoformat()
                                    fields, vals = [], []
                                    if last_w: fields.append("last_watered_date = ?"); vals.append(last_w)
                                    if next_w: fields.append("next_watering_date = ?"); vals.append(next_w)
                                    if fields:
                                        db.execute(f"UPDATE plants SET {', '.join(fields)} WHERE id = ?", (*vals, pid))
                                        if last_w:
                                            _log_activity(db, user_id, "watered", plant["name"])
                                        db.commit()
                                        changed = True
                                    result = {"ok": True, "last_watered_date": last_w, "next_watering_date": next_w}

                        elif block.name == "set_ornamental_fertilization_dates":
                            pid = inp.get("plant_id")
                            if not pid:
                                result = {"error": "plant_id is required"}
                            else:
                                plant = db.execute(
                                    "SELECT id, name FROM plants WHERE id = ? AND user_id = ?", (pid, user_id)
                                ).fetchone()
                                if not plant:
                                    result = {"error": f"Plant {pid} not found"}
                                else:
                                    last_f = _parse_date_to_iso((inp.get("last_fertilized_date") or "").strip(), today) if inp.get("last_fertilized_date") else None
                                    ftype = (inp.get("fertilizer_type") or "").strip() or None
                                    next_f = _parse_date_to_iso((inp.get("next_fertilization_date") or "").strip(), today) if inp.get("next_fertilization_date") else None
                                    now_iso = datetime.utcnow().isoformat(timespec="seconds")
                                    fields, vals = [], []
                                    if last_f:
                                        fields.append("last_fertilized_date = ?"); vals.append(last_f)
                                        if ftype: fields.append("last_fertilizer_type = ?"); vals.append(ftype)
                                        fields.append("planned_fertilization_date = NULL")
                                    if next_f:
                                        fields.append("next_fertilization_date = ?"); vals.append(next_f)
                                        fields.append("next_fertilization_generated_at = ?"); vals.append(now_iso)
                                    elif last_f:
                                        # Clear stale date so plant drops off the dashboard fert list
                                        # immediately; fert-refresh will recalculate in the background.
                                        fields.append("next_fertilization_date = NULL")
                                        fields.append("next_fertilization_note = NULL")
                                        fields.append("next_fertilization_generated_at = NULL")
                                    if fields:
                                        db.execute(f"UPDATE plants SET {', '.join(fields)} WHERE id = ?", (*vals, pid))
                                        if last_f:
                                            _log_activity(db, user_id, "fertilized", plant["name"])
                                        db.commit()
                                        changed = True
                                    result = {"ok": True, "last_fertilized_date": last_f, "next_fertilization_date": next_f}

                        elif block.name == "set_done_for_season":
                            result = _tool_set_done_for_season(db, user_id, inp)
                            changed = changed or "ok" in result

                        elif block.name == "update_beds":
                            result = _tool_update_beds(db, user_id, inp)
                            changed = changed or "ok" in result

                        elif block.name == "add_bed_note":
                            result = _tool_add_bed_note(db, user_id, inp)
                            changed = changed or "ok" in result

                        elif block.name == "look_up_past_season":
                            result = _tool_look_up_past_season(db, user_id, inp)

                        else:
                            result = {"error": "Unknown tool"}

                    except Exception as tool_exc:
                        result = {"error": str(tool_exc)[:200]}

                    tool_results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(result)})

                messages.append({"role": "user", "content": tool_results})

            _log_ai_chat(db, user_id, g.user["username"], "home", message)
            return jsonify(reply="Done.", changed=changed)

        except Exception as exc:
            try:
                db.execute(
                    "INSERT INTO chat_error_log (user_id, error_type, error_message, logged_at) VALUES (?, ?, ?, ?)",
                    (user_id, type(exc).__name__, str(exc)[:500], datetime.utcnow().isoformat(timespec="seconds")),
                )
                db.commit()
            except Exception:
                pass
            return jsonify(error="Assistant unavailable — please try again."), 503

    @app.route("/api/fert-refresh")
    @login_required
    def api_fert_refresh():
        """Background: regenerate up to 10 stale fertilization suggestions. Fire-and-forget from dashboard JS."""
        try:
            db = get_db()
            user_id = g.user["id"]
            user_location = g.user.get("location") or ""
            today = _local_today()
            processed = 0
            MAX = 10

            # Stale = overdue, generated_at invalidated, note older than 7 days,
            # OR next_fertilization_date was cleared (NULL) after recording fertilization via AI.
            week_ago = _local_date_plus(-7)
            stale_edibles = db.execute(
                "SELECT id FROM garden_entries"
                " WHERE user_id = ? AND (never_fertilize IS NULL OR never_fertilize = 0)"
                " AND (next_fertilization_not_needed IS NULL OR next_fertilization_not_needed = 0)"
                " AND ("
                "   (next_fertilization_date IS NULL AND last_fertilized_date IS NOT NULL"
                "    AND next_fertilization_generated_at IS NULL)"
                "   OR (next_fertilization_date IS NOT NULL"
                "       AND (next_fertilization_date < ? OR next_fertilization_generated_at IS NULL"
                "            OR next_fertilization_generated_at < ?))"
                " )"
                " ORDER BY COALESCE(next_fertilization_date, '1970-01-01') ASC LIMIT ?",
                (user_id, today, week_ago, MAX),
            ).fetchall()
            for row in stale_edibles:
                if processed >= MAX:
                    break
                allowed, _ = _check_api_rate(db, user_id, "fertilization")
                if not allowed:
                    break
                entry = db.execute("SELECT * FROM garden_entries WHERE id = ?", (row["id"],)).fetchone()
                if not entry:
                    continue
                last_fert_row = db.execute(
                    "SELECT DISTINCT ON (entry_id) COALESCE(fertilization_date, photo_date) AS fert_date, fertilizer_type"
                    " FROM garden_photos WHERE entry_id = ? AND is_fertilization = 1"
                    " ORDER BY entry_id, COALESCE(fertilization_date, photo_date) DESC NULLS LAST, created_at DESC",
                    (row["id"],),
                ).fetchone()
                explicit = entry["last_fertilized_date"] or None
                photo_d = (last_fert_row["fert_date"] or None) if last_fert_row else None
                if explicit and (not photo_d or explicit >= photo_d):
                    last_fert = {"date": explicit, "type": entry["last_fertilizer_type"]}
                elif photo_d:
                    last_fert = {"date": photo_d, "type": last_fert_row["fertilizer_type"]}
                else:
                    last_fert = {}
                growth_notes = [
                    (r["photo_date"], r["notes"])
                    for r in db.execute(
                        "SELECT photo_date, notes FROM garden_photos WHERE entry_id = ?"
                        " AND notes IS NOT NULL ORDER BY photo_date ASC NULLS LAST, created_at ASC",
                        (row["id"],),
                    ).fetchall()
                ]
                _suggest_next_fertilization(db, entry, user_location, last_fert, growth_notes)
                processed += 1

            if processed < MAX:
                stale_ornamentals = db.execute(
                    "SELECT id FROM plants"
                    " WHERE user_id = ? AND (never_fertilize IS NULL OR never_fertilize = 0)"
                    " AND (next_fertilization_not_needed IS NULL OR next_fertilization_not_needed = 0)"
                    " AND ("
                    "   (next_fertilization_date IS NULL AND last_fertilized_date IS NOT NULL"
                    "    AND next_fertilization_generated_at IS NULL)"
                    "   OR (next_fertilization_date IS NOT NULL"
                    "       AND (next_fertilization_date < ? OR next_fertilization_generated_at IS NULL"
                    "            OR next_fertilization_generated_at < ?))"
                    " )"
                    " ORDER BY COALESCE(next_fertilization_date, '1970-01-01') ASC LIMIT ?",
                    (user_id, today, week_ago, MAX - processed),
                ).fetchall()
                for row in stale_ornamentals:
                    if processed >= MAX:
                        break
                    allowed, _ = _check_api_rate(db, user_id, "fertilization")
                    if not allowed:
                        break
                    plant = db.execute("SELECT * FROM plants WHERE id = ?", (row["id"],)).fetchone()
                    if not plant:
                        continue
                    _suggest_next_fertilization_ornamental(db, plant, user_location, plant["last_fertilized_date"] or None)
                    processed += 1

            return ("", 204)
        except Exception:
            return ("", 204)

    @app.route("/api/fert-note")
    @login_required
    def api_fert_note():
        """Regenerate (if stale) and return the fertilization note for a dashboard alert row."""
        kind = request.args.get("kind", "")
        item_id = request.args.get("id", type=int)
        if kind not in ("edible", "ornamental") or not item_id:
            return jsonify(error="invalid params"), 400
        db = get_db()
        user_id = g.user["id"]
        user_location = g.user.get("location") or ""
        allowed, _ = _check_api_rate(db, user_id, "fertilization")
        if not allowed:
            if kind == "edible":
                row = db.execute("SELECT next_fertilization_note, next_fertilization_date, planned_fertilization_date, last_fertilized_date, next_fertilization_not_needed FROM garden_entries WHERE id = ? AND user_id = ?", (item_id, user_id)).fetchone()
            else:
                row = db.execute("SELECT next_fertilization_note, next_fertilization_date, planned_fertilization_date, last_fertilized_date, next_fertilization_not_needed FROM plants WHERE id = ? AND user_id = ?", (item_id, user_id)).fetchone()
            if not row:
                return jsonify(note=None, date=None, not_needed=False)
            return jsonify(note=row["next_fertilization_note"], date=_resolve_eff_fert_date(row["planned_fertilization_date"], row["next_fertilization_date"], row["last_fertilized_date"]), not_needed=bool(row["next_fertilization_not_needed"]))
        try:
            if kind == "edible":
                entry = db.execute("SELECT * FROM garden_entries WHERE id = ? AND user_id = ?", (item_id, user_id)).fetchone()
                if not entry:
                    return jsonify(error="not found"), 404
                last_fert_row = db.execute(
                    "SELECT DISTINCT ON (entry_id) COALESCE(fertilization_date, photo_date) AS fert_date, fertilizer_type"
                    " FROM garden_photos WHERE entry_id = ? AND is_fertilization = 1"
                    " ORDER BY entry_id, COALESCE(fertilization_date, photo_date) DESC NULLS LAST, created_at DESC",
                    (item_id,),
                ).fetchone()
                explicit = entry["last_fertilized_date"] or None
                photo_d = (last_fert_row["fert_date"] or None) if last_fert_row else None
                if explicit and (not photo_d or explicit >= photo_d):
                    last_fert = {"date": explicit, "type": entry["last_fertilizer_type"]}
                elif photo_d:
                    last_fert = {"date": photo_d, "type": last_fert_row["fertilizer_type"]}
                else:
                    last_fert = {}
                growth_notes = [
                    (r["photo_date"], r["notes"])
                    for r in db.execute(
                        "SELECT photo_date, notes FROM garden_photos WHERE entry_id = ?"
                        " AND notes IS NOT NULL ORDER BY photo_date ASC NULLS LAST, created_at ASC",
                        (item_id,),
                    ).fetchall()
                ]
                _suggest_next_fertilization(db, entry, user_location, last_fert, growth_notes)
                updated = db.execute("SELECT next_fertilization_note, next_fertilization_date, planned_fertilization_date, next_fertilization_not_needed FROM garden_entries WHERE id = ?", (item_id,)).fetchone()
                return jsonify(
                    note=updated["next_fertilization_note"] if updated else None,
                    date=_resolve_eff_fert_date(updated["planned_fertilization_date"], updated["next_fertilization_date"], last_fert.get("date")) if updated else None,
                    not_needed=bool(updated["next_fertilization_not_needed"]) if updated else False,
                )
            else:
                plant = db.execute("SELECT * FROM plants WHERE id = ? AND user_id = ?", (item_id, user_id)).fetchone()
                if not plant:
                    return jsonify(error="not found"), 404
                last_fert_date = plant["last_fertilized_date"] or None
                _suggest_next_fertilization_ornamental(db, plant, user_location, last_fert_date)
                updated = db.execute("SELECT next_fertilization_note, next_fertilization_date, planned_fertilization_date, next_fertilization_not_needed FROM plants WHERE id = ?", (item_id,)).fetchone()
                return jsonify(
                    note=updated["next_fertilization_note"] if updated else None,
                    date=_resolve_eff_fert_date(updated["planned_fertilization_date"], updated["next_fertilization_date"], last_fert_date) if updated else None,
                    not_needed=bool(updated["next_fertilization_not_needed"]) if updated else False,
                )
        except Exception as exc:
            return jsonify(error=str(exc)[:200]), 500

    @app.route("/api/plant-suggestion")
    @login_required
    def api_plant_suggestion():
        # Serve from session cache first (fastest path) — only if same day
        cached = session.get("plant_suggestion")
        if cached and cached.get("name") and cached.get("_date") == datetime.utcnow().strftime("%Y-%m-%d"):
            return jsonify(cached)
        try:
            db = get_db()
            user_id = g.user["id"]
            ids = _shared_user_ids(db, user_id)
            ph, id_args = _in_ids(ids)

            user_row = db.execute(
                "SELECT suggestion_history, suggestion_queue, current_suggestion FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()

            # DB cache: survives Vercel cold starts unlike session cookies
            # Only valid for the current calendar day — rotate on login after midnight
            try:
                today_str = datetime.utcnow().strftime("%Y-%m-%d")
                cached_db = json.loads((user_row["current_suggestion"] if user_row else None) or "null")
                if isinstance(cached_db, dict) and cached_db.get("name") and cached_db.get("_date") == today_str:
                    session["plant_suggestion"] = cached_db
                    session.modified = True
                    return jsonify(cached_db)
            except Exception:
                pass

            try:
                recent_suggestions = json.loads((user_row["suggestion_history"] if user_row else None) or "[]")
                if not isinstance(recent_suggestions, list):
                    recent_suggestions = []
                # Normalise: old code may have stored full dicts instead of name strings
                recent_suggestions = [
                    s["name"] if isinstance(s, dict) else str(s)
                    for s in recent_suggestions
                    if s and (s.get("name") if isinstance(s, dict) else s)
                ]
            except Exception:
                recent_suggestions = []

            try:
                queue = json.loads((user_row["suggestion_queue"] if user_row else None) or "[]")
                if not isinstance(queue, list):
                    queue = []
                # Filter out any malformed queue items
                queue = [q for q in queue if isinstance(q, dict) and q.get("name")]
            except Exception:
                queue = []

            if queue:
                # Pop the next queued suggestion and fetch its photo
                raw = queue.pop(0)
                db.execute(
                    "UPDATE users SET suggestion_queue = ? WHERE id = ?",
                    (json.dumps(queue), user_id),
                )
                db.commit()
                suggestion = fetch_photos_for_suggestion(raw)
            else:
                # Queue empty — generate one suggestion (count=1 keeps response ~200 tokens,
                # comfortably within the 5s API timeout; count=5 generated ~1000 tokens and
                # always timed out, leaving the queue permanently empty)
                ornamental_rows = db.execute(
                    f"SELECT name FROM plants WHERE user_id IN {ph} ORDER BY created_at DESC LIMIT 40",
                    id_args,
                ).fetchall()
                edible_rows = db.execute(
                    f"SELECT DISTINCT plant_name FROM garden_entries WHERE user_id IN {ph} ORDER BY plant_name LIMIT 30",
                    id_args,
                ).fetchall()
                zone_rows = db.execute(
                    f"SELECT DISTINCT plant_name FROM yard_plants WHERE user_id IN {ph}",
                    id_args,
                ).fetchall()
                ornamental_names = [r["name"] for r in ornamental_rows]
                edible_names = [r["plant_name"] for r in edible_rows]
                planted_in_zone = set(r["plant_name"] for r in zone_rows)
                planted_ornamental_names = [n for n in ornamental_names if n in planted_in_zone]
                location = g.user.get("location") or ""

                batch, err = generate_plant_suggestions_batch(
                    location, ornamental_names, edible_names,
                    recent_suggestions=recent_suggestions,
                    planted_ornamental_names=planted_ornamental_names,
                    count=1,
                    model="claude-haiku-4-5",
                    timeout=8.0,
                )
                if err or not batch:
                    return jsonify(error=err or "Could not generate suggestion"), 500

                new_name = batch[0]["name"]
                recent_suggestions = (recent_suggestions + [new_name])[-10:]
                db.execute(
                    "UPDATE users SET suggestion_history = ? WHERE id = ?",
                    (json.dumps(recent_suggestions), user_id),
                )
                db.commit()
                suggestion = fetch_photos_for_suggestion(batch[0])

            suggestion["_date"] = datetime.utcnow().strftime("%Y-%m-%d")
            db.execute(
                "UPDATE users SET current_suggestion = ? WHERE id = ?",
                (json.dumps(suggestion), user_id),
            )
            db.commit()
            session["plant_suggestion"] = suggestion
            session.modified = True
            return jsonify(suggestion)
        except Exception as exc:
            return jsonify(error=f"Suggestion error: {exc}"), 500

    @app.route("/api/plant-suggestion/prefetch")
    @login_required
    def api_plant_suggestion_prefetch():
        """Background queue pre-fill — called fire-and-forget by the dashboard JS."""
        try:
            db = get_db()
            user_id = g.user["id"]
            ids = _shared_user_ids(db, user_id)
            ph, id_args = _in_ids(ids)

            user_row = db.execute(
                "SELECT suggestion_history, suggestion_queue FROM users WHERE id = ?", (user_id,)
            ).fetchone()

            try:
                queue = json.loads((user_row["suggestion_queue"] if user_row else None) or "[]")
                if not isinstance(queue, list):
                    queue = []
                queue = [q for q in queue if isinstance(q, dict) and q.get("name")]
            except Exception:
                queue = []

            needed = max(0, 4 - len(queue))
            if needed == 0:
                return jsonify(ok=True)

            try:
                recent_suggestions = json.loads((user_row["suggestion_history"] if user_row else None) or "[]")
                if not isinstance(recent_suggestions, list):
                    recent_suggestions = []
                recent_suggestions = [
                    s["name"] if isinstance(s, dict) else str(s)
                    for s in recent_suggestions
                    if s and (s.get("name") if isinstance(s, dict) else s)
                ]
            except Exception:
                recent_suggestions = []

            ornamental_rows = db.execute(
                f"SELECT name FROM plants WHERE user_id IN {ph} ORDER BY created_at DESC LIMIT 40",
                id_args,
            ).fetchall()
            edible_rows = db.execute(
                f"SELECT DISTINCT plant_name FROM garden_entries WHERE user_id IN {ph} ORDER BY plant_name LIMIT 30",
                id_args,
            ).fetchall()
            zone_rows = db.execute(
                f"SELECT DISTINCT plant_name FROM yard_plants WHERE user_id IN {ph}",
                id_args,
            ).fetchall()
            ornamental_names = [r["name"] for r in ornamental_rows]
            edible_names = [r["plant_name"] for r in edible_rows]
            planted_in_zone = set(r["plant_name"] for r in zone_rows)
            planted_ornamental_names = [n for n in ornamental_names if n in planted_in_zone]
            location = g.user.get("location") or ""

            # Avoid duplicating what's already queued
            queued_names = [q["name"] for q in queue if q.get("name")]
            avoid = recent_suggestions + queued_names

            batch, err = generate_plant_suggestions_batch(
                location, ornamental_names, edible_names,
                recent_suggestions=avoid,
                planted_ornamental_names=planted_ornamental_names,
                count=needed,
                model="claude-haiku-4-5",
                timeout=8.0,
            )
            if err or not batch:
                return jsonify(ok=True)

            all_new_names = [b["name"] for b in batch]
            updated_history = (recent_suggestions + all_new_names)[-10:]
            queue.extend(batch)
            db.execute(
                "UPDATE users SET suggestion_history = ?, suggestion_queue = ? WHERE id = ?",
                (json.dumps(updated_history), json.dumps(queue), user_id),
            )
            db.commit()
        except Exception:
            pass
        return jsonify(ok=True)

    def _get_current_suggestion():
        """Read suggestion from session or DB (whichever has it)."""
        s = session.get("plant_suggestion")
        if s and s.get("name"):
            return s
        try:
            db = get_db()
            row = db.execute(
                "SELECT current_suggestion FROM users WHERE id = ?", (g.user["id"],)
            ).fetchone()
            cached = json.loads((row["current_suggestion"] if row else None) or "null")
            if isinstance(cached, dict) and cached.get("name"):
                return cached
        except Exception:
            pass
        return None

    @app.route("/plant-suggestion")
    @login_required
    def plant_suggestion_preview():
        suggestion = _get_current_suggestion()
        if not suggestion:
            return redirect(url_for("dashboard"))
        return render_template("plant_suggestion.html", suggestion=suggestion)

    @app.route("/plant-suggestion/add", methods=["POST"])
    @login_required
    def plant_suggestion_add():
        suggestion = _get_current_suggestion()
        if not suggestion:
            return redirect(url_for("dashboard"))
        db = get_db()
        user_id = g.user["id"]
        sun = normalize_sun_value(suggestion.get("sun_needs") or "")
        wn = suggestion.get("watering_needs") or ""
        water = "minimal" if wn == "minimal" else ("frequent" if wn == "frequent" else wn)
        _desc = suggestion.get("description") or ""
        _why = suggestion.get("why") or ""
        _desc_combined = "\n\n".join(filter(None, [_desc, f"Suggested because: {_why}" if _why else ""])) or None
        plant_id = db.execute(
            """
            INSERT INTO plants
            (user_id, name, scientific_name, lookup_query, source_type, image_url,
             sun_exposure, lifecycle, description, water_needs, plant_form,
             size_info, flowering_schedule, lookup_status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                user_id,
                suggestion["name"],
                suggestion.get("scientific_name") or None,
                suggestion.get("scientific_name") or suggestion["name"],
                "world",
                suggestion.get("photo_url") or None,
                sun or None,
                suggestion.get("lifecycle") or None,
                _desc_combined,
                water or None,
                suggestion.get("plant_form") or None,
                suggestion.get("size_info") or None,
                suggestion.get("flowering_schedule") or None,
                "draft",
                datetime.utcnow().isoformat(timespec="seconds"),
            ),
        ).fetchone()["id"]
        db.commit()
        _tag_name = "suggested"
        _et = db.execute(
            "SELECT id FROM tags WHERE user_id = ? AND lower(name) = lower(?)",
            (user_id, _tag_name),
        ).fetchone()
        if _et:
            _tid = _et["id"]
        else:
            _tid = db.execute(
                "INSERT INTO tags (user_id, name, color) VALUES (?, ?, ?) RETURNING id",
                (user_id, _tag_name, tag_color_for(_tag_name)),
            ).fetchone()["id"]
        db.execute(
            "INSERT INTO plant_tags (plant_id, tag_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (plant_id, _tid),
        )
        db.commit()
        _log_activity(db, user_id, "suggestion_added", suggestion["name"])
        db.execute("UPDATE users SET current_suggestion = NULL WHERE id = ?", (user_id,))
        db.commit()
        session.pop("plant_suggestion", None)
        session.modified = True
        flash(f"{suggestion['name']} added to your ornamentals.")
        return redirect(url_for("idea_detail", plant_id=plant_id))

    @app.route("/api/service-status")
    @login_required
    def api_service_status():
        if not g.user.get("is_admin"):
            return jsonify(error="Forbidden"), 403

        db = get_db()
        now = datetime.utcnow()
        _24h = 86400  # seconds

        def _cache_get(key):
            row = db.execute(
                "SELECT value_json, updated_at FROM service_cache WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None, None
            try:
                age = (now - datetime.fromisoformat(row["updated_at"])).total_seconds()
                return json.loads(row["value_json"]), age
            except Exception:
                return None, None

        def _cache_set(key, value):
            db.execute(
                "INSERT INTO service_cache (key, value_json, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                (key, json.dumps(value), now.isoformat(timespec="seconds")),
            )
            db.commit()

        services = []

        # Anthropic — no programmatic usage API on a standard key
        services.append({
            "id": "anthropic",
            "name": "Claude (Anthropic)",
            "configured": bool(os.environ.get("ANTHROPIC_API_KEY", "").strip()),
            "used_for": "Plant name lookup, care details, label text extraction",
            "free_tier": None,
            "limit_note": "Pay-as-you-go — ~$0.25 per million tokens (Haiku model)",
            "dashboard_url": "https://console.anthropic.com/settings/billing",
        })

        # Plant.id — usage API available; cache for 24 h
        plant_id_key = os.environ.get("PLANT_ID_API_KEY", "").strip()
        plant_id_credits = None
        plant_id_limit = None
        plant_id_checked_ago = None
        if plant_id_key:
            cached, age_secs = _cache_get("plant_id_usage")
            if cached is not None and age_secs is not None and age_secs < _24h:
                credit = cached.get("credit") or {}
                plant_id_credits = credit.get("remaining")
                plant_id_limit = credit.get("total")
                plant_id_checked_ago = int(age_secs)
            else:
                try:
                    r = requests.get(
                        "https://plant.id/api/v3/usage_info",
                        headers={"Api-Key": plant_id_key},
                        timeout=5,
                    )
                    if r.ok:
                        usage = r.json()
                        _cache_set("plant_id_usage", usage)
                        credit = usage.get("credit") or {}
                        plant_id_credits = credit.get("remaining")
                        plant_id_limit = credit.get("total")
                        plant_id_checked_ago = 0
                except Exception:
                    if cached:
                        credit = cached.get("credit") or {}
                        plant_id_credits = credit.get("remaining")
                        plant_id_limit = credit.get("total")
                        plant_id_checked_ago = int(age_secs) if age_secs else None
        services.append({
            "id": "plant_id",
            "name": "Plant.id",
            "configured": bool(plant_id_key),
            "used_for": "Photo-based plant identification",
            "free_tier": "100 identifications",
            "limit_note": "Starter plan: 100 free, then paid",
            "dashboard_url": "https://admin.kindwise.com/",
            "credits_remaining": plant_id_credits,
            "credits_total": plant_id_limit,
            "checked_ago_secs": plant_id_checked_ago,
        })

        # OCR Space — no programmatic usage API
        services.append({
            "id": "ocr_space",
            "name": "OCR Space",
            "configured": bool(os.environ.get("OCR_SPACE_API_KEY", "").strip()),
            "used_for": "Reading text from plant label photos",
            "free_tier": "25,000 pages / month",
            "limit_note": "Free plan resets monthly — check dashboard for current use",
            "dashboard_url": "https://ocr.space/ocrapi",
        })

        # iNaturalist — always available, no key
        services.append({
            "id": "inaturalist",
            "name": "iNaturalist",
            "configured": True,
            "always_free": True,
            "used_for": "Plant search autocomplete and photos",
            "free_tier": "Unlimited",
            "limit_note": "Free public API — no key required",
            "dashboard_url": "https://www.inaturalist.org/pages/api+reference",
        })

        # Perenual (optional) — no programmatic usage API
        services.append({
            "id": "perenual",
            "name": "Perenual",
            "configured": bool(os.environ.get("PERENUAL_API_KEY", "").strip()),
            "optional": True,
            "used_for": "Enhanced plant search autocomplete (optional)",
            "free_tier": "100 requests / day",
            "limit_note": "Free plan: 100 req/day, resets daily",
            "dashboard_url": "https://perenual.com/docs/api",
        })

        return jsonify(services=services)

    @app.route("/api/ocr-label", methods=["POST"])
    @login_required
    def api_ocr_label():
        f = request.files.get("label_photo")
        # Claude Vision reads the label directly — better with stylized fonts, rotation, mixed names
        name = extract_plant_name_from_label_image(f)
        if not name:
            # Fall back to OCR Space + Claude text extraction
            if f:
                f.stream.seek(0)
            text, error = extract_text_from_image(f)
            if error:
                return jsonify(error=error), 200
            name = extract_plant_name_from_text(text) or infer_query_from_text(text)
        if not name:
            return jsonify(error="Could not extract a plant name from that label."), 200
        return jsonify(name=name)

    @app.route("/ideas/<int:plant_id>/delete", methods=["POST"])
    @login_required
    def delete_idea(plant_id: int):
        db = get_db()
        plant = db.execute(
            "SELECT id, name FROM plants WHERE id = ? AND user_id = ?", (plant_id, g.user["id"])
        ).fetchone()
        if plant is None:
            flash("Plant not found.")
            return redirect(url_for("ideas_index"))
        db.execute("DELETE FROM plant_tags WHERE plant_id = ?", (plant_id,))
        db.execute("DELETE FROM plant_categories WHERE plant_id = ?", (plant_id,))
        db.execute("DELETE FROM plants WHERE id = ? AND user_id = ?", (plant_id, g.user["id"]))
        _log_activity(db, g.user["id"], "plant_deleted", plant["name"])
        db.commit()
        flash("Plant idea deleted.")
        return redirect(url_for("ideas_index"))

    @app.route("/ideas/<int:plant_id>/tags", methods=["POST"])
    @login_required
    def add_plant_tag(plant_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        plant = db.execute(
            f"SELECT id FROM plants WHERE id = ? AND user_id IN {ph}", (plant_id, *id_args)
        ).fetchone()
        if plant is None:
            flash("Plant not found.")
            return redirect(url_for("ideas_index"))
        tag_name = request.form.get("tag_name", "").strip()[:50]
        if not tag_name:
            return redirect(url_for("idea_detail", plant_id=plant_id))
        color = tag_color_for(tag_name)
        existing_tag = db.execute(
            "SELECT id, name, color FROM tags WHERE user_id = ? AND lower(name) = lower(?)",
            (g.user["id"], tag_name),
        ).fetchone()
        if existing_tag:
            tag_id = existing_tag["id"]
            tag_name = existing_tag["name"]
            color = existing_tag["color"]
        else:
            tag_id = db.execute(
                "INSERT INTO tags (user_id, name, color) VALUES (?, ?, ?) RETURNING id",
                (g.user["id"], tag_name, color),
            ).fetchone()["id"]
        db.execute(
            "INSERT INTO plant_tags (plant_id, tag_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (plant_id, tag_id),
        )
        _log_activity(db, g.user["id"], "tag_applied", tag_name)
        db.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"id": tag_id, "name": tag_name, "color": color})
        return redirect(url_for("idea_detail", plant_id=plant_id))

    @app.route("/ideas/<int:plant_id>/tags/<int:tag_id>/remove", methods=["POST"])
    @login_required
    def remove_plant_tag(plant_id: int, tag_id: int):
        db = get_db()
        ids = _shared_user_ids(db, g.user["id"])
        ph, id_args = _in_ids(ids)
        plant = db.execute(
            f"SELECT id FROM plants WHERE id = ? AND user_id IN {ph}", (plant_id, *id_args)
        ).fetchone()
        if plant is None:
            flash("Plant not found.")
            return redirect(url_for("ideas_index"))
        db.execute("DELETE FROM plant_tags WHERE plant_id = ? AND tag_id = ?", (plant_id, tag_id))
        db.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": True})
        return redirect(url_for("idea_detail", plant_id=plant_id))

    @app.route("/api/tags")
    @login_required
    def api_tags():
        q = request.args.get("q", "").strip()
        db = get_db()
        if q:
            tags = db.execute(
                "SELECT id, name, color FROM tags WHERE user_id = ? AND lower(name) LIKE lower(?) ORDER BY name ASC LIMIT 10",
                (g.user["id"], f"%{q}%"),
            ).fetchall()
        else:
            tags = db.execute(
                "SELECT id, name, color FROM tags WHERE user_id = ? ORDER BY name ASC LIMIT 20",
                (g.user["id"],),
            ).fetchall()
        return jsonify(tags=[{"id": t["id"], "name": t["name"], "color": t["color"]} for t in tags])

    @app.route("/ideas/<int:plant_id>/update-photos", methods=["POST"])
    @login_required
    def update_idea_photos(plant_id: int):
        db = get_db()
        plant = db.execute(
            "SELECT id FROM plants WHERE id = ? AND user_id = ?", (plant_id, g.user["id"])
        ).fetchone()
        if plant is None:
            return jsonify(error="Not found"), 404
        data = request.get_json(silent=True) or {}
        photos = [str(u) for u in (data.get("photos") or []) if u]
        db.execute(
            "UPDATE plants SET photo_urls = ? WHERE id = ?",
            (json.dumps(photos) if photos else None, plant_id),
        )
        db.commit()
        return jsonify(ok=True)

    @app.route("/ideas/<int:plant_id>/upload-photo", methods=["POST"])
    @login_required
    def upload_idea_photo(plant_id: int):
        db = get_db()
        plant = db.execute(
            "SELECT id, name FROM plants WHERE id = ? AND user_id = ?", (plant_id, g.user["id"])
        ).fetchone()
        if plant is None:
            return jsonify(error="Not found"), 404
        image_path = save_upload(request.files.get("photo"), app.config["UPLOAD_FOLDER"], g.user["id"], "idea")
        if not image_path:
            return jsonify(error="Please select a photo."), 400
        if image_path.startswith("http://") or image_path.startswith("https://"):
            photo_url = image_path
        else:
            photo_url = url_for("uploads", filename=image_path)
        _log_activity(db, g.user["id"], "photo_uploaded", plant["name"])
        db.commit()
        return jsonify(ok=True, url=photo_url)

    @app.route("/plants/new")
    def legacy_new_plant():
        return redirect(url_for("new_idea"))

    @app.route("/plants/<int:plant_id>")
    def legacy_plant_detail(plant_id: int):
        return redirect(url_for("idea_detail", plant_id=plant_id))

    @app.route("/uploads/<path:filename>")
    @login_required
    def uploads(filename: str):
        allowed_ids = _shared_user_ids(get_db(), g.user["id"])
        if not any(filename.startswith(f"{uid}_") for uid in allowed_ids):
            flash("You do not have access to that file.")
            return redirect(url_for("dashboard"))
        return send_from_directory(app.config["UPLOAD_FOLDER"], filename)

    @app.teardown_appcontext
    def close_db(_error):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.errorhandler(404)
    def not_found(_e):
        return render_template(
            "error.html",
            code=404,
            icon="🌿",
            title="Page not found",
            message="That page doesn't exist — it may have been moved or deleted.",
            show_report=False,
            report_body="",
        ), 404

    @app.errorhandler(413)
    def payload_too_large(_e):
        return render_template(
            "error.html",
            code=413,
            icon="📷",
            title="Photo too large",
            message="The photo you uploaded is too large to process. Try a smaller image or one taken at a lower resolution.",
            show_report=False,
            report_body="",
        ), 413

    @app.errorhandler(500)
    def internal_error(e):
        import traceback
        tb = traceback.format_exc()
        report = f"Error: {e}\n\nTraceback:\n{tb}"
        error_id = None
        try:
            user = getattr(g, "user", None)
            error_id = _log_app_error(
                path=request.path,
                method=request.method,
                user_id=user["id"] if user else None,
                username=user.get("username") if user else None,
                error_type=type(e).__name__,
                error_detail=report[:2000],
            )
        except Exception:
            pass
        return render_template(
            "error.html",
            code=500,
            icon="🪴",
            title="Something went wrong",
            message="An unexpected error occurred. Your data is safe — please go back and try again.",
            show_report=True,
            report_body=report,
            feedback_href=url_for("feedback", kind="bug", error=error_id, **{"from": request.path}),
        ), 500

    return app


def get_db():
    if "db" not in g:
        g.db = _connect(current_app().config["DATABASE_URL"])
    return g.db


def current_app():
    from flask import current_app as flask_current_app

    return flask_current_app


# Accounts created before the home-screen location check shipped keep the location they
# already have without being asked about it; only newer accounts get the card.
LOCATION_CHECK_STARTED = "2026-12-28T00:00:00"


def _confirm_existing_locations(db):
    db.execute(
        "UPDATE users SET location_confirmed = 1"
        " WHERE location_confirmed = 0 AND location IS NOT NULL AND location != '' AND created_at < ?",
        (LOCATION_CHECK_STARTED,),
    )


def init_db():
    db = get_db()

    # One round-trip: skip ~58 DDL statements if tables already exist
    if not db.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'users'"
    ).fetchone():
        # Autocommit each DDL statement independently so the transaction pooler
        # can't split a SERIAL column's implicit CREATE SEQUENCE from its CREATE TABLE,
        # and so a failed statement doesn't abort the rest. End the transaction the
        # SELECT above opened first, or autocommit never takes effect.
        db.commit()
        db._conn.autocommit = True
        for stmt in _SCHEMA_STATEMENTS:
            try:
                db.execute(stmt)
            except Exception:
                pass  # table or sequence already exists — safe to continue
        db._conn.autocommit = False

    # One round-trip: check all columns at once instead of ~62 individual queries
    _ensure_columns_batch(db, [
        ("users",           "api_token",                       "TEXT"),
        ("users",           "is_admin",                        "INTEGER NOT NULL DEFAULT 0"),
        ("users",           "fertilization_tracking",          "INTEGER NOT NULL DEFAULT 0"),
        ("users",           "photo_id_provider",               "TEXT"),
        ("users",           "location",                        "TEXT"),
        ("users",           "location_confirmed",              "INTEGER NOT NULL DEFAULT 0"),
        ("users",           "email",                           "TEXT"),
        ("users",           "whats_new_seen",                  "TEXT"),
        ("users",           "suggestion_history",              "TEXT"),
        ("users",           "suggestion_queue",                "TEXT"),
        ("users",           "current_suggestion",              "TEXT"),
        ("users",           "garden_tips",                     "TEXT"),
        ("users",           "garden_tips_generated_at",        "TEXT"),
        ("users",           "diary_prompt",                    "TEXT"),
        ("users",           "pretend_date",                    "TEXT"),
        ("users",           "wrapup_dismissed",                "TEXT"),
        ("garden_photos",   "plant_again",                     "TEXT"),
        ("plants",          "user_id",                         "INTEGER"),
        ("plants",          "scientific_name",                 "TEXT"),
        ("plants",          "lookup_query",                    "TEXT"),
        ("plants",          "label_photo_path",                "TEXT"),
        ("plants",          "lookup_status",                   "TEXT"),
        ("plants",          "pnw_native",                      "INTEGER"),
        ("plants",          "photo_urls",                      "TEXT"),
        ("plants",          "evergreen_status",                "TEXT"),
        ("plants",          "plant_form",                      "TEXT"),
        ("plants",          "height_category",                 "TEXT"),
        ("plants",          "description",                     "TEXT"),
        ("plants",          "water_needs",                     "TEXT"),
        ("plants",          "deadheading",                     "TEXT"),
        ("plants",          "deer_resistant",                  "TEXT"),
        ("plants",          "last_fertilized_date",            "TEXT"),
        ("plants",          "last_fertilizer_type",            "TEXT"),
        ("plants",          "next_fertilization_date",         "TEXT"),
        ("plants",          "next_fertilization_note",         "TEXT"),
        ("plants",          "next_fertilization_generated_at", "TEXT"),
        ("plants",          "planned_fertilization_date",      "TEXT"),
        ("plants",          "never_fertilize",                 "INTEGER"),
        ("plants",          "next_fertilization_not_needed",   "INTEGER DEFAULT 0"),
        ("plants",          "never_water",                     "INTEGER"),
        ("plants",          "last_watered_date",               "TEXT"),
        ("plants",          "watering_frequency_days",         "INTEGER"),
        ("plants",          "watering_note",                   "TEXT"),
        ("plants",          "watering_generated_at",           "TEXT"),
        ("plants",          "next_watering_date",              "TEXT"),
        ("plants",          "share_token",                     "TEXT"),
        ("garden_shares",   "confirmed",                       "INTEGER NOT NULL DEFAULT 1"),
        ("garden_shares",   "requested_by",                    "INTEGER"),
        ("categories",      "is_default",                      "INTEGER NOT NULL DEFAULT 0"),
        ("perenual_log",    "user_id",                         "INTEGER"),
        ("garden_photos",   "is_fertilization",                "INTEGER"),
        ("garden_photos",   "fertilizer_type",                 "TEXT"),
        ("garden_photos",   "fertilization_date",              "TEXT"),
        ("garden_entries",  "last_fertilized_date",            "TEXT"),
        ("garden_entries",  "last_fertilizer_type",            "TEXT"),
        ("garden_entries",  "next_fertilization_date",         "TEXT"),
        ("garden_entries",  "next_fertilization_note",         "TEXT"),
        ("garden_entries",  "next_fertilization_generated_at", "TEXT"),
        ("garden_entries",  "planned_fertilization_date",      "TEXT"),
        ("garden_entries",  "never_fertilize",                 "INTEGER"),
        ("garden_entries",  "next_fertilization_not_needed",   "INTEGER DEFAULT 0"),
        ("garden_entries",  "never_water",                     "INTEGER"),
        ("garden_entries",  "zone_id",                         "INTEGER"),
        ("garden_entries",  "last_watered_date",               "TEXT"),
        ("garden_entries",  "watering_frequency_days",         "INTEGER"),
        ("garden_entries",  "watering_note",                   "TEXT"),
        ("garden_entries",  "watering_generated_at",           "TEXT"),
        ("garden_entries",  "next_watering_date",              "TEXT"),
        ("garden_entries",  "planting_method",                 "TEXT"),
        ("plants",          "fertilization_frequency_days",    "INTEGER"),
        ("plants",          "fertilization_cutoff_date",       "TEXT"),
        ("garden_entries",  "fertilization_frequency_days",    "INTEGER"),
        ("garden_entries",  "fertilization_cutoff_date",       "TEXT"),
        ("garden_entries",  "done_for_season",                  "INTEGER DEFAULT 0"),
    ])

    db.execute("UPDATE users SET is_admin = 1 WHERE lower(username) = lower('boatmarina')")
    # Seed fertilization tracking for early-access users (idempotent — only sets 1, never resets)
    for _fert_user in ("boatmarina", "holval@gmail.com", "pitad"):
        db.execute(
            "UPDATE users SET fertilization_tracking = 1 WHERE lower(username) = lower(?)",
            (_fert_user,),
        )
    db.commit()
    # Allow note-only growth log entries (image_path may be NULL)
    try:
        db.execute("ALTER TABLE garden_photos ALTER COLUMN image_path DROP NOT NULL")
        db.commit()
    except Exception:
        pass

    # Backfill watering frequency for plants that have never had a suggestion.
    # Uses simple heuristics so home-screen alerts and thumbnail badges appear immediately
    # without waiting for each detail page to be visited. watering_generated_at is left
    # NULL so the AI will still produce a proper suggestion on the first detail-page load.
    try:
        today_iso = datetime.utcnow().date().isoformat()
        # Edibles: frequency based on location type
        db.execute(
            """
            UPDATE garden_entries SET
              watering_frequency_days = CASE
                WHEN location_type IN ('raised_bed', 'container', 'grow_bag') THEN 2
                WHEN location_type = 'greenhouse'                              THEN 3
                ELSE 4
              END,
              next_watering_date = ?,
              watering_generated_at = NULL
            WHERE watering_frequency_days IS NULL
            """,
            (today_iso,),
        )
        # Ornamentals: frequency based on documented water_needs
        db.execute(
            """
            UPDATE plants SET
              watering_frequency_days = CASE
                WHEN lower(water_needs) LIKE '%frequent%' OR lower(water_needs) LIKE '%high%' THEN 3
                WHEN lower(water_needs) LIKE '%drought%' OR lower(water_needs) LIKE '%low%'
                  OR lower(water_needs) LIKE '%xeric%'  OR lower(water_needs) LIKE '%dry%'  THEN 14
                ELSE 7
              END,
              next_watering_date = ?,
              watering_generated_at = NULL
            WHERE watering_frequency_days IS NULL
            """,
            (today_iso,),
        )
        # Also clear any previously-cached future dates for never-watered entries
        # (generated before the "never watered → due today" fix was deployed).
        db.execute(
            "UPDATE garden_entries SET watering_generated_at = NULL"
            " WHERE last_watered_date IS NULL AND next_watering_date > ?",
            (today_iso,),
        )
        db.execute(
            "UPDATE plants SET watering_generated_at = NULL"
            " WHERE last_watered_date IS NULL AND next_watering_date > ?",
            (today_iso,),
        )
        db.commit()
    except Exception:
        pass

    # Backfill existing growth-log notes using keyword detection (one-time, skips already-classified rows)
    unclassified = db.execute(
        "SELECT id, notes FROM garden_photos WHERE is_fertilization IS NULL AND notes IS NOT NULL"
    ).fetchall()
    for row in unclassified:
        is_fert, ftype, _ = _detect_fertilization(row["notes"])
        db.execute(
            "UPDATE garden_photos SET is_fertilization = ?, fertilizer_type = ? WHERE id = ?",
            [is_fert, ftype, row["id"]],
        )
    db.execute("UPDATE garden_photos SET is_fertilization = 0 WHERE is_fertilization IS NULL")

    # Migrate yard_plants.notes → yard_plant_notes (one-time; skips yard_plants that already have entries)
    old_notes = db.execute(
        """
        SELECT yp.id AS yard_plant_id, yp.user_id, yp.notes, yp.created_at
        FROM yard_plants yp
        WHERE yp.notes IS NOT NULL AND yp.notes != ''
          AND NOT EXISTS (SELECT 1 FROM yard_plant_notes n WHERE n.yard_plant_id = yp.id)
        """
    ).fetchall()
    for row in old_notes:
        note_date = row["created_at"][:10] if row["created_at"] else None
        db.execute(
            "INSERT INTO yard_plant_notes (yard_plant_id, user_id, note_date, notes, created_at) VALUES (?, ?, ?, ?, ?)",
            (row["yard_plant_id"], row["user_id"], note_date, row["notes"], row["created_at"] or datetime.utcnow().isoformat(timespec="seconds")),
        )

    # Backfill fertilization_date for existing fertilization notes that have date hints in their text
    needs_date = db.execute(
        "SELECT gp.id, gp.notes, gp.photo_date, ge.planted_date"
        " FROM garden_photos gp JOIN garden_entries ge ON ge.id = gp.entry_id"
        " WHERE gp.is_fertilization = 1 AND gp.fertilization_date IS NULL AND gp.notes IS NOT NULL"
    ).fetchall()
    for row in needs_date:
        if _has_date_hint(row["notes"]):
            fert_date = _extract_fertilization_date(row["notes"], row["photo_date"], row["planted_date"])
            if fert_date:
                db.execute(
                    "UPDATE garden_photos SET fertilization_date = ? WHERE id = ?",
                    [fert_date, row["id"]],
                )

    # One-time: reset fertilization suggestions for entries where planting_method is set
    # but the suggestion was generated before planting_method was being included in the
    # prompt — so the AI was assuming seedling stage incorrectly.
    # Cutoff 2026-06-28: any suggestion generated before this date gets cleared.
    # After regeneration, generated_at >= '2026-06-28', so this becomes a no-op on repeat runs.
    try:
        db.execute(
            """UPDATE garden_entries
               SET next_fertilization_generated_at = NULL
               WHERE planting_method IS NOT NULL
                 AND planting_method != ''
                 AND next_fertilization_generated_at IS NOT NULL
                 AND next_fertilization_generated_at < '2026-06-28'"""
        )
    except Exception:
        pass

    # New tables for seasonal weather feature — must run outside the fresh-db guard
    # so they are created on existing databases too.
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS weather_geocache (
                user_id INTEGER PRIMARY KEY,
                location_str TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                display_name TEXT,
                fetched_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS weather_cache (
                user_id INTEGER NOT NULL,
                year INTEGER NOT NULL,
                data_json TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (user_id, year),
                FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
            )
        """)
        db.execute("ALTER TABLE weather_geocache ENABLE ROW LEVEL SECURITY")
        db.execute("ALTER TABLE weather_cache    ENABLE ROW LEVEL SECURITY")
    except Exception:
        pass

    db.commit()

    # Beds / containers within yard zones — outside the fresh-db guard so existing databases get them.
    # Edibles link to a bed by zone + location_name (case-insensitive), so no column on garden_entries.
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS yard_beds (
                id SERIAL PRIMARY KEY,
                zone_id INTEGER NOT NULL REFERENCES yard_zones (id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                sun_exposure TEXT,
                soil_notes TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT
            )
        """)
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_yard_beds_zone_name ON yard_beds (zone_id, lower(name))")
        db.execute("""
            CREATE TABLE IF NOT EXISTS yard_bed_notes (
                id SERIAL PRIMARY KEY,
                bed_id INTEGER NOT NULL REFERENCES yard_beds (id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                note_date TEXT,
                notes TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_yard_bed_notes_bed ON yard_bed_notes (bed_id)")
        db.execute("ALTER TABLE yard_beds      ENABLE ROW LEVEL SECURITY")
        db.execute("ALTER TABLE yard_bed_notes ENABLE ROW LEVEL SECURITY")
        db.execute("ALTER TABLE yard_beds ADD COLUMN IF NOT EXISTS bed_type TEXT")
        db.execute("ALTER TABLE yard_beds ADD COLUMN IF NOT EXISTS size TEXT")
        # Ornamentals link to a bed by id (they have no location_name to match on).
        db.execute("ALTER TABLE yard_plants ADD COLUMN IF NOT EXISTS bed_id INTEGER REFERENCES yard_beds (id) ON DELETE SET NULL")
        # When an edible was marked done, so bed notes after that date stay out of its growth log.
        db.execute("ALTER TABLE garden_entries ADD COLUMN IF NOT EXISTS done_for_season_at TEXT")
        # Backfill for plants marked done before this column existed: the latest activity-log
        # entry for that plant, else the entry's last update.
        db.execute(
            "UPDATE garden_entries ge SET done_for_season_at = COALESCE("
            " (SELECT MAX(substr(al.logged_at, 1, 10)) FROM activity_log al"
            "   WHERE al.user_id = ge.user_id AND al.action = 'garden_done_season' AND al.item_name = ge.plant_name),"
            " substr(ge.updated_at, 1, 10))"
            " WHERE ge.done_for_season = 1 AND ge.done_for_season_at IS NULL"
        )
        # Sun exposure became free text: turn the three old fixed choices into the same words.
        db.execute(
            "UPDATE yard_beds SET sun_exposure = CASE sun_exposure WHEN 'full_sun' THEN 'Full sun'"
            " WHEN 'part_sun' THEN 'Part sun' WHEN 'shade' THEN 'Shade' END"
            " WHERE sun_exposure IN ('full_sun', 'part_sun', 'shade')"
        )
        # Where in its bed an edible sits ("north end", "by the trellis").
        db.execute("ALTER TABLE garden_entries ADD COLUMN IF NOT EXISTS bed_spot TEXT")
        # How long each home-screen tip refresh took, for the admin view.
        db.execute("""
            CREATE TABLE IF NOT EXISTS garden_tips_timing (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                logged_at TEXT NOT NULL,
                forced INTEGER NOT NULL DEFAULT 0,
                streamed INTEGER NOT NULL DEFAULT 0,
                process_age_ms INTEGER,
                prep_ms INTEGER,
                ai_first_ms INTEGER,
                ai_total_ms INTEGER,
                server_ms INTEGER,
                client_first_ms INTEGER,
                client_total_ms INTEGER,
                tip_count INTEGER NOT NULL DEFAULT 0,
                error TEXT
            )
        """)
        db.execute("ALTER TABLE garden_tips_timing ENABLE ROW LEVEL SECURITY")
        # Tokens used by every Claude call, for the admin AI-cost view.
        db.execute("""
            CREATE TABLE IF NOT EXISTS ai_usage_log (
                id SERIAL PRIMARY KEY,
                user_id INTEGER REFERENCES users (id) ON DELETE SET NULL,
                feature TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                logged_at TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_ai_usage_logged_at ON ai_usage_log (logged_at)")
        db.execute("ALTER TABLE ai_usage_log ENABLE ROW LEVEL SECURITY")
        # One-time password reset links. Only a hash of the token is stored.
        db.execute("""
            CREATE TABLE IF NOT EXISTS password_resets (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                used_at TEXT
            )
        """)
        db.execute("ALTER TABLE password_resets ENABLE ROW LEVEL SECURITY")
        # Questions and data requests sent from the privacy page.
        db.execute("""
            CREATE TABLE IF NOT EXISTS privacy_requests (
                id SERIAL PRIMARY KEY,
                user_id INTEGER REFERENCES users (id) ON DELETE SET NULL,
                username TEXT,
                contact_email TEXT,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                emailed INTEGER NOT NULL DEFAULT 0,
                ip_hash TEXT
            )
        """)
        db.execute("ALTER TABLE privacy_requests ENABLE ROW LEVEL SECURITY")
        # Bug reports and ideas sent from the feedback page.
        db.execute("""
            CREATE TABLE IF NOT EXISTS feedback_reports (
                id SERIAL PRIMARY KEY,
                user_id INTEGER REFERENCES users (id) ON DELETE SET NULL,
                username TEXT,
                contact_email TEXT,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                page TEXT,
                device TEXT,
                screenshot_path TEXT,
                error_id INTEGER,
                created_at TEXT NOT NULL,
                emailed INTEGER NOT NULL DEFAULT 0
            )
        """)
        db.execute("ALTER TABLE feedback_reports ENABLE ROW LEVEL SECURITY")
        _confirm_existing_locations(db)
        # auto_created = the bed row was made from an edible's location name, not added on purpose.
        # Only those are removed automatically once they are empty and have no details.
        has_flag = db.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = 'public'"
            " AND table_name = 'yard_beds' AND column_name = 'auto_created'"
        ).fetchone()
        if not has_flag:
            db.execute("ALTER TABLE yard_beds ADD COLUMN auto_created INTEGER NOT NULL DEFAULT 0")
            # One-time backfill for beds that predate the flag: beds someone added, edited or wrote
            # a note on were logged under their name; everything else came from a location name.
            db.execute(
                "UPDATE yard_beds b SET auto_created = 1 FROM yard_zones z WHERE z.id = b.zone_id"
                " AND NOT EXISTS (SELECT 1 FROM activity_log al WHERE"
                "   (al.action = 'bed_added' AND al.item_name = b.name || ' (' || z.name || ')')"
                "   OR (al.action IN ('bed_updated', 'bed_note_added') AND al.item_name = b.name))"
            )
        db.commit()
    except Exception:
        db.rollback()

    for category in DEFAULT_CATEGORIES:
        db.execute(
            "INSERT INTO categories (name, is_default) VALUES (?, 1) ON CONFLICT (name) DO NOTHING",
            (category,),
        )
    db.commit()


_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id SERIAL PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS plants (
        id SERIAL PRIMARY KEY,
        user_id INTEGER,
        name TEXT NOT NULL,
        scientific_name TEXT,
        lookup_query TEXT,
        source_type TEXT NOT NULL DEFAULT 'world',
        source_note TEXT,
        image_path TEXT,
        label_photo_path TEXT,
        image_url TEXT,
        size_info TEXT,
        flowering_schedule TEXT,
        sun_exposure TEXT,
        lifecycle TEXT,
        lookup_status TEXT,
        notes TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS categories (
        id SERIAL PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        is_default INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS plant_categories (
        plant_id INTEGER NOT NULL,
        category_id INTEGER NOT NULL,
        PRIMARY KEY (plant_id, category_id),
        FOREIGN KEY (plant_id) REFERENCES plants (id) ON DELETE CASCADE,
        FOREIGN KEY (category_id) REFERENCES categories (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS yard_zones (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        description TEXT,
        reference_image_path TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS yard_plants (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL,
        zone_id INTEGER NOT NULL,
        plant_name TEXT NOT NULL,
        scientific_name TEXT,
        lookup_query TEXT,
        image_path TEXT,
        location_x REAL NOT NULL DEFAULT 50,
        location_y REAL NOT NULL DEFAULT 50,
        size_info TEXT,
        watering_needs TEXT,
        sun_needs TEXT,
        flowering_schedule TEXT,
        lifecycle TEXT,
        spreads TEXT,
        notes TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
        FOREIGN KEY (zone_id) REFERENCES yard_zones (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS garden_entries (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL,
        plant_name TEXT NOT NULL,
        variety TEXT,
        location_type TEXT,
        location_name TEXT,
        planted_date TEXT,
        notes TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS garden_photos (
        id SERIAL PRIMARY KEY,
        entry_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        image_path TEXT,
        photo_date TEXT,
        notes TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (entry_id) REFERENCES garden_entries (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tags (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        color TEXT NOT NULL DEFAULT '#5B8A5F',
        UNIQUE (user_id, name),
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS plant_tags (
        plant_id INTEGER NOT NULL,
        tag_id INTEGER NOT NULL,
        PRIMARY KEY (plant_id, tag_id),
        FOREIGN KEY (plant_id) REFERENCES plants (id) ON DELETE CASCADE,
        FOREIGN KEY (tag_id) REFERENCES tags (id) ON DELETE CASCADE
    )
    """,
    # Indexes — safe to re-run, all use IF NOT EXISTS
    "CREATE INDEX IF NOT EXISTS idx_plants_user_id      ON plants(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_plants_user_name    ON plants(user_id, name)",
    "CREATE INDEX IF NOT EXISTS idx_yard_zones_user_id  ON yard_zones(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_yard_plants_user_id ON yard_plants(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_yard_plants_zone_id ON yard_plants(zone_id)",
    "CREATE INDEX IF NOT EXISTS idx_garden_entries_user ON garden_entries(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_garden_photos_entry ON garden_photos(entry_id)",
    "CREATE INDEX IF NOT EXISTS idx_plant_cats_plant    ON plant_categories(plant_id)",
    "CREATE INDEX IF NOT EXISTS idx_tags_user_id        ON tags(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_plant_tags_plant_id ON plant_tags(plant_id)",
    "CREATE INDEX IF NOT EXISTS idx_plant_tags_tag_id   ON plant_tags(tag_id)",
    """
    CREATE TABLE IF NOT EXISTS service_cache (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS login_log (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL,
        logged_in_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS perenual_log (
        id SERIAL PRIMARY KEY,
        query TEXT NOT NULL,
        result_count INTEGER NOT NULL DEFAULT 0,
        logged_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS activity_log (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL,
        action TEXT NOT NULL,
        item_name TEXT,
        logged_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_activity_log_user ON activity_log(user_id)",
    """
    CREATE TABLE IF NOT EXISTS garden_shares (
        id SERIAL PRIMARY KEY,
        user_a_id INTEGER NOT NULL,
        user_b_id INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (user_a_id) REFERENCES users (id) ON DELETE CASCADE,
        FOREIGN KEY (user_b_id) REFERENCES users (id) ON DELETE CASCADE,
        UNIQUE (user_a_id, user_b_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_garden_shares_a ON garden_shares(user_a_id)",
    "CREATE INDEX IF NOT EXISTS idx_garden_shares_b ON garden_shares(user_b_id)",
    """
    CREATE TABLE IF NOT EXISTS chat_error_log (
        id SERIAL PRIMARY KEY,
        user_id INTEGER,
        username TEXT,
        user_message TEXT,
        error_type TEXT NOT NULL,
        error_detail TEXT,
        logged_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE SET NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chat_error_log_at ON chat_error_log(logged_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS ai_chat_log (
        id SERIAL PRIMARY KEY,
        user_id INTEGER,
        username TEXT,
        context TEXT NOT NULL,
        plant_name TEXT,
        user_message TEXT NOT NULL,
        logged_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ai_chat_log_at ON ai_chat_log(logged_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS app_error_log (
        id SERIAL PRIMARY KEY,
        path TEXT,
        method TEXT,
        user_id INTEGER,
        username TEXT,
        error_type TEXT,
        error_detail TEXT,
        logged_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_app_error_log_at ON app_error_log(logged_at DESC)",
    # --- Indexes for common hot-path queries ---
    "CREATE INDEX IF NOT EXISTS idx_garden_entries_user_id   ON garden_entries(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_garden_entries_user_date ON garden_entries(user_id, planted_date DESC NULLS LAST)",
    "CREATE INDEX IF NOT EXISTS idx_garden_photos_entry_id   ON garden_photos(entry_id)",
    "CREATE INDEX IF NOT EXISTS idx_garden_photos_entry_date ON garden_photos(entry_id, photo_date DESC NULLS LAST)",
    "CREATE INDEX IF NOT EXISTS idx_garden_photos_entry_fert ON garden_photos(entry_id, is_fertilization)",
    # Filter columns used in ideas_index and yard search
    "CREATE INDEX IF NOT EXISTS idx_plants_sun_exposure    ON plants(user_id, sun_exposure)",
    "CREATE INDEX IF NOT EXISTS idx_plants_lifecycle       ON plants(user_id, lifecycle)",
    "CREATE INDEX IF NOT EXISTS idx_plants_evergreen       ON plants(user_id, evergreen_status)",
    "CREATE INDEX IF NOT EXISTS idx_plants_form            ON plants(user_id, plant_form)",
    "CREATE INDEX IF NOT EXISTS idx_plants_height          ON plants(user_id, height_category)",
    "CREATE INDEX IF NOT EXISTS idx_plants_created_at      ON plants(user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_plant_cats_cat_plant   ON plant_categories(category_id, plant_id)",
    # Fertilization + watering alert queries (dashboard)
    "CREATE INDEX IF NOT EXISTS idx_plants_user_next_fert    ON plants(user_id, next_fertilization_date)",
    "CREATE INDEX IF NOT EXISTS idx_plants_user_next_water   ON plants(user_id, next_watering_date)",
    "CREATE INDEX IF NOT EXISTS idx_garden_entries_zone_id   ON garden_entries(zone_id)",
    "CREATE INDEX IF NOT EXISTS idx_garden_entries_next_fert ON garden_entries(user_id, next_fertilization_date)",
    "CREATE INDEX IF NOT EXISTS idx_garden_entries_next_water ON garden_entries(user_id, next_watering_date)",
    # --- API usage tracking (rate limiting + daily spending caps) ---
    """
    CREATE TABLE IF NOT EXISTS api_usage (
        id           SERIAL PRIMARY KEY,
        user_id      INTEGER NOT NULL,
        date         TEXT NOT NULL,
        feature      TEXT NOT NULL,
        count        INTEGER NOT NULL DEFAULT 0,
        last_used_at TEXT,
        UNIQUE (user_id, date, feature),
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_api_usage_user_date ON api_usage(user_id, date)",
    """
    CREATE TABLE IF NOT EXISTS yard_plant_notes (
        id SERIAL PRIMARY KEY,
        yard_plant_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        note_date TEXT,
        notes TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (yard_plant_id) REFERENCES yard_plants (id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_yard_plant_notes_yp ON yard_plant_notes(yard_plant_id)",
    """
    CREATE TABLE IF NOT EXISTS plant_notes (
        id SERIAL PRIMARY KEY,
        plant_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        note_date TEXT,
        notes TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (plant_id) REFERENCES plants (id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_plant_notes_plant ON plant_notes(plant_id)",
    # Enable Row Level Security on all tables.
    # The app connects as the postgres superuser which bypasses RLS, so this has
    # no effect on the app. It does block Supabase's anon/authenticated REST API
    # roles from reading data without explicit policies — which is what we want.
    "ALTER TABLE users              ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE plants             ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE categories         ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE plant_categories   ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE yard_zones         ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE yard_plants        ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE garden_entries     ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE garden_photos      ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE tags               ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE plant_tags         ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE service_cache      ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE login_log          ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE perenual_log       ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE activity_log       ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE garden_shares      ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE chat_error_log     ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE ai_chat_log        ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE app_error_log      ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE api_usage          ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE yard_plant_notes   ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE plant_notes        ENABLE ROW LEVEL SECURITY",
    """
    CREATE TABLE IF NOT EXISTS weather_geocache (
        user_id INTEGER PRIMARY KEY,
        location_str TEXT NOT NULL,
        lat REAL NOT NULL,
        lon REAL NOT NULL,
        display_name TEXT,
        fetched_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS weather_cache (
        user_id INTEGER NOT NULL,
        year INTEGER NOT NULL,
        data_json TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (user_id, year),
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    "ALTER TABLE weather_geocache ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE weather_cache    ENABLE ROW LEVEL SECURITY",
    # Normalise any sun_exposure values that were stored as raw API strings
    # (e.g. "Part Sun", "Partial Shade", "Full Sun") instead of the canonical
    # "part-sun" / "full-sun" / "shade" values the filter UI expects.
    # The WHERE clause skips already-normalised rows so this is a safe no-op on repeat runs.
    """
    UPDATE plants
    SET sun_exposure = CASE
        WHEN LOWER(sun_exposure) LIKE '%full%' AND LOWER(sun_exposure) LIKE '%sun%' THEN 'full-sun'
        WHEN LOWER(sun_exposure) LIKE '%part%' THEN 'part-sun'
        WHEN LOWER(sun_exposure) LIKE '%shade%' THEN 'shade'
        ELSE NULL
    END
    WHERE sun_exposure IS NOT NULL
      AND sun_exposure NOT IN ('full-sun', 'part-sun', 'shade')
    """,
]


def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _compress_image(stream, max_px: int = 1400, quality: int = 82) -> tuple:
    """Return (compressed_bytes, content_type). Falls back to raw stream on error."""
    try:
        from PIL import Image, ExifTags
        import io
        stream.seek(0)
        img = Image.open(stream)
        # Auto-rotate based on EXIF orientation
        try:
            exif = img._getexif()
            if exif:
                orient_key = next((k for k, v in ExifTags.TAGS.items() if v == "Orientation"), None)
                if orient_key and orient_key in exif:
                    orient = exif[orient_key]
                    rotations = {3: 180, 6: 270, 8: 90}
                    if orient in rotations:
                        img = img.rotate(rotations[orient], expand=True)
        except Exception:
            pass
        # Resize if needed
        w, h = img.size
        if w > max_px or h > max_px:
            ratio = min(max_px / w, max_px / h)
            img = img.resize((round(w * ratio), round(h * ratio)), Image.LANCZOS)
        # Convert to RGB for JPEG output (handles PNG/RGBA etc.)
        if img.mode != "RGB":
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        stream.seek(0)
        return stream.read(), None


def save_upload(file_storage, upload_folder: str, user_id: int, kind: str):
    if file_storage is None or not file_storage.filename:
        return ""
    filename = secure_filename(file_storage.filename)
    if not filename or not allowed_file(filename):
        return ""

    data, content_type = _compress_image(file_storage.stream)
    ext = "jpg" if content_type == "image/jpeg" else filename.rsplit(".", 1)[1].lower()
    unique_name = f"{user_id}/{kind}/{uuid.uuid4().hex}.{ext}"

    supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    supabase_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    bucket = os.environ.get("SUPABASE_STORAGE_BUCKET", "")

    if supabase_url and supabase_key and bucket:
        resp = requests.post(
            f"{supabase_url}/storage/v1/object/{bucket}/{unique_name}",
            headers={
                "Authorization": f"Bearer {supabase_key}",
                "Content-Type": content_type or "image/jpeg",
            },
            data=data,
            timeout=15,
        )
        if resp.status_code in (200, 201):
            return f"{supabase_url}/storage/v1/object/public/{bucket}/{unique_name}"

    # Local fallback
    unique_name_flat = unique_name.replace("/", "_")
    destination = Path(upload_folder) / unique_name_flat
    destination.write_bytes(data)
    return unique_name_flat


def login_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if g.get("user") is None:
            return redirect(url_for("login"))
        return view(**kwargs)

    return wrapped_view


def ensure_column(db, table_name: str, column_name: str, column_spec: str):
    exists = db.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = ? AND column_name = ?",
        (table_name, column_name),
    ).fetchone()
    if exists is None:
        db.execute(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_spec}")


def _ensure_columns_batch(db, specs):
    """Check all (table, column) pairs in one information_schema query; ALTER only for missing ones."""
    tables = list({t for t, _, _ in specs})
    ph = "({})".format(",".join(["?"] * len(tables)))
    # table_schema = 'public' prevents Supabase's auth.users etc. from
    # shadowing our public-schema tables in the existence check.
    rows = db.execute(
        f"SELECT table_name, column_name FROM information_schema.columns"
        f" WHERE table_schema = 'public' AND table_name IN {ph}",
        tables,
    ).fetchall()
    existing = {(r["table_name"], r["column_name"]) for r in rows}
    for table, col, spec in specs:
        if (table, col) not in existing:
            db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {spec}")


# (keyword_fragment, display_type) — first match wins; None type means extract via AI or use "fertilizer"
_FERTILIZER_TERMS = [
    ("worm cast", "worm castings"),
    ("wormcast", "worm castings"),
    ("vermicast", "worm castings"),
    ("vermicompost", "vermicompost"),
    ("bone meal", "bone meal"),
    ("bonemeal", "bone meal"),
    ("blood meal", "blood meal"),
    ("bloodmeal", "blood meal"),
    ("fish emulsion", "fish emulsion"),
    ("fish meal", "fish meal"),
    ("fishmeal", "fish meal"),
    ("kelp meal", "kelp meal"),
    ("kelp extract", "kelp extract"),
    ("seaweed extract", "seaweed extract"),
    ("seaweed fertiliz", "seaweed fertilizer"),
    ("compost tea", "compost tea"),
    ("chicken pellet", "chicken pellets"),
    ("chicken manure", "chicken manure"),
    ("cow manure", "cow manure"),
    ("horse manure", "horse manure"),
    ("rabbit manure", "rabbit manure"),
    ("bat guano", "bat guano"),
    ("seabird guano", "seabird guano"),
    ("guano", "guano"),
    ("miracle-gro", "Miracle-Gro"),
    ("miracle gro", "Miracle-Gro"),
    ("growmore", "Growmore"),
    ("tomato feed", "tomato feed"),
    ("tomato fertiliz", "tomato fertilizer"),
    ("liquid seaweed", "liquid seaweed"),
    ("seaweed", "seaweed"),
    ("manure", "manure"),
    ("epsom salt", "Epsom salt"),
    ("rock dust", "rock dust"),
    ("greensand", "greensand"),
    ("slow-release", "slow-release fertilizer"),
    ("slow release", "slow-release fertilizer"),
    ("granular fertiliz", "granular fertilizer"),
    ("granular feed", "granular feed"),
    ("liquid feed", "liquid feed"),
    ("liquid fertiliz", "liquid fertilizer"),
    ("liquid fertilis", "liquid fertilizer"),
    ("plant food", "plant food"),
    ("organic feed", "organic feed"),
    ("organic fertiliz", "organic fertilizer"),
    ("organic fertilis", "organic fertilizer"),
    ("fertilis", None),
    ("fertiliz", None),
    ("npk", None),
]


import re as _re

# Matches note text that hints at a specific date other than when the note was written
_DATE_HINT_RE = _re.compile(
    r'\b(when|at|upon|during)\s+plant'
    r'|\byesterday\b'
    r'|\blast\s+(week|month|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b'
    r'|\b\d+\s+days?\s+ago\b'
    r'|\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b'
    r'|\b(january|february|march|april|may|june|july|august|september|october|november|december'
    r'|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)\s+\d{1,2}\b'
    r'|\b\d{1,2}/\d{1,2}\b',
    _re.IGNORECASE,
)

_ISO_DATE_RE = _re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _pretend_date():
    """An admin's test date (Settings → Pretend date), or None. Only the admin's own requests use it."""
    try:
        me = g.get("real_admin") or g.get("user")
        if me and me.get("is_admin"):
            d = (me.get("pretend_date") or "").strip()
            if _ISO_DATE_RE.match(d):
                return d
    except (RuntimeError, KeyError):
        pass
    return None


def _local_today() -> str:
    """Return the user's local date as YYYY-MM-DD from the browser cookie, falling back to UTC.
    An admin testing with a pretend date gets that date instead."""
    pretend = _pretend_date()
    if pretend:
        return pretend
    try:
        local_date = request.cookies.get('gp_local_date', '').strip()
        if local_date and _ISO_DATE_RE.match(local_date):
            return local_date
        from flask import current_app
        fixed = current_app.config.get("FIXED_TODAY")   # tests only: keeps the suite off the real calendar
        if fixed:
            return fixed
    except RuntimeError:
        pass
    return datetime.utcnow().date().isoformat()


def _local_date_plus(days: int) -> str:
    """Return local today + `days` as YYYY-MM-DD."""
    return (date.fromisoformat(_local_today()) + timedelta(days=days)).isoformat()


# Matches growth-log phrases that indicate a replanting / reseeding event.
_REPLANT_RE = _re.compile(
    r'\b(re[-\s]?seed(?:ed|ing)?|re[-\s]?sow(?:ed|ing)?|re[-\s]?plant(?:ed|ing)?'
    r'|transplant(?:ed|ing)?|germinate[ds]?|new\s+seedling[s]?|new\s+plant[s]?'
    r'|direct\s+sow(?:ed|n)?|sow(?:ed|n)\s+seed[s]?)\b',
    _re.IGNORECASE,
)


def _has_date_hint(note_text):
    return bool(note_text and _DATE_HINT_RE.search(note_text))


def _extract_establishment_date(growth_notes):
    """Return the most recent photo_date from growth notes that mention a replanting/reseeding event.

    Used to give the fertilization advisor the effective age of the *current* plants
    when the original planted_date no longer reflects reality (e.g. crop bolted, reseeded).
    """
    for photo_date, notes in reversed(list(growth_notes)):
        if photo_date and notes and _REPLANT_RE.search(notes):
            return photo_date
    return None


def _detect_fertilization(note_text):
    """Keyword-based detection. Returns (is_fert 0/1, fert_type or None, fert_date None).
    Date is always None here — resolved separately when text contains a date hint."""
    if not note_text:
        return (0, None, None)
    lower = note_text.lower()
    for keyword, ftype in _FERTILIZER_TERMS:
        if keyword in lower:
            return (1, ftype, None)
    return (0, None, None)


def _extract_fertilization_date(note_text, photo_date, planted_date):
    """Ask Haiku to resolve the actual fertilization date from note text.
    Returns YYYY-MM-DD string or None (caller falls back to photo_date)."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key or not note_text:
        return None
    try:
        import anthropic as _anthropic
        ctx_parts = []
        if photo_date:
            ctx_parts.append(f"note written: {photo_date}")
        if planted_date:
            ctx_parts.append(f"plant planted: {planted_date}")
        ctx = "; ".join(ctx_parts)
        client = _metered_client(api_key=api_key)
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=15,
            system=(
                "Return ONLY the date fertilizer was actually applied, as YYYY-MM-DD. "
                "Use the context to resolve phrases like 'when planting' or 'yesterday'. "
                "Return null if the date cannot be determined."
            ),
            messages=[{"role": "user", "content": f"Context: {ctx}\nNote: {note_text[:400]}"}],
        )
        result = resp.content[0].text.strip().strip('"').strip("'")
        return result if _ISO_DATE_RE.match(result) else None
    except Exception:
        return None


def _ai_detect_fertilization(note_text, photo_date=None, planted_date=None):
    """Claude Haiku fallback for notes that don't match the keyword list.
    Returns (is_fert 0/1, fert_type or None, fert_date or None)."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key or not note_text:
        return (0, None, None)
    try:
        import anthropic as _anthropic
        import json as _json
        ctx_parts = []
        if photo_date:
            ctx_parts.append(f"note written: {photo_date}")
        if planted_date:
            ctx_parts.append(f"plant planted: {planted_date}")
        ctx = "; ".join(ctx_parts)
        client = _metered_client(api_key=api_key)
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=80,
            system=(
                "Classify garden notes. Reply ONLY with JSON, no prose. "
                "Return {\"f\":true,\"t\":\"type\",\"d\":\"YYYY-MM-DD\"} if a fertilizer/amendment "
                "was applied (worm castings, bone/blood meal, manure, compost tea, kelp, seaweed, "
                "plant food, pellets, liquid feed, etc.). Return {\"f\":false} otherwise. "
                "\"t\": short fertilizer name (1-4 words). "
                "\"d\": actual application date — use context to resolve 'when planting', 'yesterday' etc; "
                "omit if date is unclear. "
                f"Context: {ctx}"
            ),
            messages=[{"role": "user", "content": note_text[:400]}],
        )
        data = _json.loads(resp.content[0].text.strip())
        if data.get("f"):
            d = data.get("d")
            fert_date = d if (d and _ISO_DATE_RE.match(str(d))) else None
            return (1, data.get("t") or None, fert_date)
        return (0, None, None)
    except Exception:
        return (0, None, None)


def _plant_name_root(name):
    """Canonical form of a plant name for plural/singular dedup.

    Handles the most common English plural patterns so that e.g.
    'Strawberries' (user-entered) doesn't appear alongside 'Strawberry'
    (static list), and varieties from 'Strawberries' are merged into
    the 'Strawberry' bucket.
    """
    w = name.strip().lower()
    parts = w.rsplit(' ', 1)
    last = parts[-1]
    if last.endswith('ies') and len(last) > 4:
        last = last[:-3] + 'y'       # strawberries → strawberry
    elif last.endswith('oes') and len(last) > 3:
        last = last[:-2]             # tomatoes → tomato, potatoes → potato
    elif last.endswith('s') and not last.endswith('ss') and len(last) > 3:
        last = last[:-1]             # beans → bean, peppers → pepper
    return (parts[0] + ' ' + last) if len(parts) == 2 else last


def _build_plant_autocomplete_data(db, user_ids):
    """Return (plant_names, plant_varieties) merging static PLANT_SUGGESTIONS with user's own entries."""
    ph = "({})".format(",".join("?" * len(user_ids)))
    id_args = list(user_ids)
    rows = db.execute(
        f"SELECT DISTINCT plant_name, variety FROM garden_entries WHERE user_id IN {ph}",
        id_args,
    ).fetchall()

    # Collect user's own plant names and varieties
    user_data: dict = {}
    for row in rows:
        pn = (row["plant_name"] or "").strip()
        if not pn:
            continue
        variety = (row["variety"] or "").strip()
        key = pn.lower()
        if key not in user_data:
            user_data[key] = {"display": pn, "varieties": set()}
        if variety:
            user_data[key]["varieties"].add(variety)

    # Merge plant names: static list + user-only names with no matching static entry
    # (exact lowercase match OR matching root handles plural/singular variants)
    static_keys = {n.lower() for n in PLANT_SUGGESTIONS}
    static_roots = {_plant_name_root(n) for n in PLANT_SUGGESTIONS}
    extra_names = [
        v["display"] for k, v in user_data.items()
        if k not in static_keys and _plant_name_root(k) not in static_roots
    ]
    all_names = sorted(list(PLANT_SUGGESTIONS.keys()) + extra_names, key=str.lower)

    # Build varieties dict: lowercase static plant name -> list
    varieties: dict = {}
    for name, vars_list in PLANT_SUGGESTIONS.items():
        varieties[name.lower()] = list(vars_list)

    # Root → static key mapping, for merging varieties from plural/singular user entries
    static_root_to_key = {_plant_name_root(n): n.lower() for n in PLANT_SUGGESTIONS}

    # Merge user-recorded varieties, deduplicating by root match
    for key, data in user_data.items():
        if not data["varieties"]:
            continue
        if key in varieties:
            target_key = key
        else:
            target_key = static_root_to_key.get(_plant_name_root(key), key)
        if target_key in varieties:
            existing_lower = {v.lower() for v in varieties[target_key]}
            for v in sorted(data["varieties"]):
                if v.lower() not in existing_lower:
                    varieties[target_key].append(v)
                    existing_lower.add(v.lower())
        else:
            varieties[target_key] = sorted(data["varieties"])

    return all_names, varieties


def _feature_fertilization(user):
    """Returns True if the user has opted in to fertilization tracking."""
    return bool((user or {}).get("fertilization_tracking"))


def _feature_watering(user):
    """Feature flag: watering tracker. Early-access only."""
    return (user or {}).get("username") in {"holval@gmail.com"}


def _location_from_vercel_headers():
    """Build a human-readable location string from Vercel's IP geo headers.

    Returns a string like "Seattle, WA" or "London, GB", or None when the
    headers are absent (local dev, non-Vercel host, or VPN with no geo data).
    """
    from urllib.parse import unquote
    city    = request.headers.get("X-Vercel-IP-City", "").strip()
    region  = request.headers.get("X-Vercel-IP-Country-Region", "").strip()
    country = request.headers.get("X-Vercel-IP-Country", "").strip()
    city = unquote(city)
    if not city and not region:
        return None
    parts = [p for p in [city, region or country] if p]
    return ", ".join(parts) or None


def _feature_home_assistant(user):
    """Home-screen garden assistant — available to all users."""
    return True


def _feature_garden_zones(user):
    """Edible garden entries can be assigned to yard zones."""
    return True


# Per-feature daily limits and minimum seconds between consecutive calls.
_API_LIMITS = {
    "chat":          {"daily": 40, "burst_secs": 3},
    "fertilization": {"daily": 100, "burst_secs": 0},  # cache already throttles; 100/day covers large gardens
    "watering":      {"daily": 100, "burst_secs": 0},
}


def _check_api_rate(db, user_id, feature):
    """Check rate + daily cap for a user/feature. Returns (allowed: bool, reason: str|None).

    Allowed → also increments the counter and updates last_used_at.
    Denied  → counter is NOT incremented so the limit isn't consumed on rejection.
    """
    cfg = _API_LIMITS.get(feature, {"daily": 20, "burst_secs": 5})
    today = datetime.utcnow().strftime("%Y-%m-%d")
    now_iso = datetime.utcnow().isoformat(timespec="seconds")

    row = db.execute(
        "SELECT count, last_used_at FROM api_usage WHERE user_id = ? AND date = ? AND feature = ?",
        (user_id, today, feature),
    ).fetchone()

    count = row["count"] if row else 0
    last_used_at = row["last_used_at"] if row else None

    # Burst check
    burst = cfg["burst_secs"]
    if burst and last_used_at:
        try:
            elapsed = (datetime.utcnow() - datetime.fromisoformat(last_used_at)).total_seconds()
            if elapsed < burst:
                return False, f"Please wait a moment before sending another message."
        except Exception:
            pass

    # Daily cap
    if count >= cfg["daily"]:
        return False, f"Daily limit reached for this feature ({cfg['daily']}/day). Try again tomorrow."

    # Allowed — upsert the counter
    db.execute(
        "INSERT INTO api_usage (user_id, date, feature, count, last_used_at) VALUES (?, ?, ?, 1, ?) "
        "ON CONFLICT (user_id, date, feature) DO UPDATE SET count = api_usage.count + 1, last_used_at = EXCLUDED.last_used_at",
        (user_id, today, feature, now_iso),
    )
    db.commit()
    return True, None


def _weather_geocode(db, user_id, location_str):
    """Return (lat, lon, display_name) for location_str, using DB cache. Returns None on failure."""
    import urllib.request as _ur, json as _json, urllib.parse as _up
    if not location_str:
        return None
    cached = db.execute(
        "SELECT lat, lon, display_name FROM weather_geocache WHERE user_id = ? AND location_str = ?",
        (user_id, location_str),
    ).fetchone()
    if cached:
        return cached["lat"], cached["lon"], cached["display_name"]
    url = "https://geocoding-api.open-meteo.com/v1/search?" + _up.urlencode(
        {"name": location_str, "count": 1, "format": "json"}
    )
    try:
        with _ur.urlopen(url, timeout=8) as resp:
            data = _json.loads(resp.read())
        results = data.get("results") or []
        if not results:
            return None
        r = results[0]
        lat, lon = r["latitude"], r["longitude"]
        parts = [r.get("name", location_str)]
        if r.get("admin1"):
            parts.append(r["admin1"])
        if r.get("country_code"):
            parts.append(r["country_code"])
        display_name = ", ".join(parts)
    except Exception:
        return None
    db.execute(
        "INSERT INTO weather_geocache (user_id, location_str, lat, lon, display_name, fetched_at)"
        " VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (user_id) DO UPDATE SET location_str=EXCLUDED.location_str,"
        " lat=EXCLUDED.lat, lon=EXCLUDED.lon, display_name=EXCLUDED.display_name,"
        " fetched_at=EXCLUDED.fetched_at",
        (user_id, location_str, lat, lon, display_name,
         datetime.utcnow().isoformat(timespec="seconds")),
    )
    db.commit()
    return lat, lon, display_name


def _weather_summarise_year(daily, year):
    """Compute per-month averages and frost dates from an Open-Meteo daily dict for one year."""
    from datetime import date as _date
    months = {m: {"highs": [], "lows": [], "rain": 0.0} for m in range(1, 13)}
    last_spring_frost = None
    first_fall_frost = None
    for t, hi, lo, pr in zip(
        daily["time"],
        daily["temperature_2m_max"],
        daily["temperature_2m_min"],
        daily["precipitation_sum"],
    ):
        mo = int(t[5:7])
        if hi is not None:
            months[mo]["highs"].append(hi)
        if lo is not None:
            months[mo]["lows"].append(lo)
        if pr is not None:
            months[mo]["rain"] += pr
        if lo is not None and lo <= 32.0:
            if mo <= 6:
                if last_spring_frost is None or t > last_spring_frost:
                    last_spring_frost = t
            else:
                if first_fall_frost is None or t < first_fall_frost:
                    first_fall_frost = t
    monthly = []
    for m in range(1, 13):
        h, l = months[m]["highs"], months[m]["lows"]
        monthly.append({
            "month": m,
            "avg_high": round(sum(h) / len(h), 1) if h else None,
            "avg_low": round(sum(l) / len(l), 1) if l else None,
            "total_rain": round(months[m]["rain"], 2),
        })
    return {
        "year": year,
        "months": monthly,
        "frost": {"last_spring": last_spring_frost, "first_fall": first_fall_frost},
    }


def _weather_fetch_years(lat, lon, years):
    """Fetch daily data from Open-Meteo archive for the given years in one call.
    Returns {year: summary_dict}."""
    import urllib.request as _ur, json as _json, urllib.parse as _up
    from datetime import date as _date, timedelta as _td
    if not years:
        return {}
    start_year, end_year = min(years), max(years)
    yesterday = (_date.today() - _td(days=2)).isoformat()
    end = min(f"{end_year}-12-31", yesterday)
    params = _up.urlencode({
        "latitude": lat,
        "longitude": lon,
        "start_date": f"{start_year}-01-01",
        "end_date": end,
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum",
        "temperature_unit": "fahrenheit",
        "precipitation_unit": "inch",
        "timezone": "auto",
    })
    try:
        with _ur.urlopen(
            f"https://archive-api.open-meteo.com/v1/archive?{params}", timeout=20
        ) as resp:
            data = _json.loads(resp.read())
    except Exception:
        return {}
    daily_all = data.get("daily", {})
    if not daily_all or not daily_all.get("time"):
        return {}
    by_year = {y: {"time": [], "temperature_2m_max": [], "temperature_2m_min": [], "precipitation_sum": []}
               for y in years}
    for i, t in enumerate(daily_all["time"]):
        y = int(t[:4])
        if y in by_year:
            by_year[y]["time"].append(t)
            by_year[y]["temperature_2m_max"].append(daily_all["temperature_2m_max"][i])
            by_year[y]["temperature_2m_min"].append(daily_all["temperature_2m_min"][i])
            by_year[y]["precipitation_sum"].append(daily_all["precipitation_sum"][i])
    return {y: _weather_summarise_year(by_year[y], y) for y in years if by_year[y]["time"]}


def _weather_payload(db, user_id, location_str, year=None):
    """Fetch and return weather data dict. Returns {"error": reason} on failure.
    With year, the season shown is that year (a past year is shown in full)."""
    import json as _json
    from datetime import date as _date

    if not location_str:
        return {"error": "no_location"}
    geo = _weather_geocode(db, user_id, location_str)
    if not geo:
        return {"error": "geocode_failed"}
    lat, lon, display_name = geo

    real_year = _date.today().year
    current_year = year if year and year < real_year else real_year
    last_year = current_year - 1
    avg_start = current_year - 10
    avg_end = current_year - 1
    all_years = list(range(avg_start, current_year + 1))

    cached = {}
    now_iso = datetime.utcnow().isoformat(timespec="seconds")
    for row in db.execute(
        f"SELECT year, data_json, fetched_at FROM weather_cache"
        f" WHERE user_id = ? AND year IN ({','.join(['?']*len(all_years))})",
        [user_id] + all_years,
    ).fetchall():
        try:
            max_age_h = 24 * 2 if row["year"] == real_year else 24 * 30
            age_h = (datetime.utcnow() - datetime.fromisoformat(row["fetched_at"])).total_seconds() / 3600
            if age_h < max_age_h:
                cached[row["year"]] = _json.loads(row["data_json"])
        except Exception:
            pass

    years_to_fetch = [y for y in all_years if y not in cached]
    if years_to_fetch:
        fetched = _weather_fetch_years(lat, lon, years_to_fetch)
        for y, summary in fetched.items():
            cached[y] = summary
            db.execute(
                "INSERT INTO weather_cache (user_id, year, data_json, fetched_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT (user_id, year) DO UPDATE SET"
                " data_json=EXCLUDED.data_json, fetched_at=EXCLUDED.fetched_at",
                (user_id, y, _json.dumps(summary), now_iso),
            )
        db.commit()

    if not cached:
        return {"error": "fetch_failed"}

    avg_years = [y for y in range(avg_start, avg_end + 1) if y in cached]
    ten_year_avg = []
    for m in range(1, 13):
        highs = [cached[y]["months"][m - 1]["avg_high"] for y in avg_years
                 if cached[y]["months"][m - 1]["avg_high"] is not None]
        lows  = [cached[y]["months"][m - 1]["avg_low"]  for y in avg_years
                 if cached[y]["months"][m - 1]["avg_low"]  is not None]
        rains = [cached[y]["months"][m - 1]["total_rain"] for y in avg_years
                 if cached[y]["months"][m - 1]["total_rain"] is not None]
        ten_year_avg.append({
            "month": m,
            "avg_high":   round(sum(highs) / len(highs), 1) if highs else None,
            "avg_low":    round(sum(lows)  / len(lows),  1) if lows  else None,
            "total_rain": round(sum(rains) / len(rains), 2) if rains else None,
        })

    frost_years = sorted(
        [y for y in range(last_year - 4, current_year + 1) if y in cached],
        reverse=True,
    )
    frost_table = [
        {
            "year": y,
            "last_spring_frost": cached[y]["frost"]["last_spring"],
            "first_fall_frost":  cached[y]["frost"]["first_fall"],
        }
        for y in frost_years
    ]

    return {
        "display_name": display_name,
        "current_year": current_year,
        "last_year": last_year,
        "avg_years_label": f"{avg_start}–{avg_end}",
        "current": cached.get(current_year),
        "last_year_data": cached.get(last_year),
        "ten_year_avg": ten_year_avg,
        "frost_table": frost_table,
        "today": _date.today().isoformat() if current_year == real_year else f"{current_year}-12-31",
    }


def _fert_pill_date(row, today):
    """
    Return the effective fertilization pill date for list views, or None if no pill.
    Handles structured data (frequency_days + cutoff_date) with fallback to cached AI date.
    """
    def _g(col):
        try:
            return row[col]
        except (IndexError, KeyError):
            return None

    if _g("never_fertilize"):
        return None
    if _g("next_fertilization_not_needed"):
        return None
    # Cutoff: fertilizing no longer beneficial this season
    cutoff = _g("fertilization_cutoff_date")
    if cutoff and today > cutoff:
        return None
    last_fert = _g("last_fertilized_date")
    # User-planned date wins unless it predates the last fertilization (stale)
    planned = _g("planned_fertilization_date")
    if planned and not _is_planned_stale_fn(planned, last_fert):
        return planned
    # Fresh AI date takes priority over generic interval computation — the AI
    # knows the plant's actual schedule; frequency is only a fallback
    next_fert = _g("next_fertilization_date")
    gen_at = _g("next_fertilization_generated_at")
    stale_threshold = _local_date_plus(-7)
    gen_fresh = bool(gen_at and gen_at[:10] >= stale_threshold)
    if next_fert and (next_fert >= today or gen_fresh):
        return next_fert
    # Frequency-based: fallback when AI date is absent or stale+past
    freq = _g("fertilization_frequency_days")
    if freq and last_fert:
        try:
            from datetime import date as _date, timedelta as _td
            return (_date.fromisoformat(last_fert) + _td(days=int(freq))).isoformat()
        except Exception:
            pass
    return None


def _suggest_next_fertilization(db, entry, user_location, last_fertilized, growth_notes):
    """Call Claude Sonnet to suggest the next fertilization date. Caches result in DB."""
    import anthropic as _anthropic
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None
    try:
        today_str = _local_today()
        plant_name = entry["plant_name"] or ""
        variety_str = f" ({entry['variety']})" if entry.get("variety") else ""
        location_type = (entry.get("location_type") or "").replace("_", " ")
        location_name = entry.get("location_name") or ""
        planted_date = entry.get("planted_date") or "unknown"
        _pm_labels = {"direct_sow": "Direct sow", "seed_transplant": "Seed transplant", "young_plant": "Young plant / starts"}
        planting_method = _pm_labels.get(entry.get("planting_method") or "", entry.get("planting_method") or "")
        entry_notes = (entry.get("notes") or "").strip()

        if last_fertilized and last_fertilized.get("date"):
            last_fert_str = last_fertilized["date"]
            last_fert_type = last_fertilized.get("type") or ""
        else:
            last_fert_str = "never"
            last_fert_type = ""

        notes_lines = []
        for photo_date, notes in growth_notes:
            if notes:
                notes_lines.append(f"- {photo_date or '?'}: {notes[:200]}")
        notes_str = "\n".join(notes_lines) if notes_lines else "None"

        # Determine effective age of current plants — if a reseeding/transplanting event
        # appears in the growth log, the original planted_date is no longer meaningful.
        effective_date = _extract_establishment_date(growth_notes)
        if effective_date and effective_date != planted_date:
            try:
                age_days = (datetime.utcnow().date() - datetime.fromisoformat(effective_date).date()).days
            except Exception:
                age_days = None
            planting_info = (
                f"Originally planted: {planted_date}\n"
                f"Current plants established (reseeded/transplanted per log): {effective_date}"
                + (f" — {age_days} days ago as of today" if age_days is not None else "")
            )
        else:
            try:
                age_days = (
                    (datetime.utcnow().date() - datetime.fromisoformat(planted_date).date()).days
                    if planted_date and planted_date != "unknown" else None
                )
            except Exception:
                age_days = None
            planting_info = (
                f"Planted: {planted_date}"
                + (f" — {age_days} days ago as of today" if age_days is not None else "")
            )

        user_msg = (
            f"Plant: {plant_name}{variety_str}\n"
            f"Location type: {location_type or 'unknown'}\n"
            f"Location name: {location_name or 'not specified'}\n"
            f"User's location: {user_location or 'unknown'}\n"
            f"{planting_info}\n"
            + (f"Started from: {planting_method}\n" if planting_method else "")
            + (f"Planting notes: {entry_notes}\n" if entry_notes else "")
            + f"Last fertilized: {last_fert_str}"
            + (f" (fertilizer: {last_fert_type})" if last_fert_type else "")
            + f"\nGrowth log notes:\n{notes_str}\nToday is {today_str}."
        )

        client = _metered_client(api_key=api_key, timeout=6.0)
        resp = client.messages.create(
            model="claude-sonnet-5-5",
            max_tokens=300,
            system=(
                "You are a gardening advisor. Given plant details and growth history, suggest the next fertilization date.\n"
                "\n"
                "Plant age: Always use the most recent planting or transplanting date, not the original. "
                "Seedlings under 3-4 weeks from direct sow should not be fertilized until true leaves appear; "
                "nursery starts are past this stage and can be fertilized soon after transplanting. "
                "Planting notes may contain important context — read them.\n"
                "\n"
                "NOT_NEEDED: Only when fertilizing would be actively harmful or provide zero benefit — "
                "plant is dead/dying, annual has fully senesced, or fertilizer directly causes harm "
                "(e.g. excess nitrogen forks root vegetables). "
                "'Days to maturity' does NOT mean the plant is done — fruiting crops continue producing "
                "and need ongoing fertilization. Never use NOT_NEEDED for a plant that is actively growing or fruiting.\n"
                "\n"
                "Line 1 rules — read carefully:\n"
                "- Overdue (today is past last_fertilized + typical interval): return today's date.\n"
                "- Just fertilized today: return a future date (never today — that re-triggers immediately).\n"
                "- Should not fertilize: return NOT_NEEDED, never a date. A date always means 'fertilize on this day'.\n"
                "\n"
                "Reply with ONLY:\n"
                "Line 1: YYYY-MM-DD (today if overdue, a future date otherwise) OR NOT_NEEDED\n"
                "Line 2: INTERVAL_DAYS: <integer days between applications, e.g. 14> OR INTERVAL_DAYS: none\n"
                "Line 3: CUTOFF_DATE: <YYYY-MM-DD last date fertilizing is beneficial this season> OR CUTOFF_DATE: none\n"
                "Line 4+: 1-2 sentences of care advice — fertilizer type, how often this plant typically needs feeding, "
                "how long since the last feeding, or what to watch for. "
                "Do not explain the date calculation or show interval arithmetic (e.g. '35 days - 21 days = 14 more days').\n"
                "No other labels or text."
            ),
            messages=[{"role": "user", "content": user_msg}],
        )
        raw = resp.content[0].text.strip()
        date_line, freq_days, cutoff_date, note_text = _parse_ai_fert_response(raw)
        generated_at = datetime.utcnow().isoformat(timespec="seconds")

        _commit_not_needed = lambda: (
            db.execute(
                "UPDATE garden_entries SET next_fertilization_date = NULL, next_fertilization_note = ?,"
                " next_fertilization_generated_at = ?, next_fertilization_not_needed = 1,"
                " fertilization_frequency_days = COALESCE(?, fertilization_frequency_days),"
                " fertilization_cutoff_date = COALESCE(?, fertilization_cutoff_date)"
                " WHERE id = ?",
                (note_text or None, generated_at, freq_days, cutoff_date, entry["id"]),
            ),
            db.commit(),
        )

        if date_line.upper() == "NOT_NEEDED":
            # Try to salvage a future date the AI mentioned in its note — but only if the note
            # doesn't itself say to skip fertilizing (avoid converting a genuine NOT_NEEDED)
            _m = _re.search(r'\b(\d{4}-\d{2}-\d{2})\b', note_text)
            _salvaged = _m.group(1) if _m else None
            if _salvaged and _salvaged >= today_str and not _note_implies_not_needed_fn(note_text):
                date_line = _salvaged
                # Fall through to normal date handling below
            else:
                _commit_not_needed()
                return {"not_needed": True, "note": note_text or None}
        if not _ISO_DATE_RE.match(date_line):
            return None
        date_line, is_not_needed = _compute_fert_date(date_line, last_fert_str, freq_days, cutoff_date, today_str)
        if is_not_needed:
            _commit_not_needed()
            return {"not_needed": True, "note": note_text or None}
        # If schedule-computed date landed on today but the plant was just fertilized today,
        # the AI misread — try to extract a future date from its note instead.
        if date_line == today_str and last_fert_str == today_str:
            _future_dates = _re.findall(r'\b(\d{4}-\d{2}-\d{2})\b', note_text)
            _future = next((d for d in _future_dates if d > today_str), None)
            if _future:
                date_line = _future
        # Reverse check: AI returned a date but its note clearly says to skip fertilizing
        if _note_implies_not_needed_fn(note_text):
            _commit_not_needed()
            return {"not_needed": True, "note": note_text or None}
        db.execute(
            "UPDATE garden_entries SET next_fertilization_date = ?, next_fertilization_note = ?,"
            " next_fertilization_generated_at = ?, next_fertilization_not_needed = 0,"
            " fertilization_frequency_days = COALESCE(?, fertilization_frequency_days),"
            " fertilization_cutoff_date = COALESCE(?, fertilization_cutoff_date)"
            " WHERE id = ?",
            (date_line, note_text or None, generated_at, freq_days, cutoff_date, entry["id"]),
        )
        db.commit()
        return {"date": date_line, "note": note_text or None, "not_needed": False}
    except Exception:
        return None


def _suggest_next_fertilization_ornamental(db, plant, user_location, last_fert_date):
    """Call Claude Haiku to suggest the next fertilization date for an ornamental plant. Caches in DB."""
    import anthropic as _anthropic
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None
    try:
        today_str = _local_today()
        plant_name = plant["name"] or ""
        sci_name = plant.get("scientific_name") or ""
        plant_form = (plant.get("plant_form") or "").replace("-", " ")
        lifecycle = plant.get("lifecycle") or ""
        flowering = plant.get("flowering_schedule") or ""
        sun = plant.get("sun_exposure") or ""
        water = plant.get("water_needs") or ""
        last_fert_str = last_fert_date or "never"

        user_msg = (
            f"Plant: {plant_name}" + (f" ({sci_name})" if sci_name else "") + "\n"
            + (f"Form: {plant_form}\n" if plant_form else "")
            + (f"Lifecycle: {lifecycle}\n" if lifecycle else "")
            + (f"Flowering: {flowering}\n" if flowering else "")
            + (f"Sun: {sun}\n" if sun else "")
            + (f"Water needs: {water}\n" if water else "")
            + f"User's location: {user_location or 'unknown'}\n"
            + f"Last fertilized: {last_fert_str}\n"
            + f"Today is {today_str}."
        )

        client = _metered_client(api_key=api_key, timeout=6.0)
        resp = client.messages.create(
            model="claude-sonnet-5-5",
            max_tokens=250,
            system=(
                "You are a gardening advisor. Given ornamental plant details, suggest the next fertilization date.\n"
                "\n"
                "NOT_NEEDED: Only when fertilizing would be actively harmful or provide no meaningful benefit — "
                "plant is dormant, dead, or fertilizer would directly cause harm.\n"
                "\n"
                "Line 1 rules:\n"
                "- Overdue (today is past last_fertilized + typical interval): return today's date.\n"
                "- Just fertilized today: return a future date (never today).\n"
                "- Should not fertilize: return NOT_NEEDED, never a date.\n"
                "\n"
                "Reply with ONLY:\n"
                "Line 1: YYYY-MM-DD (today if overdue, a future date otherwise) OR NOT_NEEDED\n"
                "Line 2: INTERVAL_DAYS: <integer days between applications, e.g. 28> OR INTERVAL_DAYS: none\n"
                "Line 3: CUTOFF_DATE: <YYYY-MM-DD last date fertilizing is beneficial this season> OR CUTOFF_DATE: none\n"
                "Line 4+: 1-2 sentences of care advice — fertilizer type, how often this plant typically needs feeding, "
                "how long since the last feeding, or what to watch for. "
                "Do not explain the date calculation or show interval arithmetic (e.g. '35 days - 21 days = 14 more days').\n"
                "No other labels or text."
            ),
            messages=[{"role": "user", "content": user_msg}],
        )
        raw = resp.content[0].text.strip()
        date_line, freq_days, cutoff_date, note_text = _parse_ai_fert_response(raw)
        generated_at = datetime.utcnow().isoformat(timespec="seconds")

        def _orn_commit_not_needed():
            db.execute(
                "UPDATE plants SET next_fertilization_date = NULL, next_fertilization_note = ?,"
                " next_fertilization_generated_at = ?, next_fertilization_not_needed = 1,"
                " fertilization_frequency_days = COALESCE(?, fertilization_frequency_days),"
                " fertilization_cutoff_date = COALESCE(?, fertilization_cutoff_date)"
                " WHERE id = ?",
                (note_text or None, generated_at, freq_days, cutoff_date, plant["id"]),
            )
            db.commit()

        if date_line.upper() == "NOT_NEEDED":
            _orn_commit_not_needed()
            return {"not_needed": True, "note": note_text or None}
        if not _ISO_DATE_RE.match(date_line):
            return None
        date_line, is_not_needed = _compute_fert_date(date_line, last_fert_str, freq_days, cutoff_date, today_str)
        if is_not_needed:
            _orn_commit_not_needed()
            return {"not_needed": True, "note": note_text or None}
        db.execute(
            "UPDATE plants SET next_fertilization_date = ?, next_fertilization_note = ?,"
            " next_fertilization_generated_at = ?, next_fertilization_not_needed = 0,"
            " fertilization_frequency_days = COALESCE(?, fertilization_frequency_days),"
            " fertilization_cutoff_date = COALESCE(?, fertilization_cutoff_date)"
            " WHERE id = ?",
            (date_line, note_text or None, generated_at, freq_days, cutoff_date, plant["id"]),
        )
        db.commit()
        return {"date": date_line, "note": note_text or None, "not_needed": False}
    except Exception:
        return None


def _suggest_watering_frequency(db, entry, user_location, last_watered, growth_notes):
    """Call Claude Sonnet to suggest watering frequency (days between waterings) for an edible. Caches in DB."""
    import anthropic as _anthropic
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None
    try:
        today_str = _local_today()
        plant_name = entry["plant_name"] or ""
        variety_str = f" ({entry['variety']})" if entry.get("variety") else ""
        location_type = (entry.get("location_type") or "").replace("_", " ")
        location_name = entry.get("location_name") or ""
        planted_date = entry.get("planted_date") or "unknown"
        notes_lines = []
        for photo_date, notes in growth_notes:
            if notes:
                notes_lines.append(f"- {photo_date or '?'}: {notes[:200]}")
        notes_str = "\n".join(notes_lines) if notes_lines else "None"
        user_msg = (
            f"Plant: {plant_name}{variety_str}\n"
            f"Location type: {location_type or 'unknown'}\n"
            f"Location name: {location_name or 'not specified'}\n"
            f"User's location: {user_location or 'unknown'}\n"
            f"Planted: {planted_date}\n"
            f"Last watered: {last_watered or 'unknown'}\n"
            f"Growth log notes:\n{notes_str}\n"
            f"Today is {today_str}."
        )
        client = _metered_client(api_key=api_key)
        resp = client.messages.create(
            model="claude-sonnet-5-5",
            max_tokens=200,
            system=(
                "You are a gardening advisor. Given plant details, suggest how frequently to water.\n"
                "Consider: plant type, container vs in-ground, raised bed, location and climate, season.\n"
                "Reply with ONLY:\n"
                "Line 1: number of days between waterings (integer, e.g. 3)\n"
                "Line 2+: 1-2 sentence explanation.\n"
                "No labels, no extra text."
            ),
            messages=[{"role": "user", "content": user_msg}],
        )
        raw = resp.content[0].text.strip()
        lines = raw.splitlines()
        days_line = lines[0].strip() if lines else ""
        if not days_line.isdigit():
            return None
        freq_days = max(1, min(30, int(days_line)))
        note_text = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
        from datetime import timedelta as _td
        if last_watered and _ISO_DATE_RE.match(last_watered):
            next_date = (datetime.fromisoformat(last_watered).date() + _td(days=freq_days)).isoformat()
        else:
            next_date = _local_today()  # never watered → due today
        generated_at = datetime.utcnow().isoformat(timespec="seconds")
        db.execute(
            "UPDATE garden_entries SET watering_frequency_days = ?, watering_note = ?,"
            " watering_generated_at = ?, next_watering_date = ? WHERE id = ?",
            (freq_days, note_text or None, generated_at, next_date, entry["id"]),
        )
        db.commit()
        return {"days": freq_days, "note": note_text or None, "next_date": next_date}
    except Exception:
        return None


def _suggest_watering_frequency_ornamental(db, plant, user_location, last_watered):
    """Call Claude Haiku to suggest watering frequency for an ornamental plant. Caches in DB."""
    import anthropic as _anthropic
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None
    try:
        today_str = _local_today()
        plant_name = plant["name"] or ""
        sci_name = plant.get("scientific_name") or ""
        plant_form = (plant.get("plant_form") or "").replace("-", " ")
        lifecycle = plant.get("lifecycle") or ""
        sun = plant.get("sun_exposure") or ""
        water = plant.get("water_needs") or ""
        user_msg = (
            f"Plant: {plant_name}" + (f" ({sci_name})" if sci_name else "") + "\n"
            + (f"Form: {plant_form}\n" if plant_form else "")
            + (f"Lifecycle: {lifecycle}\n" if lifecycle else "")
            + (f"Sun: {sun}\n" if sun else "")
            + (f"Water needs: {water}\n" if water else "")
            + f"User's location: {user_location or 'unknown'}\n"
            + f"Last watered: {last_watered or 'unknown'}\n"
            + f"Today is {today_str}."
        )
        client = _metered_client(api_key=api_key)
        resp = client.messages.create(
            model="claude-sonnet-5-5",
            max_tokens=150,
            system=(
                "You are a gardening advisor. Given ornamental plant details, suggest how frequently to water.\n"
                "Reply with ONLY:\n"
                "Line 1: number of days between waterings (integer, e.g. 7)\n"
                "Line 2+: 1-2 sentence explanation.\n"
                "No labels, no extra text."
            ),
            messages=[{"role": "user", "content": user_msg}],
        )
        raw = resp.content[0].text.strip()
        lines = raw.splitlines()
        days_line = lines[0].strip() if lines else ""
        if not days_line.isdigit():
            return None
        freq_days = max(1, min(30, int(days_line)))
        note_text = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
        from datetime import timedelta as _td
        if last_watered and _ISO_DATE_RE.match(last_watered):
            next_date = (datetime.fromisoformat(last_watered).date() + _td(days=freq_days)).isoformat()
        else:
            next_date = _local_today()  # never watered → due today
        generated_at = datetime.utcnow().isoformat(timespec="seconds")
        db.execute(
            "UPDATE plants SET watering_frequency_days = ?, watering_note = ?,"
            " watering_generated_at = ?, next_watering_date = ? WHERE id = ?",
            (freq_days, note_text or None, generated_at, next_date, plant["id"]),
        )
        db.commit()
        return {"days": freq_days, "note": note_text or None, "next_date": next_date}
    except Exception:
        return None


def infer_query_from_text(raw_text: str) -> str:
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return ""
    preferred = [line for line in lines if 2 <= len(line.split()) <= 4]
    source = preferred[0] if preferred else lines[0]
    return source[:80]


def apply_lookup_to_form(form_values: dict, details: dict, use_common_name: bool):
    if use_common_name and details.get("name"):
        form_values["name"] = details["name"]
    if details.get("scientific_name"):
        form_values["scientific_name"] = details["scientific_name"]
        if not form_values.get("lookup_query"):
            form_values["lookup_query"] = details["scientific_name"]
    if details.get("sun_needs"):
        form_values["sun_exposure"] = normalize_sun_value(details["sun_needs"])
    if details.get("lifecycle"):
        form_values["lifecycle"] = normalize_lifecycle(details["lifecycle"])
    if details.get("size_info"):
        form_values["size_info"] = details["size_info"]
    if details.get("flowering_schedule"):
        form_values["flowering_schedule"] = details["flowering_schedule"]
    if details.get("photo_url") and not form_values.get("image_url"):
        form_values["image_url"] = details["photo_url"]
    if details.get("pnw_native") is not None:
        form_values["pnw_native"] = details["pnw_native"]
    if details.get("evergreen_status"):
        form_values["evergreen_status"] = details["evergreen_status"]
    _VALID_PLANT_FORMS = {"tree","shrub","perennial","annual","climber","ground-cover","grass","fern","bulb","succulent","herb","bamboo"}
    pf = (details.get("plant_form") or "").strip().lower()
    if pf in _VALID_PLANT_FORMS:
        form_values["plant_form"] = pf
    hc = (details.get("height_category") or "").strip().lower()
    if hc in {"low","medium","tall","large"}:
        form_values["height_category"] = hc
    if details.get("description"):
        form_values["description"] = details["description"]
    if details.get("watering_needs"):
        form_values["water_needs"] = details["watering_needs"]
    if details.get("deadheading"):
        form_values["deadheading"] = details["deadheading"]
    if details.get("deer_resistant"):
        form_values["deer_resistant"] = details["deer_resistant"]
    form_values["lookup_status"] = "draft"


def apply_lookup_to_yard_form(form_values: dict, details: dict):
    if details.get("name") and not form_values.get("plant_name"):
        form_values["plant_name"] = details["name"]
    if details.get("scientific_name"):
        form_values["scientific_name"] = details["scientific_name"]
        if not form_values.get("lookup_query"):
            form_values["lookup_query"] = details["scientific_name"]
    if details.get("sun_needs"):
        form_values["sun_needs"] = details["sun_needs"]
    if details.get("watering_needs"):
        form_values["watering_needs"] = details["watering_needs"]
    if details.get("flowering_schedule"):
        form_values["flowering_schedule"] = details["flowering_schedule"]
    if details.get("lifecycle"):
        form_values["lifecycle"] = details["lifecycle"]
    if details.get("size_info"):
        form_values["size_info"] = details["size_info"]
    if details.get("spreads"):
        form_values["spreads"] = details["spreads"]
    if details.get("description"):
        form_values["description"] = details["description"]
    if details.get("photo_url") and not form_values.get("image_url"):
        form_values["image_url"] = details["photo_url"]


def normalize_sun_value(value: str) -> str:
    lower = value.lower()
    if "full" in lower and "sun" in lower:
        return "full-sun"
    if "part" in lower:
        return "part-sun"
    if "shade" in lower:
        return "shade"
    return ""


def normalize_lifecycle(value: str) -> str:
    lower = value.lower()
    if "perennial" in lower:
        return "perennial"
    if "annual" in lower:
        return "annual"
    if "biennial" in lower:
        return "biennial"
    return ""


def run():
    app = create_app()
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    app.run(host=host, port=port, debug=True)
