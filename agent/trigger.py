import json
from datetime import datetime, time


def parse_now(now_str: str) -> datetime:
    """Parst einen ISO-Zeitstempel wie '2026-10-29T07:20'."""
    if not now_str or not isinstance(now_str, str):
        raise ValueError("Missing or invalid 'now' timestamp (expected ISO format like '2026-10-29T07:20').")
    try:
        return datetime.fromisoformat(now_str.strip())
    except ValueError as e:
        raise ValueError(f"Invalid 'now' timestamp {now_str!r}: {e}") from e


def _parse_hhmm(value: str) -> time:
    if not value or not isinstance(value, str):
        raise ValueError(f"Invalid quiet_hours time entry: {value!r}")
    return time.fromisoformat(value.strip())


def is_within_quiet_hours(now_dt: datetime, quiet_hours) -> tuple[bool, str | None]:
    """
    Prüft deterministisch in Code, ob now_dt innerhalb von quiet_hours ([start, end]) liegt.
    Unterstützt sowohl tagesübergreifende Intervalle (z. B. ['22:00', '07:00'])
    als auch reguläre Intervalle (z. B. ['13:00', '14:00']).
    """
    if not quiet_hours:
        return False, None
    if not isinstance(quiet_hours, (list, tuple)) or len(quiet_hours) != 2:
        raise ValueError(f"Invalid 'quiet_hours' format (expected [start, end]): {quiet_hours!r}")

    start_str, end_str = str(quiet_hours[0]).strip(), str(quiet_hours[1]).strip()
    start_t = _parse_hhmm(start_str)
    end_t = _parse_hhmm(end_str)
    current_t = now_dt.time()

    if start_t < end_t:
        in_quiet = start_t <= current_t < end_t
    elif start_t > end_t:
        in_quiet = current_t >= start_t or current_t < end_t
    else:
        in_quiet = False

    return in_quiet, f"{start_str}–{end_str}"


def extract_signals(context: dict) -> list:
    """Extrahiert gültige Signale aus context.json."""
    raw_signals = context.get("signals")
    if not isinstance(raw_signals, list):
        return []
    signals = []
    for item in raw_signals:
        if isinstance(item, dict) and any(bool(v) for v in item.values()):
            signals.append(item)
        elif isinstance(item, str) and item.strip():
            signals.append(item.strip())
    return signals


def evaluate_trigger(context: dict, now_override: str | None = None) -> dict:
    """
    Entscheidet rein regelbasiert (ohne LLM), ob der Agent im --trigger-Modus aktiv werden darf.
    """
    raw_now = now_override.strip() if (now_override and now_override.strip()) else context.get("now")
    effective_now = parse_now(raw_now)
    now_formatted = effective_now.strftime("%Y-%m-%dT%H:%M")

    quiet_hours = context.get("quiet_hours")
    in_quiet, quiet_label = is_within_quiet_hours(effective_now, quiet_hours)
    signals = extract_signals(context)

    if in_quiet:
        return {
            "should_act": False,
            "reason": (
                f"No action taken: current time {now_formatted} is within quiet hours ({quiet_label})."
            ),
            "effective_now": effective_now,
            "now_str": now_formatted,
            "quiet_hours": quiet_hours,
            "signals": signals,
        }

    if not signals:
        return {
            "should_act": False,
            "reason": f"No action taken: no signals present in context at {now_formatted}.",
            "effective_now": effective_now,
            "now_str": now_formatted,
            "quiet_hours": quiet_hours,
            "signals": signals,
        }

    return {
        "should_act": True,
        "reason": "",
        "effective_now": effective_now,
        "now_str": now_formatted,
        "quiet_hours": quiet_hours,
        "signals": signals,
    }


def build_trigger_prompt(context: dict, effective_now: datetime, signals: list) -> str:
    """Erzeugt aus dem Kontext und den Signalen eine konkrete Aufgabe für den Agent-Loop."""
    home = context.get("home", "unknown")
    now_iso = effective_now.strftime("%Y-%m-%dT%H:%M")
    day_label = effective_now.strftime("%A, %Y-%m-%d")
    signals_json = json.dumps(signals, ensure_ascii=False, indent=2)

    return (
        f"Triggered run (no direct user prompt). Current time is {now_iso} ({day_label}). "
        f"User home city: {home}.\n"
        f"Context signals:\n{signals_json}\n\n"
        "Turn the signal(s) above into a concrete task and resolve it using your tools:\n"
        "1. Gather all relevant facts first (e.g., calendar events for the date, train connections, weather, etc.).\n"
        "2. Strictly verify feasibility against the current time, existing appointments (start/end times and locations), "
        "and actual transit/travel times.\n"
        "3. Only if a feasible solution exists, carry out the necessary action (e.g., creating an appointment).\n"
        "4. If NO feasible solution exists (e.g., insufficient time between appointments, no train connection fits "
        "after a preceding appointment and before the next one, or departure times are already in the past), "
        "do NOT create anything and instead clearly report that no feasible solution exists and explain why."
    )
