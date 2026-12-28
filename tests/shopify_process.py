"""A real process that reads orders through the client, for the tests that need several processes or kill one.

Arguments: port of the fake server, file of its authority, tenant id, shop id, number of reads.
"""

import logging
import sys
import time
from uuid import UUID

from commerce_connector.reader import ReadRequest, Resource, ThrottledError
from commerce_connector.secret_box import SecretBox
from commerce_connector.shopify_client import ShopifyClient
from commerce_connector.shopify_oauth import ShopifyApp
from commerce_connector.tokens import TokenProvider
from fake_shopify import http_client

port, authority, tenant, shop, reads = sys.argv[1:]
logging.basicConfig(level=logging.INFO)
tokens = TokenProvider(SecretBox.from_environment(), ShopifyApp.from_environment(), http_client(int(port), authority))
client = ShopifyClient(tokens)
request = ReadRequest(UUID(tenant), UUID(shop), "shopify", Resource.ORDER, "1001")
print("ready", flush=True)
sys.stdin.readline()
done, waits = 0, 0
while done < int(reads):
    try:
        client.read(request, 30)
        done += 1
    except ThrottledError as error:
        waits += 1
        time.sleep(error.wait_seconds)
print(f"finished {done} {waits}", flush=True)
