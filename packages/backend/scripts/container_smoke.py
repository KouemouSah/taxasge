"""Smoke test run INSIDE the built backend image (CI job `backend-image-smoke`).

Proves the runtime stage still has what PDF generation and OCR need, so the
Dockerfile can install with --no-install-recommends (trivy DS-0029) without a
silent production regression. Stdlib + the image's own dependencies only.

Exit code 0 = OK, 1 = a check failed (message on stderr).
"""
import io
import shutil
import subprocess
import sys
from pathlib import Path

# Run as `python scripts/container_smoke.py`: sys.path[0] is scripts/, so make
# the backend root (where the `app` package lives) importable explicitly.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'OK  ' if ok else 'FAIL'} {name}{(' - ' + detail) if detail else ''}")
    if not ok:
        FAILURES.append(name)


def tesseract_languages() -> None:
    out = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=30)
    langs = set((out.stdout + out.stderr).split())
    missing = {"spa", "fra", "eng"} - langs
    check("tesseract languages spa/fra/eng", not missing, f"missing {sorted(missing)}" if missing else "")


def ocr_roundtrip() -> None:
    import pytesseract
    from PIL import Image, ImageDraw, ImageFont

    text = "Tasa fiscal 2026"
    img = Image.new("L", (900, 160), 255)
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 64)
    except OSError:
        font = ImageFont.load_default(size=64)
    draw.text((20, 40), text, fill=0, font=font)
    got = pytesseract.image_to_string(img, lang="spa").strip()
    check("OCR round-trip (spa)", "fiscal" in got.lower() and "2026" in got, repr(got))


def pdf_render() -> None:
    from xhtml2pdf import pisa

    from app.core.pdf_safety import safe_link_callback

    html = "<html><body><h1>Licencia comercial</h1><p>Año fiscal: 2026 — Señor Núñez, café.</p></body></html>"
    buf = io.BytesIO()
    status = pisa.CreatePDF(io.BytesIO(html.encode("utf-8")), dest=buf, link_callback=safe_link_callback)
    data = buf.getvalue()
    check("xhtml2pdf render (accents)", not status.err and data.startswith(b"%PDF") and len(data) > 1000,
          f"err={status.err} size={len(data)}")
    pdf_to_image(data)


def pdf_to_image(pdf: bytes) -> None:
    from pdf2image import convert_from_bytes

    check("poppler pdftoppm present", shutil.which("pdftoppm") is not None)
    pages = convert_from_bytes(pdf, dpi=72)
    check("pdf2image rasterize", len(pages) >= 1 and pages[0].size[0] > 100, f"pages={len(pages)}")


def opencv_import() -> None:
    import cv2  # libgl1 must be present for opencv

    check("opencv import", hasattr(cv2, "imdecode"), cv2.__version__)


def app_import() -> None:
    import app.main  # noqa: F401  (whole router tree, settings, optional deps)

    check("app.main import", True)


def main() -> int:
    for step in (tesseract_languages, ocr_roundtrip, pdf_render, opencv_import, app_import):
        try:
            step()
        except Exception as exc:  # a crash is a failure of that check, keep going
            check(step.__name__, False, f"{type(exc).__name__}: {exc}")
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed: {FAILURES}", file=sys.stderr)
        return 1
    print("container smoke: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
