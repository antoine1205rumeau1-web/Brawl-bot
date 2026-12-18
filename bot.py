import asyncio
import io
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


async def club_data():
    return await bot.api(f"/clubs/{norm_tag(CLUB_TAG)}")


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


def render_card(title, subtitle, rows, badge=None):
    W, HEAD, ROW = 820, 110, 64
    img = Image.new("RGB", (W, HEAD + ROW * len(rows) + 16), (22, 24, 36))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, HEAD], fill=(33, 36, 55))
    d.rectangle([0, HEAD - 4, W, HEAD], fill=GOLD_RGB)
    x = 28
    if badge:
        b = badge.copy()
        b.thumbnail((76, 76))
        img.paste(b, (x, 17), b)
        x += 92
    d.text((x, 20), fit(d, title, font(34, True), W - x - 28), font=font(34, True), fill=(255, 255, 255))
    d.text((x, 66), subtitle, font=font(20), fill=(170, 176, 200))
    podium = {1: GOLD_RGB, 2: (192, 198, 210), 3: (205, 127, 50)}
    y = HEAD + 8
    for i, r in enumerate(rows, 1):
        if i % 2 == 0:
            d.rectangle([0, y, W, y + ROW], fill=(28, 30, 45))
        d.text((24, y + 16), str(i), font=font(26, True), fill=podium.get(i, (120, 126, 150)))
        ic = r.get("icon")
        mask = Image.new("L", (48, 48), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, 47, 47], radius=10, fill=255)
        if ic:
            ic = ic.resize((48, 48))
            img.paste(ic, (88, y + 8), mask)
        else:
            d.rounded_rectangle([88, y + 8, 135, y + 55], radius=10, fill=(60, 64, 86))
        val_font = font(28, True)
        vw = d.textlength(r["value"], font=val_font)
        d.text((W - 28 - vw, y + 16), r["value"], font=val_font, fill=GOLD_RGB)
        maxw = int(W - 28 - vw - 156 - 16)
        d.text((156, y + 7), fit(d, r["name"], font(24, True), maxw), font=font(24, True), fill=(255, 255, 255))
        d.text((156, y + 37), fit(d, r["sub"], font(16), maxw), font=font(16), fill=r.get("sub_color", (150, 156, 180)))
        y += ROW
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


async def make_card(title, subtitle, rows, badge_id=None, filename="classement.png"):
    imgs = await asyncio.gather(*(fetch_image(player_icon_url(r["icon_id"]) if r.get("icon_id") else None) for r in rows))
    for r, im in zip(rows, imgs):
        r["icon"] = im
        r["name"] = clean(r["name"], r.get("tag", ""))
    badge = await fetch_image(badge_url(badge_id)) if badge_id else None
    buf = await asyncio.to_thread(render_card, title, subtitle, rows, badge)
    return discord.File(buf, filename=filename)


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
        file = await make_card(club["name"], f"{len(club['members'])} membres  •  {fmt(total)} trophées", rows, club.get("badgeId"))
        e.set_image(url=f"attachment://{file.filename}")
        return e, file
    except Exception:
        e.description = "\n".join(
            f"{medal(i)} {ROLE_EMOJI.get(m['role'], '')} **{m['name']}** : {fmt(m['trophies'])} 🏆"
            for i, m in enumerate(members, 1))
        return e, None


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
    embed, file = await ranking_payload(club, LIVE_TITLE)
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
            await live_msg.edit(embed=embed, attachments=[file] if file else [])
        else:
            live_msg = await ch.send(embed=embed, **({"file": file} if file else {}))
    except discord.NotFound:
        live_msg = await ch.send(embed=embed, **({"file": file} if file else {}))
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
        return e, None
    top = gains[:15]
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
        file = await make_card(club["name"], "Trophées gagnés depuis lundi", rows, club.get("badgeId"), "semaine.png")
        e.set_image(url="attachment://semaine.png")
        return e, file
    except Exception:
        e.description += "\n\n" + "\n".join(f"{medal(i)} **{n}** : {g:+d} 🏆" for i, (_, n, g) in enumerate(top, 1))
        return e, None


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
                e, f = await gains_payload(f"🏅 Joueur de la semaine ({last})", intro, gains, club)
                await ch.send(embed=e, **({"file": f} if f else {}))
        set_meta("last_week", current)
    save_baseline(current, members)


@weekly_check.before_loop
@live_ranking.before_loop
async def _wait_ready():
    await bot.wait_until_ready()


# ---------- Maps / événements du jeu ----------
def map_embed(ev, title=None, big=True):
    info = ev["event"]
    mode = MODES.get(info.get("mode"), str(info.get("mode", "?")))
    end = int(parse_time(ev["endTime"]).timestamp())
    e = discord.Embed(title=title or mode, description=f"{mode}\n# {info.get('map', '?')}" if title else f"**{info.get('map', '?')}**",
                      color=GOLD)
    e.add_field(name="Fin", value=f"<t:{end}:R>")
    (e.set_image if big else e.set_thumbnail)(url=map_url(info.get("id", 0)))
    return e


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
    for ev in rot:
        if parse_time(ev["startTime"]) > now:
            continue
        key = f"{ev.get('slotId')}:{ev['event'].get('id')}:{ev['startTime']}"
        if db.execute("SELECT 1 FROM posted WHERE k=?", (key,)).fetchone():
            continue
        db.execute("INSERT INTO posted VALUES (?)", (key,))
        db.commit()
        try:
            await ch.send(embed=map_embed(ev, title="🗺️ Nouvelle map !"))
        except discord.HTTPException:
            pass
    db.execute("DELETE FROM posted WHERE rowid NOT IN (SELECT rowid FROM posted ORDER BY rowid DESC LIMIT 300)")
    db.commit()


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
        return e, None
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
                 value=f"{s['dv']} V", icon_id=s["icon"]) for s in stats[:15]]
    try:
        club = await club_data()
        file = await make_card(ev["name"], "Classement par victoires gagnées", rows, club.get("badgeId"), "event.png")
        e.set_image(url="attachment://event.png")
        return e, file
    except Exception:
        return e, None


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
    e, f = await event_payload(ev, event_stats(ev["id"], await snapshot_members()), False)
    await inter.followup.send(embed=e, **({"file": f} if f else {}))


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
    e, f = await event_payload(ev, stats, True)
    ch = bot.get_channel(ev["channel_id"]) or inter.channel
    mention = f"<@&{ev['role_id']}>" if ev["role_id"] else None
    await ch.send(content=mention, embed=e, allowed_mentions=discord.AllowedMentions(roles=True), **({"file": f} if f else {}))
    await inter.followup.send(f"Résultats postés dans {ch.mention} ✅")


# ---------- Commandes ----------
@bot.tree.command(name="club", description="Infos et rôles du club")
async def club_cmd(inter: discord.Interaction):
    await inter.response.defer()
    c = await club_data()
    ms = c["members"]
    types = {"open": "🟢 Ouvert", "inviteOnly": "✉️ Sur invitation", "closed": "🔴 Fermé"}

    def names(role, limit=15):
        lst = sorted([m for m in ms if m["role"] == role], key=lambda m: m["trophies"], reverse=True)
        s = ", ".join(m["name"] for m in lst[:limit]) + (" …" if len(lst) > limit else "")
        return len(lst), (s or "—")[:1000]

    e = discord.Embed(title=c["name"], description=c.get("description") or None, color=GOLD)
    e.set_thumbnail(url=badge_url(c.get("badgeId", 0)))
    e.add_field(name="🏆 Trophées", value=fmt(c["trophies"]))
    e.add_field(name="📏 Requis", value=fmt(c["requiredTrophies"]))
    e.add_field(name="🚪 Accès", value=types.get(c["type"], c["type"]))
    e.add_field(name="👥 Membres", value=f"{len(ms)}/30")
    e.add_field(name="📊 Moyenne", value=fmt(c["trophies"] // max(len(ms), 1)))
    e.add_field(name="🏷️ Tag", value=c["tag"])
    for role in ("president", "vicePresident", "senior", "member"):
        n, s = names(role)
        e.add_field(name=f"{ROLE_EMOJI[role]} {ROLE_FR[role]}{'s' if role != 'president' else ''} ({n})", value=s, inline=False)
    await inter.followup.send(embed=e)


@bot.tree.command(name="classement", description="Classement des membres du club (avec icônes)")
async def classement(inter: discord.Interaction):
    await inter.response.defer()
    e, f = await ranking_payload(await club_data())
    await inter.followup.send(embed=e, **({"file": f} if f else {}))


@bot.tree.command(name="meilleur_semaine", description="Qui a gagné le plus de trophées depuis lundi ?")
async def meilleur_semaine(inter: discord.Interaction):
    await inter.response.defer()
    club = await club_data()
    save_baseline(week_id(), club["members"])
    intro = ("Ici on compte les **trophées gagnés depuis lundi** (trophées actuels − trophées de lundi).\n"
             "Le gagnant est annoncé tout seul chaque lundi. Les nouveaux membres sont comptés dès leur arrivée.")
    e, f = await gains_payload(f"📈 Semaine en cours ({week_id()})", intro, compute_gains(week_id(), club["members"]), club)
    await inter.followup.send(embed=e, **({"file": f} if f else {}))


@bot.tree.command(name="evenements", description="Maps et modes en rotation avec images")
async def evenements(inter: discord.Interaction):
    await inter.response.defer()
    rot = await bot.api("/events/rotation")
    now = dt.datetime.now(dt.timezone.utc)
    cur = [ev for ev in rot if parse_time(ev["startTime"]) <= now][:10]
    await inter.followup.send(embeds=[map_embed(ev, big=False) for ev in cur])


@bot.tree.command(name="prochains", description="Prochains événements annoncés")
async def prochains(inter: discord.Interaction):
    await inter.response.defer()
    rot = await bot.api("/events/rotation")
    now = dt.datetime.now(dt.timezone.utc)
    nxt = [ev for ev in rot if parse_time(ev["startTime"]) > now][:10]
    if not nxt:
        return await inter.followup.send("Aucun événement à venir listé pour le moment.")
    embeds = []
    for ev in nxt:
        e = map_embed(ev, big=False)
        e.clear_fields()
        e.add_field(name="Début", value=f"<t:{int(parse_time(ev['startTime']).timestamp())}:R>")
        embeds.append(e)
    await inter.followup.send(embeds=embeds)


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


@bot.tree.command(name="joueur", description="Stats complètes d'un joueur (style Brawltime)")
@app_commands.describe(tag="Tag du joueur, ex: #ABC123")
async def joueur(inter: discord.Interaction, tag: str):
    await inter.response.defer()
    p = await bot.api(f"/players/{norm_tag(tag)}")
    e = discord.Embed(title=p["name"], url=f"https://brawltime.ninja/profile/{p['tag'].lstrip('#')}", color=GOLD)
    e.set_thumbnail(url=player_icon_url((p.get("icon") or {}).get("id", 0)))
    if p.get("club"):
        e.set_author(name=f"{p['club'].get('name', '')} ({p['tag']})")
    else:
        e.set_author(name=p["tag"])
    bs = p["brawlers"]
    e.add_field(name="🏆 Trophées", value=fmt(p["trophies"]))
    e.add_field(name="🥇 Record", value=fmt(p["highestTrophies"]))
    e.add_field(name="⭐ Niveau", value=p["expLevel"])
    e.add_field(name="⚔️ Victoires", inline=False,
                value=f"3v3 **{fmt(p.get('3vs3Victories', 0))}** · Solo **{p.get('soloVictories', 0)}** · Duo **{p.get('duoVictories', 0)}**")
    e.add_field(name="🧩 Collection", inline=False,
                value=(f"**{len(bs)}** brawlers · **{sum(b['power'] >= 11 for b in bs)}** au niv. 11\n"
                       f"{sum(len(b.get('gadgets', [])) for b in bs)} gadgets · {sum(len(b.get('starPowers', [])) for b in bs)} pouvoirs star · "
                       f"{sum(len(b.get('gears', [])) for b in bs)} équipements · {sum(len(b.get('hyperCharges', [])) for b in bs)} hypercharges"))
    best = sorted(bs, key=lambda b: b["trophies"], reverse=True)[:5]
    e.add_field(name="🔥 Top brawlers", inline=False, value="\n".join(
        f"`{i}.` **{b['name'].title()}** · niv.{b['power']} · {b['trophies']} 🏆 · rang {b['rank']}" for i, b in enumerate(best, 1)))
    if best:
        e.set_footer(text=f"Brawler n°1 : {best[0]['name'].title()}", icon_url=brawler_icon_url(best[0]["id"]))
    try:
        bl = await bot.api(f"/players/{norm_tag(tag)}/battlelog")
        w, l, d, st, tr, modes, brs = analyse_battles(bl.get("items", []), p["tag"])
        n = w + l + d
        if n:
            fav_mode = MODES.get(modes.most_common(1)[0][0], "?") if modes else "?"
            fav_br = ", ".join(f"{k} ({v})" for k, v in brs.most_common(3)) or "?"
            e.add_field(name=f"📜 Derniers combats ({len(bl['items'])})", inline=False,
                        value=(f"**{w}**V / **{l}**D · winrate **{round(100 * w / n)}%** · ⭐ **{st}** star player\n"
                               f"Trophées : **{tr:+d}** · Mode préféré : {fav_mode}\nBrawlers joués : {fav_br}"))
    except ApiError:
        pass
    await inter.followup.send(embed=e)


@bot.tree.command(name="aide", description="Liste des commandes")
async def aide(inter: discord.Interaction):
    await inter.response.send_message(embed=discord.Embed(title="📖 Commandes", color=GOLD, description=(
        "`/classement` classement du club avec icônes\n"
        "`/club` infos du club et rôles\n"
        "`/joueur` stats complètes d'un joueur\n"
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
