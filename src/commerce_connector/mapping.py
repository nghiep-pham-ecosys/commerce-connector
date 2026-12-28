"""What both mappers share: careful access to the data of a platform (docs/data-model.md, "Mappers").

A field that is missing, has another type or cannot be stored is a MappingError. It is never replaced by a default
value. The message names the place of the field and no value, so it may be logged.
"""

import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol

from commerce_connector.reader import PermanentError

# https://shopify.dev/docs/api/admin-graphql/2026-10/scalars/Money and the texts of wc_format_decimal in WooCommerce:
# https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/wc-formatting-functions.php
AMOUNT = re.compile(r"-?[0-9]{1,30}(\.[0-9]{1,30})?", re.ASCII)
# WooCommerce keeps the price of a product as somebody typed it, for example ".5" or "5.": wc_format_decimal without
# `dp` in the same file only removes other characters.
TYPED_PRICE = re.compile(r"-?([0-9]{1,30}(\.[0-9]{0,30})?|\.[0-9]{1,30})", re.ASCII)
CURRENCY = re.compile(r"[A-Z]{3}", re.ASCII)
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,9})?(Z|[+-]\d\d:\d\d)?", re.ASCII)
NUMBER_ID = re.compile(r"[0-9]{1,20}", re.ASCII)


class MappingError(PermanentError):
    """The data does not have the expected form. The message is safe for a log."""


class Record(Protocol):
    """What a client hands to a mapper. Each client has a class of its own with these four attributes."""

    fields: dict  # the resource without its children
    children: tuple[dict, ...]  # the lines of an order, the variants of a product, the levels of a Shopify item
    complete: bool  # False: `children` is not the whole list
    currency: str | None  # of the shop, for products only: a product does not name it


class Fields:
    """One JSON object of a platform. Each method reads one field, and only the fields that are read get out."""

    def __init__(self, content: object, place: str) -> None:
        if not isinstance(content, dict):
            raise MappingError(f"{place} is not an object")
        self._content, self._place = content, place

    def wrong(self, name: str, problem: str) -> MappingError:
        return MappingError(f"{self._place}.{name} {problem}")

    def value(self, name: str) -> object:
        """A field that is missing was not sent, or not asked for. That is not the same as null."""
        if name not in self._content:
            raise self.wrong(name, "is missing")
        return self._content[name]

    def is_null(self, name: str) -> bool:
        return self.value(name) is None

    def object(self, name: str) -> "Fields":
        return Fields(self.value(name), f"{self._place}.{name}")

    def objects(self, name: str) -> list["Fields"]:
        return objects(self.value(name), f"{self._place}.{name}")

    def flag(self, name: str) -> bool:
        if not isinstance(value := self.value(name), bool):
            raise self.wrong(name, "is not true or false")
        return value

    def text(self, name: str) -> str:
        if not isinstance(value := self.value(name), str):
            raise self.wrong(name, "is not a text")
        # JSON can hold both, Postgres can hold neither.
        if "\0" in value or any("\ud800" <= letter <= "\udfff" for letter in value):
            raise self.wrong(name, "holds a character that cannot be stored")
        return value

    def label(self, name: str) -> str | None:
        """A text that may be left out. Both platforms also send an empty text for "none"."""
        return None if self.is_null(name) else self.text(name) or None

    def amount(self, name: str, form: re.Pattern = AMOUNT) -> Decimal:
        """Money. It must be a text: a JSON number was a float at the platform."""
        value = self.value(name)
        if not isinstance(value, str) or not form.fullmatch(value):
            raise self.wrong(name, "is not an amount in a text")
        return Decimal(value)

    def quantity(self, name: str) -> Decimal:
        """A JSON number. The client must parse it with `parse_float=Decimal`."""
        value = self.value(name)
        if isinstance(value, bool) or not isinstance(value, int | Decimal) or not Decimal(value).is_finite():
            raise self.wrong(name, "is not an exact number")
        return Decimal(value)

    def currency(self, name: str) -> str:
        return currency(self.value(name), f"{self._place}.{name}")

    def time(self, name: str, *, gmt: bool = False) -> datetime:
        """With `gmt` a time without a zone is in UTC. Otherwise it is an error, because nobody knows its zone."""
        value = self.value(name)
        try:
            if not isinstance(value, str) or not TIME.fullmatch(value):
                raise ValueError
            moment = datetime.fromisoformat(value)
            if moment.tzinfo is None:
                if not gmt:
                    raise self.wrong(name, "is a time without a zone")
                return moment.replace(tzinfo=UTC)
            return moment.astimezone(UTC)
        except (ValueError, OverflowError):
            raise self.wrong(name, "is not a time") from None


def objects(content: object, place: str) -> list[Fields]:
    if not isinstance(content, list | tuple):
        raise MappingError(f"{place} is not a list")
    return [Fields(item, f"{place}[{position}]") for position, item in enumerate(content)]


def currency(value: object, place: str) -> str:
    if not isinstance(value, str) or not CURRENCY.fullmatch(value):
        raise MappingError(f"{place} is not a currency code")
    return value
