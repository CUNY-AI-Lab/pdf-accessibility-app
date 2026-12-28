"""A QR code's description says where the code leads."""

import pytest
import zxingcpp
from PIL import Image

from app.pipeline import alt_text
from app.pipeline.qr_codes import qr_destinations, with_destinations
from app.pipeline.structure import FigureInfo

from .test_alt_text_rules_cache import FakeLlmClient, pdf_pages
from .test_alt_text_rules_cache import isolated_model_capabilities as isolated_model_capabilities
from .test_alt_text_rules_cache import settings as settings

ADDRESS = "https://example.org/join"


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


def qr_figure(tmp_path, *payloads, index=0, page=0, bbox=None):
    return FigureInfo(
        index=index, page=page, path=qr_image(tmp_path / f"qr-{index}.png", *payloads),
        bbox=bbox or {"l": 40, "b": 20, "r": 100, "t": 120},
    )


def test_reads_web_addresses_in_order_and_nothing_else(tmp_path):
    assert qr_destinations(qr_image(tmp_path / "two.png", "https://example.org/b", "www.example.org/a")) == (
        "https://example.org/b", "www.example.org/a",
    )
    # A sign-in setup key or a Wi-Fi password must not be read aloud.
    assert qr_destinations(qr_image(tmp_path / "secret.png", "otpauth://totp/Example?secret=JBSWY3DP")) == ()
    assert qr_destinations(qr_image(tmp_path / "wifi.png", "WIFI:T:WPA;S:Lab;P:hunter22;;")) == ()
    assert qr_destinations(qr_image(tmp_path / "none.png")) == ()
    assert qr_destinations(tmp_path / "missing.png") == ()


@pytest.mark.parametrize(("description", "expected"), [
    ("QR code.", f"QR code: {ADDRESS}"),
    ("QR code linking to example.org/join", "QR code linking to example.org/join"),
    ("Código QR a https://EXAMPLE.org/join/", "Código QR a https://EXAMPLE.org/join/"),
    ("", ADDRESS),
])
def test_adds_an_address_only_when_the_description_lacks_it(description, expected):
    assert with_destinations(description, (ADDRESS,)) == expected


@pytest.mark.asyncio
async def test_model_is_told_the_address_and_the_description_gives_it(tmp_path, settings):
    client = FakeLlmClient(text="QR code")
    [result] = await alt_text.generate_alt_text([qr_figure(tmp_path, ADDRESS)], client, settings=settings)
    assert ADDRESS in str(client.calls)
    assert result.status == "approved"
    assert result.generated_text == f"QR code: {ADDRESS}"


@pytest.mark.asyncio
async def test_a_repeated_qr_code_is_still_described(tmp_path, settings):
    # The same image in the same place on three pages is otherwise hidden as
    # page furniture.
    furniture = {"l": 40, "b": 20, "r": 100, "t": 40}
    figures = [qr_figure(tmp_path, ADDRESS, index=i, page=i, bbox=furniture) for i in range(3)]
    client = FakeLlmClient(text="QR code")
    results = await alt_text.generate_alt_text(
        figures, client, settings=settings, pdf_path=pdf_pages(tmp_path / "input.pdf", count=3),
    )
    assert client.calls
    assert [r.generated_text for r in results] == [f"QR code: {ADDRESS}"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["mark_decorative", "reclassify_region"])
async def test_model_cannot_hide_a_qr_code(tmp_path, settings, monkeypatch, action):
    async def hide(**kwargs):
        return [{"suggested_action": action, "resolved_kind": "artifact",
                 "is_decorative": action == "mark_decorative", "confidence": "high"}]

    async def no_answer(**kwargs):
        return {"suggested_action": action, "is_decorative": action == "mark_decorative"}

    monkeypatch.setattr(alt_text, "generate_figures_intelligence", hide)
    monkeypatch.setattr(alt_text, "generate_figure_intelligence", no_answer)
    figures = [qr_figure(tmp_path, ADDRESS)]
    results = await alt_text.generate_alt_text(figures, FakeLlmClient(), settings=settings)
    await alt_text.describe_unresolved_figures(figures, results, FakeLlmClient(), structure={})
    [result] = results
    assert result.status == "approved"
    assert result.generated_text == ADDRESS
