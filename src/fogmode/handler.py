"""AWS Lambda entry point: check one trip, decide the alert level, email if it changed.

Event:        {"trip_id": "jaipur-demo"}   (add "reset": true to start the replay again)
Environment:  TABLE_NAME, TOPIC_ARN, DATA_MODE (replay or live), DATA_DIR (optional),
              RAILRADAR_API_KEY (live mode only; set in the Lambda console, never in code)
DynamoDB:     TRIP#<id> / CONFIG  what to watch: train1, date1, train2, date2, change,
                                  optional mct (default 10) and step (default 15 minutes)
              TRIP#<id> / STATE   what we remember between checks
"""
import json
import math
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from fogmode.live import DataUnavailable, LiveSource, fetch_live
from fogmode.messages import HEADLINE, cancelled, compose, unavailable
from fogmode.replay import ReplaySource, Run, TrainCancelled, list_runs, sample_path
from fogmode.risk import AlertState, assess, update

IST = timezone(timedelta(hours=5, minutes=30))
MEMORY = ("last_seen", "sim_now", "cancelled", "outage", "card", "updated_at", "ticks", "finished")
DEFAULT_MAX_LIVE_CALLS = 20
DEFAULT_MAX_REPLAY_TICKS = 40
QUOTA_KEY = {"pk": "META", "sk": "QUOTA"}


def to_dynamo(value):
    """Recursively convert Python floats to Decimal so DynamoDB accepts the item."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: to_dynamo(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_dynamo(v) for v in value]
    return value


def from_dynamo(value):
    """Recursively convert DynamoDB Decimal values back to int/float for JSON."""
    if isinstance(value, Decimal):
        return int(value) if value == int(value) else float(value)
    if isinstance(value, dict):
        return {k: from_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_dynamo(v) for v in value]
    return value


def _headline(level):
    text = HEADLINE.get(level, "Status update.")
    part = text.split(": ", 1)[-1]
    return part[:1].upper() + part[1:]


def _consume_live_calls(table, count, limit):
    """Check and atomically record live API calls in DynamoDB. Returns False if capped."""
    if count <= 0:
        return True
    if hasattr(table, "update_item"):
        from botocore.exceptions import ClientError

        # Ensure quota item exists, then conditionally increment.
        try:
            table.update_item(
                Key=QUOTA_KEY,
                UpdateExpression="SET live_calls = if_not_exists(live_calls, :zero) + :n",
                ConditionExpression="attribute_not_exists(live_calls) OR live_calls <= :max_before",
                ExpressionAttributeValues={
                    ":zero": 0,
                    ":n": count,
                    ":max_before": max(-1, limit - count),
                },
            )
            return True
        except ClientError as err:
            if err.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
    item = table.get_item(Key=QUOTA_KEY).get("Item", {})
    used = int(item.get("live_calls", 0))
    if used + count > limit:
        return False
    table.put_item(Item={**QUOTA_KEY, **item, "live_calls": used + count})
    return True


def data_dir(env):
    if env.get("DATA_DIR"):
        return Path(env["DATA_DIR"])
    here = Path(__file__).resolve()
    for base in (here.parents[1], here.parents[2]):     # Lambda zip, or the repo
        if (base / "data").is_dir():
            return base / "data"
    raise FileNotFoundError("data folder not found")


def load_config(table, trip_id):
    item = table.get_item(Key={"pk": f"TRIP#{trip_id}", "sk": "CONFIG"}).get("Item")
    if not item:
        raise KeyError(f"no CONFIG item for trip {trip_id}")
    return {"train1": item["train1"], "date1": item["date1"],
            "train2": item.get("train2"), "date2": item.get("date2"),
            "change": item.get("change"), "from": item.get("from"), "to": item.get("to"),
            "mode": item.get("mode"),
            "mct": int(item.get("mct", 10)), "step": int(item.get("step", 15))}


def load_state(table, trip_id):
    item = table.get_item(Key={"pk": f"TRIP#{trip_id}", "sk": "STATE"}).get("Item", {})
    sent_at = item.get("sent_at")
    state = AlertState(level=item.get("level"), pending=item.get("pending"),
                       sent_level=item.get("sent_level"),
                       sent_at=datetime.fromisoformat(sent_at) if sent_at else None)
    memory = {k: from_dynamo(item.get(k)) if k == "card" else item.get(k) for k in MEMORY}
    return state, memory


def save_state(table, trip_id, state, memory):
    item = {"pk": f"TRIP#{trip_id}", "sk": "STATE", "level": state.level,
            "pending": state.pending, "sent_level": state.sent_level,
            "sent_at": state.sent_at.isoformat() if state.sent_at else None, **memory}
    clean = {k: to_dynamo(v) for k, v in item.items() if v is not None}
    table.put_item(Item=clean)


def build_source(cfg, mode, folder, env):
    if mode == "live":
        key = env["RAILRADAR_API_KEY"]
        return LiveSource(fetch_live(cfg["train1"], date.fromisoformat(cfg["date1"]), key),
                          fetch_live(cfg["train2"], date.fromisoformat(cfg["date2"]), key),
                          cfg["change"])
    return ReplaySource(Run(sample_path(folder, cfg["train1"], cfg["date1"])),
                        Run(sample_path(folder, cfg["train2"], cfg["date2"])), cfg["change"])


def replay_clock(src, memory, step):
    """The pretend 'now': starts at the first sighting, moves on `step` minutes per check."""
    if not src.obs:
        raise ValueError("train 1 has no recorded sightings")
    if memory.get("sim_now"):
        now = datetime.fromisoformat(memory["sim_now"])
    else:
        first = src.obs[0].time
        base = first.replace(second=0, microsecond=0)
        rem = first.minute % step
        now = base + timedelta(minutes=(step - rem) if (rem or first.second or first.microsecond) else 0)
    return now, now > src.obs[-1].time + timedelta(minutes=2 * step)


def next_option(folder, change, earliest, exclude):
    """The next other recorded train that leaves `change` after `earliest`.

    Compares clock times. If nothing leaves later the same day, the earliest
    departure of the following day is returned, marked "next day".
    """
    after, overnight = None, None
    for train, day in list_runs(folder):
        if train in exclude:
            continue
        run = Run(sample_path(folder, train, day))
        try:
            stop = run.stop(change) if not run.cancelled else None
        except KeyError:
            stop = None
        if not stop or not stop.get("isHalt") or not stop.get("scheduledDeparture"):
            continue
        leaves = datetime.fromisoformat(stop["scheduledDeparture"]).astimezone(IST).time()
        found = (leaves, train, run.name)
        if leaves >= earliest.astimezone(IST).time():
            after = min(after, found) if after else found
        else:
            overnight = min(overnight, found) if overnight else found
    if after:
        return after[0].strftime("%H:%M"), after[1], after[2]
    if overnight:
        return overnight[0].strftime("%H:%M") + " next day", overnight[1], overnight[2]
    return None


def publish(sns, topic, trip_id, message):
    subject, body = message
    sns.publish(TopicArn=topic, Subject=subject, Message=body,
                MessageAttributes={"trip": {"DataType": "String", "StringValue": trip_id}})


def build_card(level, spare, delay1, stop1, run1, arrival, arrived, age, stale,
               next_check, sim, stop2=None, run2=None, delay2=None, departure=None,
               option=None, headline=None, clock=None):
    """Build the JSON status card expected by web/index.html (never includes email/phone)."""
    option_text = None
    if option:
        when, number, name = option
        option_text = f"{number} {name} from {stop1['stationName']} at {when}"
    train2_card = None
    if stop2 is not None and run2 is not None and departure is not None:
        train2_card = {
            "label": f"{run2.train} {run2.name}",
            "delay": int(delay2 or 0),
            "when": f"leaves {departure.strftime('%H:%M')}",
            "platform": str(stop2["platform"]) if stop2.get("platform") else None,
            "note": stop2["stationName"],
        }
    return {
        "level": level,
        "spare": None if spare is None else int(round(spare)),
        "headline": headline if headline is not None else _headline(level),
        "delay1": int(delay1),
        "train1": {
            "label": f"{run1.train} {run1.name}",
            "delay": int(delay1),
            "when": f"{'arrived' if arrived else 'expected'} {arrival.strftime('%H:%M')}",
            "platform": str(stop1["platform"]) if stop1.get("platform") else None,
            "note": stop1["stationName"],
        },
        "train2": train2_card,
        "option": option_text if level == "AT RISK" else None,
        "age": max(0, int(age)),
        "stale": bool(stale),
        "clock": clock.strftime("%H:%M") if clock is not None else None,
        "next_check": next_check.strftime("%H:%M"),
        "sim": bool(sim),
    }


def _handle_single(trip_id, cfg, mode, folder, env, table, state, memory):
    """Single-train INFO update mode (no connection risk judgment)."""
    if mode == "live":
        limit = int(env.get("MAX_LIVE_CALLS", DEFAULT_MAX_LIVE_CALLS))
        if not _consume_live_calls(table, 1, limit):
            return {"trip": trip_id, "status": "live quota cap reached"}
        try:
            run1 = Run(fetch_live(cfg["train1"], date.fromisoformat(cfg["date1"]), env["RAILRADAR_API_KEY"]))
        except DataUnavailable:
            memory["outage"] = True
            save_state(table, trip_id, state, memory)
            return {"trip": trip_id, "status": "data unavailable"}
        updated_at = None
        if run1.stops:
            target = cfg.get("to") or run1.stops[-1]["stationCode"]
            stop1 = run1.stop(target)
            delay1 = stop1.get("delayArrival") or stop1.get("delayDeparture") or 0
            sched = stop1.get("scheduledArrival") or stop1.get("scheduledDeparture")
            arrival = datetime.fromisoformat(sched) + timedelta(minutes=delay1)
            arrived = stop1.get("provenance") == "observed" and bool(stop1.get("actualArrival"))
            now = datetime.now(IST)
            updated_at = now
        else:
            return {"trip": trip_id, "status": "no stops"}
        age = 0
        stale = False
    else:
        run1 = Run(sample_path(folder, cfg["train1"], cfg["date1"]))
        if run1.cancelled:
            memory["cancelled"] = True
            save_state(table, trip_id, state, memory)
            return {"trip": trip_id, "status": "cancelled"}
        target = cfg.get("to") or run1.stops[-1]["stationCode"]
        stop1 = run1.stop(target)
        obs = run1.observations(target)
        if not obs:
            raise ValueError("train 1 has no recorded sightings")
        if memory.get("sim_now"):
            now = datetime.fromisoformat(memory["sim_now"])
        else:
            first = obs[0].time
            base = first.replace(second=0, microsecond=0)
            rem = first.minute % cfg["step"]
            now = base + timedelta(minutes=(cfg["step"] - rem) if (rem or first.second or first.microsecond) else 0)
        if now > obs[-1].time + timedelta(minutes=2 * cfg["step"]):
            memory["finished"] = True
            memory["updated_at"] = datetime.now(timezone.utc).isoformat()
            save_state(table, trip_id, state, memory)
            return {"trip": trip_id, "status": "replay finished"}
        max_ticks = int(env.get("MAX_REPLAY_TICKS", DEFAULT_MAX_REPLAY_TICKS))
        ticks = int(memory.get("ticks") or 0)
        if ticks >= max_ticks:
            memory["finished"] = True
            memory["updated_at"] = datetime.now(timezone.utc).isoformat()
            save_state(table, trip_id, state, memory)
            return {"trip": trip_id, "status": "replay finished"}
        seen = [o for o in obs if o.time <= now]
        last = seen[-1] if seen else obs[0]
        delay1 = last.delay
        sched = stop1.get("scheduledArrival") or stop1.get("scheduledDeparture")
        arrival = last.time if last.code == target else datetime.fromisoformat(sched) + timedelta(minutes=delay1)
        arrived = last.code == target
        age = max(0, int((now - last.time).total_seconds() // 60))
        stale = False
        memory["last_seen"] = last.time.isoformat()
        memory["sim_now"] = (now + timedelta(minutes=cfg["step"])).isoformat()
        memory["ticks"] = ticks + 1
        memory["finished"] = False

    state.level = "INFO"
    memory["cancelled"] = memory["outage"] = False
    memory["updated_at"] = datetime.now(timezone.utc).isoformat()
    if delay1 > 0:
        headline = f"Running {delay1} min late toward {stop1['stationName']}."
    elif delay1 < 0:
        headline = f"Running {-delay1} min early toward {stop1['stationName']}."
    else:
        headline = f"On time toward {stop1['stationName']}."
    memory["card"] = build_card(
        level="INFO", spare=None, delay1=delay1, stop1=stop1, run1=run1,
        arrival=arrival, arrived=arrived, age=age, stale=stale,
        next_check=now + timedelta(minutes=cfg["step"]), sim=mode != "live",
        headline=headline, clock=now,
    )
    save_state(table, trip_id, state, memory)
    result = {"trip": trip_id, "mode": mode, "now": now.isoformat(), "level": "INFO", "emailed": False}
    print(json.dumps(result))
    return result


def handle(event, env, table, sns):
    trip_id = event["trip_id"]
    if event.get("reset"):
        table.delete_item(Key={"pk": f"TRIP#{trip_id}", "sk": "STATE"})
        return {"trip": trip_id, "status": "reset"}

    cfg, folder = load_config(table, trip_id), data_dir(env)
    env_mode = env.get("DATA_MODE", "replay")
    send_emails = str(env.get("SEND_EMAILS", "")).strip().lower() == "true"
    # Never allow a trip config to escalate a replay-only Lambda into live API calls.
    mode = "replay" if env_mode != "live" or cfg.get("mode") == "replay" else "live"
    state, memory = load_state(table, trip_id)

    if not cfg.get("train2"):
        return _handle_single(trip_id, cfg, mode, folder, env, table, state, memory)

    if mode == "live":
        limit = int(env.get("MAX_LIVE_CALLS", DEFAULT_MAX_LIVE_CALLS))
        if not _consume_live_calls(table, 2, limit):
            return {"trip": trip_id, "status": "live quota cap reached"}

    try:
        src = build_source(cfg, mode, folder, env)
    except TrainCancelled as err:
        if not memory["cancelled"]:
            if send_emails:
                publish(sns, env["TOPIC_ARN"], trip_id, cancelled(str(err).replace(" is cancelled", ""), trip_id))
            memory["cancelled"] = True
            save_state(table, trip_id, state, memory)
        return {"trip": trip_id, "status": "cancelled"}
    except DataUnavailable:
        if not memory["outage"]:
            if send_emails:
                publish(sns, env["TOPIC_ARN"], trip_id, unavailable(trip_id))
            memory["outage"] = True
            save_state(table, trip_id, state, memory)
        return {"trip": trip_id, "status": "data unavailable"}
    memory["cancelled"] = memory["outage"] = False

    if mode == "live":
        now = datetime.now(IST)
    else:
        now, finished = replay_clock(src, memory, cfg["step"])
        max_ticks = int(env.get("MAX_REPLAY_TICKS", DEFAULT_MAX_REPLAY_TICKS))
        ticks = int(memory.get("ticks") or 0)
        if finished or ticks >= max_ticks:
            memory["finished"] = True
            memory["updated_at"] = datetime.now(timezone.utc).isoformat()
            save_state(table, trip_id, state, memory)
            return {"trip": trip_id, "status": "replay finished"}

    reading, sent = src.read(now), False
    if reading:
        level, spare = assess(src.scheduled_gap, reading["d1"], reading["d2"],
                              reading["remaining_km"], cfg["mct"])
        stop1, stop2 = src.run1.stop(cfg["change"]), src.run2.stop(cfg["change"])
        arrival = reading["seen_at"] if reading["arrived"] else (
            datetime.fromisoformat(stop1["scheduledArrival"]) + timedelta(minutes=reading["d1"]))
        departure = datetime.fromisoformat(stop2["scheduledDeparture"]) + timedelta(minutes=reading["d2"])
        age = max(0, int((now - reading["seen_at"]).total_seconds() // 60))
        option = next_option(folder, cfg["change"], arrival + timedelta(minutes=cfg["mct"]),
                             {src.run1.train, src.run2.train})
        next_check = now + timedelta(minutes=cfg["step"])

        if reading["seen_at"].isoformat() != memory["last_seen"]:
            if update(state, level, now, stale=reading["stale"]) and send_emails:
                publish(sns, env["TOPIC_ARN"], trip_id, compose({
                    "level": state.level, "station": stop1["stationName"],
                    "train1": f"{src.run1.train} {src.run1.name}", "train2": f"{src.run2.train} {src.run2.name}",
                    "delay1": reading["d1"], "delay2": reading["d2"], "arrived": reading["arrived"],
                    "arrival": arrival, "departure": departure,
                    "platform1": stop1.get("platform"), "platform2": stop2.get("platform"),
                    "need": cfg["mct"], "spare": spare,
                    "age": age, "stale": reading["stale"], "next_check": next_check,
                    "option": option,
                }))
                sent = True
            memory["last_seen"] = reading["seen_at"].isoformat()

        card_level = state.level or level
        memory["card"] = build_card(
            level=card_level, spare=spare, delay1=reading["d1"],
            stop1=stop1, run1=src.run1, arrival=arrival, arrived=reading["arrived"],
            age=age, stale=reading["stale"], next_check=next_check, sim=mode != "live",
            stop2=stop2, run2=src.run2, delay2=reading["d2"], departure=departure,
            option=option, clock=now,
        )
    if mode != "live":
        memory["sim_now"] = (now + timedelta(minutes=cfg["step"])).isoformat()
        memory["ticks"] = int(memory.get("ticks") or 0) + 1
        memory["finished"] = False
    memory["updated_at"] = datetime.now(timezone.utc).isoformat()
    save_state(table, trip_id, state, memory)

    result = {"trip": trip_id, "mode": mode, "now": now.isoformat(), "level": state.level, "emailed": sent}
    print(json.dumps(result))
    return result


def lambda_handler(event, context):
    import boto3                                    # only needed inside Lambda
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return handle(event, os.environ, table, boto3.client("sns"))
