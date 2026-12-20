"""Model-led remediation: fix every page, have two models check it, and repeat.

1. The tagger makes a draft, and the file it makes is read back.
2. Fixers see each page and change the plan with tools, as many calls as they
   need. Then one looks at the whole document: title, language, outline.
3. The file is made again. The file's own checks and two reviewing models look
   at every page, knowing nothing about how it was made.
4. Every problem goes back to a fixer, and the pages that changed are reviewed
   again, until none is left.

There is no limit on turns or rounds. Work stops only when it stops helping: a
fixer that keeps repeating the same call from the same state is ended, and a
page whose problems do not shrink in three rounds in a row goes to a person,
with those problems named. A change that makes a page worse is undone. A
problem that outlives a fix is first confirmed by a reader who has not seen it
before, so a reviewer's mistake cannot hold a document.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config import Settings
from app.pipeline.alt_text import AltTextResult
from app.services.llm_client import (
    LlmClient,
    ModelAccessRefused,
    make_llm_client_with_overrides,
)
from app.services.model_led_plan import CHECKS, RemediationPlan
from app.services.model_led_review import (
    ACCESSIBILITY_RULES,
    DOCUMENT_REVIEW_PROMPT,
    PAGE_REVIEW_PROMPT,
    Problem,
    arbitrate,
    is_false_alarm,
    merge_problems,
    page_digest,
    pages_per_request,
    review_with,
    same_problem,
)
from app.services.model_led_tools import (
    DISPUTE_TOOL,
    DOCUMENT_TOOLS,
    PAGE_TOOLS,
    ToolError,
    run_tool,
)

logger = logging.getLogger(__name__)

# Rounds in a row without fewer problems before a page goes to a person.
STUCK_ROUNDS = 3
# The same call from the same state: told at the second, refused at the third.
REPEATS = 3
# Pictures in one conversation before it restarts from the current state.
MAX_IMAGES = 16
EMPTY_REPLIES = 3

Place = int | None  # a zero-based page, or None for the document as a whole

FIXER_PROMPT = f"""\
You make PDFs read well in a screen reader. You change how a page is tagged, never how it looks.

{ACCESSIBILITY_RULES}

You get a picture of each page with every element boxed and numbered, the elements in the order
they are read, what a screen reader says for the page now, and any text it never says. Pages
are numbered from 0 here. Boxes are [left, top, right, bottom] from 0 to 1000.

How to work:
- Look at the picture first and decide how the page should be read aloud. Then compare that
  with what is spoken now, from the top of the page to the bottom.
- Change only what is wrong. The draft is often right.
- Take as many turns as you need. Put changes that don't depend on each other in one turn.
- Account for every line listed as never spoken: speak it, or say why it should stay silent.
- Zoom in when you can't read something. Never guess at words, numbers or names.
- The first heading in the file is always spoken as level 1, and a skipped level is closed up,
  so set the levels you mean and check the result.
- If you are given problems, fix the cause of each one. If the page already does what it
  should, dispute the problem. Don't make a change you think is wrong to satisfy a reviewer.
- When the pages are right, or nothing more can be fixed, reply in a sentence or two without
  calling a tool. Say what you could not fix."""


@dataclass
class HarnessRemediationResult:
    structure_json: dict[str, Any]
    alt_texts: list[AltTextResult]
    audit: dict[str, Any] = field(default_factory=dict)


@dataclass
class FixerRun:
    """How one fixer's turn at a page or the document went."""

    places: list[Place]
    turns: int = 0
    ended: str = "finished"  # or "repeating", "silent", "failed"
    summary: str = ""


@dataclass
class PlaceState:
    """What is known about one page, or the document, between rounds."""

    best: int
    # The page as it was with that many problems; a document has no such copy.
    snapshot: dict[str, Any] | None
    misses: int = 0
    attempts: list[str] = field(default_factory=list)

    @property
    def stuck(self) -> bool:
        return self.misses >= STUCK_ROUNDS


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


class Reviewers:
    """The models that check the file, and what each has said so far.

    A verdict belongs to the exact words and silences it was given for, so a
    page is read again only when what a listener hears on it has changed.
    """

    def __init__(self, plan: RemediationPlan, clients: list[LlmClient]):
        self.plan = plan
        self.clients = clients
        self._verdicts: dict[tuple[Place, str, str], list[Problem]] = {}
        # Problems a fresh reader decided were real, or were not.
        self.confirmed: list[Problem] = []
        self.settled: list[Problem] = []

    def _digest(self, place: Place) -> str:
        if place is not None:
            return self.plan.page_review_digest(place)
        structure = self.plan.structure
        return page_digest(
            structure.get("title"), structure.get("language"), self.plan.outline(), self.plan.bookmarks
        )

    def places(self) -> list[Place]:
        return [*range(self.plan.page_count), None]

    def verdicts(self, place: Place) -> dict[str, list[Problem]]:
        digest = self._digest(place)
        return {
            client.model: self._verdicts[key]
            for client in self.clients
            if (key := (place, digest, client.model)) in self._verdicts
        }

    def unreviewed(self) -> list[Place]:
        """Places no model has given a readable answer about."""
        return [p for p in self.places() if not self.verdicts(p)] if self.clients else []

    async def review(self) -> None:
        """Have each model read everything it has not read in its current form."""
        size = pages_per_request(self.plan.page_count)
        requests = []
        for client in self.clients:
            unread = [p for p in self.places() if client.model not in self.verdicts(p)]
            pages = [p for p in unread if p is not None]
            requests += [
                self._review_pages(client, pages[i : i + size]) for i in range(0, len(pages), size)
            ]
            if None in unread:
                requests.append(self._review_document(client))
        await asyncio.gather(*requests)

    async def page_content(self, page: int) -> list[dict[str, Any]]:
        plan = self.plan
        notes = [f"Page {page + 1}, as a screen reader speaks it:\n{plan.reading(page) or '(nothing)'}"]
        if silent := plan.silent_note(page):
            notes.append(f"On page {page + 1} but not spoken:\n{silent}")
        if annotations := plan.annotation_note(page):
            notes.append(f"Links and form fields on page {page + 1}:\n{annotations}")
        return [
            _text(f"Page {page + 1}, as it looks:"),
            _image(await plan.clean_image(page)),
            _text("\n\n".join(notes)),
        ]

    async def document_content(self) -> list[dict[str, Any]]:
        plan = self.plan
        outline = "\n".join(
            f"{'#' * h['level']} {h['text']} (page {h['page'] + 1})" for h in plan.outline()
        )
        bookmarks = "\n".join(
            f"{'  ' * (b['level'] - 1)}- {b['title']}"
            + (f" (page {b['page'] + 1})" if b["page"] is not None else " (goes nowhere)")
            for b in plan.bookmarks
        )
        return [
            _text("The first page, as it looks:"),
            _image(await plan.clean_image(0)),
            _text(
                f"Pages: {plan.page_count}\nFile name: {plan.original_filename}\n"
                f"Title: {plan.structure.get('title') or '(none)'}\n"
                f"Language: {plan.structure.get('language') or '(none)'}\n\n"
                f"Heading outline:\n{outline or '(no headings)'}\n\n"
                f"Bookmarks:\n{bookmarks or '(none)'}"
            ),
        ]

    async def _review_pages(self, client: LlmClient, pages: list[int]) -> None:
        digests = {page: self._digest(page) for page in pages}
        content = [block for page in pages for block in await self.page_content(page)]
        found = await review_with(client, PAGE_REVIEW_PROMPT, content, pages=pages)
        if found is None:
            if len(pages) > 1:
                # One difficult page must not cost the others their review.
                await asyncio.gather(*(self._review_pages(client, [page]) for page in pages))
            return
        for page in pages:
            spoken = self.plan.reading(page)
            silent = self.plan.silent[page] if page < len(self.plan.silent) else []
            self._verdicts[(page, digests[page], client.model)] = [
                p for p in found if p.page == page and not is_false_alarm(p, spoken, silent)
            ]

    async def _review_document(self, client: LlmClient) -> None:
        digest = self._digest(None)
        found = await review_with(
            client, DOCUMENT_REVIEW_PROMPT, await self.document_content(), pages=None
        )
        if found is not None:
            self._verdicts[(None, digest, client.model)] = found

    def problems(self) -> dict[Place, list[Problem]]:
        """Everything still wrong, by place: the file's own checks, then reviewers."""
        found: dict[Place, list[Problem]] = {}
        for problem in self.plan.found_by_checks():
            found.setdefault(problem.page, []).append(problem)
        for place in self.places():
            raised = merge_problems(
                # Copies: merging must not edit a stored verdict.
                Problem(p.page, p.kind, p.quote, p.problem, p.fix, set(p.models))
                for verdict in self.verdicts(place).values()
                for p in verdict
            )
            checks = found.get(place, [])
            for problem in raised:
                if any(same_problem(problem, s) for s in self.settled) or any(
                    same_problem(problem, c) for c in checks
                ):
                    continue
                found.setdefault(place, []).append(problem)
        number = 0
        for problems in found.values():
            for problem in problems:
                number += 1
                problem.id = f"P{number}"
        return found

    async def second_opinion(self, problem: Problem, objection: str = "") -> tuple[bool, str]:
        """Whether a problem is real, decided by a model that did not raise it."""
        if any(same_problem(problem, s) for s in self.settled):
            return False, "already decided"
        fresh = next((c for c in self.clients if c.model not in problem.models), self.clients[0])
        content = (
            await self.page_content(problem.page)
            if problem.page is not None
            else await self.document_content()
        )
        claim = (
            f"The reported problem ({problem.kind.replace('_', ' ')}), about "
            f'"{problem.quote}": {problem.problem}'
        )
        if objection:
            claim += f"\n\nThe person fixing it says: {objection}"
        real, why = await arbitrate(fresh, [*content, _text(claim)])
        (self.confirmed if real else self.settled).append(problem)
        return real, why

    async def confirm(self, problems: Iterable[Problem]) -> None:
        """Get a second opinion on problems only one model has vouched for."""
        await asyncio.gather(
            *(
                self.second_opinion(p)
                for p in problems
                if CHECKS not in p.models
                and len(p.models) == 1
                and not any(same_problem(p, c) for c in self.confirmed)
            )
        )


class Fixers:
    """Runs fixers: each gets a place to look after and works until it is done."""

    def __init__(
        self, plan: RemediationPlan, client: LlmClient, reviewers: Reviewers, instructions: str
    ):
        self.plan = plan
        self.client = client
        self.reviewers = reviewers
        self.instructions = instructions
        self.runs: list[FixerRun] = []

    async def _page_brief(self, page: int) -> list[dict[str, Any]]:
        plan = self.plan
        elements, image = await plan.page_view(page)
        notes = [
            f"Page {page}'s elements, in reading order:\n{_json(elements)}",
            f"Spoken now on page {page}:\n{plan.reading(page) or '(nothing)'}",
        ]
        if unspoken := plan.undecided_note(page):
            notes.append(f"On page {page} but never spoken:\n{_json(unspoken)}")
        if annotations := plan.annotation_note(page):
            notes.append(f"Links and form fields on page {page}:\n{annotations}")
        return [_text(f"Page {page}:"), image, _text("\n\n".join(notes))]

    async def _document_brief(self, *, with_image: bool) -> list[dict[str, Any]]:
        plan = self.plan
        blocks = [
            _text(
                f"The document, as it is now:\n{_json(plan.handle_get_document_map())}\n\n"
                f"Bookmarks:\n{_json(plan.bookmarks)}"
            )
        ]
        if with_image:
            blocks += [_text("Page 0:"), _image(await plan.clean_image(0))]
        return blocks

    async def _brief(
        self,
        places: list[Place],
        problems: Sequence[Problem],
        attempts: Sequence[str],
        *,
        restarted: bool,
    ) -> list[dict[str, Any]]:
        plan = self.plan
        pages = [p for p in places if p is not None]
        whole = None in places
        jobs = []
        if pages:
            jobs.append(f"page {pages[0]}" if len(pages) == 1 else f"pages {pages}")
        if whole:
            jobs.append(
                "the document as a whole: its title, its language, and headings whose levels agree "
                "from the first page to the last"
            )
        title = plan.structure.get("title")
        intro = (
            f"Your job is {' and '.join(jobs)}.\nThe document is {plan.original_filename!r}, "
            f"titled {title!r}, with {plan.page_count} pages."
        )
        if pages and not whole:
            outline = [
                f"{'#' * int(e.get('level') or 1)} {str(e.get('text') or '')[:100]} (page {e.get('page')})"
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
        blocks = [_text(intro)]
        for page in pages:
            blocks += await self._page_brief(page)
        if whole:
            blocks += await self._document_brief(with_image=0 not in pages)
        if problems:
            listed = [
                {**p.as_dict(), "page": p.page, "found_by": "the file itself" if CHECKS in p.models else "a reviewer"}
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

    async def fix(
        self, places: list[Place], problems: Sequence[Problem] = (), attempts: Sequence[str] = ()
    ) -> FixerRun:
        """One fixer's whole job. A failure is recorded, and review finds what it left."""
        run = FixerRun(places=places)
        self.runs.append(run)
        try:
            await self._converse(run, problems, attempts)
        except (ModelAccessRefused, asyncio.CancelledError):
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Fixer for %s failed: %r", places, exc)
            run.ended, run.summary = "failed", repr(exc)[:300]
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
            *([DISPUTE_TOOL] if disputable else []),
        ]

        async def opening(*, restarted: bool) -> list[dict[str, Any]]:
            return [
                {"role": "system", "content": FIXER_PROMPT},
                {
                    "role": "user",
                    "content": await self._brief(
                        run.places, problems, attempts, restarted=restarted
                    ),
                },
            ]

        messages = await opening(restarted=False)
        opening_images = count_images(messages)
        seen: Counter[tuple[str, str, str]] = Counter()
        empty = 0
        while True:
            if count_images(messages) >= opening_images + MAX_IMAGES:
                messages = await opening(restarted=True)
            response = await self.client.chat_completion(
                messages, tools=tools, tool_choice="auto", temperature=0.0
            )
            run.turns += 1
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
                else:
                    result, pictures = await self._call(name, raw, scope, disputable)
                    images += pictures
                messages.append(
                    {"role": "tool", "tool_call_id": call["id"], "content": _json(result)}
                )
            if repeats == len(calls):
                run.ended = "repeating"
                return
            if images:
                messages.append({"role": "user", "content": images})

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
            return await run_tool(self.plan, name, args, pages=scope)
        except ToolError as exc:
            return {"ok": False, "error": str(exc)}, []
        except json.JSONDecodeError as exc:
            return {"ok": False, "error": f"The arguments are not valid JSON: {exc}"}, []
        except KeyError as exc:
            return {"ok": False, "error": f"Missing argument {exc}"}, []
        except (TypeError, ValueError, AttributeError) as exc:
            return {"ok": False, "error": f"Those arguments do not work: {exc}"}, []


def _batches(pages: list[int], size: int) -> list[list[int]]:
    return [pages[i : i + size] for i in range(0, len(pages), size)]


def _reviewer_models(settings: Settings) -> list[str]:
    names = [name.strip() for name in settings.llm_harness_review_models.split(",")]
    return list(dict.fromkeys(name for name in names if name))


async def remediate_with_harness(
    input_pdf: Path,
    structure_json: dict[str, Any],
    original_filename: str,
    settings: Settings,
    *,
    llm_client: LlmClient | None = None,
    review_clients: list[LlmClient] | None = None,
    existing_alt_texts: list[dict[str, Any]] | None = None,
    user_instructions: str = "",
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> HarnessRemediationResult:
    """Fix and review one document until every page passes or is a person's to finish."""

    def tell(phase: str, message: str) -> None:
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

    def connect(model: str) -> LlmClient:
        client = make_llm_client_with_overrides(
            settings,
            model=model,
            timeout=max(240, int(settings.llm_timeout)),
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
    reviewers = Reviewers(plan, review_clients)
    fixers = Fixers(plan, fixer_client, reviewers, user_instructions.strip())
    states: dict[Place, PlaceState] = {}
    rounds = 0
    try:
        tell("draft", "Making a first draft")
        await plan.handle_compile_and_verify(adopt=True)

        pages = list(range(plan.page_count))
        if len(pages) <= settings.llm_harness_batch_pages:
            tell("fixing", "Reading and tagging every page")
            await fixers.fix([*pages, None])
        else:
            tell("fixing", f"Reading and tagging {len(pages)} pages")
            size = min(settings.llm_harness_batch_pages, 2 * pages_per_request(len(pages)))
            await asyncio.gather(*(fixers.fix([*batch]) for batch in _batches(pages, size)))
            tell("fixing", "Checking headings and the title across the document")
            await fixers.fix([None])

        while True:
            tell("reviewing", "Checking what a screen reader says on each page")
            if plan.dirty_since_verify:
                await plan.handle_compile_and_verify()
            await reviewers.review()
            if reviewers.unreviewed():
                # The service may have been busy. Ask once more.
                await reviewers.review()
            problems = await _take_stock(plan, reviewers, states, fixers)
            open_places = [p for p in problems if not states[p].stuck]
            if not open_places:
                break
            rounds += 1
            count = sum(len(problems[p]) for p in open_places)
            tell("fixing", f"Fixing {count} {'problem' if count == 1 else 'problems'} found in review")
            failing = [p for p in open_places if p is not None]
            await asyncio.gather(
                *(
                    fixers.fix(
                        [*batch],
                        [problem for page in batch for problem in problems[page]],
                        [attempt for page in batch for attempt in states[page].attempts],
                    )
                    for batch in _batches(failing, pages_per_request(len(failing)))
                )
            )
            if None in open_places:
                await fixers.fix([None], problems[None], states[None].attempts)
        tell("complete", "Every page has been checked")
    finally:
        for client in opened:
            await client.close()

    structure, _, alt_results = plan.export_clean_plan()
    audit = _audit(plan, reviewers, fixers, problems, rounds)
    structure["model_led_harness_audit"] = audit
    return HarnessRemediationResult(structure_json=structure, alt_texts=alt_results, audit=audit)


async def _take_stock(
    plan: RemediationPlan,
    reviewers: Reviewers,
    states: dict[Place, PlaceState],
    fixers: Fixers,
) -> dict[Place, list[Problem]]:
    """Compare each place with its best version so far, and undo what got worse."""
    problems = reviewers.problems()
    outlived = [
        p for place, found in problems.items() if place in states and len(found) >= states[place].best
        for p in found
    ]
    if outlived and reviewers.clients:
        await reviewers.confirm(outlived)
        problems = reviewers.problems()

    undone = False
    for place in reviewers.places():
        found = problems.get(place, [])
        state = states.setdefault(place, PlaceState(best=len(found) + 1, snapshot=None))
        if len(found) > state.best and place is not None:
            plan.restore_page(place, state.snapshot or plan.page_snapshot(place))
            undone = True
        else:
            state.snapshot = plan.page_snapshot(place) if place is not None else None
        if len(found) < state.best or not found:
            state.best, state.misses, state.attempts = len(found), 0, []
            continue
        state.misses += 1
        last = next((run for run in reversed(fixers.runs) if place in run.places), None)
        state.attempts.append(
            f"{last.summary if last and last.summary else 'No change was made.'} "
            f"Still wrong afterwards: {'; '.join(p.problem for p in found)}"[:900]
        )
    if undone:
        await plan.handle_compile_and_verify()
        # A restored page was read before, so this asks only about what is new.
        await reviewers.review()
        problems = reviewers.problems()
    return problems


def _audit(
    plan: RemediationPlan,
    reviewers: Reviewers,
    fixers: Fixers,
    problems: dict[Place, list[Problem]],
    rounds: int,
) -> dict[str, Any]:
    """What happened, for the report and for the checks that can hold a document."""
    # The finished file gets its own PDF/UA and description checks later.
    unresolved = [
        p.as_dict()
        for found in problems.values()
        for p in found
        if not (CHECKS in p.models and p.kind in {"standard", "picture"})
    ]
    unreviewed = reviewers.unreviewed()
    if not reviewers.clients:
        status = "off"
    elif unreviewed:
        status = "incomplete"
    else:
        status = "unresolved" if unresolved else "passed"
    verify = plan.last_verify or {}
    return {
        "review": status,
        "reviewers": [client.model for client in reviewers.clients],
        "unresolved": unresolved,
        "unreviewed_pages": [p + 1 for p in unreviewed if p is not None],
        "read_by_one_reviewer": [
            p + 1 for p in range(plan.page_count) if 0 < len(reviewers.verdicts(p)) < len(reviewers.clients)
        ],
        "settled": [p.as_dict() for p in reviewers.settled],
        "left_silent": [
            {"page": page + 1, "text": text, "reason": reason}
            for (page, text), reason in sorted(plan.kept_silent.items())
        ],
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
