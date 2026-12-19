from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from analystagent.text import normalize_digits

_DATE = re.compile(r"\d{4}-\d{2}(?:-\d{2})?")
_LIST_MARKER = re.compile(r"(?m)^\s*\d{1,3}[.)]\s")
_NUMBER = re.compile(r"(?<![\w.])-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
_GROUPED_LABELS = re.compile(r"\brespectively\b|على التوالي", flags=re.IGNORECASE)


DEFAULT_SHOWN_ROWS = 30


@dataclass(frozen=True)
class ExecutedResult:
    sql: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    truncated: bool = False
    shown_limit: int = DEFAULT_SHOWN_ROWS

    @property
    def shown_rows(self) -> tuple[tuple[Any, ...], ...]:
        return self.rows[: self.shown_limit]

    @property
    def total_rows(self) -> int:
        return len(self.rows)


@dataclass(frozen=True)
class GroundingReport:
    grounded: bool
    checked: int
    ungrounded: tuple[str, ...] = field(default_factory=tuple)

    def feedback(self) -> str:
        listed = ", ".join(self.ungrounded)
        return (
            f"These values in the answer do not appear in any query result you ran: {listed}. "
            "Compute every figure in SQL with run_sql and quote it exactly, "
            "or remove it from the answer."
        )


def _to_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        try:
            return Decimal(repr(value))
        except InvalidOperation:
            return None
    return None


def _decimals(token: str) -> int:
    return len(token.split(".", 1)[1]) if "." in token else 0


def _matches(answer_value: Decimal, decimals: int, source: Decimal) -> bool:
    if answer_value == source:
        return True
    quantum = Decimal(1).scaleb(-decimals)
    for mode in (ROUND_HALF_UP, ROUND_HALF_EVEN):
        if source.quantize(quantum, rounding=mode) == answer_value:
            return True
    return False


def _source_values(results: Sequence[ExecutedResult]) -> list[Decimal]:
    values: list[Decimal] = []
    for result in results:
        values.append(Decimal(result.total_rows))
        values.append(Decimal(len(result.shown_rows)))
        for row in result.shown_rows:
            for cell in row:
                decimal = _to_decimal(cell)
                if decimal is not None:
                    values.append(decimal)
    return values


def _row_label_constraints(
    text: str, results: Sequence[ExecutedResult], start: int, end: int
) -> list[Decimal] | None:
    """If a nearby result label identifies a row, restrict values to that row.

    This catches the common swapped-label error (for example, assigning Canada's
    value to USA) while preserving the existing numeric-only answer behavior.
    The nearest recognized label wins; ties are treated as ambiguous and fail open
    to the existing value-level check rather than guessing a row.
    """
    mentions: list[tuple[int, int, tuple[Decimal, ...]]] = []
    for result in results:
        for row in result.shown_rows:
            row_values = tuple(
                value for cell in row if (value := _to_decimal(cell)) is not None
            )
            if not row_values:
                continue
            for cell in row:
                if not isinstance(cell, str) or not cell.strip():
                    continue
                label = normalize_digits(cell.strip())
                if not label or any(ch.isdigit() for ch in label):
                    continue
                pattern = rf"(?<!\w){re.escape(label)}(?!\w)"
                for match in re.finditer(pattern, text, flags=re.IGNORECASE):
                    mentions.append((match.start(), match.end(), row_values))
    if not mentions:
        return None
    # Several labels followed by several values (often with “respectively”)
    # do not provide a safe one-value-to-one-row mapping. Fall back to the
    # value-level check rather than assigning every value to the last label.
    preceding_mentions = [item for item in mentions if item[1] <= start]
    grouped_after = _GROUPED_LABELS.search(text, pos=end)
    grouped_before = None
    for marker in _GROUPED_LABELS.finditer(text, 0, start):
        if marker.end() <= start:
            grouped_before = marker
    sentence_boundary = r"(?<!\d)\.(?!\d)|[;!?؟\n]"
    in_grouped_clause = bool(
        (
            grouped_after
            and not re.search(sentence_boundary, text[end : grouped_after.start()])
        )
        or (
            grouped_before
            and not re.search(sentence_boundary, text[grouped_before.end() : start])
        )
    )
    if in_grouped_clause and len(preceding_mentions) >= 2:
        return None
    following = [item for item in mentions if item[0] >= end]
    forward_prepositions = [
        item
        for item in following
        if re.fullmatch(
            r"\s+(?:for|to|in|of)\s+", text[end : item[0]], flags=re.IGNORECASE
        )
    ]
    preceding = [item for item in mentions if item[1] <= start]
    if forward_prepositions:
        earliest_start = min(item[0] for item in forward_prepositions)
        nearest = [
            values
            for mention_start, _, values in forward_prepositions
            if mention_start == earliest_start
        ]
    elif preceding:
        latest_start = max(item[0] for item in preceding)
        nearest = [
            values for mention_start, _, values in preceding if mention_start == latest_start
        ]
    elif following:
        earliest_start = min(item[0] for item in following)
        nearest = [
            values for mention_start, _, values in following if mention_start == earliest_start
        ]
    else:
        return None
    if len(nearest) != 1:
        return None
    return list(nearest[0])


def _string_cells(results: Sequence[ExecutedResult]) -> list[str]:
    cells: list[str] = []
    for result in results:
        for row in result.shown_rows:
            for cell in row:
                if isinstance(cell, str) and cell.strip():
                    cells.append(cell.strip())
    return cells


def _strip_quoted_cells(text: str, cells: Iterable[str]) -> str:
    stripped = text
    for cell in sorted(
        {c for c in cells if any(ch.isdigit() for ch in c)}, key=len, reverse=True
    ):
        stripped = re.sub(re.escape(normalize_digits(cell)), " ", stripped, flags=re.IGNORECASE)
    return stripped


def check_grounding(
    answer: str, question: str, results: Sequence[ExecutedResult]
) -> GroundingReport:
    text = normalize_digits(answer)
    cells = _string_cells(results)
    labels = [name for result in results for name in result.columns]
    text = _strip_quoted_cells(text, [*cells, *labels])
    question_text = normalize_digits(question)
    corpus = " ".join(normalize_digits(cell) for cell in cells)

    ungrounded: list[str] = []
    checked = 0

    for token in _DATE.findall(text):
        checked += 1
        if token not in corpus and token not in question_text:
            ungrounded.append(token)
    text = _DATE.sub(" ", text)
    text = _LIST_MARKER.sub(" ", text)

    sources = _source_values(results)
    question_numbers = {_to_decimal_text(m) for m in _NUMBER.findall(_DATE.sub(" ", question_text))}
    for match in _NUMBER.finditer(text):
        token = match.group(0)
        checked += 1
        clean = token.replace(",", "")
        try:
            value = Decimal(clean)
        except InvalidOperation:
            ungrounded.append(token)
            continue
        if _to_decimal_text(token) in question_numbers:
            continue
        decimals = _decimals(clean)
        row_sources = _row_label_constraints(
            text, results, match.start(), match.end()
        )
        candidates = row_sources if row_sources is not None else sources
        if any(_matches(value, decimals, source) for source in candidates):
            continue
        ungrounded.append(token)
    unique = tuple(dict.fromkeys(ungrounded))
    return GroundingReport(not unique, checked, unique)


def _to_decimal_text(token: str) -> Decimal | None:
    try:
        return Decimal(token.replace(",", ""))
    except InvalidOperation:
        return None
