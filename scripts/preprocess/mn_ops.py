#!/usr/bin/env python3
import argparse
import glob
import json
import os
import struct
import subprocess
import sys
import tempfile
import zlib

import nibabel as nib
import numpy as np
from scipy import ndimage

DCM2NIIX = os.path.join(os.path.dirname(os.path.abspath(nib.__file__)), "..", "bin", "dcm2niix")


def fit_fov(img, max_mm=256, limit=16_000_000):
    zooms = np.array(img.header.get_zooms()[:3], dtype=float)
    fov = np.array(img.shape[:3]) * zooms
    if np.prod(np.ceil(fov / 64) * 64) <= limit:
        return img, None
    data = np.asarray(img.dataobj, dtype=np.float32)
    head = data > 0.1 * np.percentile(data[data > 0], 99)
    idx = np.argwhere(head)
    margin = np.ceil(5 / zooms).astype(int)
    lo = np.maximum(idx.min(0) - margin, 0)
    hi = np.minimum(idx.max(0) + 1 + margin, img.shape[:3])
    for ax in range(3):
        n = int(max_mm / zooms[ax])
        if hi[ax] - lo[ax] > n:
            if ax == 2:
                lo[ax] = hi[ax] - n
            else:
                c = (lo[ax] + hi[ax]) // 2
                lo[ax], hi[ax] = c - n // 2, c - n // 2 + n
    sl = tuple(slice(int(l), int(h)) for l, h in zip(lo, hi))
    return img.slicer[sl], {"from": list(img.shape[:3]), "lo": lo.tolist(), "hi": hi.tolist()}


def convert(a):
    with tempfile.TemporaryDirectory(dir=a.tmp) as td:
        r = subprocess.run([DCM2NIIX, "-z", "y", "-b", "y", "-ba", "y", "-f", "%s_%d", "-o", td, a.dicom],
                           capture_output=True, text=True)
        outs = sorted(glob.glob(os.path.join(td, "*.nii.gz")))
        if not outs:
            sys.exit(f"dcm2niix produced no NIfTI: {r.stdout[-500:]} {r.stderr[-500:]}")
        best = max(outs, key=lambda p: np.prod(nib.load(p).shape[:3]))
        img = nib.load(best)
        n_vols = img.shape[3] if img.ndim == 4 else 1
        if img.ndim == 4:
            img = img.slicer[..., 0]
        img = nib.as_closest_canonical(img)
        img, crop = fit_fov(img)
        img.set_data_dtype(np.float32 if np.asarray(img.dataobj).dtype.kind == "f" else np.int16)
        nib.save(img, a.out)
        side = best[:-7] + ".json"
        meta = json.load(open(side)) if os.path.exists(side) else {}
        meta["_dcm2niix"] = {"n_outputs": len(outs), "n_volumes": n_vols, "fov_crop": crop,
                             "warnings": [l for l in (r.stdout + r.stderr).splitlines() if "warning" in l.lower()][:10]}
        json.dump(meta, open(a.json, "w"), indent=1)


def finalize(a):
    img, msk = nib.load(a.nii), nib.load(a.mask)
    data = np.asarray(img.dataobj, dtype=np.float32)
    mask = np.asarray(msk.dataobj) > 0
    if data.shape != mask.shape:
        sys.exit(f"mask shape {mask.shape} != image shape {data.shape}")
    zooms = np.array(img.header.get_zooms()[:3], dtype=float)
    idx = np.argwhere(mask)
    lo, hi = idx.min(0), idx.max(0) + 1
    touches = [bool(lo[i] == 0 or hi[i] == data.shape[i]) for i in range(3)]
    brain = (data * mask)[lo[0]:hi[0], lo[1]:hi[1], lo[2]:hi[2]]
    bmask = mask[lo[0]:hi[0], lo[1]:hi[1], lo[2]:hi[2]]
    scale = [a.size / s for s in brain.shape]
    brain = ndimage.zoom(brain, scale, order=a.order)
    bmask = ndimage.zoom(bmask.astype(np.uint8), scale, order=0) > 0
    vals = brain[bmask]
    mean, std = float(vals.mean()), float(vals.std())
    out = (brain - mean) / (std if std > 0 else 1.0)
    rng = np.random.default_rng(a.seed)
    noise = rng.normal(0, 1, size=out.shape).astype(np.float32)
    out[~bmask] = noise[~bmask]
    out = out.astype(np.float32)
    new_zooms = (hi - lo) * zooms / a.size
    aff = np.diag(list(new_zooms) + [1.0])
    o = nib.Nifti1Image(out, aff)
    o.header.set_xyzt_units("mm")
    nib.save(o, a.out)
    qc = {
        "native_shape": list(data.shape), "voxel_mm": [round(z, 3) for z in zooms],
        "orientation": "".join(nib.aff2axcodes(img.affine)),
        "brain_ml": round(float(mask.sum() * zooms.prod() / 1000), 1),
        "bbox_mm": [round(float((hi[i] - lo[i]) * zooms[i]), 1) for i in range(3)],
        "mask_touches_edge": touches,
        "native_brain_mean": round(float(data[mask].mean()), 2), "native_brain_p99": round(float(np.percentile(data[mask], 99)), 2),
        "out_shape": list(out.shape), "out_brain_fraction": round(float(bmask.mean()), 3),
        "out_mean": round(float(out.mean()), 4), "out_std": round(float(out.std()), 4),
        "out_min": round(float(out.min()), 3), "out_max": round(float(out.max()), 3),
        "nan": bool(np.isnan(out).any()), "interp_order": a.order, "seed": a.seed,
    }
    json.dump(qc, open(a.qc, "w"), indent=1)


def png(path, arr):
    h, w = arr.shape
    raw = b"".join(b"\x00" + arr[i].tobytes() for i in range(h))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def montage(a):
    files = [l.strip() for l in open(a.list) if l.strip()]
    tiles = []
    for f in files:
        v = np.asarray(nib.load(f).dataobj, dtype=np.float32)
        c = [s // 2 for s in v.shape]
        sl = [np.rot90(v[c[0], :, :]), np.rot90(v[:, c[1], :]), np.rot90(v[:, :, c[2]])]
        row = np.concatenate([np.clip((s + 2.5) / 6.0, 0, 1) for s in sl], axis=1)
        tiles.append(np.pad(row, 2))
    cols = a.cols
    while len(tiles) % cols:
        tiles.append(np.zeros_like(tiles[0]))
    grid = np.concatenate([np.concatenate(tiles[i:i + cols], axis=1) for i in range(0, len(tiles), cols)], axis=0)
    grid = ndimage.zoom(grid, a.scale, order=0)
    png(a.out, (grid * 255).astype(np.uint8))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("convert")
    c.add_argument("--dicom", required=True); c.add_argument("--out", required=True)
    c.add_argument("--json", required=True); c.add_argument("--tmp", default=None)
    f = sub.add_parser("finalize")
    f.add_argument("--nii", required=True); f.add_argument("--mask", required=True)
    f.add_argument("--out", required=True); f.add_argument("--qc", required=True)
    f.add_argument("--size", type=int, default=64); f.add_argument("--order", type=int, default=0)
    f.add_argument("--seed", type=int, default=0)
    m = sub.add_parser("montage")
    m.add_argument("--list", required=True); m.add_argument("--out", required=True)
    m.add_argument("--cols", type=int, default=4); m.add_argument("--scale", type=int, default=2)
    a = ap.parse_args()
    {"convert": convert, "finalize": finalize, "montage": montage}[a.cmd](a)


if __name__ == "__main__":
    main()
