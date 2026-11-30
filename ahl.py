# Onglet AHL - étape 2 : matchs, scores, favori et plus/moins 5,5 (sans base de données)
import os
import math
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
                "numberofdaysback": back, "numberofdaysahead": ahead, "limit": 2000})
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


PRIOR_GAMES = 8   # régression vers la moyenne : limite l'effet des petits échantillons
# Elo (en test, historique seulement). Réglages fixés le 30/11/2026 : ne pas les
# retoucher pour obtenir un meilleur score, sinon la comparaison ne vaut plus rien.
ELO_START, ELO_K, ELO_HOME = 1500, 8, 35
ELO_NEW_FROM = "2026-12-01"   # nouveaux matchs, joués après le choix des réglages
MIN_GAMES = 5     # pas de pronostic si une équipe a joué moins de matchs


def start_of(game):
    try:
        d = datetime.fromisoformat(game["GameDateISO8601"].replace("Z", "+00:00"))
        return d if d.tzinfo else None
    except (KeyError, ValueError, AttributeError):
        return None


def predict(home, away, teams, total_goals, total_games):
    """teams : {id: [matchs, buts pour, buts contre]}, uniquement des matchs antérieurs."""
    h, a = teams.get(home), teams.get(away)
    if not h or not a or h[0] < MIN_GAMES or a[0] < MIN_GAMES or total_goals <= 0:
        return None
    avg = total_goals / (2 * total_games)   # buts moyens par équipe et par match

    def strength(goals, games):
        return (goals + PRIOR_GAMES * avg) / (games + PRIOR_GAMES) / avg

    xg_home = avg * strength(h[1], h[0]) * strength(a[2], a[0]) * 1.04
    xg_away = avg * strength(a[1], a[0]) * strength(h[2], h[0]) * 0.96

    def pmf(mu):
        return [math.exp(-mu) * mu ** k / math.factorial(k) for k in range(16)]

    win = draw = over = total = 0.0
    for i, p in enumerate(pmf(xg_home)):
        for j, q in enumerate(pmf(xg_away)):
            prob = p * q
            total += prob
            if i > j:
                win += prob
            elif i == j:
                draw += prob
            if i + j >= 6:
                over += prob
    home_pct = (win + draw / 2) / total * 100
    over_pct = over / total * 100
    return {"pick_home": home_pct >= 50, "win_pct": round(max(home_pct, 100 - home_pct), 1),
            "pick_over": over_pct >= 50, "over_pct": round(max(over_pct, 100 - over_pct), 1)}


def elo_expected(home_rating, away_rating):
    """Chance de victoire à domicile selon l'Elo (entre 0 et 1)."""
    return 1 / (1 + 10 ** ((away_rating - home_rating - ELO_HOME) / 400))


def replay(games):
    """Rejoue la saison dans l'ordre : chaque pronostic n'utilise que les matchs
    commencés au moins 6 h avant. Renvoie ({id: pronostic}, bilan)."""
    unique = {g.get("ID"): g for g in games if start_of(g)}
    ordered = sorted(unique.values(), key=start_of)
    finished = [g for g in ordered if str(g.get("GameStatus")) == "4"]
    teams, preds, ratings = {}, {}, {}
    goals = count = done = 0
    stats = {"n": 0, "winner": 0, "over": 0, "home_wins": 0, "overs": 0}
    for g in ordered:
        limit = start_of(g).timestamp() - 6 * 3600
        while done < len(finished) and start_of(finished[done]).timestamp() <= limit:
            f = finished[done]
            done += 1
            try:
                hg, ag = int(f["HomeGoals"]), int(f["VisitorGoals"])
            except (KeyError, ValueError, TypeError):
                continue
            for team, gf, ga in ((f.get("HomeID"), hg, ag), (f.get("VisitorID"), ag, hg)):
                row = teams.setdefault(team, [0, 0, 0])
                row[0] += 1
                row[1] += gf
                row[2] += ga
            goals += hg + ag
            count += 1
            home, away = f.get("HomeID"), f.get("VisitorID")
            rh, ra = ratings.get(home, ELO_START), ratings.get(away, ELO_START)
            change = ELO_K * ((hg > ag) - elo_expected(rh, ra))
            ratings[home], ratings[away] = rh + change, ra - change
        if not g.get("HomeID") or not g.get("VisitorID"):
            continue
        p = predict(g["HomeID"], g["VisitorID"], teams, goals, count)
        if not p:
            continue
        preds[g.get("ID")] = p
        elo_home = elo_expected(ratings.get(g["HomeID"], ELO_START),
                                ratings.get(g["VisitorID"], ELO_START)) >= 0.5
        if str(g.get("GameStatus")) == "4":
            try:
                hg, ag = int(g["HomeGoals"]), int(g["VisitorGoals"])
            except (KeyError, ValueError, TypeError):
                continue
            p["winner_hit"] = p["pick_home"] == (hg > ag)
            p["elo_hit"] = elo_home == (hg > ag)
            p["home_hit"] = hg > ag
            p["differ"] = elo_home != p["pick_home"]
            p["new"] = start_of(g).astimezone(PARIS).strftime("%Y-%m-%d") >= ELO_NEW_FROM
            p["over_hit"] = p["pick_over"] == (hg + ag >= 6)
            stats["n"] += 1
            stats["winner"] += p["winner_hit"]
            stats["over"] += p["over_hit"]
            stats["home_wins"] += hg > ag
            stats["overs"] += hg + ag >= 6
    return preds, stats


@router.get("/api/matches/ahl")
def ahl_matches(date: str):
    try:
        wanted = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Date invalide.")
    today = datetime.now(PARIS).date()
    # début de saison : 1er octobre (les matchs de préparation sont ainsi écartés)
    season = datetime(today.year if today.month >= 9 else today.year - 1, 10, 1).date()
    diff = (wanted - today).days
    if wanted < season or diff > 60:
        raise HTTPException(status_code=400, detail="Date hors saison ou trop éloignée.")
    games = fetch_scorebar(max(0, (today - season).days), max(0, diff) + 2)
    preds, stats = replay(games)
    matches = []
    for g in {g.get("ID"): g for g in games}.values():
        m = convert(g, date)
        if m:
            m["prediction"] = preds.get(g.get("ID"))
            matches.append(m)
    matches.sort(key=lambda m: m["start"])
    return {"date": date, "matches": matches, "stats": stats}


@router.get("/api/ahl/history")
def ahl_history():
    """Historique recalculé : matchs terminés de la saison ayant un pronostic."""
    today = datetime.now(PARIS).date()
    season = datetime(today.year if today.month >= 9 else today.year - 1, 10, 1).date()
    games = fetch_scorebar(max(0, (today - season).days), 2)
    preds, _ = replay(games)
    history = []
    for g in {g.get("ID"): g for g in games}.values():
        p = preds.get(g.get("ID"))
        if not p or "winner_hit" not in p:
            continue
        m = convert(g, start_of(g).astimezone(PARIS).strftime("%Y-%m-%d"))
        if m:
            m["prediction"] = p
            history.append(m)
    history.sort(key=lambda m: datetime.fromisoformat(m["start"]), reverse=True)
    return {"games": history}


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
.row{display:flex;align-items:center;gap:8px}.p{border-top:1px solid var(--line);margin-top:10px;padding-top:10px;font-size:14px;line-height:1.7}.m{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px 8px;margin-top:10px;text-align:center}
.t{flex:1;font-weight:700;font-size:14px}.t img{display:block;width:56px;height:56px;object-fit:contain;margin:0 auto 6px}
.s{font-weight:700;font-size:13px}
button{padding:11px;border-radius:12px;border:1px solid var(--line);background:var(--card);color:var(--txt);font-size:15px;font-weight:700}
#hb{width:100%;margin-bottom:10px}#filters{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}button.on{background:#087cff;color:#fff}
#sum{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:12px;line-height:1.8}.date{font-size:12px;opacity:.7;margin-top:12px}
#msg{text-align:center;padding:20px}
</style></head><body><main>
<nav><a href="/">🏒 NHL</a><a class="on" href="/ahl">🥅 AHL</a><a href="/khl">🏒 KHL</a></nav>
<button type="button" id="hb">📜 Historique</button>
<input type="date" id="d" aria-label="Date">
<div id="hist" hidden><div id="sum"></div><div id="filters"></div><div id="hlist"></div></div>
<div id="msg"></div><div id="list"></div>
</main>
<script>
try{if(localStorage.getItem("nhl-theme")==="light")document.documentElement.className="light";}catch(e){}
const $=id=>document.getElementById(id);
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>"&#"+c.charCodeAt(0)+";");
const team=t=>`<div class="t">${t.logo?`<img src="${esc(t.logo)}" alt="">`:""}${esc(t.name)}</div>`;
let latest=0;
const mark=h=>h===true?"✅":h===false?"❌":"";
const rate=(a,n)=>(a/n*100).toFixed(1)+" %";
function card(m){
 const p=m.prediction;
 const info=p?`Favori : <b>${esc((p.pick_home?m.home:m.away).name)}</b> (${p.win_pct} %) ${mark(p.winner_hit)}<br>Buts : <b>${p.pick_over?"Plus":"Moins"} de 5,5</b> (${p.over_pct} %) ${mark(p.over_hit)}`:"Pas assez de matchs pour un pronostic";
 return `<div class="m"><div class="row">${team(m.home)}<div class="s">${esc(m.state)}</div>${team(m.away)}</div><div class="p">${info}</div></div>`;
}
async function load(){
 const id=++latest;
 $("list").innerHTML="";$("msg").textContent="Chargement…";
 try{
  const r=await fetch("/api/matches/ahl?date="+encodeURIComponent($("d").value));
  const data=await r.json();
  if(id!==latest)return;
  if(!r.ok)throw new Error(data.detail||"Erreur "+r.status);
  $("msg").textContent=data.matches.length?"":"Aucun match AHL trouvé à cette date.";
  $("list").innerHTML=data.matches.map(card).join("");
 }catch(e){if(id===latest)$("msg").textContent=e.message;}
}
let past=[],filter="all",shown=30,histOpen=false;
function line(label,rows,key){
 const n=rows.length,w=rows.filter(m=>m.prediction[key]).length;
 return `${label} : <b>${n?rate(w,n):"—"}</b> (${w} sur ${n})<br>`;
}
function compare(title,rows){
 return `<br><b>${title}</b><br>`+line("Calcul actuel",rows,"winner_hit")+line("Elo (en test)",rows,"elo_hit")+line("Toujours domicile",rows,"home_hit");
}
function drawHistory(){
 const level=(lo,hi)=>past.filter(m=>m.prediction.win_pct>=lo&&m.prediction.win_pct<hi);
 $("sum").innerHTML=line("Vainqueur",past,"winner_hit")+line("Plus/moins 5,5",past,"over_hit")
  +compare("Comparaison vainqueur (tous)",past)
  +compare("Nouveaux matchs depuis le 01/12/2026",past.filter(m=>m.prediction.new))
  +compare("Quand l’Elo et le calcul actuel ne sont pas d’accord",past.filter(m=>m.prediction.differ))
  +"<br><b>Vainqueur par niveau de confiance</b><br>"
  +line("50 à 60 %",level(50,60),"winner_hit")+line("60 à 70 %",level(60,70),"winner_hit")+line("70 % et plus",level(70,101),"winner_hit")
  +"<small>Historique recalculé avec les matchs antérieurs, non enregistré en direct.</small>";
 const defs=[["all","Tous"],["won","✅ Gagnés"],["lost","❌ Perdus"]];
 $("filters").innerHTML=defs.map(([k,l])=>`<button type="button" data-f="${k}" class="${filter===k?"on":""}">${l}</button>`).join("");
 const rows=past.filter(m=>filter==="all"||m.prediction.winner_hit===(filter==="won"));
 $("hlist").innerHTML=rows.slice(0,shown).map(m=>`<div class="date">${new Date(m.start).toLocaleDateString("fr-FR",{timeZone:"Europe/Paris"})}</div>${card(m)}`).join("")
  +(rows.length>shown?'<button type="button" id="more">Voir plus</button>':"")
  +(rows.length?"":"<p>Aucun match.</p>");
 $("filters").querySelectorAll("button").forEach(b=>b.onclick=()=>{filter=b.dataset.f;shown=30;drawHistory();});
 if($("more"))$("more").onclick=()=>{shown+=30;drawHistory();};
}
$("hb").onclick=async()=>{
 histOpen=!histOpen;
 $("hb").textContent=histOpen?"⬅️ Retour aux matchs":"📜 Historique";
 ["d","msg","list"].forEach(i=>$(i).hidden=histOpen);
 $("hist").hidden=!histOpen;
 if(!histOpen)return;
 $("sum").textContent="Chargement…";$("filters").innerHTML="";$("hlist").innerHTML="";
 try{
  const r=await fetch("/api/ahl/history");
  const data=await r.json();
  if(!r.ok)throw new Error(data.detail||"Erreur "+r.status);
  past=data.games;filter="all";shown=30;drawHistory();
 }catch(e){$("sum").textContent=e.message;}
};
$("d").value=new Date().toLocaleDateString("sv-SE",{timeZone:"Europe/Paris"});
$("d").addEventListener("change",load);
load();
</script></body></html>"""


@router.get("/ahl", response_class=HTMLResponse)
def ahl_page():
    return PAGE
