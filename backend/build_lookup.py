# -*- coding: utf-8 -*-
"""
build_lookup.py - jednorazove sestaveni vyhledavaci databaze lookup.sqlite

Zdroje:
  - ../web_root-Tar1090/db2/*.js  ... registrace, typ, popis, military flag
  - ../aircraft-database.csv.sqlite ... vyrobce (manufacturer)
  - hex_staty.json                ... hex rozsahy -> stat
  - ../web_root-Tar1090/db2/ranges.js ... vojenske hex rozsahy

Vystup: lookup.sqlite s tabulkami ac, country, mil_ranges

JAK SPUSTIT:
    python build_lookup.py
"""

import functools
import json
import os
import re
import sqlite3
import sys

print = functools.partial(print, flush=True)

ZDE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(ZDE)
DB2_DIR = os.path.join(REPO, "web_root-Tar1090", "db2")
AC_DB = os.path.join(REPO, "aircraft-database.csv.sqlite")
HEX_STATY = os.path.join(ZDE, "hex_staty.json")
VYSTUP = os.path.join(ZDE, "lookup.sqlite")


def nacti_db2():
    """Vrati {icao: (reg, typ, popis, military)} ze vsech db2 souboru."""
    letadla = {}
    soubory = [f for f in os.listdir(DB2_DIR)
               if re.match(r"^[0-9A-Fa-f]{1,3}\.js$", f)]
    print("db2: nacitam {} souboru...".format(len(soubory)))
    for jmeno in sorted(soubory):
        prefix = jmeno[:-3].upper()
        with open(os.path.join(DB2_DIR, jmeno), "r", encoding="utf-8") as f:
            data = json.load(f)
        for klic, zaznam in data.items():
            if klic == "children":
                continue
            if not isinstance(zaznam, list) or len(zaznam) < 3:
                continue
            icao = (prefix + klic).upper()
            reg = zaznam[0] or ""
            typ = zaznam[1] or ""
            flagy = zaznam[2] or ""
            popis = zaznam[3] if len(zaznam) > 3 and zaznam[3] else ""
            military = 1 if flagy[:1] == "1" else 0
            letadla[icao] = (reg, typ, popis, military)
    return letadla


def main():
    if os.path.exists(VYSTUP):
        os.remove(VYSTUP)
    db = sqlite3.connect(VYSTUP)
    c = db.cursor()
    c.execute("CREATE TABLE ac (icao TEXT PRIMARY KEY, reg TEXT, type TEXT,"
              " desc TEXT, manufacturer TEXT, military INTEGER)")
    c.execute("CREATE TABLE country (start INTEGER, end INTEGER,"
              " iso TEXT, name TEXT)")
    c.execute("CREATE TABLE mil_ranges (start INTEGER, end INTEGER)")
    c.execute("CREATE TABLE operators (prefix TEXT PRIMARY KEY, name TEXT,"
              " country TEXT, radio TEXT)")
    c.execute("CREATE TABLE types (type TEXT PRIMARY KEY, name TEXT,"
              " desc TEXT, wtc TEXT)")

    # 1) db2 -> zakladni zaznamy
    letadla = nacti_db2()
    print("db2: {} letadel".format(len(letadla)))
    c.executemany("INSERT INTO ac (icao, reg, type, desc, manufacturer,"
                  " military) VALUES (?,?,?,?,'',?)",
                  [(i, r, t, d, m) for i, (r, t, d, m) in letadla.items()])

    # 2) vyrobce z aircraft-database.csv.sqlite (a doplneni chybejicich)
    if os.path.exists(AC_DB):
        zdroj = sqlite3.connect(AC_DB)
        # databaze obsahuje i ne-UTF8 texty -> dekodovat shovivave
        zdroj.text_factory = lambda b: b.decode("utf-8", "replace")
        doplneno = aktualizovano = 0
        for icao24, reg, vyrobce, typ, _cs in zdroj.execute(
                "SELECT icao24, reg, manufacturer, type, callsign"
                " FROM aircrafts"):
            icao = (icao24 or "").strip().upper()
            if not icao:
                continue
            vyrobce = (vyrobce or "").strip()
            if icao in letadla:
                if vyrobce:
                    c.execute("UPDATE ac SET manufacturer=? WHERE icao=?",
                              (vyrobce, icao))
                    aktualizovano += 1
            else:
                c.execute("INSERT OR IGNORE INTO ac VALUES (?,?,?,?,?,0)",
                          (icao, (reg or "").strip(), (typ or "").strip(),
                           "", vyrobce))
                doplneno += 1
        zdroj.close()
        print("aircraft-database: vyrobce u {}, novych {}".format(
            aktualizovano, doplneno))
    else:
        print("POZOR: {} nenalezen, vyrobci budou chybet".format(AC_DB))

    # 3) staty podle hex rozsahu
    with open(HEX_STATY, "r", encoding="utf-8") as f:
        staty = json.load(f)
    c.executemany("INSERT INTO country VALUES (?,?,?,?)",
                  [(int(s["start"], 16), int(s["end"], 16),
                    s.get("iso", ""), s.get("name", "")) for s in staty])
    print("staty: {} rozsahu".format(len(staty)))

    # 4) vojenske hex rozsahy
    with open(os.path.join(DB2_DIR, "ranges.js"), "r", encoding="utf-8") as f:
        rozsahy = json.load(f)["military"]
    c.executemany("INSERT INTO mil_ranges VALUES (?,?)",
                  [(int(a, 16), int(b, 16)) for a, b in rozsahy])
    print("vojenske rozsahy: {}".format(len(rozsahy)))

    # 5) aerolinky podle prefixu callsignu
    with open(os.path.join(DB2_DIR, "operators.js"), "r",
              encoding="utf-8") as f:
        operatori = json.load(f)
    c.executemany("INSERT OR IGNORE INTO operators VALUES (?,?,?,?)",
                  [(p, o.get("n", ""), o.get("c", ""), o.get("r", ""))
                   for p, o in operatori.items()])
    print("aerolinky: {} prefixu".format(len(operatori)))

    # 6) typy letadel (nazev, kategorie L2J/H1T..., vahova trida)
    with open(os.path.join(DB2_DIR, "icao_aircraft_types2.js"), "r",
              encoding="utf-8") as f:
        typy = json.load(f)
    c.executemany("INSERT OR IGNORE INTO types VALUES (?,?,?,?)",
                  [(t, z[0] if len(z) > 0 else "",
                    z[1] if len(z) > 1 else "",
                    z[2] if len(z) > 2 else "") for t, z in typy.items()])
    print("typy letadel: {}".format(len(typy)))

    c.execute("CREATE INDEX ix_country ON country (start, end)")
    db.commit()

    n = c.execute("SELECT COUNT(*) FROM ac").fetchone()[0]
    mil = c.execute("SELECT COUNT(*) FROM ac WHERE military=1").fetchone()[0]
    db.close()
    print("HOTOVO: lookup.sqlite ma {} letadel ({} vojenskych)".format(n, mil))


if __name__ == "__main__":
    main()
