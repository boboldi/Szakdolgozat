import os
import json
import requests
import numpy as np
import pandas as pd
import geopandas as gpd
import osmnx as ox

# ==============================================================================
# 1. BEÁLLÍTÁSOK
# ==============================================================================
BKK_API_KEY = "IDE_IRD_A_BKK_API_KULCSODAT"
CITY_NAME = "Budapest, Hungary"
CENTER_LAT, CENTER_LON = 47.4979, 19.0540  # Lekérdezési középpont (Deák Ferenc tér)
SEARCH_RADIUS_M = 25000                     # 25 km-es sugár lefedi egész Budapestet

OUTPUT_DIR = "adatbazis"
os.makedirs(OUTPUT_DIR, exist_ok=True)


# ==============================================================================
# 2. VÁROSHATÁR ÉS VÍZFELÜLETEK LETÖLTÉSE (OSM)
# ==============================================================================
def collect_spatial_base():
    out_gpkg = os.path.join(OUTPUT_DIR, "terbeli_alapok.gpkg")
    if os.path.exists(out_gpkg):
        print("[1/4] Terbeli alapadatok már léteznek, kihagyva.")
        return

    print("[1/4] Városhatár és vízfelületek letöltése OpenStreetMapről...")
    boundary = ox.geocode_to_gdf(CITY_NAME)[["display_name", "geometry"]].to_crs(epsg=23700)

    water = ox.features_from_place(
        CITY_NAME, tags={"natural": "water", "waterway": "riverbank"}
    )
    water = water[water.geometry.type.isin(["Polygon", "MultiPolygon"])][["geometry"]].to_crs(epsg=23700)

    boundary.to_file(out_gpkg, layer="varoshatar", driver="GPKG")
    water.to_file(out_gpkg, layer="vizfeluletek", driver="GPKG")
    print(f"      -> Mentve: {out_gpkg}")


# ==============================================================================
# 3. GYALOGOS ÚTHÁLÓZAT LETÖLTÉSE (OSM)
# ==============================================================================
def collect_walk_network():
    graph_path = os.path.join(OUTPUT_DIR, "budapest_walk.graphml")
    if os.path.exists(graph_path):
        print("[2/4] Gyalogos úthálózat betöltése helyi fájlból...")
        return ox.load_graphml(graph_path)

    print("[2/4] Budapest gyalogos úthálózatának letöltése OpenStreetMapről...")
    # A simplify=True összevonja a köztes töréspontokat, így az élek hossza
    # pontosan a kereszteződések közötti utcatömbhosszt adja majd vissza.
    G = ox.graph_from_place(CITY_NAME, network_type="walk", simplify=True)

    # Csak a méterben mért élhossz marad az éleken (menetidőt nem számolunk előre)
    for u, v, k, data in G.edges(keys=True, data=True):
        data["length"] = float(data.get("length", 1.0))

    ox.save_graphml(G, graph_path)
    print(f"      -> Mentve: {graph_path} ({len(G.nodes)} csomópont, {len(G.edges)} él)")
    return G


# ==============================================================================
# 4. MEGÁLLÓK ÉS VISZONYLATOK GYŰJTÉSE (BKK FUTÁR / OTP API)
# ==============================================================================
def collect_stops_and_routes(G):
    out_json = os.path.join(OUTPUT_DIR, "megallok_viszonylatok.json")
    out_gpkg = os.path.join(OUTPUT_DIR, "megallok_viszonylatok.gpkg")
    if os.path.exists(out_json) and os.path.exists(out_gpkg):
        print("[3/4] Megállók és viszonylatok már léteznek, kihagyva.")
        return

    print("[3/4] Megállók és viszonylatok letöltése BKK FUTÁR API-ról...")
    url = "https://futar.bkk.hu/api/query/v1/ws/otp/api/where/stops-for-location.json"
    params = {
        "key": BKK_API_KEY,
        "lat": CENTER_LAT,
        "lon": CENTER_LON,
        "radius": SEARCH_RADIUS_M,
        "includeReferences": "true"
    }
    resp = requests.get(url, params=params, timeout=30)
    resp.raise_for_status()
    raw = resp.json()

    routes_ref = raw["data"]["references"]["routes"]
    stops_list = raw["data"]["list"]

    # Közlekedési módok szétválasztása az 5 és 10 perces szabályhoz
    FAST_MODES = {"SUBWAY", "SUBURBAN_RAILWAY", "RAIL"}
    SURFACE_MODES = {"BUS", "TROLLEYBUS", "TRAM"}

    records = []
    for st in stops_list:
        fast_ids, fast_names = set(), set()
        surf_ids, surf_names = set(), set()

        for r_id in st.get("routeIds", []):
            r_info = routes_ref.get(r_id, {})
            r_type = r_info.get("type", "")
            r_short = r_info.get("shortName", r_id)

            if r_type in FAST_MODES:
                fast_ids.add(r_id)
                fast_names.add(r_short)
            elif r_type in SURFACE_MODES:
                surf_ids.add(r_id)
                surf_names.add(r_short)

        # Csak az aktív, viszonylattal rendelkező megállókat tartjuk meg
        if fast_ids or surf_ids:
            records.append({
                "stop_id": st["id"],
                "name": st["name"],
                "lat": float(st["lat"]),
                "lon": float(st["lon"]),
                "fast_route_ids": sorted(list(fast_ids)),
                "fast_route_names": sorted(list(fast_names)),
                "surface_route_ids": sorted(list(surf_ids)),
                "surface_route_names": sorted(list(surf_names)),
                "fast_count": len(fast_ids),
                "surface_count": len(surf_ids)
            })

    df = pd.DataFrame(records)
    # Legközelebbi gyalogos gráf-csomópont hozzárendelése
    df["nearest_node"] = ox.nearest_nodes(G, X=df["lon"].values, Y=df["lat"].values)

    # 1) Teljes strukturált mentés JSON-be (listák megőrzésével Pythonhoz)
    df.to_json(out_json, orient="records", force_ascii=False, indent=2)

    # 2) Térinformatikai mentés GeoPackage-be (QGIS ellenőrzéshez)
    gdf = gpd.GeoDataFrame(
        df.drop(columns=["fast_route_ids", "fast_route_names", "surface_route_ids", "surface_route_names"]),
        geometry=gpd.points_from_xy(df["lon"], df["lat"]),
        crs="EPSG:4326"
    ).to_crs(epsg=23700)
    gdf["fast_routes_str"] = df["fast_route_names"].apply(lambda x: ", ".join(x))
    gdf["surface_routes_str"] = df["surface_route_names"].apply(lambda x: ", ".join(x))
    gdf.to_file(out_gpkg, layer="megallok", driver="GPKG")

    print(f"      -> Mentve: {len(df)} aktív megálló ({out_json} és {out_gpkg})")


# ==============================================================================
# 5. WALK SCORE SZOLGÁLTATÁSI CÉLPONTOK (POI) GYŰJTÉSE (OSM)
# ==============================================================================
POI_CATEGORIES = {
    "elelmiszer":    {"shop": ["supermarket", "convenience", "greengrocer", "bakery", "butcher"]},
    "etterem":       {"amenity": ["restaurant", "fast_food"]},
    "kiskeresk":     {"shop": ["clothes", "shoes", "chemist", "cosmetics", "department_store", "mall", "hardware"]},
    "kavezo":        {"amenity": ["cafe"]},
    "bank":          {"amenity": ["bank"]},
    "park":          {"leisure": ["park", "garden"]},
    "iskola":        {"amenity": ["school", "kindergarten"]},
    "konyv_konyvtar":{"shop": ["books"], "amenity": ["library"]},
    "szorakozas":    {"amenity": ["cinema", "theatre", "arts_centre", "community_centre"], "tourism": ["museum"]}
}


def collect_walkscore_pois(G):
    out_csv = os.path.join(OUTPUT_DIR, "walkscore_poi.csv")
    out_gpkg = os.path.join(OUTPUT_DIR, "walkscore_poi.gpkg")
    if os.path.exists(out_csv) and os.path.exists(out_gpkg):
        print("[4/4] Walk Score POI adatbázis már létezik, kihagyva.")
        return

    print("[4/4] Walk Score szolgáltatások (9 kategória) letöltése OpenStreetMapről...")
    all_pois = []

    for cat_name, tags in POI_CATEGORIES.items():
        gdf_cat = ox.features_from_place(CITY_NAME, tags=tags)
        if gdf_cat.empty:
            continue

        # Poligonok (pl. parkok, iskolák, áruházak) középpontjának kiszámítása EOV-ben
        geom_eov = gdf_cat.geometry.to_crs(epsg=23700).centroid
        geom_wgs = geom_eov.to_crs(epsg=4326)

        names = gdf_cat["name"].fillna("") if "name" in gdf_cat.columns else [""] * len(gdf_cat)

        temp_df = pd.DataFrame({
            "category": cat_name,
            "name": names.values,
            "lat": geom_wgs.y.values,
            "lon": geom_wgs.x.values
        })
        all_pois.append(temp_df)
        print(f"      - {cat_name}: {len(temp_df)} db")

    poi_df = pd.concat(all_pois, ignore_index=True)
    poi_df["nearest_node"] = ox.nearest_nodes(G, X=poi_df["lon"].values, Y=poi_df["lat"].values)

    # CSV mentés Pythonhoz
    poi_df.to_csv(out_csv, index=False, encoding="utf-8")

    # GeoPackage mentés QGIS-hez
    poi_gdf = gpd.GeoDataFrame(
        poi_df,
        geometry=gpd.points_from_xy(poi_df["lon"], poi_df["lat"]),
        crs="EPSG:4326"
    ).to_crs(epsg=23700)
    poi_gdf.to_file(out_gpkg, layer="walkscore_poi", driver="GPKG")
    print(f"      -> Összesen mentve: {len(poi_df)} POI ({out_csv} és {out_gpkg})")


if __name__ == "__main__":
    collect_spatial_base()
    walk_graph = collect_walk_network()
    collect_stops_and_routes(walk_graph)
    collect_walkscore_pois(walk_graph)
    print("\nAdatgyűjtés sikeresen befejezve! Minden fájl az 'adatbazis/' mappában található.")