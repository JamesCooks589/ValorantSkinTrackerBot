"""
Read a Valorant daily store screenshot and identify the 4 skins.

Pipeline:
  1. OCR the image (RapidOCR by default, EasyOCR optional)
  2. Merge words that sit next to each other on the same line
  3. Find prices (e.g. "1,775") and pair each with the text just to its left
  4. Fuzzy-match that text against the real skin list from valorant-api.com
  5. Keep the row that has exactly 4 name+price pairs = the daily store

Setup:
    pip install -r requirements.txt

Usage:
    python store_reader.py screenshot.png
    python store_reader.py screenshot.png --debug      # show every OCR line and how it was handled
    python store_reader.py screenshot.png --refresh    # re-download the skin list

    Compare engines (PowerShell):  $env:OCR_ENGINE="easyocr"; python store_reader.py screenshot.png
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import cv2
import numpy as np
import requests
from rapidfuzz import fuzz, process

SKINS_URL = "https://valorant-api.com/v1/weapons/skins"
DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).parent))   # set to the volume path on Railway
CACHE_FILE = DATA_DIR / "skins_cache.json"
MODEL_DIR = DATA_DIR / "easyocr_models"
OCR_ENGINE = os.getenv("OCR_ENGINE", "rapidocr").lower()   # "rapidocr" (light) or "easyocr"
MATCH_THRESHOLD = 85          # minimum fuzzy score (0-100) to accept a skin name
PRICE_RE = re.compile(r"^(\d{1,2}[,.\s]?)?\d{3}$")   # 875, 1,275, 3 550, 1.775 ...


# ---------- skin list ----------

def load_skins(refresh=False):
    """Return a dict of UPPERCASE skin name -> display name, cached locally."""
    if CACHE_FILE.exists() and not refresh:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))

    print("Downloading skin list from valorant-api.com...")
    resp = requests.get(SKINS_URL, timeout=30)
    resp.raise_for_status()
    skins = {}
    for skin in resp.json()["data"]:
        name = (skin.get("displayName") or "").strip()
        # Skip default skins and the "Random Favorite Skin" placeholder
        if not name or name.startswith("Standard ") or "Random Favorite" in name:
            continue
        skins[name.upper()] = name
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps(skins, indent=1), encoding="utf-8")
    print(f"Cached {len(skins)} skins to {CACHE_FILE.name}")
    return skins


# ---------- OCR helpers ----------

def to_box(raw):
    """EasyOCR result -> simple dict with left/right/top/bottom/centre."""
    pts, text, conf = raw
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return {
        "text": text.strip(),
        "conf": conf,
        "left": min(xs), "right": max(xs),
        "top": min(ys), "bottom": max(ys),
        "cy": (min(ys) + max(ys)) / 2,
        "h": max(ys) - min(ys),
    }


def same_row(a, b):
    return abs(a["cy"] - b["cy"]) < max(a["h"], b["h"]) * 0.6


def merge_words(boxes):
    """Join boxes that are on the same line and close together (e.g. 'CRIMSONBEAST' + 'JUDGE')."""
    boxes = sorted(boxes, key=lambda b: (round(b["cy"] / 10), b["left"]))
    merged = []
    for b in boxes:
        prev = merged[-1] if merged else None
        if (prev and same_row(prev, b)
                and 0 <= b["left"] - prev["right"] < max(prev["h"], b["h"]) * 1.2
                and not PRICE_RE.match(b["text"]) and not PRICE_RE.match(prev["text"])):
            prev["text"] = f"{prev['text']} {b['text']}"
            prev["right"] = b["right"]
            prev["top"] = min(prev["top"], b["top"])
            prev["bottom"] = max(prev["bottom"], b["bottom"])
            prev["conf"] = min(prev["conf"], b["conf"])
        else:
            merged.append(dict(b))
    return merged


def parse_price(text):
    return int(re.sub(r"\D", "", text))


# ---------- main logic ----------

def load_image(source):
    """Accept a file path or raw image bytes (e.g. a Discord attachment)."""
    if isinstance(source, (bytes, bytearray)):
        image = cv2.imdecode(np.frombuffer(source, np.uint8), cv2.IMREAD_COLOR)
    else:
        image = cv2.imread(str(source))
    if image is None:
        raise ValueError("Could not read image")
    return image


class RapidReader:
    """RapidOCR wrapped to look like EasyOCR's readtext(): [(box, text, conf), ...].

    Works with both the newer `rapidocr` package and the older `rapidocr_onnxruntime`.
    """

    def __init__(self):
        try:
            from rapidocr import RapidOCR          # newer package (supports recent Python)
            self.new_api = True
        except ImportError:
            from rapidocr_onnxruntime import RapidOCR   # older package
            self.new_api = False
        self.engine = RapidOCR()

    def readtext(self, image):
        if self.new_api:
            out = self.engine(image)
            if out is None or getattr(out, "boxes", None) is None or getattr(out, "txts", None) is None:
                return []
            return [(box.tolist() if hasattr(box, "tolist") else box, text, float(score))
                    for box, text, score in zip(out.boxes, out.txts, out.scores)]
        result, _ = self.engine(image)
        return [(box, text, float(score)) for box, text, score in (result or [])]


def make_reader(gpu=False):
    """OCR_ENGINE=rapidocr (default, light: ~300 MB RAM) or easyocr (heavier: ~1.5 GB RAM)."""
    if OCR_ENGINE == "easyocr":
        import warnings
        warnings.filterwarnings("ignore", category=UserWarning, module="torch")
        import easyocr
        MODEL_DIR.mkdir(parents=True, exist_ok=True)
        return easyocr.Reader(["en"], gpu=gpu, verbose=False, model_storage_directory=str(MODEL_DIR))
    return RapidReader()


def ocr_boxes(source, reader=None):
    """Run OCR once and return merged text boxes. The slow step."""
    image = load_image(source)
    reader = reader or make_reader()
    return merge_words([to_box(r) for r in reader.readtext(image)])


def read_store(source, skins, debug=False, reader=None):
    """OCR + match in one go. Returns (store_rows, pairs, unmatched)."""
    return match_store(ocr_boxes(source, reader), skins, debug=debug)


def match_store(boxes, skins, debug=False):
    """Match OCR boxes against the skin list. Fast, so it can be re-run after a skin list refresh.

    Returns:
      store_rows: list of rows that contain exactly 4 matched skins (ideally exactly one row)
      pairs:      every matched skin+price pair found
      unmatched:  text that sat next to a price but didn't match any skin (maybe a brand-new skin)
    """
    prices = [b for b in boxes if PRICE_RE.match(b["text"])]
    texts = [b for b in boxes if not PRICE_RE.match(b["text"])]
    skin_keys = list(skins.keys())

    # Pair each price with the nearest text box to its left on the same row
    pairs = []
    unmatched = []
    used = set()
    for p in prices:
        candidates = [t for t in texts if same_row(t, p) and t["right"] <= p["left"] and id(t) not in used]
        if not candidates:
            continue
        name_box = max(candidates, key=lambda t: t["right"])   # closest one on the left
        match = process.extractOne(name_box["text"].upper(), skin_keys, scorer=fuzz.ratio)
        if debug:
            result = f"{skins[match[0]]} ({match[1]:.0f}%)" if match else "no match"
            print(f"  pair: '{name_box['text']}' + {p['text']}  ->  {result}")
        if match and match[1] >= MATCH_THRESHOLD:
            used.add(id(name_box))
            pairs.append({
                "skin": skins[match[0]],
                "ocr_text": name_box["text"],
                "score": round(match[1]),
                "price": parse_price(p["text"]),
                "cy": p["cy"], "h": p["h"], "left": name_box["left"],
            })
        elif len(name_box["text"]) >= 6:   # ignore short junk like "VP" or "STORE"
            unmatched.append(name_box["text"])

    if debug:
        print("\nAll OCR lines (after merging):")
        for b in boxes:
            kind = "PRICE" if PRICE_RE.match(b["text"]) else "text "
            print(f"  {kind} {b['conf']:.2f}  y={b['cy']:6.0f}  {b['text']}")
        print()

    # Group pairs into rows; the daily store is the row with exactly 4
    rows = []
    for pair in sorted(pairs, key=lambda x: x["cy"]):
        for row in rows:
            if abs(row[0]["cy"] - pair["cy"]) < pair["h"]:
                row.append(pair)
                break
        else:
            rows.append([pair])

    store_rows = [sorted(r, key=lambda x: x["left"]) for r in rows if len(r) == 4]
    return store_rows, pairs, unmatched


def main():
    parser = argparse.ArgumentParser(description="Identify the 4 skins in a Valorant store screenshot")
    parser.add_argument("image")
    parser.add_argument("--debug", action="store_true", help="Show all OCR lines and pairing decisions")
    parser.add_argument("--refresh", action="store_true", help="Re-download the skin list")
    args = parser.parse_args()

    try:
        skins = load_skins(refresh=args.refresh)
    except requests.RequestException as e:
        sys.exit(f"Couldn't download skin list: {e}")

    print("Running OCR...")
    store_rows, pairs, unmatched = read_store(args.image, skins, debug=args.debug)
    if unmatched:
        print(f"\n(Next to a price but not a known skin: {', '.join(unmatched)} - try --refresh if a bundle just dropped)")

    if len(store_rows) == 1:
        print("\n✅ Daily store found:")
        for p in store_rows[0]:
            flag = "" if p["score"] == 100 else f"   (read as '{p['ocr_text']}', match {p['score']}%)"
            print(f"   {p['skin']:<30} {p['price']:>6,} VP{flag}")
    elif len(store_rows) > 1:
        print(f"\n❓ Found {len(store_rows)} rows of 4 skins - not sure which is the store:")
        for i, row in enumerate(store_rows, 1):
            print(f"   Row {i}: " + ", ".join(p["skin"] for p in row))
    else:
        print(f"\n❓ Couldn't find a row of 4 skins (found {len(pairs)} matched skin(s)):")
        for p in pairs:
            print(f"   {p['skin']:<30} {p['price']:>6,} VP   (read as '{p['ocr_text']}', {p['score']}%)")
        print("   Try --debug to see what OCR picked up.")


if __name__ == "__main__":
    main()