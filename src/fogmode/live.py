"""Get fresh train data from RailRadar and turn it into the same readings as replay.

The API key is passed in by the caller (an environment variable in Lambda).
It is never written to a file or printed.
"""
import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta

from fogmode.replay import ReplaySource, Run, TrainCancelled

BASE_URL = "https://api.railradar.in/v1"
STALE_AFTER = timedelta(minutes=20)


class DataUnavailable(Exception):
    """The API failed, timed out, or has no data for this train and date."""


def fetch_live(train, start_date, api_key, base_url=BASE_URL):
    """One call to /trains/{train}/live for the journey that started on start_date."""
    url = f"{base_url}/trains/{train}/live?date={start_date:%Y-%m-%d}"
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "fog-mode/1.0 (WinterHacks 2026)",
    })
    try:
        with urllib.request.urlopen(request, timeout=10) as reply:
            body = json.load(reply)
    except (urllib.error.URLError, TimeoutError, ValueError) as err:
        raise DataUnavailable(f"{type(err).__name__} for train {train}") from None
    if not body.get("success"):
        raise DataUnavailable(f"API said no for train {train}")
    return body


def train2_start_date(arrival, run2, change_code):
    """Which journey of train 2 is the connection?

    arrival: train 1's scheduled arrival at the change station (aware datetime).
    Returns the start date of the first journey of train 2 that leaves
    the change station at or after that time.
    """
    if run2.cancelled:
        raise TrainCancelled(f"{run2.train} {run2.name} is cancelled")
    stop = run2.stop(change_code)
    leaves = datetime.fromisoformat(stop["scheduledDeparture"]).timetz()
    first = datetime.combine(arrival.date(), leaves)
    if first < arrival:
        first += timedelta(days=1)
    return first.date() - timedelta(days=stop["departureDay"] - 1)


class LiveSource(ReplaySource):
    """Replay logic plus what only live data has: freshness and the API's own forecast."""

    def __init__(self, reply1, reply2, change_code):
        super().__init__(Run(reply1), Run(reply2), change_code)
        self.updated_at = datetime.fromisoformat(reply1["data"]["lastUpdatedAt"])
        raw_u2 = reply2["data"].get("lastUpdatedAt")
        self.updated_at2 = datetime.fromisoformat(raw_u2) if raw_u2 else None
        self.api_delay = reply1["data"].get("delayMinutes")

    def read(self, now):
        reading = super().read(now) or {
            "d1": self.api_delay or 0, "d2": 7, "seen_at": self.updated_at,
            "seen_at2": self.updated_at2,
            "remaining_km": self.total_km, "arrived": False, "stale": False}
        if not reading["arrived"]:
            # Use the API's forecast for the change station when it has one.
            forecast = self.run1.stop(self.change).get("delayArrival")
            if forecast is not None:
                reading["d1"] = forecast
        forecast2 = self.run2.stop(self.change).get("delayDeparture")
        if forecast2 is not None:              # API's number for train 2 beats our guess
            reading["d2"] = forecast2
        reading["seen_at"] = self.updated_at   # new data = new sighting
        reading["seen_at2"] = self.updated_at2
        oldest = min(t for t in (self.updated_at, self.updated_at2) if t is not None)
        reading["stale"] = now - oldest > STALE_AFTER
        return reading
