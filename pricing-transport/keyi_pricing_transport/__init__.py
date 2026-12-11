"""Box-to-VPS transport for an already published weidian final-price inbox.

The shared inbox is not a VPS automatic source. This package copies a stable
snapshot over managed SSH and lets one locked writer on the VPS POST the
existing keyi-test pricing route. It does not re-halve prices or refresh TTL.
"""

__version__ = "0.1.0"
