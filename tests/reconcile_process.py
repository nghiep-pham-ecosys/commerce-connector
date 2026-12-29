"""The real job with the real clients, as `just reconcile` starts it. Only the address behind the shop is replaced.

Arguments: port of the fake server, file of its authority, then the arguments of the job.
"""

import sys

from commerce_connector import lists, reconcile
from fake_shopify import http_client

port, authority, *arguments = sys.argv[1:]
print("ready", flush=True)
sys.stdin.readline()
reconcile.main(lists.from_environment(http_client(int(port), authority)), arguments)
