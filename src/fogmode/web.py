"""Web Lambda handler for Fog Mode (Function URL / HTTP API v2).

Routes:
    GET  /                Serve web/index.html
    POST /api/trip        Validate input, cap trips/live calls, store CONFIG, return {"trip": id}
    GET  /api/status      Return status card ONLY (never email or phone)
    POST /api/replay      Reset replay STATE and kick off one check

Environment variables:
    TABLE_NAME       DynamoDB table name (default: fogmode)
    CHECK_FUNCTION   Checker Lambda function name (default: fogmode-check)
    DATA_MODE        "replay" (default) or "live"
    DATA_DIR         Optional override path to data/
    MAX_TRIPS        Max total trips accepted (default: 50)
    MAX_LIVE_CALLS   Max live RailRadar calls allowed (default: 20)
"""
import hashlib
import json
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fogmode.handler import (
    DEFAULT_LIVE_COOLDOWN_SECONDS,
    DEFAULT_MAX_LIVE_CALLS,
    DEFAULT_MAX_LIVE_REFRESHES,
    DEFAULT_MAX_REPLAY_TICKS,
    IST,
    QUOTA_KEY,
    data_dir,
    fetch_live_cached,
    from_dynamo,
    live_enabled,
    to_dynamo,
)
from fogmode.live import DataUnavailable, train2_start_date
from fogmode.replay import Run, TrainCancelled, common_stations, sample_path

DEFAULT_MAX_TRIPS = 50
DEFAULT_MAX_LIVE_IP_TRIPS = 2
DEFAULT_REPLAY_ADVANCE_SECONDS = 2.5
MAX_BODY_BYTES = 4096

TRAIN_RE = re.compile(r"^\d{4,6}$")
STATION_RE = re.compile(r"^[A-Za-z][A-Za-z\s()/.\-]{0,39}$")
STATION_PAREN_RE = re.compile(r"\(([A-Za-z]{1,6})\)\s*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

CITY_ALIASES = {
    "DELHI": ("DLI", "NDLS", "DEC", "NZM", "DEE"),
    "OLD DELHI": ("DLI",),
    "NEW DELHI": ("NDLS",),
    "JAIPUR": ("JP",),
    "AHMEDABAD": ("ADI", "SBIB"),
    "PATNA": ("PNBE", "PPTA", "RJPB"),
    "MUMBAI": ("CSMT", "MMCT", "BCT", "BDTS", "LTT"),
    "KOLKATA": ("HWH", "SDAH", "KOAA"),
    "BENGALURU": ("SBC", "YPR", "SMVB"),
    "BANGALORE": ("SBC", "YPR", "SMVB"),
    "CHENNAI": ("MAS", "MS", "TBM"),
    "HYDERABAD": ("SC", "HYB", "KCG"),
    "LUCKNOW": ("LKO", "LJN"),
    "KANPUR": ("CNB",),
    "VARANASI": ("BSB",),
    "PRAYAGRAJ": ("PRYJ",),
    "ALLAHABAD": ("PRYJ",),
    "KATHGODAM": ("KGM",),
    "JAISALMER": ("JSM",),
    "JODHPUR": ("JU",),
    "MORADABAD": ("MB",),
    "GURUGRAM": ("GGN",),
    "GURGAON": ("GGN",),
}
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,120}\.[^@\s]{2,24}$")
PHONE_RE = re.compile(r"^[+\d\s\-()]{7,20}$")
TRIP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

ALLOWED_CARD_FIELDS = (
    "level", "spare", "breakdown", "headline", "delay1",
    "train1", "train2", "option", "age", "stale", "clock", "next_check", "sim",
)
ALLOWED_LEG_FIELDS = ("label", "delay", "sched", "when", "platform", "note")

SEC_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def _response(status_code, body, content_type="application/json"):
    payload = body if isinstance(body, str) else json.dumps(body)
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": content_type, "Cache-Control": "no-store", **SEC_HEADERS},
        "body": payload,
    }


def _html_path():
    here = Path(__file__).resolve()
    for base in (here.parents[1], here.parents[2]):  # Lambda zip, or repo root
        candidate = base / "web" / "index.html"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("web/index.html not found")


def _parse_json_body(event, max_bytes=MAX_BODY_BYTES):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        import base64
        raw = base64.b64decode(raw).decode("utf-8", errors="strict")
    if len(raw.encode("utf-8")) > max_bytes:
        raise ValueError("Request body is too large.")
    if not raw.strip():
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Request body must be a JSON object.")
    return data


def _clean_str(value, max_len):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Invalid field type.")
    s = value.strip()
    if len(s) > max_len:
        raise ValueError("Field is too long.")
    return s


def validate_trip(body):
    """Validate and normalize form inputs for POST /api/trip."""
    if not isinstance(body, dict):
        raise ValueError("Invalid request.")

    train1 = _clean_str(body.get("train1"), 6)
    if not TRAIN_RE.match(train1):
        raise ValueError("First train number must be 4 to 6 digits.")

    train2 = _clean_str(body.get("train2"), 6)
    if train2:
        if not TRAIN_RE.match(train2):
            raise ValueError("Second train number must be 4 to 6 digits.")
        if train2 == train1:
            raise ValueError("First and second train numbers must be different.")

    board_from = _clean_str(body.get("from"), 40)
    if board_from and not STATION_RE.match(board_from):
        raise ValueError("Boarding station must be a city name or station code.")

    get_off = _clean_str(body.get("to"), 40)
    if get_off and not STATION_RE.match(get_off):
        raise ValueError("Destination must be a city name or station code.")

    date1_str = _clean_str(body.get("date"), 10)
    if not DATE_RE.match(date1_str):
        raise ValueError("Date must be in YYYY-MM-DD format.")
    try:
        date1 = date.fromisoformat(date1_str)
    except ValueError:
        raise ValueError("Invalid calendar date.")

    email = _clean_str(body.get("email"), 120)
    if not EMAIL_RE.match(email):
        raise ValueError("Please enter a valid email address.")

    phone = _clean_str(body.get("phone"), 20)
    if phone and not PHONE_RE.match(phone):
        raise ValueError("Phone number contains invalid characters.")

    return {
        "train1": train1,
        "train2": train2 or None,
        "from": board_from or None,
        "to": get_off or None,
        "date1": date1.isoformat(),
        "email": email,
        "phone": phone or None,
    }


def _consume_trip_slot(table, limit):
    """Check and atomically increment the total trips counter in DynamoDB."""
    if hasattr(table, "update_item"):
        from botocore.exceptions import ClientError

        try:
            table.update_item(
                Key=QUOTA_KEY,
                UpdateExpression="SET trips = if_not_exists(trips, :zero) + :one",
                ConditionExpression="attribute_not_exists(trips) OR trips < :limit",
                ExpressionAttributeValues={":zero": 0, ":one": 1, ":limit": limit},
            )
            return True
        except ClientError as err:
            if err.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
    item = table.get_item(Key=QUOTA_KEY).get("Item", {})
    used = int(item.get("trips", 0))
    if used >= limit:
        return False
    table.put_item(Item={**QUOTA_KEY, **item, "trips": used + 1})
    return True


def _sanitize_card(raw_card):
    """Strict allow-list copy so email, phone, or unexpected attributes never leak."""
    if not isinstance(raw_card, dict):
        return None
    card = from_dynamo(raw_card)
    out = {}
    for key in ALLOWED_CARD_FIELDS:
        if key in ("train1", "train2"):
            leg = card.get(key)
            if isinstance(leg, dict):
                out[key] = {lk: leg.get(lk) for lk in ALLOWED_LEG_FIELDS if lk in leg}
            else:
                out[key] = None
        else:
            out[key] = card.get(key)
    return out


def _resolve_station(run, query):
    """Resolve an IRCTC code, 'City (CODE)', or city/station name against a Run's stops."""
    if not query:
        return None
    q = query.strip()
    m = STATION_PAREN_RE.search(q)
    if m:
        q = m.group(1)
    upper = q.upper()
    codes = {s["stationCode"]: s for s in run.stops}
    if upper in codes:
        return upper
    for alias in CITY_ALIASES.get(upper, ()):
        if alias in codes:
            return alias
    # Prefix match on stationName first, then substring match.
    for s in run.stops:
        name = (s.get("stationName") or "").upper()
        if name.startswith(upper):
            return s["stationCode"]
    for s in run.stops:
        name = (s.get("stationName") or "").upper()
        if upper in name:
            return s["stationCode"]
    raise KeyError(query)


def _resolve_replay(folder, data):
    """Try matching recorded sample files in data/ for replay mode (0 API calls)."""
    p1 = sample_path(folder, data["train1"], data["date1"])
    if not p1.is_file():
        return None, None, None
    run1 = Run(p1)
    if data["from"]:
        data["from"] = _resolve_station(run1, data["from"])
    if not data["train2"]:
        if data["to"]:
            data["to"] = _resolve_station(run1, data["to"])
        return "replay", None, None

    # Check train 2 on date1 first, then date1 + 1 day for overnight connections.
    d1 = date.fromisoformat(data["date1"])
    for cand in (d1, d1 + timedelta(days=1)):
        p2 = sample_path(folder, data["train2"], cand)
        if p2.is_file():
            run2 = Run(p2)
            if data["to"]:
                data["to"] = _resolve_station(run2, data["to"])
            shared = common_stations(run1, run2)
            if not shared:
                raise ValueError("Those two trains do not share a valid change station.")
            return "replay", cand.isoformat(), shared[0][0]
    return None, None, None


def _client_ip(event):
    http = event.get("requestContext", {}).get("http", {})
    if http.get("sourceIp"):
        return str(http["sourceIp"]).strip()
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    xff = headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return "unknown"


def _consume_ip_live_slot(table, ip, limit):
    """Limit live trips per hashed client IP per day (raw IP is never stored)."""
    today = datetime.now(IST).date().isoformat()
    ip_hash = hashlib.sha256(ip.encode("utf-8")).hexdigest()[:16]
    key = {"pk": f"IP#{ip_hash}", "sk": f"DAY#{today}"}
    if hasattr(table, "update_item"):
        from botocore.exceptions import ClientError

        try:
            table.update_item(
                Key=key,
                UpdateExpression="SET trips = if_not_exists(trips, :zero) + :one",
                ConditionExpression="attribute_not_exists(trips) OR trips < :limit",
                ExpressionAttributeValues={":zero": 0, ":one": 1, ":limit": limit},
            )
            return True
        except ClientError as err:
            if err.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
    item = table.get_item(Key=key).get("Item", {})
    used = int(item.get("trips", 0))
    if used >= limit:
        return False
    table.put_item(Item={**key, "trips": used + 1})
    return True


def _resolve_trip_plan(table, env, data, folder, client_ip="unknown"):
    """Determine replay vs live mode, date2, and change station safely."""
    try:
        mode, date2, change = _resolve_replay(folder, data)
    except KeyError as err:
        raise ValueError(f"Station not found on train route: {err}") from None
    if mode == "replay":
        return mode, date2, change

    if not live_enabled(env):
        raise ValueError(
            "No recorded data for that date. Try 12413 and 15013 on 2026-12-17."
        )

    d1 = date.fromisoformat(data["date1"])
    today_ist = datetime.now(IST).date()
    if d1 not in (today_ist, today_ist - timedelta(days=1)):
        raise ValueError(
            "Live checking only runs for today or yesterday's trains. "
            "Try 12413 and 15013 on 2026-12-17."
        )

    ip_limit = int(env.get("MAX_LIVE_IP_TRIPS", DEFAULT_MAX_LIVE_IP_TRIPS))
    if not _consume_ip_live_slot(table, client_ip, ip_limit):
        raise PermissionError("Live checking is paused (quota). Try the demo night.")

    key = env["RAILRADAR_API_KEY"]
    try:
        run1 = Run(fetch_live_cached(table, data["train1"], d1, key, env))
    except DataUnavailable as err:
        raise RuntimeError(str(err)) from None

    if data["from"]:
        try:
            data["from"] = _resolve_station(run1, data["from"])
        except KeyError:
            raise ValueError(f"Train {data['train1']} does not stop at {data['from']}.") from None

    if not data["train2"]:
        if data["to"]:
            try:
                data["to"] = _resolve_station(run1, data["to"])
            except KeyError:
                raise ValueError(f"Train {data['train1']} does not stop at {data['to']}.") from None
        return "live", None, None

    run2 = None
    shared = []
    last_err = None
    for cand_date in (d1, d1 + timedelta(days=1)):
        try:
            cand_run = Run(fetch_live_cached(table, data["train2"], cand_date, key, env))
        except DataUnavailable as err:
            last_err = err
            continue
        cand_shared = common_stations(run1, cand_run)
        if cand_shared:
            run2, shared = cand_run, cand_shared
            break
        if run2 is None:
            run2 = cand_run

    if run2 is None:
        raise RuntimeError(str(last_err)) from None
    if not shared:
        raise ValueError("Those two trains do not share a valid change station.")
    if data["to"]:
        try:
            data["to"] = _resolve_station(run2, data["to"])
        except KeyError:
            raise ValueError(f"Train {data['train2']} does not stop at {data['to']}.") from None
    change_code = shared[0][0]
    arr = datetime.fromisoformat(run1.stop(change_code)["scheduledArrival"])
    try:
        d2 = train2_start_date(arr, run2, change_code)
    except TrainCancelled as err:
        raise ValueError(str(err)) from None
    return "live", d2.isoformat(), change_code


def _claim_replay_advance(table, trip_id, now_utc, min_age_seconds):
    """Atomically claim one replay advance slot so concurrent polls do not double-tick."""
    cutoff = (now_utc - timedelta(seconds=min_age_seconds)).isoformat()
    key = {"pk": f"TRIP#{trip_id}", "sk": "STATE"}
    if hasattr(table, "update_item"):
        from botocore.exceptions import ClientError

        try:
            table.update_item(
                Key=key,
                UpdateExpression="SET updated_at = :now",
                ConditionExpression="attribute_not_exists(updated_at) OR updated_at <= :cutoff",
                ExpressionAttributeValues={":now": now_utc.isoformat(), ":cutoff": cutoff},
            )
            return True
        except ClientError as err:
            if err.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
    item = table.get_item(Key=key).get("Item")
    if not item:
        return True
    prev = item.get("updated_at")
    if prev and prev > cutoff:
        return False
    table.put_item(Item={**item, "updated_at": now_utc.isoformat()})
    return True


def _maybe_advance_replay(table, env, invoker, trip_id, cfg_item, state_item, now_utc=None):
    """Advance replay trips every ~2.5s (up to tick cap), or live trips at most every 10m (up to 3x)."""
    if invoker is None or not env.get("CHECK_FUNCTION", "fogmode-check"):
        return state_item
    if not cfg_item:
        return state_item
    trip_mode = "live" if live_enabled(env) and cfg_item.get("mode") == "live" else "replay"
    now_utc = now_utc or datetime.now(timezone.utc)

    if trip_mode == "live":
        max_refreshes = int(env.get("MAX_LIVE_REFRESHES", DEFAULT_MAX_LIVE_REFRESHES))
        if state_item and int(state_item.get("live_refreshes") or 0) >= max_refreshes:
            return state_item
        min_age = float(env.get("LIVE_COOLDOWN_SECONDS", DEFAULT_LIVE_COOLDOWN_SECONDS))
    else:
        if state_item:
            if state_item.get("finished"):
                return state_item
            max_ticks = int(env.get("MAX_REPLAY_TICKS", DEFAULT_MAX_REPLAY_TICKS))
            if int(state_item.get("ticks") or 0) >= max_ticks:
                return state_item
        min_age = float(env.get("REPLAY_ADVANCE_SECONDS", DEFAULT_REPLAY_ADVANCE_SECONDS))

    if state_item and state_item.get("updated_at"):
        try:
            last_updated = datetime.fromisoformat(state_item["updated_at"])
            if last_updated.tzinfo is None:
                last_updated = last_updated.replace(tzinfo=timezone.utc)
            if (now_utc - last_updated).total_seconds() < min_age:
                return state_item
        except ValueError:
            pass

    if not _claim_replay_advance(table, trip_id, now_utc, min_age):
        return state_item

    _invoke_check(invoker, env.get("CHECK_FUNCTION", "fogmode-check"), trip_id)
    return table.get_item(Key={"pk": f"TRIP#{trip_id}", "sk": "STATE"}).get("Item")


def _invoke_check(invoker, function_name, trip_id):
    if invoker is None or not function_name:
        return
    invoker.invoke(
        FunctionName=function_name,
        InvocationType="RequestResponse",
        Payload=json.dumps({"trip_id": trip_id}).encode("utf-8"),
    )


def handle_request(event, env, table, invoker=None):
    """Framework-agnostic router for unit testing and AWS Lambda execution."""
    http = event.get("requestContext", {}).get("http", {})
    method = (http.get("method") or event.get("httpMethod") or "GET").upper()
    path = event.get("rawPath") or event.get("path") or "/"
    params = event.get("queryStringParameters") or {}

    if method == "OPTIONS":
        return _response(204, "")

    if method == "GET" and path in ("/", "/index.html"):
        return _response(200, _html_path().read_text(encoding="utf-8"), "text/html; charset=utf-8")

    if method == "POST" and path == "/api/trip":
        try:
            body = _parse_json_body(event, MAX_BODY_BYTES)
            data = validate_trip(body)
        except ValueError as err:
            return _response(400, {"error": str(err)})

        max_trips = int(env.get("MAX_TRIPS", DEFAULT_MAX_TRIPS))
        folder = data_dir(env)
        try:
            mode, date2, change = _resolve_trip_plan(table, env, data, folder, client_ip=_client_ip(event))
        except ValueError as err:
            return _response(400, {"error": str(err)})
        except PermissionError as err:
            return _response(429, {"error": str(err)})
        except RuntimeError as err:
            return _response(502, {"error": str(err)})

        if not _consume_trip_slot(table, max_trips):
            return _response(429, {"error": "Trip limit reached for this demo."})

        trip_id = secrets.token_urlsafe(12)
        config = {
            "pk": f"TRIP#{trip_id}",
            "sk": "CONFIG",
            "train1": data["train1"],
            "date1": data["date1"],
            "train2": data["train2"],
            "date2": date2,
            "change": change,
            "from": data["from"],
            "to": data["to"],
            "email": data["email"],
            "phone": data["phone"],
            "mode": mode,
            "mct": 10,
            "step": 15,
        }
        table.put_item(Item={k: to_dynamo(v) for k, v in config.items() if v is not None})
        _invoke_check(invoker, env.get("CHECK_FUNCTION", "fogmode-check"), trip_id)
        return _response(200, {"trip": trip_id})

    if method == "GET" and path == "/api/status":
        trip_id = _clean_str(params.get("trip"), 64) if isinstance(params.get("trip"), str) else ""
        if not trip_id or not TRIP_ID_RE.match(trip_id):
            return _response(400, {"error": "Invalid trip id."})

        cfg_item = table.get_item(Key={"pk": f"TRIP#{trip_id}", "sk": "CONFIG"}).get("Item")
        state_item = table.get_item(Key={"pk": f"TRIP#{trip_id}", "sk": "STATE"}).get("Item")
        if not cfg_item and not state_item:
            return _response(404, {"error": "Trip not found."})

        state_item = _maybe_advance_replay(table, env, invoker, trip_id, cfg_item, state_item)
        card = _sanitize_card(state_item.get("card")) if state_item else None
        if card is not None:
            return _response(200, card)

        return _response(200, {
            "level": "INFO",
            "spare": None,
            "headline": "Waiting for the first train sighting.",
            "delay1": 0,
            "train1": None,
            "train2": None,
            "option": None,
            "age": 0,
            "stale": False,
            "next_check": "soon",
            "sim": True,
        })

    if method == "POST" and path == "/api/replay":
        try:
            body = _parse_json_body(event, 1024)
        except ValueError as err:
            return _response(400, {"error": str(err)})
        trip_id = _clean_str(body.get("trip"), 64) if isinstance(body.get("trip"), str) else ""
        if not trip_id or not TRIP_ID_RE.match(trip_id):
            return _response(400, {"error": "Invalid trip id."})

        cfg_exists = bool(table.get_item(Key={"pk": f"TRIP#{trip_id}", "sk": "CONFIG"}).get("Item"))
        if not cfg_exists:
            return _response(404, {"error": "Trip not found."})

        table.delete_item(Key={"pk": f"TRIP#{trip_id}", "sk": "STATE"})
        _invoke_check(invoker, env.get("CHECK_FUNCTION", "fogmode-check"), trip_id)
        return _response(200, {"ok": True, "trip": trip_id})

    return _response(404, {"error": "Not found."})


def lambda_handler(event, context):
    import boto3

    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    invoker = boto3.client("lambda")
    return handle_request(event, os.environ, table, invoker=invoker)
