"""Landing grades: S A B C D, or DMG when the touchdown cost hull. Beta, first bands (2026-12-24).

One place for the rule, used by the MFD's landing message (landings.py) and the logbook (blackbox.logbook), so
both always say the same. Grades are worked out when shown, never stored: changing a band here regrades every
landing in the log, old ones included.

    grade(sink, drift, bounces, hull_lost) -> {"g": "B", "n": 2, "why": ["drift 4.7 m/s"], "rules": 1}

sink      m/s at touchdown, positive (after a bounce: the hardest touch, as both measure it)
drift     m/s sideways at touchdown
bounces   touches before the final one
hull_lost hull fraction lost from just before the first touch to the end of the landing (0.11 = 11 %)
"""
RULES = 1
LETTERS = "SABCD"
SINK_BANDS = ((0.5, "S"), (1.5, "A"), (3.0, "B"), (6.0, "C"))   # m/s, up to and including; above the last: D
DRIFT_STEPS = (2.0, 5.0)                                         # each one passed costs a letter
DMG_HULL = 0.005                                                 # hull lost on touchdown: DMG instead of a letter


def grade(sink, drift=0.0, bounces=0, hull_lost=0.0):
    if sink is None:
        return None
    sink, drift, bounces = max(0.0, float(sink)), max(0.0, float(drift or 0.0)), max(0, int(bounces or 0))
    if (hull_lost or 0.0) >= DMG_HULL:
        return {"g": "DMG", "n": len(LETTERS), "why": [f"hull -{round(hull_lost * 100)} %"], "rules": RULES}
    n = next((LETTERS.index(g) for top, g in SINK_BANDS if sink <= top), len(LETTERS) - 1)
    why = []
    steps = sum(drift > d for d in DRIFT_STEPS)
    if steps:
        why.append(f"drift {drift:.1f} m/s")
    if bounces:
        why.append(f"{bounces} bounce{'s' if bounces > 1 else ''}")
    n = min(len(LETTERS) - 1, n + steps + bounces)
    return {"g": LETTERS[n], "n": n, "why": why, "rules": RULES}
