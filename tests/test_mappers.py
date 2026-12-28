"""The mappers and the status tables, without a network or a database."""

import dataclasses
import decimal
import json
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from unittest import TestCase

import shopify_data
from commerce_connector import shopify_mapper, statuses, woocommerce_mapper
from commerce_connector.mapping import MappingError
from commerce_connector.reader import Order, PermanentError, Resource, State
from commerce_connector.shopify_client import Record
from leaks import error_of
from platform_orders import (
    PERSONAL,
    shopify_order,
    woocommerce_order,
    woocommerce_product,
    woocommerce_variation,
)

# What may differ if both platforms describe the same order. Everything else must be equal, also a field that
# somebody adds later.
SOURCE_FIELDS = {"source_id", "order_number", "source_status", "total_original", "total_current"}
SOURCE_FIELDS_OF_A_LINE = {"source_id", "source_variant_id", "quantity_current"}

CHILDREN = {Resource.ORDER: "lineItems", Resource.PRODUCT: "variants", Resource.STOCK: "inventoryLevels"}


def from_shopify(resource: Resource, content: dict, complete: bool = True) -> State:
    fields = dict(content)
    children = tuple(fields.pop(CHILDREN[resource]))
    currency = "USD" if resource is Resource.PRODUCT else None
    return shopify_mapper.to_model(resource, Record(fields, children, complete, currency))


def from_woo(
    resource: Resource, content: dict, *variations: dict, currency: str | None = "USD", complete: bool = True
) -> State:
    fields = dict(content)
    children = fields.pop("line_items") if resource is Resource.ORDER else variations
    return woocommerce_mapper.to_model(resource, Record(fields, children, complete, currency))


def common(order: Order) -> dict:
    content = dataclasses.asdict(order)
    lines = [{key: line[key] for key in line.keys() - SOURCE_FIELDS_OF_A_LINE} for line in content.pop("lines")]
    return {key: content[key] for key in content.keys() - SOURCE_FIELDS} | {"lines": lines}


def values(content: object) -> list:
    """Every single value inside dataclasses, lists and dicts."""
    if dataclasses.is_dataclass(content):
        content = dataclasses.asdict(content)
    if isinstance(content, dict):
        content = list(content.values())
    if isinstance(content, list | tuple):
        return [value for item in content for value in values(item)]
    return [content]


class MapperTest(TestCase):
    def refuses(self, act: Callable[[], object], message: str) -> None:
        """A MappingError with exactly this text, so no value of the platform is in it."""
        error, _ = error_of(act)
        self.assertIs(type(error), MappingError, error)
        self.assertEqual(str(error), message)
        self.assertIsInstance(error, PermanentError)

    def shopify_lines(self, **changes) -> dict:
        content = shopify_order()
        return content | {"lineItems": [content["lineItems"][0] | changes]}

    def woo_lines(self, **changes) -> dict:
        content = woocommerce_order()
        return content | {"line_items": [content["line_items"][0] | changes]}


class SameOrderTest(MapperTest):
    def test_both_platforms_give_the_same_common_order(self) -> None:
        shopify = from_shopify(Resource.ORDER, shopify_order())
        woo = from_woo(Resource.ORDER, woocommerce_order())
        self.assertEqual(common(shopify), common(woo))
        # And it is the right one, not twice the same mistake.
        self.assertEqual((shopify.status, shopify.total, shopify.currency), ("paid", Decimal("45.00"), "USD"))
        self.assertEqual(shopify.total_refunded, Decimal("10.00"))
        self.assertEqual(shopify.source_updated_at, datetime(2026, 12, 28, 11, 30, tzinfo=UTC))
        self.assertEqual(
            [(line.title, line.sku, line.quantity, line.unit_price, line.currency) for line in woo.lines],
            [("Blue mug", "MUG-1", 2, Decimal("10.00"), "USD"), ("White plate", "PLATE-1", 1, Decimal("20.00"), "USD")],
        )

    def test_source_fields_are_kept(self) -> None:
        shopify = from_shopify(Resource.ORDER, shopify_order())
        self.assertEqual((shopify.source_id, shopify.order_number), ("1001", "#1001"))
        self.assertEqual(shopify.source_status, "PARTIALLY_REFUNDED/UNFULFILLED")
        self.assertEqual((shopify.total_original, shopify.total_current), (Decimal("45.00"), Decimal("35.0")))
        self.assertEqual([line.source_id for line in shopify.lines], ["9001", "9002"])
        self.assertEqual([line.source_variant_id for line in shopify.lines], ["801", "802"])
        self.assertEqual([line.quantity_current for line in shopify.lines], [1, 1])
        woo = from_woo(Resource.ORDER, woocommerce_order())
        self.assertEqual((woo.source_id, woo.order_number, woo.source_status), ("77", "77", "processing"))
        self.assertEqual((woo.total_original, woo.total_current), (None, None))
        self.assertEqual([line.source_variant_id for line in woo.lines], ["601", "602"])

    def test_total_is_the_one_before_refunds(self) -> None:
        """Only `total` compares with WooCommerce. The other amounts of Shopify stay next to it."""
        content = shopify_order(
            originalTotalPriceSet=shopify_data.money("1.00"),
            totalPriceSet=shopify_data.money("2.00"),
            currentTotalPriceSet=shopify_data.money("3.00"),
            totalRefundedSet=shopify_data.money("4.00"),
        )
        order = from_shopify(Resource.ORDER, content)
        amounts = (order.total_original, order.total, order.total_current, order.total_refunded)
        self.assertEqual(amounts, (1, 2, 3, 4))


class PersonalFieldTest(MapperTest):
    def test_fixture_with_personal_fields_leaves_none(self) -> None:
        variation = woocommerce_variation(611)
        cases = {
            "shopify order": (shopify_order(), lambda content: from_shopify(Resource.ORDER, content)),
            "woo order": (woocommerce_order(), lambda content: from_woo(Resource.ORDER, content)),
            "woo product": (woocommerce_product(), lambda content: from_woo(Resource.PRODUCT, content, variation)),
            "woo stock": (woocommerce_product(), lambda content: from_woo(Resource.STOCK, content)),
        }
        for name, (content, mapped) in cases.items():
            with self.subTest(name=name):
                self.assertIn(PERSONAL, str(content))
                state = mapped(content)
                self.assertNotIn(PERSONAL, str(values(state)))
                self.assertNotIn(PERSONAL, repr(state))


class MoneyTest(MapperTest):
    def test_no_float_anywhere(self) -> None:
        text = json.dumps(woocommerce_order(), default=float).replace('"quantity": 2', '"quantity": 2.5')
        content = json.loads(text, parse_float=Decimal)
        states = [
            from_shopify(Resource.ORDER, shopify_order()),
            from_shopify(Resource.PRODUCT, shopify_data.product()),
            from_shopify(Resource.STOCK, shopify_data.item()),
            from_woo(Resource.ORDER, content),
            from_woo(Resource.PRODUCT, woocommerce_product()),
            from_woo(Resource.STOCK, woocommerce_product(stock_quantity=Decimal("0.1"))),
        ]
        for state in states:
            self.assertEqual([value for value in values(state) if isinstance(value, float)], [])
        self.assertEqual(states[3].lines[0].quantity, Decimal("2.5"))
        self.assertEqual(states[5].levels[0].available, Decimal("0.1"))

    def test_amount_that_was_a_float_is_refused(self) -> None:
        # 0.1 + 0.2 and more digits than a float can hold: a detour through a float would change both.
        long = "12345678901234567.123456789"
        order = from_shopify(Resource.ORDER, shopify_order(totalPriceSet=shopify_data.money(long)))
        self.assertEqual(str(order.total), long)
        self.assertEqual(str(from_woo(Resource.ORDER, woocommerce_order(total=long)).total), long)
        for wrong in (45.0, 45, Decimal("45.0"), None, "", "NaN", "1e3", "1,000.00", " 1", "٣"):
            with self.subTest(wrong=wrong):
                act = lambda wrong=wrong: from_woo(Resource.ORDER, woocommerce_order(total=wrong))  # noqa: E731
                self.refuses(act, "order.total is not an amount in a text")
                bad = shopify_order(totalPriceSet=shopify_data.money(wrong))
                act = lambda bad=bad: from_shopify(Resource.ORDER, bad)  # noqa: E731
                self.refuses(act, "order.totalPriceSet.shopMoney.amount is not an amount in a text")
        act = lambda: from_woo(Resource.ORDER, self.woo_lines(quantity=2.0))  # noqa: E731
        self.refuses(act, "order.line_items[0].quantity is not an exact number")

    def test_woocommerce_decimals_stay_as_they_were_sent(self) -> None:
        """`dp` decides how many there are."""
        for total, refund, subtotal, price in (
            ("45.00", "-10.00", "20.00", "10.00"),
            ("45", "-10", "20", "10"),
            ("45.000000", "-10.000000", "20.000000", "10.000000"),
            ("45.123456", "-10.654321", "20.222222", "10.111111"),
        ):
            with self.subTest(total=total):
                content = self.woo_lines(subtotal=subtotal) | {"total": total, "refunds": [{"total": refund}]}
                order = from_woo(Resource.ORDER, content)
                found = (order.total, order.total_refunded, order.lines[0].unit_price)
                self.assertEqual([str(amount) for amount in found], [total, refund[1:], price])

    def test_unit_price_is_before_discounts_and_not_the_float_of_woocommerce(self) -> None:
        content = self.woo_lines(quantity=3, subtotal="10.00", total="5.00", price=Decimal("1.6666666666666667"))
        with decimal.localcontext(prec=3):  # the settings of the caller do not matter
            order = from_woo(Resource.ORDER, content)
        self.assertEqual(str(order.lines[0].unit_price), "3." + "3" * 27)
        content = self.shopify_lines(discountedUnitPriceSet=shopify_data.money("1.00"))
        self.assertEqual(from_shopify(Resource.ORDER, content).lines[0].unit_price, Decimal("10.00"))

    def test_price_of_a_product_as_somebody_typed_it(self) -> None:
        def price(text: object) -> Decimal | None:
            return from_woo(Resource.PRODUCT, woocommerce_product(price=text)).variants[0].price

        for text, expected in ((".5", "0.5"), ("5.", "5"), ("9.90", "9.90"), ("0", "0")):
            self.assertEqual(str(price(text)), expected)
        for wrong in (".", "-", "5.5.5", "5,5", Decimal("5.5"), 5):
            self.refuses(lambda wrong=wrong: price(wrong), "product.price is not an amount in a text")
        # Only there. WooCommerce formats every amount of an order, and Shopify every amount.
        for wrong in (".5", "5."):
            act = lambda wrong=wrong: from_woo(Resource.ORDER, woocommerce_order(total=wrong))  # noqa: E731
            self.refuses(act, "order.total is not an amount in a text")

    def test_refunds_are_added_exactly(self) -> None:
        content = woocommerce_order(refunds=[{"total": "-12345678901234567890.123456789"}, {"total": "-0.1"}])
        with decimal.localcontext(prec=3):
            order = from_woo(Resource.ORDER, content)
        self.assertEqual(str(order.total_refunded), "12345678901234567890.223456789")
        self.assertEqual(str(from_woo(Resource.ORDER, woocommerce_order(refunds=[])).total_refunded), "0")

    def test_currency(self) -> None:
        product = from_shopify(Resource.PRODUCT, shopify_data.product())
        self.assertEqual([variant.currency for variant in product.variants], ["USD", "USD"])
        self.refuses(
            lambda: from_woo(Resource.PRODUCT, woocommerce_product(), currency=None),
            "currency of the shop is not a currency code",
        )
        mixed = shopify_order(totalRefundedSet={"shopMoney": {"amount": "1.0", "currencyCode": "EUR"}})
        self.refuses(
            lambda: from_shopify(Resource.ORDER, mixed),
            "order.totalRefundedSet has another currency than the total of the order",
        )
        self.refuses(
            lambda: from_shopify(
                Resource.ORDER,
                self.shopify_lines(originalUnitPriceSet={"shopMoney": {"amount": "1.0", "currencyCode": "EUR"}}),
            ),
            "order.lineItems[0].originalUnitPriceSet has another currency than the total of the order",
        )
        self.refuses(
            lambda: from_woo(Resource.ORDER, woocommerce_order(currency="usd")), "order.currency is not a currency code"
        )


class StatusTest(MapperTest):
    def shopify(self, payment: str | None, delivery: str = "UNFULFILLED", cancelled: str | None = None) -> tuple:
        content = shopify_order(
            displayFinancialStatus=payment, displayFulfillmentStatus=delivery, cancelledAt=cancelled
        )
        order = from_shopify(Resource.ORDER, content)
        return order.status, order.source_status

    def woo(self, status: str) -> tuple:
        order = from_woo(Resource.ORDER, woocommerce_order(status=status))
        return order.status, order.source_status

    def test_shopify_orders(self) -> None:
        when = "2026-12-28T10:00:00Z"
        for source, expected in (
            (("PENDING",), "pending"),
            (("AUTHORIZED",), "pending"),
            (("PARTIALLY_PAID",), "pending"),
            (("PENDING", "FULFILLED"), "pending"),
            (("PAID",), "paid"),
            (("PAID", "PARTIALLY_FULFILLED"), "paid"),
            (("PAID", "FULFILLED"), "completed"),
            (("PAID", "FULFILLMENT_NOT_REQUIRED"), "completed"),
            (("PARTIALLY_REFUNDED", "FULFILLED"), "completed"),
            (("REFUNDED", "FULFILLED"), "refunded"),
            (("VOIDED",), "failed"),
            (("EXPIRED",), "failed"),
            (("REFUNDED", "UNFULFILLED", when), "cancelled"),
            ((None, "UNFULFILLED", when), "cancelled"),
            (("LAY_AWAY", "TELEPORTED", when), "cancelled"),
            # Nothing of these is delivered completely.
            *(
                (("PAID", delivery), "paid")
                for delivery in (
                    "IN_PROGRESS",
                    "ON_HOLD",
                    "OPEN",
                    "PENDING_FULFILLMENT",
                    "REQUEST_DECLINED",
                    "RESTOCKED",
                    "SCHEDULED",
                    "UNFULFILLED",
                )
            ),
        ):
            with self.subTest(source=source):
                self.assertEqual(self.shopify(*source)[0], expected)
        self.assertEqual(self.shopify("PAID", "FULFILLED", when)[1], "PAID/FULFILLED/CANCELLED")
        self.assertEqual(self.shopify(None, "OPEN", when)[1], "null/OPEN/CANCELLED")

    def test_woocommerce_orders(self) -> None:
        for source, expected in (
            ("pending", "pending"),
            ("on-hold", "pending"),
            ("processing", "paid"),
            ("completed", "completed"),
            ("cancelled", "cancelled"),
            ("refunded", "refunded"),
            ("failed", "failed"),
            ("trash", "trashed"),
            ("checkout-draft", "draft"),
        ):
            with self.subTest(source=source):
                self.assertEqual(self.woo(source), (expected, source))

    def test_unknown_status_is_kept_and_not_guessed(self) -> None:
        self.assertEqual(self.woo("lay-away"), ("unknown", "lay-away"))
        self.assertEqual(self.woo("Processing"), ("unknown", "Processing"))
        self.assertEqual(self.shopify("LAY_AWAY"), ("unknown", "LAY_AWAY/UNFULFILLED"))
        self.assertEqual(self.shopify("PAID", "TELEPORTED"), ("unknown", "PAID/TELEPORTED"))
        self.assertEqual(self.shopify("REFUNDED", "TELEPORTED"), ("unknown", "REFUNDED/TELEPORTED"))
        # Shopify may send null here and does not say what it means.
        self.assertEqual(self.shopify(None), ("unknown", "null/UNFULFILLED"))
        product = from_shopify(Resource.PRODUCT, shopify_data.product() | {"status": "SEASONAL"})
        self.assertEqual((product.status, product.source_status), ("unknown", "SEASONAL"))
        product = from_woo(Resource.PRODUCT, woocommerce_product(status="seasonal"))
        self.assertEqual((product.status, product.source_status), ("unknown", "seasonal"))

    def test_products(self) -> None:
        for source, expected in (("ACTIVE", "active"), ("ARCHIVED", "archived"), ("UNLISTED", "unlisted")):
            product = from_shopify(Resource.PRODUCT, shopify_data.product() | {"status": source})
            self.assertEqual(product.status, expected)
        for source, expected in (("publish", "active"), ("private", "private"), ("future", "draft")):
            self.assertEqual(from_woo(Resource.PRODUCT, woocommerce_product(status=source)).status, expected)

    def test_tables_use_only_the_listed_values(self) -> None:
        orders = {*statuses.SHOPIFY_PAYMENT.values(), *statuses.WOOCOMMERCE_ORDER.values()}
        self.assertLessEqual(orders, statuses.ORDER_VALUES - {statuses.UNKNOWN})
        products = {*statuses.SHOPIFY_PRODUCT.values(), *statuses.WOOCOMMERCE_PRODUCT.values()}
        self.assertLessEqual(products, statuses.PRODUCT_VALUES - {statuses.UNKNOWN})


class OrderTest(MapperTest):
    def test_order_without_lines(self) -> None:
        self.assertEqual(from_shopify(Resource.ORDER, shopify_order(lineItems=[])).lines, ())
        self.assertEqual(from_woo(Resource.ORDER, woocommerce_order(line_items=[])).lines, ())
        self.refuses(
            lambda: from_woo(Resource.ORDER, woocommerce_order(line_items=None)), "order.line_items is not a list"
        )

    def test_line_of_a_deleted_product(self) -> None:
        line = from_shopify(Resource.ORDER, self.shopify_lines(variant=None, sku=None)).lines[0]
        self.assertEqual((line.source_variant_id, line.sku, line.title), (None, None, "Blue mug"))
        line = from_woo(Resource.ORDER, self.woo_lines(product_id=0, sku=None)).lines[0]
        self.assertEqual((line.source_variant_id, line.sku, line.title), (None, None, "Blue mug"))

    def test_line_of_a_variation_names_the_variation(self) -> None:
        line = from_woo(Resource.ORDER, self.woo_lines(variation_id=611)).lines[0]
        self.assertEqual(line.source_variant_id, "611")

    def test_line_without_units(self) -> None:
        line = from_woo(Resource.ORDER, self.woo_lines(quantity=0, subtotal="0.00")).lines[0]
        self.assertEqual((line.quantity, line.unit_price), (0, None))
        # One odd line does not cost us the order, and its price is not made up.
        content = woocommerce_order()
        content["line_items"][0] |= {"quantity": 0}
        order = from_woo(Resource.ORDER, content)
        self.assertEqual([line.unit_price for line in order.lines], [None, Decimal("20.00")])
        self.assertEqual((order.total, order.lines[0].quantity), (Decimal("45.00"), 0))

    def test_missing_is_not_null(self) -> None:
        """Every field that a mapper uses: without it there is an error that names it."""
        orders = [
            (shopify_order(), lambda content: from_shopify(Resource.ORDER, content), {"lineItems"}),
            (woocommerce_order(), lambda content: from_woo(Resource.ORDER, content), {"line_items"}),
        ]
        for content, act, by_the_client in orders:
            used = set()
            for name in content.keys() - by_the_client:
                without = {key: value for key, value in content.items() if key != name}
                try:
                    act(without)
                except MappingError as error:
                    self.assertEqual(str(error), f"order.{name} is missing")
                    used.add(name)
            if "line_items" in content:
                self.assertEqual(used, set(woocommerce_mapper.ORDER_FIELDS))
            else:
                self.assertEqual(len(used), 11, used)
        for name in ("variant", "sku", "title", "quantity", "currentQuantity", "originalUnitPriceSet", "id"):
            content = self.shopify_lines()
            del content["lineItems"][0][name]
            act = lambda content=content: from_shopify(Resource.ORDER, content)  # noqa: E731
            self.refuses(act, f"order.lineItems[0].{name} is missing")
        for name in woocommerce_mapper.LINE_FIELDS:
            content = self.woo_lines()
            del content["line_items"][0][name]
            act = lambda content=content: from_woo(Resource.ORDER, content)  # noqa: E731
            self.refuses(act, f"order.line_items[0].{name} is missing")

    def test_null_where_there_must_be_a_value(self) -> None:
        for name, problem in (("name", "is not a text"), ("updatedAt", "is not a time")):
            act = lambda name=name: from_shopify(Resource.ORDER, shopify_order(**{name: None}))  # noqa: E731
            self.refuses(act, f"order.{name} {problem}")
        for name, problem in (
            ("status", "is not a text"),
            ("date_modified_gmt", "is not a time"),
            ("id", "is not an id"),
        ):
            act = lambda name=name: from_woo(Resource.ORDER, woocommerce_order(**{name: None}))  # noqa: E731
            self.refuses(act, f"order.{name} {problem}")

    def test_times(self) -> None:
        def created(text: object) -> datetime:
            return from_shopify(Resource.ORDER, shopify_order(createdAt=text)).source_created_at

        self.assertEqual(created("2026-12-28T10:00:00.123456789Z"), datetime(2026, 12, 28, 10, 0, 0, 123456, UTC))
        self.assertEqual(created("2026-12-28T10:00:00-05:00"), datetime(2026, 12, 28, 15, tzinfo=UTC))
        self.refuses(lambda: created("2026-12-28T10:00:00"), "order.createdAt is a time without a zone")
        for wrong in ("2026-13-01T00:00:00Z", "2026-12-28", 5, "", "0001-01-01T00:00:00+01:00"):
            self.refuses(lambda wrong=wrong: created(wrong), "order.createdAt is not a time")
        # The clock of the shop is never used: it has no zone and is seven hours ahead.
        woo = from_woo(Resource.ORDER, woocommerce_order())
        self.assertEqual(woo.source_created_at, datetime(2026, 12, 28, 10, tzinfo=UTC))

    def test_ids(self) -> None:
        for wrong in ("1001", "gid://shopify/Customer/1001", "gid://shopify/Order/", "gid://shopify/Order/1?x=1", "x"):
            act = lambda wrong=wrong: from_shopify(Resource.ORDER, shopify_order(id=wrong))  # noqa: E731
            self.refuses(act, "order.id is not a global id of the type Order")
        for wrong in (0, -1, True, "x", Decimal("1.0"), 10**20):
            act = lambda wrong=wrong: from_woo(Resource.ORDER, woocommerce_order(id=wrong))  # noqa: E731
            self.refuses(act, "order.id is not an id")

    def test_text_that_postgres_cannot_hold(self) -> None:
        for wrong in ("a\0b", "a\ud800b"):
            act = lambda wrong=wrong: from_woo(Resource.ORDER, self.woo_lines(name=wrong))  # noqa: E731
            self.refuses(act, "order.line_items[0].name holds a character that cannot be stored")

    def test_part_of_the_lines(self) -> None:
        self.assertFalse(from_shopify(Resource.ORDER, shopify_order(), complete=False).complete)
        self.assertTrue(from_shopify(Resource.ORDER, shopify_order()).complete)
        self.assertFalse(from_woo(Resource.ORDER, woocommerce_order(), complete=False).complete)


class ProductTest(MapperTest):
    def test_shopify(self) -> None:
        product = from_shopify(Resource.PRODUCT, shopify_data.product())
        self.assertEqual((product.source_id, product.status, product.source_status), ("501", "active", "ACTIVE"))
        variant = product.variants[1]
        self.assertEqual((variant.source_id, variant.source_item_id), ("50100001", "50100001"))
        self.assertEqual((variant.price, variant.sku), (Decimal("12.34"), "SKU-7788"))

    def test_shopify_times_are_those_of_each_object(self) -> None:
        content = shopify_data.product()
        content["variants"][1]["updatedAt"] = shopify_data.when(7)
        product = from_shopify(Resource.PRODUCT, content)
        self.assertEqual(product.source_updated_at.minute, 0)
        self.assertEqual([variant.source_updated_at.minute for variant in product.variants], [0, 7])
        content = shopify_data.item()
        content["inventoryLevels"][1]["updatedAt"] = shopify_data.when(7)
        stock = from_shopify(Resource.STOCK, content)
        self.assertEqual([level.source_updated_at.minute for level in stock.levels], [0, 7])

    def test_part_of_the_children(self) -> None:
        """A list that is not whole must never look whole: what is missing in it would count as removed."""
        for complete in (False, True):
            states = [
                from_shopify(Resource.PRODUCT, shopify_data.product(), complete),
                from_shopify(Resource.STOCK, shopify_data.item(), complete),
                from_woo(Resource.PRODUCT, woocommerce_product(type="variable"), complete=complete),
            ]
            self.assertEqual([state.complete for state in states], [complete] * 3)

    def test_simple_product_is_its_own_variant(self) -> None:
        product = from_woo(Resource.PRODUCT, woocommerce_product())
        (variant,) = product.variants
        self.assertEqual((product.source_id, variant.source_id, variant.source_item_id), ("601", "601", "601"))
        self.assertEqual((variant.price, variant.sku, variant.currency), (Decimal("10.00"), "MUG-1", "USD"))

    def test_variable_product(self) -> None:
        parent = woocommerce_product(type="variable", price="12.5")
        shared = woocommerce_variation(612, manage_stock="parent", stock_quantity=7, price="", date_modified_gmt=None)
        product = from_woo(Resource.PRODUCT, parent, woocommerce_variation(611), shared)
        self.assertEqual([variant.source_id for variant in product.variants], ["611", "612"])
        # The second one takes its stock from the parent, so both rows of the copy name the same item.
        self.assertEqual([variant.source_item_id for variant in product.variants], ["611", "601"])
        self.assertEqual([variant.price for variant in product.variants], [Decimal("12.5"), None])
        self.assertEqual([variant.sku for variant in product.variants], [None, None])
        # A variation without a time takes the one of its parent.
        self.assertEqual([variant.source_updated_at.minute for variant in product.variants], [45, 30])

    def test_kinds_without_a_variant_of_their_own(self) -> None:
        for kind in ("variable", "variable-subscription", "grouped"):
            self.assertEqual(from_woo(Resource.PRODUCT, woocommerce_product(type=kind)).variants, ())
        self.assertEqual(len(from_woo(Resource.PRODUCT, woocommerce_product(type="subscription")).variants), 1)

    def test_kind_of_a_plugin_that_has_variations(self) -> None:
        """The client asks every kind that it does not know for variations."""
        product = from_woo(Resource.PRODUCT, woocommerce_product(type="box"), woocommerce_variation(611))
        self.assertEqual([variant.source_id for variant in product.variants], ["611"])

    def test_variation_is_never_a_product(self) -> None:
        self.refuses(
            lambda: from_woo(Resource.PRODUCT, woocommerce_variation(611)),
            "product.type is variation: the parent product must be read",
        )

    def test_missing_is_not_null(self) -> None:
        for fields, base, act in (
            (woocommerce_mapper.PRODUCT_FIELDS, woocommerce_product(), lambda c: from_woo(Resource.PRODUCT, c)),
            (
                woocommerce_mapper.VARIATION_FIELDS,
                woocommerce_variation(611),
                lambda c: from_woo(Resource.PRODUCT, woocommerce_product(type="variable"), c),
            ),
        ):
            for name in set(fields) - {"stock_quantity"}:  # only the stock needs that one
                without = {key: value for key, value in base.items() if key != name}
                error, _ = error_of(lambda without=without, act=act: act(without))
                self.assertRegex(str(error), rf"\Aproduct(\.variations\[0\])?\.{name} is missing\Z")


class StockTest(MapperTest):
    def test_shopify(self) -> None:
        stock = from_shopify(Resource.STOCK, shopify_data.item())
        self.assertEqual(stock.source_id, "701")
        self.assertEqual([(level.source_location_id, level.available) for level in stock.levels], [("0", 7), ("1", 7)])

    def test_stock_that_is_not_tracked_is_not_zero(self) -> None:
        stock = from_shopify(Resource.STOCK, shopify_data.item() | {"tracked": False})
        self.assertEqual([level.available for level in stock.levels], [None, None])
        stock = from_woo(Resource.STOCK, woocommerce_product(manage_stock=False, stock_quantity=None))
        self.assertEqual([(level.source_location_id, level.available) for level in stock.levels], [("default", None)])
        stock = from_woo(Resource.STOCK, woocommerce_product(stock_quantity=-2))
        self.assertEqual(stock.levels[0].available, -2)

    def test_quantity_that_is_not_there_is_an_error(self) -> None:
        self.refuses(
            lambda: from_woo(Resource.STOCK, woocommerce_product(stock_quantity=None)),
            "stock.stock_quantity is not an exact number",
        )
        content = shopify_data.item(levels=1)
        for quantities in ([], [{"name": "on_hand", "quantity": 7}], [{"name": "available", "quantity": 7}] * 2):
            content["inventoryLevels"][0]["quantities"] = quantities
            self.refuses(
                lambda: from_shopify(Resource.STOCK, content),
                'inventoryItem.inventoryLevels[0].quantities does not have one entry "available"',
            )

    def test_stock_of_the_parent(self) -> None:
        """The variation has no level of its own, and a complete list says so."""
        stock = from_woo(Resource.STOCK, woocommerce_variation(611, manage_stock="parent", stock_quantity=7))
        self.assertEqual((stock.source_id, stock.levels, stock.complete), ("611", (), True))
