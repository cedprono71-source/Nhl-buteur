# Onglet AHL - étape 1 : matchs et scores (aucun lien avec la base NHL)
import os
import time
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

router = APIRouter()
logger = logging.getLogger("AHL")
PARIS = ZoneInfo("Europe/Paris")
URL = "https://lscluster.hockeytech.com/feed/index.php"

# Clés publiques relevées dans des outils tiers (flux non officiel).
# La variable AHL_KEY sur Vercel permet d'en mettre une autre.
KEYS = [k for k in (os.getenv("AHL_KEY", "").strip(),
                    "ccb91f29d6744675", "50c2cd9b5e18e390") if k]
CACHE = {}


def fetch_scorebar(back, ahead):
    cached = CACHE.get((back, ahead))
    if cached and time.time() - cached[0] < 60:
        return cached[1]
    last_error = "aucune réponse"
    for key in KEYS:
        try:
            r = requests.get(URL, timeout=10, params={
                "feed": "modulekit", "view": "scorebar", "client_code": "ahl",
                "key": key, "fmt": "json", "lang": "en",
                "numberofdaysback": back, "numberofdaysahead": ahead, "limit": 1000})
            r.raise_for_status()
            games = r.json()["SiteKit"]["Scorebar"]
            if not isinstance(games, list):
                raise ValueError("format inattendu")
            CACHE[(back, ahead)] = (time.time(), games)
            return games
        except Exception as exc:
            # on n'affiche pas l'exception complète : elle contient l'adresse avec la clé
            last_error = type(exc).__name__
            logger.warning("Flux AHL : %s", last_error)
    raise HTTPException(status_code=503, detail=f"Source AHL indisponible ({last_error})")


def convert(game, date):
    """Renvoie le match s'il tombe à la date demandée (heure de Paris), sinon None."""
    try:
        start = datetime.fromisoformat(game["GameDateISO8601"].replace("Z", "+00:00"))
    except (KeyError, ValueError, AttributeError):
        return None
    if start.tzinfo is None:
        return None
    start = start.astimezone(PARIS)
    if start.strftime("%Y-%m-%d") != date:
        return None
    status = str(game.get("GameStatus", ""))
    score = f'{game.get("HomeGoals", 0)} - {game.get("VisitorGoals", 0)}'
    if status == "4":
        state = f"Final ({score})"
    elif status in ("2", "3"):
        state = f"En cours ({score})"
    elif status == "1":
        state = start.strftime("%H:%M")
    else:
        state = game.get("GameStatusString") or "—"

    def team(prefix):
        return {"name": game.get(f"{prefix}LongName") or game.get(f"{prefix}Code", "?"),
                "logo": game.get(f"{prefix}Logo", "")}

    return {"id": game.get("ID"), "start": start.isoformat(), "state": state,
            "home": team("Home"), "away": team("Visitor")}


@router.get("/api/matches/ahl")
def ahl_matches(date: str):
    try:
        wanted = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Date invalide.")
    diff = (wanted - datetime.now(PARIS).date()).days
    if abs(diff) > 60:
        raise HTTPException(status_code=400, detail="Choisis une date à moins de 60 jours.")
    games = fetch_scorebar(max(0, -diff) + 2, max(0, diff) + 2)
    matches = [m for m in (convert(g, date) for g in games) if m]
    matches.sort(key=lambda m: m["start"])
    return {"date": date, "matches": matches}


PAGE = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AHL - Matchs et scores</title>
<style>
:root{color-scheme:dark;--bg:#050b18;--card:#0f223d;--txt:#f1f7ff;--line:#1a548a}
html.light{color-scheme:light;--bg:#eef5ff;--card:#fff;--txt:#0b1b33;--line:#b7d3f2}
body{margin:0;padding:12px;background:var(--bg);color:var(--txt);font-family:Arial,sans-serif}
main{max-width:700px;margin:auto}
nav{display:flex;gap:8px;margin-bottom:12px}
nav a{flex:1;text-align:center;padding:12px;border-radius:12px;border:1px solid var(--line);color:var(--txt);text-decoration:none;font-weight:700}
nav a.on{background:#087cff;color:#fff}
input{width:100%;box-sizing:border-box;padding:10px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--txt);font-size:16px}
.m{display:flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px 8px;margin-top:10px;text-align:center}
.t{flex:1;font-weight:700;font-size:14px}.t img{display:block;width:56px;height:56px;object-fit:contain;margin:0 auto 6px}
.s{font-weight:700;font-size:13px}
#msg{text-align:center;padding:20px}
</style></head><body><main>
<nav><a href="/">🏒 NHL</a><a class="on" href="/ahl">🥅 AHL</a></nav>
<input type="date" id="d" aria-label="Date">
<div id="msg"></div><div id="list"></div>
</main>
<script>
try{if(localStorage.getItem("nhl-theme")==="light")document.documentElement.className="light";}catch(e){}
const $=id=>document.getElementById(id);
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>"&#"+c.charCodeAt(0)+";");
const team=t=>`<div class="t">${t.logo?`<img src="${esc(t.logo)}" alt="">`:""}${esc(t.name)}</div>`;
let latest=0;
async function load(){
 const id=++latest;
 $("list").innerHTML="";$("msg").textContent="Chargement…";
 try{
  const r=await fetch("/api/matches/ahl?date="+encodeURIComponent($("d").value));
  const data=await r.json();
  if(id!==latest)return;
  if(!r.ok)throw new Error(data.detail||"Erreur "+r.status);
  $("msg").textContent=data.matches.length?data.matches.length+" match(s) • heure de Paris":"Aucun match AHL trouvé à cette date.";
  $("list").innerHTML=data.matches.map(m=>`<div class="m">${team(m.home)}<div class="s">${esc(m.state)}</div>${team(m.away)}</div>`).join("");
 }catch(e){if(id===latest)$("msg").textContent=e.message;}
}
$("d").value=new Date().toLocaleDateString("sv-SE",{timeZone:"Europe/Paris"});
$("d").addEventListener("change",load);
load();
</script></body></html>"""


@router.get("/ahl", response_class=HTMLResponse)
def ahl_page():
    return PAGE

