"""Page de diagnostic : /diagnostic (mémoire, taille des horaires, contenu du flux temps réel)."""
import csv
import io
import os
import sys
import time
import zipfile
from collections import Counter

import requests
from flask import Response
from google.transit import gtfs_realtime_pb2

MO = 1024 * 1024


def _deep(o, seen=None):
    seen = seen if seen is not None else set()
    if id(o) in seen:
        return 0
    seen.add(id(o))
    n = sys.getsizeof(o)
    if isinstance(o, dict):
        n += sum(_deep(k, seen) + _deep(v, seen) for k, v in o.items())
    elif isinstance(o, (list, tuple, set, frozenset)):
        n += sum(_deep(i, seen) for i in o)
    return n


def _mem():
    rss = peak = None
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS"):
                    rss = int(line.split()[1]) / 1024
                if line.startswith("VmHWM"):
                    peak = int(line.split()[1]) / 1024
    except Exception:
        pass
    return rss, peak


def register(app, load_static, rt, cache, line, rt_url):
    stats = {}

    def all_lines():
        if stats:
            return stats
        with zipfile.ZipFile(cache) as z:
            rd = lambda n: csv.DictReader(io.TextIOWrapper(z.open(n), "utf-8-sig"))
            names = {r["route_id"]: (r.get("route_short_name") or "").strip() for r in rd("routes.txt")}
            t2r = {t["trip_id"]: t["route_id"] for t in rd("trips.txt")}
            rows = Counter()
            for row in rd("stop_times.txt"):
                rid = t2r.get(row["trip_id"])
                if rid is not None:
                    rows[rid] += 1
        mine = {rid for rid, n in names.items() if n == line}
        stats.update(lignes=len({n for n in names.values() if n}), courses=len(t2r),
                     horaires=sum(rows.values()), horaires_ligne=sum(rows[r] for r in mine),
                     zip_mo=os.path.getsize(cache) / MO)
        return stats

    @app.get("/diagnostic")
    def diagnostic():
        data = load_static()
        a = all_lines()
        st_mo = (_deep(data["st"]) + _deep(data["trips"])) / MO
        ratio = a["horaires"] / max(1, a["horaires_ligne"])
        rss, peak = _mem()
        L = [f"DIAGNOSTIC (ligne {line})", "",
             "== Horaires BreizhGo (fichier GTFS) ==",
             f"Taille du fichier : {a['zip_mo']:.1f} Mo",
             f"Lignes : {a['lignes']} | courses : {a['courses']} | passages aux arrêts : {a['horaires']}",
             f"Ligne {line} : {a['horaires_ligne']} passages ({100 * a['horaires_ligne'] / max(1, a['horaires']):.1f} % du total)",
             "", "== Mémoire ==",
             f"Utilisée maintenant : {rss:.0f} Mo" if rss else "Utilisée maintenant : inconnue",
             f"Pic depuis le démarrage : {peak:.0f} Mo" if peak else "Pic : inconnu",
             f"Horaires de la ligne {line} en mémoire : {st_mo:.1f} Mo",
             f"Estimation pour TOUTES les lignes : {st_mo * ratio:.1f} Mo (x{ratio:.0f})"]
        if rss:
            L.append(f"Mémoire totale estimée si toutes les lignes : {rss - st_mo + st_mo * ratio:.0f} Mo (limite gratuite ~512 Mo)")
        L += ["", "== Flux temps réel =="]
        try:
            r = requests.get(rt_url, timeout=15)
            r.raise_for_status()
            feed = gtfs_realtime_pb2.FeedMessage()
            feed.ParseFromString(r.content)
            kinds, canc, skip = Counter(), 0, 0
            for e in feed.entity:
                for k in ("trip_update", "alert", "vehicle"):
                    if e.HasField(k):
                        kinds[k] += 1
                if e.HasField("trip_update"):
                    tu = e.trip_update
                    canc += tu.trip.schedule_relationship == 3
                    skip += sum(1 for u in tu.stop_time_update if u.schedule_relationship == 1)
            L += [f"Âge du flux : {int(time.time() - feed.header.timestamp) // 60} min",
                  f"Mises à jour de courses : {kinds['trip_update']} | alertes : {kinds['alert']} | positions de véhicules : {kinds['vehicle']}",
                  f"Courses marquées supprimées : {canc} | arrêts supprimés : {skip}"]
        except Exception as ex:
            L.append(f"Erreur de lecture du flux : {ex}")
        return Response("\n".join(L), mimetype="text/plain; charset=utf-8")
