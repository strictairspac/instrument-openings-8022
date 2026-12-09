from collections import Counter

from app import feedback, releases
from app.errors import Conflict

# Stored item IDs are exposure facts. The checks below mirror the ones the
# recording side applies, but run inside SQLite so that a very large exposure
# table is never materialised in Python memory.
_TEXT_OK = "catalog_exposure_text_ok"


def _text_ok(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 1024:
        return 0
    return 0 if any(ord(letter) < 32 for letter in value) else 1


def _invalid(generation):
    return Conflict("Stored observations failed validation", details={"generation": generation})


def _valid_impressions(db, generation):
    if db.execute(
            f"SELECT 1 FROM impressions WHERE generation=? AND CASE "
            f"WHEN json_valid(ids) THEN CASE "
            f"WHEN json_type(ids) <> 'array' THEN 1 "
            f"WHEN (SELECT COUNT(*) FROM json_each(ids)) <> "
            f"     (SELECT COUNT(DISTINCT value) FROM json_each(ids)) THEN 1 "
            f"WHEN EXISTS (SELECT 1 FROM json_each(ids) AS j "
            f"             WHERE j.type <> 'text' OR {_TEXT_OK}(j.value) = 0) THEN 1 "
            f"ELSE 0 END ELSE 1 END LIMIT 1", (generation,)).fetchone() is not None:
        raise _invalid(generation)


def _valid_responses(db, generation):
    marks = ",".join("?" for _ in feedback.EVENTS)
    if db.execute(
            "SELECT 1 FROM responses AS r JOIN impressions AS i ON i.id=r.impression "
            f"WHERE i.generation=? AND (r.event NOT IN ({marks}) OR NOT EXISTS "
            "  (SELECT 1 FROM json_each(i.ids) AS j WHERE j.type='text' AND j.value=r.item)) "
            "LIMIT 1", (generation, *feedback.EVENTS)).fetchone() is not None:
        raise _invalid(generation)


def _summarize(db, release):
    generation = release["generation"]
    db.create_function(_TEXT_OK, 1, _text_ok, deterministic=True)
    _valid_impressions(db, generation)
    _valid_responses(db, generation)
    impressions, nonempty, exposures = db.execute(
        "SELECT COUNT(*), "
        "COALESCE(SUM(CASE WHEN json_array_length(ids)>0 THEN 1 ELSE 0 END),0), "
        "COALESCE(SUM(json_array_length(ids)),0) "
        "FROM impressions WHERE generation=?", (generation,)).fetchone()
    distinct = db.execute(
        "SELECT COUNT(DISTINCT j.value) FROM impressions AS i JOIN json_each(i.ids) AS j "
        "WHERE i.generation=?", (generation,)).fetchone()[0]
    counts, responders = Counter(), Counter()
    for event, total, distinct_impressions in db.execute(
            "SELECT r.event, COUNT(*), COUNT(DISTINCT r.impression) FROM responses AS r "
            "JOIN impressions AS i ON i.id=r.impression WHERE i.generation=? "
            "GROUP BY r.event ORDER BY r.event", (generation,)):
        counts[event] = total
        responders[event] = distinct_impressions
    return {"generation": generation, "impressions": impressions, "events": dict(counts),
            "exposures": exposures, "nonempty_impressions": nonempty,
            "distinct_exposed_items": distinct,
            "event_impression_rates": {event: _rate(responders[event], nonempty)
                                       for event in sorted(feedback.EVENTS)},
            "empty_result_rate": _rate(impressions - nonempty, impressions)}


def _rate(numerator, denominator):
    # Keep the exact ratio: at millions of exposures a genuine but rare event
    # would otherwise be rounded down to zero.
    return numerator / denominator if denominator else None


def _delta(current, previous):
    old_rates, new_rates = previous["event_impression_rates"], current["event_impression_rates"]
    return {
        "impressions": current["impressions"] - previous["impressions"],
        "exposures": current["exposures"] - previous["exposures"],
        "events": {event: current["events"].get(event, 0) - previous["events"].get(event, 0)
                   for event in sorted(feedback.EVENTS)},
        "event_impression_rates": {event: (new - old_rates[event]
                                           if new is not None and old_rates[event] is not None else None)
                                   for event, new in new_rates.items()},
    }


def measurements(db, generation):
    release = releases.get_release(db, generation)
    current = _summarize(db, release)
    parent = release["parent"]
    previous = _summarize(db, releases.get_release(db, parent)) if parent is not None else None
    return {**current, "previous": previous, "delta": _delta(current, previous) if previous is not None else None}
