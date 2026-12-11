import os
import re
import csv
import json
import time
import pickle
import hashlib
import importlib
import threading
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed
from statistics import mean, median
import numpy as np
import requests
from requests.adapters import HTTPAdapter
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra as csgraph_dijkstra


def _load_ckdtree():
    try:
        mod = importlib.import_module("scipy.spatial")
        return getattr(mod, "cKDTree", None)
    except Exception:
        return None


_cKDTree = _load_ckdtree()

# ==============================================================================
# 1. BEÁLLÍTÁSOK ÉS ÚTVONALAK
# ==============================================================================
BKK_API_KEY = "5b5bf9a2-ee75-42e5-a7ba-eeeedb6c6122"
BASE_DIR = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()


def _resolve_db_dir() -> str:
    for name in ("Adatbazis", "adatbazis"):
        candidate = os.path.join(BASE_DIR, name)
        if os.path.isdir(candidate):
            return candidate
    return os.path.join(BASE_DIR, "Adatbazis")


DB_DIR = _resolve_db_dir()

# BKK API párhuzamosság és globális sebességkorlát (összes worker együtt)
MAX_BKK_WORKERS = 60
BKK_GLOBAL_RPS = 100.0          # Max. 100 kérés/mp globálisan
BKK_CACHE_FLUSH_EVERY = 300     # Ennyi újonnan lekért cella után menti a cache-t (nem blokkolva)
BKK_MAX_CONSECUTIVE_429 = 5     # Tartalék védelem, ha valaha mégis 429 érkezne
# Alacsony kiindulási rágyaloglás -> fokozatos növelés, ha még nincs érvényes járat
BKK_WALK_STEPS_M = (100, 300, 900, 2500)
BKK_MAX_WALK_DISTANCE_M = BKK_WALK_STEPS_M[-1]

# Nagy rácsoknál (>= 500 egyedi csomópont) több folyamatban (több CPU magon) fut a CSR Dijkstra
MAX_PROCESS_WORKERS = max(1, min(10, (os.cpu_count() or 8) - 2))
MULTIPROC_THRESHOLD = 500

# Gyaloglási sebesség (normál profilhoz állítható, m/s)
WALK_SPEED_MPS = 1.35

# Vetületi referencia (Budapest közepe) a gyors síkbeli távolságszámításhoz
REF_LAT = 47.498352
REF_LON = 19.053859
M_PER_DEG_LAT = 111195.0
M_PER_DEG_LON = 111320.0 * float(np.cos(np.deg2rad(REF_LAT)))

# Alapértelmezett rácsméret (1×1 km) és központ (Deák Ferenc tér)
DEFAULT_CELL_SIZE_M = 1000.0
DEFAULT_DEST_LAT = 47.498352
DEFAULT_DEST_LON = 19.053859
DEFAULT_DEST_NAME = "Deák Ferenc tér"

# Ha nincs külön vízfelület-réteg a terbeli_alapok.gpkg-ben, ennyi méternél
# távolabbi pontokat (a legközelebbi gyalogos csomóponttól mérve) dob el
WATER_FALLBACK_MAX_NODE_DIST_M = 150.0

SAMPLE_DATE = "2026-12-09"
DEPARTURE_TIMES = ["08:30", "09:00", "09:30"]
FAST_DEPARTURE_TIMES = ["09:00"]
# Ennél hosszabb tiszta gyalogos (járat nélküli) BKK útvonalat nem tekintünk valós
# tömegközlekedési kapcsolatnak (0 pont menetidőre és átszállásra is)
WALK_ONLY_MAX_VALID_MIN = 20.0

TRANSIT_CACHE_PATH = os.path.join(DB_DIR, "utazasi_ido_cache.json")
PREPROCESSED_STOPS_PATH = os.path.join(DB_DIR, "_stops_preprocessed.json")
FAST_GRAPH_CACHE_PATH = os.path.join(DB_DIR, "_walk_fast_cache.pkl")
POI_CSV_PATH = os.path.join(DB_DIR, "walkscore_poi.csv")
GRID_CACHE_DIR = os.path.join(DB_DIR, "_grid_cache")

# ==============================================================================
# 1/A. NORMALIZÁLÁSI HATÁROK (L_j, U_j) ÉS TOPSIS SÚLYOZÁSI FORGATÓKÖNYVEK
# ==============================================================================
NORM_BOUNDS = {
    "tt":     {"type": "cost",    "L": 15.0, "U": 45.0,  "label": "Utazási idő (perc)"},
    "transf": {"type": "cost",    "L": 0.0,  "U": 3.0,   "label": "Átszállások száma (db)"},
    "stops":  {"type": "benefit", "L": 2.0,  "U": 12.0,  "label": "Elérhető megállók (db)"},
    "routes": {"type": "benefit", "L": 4.0,  "U": 15.0,  "label": "Elérhető viszonylatok (db)"},
    "ws":     {"type": "benefit", "L": 0.0,  "U": 100.0, "label": "Walk Score"},
}

TOPSIS_SCENARIOS = {
    "semleges": {
        "label": "Semleges",
        "weights": {"tt": 0.2, "transf": 0.2, "stops": 0.2, "routes": 0.2, "ws": 0.2},
    },
    "poi": {
        "label": "Walk Score orientált",
        "weights": {"tt": 0.2, "transf": 0.1, "stops": 0.1, "routes": 0.2, "ws": 0.4},
    },
    "varoskozpont": {
        "label": "Városközpont-orientált",
        "weights": {"tt": 0.3, "transf": 0.2, "stops": 0.1, "routes": 0.2, "ws": 0.2},
    },
}

INDICATOR_ORDER = ("tt", "transf", "stops", "routes", "ws")


def normalize_indicator(key: str, value: float | None) -> float:
    """
    Szakaszonként lineáris normalizálás a [0, 1] intervallumra a 4.3. fejezet (3)-(4)
    egyenletei szerint. Hiányzó (None) adat esetén 0.0 pontszámot ad.
    """
    if value is None:
        return 0.0
    cfg = NORM_BOUNDS[key]
    L = float(cfg["L"])
    U = float(cfg["U"])
    x = float(value)
    if cfg["type"] == "cost":
        if x <= L:
            return 1.0
        if x >= U:
            return 0.0
        return (U - x) / (U - L)
    else:
        if x <= L:
            return 0.0
        if x >= U:
            return 1.0
        return (x - L) / (U - L)


def compute_normalized_and_topsis(
    tt_mean_min: float | None,
    transf_mean: float | None,
    stops_total: int | float | None,
    routes_total: int | float | None,
    walkscore: float | None,
) -> tuple[dict[str, float], dict[str, float]]:
    """
    Kiszámítja az 5 normalizált indikátorértéket (r_ij) és a 3 forgatókönyv szerinti
    módosított TOPSIS összpontszámot (C_i) a 4.4. fejezet (5)-(11) egyenletei alapján.
    """
    norm = {
        "tt": round(normalize_indicator("tt", tt_mean_min), 4),
        "transf": round(normalize_indicator("transf", transf_mean), 4),
        "stops": round(normalize_indicator("stops", stops_total), 4),
        "routes": round(normalize_indicator("routes", routes_total), 4),
        "ws": round(normalize_indicator("ws", walkscore), 4),
    }

    scores: dict[str, float] = {}
    for sc_key, sc_cfg in TOPSIS_SCENARIOS.items():
        w = sc_cfg["weights"]
        d_plus_sq = 0.0
        d_minus_sq = 0.0
        for k in INDICATOR_ORDER:
            wk = float(w[k])
            vk = wk * float(norm[k])
            d_plus_sq += (vk - wk) ** 2
            d_minus_sq += vk ** 2
        d_plus = float(np.sqrt(d_plus_sq))
        d_minus = float(np.sqrt(d_minus_sq))
        denom = d_plus + d_minus
        c_val = (d_minus / denom) if denom > 0.0 else 0.0
        scores[sc_key] = round(c_val, 4)

    return norm, scores


# ==============================================================================
# 1/B. WALK SCORE PARAMÉTEREK (1., 2. ÉS 3. TÁBLÁZAT SZERINT)
# ==============================================================================
WALKSCORE_CATEGORIES = {
    "elelmiszer": {
        "label": "Élelmiszer-boltok",
        "max_weight": 3.0,
        "weights": [3.0],
        "color": "#16a34a",
    },
    "etterem": {
        "label": "Éttermek",
        "max_weight": 3.0,
        "weights": [0.75, 0.45, 0.25, 0.25, 0.225, 0.225, 0.225, 0.225, 0.20, 0.20],
        "color": "#ea580c",
    },
    "kiskeresk": {
        "label": "Kiskereskedelmi üzletek",
        "max_weight": 2.0,
        "weights": [0.50, 0.45, 0.40, 0.35, 0.30],
        "color": "#2563eb",
    },
    "kavezo": {
        "label": "Kávézók",
        "max_weight": 2.0,
        "weights": [1.25, 0.75],
        "color": "#92400e",
    },
    "bank": {
        "label": "Bankok",
        "max_weight": 1.0,
        "weights": [1.0],
        "color": "#0d9488",
    },
    "park": {
        "label": "Parkok",
        "max_weight": 1.0,
        "weights": [1.0],
        "color": "#65a30d",
    },
    "iskola": {
        "label": "Iskolák",
        "max_weight": 1.0,
        "weights": [1.0],
        "color": "#4f46e5",
    },
    "konyv_konyvtar": {
        "label": "Könyvesboltok és könyvtárak",
        "max_weight": 1.0,
        "weights": [1.0],
        "color": "#7c3aed",
    },
    "szorakozas": {
        "label": "Szórakozási és kulturális helyek",
        "max_weight": 1.0,
        "weights": [1.0],
        "color": "#db2777",
    },
}

FOOD_TO_CAFE_KEYWORDS = [
    "kávé", "kave", "café", "cafe", "espresso", "barista", "szamos",
]
FOOD_TO_CAFE_EXACT_LOWER = set()

FOOD_TO_RETAIL_KEYWORDS = [
    "pékség", "pekség", "peks", "fornetti", "cukrászda", "cukraszda",
    "kürtos", "kürtős", "bufe", "büfé", "langos", "lángos", "fagyi",
    "pizz", "gyros", "kebab", "bistro", "bisztró",
]
FOOD_TO_RETAIL_EXACT_LOWER = set()

WALKSCORE_MAX_DIST_M = 2400.0
WALKSCORE_BASE_DENOMINATOR = 15.0
STRUCTURAL_RADIUS_M = 1600.0
STRUCTURAL_MAX_DEDUCTION_PCT = 10.0


def walkscore_decay_factor(dist_m: float) -> float:
    if dist_m is None or dist_m < 0 or dist_m > WALKSCORE_MAX_DIST_M:
        return 0.0
    if dist_m <= 400.0:
        return 1.0
    if dist_m <= 1600.0:
        return 1.0 - (dist_m - 400.0) / (1600.0 - 400.0) * (1.0 - 0.12)
    return 0.12 * (1.0 - (dist_m - 1600.0) / (2400.0 - 1600.0))


def _walkscore_decay_vec(d: np.ndarray) -> np.ndarray:
    out = np.zeros_like(d, dtype=np.float64)
    m1 = (d >= 0.0) & (d <= 400.0)
    m2 = (d > 400.0) & (d <= 1600.0)
    m3 = (d > 1600.0) & (d <= WALKSCORE_MAX_DIST_M)
    out[m1] = 1.0
    out[m2] = 1.0 - (d[m2] - 400.0) * (0.88 / 1200.0)
    out[m3] = 0.12 * (1.0 - (d[m3] - 1600.0) / 800.0)
    return out


def _intersection_deduction_pct(density_per_km2: float) -> float:
    if density_per_km2 > 77.0:
        return 0.0
    if density_per_km2 >= 58.0:
        return 1.0
    if density_per_km2 >= 46.0:
        return 2.0
    if density_per_km2 >= 35.0:
        return 3.0
    if density_per_km2 >= 23.0:
        return 4.0
    return 5.0


def _block_length_deduction_pct(avg_block_len_m: float) -> float:
    if avg_block_len_m < 120.0:
        return 0.0
    if avg_block_len_m <= 150.0:
        return 1.0
    if avg_block_len_m <= 165.0:
        return 2.0
    if avg_block_len_m <= 180.0:
        return 3.0
    if avg_block_len_m <= 195.0:
        return 4.0
    return 5.0


# ==============================================================================
# BELSŐ GYORSÍTÓTÁRAK ÉS ÁLLAPOTOK
# ==============================================================================
_FAST_GRAPH_DATA = None
_GRAPH_CSR = None
_NODE_ID_TO_IDX: dict = {}
_NODE_X_M: np.ndarray = np.empty(0, dtype=np.float64)
_NODE_Y_M: np.ndarray = np.empty(0, dtype=np.float64)
_NODE_TREE_M = None
_NODE_IS_INTERSECTION: np.ndarray = np.empty(0, dtype=np.bool_)
_NODE_EDGE_LEN_SUM: np.ndarray = np.empty(0, dtype=np.float64)
_NODE_EDGE_CNT: np.ndarray = np.empty(0, dtype=np.int32)

_STOPS_CACHE = None
_STOPS_PRECOMP: list[dict] = []
_STOPS_NODE_IDX: np.ndarray = np.empty(0, dtype=np.int32)
_STOPS_HAS_FAST: np.ndarray = np.empty(0, dtype=np.bool_)
_STOPS_X_M: np.ndarray = np.empty(0, dtype=np.float64)
_STOPS_Y_M: np.ndarray = np.empty(0, dtype=np.float64)
_STOPS_TREE_M = None

_POI_BY_CAT_CACHE: dict[str, dict] | None = None
_POI_MISSING_MSG = None
_BOUNDARY_GEOJSON_CACHE = None
_CITY_POLY_EOV_CACHE = None
_WATER_POLY_EOV_CACHE = None
_WATER_LAYER_INFO = "nincs betöltve"
_TRANSIT_CACHE = None
_DATA_INITIALIZED = False

_ACTIVE_CELL_SIZE_M = DEFAULT_CELL_SIZE_M
_ACTIVE_DEST_LAT = DEFAULT_DEST_LAT
_ACTIVE_DEST_LON = DEFAULT_DEST_LON
_ACTIVE_DEST_NAME = DEFAULT_DEST_NAME

_GRID_CELLS: list[dict] = []
_GRID_CELLS_BY_ID: dict[str, dict] = {}
_CELL_FULL_PAYLOAD: dict[str, dict] = {}

_JOB_STATE = {
    "status": "idle",        # idle | running | done | error
    "done": 0,
    "total": 0,
    "pct": 0,
    "water_skipped": 0,
    "elapsed_s": 0.0,
    "message": "Állítsd be a cellaméretet és a városközpontot, majd kattints a Számolás indítása gombra.",
    "error": None,
}

_BKK_SESSION = None
_BKK_RATE_LOCK = threading.Lock()
_BKK_NEXT_SLOT_TS = 0.0
_STOP_EVENT = threading.Event()
_LOCK = threading.RLock()
_CACHE_LOCK = threading.RLock()
_FLUSH_LOCK = threading.Lock()


def dbg(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _latlon_to_xy_m(lat: float, lon: float) -> tuple[float, float]:
    return (
        (float(lon) - REF_LON) * M_PER_DEG_LON,
        (float(lat) - REF_LAT) * M_PER_DEG_LAT,
    )


def _nearest_node_idx_and_dist(lat: float, lon: float) -> tuple[int, float]:
    ox_m, oy_m = _latlon_to_xy_m(lat, lon)
    if _NODE_TREE_M is not None and len(_NODE_X_M) > 0:
        dist_m, idx = _NODE_TREE_M.query([ox_m, oy_m])
        return int(idx), float(dist_m)
    if len(_NODE_X_M) == 0:
        return -1, float("inf")
    dists = np.hypot(_NODE_X_M - ox_m, _NODE_Y_M - oy_m)
    idx = int(np.argmin(dists))
    return idx, float(dists[idx])


def _resolve_node_idx(raw_node, lat_f: float, lon_f: float) -> int:
    if raw_node not in (None, "", "nan", "NaN"):
        idx = _NODE_ID_TO_IDX.get(raw_node)
        if idx is not None:
            return idx
        try:
            n_int = int(float(raw_node))
            idx = _NODE_ID_TO_IDX.get(n_int)
            if idx is not None:
                return idx
            idx = _NODE_ID_TO_IDX.get(str(n_int))
            if idx is not None:
                return idx
        except (ValueError, TypeError):
            idx = _NODE_ID_TO_IDX.get(str(raw_node))
            if idx is not None:
                return idx
    idx, _ = _nearest_node_idx_and_dist(lat_f, lon_f)
    return idx


# ==============================================================================
# 2. VISZONYLAT-NORMALIZÁLÁS ÉS MÓD-CSOPORTOSÍTÁS
# ==============================================================================
MODE_ORDER = ["rail_fast", "tram", "trolley", "bus", "other"]
MODE_LABELS = {
    "rail_fast": "Metró / HÉV / Vasút",
    "tram": "Villamos",
    "trolley": "Troli",
    "bus": "Busz",
    "other": "Egyéb",
}


def normalize_route_code(raw_name: str) -> str:
    if not raw_name:
        return ""
    s = str(raw_name).strip()
    s = re.sub(r"[❆❄★☆✦✧●○◆◇]+", "", s)
    s = re.sub(r"\s+", "", s)
    return s.strip()


def infer_mode_key(raw_mode: str | None, route_code: str, is_fast_hint: bool = False) -> str:
    m = (raw_mode or "").strip().upper()
    rc = (route_code or "").strip().upper()

    if m in {"SUBWAY", "METRO", "METRÓ", "SUBURBAN_RAILWAY", "HÉV", "HEV", "RAIL", "MÁV", "MAV", "FAST", "RAIL_FAST"}:
        return "rail_fast"
    if m in {"TRAM", "VILLAMOS"}:
        return "tram"
    if m in {"TROLLEYBUS", "TROLLEY", "TROLI"}:
        return "trolley"
    if m in {"BUS", "COACH"}:
        return "bus"

    if is_fast_hint or re.match(r"^M[1-5]$", rc) or (rc.startswith("H") and rc[1:].isdigit()):
        return "rail_fast"
    if rc.startswith("T") and rc[1:].isdigit():
        return "trolley"
    return "bus" if rc else "other"


def extract_stop_routes(stop_obj: dict) -> list[dict]:
    extracted = []
    seen_keys = set()

    def _add(raw_code, raw_mode=None, is_fast=False):
        code = normalize_route_code(raw_code)
        if not code:
            return
        mode_key = infer_mode_key(raw_mode, code, is_fast_hint=is_fast)
        unique_key = f"{mode_key}::{code}"
        if unique_key not in seen_keys:
            seen_keys.add(unique_key)
            extracted.append({
                "mode": mode_key,
                "code": code,
                "key": unique_key,
                "is_fast": bool(is_fast or mode_key == "rail_fast"),
            })

    routes_detail = stop_obj.get("routes")
    if isinstance(routes_detail, list) and routes_detail:
        for r in routes_detail:
            if isinstance(r, dict):
                raw_c = r.get("name") or r.get("route_short_name") or r.get("short_name") or r.get("id") or ""
                raw_m = r.get("mode") or r.get("type") or r.get("route_type") or ""
                grp = str(r.get("group") or "").lower()
                is_f = grp == "fast" or raw_m.upper() in {"SUBWAY", "SUBURBAN_RAILWAY", "RAIL"}
                _add(raw_c, raw_m, is_f)
            elif isinstance(r, str):
                _add(r, None, False)

    for c in (stop_obj.get("fast_routes") or stop_obj.get("fast_route_names") or []):
        _add(c, "RAIL_FAST", True)
    for c in (stop_obj.get("tram_routes") or []):
        _add(c, "TRAM", False)
    for c in (stop_obj.get("trolley_routes") or []):
        _add(c, "TROLLEYBUS", False)
    for c in (stop_obj.get("bus_routes") or []):
        _add(c, "BUS", False)
    for c in (stop_obj.get("surface_route_names") or []):
        _add(c, None, False)

    return extracted


def _route_sort_key(code: str):
    m = re.match(r"^([A-Za-z]+)?(\d+)([A-Za-z]*)$", code)
    if m:
        prefix, num, suffix = m.groups()
        return (0, prefix or "", int(num), suffix or "")
    return (1, code, 0, "")


# ==============================================================================
# 3. GYORS GRÁF-GYORSÍTÓTÁR, CSR MÁTRIX ÉS TÉRBELI ALAPOK
# ==============================================================================
def get_fast_graph_data():
    global _FAST_GRAPH_DATA, _GRAPH_CSR, _NODE_ID_TO_IDX
    global _NODE_X_M, _NODE_Y_M, _NODE_TREE_M
    global _NODE_IS_INTERSECTION, _NODE_EDGE_LEN_SUM, _NODE_EDGE_CNT

    if _FAST_GRAPH_DATA is not None:
        return _FAST_GRAPH_DATA

    t0 = time.perf_counter()
    if os.path.exists(FAST_GRAPH_CACHE_PATH):
        dbg(f"Gyorsítótár betöltése: {FAST_GRAPH_CACHE_PATH}")
        with open(FAST_GRAPH_CACHE_PATH, "rb") as f:
            data = pickle.load(f)
    else:
        import osmnx as ox
        graph_path = os.path.join(DB_DIR, "budapest_walk.graphml")
        dbg(f"GraphML beolvasása és gyorsítótár építése: {graph_path}")
        G = ox.load_graphml(graph_path)
        node_ids = []
        node_lons = []
        node_lats = []
        node_idx_map = {}

        for n, d in G.nodes(data=True):
            if "x" in d and "y" in d:
                idx = len(node_ids)
                node_ids.append(n)
                node_lons.append(float(d["x"]))
                node_lats.append(float(d["y"]))
                node_idx_map[n] = idx

        edges = []
        for u, v, _, edata in G.edges(keys=True, data=True):
            if u in node_idx_map and v in node_idx_map:
                edges.append((
                    node_idx_map[u],
                    node_idx_map[v],
                    float(edata.get("length", 1.0)),
                ))

        data = {
            "node_ids": node_ids,
            "lons": np.array(node_lons, dtype=np.float64),
            "lats": np.array(node_lats, dtype=np.float64),
            "edges": edges,
        }
        os.makedirs(DB_DIR, exist_ok=True)
        with open(FAST_GRAPH_CACHE_PATH, "wb") as f:
            pickle.dump(data, f, protocol=pickle.HIGHEST_PROTOCOL)

    node_ids = data["node_ids"]
    n_nodes = len(node_ids)

    id_map = {}
    for i, nid in enumerate(node_ids):
        id_map[nid] = i
        id_map[str(nid)] = i
    _NODE_ID_TO_IDX = id_map

    _NODE_X_M = (data["lons"] - REF_LON) * M_PER_DEG_LON
    _NODE_Y_M = (data["lats"] - REF_LAT) * M_PER_DEG_LAT
    if _cKDTree is not None and n_nodes > 0:
        _NODE_TREE_M = _cKDTree(np.column_stack([_NODE_X_M, _NODE_Y_M]))
    else:
        _NODE_TREE_M = None

    edges_list = data["edges"]
    if edges_list:
        e_u = np.fromiter((e[0] for e in edges_list), dtype=np.int32, count=len(edges_list))
        e_v = np.fromiter((e[1] for e in edges_list), dtype=np.int32, count=len(edges_list))
        e_len = np.fromiter((e[2] for e in edges_list), dtype=np.float64, count=len(edges_list))

        order = np.lexsort((e_len, e_v, e_u))
        u_s = e_u[order]
        v_s = e_v[order]
        l_s = e_len[order]

        keep = np.empty(len(u_s), dtype=np.bool_)
        keep[0] = True
        keep[1:] = (u_s[1:] != u_s[:-1]) | (v_s[1:] != v_s[:-1])

        u_min = u_s[keep]
        v_min = v_s[keep]
        l_min = np.maximum(l_s[keep], 1e-3)
    else:
        u_min = np.empty(0, dtype=np.int32)
        v_min = np.empty(0, dtype=np.int32)
        l_min = np.empty(0, dtype=np.float64)

    _GRAPH_CSR = csr_matrix((l_min, (u_min, v_min)), shape=(n_nodes, n_nodes))

    if n_nodes > 0 and len(u_min) > 0:
        total_deg = np.bincount(u_min, minlength=n_nodes) + np.bincount(v_min, minlength=n_nodes)
        _NODE_IS_INTERSECTION = total_deg >= 3
        _NODE_EDGE_LEN_SUM = np.bincount(u_min, weights=l_min, minlength=n_nodes)
        _NODE_EDGE_CNT = np.bincount(u_min, minlength=n_nodes).astype(np.int32)
    else:
        _NODE_IS_INTERSECTION = np.zeros(n_nodes, dtype=np.bool_)
        _NODE_EDGE_LEN_SUM = np.zeros(n_nodes, dtype=np.float64)
        _NODE_EDGE_CNT = np.zeros(n_nodes, dtype=np.int32)

    _FAST_GRAPH_DATA = data
    dbg(
        f"Hálózati adat és CSR mátrix kész ({n_nodes} csomópont, "
        f"{len(u_min)} egyedi él) {time.perf_counter() - t0:.2f} mp alatt."
    )
    return _FAST_GRAPH_DATA


def evaluate_street_structure_fast(
    origin_lat: float,
    origin_lon: float,
    struct_radius_m: float = STRUCTURAL_RADIUS_M,
) -> dict:
    ox_m, oy_m = _latlon_to_xy_m(origin_lat, origin_lon)
    if _NODE_TREE_M is not None:
        idx_list = _NODE_TREE_M.query_ball_point([ox_m, oy_m], struct_radius_m)
        idx_arr = np.fromiter(idx_list, dtype=np.int32, count=len(idx_list))
    else:
        dx = _NODE_X_M - ox_m
        dy = _NODE_Y_M - oy_m
        idx_arr = np.nonzero((dx * dx + dy * dy) <= (struct_radius_m * struct_radius_m))[0].astype(np.int32)

    struct_node_count = int(len(idx_arr))
    area_km2 = np.pi * ((struct_radius_m / 1000.0) ** 2)

    if struct_node_count > 0:
        intersections = int(np.sum(_NODE_IS_INTERSECTION[idx_arr]))
        tot_edges = int(np.sum(_NODE_EDGE_CNT[idx_arr]))
        avg_block_len_m = float(np.sum(_NODE_EDGE_LEN_SUM[idx_arr]) / tot_edges) if tot_edges > 0 else 0.0
    else:
        intersections = 0
        avg_block_len_m = 0.0

    intersection_density_km2 = intersections / area_km2 if area_km2 > 0 else 0.0
    ded_inter = _intersection_deduction_pct(intersection_density_km2)
    ded_block = _block_length_deduction_pct(avg_block_len_m)
    total_ded_pct = min(STRUCTURAL_MAX_DEDUCTION_PCT, ded_inter + ded_block)

    return {
        "radius_m": struct_radius_m,
        "local_nodes": struct_node_count,
        "intersections": intersections,
        "intersection_density_km2": round(intersection_density_km2, 1),
        "avg_block_len_m": round(avg_block_len_m, 1),
        "ded_intersection_pct": ded_inter,
        "ded_block_pct": ded_block,
        "total_deduction_pct": round(total_ded_pct, 2),
    }


def get_boundary_and_water_data():
    global _BOUNDARY_GEOJSON_CACHE, _CITY_POLY_EOV_CACHE, _WATER_POLY_EOV_CACHE, _WATER_LAYER_INFO
    if _BOUNDARY_GEOJSON_CACHE is not None or _CITY_POLY_EOV_CACHE is not None:
        return _BOUNDARY_GEOJSON_CACHE, _CITY_POLY_EOV_CACHE, _WATER_POLY_EOV_CACHE

    import geopandas as gpd

    spatial_path = os.path.join(DB_DIR, "terbeli_alapok.gpkg")
    if os.path.exists(spatial_path):
        layer_names = []
        try:
            layers_df = gpd.list_layers(spatial_path)
            layer_names = [str(x) for x in layers_df["name"].tolist()]
            dbg(f"terbeli_alapok.gpkg rétegek: {layer_names}")
        except Exception as e:
            dbg(f"Réteglista olvasási figyelmeztetés: {e}")

        try:
            b_gdf = gpd.read_file(spatial_path, layer="varoshatar")
            if b_gdf is not None and not b_gdf.empty:
                _BOUNDARY_GEOJSON_CACHE = json.loads(b_gdf.to_crs(epsg=4326).to_json())
                _CITY_POLY_EOV_CACHE = b_gdf.to_crs(epsg=23700).geometry.union_all()
        except Exception as e:
            dbg(f"Városhatár betöltési figyelmeztetés: {e}")

        water_keywords = ("viz", "víz", "water", "duna", "folyo", "folyó", "tavak")
        water_geoms = []
        matched_water_layers = []
        for lname in layer_names:
            low = lname.lower()
            if low == "varoshatar":
                continue
            if any(k in low for k in water_keywords):
                try:
                    w_gdf = gpd.read_file(spatial_path, layer=lname)
                    if w_gdf is not None and not w_gdf.empty:
                        w_eov = w_gdf.to_crs(epsg=23700)
                        poly_only = w_eov[w_eov.geometry.geom_type.isin(["Polygon", "MultiPolygon"])]
                        if not poly_only.empty:
                            water_geoms.append(poly_only.geometry.union_all())
                            matched_water_layers.append(lname)
                except Exception as e:
                    dbg(f"Vízréteg ({lname}) betöltési figyelmeztetés: {e}")

        if water_geoms:
            _WATER_POLY_EOV_CACHE = gpd.GeoSeries(water_geoms, crs="EPSG:23700").union_all()
            _WATER_LAYER_INFO = f"GeoPackage réteg: {', '.join(matched_water_layers)}"
            dbg(f"Vízfelület-szűrő aktív ({_WATER_LAYER_INFO}).")
        else:
            _WATER_POLY_EOV_CACHE = None
            _WATER_LAYER_INFO = f"hálózat-távolság tartalék (>{WATER_FALLBACK_MAX_NODE_DIST_M:.0f} m)"
            dbg(
                f"FIGYELEM: Nem találtam poligon vízréteget a terbeli_alapok.gpkg-ben "
                f"(rétegek: {layer_names}). Tartalék szűrő aktív: {_WATER_LAYER_INFO}."
            )

    return _BOUNDARY_GEOJSON_CACHE, _CITY_POLY_EOV_CACHE, _WATER_POLY_EOV_CACHE


def get_boundary_geojson():
    boundary_geojson, _, _ = get_boundary_and_water_data()
    return boundary_geojson


def _contains_xy_mask(poly, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    import shapely
    from shapely.geometry import Point

    if hasattr(shapely, "contains_xy"):
        return np.asarray(shapely.contains_xy(poly, xs, ys), dtype=np.bool_)
    return np.fromiter(
        (poly.contains(Point(float(x), float(y))) for x, y in zip(xs, ys)),
        dtype=np.bool_,
        count=len(xs),
    )


def get_budapest_stops():
    global _STOPS_CACHE, _STOPS_PRECOMP, _STOPS_NODE_IDX, _STOPS_HAS_FAST
    global _STOPS_X_M, _STOPS_Y_M, _STOPS_TREE_M

    if _STOPS_CACHE is not None:
        return _STOPS_CACHE

    t0 = time.perf_counter()
    data = get_fast_graph_data()

    if os.path.exists(PREPROCESSED_STOPS_PATH):
        with open(PREPROCESSED_STOPS_PATH, "r", encoding="utf-8") as f:
            stops_list = json.load(f)
    else:
        import geopandas as gpd

        stops_path = os.path.join(DB_DIR, "megallok_viszonylatok.json")
        with open(stops_path, "r", encoding="utf-8") as f:
            stops_list = json.load(f)

        if stops_list:
            pts_wgs = gpd.GeoDataFrame(
                stops_list,
                geometry=gpd.points_from_xy(
                    [float(s["lon"]) for s in stops_list],
                    [float(s["lat"]) for s in stops_list],
                ),
                crs="EPSG:4326",
            )
            _, city_poly, _ = get_boundary_and_water_data()
            if city_poly is not None:
                pts_eov_all = pts_wgs.to_crs(epsg=23700)
                mask = pts_eov_all.geometry.within(city_poly).values
                stops_list = [s for s, keep in zip(stops_list, mask) if keep]

            node_ids = data["node_ids"]
            for s in stops_list:
                if s.get("nearest_node") is None and len(node_ids) > 0:
                    idx, _ = _nearest_node_idx_and_dist(float(s["lat"]), float(s["lon"]))
                    s["nearest_node"] = node_ids[idx]

            with open(PREPROCESSED_STOPS_PATH, "w", encoding="utf-8") as f:
                json.dump(stops_list, f, ensure_ascii=False)

    precomp = []
    node_idx_arr = np.full(len(stops_list), -1, dtype=np.int32)
    has_fast_arr = np.zeros(len(stops_list), dtype=np.bool_)
    sx_m = np.empty(len(stops_list), dtype=np.float64)
    sy_m = np.empty(len(stops_list), dtype=np.float64)

    for i, s in enumerate(stops_list):
        lat_f = float(s["lat"])
        lon_f = float(s["lon"])
        x_m, y_m = _latlon_to_xy_m(lat_f, lon_f)
        sx_m[i] = x_m
        sy_m[i] = y_m
        node_idx_arr[i] = _resolve_node_idx(s.get("nearest_node"), lat_f, lon_f)

        stop_routes = extract_stop_routes(s)
        fast_routes = [r for r in stop_routes if r["is_fast"]]
        has_any_fast = len(fast_routes) > 0
        has_fast_arr[i] = has_any_fast

        precomp.append({
            "name": s.get("name", ""),
            "lat": lat_f,
            "lon": lon_f,
            "has_fast": has_any_fast,
            "fast_routes": fast_routes,
            "all_routes": stop_routes,
            "fast_codes_str": ", ".join(r["code"] for r in fast_routes),
            "all_codes_str": ", ".join(r["code"] for r in stop_routes),
            "fast_keys": [r["key"] for r in fast_routes],
            "all_keys": [r["key"] for r in stop_routes],
        })

    _STOPS_CACHE = stops_list
    _STOPS_PRECOMP = precomp
    _STOPS_NODE_IDX = node_idx_arr
    _STOPS_HAS_FAST = has_fast_arr
    _STOPS_X_M = sx_m
    _STOPS_Y_M = sy_m
    if _cKDTree is not None and len(stops_list) > 0:
        _STOPS_TREE_M = _cKDTree(np.column_stack([sx_m, sy_m]))
    else:
        _STOPS_TREE_M = None

    dbg(f"Megállók előfeldolgozva ({len(stops_list)} db) {time.perf_counter() - t0:.2f} mp alatt.")
    return _STOPS_CACHE


# ==============================================================================
# 4. MEGÁLLÓK, EGYEDI VISZONYLATOK ÉS WALK SCORE
# ==============================================================================
def _has_valid_name(raw_name: str | None) -> bool:
    if raw_name is None:
        return False
    cleaned = str(raw_name).strip()
    if not cleaned or cleaned.lower() in {"nan", "none", "null"}:
        return False
    return True


def _resolve_poi_category(cat_key: str, name_val: str) -> str:
    if cat_key == "elelmiszer":
        low_name = name_val.strip().lower()
        if low_name in FOOD_TO_CAFE_EXACT_LOWER or any(
            kw in low_name for kw in FOOD_TO_CAFE_KEYWORDS
        ):
            return "kavezo"
        if low_name in FOOD_TO_RETAIL_EXACT_LOWER or any(
            kw in low_name for kw in FOOD_TO_RETAIL_KEYWORDS
        ):
            return "kiskeresk"
    return cat_key


def load_poi_by_category() -> tuple[dict[str, dict], str | None]:
    global _POI_BY_CAT_CACHE, _POI_MISSING_MSG
    if _POI_BY_CAT_CACHE is not None:
        return _POI_BY_CAT_CACHE, _POI_MISSING_MSG

    if not os.path.exists(POI_CSV_PATH):
        _POI_BY_CAT_CACHE = {}
        _POI_MISSING_MSG = f"Hiányzik a POI fájl: {POI_CSV_PATH}"
        return _POI_BY_CAT_CACHE, _POI_MISSING_MSG

    t0 = time.perf_counter()
    get_fast_graph_data()
    raw_by_cat = {k: [] for k in WALKSCORE_CATEGORIES}
    skipped_empty_name = 0
    reassigned_to_cafe = 0
    reassigned_to_retail = 0
    total_loaded = 0

    with open(POI_CSV_PATH, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            raw_cat = str(row.get("category") or "").strip()
            if raw_cat not in WALKSCORE_CATEGORIES:
                continue

            name_val = str(row.get("name") or "").strip()
            if not _has_valid_name(name_val):
                skipped_empty_name += 1
                continue

            lat_val = row.get("lat")
            lon_val = row.get("lon")
            if not lat_val or not lon_val:
                continue

            lat_f = float(lat_val)
            lon_f = float(lon_val)

            final_cat = _resolve_poi_category(raw_cat, name_val)
            if final_cat != raw_cat:
                if final_cat == "kavezo":
                    reassigned_to_cafe += 1
                elif final_cat == "kiskeresk":
                    reassigned_to_retail += 1

            n_idx = _resolve_node_idx(row.get("nearest_node"), lat_f, lon_f)
            if n_idx < 0:
                continue

            raw_by_cat[final_cat].append((name_val, lat_f, lon_f, n_idx))
            total_loaded += 1

    indexed_by_cat = {}
    for cat_key, items in raw_by_cat.items():
        if items:
            names = [it[0] for it in items]
            lats = np.fromiter((it[1] for it in items), dtype=np.float64, count=len(items))
            lons = np.fromiter((it[2] for it in items), dtype=np.float64, count=len(items))
            n_idxs = np.fromiter((it[3] for it in items), dtype=np.int32, count=len(items))
        else:
            names = []
            lats = np.empty(0, dtype=np.float64)
            lons = np.empty(0, dtype=np.float64)
            n_idxs = np.empty(0, dtype=np.int32)

        indexed_by_cat[cat_key] = {
            "names": names,
            "lats": lats,
            "lons": lons,
            "node_idx": n_idxs,
        }

    dbg(
        f"POI adatbázis betöltve ({total_loaded} intézmény | "
        f"üres név kiszűrve: {skipped_empty_name} db | "
        f"kávézóba sorolva: {reassigned_to_cafe} db | "
        f"kiskereskedelembe sorolva: {reassigned_to_retail} db) "
        f"{time.perf_counter() - t0:.2f} mp alatt."
    )
    _POI_BY_CAT_CACHE = indexed_by_cat
    _POI_MISSING_MSG = None
    return _POI_BY_CAT_CACHE, _POI_MISSING_MSG


def evaluate_walk_stops_and_walkscore(
    origin_lat: float,
    origin_lon: float,
    walk_speed_mps: float = WALK_SPEED_MPS,
    timings: dict | None = None,
) -> tuple[dict, dict]:
    """Részletes egypontos kiértékelés (map_stops + used_pois + grouped_routes)."""
    t_total = time.perf_counter()
    if _GRAPH_CSR is None:
        get_fast_graph_data()
    stops = get_budapest_stops()
    poi_by_cat, missing_info = load_poi_by_category()

    d_5m = walk_speed_mps * 300.0
    d_10m = walk_speed_mps * 600.0
    max_cutoff = max(d_10m, WALKSCORE_MAX_DIST_M)

    t0 = time.perf_counter()
    orig_idx, _ = _nearest_node_idx_and_dist(origin_lat, origin_lon)
    t_nearest = time.perf_counter() - t0

    t0 = time.perf_counter()
    if orig_idx >= 0 and _GRAPH_CSR is not None:
        dists = csgraph_dijkstra(_GRAPH_CSR, directed=True, indices=orig_idx, limit=max_cutoff)
    else:
        dists = np.full(len(_NODE_X_M), np.inf, dtype=np.float64)
    t_dijkstra = time.perf_counter() - t0

    t0 = time.perf_counter()
    ox_m, oy_m = _latlon_to_xy_m(origin_lat, origin_lon)
    if _STOPS_TREE_M is not None:
        candidate_indices = _STOPS_TREE_M.query_ball_point([ox_m, oy_m], d_10m + 150.0)
    elif len(_STOPS_X_M) > 0:
        dx = _STOPS_X_M - ox_m
        dy = _STOPS_Y_M - oy_m
        r2 = (d_10m + 150.0) ** 2
        candidate_indices = np.nonzero((dx * dx + dy * dy) <= r2)[0].tolist()
    else:
        candidate_indices = []

    layer_5m_no_fast_count = 0
    layer_10m_fast_count = 0
    unique_routes_map = {}
    map_stops = []

    for idx in candidate_indices:
        n_idx = int(_STOPS_NODE_IDX[idx])
        if n_idx < 0:
            continue
        dist_m = float(dists[n_idx])
        if dist_m > d_10m:
            continue

        ps = _STOPS_PRECOMP[idx]
        if ps["has_fast"]:
            layer_key = "walk_10m_fast"
            layer_10m_fast_count += 1
            active_routes = ps["fast_routes"]
            relevant_str = ps["fast_codes_str"]
            stop_route_keys = ps["fast_keys"]
        elif dist_m <= d_5m:
            layer_key = "walk_5m_no_fast"
            layer_5m_no_fast_count += 1
            active_routes = ps["all_routes"]
            relevant_str = ps["all_codes_str"]
            stop_route_keys = ps["all_keys"]
        else:
            continue

        for r in active_routes:
            rk = r["key"]
            entry = unique_routes_map.get(rk)
            if entry is None:
                unique_routes_map[rk] = {
                    "key": rk,
                    "mode": r["mode"],
                    "code": r["code"],
                    "stop_count": 1,
                }
            else:
                entry["stop_count"] += 1

        map_stops.append({
            "name": ps["name"],
            "lat": ps["lat"],
            "lon": ps["lon"],
            "walk_sec": round(dist_m / walk_speed_mps, 1),
            "layer": layer_key,
            "relevant_routes": relevant_str,
            "all_routes": ps["all_codes_str"],
            "route_keys": stop_route_keys,
        })

    grouped_routes = []
    for m_key in MODE_ORDER:
        items = [v for v in unique_routes_map.values() if v["mode"] == m_key]
        if items:
            items.sort(key=lambda x: _route_sort_key(x["code"]))
            grouped_routes.append({
                "mode": m_key,
                "label": MODE_LABELS.get(m_key, m_key),
                "routes": items,
            })
    t_stops = time.perf_counter() - t0

    t0 = time.perf_counter()
    struct = evaluate_street_structure_fast(origin_lat, origin_lon, STRUCTURAL_RADIUS_M)
    t_struct = time.perf_counter() - t0

    t0 = time.perf_counter()
    if not poi_by_cat:
        walkscore_res = {
            "available": False,
            "score": None,
            "base_score": None,
            "note": missing_info,
            "structure": struct,
            "used_pois": [],
        }
    else:
        raw_weighted_sum = 0.0
        used_pois = []

        for cat_key, cfg in WALKSCORE_CATEGORIES.items():
            weights_list = cfg["weights"]
            max_n = len(weights_list)
            cat_data = poi_by_cat.get(cat_key)
            if not cat_data or len(cat_data["node_idx"]) == 0:
                continue

            cat_dists = dists[cat_data["node_idx"]]
            valid_pos = np.nonzero(cat_dists <= WALKSCORE_MAX_DIST_M)[0]
            if len(valid_pos) == 0:
                continue

            valid_dists = cat_dists[valid_pos]
            if len(valid_pos) > max_n:
                part_idx = np.argpartition(valid_dists, max_n - 1)[:max_n]
                top_pos = valid_pos[part_idx]
                top_dists = valid_dists[part_idx]
                order = np.argsort(top_dists)
                top_pos = top_pos[order]
                top_dists = top_dists[order]
            else:
                order = np.argsort(valid_dists)
                top_pos = valid_pos[order]
                top_dists = valid_dists[order]

            names = cat_data["names"]
            lats = cat_data["lats"]
            lons = cat_data["lons"]
            cat_label = cfg["label"]
            cat_color = cfg["color"]

            for rank_idx in range(len(top_pos)):
                p_i = int(top_pos[rank_idx])
                dist_f = float(top_dists[rank_idx])
                w_kr = float(weights_list[rank_idx])
                f_d = walkscore_decay_factor(dist_f)
                contrib_raw = w_kr * f_d
                raw_weighted_sum += contrib_raw

                used_pois.append({
                    "name": names[p_i],
                    "category": cat_key,
                    "category_label": cat_label,
                    "color": cat_color,
                    "lat": float(lats[p_i]),
                    "lon": float(lons[p_i]),
                    "dist_m": round(dist_f, 1),
                    "walk_sec": round(dist_f / walk_speed_mps, 1),
                    "f_d": round(f_d, 3),
                    "w_kr": w_kr,
                    "contrib_raw": round(contrib_raw, 4),
                })

        base_score = (100.0 / WALKSCORE_BASE_DENOMINATOR) * raw_weighted_sum
        final_score = base_score * (1.0 - struct["total_deduction_pct"] / 100.0)
        final_score = max(0.0, min(100.0, final_score))

        walkscore_res = {
            "available": True,
            "base_score": round(base_score, 1),
            "score": round(final_score, 1),
            "structure": struct,
            "used_pois": used_pois,
        }
    t_poi = time.perf_counter() - t0

    if timings is not None:
        timings["nearest_ms"] = timings.get("nearest_ms", 0.0) + t_nearest * 1000.0
        timings["dijkstra_ms"] = timings.get("dijkstra_ms", 0.0) + t_dijkstra * 1000.0
        timings["stops_ms"] = timings.get("stops_ms", 0.0) + t_stops * 1000.0
        timings["struct_ms"] = timings.get("struct_ms", 0.0) + t_struct * 1000.0
        timings["poi_ms"] = timings.get("poi_ms", 0.0) + t_poi * 1000.0

    stops_res = {
        "walk_speed_mps": walk_speed_mps,
        "d_5m": round(d_5m, 1),
        "d_10m": round(d_10m, 1),
        "walk_calc_ms": round((time.perf_counter() - t_total) * 1000.0, 2),
        "subgraph_nodes": struct["local_nodes"],
        "subgraph_edges": int(_GRAPH_CSR.nnz) if _GRAPH_CSR is not None else 0,
        "candidate_count": len(candidate_indices),
        "total_stops_in_city": len(stops),
        "stops_5m_no_fast": layer_5m_no_fast_count,
        "stops_10m_fast": layer_10m_fast_count,
        "stops_total": layer_5m_no_fast_count + layer_10m_fast_count,
        "routes_total": len(unique_routes_map),
        "grouped_routes": grouped_routes,
        "map_stops": map_stops,
    }

    return stops_res, walkscore_res


# ==============================================================================
# 4/B. TÖBBMAGOS (MULTIPROCESS) GYORSÍTOTT RÁCS-WORKER
# ==============================================================================
_WORKER_CTX: dict = {}


def _init_grid_worker(ctx: dict) -> None:
    global _WORKER_CTX
    _WORKER_CTX = ctx
    if _cKDTree is not None and len(ctx["node_x"]) > 0:
        _WORKER_CTX["node_tree"] = _cKDTree(np.column_stack([ctx["node_x"], ctx["node_y"]]))
    else:
        _WORKER_CTX["node_tree"] = None
    if _cKDTree is not None and len(ctx["stops_x"]) > 0:
        _WORKER_CTX["stops_tree"] = _cKDTree(np.column_stack([ctx["stops_x"], ctx["stops_y"]]))
    else:
        _WORKER_CTX["stops_tree"] = None


def _eval_unique_nodes_chunk(chunk_items: list[tuple[int, float, float]]) -> tuple[dict, dict]:
    ctx = _WORKER_CTX
    G_csr = ctx["graph_csr"]
    poi_cat_specs = ctx["poi_cat_specs"]
    stops_node_idx = ctx["stops_node_idx"]
    stops_has_fast = ctx["stops_has_fast"]
    stops_fast_keys = ctx["stops_fast_keys"]
    stops_all_keys = ctx["stops_all_keys"]
    stops_tree = ctx["stops_tree"]
    stops_x = ctx["stops_x"]
    stops_y = ctx["stops_y"]
    d_5m = ctx["d_5m"]
    d_10m = ctx["d_10m"]
    max_cutoff = ctx["max_cutoff"]
    has_pois = ctx["has_pois"]

    t_dijk = 0.0
    t_stops = 0.0
    t_poi = 0.0
    results = {}

    for orig_idx, ox_m, oy_m in chunk_items:
        t0 = time.perf_counter()
        dists = csgraph_dijkstra(G_csr, directed=True, indices=orig_idx, limit=max_cutoff)
        t_dijk += time.perf_counter() - t0

        t0 = time.perf_counter()
        if stops_tree is not None:
            cand = stops_tree.query_ball_point([ox_m, oy_m], d_10m + 150.0)
        elif len(stops_x) > 0:
            dx = stops_x - ox_m
            dy = stops_y - oy_m
            cand = np.nonzero((dx * dx + dy * dy) <= ((d_10m + 150.0) ** 2))[0].tolist()
        else:
            cand = []

        stops_total = 0
        route_keys_set = set()
        for idx in cand:
            n_idx = int(stops_node_idx[idx])
            if n_idx < 0:
                continue
            dm = float(dists[n_idx])
            if dm > d_10m:
                continue
            if stops_has_fast[idx]:
                stops_total += 1
                route_keys_set.update(stops_fast_keys[idx])
            elif dm <= d_5m:
                stops_total += 1
                route_keys_set.update(stops_all_keys[idx])
        routes_total = len(route_keys_set)
        t_stops += time.perf_counter() - t0

        t0 = time.perf_counter()
        if not has_pois:
            base_ws = None
        else:
            raw_sum = 0.0
            for p_nodes, w_arr in poi_cat_specs:
                if len(p_nodes) == 0:
                    continue
                cd = dists[p_nodes]
                valid = cd[cd <= WALKSCORE_MAX_DIST_M]
                cnt = len(valid)
                if cnt == 0:
                    continue
                max_n = len(w_arr)
                if cnt > max_n:
                    top_d = np.partition(valid, max_n - 1)[:max_n]
                    top_d.sort()
                    raw_sum += float(np.dot(w_arr, _walkscore_decay_vec(top_d)))
                else:
                    valid.sort()
                    raw_sum += float(np.dot(w_arr[:cnt], _walkscore_decay_vec(valid)))
            base_ws = (100.0 / WALKSCORE_BASE_DENOMINATOR) * raw_sum
        t_poi += time.perf_counter() - t0

        results[orig_idx] = (base_ws, stops_total, routes_total)

    return results, {
        "dijkstra_ms": t_dijk * 1000.0,
        "stops_ms": t_stops * 1000.0,
        "poi_ms": t_poi * 1000.0,
    }


def _build_worker_context(walk_speed_mps: float) -> dict:
    d_5m = walk_speed_mps * 300.0
    d_10m = walk_speed_mps * 600.0
    max_cutoff = max(d_10m, WALKSCORE_MAX_DIST_M)

    poi_by_cat, _ = load_poi_by_category()
    poi_cat_specs = []
    has_pois = bool(poi_by_cat)
    if has_pois:
        for cat_key, cfg in WALKSCORE_CATEGORIES.items():
            cat_data = poi_by_cat.get(cat_key)
            if cat_data is not None and len(cat_data["node_idx"]) > 0:
                poi_cat_specs.append((
                    cat_data["node_idx"],
                    np.asarray(cfg["weights"], dtype=np.float64),
                ))

    return {
        "graph_csr": _GRAPH_CSR,
        "node_x": _NODE_X_M,
        "node_y": _NODE_Y_M,
        "poi_cat_specs": poi_cat_specs,
        "has_pois": has_pois,
        "stops_node_idx": _STOPS_NODE_IDX,
        "stops_has_fast": _STOPS_HAS_FAST,
        "stops_fast_keys": [ps["fast_keys"] for ps in _STOPS_PRECOMP],
        "stops_all_keys": [ps["all_keys"] for ps in _STOPS_PRECOMP],
        "stops_x": _STOPS_X_M,
        "stops_y": _STOPS_Y_M,
        "d_5m": d_5m,
        "d_10m": d_10m,
        "max_cutoff": max_cutoff,
    }


# ==============================================================================
# 5. BKK UTAZÁSI IDŐ ÉS ÁTSZÁLLÁS (GYORS PÁRHUZAMOS SESSION + NEM-BLOKKOLÓ CACHE)
# ==============================================================================
def get_bkk_session() -> requests.Session:
    global _BKK_SESSION
    with _CACHE_LOCK:
        if _BKK_SESSION is None:
            sess = requests.Session()
            pool_size = max(64, MAX_BKK_WORKERS + 16)
            adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
            sess.mount("https://", adapter)
            _BKK_SESSION = sess
        return _BKK_SESSION


def _wait_bkk_rate_limit() -> None:
    """Globális sebességkorlátozó: legfeljebb BKK_GLOBAL_RPS kérés/mp az összes szálon együtt."""
    global _BKK_NEXT_SLOT_TS
    if BKK_GLOBAL_RPS <= 0:
        return
    interval = 1.0 / float(BKK_GLOBAL_RPS)
    with _BKK_RATE_LOCK:
        now = time.perf_counter()
        if _BKK_NEXT_SLOT_TS < now:
            _BKK_NEXT_SLOT_TS = now
        slot_ts = _BKK_NEXT_SLOT_TS
        _BKK_NEXT_SLOT_TS += interval
    wait_s = slot_ts - now
    if wait_s > 0:
        time.sleep(wait_s)


def get_transit_cache() -> dict:
    global _TRANSIT_CACHE
    with _CACHE_LOCK:
        if _TRANSIT_CACHE is None:
            if os.path.exists(TRANSIT_CACHE_PATH):
                try:
                    with open(TRANSIT_CACHE_PATH, "r", encoding="utf-8") as f:
                        _TRANSIT_CACHE = json.load(f)
                except Exception:
                    _TRANSIT_CACHE = {}
            else:
                _TRANSIT_CACHE = {}
        return _TRANSIT_CACHE


def flush_transit_cache() -> None:
    with _CACHE_LOCK:
        if _TRANSIT_CACHE is None:
            return
        snapshot = dict(_TRANSIT_CACHE)

    with _FLUSH_LOCK:
        os.makedirs(DB_DIR, exist_ok=True)
        tmp_path = TRANSIT_CACHE_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, TRANSIT_CACHE_PATH)


def _query_otp_raw(
    from_lat,
    from_lon,
    to_lat,
    to_lon,
    date_str,
    dep_time,
    api_key,
    max_walk_distance_m: int | None = None,
):
    url = "https://futar.bkk.hu/api/query/v1/ws/otp/api/where/plan-trip.json"
    mw = int(BKK_WALK_STEPS_M[0] if max_walk_distance_m is None else max_walk_distance_m)
    params = {
        "key": api_key,
        "fromPlace": f"{from_lat},{from_lon}",
        "toPlace": f"{to_lat},{to_lon}",
        "date": date_str,
        "time": dep_time,
        "mode": "TRANSIT,WALK",
        "arriveBy": "false",
        "numItineraries": 1,
        "maxWalkDistance": mw,
    }
    sess = get_bkk_session()
    for attempt in range(3):
        _wait_bkk_rate_limit()
        resp = sess.get(url, params=params, timeout=7)
        if resp.status_code == 429:
            backoff = 4.0 * (attempt + 1)
            dbg(f"FIGYELEM: BKK HTTP 429 (rate limit), várakozás {backoff:.0f} mp...")
            time.sleep(backoff)
            continue
        if resp.status_code >= 500:
            time.sleep(1.5 * (attempt + 1))
            continue
        resp.raise_for_status()
        payload = resp.json()
        return (
            payload.get("data", {})
            .get("entry", {})
            .get("plan", {})
            .get("itineraries", [])
        ), False

    return [], True  # rate_limited = True


def _parse_otp_itinerary(best: dict, dep_time: str, max_walk_m: int) -> dict | None:
    duration_sec = best.get("duration")
    if not duration_sec:
        return None

    if "transfers" in best and best["transfers"] is not None:
        transfers_count = int(best["transfers"])
    else:
        transit_legs = [leg for leg in best.get("legs", []) if leg.get("transitLeg") is True]
        transfers_count = max(0, len(transit_legs) - 1)

    used_routes = [
        normalize_route_code(leg.get("routeShortName"))
        for leg in best.get("legs", [])
        if leg.get("transitLeg") is True and leg.get("routeShortName")
    ]

    return {
        "departure_time": dep_time,
        "travel_time_min": round(float(duration_sec) / 60.0, 2),
        "transfers": transfers_count,
        "routes": used_routes,
        "max_walk_m": int(max_walk_m),
    }


def _cached_needs_max_walk_retry(cached_val) -> bool:
    """
    Igazat ad vissza, ha egy korábban cache-elt bejegyzés sikertelen (no_route) vagy
    hosszú, járat nélküli gyaloglás volt, ÉS még kisebb maxWalkDistance mellett készült,
    mint a legmagasabb lépcső (BKK_MAX_WALK_DISTANCE_M).
    """
    if cached_val is None or not isinstance(cached_val, dict):
        return True
    if cached_val.get("walk_escalated"):
        return False
    prev_mw = float(cached_val.get("max_walk_m") or 0.0)
    if prev_mw >= float(BKK_MAX_WALK_DISTANCE_M):
        return False
    if cached_val.get("no_route"):
        return True
    routes = cached_val.get("routes") or []
    tt = float(cached_val.get("travel_time_min") or 0.0)
    return (len(routes) == 0) and (tt > WALK_ONLY_MAX_VALID_MIN)


def plan_single_trip(
    from_lat,
    from_lon,
    to_lat,
    to_lon,
    date_str,
    dep_time,
    api_key,
    allow_offset_retry: bool = True,
):
    cache = get_transit_cache()
    cache_key = f"{from_lat:.6f},{from_lon:.6f}->{to_lat:.6f},{to_lon:.6f}|{date_str}|{dep_time}"
    prev_mw = 0
    with _CACHE_LOCK:
        if cache_key in cache:
            cached_val = cache[cache_key]
            if not _cached_needs_max_walk_retry(cached_val):
                if cached_val is None or (isinstance(cached_val, dict) and cached_val.get("no_route")):
                    return None, False, False
                return cached_val, False, False
            if isinstance(cached_val, dict):
                prev_mw = int(cached_val.get("max_walk_m") or 0)

    # Lépcsőzetes rágyaloglási távolság: 100 -> 300 -> 900 -> 2500 m
    steps_to_try = [int(s) for s in BKK_WALK_STEPS_M if int(s) > prev_mw]
    if not steps_to_try:
        steps_to_try = [int(BKK_MAX_WALK_DISTANCE_M)]

    last_walk_only = None
    for mw in steps_to_try:
        if _STOP_EVENT.is_set():
            break
        try:
            itins, rate_limited = _query_otp_raw(
                from_lat, from_lon, to_lat, to_lon, date_str, dep_time, api_key,
                max_walk_distance_m=mw,
            )
            if rate_limited:
                return None, False, True
        except Exception:
            continue

        if not itins and allow_offset_retry and mw == steps_to_try[-1]:
            for d_lat, d_lon in [(0.001, 0.0), (0.0, 0.0014)]:
                try:
                    itins, rate_limited = _query_otp_raw(
                        from_lat + d_lat, from_lon + d_lon,
                        to_lat, to_lon, date_str, dep_time, api_key,
                        max_walk_distance_m=mw,
                    )
                    if rate_limited:
                        return None, False, True
                    if itins:
                        break
                except Exception:
                    continue

        if not itins:
            continue

        cand = _parse_otp_itinerary(itins[0], dep_time, mw)
        if cand is None:
            continue

        has_transit = bool(cand.get("routes"))
        tt_val = float(cand.get("travel_time_min") or 0.0)
        if has_transit or tt_val <= WALK_ONLY_MAX_VALID_MIN:
            with _CACHE_LOCK:
                cache[cache_key] = cand
            return cand, True, False

        last_walk_only = cand

    # A legmagasabb lépcsőig (2500 m) sem talált járatot
    if last_walk_only is not None:
        last_walk_only["max_walk_m"] = int(BKK_MAX_WALK_DISTANCE_M)
        with _CACHE_LOCK:
            cache[cache_key] = last_walk_only
        return last_walk_only, True, False

    with _CACHE_LOCK:
        cache[cache_key] = {
            "no_route": True,
            "max_walk_m": int(BKK_MAX_WALK_DISTANCE_M),
        }
    return None, True, False


def evaluate_point_to_center(
    origin_lat,
    origin_lon,
    dest_lat,
    dest_lon,
    dest_name,
    auto_flush: bool = True,
    respect_stop_event: bool = False,
    departure_times: list[str] | None = None,
    allow_offset_retry: bool = True,
):
    t0 = time.perf_counter()
    dep_list = departure_times if departure_times else DEPARTURE_TIMES
    runs_by_time = {}
    any_new = False
    any_rate_limited = False

    for dep_t in dep_list:
        if respect_stop_event and _STOP_EVENT.is_set():
            break
        res, is_new, is_rl = plan_single_trip(
            origin_lat, origin_lon, dest_lat, dest_lon,
            SAMPLE_DATE, dep_t, BKK_API_KEY,
            allow_offset_retry=allow_offset_retry,
        )
        if is_new:
            any_new = True
        if is_rl:
            any_rate_limited = True
        if res is not None:
            runs_by_time[dep_t] = res

    if any_new and auto_flush:
        flush_transit_cache()

    raw_runs = [runs_by_time[t] for t in dep_list if t in runs_by_time]

    if not raw_runs:
        return {
            "origin": (round(origin_lat, 6), round(origin_lon, 6)),
            "destination_name": dest_name,
            "destination": (dest_lat, dest_lon),
            "date": SAMPLE_DATE,
            "bkk_calc_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "no_route": True,
            "walk_only": False,
            "walk_only_min": None,
            "from_cache": not any_new,
            "rate_limited": any_rate_limited,
            "runs": [],
            "TT_mean_min": None,
            "TT_median_min": None,
            "Transf_mean": None,
            "Transf_median": None,
        }

    # Tiszta gyalogos (járat nélküli) és hosszú (> WALK_ONLY_MAX_VALID_MIN) útvonalak kiszűrése
    annotated_runs = []
    valid_runs = []
    for r in raw_runs:
        r_copy = dict(r)
        has_transit = bool(r_copy.get("routes"))
        is_long_walk_only = (not has_transit) and (float(r_copy.get("travel_time_min", 0.0)) > WALK_ONLY_MAX_VALID_MIN)
        r_copy["walk_only"] = not has_transit
        annotated_runs.append(r_copy)
        if not is_long_walk_only:
            valid_runs.append(r_copy)

    if not valid_runs:
        walk_times = [r["travel_time_min"] for r in annotated_runs]
        return {
            "origin": (round(origin_lat, 6), round(origin_lon, 6)),
            "destination_name": dest_name,
            "destination": (dest_lat, dest_lon),
            "date": SAMPLE_DATE,
            "bkk_calc_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "no_route": True,
            "walk_only": True,
            "walk_only_min": round(mean(walk_times), 2),
            "from_cache": not any_new,
            "rate_limited": any_rate_limited,
            "runs": annotated_runs,
            "TT_mean_min": None,
            "TT_median_min": None,
            "Transf_mean": None,
            "Transf_median": None,
        }

    times = [r["travel_time_min"] for r in valid_runs]
    transfers_list = [r["transfers"] for r in valid_runs]

    return {
        "origin": (round(origin_lat, 6), round(origin_lon, 6)),
        "destination_name": dest_name,
        "destination": (dest_lat, dest_lon),
        "date": SAMPLE_DATE,
        "bkk_calc_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "no_route": False,
        "walk_only": False,
        "walk_only_min": None,
        "from_cache": not any_new,
        "rate_limited": any_rate_limited,
        "runs": annotated_runs,
        "TT_mean_min": round(mean(times), 2),
        "TT_median_min": round(median(times), 2),
        "Transf_mean": round(mean(transfers_list), 2),
        "Transf_median": round(median(transfers_list), 2),
    }


# ==============================================================================
# 6. PUBLIKUS API (EGYPONTOS ÉRTÉKELÉS + TÖBBMAGOS RÁCS + TOPSIS + MEGJELENÍTŐ)
# ==============================================================================
def init_data() -> None:
    """Alapadatok egyszeri előtöltése memóriába."""
    global _DATA_INITIALIZED
    with _LOCK:
        if _DATA_INITIALIZED:
            return
        t0 = time.perf_counter()
        dbg(f"Munkakönyvtár: {BASE_DIR}")
        dbg(f"Adatbázis mappa: {DB_DIR}")
        dbg(
            f"Folyamat-szálak (Dijkstra): {MAX_PROCESS_WORKERS} | "
            f"BKK API workerek: {MAX_BKK_WORKERS} (globális limit: {BKK_GLOBAL_RPS:.0f} kérés/mp | séta: {BKK_WALK_STEPS_M} m)"
        )
        get_fast_graph_data()
        get_boundary_and_water_data()
        get_budapest_stops()
        load_poi_by_category()
        get_transit_cache()
        _DATA_INITIALIZED = True
        dbg(f"Összes alapadat betöltve {time.perf_counter() - t0:.2f} mp alatt.")


def evaluate_single_point(
    lat: float,
    lon: float,
    dest_lat: float = DEFAULT_DEST_LAT,
    dest_lon: float = DEFAULT_DEST_LON,
    dest_name: str = DEFAULT_DEST_NAME,
    include_transit: bool = True,
    walk_speed_mps: float = WALK_SPEED_MPS,
    label: str | None = None,
    bkk_dep_count: int = 3,
) -> dict:
    """
    Egyetlen tetszőleges budapesti pont teljes kiértékelése (megállók, viszonylatok,
    Walk Score, utcaszerkezet, BKK eljutási idő + átszállás, normalizálás és TOPSIS).
    """
    init_data()
    t0 = time.perf_counter()
    lat_f = float(lat)
    lon_f = float(lon)
    timings: dict = {}

    if include_transit:
        with ThreadPoolExecutor(max_workers=2) as ex:
            fut_walk = ex.submit(evaluate_walk_stops_and_walkscore, lat_f, lon_f, walk_speed_mps, timings)
            dep_times = FAST_DEPARTURE_TIMES if int(bkk_dep_count) <= 1 else DEPARTURE_TIMES
            fut_bkk = ex.submit(evaluate_point_to_center, lat_f, lon_f, dest_lat, dest_lon, dest_name, True, False, dep_times, True)
            stops_res, walkscore_res = fut_walk.result()
            transit_res = fut_bkk.result()
    else:
        stops_res, walkscore_res = evaluate_walk_stops_and_walkscore(lat_f, lon_f, walk_speed_mps, timings)
        transit_res = {
            "origin": (round(lat_f, 6), round(lon_f, 6)),
            "destination_name": dest_name,
            "destination": (dest_lat, dest_lon),
            "date": SAMPLE_DATE,
            "bkk_calc_ms": 0.0,
            "no_route": True,
            "from_cache": True,
            "rate_limited": False,
            "runs": [],
            "TT_mean_min": None,
            "TT_median_min": None,
            "Transf_mean": None,
            "Transf_median": None,
        }

    norm, scores = compute_normalized_and_topsis(
        transit_res.get("TT_mean_min"),
        transit_res.get("Transf_mean"),
        stops_res.get("stops_total"),
        stops_res.get("routes_total"),
        walkscore_res.get("score"),
    )

    elapsed_s = round(time.perf_counter() - t0, 3)
    dbg(
        f"Egypontos értékelés ({lat_f:.5f}, {lon_f:.5f}): {elapsed_s:.3f} mp | "
        f"TOPSIS(semleges)={scores['semleges']:.3f} | "
        f"Séta+WS={stops_res['walk_calc_ms']:.1f} ms | BKK={transit_res['bkk_calc_ms']:.1f} ms"
    )

    return {
        "origin_lat": round(lat_f, 6),
        "origin_lon": round(lon_f, 6),
        "point_label": label or f"Egyéni pont ({lat_f:.5f}, {lon_f:.5f})",
        "dest_lat": dest_lat,
        "dest_lon": dest_lon,
        "dest_name": dest_name,
        "elapsed_s": round(elapsed_s, 2),
        "bkk_no_route": bool(transit_res.get("no_route")),
        "norm": norm,
        "scores": scores,
        "stops": stops_res,
        "transit": transit_res,
        "walkscore": walkscore_res,
    }


def build_grid_meta() -> dict:
    with _LOCK:
        cells = list(_GRID_CELLS)
        cell_size = _ACTIVE_CELL_SIZE_M
        d_lat = _ACTIVE_DEST_LAT
        d_lon = _ACTIVE_DEST_LON
        d_name = _ACTIVE_DEST_NAME
        water_skipped = _JOB_STATE["water_skipped"]

    scores_ws = [c["walkscore"] for c in cells if c.get("walkscore") is not None]
    tts = [c["tt_mean_min"] for c in cells if c.get("tt_mean_min") is not None]
    no_route_cnt = sum(1 for c in cells if c.get("bkk_no_route"))
    walk_only_cnt = sum(1 for c in cells if c.get("bkk_walk_only"))

    scenario_stats = {}
    for sc_key in TOPSIS_SCENARIOS:
        vals = [c["scores"][sc_key] for c in cells if c.get("scores") and sc_key in c["scores"]]
        scenario_stats[sc_key] = {
            "min": round(min(vals), 3) if vals else None,
            "mean": round(mean(vals), 3) if vals else None,
            "max": round(max(vals), 3) if vals else None,
        }

    return {
        "cell_count": len(cells),
        "cell_size_m": cell_size,
        "dest_lat": d_lat,
        "dest_lon": d_lon,
        "dest_name": d_name,
        "water_skipped": water_skipped,
        "water_filter_info": _WATER_LAYER_INFO,
        "ws_min": round(min(scores_ws), 1) if scores_ws else None,
        "ws_mean": round(mean(scores_ws), 1) if scores_ws else None,
        "ws_max": round(max(scores_ws), 1) if scores_ws else None,
        "tt_count": len(tts),
        "tt_mean": round(mean(tts), 1) if tts else None,
        "bkk_no_route_count": no_route_cnt,
        "bkk_walk_only_count": walk_only_cnt,
        "norm_bounds": NORM_BOUNDS,
        "scenarios": TOPSIS_SCENARIOS,
        "scenario_stats": scenario_stats,
    }


def get_job_status() -> dict:
    with _LOCK:
        return dict(_JOB_STATE)


def get_grid_data() -> dict:
    with _LOCK:
        cells = list(_GRID_CELLS)
    return {"cells": cells, "meta": build_grid_meta()}


def request_stop_grid_job() -> dict:
    _STOP_EVENT.set()
    with _LOCK:
        _JOB_STATE["message"] = "Leállítás kérése... az eddigi adatok mentése folyamatban."
    return {"stopping": True}


def _grid_cache_path(
    cell_size_m: float,
    center_lat: float,
    center_lon: float,
    include_transit: bool,
    bkk_dep_count: int,
) -> str:
    key_obj = {
        "v": 2,
        "cell_size_m": round(float(cell_size_m), 2),
        "center_lat": round(float(center_lat), 6),
        "center_lon": round(float(center_lon), 6),
        "include_transit": bool(include_transit),
        "bkk_dep_count": int(bkk_dep_count) if include_transit else 0,
        "walk_speed_mps": round(float(WALK_SPEED_MPS), 3),
        "sample_date": SAMPLE_DATE if include_transit else "",
        "max_walk_m": int(BKK_MAX_WALK_DISTANCE_M) if include_transit else 0,
    }
    digest = hashlib.sha1(json.dumps(key_obj, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return os.path.join(GRID_CACHE_DIR, f"grid_{int(round(cell_size_m))}m_{digest}.pkl")


def _load_grid_cache(cache_path: str) -> dict | None:
    if not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path, "rb") as f:
            payload = pickle.load(f)
        if isinstance(payload, dict) and isinstance(payload.get("cells"), list):
            return payload
    except Exception as exc:
        dbg(f"Rács-cache olvasási figyelmeztetés: {exc}")
    return None


def _save_grid_cache(cache_path: str, payload: dict) -> None:
    try:
        os.makedirs(GRID_CACHE_DIR, exist_ok=True)
        tmp_path = cache_path + ".tmp"
        with open(tmp_path, "wb") as f:
            pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp_path, cache_path)
    except Exception as exc:
        dbg(f"Rács-cache mentési figyelmeztetés: {exc}")


def _run_grid_job(
    cell_size_m: float,
    center_lat: float,
    center_lon: float,
    center_name: str,
    include_transit: bool = True,
    bkk_dep_count: int = 1,
    on_done_callback=None,
    use_cache: bool = True,
):
    global _ACTIVE_CELL_SIZE_M, _ACTIVE_DEST_LAT, _ACTIVE_DEST_LON, _ACTIVE_DEST_NAME
    global _GRID_CELLS, _GRID_CELLS_BY_ID, _CELL_FULL_PAYLOAD

    t0 = time.perf_counter()
    try:
        from pyproj import Transformer

        p1_struct_pct = 5 if include_transit else 15
        p1_max_pct = 20 if include_transit else 98
        dep_times_for_grid = FAST_DEPARTURE_TIMES if int(bkk_dep_count) <= 1 else DEPARTURE_TIMES

        with _LOCK:
            _ACTIVE_CELL_SIZE_M = float(cell_size_m)
            _ACTIVE_DEST_LAT = float(center_lat)
            _ACTIVE_DEST_LON = float(center_lon)
            _ACTIVE_DEST_NAME = center_name
            _GRID_CELLS = []
            _GRID_CELLS_BY_ID = {}
            _CELL_FULL_PAYLOAD = {}
            _JOB_STATE.update({
                "status": "running",
                "done": 0,
                "total": 0,
                "pct": 2,
                "water_skipped": 0,
                "elapsed_s": 0.0,
                "message": "Rácscellák vektorizált generálása és vízfelületek kiszűrése...",
                "error": None,
            })

        # --- 0. TELJES RÁCS-GYORSÍTÓTÁR ELLENŐRZÉSE (AZONNALI ÚJRATÖLTÉS) ---
        grid_cache_file = _grid_cache_path(
            cell_size_m, center_lat, center_lon, include_transit, bkk_dep_count
        )
        if use_cache:
            cached_grid = _load_grid_cache(grid_cache_file)
            if cached_grid is not None:
                raw_cells = cached_grid["cells"]
                total_n = len(raw_cells)
                water_skipped = int(cached_grid.get("water_skipped", 0))
                unique_n = int(cached_grid.get("unique_n", total_n))
                bkk_done = int(cached_grid.get("bkk_done", total_n if include_transit else 0))

                no_route_total = 0
                for c in raw_cells:
                    if include_transit and (c.get("tt_mean_min") is None or c.get("transf_mean") is None):
                        c["bkk_no_route"] = True
                        no_route_total += 1
                    norm, scores = compute_normalized_and_topsis(
                        c.get("tt_mean_min"),
                        c.get("transf_mean"),
                        c.get("stops_total"),
                        c.get("routes_total"),
                        c.get("walkscore"),
                    )
                    c["norm"] = norm
                    c["scores"] = scores

                total_elapsed = round(time.perf_counter() - t0, 2)
                bkk_summary = f" | BKK: {bkk_done}/{total_n} (nincs út: {no_route_total})" if include_transit else ""
                with _LOCK:
                    _GRID_CELLS = raw_cells
                    _GRID_CELLS_BY_ID = {c["id"]: c for c in raw_cells}
                    _JOB_STATE.update({
                        "status": "done",
                        "done": total_n,
                        "total": total_n,
                        "pct": 100,
                        "water_skipped": water_skipped,
                        "elapsed_s": total_elapsed,
                        "message": (
                            f"Kész gyorsítótárból ({total_elapsed} mp) – {total_n} cella "
                            f"({unique_n} egyedi csomópont), {water_skipped} vízi pont eldobva{bkk_summary}."
                        ),
                    })
                dbg(f"Rács betöltve teljes gyorsítótárból ({total_n} cella) {total_elapsed:.2f} mp alatt: {grid_cache_file}")
                if callable(on_done_callback):
                    try:
                        on_done_callback()
                    except Exception as cb_exc:
                        dbg(f"Mentési callback figyelmeztetés: {cb_exc}")
                return

        # --- 1. VEKTORIZÁLT RÁCSGENERÁLÁS ÉS VÍZFELÜLET-SZŰRÉS ---
        t_gen0 = time.perf_counter()
        to_eov = Transformer.from_crs("EPSG:4326", "EPSG:23700", always_xy=True)
        to_wgs = Transformer.from_crs("EPSG:23700", "EPSG:4326", always_xy=True)

        x0, y0 = to_eov.transform(center_lon, center_lat)
        _, city_poly, water_poly = get_boundary_and_water_data()

        if city_poly is not None:
            minx, miny, maxx, maxy = city_poly.bounds
            ix_min = int(np.floor((minx - x0) / cell_size_m))
            ix_max = int(np.ceil((maxx - x0) / cell_size_m))
            iy_min = int(np.floor((miny - y0) / cell_size_m))
            iy_max = int(np.ceil((maxy - y0) / cell_size_m))
        else:
            half_n = max(2, int(round(10000.0 / cell_size_m)))
            ix_min, ix_max = -half_n, half_n
            iy_min, iy_max = -half_n, half_n

        ix_vec = np.arange(ix_min, ix_max, dtype=np.int32)
        iy_vec = np.arange(iy_min, iy_max, dtype=np.int32)
        iy_grid, ix_grid = np.meshgrid(iy_vec, ix_vec, indexing="ij")
        ix_flat = ix_grid.ravel()
        iy_flat = iy_grid.ravel()

        x1_flat = x0 + ix_flat * cell_size_m
        y1_flat = y0 + iy_flat * cell_size_m
        cx_flat = x1_flat + 0.5 * cell_size_m
        cy_flat = y1_flat + 0.5 * cell_size_m

        if city_poly is not None:
            in_city = _contains_xy_mask(city_poly, cx_flat, cy_flat)
            ix_flat = ix_flat[in_city]
            iy_flat = iy_flat[in_city]
            x1_flat = x1_flat[in_city]
            y1_flat = y1_flat[in_city]
            cx_flat = cx_flat[in_city]
            cy_flat = cy_flat[in_city]

        c_lon_flat, c_lat_flat = to_wgs.transform(cx_flat, cy_flat)
        c_lon_flat = np.asarray(c_lon_flat, dtype=np.float64)
        c_lat_flat = np.asarray(c_lat_flat, dtype=np.float64)
        cell_x_m = (c_lon_flat - REF_LON) * M_PER_DEG_LON
        cell_y_m = (c_lat_flat - REF_LAT) * M_PER_DEG_LAT

        t_near0 = time.perf_counter()
        if _NODE_TREE_M is not None and len(cell_x_m) > 0:
            near_dists, near_idxs = _NODE_TREE_M.query(
                np.column_stack([cell_x_m, cell_y_m]), workers=-1
            )
            near_dists = np.asarray(near_dists, dtype=np.float64)
            near_idxs = np.asarray(near_idxs, dtype=np.int32)
        else:
            near_dists = np.zeros(len(cell_x_m), dtype=np.float64)
            near_idxs = np.full(len(cell_x_m), -1, dtype=np.int32)
        t_nearest_ms = (time.perf_counter() - t_near0) * 1000.0

        if water_poly is not None:
            on_water = _contains_xy_mask(water_poly, cx_flat, cy_flat)
        else:
            on_water = near_dists > WATER_FALLBACK_MAX_NODE_DIST_M

        water_skipped = int(np.sum(on_water))
        keep_mask = ~on_water

        ix_flat = ix_flat[keep_mask]
        iy_flat = iy_flat[keep_mask]
        x1_flat = x1_flat[keep_mask]
        y1_flat = y1_flat[keep_mask]
        c_lat_flat = c_lat_flat[keep_mask]
        c_lon_flat = c_lon_flat[keep_mask]
        cell_x_m = cell_x_m[keep_mask]
        cell_y_m = cell_y_m[keep_mask]
        near_idxs = near_idxs[keep_mask]

        total_n = len(ix_flat)
        x2_flat = x1_flat + cell_size_m
        y2_flat = y1_flat + cell_size_m

        p1_lon, p1_lat = to_wgs.transform(x1_flat, y1_flat)
        p2_lon, p2_lat = to_wgs.transform(x2_flat, y1_flat)
        p3_lon, p3_lat = to_wgs.transform(x2_flat, y2_flat)
        p4_lon, p4_lat = to_wgs.transform(x1_flat, y2_flat)

        t_gen_ms = (time.perf_counter() - t_gen0) * 1000.0

        unique_nodes, inverse_idx = np.unique(near_idxs, return_inverse=True)
        unique_n = len(unique_nodes)
        first_pos = np.empty(unique_n, dtype=np.int32)
        first_pos[inverse_idx] = np.arange(total_n, dtype=np.int32)
        unique_items = [
            (int(unique_nodes[k]), float(cell_x_m[first_pos[k]]), float(cell_y_m[first_pos[k]]))
            for k in range(unique_n)
            if unique_nodes[k] >= 0
        ]

        with _LOCK:
            _JOB_STATE.update({
                "total": total_n,
                "pct": p1_struct_pct,
                "water_skipped": water_skipped,
                "message": (
                    f"1,6 km utcaszerkezet számítása ({total_n} cella, "
                    f"{unique_n} egyedi csomópont, eldobott vízi: {water_skipped} db)..."
                ),
            })

        dbg(
            f"Rács létrehozva ({cell_size_m:.0f}×{cell_size_m:.0f} m, {t_gen_ms:.0f} ms): "
            f"{total_n} érvényes cella ({unique_n} egyedi csomópont), "
            f"{water_skipped} vízi cella eldobva."
        )

        # --- 2. 1,6 KM-ES UTCASZERKEZET TÖMEGES SZÁMÍTÁSA ---
        t_struct0 = time.perf_counter()
        area_km2 = np.pi * ((STRUCTURAL_RADIUS_M / 1000.0) ** 2)
        ded_pct_by_cell = np.zeros(total_n, dtype=np.float64)

        if _NODE_TREE_M is not None and total_n > 0:
            ball_lists = _NODE_TREE_M.query_ball_point(
                np.column_stack([cell_x_m, cell_y_m]), STRUCTURAL_RADIUS_M, workers=-1
            )
            for i_c, lst in enumerate(ball_lists):
                cnt_n = len(lst)
                if cnt_n == 0:
                    ded_pct_by_cell[i_c] = min(
                        STRUCTURAL_MAX_DEDUCTION_PCT,
                        _intersection_deduction_pct(0.0) + _block_length_deduction_pct(0.0),
                    )
                    continue
                arr = np.fromiter(lst, dtype=np.int32, count=cnt_n)
                inter = int(np.sum(_NODE_IS_INTERSECTION[arr]))
                tot_e = int(np.sum(_NODE_EDGE_CNT[arr]))
                avg_l = float(np.sum(_NODE_EDGE_LEN_SUM[arr]) / tot_e) if tot_e > 0 else 0.0
                d_int = _intersection_deduction_pct(inter / area_km2)
                d_blk = _block_length_deduction_pct(avg_l)
                ded_pct_by_cell[i_c] = min(STRUCTURAL_MAX_DEDUCTION_PCT, d_int + d_blk)
        t_struct_ms = (time.perf_counter() - t_struct0) * 1000.0

        # --- 3. DIJKSTRA + MEGÁLLÓK + WALK SCORE ---
        t_calc0 = time.perf_counter()
        ctx = _build_worker_context(WALK_SPEED_MPS)
        node_results: dict[int, tuple[float | None, int, int]] = {}
        sum_timings = {"dijkstra_ms": 0.0, "stops_ms": 0.0, "poi_ms": 0.0}

        if len(unique_items) >= MULTIPROC_THRESHOLD and MAX_PROCESS_WORKERS > 1:
            n_workers = min(MAX_PROCESS_WORKERS, max(1, len(unique_items) // 50))
            chunk_size = max(25, min(80, len(unique_items) // (n_workers * 8) + 1))
            chunks = [
                unique_items[i : i + chunk_size]
                for i in range(0, len(unique_items), chunk_size)
            ]
            dbg(f"Többmagos CSR Dijkstra számítás indul ({n_workers} folyamaton, {len(chunks)} köteg)...")

            done_unique = 0
            with ProcessPoolExecutor(
                max_workers=n_workers,
                initializer=_init_grid_worker,
                initargs=(ctx,),
            ) as ex:
                futs = [ex.submit(_eval_unique_nodes_chunk, ch) for ch in chunks]
                for fut in as_completed(futs):
                    if _STOP_EVENT.is_set():
                        break
                    part_res, part_t = fut.result()
                    node_results.update(part_res)
                    for k in sum_timings:
                        sum_timings[k] += part_t[k]
                    done_unique += len(part_res)
                    frac = done_unique / max(1, len(unique_items))
                    est_done_cells = min(total_n, int(round(total_n * frac)))
                    elapsed_now = round(time.perf_counter() - t0, 1)
                    pct = p1_struct_pct + int(round((p1_max_pct - p1_struct_pct) * frac))
                    with _LOCK:
                        _JOB_STATE["done"] = est_done_cells
                        _JOB_STATE["pct"] = min(p1_max_pct, pct)
                        _JOB_STATE["elapsed_s"] = elapsed_now
                        _JOB_STATE["message"] = (
                            f"Walkscore + megállók ({n_workers} mag): {est_done_cells}/{total_n} cella "
                            f"({pct}%) | {elapsed_now} mp"
                        )
        else:
            _init_grid_worker(ctx)
            chunk_size = 40
            done_unique = 0
            for i in range(0, len(unique_items), chunk_size):
                if _STOP_EVENT.is_set():
                    break
                ch = unique_items[i : i + chunk_size]
                part_res, part_t = _eval_unique_nodes_chunk(ch)
                node_results.update(part_res)
                for k in sum_timings:
                    sum_timings[k] += part_t[k]
                done_unique += len(part_res)
                frac = done_unique / max(1, len(unique_items))
                est_done_cells = min(total_n, int(round(total_n * frac)))
                elapsed_now = round(time.perf_counter() - t0, 1)
                pct = p1_struct_pct + int(round((p1_max_pct - p1_struct_pct) * frac))
                with _LOCK:
                    _JOB_STATE["done"] = est_done_cells
                    _JOB_STATE["pct"] = min(p1_max_pct, pct)
                    _JOB_STATE["elapsed_s"] = elapsed_now
                    _JOB_STATE["message"] = (
                        f"Walkscore + megállók: {est_done_cells}/{total_n} cella "
                        f"({pct}%) | {elapsed_now} mp"
                    )

        t_calc_ms = (time.perf_counter() - t_calc0) * 1000.0

        # --- 4. CELLÁK ÖSSZEÁLLÍTÁSA ---
        raw_cells = []
        for i_c in range(total_n):
            n_idx = int(near_idxs[i_c])
            base_ws, stops_tot, routes_tot = node_results.get(n_idx, (None, 0, 0))
            if base_ws is not None:
                final_ws = round(max(0.0, min(100.0, base_ws * (1.0 - float(ded_pct_by_cell[i_c]) / 100.0))), 1)
            else:
                final_ws = None

            ix_v = int(ix_flat[i_c])
            iy_v = int(iy_flat[i_c])
            raw_cells.append({
                "id": f"c_{ix_v}_{iy_v}",
                "ix": ix_v,
                "iy": iy_v,
                "label": f"Cella ({ix_v}, {iy_v})",
                "center_lat": round(float(c_lat_flat[i_c]), 6),
                "center_lon": round(float(c_lon_flat[i_c]), 6),
                "polygon": [
                    [round(float(p1_lat[i_c]), 6), round(float(p1_lon[i_c]), 6)],
                    [round(float(p2_lat[i_c]), 6), round(float(p2_lon[i_c]), 6)],
                    [round(float(p3_lat[i_c]), 6), round(float(p3_lon[i_c]), 6)],
                    [round(float(p4_lat[i_c]), 6), round(float(p4_lon[i_c]), 6)],
                ],
                "walkscore": final_ws,
                "stops_total": stops_tot,
                "routes_total": routes_tot,
                "tt_mean_min": None,
                "transf_mean": None,
                "bkk_no_route": False,
                "bkk_walk_only": False,
                "bkk_walk_only_min": None,
                "norm": None,
                "scores": None,
            })

        # --- 5. BKK MENETIDŐ ÉS ÁTSZÁLLÁS (MINDEN CELLA SAJÁT KÖZÉPPONTJÁRÓL) ---
        bkk_done = 0
        bkk_new = 0
        bkk_cache_hits = 0
        aborted_by_429 = False

        if include_transit and total_n > 0 and not _STOP_EVENT.is_set():
            t_bkk0 = time.perf_counter()
            consec_429 = 0

            dbg(
                f"BKK menetidő-lekérdezés indul ({total_n} cella | "
                f"{len(dep_times_for_grid)} indulás: {dep_times_for_grid} | "
                f"{MAX_BKK_WORKERS} worker, max {BKK_GLOBAL_RPS:.0f} kérés/mp, séta: {BKK_WALK_STEPS_M} m)..."
            )

            def _fetch_cell_bkk(cell):
                if _STOP_EVENT.is_set():
                    return cell, None
                tr = evaluate_point_to_center(
                    cell["center_lat"], cell["center_lon"],
                    center_lat, center_lon, center_name,
                    auto_flush=False,
                    respect_stop_event=True,
                    departure_times=dep_times_for_grid,
                    allow_offset_retry=False,
                )
                return cell, tr

            with ThreadPoolExecutor(max_workers=MAX_BKK_WORKERS) as ex:
                futs = [ex.submit(_fetch_cell_bkk, c) for c in raw_cells]
                for fut in as_completed(futs):
                    cell, tr = fut.result()
                    if tr is None:
                        continue
                    cell["tt_mean_min"] = tr.get("TT_mean_min")
                    cell["transf_mean"] = tr.get("Transf_mean")
                    cell["bkk_no_route"] = bool(tr.get("no_route"))
                    cell["bkk_walk_only"] = bool(tr.get("walk_only"))
                    cell["bkk_walk_only_min"] = tr.get("walk_only_min")
                    bkk_done += 1

                    if tr.get("from_cache"):
                        bkk_cache_hits += 1
                    else:
                        bkk_new += 1
                        if bkk_new % BKK_CACHE_FLUSH_EVERY == 0:
                            threading.Thread(target=flush_transit_cache, daemon=True).start()

                    if tr.get("rate_limited"):
                        consec_429 += 1
                        if consec_429 >= BKK_MAX_CONSECUTIVE_429:
                            aborted_by_429 = True
                            _STOP_EVENT.set()
                            dbg("BKK API 429 korlát elérve – BKK-fázis biztonságosan leállítva.")
                    else:
                        consec_429 = 0

                    if bkk_done % 5 == 0 or bkk_done == total_n:
                        elapsed_bkk = time.perf_counter() - t_bkk0
                        rate_cps = bkk_done / max(elapsed_bkk, 0.01)
                        eta_s = (total_n - bkk_done) / max(rate_cps, 0.01)
                        pct = 20 + int(round(78.0 * bkk_done / max(1, total_n)))
                        with _LOCK:
                            _JOB_STATE["done"] = bkk_done
                            _JOB_STATE["total"] = total_n
                            _JOB_STATE["pct"] = min(98, pct)
                            _JOB_STATE["elapsed_s"] = round(time.perf_counter() - t0, 1)
                            _JOB_STATE["message"] = (
                                f"BKK menetidő: {bkk_done}/{total_n} cella ({pct}%) | "
                                f"Sebesség: {rate_cps:.1f} cella/mp | "
                                f"Cache: {bkk_cache_hits}, API: {bkk_new} | "
                                f"Hátralévő: ~{eta_s:.0f} mp"
                            )

            flush_transit_cache()
            dbg(
                f"BKK-fázis vége ({time.perf_counter() - t_bkk0:.1f} mp): "
                f"{bkk_done}/{total_n} cella (cache: {bkk_cache_hits}, új API: {bkk_new})"
                + (" [429 miatt megszakítva]" if aborted_by_429 else "")
            )

        # --- 6. NORMALIZÁLÁS ÉS 3 FORGATÓKÖNYV TOPSIS SZÁMÍTÁSA ---
        t_top0 = time.perf_counter()
        no_route_total = 0
        for c in raw_cells:
            if include_transit and (c["tt_mean_min"] is None or c["transf_mean"] is None):
                c["bkk_no_route"] = True
                no_route_total += 1
            norm, scores = compute_normalized_and_topsis(
                c["tt_mean_min"],
                c["transf_mean"],
                c["stops_total"],
                c["routes_total"],
                c["walkscore"],
            )
            c["norm"] = norm
            c["scores"] = scores
        t_top_ms = (time.perf_counter() - t_top0) * 1000.0

        total_elapsed = round(time.perf_counter() - t0, 2)
        stop_note = " (megszakítva)" if _STOP_EVENT.is_set() else ""
        bkk_summary = f" | BKK: {bkk_done}/{total_n} (nincs út: {no_route_total})" if include_transit else ""

        with _LOCK:
            _GRID_CELLS = raw_cells
            _GRID_CELLS_BY_ID = {c["id"]: c for c in raw_cells}
            _JOB_STATE.update({
                "status": "done",
                "done": total_n,
                "total": total_n,
                "pct": 100,
                "elapsed_s": total_elapsed,
                "message": (
                    f"Kész{stop_note} ({total_elapsed} mp) – {total_n} cella "
                    f"({unique_n} egyedi csomópont), {water_skipped} vízi pont eldobva{bkk_summary}."
                ),
            })

        ms_per_cell = ((t_gen_ms + t_struct_ms + t_calc_ms) / total_n) if total_n > 0 else 0.0
        dbg(
            f"Rács kész{stop_note} {total_elapsed:.2f} mp alatt (lokális: {ms_per_cell:.2f} ms/cella) | "
            f"Rácsgenerálás: {t_gen_ms:.0f} ms (KD-fa: {t_nearest_ms:.0f} ms) | "
            f"Utcaszerkezet: {t_struct_ms:.0f} ms | "
            f"Dijkstra+POI+Megállók: {t_calc_ms:.0f} ms | TOPSIS: {t_top_ms:.0f} ms"
        )
        sum_cpu = max(1e-6, sum(sum_timings.values()))
        dbg(
            "  Worker CPU bontás -> "
            f"Dijkstra (CSR): {sum_timings['dijkstra_ms']:.0f} ms ({100*sum_timings['dijkstra_ms']/sum_cpu:.1f}%) | "
            f"Megállók: {sum_timings['stops_ms']:.0f} ms ({100*sum_timings['stops_ms']/sum_cpu:.1f}%) | "
            f"WalkScore POI: {sum_timings['poi_ms']:.0f} ms ({100*sum_timings['poi_ms']/sum_cpu:.1f}%)"
        )

        if not _STOP_EVENT.is_set() and total_n > 0:
            _save_grid_cache(grid_cache_file, {
                "cells": raw_cells,
                "water_skipped": water_skipped,
                "unique_n": unique_n,
                "bkk_done": bkk_done,
            })
            dbg(f"Teljes rács-gyorsítótár elmentve: {grid_cache_file}")

        if callable(on_done_callback):
            try:
                on_done_callback()
            except Exception as cb_exc:
                dbg(f"Mentési callback figyelmeztetés: {cb_exc}")

    except Exception as exc:
        dbg(f"HIBA a rácsszámítás során: {type(exc).__name__}: {exc}")
        with _LOCK:
            _JOB_STATE.update({
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "message": f"Hiba: {type(exc).__name__}: {exc}",
            })


def start_grid_job(
    cell_size_m: float = DEFAULT_CELL_SIZE_M,
    center_lat: float = DEFAULT_DEST_LAT,
    center_lon: float = DEFAULT_DEST_LON,
    center_name: str = DEFAULT_DEST_NAME,
    include_transit: bool = True,
    bkk_dep_count: int = 1,
    on_done_callback=None,
    use_cache: bool = True,
) -> dict:
    with _LOCK:
        if _JOB_STATE["status"] == "running":
            return {"started": False, "message": "Már fut egy számítás, várd meg a végét."}
        _STOP_EVENT.clear()
        _JOB_STATE.update({"status": "running", "pct": 1})

    t = threading.Thread(
        target=_run_grid_job,
        args=(
            cell_size_m,
            center_lat,
            center_lon,
            center_name,
            bool(include_transit),
            int(bkk_dep_count),
            on_done_callback,
            bool(use_cache),
        ),
        daemon=True,
    )
    t.start()
    return {"started": True}


def get_cell_details(cell_id: str) -> dict:
    with _LOCK:
        if cell_id in _CELL_FULL_PAYLOAD:
            return dict(_CELL_FULL_PAYLOAD[cell_id])
        cell = _GRID_CELLS_BY_ID.get(cell_id)
        d_lat = _ACTIVE_DEST_LAT
        d_lon = _ACTIVE_DEST_LON
        d_name = _ACTIVE_DEST_NAME

    if cell is None:
        raise ValueError(f"Ismeretlen cella azonosító: {cell_id}")

    t0 = time.perf_counter()
    lat_f = float(cell["center_lat"])
    lon_f = float(cell["center_lon"])

    with ThreadPoolExecutor(max_workers=2) as ex:
        fut_walk = ex.submit(evaluate_walk_stops_and_walkscore, lat_f, lon_f, WALK_SPEED_MPS)
        fut_bkk = ex.submit(evaluate_point_to_center, lat_f, lon_f, d_lat, d_lon, d_name)
        stops_res, walkscore_res = fut_walk.result()
        transit_res = fut_bkk.result()

    norm, scores = compute_normalized_and_topsis(
        transit_res.get("TT_mean_min"),
        transit_res.get("Transf_mean"),
        stops_res.get("stops_total"),
        stops_res.get("routes_total"),
        walkscore_res.get("score"),
    )

    elapsed_s = round(time.perf_counter() - t0, 2)

    payload = {
        "cell_id": cell_id,
        "origin_lat": round(lat_f, 6),
        "origin_lon": round(lon_f, 6),
        "point_label": f"{cell['label']} ({lat_f:.5f}, {lon_f:.5f})",
        "dest_lat": d_lat,
        "dest_lon": d_lon,
        "dest_name": d_name,
        "elapsed_s": elapsed_s,
        "bkk_no_route": bool(transit_res.get("no_route")),
        "norm": norm,
        "scores": scores,
        "stops": stops_res,
        "transit": transit_res,
        "walkscore": walkscore_res,
    }

    with _LOCK:
        _CELL_FULL_PAYLOAD[cell_id] = payload
    return dict(payload)
