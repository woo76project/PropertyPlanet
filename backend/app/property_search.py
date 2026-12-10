"""Validated, literal search conditions. Column names never come from raw SQL input."""
import re
from typing import Literal

import psycopg
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

SEARCH_FIELDS = ("owner_name", "address", "phone_01", "phone_02", "ic_number", "remark")


def fetch_property_rows(connection, query: str, values: tuple) -> list[dict]:
    expression_order = "ORDER BY (id + 0) DESC"
    if expression_order not in query:
        return connection.execute(query, values).fetchall()
    try:
        # Common clues often find a page immediately using the PK. Give that
        # plan a small execution budget instead of sorting millions of matches.
        # Always roll back this read-only savepoint to restore the outer 15s
        # timeout. A cancelled attempt must not abort the credit transaction or
        # release its user lock, which was acquired before this savepoint.
        with connection.transaction(force_rollback=True):
            connection.execute("SET LOCAL statement_timeout = '250ms'")
            return connection.execute(
                query.replace(expression_order, "ORDER BY id DESC"), values
            ).fetchall()
    except psycopg.errors.QueryCanceled:
        # Rare clues cannot walk the PK indefinitely. Retry the same literal
        # predicate/cursor with a plan that can filter using the GIN indexes.
        return connection.execute(query, values).fetchall()


def search_order_clause(search: str | None, filters: str | None = None) -> str:
    # An indexable clue can still be rare (including a single phone/IC/name).
    # Avoid walking the PK to satisfy LIMIT before finding those matches.
    # This permits a filter-first plan; it does not force an index or guarantee
    # cheap searches for common fragments. Keep normal paging when no narrowing
    # trigram is available, especially one-character OR branches.
    def indexable(value):
        return bool(re.search(r"[^\W_]{3}", value))
    narrowed = bool(search and indexable(search))
    if filters:
        builder = SearchBuilder.model_validate_json(filters)  # already validated by builder_clause
        clues = [indexable(row.value) for row in builder.conditions]
        narrowed = narrowed or (any(clues) if builder.match == "all" else all(clues))
    if narrowed:
        return "(id + 0) DESC"
    return "id DESC"


def validate_clue(value: str, operator: str = "contains") -> str:
    value = value.strip()
    if len(value) < 1:
        raise ValueError("Enter at least one character for each search clue")
    return value


class SearchCondition(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    field: Literal["owner_name", "address"]
    operator: Literal["contains", "starts_with", "ends_with", "equals"]
    value: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_fragment(self):
        validate_clue(self.value, self.operator)
        return self


class SearchBuilder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    match: Literal["all", "any"] = "all"
    conditions: list[SearchCondition] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def limit_conditions_per_category(self):
        for field in ("owner_name", "address"):
            if sum(row.field == field for row in self.conditions) > 5:
                raise ValueError("Use at most five conditions per category (name or address)")
        return self


def escape_like(value: str) -> str:
    return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def quick_search_clause(search: str | None, *, preview: bool = False) -> tuple[str, list[str]]:
    if search is None:
        return "", []
    try:
        value = validate_clue(search)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    pattern = "%" + escape_like(value) + "%"
    if preview:
        return "address ILIKE %s ESCAPE '!'", [pattern]
    fields = " OR ".join(f"{field} ILIKE %s ESCAPE '!'" for field in SEARCH_FIELDS)
    return f"({fields})", [pattern] * len(SEARCH_FIELDS)


def builder_clause(raw: str | None, *, preview: bool = False) -> tuple[str, list[str]]:
    if raw is None:
        return "", []
    try:
        builder = SearchBuilder.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid search builder: use up to ten conditions total and five per category (name or address). Every clue needs at least one character.") from None
    parts, values = [], []
    for row in builder.conditions:
        # Both field and operator have been validated against fixed allowlists.
        if row.operator == "equals":
            # Use the plain-column GIN to narrow candidates, then retain the
            # original comparison so case handling and literal matching stay
            # consistent with existing searches.
            parts.append(f"({row.field} ILIKE %s ESCAPE '!' AND LOWER({row.field}) = LOWER(%s))")
            values.extend([escape_like(row.value), row.value])
        elif row.operator == "starts_with":
            pattern = escape_like(row.value) + "%"
            parts.append(f"({row.field} ILIKE %s ESCAPE '!' AND LOWER({row.field}) LIKE LOWER(%s) ESCAPE '!')")
            values.extend([pattern, pattern])
        else:
            parts.append(f"{row.field} ILIKE %s ESCAPE '!'")
            values.append("%" + escape_like(row.value)
                          + ("%" if row.operator == "contains" else ""))
    return "(" + (" AND " if builder.match == "all" else " OR ").join(parts) + ")", values
