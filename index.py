import copy
import csv
import gzip
import hashlib
import html
import io
import json
import os
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

# ───────────────────────── Config ─────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
SUPPORT_GROUP_ID = int(os.getenv("SUPPORT_GROUP_ID", "0") or 0)
OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)
DB_CHANNEL_ID = int(os.getenv("DB_CHANNEL_ID", "0") or 0)
SHOW_ADMIN_NAME = os.getenv("SHOW_ADMIN_NAME", "false").lower() in ("1", "true", "yes")
BC_BUDGET = int(os.getenv("BROADCAST_BUDGET", "45"))

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
BOT_ID = int(BOT_TOKEN.split(":")[0]) if ":" in BOT_TOKEN else 0
SECRET = hashlib.sha256(("webhook:" + BOT_TOKEN).encode()).hexdigest()[:48]

DB_FILE = "supportdb.json.gz"
WRITE_EVERY = 30
FLOOD_LIMIT = 6
FLOOD_WINDOW = 10
ACK_EVERY = 3600

DEFAULT_WELCOME = (
    "👋 <b>Hi {name}!</b>\n\n"
    "Send your message here and our support team will reply as soon as possible.\n"
    "You can send text, photos, videos, files or voice notes."
)
DEFAULT_AWAY = "🌙 Our team is offline right now. We got your message and will reply soon."
CAPTIONABLE = ("photo", "video", "document", "audio", "animation", "voice")


# ───────────────────────── Telegram API ─────────────────────────
class TGError(Exception):
    def __init__(self, code, desc, retry_after=0):
        super().__init__(f"{code}: {desc}")
        self.code, self.desc, self.retry_after = code, desc, retry_after


def _tg_req(method, data, ctype, auto_retry=True):
    req = Request(f"{API}/{method}", data=data, headers={"Content-Type": ctype})
    try:
        with urlopen(req, timeout=25) as resp:
            res = json.loads(resp.read())
    except HTTPError as e:
        try:
            res = json.loads(e.read())
        except Exception:
            raise TGError(e.code, str(e))
    if not res.get("ok"):
        ra = (res.get("parameters") or {}).get("retry_after", 0)
        if auto_retry and ra and ra <= 5:
            time.sleep(ra + 0.3)
            return _tg_req(method, data, ctype, auto_retry=False)
        raise TGError(res.get("error_code", 0), res.get("description", ""), ra)
    return res["result"]


def tg(method, _retry=True, **params):
    params = {k: v for k, v in params.items() if v is not None}
    return _tg_req(method, json.dumps(params).encode(), "application/json", _retry)


def tg_multipart(method, fields, files):
    b = uuid.uuid4().hex
    body = b""
    for k, v in fields.items():
        if v is not None:
            body += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'.encode() + str(v).encode() + b"\r\n"
    for k, (fname, data, ctype) in files.items():
        body += (f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                 f"Content-Type: {ctype}\r\n\r\n").encode() + data + b"\r\n"
    body += f"--{b}--\r\n".encode()
    return _tg_req(method, body, f"multipart/form-data; boundary={b}")


def download(file_id):
    f = tg("getFile", file_id=file_id)
    with urlopen(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{f['file_path']}", timeout=30) as resp:
        return resp.read()


def send(chat_id, text, **kw):
    return tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
              link_preview_options={"is_disabled": True}, **kw)


def reply(msg, text, **kw):
    return send(msg["chat"]["id"], text,
                reply_parameters={"message_id": msg["message_id"], "allow_sending_without_reply": True}, **kw)


def safe(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except (TGError, URLError, OSError):
        return None


# ───────────────────────── Database (pinned file in a Telegram channel) ─────────────────────────
D = None
DIRTY = [False]
PENDING = {"stats": {}, "users": {}}
_cache = {"uid": None, "raw": None}
SETS = ("banned", "blocked", "sudo")


def default_db():
    return {"users": {}, "banned": [], "blocked": [], "sudo": [], "stats": {}, "cfg": {}, "bc": None, "_w": 0}


def load():
    chat = tg("getChat", chat_id=DB_CHANNEL_ID)
    pm = chat.get("pinned_message") or {}
    doc = pm.get("document") or {}
    pin = None
    if doc.get("file_name", "").startswith("supportdb"):
        pin = pm["message_id"]
        if _cache["uid"] != doc["file_unique_id"]:
            raw = json.loads(gzip.decompress(download(doc["file_id"])))
            _cache.update(uid=doc["file_unique_id"], raw=raw)
        raw = _cache["raw"]
    elif _cache["raw"] is not None:
        raw = _cache["raw"]
    else:
        raw = default_db()

    db = copy.deepcopy(raw)
    for k, v in default_db().items():
        db.setdefault(k, v)
    for k in SETS:
        db[k] = set(db[k])
    db["pin"] = pin
    for k, n in PENDING["stats"].items():
        db["stats"][k] = db["stats"].get(k, 0) + n
    for k, p in PENDING["users"].items():
        u = db["users"].get(k)
        if u:
            u["m"] = u.get("m", 0) + p["m"]
            u["s"] = max(u.get("s", 0), p["s"])
    return db


def save(db):
    out = {k: v for k, v in db.items() if k != "pin"}
    for k in SETS:
        out[k] = sorted(db[k])
    out["_w"] = int(time.time())
    data = gzip.compress(json.dumps(out, separators=(",", ":")).encode())
    cap = (f"🗄 Support bot database · {len(out['users'])} users · {fmt_time(out['_w'])}\n"
           "⚠️ Don't delete or unpin this message.")
    res = None
    if db.get("pin"):
        try:
            res = tg_multipart("editMessageMedia", {
                "chat_id": DB_CHANNEL_ID, "message_id": db["pin"],
                "media": json.dumps({"type": "document", "media": "attach://db", "caption": cap}),
            }, {"db": (DB_FILE, data, "application/gzip")})
        except TGError as e:
            if "not modified" in e.desc.lower():
                res = True
            else:
                print("edit DB failed, re-creating:", e)
                db["pin"] = None
    if not db.get("pin"):
        res = tg_multipart("sendDocument", {"chat_id": DB_CHANNEL_ID, "caption": cap,
                                            "disable_notification": "true"},
                           {"document": (DB_FILE, data, "application/gzip")})
        tg("pinChatMessage", chat_id=DB_CHANNEL_ID, message_id=res["message_id"], disable_notification=True)
        db["pin"] = res["message_id"]
    if isinstance(res, dict) and res.get("document"):
        _cache.update(uid=res["document"]["file_unique_id"], raw=json.loads(json.dumps(out)))
    db["_w"] = out["_w"]
    PENDING["stats"].clear()
    PENDING["users"].clear()
    DIRTY[0] = False


def finish(db):
    has_pending = PENDING["stats"] or PENDING["users"]
    if DIRTY[0] or (has_pending and time.time() - db.get("_w", 0) > WRITE_EVERY):
        save(db)


def mark():
    DIRTY[0] = True


def stat(key, n=1):
    D["stats"][key] = D["stats"].get(key, 0) + n
    PENDING["stats"][key] = PENDING["stats"].get(key, 0) + n


def upsert_user(u, count=False):
    k, now = str(u["id"]), int(time.time())
    info = {"f": u.get("first_name", ""), "l": u.get("last_name", ""), "u": u.get("username", "")}
    cur = D["users"].get(k)
    new = cur is None
    if new:
        D["users"][k] = {**info, "j": now, "s": now, "m": 1 if count else 0}
        mark()
    else:
        if any(cur.get(x) != info[x] for x in info):
            cur.update(info)
            mark()
        inc = 1 if count else 0
        cur["s"], cur["m"] = now, cur.get("m", 0) + inc
        p = PENDING["users"].setdefault(k, {"m": 0, "s": 0})
        p["m"] += inc
        p["s"] = now
    if u["id"] in D["blocked"]:
        D["blocked"].discard(u["id"])
        mark()
    return new, D["users"][k]["m"]


def is_owner(uid):
    return uid == OWNER_ID


def is_sudo(uid):
    return is_owner(uid) or uid in D["sudo"]


def reachable(db):
    skip = db["banned"] | db["blocked"]
    return [int(k) for k in db["users"] if int(k) not in skip]


_flood = {}
_ack = {}
_seen_updates = deque(maxlen=500)


def flooding(uid):
    now = time.time()
    dq = _flood.setdefault(uid, deque(maxlen=FLOOD_LIMIT))
    dq.append(now)
    return len(dq) == FLOOD_LIMIT and now - dq[0] < FLOOD_WINDOW


# ───────────────────────── Text helpers ─────────────────────────
def u16(s):
    return len(s.encode("utf-16-le")) // 2


class Txt:
    def __init__(self):
        self.s, self.ent = "", []

    def add(self, text, etype=None, **extra):
        if etype and text:
            self.ent.append({"type": etype, "offset": u16(self.s), "length": u16(text), **extra})
        self.s += text
        return self

    def extend(self, text, entities):
        off = u16(self.s)
        for e in entities or []:
            e = dict(e)
            e["offset"] += off
            self.ent.append(e)
        self.s += text or ""
        return self


def full_name(first, last):
    return " ".join(x for x in (first, last) if x) or "User"


def mention(uid, name):
    return f'<a href="tg://user?id={uid}">{html.escape(name)}</a>'


def fmt_time(ts):
    if not ts:
        return "—"
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%d %b %Y, %H:%M UTC")


def user_buttons(uid, banned=False):
    b = ({"text": "✅ Unban", "callback_data": f"unban:{uid}"} if banned
         else {"text": "🚫 Ban", "callback_data": f"ban:{uid}"})
    return {"inline_keyboard": [[b, {"text": "ℹ️ Info", "callback_data": f"info:{uid}"}]]}


def header(u, new, count):
    uid = u["id"]
    t = Txt().add("📩 ").add("New message", "bold")
    if new:
        t.add("  🆕")
    t.add("\n👤 ").add("Name:", "bold").add(" ")
    t.add(full_name(u.get("first_name"), u.get("last_name")), "text_link", url=f"tg://user?id={uid}")
    t.add("\n🔗 ").add("Username:", "bold").add(" ")
    if u.get("username"):
        t.add("@" + u["username"])
    else:
        t.add("No username — tap the name to open account", "italic")
    t.add("\n🆔 ").add("User ID:", "bold").add(" ").add(str(uid), "code")
    t.add("\n📨 ").add("Total msgs:", "bold").add(f" {count}")
    return t


def uid_from_card(m):
    for e in (m.get("entities") or m.get("caption_entities") or []):
        if e.get("type") == "text_mention" and e.get("user"):
            return e["user"]["id"]
        if e.get("type") == "text_link" and e.get("url", "").startswith("tg://user?id="):
            try:
                return int(e["url"].split("=", 1)[1])
            except ValueError:
                pass
    return None


def info_text(uid):
    d = D["users"].get(str(uid))
    if not d:
        return f"❓ No user with ID <code>{uid}</code> in database."
    uname = f"@{d['u']}" if d.get("u") else "<i>No username — tap the name to open account</i>"
    status = ("🚫 Banned" if uid in D["banned"] else
              "⛔ Blocked the bot" if uid in D["blocked"] else "✅ Active")
    return (
        "ℹ️ <b>User info</b>\n"
        f"👤 <b>Name:</b> {mention(uid, full_name(d.get('f'), d.get('l')))}\n"
        f"🔗 <b>Username:</b> {uname}\n"
        f"🆔 <b>User ID:</b> <code>{uid}</code>\n"
        f"📨 <b>Messages:</b> {d.get('m', 0)}\n"
        f"📅 <b>Joined:</b> {fmt_time(d.get('j'))}\n"
        f"🕒 <b>Last seen:</b> {fmt_time(d.get('s'))}\n"
        f"📌 <b>Status:</b> {status}"
    )


# ───────────────────────── User → Support group ─────────────────────────
def on_private_message(msg):
    u = msg["from"]
    uid = u["id"]
    new, count = upsert_user(u, count=True)

    if uid in D["banned"]:
        return safe(reply, msg, "🚫 You are banned from contacting support.")
    if flooding(uid):
        return safe(reply, msg, "⏳ You're sending messages too fast. Please wait a few seconds.")

    hdr = header(u, new, count)
    kb = user_buttons(uid)
    text, cap = msg.get("text"), msg.get("caption", "")
    try:
        if text is not None and u16(hdr.s) + u16(text) < 4000:
            hdr.add("\n\n💬 ").extend(text, msg.get("entities"))
            tg("sendMessage", chat_id=SUPPORT_GROUP_ID, text=hdr.s, entities=hdr.ent,
               reply_markup=kb, link_preview_options={"is_disabled": True})
        elif any(k in msg for k in CAPTIONABLE) and u16(hdr.s) + u16(cap) < 1000:
            if cap:
                hdr.add("\n\n💬 ").extend(cap, msg.get("caption_entities"))
            tg("copyMessage", chat_id=SUPPORT_GROUP_ID, from_chat_id=uid, message_id=msg["message_id"],
               caption=hdr.s, caption_entities=hdr.ent, reply_markup=kb)
        else:
            cp = tg("copyMessage", chat_id=SUPPORT_GROUP_ID, from_chat_id=uid, message_id=msg["message_id"])
            hdr.add("\n\n↩️ ").add("Reply to this card to answer", "italic")
            tg("sendMessage", chat_id=SUPPORT_GROUP_ID, text=hdr.s, entities=hdr.ent, reply_markup=kb,
               reply_parameters={"message_id": cp["message_id"]})
    except TGError as e:
        print("forward failed:", e)
        return safe(reply, msg, "⚠️ Couldn't reach support right now. Please try again later.")

    stat("msgs_in")
    if D["cfg"].get("away"):
        safe(reply, msg, html.escape(D["cfg"].get("away_text") or DEFAULT_AWAY))
    elif time.time() - _ack.get(uid, 0) > ACK_EVERY:
        safe(reply, msg, "✅ Message sent to support. You'll get the reply right here.")
    _ack[uid] = time.time()


# ───────────────────────── Admin reply → User ─────────────────────────
def deliver(msg, uid):
    name = None
    if SHOW_ADMIN_NAME:
        name = "Support" if msg.get("sender_chat") else (msg.get("from", {}).get("first_name") or "Support")
    if "text" in msg:
        t = Txt().extend(msg["text"], msg.get("entities"))
        if name:
            t.add("\n\n— ").add(name, "italic")
        return tg("sendMessage", chat_id=uid, text=t.s, entities=t.ent)
    if name and any(k in msg for k in CAPTIONABLE):
        t = Txt().extend(msg.get("caption", ""), msg.get("caption_entities"))
        t.add("\n\n— " if msg.get("caption") else "— ").add(name, "italic")
        return tg("copyMessage", chat_id=uid, from_chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                  caption=t.s, caption_entities=t.ent)
    return tg("copyMessage", chat_id=uid, from_chat_id=msg["chat"]["id"], message_id=msg["message_id"])


def on_group_reply(msg):
    rt = msg.get("reply_to_message") or {}
    if (rt.get("from") or {}).get("id") != BOT_ID:
        return
    uid = uid_from_card(rt)
    if not uid:
        if "text" not in rt:
            safe(reply, msg, "↩️ Reply to the user card (the one with 🆔 User ID) to answer.")
        return
    if uid in D["banned"]:
        return reply(msg, "⚠️ This user is banned. Use /unban first.")
    try:
        deliver(msg, uid)
    except TGError as e:
        if e.code == 403:
            D["blocked"].add(uid)
            mark()
            return reply(msg, "❌ Not delivered — the user has blocked the bot.")
        return reply(msg, f"❌ Failed to deliver: <code>{html.escape(e.desc)}</code>")
    stat("replies_out")
    try:
        tg("setMessageReaction", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
           reaction=[{"type": "emoji", "emoji": "👍"}])
    except TGError:
        safe(reply, msg, "✅ Delivered")


# ───────────────────────── Commands ─────────────────────────
class Ctx:
    def __init__(self, msg, args, rest):
        self.msg, self.args, self.rest = msg, args, rest
        self.user = msg.get("from") or {}
        self.uid = self.user.get("id", 0)
        self.chat = msg["chat"]

    def reply(self, text, **kw):
        return reply(self.msg, text, **kw)

    @property
    def staff(self):
        return self.chat["id"] == SUPPORT_GROUP_ID or is_sudo(self.uid)


def target(c: Ctx):
    if c.args:
        try:
            return int(c.args[0])
        except ValueError:
            return None
    rt = c.msg.get("reply_to_message")
    if rt:
        f = rt.get("from") or {}
        if f.get("id") == BOT_ID:
            return uid_from_card(rt)
        if f and not f.get("is_bot"):
            return f["id"]
    return None


def perm(level):
    def deco(fn):
        def wrap(c: Ctx):
            if level == "owner" and not is_owner(c.uid):
                return c.reply("🔒 Owner only command.")
            if level == "sudo" and not is_sudo(c.uid):
                return c.reply("🔒 Sudo only command.")
            if level == "staff" and not c.staff:
                return None
            return fn(c)
        return wrap
    return deco


def cmd_start(c: Ctx):
    if c.chat["type"] != "private":
        return
    upsert_user(c.user)
    name = html.escape(c.user.get("first_name") or "there")
    text = (D["cfg"].get("welcome") or DEFAULT_WELCOME).replace("{name}", name)
    if is_sudo(c.uid):
        text += "\n\n🛠 You are staff — send /help for admin commands."
    try:
        c.reply(text)
    except TGError:
        tg("sendMessage", chat_id=c.chat["id"], text=text)


def cmd_help(c: Ctx):
    if not c.staff:
        return c.reply("Just send your message here and our support team will reply. 🙂")
    t = (
        "🛠 <b>Support staff commands</b>\n"
        "↩️ <i>Reply</i> to a user card in the group to answer them\n"
        "/info — user details (reply or ID)\n"
        "/ban · /unban — block user from support (reply or ID)\n"
        "/send <code>ID text</code> — message a user directly\n"
        "/away <code>on|off [text]</code> — auto-reply when offline\n"
        "/id — show chat / user ID\n"
    )
    if is_sudo(c.uid):
        t += (
            "\n👑 <b>Sudo commands</b>\n"
            "/stats — bot statistics\n"
            "/broadcast — reply to any message to send it to all users\n"
            "/bcresume · /bccancel — resume a stuck / stop a broadcast\n"
            "/setwelcome <code>text</code> — welcome msg ({name}, HTML ok)\n"
            "/export — users as CSV\n"
            "/sudolist — list sudo users\n"
        )
    if is_owner(c.uid):
        t += "\n🔑 <b>Owner</b>\n/addsudo · /delsudo — reply or ID\n"
    c.reply(t)


def cmd_id(c: Ctx):
    t = f"💬 Chat ID: <code>{c.chat['id']}</code>\n👤 Your ID: <code>{c.uid}</code>"
    if c.msg.get("reply_to_message"):
        x = target(Ctx(c.msg, [], ""))
        if x:
            t += f"\n🎯 Replied user ID: <code>{x}</code>"
    c.reply(t)


@perm("staff")
def cmd_info(c: Ctx):
    uid = target(c)
    if not uid:
        return c.reply("Reply to a user card or give an ID: /info 12345")
    known = str(uid) in D["users"]
    c.reply(info_text(uid), reply_markup=user_buttons(uid, uid in D["banned"]) if known else None)


def do_ban(uid, ban):
    if str(uid) not in D["users"]:
        return f"❓ User <code>{uid}</code> not found."
    if ban and is_sudo(uid):
        return "⚠️ Can't ban a sudo user."
    (D["banned"].add if ban else D["banned"].discard)(uid)
    mark()
    safe(tg, "sendMessage", chat_id=uid,
         text="🚫 You have been banned from contacting support." if ban else "✅ You can contact support again.")
    return f"{'🚫 Banned' if ban else '✅ Unbanned'} <code>{uid}</code>"


@perm("staff")
def cmd_ban(c: Ctx):
    uid = target(c)
    c.reply(do_ban(uid, True) if uid else "Reply to a user card or: /ban 12345")


@perm("staff")
def cmd_unban(c: Ctx):
    uid = target(c)
    c.reply(do_ban(uid, False) if uid else "Reply to a user card or: /unban 12345")


@perm("staff")
def cmd_send(c: Ctx):
    parts = c.rest.split(None, 1)
    if len(parts) < 2:
        return c.reply("Usage: /send &lt;user_id&gt; &lt;text&gt;")
    try:
        uid = int(parts[0])
    except ValueError:
        return c.reply("❌ Invalid user ID.")
    try:
        tg("sendMessage", chat_id=uid, text=parts[1])
        stat("replies_out")
        c.reply("✅ Sent.")
    except TGError as e:
        if e.code == 403:
            D["blocked"].add(uid)
            mark()
            return c.reply("❌ User has blocked the bot.")
        c.reply(f"❌ Failed: {html.escape(e.desc)}")


@perm("staff")
def cmd_away(c: Ctx):
    if not c.args or c.args[0].lower() not in ("on", "off"):
        st = "ON 🌙" if D["cfg"].get("away") else "OFF ☀️"
        return c.reply(f"Away mode is {st}\nUsage: /away on [custom text] | /away off")
    if c.args[0].lower() == "on":
        parts = c.rest.split(None, 1)
        D["cfg"]["away"] = True
        if len(parts) > 1:
            D["cfg"]["away_text"] = parts[1]
        c.reply("🌙 Away mode ON. Users will get an auto-reply.")
    else:
        D["cfg"]["away"] = False
        c.reply("☀️ Away mode OFF.")
    mark()


@perm("sudo")
def cmd_stats(c: Ctx):
    day = int(time.time()) - 86400
    users = D["users"].values()
    s = D["stats"]
    c.reply(
        "📊 <b>Bot Statistics</b>\n\n"
        f"👥 Total users: <b>{len(D['users'])}</b>\n"
        f"✅ Reachable: <b>{len(reachable(D))}</b>\n"
        f"⛔ Blocked the bot: <b>{len(D['blocked'])}</b>\n"
        f"🚫 Banned: <b>{len(D['banned'])}</b>\n"
        f"🆕 New (24h): <b>{sum(1 for u in users if u.get('j', 0) > day)}</b>\n"
        f"🔥 Active (24h): <b>{sum(1 for u in users if u.get('s', 0) > day)}</b>\n\n"
        f"📥 Messages received: <b>{s.get('msgs_in', 0)}</b>\n"
        f"📤 Replies sent: <b>{s.get('replies_out', 0)}</b>\n"
        f"📢 Broadcasts done: <b>{s.get('broadcasts', 0)}</b>\n\n"
        f"👑 Sudo users: <b>{len(D['sudo'])}</b>\n"
        f"🌙 Away mode: <b>{'ON' if D['cfg'].get('away') else 'OFF'}</b>"
    )


@perm("sudo")
def cmd_setwelcome(c: Ctx):
    if not c.rest:
        return c.reply("Usage: /setwelcome Hello {name}! Send your query.\n/setwelcome reset — restore default")
    if c.rest.strip().lower() == "reset":
        D["cfg"].pop("welcome", None)
        c.reply("✅ Welcome message reset.")
    else:
        D["cfg"]["welcome"] = c.rest
        c.reply("✅ Welcome message updated. Send /start in my DM to preview.")
    mark()


@perm("sudo")
def cmd_export(c: Ctx):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["user_id", "first_name", "last_name", "username", "joined", "last_seen",
                "messages", "banned", "blocked"])
    for k, d in D["users"].items():
        uid = int(k)
        w.writerow([uid, d.get("f", ""), d.get("l", ""), d.get("u", ""), fmt_time(d.get("j")),
                    fmt_time(d.get("s")), d.get("m", 0), int(uid in D["banned"]), int(uid in D["blocked"])])
    tg_multipart("sendDocument", {"chat_id": c.chat["id"], "caption": f"👥 {len(D['users'])} users"},
                 {"document": (f"users_{datetime.now():%Y%m%d}.csv", buf.getvalue().encode("utf-8"), "text/csv")})


@perm("sudo")
def cmd_sudolist(c: Ctx):
    lines = [f"🔑 Owner: <code>{OWNER_ID}</code>"]
    for uid in sorted(D["sudo"]):
        d = D["users"].get(str(uid))
        name = html.escape(full_name(d.get("f"), d.get("l"))) if d else "Sudo"
        lines.append(f"👑 {name} (<code>{uid}</code>)")
    c.reply("\n".join(lines))


@perm("owner")
def cmd_addsudo(c: Ctx):
    uid = target(c)
    if not uid:
        return c.reply("Reply to the person's message or: /addsudo 12345")
    D["sudo"].add(uid)
    mark()
    c.reply(f"👑 <code>{uid}</code> is now sudo (can use /stats & /broadcast).")


@perm("owner")
def cmd_delsudo(c: Ctx):
    uid = target(c)
    if not uid:
        return c.reply("Reply to the person's message or: /delsudo 12345")
    if uid not in D["sudo"]:
        return c.reply("That user isn't sudo.")
    D["sudo"].discard(uid)
    mark()
    c.reply(f"✅ Removed <code>{uid}</code> from sudo.")


# ───────────────────────── Broadcast (serverless-safe, resumable) ─────────────────────────
@perm("sudo")
def cmd_broadcast(c: Ctx):
    rt = c.msg.get("reply_to_message")
    if not rt:
        return c.reply("↩️ Reply to the message (text/photo/video/anything) you want to broadcast.")
    if D.get("bc"):
        return c.reply("⏳ A broadcast is already running.\n/bcresume if stuck · /bccancel to stop")
    c.reply(f"📢 Send this message to <b>{len(reachable(D))}</b> users?", reply_markup={"inline_keyboard": [[
        {"text": "✅ Send", "callback_data": f"bcy:{c.chat['id']}:{rt['message_id']}:{c.uid}"},
        {"text": "❌ Cancel", "callback_data": f"bcn:{c.uid}"},
    ]]})


def bc_save_state(state):
    safe(tg, "editMessageCaption", chat_id=DB_CHANNEL_ID, message_id=state["id"], caption=json.dumps(state))


def bc_progress(state, final=None):
    done = state["ok"] + state["fail"] + state["blk"]
    head = {"done": "✅ <b>Broadcast finished</b>", "cancel": "🛑 <b>Broadcast cancelled</b>"}.get(
        final, "📢 <b>Broadcasting…</b>")
    text = (f"{head}\n\n📊 Progress: {done}/{state['tot']}\n✅ Sent: {state['ok']}\n"
            f"⛔ Blocked: {state['blk']}\n❌ Failed: {state['fail']}\n"
            f"⏱ Time: {int(time.time()) - state['st']}s")
    if not final:
        text += "\n\n<i>Stuck for 2+ min? Use /bcresume</i>"
    safe(tg, "editMessageText", chat_id=state["sc"], message_id=state["sm"], text=text, parse_mode="HTML")


def bc_start(chat, mid, status_msg):
    ids = reachable(D)
    up = tg_multipart("sendDocument", {"chat_id": DB_CHANNEL_ID, "caption": "{}", "disable_notification": "true"},
                      {"document": ("bc_targets.json.gz", gzip.compress(json.dumps(ids).encode()),
                                    "application/gzip")})
    now = int(time.time())
    state = {"id": up["message_id"], "fid": up["document"]["file_id"], "c": chat, "m": mid,
             "cur": 0, "ok": 0, "fail": 0, "blk": 0, "tot": len(ids),
             "sc": status_msg["chat"]["id"], "sm": status_msg["message_id"], "st": now, "t": now}
    bc_save_state(state)
    D["bc"] = state["id"]
    save(D)
    return state


_targets_cache = {}


def bc_run(state):
    deadline = time.time() + BC_BUDGET
    db = load()
    if db.get("bc") != state["id"]:
        return bc_progress(state, "cancel")
    ids = _targets_cache.get(state["fid"])
    if ids is None:
        ids = json.loads(gzip.decompress(download(state["fid"])))
        _targets_cache.clear()
        _targets_cache[state["fid"]] = ids
    newly_blocked, cancelled = [], False

    while state["cur"] < state["tot"] and time.time() < deadline:
        for uid in ids[state["cur"]:state["cur"] + 30]:
            while True:
                try:
                    tg("copyMessage", _retry=False, chat_id=uid, from_chat_id=state["c"], message_id=state["m"])
                    state["ok"] += 1
                except TGError as e:
                    if e.retry_after and time.time() + e.retry_after < deadline + 15:
                        time.sleep(e.retry_after + 0.5)
                        continue
                    if e.code == 403 or "chat not found" in e.desc.lower():
                        newly_blocked.append(uid)
                        state["blk"] += 1
                    else:
                        state["fail"] += 1
                except (URLError, OSError):
                    state["fail"] += 1
                break
            state["cur"] += 1
            time.sleep(0.04)
        state["t"] = int(time.time())
        bc_save_state(state)
        bc_progress(state)
        if load().get("bc") != state["id"]:
            cancelled = True
            break

    done = state["cur"] >= state["tot"] and not cancelled
    if newly_blocked or done:
        db = load()
        db["blocked"].update(newly_blocked)
        if done and db.get("bc") == state["id"]:
            db["bc"] = None
            db["stats"]["broadcasts"] = db["stats"].get("broadcasts", 0) + 1
        save(db)
    if cancelled:
        return bc_progress(state, "cancel")
    if done:
        bc_progress(state, "done")
        return safe(tg, "deleteMessage", chat_id=DB_CHANNEL_ID, message_id=state["id"])
    kick(state, db.get("cfg", {}).get("url"))


def kick(state, url):
    if not url:
        return
    try:
        urlopen(Request(url + "?bc=1", data=json.dumps(state).encode(),
                        headers={"X-Telegram-Bot-Api-Secret-Token": SECRET,
                                 "Content-Type": "application/json"}), timeout=2)
    except Exception:
        pass


@perm("sudo")
def cmd_bcresume(c: Ctx):
    if not D.get("bc"):
        return c.reply("No broadcast to resume.")
    try:
        fw = tg("forwardMessage", chat_id=DB_CHANNEL_ID, from_chat_id=DB_CHANNEL_ID,
                message_id=D["bc"], disable_notification=True)
        safe(tg, "deleteMessage", chat_id=DB_CHANNEL_ID, message_id=fw["message_id"])
        state = json.loads(fw.get("caption") or "{}")
    except (TGError, ValueError):
        state = {}
    if not state.get("fid"):
        D["bc"] = None
        mark()
        return c.reply("❌ Broadcast data is missing. It was cleared — start a new /broadcast.")
    ago = int(time.time()) - state["t"]
    if ago < 90:
        return c.reply(f"⏳ Still running (last update {ago}s ago). Try again if it doesn't move for 2 min.")
    state["t"] = int(time.time())
    bc_save_state(state)
    c.reply("▶️ Resuming broadcast…")
    kick(state, D["cfg"].get("url"))


@perm("sudo")
def cmd_bccancel(c: Ctx):
    if not D.get("bc"):
        return c.reply("No broadcast running.")
    D["bc"] = None
    mark()
    c.reply("🛑 Broadcast will stop in a few seconds.")


COMMANDS = {
    "start": cmd_start, "help": cmd_help, "id": cmd_id,
    "info": cmd_info, "ban": cmd_ban, "unban": cmd_unban, "send": cmd_send, "away": cmd_away,
    "stats": cmd_stats, "broadcast": cmd_broadcast, "bcresume": cmd_bcresume, "bccancel": cmd_bccancel,
    "setwelcome": cmd_setwelcome, "export": cmd_export, "sudolist": cmd_sudolist,
    "addsudo": cmd_addsudo, "delsudo": cmd_delsudo,
}


# ───────────────────────── Buttons ─────────────────────────
def answer(q, text=None, alert=False):
    safe(tg, "answerCallbackQuery", callback_query_id=q["id"], text=text, show_alert=alert)


def on_callback(q):
    parts = (q.get("data") or "").split(":")
    action = parts[0]
    msg = q.get("message") or {}
    from_id = q["from"]["id"]

    if action in ("bcy", "bcn"):
        by = int(parts[-1])
        if from_id != by:
            return answer(q, "Only the person who started it can confirm.", True)
        if action == "bcn":
            answer(q, "Cancelled")
            return safe(tg, "editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                        text="❌ Broadcast cancelled.")
        if D.get("bc"):
            return answer(q, "A broadcast is already running.", True)
        answer(q, "Starting…")
        safe(tg, "editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
             text="📢 Starting broadcast…")
        state = bc_start(int(parts[1]), int(parts[2]), msg)
        return kick(state, D["cfg"].get("url"))

    in_group = (msg.get("chat") or {}).get("id") == SUPPORT_GROUP_ID
    if not (in_group or is_sudo(from_id)):
        return answer(q, "Not allowed.", True)
    try:
        uid = int(parts[1])
    except (IndexError, ValueError):
        return answer(q)

    if action == "info":
        answer(q)
        send(msg["chat"]["id"], info_text(uid), reply_parameters={"message_id": msg["message_id"]})
    elif action in ("ban", "unban"):
        res = do_ban(uid, action == "ban")
        answer(q, html.unescape(res.replace("<code>", "").replace("</code>", "")))
        safe(tg, "editMessageReplyMarkup", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
             reply_markup=user_buttons(uid, action == "ban"))
        send(msg["chat"]["id"], f"{res} — by {html.escape(q['from'].get('first_name', 'Admin'))}")


# ───────────────────────── Router ─────────────────────────
def route(update):
    if "callback_query" in update:
        return on_callback(update["callback_query"])
    msg = update.get("message")
    if not msg or not msg.get("from"):
        return
    chat = msg["chat"]
    text = msg.get("text") or ""

    if text.startswith("/"):
        first, _, rest = text.partition(" ")
        cmd, _, at = first[1:].partition("@")
        me = D["cfg"].get("username") or ""
        if at and me and at.lower() != me.lower():
            return
        fn = COMMANDS.get(cmd.lower())
        if fn:
            return fn(Ctx(msg, rest.split(), rest.strip()))

    if chat["type"] == "private":
        on_private_message(msg)
    elif chat["id"] == SUPPORT_GROUP_ID and msg.get("reply_to_message") and not text.startswith("/"):
        on_group_reply(msg)


def process(update):
    global D
    uid = update.get("update_id")
    if uid in _seen_updates:
        return
    _seen_updates.append(uid)
    DIRTY[0] = False
    D = load()
    try:
        route(update)
    finally:
        finish(D)


def setup(host, path):
    global D
    url = f"https://{host}{path}"
    me = tg("getMe")
    for cid, label in ((DB_CHANNEL_ID, "DB channel"), (SUPPORT_GROUP_ID, "support group")):
        try:
            m = tg("getChatMember", chat_id=cid, user_id=BOT_ID)
        except TGError as e:
            return f"❌ Can't access the {label} ({cid}): {e.desc}\nAdd the bot there as admin."
        if label == "DB channel" and m.get("status") != "administrator":
            return "❌ Make the bot an ADMIN in the DB channel (post, edit, delete & pin messages)."
    DIRTY[0] = False
    D = load()
    D["cfg"].update(url=url, username=me.get("username", ""))
    save(D)
    tg("setWebhook", url=url, secret_token=SECRET, allowed_updates=["message", "callback_query"],
       max_connections=1)
    safe(tg, "setMyCommands", commands=[{"command": "start", "description": "Start the bot"},
                                        {"command": "help", "description": "How to use"}])
    safe(tg, "setMyCommands", scope={"type": "chat", "chat_id": SUPPORT_GROUP_ID}, commands=[
        {"command": c, "description": d} for c, d in (
            ("info", "User info (reply / ID)"), ("ban", "Ban user"), ("unban", "Unban user"),
            ("send", "Send message to user ID"), ("away", "Away mode on/off"),
            ("stats", "Statistics (sudo)"), ("broadcast", "Broadcast (sudo)"), ("help", "All commands"))])
    return f"✅ Webhook set to {url}\nBot: @{me.get('username')}\nDatabase: OK ({len(D['users'])} users)"


# ───────────────────────── Vercel entry ─────────────────────────
class handler(BaseHTTPRequestHandler):
    def _out(self, code, text):
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = urlparse(self.path)
        qs = parse_qs(p.query)
        missing = [k for k, v in (("BOT_TOKEN", BOT_TOKEN), ("SUPPORT_GROUP_ID", SUPPORT_GROUP_ID),
                                  ("OWNER_ID", OWNER_ID), ("DB_CHANNEL_ID", DB_CHANNEL_ID)) if not v]
        if missing:
            return self._out(500, "❌ Missing env vars: " + ", ".join(missing))
        if qs.get("setup", [""])[0] == str(OWNER_ID):
            try:
                host = os.getenv("VERCEL_PROJECT_PRODUCTION_URL") or self.headers.get("Host")
                return self._out(200, setup(host, p.path))
            except Exception as e:
                return self._out(500, f"❌ Setup failed: {e}")
        self._out(200, "🤖 Support bot is running.")

    def do_POST(self):
        if self.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
            return self._out(403, "forbidden")
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        if "bc=1" in (urlparse(self.path).query or ""):
            self._out(200, "ok")
            try:
                bc_run(json.loads(raw))
            except Exception as e:
                print("broadcast error:", repr(e))
            return
        try:
            process(json.loads(raw or b"{}"))
        except Exception as e:
            print("update error:", repr(e))
        self._out(200, "ok")
