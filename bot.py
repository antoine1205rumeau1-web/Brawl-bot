import asyncio
import gzip
import io
import math
import os
import sqlite3
import statistics
import tempfile
import time
import unicodedata
import urllib.request
import zlib
import datetime as dt
from collections import Counter
from functools import lru_cache
from urllib.parse import quote

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont

load_dotenv()
DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
BRAWL_TOKEN = os.environ["BRAWL_API_TOKEN"]
CLUB_TAG = os.environ["CLUB_TAG"]
ANNOUNCE_CHANNEL_ID = int(os.getenv("ANNOUNCE_CHANNEL_ID", "0"))
LIVE_CHANNEL_ID = int(os.getenv("LIVE_CHANNEL_ID", str(ANNOUNCE_CHANNEL_ID)))
MAPS_CHANNEL_ID = int(os.getenv("MAPS_CHANNEL_ID", str(ANNOUNCE_CHANNEL_ID)))
EVENTS_CHANNEL_ID = int(os.getenv("EVENTS_CHANNEL_ID", str(ANNOUNCE_CHANNEL_ID)))
LIVE_MINUTES = int(os.getenv("LIVE_MINUTES", "2"))
DB_PATH = os.getenv("DB_PATH", "club.db")
REQUESTS_CHANNEL_ID = int(os.getenv("REQUESTS_CHANNEL_ID", str(ANNOUNCE_CHANNEL_ID)))
STAFF_ROLE_ID = int(os.getenv("STAFF_ROLE_ID", "0"))
RULES_ROLE_ID = int(os.getenv("RULES_ROLE_ID", "0"))
SENIOR_MIN = int(os.getenv("SENIOR_MIN_TROPHIES", "25000"))
VP_MIN = int(os.getenv("VP_MIN_TROPHIES", "35000"))
INACTIVE_DAYS = int(os.getenv("INACTIVE_DAYS", "7"))
RANK_CHANNEL_ID = int(os.getenv("RANK_CHANNEL_ID") or "0")
DERANK_CHANNEL_ID = int(os.getenv("DERANK_CHANNEL_ID") or RANK_CHANNEL_ID)
# IDs Discord des admins du bot (en plus de ceux qui ont « Gérer le serveur »)
ADMIN_IDS = {int(x) for x in (os.getenv("ADMIN_IDS") or "1138869731475071158,1439657663532236985,1457007642630164698")
             .replace(",", " ").split()}

BASE = os.getenv("BRAWL_API_BASE", "https://bsproxy.royaleapi.dev/v1")
CDN = "https://cdn.brawlify.com"
GOLD = 0xF5C518
GOLD_RGB = (245, 197, 24)
LIVE_TITLE = "🏆 Classement du club (live)"

MODES = {
    "gemGrab": "💎 Razzia de gemmes", "brawlBall": "⚽ Brawlball", "bounty": "⭐ Prime",
    "heist": "🔒 Braquage", "hotZone": "🔥 Zone réservée", "knockout": "🥊 Knock-out",
    "soloShowdown": "💀 Survie (solo)", "duoShowdown": "💀 Survie (duo)",
    "wipeout": "💥 Anéantissement", "payload": "🚚 Convoyeur", "basketBrawl": "🏀 Basket Brawl",
    "volleyBrawl": "🏐 Volley Brawl", "trophyThieves": "🏆 Voleurs de trophées",
    "duels": "⚔️ Duels", "bossFight": "👹 Combat de boss",
}
ROLE_FR = {"president": "Président", "vicePresident": "Vice-président", "senior": "Senior", "member": "Membre"}
ROLE_EMOJI = {"president": "👑", "vicePresident": "🛡️", "senior": "⭐", "member": "👤"}
ROLE_COLOR = {"president": GOLD_RGB, "vicePresident": (88, 160, 255), "senior": (170, 130, 255), "member": (150, 156, 180)}


def player_icon_url(i): return f"{CDN}/profile-icons/regular/{i}.png"
def brawler_icon_url(i): return f"{CDN}/brawlers/borders/{i}.png"
def map_url(i): return f"{CDN}/maps/regular/{i}.png"
def badge_url(i): return f"{CDN}/club-badges/regular/{i}.png"


# ---------- Base de données ----------
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS baseline (week TEXT, tag TEXT, name TEXT, trophies INT, PRIMARY KEY(week, tag));
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS links (discord_id INTEGER PRIMARY KEY, tag TEXT);
CREATE TABLE IF NOT EXISTS requests (id INTEGER PRIMARY KEY AUTOINCREMENT, discord_id INT, tag TEXT, name TEXT,
    wanted TEXT, motivation TEXT, status TEXT DEFAULT 'pending', message_id INT, created INT, decided_by INT);
CREATE TABLE IF NOT EXISTS rules_ack (discord_id INTEGER PRIMARY KEY, ts INT);
CREATE TABLE IF NOT EXISTS club_hist (day TEXT PRIMARY KEY, trophies INT, members INT);
CREATE TABLE IF NOT EXISTS posted (k TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS battles (tag TEXT, ts INT, friendly INT, out TEXT, tc INT, star INT, PRIMARY KEY(tag, ts));
CREATE TABLE IF NOT EXISTS roster (tag TEXT PRIMARY KEY, name TEXT, role TEXT, best INT);
CREATE TABLE IF NOT EXISTS absences (tag TEXT PRIMARY KEY, until INT, reason TEXT);
CREATE TABLE IF NOT EXISTS club_event (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, message TEXT,
    started INT, ended INT, channel_id INT, role_id INT);
CREATE TABLE IF NOT EXISTS event_snap (event_id INT, tag TEXT, name TEXT, icon INT, trophies INT,
    v3 INT, vs INT, vd INT, PRIMARY KEY(event_id, tag));
""")
db.commit()


def week_id(d=None):
    d = d or dt.date.today()
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def get_meta(k):
    r = db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else None


def set_meta(k, v):
    db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))
    db.commit()


# ---------- Client ----------
class ApiError(Exception):
    def __init__(self, status):
        self.status = status


def norm_tag(tag: str) -> str:
    return "%23" + quote(tag.strip().upper().replace("O", "0").lstrip("#"))


class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.http_session = None  # API Brawl Stars (avec clé)
        self.cdn = None           # images (SANS clé)

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession(headers={"Authorization": f"Bearer {BRAWL_TOKEN}"})
        self.cdn = aiohttp.ClientSession()
        self.add_view(RequestView())
        self.add_view(RulesView())
        await self.tree.sync()
        for t in (weekly_check, live_ranking, maps_watch, battles_watch, daily_backup, club_watch):
            t.start()

    async def api(self, path):
        async with self.http_session.get(BASE + path) as r:
            if r.status != 200:
                raise ApiError(r.status)
            return await r.json()


bot = Bot()


def is_admin(inter):
    """Permission « Gérer le serveur », ou ID (utilisateur ou rôle) dans ADMIN_IDS."""
    perms = getattr(inter.user, "guild_permissions", None)
    return bool((perms and perms.manage_guild) or inter.user.id in ADMIN_IDS
                or any(r.id in ADMIN_IDS for r in getattr(inter.user, "roles", [])))


_club_cache = {}


async def club_data():
    data = await bot.api(f"/clubs/{norm_tag(CLUB_TAG)}")
    _club_cache["data"] = data
    return data


async def club_members():
    return (await club_data())["members"]


def icon_id(m):
    return (m.get("icon") or {}).get("id")


def parse_time(s):
    return dt.datetime.strptime(s, "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=dt.timezone.utc)


def medal(i):
    return {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"`{i}.`")


def fmt(n):
    return f"{n:,}".replace(",", " ")


# ---------- Cartes image (classements avec icônes) ----------
_images = {}


async def fetch_image(url):
    if not url:
        return None
    if url in _images:
        return _images[url]
    try:
        async with bot.cdn.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
            if r.status == 200:
                img = Image.open(io.BytesIO(await r.read())).convert("RGBA")
                _images[url] = img
                return img
    except Exception:
        pass
    return None


FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "fonts")
FONT_URL = "https://raw.githubusercontent.com/notofonts/notofonts.github.io/main/fonts/NotoSans/hinted/ttf/"
TWEMOJI = "https://raw.githubusercontent.com/jdecked/twemoji/main/assets/72x72/"


def ensure_fonts():
    """Télécharge Noto Sans (accents, cyrillique...) au premier lancement."""
    os.makedirs(os.path.join(FONT_DIR, "emoji"), exist_ok=True)
    for name in ("NotoSans-Regular.ttf", "NotoSans-Bold.ttf"):
        path = os.path.join(FONT_DIR, name)
        if os.path.exists(path):
            continue
        try:
            data = urllib.request.urlopen(FONT_URL + name, timeout=30).read()
            if len(data) > 100000:
                with open(path, "wb") as fh:
                    fh.write(data)
        except Exception as err:
            print("police non téléchargée :", name, repr(err))


ensure_fonts()


@lru_cache(maxsize=None)
def font(size, bold=False):
    for cand in (os.path.join(FONT_DIR, "NotoSans-Bold.ttf" if bold else "NotoSans-Regular.ttf"),
                 "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(cand, size)
        except OSError:
            pass
    return ImageFont.load_default(size)


def _glyph_bytes(f, ch):
    im = Image.new("L", (48, 56), 0)
    ImageDraw.Draw(im).text((4, 2), ch, font=f, fill=255)
    return im.tobytes()


@lru_cache(maxsize=None)
def glyph_ok(ch):
    try:
        f = font(32)
        m = _glyph_bytes(f, ch)
        return m != _glyph_bytes(f, "\uffff") and m != _glyph_bytes(f, "\u4e00")
    except Exception:
        return True


def is_emoji_cp(c):
    return (0x1F000 <= c <= 0x1FAFF or 0x2600 <= c <= 0x27BF or 0x2300 <= c <= 0x23FF
            or c in (0x2B50, 0x2B55, 0x2B1B, 0x2B1C, 0x203C, 0x2049, 0x2B06, 0x2B07, 0x2B05))


_emoji_cache = {}


def emoji_image(seq):
    key = "-".join(f"{c:x}" for c in seq if c != 0xFE0F)
    if key in _emoji_cache:
        return _emoji_cache[key]
    path = os.path.join(FONT_DIR, "emoji", key + ".png")
    img = None
    try:
        if not os.path.exists(path):
            for name in dict.fromkeys([key, "-".join(f"{c:x}" for c in seq)]):
                try:
                    data = urllib.request.urlopen(f"{TWEMOJI}{name}.png", timeout=6).read()
                    with open(path, "wb") as fh:
                        fh.write(data)
                    break
                except Exception:
                    continue
        if os.path.exists(path):
            img = Image.open(path).convert("RGBA")
    except Exception:
        img = None
    _emoji_cache[key] = img
    return img


def text_runs(text):
    out, buf, i, n = [], [], 0, len(text)
    while i < n:
        c = ord(text[i])
        if is_emoji_cp(c):
            seq = [c]
            i += 1
            if 0x1F1E6 <= c <= 0x1F1FF and i < n and 0x1F1E6 <= ord(text[i]) <= 0x1F1FF:
                seq.append(ord(text[i]))
                i += 1
            while i < n:
                dd = ord(text[i])
                if dd == 0xFE0F or 0x1F3FB <= dd <= 0x1F3FF:
                    seq.append(dd)
                    i += 1
                elif dd == 0x200D and i + 1 < n and is_emoji_cp(ord(text[i + 1])):
                    seq += [dd, ord(text[i + 1])]
                    i += 2
                else:
                    break
            if buf:
                out.append(("t", "".join(buf)))
                buf = []
            out.append(("e", tuple(seq)))
        else:
            ch = text[i]
            i += 1
            if ch in "\u200d\ufe0f":
                continue
            if ch.isspace() or glyph_ok(ch):
                buf.append(ch)
    if buf:
        out.append(("t", "".join(buf)))
    return out


class RichDraw(ImageDraw.ImageDraw):
    """ImageDraw qui gère les accents (Noto Sans) et les emojis (Twemoji)."""

    def __init__(self, im):
        super().__init__(im)
        self._base = im

    def textlength(self, text, font=None, **kw):
        total = 0
        for kind, v in text_runs(text):
            if kind == "t":
                total += super().textlength(v, font=font, **kw)
            elif emoji_image(v):
                total += int(font.size * 1.15)
        return total

    def text(self, xy, text, fill=None, font=None, **kw):
        x, y = xy
        for kind, v in text_runs(text):
            if kind == "t":
                super().text((x, y), v, fill=fill, font=font, **kw)
                x += super().textlength(v, font=font)
            else:
                im = emoji_image(v)
                if im:
                    s = int(font.size * 1.15)
                    top = int(y + font.size * 0.6 - s / 2)
                    self._base.paste(im.resize((s, s)), (int(x), top), im.resize((s, s)))
                    x += s


def clean(name, tag=""):
    n = unicodedata.normalize("NFKC", name)
    n = "".join(c for c in n if c.isprintable() or c in "\u200d").strip()
    return n or tag


def fit(d, text, f, maxw):
    if d.textlength(text, font=f) <= maxw:
        return text
    while len(text) > 1 and d.textlength(text + "…", font=f) > maxw:
        text = text[:-1]
    return text + "…"


def render_card(title, subtitle, rows, badge=None, start=1):
    W, HEAD, ROW, IC = 640, 130, 92, 68
    img = Image.new("RGB", (W, HEAD + ROW * len(rows) + 16), (22, 24, 36))
    d = RichDraw(img)
    d.rectangle([0, 0, W, HEAD], fill=(33, 36, 55))
    d.rectangle([0, HEAD - 5, W, HEAD], fill=GOLD_RGB)
    x = 24
    if badge:
        b = badge.copy()
        b.thumbnail((84, 84))
        img.paste(b, (x, 22), b)
        x += 100
    d.text((x, 20), fit(d, title, font(38, True), W - x - 20), font=font(38, True), fill=(255, 255, 255))
    d.text((x, 76), fit(d, subtitle, font(22), W - x - 20), font=font(22), fill=(170, 176, 200))
    podium = {1: GOLD_RGB, 2: (192, 198, 210), 3: (205, 127, 50)}
    y = HEAD + 8
    for k, r in enumerate(rows):
        i = start + k
        if k % 2 == 1:
            d.rectangle([0, y, W, y + ROW], fill=(28, 30, 45))
        rf = font(34, True)
        d.text((18, y + 28), str(i), font=rf, fill=podium.get(i, (120, 126, 150)))
        mask = Image.new("L", (IC, IC), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, IC - 1, IC - 1], radius=14, fill=255)
        ix = 84
        if r.get("icon"):
            img.paste(r["icon"].resize((IC, IC)), (ix, y + 12), mask)
        else:
            d.rounded_rectangle([ix, y + 12, ix + IC - 1, y + 12 + IC - 1], radius=14, fill=(60, 64, 86))
        vf = font(34, True)
        vw = d.textlength(r["value"], font=vf)
        d.text((W - 22 - vw, y + 24), r["value"], font=vf, fill=GOLD_RGB)
        tx = ix + IC + 16
        maxw = int(W - 22 - vw - tx - 12)
        d.text((tx, y + 10), fit(d, r["name"], font(30, True), maxw), font=font(30, True), fill=(255, 255, 255))
        d.text((tx, y + 52), fit(d, r["sub"], font(21), maxw), font=font(21), fill=r.get("sub_color", (150, 156, 180)))
        y += ROW
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


async def make_cards(title, subtitle, rows, badge_id=None, prefix="classement", per=10):
    imgs = await asyncio.gather(*(fetch_image(player_icon_url(r["icon_id"]) if r.get("icon_id") else None) for r in rows))
    for r, im in zip(rows, imgs):
        r["icon"] = im
        r["name"] = clean(r["name"], r.get("tag", ""))
    badge = await fetch_image(badge_url(badge_id)) if badge_id else None
    pages = [rows[i:i + per] for i in range(0, len(rows), per)] or [[]]
    files = []
    for n, chunk in enumerate(pages):
        sub = subtitle if len(pages) == 1 else f"{subtitle}  •  {n * per + 1}-{n * per + len(chunk)}"
        buf = await asyncio.to_thread(render_card, title, sub, chunk, badge, n * per + 1)
        files.append(discord.File(buf, filename=f"{prefix}{n + 1}.png"))
    return files


def with_images(first, files):
    """Une embed par image : chaque image s'affiche en grand."""
    embeds = [first]
    first.set_image(url=f"attachment://{files[0].filename}")
    for f in files[1:]:
        e = discord.Embed(color=GOLD)
        e.set_image(url=f"attachment://{f.filename}")
        embeds.append(e)
    return embeds


def render_maps(title, cells):
    cols = 3 if len(cells) > 4 else 2
    CW, IH, TH, M = 420, 300, 96, 18
    rows_n = -(-len(cells) // cols)
    W, HEAD = cols * CW + (cols + 1) * M, 100
    H = HEAD + rows_n * (IH + TH + M) + M
    img = Image.new("RGB", (W, H), (22, 24, 36))
    d = RichDraw(img)
    d.rectangle([0, 0, W, HEAD], fill=(33, 36, 55))
    d.rectangle([0, HEAD - 5, W, HEAD], fill=GOLD_RGB)
    d.text((M + 6, 26), title, font=font(42, True), fill=(255, 255, 255))
    for k, c in enumerate(cells):
        x = M + (k % cols) * (CW + M)
        y = HEAD + M + (k // cols) * (IH + TH + M)
        d.rounded_rectangle([x, y, x + CW, y + IH + TH], radius=16, fill=(33, 36, 55))
        d.rectangle([x, y, x + CW, y + IH], fill=(40, 44, 66))
        im = c.get("img")
        if im:
            sc = min(CW / im.width, IH / im.height)
            im2 = im.resize((max(1, int(im.width * sc)), max(1, int(im.height * sc))))
            img.paste(im2, (x + (CW - im2.width) // 2, y + (IH - im2.height) // 2), im2)
        d.text((x + 16, y + IH + 10), fit(d, c["mode"], font(24, True), CW - 32), font=font(24, True), fill=GOLD_RGB)
        d.text((x + 16, y + IH + 44), fit(d, c["name"], font(32, True), CW - 32), font=font(32, True), fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


async def maps_payload(events, title, new_keys=(), upcoming=False):
    imgs = await asyncio.gather(*(fetch_image(map_url(ev["event"].get("id", 0))) for ev in events))
    cells, lines = [], []
    for ev, im in zip(events, imgs):
        info = ev["event"]
        mode = MODES.get(info.get("mode"), str(info.get("mode", "?")))
        t = int(parse_time(ev["startTime" if upcoming else "endTime"]).timestamp())
        new = "🆕 " if ev_key(ev) in new_keys else ""
        lines.append(f"{new}{mode} · **{info.get('map', '?')}** · {'début' if upcoming else 'fin'} <t:{t}:R>")
        cells.append(dict(img=im, mode=mode.split(" ", 1)[-1], name=clean(info.get("map", "?"))))
    e = discord.Embed(title=title, description="\n".join(lines), color=GOLD, timestamp=dt.datetime.now(dt.timezone.utc))
    try:
        buf = await asyncio.to_thread(render_maps, "Maps du moment" if not upcoming else "Maps à venir", cells)
        f = discord.File(buf, filename="maps.png")
        e.set_image(url="attachment://maps.png")
        return [e], [f]
    except Exception:
        return [e], []


def ev_key(ev):
    return f"{ev.get('slotId')}:{ev['event'].get('id')}:{ev['startTime']}"


# ---------- Dessins : brawlers, club ----------
SYM = {"gadget": (80, 200, 120), "star": (255, 205, 50), "hyper": (175, 95, 255), "gear": (235, 140, 70)}
OFF = (62, 66, 90)
GRAY = (150, 156, 180)
WHITE = (255, 255, 255)
SORTS = {"trophies": (lambda b: (b["trophies"], b["power"]), "trophées"),
         "power": (lambda b: (b["power"], b["trophies"]), "niveau"),
         "rank": (lambda b: (b["rank"], b["trophies"]), "rang")}


def sym(d, kind, cx, cy, r, on=True):
    col = SYM[kind] if on else OFF
    if kind == "gadget":
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col)
    elif kind == "star":
        pts = []
        for i in range(10):
            a = -math.pi / 2 + i * math.pi / 5
            rr = r * 1.35 * (1 if i % 2 == 0 else 0.45)
            pts.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))
        d.polygon(pts, fill=col)
    elif kind == "hyper":
        d.polygon([(cx, cy - r * 1.3), (cx + r, cy), (cx, cy + r * 1.3), (cx - r, cy)], fill=col)
    else:
        d.polygon([(cx + r * math.cos(i * math.pi / 3), cy + r * math.sin(i * math.pi / 3)) for i in range(6)], fill=col)


def trophy(d, x, y, s, col=GOLD_RGB):
    d.polygon([(x, y), (x + s, y), (x + s * 0.8, y + s * 0.65), (x + s * 0.2, y + s * 0.65)], fill=col)
    d.rectangle([x + s * 0.4, y + s * 0.65, x + s * 0.6, y + s * 0.85], fill=col)
    d.rectangle([x + s * 0.25, y + s * 0.85, x + s * 0.75, y + s], fill=col)


def ctext(d, cx, y, text, f, fill, maxw=None):
    if maxw:
        text = fit(d, text, f, maxw)
    d.text((cx - d.textlength(text, font=f) / 2, y), text, font=f, fill=fill)


def rounded(img, im, x, y, size, radius):
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, size - 1, size - 1], radius=radius, fill=255)
    if im:
        img.paste(im.resize((size, size)), (x, y), mask)
    else:
        ImageDraw.Draw(img).rounded_rectangle([x, y, x + size - 1, y + size - 1], radius=radius, fill=(60, 64, 86))


def power_color(pw):
    return GOLD_RGB if pw >= 11 else (175, 95, 255) if pw >= 9 else (80, 160, 255) if pw >= 7 else (120, 126, 150)


def render_brawlers(p, chunk, icons, picon, page, pages, sort_label, footer=None):
    CW, TH, M, COLS, HEAD, FOOT = 224, 258, 16, 3, 262, 76
    W = COLS * CW + (COLS + 1) * M
    rows = -(-len(chunk) // COLS)
    H = HEAD + rows * (TH + M) + M + FOOT
    img = Image.new("RGB", (W, H), (22, 24, 36))
    d = RichDraw(img)
    d.rectangle([0, 0, W, HEAD], fill=(33, 36, 55))
    d.rectangle([0, HEAD - 5, W, HEAD], fill=GOLD_RGB)
    rounded(img, picon, 24, 24, 124, 24)
    d.text((170, 18), fit(d, clean(p["name"], p["tag"]), font(44, True), W - 194), font=font(44, True), fill=WHITE)
    club = (p.get("club") or {}).get("name", "Sans club")
    d.text((170, 74), fit(d, f"{clean(club)}  •  {p['tag']}", font(22), W - 194), font=font(22), fill=GRAY)
    for k, (lab, val) in enumerate([("Trophées", fmt(p["trophies"])), ("Record", fmt(p["highestTrophies"])), ("Niveau", str(p["expLevel"]))]):
        d.text((170 + k * 176, 112), lab, font=font(18), fill=GRAY)
        d.text((170 + k * 176, 134), val, font=font(34, True), fill=GOLD_RGB)
    d.text((24, 180), fit(d, f"3v3 {fmt(p.get('3vs3Victories', 0))}   •   Solo {p.get('soloVictories', 0)}   •   Duo {p.get('duoVictories', 0)}",
                          font(23, True), W - 48), font=font(23, True), fill=WHITE)
    bs = p["brawlers"]
    totals = [("gadget", sum(len(b.get("gadgets", [])) for b in bs)), ("star", sum(len(b.get("starPowers", [])) for b in bs)),
              ("hyper", sum(len(b.get("hyperCharges", [])) for b in bs)), ("gear", sum(len(b.get("gears", [])) for b in bs))]
    x = 24
    for kind, n in totals:
        sym(d, kind, x + 10, 232, 9)
        d.text((x + 28, 218), str(n), font=font(22, True), fill=WHITE)
        x += 28 + int(d.textlength(str(n), font=font(22, True))) + 26
    d.text((x, 220), fit(d, f"{len(bs)} brawlers  •  {sum(b['power'] >= 11 for b in bs)} niv.11", font(20), W - x - 16), font=font(20), fill=GRAY)
    for k, b in enumerate(chunk):
        x = M + (k % COLS) * (CW + M)
        y = HEAD + M + (k // COLS) * (TH + M)
        pw = b["power"]
        if pw >= 11:
            d.rounded_rectangle([x, y, x + CW, y + TH], radius=18, fill=(33, 36, 55), outline=GOLD_RGB, width=3)
        else:
            d.rounded_rectangle([x, y, x + CW, y + TH], radius=18, fill=(33, 36, 55))
        rounded(img, icons[k], x + (CW - 116) // 2, y + 14, 116, 22)
        cx, cy = x + CW - 30, y + 30
        d.ellipse([cx - 22, cy - 22, cx + 22, cy + 22], fill=power_color(pw))
        pf = font(24, True)
        d.text((cx - d.textlength(str(pw), font=pf) / 2, cy - 15), str(pw), font=pf, fill=(30, 30, 40) if pw >= 11 else WHITE)
        ctext(d, x + CW / 2, y + 138, b["name"].title(), font(24, True), WHITE, CW - 16)
        s, vf = fmt(b["trophies"]), font(26, True)
        w = d.textlength(s, font=vf) + 28
        x0 = x + (CW - w) / 2
        trophy(d, x0, y + 177, 20)
        d.text((x0 + 28, y + 170), s, font=vf, fill=GOLD_RGB)
        ctext(d, x + CW / 2, y + 206, f"Rang {b['rank']}  •  Max {fmt(b['highestTrophies'])}", font(17), GRAY, CW - 16)
        slots = [("gadget", 2, len(b.get("gadgets", []))), ("star", 2, len(b.get("starPowers", []))),
                 ("hyper", 1, len(b.get("hyperCharges", []))), ("gear", 2, len(b.get("gears", [])))]
        sx = x + (CW - (7 * 26 + 3 * 8)) / 2 + 13
        for kind, tot, have in slots:
            for i in range(tot):
                sym(d, kind, sx, y + 240, 8, i < have)
                sx += 26
            sx += 8
    ly, lx = H - FOOT + 14, 24
    for kind, label in [("gadget", "gadget"), ("star", "pouvoir star"), ("hyper", "hypercharge"), ("gear", "équipement")]:
        sym(d, kind, lx + 8, ly + 11, 7)
        d.text((lx + 22, ly), label, font=font(18), fill=GRAY)
        lx += 22 + int(d.textlength(label, font=font(18))) + 18
    ctext(d, W / 2, ly + 30, footer or f"Page {page + 1}/{pages}  •  tri : {sort_label}", font(19, True), WHITE)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


async def brawler_page(p, sort, page):
    bs = sorted(p["brawlers"], key=SORTS[sort][0], reverse=True)
    per = 12
    pages = max(1, -(-len(bs) // per))
    page %= pages
    chunk = bs[page * per:(page + 1) * per]
    icons = await asyncio.gather(*(fetch_image(brawler_icon_url(b["id"])) for b in chunk))
    picon = await fetch_image(player_icon_url((p.get("icon") or {}).get("id", 0)))
    buf = await asyncio.to_thread(render_brawlers, p, chunk, icons, picon, page, pages, SORTS[sort][1])
    return discord.File(buf, filename="brawlers.png"), page


# ---------- Profil style Brawltime Ninja (menus) ----------
OUT_COL = {"W": (80, 200, 120), "L": (230, 90, 90), "D": (150, 156, 180), "N": (245, 197, 24)}
OUT_EMOJI = {"W": "🟩", "L": "🟥", "D": "⬜", "N": "🟨"}


def parse_battles(items, tag):
    out = []
    for it in items:
        b, ev, me = it.get("battle", {}), it.get("event") or {}, {}
        for g in (b.get("teams") or [b.get("players", [])]):
            for pl in g:
                if pl.get("tag") == tag:
                    me = pl.get("brawler") or {}
        out.append(dict(time=parse_time(it["battleTime"]), mode=ev.get("mode") or b.get("mode"), map=ev.get("map") or "?",
                        bid=me.get("id"), bname=me.get("name", "?").title(), res=b.get("result"), rank=b.get("rank"),
                        tc=b.get("trophyChange", 0), star=(b.get("starPlayer") or {}).get("tag") == tag))
    return out


def outcome(x):
    if x["res"] == "victory":
        return "W"
    if x["res"] == "defeat":
        return "L"
    if x["res"] == "draw":
        return "D"
    return "W" if x["tc"] > 0 else "L" if x["tc"] < 0 else "N"


def mode_name(m):
    return MODES.get(m, str(m)).split(" ", 1)[-1]


def ago(t):
    s = int((dt.datetime.now(dt.timezone.utc) - t).total_seconds())
    return f"{s // 86400} j" if s >= 86400 else f"{s // 3600} h" if s >= 3600 else f"{max(s // 60, 1)} min"


def bar(pct, n=10):
    k = round(pct / 100 * n)
    return "█" * k + "░" * (n - k)


def render_battles(p, rows, icons, page, pages):
    W, HEAD, ROW = 760, 110, 92
    img = Image.new("RGB", (W, HEAD + ROW * len(rows) + 64), (22, 24, 36))
    d = RichDraw(img)
    d.rectangle([0, 0, W, HEAD], fill=(33, 36, 55))
    d.rectangle([0, HEAD - 5, W, HEAD], fill=GOLD_RGB)
    d.text((28, 16), "Derniers combats", font=font(40, True), fill=WHITE)
    d.text((28, 68), fit(d, f"{clean(p['name'], p['tag'])}  •  {p['tag']}", font(22), W - 56), font=font(22), fill=GRAY)
    for k, x in enumerate(rows):
        y = HEAD + 10 + k * ROW
        o = outcome(x)
        col = OUT_COL[o]
        d.rounded_rectangle([12, y, W - 12, y + ROW - 10], radius=14, fill=(33, 36, 55))
        d.rounded_rectangle([12, y, 22, y + ROW - 10], radius=4, fill=col)
        rounded(img, icons[k], 36, y + 8, 66, 14)
        d.text((118, y + 8), fit(d, mode_name(x["mode"]), font(26, True), 380), font=font(26, True), fill=WHITE)
        d.text((118, y + 44), fit(d, f"{x['bname']}  •  {clean(x['map'])}", font(20), 380), font=font(20), fill=GRAY)
        label = {"victory": "Victoire", "defeat": "Défaite", "draw": "Égalité"}.get(x["res"]) or (f"Rang {x['rank']}" if x["rank"] else "—")
        lf = font(28, True)
        lw = d.textlength(label, font=lf)
        d.text((W - 30 - lw, y + 6), label, font=lf, fill=col)
        if x["star"]:
            sym(d, "star", W - 30 - lw - 22, y + 22, 9)
        sub = (f"{x['tc']:+d}  •  " if x["tc"] else "") + f"il y a {ago(x['time'])}"
        sf = font(19)
        d.text((W - 30 - d.textlength(sub, font=sf), y + 46), sub, font=sf, fill=col if x["tc"] else GRAY)
    ctext(d, W / 2, img.height - 40, f"Page {page + 1}/{pages}  •  ★ = star player", font(19, True), GRAY)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


TABS = [("profile", "🏠", "Profil", "Vue d'ensemble"), ("brawlers", "🧩", "Brawlers", "Tous ses brawlers et leur équipement"),
        ("battles", "📜", "Combats", "Ses derniers combats"), ("stats", "📊", "Stats", "Winrate par mode et par brawler"),
        ("records", "🏅", "Records", "Ses meilleurs scores"), ("club", "🏰", "Club", "Son club et son rôle")]


class ProfileView(discord.ui.View):
    def __init__(self, p, battles):
        super().__init__(timeout=900)
        self.p, self.battles = p, battles
        self.tab, self.page, self.sort, self.detail, self.message = "profile", 0, "trophies", None, None

    # --- composants ---
    def build_items(self):
        self.clear_items()
        sel = discord.ui.Select(placeholder="📂 Menu : choisis une page", row=0, options=[
            discord.SelectOption(label=lab, value=key, emoji=emo, description=desc, default=(key == self.tab))
            for key, emo, lab, desc in TABS])
        sel.callback = self.on_tab
        self.add_item(sel)
        if self.detail:
            self._btn("↩ Retour aux brawlers", self.on_back, discord.ButtonStyle.primary)
        elif self.tab in ("brawlers", "battles"):
            self._btn("◀", self.on_prev)
            self._btn("▶", self.on_next)
            if self.tab == "brawlers":
                self._btn(f"Tri : {SORTS[self.sort][1]}", self.on_sort, discord.ButtonStyle.primary)
                chunk = self.brawler_chunk()[0]
                bsel = discord.ui.Select(placeholder="🔎 Détail d'un brawler (gadgets, pouvoirs…)", row=2, options=[
                    discord.SelectOption(label=b["name"].title()[:100], value=str(b["id"]),
                                         description=f"Niv.{b['power']} · {b['trophies']} trophées")
                    for b in chunk] or [discord.SelectOption(label="Aucun", value="0")])
                bsel.callback = self.on_detail
                self.add_item(bsel)

    def _btn(self, label, cb, style=discord.ButtonStyle.secondary):
        b = discord.ui.Button(label=label, style=style, row=1)
        b.callback = cb
        self.add_item(b)

    async def apply(self, inter):
        await inter.response.defer()
        try:
            embed, files = await self.build()
        except ApiError:
            embed, files = discord.Embed(title="Erreur", description="L'API est indisponible, réessaie.", color=GOLD), []
        self.build_items()
        await inter.edit_original_response(embed=embed, attachments=files, view=self)

    async def on_tab(self, inter):
        self.tab, self.page, self.detail = inter.data["values"][0], 0, None
        await self.apply(inter)

    async def on_prev(self, inter):
        self.page -= 1
        await self.apply(inter)

    async def on_next(self, inter):
        self.page += 1
        await self.apply(inter)

    async def on_sort(self, inter):
        keys = list(SORTS)
        self.sort, self.page = keys[(keys.index(self.sort) + 1) % len(keys)], 0
        await self.apply(inter)

    async def on_detail(self, inter):
        self.detail = int(inter.data["values"][0])
        await self.apply(inter)

    async def on_back(self, inter):
        self.detail = None
        await self.apply(inter)

    async def on_timeout(self):
        for c in self.children:
            c.disabled = True
        try:
            if self.message:
                await self.message.edit(view=self)
        except discord.HTTPException:
            pass

    # --- contenu ---
    def brawler_chunk(self):
        bs = sorted(self.p["brawlers"], key=SORTS[self.sort][0], reverse=True)
        pages = max(1, -(-len(bs) // 12))
        self.page %= pages
        return bs[self.page * 12:(self.page + 1) * 12], pages

    def base(self, title):
        p = self.p
        e = discord.Embed(title=title, url=f"https://brawltime.ninja/profile/{p['tag'].lstrip('#')}", color=GOLD)
        e.set_author(name=f"{(p.get('club') or {}).get('name', 'Sans club')} • {p['tag']}",
                     icon_url=player_icon_url((p.get("icon") or {}).get("id", 0)))
        return e

    async def build(self):
        return await getattr(self, "tab_" + ("detail" if self.detail else self.tab))()

    async def tab_profile(self):
        p, bs = self.p, self.p["brawlers"]
        e = self.base(f"🏠 {p['name']}")
        e.add_field(name="🏆 Trophées", value=fmt(p["trophies"]))
        e.add_field(name="🥇 Record", value=fmt(p["highestTrophies"]))
        e.add_field(name="⭐ Niveau", value=p["expLevel"])
        e.add_field(name="⚔️ Victoires", inline=False,
                    value=f"3v3 **{fmt(p.get('3vs3Victories', 0))}** · Solo **{p.get('soloVictories', 0)}** · Duo **{p.get('duoVictories', 0)}**")
        if self.battles:
            e.add_field(name="📈 Forme récente (du plus récent au plus ancien)", inline=False,
                        value="".join(OUT_EMOJI[outcome(x)] for x in self.battles[:15]))
        e.set_footer(text="Utilise le menu ci-dessous pour naviguer 👇")
        top = sorted(bs, key=lambda b: b["trophies"], reverse=True)[:6]
        icons = await asyncio.gather(*(fetch_image(brawler_icon_url(b["id"])) for b in top))
        picon = await fetch_image(player_icon_url((p.get("icon") or {}).get("id", 0)))
        buf = await asyncio.to_thread(render_brawlers, p, top, icons, picon, 0, 1, "", "Top 6 de ses brawlers")
        e.set_image(url="attachment://profil.png")
        return e, [discord.File(buf, filename="profil.png")]

    async def tab_brawlers(self):
        chunk, pages = self.brawler_chunk()
        e = self.base(f"🧩 Brawlers de {self.p['name']}")
        e.set_footer(text="🔎 Choisis un brawler dans la 2e liste pour voir le nom de ses gadgets, pouvoirs et équipements")
        icons = await asyncio.gather(*(fetch_image(brawler_icon_url(b["id"])) for b in chunk))
        picon = await fetch_image(player_icon_url((self.p.get("icon") or {}).get("id", 0)))
        buf = await asyncio.to_thread(render_brawlers, self.p, chunk, icons, picon, self.page, pages, SORTS[self.sort][1])
        e.set_image(url="attachment://brawlers.png")
        return e, [discord.File(buf, filename="brawlers.png")]

    async def tab_detail(self):
        b = next((x for x in self.p["brawlers"] if x["id"] == self.detail), None)
        if not b:
            self.detail = None
            return await self.tab_brawlers()
        e = self.base(f"{b['name'].title()} • niveau {b['power']}")
        e.set_thumbnail(url=brawler_icon_url(b["id"]))
        e.add_field(name="🏆 Trophées", value=fmt(b["trophies"]))
        e.add_field(name="🥇 Record", value=fmt(b["highestTrophies"]))
        e.add_field(name="🎖️ Rang", value=b["rank"])

        def names(lst, extra=None):
            return "\n".join(f"• {x['name'].title()}" + (f" (niv.{x['level']})" if extra and x.get(extra) else "") for x in lst) or "Aucun"
        e.add_field(name="🔧 Gadgets", value=names(b.get("gadgets", [])))
        e.add_field(name="⭐ Pouvoirs star", value=names(b.get("starPowers", [])))
        e.add_field(name="⚙️ Équipements", value=names(b.get("gears", []), "level"))
        e.add_field(name="⚡ Hypercharge", value=names(b.get("hyperCharges", [])))
        mine = [x for x in self.battles if x["bid"] == b["id"]]
        if mine:
            w = sum(outcome(x) == "W" for x in mine)
            e.add_field(name="📜 Récemment", inline=False, value=f"{len(mine)} combats · **{w}** victoires")
        return e, []

    async def tab_battles(self):
        e = self.base(f"📜 Combats de {self.p['name']}")
        if not self.battles:
            e.description = "Aucun combat récent trouvé."
            return e, []
        per = 10
        pages = -(-len(self.battles) // per)
        self.page %= pages
        rows = self.battles[self.page * per:(self.page + 1) * per]
        icons = await asyncio.gather(*(fetch_image(brawler_icon_url(x["bid"]) if x["bid"] else None) for x in rows))
        buf = await asyncio.to_thread(render_battles, self.p, rows, icons, self.page, pages)
        e.set_image(url="attachment://combats.png")
        return e, [discord.File(buf, filename="combats.png")]

    async def tab_stats(self):
        e = self.base(f"📊 Stats de {self.p['name']}")
        played = [x for x in self.battles if outcome(x) in ("W", "L")]
        if not played:
            e.description = "Pas assez de combats récents."
            return e, []
        w = sum(outcome(x) == "W" for x in played)
        pct = round(100 * w / len(played))
        stars = sum(x["star"] for x in self.battles)
        streak, first = 0, outcome(played[0])
        for x in played:
            if outcome(x) != first:
                break
            streak += 1
        e.add_field(name="🎯 Global", inline=False, value=(
            f"`{bar(pct)}` **{pct}%** de victoires ({w}V / {len(played) - w}D)\n"
            f"⭐ **{stars}** star player · trophées **{sum(x['tc'] for x in self.battles):+d}**\n"
            f"🔥 Série en cours : **{streak}** {'victoire' if first == 'W' else 'défaite'}{'s' if streak > 1 else ''}"))

        def group(key, label):
            g = {}
            for x in played:
                k = x[key]
                g.setdefault(k, [0, 0])
                g[k][1] += 1
                g[k][0] += outcome(x) == "W"
            lines = [f"{label(k)}\n`{bar(round(100 * v[0] / v[1]))}` {round(100 * v[0] / v[1])}% ({v[0]}/{v[1]})"
                     for k, v in sorted(g.items(), key=lambda kv: -kv[1][1])[:5]]
            return "\n".join(lines)[:1000]
        e.add_field(name="🎮 Par mode", inline=False, value=group("mode", lambda k: MODES.get(k, str(k))))
        e.add_field(name="🧩 Par brawler", inline=False, value=group("bname", lambda k: f"**{k}**"))
        e.set_footer(text=f"Basé sur les {len(self.battles)} derniers combats (limite de l'API)")
        return e, []

    async def tab_records(self):
        p, bs = self.p, self.p["brawlers"]
        e = self.base(f"🏅 Records de {p['name']}")
        e.add_field(name="🥇 Record de trophées", value=fmt(p["highestTrophies"]))
        e.add_field(name="🧮 Somme des records brawlers", value=fmt(sum(b["highestTrophies"] for b in bs)))
        e.add_field(name="🏆 Championnat", value="Qualifié ✅" if p.get("isQualifiedFromChampionshipChallenge") else "Non qualifié")
        top = sorted(bs, key=lambda b: b["highestTrophies"], reverse=True)[:8]
        e.add_field(name="🔥 Meilleurs records par brawler", inline=False, value="\n".join(
            f"`{i}.` **{b['name'].title()}** : {fmt(b['highestTrophies'])} 🏆 (niv.{b['power']})" for i, b in enumerate(top, 1)))
        e.add_field(name="⚔️ Victoires", inline=False,
                    value=f"3v3 **{fmt(p.get('3vs3Victories', 0))}** · Solo **{p.get('soloVictories', 0)}** · Duo **{p.get('duoVictories', 0)}**")
        return e, []

    async def tab_club(self):
        p = self.p
        e = self.base(f"🏰 Club de {p['name']}")
        cl = p.get("club")
        if not cl:
            e.description = "Ce joueur n'est dans aucun club."
            return e, []
        c = await bot.api(f"/clubs/{norm_tag(cl['tag'])}")
        ms = sorted(c["members"], key=lambda m: m["trophies"], reverse=True)
        pos = next((i for i, m in enumerate(ms, 1) if m["tag"] == p["tag"]), None)
        me = ms[pos - 1] if pos else {}
        e.title = f"🏰 {c['name']}"
        e.description = c.get("description") or None
        e.set_thumbnail(url=badge_url(c.get("badgeId", 0)))
        e.add_field(name="🏆 Trophées", value=fmt(c["trophies"]))
        e.add_field(name="👥 Membres", value=f"{len(ms)}/30")
        e.add_field(name="📏 Requis", value=fmt(c["requiredTrophies"]))
        if pos:
            e.add_field(name="👤 Son rôle", inline=False, value=f"{ROLE_EMOJI.get(me['role'], '')} {ROLE_FR.get(me['role'], me['role'])} · n°{pos} du club")
        e.add_field(name="🥇 Top 3 du club", inline=False, value="\n".join(
            f"{medal(i)} **{m['name']}** : {fmt(m['trophies'])} 🏆" for i, m in enumerate(ms[:3], 1)))
        return e, []


def club_pages(members):
    rows = []
    for role in ("president", "vicePresident", "senior", "member"):
        ms = sorted([m for m in members if m["role"] == role], key=lambda m: -m["trophies"])
        if ms:
            rows.append(("h", role, len(ms)))
            rows += [("t", ms[i:i + 5]) for i in range(0, len(ms), 5)]
    pages, cur, tiles = [], [], 0
    for r in rows:
        if r[0] == "t" and tiles >= 6:
            carry = [cur.pop()] if cur and cur[-1][0] == "h" else []
            pages.append(cur)
            cur, tiles = carry, 0
        cur.append(r)
        tiles += r[0] == "t"
    pages.append(cur)
    return pages


def render_club(club, rows, icons, badge, first, page, pages):
    CW, TH, M, COLS, HEAD = 150, 180, 12, 5, 200
    W = COLS * CW + (COLS + 1) * M
    top = HEAD if first else 0
    H = top + 12 + sum(48 if r[0] == "h" else TH + M for r in rows) + (40 if pages > 1 else 12)
    img = Image.new("RGB", (W, H), (22, 24, 36))
    d = RichDraw(img)
    if first:
        d.rectangle([0, 0, W, HEAD], fill=(33, 36, 55))
        d.rectangle([0, HEAD - 5, W, HEAD], fill=GOLD_RGB)
        if badge:
            b = badge.copy()
            b.thumbnail((140, 140))
            img.paste(b, (24, 28), b)
        d.text((190, 20), fit(d, club["name"], font(44, True), W - 214), font=font(44, True), fill=WHITE)
        desc = (club.get("description") or "").replace("\n", " ")
        d.text((190, 76), fit(d, desc, font(20), W - 214), font=font(20), fill=GRAY)
        acc = {"open": "Ouvert", "inviteOnly": "Invitation", "closed": "Fermé"}.get(club.get("type"), "?")
        for k, (lab, val) in enumerate([("Trophées", fmt(club["trophies"])), ("Membres", f"{len(club['members'])}/30"),
                                        ("Requis", fmt(club["requiredTrophies"])), ("Accès", acc)]):
            d.text((190 + k * 156, 124), lab, font=font(18), fill=GRAY)
            d.text((190 + k * 156, 148), val, font=font(25, True), fill=GOLD_RGB)
    y = top + 12
    for r in rows:
        if r[0] == "h":
            col = ROLE_COLOR[r[1]]
            d.rectangle([M, y + 6, M + 7, y + 38], fill=col)
            d.text((M + 20, y + 4), f"{ROLE_FR[r[1]]}{'s' if r[1] != 'president' and r[2] > 1 else ''}  ({r[2]})", font=font(28, True), fill=col)
            y += 48
            continue
        for k, m in enumerate(r[1]):
            x = M + k * (CW + M)
            d.rounded_rectangle([x, y, x + CW, y + TH], radius=16, fill=(33, 36, 55))
            rounded(img, icons.get(m["tag"]), x + (CW - 96) // 2, y + 12, 96, 18)
            ctext(d, x + CW / 2, y + 116, clean(m["name"], m["tag"]), font(21, True), WHITE, CW - 14)
            s = fmt(m["trophies"])
            w = d.textlength(s, font=font(21, True)) + 22
            x0 = x + (CW - w) / 2
            trophy(d, x0, y + 149, 16)
            d.text((x0 + 22, y + 144), s, font=font(21, True), fill=GOLD_RGB)
        y += TH + M
    if pages > 1:
        ctext(d, W / 2, H - 32, f"Page {page + 1}/{pages}", font(19, True), GRAY)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


async def club_files(club):
    ms = club["members"]
    ims = await asyncio.gather(*(fetch_image(player_icon_url(icon_id(m)) if icon_id(m) else None) for m in ms))
    icons = {m["tag"]: im for m, im in zip(ms, ims)}
    badge = await fetch_image(badge_url(club.get("badgeId", 0)))
    pages = club_pages(ms)
    files = []
    for i, rows in enumerate(pages):
        buf = await asyncio.to_thread(render_club, club, rows, icons, badge, i == 0, i, len(pages))
        files.append(discord.File(buf, filename=f"club{i + 1}.png"))
    return files


# ---------- Classement du club ----------
async def ranking_payload(club, title="🏆 Classement du club", n=30):
    members = sorted(club["members"], key=lambda m: m["trophies"], reverse=True)[:n]
    total = sum(m["trophies"] for m in club["members"])
    e = discord.Embed(title=title, color=GOLD, timestamp=dt.datetime.now(dt.timezone.utc))
    e.set_footer(text=f"Mis à jour toutes les {LIVE_MINUTES} min" if "live" in title else "Données en direct")
    if club.get("badgeId"):
        e.set_thumbnail(url=badge_url(club["badgeId"]))
    try:
        rows = [dict(name=m["name"], tag=m["tag"], sub=ROLE_FR.get(m["role"], m["role"]),
                     sub_color=ROLE_COLOR.get(m["role"]), value=fmt(m["trophies"]), icon_id=icon_id(m)) for m in members]
        files = await make_cards(club["name"], f"{len(club['members'])} membres  •  {fmt(total)} trophées", rows, club.get("badgeId"))
        return with_images(e, files), files
    except Exception:
        e.description = "\n".join(
            f"{medal(i)} {ROLE_EMOJI.get(m['role'], '')} **{m['name']}** : {fmt(m['trophies'])} 🏆"
            for i, m in enumerate(members, 1))
        return [e], []


live_msg = None


@tasks.loop(minutes=LIVE_MINUTES)
async def live_ranking():
    global live_msg
    ch = bot.get_channel(LIVE_CHANNEL_ID)
    if not ch:
        return
    try:
        club = await club_data()
    except ApiError:
        return
    embeds, files = await ranking_payload(club, LIVE_TITLE)
    try:
        if live_msg is None:
            try:
                async for m in ch.history(limit=30):
                    if m.author == bot.user and m.embeds and m.embeds[0].title == LIVE_TITLE:
                        live_msg = m
                        break
            except discord.Forbidden:
                pass
        if live_msg:
            await live_msg.edit(embeds=embeds, attachments=files)
        else:
            live_msg = await ch.send(embeds=embeds, files=files)
    except discord.NotFound:
        live_msg = await ch.send(embeds=embeds, files=files)
    except discord.HTTPException:
        pass


# ---------- Meilleur joueur de la semaine ----------
def compute_gains(week, members):
    base = {r["tag"]: r for r in db.execute("SELECT tag, name, trophies FROM baseline WHERE week=?", (week,))}
    gains = [(m["tag"], m["name"], m["trophies"] - base[m["tag"]]["trophies"]) for m in members if m["tag"] in base]
    return sorted(gains, key=lambda x: x[2], reverse=True)


def save_baseline(week, members):
    for m in members:
        db.execute("INSERT OR IGNORE INTO baseline VALUES (?,?,?,?)", (week, m["tag"], m["name"], m["trophies"]))
    db.commit()


async def gains_payload(title, intro, gains, club):
    by_tag = {m["tag"]: m for m in club["members"]}
    e = discord.Embed(title=title, description=intro, color=GOLD)
    if not gains:
        e.description += "\n\nPas encore de données, reviens un peu plus tard."
        return [e], []
    top = gains[:10]
    rows = []
    for tag, name, g in top:
        m = by_tag.get(tag, {})
        rows.append(dict(name=name, tag=tag, sub=ROLE_FR.get(m.get("role"), "Membre"),
                         sub_color=(80, 200, 120) if g > 0 else (230, 90, 90) if g < 0 else (150, 156, 180),
                         value=f"{g:+d}", icon_id=icon_id(m)))
    winner = by_tag.get(top[0][0], {})
    if icon_id(winner):
        e.set_thumbnail(url=player_icon_url(icon_id(winner)))
    try:
        files = await make_cards(club["name"], "Trophées gagnés depuis lundi", rows, club.get("badgeId"), "semaine")
        return with_images(e, files), files
    except Exception:
        e.description += "\n\n" + "\n".join(f"{medal(i)} **{n}** : {g:+d} 🏆" for i, (_, n, g) in enumerate(top, 1))
        return [e], []


@tasks.loop(minutes=30)
async def weekly_check():
    try:
        club = await club_data()
    except ApiError:
        return
    members = club["members"]
    current = week_id()
    last = get_meta("last_week")
    if last != current:
        if last:
            gains = compute_gains(last, members)
            ch = bot.get_channel(ANNOUNCE_CHANNEL_ID)
            if ch and gains:
                intro = f"👑 **{gains[0][1]}** est le joueur de la semaine avec **{gains[0][2]:+d}** trophées ! Bravo !"
                embeds, files = await gains_payload(f"🏅 Joueur de la semaine ({last})", intro, gains, club)
                await ch.send(embeds=embeds, files=files)
        set_meta("last_week", current)
    save_baseline(current, members)
    db.execute("INSERT OR REPLACE INTO club_hist VALUES (?,?,?)", (dt.date.today().isoformat(), club["trophies"], len(members)))
    db.commit()


@weekly_check.before_loop
@live_ranking.before_loop
async def _wait_ready():
    await bot.wait_until_ready()


# ---------- Maps / événements du jeu ----------
@tasks.loop(minutes=2)
async def maps_watch():
    ch = bot.get_channel(MAPS_CHANNEL_ID)
    if not ch:
        return
    try:
        rot = await bot.api("/events/rotation")
    except ApiError:
        return
    now = dt.datetime.now(dt.timezone.utc)
    active = [ev for ev in rot if parse_time(ev["startTime"]) <= now]
    new = {ev_key(ev) for ev in active if not db.execute("SELECT 1 FROM posted WHERE k=?", (ev_key(ev),)).fetchone()}
    if not new:
        return
    for k in new:
        db.execute("INSERT INTO posted VALUES (?)", (k,))
    db.execute("DELETE FROM posted WHERE rowid NOT IN (SELECT rowid FROM posted ORDER BY rowid DESC LIMIT 300)")
    db.commit()
    try:
        embeds, files = await maps_payload(active, "🗺️ Nouvelles maps !", new)
        await ch.send(embeds=embeds, files=files)
    except discord.HTTPException:
        pass


@maps_watch.before_loop
async def _maps_ready():
    await bot.wait_until_ready()


# ---------- Événements de club (lancés par un admin) ----------
async def snapshot_members():
    sem = asyncio.Semaphore(5)
    members = await club_members()

    async def one(m):
        async with sem:
            try:
                p = await bot.api(f"/players/{norm_tag(m['tag'])}")
                return dict(tag=m["tag"], name=m["name"], icon=icon_id(m) or 0, trophies=p["trophies"],
                            v3=p.get("3vs3Victories", 0), vs=p.get("soloVictories", 0), vd=p.get("duoVictories", 0))
            except ApiError:
                return None

    return [r for r in await asyncio.gather(*(one(m) for m in members)) if r]


def event_stats(event_id, snap):
    base = {r["tag"]: r for r in db.execute("SELECT * FROM event_snap WHERE event_id=?", (event_id,))}
    out = []
    for s in snap:
        b = base.get(s["tag"])
        if not b:
            continue
        out.append(dict(tag=s["tag"], name=s["name"], icon=s["icon"], dt=s["trophies"] - b["trophies"],
                        d3=s["v3"] - b["v3"], ds=s["vs"] - b["vs"], dd=s["vd"] - b["vd"],
                        dv=(s["v3"] - b["v3"]) + (s["vs"] - b["vs"]) + (s["vd"] - b["vd"])))
    return sorted(out, key=lambda x: (x["dv"], x["dt"]), reverse=True)


async def event_payload(ev, stats, ended):
    active = [s for s in stats if s["dv"] > 0]
    e = discord.Embed(title=f"{'🏁' if ended else '📊'} {ev['name']} {'terminé !' if ended else '(en cours)'}", color=GOLD)
    if not stats:
        e.description = "Pas de données."
        return [e], []
    top = stats[:3]
    e.description = (f"**{len(active)}/{len(stats)}** membres ont joué  •  "
                     f"**{sum(s['dv'] for s in stats)}** victoires  •  **{sum(s['dt'] for s in stats):+d}** 🏆 au total")
    e.add_field(name="⚔️ Podium victoires", inline=False, value="\n".join(
        f"{medal(i)} **{s['name']}** : {s['dv']} (3v3 {s['d3']} · solo {s['ds']} · duo {s['dd']})"
        for i, s in enumerate(top, 1)))
    bt = sorted(stats, key=lambda x: x["dt"], reverse=True)[:3]
    e.add_field(name="📈 Meilleurs gains de trophées", inline=False, value="\n".join(
        f"{medal(i)} **{s['name']}** : {s['dt']:+d} 🏆" for i, s in enumerate(bt, 1)))
    idle = [s["name"] for s in stats if s["dv"] == 0]
    if ended and idle:
        e.add_field(name="😴 Pas joué", inline=False, value=(", ".join(idle[:12]) + (" …" if len(idle) > 12 else ""))[:1000])
    if top[0]["icon"]:
        e.set_thumbnail(url=player_icon_url(top[0]["icon"]))
    e.set_footer(text="Stats calculées avec les victoires et trophées gagnés pendant l'événement")
    rows = [dict(name=s["name"], tag=s["tag"], sub=f"3v3 {s['d3']} · solo {s['ds']} · duo {s['dd']} · {s['dt']:+d} trophées",
                 value=f"{s['dv']} V", icon_id=s["icon"]) for s in stats[:10]]
    try:
        club = await club_data()
        files = await make_cards(ev["name"], "Classement par victoires gagnées", rows, club.get("badgeId"), "event")
        return with_images(e, files), files
    except Exception:
        return [e], []


@bot.tree.command(name="event_debut", description="(Admin) Lance un événement de club : ping + suivi des stats")
@app_commands.describe(nom="Nom, ex: Sapin de Noël", message="Explication pour les joueurs",
                       role="Rôle à pinguer", salon="Salon de l'annonce (sinon le salon événements)")
@app_commands.check(is_admin)
async def event_debut(inter: discord.Interaction, nom: str, message: str,
                      role: discord.Role | None = None, salon: discord.TextChannel | None = None):
    await inter.response.defer(ephemeral=True)
    if db.execute("SELECT 1 FROM club_event WHERE ended IS NULL").fetchone():
        return await inter.followup.send("Un événement est déjà en cours. Tape /event_fin d'abord.")
    snap = await snapshot_members()
    ch = salon or bot.get_channel(EVENTS_CHANNEL_ID) or inter.channel
    cur = db.execute("INSERT INTO club_event(name, message, started, channel_id, role_id) VALUES (?,?,?,?,?)",
                     (nom, message, int(time.time()), ch.id, role.id if role else None))
    eid = cur.lastrowid
    db.executemany("INSERT INTO event_snap VALUES (?,?,?,?,?,?,?,?)",
                   [(eid, s["tag"], s["name"], s["icon"], s["trophies"], s["v3"], s["vs"], s["vd"]) for s in snap])
    db.commit()
    e = discord.Embed(title=f"🎉 {nom} : c'est parti !", description=message, color=GOLD)
    e.add_field(name="📊 Suivi automatique", inline=False,
                value="Le bot a enregistré vos trophées et victoires. À la fin : podium, stats et qui a joué !")
    e.add_field(name="Début", value=f"<t:{int(time.time())}:F>")
    await ch.send(content=role.mention if role else None, embed=e, allowed_mentions=discord.AllowedMentions(roles=True))
    await inter.followup.send(f"Événement lancé dans {ch.mention} ✅ ({len(snap)} membres suivis)")


@bot.tree.command(name="event_stats", description="Stats de l'événement de club en cours")
async def event_stats_cmd(inter: discord.Interaction):
    await inter.response.defer()
    ev = db.execute("SELECT * FROM club_event WHERE ended IS NULL").fetchone()
    if not ev:
        return await inter.followup.send("Aucun événement en cours.")
    embeds, files = await event_payload(ev, event_stats(ev["id"], await snapshot_members()), False)
    await inter.followup.send(embeds=embeds, files=files)


@bot.tree.command(name="event_fin", description="(Admin) Termine l'événement de club et annonce les résultats")
@app_commands.check(is_admin)
async def event_fin(inter: discord.Interaction):
    await inter.response.defer(ephemeral=True)
    ev = db.execute("SELECT * FROM club_event WHERE ended IS NULL").fetchone()
    if not ev:
        return await inter.followup.send("Aucun événement en cours.")
    stats = event_stats(ev["id"], await snapshot_members())
    db.execute("UPDATE club_event SET ended=? WHERE id=?", (int(time.time()), ev["id"]))
    db.commit()
    embeds, files = await event_payload(ev, stats, True)
    ch = bot.get_channel(ev["channel_id"]) or inter.channel
    mention = f"<@&{ev['role_id']}>" if ev["role_id"] else None
    await ch.send(content=mention, embeds=embeds, files=files, allowed_mentions=discord.AllowedMentions(roles=True))
    await inter.followup.send(f"Résultats postés dans {ch.mention} ✅")


# ---------- Commandes ----------
@bot.tree.command(name="club", description="Carte du club avec tous les membres et leurs rôles")
async def club_cmd(inter: discord.Interaction):
    await inter.response.defer()
    c = await club_data()
    ms = c["members"]
    e = discord.Embed(title=f"🏰 {c['name']}", description=c.get("description") or None, color=GOLD)
    e.add_field(name="🏷️ Tag", value=c["tag"])
    e.add_field(name="📊 Moyenne", value=f"{fmt(c['trophies'] // max(len(ms), 1))} 🏆")
    try:
        files = await club_files(c)
        embeds = with_images(e, files)
    except Exception as err:
        print("club image:", repr(err))
        files, embeds = [], [e]
        for role in ("president", "vicePresident", "senior", "member"):
            lst = sorted([m for m in ms if m["role"] == role], key=lambda m: m["trophies"], reverse=True)
            if lst:
                e.add_field(name=f"{ROLE_EMOJI[role]} {ROLE_FR[role]} ({len(lst)})", inline=False,
                            value=", ".join(m["name"] for m in lst)[:1000])
    await inter.followup.send(embeds=embeds, files=files)


@bot.tree.command(name="classement", description="Classement des membres du club (avec icônes)")
async def classement(inter: discord.Interaction):
    await inter.response.defer()
    embeds, files = await ranking_payload(await club_data())
    await inter.followup.send(embeds=embeds, files=files)


@bot.tree.command(name="meilleur_semaine", description="Qui a gagné le plus de trophées depuis lundi ?")
async def meilleur_semaine(inter: discord.Interaction):
    await inter.response.defer()
    club = await club_data()
    save_baseline(week_id(), club["members"])
    intro = ("Ici on compte les **trophées gagnés depuis lundi** (trophées actuels − trophées de lundi).\n"
             "Le gagnant est annoncé tout seul chaque lundi. Les nouveaux membres sont comptés dès leur arrivée.")
    embeds, files = await gains_payload(f"📈 Semaine en cours ({week_id()})", intro, compute_gains(week_id(), club["members"]), club)
    await inter.followup.send(embeds=embeds, files=files)


@bot.tree.command(name="evenements", description="Toutes les maps en rotation (1 image)")
async def evenements(inter: discord.Interaction):
    await inter.response.defer()
    rot = await bot.api("/events/rotation")
    now = dt.datetime.now(dt.timezone.utc)
    embeds, files = await maps_payload([ev for ev in rot if parse_time(ev["startTime"]) <= now], "🗺️ Maps en cours")
    await inter.followup.send(embeds=embeds, files=files)


@bot.tree.command(name="prochains", description="Prochaines maps annoncées (1 image)")
async def prochains(inter: discord.Interaction):
    await inter.response.defer()
    rot = await bot.api("/events/rotation")
    now = dt.datetime.now(dt.timezone.utc)
    nxt = [ev for ev in rot if parse_time(ev["startTime"]) > now]
    if not nxt:
        return await inter.followup.send("Aucune map à venir listée pour le moment.")
    embeds, files = await maps_payload(nxt, "⏭️ Maps à venir", upcoming=True)
    await inter.followup.send(embeds=embeds, files=files)


def analyse_battles(items, tag):
    wins = losses = draws = stars = trophy = 0
    modes, brawlers = Counter(), Counter()
    for it in items:
        b = it.get("battle", {})
        res = b.get("result")
        wins += res == "victory"
        losses += res == "defeat"
        draws += res == "draw"
        trophy += b.get("trophyChange", 0)
        if (b.get("starPlayer") or {}).get("tag") == tag:
            stars += 1
        modes[(it.get("event") or {}).get("mode") or b.get("mode")] += 1
        for g in (b.get("teams") or [b.get("players", [])]):
            for p in g:
                if p.get("tag") == tag:
                    brawlers[p["brawler"]["name"].title()] += 1
    return wins, losses, draws, stars, trophy, modes, brawlers


@bot.tree.command(name="lier", description="Lie ton compte Discord à ton tag Brawl Stars")
@app_commands.describe(tag="Ton tag, ex: #ABC123")
async def lier(inter: discord.Interaction, tag: str):
    await inter.response.defer(ephemeral=True)
    p = await bot.api(f"/players/{norm_tag(tag)}")
    db.execute("INSERT OR REPLACE INTO links VALUES (?,?)", (inter.user.id, p["tag"]))
    db.commit()
    await inter.followup.send(f"✅ Compte lié à **{p['name']}** ({p['tag']}). Tape `/joueur` sans tag pour voir ton profil.")


@bot.tree.command(name="joueur", description="Profil style Brawltime Ninja avec menus (brawlers, combats, stats, records)")
@app_commands.describe(tag="Tag ou nom d'un membre du club (vide = ton compte lié avec /lier)")
async def joueur(inter: discord.Interaction, tag: str | None = None):
    await inter.response.defer()
    if not tag:
        r = db.execute("SELECT tag FROM links WHERE discord_id=?", (inter.user.id,)).fetchone()
        if not r:
            return await inter.followup.send("Donne un tag, ou fais `/lier #TAG` une fois pour utiliser `/joueur` tout seul.")
        tag = r["tag"]
    p = await bot.api(f"/players/{norm_tag(tag)}")
    try:
        bl = await bot.api(f"/players/{norm_tag(tag)}/battlelog")
        battles = parse_battles(bl.get("items", []), p["tag"])
    except ApiError:
        battles = []
    view = ProfileView(p, battles)
    try:
        embed, files = await view.build()
    except Exception as err:
        print("joueur:", repr(err))
        embed, files = discord.Embed(title=f"👤 {p['name']}", description=f"🏆 {fmt(p['trophies'])}", color=GOLD), []
    view.build_items()
    view.message = await inter.followup.send(embed=embed, files=files, view=view)


@joueur.autocomplete("tag")
async def tag_autocomplete(inter: discord.Interaction, current: str):
    c = _club_cache.get("data")
    if not c:
        return []
    cur = current.lower()
    return [app_commands.Choice(name=f"{m['name']} ({m['tag']})"[:100], value=m["tag"])
            for m in c["members"] if cur in m["name"].lower() or cur in m["tag"].lower()][:25]


# ---------- Demandes de rang ----------
RANK_ORDER = {"member": 0, "senior": 1, "vicePresident": 2, "president": 3}
RANK_MIN = {"senior": SENIOR_MIN, "vicePresident": VP_MIN}
_players_cache = {}


def is_staff(inter):
    if is_admin(inter):
        return True
    return bool(STAFF_ROLE_ID and any(r.id == STAFF_ROLE_ID for r in getattr(inter.user, "roles", [])))


def linked_tag(user_id):
    r = db.execute("SELECT tag FROM links WHERE discord_id=?", (user_id,)).fetchone()
    return r["tag"] if r else None


async def decide(inter, req, status, reason=None):
    db.execute("UPDATE requests SET status=?, decided_by=? WHERE id=?", (status, inter.user.id, req["id"]))
    db.commit()
    ok = status == "accepted"
    e = inter.message.embeds[0]
    e.color = 0x2ECC71 if ok else 0xE74C3C
    e.add_field(name="✅ Acceptée" if ok else "❌ Refusée", inline=False,
                value=f"par {inter.user.mention}" + (f"\nRaison : {reason}" if reason else ""))
    await inter.response.edit_message(embed=e, view=None)
    wanted = ROLE_FR.get(req["wanted"], req["wanted"])
    msg = (f"🎉 Ta demande de **{wanted}** est **acceptée** ! Un chef va te promouvoir en jeu." if ok else
           f"😕 Ta demande de **{wanted}** est **refusée**." + (f"\nRaison : {reason}" if reason else "") + "\nTu pourras refaire une demande plus tard.")
    try:
        user = await bot.fetch_user(req["discord_id"])
        await user.send(msg)
    except Exception:
        pass
    await inter.channel.send(f"<@{req['discord_id']}> " + msg, allowed_mentions=discord.AllowedMentions(users=True))


class RefuseModal(discord.ui.Modal, title="Refuser la demande"):
    reason = discord.ui.TextInput(label="Raison (optionnel)", required=False, max_length=300, style=discord.TextStyle.paragraph)

    def __init__(self, req_id):
        super().__init__()
        self.req_id = req_id

    async def on_submit(self, inter: discord.Interaction):
        req = db.execute("SELECT * FROM requests WHERE id=?", (self.req_id,)).fetchone()
        if not req or req["status"] != "pending":
            return await inter.response.send_message("Déjà traitée.", ephemeral=True)
        await decide(inter, req, "refused", str(self.reason) or None)


class RequestView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    def _req(self, inter):
        return db.execute("SELECT * FROM requests WHERE message_id=?", (inter.message.id,)).fetchone()

    @discord.ui.button(label="Accepter", emoji="✅", style=discord.ButtonStyle.success, custom_id="req:accept")
    async def accept(self, inter: discord.Interaction, button: discord.ui.Button):
        if not is_staff(inter):
            return await inter.response.send_message("Réservé au staff.", ephemeral=True)
        req = self._req(inter)
        if not req or req["status"] != "pending":
            return await inter.response.send_message("Demande déjà traitée.", ephemeral=True)
        await decide(inter, req, "accepted")

    @discord.ui.button(label="Refuser", emoji="❌", style=discord.ButtonStyle.danger, custom_id="req:refuse")
    async def refuse(self, inter: discord.Interaction, button: discord.ui.Button):
        if not is_staff(inter):
            return await inter.response.send_message("Réservé au staff.", ephemeral=True)
        req = self._req(inter)
        if not req or req["status"] != "pending":
            return await inter.response.send_message("Demande déjà traitée.", ephemeral=True)
        await inter.response.send_modal(RefuseModal(req["id"]))


@bot.tree.command(name="demande_rang", description="Demande à devenir Senior ou Vice-président")
@app_commands.describe(rang="Le rang que tu veux", motivation="Pourquoi tu le mérites ? (10 à 500 caractères)",
                       tag="Ton tag (vide = compte lié avec /lier)")
@app_commands.choices(rang=[app_commands.Choice(name="Senior", value="senior"),
                            app_commands.Choice(name="Vice-président", value="vicePresident")])
async def demande_rang(inter: discord.Interaction, rang: app_commands.Choice[str],
                       motivation: app_commands.Range[str, 10, 500], tag: str | None = None):
    await inter.response.defer(ephemeral=True)
    tag = tag or linked_tag(inter.user.id)
    if not tag:
        return await inter.followup.send("Donne ton tag, ou fais `/lier #TAG` une fois.")
    p = await bot.api(f"/players/{norm_tag(tag)}")
    club = await club_data()
    ms = sorted(club["members"], key=lambda m: m["trophies"], reverse=True)
    pos = next((i for i, m in enumerate(ms, 1) if m["tag"] == p["tag"]), None)
    if not pos:
        return await inter.followup.send("Ce joueur n'est pas dans le club.")
    me, wanted = ms[pos - 1], rang.value
    if RANK_ORDER[me["role"]] >= RANK_ORDER[wanted]:
        return await inter.followup.send(f"Tu es déjà **{ROLE_FR[me['role']]}** (ou plus).")
    if db.execute("SELECT 1 FROM requests WHERE discord_id=? AND status='pending'", (inter.user.id,)).fetchone():
        return await inter.followup.send("Tu as déjà une demande en attente. Patience !")
    need = RANK_MIN[wanted]
    if me["trophies"] < need:
        return await inter.followup.send(f"Il faut au moins **{fmt(need)}** 🏆 pour être {ROLE_FR[wanted]} (tu en as {fmt(me['trophies'])}).")
    ch = bot.get_channel(REQUESTS_CHANNEL_ID)
    if not ch:
        return await inter.followup.send("Le salon des demandes n'est pas configuré (REQUESTS_CHANNEL_ID).")
    gain = next((g for t, n, g in compute_gains(week_id(), club["members"]) if t == p["tag"]), None)
    try:
        bl = parse_battles((await bot.api(f"/players/{norm_tag(tag)}/battlelog")).get("items", []), p["tag"])
    except ApiError:
        bl = []
    played = [x for x in bl if outcome(x) in ("W", "L")]
    wr = f"{round(100 * sum(outcome(x) == 'W' for x in played) / len(played))}%" if played else "?"
    cur = db.execute("INSERT INTO requests(discord_id, tag, name, wanted, motivation, created) VALUES (?,?,?,?,?,?)",
                     (inter.user.id, p["tag"], p["name"], wanted, motivation, int(time.time())))
    rid = cur.lastrowid
    e = discord.Embed(title=f"📩 Demande de {ROLE_FR[wanted]}", description=f"**Motivation :**\n{motivation}", color=GOLD,
                      url=f"https://brawltime.ninja/profile/{p['tag'].lstrip('#')}")
    e.set_thumbnail(url=player_icon_url((p.get("icon") or {}).get("id", 0)))
    e.add_field(name="👤 Joueur", value=f"{p['name']}\n`{p['tag']}`\n{inter.user.mention}")
    e.add_field(name="🎖️ Rôle", value=f"{ROLE_FR[me['role']]} → **{ROLE_FR[wanted]}**")
    e.add_field(name="🏆 Trophées", value=f"{fmt(me['trophies'])}\n✅ min. {fmt(need)}")
    e.add_field(name="📊 Place dans le club", value=f"n°{pos}/{len(ms)}")
    e.add_field(name="📈 Cette semaine", value=f"{gain:+d} 🏆" if gain is not None else "?")
    e.add_field(name="🎯 Winrate récent", value=wr)
    e.add_field(name="🕒 Dernier combat", value=f"il y a {ago(bl[0]['time'])}" if bl else "?")
    e.add_field(name="⚔️ Victoires 3v3", value=fmt(p.get("3vs3Victories", 0)))
    e.add_field(name="🧩 Brawlers niv.11", value=sum(b["power"] >= 11 for b in p["brawlers"]))
    e.set_footer(text=f"Demande #{rid} • le staff doit promouvoir en jeu après acceptation")
    msg = await ch.send(embed=e, view=RequestView())
    db.execute("UPDATE requests SET message_id=? WHERE id=?", (msg.id, rid))
    db.commit()
    await inter.followup.send(f"✅ Demande envoyée au staff ! Tu recevras la réponse en message privé (garde tes MP ouverts).")


# ---------- Rank / derank et liaison de comptes (admins) ----------
def find_rank_channel(guild, up):
    """Salon configuré, sinon un salon dont le nom contient le mot « rank » / « derank » (pas « ranked »)."""
    ch = bot.get_channel(RANK_CHANNEL_ID if up else DERANK_CHANNEL_ID)
    if ch:
        return ch
    for wanted in (("rank", "derank") if up else ("derank", "rank")):
        for c in guild.text_channels:
            name = unicodedata.normalize("NFKD", c.name).lower()
            name = "".join(x for x in name if not unicodedata.combining(x))
            if wanted in "".join(x if x.isalnum() else " " for x in name).split():
                return c
    return None


async def change_rank(inter, membre, new, raison, salon, up):
    await inter.response.defer(ephemeral=True)
    if membre.bot:
        return await inter.followup.send("C'est un bot, pas un joueur.")
    ch = salon or find_rank_channel(inter.guild, up)
    if not ch:
        return await inter.followup.send("Je ne trouve pas le salon rank/derank. Choisis-le avec l'option `salon`, "
                                         "ou mets son ID dans la variable RANK_CHANNEL_ID.")
    tag, m, notes = linked_tag(membre.id), None, []
    if not tag:
        notes.append(f"⚠️ {membre.mention} n'est pas lié : fais `/link` pour afficher son pseudo et ses trophées.")
    else:
        try:
            m = next((x for x in await club_members() if x["tag"] == tag), None)
            if not m:
                notes.append(f"⚠️ Son compte lié ({tag}) n'est pas dans le club.")
        except (ApiError, aiohttp.ClientError, asyncio.TimeoutError):
            notes.append("⚠️ API Brawl Stars indisponible : annonce postée sans ses stats.")
    old = m["role"] if m else None
    if old == "president":
        return await inter.followup.send("C'est le président du club, son rang ne peut pas être changé.")
    if old and up and RANK_ORDER[old] > RANK_ORDER[new]:
        return await inter.followup.send(f"Il est déjà **{ROLE_FR[old]}** en jeu : pour le descendre, utilise `/derank`.")
    if old and not up and RANK_ORDER[old] < RANK_ORDER[new]:
        return await inter.followup.send(f"Il est **{ROLE_FR[old]}** en jeu : pour le monter, utilise `/rank`.")
    label = f"{ROLE_EMOJI[new]} {ROLE_FR[new]}"
    e = discord.Embed(title="🎉 Promotion !" if up else "📉 Derank", color=0x2ECC71 if up else 0xE74C3C,
                      description=(f"Bravo {membre.mention}, tu passes **{label}** !" if up else f"{membre.mention} redevient **{label}**."),
                      timestamp=dt.datetime.now(dt.timezone.utc))
    if m:
        e.add_field(name="👤 Joueur", value=f"{discord.utils.escape_markdown(clean(m['name'], m['tag']))}\n`{m['tag']}`")
        e.add_field(name="🏆 Trophées", value=fmt(m["trophies"]))
        if old != new:
            e.add_field(name="🎖️ Rang", value=f"{ROLE_FR[old]} → **{ROLE_FR[new]}**")
            notes.append(f"👉 N'oublie pas de le passer **{ROLE_FR[new]}** en jeu : le bot ne peut pas le faire.")
    if raison:
        e.add_field(name="📝 Raison", value=raison, inline=False)
    e.set_thumbnail(url=player_icon_url(icon_id(m)) if m and icon_id(m) else membre.display_avatar.url)
    e.set_footer(text=f"Décision de {inter.user.display_name}")
    try:
        await ch.send(content=membre.mention, embed=e, allowed_mentions=discord.AllowedMentions(users=[membre]))
    except discord.Forbidden:
        return await inter.followup.send(f"Je n'ai pas le droit d'écrire dans {ch.mention} (il me faut : Voir le salon, "
                                         "Envoyer des messages, Intégrer des liens).")
    await inter.followup.send("\n".join([f"Annonce postée dans {ch.mention} ✅", *notes]))


@bot.tree.command(name="rank", description="(Admin) Promeut un membre et publie l'annonce dans le salon rank")
@app_commands.describe(membre="Le membre Discord (@ ou ID)", rang="Son nouveau rang",
                       raison="Raison affichée dans l'annonce (optionnel)", salon="Salon de l'annonce (sinon le salon rank)")
@app_commands.choices(rang=[app_commands.Choice(name="Senior", value="senior"),
                            app_commands.Choice(name="Vice-président", value="vicePresident")])
@app_commands.guild_only()
@app_commands.check(is_admin)
async def rank(inter: discord.Interaction, membre: discord.User, rang: app_commands.Choice[str],
               raison: app_commands.Range[str, 1, 300] | None = None, salon: discord.TextChannel | None = None):
    await change_rank(inter, membre, rang.value, raison, salon, True)


@bot.tree.command(name="derank", description="(Admin) Rétrograde un membre et publie l'annonce dans le salon derank")
@app_commands.describe(membre="Le membre Discord (@ ou ID)", rang="Son nouveau rang",
                       raison="Raison affichée dans l'annonce (optionnel)", salon="Salon de l'annonce (sinon le salon derank)")
@app_commands.choices(rang=[app_commands.Choice(name="Membre", value="member"),
                            app_commands.Choice(name="Senior", value="senior")])
@app_commands.guild_only()
@app_commands.check(is_admin)
async def derank(inter: discord.Interaction, membre: discord.User, rang: app_commands.Choice[str],
                 raison: app_commands.Range[str, 1, 300] | None = None, salon: discord.TextChannel | None = None):
    await change_rank(inter, membre, rang.value, raison, salon, False)


@bot.tree.command(name="link", description="(Admin) Lie le compte Discord d'un membre à son tag Brawl Stars")
@app_commands.describe(membre="Le membre Discord (@ ou ID)", tag="Son tag, ex: #ABC123, ou choisis son pseudo dans la liste")
@app_commands.guild_only()
@app_commands.check(is_admin)
async def link(inter: discord.Interaction, membre: discord.User, tag: str):
    await inter.response.defer(ephemeral=True)
    if membre.bot:
        return await inter.followup.send("C'est un bot, pas un joueur.")
    p = await bot.api(f"/players/{norm_tag(tag)}")
    old = linked_tag(membre.id)
    others = [r["discord_id"] for r in db.execute("SELECT discord_id FROM links WHERE tag=? AND discord_id<>?", (p["tag"], membre.id))]
    db.execute("INSERT OR REPLACE INTO links VALUES (?,?)", (membre.id, p["tag"]))
    db.commit()
    msg = f"✅ {membre.mention} est lié à **{discord.utils.escape_markdown(p['name'])}** ({p['tag']})."
    if old and old != p["tag"]:
        msg += f"\nAncien tag remplacé : {old}"
    if others:
        msg += "\n⚠️ Ce tag est aussi lié à " + ", ".join(f"<@{i}>" for i in others)
    await inter.followup.send(msg)


link.autocomplete("tag")(tag_autocomplete)


# ---------- Règlement ----------
class SafeDict(dict):
    def __missing__(self, k):
        return "{" + k + "}"


def rules_embeds():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reglement.txt")
    try:
        txt = open(path, encoding="utf-8").read()
    except OSError:
        return [discord.Embed(title="Règlement", description="Fichier reglement.txt introuvable.", color=GOLD)]
    txt = txt.format_map(SafeDict(inactif=INACTIVE_DAYS, senior_min=fmt(SENIOR_MIN), vp_min=fmt(VP_MIN)))
    title, intro, sections, cur = "Règlement", [], [], None
    for line in txt.splitlines():
        if line.startswith("## "):
            cur = [line[3:].strip(), []]
            sections.append(cur)
        elif line.startswith("# "):
            title = line[2:].strip()
        elif cur:
            cur[1].append(line)
        else:
            intro.append(line)
    embeds, e, size = [], discord.Embed(title=title, description="\n".join(intro).strip() or None, color=GOLD), 0
    for name, body in sections:
        val = "\n".join(body).strip()[:1024] or "—"
        if size + len(val) + len(name) > 5000 or len(e.fields) >= 20:
            embeds.append(e)
            e, size = discord.Embed(color=GOLD), 0
        e.add_field(name=name, value=val, inline=False)
        size += len(val) + len(name)
    embeds.append(e)
    return embeds


class RulesView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="J'ai lu et j'accepte le règlement", emoji="✅", style=discord.ButtonStyle.success, custom_id="rules:accept")
    async def accept(self, inter: discord.Interaction, button: discord.ui.Button):
        db.execute("INSERT OR REPLACE INTO rules_ack VALUES (?,?)", (inter.user.id, int(time.time())))
        db.commit()
        txt = "✅ Merci, c'est noté !"
        if RULES_ROLE_ID and inter.guild:
            role = inter.guild.get_role(RULES_ROLE_ID)
            try:
                if role:
                    await inter.user.add_roles(role, reason="Règlement accepté")
                    txt += f" Tu as reçu le rôle **{role.name}**."
            except discord.HTTPException:
                txt += " (Je n'ai pas pu te donner le rôle : un admin doit vérifier mes permissions.)"
        await inter.response.send_message(txt, ephemeral=True)


@bot.tree.command(name="reglement", description="Affiche le règlement du club")
async def reglement(inter: discord.Interaction):
    await inter.response.send_message(embeds=rules_embeds())


@bot.tree.command(name="poster_reglement", description="(Admin) Poste le règlement avec le bouton « J'accepte » dans ce salon")
@app_commands.check(is_admin)
async def poster_reglement(inter: discord.Interaction):
    await inter.response.defer(ephemeral=True)
    embeds = rules_embeds()
    for i, e in enumerate(embeds):
        await inter.channel.send(embed=e, view=RulesView() if i == len(embeds) - 1 else None)
    await inter.followup.send("Règlement posté ✅", ephemeral=True)


# ---------- Statistiques approfondies ----------
def render_hist(title, subtitle, values, bucket=5000):
    lo, hi = (min(values) // bucket) * bucket, (max(values) // bucket) * bucket
    edges = list(range(lo, hi + bucket, bucket))
    counts = [sum(1 for v in values if b <= v < b + bucket) for b in edges]
    W, HEAD, ROW = 760, 110, 52
    img = Image.new("RGB", (W, HEAD + ROW * len(edges) + 24), (22, 24, 36))
    d = RichDraw(img)
    d.rectangle([0, 0, W, HEAD], fill=(33, 36, 55))
    d.rectangle([0, HEAD - 5, W, HEAD], fill=GOLD_RGB)
    d.text((28, 14), title, font=font(38, True), fill=WHITE)
    d.text((28, 66), subtitle, font=font(22), fill=GRAY)
    mx = max(counts) or 1
    for k, (b, c) in enumerate(zip(edges, counts)):
        y = HEAD + 14 + k * ROW
        d.text((24, y + 6), f"{b // 1000}k-{(b + bucket) // 1000}k", font=font(22, True), fill=GRAY)
        w = int(440 * c / mx)
        if c:
            d.rounded_rectangle([190, y + 4, 190 + max(w, 12), y + 38], radius=8, fill=GOLD_RGB)
        d.text((190 + max(w, 12) + 14, y + 4), f"{c}", font=font(26, True), fill=WHITE)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


@bot.tree.command(name="stats_club", description="Statistiques approfondies du club (répartition, semaine, inactifs, tendance)")
async def stats_club(inter: discord.Interaction):
    await inter.response.defer()
    club = await club_data()
    ms = club["members"]
    vals = [m["trophies"] for m in ms]
    e = discord.Embed(title=f"📊 Stats de {club['name']}", color=GOLD, timestamp=dt.datetime.now(dt.timezone.utc))
    e.set_thumbnail(url=badge_url(club.get("badgeId", 0)))
    e.add_field(name="🏆 Trophées", inline=False, value=(
        f"Total **{fmt(sum(vals))}** · moyenne **{fmt(sum(vals) // len(vals))}** · médiane **{fmt(int(statistics.median(vals)))}**\n"
        f"Plus haut **{fmt(max(vals))}** · plus bas **{fmt(min(vals))}**"))
    roles = Counter(m["role"] for m in ms)
    e.add_field(name="👥 Rôles", inline=False, value=" · ".join(
        f"{ROLE_EMOJI[r]} {ROLE_FR[r]} **{roles.get(r, 0)}**" for r in ("president", "vicePresident", "senior", "member")))
    gains = compute_gains(week_id(), ms)
    if gains:
        e.add_field(name="📅 Cette semaine", inline=False, value=(
            f"Le club a gagné **{sum(g for _, _, g in gains):+d}** 🏆 au total\n"
            f"🔼 " + " · ".join(f"**{n}** {g:+d}" for _, n, g in gains[:3]) + "\n"
            f"🔽 " + " · ".join(f"**{n}** {g:+d}" for _, n, g in gains[::-1][:3])))
        idle = [n for _, n, g in gains if g == 0]
        e.add_field(name=f"😴 Inactifs cette semaine ({len(idle)})", inline=False,
                    value=(", ".join(idle[:15]) + (" …" if len(idle) > 15 else "")) or "Personne, bravo ! 🎉")
    rows = db.execute("SELECT * FROM club_hist ORDER BY day").fetchall()
    if len(rows) >= 2:
        today = dt.date.today()
        lines = []
        for days in (7, 30):
            old = [r for r in rows if r["day"] <= (today - dt.timedelta(days=days)).isoformat()]
            if old:
                lines.append(f"{days} jours : **{club['trophies'] - old[-1]['trophies']:+d}** 🏆")
        if lines:
            e.add_field(name="📈 Tendance du club", value="\n".join(lines))
    files = []
    try:
        buf = await asyncio.to_thread(render_hist, "Répartition des trophées", f"{len(ms)} membres", vals)
        files = [discord.File(buf, filename="hist.png")]
        e.set_image(url="attachment://hist.png")
    except Exception as err:
        print("hist:", repr(err))
    await inter.followup.send(embed=e, files=files)


async def fetch_players():
    cached = _players_cache.get("data")
    if cached and time.time() - cached[0] < 600:
        return cached[1]
    sem = asyncio.Semaphore(5)

    async def one(m):
        async with sem:
            try:
                return await bot.api(f"/players/{norm_tag(m['tag'])}")
            except ApiError:
                return None
    ps = [p for p in await asyncio.gather(*(one(m) for m in await club_members())) if p]
    _players_cache["data"] = (time.time(), ps)
    return ps


@bot.tree.command(name="stats_brawlers", description="Stats approfondies : collection, victoires et brawlers de tout le club")
async def stats_brawlers(inter: discord.Interaction):
    await inter.response.defer()
    ps = await fetch_players()
    if not ps:
        return await inter.followup.send("Impossible de récupérer les joueurs.")
    owned, maxed, tro = Counter(), Counter(), {}
    for p in ps:
        for b in p["brawlers"]:
            n = b["name"].title()
            owned[n] += 1
            maxed[n] += b["power"] >= 11
            tro.setdefault(n, []).append(b["trophies"])
    v3, vs, vd = (sum(p.get(k, 0) for p in ps) for k in ("3vs3Victories", "soloVictories", "duoVictories"))
    e = discord.Embed(title="🧪 Stats approfondies du club", color=GOLD, timestamp=dt.datetime.now(dt.timezone.utc))
    e.description = (f"**{len(ps)}** joueurs analysés\n⚔️ Victoires totales : 3v3 **{fmt(v3)}** · solo **{fmt(vs)}** · duo **{fmt(vd)}**\n"
                     f"🧩 **{sum(len(p['brawlers']) for p in ps) / len(ps):.0f}** brawlers en moyenne · "
                     f"**{sum(sum(b['power'] >= 11 for b in p['brawlers']) for p in ps)}** au niveau 11 en tout")

    def top(key, n=3, fmt_val=lambda v: str(v)):
        return [(p["name"], key(p)) for p in sorted(ps, key=key, reverse=True)[:n]]

    def block(lst, unit=""):
        return "\n".join(f"{medal(i)} **{n}** · {fmt(v)}{unit}" for i, (n, v) in enumerate(lst, 1))
    e.add_field(name="🥇 Plus de victoires 3v3", value=block(top(lambda p: p.get("3vs3Victories", 0))))
    e.add_field(name="🧩 Plus gros collectionneurs", value=block(top(lambda p: len(p["brawlers"])), " brawlers"))
    e.add_field(name="💎 Le plus de niv.11", value=block(top(lambda p: sum(b["power"] >= 11 for b in p["brawlers"])), " niv.11"))
    avg = sorted(((sum(v) / len(v), n) for n, v in tro.items() if len(v) >= 3), reverse=True)[:5]
    e.add_field(name="🔥 Meilleurs brawlers (moyenne de trophées)", inline=False,
                value="\n".join(f"`{i}.` **{n}** · {fmt(int(a))} 🏆" for i, (a, n) in enumerate(avg, 1)) or "—")
    e.add_field(name="❤️ Les plus possédés", value=", ".join(f"**{n}** ({c})" for n, c in owned.most_common(5)))
    e.add_field(name="👑 Les plus montés niv.11", value=", ".join(f"**{n}** ({c})" for n, c in maxed.most_common(5)))
    e.set_footer(text="Données mises en cache 10 minutes")
    await inter.followup.send(embed=e)


# ---------- Récap du staff : activité, winrate, conseils ----------
# L'API ne donne que les 25 derniers combats : le bot les enregistre toutes les 30 min pour avoir un vrai historique.
RECAP_DAYS = (7, 14, 30)
RECAP_MIN_GAMES = 10    # combats minimum pour être classé au winrate
RANKUP_GAMES = 20       # combats par semaine pour être proposé au rank up
RANKUP_WINRATE = 50     # winrate minimum (%) pour être proposé au rank up
LOW_GAMES = 5           # moins que ça par semaine = « peu actif »
NEXT_RANK = {"member": "senior", "senior": "vicePresident"}
RECAP_TABS = [("advice", "🧭", "Conseils", "Qui rank up, qui surveiller"),
              ("active", "🔥", "Plus actifs", "Nombre de combats joués"),
              ("winrate", "🎯", "Winrate", "Pourcentage de victoires"),
              ("gain", "🏆", "Trophées gagnés", "Trophées gagnés ou perdus en combat"),
              ("star", "⭐", "Star player", "Nombre de fois star player"),
              ("idle", "😴", "Moins actifs", "Dernier combat le plus ancien")]
_collect = {"lock": asyncio.Lock(), "ts": 0, "failed": set()}


def save_battles(tag, items):
    for it, x in zip(items, parse_battles(items, tag)):
        b = it.get("battle", {})
        friendly = b.get("type") == "friendly"
        tc = x["tc"]
        if not tc:  # duels : les trophées sont comptés brawler par brawler
            me = next((p for p in b.get("players") or [] if p.get("tag") == tag), {})
            tc = sum(br.get("trophyChange", 0) for br in me.get("brawlers") or [])
        db.execute("INSERT OR IGNORE INTO battles VALUES (?,?,?,?,?,?)",
                   (tag, int(x["time"].timestamp()), int(friendly), outcome(x), 0 if friendly else tc, int(x["star"] and not friendly)))


async def collect_battles(members):
    """Enregistre les derniers combats de chaque membre. Renvoie les tags dont l'API n'a pas répondu."""
    async with _collect["lock"]:
        if time.time() - _collect["ts"] < 120:
            return _collect["failed"]
        sem, failed = asyncio.Semaphore(5), set()

        async def one(tag):
            async with sem:
                try:
                    save_battles(tag, (await bot.api(f"/players/{norm_tag(tag)}/battlelog")).get("items", []))
                except Exception as err:
                    failed.add(tag)
                    if not isinstance(err, ApiError):
                        print("combats:", tag, repr(err))

        await asyncio.gather(*(one(m["tag"]) for m in members))
        db.execute("DELETE FROM battles WHERE ts<?", (int(time.time()) - 90 * 86400,))
        db.commit()
        if not get_meta("battles_since"):
            set_meta("battles_since", str(int(time.time())))
        _collect.update(ts=time.time(), failed=failed)
        return failed


@tasks.loop(minutes=30)
async def battles_watch():
    try:
        await collect_battles(await club_members())
    except Exception as err:
        print("battles_watch:", repr(err))


@battles_watch.before_loop
async def _battles_ready():
    await bot.wait_until_ready()


def recap_stats(members, days, failed):
    since = int(time.time()) - days * 86400
    agg = {r["tag"]: r for r in db.execute(
        "SELECT tag, COUNT(*) n, SUM(friendly=0 AND out='W') w, SUM(friendly=0 AND out='L') l, SUM(tc) tc, SUM(star) star, "
        "COUNT(DISTINCT ts/86400) days FROM battles WHERE ts>=? GROUP BY tag", (since,))}
    last = {r["tag"]: r["t"] for r in db.execute("SELECT tag, MAX(ts) t FROM battles GROUP BY tag")}
    out = []
    for m in members:
        a, t = agg.get(m["tag"]), last.get(m["tag"])
        w, l = (a["w"], a["l"]) if a else (0, 0)
        out.append(dict(tag=m["tag"], name=m["name"], role=m["role"], trophies=m["trophies"], icon_id=icon_id(m),
                        n=a["n"] if a else 0, w=w, l=l, wr=round(100 * w / (w + l)) if w + l else None,
                        tc=a["tc"] if a else 0, star=a["star"] if a else 0, days=min(a["days"], days) if a else 0,
                        last=t, idle=(time.time() - t) / 86400 if t else None, unknown=m["tag"] in failed))
    return out


def seen(s):
    return f"il y a {ago(dt.datetime.fromtimestamp(s['last'], dt.timezone.utc))}" if s["last"] else "aucun combat connu"


def recap_rows(stats, tab, days):
    """Lignes du classement demandé (au format de render_card)."""
    good, bad = (80, 200, 120), (230, 90, 90)
    if tab == "active":
        lst = sorted((s for s in stats if s["n"]), key=lambda s: (s["n"], s["days"]), reverse=True)
        return [dict(s, value=str(s["n"]), sub=f"a joué {s['days']} j sur {days}  •  {seen(s)}") for s in lst]
    if tab == "winrate":
        lst = sorted((s for s in stats if s["w"] + s["l"] >= RECAP_MIN_GAMES), key=lambda s: (s["w"] / (s["w"] + s["l"]), s["w"]), reverse=True)
        return [dict(s, value=f"{s['wr']}%", sub=f"{s['w']} victoires  •  {s['l']} défaites", sub_color=good if s["wr"] >= 50 else bad) for s in lst]
    if tab == "gain":
        lst = sorted((s for s in stats if s["n"]), key=lambda s: s["tc"], reverse=True)
        return [dict(s, value=f"{s['tc']:+d}", sub=f"{s['n']} combats  •  {fmt(s['trophies'])} trophées",
                     sub_color=good if s["tc"] > 0 else bad if s["tc"] < 0 else GRAY) for s in lst]
    if tab == "star":
        lst = sorted((s for s in stats if s["star"]), key=lambda s: (s["star"], -s["n"]), reverse=True)
        return [dict(s, value=str(s["star"]), sub=f"en {s['n']} combats") for s in lst]
    lst = sorted((s for s in stats if not s["unknown"]), key=lambda s: (s["last"] or 0, s["n"]))
    return [dict(s, value=seen(s).replace("il y a ", "") if s["last"] else "—",
                 sub=f"{ROLE_FR.get(s['role'], s['role'])}  •  {s['n']} combats en {days} j",
                 sub_color=bad if s["idle"] is None or s["idle"] >= INACTIVE_DAYS else GRAY) for s in lst]


def recap_advice(stats, days):
    tracked = (time.time() - int(get_meta("battles_since") or time.time())) / 86400
    need = round(RANKUP_GAMES * max(7, min(days, tracked)) / 7)
    low = round(LOW_GAMES * days / 7)
    linked = {r["tag"]: r["discord_id"] for r in db.execute("SELECT * FROM links")}

    def who(s):
        return f"**{discord.utils.escape_markdown(clean(s['name'], s['tag']))}**" + (f" <@{linked[s['tag']]}>" if s["tag"] in linked else "")

    def block(lines):
        return "\n".join(lines[:8]) + (f"\n… et {len(lines) - 8} autres" if len(lines) > 8 else "") if lines else "Personne"

    # une absence compte encore quelques jours après le retour, le temps de rejouer
    away = {r["tag"]: r for r in db.execute("SELECT * FROM absences WHERE until>?", (int(time.time()) - INACTIVE_DAYS * 86400,))}
    absent = [s for s in stats if s["tag"] in away and away[s["tag"]]["until"] > time.time()]
    known = [s for s in stats if not s["unknown"] and s["role"] != "president"]
    out = sorted((s for s in known if s["tag"] not in away and (s["idle"] is None or s["idle"] >= INACTIVE_DAYS)), key=lambda s: s["last"] or 0)
    few = sorted((s for s in known if s not in out and s["tag"] not in away and s["n"] < low), key=lambda s: s["n"])
    up = sorted((s for s in known if s["role"] in NEXT_RANK and s["trophies"] >= RANK_MIN[NEXT_RANK[s["role"]]] and s["n"] >= need
                 and s["w"] + s["l"] >= RECAP_MIN_GAMES and s["wr"] >= RANKUP_WINRATE and s not in out), key=lambda s: s["n"], reverse=True)
    return (f"**⬆️ À rank up ({len(up)})**\n" + block([f"{who(s)} → {ROLE_EMOJI[NEXT_RANK[s['role']]]} {ROLE_FR[NEXT_RANK[s['role']]]} · "
                                                     f"{s['n']} combats · {s['wr']}% · {fmt(s['trophies'])} 🏆" for s in up]) +
            f"\n\n**🚪 Inactifs depuis {INACTIVE_DAYS} jours ou plus ({len(out)})**\n" +
            block([f"{who(s)} · {ROLE_FR.get(s['role'], s['role'])} · {'dernier combat ' if s['last'] else ''}{seen(s)}" for s in out]) +
            f"\n\n**👀 Peu actifs ({len(few)})**\n" +
            block([f"{who(s)} · {ROLE_FR.get(s['role'], s['role'])} · {s['n']} combats en {days} j" for s in few]) +
            (f"\n\n**🏖️ Absences prévenues ({len(absent)})**\n" +
             block([f"{who(s)} · jusqu'au <t:{away[s['tag']]['until']}:d>" +
                    (f" · {discord.utils.escape_markdown(away[s['tag']]['reason'][:60])}" if away[s["tag"]]["reason"] else "") for s in absent]) if absent else "") +
            f"\n\n*Rank up = assez de trophées, au moins {need} combats et {RANKUP_WINRATE}% de winrate. Peu actif = moins de {low} combats. "
            "Le bot ne connaît ni le comportement ni les absences non déclarées avec /absence : vérifie avant d'exclure.*")


class RecapView(discord.ui.View):
    def __init__(self, inter, club, failed):
        super().__init__(timeout=840)
        self.inter, self.club, self.failed = inter, club, failed
        self.tab, self.days, self.page, self.pages = "advice", RECAP_DAYS[0], 0, 1

    def build_items(self):
        self.clear_items()
        sel = discord.ui.Select(placeholder="📂 Choisis un classement", row=0, options=[
            discord.SelectOption(label=lab, value=key, emoji=emo, description=desc, default=key == self.tab)
            for key, emo, lab, desc in RECAP_TABS])
        sel.callback = self.on_tab
        self.add_item(sel)
        for d in RECAP_DAYS:
            b = discord.ui.Button(label=f"{d} jours", row=1, disabled=d == self.days,
                                  style=discord.ButtonStyle.primary if d == self.days else discord.ButtonStyle.secondary)
            b.callback = self.day_callback(d)
            self.add_item(b)
        if self.pages > 1:
            for label, step in (("◀", -1), ("▶", 1)):
                b = discord.ui.Button(label=label, row=2)
                b.callback = self.page_callback(step)
                self.add_item(b)

    async def on_tab(self, inter):
        self.tab, self.page = inter.data["values"][0], 0
        await self.apply(inter)

    def day_callback(self, d):
        async def cb(inter):
            self.days, self.page = d, 0
            await self.apply(inter)
        return cb

    def page_callback(self, step):
        async def cb(inter):
            self.page += step
            await self.apply(inter)
        return cb

    async def apply(self, inter):
        self.inter = inter
        await inter.response.defer()
        embed, files = await self.build()
        await inter.edit_original_response(embed=embed, attachments=files, view=self)

    async def on_timeout(self):
        try:
            await self.inter.edit_original_response(view=None)
        except discord.HTTPException:
            pass

    async def build(self):
        stats = recap_stats(self.club["members"], self.days, self.failed)
        _, emo, label, desc = next(t for t in RECAP_TABS if t[0] == self.tab)
        e = discord.Embed(title=f"{emo} Récap : {label} ({self.days} jours)", color=GOLD)
        since = int(get_meta("battles_since") or time.time())
        notes = []
        if time.time() - since < self.days * 86400:
            notes.append(f"Suivi des combats commencé le {dt.datetime.fromtimestamp(since):%d/%m} : avant, seuls les 25 derniers combats de chacun sont connus.")
        if self.failed:
            notes.append(f"Données indisponibles pour {len(self.failed)} membre(s), ignorés dans les conseils.")
        if notes:
            e.set_footer(text="\n".join(notes))
        self.pages, files = 1, []
        if self.tab == "advice":
            e.description = recap_advice(stats, self.days)
        else:
            rows = recap_rows(stats, self.tab, self.days)
            e.description = desc + (f" (au moins {RECAP_MIN_GAMES} combats, hors amicaux)" if self.tab == "winrate" else "")
            if not rows:
                e.description += "\n\nPas encore assez de données."
            else:
                self.pages = -(-len(rows) // 10)
                self.page %= self.pages
                start = self.page * 10
                chunk = rows[start:start + 10]
                imgs = await asyncio.gather(*(fetch_image(player_icon_url(r["icon_id"]) if r["icon_id"] else None) for r in chunk))
                for r, im in zip(chunk, imgs):
                    r["icon"], r["name"] = im, clean(r["name"], r["tag"])
                badge = await fetch_image(badge_url(self.club["badgeId"])) if self.club.get("badgeId") else None
                try:
                    buf = await asyncio.to_thread(render_card, label, f"{self.days} derniers jours  •  page {self.page + 1}/{self.pages}", chunk, badge, start + 1)
                    files = [discord.File(buf, filename="recap.png")]
                    e.set_image(url="attachment://recap.png")
                except Exception as err:
                    print("recap:", repr(err))
                    e.description += "\n\n" + "\n".join(f"{medal(i)} **{r['name']}** · {r['value']} · {r['sub']}" for i, r in enumerate(chunk, start + 1))
        self.build_items()
        return e, files


@bot.tree.command(name="recap", description="(Admin) Classements d'activité et de winrate + conseils : qui rank up, qui surveiller")
@app_commands.guild_only()
@app_commands.check(is_admin)
async def recap(inter: discord.Interaction):
    await inter.response.defer(ephemeral=True)
    club = await club_data()
    view = RecapView(inter, club, await collect_battles(club["members"]))
    embed, files = await view.build()
    await inter.followup.send(embed=embed, files=files, view=view)


# ---------- Sauvegarde / restauration (pour changer d'hébergeur) ----------
BACKUP_MAX = 200 * 1024 * 1024


def dump_db():
    """Copie complète de la base, compressée."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "club.db")
        copy = sqlite3.connect(path)
        db.backup(copy)
        copy.close()
        with open(path, "rb") as fh:
            return gzip.compress(fh.read())


def backup_file():
    return discord.File(io.BytesIO(dump_db()), filename=f"sauvegarde-{dt.date.today().isoformat()}.db.gz")


def table_columns(con, table):
    return [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]


def restore_db(raw):
    """Remplace le contenu de la base par celui de la sauvegarde. Tout ou rien : en cas d'erreur, rien ne change."""
    if raw[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as fh:
            raw = fh.read(BACKUP_MAX + 1)
    if len(raw) > BACKUP_MAX or raw[:16] != b"SQLite format 3\x00":
        raise ValueError("ce n'est pas une sauvegarde du bot")
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "import.db")
        with open(path, "wb") as fh:
            fh.write(raw)
        src = sqlite3.connect(path)
        try:
            if src.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("le fichier est abîmé")
            theirs = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            mine = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            if not {"links", "meta", "baseline"} <= theirs:
                raise ValueError("ce n'est pas une sauvegarde du bot")
            db.commit()
            try:
                for t in mine:
                    if t not in theirs:
                        continue
                    have = table_columns(src, t)
                    cols = [c for c in table_columns(db, t) if c in have]
                    names = ", ".join(f'"{c}"' for c in cols)
                    db.execute(f'DELETE FROM "{t}"')
                    db.executemany(f'INSERT INTO "{t}" ({names}) VALUES ({", ".join("?" * len(cols))})',
                                   src.execute(f'SELECT {names} FROM "{t}"'))
                db.commit()
            except Exception:
                db.rollback()
                raise
        finally:
            src.close()


def db_summary():
    n = {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("links", "battles", "requests")}
    return f"{n['links']} comptes liés · {fmt(n['battles'])} combats · {n['requests']} demandes de rang"


@tasks.loop(hours=1)
async def daily_backup():
    today = dt.date.today().isoformat()
    ch = bot.get_channel(int(get_meta("backup_channel") or 0))
    if not ch or get_meta("backup_day") == today:
        return
    try:
        await ch.send(f"💾 Sauvegarde du jour · {db_summary()}\nPour la remettre : `/restaurer` avec ce fichier.", file=backup_file())
        set_meta("backup_day", today)
    except Exception as err:
        print("sauvegarde:", repr(err))


@daily_backup.before_loop
async def _backup_ready():
    await bot.wait_until_ready()


@bot.tree.command(name="sauvegarde", description="(Admin) Télécharge toutes les données du bot, et/ou active la sauvegarde automatique")
@app_commands.describe(salon="Salon PRIVÉ où poster une sauvegarde chaque jour (optionnel)")
@app_commands.guild_only()
@app_commands.check(is_admin)
async def sauvegarde(inter: discord.Interaction, salon: discord.TextChannel | None = None):
    await inter.response.defer(ephemeral=True)
    msg = f"💾 Voici la sauvegarde · {db_summary()}\nGarde ce fichier. Sur le nouvel hébergeur : `/restaurer` avec ce fichier."
    if salon:
        me = salon.permissions_for(inter.guild.me)
        if salon.permissions_for(inter.guild.default_role).view_channel:
            msg += f"\n⚠️ {salon.mention} est visible par tout le monde : choisis un salon privé. Sauvegarde automatique non activée."
        elif not (me.view_channel and me.send_messages and me.attach_files):
            msg += f"\n⚠️ Dans {salon.mention} il me faut : Voir le salon, Envoyer des messages, Joindre des fichiers. Sauvegarde automatique non activée."
        else:
            set_meta("backup_channel", str(salon.id))
            msg += f"\n✅ Une sauvegarde sera postée chaque jour dans {salon.mention}."
    await inter.followup.send(msg, file=backup_file())


@bot.tree.command(name="restaurer", description="(Admin) Remet les données d'une sauvegarde (remplace les données actuelles)")
@app_commands.describe(fichier="Le fichier sauvegarde-....db.gz")
@app_commands.guild_only()
@app_commands.check(is_admin)
async def restaurer(inter: discord.Interaction, fichier: discord.Attachment):
    await inter.response.defer(ephemeral=True)
    if fichier.size > 25 * 1024 * 1024:
        return await inter.followup.send("Fichier trop gros, ce n'est pas une sauvegarde du bot.")
    raw = await fichier.read()
    async with _collect["lock"]:
        before = backup_file()
        try:
            restore_db(raw)
        except (ValueError, OSError, EOFError, zlib.error, sqlite3.Error) as err:
            print("restaurer:", repr(err))
            return await inter.followup.send("❌ Restauration impossible : ce fichier n'est pas une sauvegarde valide. Rien n'a été changé.")
        _collect["ts"] = 0
    await inter.followup.send(f"✅ Données restaurées · {db_summary()}\nPar sécurité, voici les données d'avant la restauration.", file=before)


# ---------- Infos du club automatiques : panneau à jour, arrivées, départs, rangs, paliers ----------
CLUB_MAX = 30
MILESTONE = 10000  # annonce à chaque palier de trophées franchi
CLUB_TYPE = {"open": "Ouvert à tous", "inviteOnly": "Sur invitation", "closed": "Fermé"}


def md(name, tag=""):
    return discord.utils.escape_markdown(clean(name, tag))


def club_moves(members):
    """Compare avec la dernière visite et renvoie ce qui a changé. La toute première fois, enregistre sans rien annoncer."""
    if not members:
        return []
    old = {r["tag"]: r for r in db.execute("SELECT * FROM roster")}
    linked = {r["tag"]: r["discord_id"] for r in db.execute("SELECT * FROM links")}
    now, lines = {m["tag"] for m in members}, []

    def who(tag, name):
        return f"**{md(name, tag)}**" + (f" (<@{linked[tag]}>)" if tag in linked else "")

    for m in members:
        o, step = old.get(m["tag"]), m["trophies"] // MILESTONE
        if not o:
            lines.append(f"📥 {who(m['tag'], m['name'])} a rejoint le club · {fmt(m['trophies'])} 🏆")
        else:
            a, b = RANK_ORDER.get(o["role"], 0), RANK_ORDER.get(m["role"], 0)
            if a != b:
                lines.append(f"{'⬆️' if b > a else '⬇️'} {who(m['tag'], m['name'])} : {ROLE_FR.get(o['role'], o['role'])} → "
                             f"**{ROLE_FR.get(m['role'], m['role'])}**")
            if step > o["best"]:
                lines.append(f"🎉 {who(m['tag'], m['name'])} passe les **{fmt(step * MILESTONE)}** 🏆 !")
        db.execute("INSERT OR REPLACE INTO roster VALUES (?,?,?,?)",
                   (m["tag"], m["name"], m["role"], max(step, o["best"] if o else 0)))
    for tag, o in old.items():
        if tag not in now:
            lines.append(f"📤 {who(tag, o['name'])} n'est plus dans le club ({ROLE_FR.get(o['role'], o['role'])})")
            db.execute("DELETE FROM roster WHERE tag=?", (tag,))
    db.commit()
    return lines if old else []


def info_embed(club):
    ms = sorted(club["members"], key=lambda m: m["trophies"], reverse=True)
    free = max(CLUB_MAX - len(ms), 0)
    e = discord.Embed(title=f"🏰 {club['name']}", description=club.get("description") or None, color=GOLD)
    if club.get("badgeId"):
        e.set_thumbnail(url=badge_url(club["badgeId"]))
    e.add_field(name="👥 Membres", value=f"**{len(ms)}/{CLUB_MAX}**\n" + (f"🟢 {free} place{'s' if free > 1 else ''} libre{'s' if free > 1 else ''}" if free else "🔴 Complet"))
    trend = db.execute("SELECT trophies FROM club_hist WHERE day<=? ORDER BY day DESC LIMIT 1",
                       ((dt.date.today() - dt.timedelta(days=7)).isoformat(),)).fetchone()
    e.add_field(name="🏆 Trophées", value=f"**{fmt(club['trophies'])}**" + (f"\n{club['trophies'] - trend[0]:+d} en 7 jours" if trend else ""))
    e.add_field(name="🚪 Pour entrer", value=f"{CLUB_TYPE.get(club.get('type'), '?')}\nMin. **{fmt(club.get('requiredTrophies', 0))}** 🏆\nTag `{club['tag']}`")
    staff = [f"{ROLE_EMOJI[r]} {md(m['name'], m['tag'])}" for r in ("president", "vicePresident") for m in ms if m["role"] == r]
    if staff:
        e.add_field(name="🛡️ Les chefs", value=" · ".join(staff)[:1000], inline=False)
    e.add_field(name="🥇 Top 3", inline=False, value="\n".join(f"{medal(i)} **{md(m['name'], m['tag'])}** · {fmt(m['trophies'])} 🏆" for i, m in enumerate(ms[:3], 1)) or "—")
    best = [g for g in compute_gains(week_id(), ms)[:1] if g[2] > 0]
    if best:
        e.add_field(name="🔥 En tête cette semaine", value=f"**{md(best[0][1], best[0][0])}** · {best[0][2]:+d} 🏆", inline=False)
    ev = db.execute("SELECT name FROM club_event WHERE ended IS NULL").fetchone()
    if ev:
        e.add_field(name="🎉 Événement en cours", value=f"**{ev['name']}** · `/event_stats` pour suivre", inline=False)
    e.add_field(name="\u200b", value=f"Mis à jour <t:{int(time.time())}:R>", inline=False)
    return e


async def update_info_panel(club, repost=False):
    ch = bot.get_channel(int(get_meta("info_channel") or 0))
    if not ch:
        return
    mid, e = int(get_meta("info_msg") or 0), info_embed(club)
    if mid:
        old = ch.get_partial_message(mid)
        try:
            if not repost:
                return await old.edit(embed=e)
            await old.delete()
        except discord.NotFound:
            pass
    set_meta("info_msg", str((await ch.send(embed=e)).id))


@tasks.loop(minutes=5)
async def club_watch():
    try:
        club = await club_data()
        moves = club_moves(club["members"])
        ch = bot.get_channel(int(get_meta("moves_channel") or 0))
        if ch and moves:
            text = "\n".join(moves[:25]) + (f"\n… et {len(moves) - 25} autres" if len(moves) > 25 else "")
            try:
                await ch.send(embed=discord.Embed(title="📣 Ça bouge dans le club", description=text, color=GOLD))
            except discord.HTTPException as err:
                print("mouvements:", repr(err))
        # même salon : on remet le panneau en bas pour qu'il reste visible
        await update_info_panel(club, repost=bool(moves) and get_meta("moves_channel") == get_meta("info_channel"))
    except Exception as err:
        print("club_watch:", repr(err))


@club_watch.before_loop
async def _club_ready():
    await bot.wait_until_ready()


@bot.tree.command(name="auto_info", description="(Admin) Infos du club mises à jour toutes seules + arrivées, départs, rangs et paliers")
@app_commands.describe(salon="Salon du panneau d'infos (vide = tout arrêter)",
                       mouvements="Salon des arrivées, départs, rangs et paliers (vide = le même salon)")
@app_commands.guild_only()
@app_commands.check(is_admin)
async def auto_info(inter: discord.Interaction, salon: discord.TextChannel | None = None, mouvements: discord.TextChannel | None = None):
    await inter.response.defer(ephemeral=True)
    if not salon:
        if mouvements:
            return await inter.followup.send("Choisis aussi le `salon` du panneau d'infos.")
        set_meta("info_channel", "0")
        set_meta("moves_channel", "0")
        return await inter.followup.send("🛑 Infos automatiques arrêtées. Le dernier panneau reste affiché, tu peux le supprimer.")
    mouvements = mouvements or salon
    for c in (salon, mouvements):
        p = c.permissions_for(inter.guild.me)
        if not (p.view_channel and p.send_messages and p.embed_links):
            return await inter.followup.send(f"Dans {c.mention} il me faut : Voir le salon, Envoyer des messages, Intégrer des liens.")
    club = await club_data()
    if get_meta("info_channel") != str(salon.id):
        set_meta("info_msg", "0")
    set_meta("info_channel", str(salon.id))
    set_meta("moves_channel", str(mouvements.id))
    await update_info_panel(club)
    await inter.followup.send(f"✅ Panneau du club dans {salon.mention}, mis à jour toutes les 5 minutes.\n"
                              f"📣 Arrivées, départs, rangs et paliers dans {mouvements.mention}.")


# ---------- Absences prévenues ----------
@bot.tree.command(name="absence", description="Préviens que tu ne joueras pas pendant quelques jours (vacances, examens…)")
@app_commands.describe(jours="Nombre de jours à partir d'aujourd'hui (0 = je suis revenu)", raison="Optionnel, visible par les chefs seulement",
                       membre="(Admin) Prévenir pour un autre membre")
async def absence(inter: discord.Interaction, jours: app_commands.Range[int, 0, 30],
                  raison: app_commands.Range[str, 1, 100] | None = None, membre: discord.User | None = None):
    await inter.response.defer(ephemeral=True)
    who = membre or inter.user
    if who.id != inter.user.id and not is_admin(inter):
        return await inter.followup.send("Seul un admin peut prévenir pour quelqu'un d'autre.")
    tag = linked_tag(who.id)
    if not tag:
        return await inter.followup.send("Ce compte n'est pas lié. " + ("Fais `/link` d'abord." if membre else "Fais `/lier #TAG` une fois, puis recommence."))
    if jours == 0:
        db.execute("DELETE FROM absences WHERE tag=?", (tag,))
        db.commit()
        return await inter.followup.send("👋 Bon retour ! L'absence est retirée.")
    until = int(time.time()) + jours * 86400
    db.execute("INSERT OR REPLACE INTO absences VALUES (?,?,?)", (tag, until, raison))
    db.commit()
    await inter.followup.send(f"🏖️ C'est noté : absence jusqu'au <t:{until}:D>. Les chefs la voient dans leur récap.")


async def member_autocomplete(inter: discord.Interaction, current: str):
    c = _club_cache.get("data")
    if not c:
        return []
    cur = current.lower()
    return [app_commands.Choice(name=f"{m['name']} ({m['tag']})"[:100], value=m["tag"])
            for m in c["members"] if cur in m["name"].lower() or cur in m["tag"].lower()][:25]


@bot.tree.command(name="comparer", description="Compare deux joueurs côte à côte")
@app_commands.describe(joueur1="Premier joueur (tag ou nom du club)", joueur2="Deuxième joueur")
async def comparer(inter: discord.Interaction, joueur1: str, joueur2: str):
    await inter.response.defer()
    a, b = await asyncio.gather(bot.api(f"/players/{norm_tag(joueur1)}"), bot.api(f"/players/{norm_tag(joueur2)}"))

    def stats(p):
        bs = p["brawlers"]
        return [("🏆 Trophées", p["trophies"]), ("🥇 Record", p["highestTrophies"]), ("⭐ Niveau", p["expLevel"]),
                ("⚔️ Victoires 3v3", p.get("3vs3Victories", 0)), ("🎯 Victoires solo", p.get("soloVictories", 0)),
                ("🤝 Victoires duo", p.get("duoVictories", 0)), ("🧩 Brawlers", len(bs)),
                ("💎 Niv.11", sum(x["power"] >= 11 for x in bs)), ("🔧 Gadgets", sum(len(x.get("gadgets", [])) for x in bs)),
                ("⭐ Pouvoirs star", sum(len(x.get("starPowers", [])) for x in bs)),
                ("⚡ Hypercharges", sum(len(x.get("hyperCharges", [])) for x in bs))]
    sa, sb = stats(a), stats(b)
    wa = sum(x[1] > y[1] for x, y in zip(sa, sb))
    wb = sum(y[1] > x[1] for x, y in zip(sa, sb))
    lines = [f"{lab}\n{'**' if va > vb else ''}{fmt(va)}{'**' if va > vb else ''}  vs  {'**' if vb > va else ''}{fmt(vb)}{'**' if vb > va else ''}"
             for (lab, va), (_, vb) in zip(sa, sb)]
    e = discord.Embed(title=f"⚔️ {a['name']}  vs  {b['name']}", color=GOLD,
                      description=f"Score : **{wa}** – **{wb}**\n" + ("🏅 " + (a["name"] if wa > wb else b["name"]) + " gagne !" if wa != wb else "🤝 Égalité parfaite !"))
    e.set_thumbnail(url=player_icon_url((a.get("icon") or {}).get("id", 0)))
    e.add_field(name="Comparaison (en gras = meilleur)", value="\n".join(lines[:6]), inline=True)
    e.add_field(name="\u200b", value="\n".join(lines[6:]), inline=True)
    await inter.followup.send(embed=e)


comparer.autocomplete("joueur1")(member_autocomplete)
comparer.autocomplete("joueur2")(member_autocomplete)


@bot.tree.command(name="aide", description="Liste des commandes")
async def aide(inter: discord.Interaction):
    await inter.response.send_message(embed=discord.Embed(title="📖 Commandes", color=GOLD, description=(
        "`/classement` classement du club avec icônes\n"
        "`/club` infos du club et rôles\n"
        "`/joueur` profil Brawltime avec menus (brawlers, combats, stats, records)\n"
        "`/lier` lie ton compte à ton tag, puis `/joueur` tout seul\n"
        "`/meilleur_semaine` trophées gagnés depuis lundi\n"
        "`/evenements` maps actuelles · `/prochains` maps à venir\n"
        "`/event_stats` stats de l'événement de club en cours\n"
        "`/demande_rang` demander Senior ou Vice-président\n"
        "`/stats_club` · `/stats_brawlers` stats approfondies · `/comparer` deux joueurs\n"
        "`/reglement` le règlement du club\n"
        "`/absence` prévenir que tu ne joueras pas quelques jours\n"
        "**Admins :** `/auto_info` · `/recap` · `/rank` · `/derank` · `/link` · `/event_debut` · `/event_fin` · `/poster_reglement` · `/sauvegarde` · `/restaurer`\n\n"
        "**Automatique :** classement live, nouvelles maps, joueur de la semaine chaque lundi.")))


@bot.tree.error
async def on_error(inter: discord.Interaction, error: app_commands.AppCommandError):
    original = getattr(error, "original", error)
    if isinstance(error, app_commands.CheckFailure):
        msg = "Réservé aux admins."
    elif isinstance(original, ApiError):
        msg = {404: "Introuvable (vérifie le tag).", 403: "Clé API refusée (vérifie l'IP autorisée).",
               429: "Trop de requêtes, réessaie.", 503: "API en maintenance."}.get(original.status, f"Erreur API ({original.status}).")
    else:
        print("Erreur :", repr(error))
        msg = "Une erreur est survenue."
    if inter.response.is_done():
        await inter.followup.send(msg)
    else:
        await inter.response.send_message(msg)


@bot.event
async def on_ready():
    print(f"Connecté en tant que {bot.user}")


if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
