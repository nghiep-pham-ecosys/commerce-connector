"""Reads the few forms of GraphQL that the queries of this repo use: enough for a fake server and for checks."""

import re
from dataclasses import dataclass, field

TOKEN = re.compile(r'"[^"]*"|[$]?[A-Za-z_]\w*|\d+|[{}()\[\]:,!]')


@dataclass
class Selection:
    fields: dict[str, "Selection"] = field(default_factory=dict)
    first: int | None = None  # the page size, if this field is a connection
    arguments: str = ""

    def names(self) -> set[str]:
        return set(self.fields).union(*(child.names() for child in self.fields.values()))


def parse(text: str) -> tuple[str, Selection]:
    """The name of the operation, and what it selects."""
    tokens = TOKEN.findall(text)
    if tokens[0] != "query":
        raise ValueError("only queries are allowed")
    position = 2
    if tokens[position] == "(":
        position = tokens.index(")", position) + 1
    selection, position = _selection(tokens, position)
    if position != len(tokens):
        raise ValueError("there is text after the query")
    return tokens[1], selection


def _selection(tokens: list[str], position: int) -> tuple[Selection, int]:
    if tokens[position] != "{":
        raise ValueError(f"expected a selection, got {tokens[position]}")
    result, position = Selection(), position + 1
    while tokens[position] != "}":
        name, child, position = tokens[position], Selection(), position + 1
        if not re.fullmatch(r"[A-Za-z_]\w*", name) or name in result.fields:
            raise ValueError(f"unexpected {name}")
        arguments = ""
        if tokens[position] == "(":
            end = tokens.index(")", position)
            arguments, position = " ".join(tokens[position + 1 : end]), end + 1
        if tokens[position] == "{":
            child, position = _selection(tokens, position)
        child.arguments = arguments
        size = re.search(r"\bfirst : (\d+)", arguments)
        child.first = int(size.group(1)) if size else None
        result.fields[name] = child
    return result, position + 1


def highest_cost(selection: Selection) -> int:
    """One point per object, and a connection costs its whole page. Shopify asks for less than that."""
    total = 0
    for name, child in selection.fields.items():
        if child.fields and name != "pageInfo":
            inner = highest_cost(child.fields["nodes"]) if child.first else highest_cost(child)
            total += child.first * (1 + inner) if child.first else 1 + inner
    return total


def select(value: object, selection: Selection) -> object:
    """Only the fields that were asked for. A field that the data does not have is a KeyError."""
    if isinstance(value, list):
        return [select(item, selection) for item in value]
    if not isinstance(value, dict) or not selection.fields:
        if isinstance(value, dict) or (selection.fields and value is not None):
            raise KeyError("a selection does not fit the data")
        return value
    return {name: select(value[name], child) for name, child in selection.fields.items()}
