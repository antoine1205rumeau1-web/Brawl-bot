# Bot Brawl Stars pour club

## Installation
1. Discord : https://discord.com/developers/applications -> New Application -> Bot -> copie le token.
   Invite le bot avec les scopes `bot` + `applications.commands`.
2. Brawl Stars : https://developer.brawlstars.com -> crée une clé et autorise l'IP 45.79.218.79 (proxy gratuit RoyaleAPI, le bot l'utilise par défaut, donc marche depuis n'importe quel hébergeur).
3. Copie `env.example` en `.env` et remplis-le (clic droit sur un salon > Copier l'identifiant pour ANNOUNCE_CHANNEL_ID).
4. `pip install -r requirements.txt` puis `python bot.py`

## Commandes
/classement, /meilleur_semaine, /evenements, /prochains, /joueur, /club, /aide

Le joueur de la semaine est annoncé automatiquement dans le salon choisi chaque lundi.
Hébergement 24h/24 : un VPS, Railway, ou un Raspberry Pi.
