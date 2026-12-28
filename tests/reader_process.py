"""The real worker with the real readers, as `just worker` starts it. Only the address behind the shop is replaced.

Arguments: port of the fake server, file of its authority.
"""

import sys

from commerce_connector import readers, worker
from fake_shopify import http_client

port, authority = sys.argv[1:]
print("ready", flush=True)
sys.stdin.readline()
worker.main(readers.from_environment(http_client(int(port), authority)))
