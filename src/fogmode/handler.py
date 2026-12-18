"""AWS Lambda entry point: check one trip, decide the alert level, email if it changed.

Event:        {"trip_id": "jaipur-demo"}   (add "reset": true to start the replay again)
Environment:  TABLE_NAME, TOPIC_ARN, DATA_MODE (replay or live), DATA_DIR (optional),
              RAILRADAR_API_KEY (live mode only; set in the Lambda console, never in code)
DynamoDB:     TRIP#<id> / CONFIG  what to watch: train1, date1, train2, date2, change,
                                  optional mct (default 10) and step (default 15 minutes)
              TRIP#<id> / STATE   what we remember between checks
"""
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fogmode.live import DataUnavailable, LiveSource, fetch_live
from fogmode.messages import cancelled, compose, unavailable
from fogmode.replay import ReplaySource, Run, TrainCancelled, list_runs, sample_path
from fogmode.risk import AlertState, assess, update

IST = timezone(timedelta(hours=5, minutes=30))
MEMORY = ("last_seen", "sim_now", "cancelled", "outage")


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
            "train2": item["train2"], "date2": item["date2"], "change": item["change"],
            "mct": int(item.get("mct", 10)), "step": int(item.get("step", 15))}


def load_state(table, trip_id):
    item = table.get_item(Key={"pk": f"TRIP#{trip_id}", "sk": "STATE"}).get("Item", {})
    sent_at = item.get("sent_at")
    state = AlertState(level=item.get("level"), pending=item.get("pending"),
                       sent_level=item.get("sent_level"),
                       sent_at=datetime.fromisoformat(sent_at) if sent_at else None)
    return state, {k: item.get(k) for k in MEMORY}


def save_state(table, trip_id, state, memory):
    item = {"pk": f"TRIP#{trip_id}", "sk": "STATE", "level": state.level,
            "pending": state.pending, "sent_level": state.sent_level,
            "sent_at": state.sent_at.isoformat() if state.sent_at else None, **memory}
    table.put_item(Item={k: v for k, v in item.items() if v is not None})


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
        now = first.replace(second=0, microsecond=0) - timedelta(minutes=first.minute % step)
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


def handle(event, env, table, sns):
    trip_id = event["trip_id"]
    if event.get("reset"):
        table.delete_item(Key={"pk": f"TRIP#{trip_id}", "sk": "STATE"})
        return {"trip": trip_id, "status": "reset"}

    cfg, mode, folder = load_config(table, trip_id), env.get("DATA_MODE", "replay"), data_dir(env)
    state, memory = load_state(table, trip_id)
    try:
        src = build_source(cfg, mode, folder, env)
    except TrainCancelled as err:
        if not memory["cancelled"]:
            publish(sns, env["TOPIC_ARN"], trip_id, cancelled(str(err).replace(" is cancelled", ""), trip_id))
            memory["cancelled"] = True
            save_state(table, trip_id, state, memory)
        return {"trip": trip_id, "status": "cancelled"}
    except DataUnavailable:
        if not memory["outage"]:
            publish(sns, env["TOPIC_ARN"], trip_id, unavailable(trip_id))
            memory["outage"] = True
            save_state(table, trip_id, state, memory)
        return {"trip": trip_id, "status": "data unavailable"}
    memory["cancelled"] = memory["outage"] = False

    if mode == "live":
        now = datetime.now(IST)
    else:
        now, finished = replay_clock(src, memory, cfg["step"])
        if finished:
            return {"trip": trip_id, "status": "replay finished"}

    reading, sent = src.read(now), False
    if reading and reading["seen_at"].isoformat() != memory["last_seen"]:
        level, spare = assess(src.scheduled_gap, reading["d1"], reading["d2"],
                              reading["remaining_km"], cfg["mct"])
        if update(state, level, now, stale=reading["stale"]):
            stop1, stop2 = src.run1.stop(cfg["change"]), src.run2.stop(cfg["change"])
            arrival = reading["seen_at"] if reading["arrived"] else (
                datetime.fromisoformat(stop1["scheduledArrival"]) + timedelta(minutes=reading["d1"]))
            departure = datetime.fromisoformat(stop2["scheduledDeparture"]) + timedelta(minutes=reading["d2"])
            publish(sns, env["TOPIC_ARN"], trip_id, compose({
                "level": state.level, "station": stop1["stationName"],
                "train1": f"{src.run1.train} {src.run1.name}", "train2": f"{src.run2.train} {src.run2.name}",
                "delay1": reading["d1"], "delay2": reading["d2"], "arrived": reading["arrived"],
                "arrival": arrival, "departure": departure,
                "platform1": stop1.get("platform"), "platform2": stop2.get("platform"),
                "need": cfg["mct"], "spare": spare,
                "age": max(0, int((now - reading["seen_at"]).total_seconds() // 60)),
                "stale": reading["stale"], "next_check": now + timedelta(minutes=cfg["step"]),
                "option": next_option(folder, cfg["change"], arrival + timedelta(minutes=cfg["mct"]),
                                      {src.run1.train, src.run2.train}),
            }))
            sent = True
        memory["last_seen"] = reading["seen_at"].isoformat()
    if mode != "live":
        memory["sim_now"] = (now + timedelta(minutes=cfg["step"])).isoformat()
    save_state(table, trip_id, state, memory)

    result = {"trip": trip_id, "mode": mode, "now": now.isoformat(), "level": state.level, "emailed": sent}
    print(json.dumps(result))
    return result


def lambda_handler(event, context):
    import boto3                                    # only needed inside Lambda
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return handle(event, os.environ, table, boto3.client("sns"))
