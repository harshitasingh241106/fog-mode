"""Alert texts. Subjects are plain ASCII (email subjects through SNS cannot hold other characters)."""

HEADLINE = {
    "SAFE": "SAFE: you should make your connection.",
    "WATCH": "WATCH: tight change, keep an eye on it.",
    "AT RISK": "AT RISK: you may miss your connection.",
}


def _time(moment):
    return moment.strftime("%H:%M")


def _late(minutes):
    if minutes > 0:
        return f"{minutes} min late"
    if minutes < 0:
        return f"{-minutes} min early"
    return "on time"


def _platform(number):
    return f", platform {number}" if number else ""


def compose(c):
    """Build (subject, body) for a level change.

    c holds: level, station, train1, train2 (number and name), delay1, delay2,
    arrived (bool), arrival and departure (datetimes), platform1, platform2,
    need (minutes to change), spare, age (minutes), stale, next_check, option.
    """
    change = int((c["departure"] - c["arrival"]).total_seconds() // 60)
    lines = [
        HEADLINE[c["level"]],
        "",
        f"{c['train1']}: {_late(c['delay1'])}. "
        f"{'Arrived' if c['arrived'] else 'Expected'} at {c['station']} "
        f"{_time(c['arrival'])}{_platform(c['platform1'])}.",
        f"{c['train2']}: leaves {_time(c['departure'])}{_platform(c['platform2'])}"
        f"{' (running ' + _late(c['delay2']) + ')' if c['delay2'] > 0 else ''}.",
        f"Time to change: {change} min (you need {c['need']}). Spare: {c['spare']:+.0f} min.",
        f"Last sighting {c['age']} min ago"
        f"{'; older than 20 min, so the level will not improve' if c['stale'] else ''}."
        f" Next check {_time(c['next_check'])}.",
    ]
    if c["level"] == "AT RISK" and c["option"]:
        when, number, name = c["option"]
        lines.append(f"Next option: {number} {name} from {c['station']} at {when} "
                     "(scheduled; you need a valid ticket).")
    subject = f"Fog Mode {c['level']}: {c['train1'].split()[0]} to {c['train2'].split()[0]} at {c['station']}"
    return subject[:100], "\n".join(lines)


def cancelled(train, trip):
    return (f"Fog Mode: {train} is cancelled",
            f"{train} is cancelled, so the connection on trip {trip} cannot be made. "
            "Check the railway's alternatives.")


def unavailable(trip):
    return ("Fog Mode: data unavailable",
            f"Train data for trip {trip} is unavailable right now. "
            "The alert level is unchanged. We will keep trying.")
