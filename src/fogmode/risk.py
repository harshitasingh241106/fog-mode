"""Decide whether a train connection is SAFE, WATCH or AT RISK. No AWS code here."""
from dataclasses import dataclass
from datetime import datetime, timedelta

SAFE, WATCH, AT_RISK = "SAFE", "WATCH", "AT RISK"
SEVERITY = {SAFE: 0, WATCH: 1, AT_RISK: 2}  # bigger number = worse
MIN_GAP_BETWEEN_ALERTS = timedelta(minutes=20)


def assess(scheduled_gap, d1, d2, remaining_km, change_time=10):
    """Judge one reading.

    scheduled_gap: minutes between train 1's arrival and train 2's departure
    d1, d2:        delay of train 1 (arriving) and train 2 (departing), minutes
    remaining_km:  distance train 1 still has to cover to the change station
    """
    margin = scheduled_gap + d2 - d1 - change_time   # spare minutes
    cushion = 5 + min(15, remaining_km / 40)         # bigger when far away
    score = margin - cushion

    if score < 0:
        level = AT_RISK
    elif score < 10:
        level = WATCH
    else:
        level = SAFE

    # Far from the station a train can still recover, unless it is very late.
    if remaining_km > 250 and level == AT_RISK and margin >= -30:
        level = WATCH
    return level, margin


@dataclass
class AlertState:
    """What we remember between checks (later stored in DynamoDB)."""
    level: str | None = None          # level we currently believe
    pending: str | None = None        # one better reading, waiting for a second
    sent_level: str | None = None     # level in the last email
    sent_at: datetime | None = None


def update(state, reading, now, stale=False):
    """Apply one reading. Returns True if an email should be sent now."""
    if state.level is None or SEVERITY[reading] >= SEVERITY[state.level]:
        state.level, state.pending = reading, None      # worse or same: accept
    elif stale:
        state.pending = None                            # old data never improves
    elif state.pending is None:
        state.pending = reading                         # first better reading
    else:
        # second better reading in a row: take the worse of the two
        state.level = max(state.pending, reading, key=SEVERITY.get)
        state.pending = None

    if state.level == state.sent_level:
        return False
    too_soon = state.sent_at is not None and now - state.sent_at < MIN_GAP_BETWEEN_ALERTS
    if too_soon and state.level != AT_RISK:
        return False
    state.sent_level, state.sent_at = state.level, now
    return True