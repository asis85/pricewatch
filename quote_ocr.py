"""Read a user-provided PNG in memory and suggest an unambiguous quote total."""
from io import BytesIO
import re
import struct
import subprocess
import threading

MAX_PNG_BYTES = 5 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
OCR_SLOT = threading.BoundedSemaphore()
TOTAL_LINE = re.compile(r"^total(?:\s+per\s+stateroom)?(?:\s*:\s*|\s+|$)(.*)$", re.I)
MONEY_LINE = re.compile(r"(?:(USD|CAD|EUR|GBP|AUD|NZD)\s*)?([$€£]?)\s*"
                        r"(\d{1,3}(?:,\d{3})+|\d{1,8})\.([0-9]{2})"
                        r"(?:\s*(USD|CAD|EUR|GBP|AUD|NZD))?", re.I)
SYMBOLS = {"USD": "$", "CAD": "$", "EUR": "€", "GBP": "£", "AUD": "$", "NZD": "$"}


class TotalNotFound(ValueError):
    pass


def suggest_total(text, currency):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    candidates = []
    for index, line in enumerate(lines):
        label = TOTAL_LINE.fullmatch(line)
        if label is None:
            continue
        value = label[1] or (lines[index + 1] if index + 1 < len(lines) else "")
        money = MONEY_LINE.fullmatch(value)
        if money is None:
            continue
        before, symbol, whole, fraction, after = money.groups()
        if any(code and code.upper() != currency for code in (before, after)):
            continue
        if symbol != SYMBOLS[currency] and (symbol or not (before or after)):
            continue
        digits = whole.replace(",", "")
        if len(digits) <= 8 and int(digits + fraction) > 0:
            candidates.append(f"{digits}.{fraction}")
    if not candidates:
        raise TotalNotFound("Could not read the exact Total. Crop to the Price Summary Total or type it below.")
    if len(candidates) != 1:
        raise ValueError("Could not read a single exact Total. Crop to the Guest Breakdown Total or type it below.")
    return candidates[0]


def recognize(png, page_mode):
    try:
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "--psm", str(page_mode)],
            input=png, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=12, check=True,
        )
    except FileNotFoundError:
        raise RuntimeError("Screenshot reading is unavailable on this installation.") from None
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        raise ValueError("Could not read this screenshot. Crop to the Total or type it below.") from None
    return result.stdout.decode(errors="replace")


def crop_price_summary(png, width, height):
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(BytesIO(png), formats=["PNG"]) as image:
            if image.size != (width, height):
                return None
            with image.crop((2 * width // 3, 0, width, height)) as sidebar, BytesIO() as buffer:
                sidebar.save(buffer, "PNG")
                return buffer.getvalue()
    except OSError:
        return None


def read_png(png, currency):
    if len(png) < 33 or len(png) > MAX_PNG_BYTES or not png.startswith(PNG_SIGNATURE):
        raise ValueError("Use a PNG screenshot up to 5 MB.")
    header_length, header_type, width, height = struct.unpack(">I4sII", png[8:24])
    if header_length != 13 or header_type != b"IHDR" or not 0 < width * height <= 12_000_000:
        raise ValueError("Crop the PNG to the Guest Breakdown Total and try again.")
    if not OCR_SLOT.acquire(blocking=False):
        raise RuntimeError("Another screenshot is being read. Try again in a moment.")
    try:
        try:
            return suggest_total(recognize(png, 6), currency)
        except TotalNotFound:
            # NCL checkout puts Price Summary to the right of the wider guest form.
            sidebar = crop_price_summary(png, width, height) if width >= height else None
            if sidebar is None:
                raise
            return suggest_total(recognize(sidebar, 6), currency)
    finally:
        OCR_SLOT.release()
