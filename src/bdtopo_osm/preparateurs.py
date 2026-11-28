"""Préparateurs : aplatir un enregistrement source imbriqué avant les règles.

Le moteur de règles lit des champs simples. Certaines sources publient des
structures : l'Annuaire de l'administration range adresses, téléphones et
horaires dans des listes JSON sérialisées en chaînes. Un préparateur les
déplie en colonnes simples ; les règles YAML gardent tous les arbitrages
(quel tag, à quelle condition).

Un préparateur déclare les champs qu'il CONSOMME (`lit`) : ils disparaissent de
l'enregistrement et comptent comme utilisés au contrôle de couverture. Les
autres champs passent tels quels, et `--strict` exige qu'une règle les lise ou
que `unmapped:` dise pourquoi elle ne le fait pas.
"""
from __future__ import annotations

import json
from typing import Any, Callable

PREPARATEURS: dict[str, Callable[[dict], dict]] = {}


def preparateur(name: str, lit: tuple[str, ...]):
    def register(fn):
        fn.lit = lit
        PREPARATEURS[name] = fn
        return fn

    return register


def _liste(value: Any) -> list:
    """Liste JSON sérialisée (ou déjà désérialisée), vide si absente."""
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return value
    try:
        out = json.loads(value)
    except (TypeError, ValueError):
        return []
    return out if isinstance(out, list) else []


def _texte(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ------------------------------------------------------------------- horaires

JOURS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
JOURS_OSM = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]


def _heure(value: Any) -> str | None:
    """« 08:30:00 » → « 08:30 »."""
    text = _texte(value)
    if not text or len(text) < 5 or text[2] != ":":
        return None
    return text[:5]


def horaires_osm(plages: list[dict]) -> str | None:
    """Plages de l'annuaire → syntaxe `opening_hours`.

    Une plage couvre un intervalle de jours (« Lundi » à « Vendredi ») et au
    plus deux créneaux. Plusieurs plages peuvent viser le même jour (le lundi
    matin dans l'une, l'après-midi dans l'autre) : en `opening_hours`, une
    règle plus tardive REMPLACE la précédente pour ce jour. On regroupe donc
    d'abord les créneaux par jour, puis les jours consécutifs aux créneaux
    identiques (`Mo-Fr 08:30-12:30,13:30-17:30; Sa 09:00-12:00`).

    None si une plage est illisible : mieux vaut pas d'horaires que des
    horaires faux.
    """
    par_jour: dict[int, list[str]] = {}
    for plage in plages:
        try:
            debut = JOURS.index(plage.get("nom_jour_debut"))
            fin = JOURS.index(plage.get("nom_jour_fin") or plage.get("nom_jour_debut"))
        except ValueError:
            return None
        if fin < debut:
            return None
        creneaux = []
        for i in (1, 2):
            h1, h2 = _heure(plage.get(f"valeur_heure_debut_{i}")), _heure(plage.get(f"valeur_heure_fin_{i}"))
            if h1 and h2:
                creneaux.append(f"{h1}-{h2}")
            elif h1 or h2:
                return None
        if not creneaux:
            return None
        for jour in range(debut, fin + 1):
            par_jour.setdefault(jour, [])
            for c in creneaux:
                if c not in par_jour[jour]:
                    par_jour[jour].append(c)
    if not par_jour:
        return None

    regles: list[str] = []
    jours = sorted(par_jour)
    i = 0
    while i < len(jours):
        j = i
        valeur = ",".join(sorted(par_jour[jours[i]]))
        while (j + 1 < len(jours) and jours[j + 1] == jours[j] + 1
               and ",".join(sorted(par_jour[jours[j + 1]])) == valeur):
            j += 1
        a, b = JOURS_OSM[jours[i]], JOURS_OSM[jours[j]]
        span = a if i == j else (f"{a},{b}" if j == i + 1 else f"{a}-{b}")
        regles.append(f"{span} {valeur}")
        i = j + 1
    return "; ".join(regles)


# ----------------------------------------------------- annuaire administration


@preparateur(
    "annuaire_service_public",
    lit=("pivot", "adresse", "telephone", "site_internet", "plage_ouverture"),
)
def annuaire_service_public(record: dict) -> dict:
    """Un guichet de l'Annuaire de l'administration (export OpenDataSoft).

    - `pivot` → `type_service` (le premier type de guichet) et `types_service`
      (tous, séparés par « ; » : un même lieu peut être mairie et agence
      postale) ;
    - `adresse` → l'adresse physique (`type_adresse` = « Adresse »), jamais
      l'adresse postale, qui peut être une boîte postale ; ses coordonnées
      sont celles du guichet ;
    - `telephone`, `site_internet` → le premier, et le nombre d'autres ;
    - `plage_ouverture` → `horaires_osm` (cf. `horaires_osm`), et les
      commentaires des plages, qui disent souvent ce que la syntaxe ne
      peut pas dire (« fermé en juillet-août », « semaines impaires »).
    """
    out = {k: v for k, v in record.items() if k not in annuaire_service_public.lit}

    pivots = _liste(record.get("pivot"))
    types = [p.get("type_service_local") for p in pivots if p.get("type_service_local")]
    out["type_service"] = types[0] if types else None
    out["types_service"] = ";".join(types) if len(types) > 1 else None

    adresses = _liste(record.get("adresse"))
    physique = next((a for a in adresses if a.get("type_adresse") == "Adresse"), None)
    physique = physique or {}
    out["adresse_voie"] = _texte(physique.get("numero_voie"))
    out["adresse_complement"] = _texte(" ".join(
        filter(None, (_texte(physique.get("complement1")), _texte(physique.get("complement2"))))
    ))
    out["adresse_code_postal"] = _texte(physique.get("code_postal"))
    out["adresse_commune"] = _texte(physique.get("nom_commune"))
    out["longitude"] = _texte(physique.get("longitude"))
    out["latitude"] = _texte(physique.get("latitude"))

    telephones = [t.get("valeur") for t in _liste(record.get("telephone")) if _texte(t.get("valeur"))]
    out["telephone_principal"] = telephones[0] if telephones else None
    out["telephones_autres"] = ";".join(telephones[1:]) if len(telephones) > 1 else None

    sites = [s.get("valeur") for s in _liste(record.get("site_internet")) if _texte(s.get("valeur"))]
    out["site_internet_principal"] = sites[0] if sites else None

    plages = _liste(record.get("plage_ouverture"))
    out["horaires_osm"] = horaires_osm(plages) if plages else None
    commentaires = [_texte(p.get("commentaire")) for p in plages]
    out["horaires_commentaires"] = " ".join(c for c in commentaires if c) or None
    return out
