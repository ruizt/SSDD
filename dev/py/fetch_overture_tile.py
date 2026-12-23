"""Fetch one tile plus neighboring footprints from Overture's AWS archive.

Core bounds use California Albers (EPSG:3310) meters.  IDs and geometries are
kept for the full query area; in_core selects a unique half-open tile.  Based on the earlier Overture fetch script. Each batch uses and records one Overture release.
"""
from pathlib import Path
import argparse
import re

import duckdb
import geopandas as gpd
import shapely
from shapely.geometry import box
from pyproj import Transformer

ARCHIVE = 's3://overturemaps-us-west-2/release'
RELEASE_CATALOG = 'https://stac.overturemaps.org/catalog.json'
CRS = 3310


def connect():
    con = duckdb.connect()
    con.execute('LOAD httpfs; LOAD spatial;')
    con.execute("SET s3_region='us-west-2';")
    return con


def latest_release(con):
    """Resolve the current release from Overture's official catalog."""
    try:
        row = con.execute('SELECT latest FROM read_json_auto(?)', [RELEASE_CATALOG]).fetchone()
    except Exception as exc:
        raise RuntimeError('Could not read the latest Overture release from its catalog') from exc
    release = row[0] if row else None
    if not isinstance(release, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}\.\d+', release):
        raise ValueError(f'Unexpected latest Overture release in catalog: {release!r}')
    return release


def fetch_tile(con, tile_id, bounds, halo_m, release, output_dir):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', tile_id):
        raise ValueError('tile_id may contain only letters, numbers, underscores and hyphens')
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}\.\d+', release):
        raise ValueError('Expected Overture release like 2026-12-16.0')
    xmin, ymin, xmax, ymax = map(float, bounds)
    if not (xmin < xmax and ymin < ymax and halo_m >= 50):
        raise ValueError('Invalid bounds or halo less than the 50 m density radius')
    halo = box(xmin-halo_m, ymin-halo_m, xmax+halo_m, ymax+halo_m)
    # Densification prevents a curved transformed edge from being underestimated.
    west, south, east, north = Transformer.from_crs(CRS, 4326, always_xy=True).transform_bounds(
        *halo.bounds, densify_pts=101)
    source = f'{ARCHIVE}/{release}/theme=buildings/type=building/*.parquet'
    sql = f"""SELECT id, ST_AsWKB(geometry) AS wkb FROM read_parquet('{source}', hive_partitioning=1)
       WHERE bbox.xmin <= {east} AND bbox.xmax >= {west}
         AND bbox.ymin <= {north} AND bbox.ymax >= {south}"""
    df = con.execute(sql).fetchdf()
    if df.empty:
        return None
    if df.id.isna().any() or df.id.duplicated().any():
        raise ValueError(f'{tile_id}: missing or duplicate Overture IDs')
    geom = gpd.GeoSeries.from_wkb([bytes(v) for v in df.wkb], crs=4326)
    buildings = gpd.GeoDataFrame({'ssdd_id': df.id.astype(str)}, geometry=geom, crs=4326).to_crs(CRS)
    if buildings.geometry.isna().any() or buildings.geometry.is_empty.any():
        raise ValueError(f'{tile_id}: missing or empty footprint geometry')
    centers = buildings.geometry.centroid
    buildings['in_core'] = (centers.x >= xmin) & (centers.x < xmax) & (centers.y >= ymin) & (centers.y < ymax)
    output = Path(output_dir) / tile_id / f'{tile_id}_buildings.gpkg'
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise FileExistsError(f'Refusing to overwrite {output}')
    buildings.to_file(output, driver='GPKG')
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tile-id', required=True)
    parser.add_argument('--bounds', type=float, nargs=4, required=True,
                        metavar=('XMIN','YMIN','XMAX','YMAX'), help='Core bounds in EPSG:3310 meters')
    parser.add_argument('--output-dir', type=Path, required=True,
                        help='Parent directory for <tile-id>/<tile-id>_buildings.gpkg')
    parser.add_argument('--halo-m', type=float, default=1000)
    parser.add_argument('--release', help='Optional Overture release; defaults to latest')
    options = parser.parse_args()
    con = connect()
    release = options.release or latest_release(con)
    print(f'Using Overture release {release}', flush=True)
    path = fetch_tile(con, options.tile_id, options.bounds, options.halo_m,
                      release, options.output_dir)
    print(f'Footprints saved to {path}' if path else 'No footprints in query area')
