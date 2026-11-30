"""The exit code that means an outage, in a module every command module can import.

A pipeline reads 75 as infrastructure and 1 as content, so only a failure of the service
itself may carry it. 75 is a network service unreachable or answering HTTP 429 or 5xx (the
PubMed and VariantValidator clients make no retries, so it comes at the first failure; a model
backend is retried by ``ask``'s backoff first), a local transport failure (offline, DNS, TLS), or
a model call, or ``claude --version``, timing out. This is a leaf: it imports nothing from the
package, so `cli`, `texts` and `triage` share one definition without a cycle.
"""

from __future__ import annotations

from typing import Final

EXIT_OUTAGE: Final = 75
