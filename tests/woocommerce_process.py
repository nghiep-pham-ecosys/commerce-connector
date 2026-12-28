"""A real process that reads orders through the client, for the tests that need several processes or kill one.

Arguments: port of the fake server, file of its authority, tenant id, shop id, number of reads, gap, patience. It
stops at the first throttle and says how long it had to wait.
"""

import logging
import sys
from uuid import UUID

from commerce_connector.reader import ReadRequest, Resource, ThrottledError
from commerce_connector.request_pace import RequestPace
from commerce_connector.request_pace import Settings as PaceSettings
from commerce_connector.secret_box import SecretBox
from commerce_connector.tokens import TokenProvider
from commerce_connector.woocommerce_client import Settings, WooCommerceClient
from fake_shopify import http_client

port, authority, tenant, shop, reads, gap, patience = sys.argv[1:]
logging.basicConfig(level=logging.INFO)
tokens = TokenProvider(SecretBox.from_environment(), http=http_client(int(port), authority))
# These tests are about turns, not about the speed of the disk. While other tests create their databases, a commit can
# take longer than the normal 3 s.
pace = RequestPace(PaceSettings(gap=float(gap), deadline=20))
client = WooCommerceClient(tokens, pace, settings=Settings(patience=float(patience), save=20, least=20))
request = ReadRequest(UUID(tenant), UUID(shop), "woocommerce", Resource.ORDER, "1001")
print("ready", flush=True)
sys.stdin.readline()
done, wait = 0, 0
try:
    while done < int(reads):
        client.read(request, 120)
        done += 1
except ThrottledError as error:
    wait = error.wait_seconds
print(f"finished {done} {wait:.0f}", flush=True)
