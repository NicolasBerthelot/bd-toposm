"""Accueil des guichets : catalogue, communes, export local."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from shapely.geometry import LineString, Point, Polygon

from bdtopo_osm import store
from bdtopo_osm.api import create_app
from bdtopo_osm.pipeline import _emit
from bdtopo_osm.topology import MemoryBuilder

# Une commune carrée de 0,1° de côté, un bâtiment dedans, un dehors, une
# route qui en sort, une station de recharge dedans.
COMMUNE = Polygon([(0.30, 46.55), (0.40, 46.55), (0.40, 46.65), (0.30, 46.65), (0.30, 46.55)])


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    builder = MemoryBuilder()

    def add(geom, tags, layer, **kw):
        for kind, eid in _emit(builder, geom, tags, **kw):
            builder.record_provenance(kind, eid, layer, {})

    add(COMMUNE, {"boundary": "administrative", "admin_level": "8", "name": "Exempleville",
                  "ref:INSEE": "86999", "ref:FR:IGN:cleabs": "COMMUNE0001"}, "commune",
        polygon_mode="boundary")
    add(Polygon([(0.35, 46.60), (0.3501, 46.60), (0.3501, 46.6001), (0.35, 46.6001), (0.35, 46.60)]),
        {"building": "house", "ref:FR:IGN:cleabs": "BATIMENT0001"}, "batiment")
    add(Polygon([(0.45, 46.60), (0.4501, 46.60), (0.4501, 46.6001), (0.45, 46.6001), (0.45, 46.60)]),
        {"building": "yes", "ref:FR:IGN:cleabs": "BATIMENT0002"}, "batiment")
    add(LineString([(0.38, 46.60), (0.42, 46.60)]),
        {"highway": "residential", "name": "Rue de l'Exemple", "ref:FR:IGN:cleabs": "TRONROUT0001"},
        "troncon_de_route")
    add(Point(0.36, 46.61), {"amenity": "charging_station", "ref:EU:EVSE": "FRXXXP1", "capacity": "2"}, "irve")

    path = tmp_path_factory.mktemp("guichets") / "g.db"
    con = store.connect(path)
    store.load(con, builder)
    con.close()
    return path


@pytest.fixture(scope="module")
def client(db):
    return TestClient(create_app(db, readonly=True))


def _export(client, **params):
    r = client.get("/api/bdfrance/export", params=params)
    assert r.status_code == 200, r.text
    return r


# --------------------------------------------------------------- catalogue


def test_catalogue_compte_les_objets_par_guichet(client):
    doc = client.get("/api/bdfrance/guichets").json()
    par_id = {g["id"]: g for g in doc["guichets"]}
    assert par_id["bati"]["objets"] == 2
    assert par_id["recharge"]["objets"] == 1
    assert par_id["hydro"]["objets"] == 0
    assert par_id["recharge"]["couches_presentes"] == ["irve"]
    assert all(g["famille"] in doc["familles"] for g in doc["guichets"])
    # Chaque guichet dit comment on y contribue : les règles différeront par thème.
    assert all(g["contribution"]["mode"] in doc["_modes"] for g in doc["guichets"])


def test_catalogue_couvre_les_couches_converties():
    """Toute couche du socle et toute source tierce appartient à un guichet :
    sinon elle n'est visible qu'en vue générale."""
    import yaml

    from bdtopo_osm.api import WEB_DIR
    from bdtopo_osm.pipeline import RULES_DIR

    manifest = yaml.safe_load((RULES_DIR / "socle.yaml").read_text(encoding="utf-8"))
    couches = {e["layer"] for e in manifest["couches"] + manifest["sources_tierces"]}
    doc = json.loads((WEB_DIR / "guichets.json").read_text(encoding="utf-8"))
    rangees = {c for g in doc["guichets"] for c in g["couches"]}
    assert couches - rangees == set()


def test_communes_de_la_base(client):
    communes = client.get("/api/bdfrance/communes").json()
    assert [c["insee"] for c in communes] == ["86999"]
    assert communes[0]["nom"] == "Exempleville"
    assert communes[0]["bbox"] == pytest.approx([0.30, 46.55, 0.40, 46.65])


# ------------------------------------------------------------------ export


def test_export_geojson_filtre_par_commune(client):
    r = _export(client, format="geojson", commune="86999", layers="batiment", guichet="bati")
    assert 'filename="bdfrance-bati-86999.geojson"' in r.headers["content-disposition"]
    doc = r.json()
    refs = [f["properties"]["ref:FR:IGN:cleabs"] for f in doc["features"]]
    assert refs == ["BATIMENT0001"]                       # le second est hors commune
    f = doc["features"][0]
    assert f["geometry"]["type"] == "Polygon"
    assert f["properties"]["@couche"] == "batiment"
    assert f["properties"]["@id"].startswith("way/")


def test_export_objet_a_cheval_sort_entier(client):
    doc = _export(client, format="geojson", commune="86999", layers="troncon_de_route").json()
    (route,) = doc["features"]
    assert route["geometry"]["type"] == "LineString"
    assert route["geometry"]["coordinates"][-1] == [0.42, 46.60]   # au-delà de la limite


def test_export_limite_reconstituee_en_surface(client):
    doc = _export(client, format="geojson", commune="86999", layers="commune").json()
    (limite,) = doc["features"]
    assert limite["geometry"]["type"] == "MultiPolygon"
    assert limite["properties"]["ref:INSEE"] == "86999"


def test_export_csv_pour_tableur(client):
    r = _export(client, format="csv", commune="86999", layers="irve", guichet="recharge")
    text = r.content.decode("utf-8")
    assert text.startswith("﻿")                     # BOM : Excel lit l'UTF-8
    header, row = text.lstrip("﻿").splitlines()
    cols = header.split(";")
    assert cols[:4] == ["@id", "@couche", "lon", "lat"] and cols[-1] == "geometrie_wkt"
    values = dict(zip(cols, row.split(";")))
    assert values["ref:EU:EVSE"] == "FRXXXP1"
    assert values["geometrie_wkt"] == "POINT (0.36 46.61)"


def test_export_osm(client):
    r = _export(client, format="osm", commune="86999", layers="irve")
    assert r.text.lstrip().startswith("<?xml")
    assert 'k="ref:EU:EVSE" v="FRXXXP1"' in r.text


def test_export_toute_la_base_sans_territoire(client):
    doc = _export(client, format="geojson", layers="batiment").json()
    assert len(doc["features"]) == 2


@pytest.mark.parametrize("params, status", [
    ({"format": "shp", "commune": "86999"}, 400),
    ({"commune": "86999", "bbox": "0.3,46.5,0.4,46.6"}, 400),
    ({"commune": "00000"}, 404),
    ({"bbox": "0,40,5,45"}, 400),                         # emprise trop large
])
def test_export_parametres_invalides(client, params, status):
    assert client.get("/api/bdfrance/export", params=params).status_code == status


# -------------------------------------------------------------- pages


def test_accueil_servi_a_cote_de_l_editeur(db, tmp_path):
    id_dir = tmp_path / "id"
    id_dir.mkdir()
    (id_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    c = TestClient(create_app(db, readonly=True, id_dir=id_dir))
    accueil = c.get("/accueil")
    assert accueil.status_code == 200 and "Les guichets collaboratifs" in accueil.text
    editeur = c.get("/")
    assert "iD.min.js" in editeur.text and "accueil" in editeur.text
    assert c.get("/guichets.json").json()["guichets"]


def test_chaque_guichet_regle_sa_carte():
    """Chaque thème a son fond et sa façon d'afficher les surfaces : on ne
    corrige pas une route (sur la photo) comme on place une borne (sur le
    plan des rues). Les fonds ajoutés par l'instance (fonds.json) doivent
    exister ; les autres viennent du catalogue d'iD."""
    from bdtopo_osm.api import WEB_DIR

    catalogue = json.loads((WEB_DIR / "guichets.json").read_text(encoding="utf-8"))
    nos_fonds = {f["id"] for f in json.loads((WEB_DIR / "fonds.json").read_text(encoding="utf-8"))["fonds"]}
    for g in catalogue["guichets"]:
        carte = g["carte"]
        assert carte["fond"], g["id"]
        assert carte["remplissage"] in ("wireframe", "partial", "full"), g["id"]
        assert carte["pourquoi"].strip(), g["id"]
        assert set(carte) <= set(catalogue["_carte"]) - {"_choix"}, g["id"]
        for surcouche in carte.get("surcouches", []):
            assert surcouche in nos_fonds, surcouche
    fonds = {g["id"]: g["carte"]["fond"][0] for g in catalogue["guichets"]}
    assert fonds["recharge"] != fonds["voirie"]
