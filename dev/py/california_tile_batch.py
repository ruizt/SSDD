"""Pilot batch: fetch core+halo, run the existing SSDD compute.py, save core.

This reads an explicit list; it does not create a statewide grid or run a model.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import geopandas as gpd
import numpy as np
import pandas as pd
from shapely.geometry import box
from fetch_overture_tile import connect, fetch_tile, latest_release

# Settings: tile bounds are xmin, ymin, xmax, ymax in EPSG:3310 meters.
PROJECT_DIR = Path(__file__).resolve().parents[2]
OUTPUT_DIR = PROJECT_DIR / '_data' / 'processed' / 'ssdd_tile_pilot'
# Add tile bounds in EPSG:3310 before running.
TILES = []
# Start with a 1 km halo for neighbors; check SS flags and enlarge if needed.
HALO_M = 1000


def run_tile(con, row, args, release):
    name = row['tile_id']
    bounds = tuple(float(row[k]) for k in ('xmin','ymin','xmax','ymax'))
    gpkg = fetch_tile(con, name, bounds, args.halo_m, release, args.output / 'processed')
    if gpkg is None:
        return {'tile_id': name, 'status': 'empty', 'core_count': 0}
    buildings = gpd.read_file(gpkg)
    if not buildings.in_core.astype(bool).any():
        return {'tile_id': name, 'status': 'no_core_buildings', 'core_count': 0}
    env = os.environ.copy()
    env.update(SSDD_FIRE=name, SSDD_R_D='50', SSDD_EPSG='3310',
               SSDD_DATA_DIR=str(args.output / 'processed'), SSDD_OUT_DIR=str(args.output / 'metrics'),
               PYTHONPATH=str(args.project / 'src') + os.pathsep + env.get('PYTHONPATH', ''))
    subprocess.run([sys.executable, str(args.project / 'scripts/tide/sweep_process/compute.py')],
                   env=env, check=True)
    metric_path = args.output / 'metrics' / f'{name}_rD50' / f'{name}_rD50_metrics.csv'
    metrics = pd.read_csv(metric_path, dtype={'ssdd_id': str})
    buildings['ssdd_id'] = buildings.ssdd_id.astype(str)
    joined = buildings.merge(metrics, on='ssdd_id', how='left', validate='one_to_one', indicator=True)
    if len(joined) != len(metrics) or not joined['_merge'].eq('both').all():
        raise ValueError(f'{name}: metric and footprint IDs do not match')
    core = joined.loc[joined.in_core.astype(bool)].drop(columns='_merge').copy()
    if not np.isfinite(core[['SD_uniform_root_area','SS_flat']].to_numpy()).all():
        raise ValueError(f'{name}: missing or non-finite SS/SD')
    xmin,ymin,xmax,ymax = bounds
    # Query included at least this entire projected halo. If the nearest found
    # is closer than the geometry's distance to its boundary, no missing
    # outside footprint can be nearer. SS=0 requires a larger search.
    halo = box(xmin-args.halo_m,ymin-args.halo_m,xmax+args.halo_m,ymax+args.halo_m)
    distance_to_edge = core.geometry.distance(halo.boundary)
    nearest = np.where(core.SS_flat > 0, 1 / core.SS_flat - 0.5, np.inf)
    core['ss_edge_verified'] = core.geometry.within(halo) & (nearest < distance_to_edge)
    core['sd_edge_verified'] = core.geometry.centroid.distance(halo.boundary) > 50
    result = args.output / 'core' / f'{name}_core_ssdd.gpkg'
    result.parent.mkdir(parents=True, exist_ok=True)
    if result.exists():
        raise FileExistsError(f'Refusing to overwrite {result}')
    core.to_file(result, driver='GPKG')
    return {'tile_id':name, 'status':'ok', 'core_count':len(core),
            'ss_unverified':int((~core.ss_edge_verified).sum()),
            'sd_unverified':int((~core.sd_edge_verified).sum()), 'core_file':str(result)}


def main():
    args = SimpleNamespace(project=PROJECT_DIR.resolve(), output=OUTPUT_DIR.resolve(), halo_m=HALO_M)
    if args.output.exists():
        raise FileExistsError('Output already exists; choose a new OUTPUT_DIR to avoid overwriting a previous run')
    tiles = TILES
    if not tiles or len({x['tile_id'] for x in tiles}) != len(tiles):
        raise ValueError('Add tile bounds to TILES; each tile must have a unique ID')
    # Prevent double ownership of building centers before running the batch.
    bounds=[tuple(float(r[k]) for k in ('xmin','ymin','xmax','ymax')) for r in tiles]
    if any(xmin >= xmax or ymin >= ymax for xmin,ymin,xmax,ymax in bounds):
        raise ValueError('Every tile must have xmin < xmax and ymin < ymax')
    boxes=[box(*b) for b in bounds]
    for i in range(len(boxes)):
        for j in range(i):
            if boxes[i].intersection(boxes[j]).area > 1e-8:
                raise ValueError('Tile cores must not overlap')
    args.output.mkdir(parents=True)
    con=connect()
    release=latest_release(con)
    print(f'Using Overture release {release} for every tile', flush=True)
    results=[]
    manifest = args.output / 'run_manifest.json'
    manifest.write_text(json.dumps(
        {'release':release,'crs':'EPSG:3310','halo_m':args.halo_m,'tiles':results},indent=2))
    # Sketch of the statewide loop: for each core tile, fetch halo, calculate,
    # save core-only results. Explicitly supply only the tiles to process.
    for row in tiles:
        print(f"Processing {row['tile_id']}", flush=True)
        result=run_tile(con,row,args,release)
        results.append(result)
        print(result, flush=True)
        manifest.write_text(json.dumps(
            {'release':release,'crs':'EPSG:3310','halo_m':args.halo_m,'tiles':results},indent=2))
    print('Pilot finished. Review manifest and any unverified edges before combining.')


if __name__ == '__main__':
    main()
