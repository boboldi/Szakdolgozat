import os
import sys
import json
import time
import socket
import importlib
import importlib.util
import subprocess
import threading
import webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler


def _ensure_required_packages() -> None:
    """
    Induláskor ellenőrzi a szükséges külső Python csomagokat, és ha bármelyik
    hiányzik (pl. egy másik gépen futtatva), automatikusan telepíti pip-pel.
    """
    required = [
        ("numpy", "numpy"),
        ("scipy", "scipy"),
        ("requests", "requests"),
        ("geopandas", "geopandas"),
        ("shapely", "shapely"),
        ("pyproj", "pyproj"),
    ]

    base_dir = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
    has_graph_cache = any(
        os.path.exists(os.path.join(base_dir, d, "_walk_fast_cache.pkl"))
        for d in ("Adatbazis", "adatbazis")
    )
    if not has_graph_cache:
        required.append(("osmnx", "osmnx"))

    missing_pip = [
        pip_name
        for import_name, pip_name in required
        if importlib.util.find_spec(import_name) is None
    ]
    if not missing_pip:
        return

    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] Hiányzó Python csomagok észlelve: {', '.join(missing_pip)}", flush=True)
    print(f"[{ts}] Automatikus telepítés indul ({sys.executable} -m pip install)...", flush=True)

    cmds = [
        [sys.executable, "-m", "pip", "install", *missing_pip],
        [sys.executable, "-m", "pip", "install", "--user", *missing_pip],
    ]
    installed = False
    for cmd in cmds:
        try:
            subprocess.check_call(cmd)
            installed = True
            break
        except subprocess.CalledProcessError:
            continue
        except FileNotFoundError:
            break

    if not installed:
        print(
            f"[{ts}] HIBA: Nem sikerült automatikusan telepíteni a csomagokat.\n"
            f"Futtasd kézzel az alábbi parancsot:\n"
            f'  "{sys.executable}" -m pip install {" ".join(missing_pip)}',
            flush=True,
        )
        sys.exit(1)

    importlib.invalidate_caches()
    ts2 = time.strftime("%H:%M:%S")
    print(f"[{ts2}] Csomagok sikeresen telepítve, program indítása...", flush=True)


_ensure_required_packages()

import ertekelo

# ==============================================================================
# 1. SZERVER ÉS MEGJELENÍTÉSI BEÁLLÍTÁSOK
# ==============================================================================
HOST = "127.0.0.1"
PORT = 8765
AUTO_OPEN_BROWSER = True
BASE_DIR = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
OUT_HTML_PATH = os.path.join(BASE_DIR, "pont_ertekelés_terkep.html")
_SAVED_AREAS_LOCK = threading.Lock()


def _get_saved_areas_path() -> str:
    for d in ("Adatbazis", "adatbazis"):
        dpath = os.path.join(BASE_DIR, d)
        if os.path.isdir(dpath):
            return os.path.join(dpath, "mentett_teruletek.json")
    return os.path.join(BASE_DIR, "mentett_teruletek.json")


def load_saved_areas() -> list[dict]:
    path = _get_saved_areas_path()
    with _SAVED_AREAS_LOCK:
        if not os.path.exists(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except Exception as exc:
            ertekelo.dbg(f"FIGYELEM: mentett_teruletek.json olvasási hiba: {exc}")
        return []


def _write_saved_areas_unlocked(areas: list[dict]) -> None:
    path = _get_saved_areas_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(areas, f, ensure_ascii=False, indent=2)


def upsert_saved_area(name: str, polygon: list, sim_delta: dict | None = None) -> tuple[list[dict], dict]:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("A terület neve nem lehet üres.")
    if not isinstance(polygon, list) or len(polygon) < 3:
        raise ValueError("Legalább 3 sarokpont szükséges a mentéshez.")

    clean_poly = [[round(float(pt[0]), 6), round(float(pt[1]), 6)] for pt in polygon]
    sd = sim_delta if isinstance(sim_delta, dict) else {}
    clean_sim = {
        "dTT": float(sd.get("dTT", 0) or 0),
        "dTr": float(sd.get("dTr", 0) or 0),
        "dSt": float(sd.get("dSt", 0) or 0),
        "dRt": float(sd.get("dRt", 0) or 0),
        "dWS": float(sd.get("dWS", 0) or 0),
    }

    with _SAVED_AREAS_LOCK:
        path = _get_saved_areas_path()
        areas = []
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, list):
                    areas = loaded
            except Exception:
                areas = []

        existing = None
        for item in areas:
            if str(item.get("name", "")).strip().lower() == clean_name.lower():
                existing = item
                break

        now_str = time.strftime("%Y-%m-%d %H:%M")
        if existing is not None:
            existing["name"] = clean_name
            existing["polygon"] = clean_poly
            existing["sim_delta"] = clean_sim
            existing["updated_at"] = now_str
            saved_item = existing
        else:
            saved_item = {
                "id": f"area_{int(time.time() * 1000)}",
                "name": clean_name,
                "polygon": clean_poly,
                "sim_delta": clean_sim,
                "updated_at": now_str,
            }
            areas.append(saved_item)

        _write_saved_areas_unlocked(areas)
        ertekelo.dbg(f"Terület mentve: '{clean_name}' ({len(clean_poly)} pont) -> {path}")
        return areas, saved_item


def delete_saved_area(area_id: str) -> list[dict]:
    target_id = str(area_id or "").strip()
    with _SAVED_AREAS_LOCK:
        path = _get_saved_areas_path()
        areas = []
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, list):
                    areas = loaded
            except Exception:
                areas = []
        areas = [a for a in areas if str(a.get("id", "")) != target_id]
        _write_saved_areas_unlocked(areas)
        return areas


# ==============================================================================
# 2. WEBES FELÜLET (HTML / CSS / JS) GENERÁLÁSA
# ==============================================================================
def build_html_document() -> str:
    boundary_geojson = ertekelo.get_boundary_geojson()
    grid_data = ertekelo.get_grid_data()
    cells_copy = grid_data["cells"]
    grid_meta = grid_data["meta"]

    grid_json = json.dumps(cells_copy, ensure_ascii=False)
    meta_json = json.dumps(grid_meta, ensure_ascii=False)
    boundary_json = json.dumps(boundary_geojson, ensure_ascii=False)
    saved_areas_json = json.dumps(load_saved_areas(), ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="hu">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Budapest – Tömegközlekedési és Walk Score értékelő</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  html, body {{ height: 100%; margin: 0; padding: 0; }}
  body {{
    font-family: Arial, sans-serif;
    background: #f3f4f6;
    color: #111827;
    overflow: hidden;
  }}

  /* ================= FŐMENÜ ================= */
  #main-menu {{
    height: 100%;
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: center;
    background: linear-gradient(135deg, #eff6ff 0%, #f8fafc 50%, #ecfdf5 100%);
    padding: 24px;
    box-sizing: border-box;
    overflow-y: auto;
  }}
  .menu-container {{
    max-width: 860px;
    width: 100%;
    background: #ffffff;
    border: 1px solid #e2e8f0;
    border-radius: 16px;
    padding: 32px 36px;
    box-shadow: 0 12px 32px rgba(15, 23, 42, 0.08);
  }}
  .menu-title {{
    margin: 0 0 8px 0;
    font-size: 24px;
    color: #0f172a;
    text-align: center;
  }}
  .menu-subtitle {{
    margin: 0 0 28px 0;
    font-size: 14px;
    color: #475569;
    text-align: center;
    line-height: 1.5;
  }}
  .menu-cards {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 20px;
  }}
  .menu-card {{
    background: #f8fafc;
    border: 2px solid #e2e8f0;
    border-radius: 12px;
    padding: 24px 22px;
    cursor: pointer;
    transition: all 0.18s ease;
    display: flex;
    flex-direction: column;
    gap: 10px;
    text-align: left;
  }}
  .menu-card:hover {{
    border-color: #2563eb;
    background: #ffffff;
    transform: translateY(-2px);
    box-shadow: 0 8px 20px rgba(37, 99, 235, 0.12);
  }}
  .menu-card.grid-card:hover {{
    border-color: #16a34a;
    box-shadow: 0 8px 20px rgba(22, 163, 74, 0.12);
  }}
  .menu-icon {{
    font-size: 30px;
    line-height: 1;
  }}
  .menu-card h2 {{
    margin: 0;
    font-size: 18px;
    color: #0f172a;
  }}
  .menu-card p {{
    margin: 0;
    font-size: 13px;
    color: #475569;
    line-height: 1.5;
  }}
  .menu-card ul {{
    margin: 4px 0 6px 0;
    padding-left: 18px;
    font-size: 12.5px;
    color: #334155;
    line-height: 1.55;
  }}
  .menu-cta {{
    margin-top: auto;
    display: inline-block;
    align-self: flex-start;
    padding: 7px 14px;
    border-radius: 6px;
    font-size: 13px;
    font-weight: bold;
    color: #fff;
    background: #2563eb;
  }}
  .menu-card.grid-card .menu-cta {{
    background: #16a34a;
  }}

  /* ================= FŐ ALKALMAZÁS ================= */
  #app-shell {{
    height: 100%;
    padding: 8px 10px;
    box-sizing: border-box;
    display: none;
    flex-direction: column;
    gap: 8px;
    overflow: hidden;
  }}
  .toolbar {{
    background: #ffffff;
    padding: 7px 12px;
    border: 1px solid #d1d5db;
    border-radius: 8px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    font-size: 12.5px;
    flex-shrink: 0;
  }}
  .ctrl-group {{
    display: flex; align-items: center; gap: 5px;
    background: #f8fafc; padding: 3px 7px; border-radius: 6px; border: 1px solid #e2e8f0;
  }}
  .ctrl-group input, .ctrl-group select {{
    padding: 3px 5px; border: 1px solid #cbd5e1; border-radius: 4px;
    font-size: 12px; font-family: monospace; background: #fff;
  }}
  .progress-wrap {{
    background: #ffffff; padding: 7px 12px; border: 1px solid #d1d5db;
    border-radius: 8px; display: none; flex-shrink: 0;
  }}
  .progress-track {{
    width: 100%; height: 10px; background: #e5e7eb; border-radius: 5px; overflow: hidden; margin-bottom: 4px;
  }}
  .progress-fill {{
    height: 100%; width: 0%; background: linear-gradient(90deg, #2563eb, #16a34a);
    transition: width 0.2s ease;
  }}
  .progress-text {{ font-size: 12px; color: #1f2937; font-weight: 600; }}
  .legend-bar {{
    display: flex; align-items: center; gap: 6px; font-size: 11px; margin-left: auto;
  }}
  .legend-scale {{ display: flex; flex-direction: column; align-items: stretch; gap: 2px; }}
  .legend-grad {{
    width: 145px; height: 10px; border-radius: 4px;
    background: linear-gradient(
      90deg,
      #99000d 0%,
      #ef3b2c 25%,
      #fd8d3c 40%,
      #fee08b 50%,
      #a6d96a 65%,
      #1a9850 80%,
      #005a32 100%
    );
    border: 1px solid #cbd5e1;
  }}
  .legend-ticks {{
    display: flex; justify-content: space-between; font-size: 10px; color: #4b5563; font-family: monospace;
  }}
  button.primary-btn {{
    padding: 5px 12px; border: none; background: #16a34a; color: #fff;
    border-radius: 5px; cursor: pointer; font-size: 12.5px; font-weight: bold;
  }}
  button.primary-btn:hover {{ background: #15803d; }}
  button.primary-btn:disabled {{ background: #9ca3af; cursor: wait; }}
  button.blue-btn {{
    padding: 5px 12px; border: none; background: #2563eb; color: #fff;
    border-radius: 5px; cursor: pointer; font-size: 12.5px; font-weight: bold;
  }}
  button.blue-btn:hover {{ background: #1d4ed8; }}
  button.blue-btn:disabled {{ background: #9ca3af; cursor: wait; }}
  button.danger-btn {{
    padding: 5px 11px; border: none; background: #dc2626; color: #fff;
    border-radius: 5px; cursor: pointer; font-size: 12px; font-weight: bold;
  }}
  button.danger-btn:hover {{ background: #b91c1c; }}
  button.sec-btn {{
    padding: 4px 9px; border: 1px solid #cbd5e1; background: #f1f5f9; color: #0f172a;
    border-radius: 5px; cursor: pointer; font-size: 12px; font-weight: 600;
  }}
  button.sec-btn:hover {{ background: #e2e8f0; }}
  button.sec-btn.active {{ background: #fee2e2; border-color: #ef4444; color: #991b1b; }}

  .grid-layout {{
    flex: 1;
    min-height: 0;
    display: grid;
    grid-template-columns: 1fr 400px;
    gap: 10px;
    align-items: stretch;
  }}
  .map-wrap {{
    height: 100%;
    min-height: 460px;
    border-radius: 8px;
    overflow: hidden;
    border: 1px solid #d1d5db;
    background: #e5e7eb;
  }}
  #map {{ height: 100%; width: 100%; }}

  .right-panel {{
    height: 100%;
    min-height: 0;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding-right: 2px;
  }}
  .panel-box {{
    background: #ffffff;
    border: 1px solid #d1d5db;
    border-radius: 8px;
    padding: 8px 11px;
    font-size: 12px;
    flex-shrink: 0;
  }}
  .hover-panel {{
    background: #f8fafc;
    border: 1px solid #cbd5e1;
    border-radius: 8px;
    padding: 8px 11px;
    font-size: 12px;
    line-height: 1.4;
    min-height: 36px;
    flex-shrink: 0;
  }}
  details.panel-box > summary {{
    cursor: pointer;
    font-weight: bold;
    font-size: 13px;
    color: #111827;
    list-style: none;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }}
  details.panel-box > summary::-webkit-details-marker {{ display: none; }}
  details.panel-box > summary::after {{
    content: '▾';
    font-size: 12px;
    color: #6b7280;
    margin-left: 8px;
  }}
  details.panel-box:not([open]) > summary::after {{
    content: '▸';
  }}
  .layer-body {{ margin-top: 8px; }}
  .layer-sec-title {{
    font-size: 10.5px; font-weight: bold; color: #4b5563; text-transform: uppercase;
    margin: 7px 0 3px 0; padding-top: 5px; border-top: 1px solid #e5e7eb;
  }}
  .l-row {{ display: flex; align-items: center; justify-content: space-between; margin: 3px 0; gap: 6px; font-size: 12px; }}
  .l-row label {{ display: flex; align-items: center; gap: 6px; cursor: pointer; }}
  .dot {{ width: 9px; height: 9px; border-radius: 50%; display: inline-block; flex-shrink: 0; border: 1px solid rgba(15,23,42,0.28); box-sizing: border-box; }}
  .stop-sq-legend {{
    width: 10px; height: 10px; display: inline-block; flex-shrink: 0;
    background: #1f2937; border: 1.5px solid #ffffff; box-shadow: 0 0 0 1.2px #1f2937;
    border-radius: 2px; box-sizing: border-box;
  }}
  .stop-dm-legend {{
    width: 9px; height: 9px; display: inline-block; flex-shrink: 0;
    background: #1d4ed8; border: 1.5px solid #ffffff; box-shadow: 0 0 0 1.2px #1e3a8a;
    transform: rotate(45deg); margin: 0 2px; box-sizing: border-box;
  }}
  .poi-legend-grid {{
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
    gap: 3px 8px;
    margin-top: 3px;
  }}
  .poi-legend-grid .l-row {{
    margin: 0;
    font-size: 10.8px;
    gap: 4px;
    min-width: 0;
    align-items: center;
  }}
  .poi-legend-grid .l-row:last-child:nth-child(odd) {{
    grid-column: 1 / -1;
  }}
  .poi-legend-grid .l-row label {{
    display: flex;
    align-items: center;
    gap: 4px;
    min-width: 0;
    flex: 1 1 auto;
    line-height: 1.15;
  }}
  .poi-legend-grid .poi-lbl-txt {{
    min-width: 0;
    overflow-wrap: break-word;
    word-break: normal;
  }}
  .poi-legend-grid .poi-cnt {{
    flex-shrink: 0;
    font-family: monospace;
    font-size: 10.5px;
    color: #374151;
  }}
  .mode-summary-box {{
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 6px;
    padding: 5px 7px;
    margin-bottom: 7px;
  }}
  .mode-summary-title {{
    font-size: 10px;
    font-weight: bold;
    color: #475569;
    text-transform: uppercase;
    margin-bottom: 4px;
  }}
  .mode-pills {{
    display: flex;
    flex-wrap: wrap;
    gap: 4px;
  }}
  .mode-pill {{
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 7px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    color: #ffffff;
    line-height: 1.3;
  }}
  .swatch-magenta {{
    width: 11px; height: 11px; border-radius: 2px; display: inline-block;
    background: #ff00e6; border: 1px solid #700066; flex-shrink: 0;
  }}

  .norm-item {{
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 6px;
    padding: 6px 8px;
    margin-bottom: 6px;
  }}
  .norm-head {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 4px;
    font-size: 11.5px;
  }}
  .norm-title {{ font-weight: bold; color: #1e293b; }}
  .norm-range-badge {{
    font-family: monospace;
    font-size: 11px;
    color: #2563eb;
    font-weight: bold;
  }}
  .link-btn {{
    padding: 2px 6px;
    border: 1px solid #cbd5e1;
    background: #ffffff;
    color: #475569;
    border-radius: 4px;
    cursor: pointer;
    font-size: 10.5px;
    font-weight: 600;
  }}
  .link-btn:hover {{ background: #e2e8f0; }}
  .link-btn.linked {{
    background: #dbeafe;
    border-color: #2563eb;
    color: #1d4ed8;
  }}
  .norm-slider-row {{
    display: grid;
    grid-template-columns: 46px 1fr 38px;
    align-items: center;
    gap: 5px;
    font-size: 11px;
    margin: 2px 0;
  }}
  .norm-slider-row span.sl-lbl {{ color: #64748b; font-size: 10.5px; }}
  .norm-slider-row span.sl-val {{ font-family: monospace; text-align: right; color: #0f172a; font-weight: 600; }}
  .norm-slider-row input[type="range"] {{ width: 100%; margin: 0; }}

  .scenario-strip {{
    display: grid; grid-template-columns: repeat(3, 1fr); gap: 5px;
    margin-bottom: 6px; padding-bottom: 6px; border-bottom: 1px solid #e5e7eb;
  }}
  .sc-box {{
    background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 6px;
    padding: 5px 4px; text-align: center;
  }}
  .sc-box.active {{
    border-color: #2563eb; background: #eff6ff; box-shadow: 0 0 0 1px #2563eb;
  }}
  .sc-lbl {{ font-size: 10px; color: #475569; font-weight: bold; }}
  .sc-val {{ font-size: 15px; font-weight: bold; color: #0f172a; margin-top: 2px; }}
  .top-indicators {{
    display: grid; grid-template-columns: repeat(5, 1fr); gap: 4px;
    margin-bottom: 7px; padding-bottom: 7px; border-bottom: 1.5px solid #e5e7eb;
  }}
  .ind-cell {{
    background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px;
    padding: 5px 2px; text-align: center;
  }}
  .ind-cell.weak {{
    background: #fef2f2; border-color: #ef4444; box-shadow: inset 0 0 0 1px rgba(239,68,68,0.2);
  }}
  .ind-cell.weak .ind-norm {{ color: #b91c1c; font-weight: bold; }}
  .sim-box {{
    margin-top: 8px; padding: 7px 8px; background: #f8fafc;
    border: 1px solid #cbd5e1; border-radius: 6px;
  }}
  .sim-grid {{
    display: grid; grid-template-columns: repeat(5, 1fr); gap: 4px; margin: 5px 0 6px 0;
  }}
  .sim-field {{ display: flex; flex-direction: column; align-items: stretch; gap: 2px; }}
  .sim-field label {{ font-size: 9.5px; color: #475569; text-align: center; font-weight: bold; }}
  .saved-area-row {{
    display: flex; align-items: center; justify-content: space-between; gap: 5px;
    padding: 4px 6px; margin-bottom: 4px; background: #f8fafc;
    border: 1px solid #e2e8f0; border-radius: 5px; font-size: 11.5px;
  }}
  .saved-area-row.active {{
    background: #eff6ff; border-color: #2563eb;
  }}
  .saved-area-name {{
    flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    cursor: pointer; font-weight: 600; color: #0f172a;
  }}
  .saved-area-name:hover {{ color: #2563eb; text-decoration: underline; }}
  .saved-area-meta {{
    font-size: 10px; color: #64748b; font-family: monospace; flex-shrink: 0;
  }}
  .sim-field input {{
    width: 100%; box-sizing: border-box; padding: 3px 2px; text-align: center;
    border: 1px solid #cbd5e1; border-radius: 4px; font-family: monospace; font-size: 11.5px; background: #fff;
  }}
  .ind-lbl {{ font-size: 9.5px; color: #64748b; text-transform: uppercase; }}
  .ind-val {{ font-size: 11.5px; font-weight: bold; color: #0f172a; margin-top: 2px; }}
  .ind-norm {{ font-size: 10px; color: #2563eb; font-family: monospace; margin-top: 1px; }}
  .panel-box h3 {{ margin: 0 0 5px 0; font-size: 13px; border-bottom: 1px solid #e5e7eb; padding-bottom: 4px; }}
  .kpi-row {{ display: flex; justify-content: space-between; padding: 2.5px 0; border-bottom: 1px dashed #e5e7eb; gap: 8px; font-size: 11.8px; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 6px; margin-bottom: 8px; font-size: 11px; }}
  th, td {{ border-bottom: 1px solid #e5e7eb; padding: 3px 3px; text-align: left; }}
  th {{ color: #4b5563; }}
  .mode-group {{ margin-top: 10px; border-top: 1px solid #e5e7eb; padding-top: 8px; }}
  .mode-title {{ font-weight: bold; font-size: 12px; color: #374151; margin-bottom: 5px; display: flex; justify-content: space-between; }}
  .route-chips {{ display: flex; flex-wrap: wrap; gap: 4px; }}
  .route-chip {{
    background: #eff6ff; color: #1e3a8a; border: 1px solid #bfdbfe;
    border-radius: 4px; padding: 2px 7px; font-size: 11.5px; font-weight: bold;
    cursor: pointer; transition: all 0.15s ease;
  }}
  .route-chip:hover {{ background: #dbeafe; border-color: #60a5fa; }}
  .route-chip.active {{
    background: #facc15; color: #111827; border-color: #ca8a04;
    box-shadow: 0 0 0 2px rgba(250, 204, 21, 0.5);
  }}
  .clear-flash-btn {{
    background: #e5e7eb; color: #111827; font-size: 11px; padding: 3px 8px;
    border-radius: 4px; margin-left: auto; font-weight: normal; cursor: pointer; border: none;
  }}
  @keyframes flashPulse {{
    0% {{ transform: scale(1); }}
    50% {{ transform: scale(1.45); }}
    100% {{ transform: scale(1); }}
  }}
  .flash-marker {{ animation: flashPulse 0.65s ease-in-out 4; }}

  @media (max-width: 960px) {{
    body {{ overflow: auto; height: auto; }}
    .menu-cards {{ grid-template-columns: 1fr; }}
    .grid-layout {{ grid-template-columns: 1fr; }}
    .map-wrap {{ height: 65vh; }}
    .right-panel {{ height: auto; overflow: visible; }}
  }}
</style>
</head>
<body>

<!-- ==================== FŐMENÜ ==================== -->
<div id="main-menu">
  <div class="menu-container">
    <h1 class="menu-title">Lakóterületi ellátottság értékelése – Budapest</h1>
    <p class="menu-subtitle">
      Válaszd ki a vizsgálati módot! A két nézet között a felső eszköztár <strong>← Főmenü</strong> gombjával bármikor szabadon válthatsz.
    </p>
    <div class="menu-cards">
      <div class="menu-card" onclick="enterMode('single')">
        <div class="menu-icon">📍</div>
        <h2>Egypontos értékelés (1 pont)</h2>
        <p>Egyetlen kiválasztott budapesti helyszín részletes, azonnali vizsgálata térképes kijelöléssel vagy koordináta alapján.</p>
        <ul>
          <li>Kattintás a térképen vagy koordináta megadása</li>
          <li>5 indikátor, normalizált értékek és 3 TOPSIS forgatókönyv</li>
          <li>Elérhető megállók, egyedi viszonylatok kiemelése és Walk Score szolgáltatási célpontok</li>
        </ul>
        <span class="menu-cta">Egypontos mód megnyitása →</span>
      </div>

      <div class="menu-card grid-card" onclick="enterMode('grid')">
        <div class="menu-icon">🗺️</div>
        <h2>Rácsalapú értékelés (több pont / hőtérkép)</h2>
        <p>Teljes Budapest lefedése választható felbontású négyzetráccsal, többmagos számítással és rétegalapú hőtérképpel.</p>
        <ul>
          <li>Szabadon választható cellaméret (pl. 100 m, 250 m, 1000 m)</li>
          <li>Teljes rács-gyorsítótár az azonnali újratöltéshez</li>
          <li>3 TOPSIS forgatókönyv, 5 indikátor-réteg és élő normalizálási csúszkák</li>
        </ul>
        <span class="menu-cta">Rácsalapú mód megnyitása →</span>
      </div>
    </div>
  </div>
</div>

<!-- ==================== FŐ ALKALMAZÁS ==================== -->
<div id="app-shell">
  <div class="toolbar">
    <button type="button" class="sec-btn" onclick="returnToMenu()">← Főmenü</button>

    <!-- EGYPONTOS MÓD VEZÉRLŐI -->
    <div class="ctrl-group single-only" style="display:none;">
      <span><strong>Vizsgált pont:</strong></span>
      <input type="number" id="sp-lat-input" value="47.469400" step="0.0001" style="width:82px;">
      <input type="number" id="sp-lon-input" value="19.061600" step="0.0001" style="width:82px;">
      <button type="button" class="blue-btn" id="btn-eval-point" onclick="evaluateCurrentSinglePoint()">Pont értékelése</button>
    </div>

    <!-- RÁCS MÓD VEZÉRLŐI -->
    <div class="ctrl-group grid-only">
      <label for="cell-size-input"><strong>Cellaméret (m):</strong></label>
      <input type="number" id="cell-size-input" value="{int(grid_meta['cell_size_m'])}" min="1" max="10000" step="1" style="width:66px;">
    </div>

    <!-- KÖZÖS KÖZPONT / CÉLPONT -->
    <div class="ctrl-group">
      <span><strong>Központ:</strong></span>
      <input type="number" id="center-lat-input" value="{grid_meta['dest_lat']}" step="0.0001" style="width:80px;">
      <input type="number" id="center-lon-input" value="{grid_meta['dest_lon']}" step="0.0001" style="width:80px;">
      <button type="button" class="sec-btn" id="btn-pick-center" onclick="togglePickCenterMode()">Térképen</button>
      <button type="button" class="sec-btn" onclick="resetDeakCenter()">Deák tér</button>
    </div>

    <!-- BKK OPCIÓK -->
    <div class="ctrl-group">
      <label><input type="checkbox" id="cb-calc-bkk" checked> <strong>BKK menetidő</strong></label>
      <select id="bkk-dep-select" title="Indulási időpontok száma">
        <option value="1">1 időpont (09:00)</option>
        <option value="3" selected>3 időpont (08:30, 09:00, 09:30)</option>
      </select>
    </div>

    <!-- RÁCS INDÍTÁS + GYORSÍTÓTÁR -->
    <div class="ctrl-group grid-only">
      <label title="Ha be van pipálva, az azonos paraméterekkel már kiszámolt rácsot azonnal betölti lemezről"><input type="checkbox" id="cb-use-grid-cache" checked> Gyorsítótár</label>
    </div>
    <button type="button" class="primary-btn grid-only" id="btn-calc-grid" onclick="startGridCalculation()">Számolás indítása</button>
    <button type="button" class="danger-btn grid-only" id="btn-stop-grid" onclick="stopGridCalculation()" style="display:none;">Leállítás</button>
    <button type="button" class="sec-btn grid-only" id="btn-area-draw" onclick="toggleAreaDrawMode()" title="Több cella (városrész) kijelölése poligonnal medián- és hatásvizsgálathoz">⬠ Terület kijelölése</button>
    <button type="button" class="blue-btn grid-only" id="btn-area-finish" onclick="finishAreaPolygon()" style="display:none;">✓ Lezárás</button>
    <button type="button" class="sec-btn grid-only" onclick="clearCellSelection()">Csak rács</button>
    <button type="button" class="sec-btn" onclick="fitCityBounds()" title="Budapest teljes közigazgatási területének képernyőre igazítása">Teljes város</button>
    <button type="button" class="sec-btn single-only" style="display:none;" onclick="clearSinglePointSelection()">Törlés</button>

    <div class="legend-bar grid-only">
      <strong id="legend-title">TOPSIS</strong>
      <div class="legend-scale">
        <div class="legend-grad" id="legend-grad"></div>
        <div class="legend-ticks" id="legend-ticks">
          <span>0.0</span><span>0.3</span><span>0.5</span><span>0.7</span><span>1.0</span>
        </div>
      </div>
    </div>
  </div>

  <div class="progress-wrap" id="progress-wrap">
    <div class="progress-track"><div class="progress-fill" id="progress-fill"></div></div>
    <div class="progress-text" id="progress-text">Indítás...</div>
  </div>

  <div class="grid-layout">
    <div class="map-wrap">
      <div id="map"></div>
    </div>

    <div class="right-panel">
      <div class="hover-panel" id="hover-info">
        Állítsd be fent a paramétereket, vagy kattints a térképre!
      </div>

      <details class="panel-box" open>
        <summary><span>Megjelenített rétegek és szűrők</span></summary>
        <div class="layer-body">
          <div id="basemap-section" style="margin-bottom:6px; padding-bottom:6px; border-bottom:1px solid #e5e7eb;">
            <div class="l-row" style="margin-top:0;">
              <label for="basemap-select"><strong>Alaptérkép:</strong></label>
              <select id="basemap-select" style="flex:1; max-width:255px; padding:3px 5px; font-size:11.5px; border:1px solid #cbd5e1; border-radius:4px; background:#fff;">
                <option value="esri_street" selected>Esri Utcatérkép (alap, nevekkel)</option>
                <option value="osm_std">OpenStreetMap (részletes, nevekkel)</option>
                <option value="carto_light">Világos térkép – Positron (nevekkel)</option>
                <option value="carto_light_nolabels">Világos térkép – Positron (nevek nélkül)</option>
                <option value="carto_voyager">Színes térkép – Voyager (nevekkel)</option>
                <option value="carto_voyager_nolabels">Színes térkép – Voyager (nevek nélkül)</option>
                <option value="esri_sat">Műholdkép – Esri (nevek nélkül)</option>
                <option value="esri_hybrid">Műholdkép + feliratok (hibrid)</option>
                <option value="carto_dark">Sötét térkép (nevekkel)</option>
                <option value="carto_dark_nolabels">Sötét térkép (nevek nélkül)</option>
              </select>
            </div>
            <div class="l-row" style="margin-bottom:0;">
              <label title="Áttetsző utca- és városrész-feliratok megjelenítése a rács/hőtérkép felett"><input type="checkbox" id="cb-top-labels"> Feliratok megjelenítése a rács felett</label>
            </div>
          </div>

          <div id="grid-layers-section">
            <div class="l-row">
              <label><input type="checkbox" id="cb-grid" checked> <strong>Rács mutatása</strong></label>
              <span id="grid-count-lbl">({len(cells_copy)})</span>
            </div>
            <div class="l-row">
              <label><input type="checkbox" id="cb-highlight-noroute"> <span class="swatch-magenta"></span> Hiányzó / csak gyalogos BKK út</label>
              <span id="noroute-count-lbl">({grid_meta.get('bkk_no_route_count', 0)})</span>
            </div>
            <div class="l-row" style="padding-left:18px;">
              <label><input type="checkbox" id="cb-only-noroute"> Csak ezek megjelenítése (többi elrejtése)</label>
            </div>
            <div class="l-row">
              <label><input type="checkbox" id="cb-grid-borders" checked> Automatikus cellaszegély</label>
            </div>
            <div class="l-row" style="margin-top:4px;">
              <label for="opacity-slider" style="font-size:11.5px; color:#4b5563;">Átlátszóság:</label>
              <input type="range" id="opacity-slider" min="0.15" max="0.90" step="0.05" value="0.58" style="width:140px;">
              <span id="opacity-val" style="font-family:monospace; font-size:11.5px;">58%</span>
            </div>

            <div class="layer-sec-title">TOPSIS forgatókönyvek (C<sub>i</sub>)</div>
            <div class="l-row"><label><input type="radio" name="grid-metric" value="topsis_semleges" checked> Semleges (0.2 / 0.2 / 0.2 / 0.2 / 0.2)</label></div>
            <div class="l-row"><label><input type="radio" name="grid-metric" value="topsis_poi"> Walk Score orientált (WS: 0.4)</label></div>
            <div class="l-row"><label><input type="radio" name="grid-metric" value="topsis_varoskozpont"> Városközpont-orientált (TT: 0.3)</label></div>
            <div class="l-row"><label><input type="radio" name="grid-metric" value="diff_ws_vk"> Különbségtérkép: ΔC<sub>i</sub> (WS − Központ)</label></div>

            <div class="layer-sec-title">Normalizált indikátorok (r<sub>ij</sub>, 0–1)</div>
            <div class="l-row"><label><input type="radio" name="grid-metric" value="norm_tt"> <span id="lbl-norm_tt">Utazási idő (15–45 perc)</span></label></div>
            <div class="l-row"><label><input type="radio" name="grid-metric" value="norm_transf"> <span id="lbl-norm_transf">Átszállások száma (0–3 db)</span></label></div>
            <div class="l-row"><label><input type="radio" name="grid-metric" value="norm_stops"> <span id="lbl-norm_stops">Elérhető megállók (2–12 db)</span></label></div>
            <div class="l-row"><label><input type="radio" name="grid-metric" value="norm_routes"> <span id="lbl-norm_routes">Elérhető viszonylatok (4–15 db)</span></label></div>
            <div class="l-row"><label><input type="radio" name="grid-metric" value="norm_ws"> <span id="lbl-norm_ws">Walk Score (0–100)</span></label></div>

          </div>

          <div id="detail-layers-box" style="display:none; margin-top:4px; border-top:1px solid #e5e7eb; padding-top:4px;">
            <div class="layer-sec-title" id="detail-layers-title" style="border-top:none; margin-top:0; padding-top:0;">Közösségi közlekedési megállók</div>
            <div class="l-row">
              <label><input type="checkbox" class="st-cb" data-st="walk_5m_no_fast" checked> <span class="stop-sq-legend"></span> Busz, trolibusz, villamos (≤ 5 perc)</label>
              <span id="c-walk_5m_no_fast"></span>
            </div>
            <div class="l-row">
              <label><input type="checkbox" class="st-cb" data-st="walk_10m_fast" checked> <span class="stop-dm-legend"></span> Metró, HÉV, vasút (≤ 10 perc)</label>
              <span id="c-walk_10m_fast"></span>
            </div>
            <div class="layer-sec-title" style="margin-top:5px; padding-top:4px;">Szolgáltatási célpontok (Walk Score)</div>
            <div id="poi-layers-container" class="poi-legend-grid"></div>
          </div>
        </div>
      </details>

      <details class="panel-box grid-only" id="saved-areas-details">
        <summary><span>Mentett városrészek <span id="saved-areas-cnt" style="font-weight:normal; color:#6b7280;">(0)</span></span></summary>
        <div class="layer-body">
          <div id="saved-areas-list"></div>
        </div>
      </details>

      <details class="panel-box" id="norm-settings-details">
        <summary><span>Normalizálási paraméterek (L<sub>j</sub>, U<sub>j</sub>)</span></summary>
        <div class="layer-body">
          <div style="font-size:11px; color:#4b5563; margin-bottom:7px; line-height:1.35;">
            A csúszkákkal élőben, újraszámolás nélkül állíthatod a határokat. A <strong>🔗 Fix sáv</strong> gomb bekapcsolva tartja a két határ közötti különbséget.
          </div>
          <div id="norm-sliders-container"></div>
          <div style="display:flex; justify-content:flex-end; margin-top:6px;">
            <button type="button" class="sec-btn" onclick="resetNormParams()">Alapértékek visszaállítása</button>
          </div>
        </div>
      </details>

      <div class="panel-box" id="summary-card"></div>
    </div>
  </div>
</div>

<script>
let GRID_CELLS = {grid_json};
let GRID_META = {meta_json};
const BOUNDARY_GEOJSON = {boundary_json};

let appMode = 'menu'; // 'menu' | 'single' | 'grid'
let selectedCellId = null;
let selectedCellDetails = null;
let hoveredCellId = null;
let areaDrawMode = false;
let areaVertices = [];
let SAVED_AREAS = {saved_areas_json};
let selectedAreaPoly = null;
let selectedAreaIndices = [];
let selectedAreaName = '';
let areaSimDelta = {{ dTT: 0, dTr: 0, dSt: 0, dRt: 0, dWS: 0 }};
let activeRouteKey = null;
let markerEntries = [];
let pickCenterMode = false;
let pollTimer = null;
let activeMetric = 'topsis_semleges';
let highlightNoRoute = false;
let onlyNoRoute = false;
let autoBorders = true;
let gridFillOpacity = 0.58;
let gridVisible = true;
let normDebounceTimer = null;
let suppressNextMapClick = false;
let mapInitialized = false;

// ==============================================================================
// FŐMENÜ ÉS MÓDVÁLTÁS
// ==============================================================================
function enterMode(mode) {{
  appMode = mode;
  document.getElementById('main-menu').style.display = 'none';
  document.getElementById('app-shell').style.display = 'flex';

  const isSingle = (mode === 'single');
  document.querySelectorAll('.single-only').forEach(el => {{
    el.style.display = isSingle ? '' : 'none';
  }});
  document.querySelectorAll('.grid-only').forEach(el => {{
    el.style.display = isSingle ? 'none' : '';
  }});
  const stopBtnEl = document.getElementById('btn-stop-grid');
  if (stopBtnEl) stopBtnEl.style.display = 'none';
  const finBtnEl = document.getElementById('btn-area-finish');
  if (finBtnEl) finBtnEl.style.display = 'none';
  document.getElementById('grid-layers-section').style.display = isSingle ? 'none' : 'block';
  document.getElementById('detail-layers-box').style.borderTop = isSingle ? 'none' : '1px solid #e5e7eb';
  document.getElementById('detail-layers-box').style.paddingTop = isSingle ? '0' : '6px';
  document.getElementById('progress-wrap').style.display = 'none';

  // Egypontos módban alapból 3 időpont (gyors 1 pontnál), rácsnál alapból 1 időpont
  document.getElementById('bkk-dep-select').value = '3';

  clearFlash();
  stopsLayerGroup.clearLayers();
  poiLayerGroup.clearLayers();
  centerMarkerGroup.clearLayers();
  markerEntries = [];
  selectedCellId = null;
  selectedCellDetails = null;
  hoveredCellId = null;
  setSelectedCellOutline(null);
  setHoverCellOutline(null);
  document.getElementById('detail-layers-box').style.display = 'none';
  document.getElementById('poi-layers-container').innerHTML = '';

  if (isSingle) {{
    gridVisible = false;
    gridCanvasLayer.redraw();
    document.getElementById('hover-info').innerHTML =
      '<strong>Egypontos mód:</strong> kattints bárhová a térképen (vagy add meg fent a koordinátát), és azonnal kiértékeljük a pontot!';
    renderSingleDefaultSummary();
  }} else {{
    gridVisible = document.getElementById('cb-grid').checked;
    if (GRID_CELLS.length > 0) {{
      drawGridPolygons();
    }} else {{
      gridCanvasLayer.redraw();
    }}
    document.getElementById('hover-info').innerHTML =
      'Állítsd be fent a cellaméretet és a városközpontot, majd kattints a <strong>Számolás indítása</strong> gombra.';
    renderDefaultSummary();
  }}

  setTimeout(() => {{
    map.invalidateSize();
    if (!mapInitialized) {{
      map.setView([GRID_META.dest_lat, GRID_META.dest_lon], 11);
      mapInitialized = true;
    }}
    gridCanvasLayer.redraw();
  }}, 40);
}}

function returnToMenu() {{
  togglePickCenterMode(false);
  if (typeof clearAreaSelectionOnly === 'function') clearAreaSelectionOnly();
  appMode = 'menu';
  document.getElementById('app-shell').style.display = 'none';
  document.getElementById('main-menu').style.display = 'flex';
}}

// ==============================================================================
// NORMALIZÁLÁSI PARAMÉTEREK ÉS KLIENSOLDALI TOPSIS
// ==============================================================================
const DEFAULT_NORM_CONFIG = {{
  tt:     {{ type: 'cost',    L: 15, U: 45,  min: 0, max: 90,  step: 1,   unit: 'perc', title: 'Utazási idő',           lLbl: 'L (1 p.)', uLbl: 'U (0 p.)' }},
  transf: {{ type: 'cost',    L: 0,  U: 3,   min: 0, max: 6,   step: 0.5, unit: 'db',   title: 'Átszállások száma',     lLbl: 'L (1 p.)', uLbl: 'U (0 p.)' }},
  stops:  {{ type: 'benefit', L: 2,  U: 12,  min: 0, max: 30,  step: 1,   unit: 'db',   title: 'Elérhető megállók',     lLbl: 'L (0 p.)', uLbl: 'U (1 p.)' }},
  routes: {{ type: 'benefit', L: 4,  U: 15,  min: 0, max: 35,  step: 1,   unit: 'db',   title: 'Elérhető viszonylatok', lLbl: 'L (0 p.)', uLbl: 'U (1 p.)' }},
  ws:     {{ type: 'benefit', L: 0,  U: 100, min: 0, max: 100, step: 1,   unit: '',     title: 'Walk Score',            lLbl: 'L (0 p.)', uLbl: 'U (1 p.)' }}
}};

const NORM_KEYS = ['tt', 'transf', 'stops', 'routes', 'ws'];
let normParams = {{}};
let normLinked = {{ tt: false, transf: false, stops: false, routes: false, ws: false }};

function initNormParams() {{
  NORM_KEYS.forEach(k => {{
    const d = DEFAULT_NORM_CONFIG[k];
    const metaB = (GRID_META && GRID_META.norm_bounds && GRID_META.norm_bounds[k]) ? GRID_META.norm_bounds[k] : null;
    normParams[k] = {{
      type: d.type,
      L: metaB ? Number(metaB.L) : d.L,
      U: metaB ? Number(metaB.U) : d.U
    }};
  }});
}}
initNormParams();

const SCENARIO_WEIGHTS = {{
  semleges:     {{ tt: 0.2, transf: 0.2, stops: 0.2, routes: 0.2, ws: 0.2 }},
  poi:          {{ tt: 0.2, transf: 0.1, stops: 0.1, routes: 0.2, ws: 0.4 }},
  varoskozpont: {{ tt: 0.3, transf: 0.2, stops: 0.1, routes: 0.2, ws: 0.2 }}
}};

const METRIC_META = {{
  topsis_semleges:     {{ label: 'TOPSIS – Semleges', short: 'TOPSIS (Seml.)' }},
  topsis_poi:          {{ label: 'TOPSIS – Walk Score orientált', short: 'TOPSIS (WS)' }},
  topsis_varoskozpont: {{ label: 'TOPSIS – Városközpont-orientált', short: 'TOPSIS (Közp.)' }},
  diff_ws_vk:          {{ label: 'Különbség: ΔC_i (WS − Központ)', short: 'ΔC_i (WS−Közp.)' }},
  norm_tt:             {{ label: 'Normalizált utazási idő', short: 'r(TT)' }},
  norm_transf:         {{ label: 'Normalizált átszállásszám', short: 'r(Átsz.)' }},
  norm_stops:          {{ label: 'Normalizált megállószám', short: 'r(Megálló)' }},
  norm_routes:         {{ label: 'Normalizált viszonylatszám', short: 'r(Visz.)' }},
  norm_ws:             {{ label: 'Normalizált Walk Score', short: 'r(WS)' }}
}};

function fmtNum(v) {{
  const n = Number(v);
  return Number.isInteger(n) ? String(n) : n.toFixed(1);
}}

function normalizeValJS(key, rawVal) {{
  if (rawVal === null || rawVal === undefined || isNaN(rawVal)) return 0.0;
  const p = normParams[key];
  const L = p.L;
  const U = p.U;
  const x = Number(rawVal);
  if (U <= L) {{
    return p.type === 'cost' ? (x <= L ? 1.0 : 0.0) : (x >= U ? 1.0 : 0.0);
  }}
  if (p.type === 'cost') {{
    if (x <= L) return 1.0;
    if (x >= U) return 0.0;
    return (U - x) / (U - L);
  }} else {{
    if (x <= L) return 0.0;
    if (x >= U) return 1.0;
    return (x - L) / (U - L);
  }}
}}

function computeNormAndTopsisJS(tt, transf, stops, routes, ws) {{
  const norm = {{
    tt:     normalizeValJS('tt', tt),
    transf: normalizeValJS('transf', transf),
    stops:  normalizeValJS('stops', stops),
    routes: normalizeValJS('routes', routes),
    ws:     normalizeValJS('ws', ws)
  }};
  const scores = {{}};
  for (const scKey in SCENARIO_WEIGHTS) {{
    const w = SCENARIO_WEIGHTS[scKey];
    let dPlusSq = 0.0;
    let dMinusSq = 0.0;
    for (let i = 0; i < NORM_KEYS.length; i++) {{
      const k = NORM_KEYS[i];
      const wk = w[k];
      const vk = wk * norm[k];
      const diff = vk - wk;
      dPlusSq += diff * diff;
      dMinusSq += vk * vk;
    }}
    const dPlus = Math.sqrt(dPlusSq);
    const dMinus = Math.sqrt(dMinusSq);
    const denom = dPlus + dMinus;
    scores[scKey] = denom > 0 ? (dMinus / denom) : 0.0;
  }}
  return {{ norm, scores }};
}}

function updateMetricLabelsFromNorm() {{
  NORM_KEYS.forEach(k => {{
    const cfg = DEFAULT_NORM_CONFIG[k];
    const p = normParams[k];
    const unitPart = cfg.unit ? ` ${{cfg.unit}}` : '';
    const el = document.getElementById('lbl-norm_' + k);
    if (el) {{
      el.textContent = `${{cfg.title}} (${{fmtNum(p.L)}}–${{fmtNum(p.U)}}${{unitPart}})`;
    }}
  }});
}}

function buildNormSlidersUI() {{
  const container = document.getElementById('norm-sliders-container');
  container.innerHTML = '';
  NORM_KEYS.forEach(k => {{
    const cfg = DEFAULT_NORM_CONFIG[k];
    const p = normParams[k];
    const unitPart = cfg.unit ? ` ${{cfg.unit}}` : '';
    const div = document.createElement('div');
    div.className = 'norm-item';
    div.innerHTML = `
      <div class="norm-head">
        <span class="norm-title">${{cfg.title}}</span>
        <span class="norm-range-badge" id="nbadge-${{k}}">${{fmtNum(p.L)}}–${{fmtNum(p.U)}}${{unitPart}}</span>
        <button type="button" class="link-btn ${{normLinked[k] ? 'linked' : ''}}" id="nlink-${{k}}" title="Mindkét csúszka egyszerre mozog (fix különbség)" onclick="toggleNormLink('${{k}}')">🔗 Fix sáv</button>
      </div>
      <div class="norm-slider-row">
        <span class="sl-lbl">${{cfg.lLbl}}</span>
        <input type="range" id="nsl-${{k}}-L" min="${{cfg.min}}" max="${{cfg.max}}" step="${{cfg.step}}" value="${{p.L}}">
        <span class="sl-val" id="nval-${{k}}-L">${{fmtNum(p.L)}}</span>
      </div>
      <div class="norm-slider-row">
        <span class="sl-lbl">${{cfg.uLbl}}</span>
        <input type="range" id="nsl-${{k}}-U" min="${{cfg.min}}" max="${{cfg.max}}" step="${{cfg.step}}" value="${{p.U}}">
        <span class="sl-val" id="nval-${{k}}-U">${{fmtNum(p.U)}}</span>
      </div>
    `;
    container.appendChild(div);

    const slL = document.getElementById(`nsl-${{k}}-L`);
    const slU = document.getElementById(`nsl-${{k}}-U`);
    slL.addEventListener('input', () => onNormSliderInput(k, 'L', parseFloat(slL.value)));
    slU.addEventListener('input', () => onNormSliderInput(k, 'U', parseFloat(slU.value)));
  }});
  updateMetricLabelsFromNorm();
}}

function toggleNormLink(key) {{
  normLinked[key] = !normLinked[key];
  const btn = document.getElementById('nlink-' + key);
  if (btn) {{
    if (normLinked[key]) btn.classList.add('linked');
    else btn.classList.remove('linked');
  }}
}}

function syncNormSliderDOM(key) {{
  const cfg = DEFAULT_NORM_CONFIG[key];
  const p = normParams[key];
  const unitPart = cfg.unit ? ` ${{cfg.unit}}` : '';
  const slL = document.getElementById(`nsl-${{key}}-L`);
  const slU = document.getElementById(`nsl-${{key}}-U`);
  const vL = document.getElementById(`nval-${{key}}-L`);
  const vU = document.getElementById(`nval-${{key}}-U`);
  const badge = document.getElementById(`nbadge-${{key}}`);
  if (slL) slL.value = p.L;
  if (slU) slU.value = p.U;
  if (vL) vL.textContent = fmtNum(p.L);
  if (vU) vU.textContent = fmtNum(p.U);
  if (badge) badge.textContent = `${{fmtNum(p.L)}}–${{fmtNum(p.U)}}${{unitPart}}`;
}}

function onNormSliderInput(key, side, newVal) {{
  const cfg = DEFAULT_NORM_CONFIG[key];
  const p = normParams[key];
  const step = cfg.step;
  const span = Math.max(step, p.U - p.L);

  if (normLinked[key]) {{
    if (side === 'L') {{
      let L = Math.max(cfg.min, Math.min(cfg.max - span, newVal));
      L = Math.round(L / step) * step;
      let U = Math.round((L + span) / step) * step;
      p.L = L;
      p.U = Math.min(cfg.max, U);
    }} else {{
      let U = Math.min(cfg.max, Math.max(cfg.min + span, newVal));
      U = Math.round(U / step) * step;
      let L = Math.round((U - span) / step) * step;
      p.U = U;
      p.L = Math.max(cfg.min, L);
    }}
  }} else {{
    if (side === 'L') {{
      p.L = Math.min(newVal, p.U - step);
      p.L = Math.max(cfg.min, Math.round(p.L / step) * step);
    }} else {{
      p.U = Math.max(newVal, p.L + step);
      p.U = Math.min(cfg.max, Math.round(p.U / step) * step);
    }}
  }}

  syncNormSliderDOM(key);
  updateMetricLabelsFromNorm();

  if (normDebounceTimer) clearTimeout(normDebounceTimer);
  normDebounceTimer = setTimeout(() => {{
    recomputeAllGridNormAndTopsis();
  }}, 25);
}}

function resetNormParams() {{
  NORM_KEYS.forEach(k => {{
    normParams[k].L = DEFAULT_NORM_CONFIG[k].L;
    normParams[k].U = DEFAULT_NORM_CONFIG[k].U;
    syncNormSliderDOM(k);
  }});
  updateMetricLabelsFromNorm();
  recomputeAllGridNormAndTopsis();
}}

// ==============================================================================
// SZÍNSKÁLA (256-ELEMES LUT)
// ==============================================================================
const COLOR_STOPS = [
  [0.00, [153,   0,  13]],
  [0.25, [239,  59,  44]],
  [0.40, [253, 141,  60]],
  [0.50, [254, 224, 139]],
  [0.65, [166, 217, 106]],
  [0.80, [ 26, 152,  80]],
  [1.00, [  0,  90,  50]]
];

const COLOR_LUT = new Array(256);
for (let idx = 0; idx < 256; idx++) {{
  const v = idx / 255;
  let col = 'rgb(0,90,50)';
  for (let i = 0; i < COLOR_STOPS.length - 1; i++) {{
    const [t0, c0] = COLOR_STOPS[i];
    const [t1, c1] = COLOR_STOPS[i + 1];
    if (v <= t1) {{
      const f = (t1 > t0) ? (v - t0) / (t1 - t0) : 0;
      const r = Math.round(c0[0] + f * (c1[0] - c0[0]));
      const g = Math.round(c0[1] + f * (c1[1] - c0[1]));
      const b = Math.round(c0[2] + f * (c1[2] - c0[2]));
      col = `rgb(${{r}},${{g}},${{b}})`;
      break;
    }}
  }}
  COLOR_LUT[idx] = col;
}}

const DIFF_MAX_ABS = 0.25;
const DIFF_COLOR_STOPS = [
  [0.00, [153,  27,  27]],  // -0.25 (Központ sokkal erősebb)
  [0.24, [239,  68,  68]],  // -0.13
  [0.42, [252, 165, 165]],  // -0.04
  [0.50, [243, 244, 246]],  //  0.00 (semleges)
  [0.58, [147, 197, 253]],  // +0.04
  [0.76, [ 37,  99, 235]],  // +0.13
  [1.00, [ 30,  58, 138]]   // +0.25 (Walk Score sokkal erősebb)
];

const DIFF_COLOR_LUT = new Array(256);
for (let idx = 0; idx < 256; idx++) {{
  const v = idx / 255;
  let col = 'rgb(30,58,138)';
  for (let i = 0; i < DIFF_COLOR_STOPS.length - 1; i++) {{
    const [t0, c0] = DIFF_COLOR_STOPS[i];
    const [t1, c1] = DIFF_COLOR_STOPS[i + 1];
    if (v <= t1) {{
      const f = (t1 > t0) ? (v - t0) / (t1 - t0) : 0;
      const r = Math.round(c0[0] + f * (c1[0] - c0[0]));
      const g = Math.round(c0[1] + f * (c1[1] - c0[1]));
      const b = Math.round(c0[2] + f * (c1[2] - c0[2]));
      col = `rgb(${{r}},${{g}},${{b}})`;
      break;
    }}
  }}
  DIFF_COLOR_LUT[idx] = col;
}}

function scoreToColorFast(val) {{
  if (val === null || val === undefined || isNaN(val)) return '#9ca3af';
  const idx = Math.max(0, Math.min(255, Math.round(Number(val) * 255)));
  return COLOR_LUT[idx];
}}

function diffToColorFast(val) {{
  if (val === null || val === undefined || isNaN(val)) return '#9ca3af';
  const norm01 = (Number(val) + DIFF_MAX_ABS) / (2 * DIFF_MAX_ABS);
  const idx = Math.max(0, Math.min(255, Math.round(norm01 * 255)));
  return DIFF_COLOR_LUT[idx];
}}

function metricValueToColorFast(val, metricKey) {{
  if (metricKey === 'diff_ws_vk') return diffToColorFast(val);
  return scoreToColorFast(val);
}}

function updateLegendUI() {{
  const titleEl = document.getElementById('legend-title');
  const gradEl = document.getElementById('legend-grad');
  const ticksEl = document.getElementById('legend-ticks');
  if (titleEl) {{
    titleEl.textContent = (METRIC_META[activeMetric] || {{ short: 'TOPSIS' }}).short;
  }}
  if (!gradEl || !ticksEl) return;
  if (activeMetric === 'diff_ws_vk') {{
    gradEl.style.background = 'linear-gradient(90deg, #991b1b 0%, #ef4444 24%, #fca5a5 42%, #f3f4f6 50%, #93c5fd 58%, #2563eb 76%, #1e3a8a 100%)';
    ticksEl.innerHTML = '<span>-0.25</span><span>-0.12</span><span>0.0</span><span>+0.12</span><span>+0.25</span>';
  }} else {{
    gradEl.style.background = 'linear-gradient(90deg, #99000d 0%, #ef3b2c 25%, #fd8d3c 40%, #fee08b 50%, #a6d96a 65%, #1a9850 80%, #005a32 100%)';
    ticksEl.innerHTML = '<span>0.0</span><span>0.3</span><span>0.5</span><span>0.7</span><span>1.0</span>';
  }}
}}

function getCellMetricValue(c, metricKey) {{
  if (!c) return null;
  if (metricKey === 'topsis_semleges') return c.scores ? c.scores.semleges : null;
  if (metricKey === 'topsis_poi') return c.scores ? c.scores.poi : null;
  if (metricKey === 'topsis_varoskozpont') return c.scores ? c.scores.varoskozpont : null;
  if (metricKey === 'diff_ws_vk') {{
    if (!c.scores || c.scores.poi === null || c.scores.poi === undefined || c.scores.varoskozpont === null || c.scores.varoskozpont === undefined) return null;
    return Number(c.scores.poi) - Number(c.scores.varoskozpont);
  }}
  if (metricKey === 'norm_tt') return c.norm ? c.norm.tt : null;
  if (metricKey === 'norm_transf') return c.norm ? c.norm.transf : null;
  if (metricKey === 'norm_stops') return c.norm ? c.norm.stops : null;
  if (metricKey === 'norm_routes') return c.norm ? c.norm.routes : null;
  if (metricKey === 'norm_ws') return c.norm ? c.norm.ws : null;
  return null;
}}

function isCellHiddenByFilters(c) {{
  if (onlyNoRoute && !c.bkk_no_route) return true;
  return false;
}}

// ==============================================================================
// TÉRKÉP ÉS VILLÁMGYORS EGY-CANVAS RÁCS-RÉTEG
// ==============================================================================
const map = L.map('map', {{
  zoomSnap: 0.05,
  zoomDelta: 0.25,
  wheelPxPerZoomLevel: 120
}}).setView([GRID_META.dest_lat, GRID_META.dest_lon], 11.4);
const BASEMAP_DEFS = {{
  esri_street: {{
    isDark: false,
    build: () => L.tileLayer(
      'https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{{z}}/{{y}}/{{x}}',
      {{ attribution: 'Tiles &copy; Esri | Adatok forrása: BKK Zrt., CC BY 4.0', maxZoom: 19 }}
    )
  }},
  osm_std: {{
    isDark: false,
    build: () => L.tileLayer(
      'https://tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png',
      {{ attribution: '&copy; OpenStreetMap közreműködők | Adatok forrása: BKK Zrt., CC BY 4.0', maxZoom: 19 }}
    )
  }},
  carto_light: {{
    isDark: false,
    build: () => L.tileLayer(
      'https://{{s}}.basemaps.cartocdn.com/light_all/{{z}}/{{x}}/{{y}}{{r}}.png',
      {{ subdomains: 'abcd', attribution: '&copy; OpenStreetMap, &copy; CARTO | BKK Zrt., CC BY 4.0', maxZoom: 20 }}
    )
  }},
  carto_light_nolabels: {{
    isDark: false,
    build: () => L.tileLayer(
      'https://{{s}}.basemaps.cartocdn.com/light_nolabels/{{z}}/{{x}}/{{y}}{{r}}.png',
      {{ subdomains: 'abcd', attribution: '&copy; OpenStreetMap, &copy; CARTO | BKK Zrt., CC BY 4.0', maxZoom: 20 }}
    )
  }},
  carto_voyager: {{
    isDark: false,
    build: () => L.tileLayer(
      'https://{{s}}.basemaps.cartocdn.com/rastertiles/voyager/{{z}}/{{x}}/{{y}}{{r}}.png',
      {{ subdomains: 'abcd', attribution: '&copy; OpenStreetMap, &copy; CARTO | BKK Zrt., CC BY 4.0', maxZoom: 20 }}
    )
  }},
  carto_voyager_nolabels: {{
    isDark: false,
    build: () => L.tileLayer(
      'https://{{s}}.basemaps.cartocdn.com/rastertiles/voyager_nolabels/{{z}}/{{x}}/{{y}}{{r}}.png',
      {{ subdomains: 'abcd', attribution: '&copy; OpenStreetMap, &copy; CARTO | BKK Zrt., CC BY 4.0', maxZoom: 20 }}
    )
  }},
  esri_sat: {{
    isDark: true,
    build: () => L.tileLayer(
      'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}',
      {{ attribution: 'Imagery &copy; Esri | Adatok forrása: BKK Zrt., CC BY 4.0', maxZoom: 19 }}
    )
  }},
  esri_hybrid: {{
    isDark: true,
    build: () => L.layerGroup([
      L.tileLayer(
        'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}',
        {{ attribution: 'Imagery &copy; Esri | Adatok forrása: BKK Zrt., CC BY 4.0', maxZoom: 19 }}
      ),
      L.tileLayer(
        'https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Transportation/MapServer/tile/{{z}}/{{y}}/{{x}}',
        {{ maxZoom: 19, opacity: 0.85 }}
      ),
      L.tileLayer(
        'https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{{z}}/{{y}}/{{x}}',
        {{ maxZoom: 19 }}
      )
    ])
  }},
  carto_dark: {{
    isDark: true,
    build: () => L.tileLayer(
      'https://{{s}}.basemaps.cartocdn.com/dark_all/{{z}}/{{x}}/{{y}}{{r}}.png',
      {{ subdomains: 'abcd', attribution: '&copy; OpenStreetMap, &copy; CARTO | BKK Zrt., CC BY 4.0', maxZoom: 20 }}
    )
  }},
  carto_dark_nolabels: {{
    isDark: true,
    build: () => L.tileLayer(
      'https://{{s}}.basemaps.cartocdn.com/dark_nolabels/{{z}}/{{x}}/{{y}}{{r}}.png',
      {{ subdomains: 'abcd', attribution: '&copy; OpenStreetMap, &copy; CARTO | BKK Zrt., CC BY 4.0', maxZoom: 20 }}
    )
  }}
}};

let activeBasemapKey = 'esri_street';
let activeBasemapLayer = null;
let topLabelsLayer = null;
let boundaryLayer = null;

map.createPane('gridCanvasPane');
const gridPaneEl = map.getPane('gridCanvasPane');
gridPaneEl.style.zIndex = 350;
gridPaneEl.style.pointerEvents = 'none';

map.createPane('labelsTopPane');
const labelsTopPaneEl = map.getPane('labelsTopPane');
labelsTopPaneEl.style.zIndex = 380;
labelsTopPaneEl.style.pointerEvents = 'none';

function rebuildTopLabelsLayer() {{
  if (topLabelsLayer) {{
    map.removeLayer(topLabelsLayer);
    topLabelsLayer = null;
  }}
  const cb = document.getElementById('cb-top-labels');
  if (!cb || !cb.checked) return;
  const isDark = Boolean((BASEMAP_DEFS[activeBasemapKey] || {{}}).isDark);
  const url = isDark
    ? 'https://{{s}}.basemaps.cartocdn.com/dark_only_labels/{{z}}/{{x}}/{{y}}{{r}}.png'
    : 'https://{{s}}.basemaps.cartocdn.com/rastertiles/voyager_only_labels/{{z}}/{{x}}/{{y}}{{r}}.png';
  topLabelsLayer = L.tileLayer(url, {{
    subdomains: 'abcd',
    pane: 'labelsTopPane',
    maxZoom: 20
  }}).addTo(map);
}}

function setBasemap(key) {{
  const def = BASEMAP_DEFS[key] || BASEMAP_DEFS.esri_street;
  activeBasemapKey = BASEMAP_DEFS[key] ? key : 'esri_street';
  if (activeBasemapLayer) {{
    map.removeLayer(activeBasemapLayer);
  }}
  activeBasemapLayer = def.build().addTo(map);
  if (boundaryLayer) {{
    boundaryLayer.setStyle({{ color: def.isDark ? '#f8fafc' : '#1f2937' }});
  }}
  rebuildTopLabelsLayer();
}}

if (BOUNDARY_GEOJSON) {{
  boundaryLayer = L.geoJSON(BOUNDARY_GEOJSON, {{
    style: {{ color: '#1f2937', weight: 2, fill: false, dashArray: '6,4' }},
    interactive: false
  }}).addTo(map);
}}

setBasemap('esri_street');

window.addEventListener('resize', () => {{
  if (appMode !== 'menu') {{
    map.invalidateSize();
    gridCanvasLayer.redraw();
  }}
}});

function fitCityBounds() {{
  if (boundaryLayer) {{
    map.fitBounds(boundaryLayer.getBounds(), {{ padding: [14, 14] }});
  }} else {{
    map.setView([GRID_META.dest_lat, GRID_META.dest_lon], 11.4);
  }}
}}

let gMxMin = new Float64Array(0);
let gMyMin = new Float64Array(0);
let gMxMax = new Float64Array(0);
let gMyMax = new Float64Array(0);
let gBucketMap = new Map();
let gOriginMx = 0;
let gOriginMy = 0;
let gStepMx = 1;
let gStepMy = 1;

function rebuildGridSpatialIndex() {{
  const n = GRID_CELLS.length;
  gMxMin = new Float64Array(n);
  gMyMin = new Float64Array(n);
  gMxMax = new Float64Array(n);
  gMyMax = new Float64Array(n);
  gBucketMap = new Map();

  if (n === 0) return;

  let minMx = Infinity;
  let minMy = Infinity;
  let sumW = 0;
  let sumH = 0;

  for (let i = 0; i < n; i++) {{
    const poly = GRID_CELLS[i].polygon;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (let k = 0; k < poly.length; k++) {{
      const p = map.project(poly[k], 0);
      if (p.x < x0) x0 = p.x;
      if (p.y < y0) y0 = p.y;
      if (p.x > x1) x1 = p.x;
      if (p.y > y1) y1 = p.y;
    }}
    gMxMin[i] = x0;
    gMyMin[i] = y0;
    gMxMax[i] = x1;
    gMyMax[i] = y1;
    if (x0 < minMx) minMx = x0;
    if (y0 < minMy) minMy = y0;
    sumW += (x1 - x0);
    sumH += (y1 - y0);
  }}

  gOriginMx = minMx;
  gOriginMy = minMy;
  gStepMx = Math.max(1e-9, sumW / n);
  gStepMy = Math.max(1e-9, sumH / n);

  for (let i = 0; i < n; i++) {{
    const cx = 0.5 * (gMxMin[i] + gMxMax[i]);
    const cy = 0.5 * (gMyMin[i] + gMyMax[i]);
    const bx = Math.floor((cx - gOriginMx) / gStepMx);
    const by = Math.floor((cy - gOriginMy) / gStepMy);
    const key = bx + '_' + by;
    let arr = gBucketMap.get(key);
    if (!arr) {{
      arr = [];
      gBucketMap.set(key, arr);
    }}
    arr.push(i);
  }}
}}

function findCellAtLatLng(latlng) {{
  if (appMode !== 'grid' || !gridVisible || GRID_CELLS.length === 0) return null;
  const p = map.project(latlng, 0);
  const bx = Math.floor((p.x - gOriginMx) / gStepMx);
  const by = Math.floor((p.y - gOriginMy) / gStepMy);

  for (let dx = -1; dx <= 1; dx++) {{
    for (let dy = -1; dy <= 1; dy++) {{
      const arr = gBucketMap.get((bx + dx) + '_' + (by + dy));
      if (!arr) continue;
      for (let k = 0; k < arr.length; k++) {{
        const i = arr[k];
        if (p.x >= gMxMin[i] && p.x <= gMxMax[i] && p.y >= gMyMin[i] && p.y <= gMyMax[i]) {{
          if (isCellHiddenByFilters(GRID_CELLS[i])) continue;
          return GRID_CELLS[i];
        }}
      }}
    }}
  }}
  return null;
}}

const GridCanvasLayer = L.Layer.extend({{
  onAdd: function(m) {{
    this._map = m;
    this._canvas = L.DomUtil.create('canvas', 'leaflet-layer leaflet-zoom-animated');
    this._canvas.style.pointerEvents = 'none';
    this._canvas.style.opacity = String(gridFillOpacity);
    this._ctx = this._canvas.getContext('2d', {{ alpha: true }});
    m.getPane('gridCanvasPane').appendChild(this._canvas);

    m.on('moveend zoomend viewreset resize', this._reset, this);
    m.on('zoomanim', this._animateZoom, this);
    this._reset();
  }},
  onRemove: function(m) {{
    m.off('moveend zoomend viewreset resize', this._reset, this);
    m.off('zoomanim', this._animateZoom, this);
    if (this._canvas && this._canvas.parentNode) {{
      this._canvas.parentNode.removeChild(this._canvas);
    }}
  }},
  _animateZoom: function(e) {{
    if (!this._canvas || !this._bounds) return;
    const scale = this._map.getZoomScale(e.zoom);
    const offset = this._map._latLngBoundsToNewLayerBounds(this._bounds, e.zoom, e.center).min;
    L.DomUtil.setTransform(this._canvas, offset, scale);
  }},
  _reset: function() {{
    if (!this._map || !this._canvas) return;
    const size = this._map.getSize();
    const topLeft = this._map.containerPointToLayerPoint([0, 0]);
    this._bounds = this._map.getBounds();

    L.DomUtil.setPosition(this._canvas, topLeft);
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const targetW = Math.max(1, Math.round(size.x * dpr));
    const targetH = Math.max(1, Math.round(size.y * dpr));
    if (this._canvas.width !== targetW || this._canvas.height !== targetH) {{
      this._canvas.width = targetW;
      this._canvas.height = targetH;
      this._canvas.style.width = size.x + 'px';
      this._canvas.style.height = size.y + 'px';
    }}
    this._dpr = dpr;
    this._size = size;
    this.redraw();
  }},
  setOpacity: function(op) {{
    if (this._canvas) this._canvas.style.opacity = String(op);
  }},
  redraw: function() {{
    if (!this._map || !this._ctx || !this._size) return;
    const ctx = this._ctx;
    const w = this._size.x;
    const h = this._size.y;
    const dpr = this._dpr || 1;

    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    if (appMode !== 'grid' || !gridVisible || GRID_CELLS.length === 0) return;

    const zoom = this._map.getZoom();
    const scale = Math.pow(2, zoom);
    const pb = this._map.getPixelBounds();
    const ox = pb.min.x;
    const oy = pb.min.y;

    const cellSizeM = Number(GRID_META.cell_size_m) || 1000;
    const metersPerPx = 156543.03392 * Math.cos((GRID_META.dest_lat || 47.5) * Math.PI / 180) / scale;
    const cellPx = cellSizeM / Math.max(metersPerPx, 0.01);
    const drawBorders = autoBorders && cellPx >= 14;

    const n = GRID_CELLS.length;
    ctx.globalAlpha = 1.0;

    for (let i = 0; i < n; i++) {{
      const x1 = Math.floor(gMxMin[i] * scale - ox);
      const x2 = Math.ceil(gMxMax[i] * scale - ox);
      if (x2 < 0 || x1 > w) continue;
      const y1 = Math.floor(gMyMin[i] * scale - oy);
      const y2 = Math.ceil(gMyMax[i] * scale - oy);
      if (y2 < 0 || y1 > h) continue;

      const c = GRID_CELLS[i];
      if (isCellHiddenByFilters(c)) continue;
      if (onlyNoRoute) {{
        ctx.fillStyle = '#ff00e6';
      }} else if (highlightNoRoute && c.bkk_no_route) {{
        ctx.fillStyle = '#ff00e6';
      }} else {{
        ctx.fillStyle = metricValueToColorFast(getCellMetricValue(c, activeMetric), activeMetric);
      }}
      ctx.fillRect(x1, y1, Math.max(1, x2 - x1), Math.max(1, y2 - y1));
    }}

    if (drawBorders) {{
      ctx.strokeStyle = cellPx < 28 ? 'rgba(55,65,81,0.32)' : 'rgba(55,65,81,0.52)';
      ctx.lineWidth = cellPx < 28 ? 0.5 : 0.8;
      ctx.beginPath();
      for (let i = 0; i < n; i++) {{
        if (isCellHiddenByFilters(GRID_CELLS[i])) continue;
        const x1 = Math.floor(gMxMin[i] * scale - ox);
        const x2 = Math.ceil(gMxMax[i] * scale - ox);
        if (x2 < 0 || x1 > w) continue;
        const y1 = Math.floor(gMyMin[i] * scale - oy);
        const y2 = Math.ceil(gMyMax[i] * scale - oy);
        if (y2 < 0 || y1 > h) continue;
        ctx.rect(x1 + 0.5, y1 + 0.5, Math.max(1, x2 - x1 - 1), Math.max(1, y2 - y1 - 1));
      }}
      ctx.stroke();
    }}
  }}
}});

const gridCanvasLayer = new GridCanvasLayer().addTo(map);

const highlightGroup = L.layerGroup().addTo(map);
const areaDrawGroup = L.layerGroup().addTo(map);
const areaSelectionGroup = L.layerGroup().addTo(map);
let hoverPoly = null;
let selectedPoly = null;

function setSelectedCellOutline(cell) {{
  if (selectedPoly) {{
    highlightGroup.removeLayer(selectedPoly);
    selectedPoly = null;
  }}
  if (cell && cell.polygon) {{
    selectedPoly = L.polygon(cell.polygon, {{
      color: '#111827',
      weight: 2.6,
      fill: false,
      interactive: false
    }}).addTo(highlightGroup);
  }}
}}

function setHoverCellOutline(cell) {{
  if (hoverPoly) {{
    highlightGroup.removeLayer(hoverPoly);
    hoverPoly = null;
  }}
  if (cell && cell.polygon && cell.id !== selectedCellId) {{
    hoverPoly = L.polygon(cell.polygon, {{
      color: '#111827',
      weight: 1.6,
      fill: false,
      interactive: false
    }}).addTo(highlightGroup);
  }}
}}

map.on('mousemove', function(e) {{
  if (appMode !== 'grid' || pickCenterMode || areaDrawMode || !gridVisible || GRID_CELLS.length === 0) return;
  const c = findCellAtLatLng(e.latlng);
  const newId = c ? c.id : null;
  if (newId === hoveredCellId) return;
  hoveredCellId = newId;
  setHoverCellOutline(c);

  if (!c) return;
  const actVal = getCellMetricValue(c, activeMetric);
  const actTxt = (actVal !== null && actVal !== undefined) ? ((activeMetric === 'diff_ws_vk' && actVal > 0 ? '+' : '') + actVal.toFixed(3)) : '–';
  const mShort = (METRIC_META[activeMetric] || {{ short: 'Érték' }}).short;
  const wsTxt = (c.walkscore !== null && c.walkscore !== undefined) ? c.walkscore : 'N/A';
  let ttTxt = '';
  if (c.bkk_walk_only) {{
    ttTxt = ` | BKK: <strong style="color:#d900c2;">csak gyalog (${{c.bkk_walk_only_min ?? '–'}} p, 0 p.)</strong>`;
  }} else if (c.bkk_no_route) {{
    ttTxt = ' | BKK: <strong style="color:#d900c2;">nincs út (0 p.)</strong>';
  }} else if (c.tt_mean_min !== null && c.tt_mean_min !== undefined) {{
    ttTxt = ` | BKK: <strong>${{c.tt_mean_min}} p</strong> (${{c.transf_mean ?? '–'}} átsz.)`;
  }}
  document.getElementById('hover-info').innerHTML =
    `<div><strong>${{c.label}}</strong> | ${{mShort}}: <strong>${{actTxt}}</strong> | WS: ${{wsTxt}}${{ttTxt}}</div>` +
    `<div style="font-size:11px;color:#4b5563;">Megállók: ${{c.stops_total}} | Visz.: ${{c.routes_total}} | (${{c.center_lat}}, ${{c.center_lon}})</div>`;
}});

map.on('mouseout', function() {{
  hoveredCellId = null;
  setHoverCellOutline(null);
}});

map.on('click', function(e) {{
  if (suppressNextMapClick) {{
    suppressNextMapClick = false;
    return;
  }}
  if (pickCenterMode) {{
    setCenterInputs(e.latlng.lat, e.latlng.lng);
    togglePickCenterMode(false);
    return;
  }}
  if (areaDrawMode && appMode === 'grid') {{
    addAreaVertex(e.latlng);
    return;
  }}
  if (appMode === 'single') {{
    document.getElementById('sp-lat-input').value = Number(e.latlng.lat).toFixed(6);
    document.getElementById('sp-lon-input').value = Number(e.latlng.lng).toFixed(6);
    evaluateSinglePointCoords(e.latlng.lat, e.latlng.lng);
    return;
  }}
  const c = findCellAtLatLng(e.latlng);
  if (c) {{
    selectGridCell(c);
  }}
}});

const centerIcon = L.divIcon({{
  className: '',
  html: `<div style="width:16px;height:16px;margin-left:-8px;margin-top:-8px;border-radius:50%;background:#ef4444;border:2.5px solid #7f1d1d;box-shadow:0 1px 4px rgba(0,0,0,0.4);"></div>`,
  iconSize: [16, 16],
  iconAnchor: [8, 8]
}});

const centerMarker = L.marker([GRID_META.dest_lat, GRID_META.dest_lon], {{
  icon: centerIcon,
  draggable: true
}}).addTo(map).bindPopup('Városközpont / Célpont (húzható)');

centerMarker.on('dragend', function(e) {{
  const pos = e.target.getLatLng();
  setCenterInputs(pos.lat, pos.lng);
}});

function setCenterInputs(lat, lon) {{
  const latF = Number(lat).toFixed(6);
  const lonF = Number(lon).toFixed(6);
  document.getElementById('center-lat-input').value = latF;
  document.getElementById('center-lon-input').value = lonF;
  centerMarker.setLatLng([parseFloat(latF), parseFloat(lonF)]);
}}

function resetDeakCenter() {{
  setCenterInputs({ertekelo.DEFAULT_DEST_LAT}, {ertekelo.DEFAULT_DEST_LON});
  map.panTo([{ertekelo.DEFAULT_DEST_LAT}, {ertekelo.DEFAULT_DEST_LON}]);
}}

function togglePickCenterMode(forceVal) {{
  pickCenterMode = (typeof forceVal === 'boolean') ? forceVal : !pickCenterMode;
  const btn = document.getElementById('btn-pick-center');
  if (pickCenterMode) {{
    btn.classList.add('active');
    btn.textContent = 'Kattints...';
    map.getContainer().style.cursor = 'crosshair';
  }} else {{
    btn.classList.remove('active');
    btn.textContent = 'Térképen';
    map.getContainer().style.cursor = '';
  }}
}}

document.getElementById('center-lat-input').onchange = syncMarkerFromInputs;
document.getElementById('center-lon-input').onchange = syncMarkerFromInputs;
function syncMarkerFromInputs() {{
  const lat = parseFloat(document.getElementById('center-lat-input').value);
  const lon = parseFloat(document.getElementById('center-lon-input').value);
  if (!isNaN(lat) && !isNaN(lon)) {{
    centerMarker.setLatLng([lat, lon]);
  }}
}}

const centerMarkerGroup = L.layerGroup().addTo(map);
const stopsLayerGroup = L.layerGroup().addTo(map);
const poiLayerGroup = L.layerGroup().addTo(map);
const flashRingGroup = L.layerGroup().addTo(map);

const stopColors = {{
  walk_5m_no_fast: '#1f2937',
  walk_10m_fast: '#1d4ed8'
}};

function makeStopIcon(layer, state = 'normal') {{
  const isFast = (layer === 'walk_10m_fast');
  const isFlash = (state === 'flash');
  const isHover = (state === 'hover');
  const size = isFlash ? 15 : (isHover ? 13 : 11);
  const bg = isFlash ? '#facc15' : (isFast ? '#1d4ed8' : '#1f2937');
  const ring = isFlash ? '#ca8a04' : (isFast ? '#1e3a8a' : '#111827');
  const rot = isFast ? 'transform:rotate(45deg);' : '';
  const radius = isFast ? '2px' : '2.5px';
  const html = `<div style="width:${{size}}px;height:${{size}}px;background:${{bg}};border:2px solid #ffffff;box-shadow:0 0 0 1.4px ${{ring}}, 0 1px 3px rgba(0,0,0,0.35);border-radius:${{radius}};box-sizing:border-box;${{rot}}"></div>`;
  return L.divIcon({{
    className: '',
    html: html,
    iconSize: [size, size],
    iconAnchor: [size / 2, size / 2]
  }});
}}

function getModePillColor(label) {{
  const l = (label || '').toLowerCase();
  if (l.includes('metró') || l.includes('metro')) return '#1e3a8a';
  if (l.includes('hév') || l.includes('hev')) return '#15803d';
  if (l.includes('vasút') || l.includes('vonat') || l.includes('rail')) return '#0f766e';
  if (l.includes('villamos') || l.includes('tram')) return '#ca8a04';
  if (l.includes('troli')) return '#dc2626';
  if (l.includes('busz') || l.includes('autóbusz')) return '#0284c7';
  if (l.includes('hajó')) return '#0369a1';
  return '#475569';
}}

function renderModeBreakdownPillsHtml(groupedRoutes) {{
  if (!groupedRoutes || groupedRoutes.length === 0) {{
    return `<div class="mode-summary-box"><div class="mode-summary-title">Elérhető viszonylatok járműnem szerint</div><div style="font-size:11px;color:#6b7280;">Nincs elérhető viszonylat a gyaloglási határon belül.</div></div>`;
  }}
  const pills = groupedRoutes.map(g => {{
    const bg = getModePillColor(g.label);
    return `<span class="mode-pill" style="background:${{bg}};">${{g.label}}: ${{g.routes.length}} db</span>`;
  }}).join('');
  return `<div class="mode-summary-box"><div class="mode-summary-title">Elérhető viszonylatok járműnem szerint</div><div class="mode-pills">${{pills}}</div></div>`;
}}

// ==============================================================================
// EGYPONTOS MÓD LOGIKA
// ==============================================================================
function renderSingleDefaultSummary() {{
  const ttStr = `${{fmtNum(normParams.tt.L)}}–${{fmtNum(normParams.tt.U)}} p`;
  const trStr = `${{fmtNum(normParams.transf.L)}}–${{fmtNum(normParams.transf.U)}} db`;
  const stStr = `${{fmtNum(normParams.stops.L)}}–${{fmtNum(normParams.stops.U)}} db`;
  const rtStr = `${{fmtNum(normParams.routes.L)}}–${{fmtNum(normParams.routes.U)}} db`;

  document.getElementById('summary-card').innerHTML = `
    <h3>Egypontos értékelés</h3>
    <div class="kpi-row"><span>Célpont (központ):</span><strong>Deák Ferenc tér (vagy egyéni)</strong></div>
    <div class="kpi-row"><span>Normalizálás (TT / Átsz.):</span><span>${{ttStr}} / ${{trStr}}</span></div>
    <div class="kpi-row"><span>Normalizálás (Megálló / Visz.):</span><span>${{stStr}} / ${{rtStr}}</span></div>
    <p style="margin-top:10px; color:#4b5563; line-height:1.45;">
      1. <strong>Kattints bárhová a térképen</strong> egy pont azonnali kiértékeléséhez (vagy írd be fent a koordinátát és nyomj a <strong>Pont értékelése</strong> gombra).<br>
      2. A kiértékelt kék jelölőt <strong>húzással</strong> is áthelyezheted.<br>
      3. A fenti <strong>Normalizálási paraméterek</strong> csúszkáival élőben láthatod a TOPSIS pontszámok változását.
    </p>
  `;
}}

function evaluateCurrentSinglePoint() {{
  const lat = parseFloat(document.getElementById('sp-lat-input').value);
  const lon = parseFloat(document.getElementById('sp-lon-input').value);
  if (isNaN(lat) || isNaN(lon)) {{
    alert('Érvénytelen pontkoordináta!');
    return;
  }}
  evaluateSinglePointCoords(lat, lon);
}}

async function evaluateSinglePointCoords(lat, lon) {{
  const destLat = parseFloat(document.getElementById('center-lat-input').value);
  const destLon = parseFloat(document.getElementById('center-lon-input').value);
  const includeTransit = document.getElementById('cb-calc-bkk').checked;
  const bkkDepCount = parseInt(document.getElementById('bkk-dep-select').value, 10) || 3;

  const isDeak = Math.abs(destLat - {ertekelo.DEFAULT_DEST_LAT}) < 0.0002 && Math.abs(destLon - {ertekelo.DEFAULT_DEST_LON}) < 0.0002;
  const destName = isDeak ? 'Deák Ferenc tér' : `Egyéni központ (${{destLat.toFixed(4)}}, ${{destLon.toFixed(4)}})`;

  centerMarkerGroup.clearLayers();
  const ptMarker = L.marker([lat, lon], {{ draggable: true }}).addTo(centerMarkerGroup)
    .bindPopup(`<b>Vizsgált pont</b><br>${{Number(lat).toFixed(5)}}, ${{Number(lon).toFixed(5)}}`);
  ptMarker.on('dragend', function(ev) {{
    const p = ev.target.getLatLng();
    document.getElementById('sp-lat-input').value = p.lat.toFixed(6);
    document.getElementById('sp-lon-input').value = p.lng.toFixed(6);
    evaluateSinglePointCoords(p.lat, p.lng);
  }});

  const btn = document.getElementById('btn-eval-point');
  if (btn) btn.disabled = true;
  document.getElementById('hover-info').textContent = `Pont kiértékelése (${{Number(lat).toFixed(5)}}, ${{Number(lon).toFixed(5)}})...`;

  try {{
    const resp = await fetch('/evaluate_point', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{
        lat: lat,
        lon: lon,
        dest_lat: destLat,
        dest_lon: destLon,
        dest_name: destName,
        include_transit: includeTransit,
        bkk_dep_count: bkkDepCount
      }})
    }});
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const d = await resp.json();
    if (d.error) throw new Error(d.error);

    const trObj = d.transit || {{}};
    const stObj = d.stops || {{}};
    const wsObj = d.walkscore || {{}};
    const tt = trObj.no_route ? null : trObj.TT_mean_min;
    const tf = trObj.no_route ? null : trObj.Transf_mean;
    const res = computeNormAndTopsisJS(tt, tf, stObj.stops_total, stObj.routes_total, wsObj.score);
    d.norm = res.norm;
    d.scores = res.scores;

    selectedCellDetails = d;
    renderCellDetails(d, true);
    map.setView([d.origin_lat, d.origin_lon], Math.max(map.getZoom(), 14));
    document.getElementById('hover-info').innerHTML = `<strong>${{d.point_label}}</strong> kiértékelve (${{d.elapsed_s}} mp).`;
  }} catch (err) {{
    document.getElementById('hover-info').textContent = 'Hiba: ' + (err.message || err);
  }} finally {{
    if (btn) btn.disabled = false;
  }}
}}

function clearSinglePointSelection() {{
  selectedCellDetails = null;
  clearFlash();
  centerMarkerGroup.clearLayers();
  stopsLayerGroup.clearLayers();
  poiLayerGroup.clearLayers();
  markerEntries = [];
  document.getElementById('detail-layers-box').style.display = 'none';
  document.getElementById('poi-layers-container').innerHTML = '';
  renderSingleDefaultSummary();
  document.getElementById('hover-info').innerHTML = '<strong>Egypontos mód:</strong> kattints bárhová a térképen az értékeléshez!';
}}

// ==============================================================================
// RÁCS MÓD ÖSSZEFOGLALÓ ÉS SZÁMÍTÁS
// ==============================================================================
function computeActiveMetricStats() {{
  let minV = Infinity, maxV = -Infinity, sumV = 0, cnt = 0;
  for (let i = 0; i < GRID_CELLS.length; i++) {{
    const v = getCellMetricValue(GRID_CELLS[i], activeMetric);
    if (v !== null && v !== undefined && !isNaN(v)) {{
      if (v < minV) minV = v;
      if (v > maxV) maxV = v;
      sumV += v;
      cnt++;
    }}
  }}
  if (cnt === 0) return null;
  const isDiff = (activeMetric === 'diff_ws_vk');
  const fmtS = (x) => (isDiff && x > 0 ? '+' : '') + x.toFixed(3);
  return {{
    min: fmtS(minV),
    mean: fmtS(sumV / cnt),
    max: fmtS(maxV)
  }};
}}

function renderDefaultSummary() {{
  if (appMode === 'single') {{
    renderSingleDefaultSummary();
    return;
  }}

  updateLegendUI();

  const ttStr = `${{fmtNum(normParams.tt.L)}}–${{fmtNum(normParams.tt.U)}} p`;
  const trStr = `${{fmtNum(normParams.transf.L)}}–${{fmtNum(normParams.transf.U)}} db`;
  const stStr = `${{fmtNum(normParams.stops.L)}}–${{fmtNum(normParams.stops.U)}} db`;
  const rtStr = `${{fmtNum(normParams.routes.L)}}–${{fmtNum(normParams.routes.U)}} db`;

  if (!GRID_CELLS || GRID_CELLS.length === 0) {{
    document.getElementById('summary-card').innerHTML = `
      <h3>Rács beállítása és indítás</h3>
      <div class="kpi-row"><span>Alap cellaméret:</span><strong>${{document.getElementById('cell-size-input').value}} m</strong></div>
      <div class="kpi-row"><span>Vízfelület-szűrő:</span><span>${{GRID_META.water_filter_info || 'aktív'}}</span></div>
      <div class="kpi-row"><span>Normalizálás (TT / Átsz.):</span><span>${{ttStr}} / ${{trStr}}</span></div>
      <div class="kpi-row"><span>Normalizálás (Megálló / Visz.):</span><span>${{stStr}} / ${{rtStr}}</span></div>
      <p style="margin-top:10px; color:#4b5563; line-height:1.45;">
        1. Válaszd ki a cellaméretet (alapértelmezett: <strong>1000 m</strong>).<br>
        2. Állítsd be a városközpontot (alapértelmezett: <strong>Deák Ferenc tér</strong>).<br>
        3. Nyomj a <strong>Számolás indítása</strong> gombra. Az azonos paraméterű futásokat a <strong>Gyorsítótár</strong> 1–2 mp alatt visszatölti!
      </p>
    `;
    return;
  }}

  const kmTxt = (Number(GRID_META.cell_size_m) / 1000).toFixed(2).replace(/\\.00$/, '');
  const curStats = computeActiveMetricStats();
  const scStats = GRID_META.scenario_stats || {{}};
  const mLabel = (METRIC_META[activeMetric] || {{ label: activeMetric }}).label;

  const scHtml = `
    <div class="scenario-strip">
      <div class="sc-box ${{activeMetric === 'topsis_semleges' ? 'active' : ''}}">
        <div class="sc-lbl">Semleges (átl.)</div>
        <div class="sc-val">${{scStats.semleges && scStats.semleges.mean !== null ? scStats.semleges.mean.toFixed(3) : '–'}}</div>
      </div>
      <div class="sc-box ${{activeMetric === 'topsis_poi' ? 'active' : ''}}">
        <div class="sc-lbl">WS orient. (átl.)</div>
        <div class="sc-val">${{scStats.poi && scStats.poi.mean !== null ? scStats.poi.mean.toFixed(3) : '–'}}</div>
      </div>
      <div class="sc-box ${{activeMetric === 'topsis_varoskozpont' ? 'active' : ''}}">
        <div class="sc-lbl">Központ or. (átl.)</div>
        <div class="sc-val">${{scStats.varoskozpont && scStats.varoskozpont.mean !== null ? scStats.varoskozpont.mean.toFixed(3) : '–'}}</div>
      </div>
    </div>
  `;

  const ttRow = GRID_META.tt_count > 0
    ? `<div class="kpi-row"><span>BKK menetidő (átlag / lekért):</span><strong>${{GRID_META.tt_mean}} perc (${{GRID_META.tt_count}} cella)</strong></div>`
    : '';
  const walkOnlyTxt = (GRID_META.bkk_walk_only_count > 0) ? ` (ebből csak gyalogos: ${{GRID_META.bkk_walk_only_count}})` : '';
  const noRouteRow = `<div class="kpi-row"><span>Nincs BKK járat (0 pont):</span><strong>${{GRID_META.bkk_no_route_count ?? 0}} db${{walkOnlyTxt}}</strong></div>`;

  document.getElementById('summary-card').innerHTML = `
    <h3>Budapest ${{kmTxt}}×${{kmTxt}} km rács áttekintés</h3>
    ${{scHtml}}
    <div class="kpi-row"><span>Aktív réteg:</span><strong>${{mLabel}}</strong></div>
    ${{curStats ? `<div class="kpi-row"><span>Aktív réteg (min / átlag / max):</span><strong>${{curStats.min}} / ${{curStats.mean}} / ${{curStats.max}}</strong></div>` : ''}}
    <div class="kpi-row"><span>Érvényes rácscellák:</span><strong>${{GRID_META.cell_count}} db</strong></div>
    <div class="kpi-row"><span>Eldobott vízi cellák:</span><strong>${{GRID_META.water_skipped ?? 0}} db</strong></div>
    <div class="kpi-row"><span>Központ (origó):</span><strong>${{GRID_META.dest_name}}</strong></div>
    <div class="kpi-row"><span>Walk Score (min / átlag / max):</span><strong>${{GRID_META.ws_min ?? '–'}} / ${{GRID_META.ws_mean ?? '–'}} / ${{GRID_META.ws_max ?? '–'}}</strong></div>
    ${{ttRow}}
    ${{noRouteRow}}
    <p style="margin-top:10px; color:#4b5563; line-height:1.4;">
      <strong>Kattints egy négyzetre</strong> a részletes adatokhoz, vagy használd fent a <strong>⬠ Terület kijelölése</strong> gombot egy teljes városrész medián-elemzéséhez és szimulációjához!
    </p>
  `;
}}

function drawGridPolygons() {{
  document.getElementById('grid-count-lbl').textContent = `(${{GRID_CELLS.length}})`;
  document.getElementById('noroute-count-lbl').textContent = `(${{GRID_META.bkk_no_route_count ?? 0}})`;
  rebuildGridSpatialIndex();
  gridCanvasLayer.redraw();
}}

function recomputeAllGridNormAndTopsis() {{
  if (appMode === 'grid' && GRID_CELLS && GRID_CELLS.length > 0) {{
    const scAcc = {{
      semleges:     {{ min: Infinity, max: -Infinity, sum: 0, cnt: 0 }},
      poi:          {{ min: Infinity, max: -Infinity, sum: 0, cnt: 0 }},
      varoskozpont: {{ min: Infinity, max: -Infinity, sum: 0, cnt: 0 }}
    }};

    for (let i = 0; i < GRID_CELLS.length; i++) {{
      const c = GRID_CELLS[i];
      const tt = c.bkk_no_route ? null : c.tt_mean_min;
      const tr = c.bkk_no_route ? null : c.transf_mean;
      const res = computeNormAndTopsisJS(tt, tr, c.stops_total, c.routes_total, c.walkscore);
      c.norm = res.norm;
      c.scores = res.scores;
      for (const scKey in scAcc) {{
        const v = res.scores[scKey];
        const a = scAcc[scKey];
        if (v < a.min) a.min = v;
        if (v > a.max) a.max = v;
        a.sum += v;
        a.cnt++;
      }}
    }}

    if (!GRID_META.scenario_stats) GRID_META.scenario_stats = {{}};
    for (const scKey in scAcc) {{
      const a = scAcc[scKey];
      GRID_META.scenario_stats[scKey] = {{
        min: a.cnt > 0 ? Number(a.min.toFixed(3)) : null,
        mean: a.cnt > 0 ? Number((a.sum / a.cnt).toFixed(3)) : null,
        max: a.cnt > 0 ? Number(a.max.toFixed(3)) : null
      }};
    }}

    gridCanvasLayer.redraw();
  }}

  if (selectedAreaIndices && selectedAreaIndices.length > 0) {{
    renderAreaAnalysis();
  }} else if (selectedCellDetails) {{
    const trObj = selectedCellDetails.transit || {{}};
    const stObj = selectedCellDetails.stops || {{}};
    const wsObj = selectedCellDetails.walkscore || {{}};
    const tt = trObj.no_route ? null : trObj.TT_mean_min;
    const tf = trObj.no_route ? null : trObj.Transf_mean;
    const res = computeNormAndTopsisJS(tt, tf, stObj.stops_total, stObj.routes_total, wsObj.score);
    selectedCellDetails.norm = res.norm;
    selectedCellDetails.scores = res.scores;
    renderCellDetails(selectedCellDetails, false);
  }} else {{
    renderDefaultSummary();
  }}
}}

// Réteg- és szűrő-eseménykezelők
document.querySelectorAll('input[name="grid-metric"]').forEach(rb => {{
  rb.onchange = function() {{
    if (!this.checked) return;
    activeMetric = this.value;
    gridCanvasLayer.redraw();
    if (selectedAreaIndices && selectedAreaIndices.length > 0) {{
      updateLegendUI();
      renderAreaAnalysis();
    }} else if (!selectedCellId) {{
      renderDefaultSummary();
    }} else {{
      updateLegendUI();
      if (selectedCellDetails) renderCellDetails(selectedCellDetails, false);
    }}
  }};
}});

document.getElementById('cb-highlight-noroute').onchange = function() {{
  highlightNoRoute = this.checked;
  if (!this.checked) {{
    onlyNoRoute = false;
    document.getElementById('cb-only-noroute').checked = false;
  }}
  gridCanvasLayer.redraw();
}};

document.getElementById('cb-only-noroute').onchange = function() {{
  onlyNoRoute = this.checked;
  if (this.checked) {{
    highlightNoRoute = true;
    document.getElementById('cb-highlight-noroute').checked = true;
  }}
  gridCanvasLayer.redraw();
}};

document.getElementById('cb-grid-borders').onchange = function() {{
  autoBorders = this.checked;
  gridCanvasLayer.redraw();
}};

document.getElementById('opacity-slider').oninput = function() {{
  gridFillOpacity = parseFloat(this.value);
  document.getElementById('opacity-val').textContent = Math.round(gridFillOpacity * 100) + '%';
  gridCanvasLayer.setOpacity(gridFillOpacity);
}};

document.getElementById('cb-grid').onchange = function() {{
  gridVisible = this.checked;
  if (!gridVisible) {{
    setHoverCellOutline(null);
  }}
  gridCanvasLayer.redraw();
}};

async function startGridCalculation() {{
  const cellSize = parseFloat(document.getElementById('cell-size-input').value);
  const centerLat = parseFloat(document.getElementById('center-lat-input').value);
  const centerLon = parseFloat(document.getElementById('center-lon-input').value);
  const includeTransit = document.getElementById('cb-calc-bkk').checked;
  const bkkDepCount = parseInt(document.getElementById('bkk-dep-select').value, 10) || 1;
  const useCache = document.getElementById('cb-use-grid-cache').checked;

  if (isNaN(cellSize) || cellSize < 1 || cellSize > 10000) {{
    alert('Adj meg érvényes cellaméretet legalább 1 méterrel!');
    return;
  }}
  if (isNaN(centerLat) || isNaN(centerLon)) {{
    alert('Érvénytelen városközpont koordináta!');
    return;
  }}

  const isDeak = Math.abs(centerLat - {ertekelo.DEFAULT_DEST_LAT}) < 0.0002 && Math.abs(centerLon - {ertekelo.DEFAULT_DEST_LON}) < 0.0002;
  const centerName = isDeak ? 'Deák Ferenc tér' : `Egyéni központ (${{centerLat.toFixed(4)}}, ${{centerLon.toFixed(4)}})`;

  clearCellSelection();
  const btn = document.getElementById('btn-calc-grid');
  const stopBtn = document.getElementById('btn-stop-grid');
  btn.disabled = true;
  stopBtn.style.display = 'inline-block';
  stopBtn.disabled = false;

  const pWrap = document.getElementById('progress-wrap');
  const pFill = document.getElementById('progress-fill');
  const pText = document.getElementById('progress-text');
  pWrap.style.display = 'block';
  pFill.style.width = '2%';
  pText.textContent = useCache ? 'Gyorsítótár ellenőrzése / számítás indítása...' : 'Rács generálása és számítás indítása...';
  setTimeout(() => {{ map.invalidateSize(); gridCanvasLayer.redraw(); }}, 50);

  try {{
    const resp = await fetch('/start_grid', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{
        cell_size_m: cellSize,
        center_lat: centerLat,
        center_lon: centerLon,
        center_name: centerName,
        include_transit: includeTransit,
        bkk_dep_count: bkkDepCount,
        use_cache: useCache
      }})
    }});
    const res = await resp.json();
    if (!res.started) {{
      pText.textContent = res.message || 'Nem sikerült elindítani.';
      btn.disabled = false;
      stopBtn.style.display = 'none';
      return;
    }}
    pollGridProgress();
  }} catch (err) {{
    pText.textContent = 'Hiba indításkor: ' + (err.message || err);
    btn.disabled = false;
    stopBtn.style.display = 'none';
  }}
}}

async function stopGridCalculation() {{
  const stopBtn = document.getElementById('btn-stop-grid');
  stopBtn.disabled = true;
  try {{
    await fetch('/stop_grid', {{ method: 'POST' }});
  }} catch (err) {{
    console.error(err);
  }}
}}

function pollGridProgress() {{
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {{
    try {{
      const resp = await fetch('/grid_status');
      const st = await resp.json();
      const pFill = document.getElementById('progress-fill');
      const pText = document.getElementById('progress-text');

      const pct = (typeof st.pct === 'number' && st.pct > 0)
        ? Math.min(100, st.pct)
        : (st.total > 0 ? Math.min(100, Math.round((st.done / st.total) * 100)) : 5);
      pFill.style.width = pct + '%';
      pText.textContent = st.message || `${{st.done}} / ${{st.total}} (${{pct}}%)`;

      if (st.status === 'done') {{
        clearInterval(pollTimer);
        pollTimer = null;
        pFill.style.width = '100%';
        const dataResp = await fetch('/grid_data');
        const gdata = await dataResp.json();
        GRID_CELLS = gdata.cells || [];
        GRID_META = gdata.meta || GRID_META;
        drawGridPolygons();
        recomputeAllGridNormAndTopsis();
        document.getElementById('btn-calc-grid').disabled = false;
        document.getElementById('btn-stop-grid').style.display = 'none';
        document.getElementById('hover-info').textContent = 'Számítás kész! Kattints bármelyik négyzetre a részletes adatokhoz.';
        setTimeout(() => {{ map.invalidateSize(); gridCanvasLayer.redraw(); }}, 50);
      }} else if (st.status === 'error') {{
        clearInterval(pollTimer);
        pollTimer = null;
        document.getElementById('btn-calc-grid').disabled = false;
        document.getElementById('btn-stop-grid').style.display = 'none';
      }}
    }} catch (err) {{
      console.error(err);
    }}
  }}, 250);
}}

function clearFlash() {{
  activeRouteKey = null;
  flashRingGroup.clearLayers();
  document.querySelectorAll('.route-chip').forEach(el => el.classList.remove('active'));
  markerEntries.forEach(entry => {{
    entry.marker.setIcon(makeStopIcon(entry.stop.layer, 'normal'));
    entry.marker.setZIndexOffset(entry.stop.layer === 'walk_10m_fast' ? 600 : 500);
  }});
}}

function clearAreaSelectionOnly() {{
  if (areaDrawMode) toggleAreaDrawMode(false);
  areaVertices = [];
  selectedAreaPoly = null;
  selectedAreaIndices = [];
  selectedAreaName = '';
  areaDrawGroup.clearLayers();
  areaSelectionGroup.clearLayers();
  renderSavedAreasList();
}}

function clearCellSelection() {{
  clearAreaSelectionOnly();
  selectedCellId = null;
  selectedCellDetails = null;
  setSelectedCellOutline(null);
  clearFlash();
  centerMarkerGroup.clearLayers();
  stopsLayerGroup.clearLayers();
  poiLayerGroup.clearLayers();
  markerEntries = [];
  document.getElementById('detail-layers-box').style.display = 'none';
  document.getElementById('poi-layers-container').innerHTML = '';
  renderDefaultSummary();
}}

function formatHighlightedRoutes(s) {{
  const relSet = new Set((s.relevant_routes || '').split(',').map(x => x.trim()).filter(Boolean));
  const allList = (s.all_routes || '').split(',').map(x => x.trim()).filter(Boolean);
  if (allList.length === 0) return '–';
  return allList.map(r => relSet.has(r) ? `<strong>${{r}}</strong>` : r).join(', ');
}}

function flashRouteStops(routeKey, modeLabel, code) {{
  if (activeRouteKey === routeKey) {{
    clearFlash();
    document.getElementById('hover-info').innerHTML = 'Kiemelés törölve.';
    return;
  }}
  clearFlash();
  activeRouteKey = routeKey;
  document.querySelectorAll('.route-chip').forEach(el => {{
    if (el.dataset.routeKey === routeKey) el.classList.add('active');
  }});

  const matching = markerEntries.filter(entry =>
    Array.isArray(entry.stop.route_keys) && entry.stop.route_keys.includes(routeKey)
  );
  const boundsPts = [];
  matching.forEach(entry => {{
    const s = entry.stop;
    boundsPts.push([s.lat, s.lon]);
    entry.marker.setIcon(makeStopIcon(entry.stop.layer, 'flash'));
    entry.marker.setZIndexOffset(1000);
    const pulseIcon = L.divIcon({{
      className: 'flash-marker',
      html: `<div style="width:20px;height:20px;margin-left:-10px;margin-top:-10px;border-radius:50%;border:3px solid #facc15;background:rgba(250,204,21,0.35);box-sizing:border-box;"></div>`,
      iconSize: [20, 20],
      iconAnchor: [10, 10]
    }});
    L.marker([s.lat, s.lon], {{ icon: pulseIcon, interactive: false }}).addTo(flashRingGroup);
  }});

  if (boundsPts.length > 0) {{
    map.fitBounds(L.latLngBounds(boundsPts).pad(0.25), {{ maxZoom: 16 }});
  }}

  document.getElementById('hover-info').innerHTML =
    `<div>Kiválasztott viszonylat: <strong>${{modeLabel}} – ${{code}}</strong> (${{matching.length}} elérhető megállóban áll meg)</div>`;
}}

function renderGroupedRoutesHtml(groupedRoutes) {{
  if (!groupedRoutes || groupedRoutes.length === 0) {{
    return `<div class="mode-group"><div class="mode-title"><span>Elérhető egyedi viszonylatok</span><span>0 db</span></div><div style="color:#6b7280;">Nincs elérhető viszonylat.</div></div>`;
  }}
  const groupsHtml = groupedRoutes.map(g => {{
    const chips = g.routes.map(r => {{
      const safeLabel = (g.label || '').replace(/'/g, "\\'");
      const safeCode = (r.code || '').replace(/'/g, "\\'");
      const safeKey = (r.key || '').replace(/'/g, "\\'");
      return `<span class="route-chip" data-route-key="${{r.key}}" title="${{r.stop_count}} megálló" onclick="flashRouteStops('${{safeKey}}', '${{safeLabel}}', '${{safeCode}}')">${{r.code}} <span style="font-weight:normal;opacity:0.75;">(${{r.stop_count}})</span></span>`;
    }}).join('');
    return `<div style="margin-bottom:8px;"><div class="mode-title"><span>${{g.label}}</span><span>${{g.routes.length}} db</span></div><div class="route-chips">${{chips}}</div></div>`;
  }}).join('');
  return `<div class="mode-group"><div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;"><strong>Egyedi viszonylatok (mód szerint)</strong><button type="button" class="clear-flash-btn" onclick="clearFlash()">Kiemelés törlése</button></div>${{groupsHtml}}</div>`;
}}

async function selectGridCell(cell) {{
  clearAreaSelectionOnly();
  selectedCellId = cell.id;
  setSelectedCellOutline(cell);
  setHoverCellOutline(null);

  centerMarkerGroup.clearLayers();
  L.marker([cell.center_lat, cell.center_lon]).addTo(centerMarkerGroup)
    .bindPopup(`<b>${{cell.label}} középpont</b><br>${{cell.center_lat}}, ${{cell.center_lon}}`);

  document.getElementById('hover-info').textContent = `Adatok lekérése: ${{cell.label}}...`;

  try {{
    const resp = await fetch('/select_cell', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ cell_id: cell.id }})
    }});
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const d = await resp.json();
    if (d.error) throw new Error(d.error);

    const trObj = d.transit || {{}};
    const stObj = d.stops || {{}};
    const wsObj = d.walkscore || {{}};
    const tt = trObj.no_route ? null : trObj.TT_mean_min;
    const tf = trObj.no_route ? null : trObj.Transf_mean;
    const res = computeNormAndTopsisJS(tt, tf, stObj.stops_total, stObj.routes_total, wsObj.score);
    d.norm = res.norm;
    d.scores = res.scores;

    selectedCellDetails = d;
    renderCellDetails(d, true);
    map.setView([d.origin_lat, d.origin_lon], Math.max(map.getZoom(), 13));
    document.getElementById('hover-info').innerHTML = `<strong>${{cell.label}}</strong> betöltve (${{d.elapsed_s}} mp).`;
  }} catch (err) {{
    document.getElementById('hover-info').textContent = 'Hiba: ' + (err.message || err);
  }}
}}

function renderCellDetails(d, rebuildMapMarkers = true) {{
  const tr = d.transit;
  const st = d.stops;
  const ws = d.walkscore || {{ available: false, score: null, used_pois: [], note: '', structure: null }};
  const norm = d.norm || {{ tt: 0, transf: 0, stops: 0, routes: 0, ws: 0 }};
  const sc = d.scores || {{ semleges: 0, poi: 0, varoskozpont: 0 }};
  const walkOnly = Boolean(tr.walk_only);
  const noRoute = Boolean(tr.no_route || tr.TT_mean_min === null || tr.TT_mean_min === undefined);

  const ttVal = walkOnly ? `${{tr.walk_only_min}} p*` : (noRoute ? '–' : `${{tr.TT_mean_min}} p`);
  const trVal = noRoute ? '–' : `${{tr.Transf_mean}}`;
  const stVal = `${{st.stops_total}} db`;
  const rtVal = `${{st.routes_total}} db`;
  const wsVal = (ws.available && ws.score !== null) ? `${{ws.score}}` : 'N/A';

  const ttSummary = walkOnly
    ? `Csak gyaloglás (${{tr.walk_only_min}} perc, r = 0.00)`
    : (noRoute ? 'Nincs találat (r = 0.00)' : `${{tr.TT_mean_min}} / ${{tr.TT_median_min}} perc`);
  const trSummary = noRoute ? 'Nincs járat (r = 0.00)' : `${{tr.Transf_mean}} / ${{tr.Transf_median}}`;

  const rows = ((tr.runs || []).length)
    ? tr.runs.map(r => {{
        const routeTxt = (r.routes && r.routes.length)
          ? r.routes.join(' → ')
          : '<span style="color:#b91c1c;font-weight:bold;">Csak gyaloglás (nincs járat)</span>';
        return `<tr><td>${{r.departure_time}}</td><td>${{r.travel_time_min}} perc</td><td>${{r.walk_only ? '–' : r.transfers}}</td><td>${{routeTxt}}</td></tr>`;
      }}).join('')
    : `<tr><td colspan="4" style="color:#b91c1c;">A BKK API nem adott útvonaltervet erre a pontra (0 pont).</td></tr>`;

  const sInfo = ws.structure;
  const wsDetailHtml = ws.available
    ? `<div class="kpi-row"><span>Walk Score (alap / levonás):</span><strong>${{ws.score}} (${{ws.base_score}} / -${{sInfo ? sInfo.total_deduction_pct : 0}}%)</strong></div>` +
      (sInfo ? `<div class="kpi-row"><span>1,6 km utcaszerkezet:</span><span>${{sInfo.intersection_density_km2}} ker./km², ${{sInfo.avg_block_len_m}} m</span></div>` : '')
    : `<div class="kpi-row"><span>Walk Score:</span><span style="color:#6b7280;">${{ws.note || 'N/A'}}</span></div>`;

  document.getElementById('summary-card').innerHTML = `
    <div class="scenario-strip">
      <div class="sc-box ${{appMode === 'grid' && activeMetric === 'topsis_semleges' ? 'active' : ''}}">
        <div class="sc-lbl">Semleges (C<sub>i</sub>)</div>
        <div class="sc-val">${{Number(sc.semleges).toFixed(3)}}</div>
      </div>
      <div class="sc-box ${{appMode === 'grid' && activeMetric === 'topsis_poi' ? 'active' : ''}}">
        <div class="sc-lbl">WS orient. (C<sub>i</sub>)</div>
        <div class="sc-val">${{Number(sc.poi).toFixed(3)}}</div>
      </div>
      <div class="sc-box ${{appMode === 'grid' && activeMetric === 'topsis_varoskozpont' ? 'active' : ''}}">
        <div class="sc-lbl">Központ or. (C<sub>i</sub>)</div>
        <div class="sc-val">${{Number(sc.varoskozpont).toFixed(3)}}</div>
      </div>
    </div>
    <div class="top-indicators">
      <div class="ind-cell"><div class="ind-lbl">Menetidő</div><div class="ind-val">${{ttVal}}</div><div class="ind-norm">r=${{Number(norm.tt).toFixed(2)}}</div></div>
      <div class="ind-cell"><div class="ind-lbl">Átszállás</div><div class="ind-val">${{trVal}}</div><div class="ind-norm">r=${{Number(norm.transf).toFixed(2)}}</div></div>
      <div class="ind-cell"><div class="ind-lbl">Megállók</div><div class="ind-val">${{stVal}}</div><div class="ind-norm">r=${{Number(norm.stops).toFixed(2)}}</div></div>
      <div class="ind-cell"><div class="ind-lbl">Viszonylat</div><div class="ind-val">${{rtVal}}</div><div class="ind-norm">r=${{Number(norm.routes).toFixed(2)}}</div></div>
      <div class="ind-cell"><div class="ind-lbl">Walk Score</div><div class="ind-val">${{wsVal}}</div><div class="ind-norm">r=${{Number(norm.ws).toFixed(2)}}</div></div>
    </div>
    ${{renderModeBreakdownPillsHtml(st.grouped_routes || [])}}
    <h3>${{d.point_label}}</h3>
    <div class="kpi-row"><span>Célpont:</span><strong>${{d.dest_name}}</strong></div>
    <div class="kpi-row"><span>Busz, troli, villamos (≤ 5 p) / Metró, HÉV, vasút (≤ 10 p):</span><strong>${{st.stops_5m_no_fast}} db / ${{st.stops_10m_fast}} db</strong></div>
    <div class="kpi-row"><span>Utazási idő (átlag / medián):</span><strong>${{ttSummary}}</strong></div>
    <div class="kpi-row"><span>Átszállás (átlag / medián):</span><strong>${{trSummary}}</strong></div>
    ${{wsDetailHtml}}
    <table>
      <thead><tr><th>Indulás</th><th>Idő</th><th>Átsz.</th><th>Járatok</th></tr></thead>
      <tbody>${{rows}}</tbody>
    </table>
    ${{renderGroupedRoutesHtml(st.grouped_routes || [])}}
  `;

  if (!rebuildMapMarkers) {{
    return;
  }}

  document.getElementById('detail-layers-box').style.display = 'block';
  clearFlash();
  stopsLayerGroup.clearLayers();
  poiLayerGroup.clearLayers();
  markerEntries = [];

  const counts = {{ walk_5m_no_fast: 0, walk_10m_fast: 0 }};
  const statusGroups = {{
    walk_5m_no_fast: L.layerGroup(),
    walk_10m_fast: L.layerGroup()
  }};
  const hoverBox = document.getElementById('hover-info');

  (st.map_stops || []).forEach(s => {{
    const ly = s.layer;
    if (!statusGroups[ly]) return;
    counts[ly] += 1;
    const walkInfo = (s.walk_sec !== null && s.walk_sec !== undefined) ? `Sétával: ${{s.walk_sec}} mp<br>` : '';
    const routesHtml = formatHighlightedRoutes(s);
    const m = L.marker([s.lat, s.lon], {{
      icon: makeStopIcon(ly, 'normal'),
      zIndexOffset: ly === 'walk_10m_fast' ? 600 : 500
    }}).bindPopup(
      `<b>${{s.name}}</b><br>` + walkInfo +
      `Releváns: <strong>${{s.relevant_routes || '–'}}</strong><br>` +
      `Viszonylatok: ${{routesHtml}}`
    );
    m.on('click', function(ev) {{
      suppressNextMapClick = true;
      L.DomEvent.stopPropagation(ev);
    }});
    m.on('mouseover', function() {{
      if (!activeRouteKey) {{
        this.setIcon(makeStopIcon(ly, 'hover'));
        this.setZIndexOffset(900);
      }}
      hoverBox.innerHTML =
        `<div><strong>${{s.name}}</strong>` +
        ((s.walk_sec !== null && s.walk_sec !== undefined) ? ` (${{s.walk_sec}} mp)` : '') +
        `</div><div>Viszonylatok: ${{routesHtml}}</div>`;
    }});
    m.on('mouseout', function() {{
      if (!activeRouteKey) {{
        this.setIcon(makeStopIcon(ly, 'normal'));
        this.setZIndexOffset(ly === 'walk_10m_fast' ? 600 : 500);
      }}
    }});
    markerEntries.push({{ stop: s, marker: m }});
    statusGroups[ly].addLayer(m);
  }});

  Object.keys(counts).forEach(k => {{
    const el = document.getElementById('c-' + k);
    if (el) el.textContent = `(${{counts[k]}})`;
  }});

  document.querySelectorAll('.st-cb').forEach(cb => {{
    const k = cb.dataset.st;
    if (cb.checked) stopsLayerGroup.addLayer(statusGroups[k]);
    cb.onchange = () => {{
      if (cb.checked) stopsLayerGroup.addLayer(statusGroups[k]);
      else stopsLayerGroup.removeLayer(statusGroups[k]);
    }};
  }});

  const poiContainer = document.getElementById('poi-layers-container');
  poiContainer.innerHTML = '';
  const poiByCat = {{}};
  (ws.used_pois || []).forEach(p => {{
    if (!poiByCat[p.category]) {{
      poiByCat[p.category] = {{ label: p.category_label, color: p.color, items: [] }};
    }}
    poiByCat[p.category].items.push(p);
  }});

  const catGroups = {{}};
  Object.keys(poiByCat).forEach(catKey => {{
    const cg = poiByCat[catKey];
    const grp = L.layerGroup();
    cg.items.forEach(p => {{
      const pm = L.circleMarker([p.lat, p.lon], {{
        radius: 5.2, color: '#ffffff', weight: 1.4, fillColor: cg.color, fillOpacity: 0.92
      }}).bindPopup(
        `<b>${{p.name}}</b><br>` +
        `Kategória: <strong>${{cg.label}}</strong><br>` +
        `Gyalogos táv: ${{p.dist_m}} m (${{p.walk_sec}} mp)<br>` +
        `f(d): ${{p.f_d}} | w: ${{p.w_kr}} | Hozzájárulás: <strong>${{p.contrib_raw}}</strong>`
      );
      pm.on('click', function(ev) {{
        suppressNextMapClick = true;
        L.DomEvent.stopPropagation(ev);
      }});
      pm.on('mouseover', function() {{
        hoverBox.innerHTML =
          `<div><strong>${{p.name}}</strong> – <strong>${{cg.label}}</strong> (${{p.dist_m}} m)</div>` +
          `<div>f(d) = ${{p.f_d}}, w = ${{p.w_kr}}, beszámított súly = <strong>${{p.contrib_raw}}</strong></div>`;
      }});
      grp.addLayer(pm);
    }});
    catGroups[catKey] = grp;

    const row = document.createElement('div');
    row.className = 'l-row';
    row.innerHTML = `<label title="${{cg.label}}"><input type="checkbox" class="poi-cb" data-cat="${{catKey}}" checked> <span class="dot" style="background:${{cg.color}};"></span> <span class="poi-lbl-txt">${{cg.label}}</span></label><span class="poi-cnt">(${{cg.items.length}})</span>`;
    poiContainer.appendChild(row);
  }});

  document.querySelectorAll('.poi-cb').forEach(cb => {{
    const ck = cb.dataset.cat;
    if (cb.checked) poiLayerGroup.addLayer(catGroups[ck]);
    cb.onchange = () => {{
      if (cb.checked) poiLayerGroup.addLayer(catGroups[ck]);
      else poiLayerGroup.removeLayer(catGroups[ck]);
    }};
  }});
}}

// ==============================================================================
// TÖBBCELLÁS VÁROSRÉSZ-KIJELÖLŐ (POLIGON), MEDIÁN-DIAGNÓZIS ÉS SZIMULÁTOR
// ==============================================================================
function toggleAreaDrawMode(forceVal) {{
  if (appMode !== 'grid' || !GRID_CELLS || GRID_CELLS.length === 0) {{
    if (forceVal !== false) alert('Előbb tölts be egy rácsot (Számolás indítása)!');
    return;
  }}
  const nextState = (typeof forceVal === 'boolean') ? forceVal : !areaDrawMode;
  areaDrawMode = nextState;

  const btn = document.getElementById('btn-area-draw');
  const finBtn = document.getElementById('btn-area-finish');

  if (areaDrawMode) {{
    togglePickCenterMode(false);
    areaVertices = [];
    areaDrawGroup.clearLayers();
    areaSelectionGroup.clearLayers();
    selectedAreaPoly = null;
    selectedAreaIndices = [];
    if (map.doubleClickZoom) map.doubleClickZoom.disable();
    if (btn) {{
      btn.classList.add('active');
      btn.textContent = '✕ Mégse';
    }}
    if (finBtn) finBtn.style.display = 'inline-block';
    map.getContainer().style.cursor = 'crosshair';
    document.getElementById('hover-info').innerHTML =
      '<strong>Terület kijelölése:</strong> kattints a városrész sarkaira a térképen (min. 3 pont)! ' +
      'Lezárás: <strong>dupla kattintás</strong>, az <strong>első pontra kattintás</strong>, vagy a <strong>✓ Lezárás</strong> gomb. (Esc = mégse, Backspace = visszavonás)';
  }} else {{
    if (map.doubleClickZoom) map.doubleClickZoom.enable();
    if (btn) {{
      btn.classList.remove('active');
      btn.textContent = '⬠ Terület kijelölése';
    }}
    if (finBtn) finBtn.style.display = 'none';
    map.getContainer().style.cursor = '';
    areaDrawGroup.clearLayers();
  }}
}}

function addAreaVertex(latlng) {{
  // Ha legalább 3 pont van és közel kattintott az első ponthoz, zárjuk le
  if (areaVertices.length >= 3) {{
    const pFirst = map.latLngToContainerPoint(areaVertices[0]);
    const pCur = map.latLngToContainerPoint(latlng);
    if (pFirst.distanceTo(pCur) < 16) {{
      finishAreaPolygon();
      return;
    }}
  }}
  areaVertices.push([latlng.lat, latlng.lng]);
  redrawAreaDraft();
}}

function redrawAreaDraft() {{
  areaDrawGroup.clearLayers();
  if (areaVertices.length === 0) return;

  if (areaVertices.length >= 3) {{
    L.polygon(areaVertices, {{
      color: '#1d4ed8', weight: 2.2, dashArray: '5,4',
      fillColor: '#3b82f6', fillOpacity: 0.14, interactive: false
    }}).addTo(areaDrawGroup);
  }} else if (areaVertices.length === 2) {{
    L.polyline(areaVertices, {{
      color: '#1d4ed8', weight: 2.2, dashArray: '5,4', interactive: false
    }}).addTo(areaDrawGroup);
  }}

  areaVertices.forEach((pt, idx) => {{
    L.circleMarker(pt, {{
      radius: idx === 0 ? 6 : 4.5,
      color: idx === 0 ? '#1e3a8a' : '#2563eb',
      weight: 2,
      fillColor: idx === 0 ? '#facc15' : '#ffffff',
      fillOpacity: 1.0,
      interactive: false
    }}).addTo(areaDrawGroup);
  }});

  document.getElementById('hover-info').innerHTML =
    `<strong>Terület kijelölése:</strong> ${{areaVertices.length}} sarokpont kijelölve. ` +
    (areaVertices.length >= 3 ? 'Kattints a sárga kezdőpontra, duplán a térképre, vagy a <strong>✓ Lezárás</strong> gombra!' : 'Jelölj ki még legalább ' + (3 - areaVertices.length) + ' pontot.');
}}

function pointInPolygonLatLon(lat, lon, poly) {{
  let inside = false;
  for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {{
    const yi = poly[i][0], xi = poly[i][1];
    const yj = poly[j][0], xj = poly[j][1];
    const intersect = ((yi > lat) !== (yj > lat)) &&
      (lon < ((xj - xi) * (lat - yi)) / ((yj - yi) || 1e-12) + xi);
    if (intersect) inside = !inside;
  }}
  return inside;
}}

function applyAreaPolygon(poly, opts = {{}}) {{
  if (!GRID_CELLS || GRID_CELLS.length === 0) {{
    alert('Előbb tölts be egy rácsot (Számolás indítása)!');
    return false;
  }}
  if (!Array.isArray(poly) || poly.length < 3) {{
    alert('Érvénytelen poligon (legalább 3 sarokpont szükséges).');
    return false;
  }}

  if (areaDrawMode) toggleAreaDrawMode(false);

  // Bounding box a villámgyors előszűréshez
  let minLat = Infinity, maxLat = -Infinity, minLon = Infinity, maxLon = -Infinity;
  for (let k = 0; k < poly.length; k++) {{
    if (poly[k][0] < minLat) minLat = poly[k][0];
    if (poly[k][0] > maxLat) maxLat = poly[k][0];
    if (poly[k][1] < minLon) minLon = poly[k][1];
    if (poly[k][1] > maxLon) maxLon = poly[k][1];
  }}

  const insideIdx = [];
  for (let i = 0; i < GRID_CELLS.length; i++) {{
    const c = GRID_CELLS[i];
    const lat = Number(c.center_lat);
    const lon = Number(c.center_lon);
    if (lat < minLat || lat > maxLat || lon < minLon || lon > maxLon) continue;
    if (pointInPolygonLatLon(lat, lon, poly)) {{
      insideIdx.push(i);
    }}
  }}

  if (insideIdx.length === 0) {{
    document.getElementById('hover-info').innerHTML = 'A kijelölt poligonba nem esett egyetlen rácscella középpontja sem.';
    return false;
  }}

  // Egycellás kijelölés törlése
  selectedCellId = null;
  selectedCellDetails = null;
  setSelectedCellOutline(null);
  clearFlash();
  centerMarkerGroup.clearLayers();
  stopsLayerGroup.clearLayers();
  poiLayerGroup.clearLayers();
  markerEntries = [];
  document.getElementById('detail-layers-box').style.display = 'none';
  document.getElementById('poi-layers-container').innerHTML = '';

  selectedAreaPoly = poly.map(pt => [Number(pt[0]), Number(pt[1])]);
  selectedAreaIndices = insideIdx;
  selectedAreaName = opts.name ? String(opts.name) : '';

  const sd = opts.simDelta || null;
  areaSimDelta = {{
    dTT: sd ? (Number(sd.dTT) || 0) : 0,
    dTr: sd ? (Number(sd.dTr) || 0) : 0,
    dSt: sd ? (Number(sd.dSt) || 0) : 0,
    dRt: sd ? (Number(sd.dRt) || 0) : 0,
    dWS: sd ? (Number(sd.dWS) || 0) : 0
  }};

  areaSelectionGroup.clearLayers();
  const polyLayer = L.polygon(selectedAreaPoly, {{
    color: '#0f172a',
    weight: 2.6,
    dashArray: '6,4',
    fillColor: '#2563eb',
    fillOpacity: 0.08,
    interactive: false
  }}).addTo(areaSelectionGroup);

  if (opts.fitBounds) {{
    map.fitBounds(polyLayer.getBounds().pad(0.28), {{ maxZoom: 15 }});
  }}

  const titlePrefix = selectedAreaName ? `<strong>${{selectedAreaName}}</strong>` : '<strong>Városrész kijelölve</strong>';
  document.getElementById('hover-info').innerHTML =
    `${{titlePrefix}}: ${{insideIdx.length}} rácscella. A jobb oldali panelen látod a mediánokat és a beruházási szimulátort.`;
  renderSavedAreasList();
  renderAreaAnalysis();
  return true;
}}

function finishAreaPolygon() {{
  if (areaVertices.length < 3) {{
    alert('Legalább 3 sarokpont szükséges egy terület kijelöléséhez!');
    return;
  }}
  const poly = areaVertices.slice();
  applyAreaPolygon(poly, {{ name: '', simDelta: null, fitBounds: false }});
}}

function escapeHtmlBasic(str) {{
  return String(str || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}}

function renderSavedAreasList() {{
  const listEl = document.getElementById('saved-areas-list');
  const cntEl = document.getElementById('saved-areas-cnt');
  if (cntEl) cntEl.textContent = `(${{(SAVED_AREAS || []).length}})`;
  if (!listEl) return;

  if (!SAVED_AREAS || SAVED_AREAS.length === 0) {{
    listEl.innerHTML = '<div style="font-size:11px; color:#6b7280; line-height:1.35;">Még nincs mentett terület. Rajzolj ki egy városrészt a <strong>⬠ Terület kijelölése</strong> gombbal, majd kattints a <strong>Mentés</strong> gombra!</div>';
    return;
  }}

  listEl.innerHTML = SAVED_AREAS.map(a => {{
    const isAct = selectedAreaName && a.name === selectedAreaName;
    const safeId = escapeHtmlBasic(a.id);
    const safeName = escapeHtmlBasic(a.name);
    const ptsCnt = Array.isArray(a.polygon) ? a.polygon.length : 0;
    return `
      <div class="saved-area-row ${{isAct ? 'active' : ''}}">
        <span class="saved-area-name" title="Kattints a betöltéshez és ránagyításhoz" onclick="loadSavedAreaById('${{safeId}}')">${{safeName}}</span>
        <span class="saved-area-meta">${{ptsCnt}} p.</span>
        <button type="button" class="sec-btn" style="padding:1px 6px; font-size:10.5px;" onclick="loadSavedAreaById('${{safeId}}')">Betölt</button>
        <button type="button" class="sec-btn" style="padding:1px 5px; font-size:10.5px; color:#b91c1c;" title="Mentett terület törlése" onclick="deleteSavedAreaById('${{safeId}}')">✕</button>
      </div>
    `;
  }}).join('');
}}

function loadSavedAreaById(areaId) {{
  const item = (SAVED_AREAS || []).find(a => a.id === areaId);
  if (!item) return;
  applyAreaPolygon(item.polygon, {{
    name: item.name,
    simDelta: item.sim_delta || null,
    fitBounds: true
  }});
}}

async function saveCurrentAreaPrompt() {{
  if (!selectedAreaPoly || selectedAreaPoly.length < 3) {{
    alert('Nincs kijelölt terület a mentéshez.');
    return;
  }}
  const defName = selectedAreaName || '';
  const name = prompt('Add meg a városrész / kijelölés nevét (azonos névvel felülírja a korábbit):', defName);
  if (name === null) return;
  const cleanName = name.trim();
  if (!cleanName) {{
    alert('Adj meg egy nem üres nevet!');
    return;
  }}

  try {{
    const resp = await fetch('/save_area', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{
        name: cleanName,
        polygon: selectedAreaPoly,
        sim_delta: areaSimDelta
      }})
    }});
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const res = await resp.json();
    if (res.error) throw new Error(res.error);

    SAVED_AREAS = res.areas || SAVED_AREAS;
    selectedAreaName = cleanName;
    const det = document.getElementById('saved-areas-details');
    if (det) det.open = true;
    renderSavedAreasList();
    renderAreaAnalysis();
    document.getElementById('hover-info').innerHTML = `<strong>${{escapeHtmlBasic(cleanName)}}</strong> elmentve a lemezre (poligon + szimulációs értékek).`;
  }} catch (err) {{
    alert('Mentési hiba: ' + (err.message || err));
  }}
}}

async function deleteSavedAreaById(areaId) {{
  const item = (SAVED_AREAS || []).find(a => a.id === areaId);
  const lbl = item ? item.name : areaId;
  if (!confirm(`Biztosan törlöd a mentett területet: "${{lbl}}"?`)) return;

  try {{
    const resp = await fetch('/delete_area', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ id: areaId }})
    }});
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const res = await resp.json();
    if (res.error) throw new Error(res.error);

    SAVED_AREAS = res.areas || [];
    if (item && selectedAreaName === item.name) {{
      selectedAreaName = '';
      if (selectedAreaIndices.length > 0) renderAreaAnalysis();
    }}
    renderSavedAreasList();
  }} catch (err) {{
    alert('Törlési hiba: ' + (err.message || err));
  }}
}}

map.on('dblclick', function(e) {{
  if (areaDrawMode && appMode === 'grid') {{
    L.DomEvent.stop(e);
    if (areaVertices.length >= 3) {{
      // A dupla kattintás előtti két click néha duplikálja az utolsó pontot -> takarítás
      if (areaVertices.length >= 4) {{
        const a = areaVertices[areaVertices.length - 1];
        const b = areaVertices[areaVertices.length - 2];
        if (Math.abs(a[0] - b[0]) < 1e-6 && Math.abs(a[1] - b[1]) < 1e-6) {{
          areaVertices.pop();
        }}
      }}
      finishAreaPolygon();
    }}
  }}
}});

document.addEventListener('keydown', function(ev) {{
  if (!areaDrawMode) return;
  if (ev.key === 'Escape') {{
    toggleAreaDrawMode(false);
    document.getElementById('hover-info').innerHTML = 'Terület kijelölése megszakítva.';
  }} else if (ev.key === 'Backspace' && areaVertices.length > 0) {{
    ev.preventDefault();
    areaVertices.pop();
    redrawAreaDraft();
  }}
}});

function jsQuantile(sortedArr, q) {{
  if (!sortedArr || sortedArr.length === 0) return null;
  const pos = (sortedArr.length - 1) * q;
  const base = Math.floor(pos);
  const rest = pos - base;
  if (sortedArr[base + 1] !== undefined) {{
    return sortedArr[base] + rest * (sortedArr[base + 1] - sortedArr[base]);
  }}
  return sortedArr[base];
}}

function jsStats(arr) {{
  const clean = arr.filter(v => v !== null && v !== undefined && !isNaN(v)).sort((a, b) => a - b);
  if (clean.length === 0) return {{ q25: null, med: null, q75: null, mean: null, cnt: 0 }};
  let s = 0;
  for (let i = 0; i < clean.length; i++) s += clean[i];
  return {{
    q25: jsQuantile(clean, 0.25),
    med: jsQuantile(clean, 0.50),
    q75: jsQuantile(clean, 0.75),
    mean: s / clean.length,
    cnt: clean.length
  }};
}}

let _lastAreaCopyText = '';

function copyAreaStatsToClipboard() {{
  if (!_lastAreaCopyText) return;
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(_lastAreaCopyText).then(() => {{
      const b = document.getElementById('btn-copy-area');
      if (b) {{ b.textContent = '✓ Kimásolva'; setTimeout(() => {{ b.textContent = 'Másolás'; }}, 1400); }}
    }});
  }} else {{
    prompt('Másold ki az adatokat:', _lastAreaCopyText);
  }}
}}

function onAreaSimInput() {{
  const g = (id) => {{
    const el = document.getElementById(id);
    const v = el ? parseFloat(el.value) : 0;
    return isNaN(v) ? 0 : v;
  }};
  areaSimDelta = {{
    dTT: g('asim-dtt'),
    dTr: g('asim-dtr'),
    dSt: g('asim-dst'),
    dRt: g('asim-drt'),
    dWS: g('asim-dws')
  }};
  updateAreaSimResultsDOM();
}}

function resetAreaSim() {{
  areaSimDelta = {{ dTT: 0, dTr: 0, dSt: 0, dRt: 0, dWS: 0 }};
  ['asim-dtt', 'asim-dtr', 'asim-dst', 'asim-drt', 'asim-dws'].forEach(id => {{
    const el = document.getElementById(id);
    if (el) el.value = '0';
  }});
  updateAreaSimResultsDOM();
}}

function getSelectedAreaCells() {{
  return selectedAreaIndices.map(i => GRID_CELLS[i]).filter(Boolean);
}}

function computeAreaSimPayload(cells) {{
  const dTT = areaSimDelta.dTT || 0;
  const dTr = areaSimDelta.dTr || 0;
  const dSt = areaSimDelta.dSt || 0;
  const dRt = areaSimDelta.dRt || 0;
  const dWS = areaSimDelta.dWS || 0;

  const scKeys = ['semleges', 'poi', 'varoskozpont'];
  const beforeArr = {{ semleges: [], poi: [], varoskozpont: [] }};
  const afterArr  = {{ semleges: [], poi: [], varoskozpont: [] }};
  const ge40B     = {{ semleges: 0, poi: 0, varoskozpont: 0 }};
  const ge40A     = {{ semleges: 0, poi: 0, varoskozpont: 0 }};
  const ge50B     = {{ semleges: 0, poi: 0, varoskozpont: 0 }};
  const ge50A     = {{ semleges: 0, poi: 0, varoskozpont: 0 }};
  const n = cells.length;

  for (let i = 0; i < n; i++) {{
    const c = cells[i];
    const tt0 = c.bkk_no_route ? null : c.tt_mean_min;
    const tr0 = c.bkk_no_route ? null : c.transf_mean;
    const st0 = Number(c.stops_total || 0);
    const rt0 = Number(c.routes_total || 0);
    const ws0 = Number(c.walkscore || 0);

    const tt1 = (tt0 === null || tt0 === undefined) ? null : Math.max(0, Number(tt0) + dTT);
    const tr1 = (tr0 === null || tr0 === undefined) ? null : Math.max(0, Number(tr0) + dTr);
    const st1 = Math.max(0, st0 + dSt);
    const rt1 = Math.max(0, rt0 + dRt);
    const ws1 = Math.max(0, Math.min(100, ws0 + dWS));

    const resAfter = computeNormAndTopsisJS(tt1, tr1, st1, rt1, ws1);

    for (let k = 0; k < scKeys.length; k++) {{
      const sk = scKeys[k];
      const cb = c.scores ? Number(c.scores[sk] || 0) : 0;
      const ca = Number(resAfter.scores[sk] || 0);
      beforeArr[sk].push(cb);
      afterArr[sk].push(ca);
      if (cb >= 0.40) ge40B[sk] += 1;
      if (ca >= 0.40) ge40A[sk] += 1;
      if (cb >= 0.50) ge50B[sk] += 1;
      if (ca >= 0.50) ge50A[sk] += 1;
    }}
  }}

  const out = {{}};
  scKeys.forEach(sk => {{
    const sB = jsStats(beforeArr[sk]);
    const sA = jsStats(afterArr[sk]);
    const medB = sB.med || 0;
    const medA = sA.med || 0;
    const meanB = sB.mean || 0;
    const meanA = sA.mean || 0;
    out[sk] = {{
      medB, medA, dMed: medA - medB,
      meanB, meanA, dMean: meanA - meanB,
      ge40PctB: n > 0 ? 100 * ge40B[sk] / n : 0,
      ge40PctA: n > 0 ? 100 * ge40A[sk] / n : 0,
      ge50PctB: n > 0 ? 100 * ge50B[sk] / n : 0,
      ge50PctA: n > 0 ? 100 * ge50A[sk] / n : 0
    }};
  }});

  return {{ sc: out }};
}}

function renderAreaAnalysis() {{
  if (!selectedAreaIndices || selectedAreaIndices.length === 0) {{
    renderDefaultSummary();
    return;
  }}

  const cells = getSelectedAreaCells();
  const n = cells.length;
  const cellSizeM = Number(GRID_META.cell_size_m) || 100;
  const areaKm2 = (n * cellSizeM * cellSizeM) / 1e6;

  let noRouteCnt = 0;
  const ttArr = [], trArr = [], stArr = [], rtArr = [], wsArr = [];
  const rTt = [], rTr = [], rSt = [], rRt = [], rWs = [];
  const scSem = [], scPoi = [], scVk = [];

  for (let i = 0; i < n; i++) {{
    const c = cells[i];
    if (c.bkk_no_route) {{
      noRouteCnt++;
    }} else {{
      if (c.tt_mean_min !== null && c.tt_mean_min !== undefined) ttArr.push(Number(c.tt_mean_min));
      if (c.transf_mean !== null && c.transf_mean !== undefined) trArr.push(Number(c.transf_mean));
    }}
    stArr.push(Number(c.stops_total || 0));
    rtArr.push(Number(c.routes_total || 0));
    if (c.walkscore !== null && c.walkscore !== undefined) wsArr.push(Number(c.walkscore));

    if (c.norm) {{
      rTt.push(Number(c.norm.tt || 0));
      rTr.push(Number(c.norm.transf || 0));
      rSt.push(Number(c.norm.stops || 0));
      rRt.push(Number(c.norm.routes || 0));
      rWs.push(Number(c.norm.ws || 0));
    }}
    if (c.scores) {{
      scSem.push(Number(c.scores.semleges || 0));
      scPoi.push(Number(c.scores.poi || 0));
      scVk.push(Number(c.scores.varoskozpont || 0));
    }}
  }}

  const sTT = jsStats(ttArr), sTR = jsStats(trArr), sST = jsStats(stArr), sRT = jsStats(rtArr), sWS = jsStats(wsArr);
  const srTT = jsStats(rTt).med ?? 0;
  const srTR = jsStats(rTr).med ?? 0;
  const srST = jsStats(rSt).med ?? 0;
  const srRT = jsStats(rRt).med ?? 0;
  const srWS = jsStats(rWs).med ?? 0;
  const stSem = jsStats(scSem);
  const stPoi = jsStats(scPoi);
  const stVk  = jsStats(scVk);

  const fmt1 = (v, u = '') => (v === null || v === undefined) ? '–' : `${{v.toFixed(1)}}${{u}}`;
  const fmt2 = (v) => (v === null || v === undefined) ? '–' : v.toFixed(2);
  const weakCls = (rv) => (rv < 0.40 ? 'weak' : '');

  document.getElementById('summary-card').innerHTML = `
    <div style="display:flex; align-items:center; justify-content:space-between; gap:6px; border-bottom:1px solid #e5e7eb; padding-bottom:4px; margin-bottom:6px;">
      <strong style="font-size:13px; color:#0f172a;">${{selectedAreaName ? escapeHtmlBasic(selectedAreaName) : 'Kijelölt városrész'}} (${{n}} cella)</strong>
      <span style="display:flex; gap:4px;">
        <button type="button" class="blue-btn" style="padding:2px 7px; font-size:11px;" onclick="saveCurrentAreaPrompt()">Mentés</button>
        <button type="button" class="sec-btn" id="btn-copy-area" style="padding:2px 7px; font-size:11px;" onclick="copyAreaStatsToClipboard()">Másolás</button>
        <button type="button" class="sec-btn" style="padding:2px 7px; font-size:11px;" onclick="clearCellSelection()">Törlés</button>
      </span>
    </div>
    <div class="kpi-row"><span>Kijelölt terület:</span><strong>${{areaKm2.toFixed(2)}} km² (${{n}} db ${{cellSizeM}}×${{cellSizeM}} m cella)</strong></div>
    ${{noRouteCnt > 0 ? `<div class="kpi-row"><span>BKK útvonal nélküli cellák:</span><strong style="color:#b91c1c;">${{noRouteCnt}} db</strong></div>` : ''}}

    <div class="scenario-strip" style="margin-top:6px;">
      <div class="sc-box ${{activeMetric === 'topsis_semleges' ? 'active' : ''}}">
        <div class="sc-lbl">Semleges (med.)</div>
        <div class="sc-val">${{(stSem.med ?? 0).toFixed(3)}}</div>
        <div style="font-size:10px;color:#475569;font-family:monospace;margin-top:1px;">átl.: ${{(stSem.mean ?? 0).toFixed(3)}}</div>
      </div>
      <div class="sc-box ${{activeMetric === 'topsis_poi' ? 'active' : ''}}">
        <div class="sc-lbl">WS orient. (med.)</div>
        <div class="sc-val">${{(stPoi.med ?? 0).toFixed(3)}}</div>
        <div style="font-size:10px;color:#475569;font-family:monospace;margin-top:1px;">átl.: ${{(stPoi.mean ?? 0).toFixed(3)}}</div>
      </div>
      <div class="sc-box ${{activeMetric === 'topsis_varoskozpont' ? 'active' : ''}}">
        <div class="sc-lbl">Központ or. (med.)</div>
        <div class="sc-val">${{(stVk.med ?? 0).toFixed(3)}}</div>
        <div style="font-size:10px;color:#475569;font-family:monospace;margin-top:1px;">átl.: ${{(stVk.mean ?? 0).toFixed(3)}}</div>
      </div>
    </div>

    <div style="font-size:10.5px; color:#475569; margin-bottom:4px; font-weight:bold;">
      VÁLTOZÓK MEDIÁNJA (piros = szűk keresztmetszet, r &lt; 0,40):
    </div>
    <div class="top-indicators">
      <div class="ind-cell ${{weakCls(srTT)}}"><div class="ind-lbl">Menetidő</div><div class="ind-val">${{fmt1(sTT.med, ' p')}}</div><div class="ind-norm">r=${{fmt2(srTT)}}</div></div>
      <div class="ind-cell ${{weakCls(srTR)}}"><div class="ind-lbl">Átszállás</div><div class="ind-val">${{fmt1(sTR.med)}}</div><div class="ind-norm">r=${{fmt2(srTR)}}</div></div>
      <div class="ind-cell ${{weakCls(srST)}}"><div class="ind-lbl">Megállók</div><div class="ind-val">${{fmt1(sST.med, ' db')}}</div><div class="ind-norm">r=${{fmt2(srST)}}</div></div>
      <div class="ind-cell ${{weakCls(srRT)}}"><div class="ind-lbl">Viszonylat</div><div class="ind-val">${{fmt1(sRT.med, ' db')}}</div><div class="ind-norm">r=${{fmt2(srRT)}}</div></div>
      <div class="ind-cell ${{weakCls(srWS)}}"><div class="ind-lbl">Walk Score</div><div class="ind-val">${{fmt1(sWS.med)}}</div><div class="ind-norm">r=${{fmt2(srWS)}}</div></div>
    </div>

    <table style="margin-top:4px; margin-bottom:6px;">
      <thead><tr><th>Változó</th><th>Q1 (25%)</th><th>Medián</th><th>Q3 (75%)</th><th>r<sub>med</sub></th></tr></thead>
      <tbody>
        <tr><td>Menetidő (perc)</td><td>${{fmt1(sTT.q25)}}</td><td><strong>${{fmt1(sTT.med)}}</strong></td><td>${{fmt1(sTT.q75)}}</td><td style="font-family:monospace;">${{fmt2(srTT)}}</td></tr>
        <tr><td>Átszállás (db)</td><td>${{fmt1(sTR.q25)}}</td><td><strong>${{fmt1(sTR.med)}}</strong></td><td>${{fmt1(sTR.q75)}}</td><td style="font-family:monospace;">${{fmt2(srTR)}}</td></tr>
        <tr><td>Megállók (db)</td><td>${{fmt1(sST.q25)}}</td><td><strong>${{fmt1(sST.med)}}</strong></td><td>${{fmt1(sST.q75)}}</td><td style="font-family:monospace;">${{fmt2(srST)}}</td></tr>
        <tr><td>Viszonylat (db)</td><td>${{fmt1(sRT.q25)}}</td><td><strong>${{fmt1(sRT.med)}}</strong></td><td>${{fmt1(sRT.q75)}}</td><td style="font-family:monospace;">${{fmt2(srRT)}}</td></tr>
        <tr><td>Walk Score</td><td>${{fmt1(sWS.q25)}}</td><td><strong>${{fmt1(sWS.med)}}</strong></td><td>${{fmt1(sWS.q75)}}</td><td style="font-family:monospace;">${{fmt2(srWS)}}</td></tr>
      </tbody>
    </table>

    <div class="sim-box">
      <div style="display:flex; align-items:center; justify-content:space-between;">
        <strong style="font-size:11.5px; color:#0f172a;">Beruházási szimulátor („Mi lenne, ha?”)</strong>
        <button type="button" class="sec-btn" style="padding:1px 6px; font-size:10.5px;" onclick="resetAreaSim()">Nullázás</button>
      </div>
      <div class="sim-grid">
        <div class="sim-field"><label for="asim-dtt">ΔTT (p)</label><input type="number" id="asim-dtt" value="${{areaSimDelta.dTT}}" step="1" oninput="onAreaSimInput()"></div>
        <div class="sim-field"><label for="asim-dtr">ΔÁtsz.</label><input type="number" id="asim-dtr" value="${{areaSimDelta.dTr}}" step="0.5" oninput="onAreaSimInput()"></div>
        <div class="sim-field"><label for="asim-dst">ΔMeg.</label><input type="number" id="asim-dst" value="${{areaSimDelta.dSt}}" step="1" oninput="onAreaSimInput()"></div>
        <div class="sim-field"><label for="asim-drt">ΔVisz.</label><input type="number" id="asim-drt" value="${{areaSimDelta.dRt}}" step="1" oninput="onAreaSimInput()"></div>
        <div class="sim-field"><label for="asim-dws">ΔWS</label><input type="number" id="asim-dws" value="${{areaSimDelta.dWS}}" step="5" oninput="onAreaSimInput()"></div>
      </div>
      <div id="area-sim-results"></div>
    </div>
  `;

  updateAreaSimResultsDOM();
}}

function updateAreaSimResultsDOM() {{
  const container = document.getElementById('area-sim-results');
  if (!container || !selectedAreaIndices || selectedAreaIndices.length === 0) return;

  const cells = getSelectedAreaCells();
  const sim = computeAreaSimPayload(cells);
  const hasChange = (areaSimDelta.dTT !== 0 || areaSimDelta.dTr !== 0 || areaSimDelta.dSt !== 0 || areaSimDelta.dRt !== 0 || areaSimDelta.dWS !== 0);

  const scRows = [
    ['Semleges', 'semleges'],
    ['WS orient.', 'poi'],
    ['Központ or.', 'varoskozpont']
  ].map(([lbl, key]) => {{
    const r = sim.sc[key];
    const dStr = (r.dMed >= 0 ? '+' : '') + r.dMed.toFixed(3);
    const dCol = r.dMed > 0.001 ? '#15803d' : (r.dMed < -0.001 ? '#b91c1c' : '#6b7280');
    return `<tr>
      <td>${{lbl}}</td>
      <td style="font-family:monospace;">${{r.medB.toFixed(3)}} → <strong>${{r.medA.toFixed(3)}}</strong></td>
      <td style="font-family:monospace; color:${{dCol}}; font-weight:bold;">${{dStr}}</td>
      <td style="font-family:monospace;">${{r.ge40PctB.toFixed(0)}}%→${{r.ge40PctA.toFixed(0)}}%</td>
      <td style="font-family:monospace;">${{r.ge50PctB.toFixed(0)}}%→${{r.ge50PctA.toFixed(0)}}%</td>
    </tr>`;
  }}).join('');

  container.innerHTML = `
    <table style="margin-top:3px; margin-bottom:2px; font-size:10.8px;">
      <thead><tr><th>Séma</th><th>Medián C<sub>i</sub></th><th>Δmed</th><th>≥0,40</th><th>≥0,50</th></tr></thead>
      <tbody>${{scRows}}</tbody>
    </table>
    <div style="font-size:10.5px; color:#475569; margin-top:3px;">
      ${{hasChange ? 'Minden kijelölt cellán újraszámolva (az aktív normalizálási határokkal).' : 'Írj be egy módosítást fent (pl. ΔTT = -10, ΔÁtsz = -1), és azonnal látod a hatást!'}}
    </div>
  `;

  // Vágólapra másolható tiszta összefoglaló frissítése
  const cellSizeM = Number(GRID_META.cell_size_m) || 100;
  const areaKm2 = (cells.length * cellSizeM * cellSizeM) / 1e6;
  const sTT = jsStats(cells.filter(c => !c.bkk_no_route).map(c => Number(c.tt_mean_min)));
  const sTR = jsStats(cells.filter(c => !c.bkk_no_route).map(c => Number(c.transf_mean)));
  const sST = jsStats(cells.map(c => Number(c.stops_total || 0)));
  const sRT = jsStats(cells.map(c => Number(c.routes_total || 0)));
  const sWS = jsStats(cells.map(c => Number(c.walkscore || 0)));
  const rTT = jsStats(cells.map(c => c.norm ? Number(c.norm.tt || 0) : 0)).med ?? 0;
  const rTR = jsStats(cells.map(c => c.norm ? Number(c.norm.transf || 0) : 0)).med ?? 0;
  const rST = jsStats(cells.map(c => c.norm ? Number(c.norm.stops || 0) : 0)).med ?? 0;
  const rRT = jsStats(cells.map(c => c.norm ? Number(c.norm.routes || 0) : 0)).med ?? 0;
  const rWS = jsStats(cells.map(c => c.norm ? Number(c.norm.ws || 0) : 0)).med ?? 0;
  const f1 = (v) => (v === null || v === undefined) ? '–' : v.toFixed(1);

  const fmtSc = (name, r) =>
    `${{name}}: med ${{r.medB.toFixed(3)}} -> ${{r.medA.toFixed(3)}} (${{(r.dMed >= 0 ? '+' : '') + r.dMed.toFixed(3)}}), ` +
    `átl ${{r.meanB.toFixed(3)}} -> ${{r.meanA.toFixed(3)}} (${{(r.dMean >= 0 ? '+' : '') + r.dMean.toFixed(3)}}), ` +
    `C>=0.40: ${{r.ge40PctB.toFixed(1)}}% -> ${{r.ge40PctA.toFixed(1)}}%, C>=0.50: ${{r.ge50PctB.toFixed(1)}}% -> ${{r.ge50PctA.toFixed(1)}}%`;

  const lines = [
    `${{selectedAreaName || 'Kijelölt városrész'}}: ${{cells.length}} cella (${{areaKm2.toFixed(2)}} km², ${{cellSizeM}}×${{cellSizeM}} m rács)`,
    `TT (perc): Q1=${{f1(sTT.q25)}} | Med=${{f1(sTT.med)}} | Q3=${{f1(sTT.q75)}} | r_med=${{rTT.toFixed(2)}}`,
    `Átszállás: Q1=${{f1(sTR.q25)}} | Med=${{f1(sTR.med)}} | Q3=${{f1(sTR.q75)}} | r_med=${{rTR.toFixed(2)}}`,
    `Megállók:  Q1=${{f1(sST.q25)}} | Med=${{f1(sST.med)}} | Q3=${{f1(sST.q75)}} | r_med=${{rST.toFixed(2)}}`,
    `Viszonyl.: Q1=${{f1(sRT.q25)}} | Med=${{f1(sRT.med)}} | Q3=${{f1(sRT.q75)}} | r_med=${{rRT.toFixed(2)}}`,
    `WalkScore: Q1=${{f1(sWS.q25)}} | Med=${{f1(sWS.med)}} | Q3=${{f1(sWS.q75)}} | r_med=${{rWS.toFixed(2)}}`,
    `Szimulált beavatkozás: ΔTT=${{areaSimDelta.dTT}} p, ΔÁtsz=${{areaSimDelta.dTr}}, ΔMeg=${{areaSimDelta.dSt}}, ΔVisz=${{areaSimDelta.dRt}}, ΔWS=${{areaSimDelta.dWS}}`,
    fmtSc('Semleges', sim.sc.semleges),
    fmtSc('WS orientált', sim.sc.poi),
    fmtSc('Központ-orientált', sim.sc.varoskozpont)
  ];
  _lastAreaCopyText = lines.join('\\n');
}}

document.getElementById('basemap-select').onchange = function() {{
  setBasemap(this.value);
}};

document.getElementById('cb-top-labels').onchange = function() {{
  rebuildTopLabelsLayer();
}};

buildNormSlidersUI();
renderSavedAreasList();
</script>
</body>
</html>
"""


def write_html_file() -> str:
    html_str = build_html_document()
    with open(OUT_HTML_PATH, "w", encoding="utf-8") as f:
        f.write(html_str)
    ertekelo.dbg(f"HTML mentve: {OUT_HTML_PATH}")
    return OUT_HTML_PATH


# ==============================================================================
# 3. HELYI HTTP SZERVER ÉS INDÍTÁS
# ==============================================================================
class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def find_free_port(start_port: int = PORT) -> int:
    for p in range(start_port, start_port + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((HOST, p))
                return p
            except OSError:
                continue
    return 0


class EvalHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, obj: dict):
        resp_bytes = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(resp_bytes)))
        self.end_headers()
        self.wfile.write(resp_bytes)

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        if path == "/grid_status":
            self._send_json(ertekelo.get_job_status())
            return

        if path == "/grid_data":
            self._send_json(ertekelo.get_grid_data())
            return

        if path == "/saved_areas":
            self._send_json({"areas": load_saved_areas()})
            return

        ertekelo.dbg(f"GET {self.path}")
        html_bytes = build_html_document().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html_bytes)))
        self.end_headers()
        self.wfile.write(html_bytes)

    def do_POST(self):
        path = self.path.rstrip("/")
        ertekelo.dbg(f"POST {path}")
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8")
            req_data = json.loads(body) if body else {}

            if path == "/start_grid":
                cell_size_m = float(req_data.get("cell_size_m", ertekelo.DEFAULT_CELL_SIZE_M))
                center_lat = float(req_data.get("center_lat", ertekelo.DEFAULT_DEST_LAT))
                center_lon = float(req_data.get("center_lon", ertekelo.DEFAULT_DEST_LON))
                center_name = str(req_data.get("center_name") or ertekelo.DEFAULT_DEST_NAME)
                include_transit = bool(req_data.get("include_transit", True))
                bkk_dep_count = int(req_data.get("bkk_dep_count", 1))
                use_cache = bool(req_data.get("use_cache", True))
                res = ertekelo.start_grid_job(
                    cell_size_m=cell_size_m,
                    center_lat=center_lat,
                    center_lon=center_lon,
                    center_name=center_name,
                    include_transit=include_transit,
                    bkk_dep_count=bkk_dep_count,
                    on_done_callback=write_html_file,
                    use_cache=use_cache,
                )
                self._send_json(res)
                return

            if path == "/stop_grid":
                self._send_json(ertekelo.request_stop_grid_job())
                return

            if path == "/select_cell":
                cell_id = str(req_data["cell_id"])
                ertekelo.dbg(f"Rácscella kiválasztva: {cell_id}")
                payload = ertekelo.get_cell_details(cell_id)
                self._send_json(payload)
                return

            if path == "/evaluate_point":
                lat = float(req_data["lat"])
                lon = float(req_data["lon"])
                dest_lat = float(req_data.get("dest_lat", ertekelo.DEFAULT_DEST_LAT))
                dest_lon = float(req_data.get("dest_lon", ertekelo.DEFAULT_DEST_LON))
                dest_name = str(req_data.get("dest_name") or ertekelo.DEFAULT_DEST_NAME)
                include_transit = bool(req_data.get("include_transit", True))
                bkk_dep_count = int(req_data.get("bkk_dep_count", 3))
                payload = ertekelo.evaluate_single_point(
                    lat=lat,
                    lon=lon,
                    dest_lat=dest_lat,
                    dest_lon=dest_lon,
                    dest_name=dest_name,
                    include_transit=include_transit,
                    bkk_dep_count=bkk_dep_count,
                )
                self._send_json(payload)
                return

            if path == "/save_area":
                areas, saved_item = upsert_saved_area(
                    name=req_data.get("name", ""),
                    polygon=req_data.get("polygon", []),
                    sim_delta=req_data.get("sim_delta"),
                )
                self._send_json({"areas": areas, "saved": saved_item})
                return

            if path == "/delete_area":
                areas = delete_saved_area(req_data.get("id", ""))
                self._send_json({"areas": areas})
                return

            self.send_response(404)
            self.end_headers()
        except Exception as exc:
            ertekelo.dbg(f"HIBA a POST {path} feldolgozásakor: {type(exc).__name__}: {exc}")
            self._send_json({"error": f"{type(exc).__name__}: {exc}"})


def start_app():
    ertekelo.init_data()

    chosen_port = find_free_port(PORT)
    if chosen_port == 0:
        raise RuntimeError("Nem találtam szabad TCP portot 8765–8814 között.")

    server = ReusableThreadingHTTPServer((HOST, chosen_port), EvalHandler)
    actual_port = server.server_address[1]
    t_srv = threading.Thread(target=server.serve_forever, daemon=True)
    t_srv.start()

    url = f"http://{HOST}:{actual_port}"
    ertekelo.dbg(f"Szerver fut: {url} (leállítás: Ctrl+C)")
    if AUTO_OPEN_BROWSER:
        try:
            webbrowser.open(url)
        except Exception as e:
            ertekelo.dbg(f"Böngésző automatikus megnyitása sikertelen: {e}")

    return server


if __name__ == "__main__":
    server = None
    try:
        server = start_app()
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        ertekelo.dbg("Leállítás (Ctrl+C)...")
    except Exception as exc:
        ertekelo.dbg(f"VÁRATLAN HIBA: {type(exc).__name__}: {exc}")
        import traceback
        traceback.print_exc()
    finally:
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
