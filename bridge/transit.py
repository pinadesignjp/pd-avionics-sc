"""Jump point (wormhole) transits, and the pilot's own history of them.

The game says nothing about a transit: quantum travel stays IDLE. What it does: the G meter jumps to a flat ~204 for
5-7 s while the speed freezes at its entry value; that speed holds for the whole ~90 s tunnel while the G meter throws
1-50 G bursts; at the exit the speed breaks out. In on a repeated G >= 150 with a repeated speed (a crash never repeats
both), out when the speed leaves the frozen value. Still in the entry system at the exit = thrown out (checked on a
recording of a deliberately failed transit).

Like quantum.py: no I/O and no clock here. The rules are the QT page's (trackJP in mfd-live.html): change both together.

Phases: OFF, NEAR (at a gateway, slow enough to line up), APERTURE (the flat-G seconds), TRANSIT, DONE, FAILED.
The time left is an estimate: the average of the last successful transits of that route, either way round.
"""
import math

G_FLAT = 150.0
SPEED_EPS = 0.5
DONE_S = 12.0                               # the result stays up this long
COOL_S = 60.0                               # no standby this long after an exit
NEAR_MAX, NEAR_OUT, NEAR_READY = 600.0, 650.0, 300.0      # m/s: standby below, gone above, ready to line up below
LAST_S = 10.0                               # "nearly there"
GAP_S = 30.0
KEEP, AVERAGE = 40, 10                      # transits kept per route / averaged for the estimate
SAME_S = 180.0                              # two records of a route this close together are the same transit
ALIAS = {"CASTRA-NYX": "NYX-STANTON", "MAGNUS-STANTON": "NYX-STANTON"}      # routes once filed under the ids' names
SEED = {"PYRO-STANTON": [{"dur": 91.1, "fuel": 4.09, "dir": "STANTON>PYRO", "t": 1797699186000, "seed": True},
                         {"dur": 92.9, "fuel": 4.18, "dir": "PYRO>STANTON", "t": 1797699500000, "seed": True}]}


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else 0.0


def _strip(s, end):
    s = str(s or "").strip()
    return (s[:-len(end)] if s.lower().endswith(end) else s).strip().upper()


def _clean(c):
    """One record from a page or the settings file, or None if it isn't one."""
    if not isinstance(c, dict) or not 5 <= _num(c.get("dur")) <= 900 or _num(c.get("t")) <= 0:
        return None
    out = {"dur": round(_num(c["dur"]), 1), "fuel": round(_num(c.get("fuel")), 2), "dir": str(c.get("dir") or "")[:60],
           "t": int(_num(c["t"]))}
    for flag in ("failed", "seed"):
        if c.get(flag):
            out[flag] = True
    return out


class History:
    """{"PYRO-STANTON": [{"dur": s, "fuel": %, "dir": "PYRO>STANTON", "t": ms, "failed": True}, ...]}"""

    def __init__(self, routes=None):
        self.routes = {}
        self.merge(SEED)
        self.merge(routes)

    def add(self, route, rec):
        """True if it was new (the hub and every open page see the same transit)."""
        rec, route = _clean(rec), str(route)[:60]
        if rec is None:
            return False
        route = ALIAS.get(route, route)
        if route not in self.routes and len(self.routes) >= 200:
            return False
        have = self.routes.setdefault(route, [])
        if any(abs(c["t"] - rec["t"]) < SAME_S * 1000 and c["dir"] == rec["dir"] for c in have):
            return False
        have.append(rec)
        have.sort(key=lambda c: c["t"])
        kept = rec in have[-KEEP:]
        del have[:-KEEP]
        return kept

    def merge(self, routes):
        n = 0
        for route, recs in (routes.items() if isinstance(routes, dict) else ()):
            for rec in (recs[-200:] if isinstance(recs, list) else ()):
                n += self.add(route, rec)
        return n

    def mean(self, route):
        good = [c["dur"] for c in self.routes.get(route, ()) if not c.get("failed")][-AVERAGE:]
        return sum(good) / len(good) if good else None


class Transit:
    def __init__(self):
        self.history = History()
        self.saved = lambda: None           # set by the bridge: the history has a new transit to keep
        self.reset()

    def reset(self):
        self.phase = "OFF"
        self.to = ""                        # the system on the other side
        self.speed = self.g = 0.0
        self.now = 0.0
        self.elapsed = self.fuel = 0.0      # of this transit; fuel in % points used
        self.mean = None                    # the estimate it's measured against (None = first time on this route)
        self._run = self._prev = self._last = self._flat = None
        self._near = False

    @property
    def left(self):
        """Estimated seconds left (below zero = over the estimate), or None."""
        return None if self.mean is None else self.mean - self.elapsed

    @property
    def active(self):
        return self.phase not in ("OFF", "NEAR")

    def update(self, frame, now, wall_ms=None):
        """wall_ms: the time of day in ms when this is a flight to remember; None for recordings and demo."""
        if self._last is not None and not 0 <= now - self._last <= GAP_S:
            self.reset()
        self._last = self.now = now
        veh = (frame.get("vehicle") or {}).get("state")
        if not veh:                         # out of the seat, logged out
            self.reset()
            return
        ins = (veh.get("flight") or {}).get("instruments") or {}
        self.g, self.speed = _num((ins.get("g_meter") or {}).get("current")), _num(ins.get("speed"))
        fuel = _num(ins.get("quantum_fuel")) * 100
        places = (((frame.get("actor") or {}).get("state") or {}).get("location") or {}).get("hierarchy") or []
        first, last = (places[0], places[-1]) if places else ({}, {})
        system, there = _strip(first.get("display_name"), " system"), _strip(last.get("display_name"), " gateway")
        prev, self._prev = self._prev, (self.g, self.speed)
        r = self._run
        if r and r["end"] is None:
            self._fly(r, now, system, fuel, wall_ms)
            return
        if self.g >= G_FLAT and (prev is None or prev[0] < G_FLAT):
            self._flat = now
        if self.g >= G_FLAT and prev == (self.g, self.speed):
            route = "-".join(sorted((system or "?", there or "?")))
            self._run = {"t0": now if self._flat is None else self._flat, "speed": self.speed, "fuel": fuel,
                         "system": system, "route": ALIAS.get(route, route), "dir": f"{system}>{there}", "end": None}
            self.to, self.mean, self._near = there, self.history.mean(self._run["route"]), False
            self.elapsed, self.fuel, self.phase = now - self._run["t0"], 0.0, "APERTURE"
            return
        if r and now - r["end"] < DONE_S:
            return                          # the result is still up
        nav = str((veh.get("master_mode") or {}).get("mode") or "").endswith("NAVIGATION")
        landed = bool(((veh.get("flight") or {}).get("state") or {}).get("is_landed"))
        self._near = (str(last.get("id") or "").startswith("RR_JP_") and nav and not landed
                      and not (r and now - r["end"] < COOL_S) and self.speed < (NEAR_OUT if self._near else NEAR_MAX))
        self.phase = "NEAR" if self._near else "OFF"
        self.to = there if self._near else ""

    def _fly(self, r, now, system, fuel, wall_ms):
        self.elapsed, self.fuel = now - r["t0"], max(0.0, r["fuel"] - fuel)
        if abs(self.speed - r["speed"]) <= SPEED_EPS:
            if self.g < G_FLAT:
                self.phase = "TRANSIT"
            return
        r["end"] = now
        failed = system == r["system"]
        self.phase = "FAILED" if failed else "DONE"
        if wall_ms is not None and r["system"] and self.to:
            rec = {"dur": self.elapsed, "fuel": self.fuel, "dir": r["dir"], "t": wall_ms, "failed": failed}
            if self.history.add(r["route"], rec):
                self.saved()
