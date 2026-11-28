"""Sources tierces : lecteur CSV, regroupement, identifiant, explication.

L'extrait `tests/data/irve_extrait.csv` est FICTIF (identifiants FRXXX…,
contacts example.org) mais suit les colonnes du fichier IRVE consolidé. Il
réunit les cas qui comptent : une station à deux points de charge dont l'un
est republié par un second producteur, une station rapide CCS + CHAdeMO, une
ligne « Non concerné », une ligne sans coordonnées, une ligne hors emprise.
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("geopandas")

from bdtopo_osm import source, store
from bdtopo_osm.mapping import RuleSet
from bdtopo_osm.pipeline import RULES_DIR, convert

EXTRAIT = Path(__file__).parent / "data" / "irve_extrait.csv"
POITIERS = "bbox:0.2,46.5,0.5,46.7"


@pytest.fixture(scope="module")
def irve_rules() -> RuleSet:
    return RuleSet.load(RULES_DIR / "irve.yaml")


@pytest.fixture(scope="module")
def stations(irve_rules):
    terr = source.resolve_territoire(POITIERS)
    return source.load_layer("irve", terr, irve_rules.source, EXTRAIT)


# ------------------------------------------------------------------ lecteur


@pytest.mark.parametrize("raw, expected", [
    ("true", True), ("True", True), ("1", True), ("oui", True),
    ("false", False), ("FALSE", False), ("0", False), ("non", False),
    ("", None), (None, None), ("peut-être", None),
])
def test_booleens_csv(raw, expected):
    """« false » est une chaîne non vide : sans conversion, elle serait vraie."""
    assert source.parse_bool(raw) is expected


def test_regroupement_par_station(stations):
    assert sorted(stations["id_station_itinerance"]) == ["FRXXXP86194001", "FRXXXP86194002"]
    a = stations.set_index("id_station_itinerance").loc["FRXXXP86194001"]
    # Trois lignes, dont un point de charge publié deux fois : deux PDC.
    assert a["nb_pdc"] == 2
    assert a["nb_type_2"] == 2
    assert a["nb_type_2_cable"] == 1
    assert a["puissance_type_2"] == 22.0
    assert a["tous_gratuits"] is False


def test_lignes_ecartees_par_le_lecteur_sont_comptees(stations):
    dropped = stations.attrs["dropped_rows"]
    assert dropped["Coordonnées absentes ou illisibles"] == 1
    assert sum(dropped.values()) == 2          # + la ligne « Non concerné »
    # La ligne parisienne n'est pas écartée : elle est hors territoire.
    assert stations.attrs["rows_read"] == 7


def test_divergence_au_sein_d_un_groupe_signalee(stations):
    assert stations.attrs["heterogeneous"]["tarification"] == 1


def test_geometrie_en_wgs84(stations):
    assert stations.crs.to_epsg() == 4326
    assert set(stations.geometry.geom_type) == {"Point"}


# ------------------------------------------------------------------- règles


def test_couverture_complete(irve_rules, stations):
    """Le pendant de `--strict` : aucun champ ignoré en silence."""
    cov = irve_rules.coverage(stations.columns)
    assert cov["uncovered"] == set()
    assert cov["unknown"] == set()


def test_tags_station_rapide(irve_rules, stations):
    b = stations.set_index("id_station_itinerance", drop=False).loc["FRXXXP86194002"]
    tags = irve_rules.apply(b.drop("geometry").to_dict())
    assert tags["amenity"] == "charging_station"
    assert tags["ref:EU:EVSE"] == "FRXXXP86194002"
    assert tags["socket:type2_combo"] == "1"
    assert tags["socket:type2_combo:output"] == "150 kW"
    assert tags["fee"] == "no"
    assert tags["access"] == "customers"
    assert "socket:type2" not in tags          # zéro prise : pas de tag


def test_acces_reserve_sans_precision_ne_produit_pas_de_tag(irve_rules):
    tags = irve_rules.apply({"id_station_itinerance": "X", "condition_acces": "Accès réservé",
                             "implantation_station": "Voirie"})
    assert "access" not in tags
    assert tags["irve:condition_acces"] == "Accès réservé"


def test_source_inconnue_refusee():
    from bdtopo_osm.source import SourceSpec

    with pytest.raises(ValueError):
        SourceSpec.from_doc({"type": "shapefile"})
    with pytest.raises(ValueError):
        SourceSpec.from_doc({"type": "csv"})            # sans colonnes lon/lat
    with pytest.raises(ValueError):
        SourceSpec.from_doc({"type": "csv", "lon": "x", "lat": "y", "inconnu": 1})


def test_regle_bdtopo_inchangee():
    rules = RuleSet.load(RULES_DIR / "terrain_de_sport.yaml")
    assert rules.source.type == "bdtopo"
    assert rules.identifiant == store.CLEABS_TAG
    assert rules.common_unmapped                       # métadonnées IGN héritées


# ---------------------------------------------------------------- bout en bout


def test_conversion_base_idmap_et_explication(tmp_path):
    from fastapi.testclient import TestClient

    from bdtopo_osm.api import create_app

    db = tmp_path / "irve.db"
    builder, reports, _ = convert(["irve"], POITIERS, None, db=db, inputs={"irve": EXTRAIT})
    assert reports[0].converted == 2
    assert reports[0].coverage["uncovered"] == set()
    # Une métadonnée écartée qui varie ne fait pas de bruit dans le rapport.
    assert set(reports[0].heterogeneous) == {"tarification"}

    con = store.connect(db, read_only=True)
    try:
        rows = con.execute("SELECT cleabs, element_type FROM idmap ORDER BY cleabs").fetchall()
        node_id = con.execute(
            "SELECT element_id FROM idmap WHERE cleabs = 'FRXXXP86194001'"
        ).fetchone()[0]
    finally:
        con.close()
    assert [tuple(r) for r in rows] == [("FRXXXP86194001", "node"), ("FRXXXP86194002", "node")]

    client = TestClient(create_app(db, readonly=True))
    body = client.get(f"/api/bdfrance/explain/node/{node_id}").json()
    assert body["layer"] == "irve"
    assert body["source"] == "Base nationale des IRVE"
    assert body["tags"]["capacity"]["fields"] == {"nb_pdc": 2}
    assert "nbre_pdc" in body["tags"]["capacity"]["motif"]

    # Filtrage serveur par couche, comme pour la BD Topo.
    r = client.get("/api/0.6/map.json", params={"bbox": "0.2,46.5,0.5,46.7", "layers": "irve"})
    nodes = [e for e in r.json()["elements"] if e["type"] == "node"]
    assert len(nodes) == 2
    r = client.get("/api/0.6/map.json", params={"bbox": "0.2,46.5,0.5,46.7", "layers": "batiment"})
    assert not [e for e in r.json()["elements"] if e["type"] == "node"]


def test_identifiant_non_declare_refuse(tmp_path):
    rules = tmp_path / "rules"
    rules.mkdir()
    doc = (RULES_DIR / "irve.yaml").read_text(encoding="utf-8")
    (rules / "irve.yaml").write_text(
        doc.replace("identifiant: ref:EU:EVSE", "identifiant: ref:inconnu"), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="IDENTITY_TAGS"):
        convert(["irve"], POITIERS, None, rules_dir=rules, inputs={"irve": EXTRAIT})
