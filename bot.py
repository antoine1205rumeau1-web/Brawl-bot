import os
import sqlite3
import datetime as dt
from urllib.parse import quote

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()
DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
BRAWL_TOKEN = os.environ["BRAWL_API_TOKEN"]
CLUB_TAG = os.environ["CLUB_TAG"]
ANNOUNCE_CHANNEL_ID = int(os.getenv("ANNOUNCE_CHANNEL_ID", "0"))

BASE = os.getenv("BRAWL_API_BASE", "https://bsproxy.royaleapi.dev/v1")
GOLD = 0xF5C518

MODES = {
    "gemGrab": "💎 Razzia de gemmes",
    "brawlBall": "⚽ Brawlball",
    "bounty": "⭐ Prime",
    "heist": "🔒 Braquage",
    "hotZone": "🔥 Zone réservée",
    "knockout": "🥊 Knock-out",
    "soloShowdown": "💀 Survie (solo)",
    "duoShowdown": "💀 Survie (duo)",
    "wipeout": "💥 Anéantissement",
    "payload": "🚚 Convoyeur",
    "basketBrawl": "🏀 Basket Brawl",
    "volleyBrawl": "🏐 Volley Brawl",
    "trophyThieves": "🏆 Voleurs de trophées",
    "duels": "⚔️ Duels",
    "bossFight": "👹 Combat de boss",
}

# ---------- Base de données (suivi hebdo) ----------
db = sqlite3.connect("club.db")
db.execute("CREATE TABLE IF NOT EXISTS baseline (week TEXT, tag TEXT, name TEXT, trophies INT, PRIMARY KEY(week, tag))")
db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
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


# ---------- API Brawl Stars ----------
class ApiError(Exception):
    def __init__(self, status):
        self.status = status


def norm_tag(tag: str) -> str:
    tag = tag.strip().upper().replace("O", "0").lstrip("#")
    return "%23" + quote(tag)


class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.http_session: aiohttp.ClientSession | None = None

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession(
            headers={"Authorization": f"Bearer {BRAWL_TOKEN}"}
        )
        await self.tree.sync()
        weekly_check.start()

    async def api(self, path):
        async with self.http_session.get(BASE + path) as r:
            if r.status != 200:
                raise ApiError(r.status)
            return await r.json()


bot = Bot()


async def club_members():
    data = await bot.api(f"/clubs/{norm_tag(CLUB_TAG)}/members")
    return data["items"]


def medal(i):
    return {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"`{i}.`")


def parse_time(s):
    return dt.datetime.strptime(s, "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=dt.timezone.utc)


# ---------- Meilleur joueur de la semaine ----------
def compute_gains(week, members):
    base = {r[0]: r for r in db.execute("SELECT tag, name, trophies FROM baseline WHERE week=?", (week,))}
    gains = []
    for m in members:
        if m["tag"] in base:
            gains.append((m["name"], m["trophies"] - base[m["tag"]][2]))
    return sorted(gains, key=lambda x: x[1], reverse=True)


def save_baseline(week, members):
    for m in members:
        db.execute(
            "INSERT OR IGNORE INTO baseline VALUES (?,?,?,?)",
            (week, m["tag"], m["name"], m["trophies"]),
        )
    db.commit()


def gains_embed(title, gains):
    e = discord.Embed(title=title, color=GOLD)
    if not gains:
        e.description = "Pas encore de données, reviens un peu plus tard."
        return e
    lines = [f"{medal(i)} **{n}** : {g:+d} 🏆" for i, (n, g) in enumerate(gains[:10], 1)]
    e.description = "\n".join(lines)
    return e


@tasks.loop(minutes=30)
async def weekly_check():
    try:
        members = await club_members()
    except ApiError:
        return
    current = week_id()
    last = get_meta("last_week")
    if last != current:
        if last:
            gains = compute_gains(last, members)
            ch = bot.get_channel(ANNOUNCE_CHANNEL_ID)
            if ch and gains:
                e = gains_embed(f"👑 Joueur de la semaine ({last})", gains)
                e.description = f"Bravo à **{gains[0][0]}** avec **{gains[0][1]:+d}** trophées !\n\n" + e.description
                await ch.send(embed=e)
        set_meta("last_week", current)
    save_baseline(current, members)  # ajoute aussi les nouveaux membres


# ---------- Commandes ----------
@bot.tree.command(name="club", description="Infos du club")
async def club(inter: discord.Interaction):
    await inter.response.defer()
    c = await bot.api(f"/clubs/{norm_tag(CLUB_TAG)}")
    types = {"open": "Ouvert", "inviteOnly": "Sur invitation", "closed": "Fermé"}
    e = discord.Embed(title=f"🏰 {c['name']}", description=c.get("description", ""), color=GOLD)
    e.add_field(name="Trophées", value=f"{c['trophies']:,}")
    e.add_field(name="Requis", value=f"{c['requiredTrophies']:,}")
    e.add_field(name="Membres", value=f"{len(c['members'])}/30")
    e.add_field(name="Accès", value=types.get(c["type"], c["type"]))
    e.add_field(name="Tag", value=c["tag"])
    await inter.followup.send(embed=e)


@bot.tree.command(name="classement", description="Classement des membres du club")
@app_commands.describe(nombre="Nombre de joueurs (1-30)")
async def classement(inter: discord.Interaction, nombre: app_commands.Range[int, 1, 30] = 15):
    await inter.response.defer()
    members = sorted(await club_members(), key=lambda m: m["trophies"], reverse=True)[:nombre]
    roles = {"president": "👑", "vicePresident": "🛡️", "senior": "⭐", "member": ""}
    lines = [
        f"{medal(i)} {roles.get(m['role'], '')} **{m['name']}** : {m['trophies']:,} 🏆"
        for i, m in enumerate(members, 1)
    ]
    await inter.followup.send(embed=discord.Embed(title="🏆 Classement du club", description="\n".join(lines), color=GOLD))


@bot.tree.command(name="meilleur_semaine", description="Classement de la semaine en cours (gains de trophées)")
async def meilleur_semaine(inter: discord.Interaction):
    await inter.response.defer()
    members = await club_members()
    save_baseline(week_id(), members)
    gains = compute_gains(week_id(), members)
    await inter.followup.send(embed=gains_embed(f"📈 Semaine en cours ({week_id()})", gains))


@bot.tree.command(name="evenements", description="Maps et modes en rotation actuellement")
async def evenements(inter: discord.Interaction):
    await inter.response.defer()
    rot = await bot.api("/events/rotation")
    e = discord.Embed(title="🗺️ Événements en cours", color=GOLD)
    for ev in rot:
        info = ev["event"]
        mode = MODES.get(info.get("mode"), str(info.get("mode", "?")))
        end = int(parse_time(ev["endTime"]).timestamp())
        e.add_field(name=mode, value=f"**{info.get('map', '?')}**\nFin <t:{end}:R>", inline=True)
    await inter.followup.send(embed=e)


@bot.tree.command(name="prochains", description="Prochains événements annoncés")
async def prochains(inter: discord.Interaction):
    await inter.response.defer()
    try:
        data = await bot.api("/events/rotation")
    except ApiError:
        return await inter.followup.send("Impossible de récupérer les événements.")
    now = dt.datetime.now(dt.timezone.utc)
    upcoming = [ev for ev in data if parse_time(ev["startTime"]) > now]
    if not upcoming:
        return await inter.followup.send("Aucun événement à venir listé par l'API pour le moment.")
    e = discord.Embed(title="⏭️ À venir", color=GOLD)
    for ev in upcoming:
        info = ev["event"]
        start = int(parse_time(ev["startTime"]).timestamp())
        e.add_field(name=MODES.get(info.get("mode"), "?"), value=f"**{info.get('map', '?')}**\nDébut <t:{start}:R>")
    await inter.followup.send(embed=e)


@bot.tree.command(name="joueur", description="Stats d'un joueur")
@app_commands.describe(tag="Tag du joueur, ex: #ABC123")
async def joueur(inter: discord.Interaction, tag: str):
    await inter.response.defer()
    p = await bot.api(f"/players/{norm_tag(tag)}")
    e = discord.Embed(title=f"👤 {p['name']} ({p['tag']})", color=GOLD)
    e.add_field(name="Trophées", value=f"{p['trophies']:,}")
    e.add_field(name="Record", value=f"{p['highestTrophies']:,}")
    e.add_field(name="Niveau", value=p["expLevel"])
    e.add_field(name="Victoires 3v3", value=p.get("3vs3Victories", 0))
    e.add_field(name="Victoires solo", value=p.get("soloVictories", 0))
    e.add_field(name="Victoires duo", value=p.get("duoVictories", 0))
    e.add_field(name="Brawlers", value=len(p["brawlers"]))
    best = sorted(p["brawlers"], key=lambda b: b["trophies"], reverse=True)[:3]
    e.add_field(
        name="Top brawlers",
        value="\n".join(f"{b['name'].title()} : {b['trophies']} 🏆 (rang {b['rank']})" for b in best),
        inline=False,
    )
    if "club" in p and p["club"]:
        e.set_footer(text=f"Club : {p['club'].get('name', '')}")
    await inter.followup.send(embed=e)


@bot.tree.command(name="aide", description="Liste des commandes")
async def aide(inter: discord.Interaction):
    await inter.response.send_message(
        "**Commandes :**\n"
        "`/classement` classement du club\n"
        "`/meilleur_semaine` gains de trophées cette semaine\n"
        "`/evenements` maps et modes actuels\n"
        "`/prochains` prochains événements\n"
        "`/joueur` stats d'un joueur\n"
        "`/club` infos du club\n"
        "Chaque lundi, le joueur de la semaine est annoncé automatiquement 👑"
    )


@bot.tree.error
async def on_error(inter: discord.Interaction, error: app_commands.AppCommandError):
    original = getattr(error, "original", error)
    if isinstance(original, ApiError):
        msg = {404: "Introuvable (vérifie le tag).", 403: "Clé API refusée (vérifie l'IP autorisée).", 429: "Trop de requêtes, réessaie.", 503: "API en maintenance."}.get(original.status, f"Erreur API ({original.status}).")
    else:
        msg = "Une erreur est survenue."
    if inter.response.is_done():
        await inter.followup.send(msg)
    else:
        await inter.response.send_message(msg)


@bot.event
async def on_ready():
    print(f"Connecté en tant que {bot.user}")


bot.run(DISCORD_TOKEN)
