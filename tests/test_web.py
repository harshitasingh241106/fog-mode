import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fogmode.handler import from_dynamo, handle, to_dynamo  # noqa: E402
from fogmode.web import handle_request, validate_trip  # noqa: E402


class FakeTable:
    def __init__(self):
        self.items = {}

    def get_item(self, Key):
        item = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item):
        # Reject Python floats just like real DynamoDB does.
        def check(val):
            if isinstance(val, float):
                raise TypeError("Float types are not supported. Use Decimal types instead.")
            if isinstance(val, dict):
                for v in val.values():
                    check(v)
            elif isinstance(val, list):
                for v in val:
                    check(v)
        check(Item)
        self.items[(Item["pk"], Item["sk"])] = Item

    def delete_item(self, Key):
        self.items.pop((Key["pk"], Key["sk"]), None)


class FakeSNS:
    def __init__(self):
        self.outbox = []

    def publish(self, TopicArn, Subject, Message, MessageAttributes):
        self.outbox.append((Subject, Message))


class FakeInvoker:
    def __init__(self, table, env, sns):
        self.table = table
        self.env = env
        self.sns = sns
        self.calls = []

    def invoke(self, FunctionName, InvocationType, Payload):
        event = json.loads(Payload.decode("utf-8"))
        self.calls.append((FunctionName, event))
        handle(event, self.env, self.table, self.sns)


def _http_event(method, path, body=None, query=None):
    return {
        "requestContext": {"http": {"method": method}},
        "rawPath": path,
        "queryStringParameters": query or {},
        "body": json.dumps(body) if body is not None else "",
    }


class WebAndHandlerTests(unittest.TestCase):
    def test_decimal_roundtrip_and_bool_preserved(self):
        raw = {"a": 1.5, "b": 3, "c": True, "d": float("nan"), "nested": [{"x": 2.0}]}
        encoded = to_dynamo(raw)
        self.assertIsInstance(encoded["a"], Decimal)
        self.assertIs(encoded["c"], True)
        self.assertIsNone(encoded["d"])
        decoded = from_dynamo(encoded)
        self.assertEqual(decoded, {"a": 1.5, "b": 3, "c": True, "d": None, "nested": [{"x": 2}]})

    def test_validate_trip_rejects_bad_inputs(self):
        base = {"train1": "12413", "train2": "15013", "from": "JP", "to": "DLI",
                "date": "2026-12-17", "email": "user@example.com", "phone": "+91 9876543210"}
        self.assertEqual(validate_trip(base)["from"], "JP")

        bad_cases = [
            {**base, "train1": "12A13"},
            {**base, "train1": "12"},
            {**base, "train2": "12413"},
            {**base, "from": "JP1"},
            {**base, "to": "X" * 41},
            {**base, "date": "17-12-2026"},
            {**base, "date": "2026-02-30"},
            {**base, "email": "not-an-email"},
            {**base, "email": "a" * 121 + "@example.com"},
            {**base, "phone": "abc1234567"},
        ]
        for case in bad_cases:
            with self.assertRaises(ValueError, msg=str(case)):
                validate_trip(case)

    def test_two_train_trip_and_status_never_leaks_pii(self):
        table, sns = FakeTable(), FakeSNS()
        env = {"DATA_MODE": "replay", "TOPIC_ARN": "local-test", "CHECK_FUNCTION": "fogmode-check", "MAX_TRIPS": "5"}
        invoker = FakeInvoker(table, env, sns)

        resp = handle_request(_http_event("POST", "/api/trip", {
            "train1": "12413", "train2": "15013", "date": "2026-12-17",
            "email": "secret@example.com", "phone": "+91 9999988888",
        }), env, table, invoker)
        self.assertEqual(resp["statusCode"], 200)
        trip_id = json.loads(resp["body"])["trip"]
        self.assertGreaterEqual(len(trip_id), 16)

        # Inject PII into STATE directly to verify allow-list still strips it.
        state_key = (f"TRIP#{trip_id}", "STATE")
        table.items[state_key]["card"]["email"] = "secret@example.com"
        table.items[state_key]["card"]["phone"] = "+91 9999988888"

        st = handle_request(_http_event("GET", "/api/status", query={"trip": trip_id}), env, table)
        self.assertEqual(st["statusCode"], 200)
        card = json.loads(st["body"])
        self.assertNotIn("email", card)
        self.assertNotIn("phone", card)
        self.assertNotIn("secret@example.com", st["body"])
        self.assertIn(card["level"], ("SAFE", "WATCH", "AT RISK"))
        self.assertIsNotNone(card["train1"])
        self.assertIsNotNone(card["train2"])
        self.assertTrue(card["sim"])
        self.assertRegex(card["clock"], r"^\d{2}:\d{2}$")

        rep = handle_request(_http_event("POST", "/api/replay", {"trip": trip_id}), env, table, invoker)
        self.assertEqual(rep["statusCode"], 200)

    def test_single_train_replay_returns_info_card(self):
        table, sns = FakeTable(), FakeSNS()
        env = {"DATA_MODE": "replay", "TOPIC_ARN": "local-test", "CHECK_FUNCTION": "fogmode-check"}
        invoker = FakeInvoker(table, env, sns)

        resp = handle_request(_http_event("POST", "/api/trip", {
            "train1": "12413", "train2": "", "from": "", "to": "DLI",
            "date": "2026-12-17", "email": "solo@example.com", "phone": "",
        }), env, table, invoker)
        self.assertEqual(resp["statusCode"], 200)
        trip_id = json.loads(resp["body"])["trip"]

        st = handle_request(_http_event("GET", "/api/status", query={"trip": trip_id}), env, table)
        self.assertEqual(st["statusCode"], 200)
        card = json.loads(st["body"])
        self.assertEqual(card["level"], "INFO")
        self.assertIsNone(card["spare"])
        self.assertIsNone(card["train2"])
        self.assertIn("12413", card["train1"]["label"])

    def test_trip_cap_and_live_quota_cap(self):
        table = FakeTable()
        env = {"DATA_MODE": "replay", "MAX_TRIPS": "1", "CHECK_FUNCTION": ""}
        r1 = handle_request(_http_event("POST", "/api/trip", {
            "train1": "12413", "train2": "15013", "date": "2026-12-17", "email": "a@b.co",
        }), env, table)
        r2 = handle_request(_http_event("POST", "/api/trip", {
            "train1": "12205", "train2": "12413", "date": "2026-12-17", "email": "a@b.co",
        }), env, table)
        self.assertEqual(r1["statusCode"], 200)
        self.assertEqual(r2["statusCode"], 429)

        live_table = FakeTable()
        live_env = {"DATA_MODE": "live", "LIVE_ENABLED": "true", "MAX_LIVE_CALLS": "0",
                    "RAILRADAR_API_KEY": "dummy", "CHECK_FUNCTION": ""}
        today_str = datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat()
        r_live = handle_request(_http_event("POST", "/api/trip", {
            "train1": "99999", "train2": "88888", "date": today_str, "email": "a@b.co",
        }), live_env, live_table)
        self.assertEqual(r_live["statusCode"], 429)
        self.assertIn("Live checking is paused (quota)", json.loads(r_live["body"])["error"])

    def test_serves_index_html(self):
        resp = handle_request(_http_event("GET", "/"), {}, FakeTable())
        self.assertEqual(resp["statusCode"], 200)
        self.assertIn("text/html", resp["headers"]["Content-Type"])
        self.assertIn("Fog Mode", resp["body"])

    def test_replay_auto_advances_respects_cooldown_and_tick_cap(self):
        table, sns = FakeTable(), FakeSNS()
        env = {
            "DATA_MODE": "replay",
            "TOPIC_ARN": "local-test",
            "CHECK_FUNCTION": "fogmode-check",
            "MAX_REPLAY_TICKS": "2",
            "REPLAY_ADVANCE_SECONDS": "5",
        }
        invoker = FakeInvoker(table, env, sns)

        resp = handle_request(_http_event("POST", "/api/trip", {
            "train1": "12413", "train2": "15013", "date": "2026-12-17", "email": "u@example.com",
        }), env, table, invoker)
        self.assertEqual(resp["statusCode"], 200)
        trip_id = json.loads(resp["body"])["trip"]
        self.assertEqual(len(invoker.calls), 1)
        state_key = (f"TRIP#{trip_id}", "STATE")
        sim1 = table.items[state_key]["sim_now"]

        # Immediate poll (< 5s old) does NOT invoke again.
        st1 = handle_request(_http_event("GET", "/api/status", query={"trip": trip_id}), env, table, invoker)
        self.assertEqual(st1["statusCode"], 200)
        self.assertEqual(len(invoker.calls), 1)
        body1 = json.loads(st1["body"])
        self.assertNotIn("ticks", body1)
        self.assertNotIn("updated_at", body1)
        self.assertNotIn("finished", body1)

        # Backdate updated_at by 10s -> invokes tick 2 and advances sim_now.
        old = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        table.items[state_key]["updated_at"] = old
        st2 = handle_request(_http_event("GET", "/api/status", query={"trip": trip_id}), env, table, invoker)
        self.assertEqual(st2["statusCode"], 200)
        self.assertEqual(len(invoker.calls), 2)
        self.assertNotEqual(table.items[state_key]["sim_now"], sim1)

        # Backdate again after hitting MAX_REPLAY_TICKS=2 -> must NOT invoke tick 3.
        table.items[state_key]["updated_at"] = old
        handle_request(_http_event("GET", "/api/status", query={"trip": trip_id}), env, table, invoker)
        self.assertEqual(len(invoker.calls), 2)

        # Replay resets STATE and invokes tick 1 again, ready to auto-advance again.
        rep = handle_request(_http_event("POST", "/api/replay", {"trip": trip_id}), env, table, invoker)
        self.assertEqual(rep["statusCode"], 200)
        self.assertEqual(len(invoker.calls), 3)
        self.assertEqual(table.items[state_key]["ticks"], 1)

        table.items[state_key]["updated_at"] = old
        handle_request(_http_event("GET", "/api/status", query={"trip": trip_id}), env, table, invoker)
        self.assertEqual(len(invoker.calls), 4)

    def test_missing_date_returns_friendly_message(self):
        table = FakeTable()
        env = {"DATA_MODE": "replay", "CHECK_FUNCTION": ""}
        resp = handle_request(_http_event("POST", "/api/trip", {
            "train1": "12413", "train2": "15013", "date": "2026-12-20", "email": "u@example.com",
        }), env, table)
        self.assertEqual(resp["statusCode"], 400)
        self.assertEqual(
            json.loads(resp["body"])["error"],
            "No recorded data for that date. Try 12413 and 15013 on 2026-12-17.",
        )

    def test_city_name_and_datalist_station_resolution(self):
        table, sns = FakeTable(), FakeSNS()
        env = {"DATA_MODE": "replay", "TOPIC_ARN": "local-test", "CHECK_FUNCTION": "fogmode-check"}
        invoker = FakeInvoker(table, env, sns)

        resp = handle_request(_http_event("POST", "/api/trip", {
            "train1": "12413", "train2": "", "from": "Jaipur", "to": "Old Delhi / Delhi Jn (DLI)",
            "date": "2026-12-17", "email": "u@example.com",
        }), env, table, invoker)
        self.assertEqual(resp["statusCode"], 200)
        trip_id = json.loads(resp["body"])["trip"]
        cfg = table.items[(f"TRIP#{trip_id}", "CONFIG")]
        self.assertEqual(cfg["from"], "JP")
        self.assertEqual(cfg["to"], "DLI")

        bad = handle_request(_http_event("POST", "/api/trip", {
            "train1": "12413", "train2": "", "from": "Atlantis", "to": "",
            "date": "2026-12-17", "email": "u@example.com",
        }), env, table, invoker)
        self.assertEqual(bad["statusCode"], 400)

    def test_send_emails_flag_controls_sns_while_always_saving_card(self):
        cfg = {
            "pk": "TRIP#demo", "sk": "CONFIG",
            "train1": "12413", "date1": "2026-12-17",
            "train2": "15013", "date2": "2026-12-17",
            "change": "DLI", "mct": 10, "step": 15,
        }
        # Default off (SEND_EMAILS unset or "false") -> no SNS publish, card saved.
        table_off, sns_off = FakeTable(), FakeSNS()
        table_off.put_item(cfg)
        res_off = handle({"trip_id": "demo"}, {"DATA_MODE": "replay", "TOPIC_ARN": "t"}, table_off, sns_off)
        self.assertFalse(res_off["emailed"])
        self.assertEqual(len(sns_off.outbox), 0)
        self.assertIn("card", table_off.items[("TRIP#demo", "STATE")])

        # Explicitly enabled (SEND_EMAILS="true") -> SNS publish happens, card saved.
        table_on, sns_on = FakeTable(), FakeSNS()
        table_on.put_item(cfg)
        res_on = handle(
            {"trip_id": "demo"},
            {"DATA_MODE": "replay", "TOPIC_ARN": "t", "SEND_EMAILS": "true"},
            table_on,
            sns_on,
        )
        self.assertTrue(res_on["emailed"])
        self.assertEqual(len(sns_on.outbox), 1)
        self.assertIn("card", table_on.items[("TRIP#demo", "STATE")])

    def test_hybrid_live_date_guard_ip_cap_and_cache(self):
        from fogmode.handler import IST, fetch_live_cached
        today_str = datetime.now(IST).date().isoformat()
        old_date = "2026-12-10"
        table = FakeTable()
        env = {"DATA_MODE": "replay", "LIVE_ENABLED": "true", "RAILRADAR_API_KEY": "dummy", "CHECK_FUNCTION": ""}

        # Old unrecorded date is rejected cleanly without burning quota.
        r_old = handle_request(_http_event("POST", "/api/trip", {
            "train1": "12413", "train2": "15013", "date": old_date, "email": "u@example.com",
        }), env, table)
        self.assertEqual(r_old["statusCode"], 400)
        self.assertIn("today or yesterday", json.loads(r_old["body"])["error"])

        # Pre-populate 10-min cache -> fetch_live_cached returns cached data with 0 quota used.
        sample = json.loads(Path("data/12413_17-12-2026.json").read_text(encoding="utf-8"))
        table.put_item({
            "pk": f"CACHE#12413#{today_str}",
            "sk": "LIVE",
            "payload": json.dumps(sample),
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        })
        got = fetch_live_cached(table, "12413", today_str, "dummy", env)
        self.assertEqual(got["data"]["trainNumber"], "12413")
        self.assertNotIn(("META", "QUOTA"), table.items)

        # Per-IP daily live trip cap (2 trips per hashed IP).
        ev = _http_event("POST", "/api/trip", {
            "train1": "12413", "train2": "", "date": today_str, "email": "u@example.com",
        })
        ev["requestContext"]["http"]["sourceIp"] = "203.0.113.9"
        self.assertEqual(handle_request(ev, env, table)["statusCode"], 200)
        self.assertEqual(handle_request(ev, env, table)["statusCode"], 200)
        r3 = handle_request(ev, env, table)
        self.assertEqual(r3["statusCode"], 429)
        self.assertIn("Live checking is paused (quota)", json.loads(r3["body"])["error"])
        # Raw IP must never be stored in DynamoDB.
        self.assertNotIn("203.0.113.9", json.dumps(list(table.items.keys())))

    def test_static_timetable_next_option_and_top2_live_verify(self):
        import gzip
        import tempfile
        from fogmode.handler import IST, next_option

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # No recorded .json runs here -> falls back to timetable.json.gz.
            # Train A leaves earlier (11:00) but arrives later (18:00); Train B leaves 11:30 and arrives 16:00.
            tt = {
                "11111": ["Slow Exp", [["JP", "11:00", "10:50", 1], ["DLI", "18:05", "18:00", 1]]],
                "22222": ["Fast SF", [["JP", "11:30", "11:25", 1], ["DLI", "16:05", "16:00", 1]]],
            }
            with gzip.open(tmp_path / "timetable.json.gz", "wt", encoding="utf-8") as fh:
                json.dump(tt, fh)

            earliest = datetime(2026, 12, 20, 10, 30, tzinfo=IST)
            # Sorted by earliest arrival at DLI -> picks 22222 (16:00) first.
            opt = next_option(tmp_path, "JP", earliest, set(), dest="DLI")
            self.assertEqual(opt, ("11:30", "22222", "Fast SF"))

            # If live_verify says top-1 (22222) is cancelled (returns None), falls back to top-2 (11111).
            checked = []

            def fake_verify(train, start_date, change, dep_t, is_next_day):
                checked.append(train)
                if train == "22222":
                    return None
                return ("11:12", train, "Slow Exp")

            opt2 = next_option(tmp_path, "JP", earliest, set(), dest="DLI", live_verify=fake_verify)
            self.assertEqual(checked, ["22222", "11111"])
            self.assertEqual(opt2, ("11:12", "11111", "Slow Exp"))

    def test_live_overnight_train2_next_day_resolution(self):
        from fogmode.handler import IST
        today = datetime.now(IST).date()
        yday = today - timedelta(days=1)
        table = FakeTable()
        env = {"DATA_MODE": "replay", "LIVE_ENABLED": "true", "RAILRADAR_API_KEY": "dummy", "CHECK_FUNCTION": ""}

        # Train 1 starts yesterday and arrives at JP today at 10:00.
        t1 = {"data": {"trainNumber": "14814", "trainName": "Day1 Exp", "route": [
            {"stationCode": "JP", "stationName": "Jaipur", "isHalt": True, "sequence": 1,
             "distance": 100, "scheduledArrival": f"{today.isoformat()}T10:00:00+05:30"}
        ]}}
        # Train 2 on yesterday leaves JP yesterday 11:00 (before arrival), but today's run leaves today 11:00.
        t2_yday = {"data": {"trainNumber": "12466", "trainName": "Day2 SF", "route": [
            {"stationCode": "JP", "stationName": "Jaipur", "isHalt": True, "sequence": 1,
             "departureDay": 1, "scheduledDeparture": f"{yday.isoformat()}T11:00:00+05:30"},
            {"stationCode": "INDB", "stationName": "Indore", "isHalt": True, "sequence": 2,
             "departureDay": 1, "scheduledDeparture": f"{yday.isoformat()}T20:00:00+05:30"},
        ]}}
        t2_today = {"data": {"trainNumber": "12466", "trainName": "Day2 SF", "route": [
            {"stationCode": "JP", "stationName": "Jaipur", "isHalt": True, "sequence": 1,
             "departureDay": 1, "scheduledDeparture": f"{today.isoformat()}T11:00:00+05:30"},
            {"stationCode": "INDB", "stationName": "Indore", "isHalt": True, "sequence": 2,
             "departureDay": 1, "scheduledDeparture": f"{today.isoformat()}T20:00:00+05:30"},
        ]}}
        now_iso = datetime.now(timezone.utc).isoformat()
        table.put_item({"pk": f"CACHE#14814#{yday.isoformat()}", "sk": "LIVE", "payload": json.dumps(t1), "fetched_at": now_iso})
        table.put_item({"pk": f"CACHE#12466#{yday.isoformat()}", "sk": "LIVE", "payload": json.dumps(t2_yday), "fetched_at": now_iso})
        table.put_item({"pk": f"CACHE#12466#{today.isoformat()}", "sk": "LIVE", "payload": json.dumps(t2_today), "fetched_at": now_iso})

        resp = handle_request(_http_event("POST", "/api/trip", {
            "train1": "14814", "train2": "12466", "from": "JP", "to": "INDB",
            "date": yday.isoformat(), "email": "u@example.com",
        }), env, table)
        self.assertEqual(resp["statusCode"], 200)
        trip_id = json.loads(resp["body"])["trip"]
        cfg = table.items[(f"TRIP#{trip_id}", "CONFIG")]
        self.assertEqual(cfg["change"], "JP")
        self.assertEqual(cfg["date2"], today.isoformat())

    def test_train2_independent_freshness_and_older_age_staleness(self):
        from fogmode.handler import IST
        from fogmode.live import LiveSource

        now = datetime(2026, 12, 20, 12, 0, tzinfo=IST)
        fresh = (now - timedelta(minutes=2)).isoformat()
        stale_t2 = (now - timedelta(minutes=25)).isoformat()
        r1 = {"data": {
            "trainNumber": "12205", "trainName": "T1", "lastUpdatedAt": fresh, "delayMinutes": 0,
            "route": [{"stationCode": "JP", "stationName": "Jaipur", "isHalt": True, "sequence": 1,
                       "distance": 100, "scheduledArrival": "2026-12-20T12:40:00+05:30", "delayArrival": 0}],
        }}
        r2 = {"data": {
            "trainNumber": "15013", "trainName": "T2", "lastUpdatedAt": stale_t2,
            "route": [{"stationCode": "JP", "stationName": "Jaipur", "isHalt": True, "sequence": 1,
                       "scheduledDeparture": "2026-12-20T13:00:00+05:30", "delayDeparture": 0}],
        }}
        src = LiveSource(r1, r2, "JP")
        reading = src.read(now)
        # Even though Train 1 is 2 min old, Train 2 is 25 min old -> overall reading is stale.
        self.assertTrue(reading["stale"])
        self.assertEqual(reading["seen_at2"].isoformat(), stale_t2)

        # In handler: if Train 1 timestamp is unchanged but Train 2 timestamp advances, update() still runs.
        table, sns = FakeTable(), FakeSNS()
        today_str = datetime.now(IST).date().isoformat()
        table.put_item({
            "pk": "TRIP#t2test", "sk": "CONFIG",
            "train1": "12205", "date1": today_str,
            "train2": "15013", "date2": today_str,
            "change": "JP", "mode": "live", "mct": 10, "step": 15,
        })
        now_live = datetime.now(IST)
        t1_ts = (now_live - timedelta(minutes=2)).isoformat()
        t2_ts1 = (now_live - timedelta(minutes=5)).isoformat()
        t2_ts2 = (now_live - timedelta(minutes=1)).isoformat()

        def make_cache(train, ts, delay_key, delay_val, sched_key, sched_val):
            return {
                "pk": f"CACHE#{train}#{today_str}", "sk": "LIVE",
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "payload": json.dumps({"data": {
                    "trainNumber": train, "trainName": f"Train {train}", "lastUpdatedAt": ts,
                    "route": [{"stationCode": "JP", "stationName": "Jaipur", "isHalt": True,
                               "sequence": 1, "distance": 100, sched_key: sched_val, delay_key: delay_val}],
                }}),
            }

        table.put_item(make_cache("12205", t1_ts, "delayArrival", 20, "scheduledArrival", f"{today_str}T12:40:00+05:30"))
        table.put_item(make_cache("15013", t2_ts1, "delayDeparture", 20, "scheduledDeparture", f"{today_str}T13:00:00+05:30"))
        env = {"DATA_MODE": "live", "LIVE_ENABLED": "true", "RAILRADAR_API_KEY": "dummy", "TOPIC_ARN": "t"}
        res1 = handle({"trip_id": "t2test"}, env, table, sns)
        self.assertEqual(res1["level"], "WATCH")

        # Keep Train 1's timestamp identical, but advance Train 2's timestamp with 0 delay -> escalates to AT RISK.
        table.put_item(make_cache("15013", t2_ts2, "delayDeparture", 0, "scheduledDeparture", f"{today_str}T13:00:00+05:30"))
        res2 = handle({"trip_id": "t2test"}, env, table, sns)
        self.assertEqual(res2["level"], "AT RISK")


if __name__ == "__main__":
    unittest.main()
