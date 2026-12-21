"""Serial CPU OCR. Run with Python 3.11 on Linux."""

import argparse
import json
import os
import threading
import unicodedata
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from time import perf_counter

for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[key] = "1"
os.umask(0o077)

import psutil
import pymupdf as pdf

ROOT = Path(__file__).resolve().parent
OCR_MODELS = {
    "det_model_path": str(ROOT / "models" / "ch_PP-OCRv4_det_infer.onnx"),
    "rec_model_path": str(ROOT / "models" / "ch_PP-OCRv4_rec_infer.onnx"),
    "cls_model_path": str(ROOT / "models" / "ch_ppocr_mobile_v2.0_cls_infer.onnx"),
}
PROC = psutil.Process()
MB = 1024**2

BASELINE = os.environ.get("OCR_BASELINE") == "1"
THREADS = (
    1 if BASELINE else max(1, min(3, int(os.environ.get("TAXPEARLS_OCR_THREADS", "2"))))
)


class DocumentRecognizer:
    """Reuse exact normalized crops in one PDF only, never across documents."""

    def __init__(self, recognizer):
        self.rec = recognizer
        self.cache = {}
        self.hits = 0

    def __call__(self, images, return_word_box=False):
        if return_word_box or not isinstance(images, list):
            return self.rec(images, return_word_box)
        import numpy as np

        start = perf_counter()
        # Keep RapidOCR 1.4.4's ordering, batch boundaries and padding width.
        # Even trimming white margins can change a trailing zero in an amount.
        ratios = [img.shape[1] / img.shape[0] for img in images]
        order = np.argsort(ratios)
        batch = self.rec.rec_batch_num
        _, height, width = self.rec.rec_image_shape
        out = [None] * len(images)
        for offset in range(0, len(images), batch):
            ids = order[offset : offset + batch]
            ratio = max(width / height, max(ratios[i] for i in ids))
            pending = {}
            for i in ids:
                crop = self.rec.resize_norm_img(images[i], ratio)
                key = sha256(crop).digest()
                if key in self.cache:
                    out[i] = self.cache[key]
                    self.hits += 1
                elif key in pending:
                    pending[key][1].append(i)
                    self.hits += 1
                else:
                    pending[key] = (crop, [i])
            if not pending:
                continue
            inputs = np.stack([item[0] for item in pending.values()])
            results = self.rec.postprocess_op(self.rec.session(inputs)[0])
            for (key, (_, positions)), result in zip(
                pending.items(), results, strict=True
            ):
                if len(self.cache) < 1024:
                    self.cache[key] = result
                for i in positions:
                    out[i] = result
        return out, perf_counter() - start


@contextmanager
def document_cache(model):
    original = model.text_rec
    try:
        model.text_rec = DocumentRecognizer(original)
        yield
    finally:
        model.text_rec = original


class Reader:
    def __init__(self):
        self.model = None
        self.init_s = 0.0

    def load(self):
        if self.model is None:
            start = perf_counter()
            import cv2
            from rapidocr_onnxruntime import RapidOCR

            cv2.setNumThreads(1)
            self.model = RapidOCR(
                **OCR_MODELS,
                intra_op_num_threads=THREADS,
                inter_op_num_threads=1,
                det_limit_side_len=1600,
                det_limit_type="max",
                det_use_cuda=False,
                rec_use_cuda=False,
                cls_use_cuda=False,
            )
            self.init_s = perf_counter() - start
        return self.model


@contextmanager
def engine():
    with open(ROOT / ".lock", "a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit(f"Cannot lock OCR workspace: {exc}") from exc
        yield Reader()


def native_lines(page, scale):
    # No image bytes in the text dictionary, even for a full-page scan.
    flags = pdf.TEXTFLAGS_DICT & ~(
        pdf.TEXT_PRESERVE_IMAGES | pdf.TEXT_CID_FOR_UNKNOWN_UNICODE
    )
    blocks = page.get_text("dict", flags=flags)["blocks"]
    lines = []
    rect = page.rect
    rotation = page.rotation_matrix
    for block in blocks:
        for line in block.get("lines", []):
            text = "".join(s["text"] for s in line["spans"])
            if not text.strip():
                continue
            if any(
                unicodedata.category(c) in ("Co", "Cs") or c == "\ufffd" for c in text
            ):
                return None, "invalid_text"
            box = (pdf.Rect(line["bbox"]) * rotation) & rect
            if box.is_empty:
                continue
            points = [[p.x, p.y] for p in (box.tl, box.tr, box.br, box.bl)]
            lines.append(
                {
                    "text": text,
                    "box_pt": points,
                    "box_px": [[x * scale, y * scale] for x, y in points],
                    "confidence": None,
                }
            )

    if not lines:
        return (None, "no_text") if page.get_bboxlog() else ([], "empty")
    # A page number or a watermark must not hide a scanned body.
    coverage = (
        sum(
            ((pdf.Rect(i["bbox"]) * rotation) & rect).get_area()
            for i in page.get_image_info()
        )
        / rect.get_area()
    )
    if coverage >= 0.25:
        return None, "large_images"
    if any(t["type"] == 3 or t["opacity"] <= 0 for t in page.get_texttrace()):
        return None, "hidden_text"
    meaningful = sum(c.isalnum() for l in lines for c in l["text"])
    if not meaningful or (coverage > 0.03 and meaningful < 16):
        return None, "sparse_text"
    return lines, "text_layer"


def read_document(doc, reader, force_ocr=False):
    with ExitStack() as stack:
        model = None
        for page in doc:
            start = perf_counter()
            PROC.cpu_percent()
            rect = page.rect
            scale = min(200 / 72, 2000 / max(rect.width, rect.height))
            lines, reason = (None, "forced") if force_ocr else native_lines(page, scale)
            route_s = perf_counter() - start
            init = 0.0
            if lines is None:
                if model is None:
                    if psutil.virtual_memory().available < 900 * MB:
                        raise MemoryError("Less than 900 MiB available")
                    cold = reader.model is None
                    model = reader.load()
                    if cold:
                        init = reader.init_s
                    if not BASELINE:
                        stack.enter_context(document_cache(model))
                data = recognize(page, model)
                for line in data["lines"]:
                    line["box_pt"] = [[x / scale, y / scale] for x, y in line["box_px"]]
                data["route"] = "ocr"
            else:
                bounds = (rect * pdf.Matrix(scale, scale)).irect
                data = {
                    "page": page.number + 1,
                    "route": "native" if lines else "blank",
                    "threads": 0,
                    "reused_crops": 0,
                    "detect_s": None,
                    "recognize_s": None,
                    "size_px": [bounds.width, bounds.height],
                    "scale": scale,
                    "ocr_s": 0.0,
                    "cpu_pct": PROC.cpu_percent(),
                    "peak_mib": round(PROC.memory_info().rss / MB, 1),
                    "available_mib": round(psutil.virtual_memory().available / MB, 1),
                    "lines": lines,
                }
            from fiscal_fields import extract_fields

            data["fields"] = extract_fields(data["lines"])
            data.update(
                reason=reason,
                route_s=round(route_s, 6),
                init_s=round(init, 6),
                total_s=round(perf_counter() - start, 6),
            )
            pdf.TOOLS.store_shrink(100)
            yield data


def recognize(page, model):
    import cv2
    import numpy as np

    stop = threading.Event()
    peak = 0
    available = psutil.virtual_memory().available
    if available < 900 * MB:
        raise MemoryError("Less than 900 MiB available")

    def sample():
        nonlocal peak, available
        while True:
            peak = max(peak, PROC.memory_info().rss)
            available = min(available, psutil.virtual_memory().available)
            if stop.wait(0.025):
                break

    monitor = threading.Thread(target=sample)
    monitor.start()
    PROC.cpu_percent()
    start = perf_counter()
    try:
        rect = page.rect
        scale = min(200 / 72, 2000 / max(rect.width, rect.height))
        pix = page.get_pixmap(
            matrix=pdf.Matrix(scale, scale), alpha=False, colorspace=pdf.csRGB
        )
        image = cv2.cvtColor(
            np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.width, 3),
            cv2.COLOR_RGB2BGR,
        )
        before = perf_counter()
        hits = getattr(model.text_rec, "hits", 0)
        result, timings = model(image, use_cls=False)
        reused = getattr(model.text_rec, "hits", 0) - hits
        end = perf_counter()
        cpu = PROC.cpu_percent()
    finally:
        stop.set()
        monitor.join()
    lines = [
        {"text": t, "box_px": np.asarray(b).tolist(), "confidence": float(c)}
        for b, t, c in (result or [])
    ]
    return {
        "page": page.number + 1,
        "threads": THREADS,
        "reused_crops": reused,
        "detect_s": round(timings[0], 4) if timings else None,
        "recognize_s": round(timings[2], 4) if timings else None,
        "size_px": [pix.width, pix.height],
        "scale": scale,
        "ocr_s": round(end - before, 4),
        "total_s": round(end - start, 4),
        "cpu_pct": cpu,
        "peak_mib": round(peak / MB, 1),
        "available_mib": round(available / MB, 1),
        "lines": lines,
    }


def process(path, model, dest):
    dest.mkdir(parents=True, exist_ok=False)
    with pdf.open(path) as doc:
        if not doc.is_pdf or doc.needs_pass:
            raise ValueError("Expected an unencrypted PDF")
        for data in read_document(
            doc, model, force_ocr=os.environ.get("OCR_FORCE") == "1"
        ):
            (dest / f"{data['page']:04}.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8"
            )
            yield data


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--out", type=Path, help="New result directory")
    args = parser.parse_args()
    with engine() as model:
        for row in process(
            args.pdf, model, args.out or ROOT / "output" / args.pdf.stem
        ):
            print(
                row["page"], row["route"], row["total_s"], len(row["lines"]), flush=True
            )
