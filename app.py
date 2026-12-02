"""Prochain car BreizhGo 590 (Rennes <-> Fougères) avec horaires temps réel.

Sources (open data Région Bretagne, réseau BreizhGo Car 35) :
  - GTFS théorique : horaires, arrêts, calendriers
  - GTFS-RT        : retards / heures de passage prévues en direct
"""
import csv
import io
import os
import threading
import time
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify, request, send_from_directory
from google.transit import gtfs_realtime_pb2

GTFS_URL = os.environ.get(
    "GTFS_URL", "https://www.korrigo.bzh/ftp/OPENDATA/BREIZHGO_CAR_35.gtfs.zip"
)
GTFS_RT_URL = os.environ.get(
    "GTFS_RT_URL", "https://www.korrigo.bzh/ftp/OPENDATA/gtfsrt/BREIZHGO_CAR_35.GtfsRt.pb"
)
LINE = os.environ.get("LINE", "590")
GTFS_CACHE = os.environ.get("GTFS_CACHE", "gtfs_cache.zip")
GTFS_MAX_AGE = 12 * 3600   # on retélécharge les horaires théoriques toutes les 12 h
RT_MAX_AGE = 15            # on relit le temps réel au plus toutes les 15 s
TZ = ZoneInfo("Europe/Paris")

app = Flask(__name__, static_folder="static")
_lock = threading.Lock()
_static = {"loaded_at": 0, "data": None}
_rt = {"fetched_at": 0, "feed_ts": 0, "trips": {}, "error": None}


# ---------- GTFS théorique ----------
def _read(z, name):
    if name not in z.namelist():
        return []
    with z.open(name) as f:
        return list(csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")))


def _secs(hms):
    h, m, s = (int(x) for x in hms.split(":"))
    return h * 3600 + m * 60 + s


def _download_gtfs():
    fresh = os.path.exists(GTFS_CACHE) and time.time() - os.path.getmtime(GTFS_CACHE) < GTFS_MAX_AGE
    if not fresh:
        r = requests.get(GTFS_URL, timeout=60)
        r.raise_for_status()
        with open(GTFS_CACHE, "wb") as f:
            f.write(r.content)


def load_static(force=False):
    with _lock:
        if not force and _static["data"] and time.time() - _static["loaded_at"] < GTFS_MAX_AGE:
            return _static["data"]
        _download_gtfs()
        with zipfile.ZipFile(GTFS_CACHE) as z:
            routes = {r["route_id"] for r in _read(z, "routes.txt")
                      if r.get("route_short_name", "").strip() == LINE}
            if not routes:
                raise RuntimeError(f"Ligne {LINE} introuvable dans le GTFS")
            trips = {t["trip_id"]: t for t in _read(z, "trips.txt") if t["route_id"] in routes}
            stops = {s["stop_id"]: s for s in _read(z, "stops.txt")}
            st = defaultdict(list)
            for row in _read(z, "stop_times.txt"):
                if row["trip_id"] in trips:
                    st[row["trip_id"]].append({
                        "stop_id": row["stop_id"],
                        "seq": int(row["stop_sequence"]),
                        "dep": _secs(row["departure_time"] or row["arrival_time"]),
                    })
            for v in st.values():
                v.sort(key=lambda x: x["seq"])
            cal = {c["service_id"]: c for c in _read(z, "calendar.txt")}
            exc = defaultdict(dict)
            for c in _read(z, "calendar_dates.txt"):
                exc[c["service_id"]][c["date"]] = c["exception_type"]

        # Directions : libellé + liste ordonnée d'arrêts (à partir du trajet le plus long)
        directions = {}
        for d in {t.get("direction_id", "0") or "0" for t in trips.values()}:
            ids = [i for i, t in trips.items() if (t.get("direction_id", "0") or "0") == d and st.get(i)]
            if not ids:
                continue
            best = max(ids, key=lambda i: len(st[i]))
            heads = defaultdict(int)
            for i in ids:
                heads[trips[i].get("trip_headsign", "")] += 1
            last = stops[st[best][-1]["stop_id"]]["stop_name"]
            first = stops[st[best][0]["stop_id"]]["stop_name"]
            directions[d] = {
                "id": d,
                "label": f"{first} → {last}",
                "stops": [{"id": s["stop_id"], "name": stops[s["stop_id"]]["stop_name"]}
                          for s in st[best]],
            }
        _static["data"] = dict(trips=trips, stops=stops, st=dict(st), cal=cal,
                               exc=exc, directions=directions)
        _static["loaded_at"] = time.time()
        return _static["data"]


def service_active(data, service_id, day):
    ds = day.strftime("%Y%m%d")
    e = data["exc"].get(service_id, {}).get(ds)
    if e == "1":
        return True
    if e == "2":
        return False
    c = data["cal"].get(service_id)
    if not c or not (c["start_date"] <= ds <= c["end_date"]):
        return False
    return c[day.strftime("%A").lower()] == "1"


# ---------- GTFS-RT ----------
def refresh_rt():
    """trip_id -> {'updates': {stop_id: (seq, epoch, delay)}, 'seqs': [...]}"""
    with _lock:
        if time.time() - _rt["fetched_at"] < RT_MAX_AGE:
            return
        _rt["fetched_at"] = time.time()
    try:
        r = requests.get(GTFS_RT_URL, timeout=15)
        r.raise_for_status()
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(r.content)
        trips = {}
        for e in feed.entity:
            if not e.HasField("trip_update"):
                continue
            tu = e.trip_update
            ups = []
            for u in tu.stop_time_update:
                ev = u.departure if u.HasField("departure") and u.departure.time else u.arrival
                epoch = ev.time or None
                delay = ev.delay if ev.HasField("delay") else None
                ups.append((u.stop_sequence, u.stop_id, epoch, delay))
            trips[tu.trip.trip_id] = sorted(ups)
        _rt.update(trips=trips, feed_ts=feed.header.timestamp, error=None)
    except Exception as ex:  # le temps réel est optionnel : on retombe sur le théorique
        _rt.update(error=str(ex))


def live_departure(rt_updates, stop_id, seq, scheduled_epoch):
    """Renvoie (epoch, retard_s, 'live'|'theo'). Un arrêt sans mise à jour hérite du
    retard de la dernière mise à jour précédente (règle GTFS-RT standard)."""
    if not rt_updates:
        return scheduled_epoch, None, "theo"
    for s, sid, epoch, delay in rt_updates:
        if sid == stop_id or (s and s == seq):
            if epoch and abs(epoch - scheduled_epoch) < 6 * 3600:
                return epoch, epoch - scheduled_epoch, "live"
            if epoch:   # même trip_id mais un autre jour : pas concerné par le temps réel
                return scheduled_epoch, None, "theo"
            if delay is not None:
                return scheduled_epoch + delay, delay, "live"
    before = [u for u in rt_updates if u[0] < seq and u[3] is not None]
    ref = before[-1] if before else next((u for u in rt_updates if u[3] is not None), None)
    if ref and ref[2] and abs(ref[2] - scheduled_epoch) < 6 * 3600 + abs(ref[3]):
        return scheduled_epoch + ref[3], ref[3], "live"
    return scheduled_epoch, None, "theo"


def compute_departures(data, rt_trips, stop_id, direction, now, limit):
    out = []
    for offset in (-1, 0, 1):   # hier (services > 24h), aujourd'hui, demain
        day = (now + timedelta(days=offset)).date()
        midnight = datetime(day.year, day.month, day.day, tzinfo=TZ)
        for tid, trip in data["trips"].items():
            if (trip.get("direction_id", "0") or "0") != direction:
                continue
            if not service_active(data, trip["service_id"], day):
                continue
            rows = data["st"].get(tid, [])
            for idx, row in enumerate(rows):
                if row["stop_id"] != stop_id:
                    continue
                if idx == len(rows) - 1:   # terminus : on ne monte pas ici
                    continue
                sched = int((midnight + timedelta(seconds=row["dep"])).timestamp())
                epoch, delay, mode = live_departure(rt_trips.get(tid), stop_id, row["seq"], sched)
                if epoch < now.timestamp() - 60:
                    continue
                if mode == "theo" and offset == 0 and sched < now.timestamp() - 60:
                    continue
                last = data["stops"][rows[-1]["stop_id"]]["stop_name"]
                out.append({"trip_id": tid, "scheduled": sched, "expected": epoch,
                            "delay_s": delay, "live": mode == "live", "to": last})
    out.sort(key=lambda x: x["expected"])
    return out[:limit]


# ---------- API ----------
@app.get("/api/meta")
def meta():
    data = load_static()
    return jsonify({"line": LINE, "directions": list(data["directions"].values())})


@app.get("/api/next")
def next_buses():
    stop_id = request.args.get("stop", "")
    direction = request.args.get("direction", "0")
    limit = min(int(request.args.get("limit", 6)), 15)
    data = load_static()
    refresh_rt()
    now = datetime.now(TZ)
    deps = compute_departures(data, _rt["trips"], stop_id, direction, now, limit)
    age = int(time.time() - _rt["feed_ts"]) if _rt["feed_ts"] else None
    return jsonify({
        "now": int(now.timestamp()),
        "departures": deps,
        "rt_ok": _rt["error"] is None and _rt["feed_ts"] > 0,
        "rt_age_s": age,
    })


@app.get("/")
def index():
    return send_from_directory("static", "index.html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
