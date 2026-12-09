#!/usr/bin/env python3
import argparse
import collections
import csv
import datetime as dt
import statistics as st

NP3_ITEMS = ["NP3SPCH", "NP3FACXP", "NP3RIGN", "NP3RIGRU", "NP3RIGLU", "NP3RIGRL", "NP3RIGLL", "NP3FTAPR", "NP3FTAPL",
             "NP3HMOVR", "NP3HMOVL", "NP3PRSPR", "NP3PRSPL", "NP3TTAPR", "NP3TTAPL", "NP3LGAGR", "NP3LGAGL", "NP3RISNG",
             "NP3GAIT", "NP3FRZGT", "NP3PSTBL", "NP3POSTR", "NP3BRADY", "NP3PTRMR", "NP3PTRML", "NP3KTRMR", "NP3KTRML",
             "NP3RTARU", "NP3RTALU", "NP3RTARL", "NP3RTALL", "NP3RTALJ", "NP3RTCON"]
BROKEN_FLAGS = ("coarse_voxels", "18_niftis")


def read(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def month_date(s):
    m, y = s.split("/")
    return dt.date(int(y), int(m), 15)


def years(a, b):
    return (b - a).days / 365.25


def num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def updrs3_total(r):
    t = num(r["NP3TOT"])
    if t is not None and 0 <= t <= 132:
        return t
    vals = [num(r[k]) for k in NP3_ITEMS]
    if all(v is not None and 0 <= v <= 4 for v in vals):
        return sum(vals)
    return None


def off_state(r):
    if r["PDSTATE"] == "OFF":
        return "OFF"
    if r["PDSTATE"] == "" and r["PDTRTMNT"] == "0":
        return "untreated"
    if r["PDSTATE"] == "" and r["PDTRTMNT"] == "" and r["PAG_NAME"] == "NUPDRS3":
        return "pre_dose_legacy"
    return None


def motor_series(rows):
    rank = {"OFF": 0, "untreated": 1, "pre_dose_legacy": 2}
    best = {}
    for r in rows:
        if r["EVENT_ID"].startswith("R"):
            continue
        state = off_state(r)
        total = updrs3_total(r)
        if state is None or total is None:
            continue
        key = (r["PATNO"], r["EVENT_ID"])
        cand = {"date": month_date(r["INFODT"]), "event": r["EVENT_ID"], "score": total, "state": state,
                "hy": num(r["NHY"]) if r["NHY"] not in ("", "101") else None}
        if key not in best or rank[state] < rank[best[key]["state"]]:
            best[key] = cand
    out = collections.defaultdict(list)
    for (p, _), v in best.items():
        out[p].append(v)
    for p in out:
        out[p].sort(key=lambda v: v["date"])
    return out


def moca_series(rows):
    out = collections.defaultdict(dict)
    for r in rows:
        s = num(r["MCATOT"])
        if s is None or r["EVENT_ID"].startswith("R"):
            continue
        out[r["PATNO"]][r["EVENT_ID"]] = {"date": month_date(r["INFODT"]), "event": r["EVENT_ID"], "score": s}
    return {p: sorted(v.values(), key=lambda x: x["date"]) for p, v in out.items()}


def slope(points, t0):
    xs = [years(t0, p["date"]) for p in points]
    ys = [p["score"] for p in points]
    if len(set(xs)) < 2:
        return None
    return st.linear_regression(xs, ys).slope


def nearest(series, when, max_months):
    cands = [p for p in series if abs(years(when, p["date"])) * 12 <= max_months]
    return min(cands, key=lambda p: abs((p["date"] - when).days)) if cands else None


def window(series, start, horizon):
    return [p for p in series if start <= p["date"] and years(start, p["date"]) <= horizon + 1e-9]


def baseline_scans(images, qc):
    usable = {q["image_id"] for q in qc
              if q["status"] in ("ok", "flagged") and not any(b in q.get("flags", "") for b in BROKEN_FLAGS)}
    qpath = {q["image_id"]: q["medicalnet_input"] for q in qc}
    out = {}
    for x in sorted(images, key=lambda x: x["study_date"]):
        if x["research_group"] != "PD" or x["folder"] != "T1w" or x["image_id"] not in usable:
            continue
        out.setdefault(x["PATNO"], {**x, "medicalnet_input": qpath[x["image_id"]]})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--images", default="ppmi_t1_downloaded_images.csv")
    ap.add_argument("--qc", default="qc.csv")
    ap.add_argument("--updrs3", required=True)
    ap.add_argument("--moca", required=True)
    ap.add_argument("--out", default="ppmi_pd_progression_labels.csv")
    ap.add_argument("--horizon", type=float, default=5.0)
    ap.add_argument("--match-months", type=float, default=6.0)
    ap.add_argument("--min-points", type=int, default=3)
    ap.add_argument("--min-years", type=float, default=2.0)
    a = ap.parse_args()

    images, qc = read(a.images), read(a.qc)
    motor, moca = motor_series(read(a.updrs3)), moca_series(read(a.moca))
    scans = baseline_scans(images, qc)
    pd_all = sorted({x["PATNO"] for x in images if x["research_group"] == "PD"}, key=int)

    rows = []
    for p in pd_all:
        rec = {"PATNO": p}
        s = scans.get(p)
        if not s:
            rows.append({**rec, "included": 0, "exclusion": "no usable T1w scan"})
            continue
        scan_date = dt.date.fromisoformat(s["study_date"])
        rec.update({"baseline_image_id": s["image_id"], "baseline_scan_event": s["EVENT_ID"],
                    "baseline_scan_date": s["study_date"], "medicalnet_input": s["medicalnet_input"]})
        b = nearest(motor.get(p, []), scan_date, a.match_months)
        if not b:
            rows.append({**rec, "included": 0, "exclusion": f"no OFF/untreated MDS-UPDRS III within {a.match_months:g} months of scan"})
            continue
        pts = window(motor[p], b["date"], a.horizon)
        span = years(b["date"], pts[-1]["date"])
        rec.update({"updrs3_baseline": b["score"], "updrs3_baseline_event": b["event"], "updrs3_baseline_state": b["state"],
                    "scan_to_updrs3_months": round(years(scan_date, b["date"]) * 12, 1),
                    "updrs3_n_points": len(pts), "updrs3_followup_years": round(span, 2),
                    "updrs3_events": " ".join(f"{q['event']}:{q['score']:g}({q['state'][0]})" for q in pts),
                    "updrs3_last": pts[-1]["score"]})
        hy = [q["hy"] for q in pts if q["hy"] is not None]
        if hy:
            rec.update({"hy_baseline": b["hy"], "hy_max_in_window": max(hy),
                        "hy_reached_3": int(max(hy) >= 3)})
        mb = nearest(moca.get(p, []), scan_date, a.match_months)
        if mb:
            mpts = window(moca[p], mb["date"], a.horizon)
            rec.update({"moca_baseline": mb["score"], "moca_n_points": len(mpts),
                        "moca_followup_years": round(years(mb["date"], mpts[-1]["date"]), 2)})
            if len(mpts) >= a.min_points and years(mb["date"], mpts[-1]["date"]) >= a.min_years:
                rec["moca_slope_per_year"] = round(slope(mpts, mb["date"]), 3)
        if len(pts) < a.min_points or span < a.min_years:
            rows.append({**rec, "included": 0,
                         "exclusion": f"follow-up too short (<{a.min_points} OFF/untreated scores or <{a.min_years:g} years)"})
            continue
        rec["updrs3_slope_per_year"] = round(slope(pts, b["date"]), 3)
        rows.append({**rec, "included": 1, "exclusion": ""})

    inc = [r for r in rows if r["included"]]
    sl = sorted(r["updrs3_slope_per_year"] for r in inc)
    med = st.median(sl)
    t1, t2 = st.quantiles(sl, n=3)
    for r in inc:
        v = r["updrs3_slope_per_year"]
        r["fast_progressor"] = int(v > med)
        r["progression_tertile"] = "slow" if v <= t1 else "fast" if v > t2 else "middle"

    keys = []
    for r in rows:
        keys += [k for k in r if k not in keys]
    order = ["PATNO", "included", "exclusion", "fast_progressor", "progression_tertile", "updrs3_slope_per_year"]
    keys = order + [k for k in keys if k not in order]
    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, keys)
        w.writeheader()
        w.writerows(rows)

    C = collections.Counter
    print(f"PD participants: {len(rows)}; included: {len(inc)}")
    print("excluded:", dict(C(r["exclusion"] for r in rows if not r["included"])))
    print(f"UPDRS-III slope (points/year): median {med:.2f}, tertile cut-offs {t1:.2f} / {t2:.2f}, "
          f"range {sl[0]:.2f} to {sl[-1]:.2f}")
    print("fast_progressor:", dict(C(r["fast_progressor"] for r in inc)),
          " tertiles:", dict(C(r["progression_tertile"] for r in inc)))
    print("baseline scan event:", dict(C(r["baseline_scan_event"] for r in inc).most_common()))
    print("baseline motor state:", dict(C(r["updrs3_baseline_state"] for r in inc)))
    print(f"follow-up: points median {st.median(r['updrs3_n_points'] for r in inc)}, "
          f"years median {st.median(r['updrs3_followup_years'] for r in inc):.1f}")
    print(f"MoCA slope available: {sum('moca_slope_per_year' in r for r in inc)}; "
          f"H&Y reached 3 in window: {sum(r.get('hy_reached_3', 0) for r in inc)}")
    print("wrote", a.out)


if __name__ == "__main__":
    main()
