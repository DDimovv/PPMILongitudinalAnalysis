#!/usr/bin/env python3
import argparse
import concurrent.futures as cf
import csv
import json
import os
import random
import subprocess
import sys
import threading
import time

LOG_LOCK = threading.Lock()


def log(msg):
    with LOG_LOCK:
        print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def sing(sif, *cmd, env=None):
    args = ["singularity", "exec"]
    for k, v in (env or {}).items():
        args += ["--env", f"{k}={v}"]
    r = subprocess.run(args + [sif, *cmd], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} failed: {(r.stderr or r.stdout)[-800:]}")
    return r


def process(row, a):
    rel = row["target_dir"].split("/data/", 1)[1]
    src = os.path.join(a.data, rel)
    out = os.path.join(a.out, rel)
    done = os.path.join(out, "qc.json")
    if os.path.exists(done):
        return {"image_id": row["image_id"], "status": "skipped", "out": out}
    t0 = time.time()
    tmp = os.path.join(a.out, "_tmp", "I" + row["image_id"])
    os.makedirs(tmp, exist_ok=True)
    pyenv = {"PYTHONPATH": a.pylibs}
    try:
        native = os.path.join(tmp, "t1_native.nii.gz")
        sing(a.py_sif, "python3", a.ops, "convert", "--dicom", src, "--out", native,
             "--json", os.path.join(tmp, "t1_native.json"), "--tmp", tmp, env=pyenv)
        sing(a.strip_sif, "mri_synthstrip", "-i", native, "-m", os.path.join(tmp, "brain_mask.nii.gz"),
             "-t", str(a.threads))
        sing(a.py_sif, "python3", a.ops, "finalize", "--nii", native, "--mask", os.path.join(tmp, "brain_mask.nii.gz"),
             "--out", os.path.join(tmp, "medicalnet_64.nii.gz"), "--qc", os.path.join(tmp, "qc.json"),
             "--size", str(a.size), "--order", str(a.order), "--seed", row["image_id"], env=pyenv)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        if os.path.isdir(out):
            for f in os.listdir(tmp):
                os.replace(os.path.join(tmp, f), os.path.join(out, f))
            os.rmdir(tmp)
        else:
            os.replace(tmp, out)
        log(f"done    I{row['image_id']}  {time.time() - t0:.0f}s")
        return {"image_id": row["image_id"], "status": "done", "out": out}
    except Exception as e:
        log(f"FAILED  I{row['image_id']}: {e}")
        return {"image_id": row["image_id"], "status": "failed", "error": str(e)[:500], "out": out}


def flags(q, meta):
    f = []
    if q["nan"]:
        f.append("nan")
    if not 900 <= q["brain_ml"] <= 2100:
        f.append(f"brain_volume_{q['brain_ml']:.0f}ml")
    if any(q["mask_touches_edge"]):
        f.append("brain_touches_fov_edge")
    if max(q["voxel_mm"]) > 1.6:
        f.append(f"coarse_voxels_{max(q['voxel_mm'])}mm")
    if min(q["bbox_mm"]) < 100 or max(q["bbox_mm"]) > 220:
        f.append("odd_brain_extent")
    d = meta.get("_dcm2niix", {})
    if d.get("n_volumes", 1) > 1:
        f.append(f"{d['n_volumes']}_volumes")
    if d.get("n_outputs", 1) > 1:
        f.append(f"{d['n_outputs']}_niftis")
    return f


def note(meta):
    return "fov_cropped_to_head" if meta.get("_dcm2niix", {}).get("fov_crop") else ""


def summarise(rows, a):
    recs = []
    for r in rows:
        out = os.path.join(a.out, r["target_dir"].split("/data/", 1)[1])
        qp = os.path.join(out, "qc.json")
        rec = {"PATNO": r["PATNO"], "EVENT_ID": r["EVENT_ID"], "image_id": "I" + r["image_id"],
               "folder": "T1w" if r["is_primary"] in ("1", "True") else "T1w_extra", "description": r["description"]}
        if not os.path.exists(qp):
            recs.append({**rec, "status": "missing"})
            continue
        q = json.load(open(qp))
        meta = json.load(open(os.path.join(out, "t1_native.json")))
        fl = flags(q, meta)
        recs.append({**rec, "status": "flagged" if fl else "ok", "flags": ";".join(fl), "note": note(meta),
                     "manufacturer": meta.get("Manufacturer", ""), "model": meta.get("ManufacturersModelName", ""),
                     "native_shape": "x".join(map(str, q["native_shape"])), "voxel_mm": "x".join(map(str, q["voxel_mm"])),
                     "brain_ml": q["brain_ml"], "bbox_mm": "x".join(map(str, q["bbox_mm"])),
                     "out_brain_fraction": q["out_brain_fraction"], "out_mean": q["out_mean"], "out_std": q["out_std"],
                     "medicalnet_input": os.path.join(out, "medicalnet_64.nii.gz")})
    keys = []
    for r in recs:
        keys += [k for k in r if k not in keys]
    with open(os.path.join(a.out, "qc.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, keys)
        w.writeheader()
        w.writerows(recs)
    return recs


def montages(recs, a):
    mdir = os.path.join(a.out, "montages")
    os.makedirs(mdir, exist_ok=True)
    done = [r for r in recs if r["status"] in ("ok", "flagged")]
    random.Random(0).shuffle(done)
    sets = {"random_sample": [r for r in done if r["status"] == "ok"][:24],
            "flagged": [r for r in done if r["status"] == "flagged"][:24]}
    for name, rs in sets.items():
        if not rs:
            continue
        lst = os.path.join(mdir, name + ".txt")
        with open(lst, "w") as f:
            f.write("\n".join(r["medicalnet_input"] for r in rs) + "\n")
        sing(a.py_sif, "python3", a.ops, "montage", "--list", lst, "--out", os.path.join(mdir, name + ".png"),
             env={"PYTHONPATH": a.pylibs})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", default="data/manifest.csv")
    ap.add_argument("--data", default="data")
    ap.add_argument("--out", default="derivatives/medicalnet")
    ap.add_argument("--py-sif", default="containers/py312.sif")
    ap.add_argument("--strip-sif", default="containers/synthstrip.sif")
    ap.add_argument("--pylibs", default="containers/pylibs")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--size", type=int, default=64)
    ap.add_argument("--order", type=int, default=0)
    ap.add_argument("--patno", default="")
    ap.add_argument("--primary-only", action="store_true")
    a = ap.parse_args()
    for k in ("data", "out", "py_sif", "strip_sif", "pylibs"):
        setattr(a, k, os.path.abspath(getattr(a, k)))
    a.ops = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mn_ops.py")
    os.makedirs(a.out, exist_ok=True)

    rows = list(csv.DictReader(open(a.manifest)))
    if a.patno:
        keep = set(a.patno.split(","))
        rows = [r for r in rows if r["PATNO"] in keep]
    if a.primary_only:
        rows = [r for r in rows if r["is_primary"] in ("1", "True")]
    log(f"{len(rows)} images, workers={a.workers}, synthstrip threads={a.threads}, out={a.out}")
    with cf.ThreadPoolExecutor(a.workers) as ex:
        results = list(ex.map(lambda r: process(r, a), rows))
    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    log(f"run summary {counts}")
    with open(os.path.join(a.out, "failures.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, ["image_id", "status", "error", "out"], extrasaction="ignore")
        w.writeheader()
        w.writerows(r for r in results if r["status"] == "failed")
    recs = summarise(rows, a)
    qc_counts = {}
    for r in recs:
        qc_counts[r["status"]] = qc_counts.get(r["status"], 0) + 1
    log(f"qc summary {qc_counts}")
    montages(recs, a)
    sys.exit(1 if counts.get("failed") else 0)


if __name__ == "__main__":
    main()
