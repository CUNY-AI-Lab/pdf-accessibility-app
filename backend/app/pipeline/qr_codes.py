"""Where a figure's QR codes lead, read with zxing-cpp.

A QR code's description should say where the code leads, not what it looks
like, and give its address as text (Section 508, DAISY). No vision model reads
a QR code reliably, so the app decodes each one and gives the model the result.
"""

import functools
import re
from pathlib import Path

import zxingcpp
from PIL import Image

# Only web addresses are described. Other payloads are left out of the text:
# some hold secrets, such as a sign-in setup key or a Wi-Fi password.
_WEB_ADDRESS = re.compile(r"(?i)(?:https?://|www\.)\S+")
_QR_FORMATS = (zxingcpp.BarcodeFormat.QRCode, zxingcpp.BarcodeFormat.MicroQRCode)


@functools.lru_cache(maxsize=512)
def _decoded(path: str, modified: int, size: int) -> tuple[str, ...]:
    try:
        with Image.open(path) as image:
            codes = zxingcpp.read_barcodes(image.convert("L"), formats=_QR_FORMATS)
    except (OSError, ValueError):
        return ()
    destinations: list[str] = []
    for code in sorted(codes, key=lambda c: (c.position.top_left.y, c.position.top_left.x)):
        text = code.text.strip()
        if code.valid and _WEB_ADDRESS.fullmatch(text) and text not in destinations:
            destinations.append(text)
    return tuple(destinations)


def qr_destinations(image_path: Path) -> tuple[str, ...]:
    """The web addresses the QR codes in an image lead to, top to bottom."""
    try:
        stat = image_path.stat()
    except OSError:
        return ()
    return _decoded(str(image_path), stat.st_mtime_ns, stat.st_size)


def _comparable(text: str) -> str:
    text = re.sub(r"\s+", "", text.lower())
    return re.sub(r"(?:https?://)?(?:www\.)?", "", text).rstrip("/")


def with_destinations(description: str, destinations: tuple[str, ...]) -> str:
    """The description, followed by each address it does not already give."""
    missing = [d for d in destinations if _comparable(d) not in _comparable(description)]
    if not missing:
        return description
    description = description.strip().rstrip(".").strip()
    addresses = ", ".join(missing)
    return f"{description}: {addresses}" if description else addresses
