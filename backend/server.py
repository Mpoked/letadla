# -*- coding: utf-8 -*-
"""
server.py - backend pro flightradar1090

Co dela:
  - spusti a hlida dump1090.exe jako skryty dekoder na pozadi
  - napoji se na jeho surovy SBS feed (TCP 30003) a sklada z MSG zprav
    aktualni stav letadel; kazdou sekundu z nej vyrobi snapshot
  - loguje VSECHNA videna letadla do SQLite (flightradar1090.db):
      pozice, navstevy (sessions), maxima, udalosti
  - obohacuje data z lookup.sqlite (registrace, typ, vyrobce, stat,
    vojenske priznaky, aerolinky)
  - generuje udalosti: nove vojenske letadlo, navrat po >= 15 minutach
  - servíruje webove UI (../web_root-flightradar1090) a JSON API na portu 8081

JAK SPUSTIT:
    python server.py
    (dump1090.exe si spusti a hlida sam; napoji se na jeho SBS feed 30003)

NASTAVENI:
    ../config.ini (vzor: ../config.example.ini) - poloha prijimace,
    porty, chovani dump1090. config.ini v gitu neni.

API:
    /api/config     ... poloha prijimace atd.
    /api/live       ... aktualni letadla (obohacena)
    /api/history    ... ?range=now|30m|1h|today|24h|week|all[&mil=1]
    /api/positions  ... ?icao=XXX[&range=...]  body trajektorie po session
    /api/heatmap    ... ?range=...             [[lat,lon,vaha],...]
    /api/stats      ... statistiky (nejvyssi, nejrychlejsi, aerolinky...)
    /api/military   ... vsechna vojenska letadla (all-time)
    /api/events     ... ?since=ID              notifikace
    /api/detail     ... ?icao=XXX              vse o letadle
    /api/route      ... ?callsign=XXX          trasa letu (adsbdb.com, cache)
"""

import configparser
import functools
import json
import math
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

print = functools.partial(print, flush=True)

# ---------------------------------------------------------------- nastaveni

ZDE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(ZDE)

# --- config.ini ------------------------------------------------------
# Nastaveni se cte z config.ini v koreni repa. Ten v gitu NENI (poloha
# prijimace je soukroma vec) - vzor je config.example.ini, ktery se cte
# jako prvni, takze slouzi zaroven jako vychozi hodnoty.
CFG_VZOR = os.path.join(REPO, "config.example.ini")
CFG_CESTA = os.path.join(REPO, "config.ini")

_cfg = configparser.ConfigParser()
_cfg.read([CFG_VZOR, CFG_CESTA], encoding="utf-8")
MA_CONFIG = os.path.isfile(CFG_CESTA)


def _cfg_get(sekce, klic, vychozi, typ=str):
    """Hodnota z config.ini; kdyz chybi nebo je rozbita, vrati vychozi."""
    try:
        if typ is bool:
            return _cfg.getboolean(sekce, klic)
        return typ(_cfg.get(sekce, klic))
    except Exception:
        return vychozi


# poloha prijimace nema zadnou rozumnou vychozi hodnotu - musi ji vyplnit
# uzivatel v config.ini, jinak server.py skonci s hlaskou (viz main())
PRIJIMAC_LAT = _cfg_get("prijimac", "lat", None, float)
PRIJIMAC_LON = _cfg_get("prijimac", "lon", None, float)

PORT = _cfg_get("web", "port", 8081, int)   # jediny web (flightradar1090)

# --- dump1090 jako skryty dekoder na pozadi ---------------------------
# server.py si dump1090.exe spusti a hlida sam. Kdyz nechces (napr. ho
# spoustis rucne), dej do config.ini [dump1090] spustit = false.
SPUSTIT_DUMP1090 = _cfg_get("dump1090", "spustit", True, bool)
# relativni cesta se bere od korene repa (dump1090.exe vedle slozky backend)
DUMP1090_EXE = os.path.join(REPO, _cfg_get("dump1090", "exe", "dump1090.exe"))
# Uvolnit port 8080 od webu dump1090. Tahle build dump1090 s `--net`
# zaklada HTTP listener bezpodminecne (nejde uplne vypnout configem),
# takze ho aspon odsuneme na loopback port kam nikdo nechodi -> 8080 volny.
# server.py si k tomu vyrobi headless kopii dump1090.cfg.
VYPNOUT_WEB_8080 = _cfg_get("dump1090", "vypnout_web_8080", True, bool)
# kam odsunout skryty web dump1090 (jen loopback)
DUMP1090_WEB_PORT = _cfg_get("dump1090", "web_port", 8899, int)
# headless cfg musi lezet vedle originalu (kvuli %~dp0 cestam v configu)
DUMP1090_CFG = os.path.join(REPO, "dump1090.cfg")
HEADLESS_CFG = os.path.join(REPO, "dump1090-headless.cfg")
DUMP1090_RESTART_S = 5        # po padu dekoderu pockat a spustit znovu

# --- surovy SBS (BaseStation) feed z dump1090 ------------------------
SBS_HOST = _cfg_get("feed", "host", "127.0.0.1")
SBS_PORT = _cfg_get("feed", "port", 30003, int)
SBS_RECONNECT_S = 5           # pauza pred novym pokusem o pripojeni feedu
FEED_ZIVY_S = 15             # kdyz dele nic nechodi, bereme feed za mrtvy
LETADLO_ZIVE_S = 60           # do snapshotu jen letadla videna za 60 s
LETADLO_ZAPOMENOUT_S = 300    # starsi nez 5 min zahodit z pameti

WEB_ROOT = os.path.join(REPO, "web_root-flightradar1090")
DB_CESTA = os.path.join(ZDE, "flightradar1090.db")
LOOKUP_CESTA = os.path.join(ZDE, "lookup.sqlite")

POLL_S = 1.0          # jak casto vyrobit snapshot z feedu a zpracovat
POZICE_MIN_S = 8.0    # min. odstup ulozenych pozic jednoho letadla
GAP_SESSION_S = 60    # mezera -> nova navsteva (konec trajektorie)
GAP_NAVRAT_S = 900    # mezera -> notifikace "vraci se" (15 minut)
ROUTE_CACHE_S = 7 * 86400     # jak dlouho verit ulozene trase
ROUTE_FAIL_S = 6 * 3600       # po neuspechu zkusit znovu az za 6 h

VOJENSKA_SLOVA = ("army", "air force", "navy", "military", "nato", "forces")

# meze verohodnosti pro NORMALNI (nevojenska) letadla - vetsi hodnoty
# jsou skoro jiste chybne dekodovani a do statistik se nepocitaji
MAX_RYCHLOST_KT = 728     # Mach 1.1 (1.1 x 661.5 kt)
MAX_VYSKA_FT = 65617      # 20 km

BLIZKO_KM = 5.0           # prelet bliz nez 5 km -> notifikace
OVERHEAD_KM = 3.0         # prelet primo nad nami (< 3 km) -> notifikace
MAX_SEGMENT_KM = 30.0     # delsi skok mezi pozicemi = chyba, nepocitat do drahy

# uptime (nastaveno v main() pred startem polleru)
SESSION_START = 0.0       # cas startu tohoto behu
TOTAL_UPTIME_BASE = 0.0   # nasbirany uptime z minulych behu (z meta)

# viceslovni vyrobci (prefix -> kanonicke jmeno); jinak plati prvni slovo
VYROBCI_VICESLOVNI = (
    ("MCDONNELL DOUGLAS", "McDonnell Douglas"),
    ("DE HAVILLAND", "De Havilland"),
    ("BRITISH AEROSPACE", "British Aerospace"),
    ("GENERAL DYNAMICS", "General Dynamics"),
    ("NORTH AMERICAN", "North American"),
    ("AIR TRACTOR", "Air Tractor"),
    ("AERO VODOCHODY", "Aero Vodochody"),
    ("LET KUNOVICE", "Let Kunovice"),
)

# koncova slova, ktera se u aerolinek orezavaji (zeme, koncerny...)
AEROLINKA_OREZ = {
    "uk", "malta", "europe", "european", "hungary", "germany", "deutschland",
    "austria", "switzerland", "suisse", "france", "italia", "italy",
    "espana", "spain", "nederland", "holland", "belgium", "polska", "poland",
    "norge", "norway", "sverige", "sweden", "danmark", "denmark", "finland",
    "ireland", "portugal", "romania", "bulgaria", "croatia", "slovakia",
    "slovenia", "greece", "turkey", "ukraine", "baltic", "abu", "dhabi",
    "koeln", "international", "intl",
    "ag", "gmbh", "ltd", "limited", "plc", "inc", "co", "corp", "sa",
    "s.a.", "as", "a/s", "ab", "asa", "aps", "bv", "b.v.", "nv", "n.v.",
}
# na tato genericka slova se nazev nikdy nesmi zkratit
AEROLINKA_GENERICKA = {
    "air", "airlines", "airline", "airways", "aviation", "jet", "jets",
    "fly", "wings", "express", "cargo", "charter",
}


def normalizuj_vyrobce(vyrobce, type_name):
    """Kanonicke jmeno vyrobce; kdyz chybi, odvodi se z nazvu typu
    (napr. 'The Boeing Company' i 'BOEING 737-800' -> 'Boeing')."""
    zdroj = (vyrobce or "").strip() or (type_name or "").strip()
    if not zdroj:
        return ""
    s = zdroj.upper()
    if s.startswith("THE "):
        s = s[4:]
    for prefix, jmeno in VYROBCI_VICESLOVNI:
        if s.startswith(prefix):
            return jmeno
    prvni = s.split()[0].strip(",.")
    if not prvni:
        return ""
    if len(prvni) <= 3:
        return prvni          # zkratky nechat velke: ATR, LET, MD...
    return prvni[0] + prvni[1:].lower()


def sluc_aerolinku(nazev):
    """Slouci varianty aerolinek: 'Wizz Air Malta' -> 'Wizz Air',
    'Deutsche Lufthansa AG Koeln' -> 'Deutsche Lufthansa'.
    Nikdy nezkrati nazev na jedine genericke slovo ('Air Malta' zustava)."""
    tokeny = (nazev or "").split()
    while len(tokeny) > 1:
        posledni = tokeny[-1].lower().strip(".,()")
        if posledni not in AEROLINKA_OREZ:
            break
        zbytek = tokeny[:-1]
        if len(zbytek) == 1 and zbytek[0].lower() in AEROLINKA_GENERICKA:
            break
        tokeny = zbytek
    return " ".join(tokeny)

MIME = {".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".png": "image/png", ".svg": "image/svg+xml",
        ".ico": "image/x-icon", ".woff2": "font/woff2",
        ".woff": "font/woff", ".ttf": "font/ttf"}

# ---------------------------------------------------------------- pomocne


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = (math.sin(dp / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(a))


def dnesni_pulnoc():
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def rozsah_na_cutoff(rozsah, ted):
    """Prevede nazev rozsahu na casovy limit (0 = vse)."""
    if rozsah == "now":
        return ted - 60
    if rozsah == "30m":
        return ted - 30 * 60
    if rozsah == "1h":
        return ted - 3600
    if rozsah == "today":
        return dnesni_pulnoc()
    if rozsah == "24h":
        return ted - 86400
    if rozsah == "week":
        return ted - 7 * 86400
    return 0  # "all"


# ---------------------------------------------------------------- databaze

SCHEMA = """
CREATE TABLE IF NOT EXISTS aircraft (
  icao TEXT PRIMARY KEY,
  callsign TEXT DEFAULT '',
  reg TEXT DEFAULT '', type TEXT DEFAULT '', type_name TEXT DEFAULT '',
  type_desc TEXT DEFAULT '', wtc TEXT DEFAULT '',
  manufacturer TEXT DEFAULT '', country TEXT DEFAULT '',
  country_iso TEXT DEFAULT '',
  military INTEGER DEFAULT 0, mil_reason TEXT DEFAULT '',
  airline TEXT DEFAULT '',
  first_seen REAL, last_seen REAL,
  sessions INTEGER DEFAULT 0,
  updates INTEGER DEFAULT 0,
  pos_count INTEGER DEFAULT 0,
  max_alt REAL DEFAULT 0, max_speed REAL DEFAULT 0, max_dist REAL DEFAULT 0,
  last_lat REAL, last_lon REAL, last_alt REAL, last_speed REAL,
  last_track REAL, last_vert REAL, last_squawk TEXT DEFAULT '',
  path_km REAL DEFAULT 0, min_dist REAL
);
CREATE TABLE IF NOT EXISTS positions (
  id INTEGER PRIMARY KEY,
  icao TEXT, session INTEGER, ts REAL,
  lat REAL, lon REAL, alt REAL, speed REAL, track REAL, vert REAL, dist REAL
);
CREATE INDEX IF NOT EXISTS ix_pos_icao_ts ON positions (icao, ts);
CREATE INDEX IF NOT EXISTS ix_pos_ts ON positions (ts);
CREATE INDEX IF NOT EXISTS ix_pos_session ON positions (session);
CREATE TABLE IF NOT EXISTS sightings (
  id INTEGER PRIMARY KEY,
  icao TEXT, start_ts REAL, end_ts REAL, callsign TEXT DEFAULT '',
  max_alt REAL DEFAULT 0, max_speed REAL DEFAULT 0, max_dist REAL DEFAULT 0,
  pos_count INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_sig_icao ON sightings (icao);
CREATE INDEX IF NOT EXISTS ix_sig_end ON sightings (end_ts);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  ts REAL, kind TEXT, icao TEXT, callsign TEXT DEFAULT '', text TEXT
);
CREATE TABLE IF NOT EXISTS routes (
  callsign TEXT PRIMARY KEY,
  origin TEXT, origin_name TEXT, origin_city TEXT, origin_country TEXT,
  dest TEXT, dest_name TEXT, dest_city TEXT, dest_country TEXT,
  airline TEXT, updated REAL, ok INTEGER
);
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY, value TEXT
);
"""


def otevri_db():
    db = sqlite3.connect(DB_CESTA, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    return db


# ---------------------------------------------------------------- lookup

class Lookup:
    """Obohacovani letadel z lookup.sqlite (cache v pameti)."""

    def __init__(self):
        self.cache = {}
        self.op_cache = {}
        self.db = sqlite3.connect(LOOKUP_CESTA, check_same_thread=False)
        self.zamek = threading.Lock()
        with self.zamek:
            self.mil_rozsahy = list(self.db.execute(
                "SELECT start, end FROM mil_ranges"))
            self.staty = list(self.db.execute(
                "SELECT start, end, iso, name FROM country"))

    def letadlo(self, icao):
        """Vrati dict s informacemi o letadle podle hex icao."""
        icao = icao.upper().lstrip("~")
        if icao in self.cache:
            return self.cache[icao]
        info = {"reg": "", "type": "", "type_name": "", "type_desc": "",
                "wtc": "", "manufacturer": "", "country": "", "iso": "",
                "military": 0, "mil_reason": ""}
        with self.zamek:
            r = self.db.execute(
                "SELECT reg, type, desc, manufacturer, military FROM ac"
                " WHERE icao=?", (icao,)).fetchone()
            if r:
                info["reg"], info["type"] = r[0], r[1]
                info["manufacturer"] = r[3]
                if r[4]:
                    info["military"] = 1
                    info["mil_reason"] = "databaze"
                if r[2]:
                    info["type_name"] = r[2]
                if r[1]:
                    t = self.db.execute(
                        "SELECT name, desc, wtc FROM types WHERE type=?",
                        (r[1],)).fetchone()
                    if t:
                        info["type_name"] = info["type_name"] or t[0]
                        info["type_desc"], info["wtc"] = t[1], t[2]
        # vyrobce sjednotit; kdyz chybi, odvodit z nazvu typu
        info["manufacturer"] = normalizuj_vyrobce(
            info["manufacturer"], info["type_name"])
        try:
            n = int(icao, 16)
            for a, b, iso, nazev in self.staty:
                if a <= n <= b:
                    info["country"], info["iso"] = nazev, iso
                    break
            if not info["military"]:
                for a, b in self.mil_rozsahy:
                    if a <= n <= b:
                        info["military"] = 1
                        info["mil_reason"] = "hex rozsah"
                        break
        except ValueError:
            pass
        self.cache[icao] = info
        return info

    def aerolinka(self, callsign):
        """Nazev aerolinky podle prefixu callsignu (napr. CSA -> CSA...)."""
        cs = (callsign or "").strip().upper()
        m = re.match(r"^([A-Z]{3})\d", cs)
        if not m:
            return ""
        prefix = m.group(1)
        if prefix in self.op_cache:
            return self.op_cache[prefix]
        with self.zamek:
            r = self.db.execute(
                "SELECT name FROM operators WHERE prefix=?",
                (prefix,)).fetchone()
        nazev = r[0] if r else ""
        self.op_cache[prefix] = nazev
        return nazev

    def vojenska_slova(self, callsign):
        text = (callsign or "").lower()
        for slovo in VOJENSKA_SLOVA:
            if slovo in text:
                return slovo
        return ""


# ---------------------------------------------------------------- poller

class Poller(threading.Thread):
    """Sklada stav letadel ze SBS feedu (30003), udrzuje zivy stav a
    zapisuje do flightradar1090.db. dump1090.exe si spousti a hlida sam."""

    def __init__(self, lookup):
        super().__init__(daemon=True)
        self.lookup = lookup
        self.zamek = threading.Lock()
        self.zive = {}        # icao -> dict pro /api/live
        self.stav = {}        # icao -> interni stav (session, casy...)
        self.online = False
        self.posledni_data = 0
        self.chyba = "start"
        self.max_online = 0
        # --- SBS feed ---
        self.ac_zamek = threading.Lock()
        self.ac = {}          # icao -> {callsign, alt, speed, track, vert,
                              #          squawk, lat, lon, last_seen, last_pos}
        self.feed_connected = False
        self.last_msg = 0.0   # cas posledni prijate SBS zpravy
        self.dump_proc = None

    # -- dump1090 jako podproces ------------------------------------------

    def _priprav_headless_cfg(self):
        """Vyrobi kopii dump1090.cfg s vypnutym webem (http-url = none).
        Vrati cestu k pouzitelnemu configu, nebo None (spustit s defaultem)."""
        if not VYPNOUT_WEB_8080:
            return None
        try:
            with open(DUMP1090_CFG, "r", encoding="utf-8",
                      errors="replace") as f:
                radky = f.readlines()
        except OSError as e:
            print("dump1090: nelze cist {} ({}), web 8080 pobezi".format(
                DUMP1090_CFG, e))
            return None
        upraveno = []
        for r in radky:
            holy = r.lstrip()
            if holy.startswith("http-url4") or holy.startswith("http-url6"):
                klic = holy.split("=", 1)[0].rstrip()
                upraveno.append("{} = tcp://127.0.0.1:{}\n".format(
                    klic, DUMP1090_WEB_PORT))
            else:
                upraveno.append(r)
        try:
            with open(HEADLESS_CFG, "w", encoding="utf-8") as f:
                f.writelines(upraveno)
        except OSError as e:
            print("dump1090: nelze zapsat headless cfg ({}),"
                  " web 8080 pobezi".format(e))
            return None
        return HEADLESS_CFG

    def _supervisor_dump1090(self):
        """Spousti dump1090.exe skryte na pozadi a po padu ho restartuje."""
        if not SPUSTIT_DUMP1090:
            print("dump1090: SPUSTIT_DUMP1090=False (spust si ho sam)")
            return
        if not os.path.isfile(DUMP1090_EXE):
            print("dump1090: CHYBA - nenalezen {}".format(DUMP1090_EXE))
            return
        cfg = self._priprav_headless_cfg()
        args = [DUMP1090_EXE, "--net"]
        if cfg:
            args += ["--config", cfg]
            print("dump1090: web odsunut z 8080 na 127.0.0.1:{}"
                  " (8080 volny)".format(DUMP1090_WEB_PORT))
        # skryte okno na Windows
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        while True:
            try:
                print("dump1090: spoustim dekoder na pozadi...")
                self.dump_proc = subprocess.Popen(
                    args, cwd=REPO,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL, creationflags=no_window)
                self.dump_proc.wait()
                print("dump1090: dekoder skoncil (kod {}), restart za {} s"
                      .format(self.dump_proc.returncode, DUMP1090_RESTART_S))
            except Exception as e:
                print("dump1090: chyba pri spousteni ({}), zkusim znovu"
                      .format(e))
            self.dump_proc = None
            time.sleep(DUMP1090_RESTART_S)

    # -- SBS feed (BaseStation format) ------------------------------------

    @staticmethod
    def _pole(pole, i):
        return pole[i].strip() if i < len(pole) else ""

    def _ctecka_sbs(self):
        """Pripojuje se na SBS feed (30003) a sklada stav letadel.
        Sam se obnovuje pri vypadku spojeni."""
        while True:
            sock = None
            try:
                sock = socket.create_connection((SBS_HOST, SBS_PORT),
                                                timeout=10)
                sock.settimeout(FEED_ZIVY_S)
                self.feed_connected = True
                self.last_msg = time.time()
                print("SBS feed: pripojeno na {}:{}".format(
                    SBS_HOST, SBS_PORT))
                buffer = ""
                while True:
                    data = sock.recv(8192)
                    if not data:
                        raise ConnectionError("feed uzavren protistranou")
                    self.last_msg = time.time()
                    buffer += data.decode("utf-8", "ignore")
                    radky = buffer.split("\n")
                    buffer = radky.pop()
                    for radek in radky:
                        self._zprava_sbs(radek)
            except Exception as e:
                self.feed_connected = False
                self.chyba = "SBS feed: {}".format(e)
                print("SBS feed: {} - novy pokus za {} s".format(
                    e, SBS_RECONNECT_S))
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            time.sleep(SBS_RECONNECT_S)

    def _zprava_sbs(self, radek):
        """Zpracuje jednu SBS MSG zpravu a aktualizuje stav letadla."""
        pole = radek.strip().split(",")
        if len(pole) < 5 or pole[0] != "MSG":
            return
        icao = self._pole(pole, 4).upper()
        if not icao:
            return
        ted = time.time()

        def cislo(i, prevod):
            h = self._pole(pole, i)
            if not h:
                return None
            try:
                return prevod(h)
            except ValueError:
                return None

        with self.ac_zamek:
            a = self.ac.get(icao)
            if a is None:
                a = {"callsign": "", "alt": None, "speed": None,
                     "track": None, "vert": None, "squawk": "",
                     "lat": None, "lon": None, "last_seen": ted,
                     "last_pos": 0.0}
                self.ac[icao] = a
            cs = self._pole(pole, 10)
            if cs:
                a["callsign"] = cs
            v = cislo(11, lambda x: int(float(x)))   # alt (ft)
            if v is not None:
                a["alt"] = v
            v = cislo(12, float)                     # gs (kt)
            if v is not None:
                a["speed"] = v
            v = cislo(13, float)                     # track
            if v is not None:
                a["track"] = v
            v = cislo(16, lambda x: int(float(x)))   # vert rate (fpm)
            if v is not None:
                a["vert"] = v
            sq = self._pole(pole, 17)
            if sq:
                a["squawk"] = sq
            lat = cislo(14, float)
            lon = cislo(15, float)
            if lat is not None and lon is not None:
                a["lat"], a["lon"] = lat, lon
                a["last_pos"] = ted
            a["last_seen"] = ted

    def _snapshot_z_feedu(self):
        """Vyrobi z poskladaneho stavu stejny 'snapshot' jaky driv chodil
        z aircraft.json: jen letadla videna za poslednich 60 s."""
        ted = time.time()
        letadla = []
        with self.ac_zamek:
            # zapomenout davno nevidena letadla
            stara = [i for i, a in self.ac.items()
                     if ted - a["last_seen"] > LETADLO_ZAPOMENOUT_S]
            for i in stara:
                del self.ac[i]
            for icao, a in self.ac.items():
                if ted - a["last_seen"] > LETADLO_ZIVE_S:
                    continue
                seen_pos = (ted - a["last_pos"]) if a["last_pos"] else None
                letadla.append({
                    "hex": icao, "flight": a["callsign"],
                    "lat": a["lat"], "lon": a["lon"],
                    "altitude": a["alt"], "speed": a["speed"],
                    "track": a["track"], "vert_rate": a["vert"],
                    "squawk": a["squawk"], "seen_pos": seen_pos,
                })
        return {"now": ted, "aircraft": letadla}

    # -- interni ----------------------------------------------------------

    def _zavri_session(self, db, s):
        db.execute("UPDATE sightings SET end_ts=?, callsign=?, max_alt=?,"
                   " max_speed=?, max_dist=?, pos_count=? WHERE id=?",
                   (s["last_seen"], s["callsign"], s["max_alt"],
                    s["max_speed"], s["max_dist"], s["pos_count"],
                    s["session"]))

    def run(self):
        db = otevri_db()
        db.executescript(SCHEMA)
        # ukoncit navstevy, ktere zustaly otevrene po minulem behu
        db.execute("UPDATE sightings SET end_ts=start_ts WHERE end_ts IS NULL")
        r = db.execute("SELECT value FROM meta WHERE key='max_online'"
                       ).fetchone()
        if r:
            try:
                self.max_online = json.loads(r[0]).get("count", 0)
            except ValueError:
                pass
        db.commit()

        # dump1090 dekoder + SBS ctecka bezi ve vlastnich vlaknech
        threading.Thread(target=self._supervisor_dump1090,
                         daemon=True).start()
        threading.Thread(target=self._ctecka_sbs, daemon=True).start()

        print("Poller: bezi, skladam stav ze SBS feedu {}:{}".format(
            SBS_HOST, SBS_PORT))
        posledni_uptime = 0
        bylo_online = False
        while True:
            zacatek = time.time()
            # online = jsme pripojeni k feedu a chodi cerstva data
            self.online = (self.feed_connected
                           and (zacatek - self.last_msg) < FEED_ZIVY_S)
            if self.online:
                self.chyba = ""
                self.posledni_data = self.last_msg
                if not bylo_online:
                    print("Poller: feed ONLINE, data tecou")
            elif bylo_online:
                print("Poller: feed OFFLINE ({})".format(self.chyba))
            bylo_online = self.online

            try:
                self._zpracuj(db, self._snapshot_z_feedu())
            except Exception as e:
                print("Poller: chyba zpracovani ({})".format(e))

            # prubezne ukladat celkovy uptime (at prezije restart/pad)
            if time.time() - posledni_uptime >= 10:
                posledni_uptime = time.time()
                total = TOTAL_UPTIME_BASE + (time.time() - SESSION_START)
                db.execute("INSERT OR REPLACE INTO meta VALUES"
                           " ('total_uptime', ?)", (str(total),))
                db.commit()
            zbyva = POLL_S - (time.time() - zacatek)
            if zbyva > 0:
                time.sleep(zbyva)

    def _zpracuj(self, db, data):
        ted = time.time()
        seznam = data.get("aircraft", []) if isinstance(data, dict) else data
        if not isinstance(seznam, list):
            return
        nove_zive = {}

        for a in seznam:
            hexid = (a.get("hex") or "").strip().upper()
            if not hexid:
                continue
            cs = (a.get("flight") or "").strip()
            lat, lon = a.get("lat"), a.get("lon")
            alt = a.get("altitude", a.get("alt_baro"))
            if alt == "ground":
                alt = 0
            spd = a.get("speed", a.get("gs"))
            vert = a.get("vert_rate", a.get("geom_rate"))
            trk = a.get("track")
            sq = a.get("squawk") or ""
            seen_pos = a.get("seen_pos")

            info = self.lookup.letadlo(hexid)
            military = info["military"]
            mil_reason = info["mil_reason"]
            if not military:
                slovo = self.lookup.vojenska_slova(cs)
                if slovo:
                    military = 1
                    mil_reason = "klicove slovo '{}'".format(slovo)

            s = self.stav.get(hexid)
            novy_v_db = False
            if s is None:
                # letadlo nemame v pameti -> kouknout do DB
                r = db.execute("SELECT last_seen, sessions, pos_count,"
                               " max_alt, max_speed, max_dist, first_seen,"
                               " path_km, min_dist"
                               " FROM aircraft WHERE icao=?",
                               (hexid,)).fetchone()
                if r is None:
                    novy_v_db = True
                    db.execute("INSERT INTO aircraft (icao, callsign, reg,"
                               " type, type_name, type_desc, wtc,"
                               " manufacturer, country, country_iso,"
                               " military, mil_reason, airline, first_seen,"
                               " last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"
                               "?,?,?)",
                               (hexid, cs, info["reg"], info["type"],
                                info["type_name"], info["type_desc"],
                                info["wtc"], info["manufacturer"],
                                info["country"], info["iso"], military,
                                mil_reason, self.lookup.aerolinka(cs),
                                ted, ted))
                    r = (0, 0, 0, 0, 0, 0, ted, 0, None)
                s = {"session": None, "last_seen": r[0] or 0,
                     "prev_last_seen": r[0] or 0,
                     "sessions": r[1], "pos_count_total": r[2],
                     "max_alt": r[3], "max_speed": r[4], "max_dist": r[5],
                     "first_seen": r[6],
                     "path_km": r[7] or 0, "min_dist": r[8],
                     "last_pos": None, "blizko": False, "overhead": False,
                     "callsign": cs, "last_pos_ts": 0, "pos_count": 0,
                     "returning": False}
                self.stav[hexid] = s

            mezera = ted - s["last_seen"] if s["last_seen"] else 1e9

            if s["session"] is None or mezera > GAP_SESSION_S:
                # nova navsteva
                if s["session"] is not None:
                    self._zavri_session(db, s)
                navrat = (not novy_v_db) and mezera >= GAP_NAVRAT_S
                cur = db.execute(
                    "INSERT INTO sightings (icao, start_ts, end_ts, callsign)"
                    " VALUES (?,?,NULL,?)", (hexid, ted, cs))
                s["session"] = cur.lastrowid
                s["sessions"] += 1
                s["pos_count"] = 0
                s["returning"] = navrat
                s["last_pos"] = None    # nova navsteva = nova draha
                s["blizko"] = False     # prelet <5 km ohlasit znovu
                s["overhead"] = False   # prelet <3 km ohlasit znovu
                jmeno = cs or info["reg"] or hexid
                if navrat:
                    db.execute(
                        "INSERT INTO events (ts, kind, icao, callsign, text)"
                        " VALUES (?,?,?,?,?)",
                        (ted, "returning", hexid, cs,
                         "{} se vraci po {} min".format(
                             jmeno, int(mezera // 60))))
                if military:
                    db.execute(
                        "INSERT INTO events (ts, kind, icao, callsign, text)"
                        " VALUES (?,?,?,?,?)",
                        (ted, "military", hexid, cs,
                         "Vojenske letadlo {} ({})".format(
                             jmeno, mil_reason)))
                    print("!!! VOJENSKE LETADLO: {} {} [{}]".format(
                        hexid, cs, mil_reason))

            # aktualizace stavu
            if cs and cs != s["callsign"]:
                s["callsign"] = cs
                db.execute("UPDATE aircraft SET callsign=?, airline=?"
                           " WHERE icao=?",
                           (cs, self.lookup.aerolinka(cs), hexid))
                db.execute("UPDATE sightings SET callsign=? WHERE id=?",
                           (cs, s["session"]))
            s["prev_last_seen"] = s["last_seen"]
            s["last_seen"] = ted

            dist = None
            if lat is not None and lon is not None:
                dist = haversine_km(PRIJIMAC_LAT, PRIJIMAC_LON, lat, lon)
                if dist > s["max_dist"]:
                    s["max_dist"] = dist
                if s["min_dist"] is None or dist < s["min_dist"]:
                    s["min_dist"] = dist
                # prelet blize nez 5 km (vzdusna cara, bez vysky)
                jmeno_b = cs or info["reg"] or hexid
                if dist <= BLIZKO_KM and not s["blizko"]:
                    s["blizko"] = True
                    db.execute(
                        "INSERT INTO events (ts, kind, icao, callsign, text)"
                        " VALUES (?,?,?,?,?)",
                        (ted, "proximity", hexid, cs,
                         "{} proletelo {:.1f} km od nas".format(
                             jmeno_b, dist)))
                # prelet primo nad nami (< 3 km)
                if dist <= OVERHEAD_KM and not s["overhead"]:
                    s["overhead"] = True
                    db.execute(
                        "INSERT INTO events (ts, kind, icao, callsign, text)"
                        " VALUES (?,?,?,?,?)",
                        (ted, "overhead", hexid, cs,
                         "{} preletelo primo nad nami ({:.1f} km)".format(
                             jmeno_b, dist)))
            # maxima: u nevojenskych letadel ignorovat neverohodne hodnoty
            if alt is not None and isinstance(alt, (int, float)) \
               and alt > s["max_alt"] \
               and (military or alt <= MAX_VYSKA_FT):
                s["max_alt"] = alt
            if spd is not None and isinstance(spd, (int, float)) \
               and spd > s["max_speed"] \
               and (military or spd <= MAX_RYCHLOST_KT):
                s["max_speed"] = spd

            # ulozit pozici (s minimalnim odstupem)
            if (lat is not None and lon is not None
                    and (seen_pos is None or seen_pos < 10)
                    and ted - s["last_pos_ts"] >= POZICE_MIN_S):
                db.execute("INSERT INTO positions (icao, session, ts, lat,"
                           " lon, alt, speed, track, vert, dist)"
                           " VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (hexid, s["session"], ted, lat, lon,
                            alt if isinstance(alt, (int, float)) else None,
                            spd, trk, vert, dist))
                s["last_pos_ts"] = ted
                s["pos_count"] += 1
                s["pos_count_total"] += 1
                # uletena draha: soucet useku mezi pozicemi teze navstevy
                if s["last_pos"] is not None:
                    usek = haversine_km(s["last_pos"][0], s["last_pos"][1],
                                        lat, lon)
                    if usek <= MAX_SEGMENT_KM:
                        s["path_km"] += usek
                s["last_pos"] = (lat, lon)

            db.execute("UPDATE aircraft SET last_seen=?, updates=updates+1,"
                       " pos_count=?, max_alt=?, max_speed=?, max_dist=?,"
                       " path_km=?, min_dist=?,"
                       " last_lat=COALESCE(?,last_lat),"
                       " last_lon=COALESCE(?,last_lon),"
                       " last_alt=COALESCE(?,last_alt),"
                       " last_speed=COALESCE(?,last_speed),"
                       " last_track=COALESCE(?,last_track),"
                       " last_vert=COALESCE(?,last_vert),"
                       " last_squawk=CASE WHEN ?='' THEN last_squawk"
                       " ELSE ? END, sessions=? WHERE icao=?",
                       (ted, s["pos_count_total"], s["max_alt"],
                        s["max_speed"], s["max_dist"],
                        s["path_km"], s["min_dist"], lat, lon,
                        alt if isinstance(alt, (int, float)) else None,
                        spd, trk, vert, sq, sq, s["sessions"], hexid))

            nove_zive[hexid] = {
                "hex": hexid, "flight": cs, "lat": lat, "lon": lon,
                "alt": alt, "speed": spd, "track": trk, "vert": vert,
                "squawk": sq, "seen_pos": seen_pos,
                "reg": info["reg"], "type": info["type"],
                "type_name": info["type_name"],
                "type_desc": info["type_desc"], "wtc": info["wtc"],
                "manufacturer": info["manufacturer"],
                "country": info["country"], "iso": info["iso"],
                "military": military, "mil_reason": mil_reason,
                "airline": self.lookup.aerolinka(cs),
                "first_seen": s["first_seen"], "last_seen": ted,
                "sessions": s["sessions"],
                "max_alt": s["max_alt"], "max_speed": s["max_speed"],
                "max_dist": s["max_dist"], "dist": dist,
                "single": s["pos_count_total"] <= 1,
                "returning": s["returning"],
            }

        # letadla co zmizela z aircraft.json -> po case zavrit session
        for hexid, s in list(self.stav.items()):
            if hexid in nove_zive:
                continue
            if s["session"] is not None \
               and time.time() - s["last_seen"] > GAP_SESSION_S:
                self._zavri_session(db, s)
                s["session"] = None
            if time.time() - s["last_seen"] > 3600:
                del self.stav[hexid]   # po hodine uvolnit pamet

        # rekord: nejvic online letadel najednou
        if len(nove_zive) > self.max_online:
            self.max_online = len(nove_zive)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('max_online',?)",
                       (json.dumps({"count": self.max_online, "ts": ted}),))

        db.commit()
        with self.zamek:
            self.zive = nove_zive

    def snapshot(self):
        with self.zamek:
            return dict(self.zive)


# ---------------------------------------------------------------- trasy

class Trasy:
    """Trasy letu pres api.adsbdb.com s cache v databazi."""

    def __init__(self):
        self.zamek = threading.Lock()

    def ziskej(self, db, callsign):
        cs = (callsign or "").strip().upper()
        if not re.match(r"^[A-Z0-9]{3,8}$", cs):
            return {"ok": False, "duvod": "neplatny callsign"}
        r = db.execute("SELECT origin, origin_name, origin_city,"
                       " origin_country, dest, dest_name, dest_city,"
                       " dest_country, airline, updated, ok FROM routes"
                       " WHERE callsign=?", (cs,)).fetchone()
        ted = time.time()
        if r is not None:
            stari = ted - (r[9] or 0)
            if (r[10] and stari < ROUTE_CACHE_S) \
               or (not r[10] and stari < ROUTE_FAIL_S):
                if not r[10]:
                    return {"ok": False, "duvod": "trasa nenalezena"}
                return {"ok": True, "origin": r[0], "origin_name": r[1],
                        "origin_city": r[2], "origin_country": r[3],
                        "dest": r[4], "dest_name": r[5], "dest_city": r[6],
                        "dest_country": r[7], "airline": r[8]}
        # dotaz na adsbdb (mimo zamek db, ale v request vlakne)
        vysledek = None
        try:
            url = "https://api.adsbdb.com/v0/callsign/" + cs
            req = urllib.request.Request(
                url, headers={"User-Agent": "flightradar1090"})
            with urllib.request.urlopen(req, timeout=6) as odp:
                data = json.loads(odp.read().decode("utf-8"))
            fr = (data.get("response") or {}).get("flightroute") or {}
            o, d = fr.get("origin") or {}, fr.get("destination") or {}
            if o.get("icao_code") and d.get("icao_code"):
                vysledek = {
                    "origin": o.get("icao_code", ""),
                    "origin_name": o.get("name", ""),
                    "origin_city": o.get("municipality", ""),
                    "origin_country": o.get("country_name", ""),
                    "dest": d.get("icao_code", ""),
                    "dest_name": d.get("name", ""),
                    "dest_city": d.get("municipality", ""),
                    "dest_country": d.get("country_name", ""),
                    "airline": ((fr.get("airline") or {}).get("name") or ""),
                }
        except Exception as e:
            db.execute("INSERT OR REPLACE INTO routes (callsign, updated,"
                       " ok) VALUES (?,?,0)", (cs, ted))
            db.commit()
            return {"ok": False, "duvod": "api nedostupne: {}".format(e)}

        if vysledek is None:
            db.execute("INSERT OR REPLACE INTO routes (callsign, updated,"
                       " ok) VALUES (?,?,0)", (cs, ted))
            db.commit()
            return {"ok": False, "duvod": "trasa nenalezena"}
        db.execute("INSERT OR REPLACE INTO routes VALUES"
                   " (?,?,?,?,?,?,?,?,?,?,?,1)",
                   (cs, vysledek["origin"], vysledek["origin_name"],
                    vysledek["origin_city"], vysledek["origin_country"],
                    vysledek["dest"], vysledek["dest_name"],
                    vysledek["dest_city"], vysledek["dest_country"],
                    vysledek["airline"], ted))
        db.commit()
        vysledek["ok"] = True
        return vysledek


# ---------------------------------------------------------------- API

AC_SLOUPCE = ("icao, callsign, reg, type, type_name, type_desc, wtc,"
              " manufacturer, country, country_iso, military, mil_reason,"
              " airline, first_seen, last_seen, sessions, updates,"
              " pos_count, max_alt, max_speed, max_dist, last_lat,"
              " last_lon, last_alt, last_speed, last_track, last_vert,"
              " last_squawk, path_km, min_dist")


def radek_na_letadlo(r):
    return {"hex": r[0], "flight": r[1], "reg": r[2], "type": r[3],
            "type_name": r[4], "type_desc": r[5], "wtc": r[6],
            "manufacturer": r[7], "country": r[8], "iso": r[9],
            "military": r[10], "mil_reason": r[11], "airline": r[12],
            "first_seen": r[13], "last_seen": r[14], "sessions": r[15],
            "updates": r[16], "pos_count": r[17], "max_alt": r[18],
            "max_speed": r[19], "max_dist": r[20], "lat": r[21],
            "lon": r[22], "alt": r[23], "speed": r[24], "track": r[25],
            "vert": r[26], "squawk": r[27], "path_km": r[28],
            "min_dist": r[29], "single": (r[17] or 0) <= 1}


class Api:
    def __init__(self, poller, lookup, trasy):
        self.poller = poller
        self.lookup = lookup
        self.trasy = trasy
        self.heat_cache = {}
        self.stats_cache = None
        self.lokalni = threading.local()

    def db(self):
        if not hasattr(self.lokalni, "db"):
            self.lokalni.db = otevri_db()
        return self.lokalni.db

    # -- endpointy ---------------------------------------------------------

    def config(self, q):
        return {"lat": PRIJIMAC_LAT, "lon": PRIJIMAC_LON, "port": PORT,
                "feed": "{}:{}".format(SBS_HOST, SBS_PORT)}

    def live(self, q):
        ted = time.time()
        letadla = [a for a in self.poller.snapshot().values()]
        celkem = self.db().execute(
            "SELECT COUNT(*) FROM aircraft").fetchone()[0]
        session_up = ted - SESSION_START
        return {"now": ted, "online": self.poller.online,
                "chyba": self.poller.chyba, "total_count": celkem,
                "session_uptime": session_up,
                "total_uptime": TOTAL_UPTIME_BASE + session_up,
                "aircraft": letadla}

    def history(self, q):
        rozsah = (q.get("range") or ["24h"])[0]
        jen_mil = (q.get("mil") or ["0"])[0] == "1"
        cutoff = rozsah_na_cutoff(rozsah, time.time())
        sql = "SELECT {} FROM aircraft WHERE last_seen>=?".format(AC_SLOUPCE)
        par = [cutoff]
        if jen_mil:
            sql += " AND military=1"
        sql += " ORDER BY last_seen DESC LIMIT 3000"
        radky = self.db().execute(sql, par).fetchall()
        return {"range": rozsah, "count": len(radky),
                "aircraft": [radek_na_letadlo(r) for r in radky]}

    def military(self, q):
        radky = self.db().execute(
            "SELECT {} FROM aircraft WHERE military=1"
            " ORDER BY last_seen DESC LIMIT 3000".format(AC_SLOUPCE)
        ).fetchall()
        return {"count": len(radky),
                "aircraft": [radek_na_letadlo(r) for r in radky]}

    def positions(self, q):
        icao = ((q.get("icao") or [""])[0]).upper()
        rozsah = (q.get("range") or ["24h"])[0]
        cutoff = rozsah_na_cutoff(rozsah, time.time())
        radky = self.db().execute(
            "SELECT session, ts, lat, lon, alt, speed, track FROM positions"
            " WHERE icao=? AND ts>=? ORDER BY ts LIMIT 20000",
            (icao, cutoff)).fetchall()
        sessions = {}
        for ses, ts, lat, lon, alt, spd, trk in radky:
            sessions.setdefault(ses, []).append(
                [round(ts, 1), lat, lon, alt, spd, trk])
        return {"icao": icao,
                "sessions": [{"session": k, "points": v}
                             for k, v in sorted(sessions.items())]}

    def heatmap(self, q):
        rozsah = (q.get("range") or ["all"])[0]
        ted = time.time()
        klic = rozsah
        cache = self.heat_cache.get(klic)
        if cache and ted - cache[0] < 60:
            return cache[1]
        cutoff = rozsah_na_cutoff(rozsah, ted)
        radky = self.db().execute(
            "SELECT ROUND(lat,2), ROUND(lon,2), COUNT(*) FROM positions"
            " WHERE ts>=? AND lat IS NOT NULL GROUP BY 1,2", (cutoff,)
        ).fetchall()
        vysledek = {"range": rozsah, "points": [list(r) for r in radky]}
        self.heat_cache[klic] = (ted, vysledek)
        return vysledek

    def stats(self, q):
        ted = time.time()
        if self.stats_cache and ted - self.stats_cache[0] < 30:
            return self.stats_cache[1]
        db = self.db()
        celkem = db.execute("SELECT COUNT(*) FROM aircraft").fetchone()[0]
        dnes = db.execute("SELECT COUNT(*) FROM aircraft WHERE last_seen>=?",
                          (dnesni_pulnoc(),)).fetchone()[0]

        def rekord(sloupec, smer="DESC"):
            r = db.execute(
                "SELECT icao, callsign, reg, type_name, {0} FROM aircraft"
                " WHERE {0}>0 ORDER BY {0} {1} LIMIT 1".format(
                    sloupec, smer)).fetchone()
            if not r:
                return None
            return {"hex": r[0], "flight": r[1], "reg": r[2],
                    "type_name": r[3], "value": r[4]}

        # nejdele videne letadlo (podle uletene drahy) + cas a pozice
        nejdele = rekord("path_km")
        if nejdele:
            ted2 = time.time()
            doba = db.execute(
                "SELECT SUM(COALESCE(end_ts,?)-start_ts) FROM sightings"
                " WHERE icao=?", (ted2, nejdele["hex"])).fetchone()[0]
            poz = db.execute(
                "SELECT pos_count FROM aircraft WHERE icao=?",
                (nejdele["hex"],)).fetchone()[0]
            ses = db.execute(
                "SELECT sessions FROM aircraft WHERE icao=?",
                (nejdele["hex"],)).fetchone()[0]
            nejdele["seconds"] = round(doba or 0)
            nejdele["positions"] = poz
            nejdele["visits"] = ses

        # aerolinky: slucovat varianty (Wizz Air Malta + Wizz Air UK...)
        poc_aero = {}
        for a, n in db.execute(
                "SELECT airline, COUNT(*) n FROM aircraft WHERE airline!=''"
                " GROUP BY airline"):
            klic = sluc_aerolinku(a)
            poc_aero[klic] = poc_aero.get(klic, 0) + n
        aerolinky = [{"airline": a, "count": n} for a, n in
                     sorted(poc_aero.items(), key=lambda x: -x[1])[:10]]

        vyrobci_raw = db.execute(
            "SELECT manufacturer, COUNT(*) n FROM aircraft"
            " WHERE manufacturer!='' GROUP BY manufacturer").fetchall()
        soucet = sum(n for _, n in vyrobci_raw) or 1
        vyrobci, ostatni = [], 0
        for jmeno, n in sorted(vyrobci_raw, key=lambda x: -x[1]):
            pct = 100.0 * n / soucet
            if pct >= 1.0:
                vyrobci.append({"name": jmeno, "count": n,
                                "pct": round(pct, 1)})
            else:
                ostatni += n
        if ostatni:
            vyrobci.append({"name": "Ostatní", "count": ostatni,
                            "pct": round(100.0 * ostatni / soucet, 1)})

        r = db.execute("SELECT value FROM meta WHERE key='max_online'"
                       ).fetchone()
        try:
            max_online = json.loads(r[0]) if r else {"count": 0, "ts": None}
        except ValueError:
            max_online = {"count": 0, "ts": None}

        vysledek = {
            "total": celkem, "today": dnes,
            "max_online": max_online,
            "military_total": db.execute(
                "SELECT COUNT(*) FROM aircraft WHERE military=1"
            ).fetchone()[0],
            "highest": rekord("max_alt"),
            "fastest": rekord("max_speed"),
            "farthest": rekord("max_dist"),
            "longest": nejdele,
            "closest": rekord("min_dist", "ASC"),
            "airlines": aerolinky,
            "manufacturers": vyrobci,
        }
        self.stats_cache = (ted, vysledek)
        return vysledek

    def events(self, q):
        since = int((q.get("since") or ["0"])[0])
        radky = self.db().execute(
            "SELECT id, ts, kind, icao, callsign, text FROM events"
            " WHERE id>? ORDER BY id DESC LIMIT 100", (since,)).fetchall()
        return {"events": [{"id": r[0], "ts": r[1], "kind": r[2],
                            "icao": r[3], "flight": r[4], "text": r[5]}
                           for r in radky]}

    def detail(self, q):
        icao = ((q.get("icao") or [""])[0]).upper()
        r = self.db().execute(
            "SELECT {} FROM aircraft WHERE icao=?".format(AC_SLOUPCE),
            (icao,)).fetchone()
        if not r:
            return {"ok": False}
        letadlo = radek_na_letadlo(r)
        letadlo["ok"] = True
        zivy = self.poller.snapshot().get(icao)
        if zivy:
            letadlo.update({k: zivy[k] for k in
                            ("lat", "lon", "alt", "speed", "track", "vert",
                             "squawk", "seen_pos", "dist")
                            if zivy.get(k) is not None})
            letadlo["live"] = True
        else:
            letadlo["live"] = False
        return letadlo

    def route(self, q):
        cs = (q.get("callsign") or [""])[0]
        return self.trasy.ziskej(self.db(), cs)


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    api = None   # nastavi se pri startu

    def log_message(self, fmt, *args):
        pass   # nezahlcovat konzoli

    def _json(self, obj, kod=200):
        telo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(kod)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(telo)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(telo)

    def do_GET(self):
        u = urlparse(self.path)
        cesta = u.path
        q = parse_qs(u.query)
        try:
            if cesta.startswith("/api/"):
                jmeno = cesta[5:].strip("/")
                metoda = getattr(self.api, jmeno, None)
                if metoda is None or jmeno.startswith("_"):
                    self._json({"chyba": "neznamy endpoint"}, 404)
                    return
                self._json(metoda(q))
                return
            self._soubor(cesta)
        except (ConnectionAbortedError, BrokenPipeError):
            pass
        except Exception as e:
            try:
                self._json({"chyba": str(e)}, 500)
            except Exception:
                pass

    def _soubor(self, cesta):
        if cesta == "/":
            cesta = "/index.html"
        # zadne ../ apod.
        bezpecna = os.path.normpath(cesta.lstrip("/"))
        if bezpecna.startswith("..") or os.path.isabs(bezpecna):
            self.send_error(403)
            return
        plna = os.path.join(WEB_ROOT, bezpecna)
        if not os.path.isfile(plna):
            self.send_error(404)
            return
        pripona = os.path.splitext(plna)[1].lower()
        mime = MIME.get(pripona, "application/octet-stream")
        with open(plna, "rb") as f:
            telo = f.read()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(telo)))
        if pripona in (".woff2", ".woff", ".ttf", ".png", ".svg"):
            self.send_header("Cache-Control", "max-age=86400")
        else:
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(telo)


def main():
    print("=== FLIGHTRADAR1090 BACKEND ===")
    if not MA_CONFIG:
        print("CHYBA: chybi config.ini")
        print("    Zkopiruj config.example.ini na config.ini")
        print("    a vypln v sekci [prijimac] polohu sve anteny.")
        sys.exit(1)
    if PRIJIMAC_LAT is None or PRIJIMAC_LON is None:
        print("CHYBA: v config.ini neni vyplnena poloha prijimace")
        print("    Doplnit do {}:".format(CFG_CESTA))
        print("        [prijimac]")
        print("        lat = <zemepisna sirka, napr. z Google Maps>")
        print("        lon = <zemepisna delka>")
        sys.exit(1)
    print("Config: {}".format(CFG_CESTA))
    print("Prijimac: {:.4f}, {:.4f}".format(PRIJIMAC_LAT, PRIJIMAC_LON))
    if not os.path.exists(LOOKUP_CESTA):
        print("CHYBA: chybi lookup.sqlite - spust nejdriv:")
        print("    python build_lookup.py")
        sys.exit(1)
    if not os.path.isdir(WEB_ROOT):
        print("POZOR: chybi {} (web pojede az bude)".format(WEB_ROOT))

    # inicializace databaze hned na startu
    db = otevri_db()
    db.executescript(SCHEMA)
    db.commit()

    # migrace: doplnit sloupce path_km / min_dist do starsi databaze
    novy_sloupec = False
    for sloupec, definice in (("path_km", "REAL DEFAULT 0"),
                              ("min_dist", "REAL")):
        try:
            db.execute("ALTER TABLE aircraft ADD COLUMN {} {}".format(
                sloupec, definice))
            novy_sloupec = True
        except sqlite3.OperationalError:
            pass    # sloupec uz existuje

    # dopocitat drahu a nejmensi vzdalenost ze starych pozic
    if novy_sloupec or db.execute(
            "SELECT COUNT(*) FROM aircraft WHERE path_km>0"
            ).fetchone()[0] == 0:
        drahy, minima = {}, {}
        posledni = {}
        for icao, ses, lat, lon, dist in db.execute(
                "SELECT icao, session, lat, lon, dist FROM positions"
                " WHERE lat IS NOT NULL ORDER BY icao, session, ts"):
            klic = (icao, ses)
            if klic in posledni:
                usek = haversine_km(posledni[klic][0], posledni[klic][1],
                                    lat, lon)
                if usek <= MAX_SEGMENT_KM:
                    drahy[icao] = drahy.get(icao, 0.0) + usek
            posledni[klic] = (lat, lon)
            if dist is not None and (icao not in minima
                                     or dist < minima[icao]):
                minima[icao] = dist
        for icao, km in drahy.items():
            db.execute("UPDATE aircraft SET path_km=? WHERE icao=?",
                       (km, icao))
        for icao, m in minima.items():
            db.execute("UPDATE aircraft SET min_dist=? WHERE icao=?",
                       (m, icao))
        db.commit()
        print("Migrace drah: {} letadel, minima: {}".format(
            len(drahy), len(minima)))

    # migrace: sjednotit vyrobce u driv ulozenych letadel
    zmen = 0
    for icao, vyr, typ in db.execute(
            "SELECT icao, manufacturer, type_name FROM aircraft").fetchall():
        novy = normalizuj_vyrobce(vyr, typ)
        if novy != (vyr or ""):
            db.execute("UPDATE aircraft SET manufacturer=? WHERE icao=?",
                       (novy, icao))
            zmen += 1
    if zmen:
        db.commit()
        print("Migrace vyrobcu: sjednoceno {} zaznamu".format(zmen))

    # migrace: u nevojenskych letadel opravit neverohodna maxima
    # (prepocitat z ulozenych pozic, uz s limity)
    c1 = db.execute(
        "UPDATE aircraft SET max_alt=COALESCE((SELECT MAX(p.alt)"
        " FROM positions p WHERE p.icao=aircraft.icao AND p.alt<=?), 0)"
        " WHERE military=0 AND max_alt>?", (MAX_VYSKA_FT, MAX_VYSKA_FT))
    c2 = db.execute(
        "UPDATE aircraft SET max_speed=COALESCE((SELECT MAX(p.speed)"
        " FROM positions p WHERE p.icao=aircraft.icao AND p.speed<=?), 0)"
        " WHERE military=0 AND max_speed>?",
        (MAX_RYCHLOST_KT, MAX_RYCHLOST_KT))
    if c1.rowcount or c2.rowcount:
        db.commit()
        print("Migrace maxim: opraveno {} vysek a {} rychlosti".format(
            c1.rowcount, c2.rowcount))

    # uptime: nacist nasbirany celkovy uptime, zapamatovat start tohoto behu
    global SESSION_START, TOTAL_UPTIME_BASE
    r = db.execute("SELECT value FROM meta WHERE key='total_uptime'"
                   ).fetchone()
    try:
        TOTAL_UPTIME_BASE = float(r[0]) if r else 0.0
    except (ValueError, TypeError):
        TOTAL_UPTIME_BASE = 0.0
    SESSION_START = time.time()
    print("Uptime: celkem dosud {:.0f} h".format(TOTAL_UPTIME_BASE / 3600))
    db.close()

    lookup = Lookup()
    print("Lookup databaze nactena.")
    poller = Poller(lookup)
    poller.start()

    Handler.api = Api(poller, lookup, Trasy())
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("USPECH: flightradar1090 bezi na http://localhost:{}".format(PORT))
    print("(dump1090 dekoder bezi skryte na pozadi, feed SBS {}:{})".format(
        SBS_HOST, SBS_PORT))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nUkoncuji (Ctrl+C).")


if __name__ == "__main__":
    main()
