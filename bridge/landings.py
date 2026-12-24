"""Landings: measures each touchdown while you fly, for the MFD's landing message and card.

Works without the black box: the last KEEP landings are held in memory and are gone when the app quits.
Measured here; the grade comes from grades.py (the same rule as the logbook). No I/O and no clock of its own: feed it frames with a time.

What counts as a landing worth telling about: you're the pilot, and the flight before it covered at least
REPOSITION_M or a quantum jump (shuffling around a hangar doesn't count). When a flight starts and ends is the
flight timer's decision (timers.py), so both always agree.

    watch = LandingWatch()
    changed = watch.update(frame, now, flight_event)   # flight_event: what FlightTimer.update() returned
    watch.state(now)                                   # {"items": [newest first]}
"""
import math
from collections import deque

import grades

KEEP = 10                  # landings held
REPOSITION_M = 1000.0      # shorter flights (outside quantum) are repositioning
SINK_S = 0.5               # sink at touchdown = mean over this long before the ground flag
PEAK_BEFORE_S, PEAK_AFTER_S = 1.0, 0.25     # hardest moment: from this long before to this long after
TRACE_S = 15.0             # kept for the card's curve...
TRACE_STEP_S = 0.2         # ...one point per this long
SETTLED_S = 10.0           # back in the air this long after touching: that was a touch-and-go, the next one is its own
PARKED_MAX_M = 100.0       # a parked ship reading more than this: a radar dropout, no elevation from it
GAP_S = 1.0                # a longer gap between frames isn't flown distance


def _num(v):
    try:
        v = float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) and abs(v) < 1e30 else 0.0


def _reading(d, key):
    v = d.get(key)
    return None if v is None or _num(v) != float(v) else float(v)


class LandingWatch:
    def __init__(self):
        self.items = deque(maxlen=KEEP)      # newest first
        self._n = 0
        self._new_flight()
        self._buf = deque()                  # (t, V/S, sideways, landed)
        self._landed = None
        self._last = None
        self._ship = None

    def _new_flight(self):
        self._dist, self._jumped, self._open, self._touches = 0.0, False, None, []
        self._hull_before = self._hull_min = None

    def update(self, frame, now, flight_event=None):
        """Feed every frame. True when the list changed."""
        state = ((frame or {}).get("vehicle") or {}).get("state")
        changed = False
        if flight_event in ("landing", "end"):
            changed = self._close(state, frame, now, flight_event == "landing")
        if not state:
            self._landed = self._last = None
            self._buf.clear()
            return changed
        fl = state.get("flight") or {}
        inst = fl.get("instruments") or {}
        landed = bool((fl.get("state") or {}).get("is_landed"))
        vs, speed = _num(inst.get("vertical_speed_indicator")), _num(inst.get("speed"))
        ship = state.get("name") or state.get("class_name") or "?"
        if ship != self._ship:                                   # another ship: nothing carries over
            self._ship, self._landed, self._last = ship, None, None
            self._buf.clear()
            self._new_flight()
        dt = 0.0 if self._last is None else min(GAP_S, max(0.0, now - self._last))
        self._last = now
        if str((state.get("quantum_travel") or {}).get("state") or "").endswith("TRAVELING"):
            self._jumped = True
        elif not landed:
            self._dist += speed * dt
        hull = _reading(state, "health")
        if self._open and hull is not None:
            self._hull_min = hull if self._hull_min is None else min(self._hull_min, hull)
        elif not landed and hull is not None:
            self._hull_before = hull                             # the last reading in the air before a touch
        self._buf.append((now, vs, math.sqrt(max(0.0, speed * speed - vs * vs)), landed))
        while self._buf and now - self._buf[0][0] > TRACE_S + 5:
            self._buf.popleft()

        if landed and self._landed is False and self._counts(frame):
            changed = self._touch(state, frame, now) or changed
        elif self._open and self._touches and now - self._touches[-1]["t"] <= PEAK_AFTER_S:
            self._touches[-1]["peak"] = max(self._touches[-1]["peak"], -vs)
        elif self._open and now - self._touches[-1]["t"] > SETTLED_S:
            self._fill()
            self._open.update(final=True, _t=now)
            self._open, self._touches = None, []
            changed = True
        self._landed = landed
        return changed

    def _counts(self, frame):
        role = str((((frame.get("actor") or {}).get("state")) or {}).get("crew_role") or "")
        return not role.endswith(("GUNNER", "CREW")) and (self._jumped or self._dist >= REPOSITION_M)

    def _touch(self, state, frame, now):
        """The ground flag came on. The first touch opens the landing; after a bounce the same one goes on."""
        air = [r for r in self._buf if not r[3]]
        near = [r for r in air if now - r[0] <= SINK_S] or air[-1:]
        if not near:
            return False
        self._touches.append({
            "t": now, "sink": max(0.0, -sum(r[1] for r in near) / len(near)), "drift": sum(r[2] for r in near) / len(near),
            "peak": max(0.0, *(-r[1] for r in self._buf if now - r[0] <= PEAK_BEFORE_S))})
        if self._open is None:
            self._n += 1
            t0 = now
            trace, last = [], None
            for t, vs, side, _ in air:
                if t0 - t <= TRACE_S and (last is None or t - last >= TRACE_STEP_S or t0 - t < SINK_S):
                    trace.append([round(t - t0, 2), round(max(-20.0, -vs), 2), round(side, 2)])
                    last = t
            self._open = {"id": self._n, "ship": state.get("name") or state.get("class_name") or "", "final": False,
                          "place": self._place(frame), "elev_m": None, "trace": trace, "_t": now}
            self.items.appendleft(self._open)
        self._fill()
        return True

    def _fill(self):
        worst = max(self._touches, key=lambda x: x["sink"])      # the hardest touch counts, not the soft one after a bounce
        lost = (max(0.0, self._hull_before - self._hull_min)
                if self._hull_before is not None and self._hull_min is not None else 0.0)
        self._open.update(sink=round(worst["sink"], 2), drift=round(worst["drift"], 2),
                          peak=round(max(x["peak"] for x in self._touches), 2), bounces=len(self._touches) - 1,
                          hull_lost=round(lost, 4))
        g = grades.grade(worst["sink"], worst["drift"], len(self._touches) - 1, lost)
        self._open.update(grade=g["g"], why=g["why"])

    def _close(self, state, frame, now, on_ground):
        """The flight timer called it: down for good (or the flight ended some other way)."""
        done = self._open
        if done:
            self._fill()
            inst = ((state or {}).get("flight") or {}).get("instruments") or {}
            alt, radar = _reading(inst, "altitude"), _reading(inst, "radar_altitude")
            if on_ground and alt is not None and radar is not None and radar < PARKED_MAX_M and _num(inst.get("speed")) < 0.5:
                done["elev_m"] = round(alt - radar, 1)           # at rest the radar reads the ship's own height
            done["final"] = True
            done["_t"] = now
        self._new_flight()
        return bool(done)

    @staticmethod
    def _place(frame):
        loc = ((((frame or {}).get("actor") or {}).get("state")) or {}).get("location") or {}
        names = [h.get("display_name") for h in loc.get("hierarchy") or [] if isinstance(h, dict) and h.get("display_name")]
        return names[-1] if names else None

    def state(self, now):
        """For the pages. age: seconds since the last change (contact, then final)."""
        return {"items": [{**{k: v for k, v in x.items() if not k.startswith("_")}, "age": round(max(0.0, now - x["_t"]), 1)}
                          for x in self.items]}
