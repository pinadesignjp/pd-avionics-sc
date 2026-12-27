"""Quantum travel as a sequence: what the drive is doing now, and the jump it's in.

Like callouts.py and timers.py: no I/O and no clock here, every frame comes with its time in seconds (any
clock, or a recording's t). The rules are the QT page's (qtPhase / trackQT in mfd-live.html): change both together.

Phases:
  NONE    no drive data (no ship, no quantum drive, game version that doesn't send it)
  OFF     not in NAV mode
  SPOOL   drive spooling up          READY   spooled, no target being calibrated
  CALIB   calibrating on a target    ALIGN   turning in; the game names the destination from here on
  TRAVEL  in quantum                 DROP    just arrived (DROP_S)
  LOST    cut short (LOST_S)         COOL    recharging after a jump

How a jump ends varies: TRAVELING -> COOLDOWN; TRAVELING -> IDLE -> a short COOLDOWN -> IDLE while the drive still
recharges; short hops with no COOLDOWN at all. So "arrived" is decided from the jump itself, and COOL follows the
drive's recharge rather than the game's state. A cut-short jump carries no reason: it may well be the pilot's own call.
"""
DROP_S = 2.0
LOST_S = 5.0
ARRIVED_ETA_S, ARRIVED_LEFT = 3.0, 0.25     # arrived: this little time, or this share of the distance, was left
EXIT_S, EXIT_MIN_S = 10.0, 15.0             # "nearly there": the last EXIT_S of a jump of EXIT_MIN_S or more
GAP_S = 30.0                                # a longer hole in the telemetry (or a clock going back): start over


def _num(x):
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def fmt_dist(m):
    """(number, unit) the way the game's HUD does it: m, km, Mm, Gm."""
    if m is None:
        return "— —", ""
    if m < 1e3:
        return f"{m:.0f}", "m"
    if m < 1e6:
        return f"{m / 1e3:,.0f}", "km"
    v, unit = (m / 1e6, "Mm") if m < 1e9 else (m / 1e9, "Gm")
    return (f"{v:.1f}" if v < 99.95 else f"{v:,.0f}"), unit


class Quantum:
    def __init__(self):
        self.reset()

    def reset(self):
        self.phase = "NONE"
        self.spool = self.calib = 0.0
        self.eta = self.dist = None         # seconds / metres left, only while in quantum
        self.dest = ""                      # where the jump goes; after it, where it ended
        self.nearly = False                 # the last seconds of a longer jump
        self.progress = 0.0                 # 0..1 by time
        self._jump = self._after = self._last = None
        self._lost = -1e9

    def update(self, frame, now):
        if self._last is not None and not 0 <= now - self._last <= GAP_S:
            self.reset()
        self._last = now
        veh = (frame.get("vehicle") or {}).get("state") or {}
        q = veh.get("quantum_travel")
        if not isinstance(q, dict):
            self.reset()                    # out of the seat: a jump can't be judged from here
            self._last = now
            return
        state = str(q.get("state") or "").replace("QUANTUM_TRAVEL_STATE_", "")
        nav = str((veh.get("master_mode") or {}).get("mode") or "").endswith("NAVIGATION")
        self.spool, self.calib = _num(q.get("spool_ratio")) or 0.0, _num(q.get("calibration_ratio")) or 0.0
        eta, dist = _num(q.get("eta_seconds")), _num(q.get("remaining_distance_m")) or None
        dest = (q.get("destination") or {}).get("display_name") or ""

        if self._jump and state != "TRAVELING":
            self._end(now, frame)
        if state == "TRAVELING":
            if self._jump is None:
                self._jump = {"t0": now, "dest": dest, "dist0": dist, "dist": dist, "eta0": eta, "eta": eta}
                self._after, self._lost = None, -1e9
            j = self._jump
            j["dest"] = dest or j["dest"]
            if dist is not None:
                j["dist"], j["dist0"] = dist, max(dist, j["dist0"] or 0.0)
            if eta is not None:
                j["eta"] = eta
                j["eta0"] = eta if j["eta0"] is None else j["eta0"]
            eta, dist = j["eta"], j["dist"]     # the last frame of a jump can come without them: keep what was there
            gone = now - j["t0"]
            self.eta, self.dist, self.dest = eta, dist, j["dest"]
            self.progress = 0.0 if eta is None else gone / max(0.01, gone + eta)
            self.nearly = eta is not None and (j["eta0"] or 0.0) >= EXIT_MIN_S and eta < EXIT_S
            self.phase = "TRAVEL"
            return
        self.eta = self.dist = None
        self.progress, self.nearly = 0.0, False
        if state == "ALIGNING":
            self._after, self._lost = None, -1e9
            self.dest, self.phase = dest, "ALIGN"
            return
        self.phase = self._idle_phase(state, nav, now)
        if self.phase in ("OFF", "SPOOL", "READY", "CALIB"):
            self._after, self.dest = None, dest

    def _end(self, now, frame):
        j, self._jump = self._jump, None
        left = j["dist"] / j["dist0"] if j["dist"] is not None and j["dist0"] else None
        arrived = ((j["eta"] is not None and j["eta"] <= ARRIVED_ETA_S) or (left is not None and left <= ARRIVED_LEFT)
                   or (j["eta"] is None and j["dist"] is None))
        places = (((frame.get("actor") or {}).get("state") or {}).get("location") or {}).get("hierarchy") or []
        here = (places[-1].get("display_name") or "") if places else ""
        self.dest = (j["dest"] or here) if arrived else here
        self._after = {"t": now, "cut": not arrived}
        if not arrived:
            self._lost = now

    def _idle_phase(self, state, nav, now):
        if now - self._lost < LOST_S:       # held, so the game's own steps after a cut-short jump don't flicker it
            return "LOST"
        a = self._after
        if a and nav and not a["cut"] and now - a["t"] < DROP_S:
            return "DROP"
        if state == "COOLDOWN" or (a and nav and self.spool < 0.999):
            return "COOL"
        if not nav:
            return "OFF"
        if self.spool < 0.999:
            return "SPOOL"
        return "CALIB" if self.calib > 0 else "READY"
