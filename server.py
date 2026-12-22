"""Connecteur Garmin Connect pour Claude (serveur MCP personnel, lecture seule).

Variables d'environnement (à mettre dans les « secrets » de l'hébergeur, jamais dans le code) :
  CONNECTOR_SECRET  obligatoire. Longue chaîne aléatoire : elle fait partie de l'adresse du connecteur.
  GARMIN_TOKENS     jetons Garmin (obtenus via la page /<secret>/login ou get_tokens.py).
  GARMIN_EMAIL / GARMIN_PASSWORD   facultatif, à la place des jetons.
  PORT              port d'écoute (7860 par défaut).

Version 2 (22/12/2026) : filtre par sous-type (VTT, trail...), dernière VO2max connue,
statut d'entraînement cherché dans plusieurs sources Garmin, option diagnostic.
"""
import datetime as dt
import html
import math
import os
import secrets
import threading
import xml.etree.ElementTree as ET

import uvicorn
from garminconnect import Garmin
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse

SECRET = os.environ.get("CONNECTOR_SECRET", "")
if len(SECRET) < 24:
    raise SystemExit("CONNECTOR_SECRET manquant ou trop court (24 caractères minimum).")

RO = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
mcp = MCPServer(
    "garmin-perso",
    instructions=(
        "Données Garmin Connect de l'utilisateur, en lecture seule. "
        "Commence par list_activities pour trouver les identifiants, puis get_activity "
        "(résumé, tours, zones cardio) ou get_activity_track (tracé GPS, altitude, fréquence cardiaque). "
        "Les dates sont au format AAAA-MM-JJ, en heure locale."
    ),
)

# ---------- connexion Garmin ----------
_lock = threading.Lock()
_client: Garmin | None = None
_pending_mfa: dict = {}


def client() -> Garmin:
    global _client
    with _lock:
        if _client is not None:
            return _client
        tokens = os.environ.get("GARMIN_TOKENS", "").strip()
        g = Garmin(os.environ.get("GARMIN_EMAIL"), os.environ.get("GARMIN_PASSWORD"))
        if tokens:
            g.login(tokens)
        elif g.username and g.password:
            status, _ = g.login()
            if status == "needs_mfa":
                raise RuntimeError("Garmin demande un code de vérification : connecte-toi via la page /<secret>/login.")
        else:
            raise RuntimeError("Pas encore connecté à Garmin : ouvre la page /<secret>/login.")
        _client = g
        return g


def call(fn, *a, **k):
    """Appelle Garmin et transforme les erreurs en messages lisibles."""
    try:
        return fn(client(), *a, **k)
    except Exception as e:  # noqa: BLE001
        global _client
        if "401" in str(e) or "auth" in str(e).lower():
            _client = None
        msg = str(e) if isinstance(e, RuntimeError) and "connect" in str(e) else f"Erreur Garmin : {type(e).__name__}: {str(e)[:300]}"
        raise ToolError(msg) from None


# ---------- outils ----------
def _r(v, n=1):
    return None if v is None else round(v, n)


def _act_summary(a: dict) -> dict:
    s = a.get("summaryDTO") or a
    t = a.get("activityType") or a.get("activityTypeDTO") or {}
    return {
        "id": a.get("activityId"),
        "nom": a.get("activityName"),
        "type": t.get("typeKey"),
        "debut_local": a.get("startTimeLocal") or s.get("startTimeLocal"),
        "distance_km": _r((s.get("distance") or 0) / 1000, 2),
        "duree_min": _r((s.get("duration") or 0) / 60),
        "duree_mouvement_min": _r((s.get("movingDuration") or 0) / 60),
        "d_plus_m": _r(s.get("elevationGain") or s.get("totalElevationGain"), 0),
        "d_moins_m": _r(s.get("elevationLoss"), 0),
        "fc_moy": s.get("averageHR") or s.get("averageHeartRate"),
        "fc_max": s.get("maxHR") or s.get("maxHeartRate"),
        "calories": s.get("calories"),
        "cadence_moy": s.get("averageRunningCadenceInStepsPerMinute") or s.get("averageRunCadence") or s.get("averageBikingCadenceInRevPerMinute"),
        "vitesse_moy_kmh": _r((s.get("averageSpeed") or 0) * 3.6),
        "effet_aerobie": s.get("aerobicTrainingEffect") or s.get("trainingEffect"),
        "effet_anaerobie": s.get("anaerobicTrainingEffect"),
        "vo2max": s.get("vO2MaxValue"),
        "lieu": a.get("locationName"),
    }


@mcp.tool(annotations=RO)
def list_activities(start_date: str, end_date: str | None = None, activity_type: str | None = None) -> list[dict]:
    """Liste les activités entre deux dates (AAAA-MM-JJ, end_date incluse, par défaut aujourd'hui).
    activity_type facultatif : running, trail_running, cycling, mountain_biking, hiking, indoor_cardio, rock_climbing, backcountry_skiing..."""
    end = end_date or dt.date.today().isoformat()
    kind = (activity_type or "").strip().lower() or None
    try:
        acts = call(lambda g: g.get_activities_by_date(start_date, end, kind))
    except ToolError as e:
        if not kind or "sub type" not in str(e).lower():
            raise
        # Garmin refuse les sous-types : on prend tout et on trie ici.
        acts = [
            a for a in call(lambda g: g.get_activities_by_date(start_date, end))
            if (a.get("activityType") or {}).get("typeKey") == kind
        ]
    return [_act_summary(a) for a in acts]


@mcp.tool(annotations=RO)
def get_activity(activity_id: str) -> dict:
    """Résumé détaillé d'une activité : chiffres clés, tours (splits) et temps passé dans chaque zone cardio."""
    a = call(lambda g: g.get_activity(activity_id))
    out = _act_summary(a)
    try:
        laps = call(lambda g: g.get_activity_splits(activity_id)).get("lapDTOs", [])
        out["tours"] = [
            {
                "n": i + 1,
                "distance_km": _r((l.get("distance") or 0) / 1000, 2),
                "duree": str(dt.timedelta(seconds=round(l.get("duration") or 0))),
                "d_plus_m": _r(l.get("elevationGain"), 0),
                "fc_moy": l.get("averageHR"),
                "fc_max": l.get("maxHR"),
                "allure_min_km": (lambda v: f"{int(1000 / v // 60)}:{int(1000 / v % 60):02d}" if v else None)(l.get("averageSpeed")),
            }
            for i, l in enumerate(laps)
        ]
    except Exception:  # noqa: BLE001
        out["tours"] = None
    try:
        zones = call(lambda g: g.get_activity_hr_in_timezones(activity_id))
        out["zones_cardio"] = [
            {"zone": z.get("zoneNumber"), "a_partir_de_bpm": z.get("zoneLowBoundary"), "minutes": _r((z.get("secsInZone") or 0) / 60)}
            for z in zones
        ]
    except Exception:  # noqa: BLE001
        out["zones_cardio"] = None
    return out


def parse_tcx(raw: bytes, max_points: int = 400) -> dict:
    ns = {"t": "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"}
    root = ET.fromstring(raw)
    pts = []
    for tp in root.iter("{%s}Trackpoint" % ns["t"]):
        def g(path):
            el = tp.find(path, ns)
            return el.text if el is not None else None
        lat, lon = g("t:Position/t:LatitudeDegrees"), g("t:Position/t:LongitudeDegrees")
        pts.append({
            "t": g("t:Time"),
            "lat": float(lat) if lat else None,
            "lon": float(lon) if lon else None,
            "ele": float(g("t:AltitudeMeters")) if g("t:AltitudeMeters") else None,
            "dist": float(g("t:DistanceMeters")) if g("t:DistanceMeters") else None,
            "hr": int(g("t:HeartRateBpm/t:Value")) if g("t:HeartRateBpm/t:Value") else None,
        })
    step = max(1, math.ceil(len(pts) / max_points))
    keep = [p for i, p in enumerate(pts) if i % step == 0 or i == len(pts) - 1]
    gps = [p for p in keep if p["lat"] is not None]
    poly = ";".join(
        f"{p['lat']:.5f},{p['lon']:.5f},{'' if p['ele'] is None else round(p['ele'])},{'' if p['dist'] is None else round(p['dist'])}"
        for p in gps
    )
    return {"nb_points_total": len(pts), "nb_points_renvoyes": len(keep), "points": keep, "poly": poly}


@mcp.tool(annotations=RO)
def get_activity_track(activity_id: str, max_points: int = 400) -> dict:
    """Tracé d'une activité, échantillonné : temps, latitude, longitude, altitude, distance cumulée et fréquence cardiaque.
    Le champ "poly" (lat,lon,alt,dist;...) est prêt à être enregistré comme trace dans l'app Camp de base."""
    raw = call(lambda g: g.download_activity(activity_id, dl_fmt=Garmin.ActivityDownloadFormat.TCX))
    return parse_tcx(raw, max(20, min(int(max_points), 2000)))


@mcp.tool(annotations=RO)
def get_daily_health(date: str) -> dict:
    """Santé d'une journée (AAAA-MM-JJ) : FC de repos, sommeil, VFC (HRV), stress, pas, Body Battery."""
    out: dict = {"date": date}
    try:
        s = call(lambda g: g.get_stats(date))
        out.update({
            "fc_repos": s.get("restingHeartRate"), "fc_min": s.get("minHeartRate"), "fc_max": s.get("maxHeartRate"),
            "pas": s.get("totalSteps"), "stress_moy": s.get("averageStressLevel"),
            "body_battery_max": s.get("bodyBatteryHighestValue"), "body_battery_min": s.get("bodyBatteryLowestValue"),
        })
    except Exception as e:  # noqa: BLE001
        out["stats_erreur"] = str(e)[:200]
    try:
        sl = (call(lambda g: g.get_sleep_data(date)) or {}).get("dailySleepDTO") or {}
        out["sommeil"] = {
            "duree_h": _r((sl.get("sleepTimeSeconds") or 0) / 3600, 2),
            "profond_min": _r((sl.get("deepSleepSeconds") or 0) / 60, 0),
            "paradoxal_min": _r((sl.get("remSleepSeconds") or 0) / 60, 0),
            "score": ((sl.get("sleepScores") or {}).get("overall") or {}).get("value"),
        }
    except Exception as e:  # noqa: BLE001
        out["sommeil_erreur"] = str(e)[:200]
    try:
        h = (call(lambda g: g.get_hrv_data(date)) or {}).get("hrvSummary") or {}
        out["hrv"] = {"nuit_moy": h.get("lastNightAvg"), "semaine_moy": h.get("weeklyAvg"), "statut": h.get("status")}
    except Exception as e:  # noqa: BLE001
        out["hrv_erreur"] = str(e)[:200]
    return out


# ---------- forme ----------
def _dicts(x):
    """Parcourt une réponse Garmin et renvoie tous les dictionnaires, à toute profondeur."""
    if isinstance(x, dict):
        yield x
        for v in x.values():
            yield from _dicts(v)
    elif isinstance(x, list):
        for v in x:
            yield from _dicts(v)


def _shape(x, depth=0):
    """Structure d'une réponse (noms des champs et types, sans les valeurs), pour le diagnostic."""
    if isinstance(x, dict):
        if depth >= 5:
            return "{...}"
        # les identifiants de montre sont masqués
        return {("<id>" if str(k).isdigit() else str(k)): _shape(v, depth + 1) for k, v in list(x.items())[:40]}
    if isinstance(x, list):
        return [f"{len(x)} élément(s)"] + ([_shape(x[0], depth + 1)] if x else [])
    return "vide" if x is None else type(x).__name__


def _find_status(raw, day: str) -> dict | None:
    """Le relevé de statut le plus récent (au plus tard `day`), où qu'il soit dans la réponse."""
    found = [d for d in _dicts(raw) if d.get("trainingStatusFeedbackPhrase") or d.get("trainingStatus")]  # 0 = aucun statut
    found = [d for d in found if str(d.get("calendarDate") or "")[:10] <= day]
    if not found:
        return None
    return max(found, key=lambda d: (str(d.get("calendarDate") or "")[:10], bool(d.get("primaryTrainingDevice"))))


@mcp.tool(annotations=RO)
def get_fitness(date: str | None = None, diagnostic: bool = False) -> dict:
    """Forme du moment : VO2max (course et vélo), statut d'entraînement, charge, et prédictions de temps de course.
    La VO2max est la dernière connue à cette date. diagnostic=true ajoute la structure des réponses Garmin (sans les valeurs)."""
    d = date or dt.date.today().isoformat()
    out: dict = {"date": d}
    diag: dict = {}

    try:
        mm = call(lambda g: g.get_max_metrics_latest(d))
        mm = mm[0] if isinstance(mm, list) and mm else mm or {}
        diag["vo2max"] = _shape(mm)
        for key, name in (("generic", "vo2max_course"), ("cycling", "vo2max_velo")):
            m = mm.get(key) or {}
            out[name] = m.get("vo2MaxPreciseValue") or m.get("vo2MaxValue")
            out[f"{name}_date"] = m.get("calendarDate")
    except Exception as e:  # noqa: BLE001
        out["vo2max_erreur"] = str(e)[:200]

    # Statut : plusieurs sources, car les montres anciennes ne remplissent pas toutes les mêmes.
    out["statut_entrainement"] = None
    start = (dt.date.fromisoformat(d) - dt.timedelta(days=28)).isoformat()
    sources = {
        "aggregated": lambda g: g.get_training_status(d),
        "daily": lambda g: g.get_daily_training_status(d),
        "weekly": lambda g: g.get_weekly_training_status(start, d),
    }
    errors = {}
    for name, fn in sources.items():
        if out["statut_entrainement"] is not None and not diagnostic:
            break
        try:
            raw = call(fn)
        except Exception as e:  # noqa: BLE001
            errors[name] = str(e)[:200]
            continue
        diag[name] = _shape(raw)
        st = _find_status(raw, d)
        if st and out["statut_entrainement"] is None:
            acute = st.get("acuteTrainingLoadDTO") or {}
            phrase = st.get("trainingStatusFeedbackPhrase")
            out.update({
                "statut_entrainement": phrase if phrase else st.get("trainingStatus"),
                "statut_code": st.get("trainingStatus"),
                "statut_date": st.get("calendarDate"),
                "statut_source": name,
                "charge_7j": st.get("weeklyTrainingLoad"),
                "charge_7j_min_optimal": st.get("loadTunnelMin"),
                "charge_7j_max_optimal": st.get("loadTunnelMax"),
                "charge_aigue": acute.get("dailyTrainingLoadAcute"),
                "charge_chronique": acute.get("dailyTrainingLoadChronic"),
            })
    if errors:
        out["statut_erreurs"] = errors

    try:
        rp = call(lambda g: g.get_race_predictions()) or {}
        rp = rp[0] if isinstance(rp, list) and rp else rp or {}
        f = lambda s: str(dt.timedelta(seconds=round(s))) if s else None  # noqa: E731
        out["predictions"] = {"5km": f(rp.get("time5K")), "10km": f(rp.get("time10K")), "semi": f(rp.get("timeHalfMarathon")), "marathon": f(rp.get("timeMarathon"))}
    except Exception as e:  # noqa: BLE001
        out["predictions_erreur"] = str(e)[:200]

    if diagnostic:
        out["diagnostic"] = diag
    return out


# ---------- page de connexion (une seule fois, depuis le navigateur du téléphone) ----------
PAGE = """<!doctype html><html lang="fr"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connexion Garmin</title><body style="font:17px system-ui;max-width:520px;margin:30px auto;padding:0 16px">
<h2>Connexion Garmin</h2>{body}</body></html>"""
FORM = """<p>Tes identifiants vont directement à Garmin depuis ce serveur ; ils ne sont pas enregistrés.</p>
<form method="post"><p><input name="email" type="email" placeholder="E-mail Garmin" required style="width:100%;font-size:17px;padding:10px"></p>
<p><input name="password" type="password" placeholder="Mot de passe Garmin" required style="width:100%;font-size:17px;padding:10px"></p>
<p><button style="font-size:17px;padding:10px 18px">Se connecter</button></p></form>"""
MFA = """<p>Garmin t'a envoyé un code de vérification.</p><form method="post"><input type="hidden" name="state" value="{state}">
<p><input name="mfa" inputmode="numeric" placeholder="Code" required style="width:100%;font-size:17px;padding:10px"></p>
<p><button style="font-size:17px;padding:10px 18px">Valider</button></p></form>"""
DONE = """<p><b>C'est bon, le connecteur est relié à ton compte Garmin.</b></p>
<p>Pour qu'il le reste après un redémarrage du serveur : copie tout le texte ci-dessous et colle-le dans le secret <code>GARMIN_TOKENS</code> de ton hébergeur. Ne le partage avec personne (il vaut un mot de passe).</p>
<textarea readonly style="width:100%;height:160px;font-size:12px">{tokens}</textarea>"""


@mcp.custom_route(f"/{SECRET}/login", methods=["GET", "POST"], include_in_schema=False)
async def login_page(request: Request):
    global _client
    if request.method == "GET":
        return HTMLResponse(PAGE.format(body=FORM))
    form = await request.form()
    try:
        if form.get("state"):
            st = _pending_mfa.pop(form["state"], None)
            if not st:
                return HTMLResponse(PAGE.format(body="<p>Session expirée, recommence.</p>" + FORM))
            g, cs = st
            g.resume_login(cs, str(form.get("mfa", "")).strip())
        else:
            g = Garmin(str(form.get("email", "")), str(form.get("password", "")), return_on_mfa=True)
            status, cs = g.login()
            if status == "needs_mfa":
                key = secrets.token_urlsafe(16)
                _pending_mfa[key] = (g, cs)
                return HTMLResponse(PAGE.format(body=MFA.format(state=key)))
        with _lock:
            _client = g
        return HTMLResponse(PAGE.format(body=DONE.format(tokens=html.escape(g.client.dumps()))))
    except Exception as e:  # noqa: BLE001
        return HTMLResponse(PAGE.format(body=f"<p>Échec : {html.escape(type(e).__name__)} : {html.escape(str(e)[:300])}</p>" + FORM))


@mcp.custom_route("/", methods=["GET"], include_in_schema=False)
async def home(_: Request):
    return PlainTextResponse("ok")


app = mcp.streamable_http_app(
    streamable_http_path=f"/{SECRET}/mcp",
    stateless_http=True,
    json_response=True,
    host="0.0.0.0",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "7860")), proxy_headers=True, forwarded_allow_ips="*")
