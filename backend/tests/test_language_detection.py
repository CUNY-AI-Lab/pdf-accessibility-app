"""Language detection runs for real: every mapped language can be detected,
and the result is a BCP-47 tag the tagger can write as /Lang."""

import pytest

from app.pipeline import language
from app.pipeline.language import bcp47_to_tesseract, detect_language


@pytest.mark.parametrize(
    ("text", "tag"),
    [
        ("The committee met on Tuesday to review the budget for the coming academic year.", "en"),
        (
            "Le comité s'est réuni mardi pour examiner le budget de la prochaine année universitaire.",
            "fr",
        ),
        (
            "El comité se reunió el martes para revisar el presupuesto del próximo año académico.",
            "es",
        ),
        (
            "Komiteen møttes tirsdag for å gå gjennom budsjettet for det kommende studieåret ved universitetet.",
            "no",
        ),
        (
            "Odbor se je v torek sestal, da bi pregledal proračun za prihodnje študijsko leto na univerzi.",
            "sl",
        ),
        # Written without spaces between words.
        ("教务委员会会议于上午九时开始。会议主席请各位委员对去年的预算提出意见和建议,并讨论明年的课程安排。", "zh-Hans"),
        ("教務委員會會議於上午九時開始。會議主席請各位委員對去年的預算提出意見和建議,並討論明年的課程安排。", "zh-Hant"),
        ("教授会の会議は午前九時に始まりました。議長は昨年の予算について委員に意見を求め、来年の授業を話し合いました。", "ja"),
        ("คณะกรรมการประชุมเมื่อวันอังคารเพื่อพิจารณางบประมาณสำหรับปีการศึกษาหน้าของมหาวิทยาลัย", "th"),
    ],
)
def test_detects_the_language_of_a_sentence(text, tag):
    assert detect_language(text) == tag


def test_too_little_text_is_not_guessed():
    assert detect_language("Budget review") is None
    # What a font without a character map gives for English: glyph numbers taken for characters.
    english = "The budget review committee will meet on Tuesday to approve the plans for the library."
    assert detect_language("".join(chr(ord(letter) - 29) for letter in english)) is None


@pytest.mark.parametrize(
    ("tag", "pack"),
    [("de", "deu"), ("zh-Hans", "chi_sim"), ("no", "eng"), ("xx", "eng"), (None, "eng")],
)
def test_ocr_uses_a_detected_language_only_when_its_pack_is_installed(monkeypatch, tag, pack):
    monkeypatch.setattr(
        language, "installed_tesseract_languages", lambda: frozenset({"eng", "deu", "chi_sim"})
    )
    assert bcp47_to_tesseract(tag) == pack
