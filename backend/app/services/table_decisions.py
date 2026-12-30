"""What has been said of a table: its headers, or that it is only a layout."""

HEADER_FLAGS = ("is_header", "column_header", "row_header")


def is_decided(table: dict) -> bool:
    """Whether someone who saw the table said what it is: written out cell by
    cell, or given headers, none, or the name of a layout."""
    return bool(table.get("cells_written") or table.get("table_decided"))


def is_layout(table: dict) -> bool:
    """Whether a fixer said the table only places text on the page."""
    return any(
        said.get("resolved_kind") == "layout_grid" for said in table.get("table_llm_decisions") or []
    )


def has_headers(table: dict) -> bool:
    return any(
        c.get(f) for c in table.get("cells", []) if isinstance(c, dict) for f in HEADER_FLAGS
    )
