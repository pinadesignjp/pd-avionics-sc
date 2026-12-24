"""Recording player: an index for seeking, and markers for the timeline (take-offs, landings, jumps, seats...).

A recording is JSON lines ({"t": epoch, "frame": {...}}) written by RECORD. Big ones (full detail, hours) are not
loaded into memory: Recording keeps the byte offset and time of every line and reads frames on demand.

    rec = Recording(path)            # reads the whole file once (index + markers): run it off the event loop
    rec.dur, rec.markers, rec.ships
    rec.index_at(seconds)            # line number at or after that point
    rec.frame(i)                     # (seconds, frame)
"""
import bisect
import json
import os

import landings
import timers

PLAYABLE = ".jsonl"
SIM_BASE = 1e6                     # recording seconds + this = the trackers' clock (same as the bridge's)


def list_recordings(folder):
    """Session files in the recordings folder, newest first: name, size, modified."""
    out = []
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for name in names:
        p = os.path.join(folder, name)
        if name.endswith(PLAYABLE) and os.path.isfile(p):
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append({"name": name, "size": st.st_size, "mtime": int(st.st_mtime)})
    return sorted(out, key=lambda x: x["mtime"], reverse=True)


def safe_path(folder, name):
    """The file in folder called name - only a plain file name of a recording, nothing else."""
    if not isinstance(name, str) or not name.endswith(PLAYABLE) or os.path.basename(name) != name or name.startswith("."):
        return None
    p = os.path.join(folder, name)
    return p if os.path.isfile(p) else None


def _g(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


class Recording:
    def __init__(self, path):
        self.path, self.name = path, os.path.basename(path)
        self.offsets, self.times, self.markers, self.ships = [], [], [], []
        self._f = None
        t0, off = None, 0
        flight, watch = timers.FlightTimer(), landings.LandingWatch()
        seated = power = qt = hull = ship = None
        n_landings, touched, down = 0, {}, []
        self._where = None
        qt_mark, system, g_high, g_was = None, None, None, 0.0
        with open(path, "rb") as f:
            for raw in f:
                start, off = off, off + len(raw)
                try:
                    row = json.loads(raw)
                    t, frame = float(row["t"]), row.get("frame") or {}
                except (ValueError, KeyError, TypeError):
                    continue
                if t0 is None:
                    t0 = t
                rt = t - t0
                self.offsets.append(start)
                self.times.append(rt)

                st = _g(frame, "vehicle", "state") or {}
                names = [h.get("display_name") for h in (_g(frame, "actor", "state", "location", "hierarchy") or [])
                         if isinstance(h, dict) and h.get("display_name")]
                if names:                                    # body > spot, like the logbook (the star level is skipped)
                    self._where = " › ".join(names[-2:]) if len(names) > 2 else names[-1]
                # jump point transit: the G meter jumps to a frozen 150+ at the aperture (as the MFD's portal page
                # sees it), then the star system changes. The marker goes at the aperture.
                g = _g(st, "flight", "instruments", "g_meter", "current") if st else None
                if isinstance(g, (int, float)):
                    if g >= 150 and g_was < 150:
                        g_high = rt
                    g_was = g
                if names:
                    sysname = names[0]
                    if system and sysname != system and st:
                        at = g_high if g_high is not None and rt - g_high < 300 else rt
                        short = lambda n: n[:-7] if n.endswith(" System") else n
                        self._mark(at, "jump", f"Jump point · {short(system)} → {short(sysname)}", where=None)
                        g_high = None
                    system = sysname
                loc = _g(frame, "actor", "state", "locomotion") or ""
                now_seated = loc.endswith("SEATED") if loc else seated
                name = st.get("name")
                if name and name != ship:
                    ship = name
                    if name not in self.ships:
                        self.ships.append(name)
                if now_seated != seated and seated is not None:
                    self._mark(rt, "seat", f"Seat in{' · ' + ship if ship and now_seated else ''}" if now_seated else "Seat out")
                seated = now_seated
                plant = bool(_g(st, "power", "powerplants")) if st else False
                if st and power is not None and plant != power:
                    self._mark(rt, "power", "Power on" if plant else "Power off")
                power = plant if st else (None if not now_seated else power)
                q = str(_g(st, "quantum_travel", "state") or "")
                travelling = q.endswith("TRAVELING")
                if travelling and not qt:
                    dest = _g(st, "quantum_travel", "destination") or ""
                    self._mark(rt, "qt", "Quantum" + (f" · {dest}" if isinstance(dest, str) and dest else ""), where=None)
                    qt_mark = self.markers[-1]
                elif qt and not travelling and qt_mark is not None and qt_mark["text"] == "Quantum" and self._where:
                    qt_mark["text"] = f"Quantum → {self._where}"   # no destination sent: say where it ended
                    qt_mark = None
                qt = travelling
                h = st.get("health") if st else None
                if isinstance(h, (int, float)):
                    if hull is not None and h < hull - 0.005:
                        self._mark(rt, "hull", f"Hull −{round((hull - h) * 100)} %")
                    hull = h

                ev = flight.update(frame, SIM_BASE + rt)       # recording time, so speed and seeks don't matter
                if ev == "takeoff":
                    self._mark(rt, "takeoff", "Take-off")
                elif ev == "landing":
                    down.append((rt - timers.LANDING_HOLD_S, self._where))
                if watch.update(frame, SIM_BASE + rt, ev) and watch.items:
                    x = watch.items[0]
                    touched.setdefault(x.get("id"), (rt, self._where))  # the marker goes at the first touch
                    if x.get("final") and x.get("id") != n_landings:
                        n_landings = x.get("id")
                        self._mark(touched[x.get("id")][0], "landing", where=touched[x.get("id")][1], text=
                                   f"Landing {x.get('grade', '')} · {x.get('sink', 0):.1f} m/s".replace("  ", " "))
        graded = [m["t"] for m in self.markers if m["kind"] == "landing"]
        for t, where in down:                # landings the MFD doesn't grade (short hops, crew seats): still marked
            if not any(abs(t - g) < 8 for g in graded):
                self._mark(t, "landing", "Landing · short hop", where=where)
        self.markers.sort(key=lambda m: m["t"])
        self.dur = self.times[-1] if self.times else 0.0
        self.frames = len(self.times)

    def _mark(self, t, kind, text, where=False):
        self.markers.append({"t": round(t, 2), "kind": kind, "text": text,
                             "where": self._where if where is False else where})

    def index_at(self, seconds):
        return min(max(0, bisect.bisect_left(self.times, seconds)), max(0, self.frames - 1))

    def frame(self, i):
        if self._f is None:
            self._f = open(self.path, "rb")
        self._f.seek(self.offsets[i])
        row = json.loads(self._f.readline())
        return self.times[i], row.get("frame") or {}

    PREROLL_MAX_S = 1800.0

    def preroll(self, i):
        """Flight timer and landing watch as they'd be at line i, from replaying the stretch before it (from a bit
        before the last take-off, at most PREROLL_MAX_S). Without this a seek to just before a landing would start
        a fresh flight that's too short to count. Own file handle: safe to run beside playback."""
        t_to = self.times[i]
        offs = [m["t"] for m in self.markers if m["kind"] == "takeoff" and m["t"] <= t_to]
        t_from = max(0.0, t_to - self.PREROLL_MAX_S, (offs[-1] - 15.0) if offs else t_to - 300.0)
        flight, watch = timers.FlightTimer(), landings.LandingWatch()
        with open(self.path, "rb") as f:
            for j in range(self.index_at(t_from), i):
                f.seek(self.offsets[j])
                try:
                    frame = json.loads(f.readline()).get("frame") or {}
                except ValueError:
                    continue
                now = SIM_BASE + self.times[j]
                watch.update(frame, now, flight.update(frame, now))
        return flight, watch

    def close(self):
        if self._f is not None:
            self._f.close()
            self._f = None

    def summary(self):
        return {"name": self.name, "dur": round(self.dur, 1), "frames": self.frames, "ships": self.ships,
                "markers": self.markers, "rate": round((self.frames - 1) / self.dur, 1) if self.dur else None}
