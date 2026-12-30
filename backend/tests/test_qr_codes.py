"""A QR code's description says where the code leads."""

import zxingcpp
from PIL import Image

from app.pipeline.qr_codes import qr_destinations


def qr_image(path, *payloads):
    """A white image with a QR code for each payload, one above the other."""
    codes = [
        Image.fromarray(zxingcpp.create_barcode(p, zxingcpp.BarcodeFormat.QRCode).to_image(scale=4))
        for p in payloads
    ]
    canvas = Image.new("L", (200, 40 + 180 * max(1, len(codes))), 255)
    for i, code in enumerate(codes):
        canvas.paste(code, (30, 20 + 180 * i))
    canvas.save(path)
    return path


def test_reads_web_addresses_in_order_and_nothing_else(tmp_path):
    assert qr_destinations(qr_image(tmp_path / "two.png", "https://example.org/b", "www.example.org/a")) == (
        "https://example.org/b", "www.example.org/a",
    )
    # A sign-in setup key or a Wi-Fi password must not be read aloud.
    assert qr_destinations(qr_image(tmp_path / "secret.png", "otpauth://totp/Example?secret=JBSWY3DP")) == ()
    assert qr_destinations(qr_image(tmp_path / "wifi.png", "WIFI:T:WPA;S:Lab;P:hunter22;;")) == ()
    assert qr_destinations(qr_image(tmp_path / "none.png")) == ()
    assert qr_destinations(tmp_path / "missing.png") == ()
