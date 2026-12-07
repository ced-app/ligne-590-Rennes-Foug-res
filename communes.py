"""Commune + arrêt, d'après les fiches horaires officielles BreizhGo (ligne 590)."""
import re
import unicodedata

COMMUNES = ["Rennes", "Cesson-Sévigné", "Thorigné-Fouillard", "Liffré", "Gosné",
            "Saint-Aubin-du-Cormier", "Mézières-sur-Couesnon", "Rives-du-Couesnon",
            "La Chapelle-Saint-Aubert", "Romagné", "Lécousse", "Fougères"]

TABLE = [
    ("Rennes", "Gare routière"),
    ("Cesson-Sévigné", "Viasilva"), ("Cesson-Sévigné", "Village des Collectivités"),
    ("Thorigné-Fouillard", "Portail"),
    ("Liffré", "L'Ariançon"), ("Liffré", "Maurice Ravel"), ("Liffré", "Mairie"),
    ("Liffré", "Le Parc des Étangs"), ("Liffré", "Sévailles"),
    ("Gosné", "Rue Nationale"),
    ("Saint-Aubin-du-Cormier", "La Lisenderie"), ("Saint-Aubin-du-Cormier", "La Chaîne"),
    ("Saint-Aubin-du-Cormier", "Paillotte"), ("Saint-Aubin-du-Cormier", "Collège Sainte-Anne"),
    ("Mézières-sur-Couesnon", "Centre"),
    ("Rives-du-Couesnon", "St-Jean La Juellerie"), ("Rives-du-Couesnon", "St-Jean Centre"),
    ("Rives-du-Couesnon", "St-Marc Le Patis Buret"),
    ("La Chapelle-Saint-Aubert", "La Chaîne"), ("La Chapelle-Saint-Aubert", "La Salorge"),
    ("Romagné", "Bas du Bourg"), ("Romagné", "Centre"), ("Romagné", "Bonne Fontaine"),
    ("Romagné", "Sainte-Anne"), ("Romagné", "Les Estuaires"),
    ("Lécousse", "Parc"),
    ("Fougères", "Château"), ("Fougères", "Jean Jaurès"), ("Fougères", "Place Carnot"),
    ("Fougères", "Gare routière"),
]
STOP = {"de", "des", "du", "la", "le", "les", "l", "d", "au", "aux", "sur", "en"}
IDX = {c: i for i, c in enumerate(COMMUNES)}
LABELS = {"0": "Rennes → Fougères", "1": "Fougères → Rennes"}
TERMINI = {"0": ("Rennes", "Fougères"), "1": ("Fougères", "Rennes")}


def _n(s):
    s = unicodedata.normalize("NFD", s.lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _tok(s):
    return frozenset(t for t in _n(s).split() if t not in STOP)


ENTRIES = [(c, n, _tok(n)) for c, n in TABLE]


def _matches(name):
    gt = _tok(name)
    hits = [e for e in ENTRIES if e[2] and e[2] <= gt]
    if not hits:
        return []
    top = max(len(e[2]) for e in hits)
    hits = [e for e in hits if len(e[2]) == top]
    gn = _n(name)
    return [e for e in hits if _n(e[0]) in gn] or hits


def enrich(directions, overrides):
    ok = {}
    for key, d in directions.items():
        stops = d["stops"]
        res, cands = {}, {}
        for s in stops:
            h = _matches(s["name"])
            if len({(e[0], e[1]) for e in h}) == 1:
                res[s["id"]] = (h[0][0], h[0][1])
            elif h:
                cands[s["id"]] = h
        base = dict(res)

        def near(i, step):
            j = i + step
            while 0 <= j < len(stops):
                if stops[j]["id"] in base:
                    return IDX[base[stops[j]["id"]][0]]
                j += step
            return None

        for i, s in enumerate(stops):
            if s["id"] in cands:
                ref = [x for x in (near(i, -1), near(i, 1)) if x is not None]
                c = cands[s["id"]]
                e = min(c, key=lambda e: abs(IDX[e[0]] - sum(ref) / len(ref))) if ref else c[0]
                res[s["id"]] = (e[0], e[1])
        ok[key] = set(res)
        for s in stops:
            r = res.get(s["id"])
            if r:
                s["name"] = r[1]
                overrides.setdefault(s["id"], f"{r[0]} – {r[1]}")
                s["commune"] = r[0]
        prev = None
        for s in stops:
            if s["id"] in res:
                prev = s["commune"]
            elif prev:
                s["commune"] = prev
        nxt = None
        for s in reversed(stops):
            if s["id"] in res:
                nxt = s["commune"]
            elif "commune" not in s:
                s["commune"] = nxt or "Autres arrêts"
        ends = TERMINI.get(key)
        if ends:
            for stop, commune in ((stops[0], ends[0]), (stops[-1], ends[1])):
                if stop["id"] not in res:
                    stop["commune"], stop["name"] = commune, "Gare routière"
                    overrides.setdefault(stop["id"], f"{commune} – Gare routière")
        d["label"] = LABELS.get(key, f"{stops[0]['commune']} → {stops[-1]['commune']}")
