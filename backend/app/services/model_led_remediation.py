"""Model-led remediation: fix every page, have two models check it, and repeat.

1. The tagger makes a draft, and the file it makes is read back.
2. Each page goes at its own pace. A fixer sees it and changes the plan with
   tools, as many calls as it needs. The file is made again and read back. Its
   own checks and a fast reviewing model look at it, and every problem goes back
   to a fixer. The model does not know how the page was made.
3. The whole document's title, language and outline go the same way.
4. A second, slower model reads each page in full once the first has passed it,
   while other pages and the outline are still being worked on, and then the
   outline. What it finds is checked by the first model and then fixed. The
   first model reads the result, and says whether each problem is gone.

If the person's model budget or the time for the PDF runs out, the pages that
have passed are kept, and the others go to a person as they are. A document with
none that passed fails.

There is no limit on turns or rounds. Work stops only when it stops helping: a
fixer that keeps repeating the same call from the same state is ended, and a
page that keeps a problem through three rounds without improving goes to a person
in its best form, with what is still wrong named.

A reviewer's mistake cannot hold a document. A problem that outlives a fix is
confirmed by a model that did not report it. So is one that would undo an
earlier fix: that decides between the two, and both sides are told.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field, replace
from difflib import unified_diff
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings
from app.pipeline.alt_text import AltTextResult
from app.services.changed_numbers import changed_numbers
from app.services.llm_client import (
    BUSY_RETRIES,
    LlmClient,
    ModelAccessRefused,
    go_on_without_models,
    make_llm_client_with_overrides,
)
from app.services.model_led_plan import Change, RemediationPlan, said_for
from app.services.model_led_review import (
    ACCESSIBILITY_RULES,
    CHECKS,
    DOCUMENT_KINDS,
    DOCUMENT_REVIEW_PROMPT,
    PAGE_REVIEW_PROMPT,
    SECOND_READING,
    SILENT_SECONDS,
    SPOKEN_FORM,
    THINKING_SECONDS,
    WORD_KINDS,
    Opinion,
    Problem,
    ReviewUnreadable,
    alike,
    arbitrate,
    chat,
    merge_problems,
    overlapping,
    page_digest,
    review_with,
    same_problem,
    same_words,
    whole_words,
)
from app.services.model_led_tools import (
    CANNOT_FIX_TOOL,
    DISPUTE_TOOL,
    DOCUMENT_TOOLS,
    PAGE_TOOLS,
    ToolError,
    pages_from_one,
    run_tool,
)
from app.services.unspoken_text import broken_words

logger = logging.getLogger(__name__)

# Rounds that leave a page no better, with a problem it has had before, until it
# goes to a person.
STUCK_ROUNDS = 3
# The same call from the same state: told at the second, refused at the third.
REPEATS = 3
# Pictures in one conversation before it restarts from the current state.
MAX_IMAGES = 16
# What Workers AI charges for Inkling to read something for the first time, as a
# multiple of what it charges to read it again ($0.30 and $0.10 a million tokens).
FIRST_READING_COSTS = 3
# The Gateway refuses a request over 16 MiB; this leaves room for the rest of one.
PICTURE_BYTES = 12_000_000
# Workers AI refuses a request to Inkling that has more pictures than this.
PICTURES_IN_A_REQUEST = 32
EMPTY_REPLIES = 3
# A request that is wrong as it stands, or too large.
REFUSED_AS_SENT = {400, 413}
# What an answer says when it did something else than was asked, or less. Whoever
# finished in the same reply has not seen it.
TO_LOOK_AT = (
    "errors", "changed_nothing", "not_in_the_file", "still_spoken", "nothing_replaced", "not_joined",
    "level_in_the_file", "no_longer_heard", "no_longer_described", "still_heard", "no_such_fields",
)
# Calls that need no answer before the next step. The others show something, or
# make an element whose id a later call may need.
COMPLETE_IN_ONE_TURN = {
    "reorder_page_elements",
    "update_elements",
    "update_table",
    "mark_language",
    "replace_words",
    "keep_silent",
    "set_link_labels",
    "update_form_fields",
    "set_title",
    "set_language",
    "bulk_update_elements",
    "set_bookmark_plan",
    "set_page_labels",
    DISPUTE_TOOL["function"]["name"],
    CANNOT_FIX_TOOL["function"]["name"],
}

SAME_BOOKMARKS = (
    "One for every heading, in the same order, saying exactly the heading's words, at its level and going to its page. "
    "They change whenever the headings do."
)

HELD_LEVELS = (
    "A PDF's first heading is level 1, and each one after goes at most one level deeper than the heading it comes "
    "under, so these can be no deeper where they are read now. If a heading that belongs above one is read after "
    "it, the order is what is wrong:"
)

OTHER_LANGUAGES = "Marked as being in another language than the document's, so read in that language's voice:"

# How much of a line a fixer has seen before it is shown again, in characters.
SEEN_BEFORE = 80
IN_ANOTHER_ORDER = (
    "The file has the words of these cells in another order than you wrote them, and they are read as the file has "
    "them. Where that would confuse a listener, give the cell the words in the right order as `actual_text`:"
)

NOT_HEARD = "These were given words that the file does not say:"
NOTHING_READS_DIFFERENTLY = "After your changes, everything is read exactly as it was before them."

NOTE_BEFORE_RESTART = (
    "You are about to begin again from how things stand now, without this conversation. Write what you "
    "will need from it: what you tried and what came of it, what you found out, and what is still wrong. "
    "Reply with only that, and call no tool."
)

PUT_TOGETHER = (
    "How each page is put together, as it is spoken now, with the most letters heard without a break in brackets:"
)

MADE_OTHERWISE = (
    "What was wrong with how these pages were put together, and has been worked on since. Pages like "
    "them may still have it wrong:"
)

SPOKEN_AGAIN = "Printed in the same place on several pages, and spoken on some but silent on others:"

MISSED_LINES = (
    "The layout step missed these lines, so each is an element by itself, with no word on which "
    "belong together: {ids}. Join those that are one paragraph or one item, with each other or "
    "with what they go on from."
)
JOINED_PIECES = (
    "The layout step joined pieces that stand apart on the page into each of these elements: {ids}. "
    "Keep those in which one text goes on, as from one column into the next. Split those whose "
    "pieces are separate things, such as two labels side by side."
)
PRINTED_BEFORE = (
    "These are printed in the same place on an earlier page too: {ids}. A running header or footer, "
    "letterhead and its logos included, is spoken on the first page that has it and is an artifact "
    "on the others. Keep what is this page's own content, such as a form printed twice."
)
RECOGNIZED = (
    "The words of these elements were read from the picture by text recognition, which takes letters, "
    "figures and marks for others and leaves some out: {ids}. When each holds what it should, read it "
    "in the picture and write all its words as they are printed there as its `actual_text`, also "
    "where nothing changes."
)
RECOGNIZED_TABLES = (
    "The words in these tables were read from the picture by text recognition, which takes letters, "
    "figures and marks for others: {ids}. Compare each cell with the picture, and write those that are "
    "wrong as they are printed there: single ones with update_cells, or the whole table with write_table, "
    "which can set its rows and columns right as well. What you write in them is what is spoken."
)
WORDS_IN_PICTURES = (
    "The file has the words inside these pictures as text, given as their `text_inside`: {ids}. Look "
    "at each and decide first how a listener should take it in. What is there to be read, such as a "
    "table, a form or running text, gets elements of its own in the order it is read, with write_table, "
    "add_element, and add_drawn_element for words the file lacks; the picture's description then says "
    "only what those leave out, or it is decorative. Words that only label a picture, as in a chart, a "
    "diagram or a logo, go in its description, with `text_in_description` set."
)
ROW_HEADERS = (
    "No column of these tables is marked as a header: {ids}. A listener deep in a table is told "
    "the header of the row as well as of the column. Where a column says what each row is about, "
    "set `header_cols`, and 0 where none does."
)
FORMULAS = (
    "These formulas are spoken as the file's loose characters, which lose what is a power, an "
    "index, a fraction or a bar over a letter: {ids}. Write the `actual_text` of each from the "
    "picture, in words, as a person would read it aloud in the document's language."
)
RAISED = (
    "These are printed small and raised, after the ^, but heard as if they stood on the line: {words}. "
    "Where that changes what is said, as it does for a power, give what is heard in words with replace_words."
)
FIELD_NAMES = (
    "A listener hears only a form field's name to know what goes in it, and the names in the file "
    "are often codes, or part of a label. Write the `tooltip` of each of these form fields, as in "
    "the rules, also where it stays the same: {numbers}. In a table, name its column and its row, and "
    "elsewhere which person, job or part of the form it is for if another has the same label."
)

Place = int | None  # a zero-based page, or None for the document as a whole

FIXER_PROMPT = f"""\
You make PDFs read well in a screen reader. You change how a page is tagged, never how it looks.

{ACCESSIBILITY_RULES}

You get two pictures of each page, as it looks and with every element boxed and numbered (and
every form field: F3 is form field 3), then the elements in the order they are read, what a
screen reader says for the page now, and any text it never says. Pages count from 1. Boxes are
[left, top, right, bottom] from 0 to 1000. An element laid out in several places has
`more_boxes`, with the same number.
Text with no element of its own is listed by line: `3:4 Total` is line 3:4, and `3:4-3:9 Total | 5 |
0 | 2 | 0 | 7` is lines 3:4 to 3:9, printed along one row. Give `line_ids` the same way: one line, or
a run from the first line you mean to the last, over as many rows as you need ("3:4-3:52").
`same_on_pages` lists the other pages with the same words, though not always the same numbers, or
the same picture, in the same place.
`line_drawn_between` lists table cells with an upright line, or the edge of a colored box, drawn
between their words. If the picture shows it dividing two columns, those words are different cells.

{SPOKEN_FORM}

How to work:
- Look at the picture first and decide how the page should be read aloud. Then compare that
  with what is spoken now, from the top of the page to the bottom.
- Change only what is wrong. The draft is often right.
- Make every change the page needs in one turn, and call `finish` in that same turn. The file is
  then made and checked for you, and anything still wrong comes back to you. To see the effect
  of your changes first, ask for it with `inspect_pages` in the same turn. You can take as many
  turns as you need.
- Account for every line listed as never spoken: speak it, or say why it should stay silent.
  Words you can see that are in no list and no element are drawn, or part of an image:
  add_drawn_element.
- Zoom in when you can't read something. Never guess at words, numbers or names. Ask for every
  look you need in the same turn, such as one zoom for each part of a dense page.
- The first heading in the file is always spoken as level 1, and a skipped level is closed up,
  so set the levels you mean and check the result.
- If you are given problems, fix the cause of every one before you finish. If the page already
  does what it should, dispute the problem. If a problem is real but these tools can't fix it,
  say so with `cannot_fix`, and a person will check it. Don't make a change you think is wrong to
  satisfy a reviewer.
- If nothing needs changing, just call `finish`."""


def _is_spoken_so(quote: str, reading: str) -> bool:
    """Whether a page is still read as a report quotes it, down to how deep a
    list item or a heading that the quote begins with is."""
    quote = quote.strip()
    return re.search(("^" if quote[:1] in {"-", "#"} else "") + re.escape(quote), reading, re.MULTILINE) is not None


def _on_one_makeup(one: Problem, other: Problem) -> bool:
    """Whether one of these reports is about how a page is put together, and
    the other compares that page with the ones like it. They quote different
    words, but what puts one right may undo the other."""
    own, compared = (one, other) if other.about is not None else (other, one)
    return (
        # Its reports on headings are about the outline.
        compared.kind in {*ON_ONE_PAGE, "other"}
        and own.about is None
        and own.page is not None
        and own.page == compared.about
        and own.kind in MAKEUP_KINDS
    )


@dataclass
class HarnessRemediationResult:
    structure_json: dict[str, Any]
    alt_texts: list[AltTextResult]
    audit: dict[str, Any] = field(default_factory=dict)


@dataclass
class FixerRun:
    """How one fixer's turn at a page or the document went."""

    places: Section
    turns: int = 0
    ended: str = "finished"  # or "repeating", "silent", "failed"
    summary: str = ""
    # Each of its places, as the fixer was last shown it.
    shown: dict[Place, str] = field(default_factory=dict)
    # What it was last told it gave the file to say that is not heard.
    unheard: list[str] = field(default_factory=list)


# Pages one fixer looks after together, or (None,) for the document as a whole.
Section = tuple[Place, ...]

# Reports about how a page is put together, which its makeup shows.
MAKEUP_KINDS = frozenset({"order", "heading", "list", "table"})
# Those that, from the document's reader too, are about the one page they name.
# A heading's are about the outline.
ON_ONE_PAGE = MAKEUP_KINDS - {"heading"}


@dataclass
class Best:
    """A section's best version so far, and how long ago it was reached."""

    # Reviews still to pass, then problems.
    score: tuple[int, int]
    pages: dict[int, dict[str, Any]]
    # The title, language and bookmarks, for the document as a whole.
    document: dict[str, Any]
    rounds_since: int = 0


async def at_once[T](*work: Awaitable[T]) -> list[T]:
    """Do these at the same time. If one fails, the rest have ended before the
    failure is passed on, so nothing goes on changing the plan."""
    tasks = [asyncio.ensure_future(each) for each in work]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def count_images(messages: list[dict[str, Any]]) -> int:
    return sum(
        block.get("type") == "image_url"
        for message in messages
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if isinstance(block, dict)
    )


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _image(uri: str) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": uri}}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _shorten(line: str) -> str:
    return line if len(line) <= SEEN_BEFORE else f"{line[:SEEN_BEFORE]}…"


def _by_line(items: Iterable[Any]) -> str:
    """Each on a line of its own, so that a change to one changes one line."""
    return "\n".join(map(_json, items))


def _lines(lines: dict[str, str]) -> str:
    return "\n".join(f"{ids} {text}" for ids, text in lines.items())


def _never_spoken(note: dict[str, Any]) -> str:
    """Some of the lines of a page that are never spoken (see undecided_note)."""
    holder = note["hidden_by_element"]
    where = "In no element" if holder is None else f"In element {holder}, which is silent"
    alone = ", and printed on no other page" if note["printed_on_no_other_page"] else ""
    return f"{where}{alone}:\n{_lines(note['lines'])}"


def _difference(name: str, was: str, now: str) -> str:
    """How a text differs from what it was, or the whole of it when that is
    shorter. What a fixer has been shown already is only named by how it begins."""
    changes = [*unified_diff(was.splitlines(), now.splitlines(), n=1, lineterm="")][2:]
    different = "\n".join(line if line.startswith("+") else _shorten(line) for line in changes)
    if len(different) >= len(now):
        return now
    return (
        f"What is different in {name}. A line that begins with + is new, and one with - is gone. "
        f"Only the start of a line you have seen before is shown:\n{different}"
    )


@dataclass
class Left:
    """A problem a fixer said is real but can't be fixed, and why."""

    problem: Problem
    reason: str
    # How its place was when that was said.
    state: str


class Reviewers:
    """The models that check the file, and what each has said so far.

    The first reader reads a page again whenever what a listener hears on it
    has changed. The others, which can be the same model again, each read a
    page in full once, when the readers before have passed it. A reader finds
    something new to object to each time it is asked, so after a change they
    are only asked whether what they reported is still wrong.

    A verdict belongs to the exact words and silences it was given for.
    """

    def __init__(
        self,
        plan: RemediationPlan,
        clients: list[LlmClient],
        effort: str,
        judge: LlmClient | None = None,
    ):
        self.plan = plan
        self.clients = clients
        self.effort = effort
        # Decides whether reported problems are real, when set.
        self.judge = judge
        self._verdicts: dict[tuple[Place, str, int], list[Problem]] = {}
        # How the rest of the document was when a page's problems were reported.
        self._around: dict[tuple[Place, str, int], str] = {}
        # Whether the pages can be compared: until each has been fixed, they
        # differ because nobody has got to them.
        self.pages_are_done = False
        # How many of the document's reports have gone to the page they are about.
        self.handed_on = 0
        # What each reader found wrong with each place when it last looked.
        self._found: dict[tuple[Place, int], list[Problem]] = {}
        # Problems a fresh reader decided were real, each with the state of its
        # place that was decided about, and those it decided were not.
        self.confirmed: list[tuple[Problem, str]] = []
        self.settled: list[Problem] = []
        # What a person checks, unless a fixer of the pages around it can fix it.
        self.left: list[Left] = []
        # Readers whose answers about a place, as it was then, could not be read.
        self._unreadable: set[tuple[Place, str, int]] = set()
        # Every problem a fixer has been given.
        self.worked_on: list[Problem] = []
        # What has been decided, by page, so it is not reported again.
        self.decisions: list[tuple[Place, str]] = []
        self._session = uuid.uuid4().hex

    def conversation(self, place: Place) -> str:
        """The name that everything asked about a place goes under. A fixer sends
        the same page again with every turn, and so do the readers after it."""
        return f"{self._session}-{'document' if place is None else place}"

    @property
    def answered(self) -> bool:
        return bool(self._found or self._unreadable)

    def last_read(self) -> dict[str, int]:
        """How many pages have been read, and the problems each had at its last reading."""
        return {
            "pages_read": len({place for place, _ in self._found if place is not None}),
            "problems": sum(len(problems) for problems in self._found.values()),
        }

    def closed(self, problem: Problem) -> bool:
        """Whether a problem has been decided, or left for a person."""
        return any(same_problem(problem, s) for s in self.settled) or any(
            overlapping(problem, left.problem) for left in self.left
        )

    def seen_before(self, problem: Problem, seen: Iterable[Problem]) -> bool:
        """Whether something like it was reported or decided before, so that
        it takes a second opinion to know if this is another problem."""
        decided = [*self.settled, *(left.problem for left in self.left)]
        return bool(self.earlier(problem)) or any(alike(problem, was) for was in [*seen, *decided])

    def leave(self, problem: Problem, reason: str) -> None:
        """Leave a problem for a person, as a fixer says it can't be fixed."""
        if self.closed(problem):
            return
        self.left.append(Left(problem, reason.strip(), self._digest(problem.where, found=True)))
        self.decisions.append((problem.where, self._for_a_person(problem)))

    @staticmethod
    def _for_a_person(problem: Problem) -> str:
        return f'- "{problem.quote}": {problem.problem} A person will check this.'

    async def take_back(self, page: int) -> list[Left]:
        """Problems left on a page that are still wrong, to be worked on again."""
        taken = [left for left in self.left if left.problem.page == page]
        self.left = [left for left in self.left if left.problem.page != page]
        for left in taken:
            note = (left.problem.where, self._for_a_person(left.problem))
            self.decisions = [made for made in self.decisions if made != note]
        now = self._digest(page, found=True)
        changed = [left for left in taken if left.state != now]
        still = await self.still_wrong([left.problem for left in changed])
        return [left for left in taken if left not in changed or left.problem in still]

    def _digest(self, place: Place, *, found: bool) -> str:
        """What a verdict that ``found`` problems, or none, was given for.

        Heading levels are judged with the whole outline, so a page that passed
        still passes when only they change. A report stands only while the page
        is just as it was: a reader may have reported a level, and one that is
        put right has to be read again to be seen as right."""
        if place is not None:
            return self.plan.page_review_digest(place, levels=found)
        structure = self.plan.structure
        return page_digest(
            structure.get("title"), structure.get("language"), self.plan.outline(), self.plan.bookmarks,
            self.plan.spoken_again(), self.plan.other_languages_note(), self._makeup(),
        )

    def _makeup(self) -> str:
        return self.plan.makeup_note() if self.pages_are_done and self.plan.page_count > 1 else ""

    def places(self) -> list[Place]:
        return [*range(self.plan.page_count), None]

    def verdicts(self, place: Place) -> dict[int, list[Problem]]:
        """What each reader, by its turn, says about this place as it is now."""
        now = [self._digest(place, found=found) for found in (True, False)]
        return {
            reader: self._verdicts[key]
            for reader in range(len(self.clients))
            if (key := next((k for d in now if (k := (place, d, reader)) in self._verdicts), None))
        }

    def unreviewed(self) -> list[Place]:
        """Places no model has given a readable answer about."""
        return [p for p in self.places() if not self.verdicts(p)] if self.clients else []

    def not_passed(self) -> list[Place]:
        """Places that some reader has not passed, or that still have a problem."""
        return [p for p in self.places() if not self.clients or self.score((p,)) != (0, 0)]

    async def review(self, places: Iterable[Place], *, first_only: bool = False) -> None:
        """Have these places read, each reader starting once nothing the ones
        before it found is left."""
        places = list(places)
        handed_on = self.handed_on
        for reader in range(min(1, len(self.clients)) if first_only else len(self.clients)):
            await at_once(
                *(
                    self._read(reader, place) if reader not in self.verdicts(place) else self._look_again(reader, place)
                    for place in places
                )
            )
            # What was handed on will change the document before it is read again.
            if self.problems(places) or self.handed_on > handed_on:
                return

    def _hand_on(self, reader: int, found: list[Problem], pages: dict[int, str]) -> list[Problem]:
        """Give each page what the document's reader said of how that page is
        put together, and return the rest. Whoever looks after the page has its
        words, and whoever looks after the document sees it small. ``pages`` has
        what each page was when it was read."""
        rest = []
        for problem in found:
            page = problem.about
            if problem.kind not in ON_ONE_PAGE or page not in pages or self.closed(problem):
                rest.append(problem)
                continue
            handed = replace(problem, page=page)
            if self.closed(handed):
                continue
            self.handed_on += 1
            key = (page, pages[page], reader)
            self._verdicts[key] = [*self._verdicts.get(key, []), handed]
            self._around[key] = self._surroundings(page)
        return rest

    def _surroundings(self, place: Place) -> str:
        """What a page's reader is shown of the rest of the document."""
        if place is None:
            return ""
        plan = self.plan
        return page_digest(self.outline(), plan.end_of_reading(place - 1), plan.start_of_reading(place + 1))

    async def _look_again(self, reader: int, place: Place) -> None:
        """Ask whether what was reported here still stands, if the page is as
        it was then and the rest of the document isn't: the lines that were
        headings on other pages, and not here, may be none now."""
        key = (place, self._digest(place, found=True), reader)
        now = self._surroundings(place)
        if not self._verdicts.get(key) or self._around.get(key, now) == now:
            return
        left = await self.still_wrong(self._verdicts[key])
        if key in self._verdicts:
            self._verdicts[key], self._around[key] = left, now

    def score(self, places: Collection[Place]) -> tuple[int, int]:
        found = self.problems(places)
        to_pass = sum(
            len(self.clients) - (0 if found.get(place) else len(self.verdicts(place))) for place in places
        )
        return to_pass, sum(map(len, found.values()))

    def outline(self) -> str:
        return "\n".join(
            f"{'#' * h['level']} {h['text']} (page {h['page'] + 1})" for h in self.plan.outline()
        )

    async def page_content(self, page: int) -> list[dict[str, Any]]:
        plan = self.plan
        notes = [
            f"The document's language: {plan.structure.get('language') or '(none)'}",
            f"The whole document's headings, for what is a heading elsewhere:\n{self.outline() or '(none)'}",
            *([f"How page {page} ends, as it is spoken, for what goes on from it:\n{before}"]
              if (before := plan.end_of_reading(page - 1)) else []),
            f"Page {page + 1}, as a screen reader speaks it:\n{plan.reading(page) or '(nothing)'}",
            *([f"How page {page + 2} begins, as it is spoken, for what goes on there:\n{after}"]
              if (after := plan.start_of_reading(page + 1)) else []),
        ]
        if silent := plan.silent_note(page):
            notes.append(
                f"On page {page + 1} but not spoken. A reason is what whoever fixed the page gave, and it can be wrong: "
                f"words that are heard elsewhere, as it may say, are in the spoken text.\n{silent}"
            )
        notes.append(
            f"The links and form fields the file has on page {page + 1}. Anything else that looks "
            "like one is only text, and is spoken as text:\n"
            + (plan.annotation_note(page) or "(none)")
        )
        if divided := await plan.divided_note(page):
            notes.append(
                f"On page {page + 1} these words are spoken as one table cell, and the file draws an "
                "upright line, or the edge of a colored box, between them. See in the picture whether "
                f"it divides two columns, whose words are then different cells:\n{divided}"
            )
        if second := plan.second_header_note(page):
            notes.append(
                f"On page {page + 1} a table goes on from the page before, and this row of it is spoken as "
                "column headers, though the table began with others. See in the picture whether it is a "
                f"header row:\n{second}"
            )
        if await plan.has_recognized_words(page):
            notes.append(
                f"The words that page {page + 1} shows only as part of a picture were read from it by text "
                "recognition, which takes letters, figures and marks for others. Compare each word that is "
                "spoken with the picture, names and numbers too, and report those that differ."
            )
        if raised := await plan.raised_note(page):
            notes.append(
                f"On page {page + 1} these are printed small and raised, after the ^, but heard as if they "
                f"stood on the line. Report those that change what is said, as a power does:\n{raised}"
            )
        if replaced := plan.replaced_note(page):
            notes.append(
                f"On page {page + 1}, these words replace the file's own text. Only garbled symbols, "
                f"lost letters and math read aloud should differ:\n{replaced}"
            )
        if pictures := plan.picture_note(page):
            notes.append(
                f"Pictures on page {page + 1} that hold no text in the file, so any words in them "
                f"can only be spoken as a description:\n{pictures}"
            )
        if described := plan.described_note(page):
            notes.append(
                f"Pictures on page {page + 1} whose words the file has as text, though what is heard is "
                f"this description in their place:\n{described}"
            )
        notes += self.decided(page)
        return [
            _text(f"Page {page + 1} of {plan.page_count}, as it looks:"),
            _image(await plan.clean_image(page)),
            *([_text("The same page, with its form fields numbered. F3 is form field 3:"), _image(fields)]
              if (fields := await plan.fields_image(page)) else []),
            _text("\n\n".join(notes)),
        ]

    def decided(self, place: Place) -> list[str]:
        """What has been decided here, as a note for whoever reads it next."""
        here = [text for page, text in self.decisions if place is None or page in (place, None)]
        return ["Already decided, so not to be reported again:\n" + "\n".join(here)] if here else []

    def changed(self, place: Place) -> list[str]:
        """What was reported here before and worked on since. A reader sees only
        how things are now, so without this it can ask for a change to be
        turned back that another reader asked for."""
        here = [
            " ".join(
                filter(None, (
                    f'- "{was.quote}": {was.problem} It asked for: {was.fix or "a correction"}',
                    self.as_it_is(was),
                ))
            )
            for was in self.worked_on
            if (
                was.page is None
                if place is None
                else was.where == place and was.kind not in DOCUMENT_KINDS
            )
            and not self.closed(was)
        ]
        notes = []
        if here:
            notes.append(
                "Reported before, and worked on since. Report one again if it is still wrong. Ask for "
                "the opposite of one only if the page shows it was a mistake:\n"
                + "\n".join(dict.fromkeys(here))
            )
        if place is None and self._makeup():
            pages = sorted(
                (was.page, f"- page {was.page + 1}: {was.problem} It asked for: {was.fix or 'a correction'}")
                for was in self.worked_on
                if was.page is not None and was.kind in MAKEUP_KINDS and not self.closed(was)
            )
            if pages:
                notes.append(f"{MADE_OTHERWISE}\n" + "\n".join(dict.fromkeys(text for _, text in pages)))
        return notes

    def as_it_is(self, problem: Problem) -> str:
        """What the document's title, language or bookmarks are now. A report
        on one quotes what it was, which may also be the words of a heading."""
        if problem.kind == "bookmarks" and self.plan.bookmarks_are_the_headings():
            return "Each bookmark now says exactly what its heading does."
        if problem.page is not None or problem.kind not in ("title", "language"):
            return ""
        now = self.plan.structure.get(problem.kind)
        return f"The document's {problem.kind} is now " + (f'"{now}".' if now else "not set.")

    async def page_parts(self) -> list[list[tuple[Sequence[int], str]]]:
        """Every page, small, in as few parts as one request can carry, with
        room for the first page and for one a report is about."""
        parts: list[list[tuple[Sequence[int], str]]] = [[]]
        size = 0
        for pages, picture in await self.plan.pages_together(range(self.plan.page_count)):
            if parts[-1] and (
                size + len(picture) > PICTURE_BYTES or len(parts[-1]) == PICTURES_IN_A_REQUEST - 2
            ):
                parts.append([])
                size = 0
            parts[-1].append((pages, picture))
            size += len(picture)
        return parts

    async def document_content(self, part: list[tuple[Sequence[int], str]]) -> list[dict[str, Any]]:
        plan = self.plan
        bookmarks = SAME_BOOKMARKS if plan.bookmarks_are_the_headings() else "\n".join(
            f"{'  ' * (b['level'] - 1)}- {b['title']}"
            + (f" (page {b['page'] + 1})" if b["page"] is not None else " (goes nowhere)")
            for b in plan.bookmarks
        )
        first, last = part[0][0][0] + 1, part[-1][0][-1] + 1
        rest = (
            ""
            if last - first + 1 == plan.page_count
            else " Others have the rest, so report only what concerns these."
        )
        return [
            _text("The first page, as it looks:"),
            _image(await plan.clean_image(0)),
            _text(f"Pages {first} to {last}, small, each under its number.{rest}"),
            *(_image(picture) for _, picture in part),
            _text(
                f"Pages: {plan.page_count}\nFile name: {plan.original_filename}\n"
                f"Title: {plan.structure.get('title') or '(none)'}\n"
                f"Language: {plan.structure.get('language') or '(none)'}\n\n"
                f"Heading outline:\n{self.outline() or '(no headings)'}\n\n"
                f"Bookmarks:\n{bookmarks or '(none)'}"
            ),
            *([_text(f"{HELD_LEVELS}\n{held}")] if (held := plan.held_levels_note()) else []),
            *([_text(f"{SPOKEN_AGAIN}\n{again}")] if (again := _spoken_again(plan)) else []),
            _text(f"{OTHER_LANGUAGES}\n{plan.other_languages_note() or '(none)'}"),
            *([_text(f"{PUT_TOGETHER}\n{makeup}")] if (makeup := self._makeup()) else []),
            *map(_text, self.decided(None)),
        ]

    async def _read(self, reader: int, place: Place) -> None:
        client = self.clients[reader]
        digests = {found: self._digest(place, found=found) for found in (True, False)}
        if (place, digests[True], reader) in self._unreadable:
            return
        around = self._surroundings(place)
        # While pages are still being fixed, what one looks like now is no report on it.
        whole = place is None and bool(self._makeup())
        pages = {page: self._digest(page, found=True) for page in range(self.plan.page_count)} if whole else {}
        before = self._found.get((place, reader))
        if before is not None and reader > 0:
            found = await self.still_wrong(before)
        else:
            try:
                found = await self._ask(client, reader, place)
            except ReviewUnreadable:
                self._unreadable.add((place, digests[True], reader))
                return
        if found and before is None and reader > 0:
            # The first reader saw nothing wrong here. In December 2026 trials
            # four in five such reports were mistaken, and each would have cost
            # a round of fixing and reading.
            await self.confirm(found)
        if found and pages:
            found = self._hand_on(reader, found, pages)
        if found is not None:
            self._verdicts[(place, digests[bool(found)], reader)] = found
            self._around[(place, digests[bool(found)], reader)] = around
            self._found[(place, reader)] = found

    async def _ask(self, client: LlmClient, reader: int, place: Place) -> list[Problem] | None:
        """What a reader finds here, or None when the service gave no answer."""
        if place is not None:
            return await review_with(
                client,
                PAGE_REVIEW_PROMPT,
                [
                    *await self.page_content(place),
                    # Told what was reported before, a reader looks at that and
                    # misses more of the rest. The second reads a page once, and
                    # the judge knows what its reports would undo (see confirm).
                    *map(_text, [SECOND_READING] if reader > 0 else self.changed(place)),
                ],
                pages=[place],
                effort=self.effort,
                conversation=self.conversation(place),
            )
        changed = [*map(_text, self.changed(None))]
        contents = [[*await self.document_content(part), *changed] for part in await self.page_parts()]
        readings = await at_once(
            *(
                review_with(
                    client,
                    DOCUMENT_REVIEW_PROMPT,
                    content,
                    pages=None,
                    effort=self.effort,
                    conversation=self.conversation(None),
                )
                for content in contents
            )
        )
        if any(reading is None for reading in readings):
            return None
        return merge_problems(p for reading in readings for p in reading or [])

    async def still_wrong(self, before: list[Problem]) -> list[Problem]:
        """Which of these problems are left now that the file has changed."""
        left = [p for p in before if not self.closed(p)]

        def since(problem: Problem) -> str:
            changed = "The file has been changed since."
            # What the document's reader quotes can be how the page is put together.
            quoted = problem.page is not None and problem.about is None
            if quoted and not _is_spoken_so(problem.quote, self.plan.reading(problem.page)):
                changed += (
                    " The report quotes how it was spoken then, and it is no longer spoken so: go by how it "
                    "is spoken now, which is above."
                )
            return f"{changed} Say whether this is still wrong as it is now."

        opinions = await at_once(
            *(self._judge(self.judge or self.clients[0], problem, since(problem)) for problem in left)
        )
        return [p for p, opinion in zip(left, opinions, strict=True) if opinion.real]

    def problems(self, places: Collection[Place]) -> dict[Place, list[Problem]]:
        """What is still wrong here, by place: the file's own checks, then reviewers."""
        found: dict[Place, list[Problem]] = {}
        for problem in self.plan.found_by_checks(places):
            found.setdefault(problem.page, []).append(problem)
        for place in places:
            raised = merge_problems(
                # Copies: merging must not edit a stored verdict.
                replace(p, models=set(p.models))
                for verdict in self.verdicts(place).values()
                for p in verdict
                # Before any is joined to one that has been decided.
                if not self.closed(p)
            )
            checks = found.get(place, [])
            for problem in raised:
                if any(overlapping(problem, c) for c in checks):
                    continue
                found.setdefault(place, []).append(problem)
        number = 0
        for problems in found.values():
            for problem in problems:
                number += 1
                problem.id = f"P{number}"
        return found

    def earlier(self, problem: Problem) -> list[Problem]:
        """Other reports on the same words, or on how the same page is put
        together, which a fixer has been given. One of the same kind may ask
        for the opposite of this one."""
        return [
            was
            for was in self.worked_on
            if (same_words(was, problem) or _on_one_makeup(was, problem))
            and (was.kind, was.quote, was.problem, was.fix)
            != (problem.kind, problem.quote, problem.problem, problem.fix)
            and not self.closed(was)
        ]

    async def second_opinion(self, problem: Problem, objection: str = "") -> tuple[bool, str]:
        """Whether a problem is real, decided by the judge when there is one,
        else by a model that did not raise it, or by a fresh look when there is
        only one model.

        When putting it right would undo an earlier fix, this decides between
        the two, and the one that loses is not raised again.
        """
        if self.closed(problem):
            return False, "already decided"
        fresh = self.judge or next(
            (c for c in self.clients if c.model not in problem.models), self.clients[0]
        )
        about = f'"{problem.quote}": {problem.problem}'
        # One that asked for the same is no reason against this one.
        earlier = [was for was in self.earlier(problem) if not was.fix or was.fix != problem.fix]
        notes = []
        if earlier:
            notes.append(
                "Earlier changes were made here because of these reports:\n"
                + "\n".join(
                    f"- {was.problem} It asked for: {was.fix or 'a correction'}" for was in earlier
                )
            )
        if objection:
            notes.append(f"The person fixing it says: {objection}")
        asked_about = self._digest(problem.where, found=True)
        opinion = await self._judge(fresh, problem, *notes)
        # What readers said about this place as it was at other times, before
        # this was decided, no longer stands: it may come back to such a state.
        now = [self._digest(problem.where, found=found) for found in (True, False)]
        for key in [k for k in self._verdicts if k[0] == problem.where and k[1] not in now]:
            del self._verdicts[key]
        if opinion.real:
            self.confirmed.append((problem, asked_about))
            if earlier and opinion.undoes:
                # A settled report also silences others that are the same,
                # this one among them, so those are kept from coming
                # back by the decision, which every later reader is shown.
                self.settled += [was for was in earlier if not same_problem(was, problem)]
                overruled = "; ".join(dict.fromkeys(was.fix or was.problem for was in earlier))
                self.decisions.append(
                    (
                        problem.where,
                        f"- {about} This is right, and stays: {problem.fix or opinion.why} "
                        f"It was decided over: {overruled}",
                    )
                )
        else:
            self.settled.append(problem)
            self.decisions.append((problem.where, f"- {about} This is not a problem: {opinion.why}"))
        return opinion.real, opinion.why

    async def _judge(self, client: LlmClient, problem: Problem, *notes: str) -> Opinion:
        content = []
        if problem.page is None:
            parts = await self.page_parts()
            holding = [part for part in parts if any(problem.where in pages for pages, _ in part)]
            content = await self.document_content((holding or parts)[0])
        if problem.where is not None and 0 <= problem.where < self.plan.page_count:
            content += await self.page_content(problem.where)
        claim = (
            f"The reported problem ({problem.kind.replace('_', ' ')}), about "
            f'"{problem.quote}": {problem.problem}'
        )
        if problem.fix:
            claim += f"\nIt asks for: {problem.fix}"
        if now := self.as_it_is(problem):
            claim += f"\n{now}"
        content.append(_text("\n\n".join([claim, *notes])))
        if problem.page is not None and problem.kind in WORD_KINDS:
            content += await self.plan.close_up(problem.page, problem.quote)
        return await arbitrate(
            client,
            content,
            effort=self.effort,
            whole=problem.page is None,
            conversation=self.conversation(problem.page),
        )

    async def confirm(self, problems: Iterable[Problem]) -> None:
        """Get a second opinion on problems only one model has vouched for, and
        on any that a fix for something else may have made. One is no longer
        vouched for once its place has changed: that may have put it right."""
        await at_once(
            *(
                self.second_opinion(p)
                for p in problems
                if CHECKS not in p.models
                and (len(p.models) == 1 or self.earlier(p))
                and not any(
                    same_problem(p, was) and state == self._digest(p.where, found=True)
                    for was, state in self.confirmed
                )
            )
        )


class Fixers:
    """Runs fixers: each gets a place to look after and works until it is done."""

    def __init__(
        self,
        plan: RemediationPlan,
        client: LlmClient,
        reviewers: Reviewers,
        instructions: str,
        effort: str,
    ):
        self.plan = plan
        self.client = client
        self.reviewers = reviewers
        self.instructions = instructions
        self.effort = effort
        self.runs: list[FixerRun] = []
        # The pages that have a fixer of their own at work on them now.
        self.at_work: Counter[int] = Counter()

    async def _page_brief(self, page: int) -> list[dict[str, Any]]:
        plan = self.plan
        elements, boxed = await plan.page_view(page)
        missed, joined = plan.layout_guesses(page)
        recognized, recognized_tables = await plan.recognized_to_check(page)
        return [
            _text(f"Page {page + 1}{', the last one' if page == plan.page_count - 1 else ''}, as it looks:"),
            _image(await plan.clean_image(page)),
            _text(f"Page {page + 1}, with its elements:"),
            boxed,
            _text(self._page_now(page, elements)),
            *([_text(MISSED_LINES.format(ids=_json(missed)))] if missed else []),
            *([_text(JOINED_PIECES.format(ids=_json(joined)))] if joined else []),
            *([_text(PRINTED_BEFORE.format(ids=_json(again)))] if (again := plan.printed_before(page)) else []),
            *([_text(RECOGNIZED.format(ids=_json(recognized)))] if recognized else []),
            *([_text(RECOGNIZED_TABLES.format(ids=_json(recognized_tables)))] if recognized_tables else []),
            *([_text(WORDS_IN_PICTURES.format(ids=_json(pictures)))] if (pictures := plan.pictures_with_words(page)) else []),
            *([_text(ROW_HEADERS.format(ids=_json(tables)))] if (tables := plan.tables_without_row_headers(page)) else []),
            *([_text(FORMULAS.format(ids=_json(formulas)))] if (formulas := plan.formulas_not_in_words(page)) else []),
            *([_text(RAISED.format(words=raised))] if (raised := await plan.raised_note(page)) else []),
            *([_text(FIELD_NAMES.format(numbers=_json(fields)))] if (fields := plan.fields_to_name(page)) else []),
        ]

    def _page_now(self, page: int, elements: list[dict[str, Any]]) -> str:
        plan = self.plan
        # A page of numbers in a picture is long, and the same after any change to the picture.
        inside = {item["id"]: item["text_inside"] for item in elements if "text_inside" in item}
        elements = [{key: value for key, value in item.items() if key != "text_inside"} for item in elements]
        notes = [
            f"Page {page + 1}'s elements, in reading order:\n{_by_line(pages_from_one(elements))}",
            *(f"`text_inside` of element {eid}:\n{_lines(lines)}" for eid, lines in inside.items()),
            *([f"How page {page} ends, as it is spoken, for what goes on from it:\n{before}"]
              if (before := plan.end_of_reading(page - 1)) else []),
            f"Spoken now on page {page + 1}:\n{plan.reading(page) or '(nothing)'}",
            *([f"How page {page + 2} begins, as it is spoken, for what goes on there:\n{after}"]
              if (after := plan.start_of_reading(page + 1)) else []),
        ]
        if unspoken := plan.undecided_note(page):
            notes.append(f"On page {page + 1} but never spoken:\n" + "\n".join(map(_never_spoken, unspoken)))
        if annotations := plan.annotation_note(page):
            notes.append(f"Links and form fields on page {page + 1}:\n{annotations}")
        return "\n\n".join([*notes, *self.reviewers.decided(page)])

    def _document_now(self) -> str:
        document = "\n".join(
            f"{key}:\n{_by_line(value)}" if isinstance(value, list) and value else f"{key}: {_json(value)}"
            for key, value in pages_from_one(self.plan.handle_get_document_map()).items()
        )
        return "\n\n".join(
            [
                f"The document, as it is now:\n{document}",
                "Bookmarks:\n"
                + (SAME_BOOKMARKS if self.plan.bookmarks_are_the_headings() else _by_line(pages_from_one(self.plan.bookmarks))),
                *([f"{SPOKEN_AGAIN}\n{again}"] if (again := _spoken_again(self.plan)) else []),
                f"{OTHER_LANGUAGES}\n{self.plan.other_languages_note() or '(none)'}",
                *self.reviewers.decided(None),
            ]
        )

    def _now(self, place: Place) -> str:
        if place is None:
            return self._document_now()
        return self._page_now(place, self.plan.serialize_page_elements(place))

    async def _after_changes(self, run: FixerRun, before: dict[int, tuple[dict[str, Any], str]]) -> str:
        """What is different now that a fixer has changed things. All that it
        was shown stays before it and is paid for again with every turn, so it
        is not shown the rest again. ``before`` has each page's snapshot and
        reading."""
        plan = self.plan
        changed = [page for page, (was, _) in before.items() if plan.differs(page, was)]
        await plan.read_back()
        notes = []
        for page in changed:
            if page not in run.places and (different := plan.what_changed(page, *before[page])):
                notes.append(f"What is different on page {page + 1}:\n{_json(pages_from_one(different))}")
            if cells := plan.out_of_order(page, before[page][0]):
                notes.append(f"On page {page + 1}: {IN_ANOTHER_ORDER}\n{_json(cells)}")
        unheard = [told for page in before for told in plan.given_but_unheard(page)]
        if new := [told for told in unheard if told not in run.unheard]:
            notes.append("\n".join([NOT_HEARD, *new]))
        run.unheard = unheard
        for place in run.places:
            if (now := self._now(place)) != run.shown[place]:
                name = "the document" if place is None else f"what you were shown of page {place + 1}"
                notes.append(_difference(name, run.shown[place], now))
                run.shown[place] = now
        return "\n\n".join(["After your changes:", *notes]) if notes else NOTHING_READS_DIFFERENTLY

    async def _document_brief(self, *, with_image: bool) -> list[dict[str, Any]]:
        blocks = [_text(self._document_now())]
        if with_image:
            blocks += [_text("Page 1:"), _image(await self.plan.clean_image(0))]
        return blocks

    async def _brief(
        self,
        places: Section,
        problems: Sequence[Problem],
        attempts: Sequence[str],
        *,
        restarted: bool,
        note: str = "",
    ) -> list[dict[str, Any]]:
        plan = self.plan
        pages = [p for p in places if p is not None]
        whole = None in places
        jobs = []
        if pages:
            jobs.append(f"page {pages[0] + 1}" if len(pages) == 1 else f"pages {[page + 1 for page in pages]}")
        if whole:
            jobs.append(
                "the document as a whole: its title, its language, and headings whose levels agree "
                "from the first page to the last"
            )
        title = plan.structure.get("title")
        intro = (
            f"Your job is {' and '.join(jobs)}.\nThe document is {plan.original_filename!r}, "
            f"titled {title!r}, with {plan.page_count} pages. Its language is "
            f"{plan.structure.get('language') or 'not set'}."
        )
        if pages and not whole:
            outline = [
                f"{'#' * int(e.get('level') or 1)} {said_for(e)[:100]} (page {int(e.get('page') or 0) + 1})"
                for e in plan.elements
                if e.get("type") == "heading"
            ]
            intro += (
                " Others are working on the other pages. Its headings so far, so yours can use the "
                "same levels:\n" + "\n".join(outline[:400])
            )
        if self.instructions:
            intro += f"\n\nThe person who uploaded it asks: {self.instructions}"
        if restarted:
            intro += "\n\nYou have already been working on this. Below is how things stand now."
            if note:
                intro += f" Before that, what you wrote down about it so far:\n{note}"
        blocks = [_text(intro)]
        for page in pages:
            blocks += await self._page_brief(page)
        if whole:
            blocks += await self._document_brief(with_image=0 not in pages)
        if problems:
            listed = [
                {
                    **p.as_dict(),
                    "page": None if p.where is None else p.where + 1,
                    "found_by": "the file itself" if CHECKS in p.models else "a reviewer",
                }
                for p in problems
            ]
            for item in listed:
                item.pop("models")
            blocks.append(_text(f"Problems to fix or dispute:\n{_json(listed)}"))
        if attempts:
            blocks.append(
                _text("Earlier attempts that did not solve it:\n" + "\n".join(f"- {a}" for a in attempts))
            )
        return blocks

    @property
    def answered(self) -> bool:
        return any(run.turns for run in self.runs)

    async def fix(
        self, places: Section, problems: Sequence[Problem] = (), attempts: Sequence[str] = ()
    ) -> FixerRun:
        """One fixer's whole job. A failure is recorded, and review finds what it left."""
        run = FixerRun(places=places)
        self.runs.append(run)
        own = [page for page in places if page is not None]
        self.at_work.update(own)
        try:
            await self._converse(run, problems, attempts)
        except (ModelAccessRefused, asyncio.CancelledError):
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Fixer for %s failed: %r", places, exc)
            run.ended, run.summary = "failed", repr(exc)[:300]
        finally:
            self.at_work.subtract(own)
        return run

    async def _converse(
        self, run: FixerRun, problems: Sequence[Problem], attempts: Sequence[str]
    ) -> None:
        whole = None in run.places
        # While others edit their pages, a page's fixer keeps to its own.
        scope = None if whole else {p for p in run.places if p is not None}
        disputable = {p.id: p for p in problems if CHECKS not in p.models}
        tools = [
            *PAGE_TOOLS,
            *(DOCUMENT_TOOLS if whole else []),
            *([DISPUTE_TOOL, CANNOT_FIX_TOOL] if disputable else []),
        ]
        offered = {tool["function"]["name"] for tool in tools}

        async def ask(messages: list[dict[str, Any]]) -> dict[str, Any]:
            return await chat(
                self.client,
                messages,
                effort=self.effort,
                conversation=self.reviewers.conversation(run.places[0]),
                tools=tools,
                tool_choice="auto",
            )

        async def note_for_later(messages: list[dict[str, Any]]) -> str:
            # Without its tools, a request begins otherwise, and all of it is
            # charged as if it had never been read.
            try:
                answer = await ask([*messages, {"role": "user", "content": NOTE_BEFORE_RESTART}])
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in REFUSED_AS_SENT:
                    raise
                return ""
            return str(answer["choices"][0]["message"].get("content") or "").strip()

        async def opening(*, restarted: bool, note: str = "") -> list[dict[str, Any]]:
            run.shown = {place: self._now(place) for place in run.places}
            return [
                {"role": "system", "content": FIXER_PROMPT},
                {
                    "role": "user",
                    "content": await self._brief(
                        run.places, problems, attempts, restarted=restarted, note=note
                    ),
                },
            ]

        messages = await opening(restarted=False)
        opening_images = count_images(messages)
        opened_with, opened_at = len(messages), self.plan.revision
        seen: Counter[tuple[str, str, str]] = Counter()
        # What each reply changed, to be taken back.
        made: list[Change] = []
        # On pages that aren't its own, what was unfinished before it changed them.
        others: dict[int, set[str]] = {}
        empty = 0
        note = ""
        # How much the model read at the opening, and has to read next time, in tokens.
        opening_size = size = 0
        while True:
            # All that was said since the opening is paid for again at every turn.
            # Once that costs more than to begin again, the model does.
            to_reread = size - opening_size
            if count_images(messages) >= opening_images + MAX_IMAGES or to_reread > opening_size * FIRST_READING_COSTS:
                note = await note_for_later(messages) or note
                logger.info("The conversation about %s begins again after %s turns", run.places, run.turns)
                messages, opened_at = await opening(restarted=True, note=note), self.plan.revision
                opening_size = size = 0
            try:
                response = await ask(messages)
            except httpx.HTTPStatusError as exc:
                # It took the opening, so what has been added since is what it
                # will not take, such as more than the model can hold.
                if (
                    exc.response.status_code not in REFUSED_AS_SENT
                    or len(messages) == opened_with
                    or self.plan.revision == opened_at
                ):
                    raise
                logger.warning("The conversation about %s was refused; starting again from how it is now", run.places)
                messages, opened_at = await opening(restarted=True, note=note), self.plan.revision
                opening_size = size = 0
                continue
            run.turns += 1
            usage = response.get("usage") or {}
            opening_size = opening_size or int(usage.get("prompt_tokens") or 0)
            size = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
            message = response["choices"][0]["message"]
            calls = message.get("tool_calls") or []
            if not calls:
                run.summary = str(message.get("content") or "").strip()
                if run.summary:
                    return
                empty += 1
                if empty >= EMPTY_REPLIES:
                    run.ended = "silent"
                    return
                messages.append(
                    {"role": "user", "content": "Your reply was empty. Call a tool, or say you are done."}
                )
                continue
            messages.append(message)
            images: list[dict[str, Any]] = []
            repeats = 0
            finished: str | None = None
            worked, warned = True, False
            upheld = False
            before, edits = self.plan.revision, self.plan.edits_count
            mine = sorted(scope) if scope is not None else range(self.plan.page_count)
            shown = {page: (self.plan.page_snapshot(page), self.plan.reading(page)) for page in mine}
            document = self.plan.document_snapshot()
            unfinished = {page: set(self.plan.unfinished((page,))) for page in mine if page not in run.places}
            undoing = any(call["function"]["name"] == "undo" for call in calls)
            for call in calls:
                name = call["function"]["name"]
                raw = call["function"].get("arguments") or "{}"
                state = (self.plan.plan_digest(scope), name, raw)
                seen[state] += 1
                if seen[state] >= REPEATS:
                    repeats += 1
                    result: dict[str, Any] = {
                        "ok": False,
                        "error": "You have made this exact call before and nothing has changed since. "
                        "Do something different, or say you are done.",
                    }
                elif name not in offered:
                    result = {"ok": False, "error": f"There is no tool called {name}."}
                elif name == "finish":
                    finished, result = raw, {"ok": True}
                elif name == "undo":
                    result = self._undo(made, alone=len(calls) == 1)
                else:
                    result, pictures = await self._call(name, raw, scope, disputable)
                    images += pictures
                worked = worked and bool(result.get("ok", True))
                warned = warned or any(result.get(key) for key in TO_LOOK_AT)
                upheld = upheld or bool(result.get("still_a_problem"))
                messages.append(
                    {"role": "tool", "tool_call_id": call["id"], "content": _json(result)}
                )
            if repeats == len(calls):
                run.ended = "repeating"
                return
            # A reason to stay silent changes nothing in the file, but undo takes it back.
            if (self.plan.revision, self.plan.edits_count) != (before, edits):
                change = self.plan.change_since({page: was for page, (was, _) in shown.items()}, document)
                if change and not undoing:
                    made.append(change)
                for page in change.pages:
                    if page in unfinished:
                        others.setdefault(page, unfinished[page])
                # What the file says after the changes, not before them.
                if self.plan.revision != before:
                    await self.plan.read_back()
                # Making the file can add to a page, such as a line that is now
                # without an element. That goes back too, unless the page has
                # a fixer who may have changed it in the meantime.
                for page, (was, _) in change.pages.items():
                    if page in run.places or not self.at_work[page]:
                        change.pages[page] = was, self.plan.page_snapshot(page)
            left = self.plan.unfinished(p for p in run.places if p is not None)
            left += [
                f"On page {page + 1}: {told}"
                for page, was in sorted(others.items())
                if not self.at_work[page]
                for told in self.plan.unfinished((page,))
                if told not in was
            ]
            names = {call["function"]["name"] for call in calls}
            if worked and not warned and not left and (
                finished is not None
                # Whoever changes things without asking to see more is done:
                # the reviewers look next, and what they find comes back. With
                # several problems to fix, one change may not have met them all.
                or (names <= COMPLETE_IN_ONE_TURN and not upheld and len(problems) < 2)
            ):
                run.summary = _summary(finished) if finished is not None else _what_changed(calls)
                return
            news = images
            if self.plan.revision != before:
                news = [*news, _text(await self._after_changes(run, shown))]
            open_problems = [p for p in problems if not self.reviewers.closed(p)]
            if len(problems) > 1 and open_problems and finished is None and names <= COMPLETE_IN_ONE_TURN:
                listed = "\n".join(f"- {p.id}: {p.problem}" for p in open_problems)
                news = [
                    *news,
                    _text(
                        "Compare what is spoken now with each problem you were given:\n"
                        f"{listed}\nFix, dispute or say you cannot fix any that is left. If none is, "
                        "call `finish`."
                    ),
                ]
            if finished is not None:
                reason = "\n".join(left) or (
                    "Not everything you asked for was done: see the answers to your calls. If nothing is left "
                    "to do, call `finish` by itself."
                )
                news = [*news, _text(f"This is not finished yet. {reason}")]
            if news:
                messages.append({"role": "user", "content": news})

    def _undo(self, made: list[Change], *, alone: bool) -> dict[str, Any]:
        if not alone:
            return {"ok": False, "error": "Nothing was taken back. Call undo by itself."}
        if not made:
            return {"ok": False, "error": "You have changed nothing that is left to take back."}
        change = made.pop()
        shared = self.plan.take_back(change)
        result: dict[str, Any] = {"ok": True, "as_it_was": [page + 1 for page in change.pages if page not in shared]}
        if shared:
            result["changed_by_others_since"] = [page + 1 for page in shared]
        return result

    async def _call(
        self, name: str, raw: str, scope: set[int] | None, disputable: dict[str, Problem]
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Carry out one call. What a model gets wrong comes back as an answer."""
        try:
            args = json.loads(raw)
            if not isinstance(args, dict):
                raise ToolError("Arguments must be a JSON object.")
            if name == DISPUTE_TOOL["function"]["name"]:
                problem = disputable.get(str(args.get("problem_id")))
                if problem is None:
                    raise ToolError("That is not a reviewer's problem on your list.")
                real, why = await self.reviewers.second_opinion(problem, str(args.get("reason") or ""))
                return {"ok": True, "still_a_problem": real, "why": why}, []
            if name == CANNOT_FIX_TOOL["function"]["name"]:
                problem = disputable.get(str(args.get("problem_id")))
                if problem is None:
                    raise ToolError("That is not a reviewer's problem on your list.")
                reason = str(args.get("reason") or "")
                real, why = await self.reviewers.second_opinion(problem, reason)
                if not real:
                    return {"ok": True, "still_a_problem": False, "why": why}, []
                self.reviewers.leave(problem, reason)
                return {"ok": True, "left_for_a_person": problem.id}, []
            return await run_tool(self.plan, name, args, pages=scope)
        except ToolError as exc:
            return {"ok": False, "error": str(exc)}, []
        except json.JSONDecodeError as exc:
            return {"ok": False, "error": f"The arguments are not valid JSON: {exc}"}, []
        except KeyError as exc:
            return {"ok": False, "error": f"Missing argument {exc}"}, []
        except (TypeError, ValueError, AttributeError) as exc:
            return {"ok": False, "error": f"Those arguments do not work: {exc}"}, []


def _spoken_again(plan: RemediationPlan) -> str:
    """The running lines that are not silent everywhere."""
    return "\n".join(
        f'- "{words}": spoken on {", ".join(str(p + 1) for p in spoken)}; '
        f"silent on {', '.join(str(p + 1) for p in silent)}"
        for words, (spoken, silent) in plan.spoken_again().items()
    )


def _what_changed(calls: list[dict[str, Any]]) -> str:
    """A fixer's calls, for the next one to read if they did not solve it."""
    return "; ".join(
        f"{call['function']['name']} {call['function'].get('arguments') or ''}"[:300] for call in calls
    )


def _summary(arguments: str) -> str:
    try:
        return str(json.loads(arguments).get("summary") or "Done.").strip()
    except (json.JSONDecodeError, AttributeError):
        return "Done."


def _sections(page_count: int) -> list[Section]:
    """The pages to work on before the document as a whole, each by itself. A
    single page is the whole document, and is done with it."""
    return [(page,) for page in range(page_count)] if page_count > 1 else []


def _reviewer_models(settings: Settings) -> list[str]:
    names = (name.strip() for name in settings.llm_harness_review_models.split(","))
    return [name for name in names if name]


async def _whole_words(input_pdf: Path, client: LlmClient, effort: str) -> list[str]:
    broken = await asyncio.to_thread(broken_words, input_pdf)
    return await whole_words(client, broken, effort=effort) if broken else []


async def remediate_with_harness(
    input_pdf: Path,
    structure_json: dict[str, Any],
    original_filename: str,
    settings: Settings,
    *,
    llm_client: LlmClient | None = None,
    review_clients: list[LlmClient] | None = None,
    judge_client: LlmClient | None = None,
    existing_alt_texts: list[dict[str, Any]] | None = None,
    user_instructions: str = "",
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    found: dict[str, int] | None = None,
) -> HarnessRemediationResult:
    """Fix and review one document until every page passes or is a person's to finish.

    ``found`` is kept up to date with how far this has come, for when it fails.
    """
    done = 0

    def take_stock() -> None:
        if found is not None:
            found.update(
                pages=plan.page_count,
                pages_finished=done,
                changes=plan.edits_count,
                **reviewers.last_read(),
            )

    def tell(phase: str, message: str) -> None:
        take_stock()
        if on_progress is not None:
            on_progress({"phase": phase, "message": message})

    plan = RemediationPlan(
        input_pdf=input_pdf,
        structure_json=structure_json,
        original_filename=original_filename,
        settings=settings,
        existing_alt_texts=existing_alt_texts,
    )
    opened: list[LlmClient] = []
    working: list[asyncio.Task[Any]] = []

    def connect(model: str) -> LlmClient:
        client = make_llm_client_with_overrides(
            settings,
            model=model,
            timeout=SILENT_SECONDS,
            thinking_seconds=THINKING_SECONDS,
            max_retries=BUSY_RETRIES,
            max_concurrency=max(1, int(settings.llm_harness_workers)),
        )
        opened.append(client)
        return client

    fixer_client = llm_client or connect(settings.llm_model)
    if review_clients is None:
        # A model that both fixes and reviews shares one connection and its limits.
        review_clients = [
            fixer_client if model == fixer_client.model else connect(model)
            for model in _reviewer_models(settings)
        ]
    judge = judge_client
    judge_model = settings.llm_harness_judge_model.strip()
    if judge is None and judge_model:
        same = [c for c in [fixer_client, *review_clients] if c.model == judge_model]
        judge = same[0] if same else connect(judge_model)
    reviewers = Reviewers(plan, review_clients, settings.llm_harness_review_effort, judge)
    fixers = Fixers(
        plan,
        fixer_client,
        reviewers,
        user_instructions.strip(),
        settings.llm_harness_fixer_effort,
    )
    sections = _sections(plan.page_count)
    whole: Section = (None,) if sections else (0, None)
    work = _Work(plan, reviewers, fixers, [*sections, whole])
    used_up: ModelAccessRefused | None = None
    try:
        tell("draft", "Making a first draft")
        words = asyncio.create_task(_whole_words(input_pdf, fixer_client, settings.llm_harness_review_effort))
        working.append(words)
        await plan.handle_compile_and_verify(adopt=True, whole_words=words)

        read_once = {section: asyncio.Event() for section in sections}

        async def work_through(section: Section) -> None:
            nonlocal done
            await work.settle(section, fix_first=True, read_once=read_once[section])
            done += len(section)
            tell("fixing", f"{done} of {plan.page_count} pages fixed and checked")
            if done == plan.page_count:
                tell("reviewing", "Checking the title and headings of the whole document")

        async def work_through_headings() -> None:
            # By then most pages have the headings they will keep. A page that
            # takes longer need not hold up the rest. Later readers look only
            # once, so they wait for the headings every page ends up with.
            await at_once(*(event.wait() for event in read_once.values()))
            await work.settle(whole, fix_first=True, first_reader_only=bool(sections))

        count = plan.page_count
        tell("fixing", f"Fixing and checking {count} {'page' if count == 1 else 'pages'}")
        working += [asyncio.create_task(work_through(section)) for section in sections]
        working.append(asyncio.create_task(work_through_headings()))
        await at_once(*working)
        # What suits the outline can be wrong on a page, and the other way
        # round. If they still disagree after this, a person decides.
        reviewers.pages_are_done = True
        for _ in range(STUCK_ROUNDS):
            await work.finish_left()
            changed = [s for s in sections if reviewers.score(s) != (0, 0) and s not in work.stuck]
            if changed:
                tell("reviewing", "Checking the pages that changed")
                await at_once(*(work.settle(section) for section in changed))
            if whole in work.stuck or (not plan.unchecked and reviewers.score(whole) == (0, 0)):
                break
            await work.settle(whole)
        if plan.unchecked:
            await plan.handle_compile_and_verify()
        # Ask again about any page the service was too busy for.
        await at_once(*(reviewers.review(section) for section in [*sections, whole]))
        tell("complete", "Every page has been checked")
    except ModelAccessRefused as refusal:
        if not refusal.ended:
            raise
        used_up = refusal
    finally:
        for task in working:
            task.cancel()
        await asyncio.gather(*working, return_exceptions=True)
        take_stock()
        for client in opened:
            await client.close()

    if used_up is not None:
        if plan.last_verify is None or all(page in reviewers.not_passed() for page in range(plan.page_count)):
            raise used_up
        # What was changed last has not been read back.
        await plan.handle_compile_and_verify()
        go_on_without_models()
        why = (
            "The time limit was reached" if used_up.out_of_time
            else "The model budget is used up" if used_up.status_code == 429
            else "The access to models has ended"
        )
        tell("complete", f"{why}. Keeping the pages that are finished")

    structure, _, alt_results = plan.export_clean_plan()
    audit = _audit(plan, reviewers, fixers, work.rounds, used_up)
    structure["model_led_harness_audit"] = audit
    return HarnessRemediationResult(structure_json=structure, alt_texts=alt_results, audit=audit)


class ServiceDown(Exception):
    """Models answered nothing about this PDF, in all the tries every request gets."""

    def __init__(self) -> None:
        super().__init__(
            "The AI service that works on each page did not answer, so nothing was done to this PDF. "
            "Upload it again later."
        )


class _Work:
    """Takes sections through fixing and review until they pass or stop improving."""

    def __init__(
        self, plan: RemediationPlan, reviewers: Reviewers, fixers: Fixers, sections: list[Section]
    ):
        self.plan = plan
        self.reviewers = reviewers
        self.fixers = fixers
        self.sections = sections
        # Sections that stopped improving, and what was tried on each.
        self.stuck: dict[Section, list[str]] = {}
        # The most times any section went back to a fixer.
        self.rounds = 0
        # Problems a fixer of several pages has had, whatever came of it.
        self.had_together: list[Problem] = []

    async def _read(self, section: Section, first_reader_only: bool = False) -> None:
        plan, reviewers = self.plan, self.reviewers
        await plan.read_back()
        await reviewers.review(section, first_only=first_reader_only)
        # The document's own checks include the PDF/UA rules. They take the
        # whole file, so they wait until nothing else in it is left to do.
        if None in section and plan.unchecked and all(
            reviewers.score(s) == (0, 0) for s in self.sections if s not in self.stuck
        ):
            await plan.handle_compile_and_verify()
            await reviewers.review(section)

    async def settle(
        self,
        section: Section,
        *,
        fix_first: bool = False,
        first_reader_only: bool = False,
        read_once: asyncio.Event | None = None,
    ) -> None:
        plan, reviewers = self.plan, self.reviewers
        best: Best | None = None
        # Everything found here so far. A problem that is new was not there, or
        # not seen, before: fixing one and then finding another is progress.
        seen: list[Problem] = []
        attempts: list[str] = []
        run = await self.fixers.fix(section) if fix_first else None
        rounds = 0
        while True:
            await self._read(section, first_reader_only)
            if not (self.fixers.answered or reviewers.answered):
                raise ServiceDown
            if read_once is not None:
                read_once.set()
            problems = _listed(reviewers.problems(section))
            doubtful = [p for p in problems if reviewers.seen_before(p, seen)]
            if doubtful:
                await reviewers.confirm(doubtful)
                problems = _listed(reviewers.problems(section))
            if not problems:
                if doubtful:
                    continue  # the next reader may still have to look
                return
            score = reviewers.score(section)
            back = any(alike(p, was) for p in problems for was in seen)
            improved = best is None or score < best.score
            if best is None or score <= best.score:
                # Of two that are as good, the later one had its problems fixed.
                best = Best(
                    score,
                    {p: plan.page_snapshot(p) for p in section if p is not None},
                    plan.document_snapshot() if None in section else {},
                    0 if best is None else best.rounds_since,
                )
            if improved or not back:
                best.rounds_since = 0 if improved else best.rounds_since
                attempts = []
            else:
                best.rounds_since += 1
                wrong = "; ".join(p.problem for p in problems)
                made = run.summary if run and run.summary else "No change was made."
                attempts.append(f"{made} Still wrong afterwards: {wrong}"[:900])
            if best.rounds_since >= STUCK_ROUNDS:
                for page, snapshot in best.pages.items():
                    plan.restore_page(page, snapshot)
                plan.restore_document(best.document)
                await self._read(section, first_reader_only)
                self.stuck[section] = attempts
                return
            rounds += 1
            self.rounds = max(self.rounds, rounds)
            seen += [p for p in problems if not any(same_problem(p, was) for was in seen)]
            reviewers.worked_on += [p for p in problems if CHECKS not in p.models]
            run = await self.fixers.fix(section, problems, attempts)

    async def finish_left(self) -> None:
        """Give what a page's fixer couldn't fix, or didn't in all its tries,
        to one that can change the pages on either side too. Fixers keep to
        their own pages only because others are at work on the rest, so this
        waits until they are done."""
        waiting = sorted(
            {
                problem.page
                for problem in [*(left.problem for left in self.reviewers.left), *self._unsolved()]
                if problem.page is not None
                and not any(same_problem(problem, had) for had in self.had_together)
            }
        )
        while waiting and self.plan.page_count > 1:
            together: list[int] = []
            for page in waiting:
                if not together or page - together[-1] > 2:
                    together.append(page)
            waiting = [page for page in waiting if page not in together]
            await at_once(*(self._finish_around(page) for page in together))

    def _unsolved(self, page: Place = None) -> list[Problem]:
        """What is still wrong on pages that stopped improving, or on this one."""
        pages = [s for s in self.stuck if len(s) == 1 and s[0] is not None and page in (None, s[0])]
        return [problem for section in pages for problem in _listed(self.reviewers.problems(section))]

    async def _finish_around(self, page: int) -> None:
        reviewers = self.reviewers
        taken = await reviewers.take_back(page)
        unsolved = self._unsolved(page)
        problems = [*(left.problem for left in taken), *unsolved]
        if not problems:
            return
        self.had_together += problems
        for number, problem in enumerate(problems, 1):
            problem.id = f"P{number}"
        section: Section = tuple(p for p in (page - 1, page, page + 1) if 0 <= p < self.plan.page_count)
        said = [f"A fixer who could change only page {page + 1} said of {left.problem.id}: {left.reason}" for left in taken]
        if unsolved:
            said += [f"A fixer who could change only page {page + 1}: {tried}" for tried in self.stuck[(page,)]]
        await self.fixers.fix(section, problems, said)
        await self.settle(section)
        # What the file's own checks find, they show by themselves.
        for problem in await reviewers.still_wrong([p for p in problems if CHECKS not in p.models]):
            why = next((left.reason for left in taken if left.problem is problem), "Several tries did not put it right.")
            reviewers.leave(problem, why)
        if not reviewers.problems((page,)):
            self.stuck.pop((page,), None)


def _listed(found: dict[Place, list[Problem]]) -> list[Problem]:
    return [problem for problems in found.values() for problem in problems]


def _audit(
    plan: RemediationPlan,
    reviewers: Reviewers,
    fixers: Fixers,
    rounds: int,
    used_up: ModelAccessRefused | None = None,
) -> dict[str, Any]:
    """What happened, for the report and for the checks that can hold a document."""
    # The finished file gets its own PDF/UA and description checks later.
    unresolved = [
        p.as_dict()
        for p in _listed(reviewers.problems(reviewers.places()))
        if not (CHECKS in p.models and p.kind in {"standard", "picture"})
    ] + [left.problem.as_dict() | {"cannot_fix": left.reason} for left in reviewers.left]
    unreviewed = reviewers.not_passed() if used_up else reviewers.unreviewed()
    if not reviewers.clients:
        status = "off"
    elif unreviewed or used_up:
        status = "incomplete"
    else:
        status = "unresolved" if unresolved else "passed"
    verify = plan.last_verify or {}
    return {
        "review": status,
        # Why models stopped before the review was done, if they did.
        **({"stopped": used_up.user_message} if used_up else {}),
        "reviewers": [client.model for client in reviewers.clients],
        "unresolved": unresolved,
        "unreviewed_pages": [p + 1 for p in unreviewed if p is not None],
        # The title, language, headings and bookmarks, read together.
        "whole_unreviewed": None in unreviewed,
        "read_by_one_reviewer": [
            p + 1 for p in range(plan.page_count) if 0 < len(reviewers.verdicts(p)) < len(reviewers.clients)
        ],
        "settled": [p.as_dict() for p in reviewers.settled],
        "left_silent": [
            {"page": page + 1, "text": text, "reason": reason}
            for page, text, reason in sorted(
                [
                    *((page, text, reason) for (page, text, _), reason in plan.kept_silent.items()),
                    *(
                        (int(e.get("page", 0)), str(e.get("text") or ""), e["silent_because"])
                        for e in plan.elements
                        if e.get("silent_because")
                    ),
                ]
            )
        ],
        "changed_numbers": changed_numbers(plan.elements),
        "rounds": rounds,
        "total_edits": plan.edits_count,
        "fixers": [
            {
                "places": [None if p is None else p + 1 for p in run.places],
                "turns": run.turns,
                "ended": run.ended,
                "summary": run.summary[:600],
            }
            for run in fixers.runs
        ],
        "last_verify": verify,
    }
