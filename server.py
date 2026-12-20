"""Small standard-library web server backed by SQLite for the music site."""

from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from contextlib import suppress
from email.utils import formatdate
from pathlib import Path
from http.cookies import SimpleCookie
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse
from media_scanner import classify_genre

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "music.db"
SESSION_TTL = 60 * 60 * 24 * 30
PASSWORD_ITERATIONS = 260_000
scan_lock = threading.Lock()
scan_status = {"running": False, "roots": [], "current_root": "", "directories": 0,
               "indexed": 0, "errors": 0, "elapsed_seconds": 0}


def load_dotenv():
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip("\"'")
        if key and value:
            os.environ.setdefault(key, value)


load_dotenv()


def connect_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def normalize_persian(value):
    return value.replace("ي", "ی").replace("ك", "ک").strip()


def bounded_query_int(params, name, default, minimum, maximum):
    try:
        value = int(params.get(name, [str(default)])[0])
    except (TypeError, ValueError):
        value = default
    return min(maximum, max(minimum, value))


def initialize_db():
    with connect_db() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS genres (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS artists (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                artist_type TEXT NOT NULL, detail TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS songs (
                id INTEGER PRIMARY KEY, title TEXT NOT NULL,
                artist TEXT NOT NULL, vibe TEXT NOT NULL,
                genre TEXT NOT NULL DEFAULT 'پاپ'
            );
            CREATE TABLE IF NOT EXISTS device_tracks (
                id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL, artist TEXT NOT NULL, extension TEXT NOT NULL,
                size INTEGER NOT NULL, modified_at INTEGER NOT NULL,
                last_seen_scan TEXT NOT NULL,
                genre TEXT NOT NULL DEFAULT 'نامشخص'
            );
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL, salt BLOB NOT NULL,
                password_hash BLOB NOT NULL, created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_favorites (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                track_key TEXT NOT NULL,
                PRIMARY KEY (user_id, track_key)
            );
            CREATE INDEX IF NOT EXISTS idx_device_tracks_title ON device_tracks(title);
            CREATE INDEX IF NOT EXISTS idx_device_tracks_artist ON device_tracks(artist);
            CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON sessions(expires_at);
        """)
        song_columns = {row["name"] for row in db.execute("PRAGMA table_info(songs)")}
        if "genre" not in song_columns:
            db.execute("ALTER TABLE songs ADD COLUMN genre TEXT NOT NULL DEFAULT 'پاپ'")
        device_columns = {row["name"] for row in db.execute("PRAGMA table_info(device_tracks)")}
        if "genre" not in device_columns:
            db.execute("ALTER TABLE device_tracks ADD COLUMN genre TEXT NOT NULL DEFAULT 'نامشخص'")
            rows = db.execute("SELECT id, path, title, artist FROM device_tracks").fetchall()
            db.executemany("UPDATE device_tracks SET genre = ? WHERE id = ?", [
                (classify_genre(row["path"], row["title"], row["artist"]), row["id"]) for row in rows
            ])
        db.execute("CREATE INDEX IF NOT EXISTS idx_device_tracks_genre ON device_tracks(genre)")
        if db.execute("SELECT COUNT(*) FROM genres").fetchone()[0] == 0:
            db.executemany("INSERT INTO genres(name) VALUES (?)", [
                ("پاپ",), ("سنتی",), ("راک",), ("لو-فای (Lo-Fi)",), ("جاز",), ("کلاسیک",)
            ])
        db.executemany("INSERT OR IGNORE INTO genres(name) VALUES (?)", [
            ("الکترونیک",), ("هیپ‌هاپ",)
        ])
        db.executemany("INSERT OR IGNORE INTO genres(name) VALUES (?)", [
            (name,) for name in (
                "فونک", "موسیقی متن", "موسیقی بی‌کلام", "افکت صوتی", "افکت نرم‌افزاری",
                "صدای بازی", "ضبط صوتی", "مدیتیشن", "بلوز", "کانتری", "فانک", "متال",
                "رگه", "R&B", "کمدی", "نیو ایج", "قدیمی", "نامشخص"
            )
        ])
        if db.execute("SELECT COUNT(*) FROM artists").fetchone()[0] == 0:
            db.executemany("INSERT INTO artists(name, artist_type, detail) VALUES (?, ?, ?)", [
                ("همایون شجریان", "ایرانی", "موسیقی سنتی"),
                ("The Weeknd", "خارجی", "R&B / Pop"),
                ("محسن چاوشی", "ایرانی", "پاپ/راک"),
                ("Billie Eilish", "خارجی", "Alternative"),
            ])
        db.executemany("INSERT OR IGNORE INTO artists(name, artist_type, detail) VALUES (?, ?, ?)", [
            ("محسن چاوشی", "ایرانی", "پاپ / راک"),
            ("Lady Gaga", "خارجی", "پاپ"),
            ("Coldplay", "خارجی", "آلترناتیو راک"),
            ("Ludovico Einaudi", "خارجی", "نئوکلاسیک"),
            ("Dave Brubeck", "خارجی", "جاز"),
            ("Daft Punk", "خارجی", "الکترونیک"),
            ("Queen", "خارجی", "راک"),
            ("خواننده ناشناس", "مستقل", "قطعهٔ بی‌کلام و آرام"),
        ])
        if db.execute("SELECT COUNT(*) FROM songs").fetchone()[0] == 0:
            db.executemany("INSERT INTO songs(title, artist, vibe, genre) VALUES (?, ?, ?, ?)", [
                ("مرغ سحر", "همایون شجریان", "آرام و سنتی", "سنتی"),
                ("Blinding Lights", "The Weeknd", "انرژی‌بخش و شاد", "پاپ"),
                ("Ocean Eyes", "Billie Eilish", "آرام و خواب‌آور", "پاپ"),
                ("آرامش شب", "خواننده ناشناس", "آرام و مطالعه", "لو-فای (Lo-Fi)"),
            ])
        more_songs = [
            ("کجایی", "محسن چاوشی", "احساسی و دلتنگ", "پاپ"),
            ("دلم می‌خواد", "محسن چاوشی", "شاد و پرانرژی", "پاپ"),
            ("Shallow", "Lady Gaga", "احساسی و سینمایی", "پاپ"),
            ("Yellow", "Coldplay", "آرام و عاشقانه", "راک"),
            ("Bad Guy", "Billie Eilish", "ریتمیک و پرانرژی", "الکترونیک"),
            ("Nuvole Bianche", "Ludovico Einaudi", "آرام و مناسب تمرکز", "کلاسیک"),
            ("Take Five", "Dave Brubeck", "آرام و مناسب تمرکز", "جاز"),
            ("Instant Crush", "Daft Punk", "شبانه و آرام", "الکترونیک"),
            ("Bohemian Rhapsody", "Queen", "حماسی و پرانرژی", "راک"),
        ]
        db.executemany("""INSERT INTO songs(title, artist, vibe, genre)
            SELECT ?, ?, ?, ? WHERE NOT EXISTS
            (SELECT 1 FROM songs WHERE title = ? AND artist = ?)""",
            [(*song, song[0], song[1]) for song in more_songs])
        db.execute("UPDATE songs SET genre = 'سنتی' WHERE title = 'مرغ سحر' AND genre = 'پاپ'")
        db.execute("UPDATE songs SET genre = 'لو-فای (Lo-Fi)' WHERE title = 'آرامش شب' AND genre = 'پاپ'")


class SiteHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def send_json(self, payload, status=200, headers=None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def read_json(self, maximum=24_000):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > maximum:
            raise ValueError("درخواست خالی یا بزرگ‌تر از حد مجاز است.")
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("ساختار درخواست معتبر نیست.")
        return payload

    def origin_is_local(self):
        origin = self.headers.get("Origin")
        return not origin or urlparse(origin).netloc == self.headers.get("Host", "")

    def request_user(self):
        cookie = SimpleCookie()
        with suppress(Exception):
            cookie.load(self.headers.get("Cookie", ""))
        morsel = cookie.get("aram_session")
        if not morsel:
            return None
        token_hash = hashlib.sha256(morsel.value.encode("utf-8")).hexdigest()
        with connect_db() as db:
            return db.execute("""SELECT users.id, users.email, users.display_name
                FROM sessions JOIN users ON users.id = sessions.user_id
                WHERE sessions.token_hash = ? AND sessions.expires_at > ?""",
                (token_hash, int(time.time()))).fetchone()

    def set_session(self, user_id):
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        expires_at = int(time.time()) + SESSION_TTL
        with connect_db() as db:
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (int(time.time()),))
            db.execute("INSERT INTO sessions(token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                       (token_hash, user_id, expires_at))
        return f"aram_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}"

    def clear_session(self):
        cookie = SimpleCookie()
        with suppress(Exception):
            cookie.load(self.headers.get("Cookie", ""))
        morsel = cookie.get("aram_session")
        if morsel:
            token_hash = hashlib.sha256(morsel.value.encode("utf-8")).hexdigest()
            with connect_db() as db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        return "aram_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"

    def serve_audio(self, track_id, head_only=False):
        try:
            track_id = int(track_id)
        except ValueError:
            return self.send_error(404, "Audio not found")
        with connect_db() as db:
            row = db.execute("SELECT path, extension FROM device_tracks WHERE id = ?", (track_id,)).fetchone()
        if not row:
            return self.send_error(404, "Audio not found")
        path = Path(row["path"])
        try:
            size = path.stat().st_size
            stream = path.open("rb")
        except OSError:
            return self.send_error(404, "Audio file is no longer available")

        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if mime_type == "application/octet-stream":
            mime_type = {"flac": "audio/flac", "opus": "audio/ogg", "wma": "audio/x-ms-wma"}.get(row["extension"], mime_type)
        range_header = self.headers.get("Range")
        start, end, status = 0, size - 1, 200
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not match or not size:
                stream.close()
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            first, last = match.groups()
            if not first:
                suffix_length = int(last or 0)
                start = max(0, size - suffix_length)
            else:
                start = int(first)
                end = min(int(last), size - 1) if last else size - 1
            if start >= size or start > end:
                stream.close()
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206

        content_length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", mime_type)
        self.send_header("Content-Length", str(content_length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, max-age=3600")
        self.send_header("Last-Modified", formatdate(path.stat().st_mtime, usegmt=True))
        self.send_header("X-Content-Type-Options", "nosniff")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head_only:
            stream.close()
            return
        try:
            stream.seek(start)
            remaining = content_length
            while remaining:
                chunk = stream.read(min(128 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            stream.close()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/me":
            user = self.request_user()
            return self.send_json({"user": dict(user) if user else None})
        if parsed.path == "/api/favorites":
            user = self.request_user()
            if not user:
                return self.send_json({"error": "برای دیدن علاقه‌مندی‌های حساب، وارد شوید."}, 401)
            with connect_db() as db:
                keys = [row[0] for row in db.execute(
                    "SELECT track_key FROM user_favorites WHERE user_id = ? ORDER BY track_key", (user["id"],))]
            return self.send_json({"favorites": keys})
        if parsed.path == "/api/assistant/status":
            return self.send_json({"available": bool(os.environ.get("OPENAI_API_KEY")),
                                   "model": os.environ.get("OPENAI_MODEL", "gpt-6-luna")})
        if parsed.path == "/api/scan/status":
            with scan_lock:
                current = dict(scan_status)
            with connect_db() as db:
                current["total_tracks"] = db.execute("SELECT COUNT(*) FROM device_tracks").fetchone()[0]
            return self.send_json(current)
        if parsed.path == "/api/library":
            params = parse_qs(parsed.query)
            query = normalize_persian(params.get("q", [""])[0])
            limit = bounded_query_int(params, "limit", 40, 1, 80)
            offset = bounded_query_int(params, "offset", 0, 0, 100_000)
            raw_ids = params.get("ids", [""])[0]
            favorite_ids = [key for key in raw_ids.split(",") if re.fullmatch(r"(?:catalog|device):[1-9]\d{0,12}", key)][:500]
            with connect_db() as db:
                total = db.execute("""SELECT COUNT(*) FROM device_tracks
                    WHERE ? = '' OR title LIKE ? OR artist LIKE ? OR extension LIKE ?""",
                    (query, f"%{query}%", f"%{query}%", f"%{query}%")).fetchone()[0]
                rows = db.execute("""SELECT 'device:' || id AS id, title, artist,
                    'فایل صوتی دستگاه' AS vibe, genre,
                    '/api/audio/' || id AS audio_url, 'device' AS source
                    FROM device_tracks WHERE ? = '' OR title LIKE ? OR artist LIKE ? OR extension LIKE ?
                    ORDER BY title COLLATE NOCASE LIMIT ? OFFSET ?""",
                    (query, f"%{query}%", f"%{query}%", f"%{query}%", limit, offset)).fetchall()
            return self.send_json({"items": [dict(row) for row in rows], "total": total,
                                   "limit": limit, "offset": offset})
        if parsed.path == "/api/catalog":
            with connect_db() as db:
                genres = [row["name"] for row in db.execute("SELECT name FROM genres ORDER BY id")]
                genres.extend(row["genre"] for row in db.execute(
                    "SELECT DISTINCT genre FROM device_tracks WHERE genre NOT IN (SELECT name FROM genres) ORDER BY genre"))
                artists = [dict(row) for row in db.execute(
                    "SELECT name, artist_type AS type, detail FROM artists ORDER BY id")]
                artists.extend(dict(row) for row in db.execute("""SELECT device_tracks.artist AS name,
                           'کتابخانهٔ دستگاه' AS type, CAST(COUNT(*) AS TEXT) || ' آهنگ' AS detail
                    FROM device_tracks
                    WHERE NOT EXISTS (SELECT 1 FROM artists WHERE artists.name = device_tracks.artist)
                    GROUP BY device_tracks.artist
                    ORDER BY COUNT(*) DESC, device_tracks.artist COLLATE NOCASE LIMIT 18"""))
                songs = [dict(row) for row in db.execute(
                    "SELECT id, title, artist, vibe, genre FROM songs ORDER BY id")]
            return self.send_json({"genres": genres, "artists": artists, "songs": songs})
        if parsed.path == "/api/search":
            query = normalize_persian(parse_qs(parsed.query).get("q", [""])[0])
            genre = normalize_persian(parse_qs(parsed.query).get("genre", [""])[0])
            params = parse_qs(parsed.query)
            limit = bounded_query_int(params, "limit", 40, 1, 80)
            offset = bounded_query_int(params, "offset", 0, 0, 100_000)
            raw_ids = params.get("ids", [""])[0]
            favorite_ids = [key for key in raw_ids.split(",")
                            if re.fullmatch(r"(?:catalog|device):[1-9]\d{0,12}", key)][:500]
            curated = """SELECT 'catalog:' || id AS id, title, artist, vibe, genre,
                NULL AS audio_url, 'catalog' AS source FROM songs
                WHERE (? = '' OR title LIKE ? OR artist LIKE ? OR vibe LIKE ? OR genre LIKE ?)
                AND (? = '' OR genre = ?)"""
            device = """SELECT 'device:' || id AS id, title, artist,
                'فایل صوتی دستگاه' AS vibe, genre,
                '/api/audio/' || id AS audio_url, 'device' AS source FROM device_tracks
                WHERE (? = '' OR title LIKE ? OR artist LIKE ? OR extension LIKE ?)
                AND (? = '' OR genre = ?)"""
            conditions = (query, f"%{query}%", f"%{query}%", f"%{query}%", f"%{query}%", genre, genre,
                          query, f"%{query}%", f"%{query}%", f"%{query}%", genre, genre)
            with connect_db() as db:
                combined = f"{curated} UNION ALL {device}"
                if raw_ids:
                    if not favorite_ids:
                        return self.send_json({"items": [], "total": 0, "limit": limit, "offset": offset})
                    selected = f"SELECT * FROM ({combined}) WHERE id IN ({','.join('?' for _ in favorite_ids)})"
                    final_conditions = (*conditions, *favorite_ids)
                else:
                    selected = f"SELECT * FROM ({combined})"
                    final_conditions = conditions
                total = db.execute(f"SELECT COUNT(*) FROM ({selected})", final_conditions).fetchone()[0]
                rows = db.execute(f"{selected} ORDER BY CASE source WHEN 'device' THEN 0 ELSE 1 END, title COLLATE NOCASE LIMIT ? OFFSET ?",
                                  (*final_conditions, limit, offset)).fetchall()
            return self.send_json({"items": [dict(row) for row in rows], "total": total,
                                   "limit": limit, "offset": offset})
        if parsed.path == "/api/recommend":
            query = normalize_persian(parse_qs(parsed.query).get("q", [""])[0])
            if not query:
                return self.send_json({"error": "لطفاً حال‌وهوای موردنظرتان را بنویسید."}, 400)
            lowered = query.casefold()
            mood_groups = [
                (("آرام", "شب", "خواب", "ریلکس", "relax"), ("آرام", "شبانه")),
                (("شاد", "انرژی", "ورزش", "پرنشاط"), ("پرانرژی", "شاد")),
                (("تمرکز", "مطالعه", "کار", "focus"), ("تمرکز", "آرام")),
                (("غمگین", "دلتنگ", "اندوه", "sad"), ("دلتنگ", "احساسی")),
                (("عاشقانه", "رمانتیک", "romantic"), ("عاشقانه", "رمانتیک")),
            ]
            matched_terms = next((terms for words, terms in mood_groups if any(word in lowered for word in words)), ())
            with connect_db() as db:
                if matched_terms:
                    clauses = " OR ".join("vibe LIKE ?" for _ in matched_terms)
                    rows = db.execute(f"SELECT id, title, artist, vibe, genre FROM songs WHERE {clauses} ORDER BY id",
                                      tuple(f"%{term}%" for term in matched_terms)).fetchall()
                else:
                    rows = db.execute("SELECT id, title, artist, vibe, genre FROM songs ORDER BY id").fetchall()
            return self.send_json([dict(row) for row in rows])
        if parsed.path.startswith("/api/audio/"):
            return self.serve_audio(parsed.path.removeprefix("/api/audio/"))
        if parsed.path == "/favicon.ico":
            self.send_response(302)
            self.send_header("Location", "/favicon.svg")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if parsed.path in ("/", "/index.html", "/auth.html", "/favicon.svg"):
            return super().do_GET()
        if parsed.path.startswith("/api/"):
            return self.send_json({"error": "این مسیر شناخته‌شده نیست."}, 404)
        return self.send_error(404)

    def do_HEAD(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/audio/"):
            return self.serve_audio(parsed.path.removeprefix("/api/audio/"), head_only=True)
        if parsed.path == "/favicon.ico":
            self.send_response(302)
            self.send_header("Location", "/favicon.svg")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if parsed.path in ("/", "/index.html", "/auth.html", "/favicon.svg"):
            return super().do_HEAD()
        return self.send_error(404)

    def do_POST(self):
        if not self.origin_is_local():
            return self.send_json({"error": "مبدأ درخواست معتبر نیست."}, 403)
        path = urlparse(self.path).path
        try:
            if path == "/api/signup":
                payload = self.read_json()
                name = payload.get("name", "")
                email = payload.get("email", "")
                password = payload.get("password", "")
                if not isinstance(name, str) or not 2 <= len(name.strip()) <= 60:
                    return self.send_json({"error": "نام باید بین ۲ تا ۶۰ نویسه باشد."}, 400)
                email = email.strip().casefold() if isinstance(email, str) else ""
                if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
                    return self.send_json({"error": "نشانی ایمیل معتبر وارد کنید."}, 400)
                if not isinstance(password, str) or not 10 <= len(password) <= 1024:
                    return self.send_json({"error": "گذرواژه باید دست‌کم ۱۰ نویسه داشته باشد."}, 400)
                salt = secrets.token_bytes(16)
                password_hash = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
                try:
                    with connect_db() as db:
                        cursor = db.execute("""INSERT INTO users(email, display_name, salt, password_hash, created_at)
                            VALUES (?, ?, ?, ?, ?)""", (email, name.strip(), salt, password_hash, int(time.time())))
                        user_id = cursor.lastrowid
                except sqlite3.IntegrityError:
                    return self.send_json({"error": "این ایمیل قبلاً ثبت شده است. وارد حساب شوید."}, 409)
                cookie = self.set_session(user_id)
                return self.send_json({"user": {"id": user_id, "email": email, "display_name": name}},
                                      headers={"Set-Cookie": cookie})

            if path == "/api/login":
                payload = self.read_json()
                email = payload.get("email", "")
                email = email.strip().casefold() if isinstance(email, str) else ""
                password = payload.get("password", "")
                password = password if isinstance(password, str) else ""
                with connect_db() as db:
                    user = db.execute("SELECT id, email, display_name, salt, password_hash FROM users WHERE email = ?",
                                      (email,)).fetchone()
                salt = user["salt"] if user else bytes(16)
                expected = user["password_hash"] if user else bytes(32)
                actual = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt, PASSWORD_ITERATIONS)
                if not user or not hmac.compare_digest(actual, expected):
                    return self.send_json({"error": "ایمیل یا گذرواژه درست نیست."}, 401)
                cookie = self.set_session(user["id"])
                return self.send_json({"user": {"id": user["id"], "email": user["email"],
                                                 "display_name": user["display_name"]}},
                                      headers={"Set-Cookie": cookie})

            if path == "/api/logout":
                cookie = self.clear_session()
                return self.send_json({"ok": True}, headers={"Set-Cookie": cookie})

            if path == "/api/favorites":
                user = self.request_user()
                if not user:
                    return self.send_json({"error": "برای ذخیره در حساب، وارد شوید."}, 401)
                payload = self.read_json()
                keys = payload.get("favorites", [])
                if not isinstance(keys, list) or len(keys) > 500:
                    return self.send_json({"error": "فهرست علاقه‌مندی‌ها معتبر نیست."}, 400)
                if any(not isinstance(key, str) or not re.fullmatch(r"(?:catalog|device):[1-9]\d{0,12}", key) for key in keys):
                    return self.send_json({"error": "شناسهٔ یکی از آهنگ‌ها معتبر نیست."}, 400)
                keys = list(dict.fromkeys(keys))
                with connect_db() as db:
                    for key in keys:
                        table, raw_id = key.split(":", 1)
                        source = "songs" if table == "catalog" else "device_tracks"
                        if not db.execute(f"SELECT 1 FROM {source} WHERE id = ?", (int(raw_id),)).fetchone():
                            return self.send_json({"error": "یکی از آهنگ‌ها دیگر در کتابخانه نیست."}, 400)
                    db.execute("DELETE FROM user_favorites WHERE user_id = ?", (user["id"],))
                    db.executemany("INSERT INTO user_favorites(user_id, track_key) VALUES (?, ?)",
                                   [(user["id"], key) for key in keys])
                return self.send_json({"ok": True, "count": len(keys)})

            if path == "/api/scan":
                with scan_lock:
                    if scan_status["running"]:
                        return self.send_json(scan_status, 202)
                    scan_status.update({"running": True, "roots": [], "current_root": "",
                                        "directories": 0, "indexed": 0, "errors": 0,
                                        "elapsed_seconds": 0})
                def run_scan():
                    try:
                        from media_scanner import scan_device
                        def update(status):
                            with scan_lock:
                                scan_status.update(status)
                        scan_device(update)
                    except Exception:
                        with scan_lock:
                            scan_status.update({"running": False, "errors": scan_status.get("errors", 0) + 1,
                                                "error": "بررسی فایل‌های دستگاه کامل نشد."})
                threading.Thread(target=run_scan, name="media-library-scan", daemon=True).start()
                return self.send_json({"running": True}, 202)

            if path == "/api/assistant":
                return self.handle_assistant(self.read_json())
            return self.send_json({"error": "این مسیر شناخته‌شده نیست."}, 404)
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            return self.send_json({"error": "اطلاعات ارسالی معتبر نیست."}, 400)

    def handle_assistant(self, payload):
        api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not api_key:
            return self.send_json({"error": "دستیار هنوز پیکربندی نشده است. کلید OPENAI_API_KEY را در فایل .env قرار دهید."}, 503)
        message = payload.get("message", "")
        if not isinstance(message, str) or not message.strip() or len(message) > 3000:
            return self.send_json({"error": "پیام باید بین ۱ تا ۳۰۰۰ نویسه باشد."}, 400)
        history = payload.get("history", [])
        if not isinstance(history, list):
            history = []
        history = [item for item in history[-10:] if isinstance(item, dict)
                   and item.get("role") in ("user", "assistant")
                   and isinstance(item.get("content"), str)][:10]
        with connect_db() as db:
            tracks = [dict(row) for row in db.execute(
                "SELECT title, artist, genre FROM device_tracks ORDER BY title LIMIT 120")]
        instructions = ("تو دستیار موسیقی سایت آرامش روح هستی. با فارسی روان، کوتاه و دوستانه جواب بده. "
                        "برای درخواست پیشنهاد، فقط از فهرست زیر انتخاب کن و آهنگ تازه‌ای جعل نکن. "
                        "اگر فایل دستگاه انتخاب شد بگو که آهنگ از کتابخانهٔ محلی کاربر است. "
                        "فهرست موجود: " + json.dumps(tracks, ensure_ascii=False))
        conversation = [{"role": "system", "content": instructions}]
        conversation.extend({"role": item["role"], "content": item["content"][:3000]} for item in history)
        conversation.append({"role": "user", "content": message.strip()})
        request_data = json.dumps({"model": os.environ.get("OPENAI_MODEL", "gpt-6-luna"),
                                   "input": conversation}, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request("https://api.openai.com/v1/responses", data=request_data,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                error_body = json.loads(error.read().decode("utf-8"))
                error_code = error_body.get("error", {}).get("code", "")
            except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
                error_code = ""
            if error_code == "unsupported_country_region_territory":
                message = "سرویس API هوش مصنوعی از منطقه یا مسیر شبکهٔ فعلی پشتیبانی نمی‌کند."
            elif error.code == 401:
                message = "کلید هوش مصنوعی معتبر نیست. مقدار OPENAI_API_KEY را بررسی کنید."
            elif error.code == 429:
                message = "محدودیت یا اعتبار سرویس هوش مصنوعی را بررسی کنید."
            else:
                message = "ارتباط با سرویس هوش مصنوعی برقرار نشد."
            return self.send_json({"error": message}, 502)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            return self.send_json({"error": "سرویس هوش مصنوعی در دسترس نیست؛ اتصال اینترنت را بررسی کنید."}, 502)
        answer = "\n".join(part.get("text", "") for item in result.get("output", [])
                            if item.get("type") == "message"
                            for part in item.get("content", []) if part.get("type") == "output_text").strip()
        if not answer:
            return self.send_json({"error": "پاسخ معتبری از سرویس هوش مصنوعی دریافت نشد."}, 502)
        return self.send_json({"answer": answer})


if __name__ == "__main__":
    initialize_db()
    server = ThreadingHTTPServer(("127.0.0.1", 8000), SiteHandler)
    print("Site running at http://127.0.0.1:8000 (press Ctrl+C to stop).")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
