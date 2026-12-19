import asyncio
import io
import math
import os
import sqlite3
import time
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
CREATE TABLE IF NOT EXISTS posted (k TEXT PRIMARY KEY);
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
        await self.tree.sync()
        for t in (weekly_check, live_ranking, maps_watch):
            t.start()

    async def api(self, path):
        async with self.http_session.get(BASE + path) as r:
            if r.status != 200:
                raise ApiError(r.status)
            return await r.json()


bot = Bot()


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


@lru_cache(maxsize=None)
def font(size, bold=False):
    for n in (["DejaVuSans-Bold.ttf"] if bold else []) + ["DejaVuSans.ttf"]:
        try:
            return ImageFont.truetype(n, size)
        except OSError:
            pass
    return ImageFont.load_default(size)


def clean(name, tag=""):
    n = "".join(c for c in name if ord(c) < 0x10000 and c.isprintable()).strip()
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
    d = ImageDraw.Draw(img)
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
    d = ImageDraw.Draw(img)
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
    d = ImageDraw.Draw(img)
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
    d = ImageDraw.Draw(img)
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
    d = ImageDraw.Draw(img)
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
@app_commands.checks.has_permissions(manage_guild=True)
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
@app_commands.checks.has_permissions(manage_guild=True)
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
        "**Admins :** `/event_debut` et `/event_fin`\n\n"
        "**Automatique :** classement live, nouvelles maps, joueur de la semaine chaque lundi.")))


@bot.tree.error
async def on_error(inter: discord.Interaction, error: app_commands.AppCommandError):
    original = getattr(error, "original", error)
    if isinstance(error, app_commands.MissingPermissions):
        msg = "Réservé aux admins (permission « Gérer le serveur »)."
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
