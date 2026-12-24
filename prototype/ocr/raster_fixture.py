import cv2
import numpy as np

from main import pdf


def raster(p, mode):
    """Build an image-only PDF page: scan (PNG), fax (JPEG), low (low-DPI blur), skew."""
    scale = 3 if mode in ("scan", "skew") else 2
    pix = p.get_pixmap(matrix=pdf.Matrix(scale, scale), colorspace=pdf.csGRAY)
    doc = pdf.open()
    page = doc.new_page(width=p.rect.width + 22, height=p.rect.height + 18)
    stream = None
    if mode == "low":
        img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width)
        img = cv2.GaussianBlur(img, (0, 0), 1.1)
        stream = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 45])[1].tobytes()
    elif mode == "skew":
        img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width)
        matrix = cv2.getRotationMatrix2D((pix.width / 2, pix.height / 2), 1.5, 1.0)
        img = cv2.warpAffine(img, matrix, (pix.width, pix.height), borderValue=255)
        stream = cv2.imencode(".png", img)[1].tobytes()
    elif mode == "scan":
        stream = pix.tobytes("png")
    if stream is None:
        stream = pix.tobytes("jpeg", jpg_quality=78)
    page.insert_image(p.rect + (12, 7, 12, 7), stream=stream)
    return doc
