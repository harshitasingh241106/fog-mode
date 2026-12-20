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
    spare = f"{c['spare']:+.0f} min"
    lines = [
        f"[{c['level']}] {HEADLINE[c['level']].split(': ', 1)[-1]}",
        f"EXTRA TIME TO CATCH TRAIN 2: {spare} (transfer window {change} min, {c['need']} min needed)",
        f"INTERCHANGE: {c['station']}",
        "----------------------------------------",
        f"Train 1: {c['train1']}",
        f"  Status: {_late(c['delay1'])} | "
        f"{'Arrived' if c['arrived'] else 'Expected'} {_time(c['arrival'])}{_platform(c['platform1'])}",
        f"Train 2: {c['train2']}",
        f"  Status: {'running ' + _late(c['delay2']) if c['delay2'] > 0 else 'on time'} | "
        f"Leaves {_time(c['departure'])}{_platform(c['platform2'])}",
    ]
    if c["level"] == "AT RISK":
        lines.append("----------------------------------------")
        if c["option"]:
            when, number, name = c["option"]
            lines.append(f"NEXT OPTION: {number} {name}")
            lines.append(f"  Departs {c['station']} at {when} (scheduled; valid ticket required)")
        lines.append(
            "IRCTC TIP: If you booked your tickets as linked PNRs on IRCTC, "
            "you may be able to claim a refund (https://www.irctc.co.in/nget/train-search)."
        )
    lines.extend([
        "----------------------------------------",
        f"Last sighting: {c['age']} min ago"
        f"{' (older than 20 min; status will not improve)' if c['stale'] else ''} | "
        f"Next check: {_time(c['next_check'])} IST | Source: RailRadar",
    ])
    subject = f"Fog Mode [{c['level']}] {spare} | {c['train1'].split()[0]} to {c['train2'].split()[0]} at {c['station']}"
    return subject[:100], "\n".join(lines)


def cancelled(train, trip):
    return (
        f"Fog Mode [CANCELLED] {train}",
        "\n".join([
            f"[CANCELLED] {train} has been cancelled.",
            f"The planned connection on trip {trip} cannot be made.",
            "----------------------------------------",
            "Please check Indian Railways / IRCTC for alternate services and refund options.",
        ]),
    )


def unavailable(trip):
    return (
        "Fog Mode [DATA UNAVAILABLE]",
        "\n".join([
            f"Live train data for trip {trip} is temporarily unavailable.",
            "Your current alert level is unchanged, and monitoring will continue automatically.",
        ]),
    )
