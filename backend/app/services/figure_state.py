"""Figure semantics, distinct from human acknowledgement.

State                Meaning / next states
approved             usable description; any known semantic decision
pending_review       needs description; any known semantic decision
rejected             decorative; any known semantic decision

Approved new writes require usable text. The legacy accepted alias maps to approved for new decisions;
undo replays stored semantics exactly using conditional SQL, including legacy
statuses or descriptions. Unknown stored values never fail an ordinary read.
"""

from enum import StrEnum

from app.services.job_transitions import guard_transition


def usable_description(text: str) -> bool:
    text = text.strip()
    return bool(text) and not text.startswith("[") and text.lower().rstrip(".") not in {
        "decorative", "n/a", "none", "null", "unknown", "no description",
        "no description available", "no alt text", "no alt text available",
        "unable to describe", "could not determine figure semantics",
    }


class FigureStatus(StrEnum):
    DESCRIPTION = "approved"
    NEEDS_DESCRIPTION = "pending_review"
    DECORATIVE = "rejected"


FIGURE_TRANSITIONS = {state: set(FigureStatus) for state in FigureStatus}


def figure_status(raw: str) -> str:
    # Old reports used accepted. Unknown stored values remain readable.
    return FigureStatus.DESCRIPTION if raw == "accepted" else raw


def set_figure_status(entry, status: str) -> None:
    guard_transition(figure_status(entry.status), status, FIGURE_TRANSITIONS, entity="figure")
    if status == FigureStatus.DESCRIPTION and not usable_description(
        getattr(entry, "edited_text", None)
        if getattr(entry, "edited_text", None) is not None
        else entry.generated_text
    ):
        raise ValueError("An approved figure needs a usable description")
    entry.status = status


async def restore_stored_figure(db, entry, state: dict) -> None:
    """Undo replays trusted stored semantics, even legacy statuses/descriptions.

    This is restoration, not a new semantic approval. Conditional SQL checks
    the current row; set_committed_value prevents ORM revalidation of history.
    """
    from sqlalchemy import update
    from sqlalchemy.orm.attributes import set_committed_value

    from app.services.review_errors import ReviewRefusal

    values = {
        "generated_text": state.get("generated_text"),
        "edited_text": state.get("edited_text"),
        "status": str(state.get("status") or "pending_review"),
    }
    model = type(entry)
    with db.no_autoflush:
        result = await db.execute(
            update(model)
            .where(
                model.id == entry.id,
                model.job_id == entry.job_id,
                model.status == entry.status,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
    if result.rowcount != 1:
        raise ReviewRefusal(code=409, detail="Figure changed; cannot restore stale history")
    for field, value in values.items():
        set_committed_value(entry, field, value)
