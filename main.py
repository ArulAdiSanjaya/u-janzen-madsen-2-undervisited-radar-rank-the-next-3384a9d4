#!/usr/bin/env python3
"""Undervisited Radar: rank the next Roblox breakout.

Reads one snapshot of Roblox game records from /input/<id>.in and writes a
ranked shortlist of at most 10 eligible game ids (visits < 25,000) to
/output/<id>.out, likeliest first to pass 100,000 visits within 30 days.

Approach: a log-linear regression, fitted fresh in this session on the 12
public practice snapshots, predicts each game's log 30-day future visits
from its growth history. The breakout probability is
P(future >= 100,000 - visits) under the residual spread, where the spread
is calibrated leave-one-snapshot-out (each practice week predicted by a
model fitted on the other 11) instead of in-sample, so the probabilities
are honest about unseen weeks. Games are ranked by that probability. The list length adapts to the week's
platform drift, and a strongly negative platform drift (a week where
nothing breaks out) yields an empty list.

What the practice data showed, in order of importance:
  * smooth, sustained exponential growth -- a log-linear slope over the
    days since release, a high R^2 for that fit, and most days rising.
    A single-day spike, or a launch-day jump that goes flat afterwards,
    does not break out;
  * the recent daily level (last day / last 3 days) against the visits
    still needed to reach 100,000;
  * staying power: favorites share and average session length;
  * platform drift measured on the established (>= 25,000 visits) games,
    which separates viral weeks from quiet ones and from weeks where
    nothing breaks out at all.

Deterministic: no randomness, no network, no clock. Pure standard library.
"""

import json
import math
import os
import sys

# --- Fitted model: log(30-day future visits + 1) ---------------------------
# Least-squares fit, re-derived in this session on the 12 public practice
# snapshots (2,325 eligible games; future visits = end-of-30-days total
# minus snapshot total). Features are standardised with MU/SD; BETA holds
# the standardised coefficients, intercept last. SIGMA is the residual
# spread of log(future visits + 1), calibrated leave-one-snapshot-out:
# each of the 12 practice snapshots was predicted by a model fitted on
# the other 11, and SIGMA is the pooled spread of those 2,325
# out-of-sample residuals (0.619474). The in-sample spread (0.611717,
# unbiased n - d denominator) is optimistic because the same games were
# fitted, so the breakout probabilities use the honest out-of-sample
# value instead.
BETA = [
    0.733098, 0.217345, -0.177871, 0.114815, 0.118486, -0.127033,
    0.099487, -0.088959, -0.463012, 0.061725, -0.331909, -0.138116,
    0.074456, 0.08807, 0.519185, -0.047426, 0.14812, -0.471187,
    -0.09965, -0.054835, 0.345521, 0.254458, -0.004296, -1.754048,
    -0.098586, 0.318903, 0.181748, 0.146941, 1.714783, 8.00947,
]
MU = [
    4.712229, 0.015986, 0.104101, 0.052467, 1.387996, 3.572775,
    8.060291, 0.123526, 0.179148, 11.446982, 11.931613, 0.197399,
    1.620731, 0.080358, 4.727516, 0.365721, 0.418048, 0.287014,
    0.007432, 0.010281, 54.454864, 0.007552, 0.013307, 1.848941,
    0.086593, 0.223544, 0.143656, 0.802101, 1.840879,
]
SD = [
    1.546112, 0.100175, 0.576539, 0.029847, 0.767515, 1.581743,
    1.31499, 0.204319, 0.414739, 0.071477, 4.02776, 0.829574,
    2.09033, 0.186426, 1.571009, 0.335637, 0.199061, 0.231251,
    0.177126, 0.296894, 25.211887, 0.061077, 0.044247, 1.899095,
    0.083377, 1.003894, 0.35074, 2.00449, 1.901543,
]
SIGMA = 0.619474

# --- Policy (checked by leave-one-snapshot-out on the 12 practice weeks) ---
P_MIN = 0.12          # only list games with breakout probability >= this
GATE_SLOPE = -0.008   # platform slope below this -> empty list (no-breakout week)
# max list length by platform slope: viral weeks list 10, normal 4, quiet 3
K_BANDS = ((0.018, 10), (0.005, 4), (0.0, 3))

ELIGIBLE_MAX = 25000
BREAKOUT_AT = 100000


def log_slope(values):
    """Least-squares slope of log(v + 1) against the day index."""
    n = len(values)
    if n < 2:
        return 0.0
    xs = list(range(n))
    ys = [math.log(v + 1.0) for v in values]
    mx = sum(xs) / n
    my = sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0.0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def active_segment(game):
    """Daily visits since release, leading zeros (pre-release) dropped."""
    daily = game.get("daily_visits") or []
    days = game.get("days_since_release") or 1
    if days < 1:
        days = 1
    k = min(days, len(daily))
    seg = list(daily[len(daily) - k:]) if k > 0 else []
    i = 0
    while i < len(seg) - 1 and seg[i] == 0:
        i += 1
    return seg[i:]


def platform_slope(games):
    """Log-slope of the established games' total daily visits."""
    est = [g for g in games if (g.get("visits") or 0) >= ELIGIBLE_MAX]
    if not est:
        return 0.0
    n = min(len(g.get("daily_visits") or []) for g in est)
    if n < 2:
        return 0.0
    totals = []
    for i in range(n):
        totals.append(sum((g.get("daily_visits") or [0] * n)[i] for g in est))
    return log_slope(totals)


def median(values):
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return float(s[mid])
    return (s[mid - 1] + s[mid]) / 2.0


def features(game, pslope):
    """29 features, in the exact order the fitted model expects."""
    daily = game.get("daily_visits") or []
    visits = game.get("visits") or 0
    fav_share = (game.get("favorites") or 0) / visits if visits else 0.0
    session = game.get("avg_session_min") or 0.0
    days = game.get("days_since_release") or 1
    if days < 1:
        days = 1

    last3 = sum(daily[-3:]) / 3.0 if daily else 0.0
    last1 = float(daily[-1]) if daily else 0.0
    seg = active_segment(game)
    s_act = log_slope(seg)
    s14 = log_slope(daily)
    s7 = log_slope(daily[-7:])
    med = median([float(v) for v in daily])
    need = max(BREAKOUT_AT - visits, 1)

    # smoothness of the active segment: R^2 of the log-linear fit, share of
    # up days, volatility of log day-to-day changes, late-vs-early slope
    r2 = 0.0
    upfrac = 0.0
    vol = 0.0
    accel = 0.0
    s_last3 = s_act
    if len(seg) >= 4:
        xs = list(range(len(seg)))
        ys = [math.log(v + 1.0) for v in seg]
        mx = sum(xs) / len(xs)
        my = sum(ys) / len(ys)
        den = sum((x - mx) ** 2 for x in xs)
        s = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den if den else 0.0
        ss_res = sum((y - (my + s * (x - mx))) ** 2 for x, y in zip(xs, ys))
        ss_tot = sum((y - my) ** 2 for y in ys)
        r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0
        h = len(seg) // 2
        accel = log_slope(seg[h:]) - log_slope(seg[:h])
        diffs = [seg[i + 1] - seg[i] for i in range(len(seg) - 1)]
        upfrac = sum(1 for d in diffs if d > 0) / len(diffs) if diffs else 0.0
        ld = [math.log(seg[i + 1] + 1.0) - math.log(seg[i] + 1.0)
              for i in range(len(seg) - 1)]
        if ld:
            lm = sum(ld) / len(ld)
            vol = math.sqrt(sum((v - lm) ** 2 for v in ld) / len(ld))
        s_last3 = log_slope(seg[-3:])

    if len(seg) >= 6:
        early = sum(seg[:3]) / 3.0
        late = sum(seg[-3:]) / 3.0
    elif seg:
        early = late = sum(seg) / len(seg)
    else:
        early = late = 0.0

    log_last3 = math.log(last3 + 1.0)
    f = [
        log_last3,                                          # 0
        s_act,                                              # 1
        s_act * log_last3,                                  # 2
        min(fav_share, 0.3),                                # 3
        min(session, 40.0) / 10.0,                          # 4
        math.log(days),                                     # 5
        math.log(visits + 1.0),                            # 6
        s14,                                                # 7
        s7,                                                 # 8
        math.log(need),                                     # 9
        float(len(seg)),                                    # 10
        math.log(max(late, 0.01) / max(early, 0.01)),       # 11
        math.log(max(max(daily) if daily else 1, 1) / max(med, 1.0)),  # 12
        pslope * 10.0,                                      # 13
        math.log(last1 + 1.0),                              # 14
        r2,                                                 # 15
        upfrac,                                             # 16
        vol,                                                # 17
        accel,                                              # 18
        s_last3,                                            # 19
    ]
    # interactions (fitted together with the base features)
    f += [
        f[10] * f[0],    # 20 n_active * log last3
        f[1] * f[15],    # 21 s_act * r2
        f[1] * f[16],    # 22 s_act * upfrac
        f[0] * f[15],    # 23 log last3 * r2
        f[3] * f[4],     # 24 fav * sess
        f[1] * f[10],    # 25 s_act * n_active
        1.0 if f[10] <= 5 else 0.0,  # 26 short-history flag
        (1.0 if f[10] <= 5 else 0.0) * f[0],  # 27 short * log last3
        f[14] * f[15],   # 28 log last1 * r2
    ]
    return f


def breakout_probability(feat, need):
    """P(log future visits >= log need) under the fitted residual spread."""
    z = BETA[-1]
    for b, m, s, x in zip(BETA[:-1], MU, SD, feat):
        z += b * (x - m) / s
    return 0.5 * (1.0 + math.erf((z - math.log(need)) / (SIGMA * math.sqrt(2.0))))


def rank(snapshot):
    games = snapshot.get("games") or []
    pslope = platform_slope(games)
    if pslope < GATE_SLOPE:
        return []
    scored = []
    for game in games:
        visits = game.get("visits") or 0
        if visits >= ELIGIBLE_MAX:
            continue
        gid = game.get("id")
        if not isinstance(gid, str):
            continue
        need = max(BREAKOUT_AT - visits, 1)
        p = breakout_probability(features(game, pslope), need)
        if p >= P_MIN:
            scored.append((-p, gid))
    scored.sort()
    k = 10
    for thr, kk in K_BANDS:
        if pslope >= thr:
            k = kk
            break
    # one entry per game id: a repeated pick is a failing answer, so if a
    # snapshot ever listed the same id twice, keep only its best rank and
    # fill the list from the next distinct games
    seen = set()
    picks = []
    for _, gid in scored:
        if gid in seen:
            continue
        seen.add(gid)
        picks.append(gid)
        if len(picks) == k:
            break
    return picks


def find_paths():
    """Locate the single input file and its output path."""
    if len(sys.argv) >= 3:
        return sys.argv[1], sys.argv[2]
    in_dir = os.environ.get("MAKEFUN_INPUT_DIR", "/input")
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    candidates = []
    for base in (in_dir, "input", "."):
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            if name.endswith(".in"):
                candidates.append(os.path.join(base, name))
        if candidates:
            break
    if not candidates:
        raise FileNotFoundError("no .in input file found")
    in_path = candidates[0]
    stem = os.path.splitext(os.path.basename(in_path))[0]
    out_path = os.path.join(out_dir, stem + ".out")
    if len(sys.argv) == 2:
        out_path = sys.argv[1]
    return in_path, out_path


def main():
    try:
        in_path, out_path = find_paths()
        with open(in_path, "r", encoding="utf-8") as fh:
            snapshot = json.load(fh)
        picks = rank(snapshot)
    except Exception:
        picks = []
        try:
            _, out_path = find_paths()
        except Exception:
            return 0
    try:
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ranked": picks}))
    except OSError:
        # last resort: write next to the input file
        try:
            alt = os.path.splitext(in_path)[0] + ".out"
            with open(alt, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"ranked": picks}))
        except OSError:
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
