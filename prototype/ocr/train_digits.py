"""Offline CPU training only. No access to PDF samples or labels."""

import random as r

import cv2
import numpy as np
import pymupdf as pdf
import torch
from torch import nn

from digits import ALPHABET, normalize

r.seed(86051)
torch.manual_seed(86051)
torch.set_num_threads(5)
cv2.setNumThreads(1)


def glyphs(font, size, offset):
    f = pdf.Font(font)
    d = pdf.open()
    p = d.new_page(width=600, height=44)
    for i, c in enumerate(ALPHABET):
        p.insert_text((i * 36 + 2 + offset, 33), c, fontsize=size, fontname=font)
    pix = p.get_pixmap(colorspace=pdf.csGRAY)
    g = 255 - np.frombuffer(pix.samples, np.uint8).reshape(44, 600)
    return {
        c: (g[:, i * 36 + 1 : i * 36 + 34], f.text_length(c, fontsize=size))
        for i, c in enumerate(ALPHABET)
    }


def phases(f, s):
    return [glyphs(f, s, i / 4) for i in range(4)]


hard = [
    phases(f, s)
    for f in ["helv", "helv", "tiro"]
    for s in [13, 13.333, 13.6, 14, 15, 16]
]
fonts = [
    phases(f, s)
    for f in ["helv", "helv", "helv", "tiro", "cour", "hebo"]
    for s in range(13, 29)
]


def example():
    a = r.randrange(10 ** r.randint(1, 7))
    text = (
        (f"{a:,}" if r.random() < 0.65 else str(a))
        + "."
        + r.choice(["00"] + [f"{r.randrange(100):02}" for _ in range(5)])
    )
    text = r.choice([text] * 5 + ["-" + text, "(" + text + ")"])
    if r.random() < 0.35:
        text = "".join(r.choices("0123456789", k=r.randint(3, 11)))
    dense = r.random() < 0.43
    font = r.choice(hard if dense else fonts)
    g = np.zeros((44, 320), np.uint8)
    x = r.uniform(12, 16)
    for c in text:
        pos = round(x * 4)
        patch, step = font[pos % 4][c]
        section = g[:, pos // 4 : pos // 4 + 33]
        np.maximum(section, patch, out=section)
        x += step
    g = g[:, : int(x) + 14]
    sigma = r.uniform(1.65, 2.22) if dense else r.uniform(0.15, 2.25)
    g = cv2.GaussianBlur(g, (0, 0), sigma)
    if dense:
        mat = cv2.getRotationMatrix2D((g.shape[1] / 2, 22), r.uniform(-5, 5), 1)
        g = cv2.warpAffine(g, mat, g.shape[::-1])
    if r.random() < 0.6:
        g = cv2.imdecode(cv2.imencode(".jpg", 255 - g, [1, r.randint(78, 99)])[1], 0)
        g = 255 - g
    if dense:
        g = cv2.warpAffine(
            g, cv2.invertAffineTransform(mat), g.shape[::-1], flags=cv2.INTER_CUBIC
        )
        g = cv2.resize(g, None, fx=1.43, fy=1.43)
        k = r.uniform(0, 1.9)
        g = cv2.addWeighted(g, 1 + k, cv2.GaussianBlur(g, (0, 0), 2), -k, 0)
    else:
        g = cv2.resize(g, None, fx=r.uniform(0.94, 1.1), fy=1)
    return normalize(255 - g), [ALPHABET.index(c) for c in text]


layers = []
for a, b, pool in [(1, 16, (2, 2)), (16, 32, (2, 2)), (32, 48, (2, 1)), (48, 64, None)]:
    layers.extend(
        [nn.Conv2d(a, b, 3, padding=1, bias=False), nn.BatchNorm2d(b), nn.ReLU()]
    )
    if pool:
        layers.append(nn.MaxPool2d(pool))
layers.extend(
    [
        nn.Conv2d(64, 80, (3, 3), padding=(0, 1)),
        nn.BatchNorm2d(80),
        nn.ReLU(),
        nn.Conv2d(80, len(ALPHABET), 1),
    ]
)


class Model(nn.Sequential):
    def forward(self, x):
        return super().forward(x).squeeze(2).transpose(1, 2)


net = Model(*layers).to(memory_format=torch.channels_last)
opt = torch.optim.AdamW(net.parameters(), lr=0.003)
lossfn = nn.CTCLoss(zero_infinity=True)
for i in range(3000):
    if i in (1900, 2650):
        opt.param_groups[0]["lr"] *= 0.3
    imgs, labels = zip(*(example() for _ in range(48)))
    x = torch.from_numpy(np.stack(imgs)).float()[:, None] / 255
    y = net(x).log_softmax(2).transpose(0, 1)
    lengths = [min(48, 4 + int(np.nonzero(im > 60)[1].max()) // 4) for im in imgs]
    loss = lossfn(
        y,
        torch.tensor([c for row in labels for c in row]),
        lengths,
        list(map(len, labels)),
    )
    opt.zero_grad()
    loss.backward()
    opt.step()
    if i % 100 == 0 or i == 2999:
        ok = sum(
            [v for v in torch.unique_consecutive(row[:length]).tolist() if v] == label
            for row, label, length in zip(y.argmax(2).T, labels, lengths)
        )
        print(i, float(loss.detach()), ok)
    if i in (599, 1599, 2599, 2999):
        torch.onnx.export(
            net.eval(),
            x[:2],
            "models/digits.onnx",
            input_names=["image"],
            dynamic_axes={"image": {0: "batch"}},
            opset_version=17,
            dynamo=False,
        )
        net.train()
