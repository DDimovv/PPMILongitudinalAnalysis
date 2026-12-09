#!/usr/bin/env python3
import argparse
import glob
import json
import os
import random
import sys
import time

import nibabel as nib
import numpy as np
import torch
import torch.nn as nn


def load_backbone(code_dir, weights, size):
    sys.path.insert(0, code_dir)
    import resnet
    ck = torch.load(weights, map_location="cpu", weights_only=True)
    sd = {k.removeprefix("module."): v for k, v in ck.get("state_dict", ck).items()}
    shortcut = "B" if any("downsample" in k for k in sd) else "A"
    m = resnet.resnet10(sample_input_D=size, sample_input_H=size, sample_input_W=size,
                        num_seg_classes=2, shortcut_type=shortcut, no_cuda=True)
    m.conv_seg = nn.Identity()
    backbone = {k: v for k, v in sd.items() if not k.startswith("conv_seg")}
    res = m.load_state_dict(backbone, strict=False)
    own = [k for k in m.state_dict() if not k.startswith("conv_seg")]
    loaded = [k for k in own if k in backbone and backbone[k].shape == m.state_dict()[k].shape]
    return m, {"shortcut": shortcut, "checkpoint_keys": len(sd), "backbone_tensors": len(own),
               "loaded": len(loaded), "missing": res.missing_keys, "unexpected": res.unexpected_keys}


class Classifier(nn.Module):
    def __init__(self, backbone, n_classes=2):
        super().__init__()
        self.backbone = backbone
        self.pool = nn.AdaptiveAvgPool3d(1)
        self.fc = nn.Linear(512, n_classes)

    def features(self, x):
        return self.pool(self.backbone(x)).flatten(1)

    def forward(self, x):
        return self.fc(self.features(x))


def pick(root, n, seed):
    qcs = sorted(glob.glob(os.path.join(root, "*", "*", "*", "I*", "qc.json")))
    qcs = [q for q in qcs if os.path.exists(os.path.join(os.path.dirname(q), "medicalnet_64.nii.gz"))]
    random.Random(seed).shuffle(qcs)
    return [os.path.dirname(q) for q in qcs[:n]], len(qcs)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="derivatives/medicalnet")
    ap.add_argument("--code", default="models/medicalnet")
    ap.add_argument("--weights", default="models/medicalnet/resnet_10_23dataset.pth")
    ap.add_argument("--n", type=int, default=8)
    ap.add_argument("--size", type=int, default=64)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    torch.set_num_threads(a.threads)
    torch.manual_seed(a.seed)

    dirs, available = pick(a.root, a.n, a.seed)
    print(f"torch {torch.__version__}; preprocessed scans available: {available}; testing {len(dirs)}")
    xs, names = [], []
    for d in dirs:
        img = nib.load(os.path.join(d, "medicalnet_64.nii.gz"))
        v = np.asarray(img.dataobj)
        q = json.load(open(os.path.join(d, "qc.json")))
        meta = json.load(open(os.path.join(d, "t1_native.json")))
        rel = os.path.relpath(d, a.root)
        names.append(rel)
        print(f"  {rel}  {meta.get('Manufacturer', '?')} {meta.get('ManufacturersModelName', '?')}  "
              f"shape={v.shape} dtype={v.dtype} mean={v.mean():.3f} std={v.std():.3f} "
              f"brain_frac={q['out_brain_fraction']} nan={bool(np.isnan(v).any())}")
        assert v.shape == (a.size,) * 3 and v.dtype == np.float32 and not np.isnan(v).any()
        xs.append(torch.from_numpy(v)[None])
    x = torch.stack(xs)
    print(f"batch tensor {tuple(x.shape)} {x.dtype}")

    backbone, info = load_backbone(os.path.abspath(a.code), a.weights, a.size)
    print(f"weights: {info}")
    assert not info["missing"] and info["loaded"] == info["backbone_tensors"]
    model = Classifier(backbone).eval()

    with torch.no_grad():
        t0 = time.time()
        fmap = backbone(x)
        feats = model.pool(fmap).flatten(1)
        logits = model.fc(feats)
        dt = time.time() - t0
    print(f"feature map {tuple(fmap.shape)}; pooled features {tuple(feats.shape)}; logits {tuple(logits.shape)}; "
          f"forward {dt:.2f}s for {len(xs)} scans on CPU")
    print(f"features: nan={bool(torch.isnan(feats).any())} min={feats.min():.4f} max={feats.max():.4f} "
          f"mean={feats.mean():.4f} active_channels={(feats > 0).float().mean():.2f}")
    fn = nn.functional.normalize(feats, dim=1)
    cos = (fn @ fn.T)[~torch.eye(len(xs), dtype=bool)]
    print(f"pairwise cosine between scans: min={cos.min():.3f} mean={cos.mean():.3f} max={cos.max():.3f}")

    model.train()
    opt = torch.optim.SGD(model.parameters(), lr=1e-3)
    y = torch.tensor([i % 2 for i in range(len(xs))])
    loss = nn.functional.cross_entropy(model(x), y)
    opt.zero_grad()
    loss.backward()
    g = sum(p.grad.abs().sum().item() for p in model.parameters() if p.grad is not None)
    bad = [n for n, p in model.named_parameters() if p.grad is not None and not torch.isfinite(p.grad).all()]
    opt.step()
    print(f"training step: loss={loss.item():.4f} grad_abs_sum={g:.3f} non_finite_grads={len(bad)}")
    print("RESULT: OK")


if __name__ == "__main__":
    main()
