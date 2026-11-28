"""Export local d'un guichet : la donnée de la base, modifications comprises.

L'éditeur travaille en nodes / ways / relations ; un agent qui télécharge la
donnée de sa commune attend des objets avec une géométrie et des attributs.
`features()` fait le chemin inverse de la conversion : un nœud porteur de tags
devient un point, un way une ligne ou une surface, une relation `multipolygon`
ou `boundary` une surface reconstituée à partir de ses ways membres.

Trois formats : GeoJSON (le plus utile), CSV (une ligne par objet, géométrie
en WKT, un tag par colonne) et OSM XML (la sélection brute, telle que l'API la
sert à iD).

Le territoire est une emprise, ou une commune de la base elle-même : sa
relation `boundary` (`ref:INSEE`) donne le contour, et seuls les objets qui le
touchent sont exportés. Pas de découpage : comme à la conversion, un objet à
cheval sur la limite sort entier.
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
from dataclasses import dataclass
from typing import Iterator

from shapely.geometry import LineString, MultiPolygon, Point, Polygon, mapping
from shapely.ops import polygonize, unary_union

from . import store

# Clés qui font d'un way fermé une ligne et non une surface, sauf `area=yes`
# (un rond-point est un `highway` fermé, pas une place).
_LINEAR_KEYS = {"highway", "railway", "waterway", "barrier", "power", "route", "aerialway"}


@dataclass
class Feature:
    osm_type: str
    osm_id: int
    layer: str | None
    tags: dict[str, str]
    geometry: object  # géométrie shapely


# ---------------------------------------------------------------- territoire


@dataclass
class Territoire:
    label: str
    bbox: tuple[float, float, float, float]
    geometry: object | None = None  # None : l'emprise suffit


def commune(con: sqlite3.Connection, insee: str) -> Territoire | None:
    """Contour d'une commune d'après sa relation `boundary` dans la base."""
    row = con.execute(
        "SELECT rt.relation_id FROM relation_tags rt "
        "JOIN relation_tags lvl ON lvl.relation_id = rt.relation_id "
        "AND lvl.k = 'admin_level' AND lvl.v = '8' "
        "WHERE rt.k = 'ref:INSEE' AND rt.v = ? LIMIT 1",
        (insee,),
    ).fetchone()
    if row is None:
        return None
    rid = row[0]
    name = con.execute(
        "SELECT v FROM relation_tags WHERE relation_id = ? AND k = 'name'", (rid,)
    ).fetchone()
    geom = _relation_area(con, rid)
    if geom is None or geom.is_empty:
        return None
    return Territoire(label=name[0] if name else insee, bbox=geom.bounds, geometry=geom)


def communes(con: sqlite3.Connection) -> list[dict]:
    """Communes présentes dans la base : INSEE, nom, emprise."""
    rows = con.execute(
        "SELECT rt.relation_id, rt.v AS insee, "
        "  (SELECT v FROM relation_tags n WHERE n.relation_id = rt.relation_id AND n.k = 'name') AS nom "
        "FROM relation_tags rt "
        "JOIN relation_tags lvl ON lvl.relation_id = rt.relation_id "
        "AND lvl.k = 'admin_level' AND lvl.v = '8' "
        "WHERE rt.k = 'ref:INSEE' ORDER BY nom"
    ).fetchall()
    out = []
    for rid, insee, nom in rows:
        b = con.execute(
            "SELECT min(n.lon), min(n.lat), max(n.lon), max(n.lat) "
            "FROM relation_members rm JOIN way_nodes wn ON wn.way_id = rm.member_id "
            "JOIN nodes n ON n.id = wn.node_id "
            "WHERE rm.relation_id = ? AND rm.member_type = 'way'",
            (rid,),
        ).fetchone()
        if b and b[0] is not None:
            out.append({"insee": insee, "nom": nom or insee, "bbox": list(b)})
    return out


def bbox_territoire(bbox: tuple[float, float, float, float]) -> Territoire:
    return Territoire(label="emprise", bbox=bbox, geometry=None)


# ------------------------------------------------------------------ géométries


def _way_coords(con: sqlite3.Connection, way_id: int) -> list[tuple[float, float]]:
    return [
        (r[0], r[1])
        for r in con.execute(
            "SELECT n.lon, n.lat FROM way_nodes wn JOIN nodes n ON n.id = wn.node_id "
            "WHERE wn.way_id = ? ORDER BY wn.seq",
            (way_id,),
        )
    ]


def _relation_area(con: sqlite3.Connection, relation_id: int):
    """Surface d'une relation : anneaux reconstitués à partir de ses ways.

    `polygonize` recolle les ways découpés (contour de plus de 2 000 nœuds) et
    referme les anneaux ; les anneaux `inner` sont ensuite retirés.
    """
    outer, inner = [], []
    for member_id, role in con.execute(
        "SELECT member_id, role FROM relation_members "
        "WHERE relation_id = ? AND member_type = 'way' ORDER BY seq",
        (relation_id,),
    ):
        coords = _way_coords(con, member_id)
        if len(coords) >= 2:
            (inner if role == "inner" else outer).append(LineString(coords))
    if not outer:
        return None
    area = unary_union(list(polygonize(outer)))
    if inner:
        area = area.difference(unary_union(list(polygonize(inner))))
    return area


def _is_area(tags: dict[str, str]) -> bool:
    if tags.get("area") == "yes":
        return True
    if tags.get("area") == "no":
        return False
    return not (_LINEAR_KEYS & set(tags))


def features(
    con: sqlite3.Connection, result: store.MapResult, territoire: Territoire | None = None
) -> Iterator[Feature]:
    """Objets porteurs de tags de la sélection, avec leur géométrie.

    Les ways sans tags (membres d'une relation, ou simples supports) ne sont
    pas des objets : ils sont exportés à travers leur relation.
    """
    coords = {n["id"]: (n["lon"], n["lat"]) for n in result.nodes}
    layers = _layers(con, result)
    zone = territoire.geometry if territoire and territoire.geometry is not None else None

    def keep(geom) -> bool:
        # Un simple contact ne compte pas : sans cela, exporter Poitiers
        # ramènerait toutes les communes voisines, qui partagent sa limite.
        return zone is None or (geom.intersects(zone) and not geom.touches(zone))

    for node in result.nodes:
        if node["tags"]:
            geom = Point(node["lon"], node["lat"])
            if keep(geom):
                yield Feature("node", node["id"], layers.get(("node", node["id"])), node["tags"], geom)

    for way in result.ways:
        if not way["tags"]:
            continue
        pts = [coords[n] for n in way["nodes"] if n in coords]
        if len(pts) < 2:
            continue
        closed = len(pts) >= 4 and pts[0] == pts[-1]
        geom = Polygon(pts) if closed and _is_area(way["tags"]) else LineString(pts)
        if keep(geom):
            yield Feature("way", way["id"], layers.get(("way", way["id"])), way["tags"], geom)

    for relation in result.relations:
        tags = relation["tags"]
        if tags.get("type") not in ("multipolygon", "boundary"):
            continue
        geom = _relation_area(con, relation["id"])
        if geom is None or geom.is_empty:
            continue
        if isinstance(geom, Polygon):
            geom = MultiPolygon([geom])
        if keep(geom):
            yield Feature("relation", relation["id"], layers.get(("relation", relation["id"])), tags, geom)


def _layers(con: sqlite3.Connection, result: store.MapResult) -> dict[tuple[str, int], str]:
    out: dict[tuple[str, int], str] = {}
    for kind, elements in (("node", result.nodes), ("way", result.ways), ("relation", result.relations)):
        ids = [e["id"] for e in elements if e["tags"]]
        for start in range(0, len(ids), 900):  # limite de variables SQLite
            chunk = ids[start : start + 900]
            marks = ",".join("?" * len(chunk))
            for eid, layer in con.execute(
                f"SELECT element_id, layer FROM provenance "
                f"WHERE element_type = ? AND element_id IN ({marks})",
                (kind, *chunk),
            ):
                out[(kind, eid)] = layer
    return out


# ---------------------------------------------------------------------- formats


def to_geojson(items: Iterator[Feature]) -> Iterator[str]:
    yield '{"type":"FeatureCollection","features":['
    first = True
    for f in items:
        props = {"@id": f"{f.osm_type}/{f.osm_id}", "@couche": f.layer, **f.tags}
        doc = {"type": "Feature", "id": f"{f.osm_type}/{f.osm_id}",
               "properties": props, "geometry": mapping(f.geometry)}
        yield ("" if first else ",") + json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
        first = False
    yield "]}"


def to_csv(items: Iterator[Feature]) -> str:
    """Une ligne par objet, un tag par colonne, géométrie en WKT.

    Le CSV n'est pas un flux : l'en-tête dépend de toutes les clés rencontrées.
    `;` comme séparateur, pour qu'un tableur réglé en français l'ouvre tel quel.
    """
    rows = list(items)
    keys = sorted({k for f in rows for k in f.tags})
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    writer.writerow(["@id", "@couche", "lon", "lat", *keys, "geometrie_wkt"])
    for f in rows:
        point = f.geometry.representative_point()
        writer.writerow([
            f"{f.osm_type}/{f.osm_id}", f.layer or "",
            round(point.x, 7), round(point.y, 7),
            *(f.tags.get(k, "") for k in keys),
            f.geometry.wkt,
        ])
    return buffer.getvalue()


def selection(con: sqlite3.Connection, territoire: Territoire, layers) -> store.MapResult:
    return store.query_map(con, territoire.bbox, layers)


__all__ = ["Feature", "Territoire", "bbox_territoire", "commune", "communes",
           "features", "selection", "to_csv", "to_geojson"]
