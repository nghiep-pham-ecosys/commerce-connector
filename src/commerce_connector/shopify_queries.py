"""The GraphQL queries for Shopify. They only read, and they name no personal field (docs/data-model.md).

Fields and arguments, read on 2026-12-28 in the reference of version 2026-10:
https://shopify.dev/docs/api/admin-graphql/2026-10/objects/Order (LineItem, Product, ProductVariant,
InventoryItem, InventoryLevel and the queries `orders`, `products`, `inventoryItems` in the same place)

The page sizes keep every query below the limit of 1,000 points, even if each object cost one point and each
connection cost its whole page. A test checks that. Shopify's own table shows lower costs.
"""

import hashlib
from dataclasses import dataclass

from commerce_connector.reader import Resource


@dataclass(frozen=True)
class Query:
    name: str  # the name of the operation in `text`
    text: str
    root: str  # the field of the answer
    kind: str  # the type in the global ids of what is read
    children: str | None = None  # the connection inside each object

    @property
    def key(self) -> str:
        """Another text can have another cost, so it gets another key."""
        return f"{self.name}:{hashlib.sha256(self.text.encode()).hexdigest()[:12]}"


MONEY = "{ shopMoney { amount currencyCode } }"
PAGE = "pageInfo { hasNextPage endCursor }"

# All four totals, so that the choice in `shopify_mapper` can change (docs/data-model.md, "Which total").
ORDER = f"""
    id name createdAt updatedAt cancelledAt displayFinancialStatus displayFulfillmentStatus currencyCode
    originalTotalPriceSet {MONEY} totalPriceSet {MONEY} currentTotalPriceSet {MONEY} totalRefundedSet {MONEY}
"""
PRODUCT = "id title status createdAt updatedAt"
ITEM = "id tracked createdAt updatedAt"
LEVEL = 'id updatedAt location { id } quantities(names: ["available"]) { name quantity }'

# The current state of one resource with all its children, page by page.
BY_ID = {
    Resource.ORDER: Query(
        "OrderById",
        f"""query OrderById($id: ID!, $after: String) {{
  order(id: $id) {{ {ORDER}
    lineItems(first: 50, after: $after) {{
      nodes {{
        id title sku quantity currentQuantity variant {{ id }}
        originalUnitPriceSet {MONEY} discountedUnitPriceSet {MONEY}
      }}
      {PAGE}
    }}
  }}
}}""",
        "order",
        "Order",
        "lineItems",
    ),
    # The price of a variant has no currency of its own: it is in the currency of the shop.
    Resource.PRODUCT: Query(
        "ProductById",
        f"""query ProductById($id: ID!, $after: String) {{
  shop {{ currencyCode }}
  product(id: $id) {{ {PRODUCT}
    variants(first: 100, after: $after, sortKey: ID) {{
      nodes {{ id sku price updatedAt inventoryItem {{ id }} }}
      {PAGE}
    }}
  }}
}}""",
        "product",
        "Product",
        "variants",
    ),
    Resource.STOCK: Query(
        "StockById",
        f"""query StockById($id: ID!, $after: String) {{
  inventoryItem(id: $id) {{ {ITEM}
    inventoryLevels(first: 50, after: $after) {{
      nodes {{ {LEVEL} }}
      {PAGE}
    }}
  }}
}}""",
        "inventoryItem",
        "InventoryItem",
        "inventoryLevels",
    ),
}


def _listing(name: str, root: str, kind: str, first: int, sort: str, fields: str, children: str | None = None) -> Query:
    # reverse: the newest first (ADR 0002, section 4).
    text = f"""query {name}($after: String, $filter: String) {{
  {root}(first: {first}, after: $after, query: $filter, {sort}reverse: true) {{
    nodes {{ {fields} }}
    {PAGE}
  }}
}}"""
    return Query(name, text, root, kind, children)


# Lists for the comparison (issue #8), without lines and variants: what differs is read again by id. The sort
# key fits the filter, as the page about pagination advises. A list by creation is complete, because no update
# moves an object in it; a list by update is for recent changes only.
# https://shopify.dev/docs/api/usage/pagination-graphql#read-every-node-in-a-list
ORDERS_BY_UPDATE = _listing("OrdersByUpdate", "orders", "Order", 100, "sortKey: UPDATED_AT, ", ORDER)
ORDERS_BY_CREATION = _listing("OrdersByCreation", "orders", "Order", 100, "sortKey: CREATED_AT, ", ORDER)
PRODUCTS_BY_UPDATE = _listing("ProductsByUpdate", "products", "Product", 250, "sortKey: UPDATED_AT, ", PRODUCT)
PRODUCTS_BY_CREATION = _listing("ProductsByCreation", "products", "Product", 250, "sortKey: CREATED_AT, ", PRODUCT)
# Always the full list: no page says that a changed level moves the time of its item. This query has no sort
# key. An item with more than ten locations comes back as not complete and is read by id.
STOCK_BY_CREATION = _listing(
    "StockByCreation",
    "inventoryItems",
    "InventoryItem",
    25,
    "",
    f"{ITEM} inventoryLevels(first: 10) {{ nodes {{ {LEVEL} }} {PAGE} }}",
    "inventoryLevels",
)
LISTINGS = (ORDERS_BY_UPDATE, ORDERS_BY_CREATION, PRODUCTS_BY_UPDATE, PRODUCTS_BY_CREATION, STOCK_BY_CREATION)
