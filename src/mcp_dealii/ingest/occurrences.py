"""Line-numbered source text occurrences; these are not resolved calls."""

from __future__ import annotations

import re
from pathlib import Path

from ..contracts import Entity, Evidence, IngestContext, Record, Relation, make_record_id, record_to_dict


def _symbol_pattern(symbol: str) -> re.Pattern[str]:
    # Treat C++ scope and Python attribute separators as whitespace-tolerant
    # tokens while preserving the exact requested identifier spelling.
    parts = re.split(r"(::|\.)", symbol)
    expression = ""
    for part in parts:
        if part == "::":
            # C++ calls commonly specialize the owning class before the
            # member name, e.g. KellyErrorEstimator<dim>::estimate.
            expression += r"(?:\s*<[^>\n]*>)?\s*::\s*"
        elif part == ".":
            expression += r"\s*\.\s*"
        else:
            expression += re.escape(part)
    return re.compile(r"(?<![A-Za-z0-9_])(?:" + expression + r")(?![A-Za-z0-9_])")


def _call_end(lines: list[str], start_line: int, column: int) -> int:
    """Return the end line only when a call opener follows this match."""
    text = "\n".join(lines[start_line - 1:])
    suffix = text[column:]
    opener = re.match(r"\s*(?:<[^>\n]*>\s*)?\(", suffix)
    if opener is None:
        return start_line
    opening = column + opener.end() - 1
    depth = 0
    quote: str | None = None
    escaped = False
    for offset, char in enumerate(text[opening:], opening):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in {"'", '"'}:
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return start_line + text.count("\n", 0, offset)
    return start_line


def find_occurrences(path: str | Path, symbol: str, *, context: IngestContext) -> tuple[Record, ...]:
    """Return one evidence/entity/mentions relation per textual symbol occurrence."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string")
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read source file: {exc}") from exc

    pattern = _symbol_pattern(symbol)
    occurrences: list[tuple[int, int, int]] = []
    for number, line in enumerate(lines, start=1):
        for ordinal, match in enumerate(pattern.finditer(line)):
            occurrences.append((number, _call_end(lines, number, match.end()), ordinal))

    target_key = f"symbol:{context.producer}:{symbol}"
    target = Entity(
        snapshot_id=context.snapshot_id,
        collection=context.producer,
        entity_kind="symbol",
        qualified_name=symbol,
        canonical_key=target_key,
        display_text=symbol,
        entity_id=make_record_id(context.snapshot_id, "entity", target_key),
    )
    records: list[Record] = []
    evidence_by_id: dict[str, Evidence] = {}
    for first, last, ordinal in occurrences:
        locator = f"{context.source_path}#L{first}-L{last}"
        evidence_id = make_record_id(
            context.snapshot_id,
            "evidence",
            locator,
            producer=context.producer,
            revision=context.revision,
            source_locator=locator,
        )
        evidence = Evidence(
            producer=context.producer,
            revision=context.revision,
            source=context.source_path,
            extraction_method="textual_occurrence",
            confidence="direct",
            path=context.source_path,
            start_line=first,
            end_line=last,
            evidence_id=evidence_id,
            snapshot_id=context.snapshot_id,
        )
        occurrence_key = (
            f"occurrence:{context.producer}:{context.source_path}:"
            f"{symbol}:{first}:{last}:{ordinal}"
        )
        occurrence = Entity(
            snapshot_id=context.snapshot_id,
            collection=context.producer,
            entity_kind="source_occurrence",
            qualified_name=symbol,
            canonical_key=occurrence_key,
            display_text=" ".join(lines[first - 1:last]).strip(),
            entity_id=make_record_id(context.snapshot_id, "entity", occurrence_key),
            evidence_ids=(evidence_id,),
        )
        relation_key = f"{occurrence_key}:mentions:{target_key}"
        relation = Relation(
            snapshot_id=context.snapshot_id,
            from_id=occurrence.entity_id,
            relation_type="mentions",
            to_id=target.entity_id,
            evidence_ids=(evidence_id,),
            relation_id=make_record_id(context.snapshot_id, "relation", relation_key),
        )
        evidence_by_id.setdefault(evidence_id, evidence)
        records.extend((occurrence, relation))
    if occurrences:
        records.insert(0, target)
        records[1:1] = evidence_by_id.values()
    for record in records:
        record_to_dict(record)
    return tuple(records)
