# flightradar1090

Vlastní **ADS-B radar** postavený nad dekodérem [dump1090](https://github.com/gvanem/Dump1090).
Sleduje letadla z RTL-SDR přijímače, **loguje je do databáze**, staví historii,
statistiky a heatmapu a zobrazuje to všechno ve vlastním webovém rozhraní na
`http://localhost:8081`.

dump1090 běží jen jako **neviditelný dekodér na pozadí** — spouští si ho a hlídá
sám backend. Uživatel spustí jednu věc a otevře jednu stránku.

---

## Hlavní funkce

- **Živá mapa** (Leaflet) s ikonami podle typu letadla (letadlo / vrtulník /
  kluzák), otáčenými podle kurzu a plynulým dopočítáváním polohy mezi zprávami.
  Letadla viděná jen jednou se zobrazují jako tečka.
- **Logování všech letadel** do SQLite — nic se neztratí.
- **Historie** s přepínáním rozsahu: 60 s / 1 h / dnes / 24 h / týden / vše,
  v seznamu i jako body na mapě.
- **Trajektorie** letu skládané z jednotlivých pozic (po jednotlivých návštěvách;
  když letadlo zmizí z dosahu, trajektorie se ukončí).
- **Heatmapa** nejvytíženějších míst (v barvách ohně), zapínatelná vrstva.
- **Statistiky**: nejvýše / nejrychleji / nejdál / nejdéle viděné / nejblíže,
  top 10 aerolinek (sloučené varianty, `Wizz Air Malta` + `Wizz Air UK` → `Wizz Air`),
  porovnání výrobců (< 1 % se sčítá do „ostatní"), dva **uptime** časovače
  (aktuální běh + celkový).
- **Notifikace** (každou lze vypnout): vojenská letadla (zvukový ping),
  návraty po ≥ 15 min, přelety do 5 km a přímé přelety nad hlavou (do 3 km).
- **Detail letadla** jako u Flightradaru: registrace, typ, výrobce, země (vlajka),
  aerolinka, trasa letu (odkud–kam), fotka letadla, všechny hodnoty ve více
  jednotkách (km/h · kt · m/s · Mach nad 800 km/h; m · ft) a maxima.
- **Vojenská letadla** v samostatné all-time sekci.
- **Nastavení** v jednom okně, oddělený **dark/light** režim pro UI a pro mapu,
  schovatelné boční panely.

---

## Jak to funguje

```
RTL-SDR ──► dump1090.exe ──SBS feed (TCP 30003)──► backend/server.py
 (anténa)   (skrytý dekodér)                         │
                                                     ├─► flightradar1090.db (SQLite: log, historie, události)
                                                     ├─► obohacení z lookup.sqlite
                                                     └─► web + JSON API na portu 8081
                                                            │
                                                     web_root-flightradar1090 (prohlížeč)
```

1. `server.py` si při startu **sám spustí `dump1090.exe`** (skrytě, bez okna) a
   hlídá ho — když spadne, po pár sekundách ho restartuje.
2. Napojí se na **surový SBS feed** dump1090 na `127.0.0.1:30003` a skládá
   z jednotlivých zpráv aktuální stav letadel.
3. Každou sekundu z toho vyrobí snímek, zaloguje ho do `flightradar1090.db`, obohatí
   o registraci / typ / výrobce / stát / vlajku z `lookup.sqlite` a nabídne přes API.
4. Prohlížeč na `http://localhost:8081` si data tahá z API.

---

## Požadavky

- **Windows** (dump1090.exe je Windows binárka; je součástí repa)
- **RTL-SDR** USB přijímač
- **Python 3.7+** (jen standardní knihovna, žádné `pip install`)
- Připojení k internetu je nepovinné — trasy letů (adsbdb.com) a fotky
  (planespotters.net) fungují jen online, vše ostatní běží offline.

---

## První spuštění

```bat
:: 1) nastavit polohu přijímače
copy config.example.ini config.ini
:: ...a v [prijimac] vyplnit lat/lon své antény

:: 2) stáhnout podkladové databáze letadel (jen jednou, ~100 MB)
dump1090.exe --update

:: 3) sestavit vyhledávací databázi (jen jednou; ~700 tis. letadel)
python backend\build_lookup.py

:: 4) spustit vše
start.bat
```

`start.bat` spustí `backend\server.py` (ten si dump1090 spustí sám)
a otevře `http://localhost:8081`. Nic dalšího ručně spouštět netřeba.

> `start.bat` si kroky 1 a 3 udělá sám, pokud `config.ini`
> nebo `backend\lookup.sqlite` chybí.

### Databáze nejsou v repozitáři

Žádná `.db` / `.sqlite` ani velká `.csv` v gitu není — všechno se generuje
lokálně a je v `.gitignore`:

| Soubor | Odkud se vezme |
|---|---|
| `aircraft-database.csv`, `aircraft-database.csv.sqlite` | `dump1090.exe --update` (nebo `aircraft-database-update.bat`) |
| `backend/lookup.sqlite` | `python backend\build_lookup.py` |
| `backend/flightradar1090.db` | vyrobí si `server.py` sám při prvním běhu |

---

## Konfigurace

Vše se nastavuje v **`config.ini`** v kořeni repa. Ten v gitu není — poloha
přijímače je soukromá věc. Vzor se všemi volbami je `config.example.ini`:

```bat
copy config.example.ini config.ini
```

`start.bat` to udělá sám, když `config.ini` chybí — rovnou ho otevře
v Poznámkovém bloku. Vyplnit musíš jen sekci `[prijimac]`, zbytek má
rozumné výchozí hodnoty.

| Sekce / klíč | Výchozí | Význam |
|---|---|---|
| `[prijimac] lat` / `lon` | **musíš vyplnit** | poloha přijímače (střed mapy, výpočet vzdáleností) |
| `[web] port` | `8081` | port webu flightradar1090 |
| `[feed] host` / `port` | `127.0.0.1`, `30003` | odkud číst SBS feed |
| `[dump1090] spustit` | `true` | backend si dump1090 spustí sám; `false` = spustíš ho ručně |
| `[dump1090] exe` | `dump1090.exe` | cesta k dekodéru (relativně od kořene repa) |
| `[dump1090] vypnout_web_8080` | `true` | odsune web dump1090 z portu 8080 na loopback |
| `[dump1090] web_port` | `8899` | kam ten skrytý web odsunout |

> Poloha přijímače nemá žádnou výchozí hodnotu — dokud ji nevyplníš,
> `server.py` se nespustí a napíše, co doplnit. V repozitáři proto žádné
> souřadnice nejsou.

> Poznámka: tato build dump1090 při `--net` zakládá HTTP listener bezpodmínečně,
> takže web na 8080 nejde úplně vypnout configem — proto ho backend jen odsune
> na `127.0.0.1:8899`, aby byl port 8080 volný.

---

## Porty

| Port | Co |
|---|---|
| **8081** | flightradar1090 — jediná stránka, kterou používáš |
| 30003 | SBS feed z dump1090 (interní) |
| 8899 | skrytý web dump1090 (loopback, nepoužívá se) |

---

## JSON API

| Endpoint | Popis |
|---|---|
| `/api/config` | poloha přijímače, porty |
| `/api/live` | aktuální letadla + online stav + uptime |
| `/api/history?range=now\|30m\|1h\|today\|24h\|week\|all[&mil=1]` | historie |
| `/api/military` | všechna vojenská letadla (all-time) |
| `/api/positions?icao=XXX[&range=…]` | body trajektorie po návštěvách |
| `/api/heatmap?range=…` | body pro heatmapu |
| `/api/stats` | statistiky (rekordy, aerolinky, výrobci, uptime) |
| `/api/events?since=ID` | notifikace |
| `/api/detail?icao=XXX` | vše o letadle |
| `/api/route?callsign=XXX` | trasa letu (adsbdb.com, cache) |

---

## Struktura

```
backend/
  server.py                  backend: dump1090 supervisor + SBS feed + SQLite + API + web
  build_lookup.py            sestaví lookup.sqlite z db2 / aircraft-database / hex_staty
  hex_staty.json             hex rozsahy → stát
  lookup.sqlite              vyhledávací databáze (generovaná, mimo git)
  flightradar1090.db         nalogovaná data (generovaná, mimo git)
web_root-flightradar1090/    webové UI (index.html, style.css, app.js, fonts/, flags/, libs/)
config.example.ini           vzor konfigurace (v gitu)
config.ini                   tvoje nastavení – poloha přijímače, porty (mimo git)
start.bat                    spouštěč (jen server.py + otevře prohlížeč)
dump1090.exe                 dekodér (běží skrytě na pozadí)
src/, web_root-Tar1090/, …   upstream dump1090 (gvanem)
```

### Databáze `flightradar1090.db`

`aircraft` (letadla + maxima), `positions` (jednotlivé pozice), `sightings`
(návštěvy), `events` (notifikace), `routes` (cache tras), `meta` (uptime aj.).

---

## Postaveno na

- [gvanem/Dump1090](https://github.com/gvanem/Dump1090) — dekodér a upstream (`src/`, `web_root-Tar1090`)
- [Leaflet](https://leafletjs.com/) + [Leaflet.heat](https://github.com/Leaflet/Leaflet.heat) (lokálně)
- databáze letadel a vlajky z Tar1090
- [adsbdb.com](https://adsbdb.com/) — trasy letů · [planespotters.net](https://www.planespotters.net/) — fotky
- fonty [Rubik Mono One](https://fonts.google.com/specimen/Rubik+Mono+One), [Outfit](https://fonts.google.com/specimen/Outfit), [Kanit](https://fonts.google.com/specimen/Kanit) (Google Fonts, lokálně)

Barevná paleta: `#4e19a5` · `#007ced` · `#00c0f3` · `#4bfce1`
(volitelný Matrix theme dle `styl.txt`).
