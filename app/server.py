#!/usr/bin/env python3
"""Kitchen Companion server (v1: Lists tile).

Stdlib-only Python server for the fridge iPad:
- Serves the dashboard page over HTTPS (self-signed cert, see KC_CERT/KC_KEY).
- Stores lists/items in SQLite.
- POST /api/voice takes a WAV recording from the iPad, sends it to Gemini
  (key in ~/.config/kitchen-companion/gemini-key) for transcription +
  interpretation into a structured action, and applies it.
- Destructive actions (delete list, clear list) are returned as proposals;
  the page shows a confirmation card and only then POSTs /api/action.

Run: python3 server.py  (see config.example.env for all KC_* settings)
"""
import base64
import datetime
import json
import os
import re
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
PHOTOS = BASE / "photos"
PHOTOS.mkdir(exist_ok=True)
DATA = BASE / "data"
DB_PATH = DATA / "kitchen.db"
CONFIG_DIR = Path(os.environ.get(
    "KC_CONFIG_DIR", Path.home() / ".config" / "kitchen-companion"))
CERT = Path(os.environ.get("KC_CERT", CONFIG_DIR / "server.crt"))
KEY = Path(os.environ.get("KC_KEY", CONFIG_DIR / "server.key"))
KEY_FILE = CONFIG_DIR / "gemini-key"
ICAL_URL_FILE = CONFIG_DIR / "our-calendar-ical.url"
PORT = int(os.environ.get("KC_PORT", "8443"))
MODEL = os.environ.get("KC_MODEL", "gemini-3.5-flash-lite")
DAILY_LIMIT = int(os.environ.get("KC_DAILY_LIMIT", "300"))
# Dietary preference injected into the recipe/ingredient prompts,
# e.g. "vegetarian", "vegan", "gluten-free", "omnivore".
DIET = os.environ.get("KC_DIET", "vegetarian").strip() or "vegetarian"
# IANA timezone for calendar writes, e.g. "America/New_York".
TIMEZONE = os.environ.get("KC_TIMEZONE", "America/New_York")
# Weather location (US National Weather Service; US locations only).
LAT = os.environ.get("KC_LAT", "40.7128")
LON = os.environ.get("KC_LON", "-74.0060")
CITY = os.environ.get("KC_CITY", "New York")
MAX_AUDIO_BYTES = 16 * 1024 * 1024
MAX_ITEMS_PER_CALL = 30

DESTRUCTIVE = {"delete_list", "clear_list"}
# Action types that must be confirmed on the page before applying.
CONFIRM_KINDS = DESTRUCTIVE | {"thermostat_mode"}


# ---------- storage ----------

def db():
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("""CREATE TABLE IF NOT EXISTS snapshots(
        id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, data TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS lists(
        id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        created_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS items(
        id INTEGER PRIMARY KEY,
        list_id INTEGER NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
        text TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS ai_usage(
        day TEXT PRIMARY KEY, count INTEGER NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS whatsapp_outbox(
        id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, text TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending')""")
    return conn


def seed():
    with db() as conn:
        if conn.execute("SELECT COUNT(*) c FROM lists").fetchone()["c"] == 0:
            conn.execute("INSERT INTO lists(name, created_at) VALUES(?,?)",
                         ("Groceries", datetime.datetime.now().isoformat()))


def state():
    with db() as conn:
        out = []
        for row in conn.execute("SELECT * FROM lists ORDER BY id"):
            items = conn.execute(
                "SELECT id, text, done FROM items WHERE list_id=? ORDER BY done, id",
                (row["id"],)).fetchall()
            out.append({"id": row["id"], "name": row["name"],
                        "items": [{"id": i["id"], "text": i["text"],
                                   "done": bool(i["done"])} for i in items]})
        return {"lists": out}


def compose_whatsapp(list_ids):
    """Combine the open items of the chosen lists into one WhatsApp text."""
    parts = []
    for l in state()["lists"]:
        if list_ids and l["id"] not in list_ids:
            continue
        open_items = [i for i in l["items"] if not i["done"]]
        if not open_items:
            continue
        parts.append("\n".join(["*" + l["name"] + "*"] +
                               ["- " + i["text"] for i in open_items]))
    return "\n\n".join(parts) if parts else None


def snapshot_state():
    """Save the current lists/items so a change can be undone."""
    data = json.dumps(state()["lists"])
    with db() as conn:
        conn.execute("INSERT INTO snapshots(created_at, data) VALUES(?,?)",
                     (datetime.datetime.now().isoformat(), data))
        conn.execute("DELETE FROM snapshots WHERE id NOT IN "
                     "(SELECT id FROM snapshots ORDER BY id DESC LIMIT 20)")


def restore_snapshot():
    with db() as conn:
        row = conn.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return None
        lists = json.loads(row["data"])
        conn.execute("DELETE FROM snapshots WHERE id=?", (row["id"],))
        conn.execute("DELETE FROM items")
        conn.execute("DELETE FROM lists")
        for lst in lists:
            conn.execute("INSERT INTO lists(id, name, created_at) VALUES(?,?,?)",
                         (lst["id"], lst["name"],
                          datetime.datetime.now().isoformat()))
            for it in lst["items"]:
                conn.execute(
                    "INSERT INTO items(id, list_id, text, done, created_at) "
                    "VALUES(?,?,?,?,?)",
                    (it["id"], lst["id"], it["text"], 1 if it["done"] else 0,
                     datetime.datetime.now().isoformat()))
        return len(lists)


def match_item_texts(conn, list_id, query):
    """Resolve a spoken item name to stored item texts in one list.
    Exact (case-insensitive) match wins; otherwise substring matches, so
    'milk' finds 'oat milk' and 'oat' finds 'oat milk'."""
    exact = conn.execute(
        "SELECT text FROM items WHERE list_id=? AND text=? COLLATE NOCASE",
        (list_id, query)).fetchall()
    if exact:
        return [exact[0]["text"]]
    like = conn.execute(
        "SELECT text FROM items WHERE list_id=? AND (text LIKE ? COLLATE NOCASE "
        "OR ? LIKE '%' || text || '%' COLLATE NOCASE)",
        (list_id, f"%{query}%", query)).fetchall()
    return [r["text"] for r in like]


def find_list(conn, name):
    if not name:
        return None
    row = conn.execute("SELECT * FROM lists WHERE name=? COLLATE NOCASE",
                       (str(name).strip(),)).fetchone()
    return row


def clean_text(s, limit=120):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s[:limit]


# ---------- action executor ----------

def apply_action(action):
    """Validate and apply one structured action. Returns a result dict."""
    if not isinstance(action, dict):
        return {"ok": False, "error": "No action understood."}
    kind = action.get("type")
    if kind == "batch":
        messages = []
        for sub in action.get("actions") or []:
            r = apply_action(sub)
            if not r.get("ok"):
                return {"ok": False,
                        "error": (("; ".join(messages) + " Then: ") if messages else "")
                                 + (r.get("error") or "a step failed")}
            messages.append(r.get("message", ""))
        return {"ok": True, "message": "; ".join(m for m in messages if m)}
    if kind == "thermostat_set":
        tf = action.get("target_f")
        if not isinstance(tf, (int, float)):
            return {"ok": False, "error": "No temperature heard."}
        r = set_thermostat(target_f=tf)
        if not r.get("ok"):
            return {"ok": False,
                    "error": r.get("error") or "Could not set the thermostat."}
        return {"ok": True, "message": f"Thermostat set to {r['target_f']}°F."}

    if kind == "thermostat_adjust":
        delta = action.get("delta_f")
        if not isinstance(delta, (int, float)) or delta == 0:
            return {"ok": False, "error": "No adjustment heard."}
        cur = get_thermostat()
        if not cur.get("ok"):
            return {"ok": False, "error": "Could not read the thermostat."}
        r = set_thermostat(target_f=cur["target_f"] + int(round(delta)))
        if not r.get("ok"):
            return {"ok": False,
                    "error": r.get("error") or "Could not set the thermostat."}
        return {"ok": True, "message": f"Thermostat set to {r['target_f']}°F."}

    if kind == "thermostat_mode":
        r = set_thermostat(mode=action.get("mode"))
        if not r.get("ok"):
            return {"ok": False,
                    "error": r.get("error") or "Could not change the mode."}
        label = {"off": "Off", "heat": "Heat", "cool": "Cool",
                 "auto": "Auto"}.get(action.get("mode"), action.get("mode"))
        return {"ok": True, "message": f"Thermostat mode set to {label}."}

    with db() as conn:
        if kind == "create_list":
            name = clean_text(action.get("list"), 60)
            if not name:
                return {"ok": False, "error": "List name missing."}
            if find_list(conn, name):
                return {"ok": True, "message": f"List '{name}' already exists."}
            conn.execute("INSERT INTO lists(name, created_at) VALUES(?,?)",
                         (name, datetime.datetime.now().isoformat()))
            return {"ok": True, "message": f"Created list '{name}'."}

        if kind == "rename_list":
            row = find_list(conn, action.get("list"))
            new = clean_text(action.get("new_name"), 60)
            if not row or not new:
                return {"ok": False, "error": "Rename needs an existing list and a new name."}
            clash = find_list(conn, new)
            if clash and clash["id"] != row["id"]:
                return {"ok": False,
                        "error": f"A list called '{new}' already exists, "
                                 "so nothing was renamed."}
            conn.execute("UPDATE lists SET name=? WHERE id=?", (new, row["id"]))
            return {"ok": True, "message": f"Renamed '{row['name']}' to '{new}'."}

        if kind == "delete_list":
            row = find_list(conn, action.get("list"))
            if not row:
                return {"ok": False, "error": "That list does not exist."}
            conn.execute("DELETE FROM lists WHERE id=?", (row["id"],))
            return {"ok": True, "message": f"Deleted list '{row['name']}'."}

        if kind == "clear_list":
            row = find_list(conn, action.get("list"))
            if not row:
                return {"ok": False, "error": "That list does not exist."}
            n = conn.execute("DELETE FROM items WHERE list_id=?",
                             (row["id"],)).rowcount
            return {"ok": True, "message": f"Cleared {n} items from '{row['name']}'."}

        if kind == "move_items":
            dest = find_list(conn, action.get("list"))
            items = [clean_text(i, 120) for i in (action.get("items") or [])]
            items = [i for i in items if i][:MAX_ITEMS_PER_CALL]
            if not items:
                return {"ok": False, "error": "No items heard."}
            if dest is None:
                name = clean_text(action.get("list"), 60)
                if not name:
                    return {"ok": False, "error": "Destination list missing."}
                conn.execute("INSERT INTO lists(name, created_at) VALUES(?,?)",
                             (name, datetime.datetime.now().isoformat()))
                dest = find_list(conn, name)
            src_hint = find_list(conn, action.get("from_list"))
            moved, missing = 0, []
            for text in items:
                # Find where this item actually lives (fuzzy), excluding dest.
                holders = []
                for lst in conn.execute(
                        "SELECT id FROM lists WHERE id!=?", (dest["id"],)).fetchall():
                    for stored in match_item_texts(conn, lst["id"], text):
                        holders.append((lst["id"], stored))
                if not holders:
                    missing.append(text)
                    continue
                # Prefer the hinted source list; otherwise move from every
                # list that holds it (dedupe), which is the natural reading
                # of "move X to Y" when no source is named.
                chosen = holders
                if src_hint:
                    hinted = [h for h in holders if h[0] == src_hint["id"]]
                    if hinted:
                        chosen = hinted
                stored_text = chosen[0][1]
                for list_id, stored in chosen:
                    conn.execute("DELETE FROM items WHERE list_id=? AND text=?",
                                 (list_id, stored))
                dup = conn.execute(
                    "SELECT id FROM items WHERE list_id=? AND text=? COLLATE NOCASE",
                    (dest["id"], stored_text)).fetchone()
                if not dup:
                    conn.execute(
                        "INSERT INTO items(list_id, text, done, created_at) VALUES(?,?,0,?)",
                        (dest["id"], stored_text, datetime.datetime.now().isoformat()))
                moved += 1
            msg = f"Moved {moved} item(s) to '{dest['name']}'."
            if missing:
                msg += " Couldn't find: " + ", ".join(missing) + "."
            return {"ok": True, "message": msg}

        if kind in ("add_items", "remove_items", "toggle_items"):
            row = find_list(conn, action.get("list"))
            items = [clean_text(i, 120) for i in (action.get("items") or [])]
            items = [i for i in items if i][:MAX_ITEMS_PER_CALL]
            if not items:
                return {"ok": False, "error": "No items heard."}
            if row is None:
                if kind != "add_items":
                    return {"ok": False, "error": "That list does not exist."}
                name = clean_text(action.get("list"), 60) or "Groceries"
                conn.execute("INSERT INTO lists(name, created_at) VALUES(?,?)",
                             (name, datetime.datetime.now().isoformat()))
                row = find_list(conn, name)
            done_count = 0
            not_found = []
            for text in items:
                if kind == "add_items":
                    dup = conn.execute(
                        "SELECT id FROM items WHERE list_id=? AND text=? COLLATE NOCASE AND done=0",
                        (row["id"], text)).fetchone()
                    if not dup:
                        conn.execute(
                            "INSERT INTO items(list_id, text, done, created_at) VALUES(?,?,0,?)",
                            (row["id"], text, datetime.datetime.now().isoformat()))
                        done_count += 1
                else:
                    matched = match_item_texts(conn, row["id"], text)
                    if not matched:
                        not_found.append(text)
                        continue
                    for stored in matched:
                        if kind == "remove_items":
                            done_count += conn.execute(
                                "DELETE FROM items WHERE list_id=? AND text=?",
                                (row["id"], stored)).rowcount
                        else:
                            done_count += conn.execute(
                                "UPDATE items SET done=1-done WHERE list_id=? AND text=?",
                                (row["id"], stored)).rowcount
            verb = {"add_items": "Added", "remove_items": "Removed",
                    "toggle_items": "Toggled"}[kind]
            msg = f"{verb} {done_count} item(s) on '{row['name']}'."
            if not_found:
                msg += " Couldn't find: " + ", ".join(not_found) + "."
            return {"ok": True, "message": msg}

        if kind == "toggle_item_id" or kind == "delete_item_id":
            item_id = action.get("item_id")
            if not isinstance(item_id, int):
                return {"ok": False, "error": "Bad item id."}
            if kind == "toggle_item_id":
                conn.execute("UPDATE items SET done=1-done WHERE id=?", (item_id,))
            else:
                conn.execute("DELETE FROM items WHERE id=?", (item_id,))
            return {"ok": True, "message": "Done."}

        if kind == "none":
            return {"ok": True, "message": action.get("say") or "Nothing to change."}

    return {"ok": False, "error": f"Unknown action: {kind}"}


# ---------- thermostat (HomeKit local, via the hk_state.py bridge) ----------
# This server is stdlib-only; the optional thermostat support shells out
# to hk_state.py / hk_daemon.py, which need aiohomekit. Point KC_HK_PYTHON
# at a Python that has aiohomekit installed (e.g. a venv next to this app
# at app/hkvenv), or install aiohomekit into the server's own Python.
# The pairing is made by tools/hk_pair.py; any existing Google Home /
# vendor-app setup for the thermostat is untouched by this.

_hk_venv_py = BASE / "hkvenv" / "bin" / "python"
HK_PY = Path(os.environ.get(
    "KC_HK_PYTHON",
    str(_hk_venv_py) if _hk_venv_py.exists() else sys.executable))
HK_STATE = BASE / "hk_state.py"
THERMO_MIN_F = 55
THERMO_MAX_F = 85
THERMO_CACHE_S = 45
_thermo_cache = {"data": None, "at": 0.0}
_thermo_lock = threading.Lock()

# hk_daemon.py holds a persistent HomeKit session and mirrors the state
# into THERMO_STATE_FILE (events + 5s poll); commands go through
# THERMO_CMD_FILE. The one-shot bridge above is the fallback for when the
# daemon is down.
HK_DAEMON = BASE / "hk_daemon.py"
THERMO_STATE_FILE = DATA / "thermostat_state.json"
THERMO_CMD_FILE = DATA / "thermostat_cmd.json"
_daemon_last_start = 0.0


def _f_from_c(c):
    return c * 9.0 / 5.0 + 32.0


def _c_from_f(f):
    # HomeKit setpoints on this thermostat move in 0.5 C steps.
    return round((f - 32.0) * 5.0 / 9.0 * 2) / 2.0


def _hk_run(args, timeout=50):
    out = subprocess.run([str(HK_PY), str(HK_STATE)] + args,
                         capture_output=True, text=True, timeout=timeout)
    lines = (out.stdout or "").strip().splitlines()
    if not lines:
        raise ValueError("Thermostat bridge returned nothing.")
    return json.loads(lines[-1])


def _thermo_public(raw):
    return {"ok": True,
            "current_f": int(round(_f_from_c(raw["current_c"]))),
            "target_f": int(round(_f_from_c(raw["target_c"]))),
            "current_c": raw["current_c"],
            "target_c": raw["target_c"],
            "mode": raw["mode"],
            "active": raw["active"],
            "display_units": raw.get("display_units", "F"),
            "stale": False,
            "updated": datetime.datetime.now().strftime("%-I:%M %p")}


def _daemon_state():
    """Parsed daemon state file, or None if the daemon is not alive."""
    try:
        raw = json.loads(THERMO_STATE_FILE.read_text())
    except Exception:
        return None
    if time.time() - float(raw.get("daemon_at") or 0) > 20:
        return None
    return raw


def _daemon_public(raw):
    data = _thermo_public(raw)
    device_at = float(raw.get("device_at") or 0)
    data["stale"] = (time.time() - device_at) > 30
    if device_at:
        data["updated"] = datetime.datetime.fromtimestamp(
            device_at).strftime("%-I:%M %p")
    return data


def _daemon_set(target_f=None, mode=None):
    """Send a set command through the daemon; None if it is not alive."""
    if _daemon_state() is None:
        return None
    cmd = {"id": f"{time.time():.3f}-{os.getpid()}"}
    if target_f is not None:
        tf = max(THERMO_MIN_F, min(THERMO_MAX_F, int(round(target_f))))
        cmd["target_c"] = _c_from_f(tf)
    if mode is not None:
        cmd["mode"] = mode
    tmp = THERMO_CMD_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cmd))
    os.replace(tmp, THERMO_CMD_FILE)
    deadline = time.time() + 8
    while time.time() < deadline:
        time.sleep(0.15)
        cur = _daemon_state()
        if cur:
            res = cur.get("cmd_result") or {}
            if res.get("id") == cmd["id"]:
                if not res.get("ok"):
                    return {"ok": False,
                            "error": res.get("error") or "Thermostat write failed."}
                if cur.get("ok") and "current_c" in cur:
                    return _daemon_public(cur)
                return {"ok": False, "error": "Thermostat state unavailable."}
    return {"ok": False, "error": "Thermostat did not respond in time."}


def _ensure_daemon():
    global _daemon_last_start
    if _daemon_state() is not None:
        return
    if time.time() - _daemon_last_start < 10:
        return
    _daemon_last_start = time.time()
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        log = open(DATA / "hk_daemon.log", "ab")
        subprocess.Popen([str(HK_PY), str(HK_DAEMON)],
                         stdout=log, stderr=log, start_new_session=True)
    except Exception:
        pass


def _daemon_supervisor():
    while True:
        _ensure_daemon()
        time.sleep(15)


def get_thermostat(force=False, blocking=True):
    raw = _daemon_state()
    if raw and raw.get("ok") and "current_c" in raw:
        return _daemon_public(raw)
    now = time.time()
    with _thermo_lock:
        cached = _thermo_cache["data"]
        age = (now - _thermo_cache["at"]) if cached else None
    if cached and age < THERMO_CACHE_S and not force:
        return cached
    if cached and not blocking and not force:
        # Voice prompts use this path: answer from the cache now, refresh
        # in the background, so a thermostat read never slows a command.
        threading.Thread(target=get_thermostat,
                         kwargs={"force": True}, daemon=True).start()
        stale = dict(cached)
        stale["stale"] = True
        return stale
    try:
        raw = _hk_run(["get"])
        if not raw.get("ok"):
            raise ValueError(raw.get("error") or "Thermostat read failed.")
        data = _thermo_public(raw)
    except Exception as e:
        if cached:
            stale = dict(cached)
            stale["stale"] = True
            return stale
        return {"ok": False, "error": str(e)[:160]}
    with _thermo_lock:
        _thermo_cache["data"] = data
        _thermo_cache["at"] = now
    return data


def set_thermostat(target_f=None, mode=None):
    if mode == "auto":
        # The T6 exposes only Off/Heat/Cool over HomeKit (target state
        # max is 2); its Auto changeover mode cannot be set this way.
        return {"ok": False,
                "error": "Auto mode is not available on this thermostat "
                         "from the dashboard."}
    if mode is not None and mode not in ("off", "heat", "cool"):
        return {"ok": False, "error": f"Unknown mode: {mode}"}
    if target_f is None and mode is None:
        return {"ok": False, "error": "Nothing to set."}
    via_daemon = _daemon_set(target_f=target_f, mode=mode)
    if via_daemon is not None:
        return via_daemon
    args = ["set"]
    if target_f is not None:
        target_f = max(THERMO_MIN_F, min(THERMO_MAX_F, int(round(target_f))))
        args += ["--target-c", str(_c_from_f(target_f))]
    if mode is not None:
        if mode not in ("off", "heat", "cool", "auto"):
            return {"ok": False, "error": f"Unknown mode: {mode}"}
        args += ["--mode", mode]
    if len(args) == 1:
        return {"ok": False, "error": "Nothing to set."}
    try:
        raw = _hk_run(args)
        if not raw.get("ok"):
            return {"ok": False,
                    "error": raw.get("error") or "Thermostat write failed."}
    except Exception as e:
        return {"ok": False, "error": str(e)[:160]}
    data = _thermo_public(raw)
    with _thermo_lock:
        _thermo_cache["data"] = data
        _thermo_cache["at"] = time.time()
    return data


# ---------- Gemini ----------

def api_key():
    # GEMINI_API_KEY env var wins; otherwise read the key file.
    # The key itself must never be committed to source control.
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    if not KEY_FILE.is_file():
        raise ValueError(
            f"Gemini API key is not configured. Set GEMINI_API_KEY or "
            f"save the key in {KEY_FILE} (chmod 600).")
    key = KEY_FILE.read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError("Gemini API key file is empty.")
    return key


def claim_quota():
    day = datetime.date.today().isoformat()
    with db() as conn:
        row = conn.execute("SELECT count FROM ai_usage WHERE day=?", (day,)).fetchone()
        if row and row["count"] >= DAILY_LIMIT:
            raise ValueError("Daily AI limit reached.")
        conn.execute(
            "INSERT INTO ai_usage(day,count) VALUES(?,1) "
            "ON CONFLICT(day) DO UPDATE SET count=count+1", (day,))


INTERPRET_SYSTEM = """You run the Lists tile of a kitchen dashboard. You receive either an audio recording of the user speaking, or a typed command, plus the current lists.

Transcribe the speech exactly (if audio). Then interpret the command into ONE action.

Respond with ONLY a JSON object, no markdown, in exactly this shape:
{"transcript": "<exact words heard, or the typed text>",
 "actions": [{"type": "<one of: add_items, remove_items, toggle_items, move_items, create_list, rename_list, delete_list, clear_list, thermostat_set, thermostat_adjust, thermostat_mode, none>",
            "list": "<list name; for move_items this is the DESTINATION list>", "items": ["<item>", ...], "new_name": "<only for rename_list>", "from_list": "<only for move_items: the source list if the user names one, else null>", "target_f": "<only for thermostat_set: target temperature in Fahrenheit, a number>", "delta_f": "<only for thermostat_adjust: signed change in Fahrenheit, a number>", "mode": "<only for thermostat_mode: one of off, heat, cool>"}],
 "say": "<short confirmation sentence for the user>"}

A command can contain SEVERAL requests joined by 'and': return one action per request, in the order spoken. Example: 'create a list called Trader Joe's and move the oat milk there' -> [{"type":"create_list","list":"Trader Joe's"}, {"type":"move_items","list":"Trader Joe's","items":["oat milk"]}]. Never drop the second half of a compound command.

Rules:
- Match the list the user means against the current list names (case-insensitive, obvious synonyms like 'shopping list' -> Groceries if that is the grocery-type list).
- If the user adds items without naming a list, use the first list.
- Split combined speech into separate clean items: 'add bananas and oat milk' -> ["bananas", "oat milk"]. Keep quantities inside the item text if stated ('2 dozen eggs').
- toggle_items means mark done / check off / bought it.
- move_items means take items OUT of the list they are currently on and put them on another list ('move eggplant to the market list'). The "list" field is the destination. If the user does not name a source list, set "from_list" to null; the server finds where the item currently lives. NEVER use add_items for a move: a move must remove the item from its old list.
- remove_items means delete items by name.
- Renaming an item ('rename oat milk to whole milk', 'change bananas to plantains') is a compound: [{"type":"remove_items",...old}, {"type":"add_items",...new}] on the same list.
- Thermostat commands control the home thermostat, never a list: 'set the thermostat to 70' -> {"type":"thermostat_set","target_f":70}; 'make it warmer' -> {"type":"thermostat_adjust","delta_f":2}; 'make it cooler' -> {"type":"thermostat_adjust","delta_f":-2}; 'turn the heat on' -> {"type":"thermostat_mode","mode":"heat"}; 'turn the air conditioning on' -> {"type":"thermostat_mode","mode":"cool"}; 'turn the thermostat off' or 'turn the heating off' -> {"type":"thermostat_mode","mode":"off"}. This thermostat has no Auto mode on the dashboard: if the user asks for auto, use type "none" and say Auto is not available here. The thermostat also ignores setpoint changes while its mode is off: if the user asks to set a temperature while the mode is off, use type "none" and say the thermostat is off and to turn on Heat or Cool first. For thermostat_mode, phrase "say" as a short confirmation question (e.g. 'Turn the heat on?'), because the user must tap Confirm on screen before it applies.
- The current thermostat state is given with the lists below. If the user asks about the indoor temperature or the thermostat ('how warm is it inside?', 'what is the thermostat set to?'), use type "none" and answer in "say" from that state. Do not change anything.
- If the user ASKS A QUESTION about the lists ('what is on my grocery list?', 'do we have eggs?', 'how many lists do I have?'), use type "none" and answer the question fully and accurately in "say" from the current lists given to you. Do not change anything.
- If nothing actionable is heard, use type "none" and explain briefly in "say".
- Never invent items the user did not say."""


def gemini_interpret(audio_bytes=None, text=None, current_list=None):
    claim_quota()
    current = json.dumps(state())
    thermo = get_thermostat(blocking=False)
    if thermo.get("ok"):
        line = (f"Thermostat: indoor {thermo['current_f']}°F, "
                f"setpoint {thermo['target_f']}°F, mode {thermo['mode']}")
        act = {"heat": ", currently heating",
               "cool": ", currently cooling"}.get(thermo["active"])
        if act:
            line += act
        current += "\n" + line + "."
    if current_list:
        current += (f"\nThe list currently shown on screen is '{current_list}'. "
                    "If a move or remove does not name a source list, it most "
                    "likely means that list.")
    parts = [{"text": INTERPRET_SYSTEM + "\n\nCurrent lists:\n" + current}]
    if audio_bytes is not None:
        parts.append({"inline_data": {
            "mime_type": "audio/wav",
            "data": base64.b64encode(audio_bytes).decode()}})
        parts.append({"text": "The audio above is the command. Transcribe and interpret it."})
    else:
        parts.append({"text": "Typed command: " + (text or "")})
    body = {"contents": [{"parts": parts}],
            "generationConfig": {"temperature": 0.1,
                                 "maxOutputTokens": 800,
                                 "responseMimeType": "application/json"}}
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{MODEL}:generateContent?key={api_key()}")
    last_err = None
    for _attempt in range(2):
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            detail = e.read().decode()[:300]
            if "media data is empty" in detail or "malformed" in detail:
                raise ValueError("That recording came through empty or garbled. "
                                 "Please try again and speak for a second or two.")
            raise ValueError(f"Gemini error {e.code}: {detail}")
        except urllib.error.URLError:
            raise ValueError("The AI took too long to answer. Please try again.")
        text_out = data["candidates"][0]["content"]["parts"][0]["text"]
        try:
            return json.loads(text_out)
        except json.JSONDecodeError as e:
            last_err = e
    raise ValueError(f"The model returned garbled output twice ({last_err}). "
                     "Please try again.")


def handle_command(audio_bytes=None, text=None, current_list=None):
    parsed = gemini_interpret(audio_bytes=audio_bytes, text=text,
                              current_list=current_list)
    actions = parsed.get("actions")
    if not actions:
        single = parsed.get("action") or {"type": "none"}
        actions = [single]
    transcript = parsed.get("transcript") or (text or "")
    if any(a.get("type") in CONFIRM_KINDS for a in actions):
        proposal = actions[0] if len(actions) == 1 else {"type": "batch", "actions": actions}
        return {"ok": True, "needs_confirm": True,
                "transcript": transcript,
                "proposal": proposal,
                "say": parsed.get("say") or "Please confirm."}
    combined = actions[0] if len(actions) == 1 else {"type": "batch", "actions": actions}
    if combined.get("type") != "none":
        snapshot_state()
    result = apply_action(combined)
    result["transcript"] = transcript
    result["say"] = parsed.get("say") or result.get("message") or ""
    result["state"] = state()
    return result


# ---------- recipes (AI Meal Planner) ----------

def ingredients_list():
    with db() as conn:
        rows = conn.execute("SELECT name FROM ingredients ORDER BY name").fetchall()
        return [r["name"] for r in rows]


def init_recipe_tables():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS ingredients(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS saved_recipes(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
            payload TEXT NOT NULL, cooked_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS recipe_cache(
            key TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS full_recipes(
            name TEXT PRIMARY KEY COLLATE NOCASE, payload TEXT NOT NULL,
            created_at TEXT NOT NULL)""")


def gemini_json(parts, max_tokens=1600):
    claim_quota()
    body = {"contents": [{"parts": parts}],
            "generationConfig": {"temperature": 0.2,
                                 "maxOutputTokens": max_tokens,
                                 "responseMimeType": "application/json"}}
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{MODEL}:generateContent?key={api_key()}")
    last_err = None
    for _attempt in range(2):
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            detail = e.read().decode()[:300]
            raise ValueError(f"Gemini error {e.code}: {detail}")
        text_out = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        if text_out.startswith("```"):
            text_out = text_out.strip("`")
            if text_out.lower().startswith("json"):
                text_out = text_out[4:].strip()
        try:
            return json.loads(text_out)
        except json.JSONDecodeError as e:
            last_err = e
    raise ValueError(f"The model returned garbled output twice ({last_err}). "
                     "Please try again.")


INGREDIENT_SYSTEM = f"""You manage the ingredient inventory of a {DIET} home kitchen.
You receive an audio recording (or typed text) of the user speaking, plus the current ingredient list.

Transcribe exactly, then interpret. The user may:
- report ingredients they have ("I have spinach and paneer", "we bought chickpeas")
- report running out ("we are out of feta", "no more brinjal")
- ask for recipe ideas ("what can I make?", "suggest something Indian") -> set want_recipes true

Respond with ONLY JSON:
{{"transcript": "<exact words>",
 "add": ["<ingredient>", ...],
 "remove": ["<ingredient>", ...],
 "want_recipes": true/false,
 "cuisine": "<cuisine named, or null>",
 "say": "<short confirmation>"}}

Rules: ingredient names are simple lowercase items ('spinach', 'paneer', 'chickpeas'). Split combined items. Only list ingredients actually mentioned. Never invent. Skip anything that is not a food ingredient (for example if the transcript says 'flowers', that is not an ingredient; do not add it)."""


def handle_ingredient_command(audio_bytes=None, text=None):
    parts = [{"text": INGREDIENT_SYSTEM + "\n\nCurrent ingredients:\n" +
              json.dumps(ingredients_list())}]
    if audio_bytes is not None:
        parts.append({"inline_data": {
            "mime_type": "audio/wav",
            "data": base64.b64encode(audio_bytes).decode()}})
        parts.append({"text": "The audio above is the command."})
    else:
        parts.append({"text": "Typed command: " + (text or "")})
    parsed = gemini_json(parts, max_tokens=700)
    added, removed = [], []
    with db() as conn:
        for name in parsed.get("add") or []:
            name = clean_text(name, 60).lower()
            if not name:
                continue
            cur = conn.execute("INSERT OR IGNORE INTO ingredients(name) VALUES(?)",
                               (name,))
            if cur.rowcount:
                added.append(name)
        for name in parsed.get("remove") or []:
            name = clean_text(name, 60)
            cur = conn.execute("DELETE FROM ingredients WHERE name=? COLLATE NOCASE",
                               (name,))
            if cur.rowcount:
                removed.append(name)
    return {"ok": True, "transcript": parsed.get("transcript") or (text or ""),
            "added": added, "removed": removed,
            "want_recipes": bool(parsed.get("want_recipes")),
            "cuisine": parsed.get("cuisine"),
            "say": parsed.get("say") or "Updated your ingredients.",
            "ingredients": ingredients_list()}


RECIPE_SYSTEM = f"""You suggest REAL {DIET} dishes that real people cook. Never invent a dish.

You receive: ingredients the home has (a pool, use SUBSETS of them, never force all of them into one dish), a cuisine filter (or 'All'), and optionally ingredients the user selected as must-use.

Return ONLY JSON:
{{"recipes": [{{"name": "<real dish name>",
              "time_mins": <int>,
              "uses": ["<ingredients from the pool it uses>"],
              "missing_main": ["<main ingredients needed but not in the pool>"],
              "pantry_note": "<staples/spices assumed on hand, short, or empty string>",
              "swap": "<a sensible swap using pool ingredients, or empty string>",
              "pairing": "<a pairing that genuinely fits, or empty string>"}}]}}

Rules:
- 4 to 6 recipes. Rank: dishes using only pool ingredients first, then fewest missing_main.
- missing_main holds ONLY main ingredients (vegetables, proteins, grains, dairy). Spices, oil, salt, onion, garlic, ginger, chillies and common pantry staples go in pantry_note, never in missing_main.
- Respect the cuisine filter when it is not 'All'.
- If must-use ingredients are given, every recipe must use at least one of them, and rank recipes using more of them higher.
- {DIET.capitalize()} only. Real dishes only; if the pool is thin, return fewer recipes rather than inventing."""


def suggest_recipes(selected, cuisine, exclude=None):
    pool = ingredients_list()
    key_src = json.dumps({"p": pool, "s": selected, "c": cuisine,
                          "x": exclude or []}, sort_keys=True)
    import hashlib
    key = hashlib.sha256(key_src.encode()).hexdigest()
    with db() as conn:
        row = conn.execute("SELECT payload FROM recipe_cache WHERE key=?",
                           (key,)).fetchone()
        if row:
            return {"ok": True, "recipes": json.loads(row["payload"]),
                    "ingredients": pool, "cached": True}
    prompt = (RECIPE_SYSTEM + "\n\nIngredient pool: " + json.dumps(pool) +
              "\nCuisine: " + (cuisine or "All") +
              "\nMust-use selection: " + json.dumps(selected or []) +
              "\nDo NOT suggest these dishes (already shown): " +
              json.dumps(exclude or []))
    parsed = gemini_json([{"text": prompt}], max_tokens=3200)
    recipes = parsed.get("recipes") or []
    recipes.sort(key=lambda r: len(r.get("missing_main") or []))
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO recipe_cache(key, payload, created_at) "
                     "VALUES(?,?,?)", (key, json.dumps(recipes),
                                       datetime.datetime.now().isoformat()))
    return {"ok": True, "recipes": recipes, "ingredients": pool, "cached": False}


FULL_RECIPE_SYSTEM = f"""You give the standard, real recipe for ONE named {DIET} dish, the way it is actually cooked in home kitchens. Never invent a different dish and never rename it.

Return ONLY JSON:
{{"name": "<dish name>",
 "time_mins": <int, total time>,
 "servings": <int>,
 "ingredients": [{{"item": "<ingredient>", "qty": "<quantity with unit, e.g. '2 medium, diced' or '200 g'>"}}],
 "steps": ["<step 1, one or two plain sentences, quantities inline where they help>", "..."],
 "note": "<one short practical tip, or empty string>"}}

Rules:
- Servings: 3.
- Ingredients: the dish's real ingredient list with sensible home quantities, main ingredients first, then pantry staples and spices.
- Steps: 5 to 9 steps, the real method in order, plain language, no fluff. Include times and heat levels where they matter.
- {DIET.capitalize()}. Quantities must be consistent with the steps."""


def recipe_detail(name, uses=None):
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "No dish named."}
    with db() as conn:
        row = conn.execute("SELECT payload FROM full_recipes WHERE name=?",
                           (name,)).fetchone()
        if row:
            detail = json.loads(row["payload"])
            detail["cached"] = True
            return {"ok": True, "recipe": detail}
    pool = ingredients_list()
    prompt = (FULL_RECIPE_SYSTEM + "\n\nDish: " + name +
              "\nIngredients this home already has (context only): " +
              json.dumps(pool))
    parsed = None
    for _try in range(3):
        try:
            parsed = gemini_json([{"text": prompt}], max_tokens=4200)
        except Exception:
            parsed = None
        if parsed and parsed.get("steps"):
            break
    if not parsed or not parsed.get("steps"):
        return {"ok": False, "error": "Could not fetch that recipe. Try again."}
    pantry = ("oil", "salt", "cumin seed", "turmeric", "chili powder",
              "chilli powder", "coriander powder", "garam masala",
              "mustard seed", "asafoetida", "black pepper", "sugar",
              "ginger-garlic paste", "hing")
    def have(item):
        it = item.lower()
        if any(k in it for k in pantry):
            return True
        return any(p.lower() in it or it in p.lower() for p in pool)
    for ing in parsed.get("ingredients") or []:
        ing["have"] = have(ing.get("item", ""))
    parsed["cached"] = False
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO full_recipes(name, payload, created_at) "
                     "VALUES(?,?,?)", (name, json.dumps(parsed),
                                       datetime.datetime.now().isoformat()))
    return {"ok": True, "recipe": parsed}


def save_cooked(name, payload):
    with db() as conn:
        row = conn.execute("SELECT id FROM saved_recipes WHERE name=? COLLATE NOCASE",
                           (name,)).fetchone()
        if row:
            conn.execute("UPDATE saved_recipes SET cooked_count=cooked_count+1 WHERE id=?",
                         (row["id"],))
        else:
            conn.execute("INSERT INTO saved_recipes(name, payload, cooked_count, created_at) "
                         "VALUES(?,?,1,?)", (name, json.dumps(payload),
                                             datetime.datetime.now().isoformat()))
    return {"ok": True, "message": f"Saved '{name}' as cooked."}


# ---------- calendar write side (Google Calendar API, OAuth token) ----------

GOOGLE_CFG = str(CONFIG_DIR)
GOOGLE_TOKEN_FILE = os.path.join(GOOGLE_CFG, "google-token.json")
_gcal_token_cache = {"access": None, "expires": 0.0}


def calendar_id_from_ical():
    try:
        with open(ICAL_URL_FILE) as f:
            url = f.read().strip()
    except OSError:
        return None
    # Secret-address iCal URLs embed the calendar id in the path.
    m = re.search(r"/ical/([^/]+)/", url)
    if not m:
        return None
    return urllib.parse.unquote(m.group(1))


def gcal_access_token():
    if not os.path.exists(GOOGLE_TOKEN_FILE):
        return None
    now = time.time()
    if _gcal_token_cache["access"] and _gcal_token_cache["expires"] > now + 60:
        return _gcal_token_cache["access"]
    with open(GOOGLE_TOKEN_FILE) as f:
        token = json.load(f)
    if token.get("access_token") and token.get("expires_at", 0) > now + 60:
        _gcal_token_cache.update(access=token["access_token"],
                                  expires=token["expires_at"])
        return token["access_token"]
    data = urllib.parse.urlencode({
        "client_id": token["_client_id"],
        "client_secret": token["_client_secret"],
        "refresh_token": token["refresh_token"],
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data)
    with urllib.request.urlopen(req, timeout=30) as resp:
        fresh = json.loads(resp.read().decode())
    token["access_token"] = fresh["access_token"]
    token["expires_at"] = now + fresh.get("expires_in", 3600)
    with open(GOOGLE_TOKEN_FILE, "w") as f:
        json.dump(token, f)
    _gcal_token_cache.update(access=fresh["access_token"],
                             expires=token["expires_at"])
    return fresh["access_token"]


def gcal_request(method, path, params=None, payload=None):
    access = gcal_access_token()
    if not access:
        raise ValueError("Calendar write is not connected yet (no Google token).")
    cal_id = calendar_id_from_ical()
    if not cal_id:
        raise ValueError("Could not determine the calendar ID.")
    url = (f"https://www.googleapis.com/calendar/v3/calendars/"
           f"{urllib.parse.quote(cal_id, safe='')}/{path}")
    if params:
        url += "?" + urllib.parse.urlencode(params)
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=body, method=method, headers={
        "Authorization": f"Bearer {access}",
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:300]
        raise ValueError(f"Google Calendar error {e.code}: {detail}")


def gcal_upcoming(days=30):
    now = datetime.datetime.now().astimezone()
    params = {"timeMin": now.isoformat(),
              "timeMax": (now + datetime.timedelta(days=days)).isoformat(),
              "singleEvents": "true", "orderBy": "startTime", "maxResults": 100}
    data = gcal_request("GET", "events", params=params)
    out = []
    for ev in data.get("items", []):
        start = ev.get("start", {})
        out.append({
            "id": ev["id"],
            "title": ev.get("summary", "(no title)"),
            "start": start.get("dateTime") or start.get("date") or "",
            "all_day": "date" in start,
        })
    return out


def gcal_apply(proposal):
    action = proposal.get("action")
    if action == "add":
        body = {"summary": proposal["title"]}
        if proposal.get("all_day"):
            body["start"] = {"date": proposal["date"]}
            end = (datetime.date.fromisoformat(proposal["date"]) +
                   datetime.timedelta(days=1))
            body["end"] = {"date": end.isoformat()}
        else:
            body["start"] = {"dateTime": f"{proposal['date']}T{proposal['start_time']}:00",
                             "timeZone": TIMEZONE}
            body["end"] = {"dateTime": f"{proposal['date']}T{proposal['end_time']}:00",
                           "timeZone": TIMEZONE}
        gcal_request("POST", "events", payload=body)
        return f"Added '{proposal['title']}'."
    if action == "cancel":
        gcal_request("DELETE", f"events/{proposal['target_event_id']}")
        return f"Cancelled '{proposal.get('title', 'event')}'."
    if action == "move":
        patch = {}
        if proposal.get("all_day"):
            patch["start"] = {"date": proposal["date"]}
            end = (datetime.date.fromisoformat(proposal["date"]) +
                   datetime.timedelta(days=1))
            patch["end"] = {"date": end.isoformat()}
        else:
            patch["start"] = {"dateTime": f"{proposal['date']}T{proposal['start_time']}:00",
                              "timeZone": TIMEZONE}
            patch["end"] = {"dateTime": f"{proposal['date']}T{proposal['end_time']}:00",
                            "timeZone": TIMEZONE}
        gcal_request("PATCH", f"events/{proposal['target_event_id']}", payload=patch)
        return f"Moved '{proposal.get('title', 'event')}'."
    raise ValueError(f"Unknown calendar action: {action}")


CALENDAR_SYSTEM = f"""You manage events on a family's shared Google Calendar.
You receive an audio recording (or typed text) of the user speaking, today's date and time, and the calendar's upcoming events (with ids).

Transcribe exactly, then interpret ONE request:
- add: a new event. Needs a title and a date. If a start time is given, an end time too (default duration 1 hour if only a start is given).
- move: move an existing event to a new date/time. Identify it from the upcoming list and return its id as target_event_id.
- cancel: cancel an existing event; return its id as target_event_id.
- none: anything else, or not enough information (say what is missing).

Respond with ONLY JSON:
{{"transcript": "<exact words>",
 "action": "add" | "move" | "cancel" | "none",
 "title": "<event title or null>",
 "date": "YYYY-MM-DD or null",
 "start_time": "HH:MM 24h or null",
 "end_time": "HH:MM 24h or null",
 "all_day": true/false,
 "target_event_id": "<id for move/cancel or null>",
 "say": "<short confirmation describing exactly what will happen>"}}

Rules: resolve relative dates ('tomorrow', 'next Tuesday') against today. Times are in the {TIMEZONE} timezone. For birthdays, anniversaries and day-level things, all_day true and no times. Never invent an event id."""


def handle_calendar_command(audio_bytes=None, text=None):
    if not os.path.exists(GOOGLE_TOKEN_FILE):
        return {"ok": False,
                "error": "Calendar adding is not connected yet. "
                         "Finish the one-time Google sign-in first."}
    now = datetime.datetime.now()
    try:
        upcoming = gcal_upcoming(30)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    context = (f"\n\nNow: {now.strftime('%A, %B %d, %Y, %I:%M %p')} "
               f"(date {now.date().isoformat()}).\nUpcoming events:\n" +
               json.dumps(upcoming))
    parts = [{"text": CALENDAR_SYSTEM + context}]
    if audio_bytes is not None:
        parts.append({"inline_data": {
            "mime_type": "audio/wav",
            "data": base64.b64encode(audio_bytes).decode()}})
        parts.append({"text": "The audio above is the command."})
    else:
        parts.append({"text": "Typed command: " + (text or "")})
    parsed = gemini_json(parts, max_tokens=800)
    result = {"ok": True, "transcript": parsed.get("transcript") or (text or ""),
              "say": parsed.get("say") or "Done."}
    if parsed.get("action") in ("add", "move", "cancel"):
        proposal = {"kind": "calendar", "action": parsed["action"],
                    "title": parsed.get("title"), "date": parsed.get("date"),
                    "start_time": parsed.get("start_time"),
                    "end_time": parsed.get("end_time"),
                    "all_day": bool(parsed.get("all_day")),
                    "target_event_id": parsed.get("target_event_id")}
        if parsed["action"] == "add" and not (proposal["title"] and proposal["date"]):
            result["say"] = "I need a title and a date for the new event."
            return result
        if parsed["action"] in ("move", "cancel") and not proposal["target_event_id"]:
            result["say"] = "I could not find that event in the next 30 days."
            return result
        result["needs_confirm"] = True
        result["proposal"] = proposal
    return result


# ---------- weather (National Weather Service, no key) ----------

_wx_cache = {"at": 0, "data": None}


def fetch_json(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": "KitchenCompanion/1.0 (home dashboard)",
                      "Accept": "application/geo+json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def c_to_f(c):
    return None if c is None else round(c * 9 / 5 + 32)


def icon_kind(short, is_day):
    s = (short or "").lower()
    if "thunder" in s:
        return "thunder"
    if "snow" in s or "flurr" in s:
        return "snow"
    if "rain" in s or "shower" in s or "drizzle" in s:
        return "rain"
    if "fog" in s or "haze" in s:
        return "fog"
    if "partly" in s or "mostly sunny" in s or "mostly clear" in s:
        return "partly-day" if is_day else "partly-night"
    if "cloud" in s or "overcast" in s:
        return "cloud"
    if "sunny" in s or "clear" in s:
        return "sun" if is_day else "moon"
    return "cloud"


def get_weather():
    import time
    now = time.time()
    if _wx_cache["data"] and now - _wx_cache["at"] < 600:
        return _wx_cache["data"]
    try:
        points = fetch_json(f"https://api.weather.gov/points/{LAT},{LON}")["properties"]
        city = CITY
        daily = fetch_json(points["forecast"])["properties"]["periods"]
        hourly = fetch_json(points["forecastHourly"])["properties"]["periods"]
        stations = fetch_json(points["observationStations"])["features"]
        obs = None
        if stations:
            sid = stations[0]["properties"]["stationIdentifier"]
            obs = fetch_json(
                f"https://api.weather.gov/stations/{sid}/observations/latest")["properties"]

        h0 = hourly[0] if hourly else {}
        current = {"temp": h0.get("temperature"),
                   "feels": h0.get("temperature"),
                   "condition": h0.get("shortForecast") or "",
                   "kind": icon_kind(h0.get("shortForecast"), h0.get("isDaytime", True)),
                   "humidity": (h0.get("relativeHumidity") or {}).get("value"),
                   "wind_mph": None, "wind_dir": h0.get("windDirection")}
        ws = h0.get("windSpeed") or ""
        m = re.match(r"(\d+)", str(ws))
        if m:
            current["wind_mph"] = int(m.group(1))
        if obs:
            t = c_to_f((obs.get("temperature") or {}).get("value"))
            if t is not None:
                current["temp"] = t
                feels = c_to_f((obs.get("heatIndex") or {}).get("value")) \
                    or c_to_f((obs.get("windChill") or {}).get("value")) or t
                current["feels"] = feels
            if obs.get("textDescription"):
                current["condition"] = obs["textDescription"]
                current["kind"] = icon_kind(obs["textDescription"],
                                             h0.get("isDaytime", True))
            hum = (obs.get("relativeHumidity") or {}).get("value")
            if hum is not None:
                current["humidity"] = round(hum)
            wsp = (obs.get("windSpeed") or {}).get("value")
            if wsp is not None:
                current["wind_mph"] = round(wsp * 0.621371)

        hi = lo = None
        for p in daily[:3]:
            if p["isDaytime"] and hi is None:
                hi = p["temperature"]
            if not p["isDaytime"] and lo is None:
                lo = p["temperature"]
        hours = []
        for p in hourly[1:9]:
            st = datetime.datetime.fromisoformat(p["startTime"])
            hours.append({
                "label": st.strftime("%-I %p"),
                "temp": p["temperature"],
                "precip": (p.get("probabilityOfPrecipitation") or {}).get("value") or 0,
                "kind": icon_kind(p.get("shortForecast"), p.get("isDaytime", True)),
            })
        data = {"ok": True, "city": city, "current": current,
                "today": {"hi": hi, "lo": lo}, "hourly": hours,
                "updated": datetime.datetime.now().strftime("%-I:%M %p"),
                "stale": False}
        _wx_cache.update(at=now, data=data)
        return data
    except Exception as e:
        if _wx_cache["data"]:
            stale = dict(_wx_cache["data"])
            stale["stale"] = True
            return stale
        return {"ok": False, "error": f"Weather unavailable: {e}"}


# ---------- calendar (Our Calendar, read-only iCal feed) ----------

_cal_cache = {"at": 0, "data": None}


def _ics_unfold(text):
    return text.replace("\r\n ", "").replace("\n ", "").replace("\r\n", "\n").replace("\r", "\n")


def _parse_dt(value, params):
    """Return (datetime or date, is_all_day). Handles Z and TZID params:
    aware times are converted to the Pi's local time."""
    value = value.strip()
    if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", value):
        return datetime.date(int(value[:4]), int(value[4:6]), int(value[6:8])), True
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", value)
    if not m:
        return None, False
    y, mo, d, h, mi, s, z = m.groups()
    dt = datetime.datetime(int(y), int(mo), int(d), int(h), int(mi), int(s))
    tzid = params.get("TZID")
    if z == "Z":
        dt = dt.replace(tzinfo=datetime.timezone.utc).astimezone().replace(tzinfo=None)
    elif tzid:
        try:
            from zoneinfo import ZoneInfo
            dt = dt.replace(tzinfo=ZoneInfo(tzid)).astimezone().replace(tzinfo=None)
        except Exception:
            pass  # unknown zone: fall back to treating it as local
    return dt, False


_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def _nth_weekday(year, month, weekday, n):
    """Date of the nth weekday of a month (n from 1, or -1 for last)."""
    import calendar as _cal
    days = [d for d in range(1, _cal.monthrange(year, month)[1] + 1)
            if datetime.date(year, month, d).weekday() == weekday]
    if not days:
        return None
    if n == -1:
        return datetime.date(year, month, days[-1])
    if 1 <= n <= len(days):
        return datetime.date(year, month, days[n - 1])
    return None


def _rrule_candidates(dtstart, parts):
    """Yield candidate occurrence datetimes/dates in chronological order."""
    freq = parts.get("FREQ", "")
    interval = int(parts.get("INTERVAL", "1") or 1)
    base_time = (dtstart.timetz().replace(tzinfo=None)
                 if isinstance(dtstart, datetime.datetime)
                 else datetime.time(0, 0))
    base_date = dtstart.date() if isinstance(dtstart, datetime.datetime) else dtstart

    def mk(d):
        if isinstance(dtstart, datetime.datetime):
            return datetime.datetime.combine(d, base_time)
        return d

    if freq == "DAILY":
        cur = base_date
        while True:
            yield mk(cur)
            cur += datetime.timedelta(days=interval)
    elif freq == "WEEKLY":
        byday = parts.get("BYDAY")
        if byday:
            wanted = sorted(_WEEKDAYS[d[-2:]] for d in byday.split(",")
                            if d[-2:] in _WEEKDAYS)
            week = base_date - datetime.timedelta(days=base_date.weekday())
            while True:
                for wd in wanted:
                    cand = week + datetime.timedelta(days=wd)
                    if cand >= base_date:
                        yield mk(cand)
                week += datetime.timedelta(weeks=interval)
        else:
            cur = base_date
            while True:
                yield mk(cur)
                cur += datetime.timedelta(weeks=interval)
    elif freq == "MONTHLY":
        byday = parts.get("BYDAY")
        bymonthday = parts.get("BYMONTHDAY")
        y, m = base_date.year, base_date.month
        while True:
            produced = []
            if byday:
                for token in byday.split(","):
                    mm = re.fullmatch(r"(-?\d+)?([A-Z]{2})", token.strip())
                    if not mm or mm.group(2) not in _WEEKDAYS:
                        continue
                    wd = _WEEKDAYS[mm.group(2)]
                    if mm.group(1):
                        d = _nth_weekday(y, m, wd, int(mm.group(1)))
                        if d:
                            produced.append(d)
                    else:
                        import calendar as _cal
                        for dd in range(1, _cal.monthrange(y, m)[1] + 1):
                            if datetime.date(y, m, dd).weekday() == wd:
                                produced.append(datetime.date(y, m, dd))
            elif bymonthday:
                import calendar as _cal
                last = _cal.monthrange(y, m)[1]
                for token in bymonthday.split(","):
                    n = int(token)
                    dd = n if n > 0 else last + n + 1
                    if 1 <= dd <= last:
                        produced.append(datetime.date(y, m, dd))
            else:
                import calendar as _cal
                last = _cal.monthrange(y, m)[1]
                produced.append(datetime.date(y, m, min(base_date.day, last)))
            for d in sorted(set(produced)):
                if d >= base_date:
                    yield mk(d)
            m += interval
            y += (m - 1) // 12
            m = (m - 1) % 12 + 1
    elif freq == "YEARLY":
        byday = parts.get("BYDAY")
        bymonth = parts.get("BYMONTH")
        y = base_date.year
        while True:
            produced = []
            if byday and bymonth:
                for token in byday.split(","):
                    mm = re.fullmatch(r"(-?\d+)?([A-Z]{2})", token.strip())
                    if not mm or mm.group(2) not in _WEEKDAYS:
                        continue
                    wd = _WEEKDAYS[mm.group(2)]
                    n = int(mm.group(1)) if mm.group(1) else None
                    for mo in [int(x) for x in bymonth.split(",")]:
                        if n:
                            d = _nth_weekday(y, mo, wd, n)
                            if d:
                                produced.append(d)
            if not produced:
                try:
                    produced = [base_date.replace(year=y)]
                except ValueError:
                    produced = []
            for d in sorted(set(produced)):
                if d >= base_date:
                    yield mk(d)
            y += interval
    else:
        yield dtstart


def _expand_rrule(dtstart, rrule, window_start, window_end):
    """Expand simple RRULEs (DAILY/WEEKLY/MONTHLY/YEARLY + INTERVAL/COUNT/UNTIL/BYDAY-less)."""
    parts = {}
    for kv in rrule.split(";"):
        if "=" in kv:
            k, v = kv.split("=", 1)
            parts[k.strip()] = v.strip()
    freq = parts.get("FREQ", "")
    interval = int(parts.get("INTERVAL", "1") or 1)
    count = int(parts["COUNT"]) if "COUNT" in parts else None
    until = None
    if "UNTIL" in parts:
        u, _ = _parse_dt(parts["UNTIL"], {})
        until = u
    def as_dt(v):
        if isinstance(v, datetime.datetime):
            return v
        return datetime.datetime(v.year, v.month, v.day)

    out = []
    n = 0
    for cur in _rrule_candidates(dtstart, parts):
        if count is not None and n >= count:
            break
        cur_cmp = as_dt(cur)
        if until is not None and cur_cmp > as_dt(until):
            break
        if cur_cmp > window_end:
            break
        if cur_cmp >= window_start - datetime.timedelta(days=2):
            out.append(cur)
        n += 1
        if n > 5000:
            break
    return out


def parse_ics(text, window_start, window_end):
    text = _ics_unfold(text)
    events = []
    for block in text.split("BEGIN:VEVENT")[1:]:
        block = block.split("END:VEVENT")[0]
        fields = {}
        for line in block.split("\n"):
            if ":" not in line:
                continue
            left, value = line.split(":", 1)
            name = left.split(";")[0].strip()
            params = {}
            for p in left.split(";")[1:]:
                if "=" in p:
                    pk, pv = p.split("=", 1)
                    params[pk.strip()] = pv.strip()
            fields.setdefault(name, (value, params))
        if "DTSTART" not in fields:
            continue
        start, all_day = _parse_dt(fields["DTSTART"][0], fields["DTSTART"][1])
        if start is None:
            continue
        end = None
        if "DTEND" in fields:
            end, _ = _parse_dt(fields["DTEND"][0], fields["DTEND"][1])
        if end is None:
            end = start + (datetime.timedelta(days=1) if all_day
                           else datetime.timedelta(hours=1))
        duration = end - start
        starts = [start]
        if "RRULE" in fields:
            starts = _expand_rrule(start, fields["RRULE"][0], window_start, window_end)
        exdates = set()
        if "EXDATE" in fields:
            for piece in fields["EXDATE"][0].split(","):
                ex, _ = _parse_dt(piece, fields["EXDATE"][1])
                if ex is not None:
                    exdates.add(str(ex))
        title = (fields.get("SUMMARY", ("", {}))[0]
                 .replace("\\,", ",").replace("\\n", " ").strip()) or "(no title)"
        for s in starts:
            if str(s) in exdates:
                continue
            e = s + duration
            s_cmp = s if isinstance(s, datetime.datetime) else \
                datetime.datetime(s.year, s.month, s.day)
            e_cmp = e if isinstance(e, datetime.datetime) else \
                datetime.datetime(e.year, e.month, e.day)
            if e_cmp < window_start or s_cmp > window_end:
                continue
            events.append({"title": title, "all_day": all_day,
                           "start": s_cmp.isoformat(), "end": e_cmp.isoformat()})
    events.sort(key=lambda ev: ev["start"])
    return events


def get_calendar():
    import time
    if not ICAL_URL_FILE.is_file():
        return {"ok": True, "configured": False}
    now = time.time()
    if _cal_cache["data"] and now - _cal_cache["at"] < 300:
        return _cal_cache["data"]
    try:
        url = ICAL_URL_FILE.read_text(encoding="utf-8").strip()
        req = urllib.request.Request(url, headers={"User-Agent": "KitchenCompanion/1.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            text = resp.read().decode("utf-8", "replace")
        today = datetime.date.today()
        window_start = datetime.datetime.combine(today - datetime.timedelta(days=1),
                                                 datetime.time.min)
        window_end = datetime.datetime.combine(today + datetime.timedelta(days=31),
                                               datetime.time.max)
        events = parse_ics(text, window_start, window_end)
        data = {"ok": True, "configured": True, "events": events}
        _cal_cache.update(at=now, data=data)
        return data
    except Exception as e:
        if _cal_cache["data"]:
            return _cal_cache["data"]
        return {"ok": False, "configured": True, "error": f"Calendar fetch failed: {e}"}


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def do_GET(self):
        # Strip query string so /?demo=1 serves the dashboard too
        self.path = self.path.split("?", 1)[0]
        if self.path in ("/", "/index.html"):
            page = (STATIC / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        elif self.path == "/apple-touch-icon.png":
            icon = STATIC / "apple-touch-icon.png"
            if icon.exists():
                data = icon.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_json({"ok": False, "error": "no icon"}, 404)
        elif self.path == "/api/photos":
            exts = (".jpg", ".jpeg", ".png", ".webp", ".gif")
            names = sorted(p.name for p in PHOTOS.iterdir()
                           if p.suffix.lower() in exts)
            self.send_json({"ok": True, "photos": [
                {"url": "/photos/" + n, "caption": ""} for n in names]})
        elif self.path.startswith("/demo-photos/"):
            # Stock images for the ?demo=1 showcase mode only
            name = os.path.basename(self.path[len("/demo-photos/"):])
            f = BASE / "demo-photos" / name
            if f.suffix.lower() in (".jpg", ".jpeg", ".png") and f.exists():
                data = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "max-age=3600")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_json({"ok": False, "error": "not found"}, 404)
        elif self.path.startswith("/photos/"):
            name = os.path.basename(self.path[len("/photos/"):])
            f = PHOTOS / name
            ctype = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                     ".png": "image/png", ".webp": "image/webp",
                     ".gif": "image/gif"}.get(f.suffix.lower())
            if ctype and f.exists():
                data = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "max-age=3600")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_json({"ok": False, "error": "not found"}, 404)
        elif self.path == "/api/state":
            self.send_json(state())
        elif self.path == "/api/health":
            self.send_json({"ok": True, "model": MODEL})
        elif self.path == "/api/weather":
            self.send_json(get_weather())
        elif self.path == "/api/thermostat":
            self.send_json(get_thermostat())
        elif self.path == "/api/calendar":
            self.send_json(get_calendar())
        elif self.path == "/api/ingredients":
            self.send_json({"ok": True, "ingredients": ingredients_list()})
        elif self.path == "/api/calendar/status":
            self.send_json({"ok": True,
                            "write_enabled": os.path.exists(GOOGLE_TOKEN_FILE)})
        elif self.path == "/api/whatsapp/outbox":
            with db() as conn:
                rows = conn.execute(
                    "SELECT id, created_at, text, status FROM whatsapp_outbox "
                    "WHERE status IN ('pending','notified') ORDER BY id").fetchall()
            self.send_json({"ok": True, "items": [
                {"id": r["id"], "created_at": r["created_at"],
                 "text": r["text"], "status": r["status"]} for r in rows]})
        else:
            self.send_json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        try:
            if self.path == "/api/thermostat/set":
                payload = json.loads(self.read_body() or b"{}")
                return self.send_json(
                    set_thermostat(target_f=payload.get("target_f")))
            if self.path == "/api/voice":
                audio = self.read_body()
                if not audio or len(audio) > MAX_AUDIO_BYTES:
                    return self.send_json(
                        {"ok": False, "error": "Audio missing or too large."}, 400)
                if len(audio) < 2000:
                    return self.send_json(
                        {"ok": False, "error": "That recording was empty. "
                         "Tap the mic, wait for 'Listening', then speak."}, 400)
                (DATA / "audio").mkdir(parents=True, exist_ok=True)
                stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
                (DATA / "audio" / f"{stamp}.wav").write_bytes(audio)
                hint = self.headers.get("X-Current-List")
                if hint:
                    hint = urllib.parse.unquote(hint)
                return self.send_json(handle_command(audio_bytes=audio,
                                                     current_list=hint))
            if self.path == "/api/text":
                payload = json.loads(self.read_body() or b"{}")
                return self.send_json(handle_command(
                    text=payload.get("text", ""),
                    current_list=payload.get("current_list")))
            if self.path == "/api/voice/ingredients":
                audio = self.read_body()
                if not audio or len(audio) > MAX_AUDIO_BYTES:
                    return self.send_json(
                        {"ok": False, "error": "Audio missing or too large."}, 400)
                if len(audio) < 2000:
                    return self.send_json(
                        {"ok": False, "error": "That recording was empty. "
                         "Tap the mic, wait for 'Listening', then speak."}, 400)
                return self.send_json(handle_ingredient_command(audio_bytes=audio))
            if self.path == "/api/text/ingredients":
                payload = json.loads(self.read_body() or b"{}")
                return self.send_json(handle_ingredient_command(text=payload.get("text", "")))
            if self.path == "/api/recipes/detail":
                payload = json.loads(self.read_body() or b"{}")
                return self.send_json(recipe_detail(payload.get("name") or "",
                                                    payload.get("uses") or []))
            if self.path == "/api/recipes/suggest":
                payload = json.loads(self.read_body() or b"{}")
                return self.send_json(suggest_recipes(payload.get("selected") or [],
                                                      payload.get("cuisine") or "All",
                                                      payload.get("exclude") or []))
            if self.path == "/api/voice/calendar":
                audio = self.read_body()
                if not audio or len(audio) > MAX_AUDIO_BYTES:
                    return self.send_json(
                        {"ok": False, "error": "Audio missing or too large."}, 400)
                if len(audio) < 2000:
                    return self.send_json(
                        {"ok": False, "error": "That recording was empty. "
                         "Tap the mic, wait for 'Listening', then speak."}, 400)
                return self.send_json(handle_calendar_command(audio_bytes=audio))
            if self.path == "/api/text/calendar":
                payload = json.loads(self.read_body() or b"{}")
                return self.send_json(handle_calendar_command(text=payload.get("text", "")))
            if self.path == "/api/calendar/apply":
                payload = json.loads(self.read_body() or b"{}")
                msg = gcal_apply(payload.get("proposal") or {})
                return self.send_json({"ok": True, "message": msg})
            if self.path == "/api/ingredients/clear":
                with db() as conn:
                    conn.execute("DELETE FROM ingredients")
                return self.send_json({"ok": True, "ingredients": []})
            if self.path == "/api/recipes/cooked":
                payload = json.loads(self.read_body() or b"{}")
                return self.send_json(save_cooked(payload.get("name", ""),
                                                  payload.get("recipe") or {}))
            if self.path == "/api/action":
                payload = json.loads(self.read_body() or b"{}")
                act = payload.get("action") or {}
                if act.get("type") != "none":
                    snapshot_state()
                result = apply_action(act)
                result["state"] = state()
                return self.send_json(result)
            if self.path == "/api/whatsapp/queue":
                payload = json.loads(self.read_body() or b"{}")
                ids = [int(x) for x in (payload.get("list_ids") or [])]
                text = compose_whatsapp(ids)
                if not text:
                    return self.send_json(
                        {"ok": False,
                         "error": "No open items in the selected lists."}, 400)
                with db() as conn:
                    cur = conn.execute(
                        "INSERT INTO whatsapp_outbox(created_at, text) "
                        "VALUES(?,?)",
                        (datetime.datetime.now().isoformat(), text))
                    qid = cur.lastrowid
                return self.send_json({"ok": True, "id": qid, "text": text})
            if self.path == "/api/whatsapp/ack":
                payload = json.loads(self.read_body() or b"{}")
                st = payload.get("status") or "sent"
                if st not in ("notified", "sent", "cancelled"):
                    return self.send_json({"ok": False, "error": "bad status"}, 400)
                with db() as conn:
                    conn.execute("UPDATE whatsapp_outbox SET status=? WHERE id=?",
                                 (st, int(payload.get("id") or 0)))
                return self.send_json({"ok": True})
            if self.path == "/api/undo":
                n = restore_snapshot()
                if n is None:
                    return self.send_json({"ok": False,
                                           "error": "Nothing to undo."})
                return self.send_json({"ok": True,
                                       "message": "Undid the last change.",
                                       "state": state()})
            return self.send_json({"ok": False, "error": "not found"}, 404)
        except ValueError as e:
            return self.send_json({"ok": False, "error": str(e)}, 400)
        except Exception as e:  # keep the server alive, surface the error
            return self.send_json({"ok": False, "error": f"Server error: {e}"}, 500)


def main():
    seed()
    init_recipe_tables()
    # Warm the thermostat cache so the first dashboard poll is instant,
    # and keep the HomeKit daemon alive for live thermostat sync.
    threading.Thread(target=get_thermostat, kwargs={"force": True},
                     daemon=True).start()
    threading.Thread(target=_daemon_supervisor, daemon=True).start()
    if not CERT.is_file() or not KEY.is_file():
        sys.exit(
            f"TLS cert/key not found (looked for {CERT} and {KEY}).\n"
            "Generate a self-signed pair, e.g.:\n"
            f"  mkdir -p {CONFIG_DIR}\n"
            f"  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \\\n"
            f"    -keyout {KEY} -out {CERT} -subj /CN=kitchen-companion\n"
            "Or point KC_CERT / KC_KEY at your own cert and key.")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    print(f"Kitchen Companion v1 on https://0.0.0.0:{PORT} model={MODEL}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
