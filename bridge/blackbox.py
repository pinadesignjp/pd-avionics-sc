"""Black box: the local flight log. Opt-in, and it never leaves this PC.

Feed it every telemetry frame (with the time it arrived, in epoch seconds). It keeps:

  events-YYYY-MM.jsonl     append-only, one JSON object per line: the session, seats, places, quantum jumps,
                           take-offs, landings with their measurements, and a summary line per flight. This is
                           the logbook itself; everything else can be pruned, this never is.
  landings/<id>.json.gz    each landing's raw window (WINDOW_BEFORE_S before touchdown, WINDOW_AFTER_S after) at
                           the rate the frames came in, so landings can be measured again with better rules later.
  tracks/<flight>.jsonl.gz one sample per second for the whole flight (every TRACK_IDLE_S while standing still).

What is measured, not what is concluded: no grades here. Lines carry the rules version (RULES) of whatever was
decided (take-off, landing, repositioning), so a later version can tell old lines apart.

Flights follow the same rules as the hub's flight timer (timers.FlightTimer: take-off after 10 s off the ground,
landing after 3 s on it), with an instance of its own, so a recording can be run through it later and come out the
same. Times are epoch seconds of the frames; in a replay that is the recording's own time.

Never written: the player's name, the aUEC balance, anything about other players.
"""
import gzip
import json
import math
import os
import shutil
import time
import uuid

import grades
import timers

RULES = 1                  # bump when what's decided changes (take-off / landing rules, REPOSITION_M ...)
WINDOW_BEFORE_S = 30.0     # landing window: this long before touchdown ...
WINDOW_AFTER_S = 5.0       # ... and this long after (the ship settles; ground elevation is read here)
TRACK_EVERY_S = 1.0        # flight track: one sample per second ...
TRACK_IDLE_S = 30.0        # ... or this often while it stands still on the ground
TRACK_MAX_S = 12 * 3600    # a flight track stops growing after this
LANDINGS_PER_FLIGHT = 50   # windows kept per flight (hovering on a ledge can "land" again and again)
REPOSITION_M = 1000.0      # a flight shorter than this (outside quantum travel) was moving the ship, not a flight
LOW_DISK = 1 << 30         # free space below this: windows and tracks pause, events go on
BUDGET_MB = 500            # default size limit for the folder (oldest tracks go first, then oldest windows)
NO_READING = 1e7           # altitude / radar above this means "no reading" (the game sends 3.4e38)
G_SPIKE = 25.0             # G meter values above this are glitches (seen: 81, 167, 204, 275 at jump points)
G_STEP = 4.0               # ... and so is a value this far from the frame before (glitches come and go in one frame)
G_MUTE_S = 120.0           # after an impossible reading, G is ignored this long (a jump point transit reads 204 G,
                           # then a slowly falling 43 ... 24 G for the rest of the ~90 s transit)

MEASURE_V = 3              # bump when measure() changes; older landings are measured again from their windows
SINK_S = 0.5               # sink at touchdown = mean over this long in the air before the ground flag (as landings.py)
SETTLED_S = 10.0           # a touch this soon before the next one was a bounce of the same landing (as landings.py)
QT_TRAVELING = "QUANTUM_TRAVEL_STATE_TRAVELING"


def _g(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _reading(v):
    v = _num(v)
    return v if v is not None and abs(v) < NO_READING else None


def place_of(frame):
    """Where the player is: names from the system down, jurisdiction, armistice. None if the frame has none."""
    loc = _g(frame, "actor", "state", "location")
    if not isinstance(loc, dict):
        return None
    hier = [h for h in (loc.get("hierarchy") or []) if isinstance(h, dict)]
    names = [h.get("display_name") or h.get("id") or "?" for h in hier]
    if not names:
        return None
    return {"path": names, "ids": [h.get("id") for h in hier],
            "jur": _g(loc, "jurisdiction", "display_name"), "armistice": bool(loc.get("armistice_zone"))}


def seat_of(frame):
    """("ESPR_Prowler_Utility_Seat_Pilot", "1011250869656") from the actor's seat_name, or (None, None). The number is
    the seat's entity id: the same hull kept it across sessions and servers (2026-12-22 / -24); after a claim it may
    change (not seen yet). Kept so stats can be per hull later; nothing uses it yet."""
    name = _g(frame, "actor", "state", "seat_name") or ""
    head, _, tail = name.rpartition("_")
    return (head, tail) if head and tail.isdigit() else (None, None)


def ship_of(state, frame=None):
    d = {"class": state.get("class_name"), "name": state.get("name"), "maker": state.get("manufacturer")}
    seat, sid = seat_of(frame) if frame else (None, None)
    if sid:
        d["seat"], d["seat_id"] = seat, sid
    return d


def short_role(frame):
    r = _g(frame, "actor", "state", "crew_role") or ""
    return r.rsplit("_", 1)[-1] if r else None          # ACTOR_CREW_ROLE_PILOT -> PILOT


SAMPLE_COLS = ["t", "vs", "spd", "radar", "alt", "landed", "gear", "g", "dens", "qt", "h2", "qfuel", "hull", "mode"]


def sample_of(frame, t):
    """One row of a landing window / flight track (SAMPLE_COLS order)."""
    st = _g(frame, "vehicle", "state") or {}
    ins = _g(st, "flight", "instruments") or {}
    gear = (_g(st, "flight", "state", "gear") or "").rsplit("_", 1)[-1] or None
    return [round(t, 3), _num(ins.get("vertical_speed_indicator")) or 0.0, _num(ins.get("speed")) or 0.0,
            _reading(ins.get("radar_altitude")), _reading(ins.get("altitude")),
            1 if _g(st, "flight", "state", "is_landed") else 0, gear, _num(_g(ins, "g_meter", "current")),
            _num(ins.get("atmospheric_density")) or 0.0,
            (_g(st, "quantum_travel", "state") or "").rsplit("_", 1)[-1] or None,
            _num(ins.get("hydrogen_fuel")), _num(ins.get("quantum_fuel")), _num(st.get("health")),
            (_g(st, "master_mode", "mode") or "").rsplit("_", 1)[-1] or None]


def debug_of(frame):
    """Performance numbers at a moment (FPS, ping, server FPS ...) when the game sends them; no shard names."""
    out = {}

    def walk(d, pre):
        for k, v in d.items():
            if isinstance(v, dict):
                walk(v, pre + k + ".")
            elif isinstance(v, (int, float)) and not isinstance(v, bool) and "shard" not in k and k != "universe_time":
                out[pre + k] = round(float(v), 2)
    dbg = _g(frame, "game", "debug")
    if isinstance(dbg, dict):
        walk(dbg, "")
    return out or None


def touches_of(rows, td, chain_s=SETTLED_S):
    """Times the ship touched down in this landing, oldest first; the last is td. Earlier touches count while each
    came within chain_s of the next (a bounce), as the MFD's landing watch counts them (landings.py)."""
    T, LND = 0, 5
    starts, prev = [], None
    for r in rows:
        if r[T] > td + 0.002:         # row times are rounded to the ms, td isn't
            break
        if r[LND] and prev is not None and not prev:
            starts.append(r[T])
        prev = r[LND]
    if not starts:
        return [td]
    out = [starts[-1]]
    for t in reversed(starts[:-1]):
        if out[0] - t > chain_s:
            break
        out.insert(0, t)
    return out


def measure(rows, td):
    """Numbers for one landing from its window rows (SAMPLE_COLS) and the touchdown time. Measurements only.
    After a bounce the hardest touch counts (vs, side), like the MFD's landing message; vs_last is the final one."""
    T, VS, SPD, RAD, ALT, LND, GEAR, G, DENS = range(9)
    if not rows:
        return {}
    touch = touches_of(rows, td)   # (each is the time of the first frame on the ground, so "before" is exact)
    m = {"mv": MEASURE_V, "rate_hz": None, "vs": None, "side": None}
    span = rows[-1][T] - rows[0][T]
    if span > 0:
        m["rate_hz"] = round((len(rows) - 1) / span, 1)

    def air_at(tt):      # (vs, sideways) over the last SINK_S in the air before a touch
        before = [r for r in rows if r[T] < tt - 0.001 and not r[LND]] or [r for r in rows if r[T] < tt - 0.001]
        air = [r for r in before if r[T] >= tt - SINK_S] or before[-1:]
        if not air:
            return None
        return (sum(r[VS] for r in air) / len(air),
                sum(math.sqrt(max(0.0, r[SPD] ** 2 - r[VS] ** 2)) for r in air) / len(air))

    each = [(tt, air_at(tt)) for tt in touch]
    each = [(tt, v) for tt, v in each if v]
    if each:
        hard_t, (vs, side) = min(each, key=lambda x: x[1][0])
        m["vs"], m["side"] = round(vs, 2), round(side, 2)
        m["vs_last"] = round(each[-1][1][0], 2)
        m["hard_s"] = round(hard_t - touch[-1], 2)          # when the hardest touch was, from the final one (0 = it)
    near = [r[VS] for r in rows if any(tt - 1.0 <= r[T] <= tt + 0.25 for tt in touch)]
    m["peak_sink"] = round(min(near), 2) if near else None
    first = touch[0]
    app = [r[VS] for r in rows if first - 10.0 <= r[T] < first - 0.5]
    if len(app) >= 3:
        mean = sum(app) / len(app)
        m["approach_vs"] = round(mean, 2)
        m["approach_sd"] = round(math.sqrt(sum((v - mean) ** 2 for v in app) / len(app)), 2)
    m["bounces"] = len(touch) - 1
    HULL = SAMPLE_COLS.index("hull")      # hull lost on touchdown: just before the first touch vs the lowest after it
    pre = [r[HULL] for r in rows if r[T] < first - 0.001 and r[HULL] is not None][-3:]
    post = [r[HULL] for r in rows if r[T] >= first - 0.002 and r[HULL] is not None]
    if pre and post:
        m["hull_lost"] = round(max(0.0, max(pre) - min(post)), 4)
    td = touch[-1] - 0.002     # the after-part starts with the final touch's first ground frame
    after = [r for r in rows if r[T] >= td]
    if after:
        m["ground_speed"] = round(after[0][SPD], 2)
        stop = next((r[T] for r in after if r[SPD] < 0.5), None)
        m["slide_s"] = round(stop - td, 1) if stop is not None else None
    rest = [r for r in rows if td + 2.0 <= r[T] <= td + WINDOW_AFTER_S and r[LND]]
    alts = [r[ALT] for r in rest if r[ALT] is not None]
    rads = [r[RAD] for r in rest if r[RAD] is not None and r[RAD] < 100]
    if alts and rads:          # resting radar = the ship's reference height above the ground
        m["elev_m"] = round(sum(alts) / len(alts) - sum(rads) / len(rads), 1)
    at = next((r for r in after), None)
    if at:
        m["gear"] = at[GEAR]
        m["dens"] = round(at[DENS], 3)
    gs = [r[G] for r in rows if r[G] is not None and td - 1.0 <= r[T] <= td + 1.0 and r[G] < G_SPIKE]
    if gs:
        m["peak_g"] = round(max(gs), 2)
    return m


class BlackBox:
    def __init__(self, folder, log=print, budget_mb=BUDGET_MB, hub_version="", source="live"):
        self.folder, self.log, self.source, self.hub_version = folder, log, source, hub_version
        self.budget = max(50, int(budget_mb or BUDGET_MB)) * 1024 * 1024
        self.session = uuid.uuid4().hex[:10]
        self.ft = timers.FlightTimer()
        self.buf = []                      # recent samples (WINDOW_BEFORE_S + a little)
        self.started = False
        self.seat = None                   # (ship class, role) while seated
        self.place = None
        self.qt = None                     # last quantum travel state
        self.qt_dest = None
        self.flight = None                 # the flight in the air (dict), or None
        self.pending = None                # landing waiting for its WINDOW_AFTER_S
        self.track = None                  # open track file
        self.paused = False                # low disk: no windows / tracks
        self.last_t = None
        self.counts = {"events": 0, "flights": 0, "landings": 0}
        for sub in ("landings", "tracks"):
            os.makedirs(os.path.join(folder, sub), exist_ok=True)
        self._tidy_tracks()
        self._prune()

    # ------------------------------------------------------------------ writing
    def _write(self, ev, t, **data):
        line = {"v": 1, "rules": RULES, "t": int(round(t * 1000)), "ev": ev, "session": self.session, **data}
        name = time.strftime("events-%Y-%m.jsonl", time.gmtime(t))
        try:
            with open(os.path.join(self.folder, name), "a", encoding="utf-8") as f:
                f.write(json.dumps(line, separators=(",", ":"), ensure_ascii=False) + "\n")
            self.counts["events"] += 1
        except OSError as e:
            self.log(f"black box: couldn't write {name}: {e}")

    def _disk_ok(self):
        try:
            ok = shutil.disk_usage(self.folder).free >= LOW_DISK
        except OSError:
            ok = True
        if ok == self.paused:              # changed
            self.paused = not ok
            self.log("black box: low disk space - landing windows and tracks paused, the logbook goes on" if not ok
                     else "black box: disk space back - landing windows and tracks on again")
        return ok

    def _tidy_tracks(self):
        """Tracks left open by a crash: compress them as they are."""
        d = os.path.join(self.folder, "tracks")
        for n in os.listdir(d):
            if n.endswith(".jsonl"):
                self._gzip(os.path.join(d, n))

    @staticmethod
    def _gzip(path):
        try:
            with open(path, "rb") as src, gzip.open(path + ".gz", "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.remove(path)
        except OSError:
            pass

    def size(self):
        total = 0
        for root, _dirs, files in os.walk(self.folder):
            for n in files:
                try:
                    total += os.path.getsize(os.path.join(root, n))
                except OSError:
                    pass
        return total

    def _prune(self):
        """Over the budget: oldest tracks first, then oldest landing windows. Events are never touched."""
        total = self.size()
        if total <= self.budget:
            return
        for sub in ("tracks", "landings"):
            d = os.path.join(self.folder, sub)
            files = sorted((os.path.getmtime(os.path.join(d, n)), n) for n in os.listdir(d) if n.endswith(".gz"))
            for _m, n in files:
                if total <= self.budget * 0.9:
                    break
                p = os.path.join(d, n)
                try:
                    total -= os.path.getsize(p)
                    os.remove(p)
                except OSError:
                    pass
        self.log(f"black box: over its size limit, removed the oldest tracks / landing windows "
                 f"(now {total / 1048576:.0f} MB; the logbook itself is kept)")

    # ------------------------------------------------------------------ feeding
    def feed(self, frame, t):
        if not self.started:
            self.started = True
            self._write("session", t, source=self.source, hub=self.hub_version)
        dt = t - self.last_t if self.last_t is not None else 0.0
        self.last_t = t
        st = _g(frame, "vehicle", "state")
        row = sample_of(frame, t) if st else None
        if row:
            self.buf.append(row)
        while self.buf and self.buf[0][0] < t - WINDOW_BEFORE_S - WINDOW_AFTER_S - 5:
            self.buf.pop(0)

        # where we are
        p = place_of(frame)
        if p and (not self.place or p["path"] != self.place["path"] or p["armistice"] != self.place["armistice"]
                  or p["jur"] != self.place["jur"]):
            self.place = p
            self._write("place", t, **p)

        # seat
        seat = (st.get("class_name"), short_role(frame), seat_of(frame)[1]) if st else None   # a new hull = a new seat
        if seat != self.seat:
            if self.seat:
                self._write("seat_out", t)
            if seat:
                self._write("seat_in", t, ship=ship_of(st, frame), role=seat[1])
            self.seat = seat

        # quantum travel
        if st:
            q = _g(st, "quantum_travel") or {}
            qs = q.get("state")
            if _g(q, "destination", "display_name"):
                self.qt_dest = _g(q, "destination", "display_name")
            if qs != self.qt:
                if qs == QT_TRAVELING:
                    dist = _num(q.get("remaining_distance_m"))
                    self._write("qt_start", t, dest=self.qt_dest, dist_m=dist, eta_s=_num(q.get("eta_seconds")))
                    if self.flight:
                        self.flight["jumps"] += 1
                        self.flight["qt_m"] += dist or 0.0
                elif self.qt == QT_TRAVELING:
                    self._write("qt_end", t, dest=self.qt_dest)
                self.qt = qs

        # the flight
        if self.flight and row and 0 < dt < 2.0:
            f = self.flight
            if row[9] != "TRAVELING":
                f["dist"] += row[2] * dt
                f["max_spd"] = max(f["max_spd"], row[2])
            g, pg = row[7], f.get("prev_g")
            if g is not None and g >= G_SPIKE:
                f["g_mute"] = t + G_MUTE_S
            elif (g is not None and pg is not None and abs(g - pg) < G_STEP and row[9] != "TRAVELING"
                  and t >= f.get("g_mute", 0.0)):
                f["max_g"] = max(f["max_g"], g)
            f["prev_g"] = g
            if row[12] is not None:
                f["hull_min"] = min(f["hull_min"], row[12])
            if row[8] > 0.01:
                f["atmo_s"] += dt
            for k, i in (("h2", 10), ("qfuel", 11)):
                if row[i] is not None:
                    f[k + "_end"] = row[i]
            if row[9] == "TRAVELING":
                f["qt_s"] += dt
        if self.flight and row and self.track:
            self._track(row)

        ev = self.ft.update(frame, t)
        if ev == "takeoff":
            self._takeoff(frame, t)
        elif ev == "landing":
            self._landing_seen(frame, t)
        elif ev == "end":
            self._end_flight(t, "left")

        if self.pending and (t >= self.pending["due"] or not st):
            self._landing_done()

    def _takeoff(self, frame, t):
        start = t - (self.ft.elapsed(t) or 0.0)
        st = _g(frame, "vehicle", "state") or {}
        fid = time.strftime("%Y%m%d-%H%M%S", time.localtime(start)) + "-" + uuid.uuid4().hex[:4]
        first = next((r for r in self.buf if r[0] >= start), None)
        f = {"id": fid, "start": start, "ship": ship_of(st, frame), "role": short_role(frame), "from": self.place,
             "dist": 0.0, "max_spd": 0.0, "max_g": 0.0, "hull_min": 1.0, "atmo_s": 0.0, "qt_s": 0.0,
             "jumps": 0, "qt_m": 0.0, "landings": 0,
             "h2_start": first[10] if first else None, "qfuel_start": first[11] if first else None,
             "h2_end": None, "qfuel_end": None}
        prev = None                       # the seconds between leaving the ground and the take-off being certain
        for r in self.buf:
            if r[0] >= start:
                if prev is not None and r[0] - prev[0] < 2.0:
                    f["dist"] += r[2] * (r[0] - prev[0])
                    f["max_spd"] = max(f["max_spd"], r[2])
                prev = r
        self.flight = f
        self.counts["flights"] += 1
        self._write("takeoff", start, flight=fid, ship=f["ship"], role=f["role"], place=self.place,
                    h2=f["h2_start"], qfuel=f["qfuel_start"])
        if self._disk_ok():
            try:
                self.track = open(os.path.join(self.folder, "tracks", fid + ".jsonl"), "a", encoding="utf-8")
                self.track.write(json.dumps({"flight": fid, "cols": SAMPLE_COLS}) + "\n")
                self.track_last = 0.0
                for r in self.buf:
                    if r[0] >= start:
                        self._track(r)
            except OSError as e:
                self.log(f"black box: no track for this flight ({e})")
                self.track = None

    def _track(self, row):
        if row[0] - self.flight["start"] > TRACK_MAX_S:
            return
        idle = row[5] and row[2] < 0.5
        if row[0] - self.track_last >= (TRACK_IDLE_S if idle else TRACK_EVERY_S):
            self.track_last = row[0]
            try:
                self.track.write(json.dumps(row, separators=(",", ":")) + "\n")
            except (OSError, ValueError):
                pass

    def _landing_seen(self, frame, t):
        td = self.flight["start"] + (self.ft.elapsed(t) or 0.0) if self.flight else t
        self.pending = {"td": td, "due": td + WINDOW_AFTER_S, "place": self.place, "flight": self.flight,
                        "debug": debug_of(frame)}

    def _landing_done(self):
        p, self.pending = self.pending, None
        f = p["flight"]
        td = p["td"]
        rows = [r for r in self.buf if td - WINDOW_BEFORE_S <= r[0] <= td + WINDOW_AFTER_S]
        m = measure(rows, td)
        lid = time.strftime("%Y%m%d-%H%M%S", time.localtime(td)) + "-" + uuid.uuid4().hex[:4]
        kept = False
        if f is not None and f["landings"] < LANDINGS_PER_FLIGHT and rows and self._disk_ok():
            try:
                with gzip.open(os.path.join(self.folder, "landings", lid + ".json.gz"), "wt", encoding="utf-8") as z:
                    json.dump({"v": 1, "landing": lid, "flight": f["id"], "td": td, "cols": SAMPLE_COLS,
                               "rows": rows}, z, separators=(",", ":"))
                kept = True
            except OSError as e:
                self.log(f"black box: couldn't keep the landing window ({e})")
        if f is not None:
            f["landings"] += 1
        self.counts["landings"] += 1
        self._write("landing", td, landing=lid, flight=f["id"] if f else None, ship=f["ship"] if f else None,
                    role=f["role"] if f else None, place=p["place"], window=kept, m=m, debug=p["debug"])
        self._end_flight(td, "landing")

    def _end_flight(self, t, how):
        f, self.flight = self.flight, None
        if not f:
            return
        end = f["start"] + (self.ft.elapsed(t) or 0.0) if how != "landing" else t
        if self.track:
            try:
                self.track.close()
            except OSError:
                pass
            self.track = None
            self._gzip(os.path.join(self.folder, "tracks", f["id"] + ".jsonl"))
        used = lambda a, b: round(a - b, 4) if a is not None and b is not None else None
        self._write("flight", end, flight=f["id"], start=int(round(f["start"] * 1000)), how=how,
                    ship=f["ship"], role=f["role"], frm=f["from"], to=self.place,
                    time_s=round(end - f["start"], 1), dist_m=round(f["dist"]), max_spd=round(f["max_spd"], 1),
                    max_g=round(f["max_g"], 2), hull_min=round(f["hull_min"], 3), atmo_s=round(f["atmo_s"]),
                    qt_s=round(f["qt_s"]), jumps=f["jumps"], qt_m=round(f["qt_m"]),
                    h2_used=used(f["h2_start"], f["h2_end"]), qfuel_used=used(f["qfuel_start"], f["qfuel_end"]),
                    reposition=f["dist"] < REPOSITION_M and not f["jumps"])
        self._prune()

    def close(self, t=None):
        """End of the session (STOP, quit): a landing in progress is written, a flight in the air stays open in the
        log (its take-off line is there; the summary comes only with an end)."""
        t = t if t is not None else (self.last_t or time.time())
        if self.pending:
            self._landing_done()
        if self.track:
            try:
                self.track.close()
            except OSError:
                pass
            if self.flight:
                self._gzip(os.path.join(self.folder, "tracks", self.flight["id"] + ".jsonl"))
            self.track = None
        if self.started:
            self._write("session_end", t)

    def state(self):
        return {"on": True, "flying": self.flight is not None, "paused": self.paused, **self.counts}


# ---------------------------------------------------------------------- reading (the logbook page)
def read_events(folder):
    """All events, oldest first. Broken lines (a crash mid-write) are skipped."""
    out = []
    try:
        names = sorted(n for n in os.listdir(folder) if n.startswith("events-") and n.endswith(".jsonl"))
    except OSError:
        return out
    for n in names:
        try:
            with open(os.path.join(folder, n), encoding="utf-8") as f:
                for line in f:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass
    out.sort(key=lambda e: e.get("t", 0))
    return out


def logbook(folder):
    """What the logbook page shows: flights, landings, jumps, sessions."""
    ev = read_events(folder)
    keep = {"flight", "landing", "qt_start", "session", "takeoff"}
    flights = [e for e in ev if e.get("ev") == "flight"]
    done = {e.get("flight") for e in flights}
    open_flights = [e for e in ev if e.get("ev") == "takeoff" and e.get("flight") not in done]
    landings = [e for e in ev if e.get("ev") == "landing"]
    remeasure(folder, landings)
    for l in landings:                    # worked out on reading, never stored: new bands regrade the whole log
        m = l.get("m") or {}
        if l.get("role") == "PILOT" and m.get("vs") is not None:
            l["grade"] = grades.grade(-m["vs"], m.get("side"), m.get("bounces"), m.get("hull_lost"))
    return {"v": 1, "folder": folder, "flights": flights, "open": open_flights, "measure_v": MEASURE_V,
            "landings": landings,
            "jumps": [e for e in ev if e.get("ev") == "qt_start"],
            "sessions": sum(1 for e in ev if e.get("ev") == "session"),
            "events": len([e for e in ev if e.get("ev") in keep])}


REMEASURED = "measures.json"     # landings measured again with today's rules, by landing id (events stay as written)


def remeasure(folder, landings):
    """Landings written with older measuring rules get today's numbers from their kept windows (once; the result is
    kept in REMEASURED, so it survives the window being pruned later). In place: l["m"] replaced, l["remeasured"]
    set. Landings with older rules and no window keep their numbers and get l["old_rules"]."""
    path = os.path.join(folder, REMEASURED)
    try:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
        if not isinstance(cache, dict) or cache.get("mv") != MEASURE_V:
            cache = {}
    except (OSError, ValueError):
        cache = {}
    got = cache.get("m") if isinstance(cache.get("m"), dict) else {}
    changed = False
    for l in landings:
        m = l.get("m") or {}
        if m.get("mv") == MEASURE_V:
            continue
        lid = l.get("landing")
        if lid not in got and l.get("window"):
            w = landing_window(folder, lid)
            if w and w.get("rows") and w.get("cols") == SAMPLE_COLS:
                try:
                    got[lid] = measure(w["rows"], float(w["td"]))
                    changed = True
                except (TypeError, ValueError, IndexError):
                    got[lid] = None
                    changed = True
        if got.get(lid):
            l["m"], l["remeasured"] = got[lid], True
        else:
            l["old_rules"] = True
    if changed:
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"mv": MEASURE_V, "m": got}, f, separators=(",", ":"))
            os.replace(tmp, path)
        except OSError:
            pass


def landing_window(folder, lid):
    """One landing's raw window, or None."""
    if not lid or any(c in lid for c in "/\\.") or len(lid) > 40:
        return None
    try:
        with gzip.open(os.path.join(folder, "landings", lid + ".json.gz"), "rt", encoding="utf-8") as z:
            return json.load(z)
    except (OSError, ValueError):
        return None
