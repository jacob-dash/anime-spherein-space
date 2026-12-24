"""Where someone is in a title: the rules of docs/progress.md as plain functions on one JSON document per title.
No clock, no database and no network here, so tests/progress-vectors.json can say exactly what must come out.

A title is a list of units in order (episodes, chapters; a film has one). Times are milliseconds on the server's clock.

    doc = {"pos": {unit: {"t", "d", "at", "sid", "n"}},   where playback stopped, per unit
           "seen": {unit: at}, "unseen": {unit: at},      watched marks and their removals; the later one counts
           "last": {"unit", "at", "sid", "n", "since"} or None,   the unit opened or played last, on any device,
                                                          and when that sitting began
           "again": at or 0,                              when the round of watching it again began
           "hidden": at or 0, "at": at}                   taken off Continue watching; the last thing that happened
"""

DONE_AT = 0.9           # this much of a unit played counts as watched
ENDED_WITHIN = 180      # a player's "ended" counts only this close to the end (seconds)
RESUME_AFTER = 30       # a place this early is the start
AGAIN_AFTER = 120       # a watched unit played past this is being watched again (a shorter look is not)
KEEP_PLACES = 200       # places kept per title; the oldest go


def blank():
    return {"pos": {}, "seen": {}, "unseen": {}, "last": None, "again": 0, "hidden": 0, "at": 0}


def finished(t, d, ended=False):
    return d > 0 and (t / d >= DONE_AT or (bool(ended) and d - t <= ENDED_WITHIN))


def watched(doc, unit):
    return unit in doc["seen"]


def done(doc, unit):
    """Watched, and in this round when the title is being watched again."""
    return doc["seen"].get(unit, 0) >= max(doc["again"], 1)


def place(doc, unit):
    """(seconds to start at, length or 0)."""
    p = doc["pos"].get(unit)
    if not p or done(doc, unit) or p["t"] <= RESUME_AFTER:
        return 0, (p or {}).get("d", 0)
    return p["t"], p["d"]


def hidden(doc):
    return bool(doc["hidden"]) and doc["hidden"] >= doc["at"]


def _newer(old, e):
    """Whether event `e` comes after what is kept: by its number within one page, by its time between pages."""
    if not old:
        return True
    if e.get("sid") and e["sid"] == old.get("sid"):
        return e.get("n", 0) > old.get("n", 0)
    return (e["at"], e.get("sid") or "") > (old["at"], old.get("sid") or "")


def _stamp(e):
    return {"at": e["at"], **({"sid": e["sid"], "n": e.get("n", 0)} if e.get("sid") else {})}


def _mark(doc, unit, at):
    if at >= doc["unseen"].get(unit, 0):
        doc["seen"][unit] = max(at, doc["seen"].get(unit, 0))
        doc["unseen"].pop(unit, None)


def apply(doc, e):
    """Takes one event into the document. Events may come late, twice or out of order.

    {"do": "open",   "unit", "at", "sid", "n"}                      a player was opened: never touches the place
    {"do": "play",   "unit", "t", "d", "ended", "at", "sid", "n"}   where playback is
    {"do": "seen",   "units": [...], "at"}                          marked watched by hand: never moves the place
    {"do": "unseen", "units": [...], "at"}
    {"do": "hide",   "at"}
    """
    do, at = e["do"], e["at"]
    if do == "hide":
        doc["hidden"] = max(doc["hidden"], at)
        return
    if do in ("seen", "unseen"):
        for unit in e["units"]:
            if do == "unseen":
                if at > doc["seen"].get(unit, 0):
                    doc["seen"].pop(unit, None)
                    doc["unseen"][unit] = max(at, doc["unseen"].get(unit, 0))
                continue
            _mark(doc, unit, at)
        for unit in e["units"]:   # either way a place from before does not count any more
            p = doc["pos"].get(unit)
            if p and p["at"] <= at:
                p["t"] = 0
        doc["at"] = max(doc["at"], at)
        return

    unit = e["unit"]
    latest = _newer(doc["last"], e)
    last = doc["last"] or {}
    sitting = bool(e.get("sid")) and (last.get("sid"), last.get("unit")) == (e["sid"], unit)
    if sitting:
        last["since"] = min(last["since"], at)
    if latest:
        doc["last"] = {"unit": unit, **_stamp(e), "since": last["since"] if sitting else at}
        if doc["again"] and not watched(doc, unit):   # something new: the round of watching again is over
            doc["again"] = 0
    if do == "play":
        old = doc["pos"].get(unit)
        fresh, end = _newer(old, e), finished(e["t"], e["d"], e.get("ended"))
        past = at <= max(doc["seen"].get(unit, 0), doc["unseen"].get(unit, 0))   # marked by hand since
        if fresh:
            doc["pos"][unit] = {"t": 0 if end or past else e["t"], "d": e["d"] or (old or {}).get("d", 0), **_stamp(e)}
        if end:   # even a late one: it was watched
            _mark(doc, unit, at)
        elif (fresh and not past and doc["last"]["unit"] == unit and done(doc, unit) and e["t"] > AGAIN_AFTER
              and (doc["last"]["since"] if latest or sitting else at) > doc["seen"][unit]):
            doc["again"] = at
        if len(doc["pos"]) > KEEP_PLACES:
            for k in sorted(doc["pos"], key=lambda k: (doc["pos"][k]["t"] > 0, doc["pos"][k]["at"]))[:-KEEP_PLACES]:
                del doc["pos"][k]
    doc["at"] = max(doc["at"], at)


def up_next(doc, out, known=None):
    """The unit to offer, or None. `out`: the units that can be watched now, in order. `known`: every unit that
    exists (`out` when not given); one opened before it was out, or an extra, is offered only from here."""
    last = doc["last"]["unit"] if doc["last"] else None
    if last is not None and not done(doc, last) and last in (out if known is None else known):
        return last
    if doc["again"] and last in out:
        for unit in out[out.index(last) + 1:]:
            if not done(doc, unit):
                return unit
    after = max((i for i, unit in enumerate(out) if watched(doc, unit)), default=-1)
    return next((unit for unit in out[after + 1:]), None)


# ---- the document used until December 2026: {s, e, t, d, at, seen: {unit: at}, hidden}, times in seconds ----

def _unit(old):
    if old.get("s") is None:
        return None
    return "movie" if old.get("type") == "movie" else f"{old['s']}:{old['e']}"


def to_old(doc):
    """The old fields for the old table, so the version before this one can take over again."""
    out = {"seen": {k: v // 1000 for k, v in doc["seen"].items()}, "t": 0, "d": 0, "at": doc["at"] // 1000,
           "hidden": hidden(doc)}
    if doc["last"]:
        unit = doc["last"]["unit"]
        s, _, e = unit.partition(":")
        out["s"], out["e"] = (0, 0) if unit == "movie" else (int(s), int(e))
        p = doc["pos"].get(unit) or {}
        out["t"], out["d"] = p.get("t", 0), p.get("d", 0)
    return out


def adopt_old(doc, old, wrote=None):
    """Takes in what the old version wrote to its table: all of it for a new document, else what differs from the
    copy to_old() made. Its times are whole seconds: they count to the end of that second, but not past `wrote`, when
    its row was written."""
    mine = to_old(doc)
    end = lambda seconds: int(seconds or 0) * 1000 + 999  # noqa: E731
    ms = lambda seconds: end(seconds) if wrote is None else min(end(seconds), wrote - 1)  # noqa: E731
    at, unit, seen = ms(old.get("at")), _unit(old), old.get("seen") or {}
    fresh = {k: v for k, v in seen.items() if int(v) > mine["seen"].get(k, 0)}
    for k, v in fresh.items():
        apply(doc, {"do": "seen", "units": [k], "at": ms(v)})
    gone = [k for k in mine["seen"] if k not in seen]
    if gone:
        apply(doc, {"do": "unseen", "units": gone, "at": max(at, *(doc["seen"][k] + 1 for k in gone))})
    t, d = old.get("t") or 0, old.get("d") or 0
    moved = (old.get("s"), old.get("e"), t, d) != (mine.get("s"), mine.get("e"), mine["t"], mine["d"])
    # The old version moved to an episode that was only ticked; a finished one also has t 0 but keeps its length.
    ticked = unit in fresh and not t and not d
    if unit is not None and moved and not ticked:
        apply(doc, {"do": "open", "unit": unit, "at": at - 1})
        if t:
            again = doc["again"]
            apply(doc, {"do": "play", "unit": unit, "t": t, "d": d, "at": at})
            doc["again"] = again and doc["again"]   # it had no rounds, and went on offering the next new one
        elif d:
            doc["pos"].setdefault(unit, {"t": 0, "d": d, "at": at})
    doc["at"] = max(doc["at"], at if old.get("at") else 0)
    if old.get("hidden") and not hidden(doc):
        apply(doc, {"do": "hide", "at": doc["at"]})
    return doc
