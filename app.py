"""Prochain car BreizhGo 590 (Rennes <-> Fougères) avec horaires temps réel."""
import csv
import hashlib
import io
import json
import os
import re
import statistics
import threading
import time
import zipfile
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from bus_numbers import BUS
from communes import enrich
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
GTFS_MAX_AGE = 12 * 3600
RT_MAX_AGE = 15
TZ = ZoneInfo("Europe/Paris")
REPORT_TTL = 90 * 60
CANCEL_MIN_REPORTS = 2
REPORT_MAX_PER_10MIN = 6
PARTIAL_RATIO = 0.75
STREET = re.compile(r"\b(rue|avenue|route|place|boulevard|chemin|impasse|allée|zone|za|zac)\b", re.I)
try:
    with open("stop_labels.json", encoding="utf-8") as _f:
        LABEL_OVERRIDES = json.load(_f)
except Exception:
    LABEL_OVERRIDES = {}

app = Flask(__name__, static_folder="static")
_lock = threading.Lock()
_static = {"loaded_at": 0, "data": None}
_rt = {"fetched_at": 0, "feed_ts": 0, "trips": {}, "vehicles": {}, "cancelled": set(),
       "skipped": set(), "alerts": [], "error": None}
_reports = defaultdict(list)
_hits = defaultdict(deque)
_cancels = defaultdict(dict)


def _read(z, name):
    if name not in z.namelist():
        return []
    with z.open(name) as f:
        return list(csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")))


def _secs(hms):
    h, m, s = (int(x) for x in hms.split(":"))
    return h * 3600 + m * 60 + s


def bus_number(trip, rows):
    if not rows:
        return ""
    d = trip.get("direction_id", "0") or "0"
    return BUS.get(f"{d}|{rows[0]['dep'] // 60}|{rows[-1]['dep'] // 60}", "")


def _download_gtfs():
    if os.path.exists(GTFS_CACHE) and time.time() - os.path.getmtime(GTFS_CACHE) < GTFS_MAX_AGE:
        return
    etag_file = GTFS_CACHE + ".etag"
    try:
        h = {}
        if os.path.exists(GTFS_CACHE) and os.path.exists(etag_file):
            h["If-None-Match"] = open(etag_file).read()
        r = requests.get(GTFS_URL, headers=h, timeout=60)
        if r.status_code == 304:
            os.utime(GTFS_CACHE)
            return
        r.raise_for_status()
        with open(GTFS_CACHE + ".tmp", "wb") as f:
            f.write(r.content)
        os.replace(GTFS_CACHE + ".tmp", GTFS_CACHE)
        if r.headers.get("ETag"):
            open(etag_file, "w").write(r.headers["ETag"])
    except Exception:
        if not os.path.exists(GTFS_CACHE):
            raise


def stop_label(s, stops):
    if s["stop_id"] in LABEL_OVERRIDES:
        return LABEL_OVERRIDES[s["stop_id"]]
    name = (s.get("stop_name") or "").strip()
    parent = stops.get(s.get("parent_station") or "") or {}
    for cand in (s.get("stop_desc"), s.get("commune"), s.get("town_name"),
                 s.get("zone_name"), parent.get("stop_name")):
        c = (cand or "").strip()
        if c and c.lower() not in name.lower() and len(c) <= 40 \
                and not STREET.search(c) and not any(ch.isdigit() for ch in c):
            return f"{c} – {name}"
    return name


def ordered_stops(trip_ids, st):
    ids = sorted(trip_ids, key=lambda i: -len(st[i]))
    order = [r["stop_id"] for r in st[ids[0]]]
    for i in ids[1:]:
        prev = None
        for r in st[i]:
            sid = r["stop_id"]
            if sid in order:
                prev = sid
                continue
            order.insert(order.index(prev) + 1 if prev else 0, sid)
            prev = sid
    return order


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

        directions = {}
        for d in {t.get("direction_id", "0") or "0" for t in trips.values()}:
            ids = [i for i, t in trips.items() if (t.get("direction_id", "0") or "0") == d and st.get(i)]
            if not ids:
                continue
            order = ordered_stops(ids, st)
            count = Counter(sid for i in ids for sid in {r["stop_id"] for r in st[i]})
            directions[d] = {
                "id": d,
                "label": f"{stop_label(stops[order[0]], stops)} → {stop_label(stops[order[-1]], stops)}",
                "stops": [{"id": sid, "name": stop_label(stops[sid], stops),
                           "partial": count[sid] / len(ids) < PARTIAL_RATIO} for sid in order],
            }
        enrich(directions, LABEL_OVERRIDES)
        _static["data"] = dict(routes=routes, trips=trips, stops=stops, st=dict(st), cal=cal,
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


def refresh_rt():
    with _lock:
        if time.time() - _rt["fetched_at"] < RT_MAX_AGE:
            return
        _rt["fetched_at"] = time.time()
    try:
        r = requests.get(GTFS_RT_URL, timeout=15)
        r.raise_for_status()
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(r.content)
        trips, vehicles, cancelled, skipped, alerts = {}, {}, set(), set(), []
        mine = (_static["data"] or {}).get("routes", set())
        for e in feed.entity:
            if e.HasField("trip_update"):
                tu = e.trip_update
                ups = []
                for u in tu.stop_time_update:
                    ev = u.departure if u.HasField("departure") and u.departure.time else u.arrival
                    epoch = ev.time or None
                    delay = ev.delay if ev.HasField("delay") else None
                    ups.append((u.stop_sequence, u.stop_id, epoch, delay))
                trips[tu.trip.trip_id] = sorted(ups)
                if tu.trip.schedule_relationship == 3:
                    cancelled.add(tu.trip.trip_id)
                for u in tu.stop_time_update:
                    if u.schedule_relationship == 1:
                        skipped.add((tu.trip.trip_id, u.stop_id))
                if tu.HasField("vehicle"):
                    vehicles[tu.trip.trip_id] = tu.vehicle.label or tu.vehicle.id or None
            if e.HasField("alert"):
                a = e.alert
                txt = a.header_text.translation[0].text if a.header_text.translation else ""
                if txt and (not a.informed_entity or any(not i.route_id or i.route_id in mine
                                                         for i in a.informed_entity)):
                    alerts.append(txt)
            if e.HasField("vehicle") and e.vehicle.HasField("trip") and e.vehicle.HasField("vehicle"):
                v = e.vehicle.vehicle
                vehicles.setdefault(e.vehicle.trip.trip_id, v.label or v.id or None)
        _rt.update(trips=trips, vehicles=vehicles, cancelled=cancelled, skipped=skipped,
                   alerts=alerts, feed_ts=feed.header.timestamp, error=None)
    except Exception as ex:
        _rt.update(error=str(ex))


def live_departure(rt_updates, stop_id, seq, scheduled_epoch):
    if not rt_updates:
        return scheduled_epoch, None, "theo"
    for s, sid, epoch, delay in rt_updates:
        if sid == stop_id or (s and s == seq):
            if epoch and abs(epoch - scheduled_epoch) < 6 * 3600:
                return epoch, epoch - scheduled_epoch, "live"
            if epoch:
                return scheduled_epoch, None, "theo"
            if delay is not None:
                return scheduled_epoch + delay, delay, "live"
    before = [u for u in rt_updates if u[0] < seq and u[3] is not None]
    ref = before[-1] if before else next((u for u in rt_updates if u[3] is not None), None)
    if ref and ref[2] and abs(ref[2] - scheduled_epoch) < 6 * 3600 + abs(ref[3]):
        return scheduled_epoch + ref[3], ref[3], "live"
    return scheduled_epoch, None, "theo"


def crowd_for(trip_id, datestr, target_seq, now_ts):
    reps = [r for r in _reports.get((trip_id, datestr), []) if now_ts - r["ts"] < REPORT_TTL]
    if not reps:
        return None
    upstream = [r for r in reps if r["seq"] <= target_seq]
    if not upstream:
        return {"passed": True}
    best = max(r["seq"] for r in upstream)
    last3 = sorted((r for r in upstream if r["seq"] == best), key=lambda r: r["ts"])[-3:]
    return {"delay_s": int(statistics.median(r["delay_s"] for r in last3)),
            "ts": max(r["ts"] for r in last3), "n": len(last3)}


def compute_departures(data, rt_trips, stop_id, direction, now, limit, vehicles=None):
    vehicles = vehicles or {}
    now_ts = now.timestamp()
    items = []
    for offset in (-1, 0, 1):
        day = (now + timedelta(days=offset)).date()
        datestr = day.strftime("%Y%m%d")
        midnight = datetime(day.year, day.month, day.day, tzinfo=TZ)
        for tid, trip in data["trips"].items():
            if (trip.get("direction_id", "0") or "0") != direction:
                continue
            if not service_active(data, trip["service_id"], day):
                continue
            rows = data["st"].get(tid, [])
            for idx, row in enumerate(rows):
                if row["stop_id"] != stop_id or idx == len(rows) - 1:
                    continue
                sched = int((midnight + timedelta(seconds=row["dep"])).timestamp())
                if abs(sched - now_ts) > 3 * 3600 and offset != 0:
                    continue
                epoch, delay, mode = live_departure(rt_trips.get(tid), stop_id, row["seq"], sched)
                c = crowd_for(tid, datestr, row["seq"], now_ts)
                if c and c.get("passed"):
                    continue
                if c and (mode != "live" or c["ts"] > _rt["feed_ts"]):
                    delay, epoch, mode = c["delay_s"], sched + c["delay_s"], "crowd"
                official = tid in _rt["cancelled"] or (tid, stop_id) in _rt["skipped"]
                ncancel = sum(1 for ts in _cancels.get((tid, datestr), {}).values() if now_ts - ts < REPORT_TTL)
                last = data["stops"][rows[-1]["stop_id"]]
                items.append({
                    "trip_id": tid, "date": datestr, "scheduled": sched, "expected": epoch,
                    "delay_s": delay, "mode": mode, "live": mode == "live",
                    "to": stop_label(last, data["stops"]),
                    "vehicle": vehicles.get(tid),
                    "trip_label": bus_number(trip, rows),
                    "cancelled": official or ncancel >= CANCEL_MIN_REPORTS,
                    "cancel_source": "official" if official else "users",
                    "cancel_reports": ncancel,
                    "stops_left": len(rows) - idx - 1,
                })
    upcoming = sorted((i for i in items if i["expected"] >= now_ts - 60), key=lambda x: x["expected"])
    recent = sorted((i for i in items if now_ts - 20 * 60 <= i["expected"] < now_ts - 60),
                    key=lambda x: -x["expected"])
    return upcoming[:limit], recent[:3]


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
    deps, recent = compute_departures(data, _rt["trips"], stop_id, direction, now, limit, _rt["vehicles"])
    age = int(time.time() - _rt["feed_ts"]) if _rt["feed_ts"] else None
    return jsonify({
        "now": int(now.timestamp()),
        "departures": deps,
        "recent": recent,
        "alerts": _rt["alerts"],
        "rt_ok": _rt["error"] is None and _rt["feed_ts"] > 0,
        "rt_age_s": age,
    })


def _who():
    ip = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
          or request.remote_addr or "?")
    return hashlib.sha1(ip.encode()).hexdigest()[:12]


@app.post("/api/report")
def report():
    j = request.get_json(silent=True) or {}
    cancel = bool(j.get("cancelled"))
    try:
        tid, datestr, stop_id = str(j["trip_id"]), str(j["date"]), str(j["stop_id"])
        dmin = 0 if cancel else int(j["delay_min"])
        day = datetime.strptime(datestr, "%Y%m%d")
    except (KeyError, ValueError, TypeError):
        return jsonify(error="Signalement invalide."), 400
    if not -30 <= dmin <= 90:
        return jsonify(error="Écart trop grand pour être crédible."), 422
    data = load_static()
    rows = data["st"].get(tid)
    row = next((r for r in rows or [] if r["stop_id"] == stop_id), None)
    if not row:
        return jsonify(error="Ce car ne dessert pas cet arrêt."), 404
    midnight = datetime(day.year, day.month, day.day, tzinfo=TZ)
    sched = int((midnight + timedelta(seconds=row["dep"])).timestamp())
    now_ts = time.time()
    if cancel:
        if not -10 * 60 <= now_ts - sched <= 45 * 60:
            return jsonify(error="Ce car n'est pas attendu à cette heure."), 422
    elif abs(now_ts - (sched + dmin * 60)) > 15 * 60:
        return jsonify(error="Cet écart ne correspond pas à l'heure actuelle."), 422
    who = _who()
    with _lock:
        hits = _hits[who]
        while hits and now_ts - hits[0] > 600:
            hits.popleft()
        if len(hits) >= REPORT_MAX_PER_10MIN:
            return jsonify(error="Trop de signalements, réessaie dans quelques minutes."), 429
        hits.append(now_ts)
        if cancel:
            _cancels[(tid, datestr)][who] = now_ts
        else:
            lst = _reports[(tid, datestr)]
            lst[:] = [r for r in lst if not (r["who"] == who and r["seq"] == row["seq"])]
            lst.append({"seq": row["seq"], "delay_s": dmin * 60, "ts": now_ts, "who": who})
        for k in [k for k, v in _reports.items() if all(now_ts - r["ts"] > 3 * 3600 for r in v)]:
            del _reports[k]
        for k in [k for k, v in _cancels.items() if all(now_ts - t > 3 * 3600 for t in v.values())]:
            del _cancels[k]
    return jsonify(ok=True)


@app.get("/api/debug/stops")
def debug_stops():
    data = load_static()
    ids = {r["stop_id"] for rows in data["st"].values() for r in rows}
    return jsonify([dict(data["stops"][i], label=stop_label(data["stops"][i], data["stops"]))
                    for i in sorted(ids)])


@app.get("/api/debug/trips")
def debug_trips():
    data = load_static()
    q = request.args.get("q", "")
    out = []
    for tid, t in data["trips"].items():
        if q and q not in json.dumps(t):
            continue
        rows = data["st"].get(tid, [])
        first = f"{rows[0]['dep'] // 3600:02d}:{rows[0]['dep'] % 3600 // 60:02d}" if rows else None
        out.append(dict(t, first_dep=first))
    return jsonify(out[:30])


@app.get("/")
def index():
    return send_from_directory("static", "index.html")

from diagnostic import register
register(app, load_static, _rt, GTFS_CACHE, LINE, GTFS_RT_URL)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
