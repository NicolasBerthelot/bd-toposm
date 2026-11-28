"""Annuaire de l'administration : préparateur, horaires, adresses, règle.

`tests/data/annuaire_extrait.json` est un extrait RÉEL de l'export de
l'annuaire (DILA, Licence Ouverte 2.0), dix guichets de la Vienne, noms des
responsables retirés (`affectation_personne`). Il couvre une mairie, une
police municipale, un France services, un SIP, un CCAS, des types sans
équivalent OSM, un guichet aux horaires commentés, un sans coordonnées, un
sans type.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("geopandas")

from bdtopo_osm import source, store
from bdtopo_osm.computers import adresse_fr, telephone_fr
from bdtopo_osm.mapping import RuleSet
from bdtopo_osm.pipeline import RULES_DIR, convert
from bdtopo_osm.preparateurs import annuaire_service_public, horaires_osm

EXTRAIT = Path(__file__).parent / "data" / "annuaire_extrait.json"
VIENNE = "bbox:-0.11,46.04,1.22,47.18"


def plage(debut, fin, h1, h2, h3="", h4="", commentaire=""):
    return {"nom_jour_debut": debut, "nom_jour_fin": fin,
            "valeur_heure_debut_1": h1, "valeur_heure_fin_1": h2,
            "valeur_heure_debut_2": h3, "valeur_heure_fin_2": h4, "commentaire": commentaire}


# ------------------------------------------------------------------ horaires


def test_horaires_semaine_simple():
    assert horaires_osm([plage("Lundi", "Vendredi", "08:30:00", "12:30:00", "13:30:00", "17:30:00")]) \
        == "Mo-Fr 08:30-12:30,13:30-17:30"


def test_horaires_meme_jour_dans_deux_plages_fusionnes():
    """En opening_hours, `Mo 08:30-12:00; Mo 14:00-17:00` ne garderait que
    l'après-midi : les créneaux d'un même jour doivent être réunis."""
    out = horaires_osm([
        plage("Lundi", "Lundi", "08:30:00", "12:00:00"),
        plage("Lundi", "Lundi", "14:00:00", "17:00:00"),
        plage("Mardi", "Vendredi", "08:30:00", "12:00:00"),
    ])
    assert out == "Mo 08:30-12:00,14:00-17:00; Tu-Fr 08:30-12:00"


def test_horaires_jours_regroupes_et_samedi():
    out = horaires_osm([
        plage("Lundi", "Mardi", "09:00:00", "12:00:00"),
        plage("Mercredi", "Mercredi", "09:00:00", "12:00:00"),
        plage("Samedi", "Samedi", "09:00:00", "12:00:00"),
    ])
    assert out == "Mo-We 09:00-12:00; Sa 09:00-12:00"


def test_horaires_deux_jours_consecutifs():
    assert horaires_osm([plage("Jeudi", "Vendredi", "09:00:00", "12:00:00")]) == "Th,Fr 09:00-12:00"


@pytest.mark.parametrize("plages", [
    [plage("Lundi", "Vendredi", "08:30:00", "")],             # créneau incomplet
    [plage("Lun", "Vendredi", "08:30:00", "12:00:00")],       # jour illisible
    [plage("Vendredi", "Lundi", "08:30:00", "12:00:00")],     # intervalle inversé
])
def test_horaires_illisibles_ne_produisent_rien(plages):
    assert horaires_osm(plages) is None


# ------------------------------------------------------- contacts, adresses


@pytest.mark.parametrize("voie, attendu", [
    ("19 rue Salvador-Allende", {"addr:housenumber": "19", "addr:street": "Rue Salvador-Allende"}),
    ("1bis Cité de la Roche", {"addr:housenumber": "1bis", "addr:street": "Cité de la Roche"}),
    ("Place de l’Eglise", {"addr:street": "Place de l’Eglise"}),
    ("1 le Toffé", {"addr:housenumber": "1", "addr:place": "Le Toffé"}),
    ("8 Rue Hemmoor, Couhé", {}),
    ("BP 123", {}),
])
def test_adresse_fr(voie, attendu):
    assert adresse_fr({"v": voie}, {"champ": "v"}) == attendu


def test_telephone_fr():
    assert telephone_fr({"t": "05 49 88 13 01"}, {"champ": "t"}) == {"phone": "+33 5 49 88 13 01"}
    assert telephone_fr({"t": "3939"}, {"champ": "t"}) == {"phone": "3939"}
    assert telephone_fr({}, {"champ": "t"}) == {}


# --------------------------------------------------------------- préparateur


def test_preparateur_deplie_les_listes():
    records = json.loads(EXTRAIT.read_text(encoding="utf-8"))
    mairie = next(r for r in records if r["nom"] == "Mairie - Poitiers")
    out = annuaire_service_public(mairie)
    assert out["type_service"] == "mairie"
    assert out["longitude"] and out["latitude"]
    assert out["adresse_code_postal"] == "86000"
    for consumed in annuaire_service_public.lit:
        assert consumed not in out


# --------------------------------------------------------------------- règle


@pytest.fixture(scope="module")
def guichets():
    rules = RuleSet.load(RULES_DIR / "annuaire_service_public.yaml")
    gdf = source.load_layer("annuaire_service_public", source.resolve_territoire(VIENNE),
                            rules.source, EXTRAIT)
    return rules, gdf


def test_couverture_complete(guichets):
    rules, gdf = guichets
    cov = rules.coverage(gdf.columns)
    assert cov["uncovered"] == set()
    assert cov["unknown"] == set()


def test_guichet_sans_coordonnees_ecarte(guichets):
    _, gdf = guichets
    assert gdf.attrs["dropped_rows"] == {"Coordonnées absentes ou illisibles": 1}
    assert len(gdf) == 9


def _tags(guichets, nom):
    rules, gdf = guichets
    row = gdf[gdf["nom"] == nom].iloc[0].drop("geometry").to_dict()
    return rules.apply(row)


def test_mairie(guichets):
    tags = _tags(guichets, "Mairie - Poitiers")
    assert tags["amenity"] == "townhall"
    assert tags["annuaire:id"]
    assert tags["phone"].startswith("+33 ")
    assert "fixme" not in tags


def test_police_municipale(guichets):
    tags = _tags(guichets, "Police municipale - Poitiers")
    assert (tags["amenity"], tags["police:FR"]) == ("police", "police_municipale")


def test_type_sans_equivalent_signale_par_fixme(guichets):
    tags = _tags(guichets, "Mission locale pour l'insertion professionnelle et sociale des jeunes (16-25 ans) - Poitiers")
    assert "fixme" in tags and "amenity" not in tags and "office" not in tags


def test_horaires_commentes_hors_opening_hours(guichets):
    rules, gdf = guichets
    for _, row in gdf.iterrows():
        tags = rules.apply(row.drop("geometry").to_dict())
        if "annuaire:horaires_commentaire" in tags or "annuaire:commentaire_plage_ouverture" in tags:
            assert "opening_hours" not in tags
            break
    else:
        pytest.fail("l'extrait devrait contenir un guichet aux horaires commentés")


def test_conversion_et_idmap(tmp_path):
    db = tmp_path / "a.db"
    _, reports, _ = convert(["annuaire_service_public"], VIENNE, None, db=db,
                            inputs={"annuaire_service_public": EXTRAIT})
    assert reports[0].converted == 9
    con = store.connect(db, read_only=True)
    try:
        n = con.execute("SELECT count(*) FROM idmap").fetchone()[0]
        layers = {r[0] for r in con.execute("SELECT DISTINCT layer FROM provenance")}
    finally:
        con.close()
    assert n == 9 and layers == {"annuaire_service_public"}
