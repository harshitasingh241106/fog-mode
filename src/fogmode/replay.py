"""Read recorded RailRadar runs and replay them without peeking at the future.

Nothing here is tied to a train number or date: drop a file named
{train}_{DD-MM-YYYY}.json into data/samples/ and it can be used.
"""
import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

DEFAULT_D2 = 7  # assumed delay of train 2 until it has really departed


def sample_path(data_dir, train, start_date):
    """start_date: a date or 'YYYY-MM-DD' (the day train 1 boarded)."""
    if isinstance(start_date, str):
        start_date = date.fromisoformat(start_date)
    return Path(data_dir) / f"{train}_{start_date:%d-%m-%Y}.json"


def list_runs(data_dir):
    """Every (train, date) that has a sample file."""
    runs = []
    for path in sorted(Path(data_dir).glob("*_*.json")):
        train, _, day = path.stem.partition("_")
        try:
            runs.append((train, datetime.strptime(day, "%d-%m-%Y").date()))
        except ValueError:
            pass  # not one of ours
    return runs


@dataclass(frozen=True)
class Observation:
    time: datetime   # when the train was seen
    code: str        # station code
    km: float        # distance from the train's origin
    delay: int       # minutes late at that moment


class Run:
    """One recorded journey of one train."""

    def __init__(self, path):
        data = json.loads(Path(path).read_text(encoding="utf-8"))["data"]
        self.train = data["trainNumber"]
        self.name = data["trainName"]
        self.stops = data["route"]

    def stop(self, code):
        for s in self.stops:
            if s["stationCode"] == code:
                return s
        raise KeyError(f"{self.train} does not stop at {code}")

    def observations(self, change_code):
        """Real sightings up to the change station, oldest first.

        At a stop, the latest real time counts (departure if known, else
        arrival). At the change station only the arrival counts.
        """
        last = self.stop(change_code)["sequence"]
        found = []
        for s in self.stops:
            if s["sequence"] > last or s.get("provenance") != "observed":
                continue
            events = []
            if s.get("actualArrival") and s.get("delayArrival") is not None:
                events.append((s["actualArrival"], s["delayArrival"]))
            if s["sequence"] < last and s.get("actualDeparture") \
                    and s.get("delayDeparture") is not None:
                events.append((s["actualDeparture"], s["delayDeparture"]))
            if events:
                when, delay = max(events)  # ISO strings with the same offset sort correctly
                found.append(Observation(datetime.fromisoformat(when),
                                         s["stationCode"], s["distance"], delay))
        return sorted(found, key=lambda o: o.time)


def common_stations(run1, run2):
    """Stations where train 2 leaves after train 1 arrives, with the gap in minutes."""
    arrivals = {s["stationCode"]: s for s in run1.stops if s.get("scheduledArrival")}
    options = []
    for s2 in run2.stops:
        s1 = arrivals.get(s2["stationCode"])
        if s1 and s2.get("scheduledDeparture"):
            gap = (datetime.fromisoformat(s2["scheduledDeparture"])
                   - datetime.fromisoformat(s1["scheduledArrival"])).total_seconds() / 60
            if gap >= 0:
                options.append((s2["stationCode"], s2["stationName"], int(gap)))
    return options


class ReplaySource:
    def __init__(self, run1, run2, change_code):
        self.run1, self.run2, self.change = run1, run2, change_code
        arr = datetime.fromisoformat(run1.stop(change_code)["scheduledArrival"])
        dep = datetime.fromisoformat(run2.stop(change_code)["scheduledDeparture"])
        self.scheduled_gap = int((dep - arr).total_seconds() / 60)
        self.total_km = run1.stop(change_code)["distance"]
        self.obs = run1.observations(change_code)
        self.dep2 = self._departure_of_train_2()

    def _departure_of_train_2(self):
        s = self.run2.stop(self.change)
        if s.get("provenance") == "observed" and s.get("actualDeparture") \
                and s.get("delayDeparture") is not None:
            return datetime.fromisoformat(s["actualDeparture"]), s["delayDeparture"]
        return None

    def read(self, now):
        """What a traveller could have known at `now` (a timezone-aware datetime).

        Returns None before the first sighting, else a dict with d1, d2,
        remaining_km, seen_at (time of the sighting) and arrived.
        """
        seen = [o for o in self.obs if o.time <= now]
        if not seen:
            return None
        last = seen[-1]
        d2 = DEFAULT_D2
        if self.dep2 and self.dep2[0] <= now:
            d2 = self.dep2[1]
        return {"d1": last.delay, "d2": d2, "seen_at": last.time,
                "remaining_km": max(0.0, self.total_km - last.km),
                "arrived": last.code == self.change}
