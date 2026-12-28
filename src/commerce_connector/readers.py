"""The readers of the worker: for each platform a client that fetches and a mapper that translates.

A platform needs two things:

    client.read(request, timeout_seconds) -> a `mapping.Record`, or None if the resource does not exist
    to_model(resource, record) -> Order, Product or Stock

A new platform gets its line in `from_environment`.
"""

import logging
from collections.abc import Callable, Mapping
from typing import Protocol

from commerce_connector import db, shopify_mapper, woocommerce_mapper
from commerce_connector.credentials import SHOPIFY_PREVIOUS_SECRET_VARIABLE, SHOPIFY_SECRET_VARIABLE
from commerce_connector.mapping import MappingError, Record
from commerce_connector.platform_http import PlatformHttp
from commerce_connector.reader import NoReaderError, Reader, ReadRequest, Resource, State
from commerce_connector.secret_box import SecretBox
from commerce_connector.shopify_client import ShopifyClient
from commerce_connector.shopify_oauth import CLIENT_ID_VARIABLE, ShopifyApp
from commerce_connector.tokens import TokenProvider
from commerce_connector.woocommerce_client import WooCommerceClient

logger = logging.getLogger("commerce_connector.readers")


class Client(Protocol):
    def read(self, request: ReadRequest, timeout_seconds: float) -> Record | None:
        """Keeps every promise of `reader.Reader.read`, but returns the data as the platform sent it."""


class MappedReader:
    def __init__(self, client: Client, to_model: Callable[[Resource, Record], State]) -> None:
        self.client, self.to_model = client, to_model

    def read(self, request: ReadRequest, timeout_seconds: float) -> State | None:
        record = self.client.read(request, timeout_seconds)
        if record is None:
            return None
        try:
            return self.to_model(request.resource, record)
        except MappingError as error:
            # The worker logs only the kind of an error. This message names a field and no value.
            logger.error(
                "shop %s: %s %s cannot be mapped: %s", request.shop_id, request.resource, request.source_id, error
            )
            raise


class PlatformReaders:
    """One reader for the shops of all platforms."""

    def __init__(self, readers: Mapping[str, Reader]) -> None:
        self.readers = dict(readers)

    def read(self, request: ReadRequest, timeout_seconds: float) -> State | None:
        reader = self.readers.get(request.platform)
        if reader is None:
            raise NoReaderError("this version cannot read this platform")
        return reader.read(request, timeout_seconds)


def from_environment(http: PlatformHttp | None = None, dbname: str | None = None) -> PlatformReaders:
    """WooCommerce needs only the encryption keys. Shopify is left out if none of its settings is there.

    Raises SettingsError or SecretBoxError if a setting is missing, also if only a part of Shopify's is there.
    """
    box, names = SecretBox.from_environment(), (CLIENT_ID_VARIABLE, SHOPIFY_SECRET_VARIABLE)
    configured = any(db.text_setting(name) for name in (*names, SHOPIFY_PREVIOUS_SECRET_VARIABLE))
    tokens = TokenProvider(box, ShopifyApp.from_environment() if configured else None, http, dbname=dbname)
    found: dict[str, Reader] = {"woocommerce": MappedReader(WooCommerceClient(tokens), woocommerce_mapper.to_model)}
    if configured:
        found["shopify"] = MappedReader(ShopifyClient(tokens), shopify_mapper.to_model)
    else:
        logger.warning("Shopify is not set up: the events of Shopify shops wait until %s and %s are set", *names)
    return PlatformReaders(found)
