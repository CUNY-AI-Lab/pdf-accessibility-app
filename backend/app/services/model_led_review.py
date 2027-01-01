"""Independent review of a tagged PDF: what each page shows beside what it says.

Reviewers have no memory of how the file was made. Each one sees every page's
picture next to the exact words a screen reader speaks for it, read back from
the compiled file. Every page is read twice: in December 2026 tests with 31
planted mistakes, Inkling caught 29 on average in one reading and 30 or 31 in
two. Adding DeepSeek instead of a second reading caught no more and took up to
a minute a page. The first reading compares words, and the second asks how the
page is set out, which the first tends to pass over.

A page passes when no reviewer names a problem. An answer that can't be read is
asked for again and is never counted as a pass.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from itertools import batched
from typing import Any

import httpx

from app.pipeline.pdfium_text import BREAK
from app.services.llm_client import LlmClient, ModelAccessRefused, StillThinking
from app.services.unspoken_text import line_key

logger = logging.getLogger(__name__)

# Both sides work from the same rules, so a fixer is never failed for
# something it was not told. Sources: PDF Association, Tagged PDF Best Practice
# Guide 1.0.1 and Matterhorn Protocol 1.1; W3C WCAG 2.2 PDF techniques; ICT
# Testing Baseline for Electronic Documents 1.0.
ACCESSIBILITY_RULES = """\
Rules for what a screen reader should speak:
- Everything real on the page is spoken once. Only three things stay silent: page numbers,
  running headers and footers after the first page that has them, and pure decoration (rules,
  borders, backgrounds, ornaments). A table's title or header row printed again where the table goes on
  over a page is such a repeat. Text that appears once is never decoration: cover-page notices,
  contact and copyright lines, dates, captions, photo credits, form instructions.
- Order follows how a sighted reader takes the page in. Finish a column before the next one.
  A sidebar, callout or box is read whole, where it belongs or after the text it goes with. A
  caption sits beside its picture or table. A footnote comes right after the paragraph that
  cites it, or at the end of the page.
- A paragraph is one piece, even where it runs around a picture or box, on into the next column
  or over a page. So is a list item or a table that a page break cuts. Lines that each say something of their own, such as
  "Time: 9:00" above "Place: Room 5", are separate paragraphs, not one run together. Where a line ends
  because its author ended it there, as in a poem, program code or an address, a listener hears it
  end: each line is a paragraph, or the line breaks are kept in the words that are spoken.
- Every visible section heading is a heading, and nothing else is. The document's title is
  level 1 and its sections start at level 2. If the title is printed again after a cover page,
  it is a level 1 heading there too. An organization's name on a cover is not a heading. Headings that look alike and do the same job get
  the same level. The first heading in a file is always level 1, and levels never skip on the way
  down, so where the title is not one of the file's headings, or a section's parent heading isn't,
  the sections under it are a level higher, and that is right. A bold line on its own that names what
  follows is a heading. A heading's words are also its bookmark, so a word in it that is broken
  over two lines is spoken whole, with a hyphen only if it has one of its own. A bold label that runs into its own sentence ("Note:", "Proof.",
  "Example 3.") is not, and neither are authors, dates, subtitles, pull quotes and captions.
- Visual lists are lists: one list item per bullet or number, with its marker. Items set in
  under another item are a list inside it, one level deeper. A heading, or a paragraph that is
  part of no item, ends a list: the items after it are another, on the next page too.
- A table of contents is a series of contents entries, each with its page number. It is not a
  table, even where the numbers stand in a column, nor an ordinary list, and goes on as the same
  one over pages. An entry set in under another is a level deeper. The row of dots between an
  entry and its number is decoration.
- A data table has its header row and header column marked. A header column says what each row is
  about, in words or in numbers, such as a year. A grid used only for layout is not
  a table. A table is heard row by row, so the cells of a row belong together. Text that is only
  printed side by side, such as columns that each run on down the page or several small pages on
  one sheet, does not: each is heard to its end before the next, as a table of its own if it is one.
  Cells stay in their own row and column. A table whose words the file has as text is a
  table, even in the middle of a poster, a screenshot or a scan, where a machine may have read them
  off the picture: a description can't be read cell by cell.
- A picture's description says what it means here, including any words, numbers or web address
  it shows. One or two sentences; for a chart, what is plotted and what it shows. No "image
  of". Don't repeat the caption. Don't guess who a person is or anything the picture doesn't
  show. A logo is the organization's name plus "logo". Words drawn as a picture are described
  by exactly those words. A picture that adds nothing is decorative and stays silent.
- A picture's description, and a label written for a link or a form field, is in the document's
  language, which is the voice that reads it. Words quoted from the page stay as they are.
- Real text in a box, a sample or a sidebar is spoken as text, and needs no picture description
  as well.
- A link says where it goes and includes its visible words. A form field's name is the label
  printed on the page beside it, plus any format or "required"; a checkbox or radio button names
  the question and the option. It tells a listener which field this is and all that goes in it:
  where the same label is printed for several, as for three employers, the name says which one. Words that are already in a field, such as "Choose one", are its
  value. A listener hears them after the name, so leave them out of it.
- Footnotes and endnotes are notes. A note's mark stays with the words it is printed beside,
  in a heading too. Displayed equations are formulas, read as a person would say them. A power is
  said as one in running text and tables too: nothing tells a listener that a figure is raised, so
  10³ is "10 cubed" and not "103". The mark of a note, and the letters of "19th", stay as they are.
- A passage in another language is marked with that language. Names, and words borrowed into a
  sentence, need no mark.
- The words on the page are never changed, corrected, translated or summarized, and nothing is
  added to them: a misspelling is spoken as it is printed, and a column with no printed heading
  has none. A blank line to write on is not called a field when the file has no field there."""

SPOKEN_FORM = """\
In the spoken text, # marks a level 1 heading, ## level 2 and so on; "- " means "list item", set
in by two spaces for each list around its own: it stands for a printed bullet, and a printed
number, letter or box to tick follows it; <new list> between two list items means that a second list begins,
and not that the first goes on; <list continued> means that a list with items on an earlier
page goes on here, and is not said of one that was only introduced there; <contents entry>
begins each entry of a table of contents, set in like a list item; \\- or \\# begins a line
where a dash or # is only printed, and \\<li> is a tag that is, as on a page about HTML; an empty line is where a paragraph, or anything else, ends;
<table> marks a table, and <table continued> one that began on the page before; where a
paragraph, list item or table runs over pages, <continues on a later page> ends its part on one
and <continued from an earlier page>, or <table continued>, begins the rest, which is heard
straight after that part; a table
row cut by a page break is one row, shown on each page with that page's part of its cells, after
the first as <tr continued>, where a cell with nothing more to say is empty, and one that was
cut inside a list begins with <ul continued> or <ol continued>, inside an item of it with
<li continued> as well, and inside a paragraph with <p continued>;
<ul> marks a list in a cell, <ol> one with numbers or letters, which are spoken as they are
printed, and <li> each item, <h1> to <h6> a heading there, <table> a table printed
inside it, and <p> each of its paragraphs when it has several;
[Picture: ...] is a picture's description; [Field 0: ...] is a form field, with its number on the
page, which is not spoken, its name, what kind it is and what is typed or chosen in it, at the
place where it is announced. The file has each of them, also where the page draws no box or line
for one; \u25af is a character the file gives no meaning, so that nothing is heard for it; <link> marks a link; <lang es> marks a passage,
and lang="es" a table, row or cell, as being in that language. The words come from the file
itself. Except on a scanned page, its letters and digits are what the author typed, whatever
small print seems to show in the picture. Files garble symbols, and now and then lose letters."""

NOT_PROBLEMS = """\
- page numbers, and headers or footers listed as repeating, being silent
- a table's title or header row printed again where the table goes on to a new page, being
  silent: the table is one table, and both were given where it began
- a sidebar spoken before or after the text beside it, if it is whole
- entries printed one after another without bullets or numbers, such as references, being list
  items or being paragraphs, when all of them are the same
- text or a table continued from an earlier page being heard before what is printed above it on
  this page, which keeps it whole
- spacing, hyphens and line breaks left over from text extraction in running text, outside a heading
- a picture's words being spoken as its description, when it is listed as holding no text, even
  when it shows a table
- a link in a header or footer that stays silent being announced by its label, once on each page:
  a PDF has to keep every link in reach
- where a link can be clicked and where it goes: those are the author's. A link may cover only
  part of an address, and underlined words may not be a link in the file
- letters, signs and subscripts inside a sentence of math, when each of them is spoken, other than
  a power that is heard as an ordinary figure
- a mistake the author made, such as a misspelling, a wrong number or a broken cross-reference,
  being spoken as it is printed: only the author can correct it
- wording or level choices that are a matter of taste"""

# For a reading of a page alone.
LEVELS_ELSEWHERE = "- which level a heading has: the whole document's levels are checked separately"

PROBLEM_KINDS = (
    "missing_text",
    "order",
    "heading",
    "picture",
    "list",
    "table",
    "link",
    "form_field",
    "note",
    "math",
    "language",
    "wrong_words",
    "title",
    "bookmarks",
    "other",
)

# What only a reading of the whole document can tell.
DOCUMENT_KINDS = {"title", "bookmarks"}
PAGE_KINDS = [kind for kind in PROBLEM_KINDS if kind not in DOCUMENT_KINDS]

PAGE_REVIEW_PROMPT = f"""\
You check pages of a PDF for a blind reader. For each page you get a picture of it and the
exact words a screen reader speaks for it, in order.

{SPOKEN_FORM}

{ACCESSIBILITY_RULES}

Compare the picture with the spoken text line by line, from the top of the page to the bottom,
including the edges, boxes and small print. Report a problem only when it would cost a listener
something: words they never hear, words in an order that confuses, a section they can't jump
to, a picture or table they can't follow, or something that misleads them.

Not problems:
{NOT_PROBLEMS}
{LEVELS_ELSEWHERE}

Reply with only JSON:
{{"problems": [{{"page": 3, "kind": "{'" | "'.join(PAGE_KINDS)}", "quote": "the exact words on
the page it concerns", "problem": "what a listener gets wrong", "fix": "what should be spoken
instead"}}]}}
An empty list means every page passes."""

# The second reading of a page asks about what the first one, which compares
# words, tends to pass over.
SECOND_READING = """\
Someone has compared the words on this page with what is spoken. Now check how they are set out.
Indents, lines, columns and sizes reach a listener only through the marks in the spoken text, so
go down the page in the picture and look for the marks of each thing that is set out in a way that
means something:
- Items set in under another item: is their list set in under it?
- Lines that end where their author ended them: is each heard as a line, or do they run together?
- A table: heard across, does each row say one thing, or are texts that each run on down the page mixed
  line by line? Are its header row and its header column marked, and is each cell in its place?
- What works as a heading: is it marked as one, and is nothing else?
- What stands apart, such as a box, a column or a note: is it heard whole, and where it belongs?
- A picture or a chart: does its description give a listener what a reader takes from it?
Report what is lost, and any wrong words you notice, with the same JSON."""

DOCUMENT_REVIEW_PROMPT = f"""\
You check the document-wide parts of a PDF for a blind reader: its title, its language, its
heading outline and its bookmarks. You get the first page's picture, the pages small and
numbered, the whole outline, the bookmarks, and how much of each page is marked as being in
another language than the document's. The bookmarks follow the headings unless someone
decided otherwise.

Use the small pages to see what each heading in the outline is where it is printed: which ones
look alike, what each one heads, and which only repeat a running header. Every heading in the
outline is real text in the file, whatever it looks like in the picture.

You may also be told how each page is put together. Pages that hold the same kind of thing, such
as the pages of one long list of names, are spoken in the same way: not each name by itself on
one and all of them in a single paragraph on the next. Look at such pages in the pictures. Where
they are spoken in different ways, decide by the rules below which way serves a listener, and
report each page that isn't spoken so, with the way it should be, even if that is most of them.
You may be told what was wrong with how a page was put together before it was changed: pages
like it may still have the same thing wrong. Pages that hold different things are put together
differently, and that is right.

{ACCESSIBILITY_RULES}

Report a problem only when it would cost a listener something: a title that doesn't identify the
document (a file name, the wrong title, run-together words), the wrong language, an outline
where sections of the same rank have different levels or a part sits under the wrong section,
headings that are clearly not headings, a running header or footer that is listed as spoken
on some pages and silent on others, or pages alike that are spoken in different ways. Matters of
taste are not problems.

Reply with only JSON:
{{"problems": [{{"page": 1, "kind": "title" | "language" | "heading" | "bookmarks" | "order" |
"list" | "table" | "other",
"quote": "the exact words it concerns", "problem": "what is wrong", "fix": "what it should be"}}]}}
An empty list means it passes."""

def _arbiter_prompt(*, whole: bool) -> str:
    """The judge's instructions, for a report about a page or the whole document."""
    where, not_problems = (
        ("in a document", NOT_PROBLEMS) if whole else ("on a page", f"{NOT_PROBLEMS}\n{LEVELS_ELSEWHERE}")
    )
    return f"""\
A reviewer reported a problem with a PDF for a blind reader. You have not seen it before. Decide
whether it is real, from the page's picture and the exact words a screen reader speaks for it.

{ACCESSIBILITY_RULES}

{SPOKEN_FORM}

These are not real problems {where}:
{not_problems}

Reply with only JSON: {{"real": true or false, "undoes": true or false, "why": "one sentence"}}
"real" is true if leaving it as it is would cost a listener something, whether or not it can be
fixed. "undoes" is true if fixing
it would undo an earlier change you are told about."""

NO_MEANING = "\u25af"
# Who found a problem the file itself shows, beside the reviewing models.
CHECKS = "check"
# Characters of what the checks quote that a fixer or a person is given.
QUOTED = 300
UNREADABLE_SYMBOL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd\ufffe\ufeff\ue000-\uf8ff]+")


@dataclass
class Problem:
    """One thing a reviewer says a listener would get wrong."""

    page: int | None  # zero-based; None for the document as a whole
    kind: str
    quote: str
    problem: str
    fix: str
    models: set[str] = field(default_factory=set)
    id: str = ""
    # The page named in a report about the document as a whole.
    about: int | None = None

    @property
    def where(self) -> int | None:
        return self.about if self.page is None else self.page

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "page": None if self.page is None else self.page + 1,
            "kind": self.kind,
            # The checks quote all the words that are missing, which can be a page of them.
            "quote": _beginning(self.quote) if CHECKS in self.models else self.quote,
            "problem": self.problem,
            "fix": self.fix,
            "models": sorted(self.models),
        }


def _beginning(quote: str) -> str:
    return quote if len(quote) <= QUOTED else f"{quote[:QUOTED]}…"


class ReviewUnreadable(Exception):
    """A reviewer answered each time it was asked, and none could be read."""


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", line_key(text)))


def spoken_for_review(text: str) -> str:
    """The spoken text with characters that have no meaning, which would be
    invisible to a model as well, shown as one mark."""
    return UNREADABLE_SYMBOL.sub(NO_MEANING, text)


# A table cell with nothing in it, and a row of them, said over and over.
# Those of a table inside another's cell have a space between them, not a new line.
_EMPTY_CELLS = re.compile(r"(?P<one><(?P<tag>t[dh])></(?P=tag)>)(?: ?(?P=one))+")
_EMPTY_ROWS = re.compile(r"(?P<one><tr>(?: ?<(?P<tag>t[dh])></(?P=tag)>|<!-- \d+ more empty cells -->)+</tr>\n*)(?: ?(?P=one))+")


def with_empties_counted(text: str) -> str:
    """The spoken text with each run of the same empty cell or row given once
    and its others counted, where that is shorter."""
    def counted(kind: str) -> Callable[[re.Match[str]], str]:
        def short(run: re.Match[str]) -> str:
            one, more = run["one"], run[0].count(run["one"]) - 1
            after = one[len(one.rstrip()):]
            return min(run[0], f"{one}<!-- {more} more empty {kind} -->{after}", key=len)
        return short

    return _EMPTY_ROWS.sub(counted("rows"), _EMPTY_CELLS.sub(counted("cells"), text))


# The marks the screen reader text (structure_text.py) adds of its own: the
# tags of tables, of lists in cells, of links and of languages, those where
# text runs over a page, and the marks that begin heading and list lines.
# One that is printed has a backslash before it.
_BLOCK_MARK = re.compile(r"\s*(?<!\\)</?(?:ul|ol|li|p|h[1-6]|table|thead|tbody|tfoot|tr|th|td|continues|continued|new|list|contents)\b[^>]*>\s*|<!-- \d+ more empty (?:cells|rows) -->")
_INLINE_MARK = re.compile(r"(?<!\\)(?:</?link>|<lang [^>]*>|</lang>)| ?\[Field \d+: [^\]]*\]")
_LINE_MARK = re.compile(r"^[ \t]*(?:(?:#{1,6}|-) |\\(?=(?:#{1,6}|-) ))", re.MULTILINE)
_PRINTED_TAG = re.compile(r"\\(?=</?[a-z])")


def without_marks(text: str) -> str:
    """Spoken text, or a quote of it, without the marks the reader adds."""
    text = _BLOCK_MARK.sub(" ", _LINE_MARK.sub("", text))
    return _PRINTED_TAG.sub("", _INLINE_MARK.sub("", text))


def page_digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, default=str).encode()).hexdigest()


def read_json(text: str) -> dict[str, Any] | None:
    """The first JSON object in a reply, or None."""
    start = text.find("{")
    while start != -1:
        try:
            parsed, _ = json.JSONDecoder().raw_decode(text[start:])
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        return parsed if isinstance(parsed, dict) else None
    return None


def parse_problems(
    text: str, *, pages: list[int] | None, model: str
) -> list[Problem] | None:
    """The problems in a reviewer's reply; None when the reply can't be used."""
    parsed = read_json(text)
    raw = parsed.get("problems") if parsed is not None else None
    if not isinstance(raw, list):
        return None
    problems = []
    for item in raw:
        if not isinstance(item, dict) or not str(item.get("problem") or "").strip():
            return None
        number = item.get("page")
        named = number - 1 if isinstance(number, int) else None
        page: int | None = None
        if pages is not None:
            page = named
            if page not in pages:
                if len(pages) > 1:
                    return None
                page = pages[0]
        kind = str(item.get("kind") or "other")
        problems.append(
            Problem(
                page=page,
                kind=kind if kind in PROBLEM_KINDS else "other",
                quote=str(item.get("quote") or "").strip(),
                problem=str(item["problem"]).strip(),
                fix=str(item.get("fix") or "").strip(),
                models={model},
                about=named if pages is None else None,
            )
        )
    return problems


# Reports about what the letters on the page are.
WORD_KINDS = frozenset({"wrong_words", "missing_text", "math"})


def alike(one: Problem, other: Problem) -> bool:
    """Whether two reports say the same kind of thing about the same words.
    Two about the document may name different pages."""
    if (one.page, one.kind) != (other.page, other.kind):
        return False
    mine, theirs = _words(one.quote), _words(other.quote)
    if not mine or not theirs:
        return mine == theirs and _words(one.problem) == _words(other.problem)
    return mine in theirs or theirs in mine


def overlapping(one: Problem, other: Problem) -> bool:
    """Whether two reports say the same kind of thing about the same words of
    the same page. A line printed on every page is what reports on quite
    different things quote, so what was decided for one page says nothing of
    another."""
    return one.about == other.about and alike(one, other)


def same_problem(one: Problem, other: Problem) -> bool:
    """Whether two reports are about the same thing. One on the letters of a
    whole sentence is not one on a single word of it, which can be wrong when
    the first was mistaken."""
    return overlapping(one, other) and (
        one.kind not in WORD_KINDS or _words(one.quote) == _words(other.quote)
    )


def same_words(one: Problem, other: Problem) -> bool:
    """Whether two reports are about the same words in the same part of the document."""
    if None not in (one.where, other.where) and one.where != other.where:
        return False
    mine, theirs = _words(one.quote), _words(other.quote)
    return bool(mine and theirs) and (mine in theirs or theirs in mine)


def merge_problems(found: Iterable[Problem]) -> list[Problem]:
    """One entry for a problem two reviewers describe about the same words. Two
    that one reviewer reports are two."""
    merged: list[Problem] = []
    for problem in found:
        match = next(
            (
                other
                for other in merged
                if same_problem(problem, other)
                or (overlapping(problem, other) and not problem.models & other.models)
            ),
            None,
        )
        if match is None:
            merged.append(problem)
        else:
            match.models |= problem.models
    return merged


# How long a model may think before its answer begins. Honest work on a dense
# page took up to 104 seconds in December 2026, so this is only for one that goes
# round in circles; it is as long as the Gateway gave a whole answer. Once the
# answer has begun it may take as long as it needs.
THINKING_SECONDS = 240
# A connection with nothing on it for so long is dead.
SILENT_SECONDS = 60

# The setting Inkling's maker trained, tested and serves it at. Makers of other
# thinking models warn that lower settings can make a model repeat itself
# without end.
TEMPERATURE = 1.0


async def chat(
    client: LlmClient, messages: list[dict[str, Any]], *, effort: str, **options: Any
) -> dict[str, Any]:
    """One answer, however long it takes to write. A model still thinking at
    the time limit is asked again to think as little as it can. That is only
    a request to this model, so the same limit holds. An answer that broke off
    is asked for again too."""
    try:
        return await client.chat_completion(
            messages, temperature=TEMPERATURE, reasoning_effort=effort, **options
        )
    except (StillThinking, httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
        if effort == "none":
            raise
        logger.warning("%s gave no whole answer (%s); asking again", client.model, type(exc).__name__)
    return await client.chat_completion(
        messages, temperature=TEMPERATURE, reasoning_effort="none", **options
    )


async def ask(
    client: LlmClient,
    system: str,
    content: list[dict[str, Any]],
    *,
    effort: str,
    conversation: str | None = None,
) -> str:
    response = await chat(
        client,
        [{"role": "system", "content": system}, {"role": "user", "content": content}],
        effort=effort,
        conversation=conversation,
    )
    return str(response["choices"][0]["message"].get("content") or "")


READ_ATTEMPTS = 3


async def review_with(
    client: LlmClient,
    system: str,
    content: list[dict[str, Any]],
    *,
    pages: list[int] | None,
    effort: str,
    conversation: str | None = None,
) -> list[Problem] | None:
    """One reviewer's problems, or None when the service gave no answer.

    ReviewUnreadable is for answers that can't be read. Those are paid for, and
    asking again about the same page is likely to bring more of them.
    """
    for attempt in range(READ_ATTEMPTS):
        blocks = content if attempt == 0 else [
            *content,
            {"type": "text", "text": "Reply with only the JSON object described, and nothing else."},
        ]
        try:
            answer = await ask(client, system, blocks, effort=effort, conversation=conversation)
            problems = parse_problems(answer, pages=pages, model=client.model)
        except (ModelAccessRefused, asyncio.CancelledError):
            raise
        except Exception as exc:  # noqa: BLE001
            # The client has already retried what can be retried.
            logger.warning("Reviewer %s failed: %r", client.model, exc)
            return None
        if problems is not None:
            return problems
    logger.warning("Reviewer %s gave no readable answer", client.model)
    raise ReviewUnreadable(client.model)


WHOLE_WORDS_PROMPT = f"""\
A document breaks each of these words at the end of a line, with a hyphen there. "{BREAK}" marks
where the line ends.

Write every one of them, in the same order, as it would be printed in the middle of a line.
Without the hyphen when it is there only because the line ends: "evalu-{BREAK}ation" is
"evaluation". With it when it belongs there, as in a compound, a name, a code, a range or a web
address: "well-{BREAK}known" is "well-known". Change nothing else, not even a misspelling.

Reply with only a JSON object: {{"words": ["evaluation", "well-known"]}}"""

# How many words one request asks about, so that a long document's are asked about side by side.
WORDS_AT_ONCE = 100


async def whole_words(client: LlmClient, broken: list[str], *, effort: str) -> list[str]:
    """Those of a document's broken words (see PdfiumText.broken_words) whose
    hyphen is only there because the line ends, which the file does not say.
    A word there is no readable answer about keeps its hyphen."""

    async def ask_about(words: list[str]) -> list[str]:
        for _ in range(READ_ATTEMPTS):
            try:
                content = [{"type": "text", "text": "\n".join(words)}]
                parsed = read_json(await ask(client, WHOLE_WORDS_PROMPT, content, effort=effort))
            except (ModelAccessRefused, asyncio.CancelledError):
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("%s did not say which words are whole: %r", client.model, exc)
                break
            if parsed is not None and isinstance(parsed.get("words"), list):
                return [str(word) for word in parsed["words"]]
        return []

    answers = await asyncio.gather(*(ask_about(list(words)) for words in batched(broken, WORDS_AT_ONCE)))
    written = {word for answer in answers for word in answer}
    return [
        word
        for word in broken
        if word.replace(f"-{BREAK}", "") in written and word.replace(BREAK, "") not in written
    ]


@dataclass(frozen=True)
class Opinion:
    """What a model that did not report a problem makes of it."""

    real: bool
    why: str
    undoes: bool = False  # whether fixing it would undo an earlier change


async def arbitrate(
    client: LlmClient,
    content: list[dict[str, Any]],
    *,
    effort: str,
    whole: bool = False,
    conversation: str | None = None,
) -> Opinion:
    """Whether a disputed problem, on a page or in the ``whole`` document, is
    real. No readable answer keeps it."""
    prompt = _arbiter_prompt(whole=whole)
    for _ in range(READ_ATTEMPTS):
        try:
            answer = await ask(client, prompt, content, effort=effort, conversation=conversation)
            parsed = read_json(answer)
        except (ModelAccessRefused, asyncio.CancelledError):
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Arbiter %s failed: %r", client.model, exc)
            break
        if parsed is not None and isinstance(parsed.get("real"), bool):
            return Opinion(parsed["real"], str(parsed.get("why") or ""), parsed.get("undoes") is True)
    return Opinion(True, "no readable answer")
