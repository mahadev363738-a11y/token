#!/usr/bin/env python3
# main.py — MAHADEV BOT v8.1
# Channel post -> parse -> Firebase queue -> device send.
# Display hamesha hota hai. Delivery device online hone par hoti hai.
# Device fields tolerant read (online/isOnline/batteryLevel sab handle).

import json
import os
import re
import html
import time
import secrets
import threading
import traceback

import requests
import telebot

# ─────────────────────────── CONFIG ───────────────────────────

CONFIG_FILE = "config.json"
SEEN_FILE = "seen_msgs.json"
OUTBOX_FILE = "outbox.json"

DEFAULT_ADMIN_IDS = [8739701435]
DEFAULT_MAIN_CHAT = 8739701435
DEFAULT_SOURCE_CHANNELS = [-1003946595921]
DEFAULT_DEVICE_ROOT = "devices"
DEFAULT_CMD_PATH = "commands"
DEFAULT_API_ENDPOINT = "https://firebase-1.nkjs.in/sms/send"

OUTBOX_TTL = 1800
PRESENCE_WINDOW = 300_000
POLL_STEP = 2
POLL_TRIES = 10
SEND_TRIES = 4

_cfg_lock = threading.Lock()


def load_config():
    if not os.path.exists(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception as e:
        print(f"[config] load err: {e}")
        return {}


def save_config(cfg=None):
    with _cfg_lock:
        data = cfg if cfg is not None else CONFIG
        try:
            tmp = CONFIG_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.replace(tmp, CONFIG_FILE)
        except Exception as e:
            print(f"[config] save err: {e}")


CONFIG = load_config()


def cfg_get(key, default=None):
    return load_config().get(key, default)


def cfg_set(key, value):
    data = load_config()
    data[key] = value
    save_config(data)
    return value


TOKEN = (cfg_get("bot_token") or os.getenv("BOT_TOKEN") or "").strip()
if not TOKEN:
    raise SystemExit("config.json me 'bot_token' daalo ya BOT_TOKEN env set karo.")

ADMIN_IDS = set(cfg_get("admin_ids", DEFAULT_ADMIN_IDS) or DEFAULT_ADMIN_IDS)
ADMIN_IDS.add(DEFAULT_MAIN_CHAT)
MAIN_CHAT = int(cfg_get("main_chat", DEFAULT_MAIN_CHAT) or DEFAULT_MAIN_CHAT)
SOURCE_CHANNELS = list(cfg_get("source_channels", DEFAULT_SOURCE_CHANNELS) or [])
CMD_PATH = (cfg_get("cmd_path") or DEFAULT_CMD_PATH).strip().strip("/")
API_ENDPOINT = (cfg_get("api_endpoint") or DEFAULT_API_ENDPOINT).strip()

bot = telebot.TeleBot(TOKEN, parse_mode="HTML", threaded=True, num_threads=20)

http_session = requests.Session()
http_session.headers.update({"User-Agent": "MahadevBot/8.1"})

START_TS = int(time.time())

# ─────────────────────────── HELPERS ───────────────────────────


def esc(x):
    return html.escape(str(x if x is not None else ""))


def is_admin(message):
    uid = getattr(getattr(message, "from_user", None), "id", 0) or 0
    return uid in ADMIN_IDS


def base_url():
    urls = cfg_get("firebase_urls") or []
    if isinstance(urls, str):
        urls = [urls]
    for u in urls:
        if u and str(u).strip():
            return str(u).strip().rstrip("/")
    return (cfg_get("firebase_url") or "").strip().rstrip("/")


def device_root():
    return (cfg_get("device_root") or DEFAULT_DEVICE_ROOT).strip().strip("/")


def fb_get(path):
    base = base_url()
    if not base:
        return None, "Firebase URL set nahi hai"
    try:
        r = http_session.get(f"{base}/{path.lstrip('/')}", timeout=5)
        if r.status_code != 200:
            return None, f"HTTP {r.status_code}"
        return r.json(), None
    except Exception as e:
        return None, str(e)


def fb_put(path, payload):
    base = base_url()
    if not base:
        return False, "Firebase URL set nahi hai"
    try:
        r = http_session.put(f"{base}/{path.lstrip('/')}", json=payload, timeout=5)
        return r.status_code in (200, 201), f"HTTP {r.status_code}"
    except Exception as e:
        return False, str(e)


def fb_push(path, payload):
    base = base_url()
    if not base:
        return False, "Firebase URL set nahi hai"
    try:
        r = http_session.post(f"{base}/{path.lstrip('/')}", json=payload, timeout=5)
        return r.status_code in (200, 201), f"HTTP {r.status_code}"
    except Exception as e:
        return False, str(e)


def all_devices():
    return [str(d) for d in (cfg_get("devices") or []) if d]


def get_dev(dev):
    return (cfg_get("device_meta") or {}).get(str(dev), {}) or {}


def set_dev_meta(dev, patch):
    meta = cfg_get("device_meta") or {}
    cur = meta.get(str(dev), {}) or {}
    cur.update(patch)
    meta[str(dev)] = cur
    cfg_set("device_meta", meta)


# ── tolerant field reader ──

ONLINE_KEYS = ("online", "isOnline", "is_online", "connected", "isConnected", "active")
STATUS_KEYS = ("status", "state", "conn_status")
STATUS_ONLINE = ("online", "1", "true", "yes", "active", "connected", "ready")
LAST_KEYS = ("last_seen", "lastSeen", "last_seen_at", "lastSeenAt", "heartbeat", "ts")
BATTERY_KEYS = ("battery", "batteryLevel", "battery_level", "bat", "batt", "batteryPercent")
PHONE_KEYS = ("phone", "number", "phoneNumber", "phone_number", "mobile", "sim1Number")
MODEL_KEYS = ("model", "deviceModel", "device_model", "modelName", "device")


def pick(d, keys, default=None):
    if not isinstance(d, dict):
        return default
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    low = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        v = low.get(k.lower())
        if v not in (None, ""):
            return v
    return default


def is_device_online(dev):
    j, _ = fb_get(f"{device_root()}/{dev}.json")
    if not isinstance(j, dict):
        return False
    if str(pick(j, ONLINE_KEYS, "")).lower() in ("true", "1", "yes"):
        return True
    if str(pick(j, STATUS_KEYS, "")).lower() in STATUS_ONLINE:
        return True
    ls = pick(j, LAST_KEYS, 0)
    try:
        ls = float(ls)
    except Exception:
        return False
    if ls > 1e12:
        return (time.time() * 1000 - ls) < PRESENCE_WINDOW
    if ls > 1e9:
        return (time.time() - ls) < PRESENCE_WINDOW / 1000
    return False


def build_payload(num, body, sim, token):
    now = int(time.time() * 1000)
    return {
        "id": token, "token": token, "cmd_id": token,
        "to": num, "number": num, "phone": num,
        "message": body, "body": body, "text": body,
        "sim": sim, "sim_slot": sim,
        "status": "pending", "state": "pending",
        "ts": now, "created_at": now,
        "api": API_ENDPOINT,
    }


# ─────────────────────────── PARSER ───────────────────────────

SKIP_MARKERS = (
    "QUEUED TO FIREBASE", "Pushed to Firebase", "SENT TO FIREBASE",
    "SMS SENT SUCCESSFULLY", "SMS Sent!", "Parse fail", "PENDING",
    "QUEUED", "FAILED", "SENT", "Channel connected", "Dispatching",
    "Device presence", "Outbox", "Firebase nodes",
)

HDR = re.compile(r"^\s*(?:📞|💬|📱|📋|⚡|🧾|🆔|─+)")


def parse_sms_from_channel_text(text):
    if not text:
        return None, None
    t = str(text).replace("\r", "").strip()
    if any(k in t for k in SKIP_MARKERS):
        return None, None

    lines = t.split("\n")

    for i, line in enumerate(lines):
        if "|" not in line:
            continue
        left, right = line.split("|", 1)
        num = re.sub(r"[^\d+]", "", left)
        if len(re.sub(r"\D", "", num)) < 8:
            continue
        parts = [right.strip()]
        for nxt in lines[i + 1:]:
            s = nxt.strip()
            if not s or HDR.match(s):
                break
            parts.append(s)
        body = " ".join(p for p in parts if p).strip()
        if body:
            return num, body

    mt = re.search(
        r"(?:To|Target|Number|Phone|Mobile|Receiver)\s*[:=]\s*([+\d][\d\s\-]{6,18})", t, re.I)
    mb = re.search(
        r"(?:Message|Body|Msg|Text)\s*[:=]\s*([^\n]+(?:\n(?![📞💬📱📋⚡─]|To:|Message:)[^\n]+)*)", t, re.I)
    if mt and mb:
        num = re.sub(r"[^\d+]", "", mt.group(1))
        body = " ".join(x.strip() for x in mb.group(1).split("\n") if x.strip())
        if num and body:
            return num, body

    return None, None


# ─────────────────────────── SEEN ───────────────────────────

_seen_lock = threading.Lock()


def load_seen():
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f) or [])
    except Exception:
        return set()


def save_seen(seen):
    try:
        with _seen_lock:
            tmp = SEEN_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(list(seen)[-3000:], f)
            os.replace(tmp, SEEN_FILE)
    except Exception as e:
        print(f"[seen] save err: {e}")


processed = load_seen()


def mark_seen(key):
    with _seen_lock:
        if key in processed:
            return False
        processed.add(key)
    save_seen(processed)
    return True


# ─────────────────────────── SELECTION ───────────────────────────

def selected_pair():
    dev = cfg_get("last_selected")
    sim = int(cfg_get("last_sim") or 1)
    if not dev:
        devs = all_devices()
        dev = devs[0] if devs else None
    return (str(dev) if dev else None, sim)


# ─────────────────────────── OUTBOX ───────────────────────────

outbox = {}
_out_lock = threading.Lock()


def load_outbox():
    try:
        with open(OUTBOX_FILE, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception:
        data = {}
    for tok, rec in data.items():
        rec["state"] = "QUEUED"
        rec["tries"] = 0
        outbox[tok] = rec
    if outbox:
        print(f"[outbox] {len(outbox)} pending restore hue")


def save_outbox():
    try:
        with _out_lock:
            tmp = OUTBOX_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(outbox, f, ensure_ascii=False)
            os.replace(tmp, OUTBOX_FILE)
    except Exception as e:
        print(f"[outbox] save err: {e}")


def render(rec):
    badge = {
        "PENDING": "⏳ PENDING",
        "QUEUED": "🕓 QUEUED (device offline)",
        "SENT": "✅ SENT",
        "FAILED": "❌ FAILED",
    }.get(rec.get("state"), rec.get("state", "?"))
    return (
        f"<b>{badge}</b> · <code>{esc(rec['tok'])}</code>\n"
        f"🆔 <code>{esc(rec['dev'])}</code> · SIM {rec['sim']}\n"
        f"📞 → <code>{esc(rec['num'])}</code>\n"
        f"💬 <code>{esc(rec['body'][:150])}</code>\n"
        f"<i>{esc(rec.get('note', ''))}</i>"
    )


def set_state(rec, state, note=""):
    rec["state"] = state
    rec["note"] = note
    try:
        bot.edit_message_text(render(rec), rec["chat"], rec["mid"])
    except Exception as e:
        print(f"[outbox] edit err {rec['tok']}: {e}")
    save_outbox()


def post_pending(chat, message, dev, sim, num, body):
    tok = secrets.token_hex(4).upper()
    rec = {
        "tok": tok, "chat": chat, "mid": None, "dev": dev, "sim": sim,
        "num": num, "body": body, "state": "PENDING", "note": "",
        "ts": time.time(), "tries": 0, "src_mid": getattr(message, "message_id", 0),
    }
    with _out_lock:
        outbox[tok] = rec
    save_outbox()
    try:
        m = bot.send_message(chat, render(rec), reply_to_message_id=rec["src_mid"] or None)
        rec["mid"] = m.message_id
    except Exception as e:
        print(f"[outbox] post err: {e}")
    return rec


# ─────────────────────────── DELIVERY ───────────────────────────

def deliver(rec):
    base = base_url()
    if not base:
        return set_state(rec, "FAILED", "Firebase URL set nahi hai")

    payload = build_payload(rec["num"], rec["body"], rec["sim"], rec["tok"])
    node = f"{device_root()}/{rec['dev']}/{CMD_PATH}.json"

    for attempt in range(SEND_TRIES):
        if time.time() - rec["ts"] > OUTBOX_TTL:
            return set_state(rec, "FAILED", "TTL khatam — device offline tha")

        ok, info = fb_put(node, payload)
        print(f"[deliver] {rec['tok']} try {attempt + 1} -> {node} {info}")
        if not ok:
            set_state(rec, "FAILED", f"Firebase write fail: {info}")
            return

        for _ in range(POLL_TRIES):
            time.sleep(POLL_STEP)
            j, err = fb_get(node)
            if err:
                continue
            if j is None:
                set_state(rec, "SENT", "app ne command utha li")
                return
            if isinstance(j, dict):
                st = str(pick(j, ("status", "state"), "")).lower()
                if st in ("sent", "success", "delivered", "done", "ok"):
                    set_state(rec, "SENT", "app ne confirm kiya")
                    return

        rec["tries"] = attempt + 1
        set_state(rec, "QUEUED", f"device ne nahi uthaya — retry {attempt + 1}")

    fb_push(f"{device_root()}/{rec['dev']}/sms_queue.json", payload)
    set_state(rec, "QUEUED", "queue me rakha — device online hote hi jayega")


def outbox_sweeper():
    while True:
        try:
            time.sleep(15)
            for rec in list(outbox.values()):
                if rec.get("state") != "QUEUED":
                    continue
                if time.time() - rec["ts"] > OUTBOX_TTL:
                    set_state(rec, "FAILED", "TTL khatam — device offline tha")
                    with _out_lock:
                        outbox.pop(rec["tok"], None)
                    save_outbox()
                    continue
                if is_device_online(rec["dev"]):
                    rec["ts"] = time.time()
                    threading.Thread(target=deliver, args=(rec,), daemon=True).start()
        except Exception:
            traceback.print_exc()


# ─────────────────────────── AUTO FLOW ───────────────────────────

def process_auto(message):
    try:
        chat = message.chat.id
        key = f"{chat}:{message.message_id}"
        if not mark_seen(key):
            return
        if getattr(message, "date", 0) and message.date < START_TS - 90:
            return

        txt = getattr(message, "text", None) or getattr(message, "caption", None)
        if not txt:
            return

        num, body = parse_sms_from_channel_text(txt)
        if not num or not body:
            print(f"[parse-fail] {txt[:250]!r}")
            return

        dev, sim = selected_pair()
        if not dev:
            bot.send_message(chat, "⚠️ Device/SIM select nahi hai — /devices",
                             reply_to_message_id=message.message_id)
            return

        rec = post_pending(chat, message, dev, sim, num, body)
        threading.Thread(target=deliver, args=(rec,), daemon=True).start()
    except Exception:
        traceback.print_exc()


# ─────────────────────────── MENU ───────────────────────────

MENU = (
    "<b>HELLO I'M READY FOR YOU</b>\n\n"
    "🚀 START (जल्दी SMS)\n"
    "🛰️ ONLINE\n"
    "📱 DEVICES\n"
    "📲 SIM\n"
    "🎯 TARGET\n"
    "🔍 CHECK\n"
    "🆔 MY ID\n"
    "📊 INFO\n"
    "🆙 UPDATE"
)

MENU_KEYS = {
    "🚀 START (जल्दी SMS)": "start",
    "🛰️ ONLINE": "online",
    "📱 DEVICES": "devices",
    "📲 SIM": "sim",
    "🎯 TARGET": "target",
    "🔍 CHECK": "check",
    "🆔 MY ID": "id",
    "📊 INFO": "info",
    "🆙 UPDATE": "update",
}


def menu_for(message):
    return MENU + f"\n\n<i>Chat:</i> <code>{esc(message.chat.id)}</code>"


def guard(message):
    if is_admin(message):
        return True
    bot.reply_to(message, "⛔ Admin only.")
    return False


# ─────────────────────────── BASIC ───────────────────────────

@bot.message_handler(commands=["start", "help"])
def cmd_start(m):
    if not is_admin(m):
        return bot.reply_to(m, "⛔ Admin only.")
    bot.reply_to(m, menu_for(m))


@bot.message_handler(commands=["id"])
def cmd_id(m):
    u = m.from_user
    bot.reply_to(m, f"🆔 <code>{u.id}</code>\n👤 {esc(u.first_name or '')} @{esc(u.username or '-')}")


@bot.message_handler(commands=["chatid"])
def cmd_chatid(m):
    bot.reply_to(m, f"💬 <code>{m.chat.id}</code>\n{esc(m.chat.title or m.chat.type)}")


@bot.message_handler(commands=["ping"])
def cmd_ping(m):
    bot.reply_to(m, "🏓 Pong")


@bot.message_handler(commands=["info", "status"])
def cmd_info(m):
    devs = all_devices()
    bot.reply_to(m, (
        "<b>INFO</b>\n"
        f"Firebase: <code>{esc(base_url() or 'not set')}</code>\n"
        f"Device root: <code>{esc(device_root())}</code>\n"
        f"CMD node: <code>{esc(CMD_PATH)}</code>\n"
        f"Devices: {len(devs)}\n"
        f"Outbox: {len(outbox)}\n"
        f"Channels: {len(SOURCE_CHANNELS)}\n"
        f"Uptime: {int(time.time() - START_TS)}s"
    ))


@bot.message_handler(commands=["update", "upd"])
def cmd_update(m):
    if not guard(m):
        return
    bot.reply_to(m, f"🆙 v8.1 · PID {os.getpid()} · {time.strftime('%Y-%m-%d %H:%M:%S')}")


@bot.message_handler(commands=["main"])
def cmd_main(m):
    if not guard(m):
        return
    cfg_set("main_chat", m.chat.id)
    globals()["MAIN_CHAT"] = m.chat.id
    bot.reply_to(m, f"🌐 Main chat set: <code>{m.chat.id}</code>")


@bot.message_handler(commands=["relay"])
def cmd_relay(m):
    if not guard(m):
        return
    args = m.text.split(maxsplit=1)
    if len(args) < 2:
        return bot.reply_to(m, "Usage: <code>/relay -1001234567890</code>")
    try:
        cid = int(args[1].strip())
    except ValueError:
        return bot.reply_to(m, "Invalid chat id.")
    chans = [int(c) for c in (cfg_get("source_channels") or [])]
    if cid in chans:
        return bot.reply_to(m, "Pehle se added.")
    chans.append(cid)
    cfg_set("source_channels", chans)
    globals()["SOURCE_CHANNELS"] = chans
    bot.reply_to(m, f"📡 Added: <code>{cid}</code>")


@bot.message_handler(commands=["delchannel"])
def cmd_delchannel(m):
    if not guard(m):
        return
    args = m.text.split(maxsplit=1)
    if len(args) < 2:
        chans = cfg_get("source_channels") or []
        return bot.reply_to(m, "Channels:\n" + "\n".join(f"<code>{c}</code>" for c in chans))
    try:
        cid = int(args[1].strip())
    except ValueError:
        return bot.reply_to(m, "Invalid chat id.")
    chans = [int(c) for c in (cfg_get("source_channels") or []) if int(c) != cid]
    cfg_set("source_channels", chans)
    globals()["SOURCE_CHANNELS"] = chans
    bot.reply_to(m, f"🗑️ Removed: <code>{cid}</code>")


@bot.message_handler(commands=["sync"])
def cmd_sync(m):
    if not guard(m):
        return
    bot.reply_to(m, f"♻️ Sync — {len(cfg_get('source_channels') or [])} channel(s).")


# ─────────────────────────── DEVICES ───────────────────────────

@bot.message_handler(commands=["devices"])
def cmd_devices(m):
    if not guard(m):
        return
    devs = all_devices()
    if not devs:
        return bot.reply_to(m, "Koi device nahi. /scan → /adopt <key>")
    sel = cfg_get("last_selected")
    lines = []
    for d in devs:
        j, err = fb_get(f"{device_root()}/{d}.json")
        on = is_device_online(d)
        bat = pick(j, BATTERY_KEYS, "N/A")
        ph = pick(j, PHONE_KEYS, "-")
        mdl = pick(j, MODEL_KEYS, get_dev(d).get("name", "-"))
        mark = "⭐ " if d == str(sel) else ""
        lines.append(f"{mark}{'🟢' if on else '🔴'} <code>{esc(d)}</code>\n"
                     f"   📞 {esc(ph)} · {esc(mdl)} · 🔋{esc(bat)}%")
    bot.reply_to(m, "<b>Devices</b>\n" + "\n".join(lines) +
                 "\n\n<i>/select &lt;id&gt; se choose karo</i>")


@bot.message_handler(commands=["adddevice", "adopt"])
def cmd_adddevice(m):
    if not guard(m):
        return
    args = m.text.split(maxsplit=2)
    if len(args) < 2:
        return bot.reply_to(m, "Usage: <code>/adddevice &lt;id&gt; [name]</code>")
    dev = args[1].strip()
    name = args[2].strip() if len(args) > 2 else dev
    devs = all_devices()
    if dev not in devs:
        devs.append(dev)
        cfg_set("devices", devs)
    set_dev_meta(dev, {"name": name})
    bot.reply_to(m, f"✅ Added: <code>{esc(dev)}</code>")


@bot.message_handler(commands=["rmdevice"])
def cmd_rmdevice(m):
    if not guard(m):
        return
    args = m.text.split(maxsplit=1)
    if len(args) < 2:
        return bot.reply_to(m, "Usage: <code>/rmdevice &lt;id&gt;</code>")
    dev = args[1].strip()
    cfg_set("devices", [d for d in all_devices() if d != dev])
    if str(cfg_get("last_selected")) == dev:
        cfg_set("last_selected", None)
    bot.reply_to(m, f"🗑️ Removed: <code>{esc(dev)}</code>")


@bot.message_handler(commands=["select"])
def cmd_select(m):
    if not guard(m):
        return
    args = m.text.split(maxsplit=1)
    if len(args) < 2:
        return bot.reply_to(m, "Usage: <code>/select &lt;id&gt;</code>")
    dev = args[1].strip()
    if dev not in all_devices():
        return bot.reply_to(m, "List me nahi hai. /adopt se add karo.")
    cfg_set("last_selected", dev)
    bot.reply_to(m, f"⭐ Selected: <code>{esc(dev)}</code>")


@bot.message_handler(commands=["sim"])
def cmd_sim(m):
    if not guard(m):
        return
    args = m.text.split(maxsplit=1)
    if len(args) < 2:
        return bot.reply_to(m, f"SIM abhi: <b>{cfg_get('last_sim', 1)}</b>\n<code>/sim 1</code> ya <code>/sim 2</code>")
    try:
        s = int(args[1].strip())
    except ValueError:
        return bot.reply_to(m, "1 ya 2 do.")
    if s not in (1, 2):
        return bot.reply_to(m, "Sirf 1 ya 2.")
    cfg_set("last_sim", s)
    bot.reply_to(m, f"📲 SIM set: <b>{s}</b>")


@bot.message_handler(commands=["target"])
def cmd_target(m):
    if not guard(m):
        return
    args = m.text.split(maxsplit=2)
    if len(args) < 2:
        dev, sim = selected_pair()
        return bot.reply_to(m, f"Target: <code>{esc(dev)}</code> · SIM {sim}")
    dev = args[1].strip()
    sim = int(args[2]) if len(args) > 2 and args[2].strip().isdigit() else int(cfg_get("last_sim") or 1)
    cfg_set("last_selected", dev)
    cfg_set("last_sim", sim)
    bot.reply_to(m, f"🎯 Target: <code>{esc(dev)}</code> · SIM {sim}")


@bot.message_handler(commands=["online"])
def cmd_online(m):
    if not guard(m):
        return
    devs = all_devices()
    if not devs:
        return bot.reply_to(m, "Koi device registered nahi.")
    lines = []
    for d in devs:
        j, _ = fb_get(f"{device_root()}/{d}.json")
        last = pick(j, LAST_KEYS, 0)
        try:
            last = float(last)
            ago = f"{int((time.time() * 1000 - last) / 1000)}s pehle" if last else "kabhi nahi"
        except Exception:
            ago = "kabhi nahi"
        lines.append(f"{'🟢' if is_device_online(d) else '🔴'} <code>{esc(d)}</code> · last_seen {ago}")
    bot.reply_to(m, "<b>Presence</b>\n" + "\n".join(lines))


@bot.message_handler(commands=["check"])
def cmd_check(m):
    if not guard(m):
        return
    if not base_url():
        return bot.reply_to(m, "❌ Firebase URL set nahi hai.")
    ok, info = fb_put("meta/health.json", {"ts": int(time.time() * 1000)})
    j, err = fb_get("meta/health.json")
    devs = all_devices()
    online = [d for d in devs if is_device_online(d)]
    bot.reply_to(m, (
        f"Write: {'✅' if ok else '❌'} {esc(info)}\n"
        f"Read: {'✅' if not err else '❌ ' + esc(err)}\n"
        f"Devices: {len(devs)} · online {len(online)}\n"
        f"Outbox: {len(outbox)}"
    ))


# ─────────────────────────── SCAN / INSPECT ───────────────────────────

def discover_nodes():
    base = base_url()
    found = {}
    if not base:
        return found
    for parent in ("", "devices", "clients", "nodes", "phones", "users"):
        path = f"{parent}/.json?shallow=true" if parent else ".json?shallow=true"
        try:
            r = http_session.get(f"{base}/{path}", timeout=6)
            if r.status_code != 200:
                continue
            j = r.json()
            if isinstance(j, dict):
                for k in j.keys():
                    if k in ("meta", "config", "admins", "settings", "commands"):
                        continue
                    found.setdefault(k, parent or "ROOT")
        except Exception:
            pass
    return found


@bot.message_handler(commands=["scan"])
def cmd_scan(m):
    if not guard(m):
        return
    found = discover_nodes()
    if not found:
        return bot.reply_to(m, "Kuch nahi mila — URL/rules check karo.")
    lines = [f"<code>{esc(k)}</code> → {esc(p)}" for k, p in list(found.items())[:40]]
    bot.reply_to(m, "<b>Firebase keys</b>\n" + "\n".join(lines) +
                 "\n\n<i>/inspect &lt;key&gt; se fields dekho, /adopt &lt;key&gt; se add karo</i>")


@bot.message_handler(commands=["inspect"])
def cmd_inspect(m):
    if not guard(m):
        return
    parts = m.text.split(maxsplit=1)
    dev = parts[1].strip() if len(parts) > 1 else selected_pair()[0]
    if not dev:
        return bot.reply_to(m, "Device select nahi hai.")
    j, err = fb_get(f"{device_root()}/{dev}.json")
    raw = json.dumps(j, indent=2, ensure_ascii=False) if j is not None else (err or "null")
    bot.reply_to(m, f"<code>{esc(raw[:3500])}</code>")


@bot.message_handler(commands=["setroot"])
def cmd_setroot(m):
    if not guard(m):
        return
    args = m.text.split(maxsplit=1)
    if len(args) < 2:
        return bot.reply_to(m, f"device_root abhi: <code>{esc(device_root())}</code>")
    cfg_set("device_root", args[1].strip().strip("/"))
    bot.reply_to(m, f"🔧 device_root: <code>{esc(device_root())}</code>")


# ─────────────────────────── OUTBOX CMDS ───────────────────────────

@bot.message_handler(commands=["outbox"])
def cmd_outbox(m):
    if not guard(m):
        return
    if not outbox:
        return bot.reply_to(m, "Outbox khali hai.")
    lines = [f"<code>{esc(r['tok'])}</code> {esc(r['state'])} → {esc(r['num'])}"
             for r in list(outbox.values())[-30:]]
    bot.reply_to(m, "<b>Outbox</b>\n" + "\n".join(lines))


@bot.message_handler(commands=["retry"])
def cmd_retry(m):
    if not guard(m):
        return
    args = m.text.split(maxsplit=1)
    if len(args) < 2:
        return bot.reply_to(m, "Usage: <code>/retry TOKEN</code>")
    tok = args[1].strip().upper()
    rec = outbox.get(tok)
    if not rec:
        return bot.reply_to(m, "Token nahi mila.")
    rec["ts"] = time.time()
    threading.Thread(target=deliver, args=(rec,), daemon=True).start()
    bot.reply_to(m, f"♻️ Retry: <code>{esc(tok)}</code>")


@bot.message_handler(commands=["drop"])
def cmd_drop(m):
    if not guard(m):
        return
    args = m.text.split(maxsplit=1)
    if len(args) < 2:
        return bot.reply_to(m, "Usage: <code>/drop TOKEN</code>")
    tok = args[1].strip().upper()
    if outbox.pop(tok, None):
        save_outbox()
        bot.reply_to(m, f"🗑️ Dropped: <code>{esc(tok)}</code>")
    else:
        bot.reply_to(m, "Token nahi mila.")


# ─────────────────────────── MANUAL PUSH ───────────────────────────

@bot.message_handler(commands=["push"])
def cmd_push(m):
    if not guard(m):
        return
    parts = m.text.split(maxsplit=3)
    if len(parts) < 3:
        return bot.reply_to(m, "Usage: <code>/push &lt;number&gt; &lt;message&gt; [sim]</code>")
    num = re.sub(r"[^\d+]", "", parts[1])
    body = " ".join(parts[2:])
    sim = int(cfg_get("last_sim") or 1)
    dev = selected_pair()[0]
    if not dev:
        return bot.reply_to(m, "Device select nahi hai.")
    rec = post_pending(m.chat.id, m, dev, sim, num, body)
    threading.Thread(target=deliver, args=(rec,), daemon=True).start()


@bot.message_handler(commands=["pushall"])
def cmd_pushall(m):
    if not guard(m):
        return
    parts = m.text.split(maxsplit=2)
    if len(parts) < 3:
        return bot.reply_to(m, "Usage: <code>/pushall &lt;number&gt; &lt;message&gt;</code>")
    num = re.sub(r"[^\d+]", "", parts[1])
    body = parts[2]
    sim = int(cfg_get("last_sim") or 1)
    devs = all_devices()
    if not devs:
        return bot.reply_to(m, "Koi device nahi.")
    for d in devs:
        rec = post_pending(m.chat.id, m, d, sim, num, body)
        threading.Thread(target=deliver, args=(rec,), daemon=True).start()
    bot.reply_to(m, f"📤 {len(devs)} device par bheja.")


@bot.message_handler(commands=["pushsmart"])
def cmd_pushsmart(m):
    if not guard(m):
        return
    parts = m.text.split(maxsplit=2)
    if len(parts) < 3:
        return bot.reply_to(m, "Usage: <code>/pushsmart &lt;number&gt; &lt;message&gt;</code>")
    num = re.sub(r"[^\d+]", "", parts[1])
    body = parts[2]
    sim = int(cfg_get("last_sim") or 1)
    dev = next((d for d in all_devices() if is_device_online(d)), None)
    if not dev:
        return bot.reply_to(m, "Koi device online nahi.")
    rec = post_pending(m.chat.id, m, dev, sim, num, body)
    threading.Thread(target=deliver, args=(rec,), daemon=True).start()


# ─────────────────────────── MENU ROUTER ───────────────────────────

@bot.message_handler(func=lambda m: (m.text or "").strip() in MENU_KEYS)
def on_menu(m):
    name = MENU_KEYS[(m.text or "").strip()]
    m.text = "/" + name
    {
        "start": cmd_start, "online": cmd_online, "devices": cmd_devices,
        "sim": cmd_sim, "target": cmd_target, "check": cmd_check,
        "id": cmd_id, "info": cmd_info, "update": cmd_update,
    }[name](m)


@bot.message_handler(func=lambda m: True, content_types=["text"])
def on_text(m):
    if (m.text or "").strip().startswith("/"):
        return
    if is_admin(m):
        bot.reply_to(m, menu_for(m))


# ─────────────────────────── CHANNEL ───────────────────────────

@bot.channel_post_handler(func=lambda m: True, content_types=["text", "photo"])
def on_channel(m):
    if SOURCE_CHANNELS and m.chat.id not in [int(c) for c in SOURCE_CHANNELS]:
        print(f"[channel] ignore {m.chat.id}")
        return
    process_auto(m)


@bot.edited_channel_post_handler(func=lambda m: True, content_types=["text"])
def on_channel_edit(m):
    process_auto(m)


# ─────────────────────────── BOOT ───────────────────────────

def boot():
    load_outbox()
    threading.Thread(target=outbox_sweeper, daemon=True).start()
    me = bot.get_me()
    print(f"[boot] @{me.username} up · root={device_root()} · base={base_url() or 'NOT SET'}")
    try:
        bot.send_message(MAIN_CHAT, "♻️ <b>Bot restarted</b> — outbox restore ho gaya.")
    except Exception as e:
        print(f"[boot] notify err: {e}")


if __name__ == "__main__":
    boot()
    bot.infinity_polling(
        timeout=30,
        long_polling_timeout=25,
        skip_pending=True,
        allowed_updates=["message", "channel_post", "edited_channel_post", "callback_query"],
    )