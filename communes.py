"""Commune + arrêt, d'après le tableau officiel BreizhGo (sens Rennes -> Fougères)."""
import re
import unicodedata

TABLE = [
    ("Rennes", "Gare routière"),
    ("Cesson-Sévigné", "Viasilva"), ("Cesson-Sévigné", "Village des Collectivités"),
    ("Thorigné-Fouillard", "Portail"),
    ("Liffré", "L'Ariançon"), ("Liffré", "Maurice Ravel"), ("Liffré", "Mairie"),
    ("Liffré", "Le Parc des Étangs"), ("Liffré", "Sévailles"),
    ("Gosné", "Rue Nationale"),
    ("Saint-Aubin-du-Cormier", "La Lisenderie"), ("Saint-Aubin-du-Cormier", "La Chaîne"),
    ("Saint-Aubin-du-Cormier", "Paillotte"),
    ("Mézières-sur-Couesnon", "Centre"),
    ("Rives-du-Couesnon", "St-Jean La Juellerie"), ("Rives-du-Couesnon", "St-Jean Centre"),
    ("Rives-du-Couesnon", "St-Marc Le Patis Buret"),
    ("La Chapelle-Saint-Aubert", "La Chaîne"), ("La Chapelle-Saint-Aubert", "La Salorge"),
    ("Romagné", "Bas du Bourg"), ("Romagné", "Centre"), ("Romagné", "Bonne Fontaine"),
    ("Romagné", "Sainte-Anne"), ("Romagné", "Les Estuaires"),
    ("Lécousse", "Parc"),
    ("Fougères", "Château"), ("Fougères", "Jean Jaurès"), ("Fougères", "Gare routière"),
]


def _n(s):
    s = unicodedata.normalize("NFD", s.lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _same(gtfs_name, official):
    g, t = _n(gtfs_name), _n(official)
    return g == t or g.endswith(" " + t)


def enrich(directions, overrides):
    ok = {}
    for key, d in directions.items():
        stops = d["stops"]
        best = {}
        for table in (TABLE, TABLE[::-1]):
            j, res = 0, {}
            for s in stops:
                for k in range(j, len(table)):
                    if _same(s["name"], table[k][1]):
                        res[s["id"]] = table[k]
                        j = k + 1
                        break
            for s in stops:
                if s["id"] not in res:
                    hits = [t for t in table if _same(s["name"], t[1])]
                    if len(hits) == 1:
                        res[s["id"]] = hits[0]
            if len(res) > len(best):
                best = res
        ok[key] = set(best)
        prev = "Autres arrêts"
        for s in stops:
            commune, name = best.get(s["id"], (None, None))
            if commune:
                s["name"] = name
                overrides.setdefault(s["id"], f"{commune} – {name}")
                prev = commune
            s["commune"] = commune or prev
        d["label"] = f"{stops[0]['commune']} → {stops[-1]['commune']}"
    if len(directions) == 2:
        ref_key = max(directions, key=lambda k: len(ok[k]))
        other_key = next(k for k in directions if k != ref_key)
        ref, other = directions[ref_key], directions[other_key]
        a, b = ref["stops"][0]["commune"], ref["stops"][-1]["commune"]
        first, last = other["stops"][0], other["stops"][-1]
        for stop, commune in ((first, b), (last, a)):
            if stop["id"] not in ok[other_key]:
                stop["commune"], stop["name"] = commune, "Gare routière"
                overrides.setdefault(stop["id"], f"{commune} – Gare routière")
        other["label"] = f"{b} → {a}"
