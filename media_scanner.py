"""Index local audio files for the localhost music site without copying them."""

import ctypes
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "music.db"
AUDIO_EXTENSIONS = {
    ".aac", ".aif", ".aiff", ".ape", ".flac", ".m4a", ".m4b", ".mp3",
    ".mpc", ".oga", ".ogg", ".opus", ".wav", ".wma", ".webm",
}
SKIP_DIRS = {
    "$recycle.bin", "system volume information", "recycler", "windows",
    "program files", "program files (x86)", "program files (arm)",
    "programdata", "appdata", "windowsapps", "recovery", "perflogs",
    "config.msi", "msocache", "$winreagent", "node_modules", "__pycache__",
    ".git", ".venv", "venv", ".cache", ".gapcode", ".npm", ".nuget",
}
GENERIC_FOLDERS = {
    "music", "musics", "audio", "downloads", "desktop", "documents",
    "public", "onedrive", "shared music", "my music", "library",
}

ID3_GENRES = {
    0: "بلوز", 1: "راک", 2: "کانتری", 3: "الکترونیک", 4: "الکترونیک",
    5: "فانک", 6: "راک", 7: "هیپ‌هاپ", 8: "جاز", 9: "متال",
    10: "نیو ایج", 11: "قدیمی", 12: "نامشخص", 13: "پاپ", 14: "R&B",
    15: "هیپ‌هاپ", 16: "رگه", 17: "راک", 18: "الکترونیک", 19: "الکترونیک",
    20: "راک", 21: "راک", 22: "متال", 23: "افکت صوتی", 24: "موسیقی متن",
    25: "الکترونیک", 26: "موسیقی بی‌کلام", 27: "الکترونیک", 28: "پاپ",
    29: "جاز", 30: "جاز", 31: "الکترونیک", 32: "کلاسیک", 33: "موسیقی بی‌کلام",
    34: "الکترونیک", 35: "الکترونیک", 36: "صدای بازی", 37: "افکت صوتی",
    38: "سنتی", 39: "نامشخص", 40: "راک", 41: "الکترونیک", 42: "R&B",
    43: "راک", 44: "موسیقی بی‌کلام", 45: "مدیتیشن", 46: "موسیقی بی‌کلام",
    47: "موسیقی بی‌کلام", 48: "سنتی", 49: "راک", 50: "الکترونیک",
    51: "الکترونیک", 52: "الکترونیک", 53: "سنتی", 54: "الکترونیک",
    55: "موسیقی بی‌کلام", 56: "راک", 57: "کمدی", 58: "نامشخص",
    59: "هیپ‌هاپ", 60: "پاپ", 61: "هیپ‌هاپ", 62: "پاپ", 63: "الکترونیک",
    64: "سنتی", 65: "جاز", 66: "راک", 67: "راک", 68: "الکترونیک",
    69: "موسیقی متن", 70: "موسیقی متن", 71: "لو-فای (Lo-Fi)",
    72: "سنتی", 73: "سنتی", 74: "سنتی", 75: "سنتی",
}

GENRE_ALIASES = {
    "pop": "پاپ", "pop music": "پاپ", "پاپ": "پاپ",
    "traditional": "سنتی", "persian traditional": "سنتی", "سنتی": "سنتی",
    "rock": "راک", "alternative rock": "راک", "classic rock": "راک", "راک": "راک",
    "lofi": "لو-فای (Lo-Fi)", "lo-fi": "لو-فای (Lo-Fi)", "لو فای": "لو-فای (Lo-Fi)",
    "jazz": "جاز", "جاز": "جاز", "classical": "کلاسیک", "classical music": "کلاسیک", "کلاسیک": "کلاسیک",
    "electronic": "الکترونیک", "electronica": "الکترونیک", "edm": "الکترونیک",
    "dance": "الکترونیک", "techno": "الکترونیک", "house": "الکترونیک", "trance": "الکترونیک",
    "disco": "الکترونیک", "الکترونیک": "الکترونیک",
    "hip hop": "هیپ‌هاپ", "hip-hop": "هیپ‌هاپ", "rap": "هیپ‌هاپ", "هیپ هاپ": "هیپ‌هاپ",
    "soundtrack": "موسیقی متن", "score": "موسیقی متن", "musica da film": "موسیقی متن",
    "instrumental": "موسیقی بی‌کلام", "ambient": "موسیقی بی‌کلام", "new age": "موسیقی بی‌کلام",
    "sound effect": "افکت صوتی", "sound effects": "افکت صوتی", "sound clip": "افکت صوتی",
    "game": "صدای بازی", "game audio": "صدای بازی", "phonk": "فونک",
    "meditation": "مدیتیشن", "meditative": "مدیتیشن", "blues": "بلوز", "country": "کانتری",
    "metal": "متال", "reggae": "رگه", "funk": "فانک", "r&b": "R&B",
}


def _syncsafe(data):
    if len(data) != 4 or any(byte & 0x80 for byte in data):
        return 0
    return (data[0] << 21) | (data[1] << 14) | (data[2] << 7) | data[3]


def _decode_id3_text(data):
    if not data:
        return ""
    encoding = data[0]
    codecs = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}
    return data[1:].decode(codecs.get(encoding, "latin-1"), errors="replace").strip("\x00 \t\r\n")


def _genre_from_text(value):
    value = value.strip().strip("\x00 \t\r\n")
    if not value:
        return ""
    # ID3v2 commonly stores genres as `(17)Rock` or `(17)`.
    while value.startswith("("):
        end = value.find(")")
        if end < 0:
            break
        token = value[1:end].strip()
        if token.isdigit():
            mapped = ID3_GENRES.get(int(token), "")
            if mapped and mapped != "نامشخص":
                return mapped
        value = value[end + 1:].strip()
    normalized = value.casefold().replace("_", " ").strip()
    if normalized in GENRE_ALIASES:
        return GENRE_ALIASES[normalized]
    for separator in (";", "/", "\\", "|"):
        if separator in normalized:
            for part in normalized.split(separator):
                mapped = GENRE_ALIASES.get(part.strip())
                if mapped:
                    return mapped
    return ""


def _id3_genre(data):
    if len(data) < 10 or data[:3] != b"ID3":
        return ""
    major = data[3]
    size = _syncsafe(data[6:10])
    if not size or size > 4_000_000:
        return ""
    end = min(len(data), 10 + size)
    offset = 10
    if data[5] & 0x40 and major in (3, 4) and offset + 4 <= end:
        extended_size = _syncsafe(data[offset:offset + 4]) if major == 4 else int.from_bytes(data[offset:offset + 4], "big")
        offset += 4 + extended_size
    while offset < end:
        if major == 2:
            if offset + 6 > end:
                break
            frame_id = data[offset:offset + 3].decode("ascii", errors="ignore")
            length = int.from_bytes(data[offset + 3:offset + 6], "big")
            offset += 6
            target = "TCO"
        else:
            if offset + 10 > end:
                break
            frame_id = data[offset:offset + 4].decode("ascii", errors="ignore")
            length = _syncsafe(data[offset + 4:offset + 8]) if major == 4 else int.from_bytes(data[offset + 4:offset + 8], "big")
            offset += 10
            target = "TCON"
        if not frame_id.strip("\x00") or length <= 0 or offset + length > end:
            break
        if frame_id == target:
            return _genre_from_text(_decode_id3_text(data[offset:offset + length]))
        offset += length
    return ""


def _mp3_genre(path):
    try:
        with path.open("rb") as stream:
            header = stream.read(10)
            if header[:3] == b"ID3":
                size = _syncsafe(header[6:10])
                if 0 < size <= 4_000_000:
                    tag = header + stream.read(size)
                    genre = _id3_genre(tag)
                    if genre:
                        return genre
            stream.seek(-128, os.SEEK_END)
            tag = stream.read(128)
            if tag[:3] == b"TAG" and tag[127] != 255:
                return ID3_GENRES.get(tag[127], "")
    except (OSError, ValueError):
        return ""
    return ""


def _wav_genre(path):
    try:
        with path.open("rb") as stream:
            header = stream.read(12)
            if len(header) != 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
                return ""
            remaining = int.from_bytes(header[4:8], "little") - 4
            while remaining >= 8:
                chunk_header = stream.read(8)
                if len(chunk_header) != 8:
                    break
                name, size = chunk_header[:4], int.from_bytes(chunk_header[4:], "little")
                remaining -= 8
                if name in (b"ID3 ", b"id3 ") and 0 < size <= 4_000_000:
                    tag = stream.read(size)
                    genre = _id3_genre(tag)
                    if genre:
                        return genre
                elif name == b"LIST" and 4 < size <= 2_000_000:
                    block = stream.read(size)
                    if block[:4] == b"INFO":
                        offset = 4
                        while offset + 8 <= len(block):
                            field, field_size = block[offset:offset + 4], int.from_bytes(block[offset + 4:offset + 8], "little")
                            value = block[offset + 8:offset + 8 + field_size].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
                            if field == b"IGNR":
                                return _genre_from_text(value)
                            offset += 8 + field_size + (field_size & 1)
                else:
                    stream.seek(size, os.SEEK_CUR)
                padding = size & 1
                if padding:
                    stream.seek(1, os.SEEK_CUR)
                remaining -= size + padding
    except (OSError, ValueError):
        return ""
    return ""


def classify_genre(path, title="", artist=""):
    """Use embedded tags and clear folder/name clues; leave weak guesses unclassified."""
    path = Path(path)
    location = " ".join(part.casefold() for part in path.parts)
    details = f"{location} {title.casefold()} {artist.casefold()}"
    compact = re.sub(r"[^\w]+", " ", details)

    if "sound effects" in details or re.search(r"\bsfx\b", details):
        return "افکت صوتی"
    if "microsoft vs code" in details or "vscode" in details or "chrone" in details:
        return "افکت نرم‌افزاری"
    if "counter-strike" in details or "cstrike" in details:
        if re.search(r"\\valve\\media\\", str(path).casefold()):
            return "موسیقی متن"
        return "صدای بازی"
    if re.search(r"\\game\\steam\\", str(path).casefold()) or "steam\\tenfoot" in str(path).casefold():
        return "صدای بازی"
    if "long music" in details or "background music" in details:
        return "موسیقی متن"
    if "hypnot" in details or "هیپنوتیزم" in details:
        return "مدیتیشن"
    if re.search(r"record\d*|voice[_ -]|voice final|\b\d{4}-[a-z]{3}-\d{1,2}-\d{2}-\d{2}", details):
        return "ضبط صوتی"

    embedded = _mp3_genre(path) if path.suffix.casefold() == ".mp3" else (
        _wav_genre(path) if path.suffix.casefold() == ".wav" else "")
    if embedded:
        return embedded

    if "viral phonk" in compact or "phonk" in compact:
        return "فونک"
    if any(name in compact for name in ("xxxtentacion", "xxx tentacion", "a boogie", "kid laroi")):
        return "هیپ‌هاپ"
    if "alan walker" in compact or "notd" in compact or "daft punk" in compact:
        return "الکترونیک"
    if any(name in compact for name in ("justin bieber", "mohsen chavoshi", "the weeknd", "billie eilish")):
        return "پاپ"
    if "mozart" in compact or "ludovico einaudi" in compact:
        return "کلاسیک"
    if "coldplay" in compact or "queen" in compact:
        return "راک"
    if re.search(r"\b(jazz|جاز)\b", details):
        return "جاز"
    if re.search(r"\b(hip[- ]?hop|rap|هیپ.?هاپ)\b", details):
        return "هیپ‌هاپ"
    if re.search(r"\b(electronic|edm|techno|house|trance|الکترونیک)\b", details):
        return "الکترونیک"
    if re.search(r"\b(classical|کلاسیک)\b", details):
        return "کلاسیک"
    if re.search(r"\b(pop|پاپ)\b", details):
        return "پاپ"
    return "نامشخص"


def local_roots():
    """Return mounted fixed/removable Windows drives, or common roots elsewhere."""
    if os.name == "nt":
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
        roots = []
        for index in range(26):
            if mask & (1 << index):
                root = f"{chr(65 + index)}:\\"
                # DRIVE_REMOVABLE=2, DRIVE_FIXED=3, DRIVE_RAMDISK=6.
                if get_drive_type(ctypes.c_wchar_p(root)) in (2, 3, 6):
                    roots.append(root)
        return roots
    candidates = [Path.home() / "Music", Path("/mnt"), Path("/media")]
    return [str(path) for path in candidates if path.exists()]


def describe_file(path):
    stem = path.stem.strip()
    parts = re.split(r"\s+[-–—]\s+", stem, maxsplit=1)
    if len(parts) == 2 and all(parts):
        artist, title = parts[0].strip(), parts[1].strip()
    else:
        title = stem or path.name
        parent = path.parent.name.strip()
        artist = parent if parent.casefold() not in GENERIC_FOLDERS else "هنرمند نامشخص"
    return title[:240], artist[:180]


def scan_device(on_progress=None):
    """Index audio file paths into SQLite; media bytes remain in their folders."""
    roots = local_roots()
    scan_id = uuid.uuid4().hex
    scanned_dirs = indexed = errors = 0
    failed_dirs = []
    batch = []
    started = time.time()

    def commit_batch():
        if not batch:
            return
        with sqlite3.connect(DB_PATH, timeout=30) as db:
            db.executemany("""INSERT INTO device_tracks
                (path, title, artist, extension, size, modified_at, last_seen_scan, genre)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    title=excluded.title, artist=excluded.artist,
                    extension=excluded.extension, size=excluded.size,
                    modified_at=excluded.modified_at, last_seen_scan=excluded.last_seen_scan,
                    genre=excluded.genre""", batch)
        batch.clear()

    def report(root=""):
        if on_progress:
            on_progress({"running": True, "roots": roots, "current_root": root,
                         "directories": scanned_dirs, "indexed": indexed, "errors": errors,
                         "elapsed_seconds": int(time.time() - started)})

    for root in roots:
        stack = [root]
        while stack:
            directory = stack.pop()
            try:
                with os.scandir(directory) as entries:
                    scanned_dirs += 1
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if entry.name.casefold() in SKIP_DIRS or entry.is_symlink():
                                    continue
                                is_junction = getattr(entry, "is_junction", None)
                                if is_junction and is_junction():
                                    continue
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                suffix = Path(entry.name).suffix.casefold()
                                if suffix not in AUDIO_EXTENSIONS:
                                    continue
                                stat = entry.stat(follow_symlinks=False)
                                title, artist = describe_file(Path(entry.path))
                                genre = classify_genre(Path(entry.path), title, artist)
                                batch.append((os.path.abspath(entry.path), title, artist, suffix[1:],
                                              stat.st_size, int(stat.st_mtime), scan_id, genre))
                                indexed += 1
                                if len(batch) >= 250:
                                    commit_batch()
                        except (OSError, PermissionError):
                            errors += 1
                            failed_dirs.append(directory)
            except (OSError, PermissionError):
                errors += 1
                failed_dirs.append(directory)
            if scanned_dirs % 750 == 0:
                commit_batch()
                report(root)
    commit_batch()
    normalized_roots = [os.path.normcase(os.path.abspath(root)) for root in roots]
    normalized_failures = [os.path.normcase(os.path.abspath(path)) for path in failed_dirs]
    stale_ids = []
    with sqlite3.connect(DB_PATH, timeout=30) as db:
        for track_id, track_path in db.execute(
                "SELECT id, path FROM device_tracks WHERE last_seen_scan != ?", (scan_id,)):
            normalized_path = os.path.normcase(os.path.abspath(track_path))
            try:
                scanned = any(os.path.commonpath((root, normalized_path)) == root for root in normalized_roots)
                protected = any(os.path.commonpath((failed, normalized_path)) == failed
                                for failed in normalized_failures)
            except ValueError:
                scanned = protected = False
            if scanned and not protected:
                stale_ids.append((track_id,))
        if stale_ids:
            db.executemany("DELETE FROM device_tracks WHERE id = ?", stale_ids)
            db.executemany("DELETE FROM user_favorites WHERE track_key = ?",
                           [(f"device:{track_id}",) for (track_id,) in stale_ids])
    result = {"running": False, "roots": roots, "current_root": "", "directories": scanned_dirs,
              "indexed": indexed, "errors": errors, "elapsed_seconds": int(time.time() - started)}
    if on_progress:
        on_progress(result)
    return result


if __name__ == "__main__":
    def print_progress(status):
        if status["directories"] % 3000 == 0 or not status["running"]:
            print(f"directories={status['directories']} audio_files={status['indexed']} errors={status['errors']}", flush=True)

    final = scan_device(print_progress)
    print(f"Indexed {final['indexed']} audio files in {final['elapsed_seconds']} seconds.", flush=True)
