import csv, json, os, time, logging
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from . import config

log = logging.getLogger("qd.db")
IST = timezone(timedelta(hours=5, minutes=30))
pool: ConnectionPool | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS riders (rider_id text PRIMARY KEY, name text, city text, joined_on date);
CREATE TABLE IF NOT EXISTS trips (
  trip_id text PRIMARY KEY, rider_id text NOT NULL, started_at timestamptz NOT NULL, ist_day date NOT NULL,
  status text NOT NULL, distance_km numeric NOT NULL, raw_distance text, surge numeric NOT NULL);
CREATE INDEX IF NOT EXISTS trips_rider ON trips(rider_id, ist_day);
CREATE TABLE IF NOT EXISTS payout_lines (
  line_id text PRIMARY KEY, payout_date date, rider_id text, line_type text, trip_id text, amount int);
CREATE INDEX IF NOT EXISTS lines_rider ON payout_lines(rider_id);
CREATE TABLE IF NOT EXISTS messages (
  message_id text PRIMARY KEY, rider_id text NOT NULL, text text, received_at timestamptz,
  reply text, created_at timestamptz DEFAULT now(), done_at timestamptz);
CREATE TABLE IF NOT EXISTS trace (
  id bigserial PRIMARY KEY, rider_id text NOT NULL, at timestamptz DEFAULT now(), type text NOT NULL,
  name text NOT NULL, input jsonb, output jsonb, message_id text);
CREATE INDEX IF NOT EXISTS trace_rider ON trace(rider_id, id);
CREATE TABLE IF NOT EXISTS context (rider_id text PRIMARY KEY, state jsonb NOT NULL, updated_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS payouts (
  id bigserial PRIMARY KEY, rider_id text NOT NULL, kind text NOT NULL, day date NOT NULL, amount int NOT NULL,
  reference text UNIQUE NOT NULL, idem_key text UNIQUE NOT NULL, items jsonb NOT NULL, status text NOT NULL DEFAULT 'pending',
  payswift_id text, attempts int DEFAULT 0, next_attempt_at timestamptz DEFAULT now(), last_error text,
  ops_item_id text, created_at timestamptz DEFAULT now(), paid_at timestamptz);
CREATE TABLE IF NOT EXISTS ops_items (
  id text PRIMARY KEY, rider_id text NOT NULL, type text NOT NULL, amount int, reason text NOT NULL,
  status text NOT NULL DEFAULT 'pending', payload jsonb, dedupe_key text, message_id text,
  created_at timestamptz DEFAULT now(), decided_at timestamptz, decided_by text, note text);
CREATE UNIQUE INDEX IF NOT EXISTS ops_dedupe ON ops_items(dedupe_key) WHERE status='pending' AND dedupe_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS notices (
  id bigserial PRIMARY KEY, rider_id text NOT NULL, text text NOT NULL, created_at timestamptz DEFAULT now(), delivered boolean DEFAULT false);
"""


def _dumps(o):
    return json.dumps(o, default=str, ensure_ascii=False)


def J(o):
    return Jsonb(o, dumps=_dumps)


def init_pool(retries=60):
    global pool
    if pool is not None:
        return
    p = ConnectionPool(config.DATABASE_URL, min_size=2, max_size=25, open=False,
                       kwargs={"row_factory": dict_row, "autocommit": True})
    for i in range(retries):
        try:
            p.open(wait=True, timeout=5)
            break
        except Exception as e:  # DB container still booting
            log.warning("waiting for postgres: %s", e)
            time.sleep(1)
    else:
        raise RuntimeError("postgres unavailable")
    pool = p
    with pool.connection() as c:
        c.execute(SCHEMA)


def q(sql, params=None):
    with pool.connection() as c:
        cur = c.execute(sql, params or ())
        return cur.fetchall() if cur.description else []


def q1(sql, params=None):
    r = q(sql, params)
    return r[0] if r else None


def norm_rider(r: str) -> str:
    r = (r or "").strip().upper()
    return "R%03d" % int(r[1:]) if r[1:].isdigit() else r


def norm_km(raw: str) -> Decimal:
    # Some exports carry metres (11400 = 11.4 km). Real trips never exceed ~13 km.
    v = Decimal(raw)
    return v / 1000 if v >= 100 else v


def load_data():
    """Load the ops exports once. Cleans: malformed rider ids, exact duplicate trip rows, km-vs-metres."""
    if q1("SELECT 1 AS x FROM trips LIMIT 1"):
        return
    d = config.DATA_DIR
    with pool.connection() as c, c.transaction():
        for r in csv.DictReader(open(os.path.join(d, "riders.csv"), encoding="utf-8")):
            c.execute("INSERT INTO riders VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                      (norm_rider(r["rider_id"]), r["name"], r["city"], r["joined_on"]))
        for t in csv.DictReader(open(os.path.join(d, "trips.csv"), encoding="utf-8")):
            ts = datetime.fromisoformat(t["started_at"].replace("Z", "+00:00"))
            c.execute("INSERT INTO trips VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (trip_id) DO NOTHING",
                      (t["trip_id"].strip().upper(), norm_rider(t["rider_id"]), ts, ts.astimezone(IST).date(),
                       t["status"].strip(), norm_km(t["distance_km"]), t["distance_km"], Decimal(t["surge_multiplier"])))
        for l in csv.DictReader(open(os.path.join(d, "payout_lines.csv"), encoding="utf-8")):
            c.execute("INSERT INTO payout_lines VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                      (l["line_id"], l["payout_date"], norm_rider(l["rider_id"]), l["line_type"],
                       (l["trip_id"] or None), int(l["amount"])))
    log.info("data loaded")


def trace(rider_id, type_, name, inp=None, out=None, message_id=None):
    q("INSERT INTO trace(rider_id,type,name,input,output,message_id) VALUES (%s,%s,%s,%s,%s,%s)",
      (rider_id, type_, name, J(inp), J(out), message_id))
