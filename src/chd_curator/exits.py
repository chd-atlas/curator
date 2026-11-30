"""The exit code that means an outage, in a module every command module can import.

A pipeline reads 75 as infrastructure (a network service unreachable, or answering 429 or
5xx after the client's own retries, or a model call timing out) and 1 as content, so only
a failure of the service itself may carry it. This is a leaf: it imports nothing from the
package, so `cli`, `texts` and `triage` share one definition without a cycle.
"""

from __future__ import annotations

from typing import Final

EXIT_OUTAGE: Final = 75
