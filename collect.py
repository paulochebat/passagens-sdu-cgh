#!/usr/bin/env python3
"""Coletor de passagens SDU<->CGH (quinta -> segunda).

Duas camadas de coleta:
  1) IDA E VOLTA combinado (série contínua), para todas as quintas do horizonte,
     com frequência escalonada pela antecedência (perto = mais vezes, longe = menos).
  2) TRECHOS SÓ-IDA (ida na quinta e volta na segunda) nas viagens mais próximas,
     filtrados pelos seus horários, que é como você realmente compra.

Uso:
  python collect.py                  # coleta o que está "devido" hoje
  python collect.py --plan           # mostra o que seria coletado hoje
  python collect.py --force          # ignora a frequência (ainda respeita o orçamento)
  python collect.py --provider mock  # teste sem API
  python collect.py --export csv     # exporta tabela plana
"""
import argparse
import csv
import json
import os
import random
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "config.json")))


def _today():
    t = os.environ.get("COLETA_HOJE")  # só para testes/simulações
    return date.fromisoformat(t) if t else date.today()


TODAY = _today()


def now_iso():
    if os.environ.get("COLETA_HOJE"):
        return f"{TODAY}T10:20:00+00:00"
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


ALL_DAY = [{"start": "00:00", "end": "23:59"}]
OUT_WIN = CFG.get("outbound_windows") or ALL_DAY
RET_WIN = CFG.get("return_windows") or ALL_DAY
TIERS = {"near_weeks": 8, "near_every_days": 3, "mid_weeks": 17, "mid_every_days": 7,
         "far_every_days": 14, **CFG.get("tiers", {})}
LEGS_WEEKS = CFG.get("legs_weeks", 8)
LEGS_EVERY = CFG.get("legs_every_days", 7)
BOTH_WEEKS = CFG.get("both_weeks", 999 if CFG.get("collect_mode") == "both" else 0)
WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
            "friday": 4, "saturday": 5, "sunday": 6}

SCHEMA = """
CREATE TABLE IF NOT EXISTS searches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collected_at TEXT NOT NULL,          -- UTC ISO
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    outbound_date TEXT NOT NULL,
    return_date TEXT NOT NULL,
    days_to_departure INTEGER NOT NULL,
    provider TEXT NOT NULL,
    status TEXT NOT NULL,                -- ok | empty | error
    error TEXT,
    n_offers INTEGER DEFAULT 0,
    min_price REAL,
    currency TEXT,
    insight_level TEXT,
    typical_low REAL,
    typical_high REAL,
    price_history TEXT                   -- JSON bruto do histórico de preços do Google (quando vem)
);

CREATE TABLE IF NOT EXISTS offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    search_id INTEGER NOT NULL REFERENCES searches(id),
    rank INTEGER,
    price REAL,                          -- total ida e volta; vale para o voo de IDA listado
    airline TEXT,
    flight_number TEXT,
    stops INTEGER,
    dep_time TEXT,
    arr_time TEXT,
    duration_min INTEGER
);

CREATE TABLE IF NOT EXISTS legs (        -- trechos só-ida
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collected_at TEXT NOT NULL,
    leg TEXT NOT NULL,                   -- out (quinta) | ret (segunda)
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    flight_date TEXT NOT NULL,
    trip_out_date TEXT NOT NULL,         -- quinta da viagem (chave da viagem)
    days_to_departure INTEGER NOT NULL,  -- até a data do trecho
    provider TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    n_offers INTEGER DEFAULT 0,
    min_price REAL,                      -- qualquer horário
    currency TEXT,
    min_price_window REAL,               -- só voos dentro dos seus horários
    n_window INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS leg_offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    leg_id INTEGER NOT NULL REFERENCES legs(id),
    price REAL,
    airline TEXT,
    flight_number TEXT,
    stops INTEGER,
    dep_time TEXT,
    arr_time TEXT,
    duration_min INTEGER,
    in_window INTEGER
);

CREATE INDEX IF NOT EXISTS ix_searches_trip ON searches(origin, destination, outbound_date, collected_at);
CREATE INDEX IF NOT EXISTS ix_legs_trip ON legs(trip_out_date, leg, collected_at);

CREATE VIEW IF NOT EXISTS v_daily_min AS
SELECT date(collected_at) AS collected_day,
       origin, destination, outbound_date, return_date,
       CAST(strftime('%w', outbound_date) AS INTEGER) AS outbound_dow,
       days_to_departure,
       MIN(min_price) AS min_price
FROM searches
WHERE status = 'ok'
GROUP BY 1, 2, 3, 4, 5, 7;
"""


# ----------------------------------------------------------------- horários
def _mins(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def in_windows(dep_time, windows):
    """dep_time no formato 'YYYY-MM-DD HH:MM'."""
    if not dep_time:
        return False
    t = _mins(dep_time[-5:])
    return any(_mins(w["start"]) <= t <= _mins(w["end"]) for w in windows)


# ----------------------------------------------------------------- viagens
def planned_trips(today=None):
    """Quintas do horizonte (ida) + segunda seguinte (volta). A rota alterna a cada semana."""
    today = today or TODAY
    wd = WEEKDAYS[CFG["outbound_weekday"]]
    anchor = date.fromisoformat(CFG["anchor_thursday"])
    route_a, route_b = tuple(CFG["route_a"]), tuple(CFG["route_b"])
    first_is_a = CFG["anchor_route"].lower() == "a"

    d = date.fromisoformat(CFG["start_date"]) if CFG.get("start_date") else today + timedelta(days=1)
    d = max(d, today + timedelta(days=1))
    while d.weekday() != wd:
        d += timedelta(days=1)
    limit = today + timedelta(weeks=CFG["horizon_weeks"])

    trips = []
    while d <= limit:
        ret = d + timedelta(days=CFG["return_offset_days"])
        weeks = (d - today).days // 7
        is_a = (((d - anchor).days // 7) % 2 == 0) == first_is_a
        main, other = (route_a, route_b) if is_a else (route_b, route_a)
        trips.append({"o": main[0], "d": main[1], "out": d, "ret": ret, "weeks": weeks, "main": True})
        if weeks < BOTH_WEEKS:
            trips.append({"o": other[0], "d": other[1], "out": d, "ret": ret, "weeks": weeks, "main": False})
        d += timedelta(weeks=1)
    return trips


def rt_every(weeks):
    if weeks < TIERS["near_weeks"]:
        return TIERS["near_every_days"]
    if weeks < TIERS["mid_weeks"]:
        return TIERS["mid_every_days"]
    return TIERS["far_every_days"]


def _days_since(day):
    return (TODAY - date.fromisoformat(day)).days if day else None


def last_rt_day(con, t):
    return con.execute(
        "SELECT MAX(substr(collected_at,1,10)) FROM searches WHERE origin=? AND destination=? "
        "AND outbound_date=? AND status='ok'", (t["o"], t["d"], str(t["out"]))).fetchone()[0]


def last_leg_day(con, leg, t):
    return con.execute(
        "SELECT MAX(substr(collected_at,1,10)) FROM legs WHERE leg=? AND trip_out_date=? AND status='ok'",
        (leg, str(t["out"]))).fetchone()[0]


def build_tasks(con, trips, force=False):
    """Lista ordenada de buscas devidas hoje. Prioridade: ida e volta próximo > trechos > distantes."""
    tasks = []
    for t in trips:
        last = last_rt_day(con, t)
        if force or last is None or _days_since(last) >= rt_every(t["weeks"]):
            tasks.append((0 if t["weeks"] < TIERS["near_weeks"] else 2, t["weeks"], "rt", t))
        if t["main"] and t["weeks"] < LEGS_WEEKS:
            for leg in ("out", "ret"):
                lastl = last_leg_day(con, leg, t)
                if force or lastl is None or _days_since(lastl) >= LEGS_EVERY:
                    tasks.append((1, t["weeks"], leg, t))
    tasks.sort(key=lambda x: (x[0], x[1], x[2], x[3]["o"]))
    return tasks


# ---------------------------------------------------------------- provedores
def fetch_serpapi(origin, dest, out, ret=None):
    """ret=None => só-ida (type 2); com ret => ida e volta (type 1)."""
    key = os.environ.get("SERPAPI_KEY")
    if not key:
        raise RuntimeError("Defina a variável de ambiente SERPAPI_KEY")
    params = {
        "engine": "google_flights", "departure_id": origin, "arrival_id": dest,
        "outbound_date": out.isoformat(), "type": 1 if ret else 2,
        "adults": CFG["adults"], "currency": CFG["currency"],
        "hl": "pt", "gl": "br", "api_key": key,
    }
    if ret:
        params["return_date"] = ret.isoformat()
    url = "https://serpapi.com/search.json?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=60) as r:
        data = json.load(r)
    if "error" in data and not (data.get("best_flights") or data.get("other_flights")):
        if "hasn't returned any results" in data["error"]:
            return [], {}
        raise RuntimeError(data["error"])

    offers = []
    for item in (data.get("best_flights") or []) + (data.get("other_flights") or []):
        legs = item.get("flights") or []
        if not legs or item.get("price") is None:
            continue
        offers.append({
            "price": item["price"],
            "airline": legs[0].get("airline"),
            "flight_number": legs[0].get("flight_number"),
            "stops": len(legs) - 1,
            "dep_time": (legs[0].get("departure_airport") or {}).get("time"),
            "arr_time": (legs[-1].get("arrival_airport") or {}).get("time"),
            "duration_min": item.get("total_duration"),
        })
    pi = data.get("price_insights") or {}
    rng = pi.get("typical_price_range") or [None, None]
    insight = {"level": pi.get("price_level"), "low": rng[0], "high": rng[-1],
               "history": pi.get("price_history")}
    return offers, insight


def fetch_mock(origin, dest, out, ret=None):
    """Dados sintéticos só para testar o pipeline (horários espalhados pelo dia)."""
    days = (out - TODAY).days
    base = (330 if ret is None else 700) + max(0, 45 - days) * random.uniform(1, 3)
    offers = []
    for i in range(40):
        hour = 6 + (i * 17) // 40
        p = base if random.random() < 0.5 else base * random.uniform(1.05, 1.7)
        airline = random.choice(["Gol", "LATAM", "Azul"])
        offers.append({
            "price": round(p), "airline": airline, "flight_number": f"{airline[:2].upper()} {1000 + i}",
            "stops": 0, "dep_time": f"{out} {hour:02d}:{(i * 7) % 60:02d}",
            "arr_time": f"{out} {(hour + 1) % 24:02d}:{(i * 7 + 5) % 60:02d}", "duration_min": 65,
        })
    t0 = int(datetime(TODAY.year, TODAY.month, TODAY.day, tzinfo=timezone.utc).timestamp())
    history = [[t0 - k * 86400, round(base * random.uniform(0.9, 1.1))] for k in range(20, 0, -3)]
    return offers, {"level": "typical", "low": round(base * 0.8), "high": round(base * 1.2), "history": history}


PROVIDERS = {"serpapi": fetch_serpapi, "mock": fetch_mock}


# --------------------------------------------------------------------- banco
def connect():
    path = CFG["db_path"]
    if not os.path.isabs(path):
        path = os.path.join(HERE, path)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    cols = [r[1] for r in con.execute("PRAGMA table_info(searches)")]
    if "price_history" not in cols:  # migração de bancos criados antes desta versão
        con.execute("ALTER TABLE searches ADD COLUMN price_history TEXT")
        con.commit()
    return con


def searches_used_this_month(con, provider):
    month = TODAY.strftime("%Y-%m")
    n = 0
    for table in ("searches", "legs"):
        n += con.execute(
            f"SELECT COUNT(*) FROM {table} WHERE provider = ? AND status != 'error' "
            "AND substr(collected_at, 1, 7) = ?", (provider, month)).fetchone()[0]
    return n


def save(con, provider, origin, dest, out, ret, offers, insight, error=None):
    status = "error" if error else ("ok" if offers else "empty")
    prices = [o["price"] for o in offers]
    hist = (insight or {}).get("history")
    cur = con.execute(
        """INSERT INTO searches (collected_at, origin, destination, outbound_date, return_date,
           days_to_departure, provider, status, error, n_offers, min_price, currency,
           insight_level, typical_low, typical_high, price_history) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (now_iso(), origin, dest, out.isoformat(), ret.isoformat(), (out - TODAY).days,
         provider, status, error, len(offers), min(prices) if prices else None, CFG["currency"],
         (insight or {}).get("level"), (insight or {}).get("low"), (insight or {}).get("high"),
         json.dumps(hist) if hist else None),
    )
    sid = cur.lastrowid
    for rank, o in enumerate(sorted(offers, key=lambda x: x["price"]), start=1):
        con.execute(
            """INSERT INTO offers (search_id, rank, price, airline, flight_number, stops,
               dep_time, arr_time, duration_min) VALUES (?,?,?,?,?,?,?,?,?)""",
            (sid, rank, o["price"], o["airline"], o["flight_number"], o["stops"],
             o["dep_time"], o["arr_time"], o["duration_min"]),
        )
    con.commit()


def save_leg(con, provider, leg, origin, dest, flight_date, trip_out, offers, error=None):
    windows = OUT_WIN if leg == "out" else RET_WIN
    status = "error" if error else ("ok" if offers else "empty")
    flagged = [(o, in_windows(o["dep_time"], windows)) for o in offers]
    prices = [o["price"] for o in offers]
    wprices = [o["price"] for o, w in flagged if w]
    cur = con.execute(
        """INSERT INTO legs (collected_at, leg, origin, destination, flight_date, trip_out_date,
           days_to_departure, provider, status, error, n_offers, min_price, currency,
           min_price_window, n_window) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (now_iso(), leg, origin, dest, flight_date.isoformat(), trip_out.isoformat(),
         (flight_date - TODAY).days, provider, status, error, len(offers),
         min(prices) if prices else None, CFG["currency"],
         min(wprices) if wprices else None, len(wprices)))
    lid = cur.lastrowid
    for o, w in sorted(flagged, key=lambda x: (x[0]["price"], x[0]["dep_time"] or "")):
        con.execute(
            """INSERT INTO leg_offers (leg_id, price, airline, flight_number, stops, dep_time,
               arr_time, duration_min, in_window) VALUES (?,?,?,?,?,?,?,?,?)""",
            (lid, o["price"], o["airline"], o["flight_number"], o["stops"], o["dep_time"],
             o["arr_time"], o["duration_min"], 1 if w else 0))
    con.commit()


def export_csv(con, path="passagens_flat.csv"):
    rows = con.execute(
        """SELECT s.collected_at, s.origin, s.destination, s.outbound_date, s.return_date,
                  s.days_to_departure, s.insight_level, s.typical_low, s.typical_high,
                  o.rank, o.price, o.airline, o.flight_number, o.stops, o.dep_time, o.arr_time, o.duration_min
           FROM searches s JOIN offers o ON o.search_id = s.id ORDER BY s.collected_at, s.id, o.rank"""
    ).fetchall()
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["collected_at", "origin", "destination", "outbound_date", "return_date",
                    "days_to_departure", "insight_level", "typical_low", "typical_high",
                    "rank", "price", "airline", "flight_number", "stops", "dep_time", "arr_time", "duration_min"])
        w.writerows(rows)
    print(f"{len(rows)} linhas exportadas para {path}")


# ---------------------------------------------------------------------- main
def describe(kind, t):
    if kind == "rt":
        return f"ida e volta {t['o']}->{t['d']} {t['out']} / {t['ret']}"
    if kind == "out":
        return f"só-ida (quinta) {t['o']}->{t['d']} {t['out']}"
    return f"só-ida (segunda) {t['d']}->{t['o']} {t['ret']}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default=CFG["provider"], choices=PROVIDERS)
    ap.add_argument("--horizon", type=int, help="sobrescreve horizon_weeks")
    ap.add_argument("--plan", action="store_true", help="apenas lista o que seria coletado hoje")
    ap.add_argument("--force", action="store_true", help="ignora a frequência por camada")
    ap.add_argument("--export", choices=["csv"])
    args = ap.parse_args()
    if args.horizon:
        CFG["horizon_weeks"] = args.horizon

    con = connect()
    if args.export:
        export_csv(con)
        return

    trips = planned_trips()
    tasks = build_tasks(con, trips, force=args.force)
    budget = CFG.get("monthly_search_budget") if args.provider == "serpapi" else None
    used = searches_used_this_month(con, args.provider) if budget else 0

    if args.plan:
        for prio, weeks, kind, t in tasks:
            print(f"[{weeks:>2} sem] {describe(kind, t)}")
        rt = sum(1 for x in tasks if x[2] == "rt")
        print(f"{len(tasks)} buscas devidas hoje ({rt} ida e volta, {len(tasks) - rt} trechos) "
              f"de {len(trips)} viagens no horizonte"
              + (f" | orçamento do mês: {used}/{budget}" if budget else ""))
        return

    if budget:
        print(f"Orçamento do mês: {used}/{budget} consultas usadas; {len(tasks)} buscas devidas hoje")
    fetch = PROVIDERS[args.provider]
    ok = fail = 0
    for prio, weeks, kind, t in tasks:
        if budget and used >= budget:
            print(f"Orçamento mensal atingido ({budget}); demais buscas ficam para a próxima rodada.")
            break
        used += 1
        try:
            if kind == "rt":
                offers, insight = fetch(t["o"], t["d"], t["out"], t["ret"])
                save(con, args.provider, t["o"], t["d"], t["out"], t["ret"], offers, insight)
            elif kind == "out":
                offers, _ = fetch(t["o"], t["d"], t["out"], None)
                save_leg(con, args.provider, "out", t["o"], t["d"], t["out"], t["out"], offers)
            else:
                offers, _ = fetch(t["d"], t["o"], t["ret"], None)
                save_leg(con, args.provider, "ret", t["d"], t["o"], t["ret"], t["out"], offers)
            best = min((o["price"] for o in offers), default=None)
            print(f"[ok]   {describe(kind, t)}: {len(offers)} ofertas, menor {best}")
            ok += 1
        except Exception as e:  # noqa: BLE001
            msg = str(e)[:300]
            if kind == "rt":
                save(con, args.provider, t["o"], t["d"], t["out"], t["ret"], [], {}, error=msg)
            elif kind == "out":
                save_leg(con, args.provider, "out", t["o"], t["d"], t["out"], t["out"], [], error=msg)
            else:
                save_leg(con, args.provider, "ret", t["d"], t["o"], t["ret"], t["out"], [], error=msg)
            print(f"[erro] {describe(kind, t)}: {e}", file=sys.stderr)
            fail += 1
        time.sleep(CFG["sleep_between_calls_s"] if args.provider != "mock" else 0)
    print(f"Rodada concluída: {ok} ok, {fail} erro(s)")


if __name__ == "__main__":
    main()
