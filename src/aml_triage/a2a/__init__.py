"""A2A at one trust boundary: an outside screening vendor behind OAuth token exchange.

Demo only, all on localhost, synthetic list (docs/a2a.md).

- ``keys``: ES256 keys, the party-alias key and the client secret in ``data/keys/a2a/`` (0600).
- ``tokens``: the RFC 8693 / RFC 10092 access token: claims, signing, the vendor's checks.
- ``auth_server``: Mailo's mini authorization server (token exchange: Biscuit hop -> JWT).
- ``vendor``: the vendor's A2A server (``a2a-sdk``), signed Agent Card, skill ``screen_parties``.
- ``client``: ``screen(case_dir, aliases, ...)``, which verifies the card before calling and
  labels the reply untrusted.
"""

from aml_triage.a2a.client import (
    CardVerificationError,
    InputRefused,
    TokenExchangeError,
    VendorCallError,
    VendorConfig,
    VendorError,
    party_alias,
    screen,
    screen_async,
)

__all__ = [
    "CardVerificationError",
    "InputRefused",
    "TokenExchangeError",
    "VendorCallError",
    "VendorConfig",
    "VendorError",
    "party_alias",
    "screen",
    "screen_async",
]
