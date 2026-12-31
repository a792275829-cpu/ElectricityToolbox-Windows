"""Compare PDF chart stages with synthetic pages and the same Windows OCR engine."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont
import pypdfium2 as pdfium

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "core")]
from toolbox.runtime import load_module
from shared.native.excel import excel_session, native_binary
from shared.native.domain import invoke
PROJECT = ROOT / "modules/reports/daily_pdf_parser/gd_pdf_tool"


def build(folder):
    pages = []
    font = ImageFont.truetype(str(ROOT / "modules/collectors/wind_forecast/fonts/NotoSerifSC.ttf"), size=48)
    for index in range(3):
        image = Image.new("RGB", (1200, 600), "white")
        draw = ImageDraw.Draw(image)
        draw.text((50, 0), f"电量 {1234 + index} MW", font=font, fill="black")
        if index:
            for i in range(10):
                draw.line((20, 80 + i*48, 1180, 80 + i*48), fill="#c7c7c7", width=2)
            for i in range(30):
                x = 40 + i*38
                draw.rectangle((x, 200+(i*29+index*41)%270, x+12, 510), fill="#3867c8")
        pages.append(image)
    path = folder / "three-pages.pdf"
    pages[0].save(path, save_all=True, append_images=pages[1:], resolution=72.)
    return path


def render(path):
    pdf = pdfium.PdfDocument(str(path))
    try:
        images = []
        for i in range(len(pdf)):
            page = pdf[i]
            try:
                bitmap = page.render(scale=1)
                try:
                    images.append(bitmap.to_pil().convert("RGB"))
                finally:
                    bitmap.close()
            finally:
                page.close()
        return images
    finally:
        pdf.close()


def run(args, folder):
    base = args.baseline_dir
    labels = load_module("bench_labels", PROJECT / "image_labels.py")
    variants = {key: (load_module("bench_pdf_" + key, source / "parser.py"), exe)
                for key, source, exe in [("before", base, base / "toolbox-price-xlsx.exe"),
                                         ("after", PROJECT, native_binary())]}
    pdf = build(folder)
    expected = None
    result = {}
    for i in range(args.repeats+1):
        for key in (("before", "after") if i % 2 == 0 else ("after", "before")):
            app, binary = variants[key]
            with patch.dict(os.environ, TOOLBOX_NATIVE_BINARY=str(binary), TOOLBOX_DOMAIN_BACKEND="rust",
                            TOOLBOX_EXCEL_SESSION="session"), excel_session(cache=False):
                invoke("forecast", "baseline", {"shift": 0, "values": [1]})
                times = {}
                @contextmanager
                def timer(stage):
                    t = perf_counter()
                    yield
                    times[stage] = (perf_counter()-t)*1000
                with timer("render"):
                    images = render(pdf)
                with timer("score_with_transport"):
                    scores = [app._score_quote_chart_candidate(image) for image in images]
                if scores[0] != 0 or min(scores[1:]) < 50:
                    raise AssertionError(scores)
                with timer("ocr_png_export"):
                    paths = [folder / f"{n}.png" for n in range(3)]
                    for path, image in zip(paths, images):
                        image.crop((0, 0, 650, 75)).save(path)
                with timer("ocr"):
                    boxes = [labels.recognize_image_labels(path) for path in paths]
                if not all(boxes):
                    raise AssertionError("empty OCR response")
                times["stages_sum"] = sum(times.values())
                # Control includes Rust file reads but excludes Python staging.
                payloads = []
                for n, image in enumerate(images):
                    raw = folder / f"{n}.bin"
                    raw.write_bytes(image.tobytes())
                    payloads.append(dict(pixels_path=str(raw), width=image.width, height=image.height))
                with timer("score_pre_staged"):
                    control = [invoke("pdf_chart", "score_chart", p) for p in payloads]
                if scores != control:
                    raise AssertionError("transfer mismatch")
                current = (scores, boxes)
                if expected is None:
                    expected = current
                if expected != current:
                    raise AssertionError("candidate scores or OCR boxes changed")
                if i:
                    for stage, value in times.items():
                        result.setdefault(stage, {}).setdefault(key, []).append(value)
    for stage, values in result.items():
        values["median_ms"] = {key: median(data) for key, data in values.items()}
        print(stage, values["median_ms"])
    return dict(stages=result, parity="exact scores and OCR labels with boxes", scores=scores,
                ocr_labels=boxes, pages=3, repeats=args.repeats, warmup=1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp, patch.dict(os.environ, TOOLBOX_DATA_ROOT=tmp):
        data = run(args, Path(tmp))
    args.output.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
