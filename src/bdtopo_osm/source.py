"""Lecture des couches sources : BD Topo (via `bdtopo-extract`) et sources tierces.

Différence essentielle avec l'extraction géomatique : on sélectionne les entités
**entières** qui intersectent le territoire, au lieu de découper les géométries
sur sa limite. `geopandas.clip` conviendrait pour produire une carte, mais pour
une conversion OSM il tronquerait les bâtiments à cheval sur une limite
communale et fabriquerait des sommets qui ne correspondent à aucun nœud BD Topo
— en cassant au passage l'identité `cleabs` sur laquelle repose la réversibilité.

Chaque règle déclare sa source dans un bloc `source:` (cf. `SourceSpec`). Sans
bloc, c'est la BD Topo : aucune règle existante n'a eu à changer. Quel que soit
le lecteur, le pipeline reçoit la même chose — un GeoDataFrame en EPSG:4326,
une ligne par objet à convertir — et n'a pas à savoir d'où il vient.

`bdtopo-extract` n'est importé qu'à l'usage : une source tierce sur une emprise
`bbox:` se convertit sans lui, ce qui rend ces lecteurs testables isolément.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # geopandas n'est requis qu'à la lecture, pas pour lire une règle
    import geopandas as gpd


# ------------------------------------------------------------------ territoire


@dataclass
class _Emprise:
    """Territoire minimal (`bbox` + `geometry`), quand `bdtopo-extract` manque."""

    bbox: tuple[float, float, float, float]
    geometry: Any


def resolve_territoire(spec: str):
    """`commune:86194`, `departement:86`, `bbox:xmin,ymin,xmax,ymax`."""
    kind, _, value = spec.partition(":")
    if kind == "bbox":
        xmin, ymin, xmax, ymax = (float(v) for v in value.split(","))
        try:
            from bdtopo_extract import territoire
        except ImportError:
            from shapely.geometry import box

            return _Emprise((xmin, ymin, xmax, ymax), box(xmin, ymin, xmax, ymax))
        return territoire.from_bbox(xmin, ymin, xmax, ymax)
    from bdtopo_extract import territoire

    return territoire.resolve(kind, value)


# --------------------------------------------------------------- spécification


@dataclass
class SourceSpec:
    """Bloc `source:` d'une règle.

    `type` : `bdtopo` (défaut), `csv` (points, une colonne par coordonnée) ou
    `json` (liste d'enregistrements, comme l'export d'un portail OpenDataSoft).
    `preparer` : fonction Python (`preparateurs.py`) qui aplatit un
    enregistrement imbriqué en colonnes simples avant les règles. Elle déclare
    les champs qu'elle consomme ; les autres passent tels quels, et restent
    soumis au contrôle de couverture.
    `url` / `path` : emplacement par défaut du fichier ; `--input couche=…` le
    remplace à la ligne de commande (fichier téléchargé une fois, par exemple).
    `lon` / `lat` : colonnes des coordonnées WGS84.
    `booleens` : colonnes à lire comme des booléens. Un CSV n'a pas de type :
    sans cela « false » serait une chaîne non vide, donc vraie pour les règles.
    `group_by` : regrouper plusieurs lignes en un seul objet (les points de
    charge d'une station IRVE). `aggregate` décrit les colonnes calculées sur
    le groupe ; les autres prennent la valeur de la première ligne.
    `cles_invalides` : valeurs de la clé de regroupement qui n'identifient rien
    (« Non concerné ») — les regrouper fusionnerait des objets sans rapport.
    `label` : nom de la source pour l'attribution et l'explication des tags.
    """

    type: str = "bdtopo"
    url: str | None = None
    path: str | None = None
    lon: str | None = None
    lat: str | None = None
    sep: str = ","
    booleens: list[str] = field(default_factory=list)
    group_by: str | None = None
    aggregate: dict[str, dict] = field(default_factory=dict)
    cles_invalides: list[str] = field(default_factory=list)
    label: str = "BD TOPO®"
    preparer: str | None = None

    @classmethod
    def from_doc(cls, doc: dict | None) -> "SourceSpec":
        if not doc:
            return cls()
        known = set(cls.__dataclass_fields__)
        unknown = set(doc) - known
        if unknown:
            raise ValueError(f"clés inconnues dans `source:` : {', '.join(sorted(unknown))}")
        spec = cls(**doc)
        if spec.type not in ("bdtopo", "csv", "json"):
            raise ValueError(f"type de source inconnu : {spec.type!r}")
        if spec.type != "bdtopo" and not (spec.lon and spec.lat):
            raise ValueError(f"une source `{spec.type}` doit nommer ses colonnes `lon` et `lat`")
        if spec.preparer is not None:
            from .preparateurs import PREPARATEURS

            if spec.preparer not in PREPARATEURS:
                raise ValueError(f"préparateur inconnu : {spec.preparer!r}")
        return spec

    def consumed_fields(self) -> set[str]:
        """Colonnes lues par le lecteur lui-même (coordonnées, agrégations).

        Elles ne sont plus dans le GeoDataFrame rendu, mais elles ont bien été
        utilisées : le contrôle de couverture doit les compter comme telles.
        """
        out = {f for f in (self.lon, self.lat, self.group_by) if f}
        for agg in self.aggregate.values():
            out |= {v for k, v in agg.items() if k in _AGGREGATS or k == "where"}
        if self.preparer is not None:
            from .preparateurs import PREPARATEURS

            out |= set(PREPARATEURS[self.preparer].lit)
        return out


# ------------------------------------------------------------------- lecteurs


def load_layer(layer_name: str, terr, spec: SourceSpec | None = None,
               input_path: str | Path | None = None) -> gpd.GeoDataFrame:
    """Entités entières intersectant le territoire, en EPSG:4326."""
    spec = spec or SourceSpec()
    if spec.type in ("csv", "json"):
        return _load_points(layer_name, terr, spec, input_path)
    return _load_bdtopo(layer_name, terr)


def _load_bdtopo(layer_name: str, terr) -> gpd.GeoDataFrame:
    """Le bbox sert de préfiltre (index spatial FlatGeobuf, lecture réseau réduite) ;
    la sélection exacte se fait ensuite par prédicat d'intersection.
    """
    import pyogrio
    from bdtopo_extract import catalog

    layers = catalog.get_catalog("bdtopo")
    if layer_name not in layers:
        raise KeyError(f"couche inconnue : {layer_name!r}")

    started = time.time()
    gdf = pyogrio.read_dataframe(layers[layer_name].vsi_path, bbox=terr.bbox)
    if len(gdf):
        gdf = gdf[gdf.intersects(terr.geometry)].copy()
    gdf.attrs["read_seconds"] = round(time.time() - started, 1)
    return gdf


_VRAI = {"true", "vrai", "1", "yes", "oui", "t"}
_FAUX = {"false", "faux", "0", "no", "non", "f"}


def parse_bool(value: Any) -> bool | None:
    """« true », « False », « 1 », « oui »… ; None si ni vrai ni faux."""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _VRAI:
        return True
    if text in _FAUX:
        return False
    return None


def _read_json(location) -> list[dict]:
    import json
    import urllib.request

    if str(location).startswith(("http://", "https://")):
        with urllib.request.urlopen(str(location)) as response:  # noqa: S310 (URL de la règle)
            return json.load(response)
    with open(location, encoding="utf-8") as f:
        return json.load(f)


def _load_points(layer_name: str, terr, spec: SourceSpec,
                 input_path: str | Path | None) -> gpd.GeoDataFrame:
    import geopandas as gpd
    import pandas as pd

    location = input_path or spec.path or spec.url
    if not location:
        raise ValueError(f"{layer_name} : ni `path`, ni `url`, ni --input")

    started = time.time()
    # Tout en texte : un code INSEE ou un SIREN lu comme entier perdrait ses
    # zéros de tête. Les nombres sont convertis par les règles quand il le faut.
    if spec.type == "json":
        records = _read_json(location)
        if spec.preparer is not None:
            from .preparateurs import PREPARATEURS

            prepare = PREPARATEURS[spec.preparer]
            records = [prepare(r) for r in records]
        # Même convention que le CSV : du texte ou rien. Une chaîne vide n'est
        # pas une valeur.
        records = [
            {k: (None if v is None or (isinstance(v, str) and not v.strip())
                 else v if isinstance(v, str) else str(v)) for k, v in r.items()}
            for r in records
        ]
        df = pd.DataFrame.from_records(records)
        if spec.lon not in df.columns:
            df[spec.lon] = None
            df[spec.lat] = None
    else:
        df = pd.read_csv(location, sep=spec.sep, dtype=str, keep_default_na=False,
                         na_values=[""], encoding="utf-8")
    rows_read = len(df)

    for col in spec.booleens:
        if col in df.columns:
            df[col] = df[col].map(parse_bool).astype(object)

    lon = pd.to_numeric(df[spec.lon], errors="coerce")
    lat = pd.to_numeric(df[spec.lat], errors="coerce")
    sans_coordonnees = int((lon.isna() | lat.isna()).sum())
    df = df[lon.notna() & lat.notna()].copy()
    df["__lon"], df["__lat"] = lon[df.index], lat[df.index]

    # Préfiltre par l'emprise avant tout regroupement : le fichier national
    # compte des centaines de milliers de lignes, le département quelques
    # milliers.
    xmin, ymin, xmax, ymax = terr.bbox
    df = df[(df["__lon"] >= xmin) & (df["__lon"] <= xmax)
            & (df["__lat"] >= ymin) & (df["__lat"] <= ymax)]

    dropped: dict[str, int] = {}
    if sans_coordonnees:
        dropped["Coordonnées absentes ou illisibles"] = sans_coordonnees

    heterogenes: dict[str, int] = {}
    if spec.group_by:
        df, invalid, heterogenes = _group(df, spec)
        if invalid:
            dropped[f"Identifiant de regroupement `{spec.group_by}` absent ou non significatif"] = invalid

    geometry = gpd.points_from_xy(df["__lon"], df["__lat"], crs="EPSG:4326")
    consumed = [c for c in (spec.lon, spec.lat, "__lon", "__lat") if c in df.columns]
    gdf = gpd.GeoDataFrame(df.drop(columns=consumed), geometry=geometry, crs="EPSG:4326")
    if len(gdf):
        gdf = gdf[gdf.intersects(terr.geometry)].copy()

    gdf.attrs.update(
        read_seconds=round(time.time() - started, 1),
        rows_read=rows_read,
        dropped_rows=dropped,
        heterogeneous=heterogenes,
    )
    return gdf


# --------------------------------------------------------------- regroupement


def _agg_count(rows, column, where):
    selected = rows[where] if where is not None else rows
    return int(selected[column].dropna().nunique())


def _agg_max(rows, column, where):
    import pandas as pd

    selected = rows[where] if where is not None else rows
    values = pd.to_numeric(selected[column], errors="coerce").dropna()
    return None if values.empty else float(values.max())


def _agg_any(rows, column, where):
    values = [v for v in (rows[where] if where is not None else rows)[column] if v is not None]
    return None if not values else any(values)


def _agg_all(rows, column, where):
    values = [v for v in (rows[where] if where is not None else rows)[column] if v is not None]
    return None if not values else all(values)


_AGGREGATS = {"count": _agg_count, "max": _agg_max, "any": _agg_any, "all": _agg_all}


def _group(df, spec: SourceSpec):
    """Une ligne par valeur de `group_by`, colonnes `aggregate:` calculées.

    Renvoie aussi le nombre de lignes écartées faute de clé valide, et, pour
    chaque colonne non agrégée, le nombre de groupes où ses valeurs divergent :
    la première ligne gagne alors arbitrairement, et le rapport le signale.
    """
    import pandas as pd

    key = spec.group_by
    invalid_values = {v.strip().lower() for v in spec.cles_invalides}
    keys = df[key].fillna("").astype(str).str.strip()
    valid = (keys != "") & ~keys.str.lower().isin(invalid_values)
    invalid = int((~valid).sum())
    df = df[valid].copy()
    df[key] = keys[valid]

    consumed = spec.consumed_fields() - {spec.lon, spec.lat}
    kept = [c for c in df.columns if c not in consumed or c == key or c in ("__lon", "__lat")]
    # Une colonne qui ne sert qu'aux agrégations n'est pas reprise telle quelle.
    passthrough = [c for c in kept if c != key and c not in ("__lon", "__lat")]

    records = []
    heterogenes: dict[str, int] = {}
    for value, rows in df.groupby(key, sort=False):
        record = {key: value}
        first = rows.iloc[0]
        record["__lon"], record["__lat"] = first["__lon"], first["__lat"]
        for col in passthrough:
            record[col] = first[col]
            if rows[col].nunique(dropna=False) > 1:
                heterogenes[col] = heterogenes.get(col, 0) + 1
        for name, agg in spec.aggregate.items():
            (op, column), = ((k, v) for k, v in agg.items() if k in _AGGREGATS)
            where = agg.get("where")
            mask = rows[where].map(lambda v: v is True) if where else None
            record[name] = _AGGREGATS[op](rows, column, mask)
        records.append(record)

    columns = [key, "__lon", "__lat", *passthrough, *spec.aggregate]
    out = pd.DataFrame.from_records(records, columns=columns)
    # Une colonne `any`/`all` sans valeur manquante devient un dtype bool
    # numpy : `np.False_` n'est pas `False`, et le moteur de règles ne
    # reconnaît que les booléens Python.
    for name, agg in spec.aggregate.items():
        if "any" in agg or "all" in agg:
            out[name] = [None if v is None else bool(v) for v in out[name]]
            out[name] = out[name].astype(object)
    return out, invalid, heterogenes
