# Lakóterületi ellátottság értékelése – Budapest (15 perces város & TOPSIS)

Ez a tárhely a **Budapesti Műszaki és Gazdaságtudományi Egyetem (BME KJK, Közlekedéstechnológiai és Közlekedésgazdasági Tanszék)** 2026-os szakdolgozatához (*„Lakóterület tömegközlekedési ellátottságát értékelő módszer fejlesztése a 15 perces város koncepció szempontjai alapján”*, szerző: **Bárczi Boldizsár**) készült Python-alapú értékelő és térképi megjelenítő szoftverrendszer forráskódját és adatállományait tartalmazza.

## Főbb jellemzők

* **Ötváltozós, módosított TOPSIS modell:** Együttesen értékeli a városközpontba (Deák Ferenc tér) történő reggeli csúcsidőszaki ajtótól-ajtóig utazási időt ($TT_i$), az átszállások számát ($Transf_i$), az 5 perces (felszíni) és 10 perces (kötöttpályás) gyaloglási határon belül elérhető megállók ($Stops_i$) és egyedi viszonylatok ($Routes_i$) számát, valamint a helyi gyalogos szolgáltatás-elérhetőséget (**Walk Score®**, $WS_i$).
* **Mintától független normalizálás:** Előre rögzített, szakmai határértékek ($L_j, U_j$) mentén történő skálázás a rangsor-felcserélődés kiküszöbölésére.
* **Változtatható felbontású négyzetrács:** Budapest teljes közigazgatási területének lefedése (az esettanulmányban $100 \times 100\text{ m}$-es felbontás, $50\,987$ érvényes szárazföldi cella).
* **Interaktív webes megjelenítő (`megjelenito.py`):**
  * **Egypontos mód:** bármely budapesti pont azonnali kiértékelése, megállók, egyedi viszonylatok és Walk Score® célpontok megjelenítése.
  * **Rácsalapú hőtérkép:** három TOPSIS súlyozási séma (*Semleges*, *Walk Score orientált*, *Városközpont-orientált*), különbségtérkép ($\Delta C_i$), öt normalizált indikátor-réteg és élőben állítható normalizálási csúszkák.
  * **Többféle alaptérkép:** utcatérképek, név nélküli térképek, műholdkép és sötét nézetek.
  * **Városrész-kijelölő és beruházási szimulátor:** poligonos területkijelölés, medián-diagnózis, mentés/visszatöltés (`mentett_teruletek.json`) és „Mi lenne, ha?” hatásvizsgálat.

## Fájl- és mappaszerkezet

```text
.
├── adatgyujto.py          # Statikus alapadatok (OSM, BKK GTFS, városhatár) letöltése
├── ertekelo.py            # Számítási motor (rács, Dijkstra, BKK OTP API, TOPSIS, cache)
├── megjelenito.py         # Helyi HTTP-szerver és Leaflet/Canvas webes felület
├── README.md              # Dokumentáció
└── Adatbazis/             # Alapadatok és gyorsítótárak (nagyobb fájloknál: Releases -> Adatbazis.zip)
    ├── terbeli_alapok.gpkg         # Budapest közigazgatási határa és vízfelületei
    ├── budapest_walk.graphml       # OSM gyalogos úthálózati gráf (107 840 csomópont)
    ├── megallok_viszonylatok.json  # 7 171 budapesti megállópont napi kínálata
    ├── walkscore_poi.csv           # Walk Score® szolgáltatási célpontok
    ├── mentett_teruletek.json      # A 6.1. fejezetben vizsgált 4 lakótelep poligonjai
    ├── utazasi_ido_cache.json      # Előre lekért BKK menetidő-gyorsítótár
    └── _grid_cache/                # Előszámított 100×100 m-es rácsgyorsítótár
```

## Telepítés és indítás

### Követelmények
* **Python 3.10+**
* Internetkapcsolat (a térképcsempék betöltéséhez, valamint új pontok BKK útvonaltervezéséhez).

### Futtatás
1. Klónozd a tárhelyet (vagy töltsd le ZIP-ként), és ha a nagyobb gyorsítótár-fájlok a **Releases** fülön szerepelnek, csomagold ki az `Adatbazis.zip` tartalmát a projekt gyökerében lévő `Adatbazis/` mappába.
2. Indítsd el a megjelenítő alkalmazást:
   ```bash
   python megjelenito.py
   ```
3. A program első indításkor automatikusan ellenőrzi és telepíti a hiányzó Python-csomagokat (`numpy`, `scipy`, `requests`, `geopandas`, `shapely`, `pyproj`), majd megnyitja a böngészőben a helyi felületet (`http://127.0.0.1:8765`).
4. A **Rácsalapú értékelés** módban a **Gyorsítótár** opció bekapcsolva hagyásával a $100 \times 100\text{ m}$-es budapesti eredmények újraszámolás nélkül, néhány másodperc alatt betölthetők.

> **Megjegyzés a BKK API használatához:** A mellékelt gyorsítótárakkal a teljes budapesti rács és a mentett lakótelepi szcenáriók API-kulcs nélkül is megtekinthetők. Új, gyorsítótárban nem szereplő pontok vagy teljes újralekérdezés futtatásához saját BKK FUTÁR / BudapestGO API-kulcs megadása szükséges az `ertekelo.py` fájlban.

## Adatforrások és licencek

* **Közösségi közlekedési menetrend és útvonaltervezés:** Budapesti Közlekedési Központ (BKK Zrt.) – GTFS / FUTÁR nyílt adatok, [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
* **Gyalogos úthálózat és szolgáltatási célpontok (POI):** [OpenStreetMap](https://www.openstreetmap.org/copyright) közreműködők – ODbL.
* **Alaptérképek:** Esri World Street Map / World Imagery, OpenStreetMap, CARTO.