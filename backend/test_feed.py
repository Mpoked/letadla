# -*- coding: utf-8 -*-
"""
test_feed.py - SIMULATOR dump1090 pro testovani bez SDR prijimace.

Servíruje /data/aircraft.json na portu 8080 (stejne jako dump1090.exe)
s nekolika simulovanymi letadly:
  - CSA123  ... dopravni letadlo (CZ), krouzi
  - DLH456  ... tezke letadlo A388 (DE)
  - OKFLY   ... male letadlo, nizko a pomalu
  - single  ... letadlo viditelne jen 1 update (test tecky na mape)
  - ARMY01  ... VOJENSKE letadlo (US mil hex rozsah), objevi se po 25 s

JAK SPUSTIT:
    python test_feed.py
"""

import functools
import json
import math
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

print = functools.partial(print, flush=True)

START = time.time()
LAT0, LON0 = 50.0755, 14.4378   # priklad, jen pro testovaci feed


def posun(lat, lon, track_deg, dist_km):
    rad = math.radians(track_deg)
    dlat = dist_km * math.cos(rad) / 111.32
    dlon = dist_km * math.sin(rad) / (111.32 * math.cos(math.radians(lat)))
    return lat + dlat, lon + dlon


# definice letadel: [hex, callsign, lat, lon, alt_ft, speed_kt, track,
#                    vert, squawk, objevi_se_s, zmizi_s, zataceni_deg_s]
LETADLA = [
    ["49D123", "CSA123", 49.75, 18.40, 36000, 450, 240, 0, "1000", 0, 10**9, 2.0],
    ["3C6591", "DLH456", 49.10, 17.80, 39000, 505, 75, 64, "2157", 0, 10**9, 0.0],
    ["49D8AA", "OKFLY", 49.46, 18.30, 3500, 95, 180, -128, "7000", 0, 10**9, -1.5],
    ["4B1DEF", "", 49.90, 18.90, 24000, 380, 300, 0, "4321", 20, 21.5, 0.0],
    ["AE01CE", "ARMY01", 49.05, 18.70, 28000, 420, 340, 0, "5263", 25, 10**9, 1.0],
]


def stav_letadel():
    t = time.time() - START
    vysledek = []
    for (hx, cs, lat, lon, alt, spd, trk, vert, sq,
         od, do, zataceni) in LETADLA:
        if t < od or t > do:
            continue
        let = t - od
        # zataceni + posun po draze
        kurz = (trk + zataceni * let) % 360
        # integrace po sekundach (hruba, pro test staci)
        la, lo, k = lat, lon, trk
        krok = 2.0
        s = 0.0
        while s < let:
            dt = min(krok, let - s)
            la, lo = posun(la, lo, k, spd * 1.852 / 3600 * dt)
            k = (k + zataceni * dt) % 360
            s += dt
        a = {"hex": hx, "lat": round(la, 6), "lon": round(lo, 6),
             "altitude": int(alt + vert * let / 60), "speed": spd,
             "track": int(k), "vert_rate": vert, "squawk": sq,
             "nucp": 7, "seen_pos": 0.2, "category": "A3"}
        if cs:
            a["flight"] = cs
        vysledek.append(a)
    return vysledek


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/data/aircraft.json"):
            telo = json.dumps({"now": time.time(),
                               "aircraft": stav_letadel()}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(telo)))
            self.end_headers()
            self.wfile.write(telo)
        else:
            self.send_error(404)


if __name__ == "__main__":
    print("=== TESTOVACI SIMULATOR dump1090 ===")
    server = ThreadingHTTPServer(("127.0.0.1", 8080), Handler)
    print("USPECH: simulator bezi na http://127.0.0.1:8080/data/aircraft.json")
    print("ARMY01 (vojenske) se objevi za 25 sekund")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nUkoncuji.")
