"""Key material for the A2A vendor demo, under ``data/keys/a2a/`` (gitignored, every file 0600).

- ``as_signing.pem`` (Mailo's AS): ES256 (P-256) key that signs issued access tokens.
- ``vendor_card.pem`` (the vendor, simulated on this machine): ES256 key for its Agent Card.
- ``vendor_card.jwk.json`` (Mailo's client): the pinned public key of the vendor's card.
- ``party_alias.key`` (Mailo's client): HMAC key, case account alias -> vendor party alias.
- ``orchestrator.secret`` (Mailo's orchestrator): OAuth client secret (``client_secret_basic``).

A private file that group or others can read is refused (``A2AKeyError``), the same rule as
``core/identity.py``. Files are created with ``O_EXCL`` so two processes cannot race.

In a real deployment the vendor's private key never leaves the vendor; here both sides share one
machine, so the pinned ``vendor_card.jwk.json`` stands in for the key a vendor would hand over
out of band (or publish at a JWKS URL Mailo has allowlisted).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_KEY_DIR = REPO_ROOT / "data" / "keys" / "a2a"

AS_KEY_FILE = "as_signing.pem"
VENDOR_KEY_FILE = "vendor_card.pem"
VENDOR_PIN_FILE = "vendor_card.jwk.json"
PARTY_ALIAS_KEY_FILE = "party_alias.key"
CLIENT_SECRET_FILE = "orchestrator.secret"


class A2AKeyError(Exception):
    """A key file is missing, malformed or readable by group/others."""


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _check_private(path: Path) -> None:
    if path.stat().st_mode & 0o077:
        raise A2AKeyError(f"{path} must be private (chmod 600)")


def _write_private(path: Path, data: bytes) -> bool:
    """Create ``path`` with mode 0600. Returns False if another process created it first."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except PermissionError:  # pragma: no cover - a shared parent we do not own
        pass
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return True


def _read_private(path: Path) -> bytes:
    _check_private(path)
    data = path.read_bytes()
    if not data.strip():
        raise A2AKeyError(f"{path} is empty")
    return data


@dataclass(frozen=True)
class SigningKey:
    """An ES256 key pair with its RFC 7638 thumbprint as ``kid``."""

    private_key: ec.EllipticCurvePrivateKey

    @classmethod
    def generate(cls) -> SigningKey:
        return cls(ec.generate_private_key(ec.SECP256R1()))

    @property
    def public_jwk(self) -> dict[str, str]:
        nums = self.private_key.public_key().public_numbers()
        jwk = {
            "kty": "EC",
            "crv": "P-256",
            "x": _b64u(nums.x.to_bytes(32, "big")),
            "y": _b64u(nums.y.to_bytes(32, "big")),
        }
        return {**jwk, "kid": jwk_thumbprint(jwk), "alg": "ES256", "use": "sig"}

    @property
    def kid(self) -> str:
        return self.public_jwk["kid"]

    def pem(self) -> bytes:
        return self.private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

    @classmethod
    def from_pem(cls, data: bytes) -> SigningKey:
        key = serialization.load_pem_private_key(data, password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
            raise A2AKeyError("expected a P-256 (ES256) private key")
        return cls(key)


def jwk_thumbprint(jwk: dict[str, str]) -> str:
    """RFC 7638 thumbprint of an EC public JWK (required members only, sorted, no spaces)."""
    members = {k: jwk[k] for k in ("crv", "kty", "x", "y")}
    canon = json.dumps(members, sort_keys=True, separators=(",", ":")).encode()
    return _b64u(hashlib.sha256(canon).digest())


def load_or_create_signing_key(path: Path) -> SigningKey:
    if not path.exists():
        _write_private(path, SigningKey.generate().pem())
    return SigningKey.from_pem(_read_private(path))


def load_or_create_secret(path: Path, nbytes: int = 32) -> bytes:
    """A random secret stored as hex (the key is the file's stripped bytes)."""
    if not path.exists():
        _write_private(path, secrets.token_hex(nbytes).encode() + b"\n")
    return _read_private(path).strip()


@dataclass(frozen=True)
class DemoKeys:
    """Every key the localhost demo needs, loaded from (or created in) one directory."""

    as_key: SigningKey
    vendor_key: SigningKey
    vendor_pin: dict[str, str]  # the vendor card's public JWK as Mailo pinned it
    party_alias_key: bytes
    client_secret: str

    @classmethod
    def load(cls, key_dir: Path | str | None = None) -> DemoKeys:
        d = Path(key_dir) if key_dir is not None else DEFAULT_KEY_DIR
        as_key = load_or_create_signing_key(d / AS_KEY_FILE)
        vendor_key = load_or_create_signing_key(d / VENDOR_KEY_FILE)
        pin_path = d / VENDOR_PIN_FILE
        if not pin_path.exists():
            # Trust on first setup: Mailo records the vendor's public key once, out of band.
            _write_private(pin_path, json.dumps(vendor_key.public_jwk, indent=2).encode())
        pin = json.loads(_read_private(pin_path))
        return cls(
            as_key=as_key,
            vendor_key=vendor_key,
            vendor_pin=pin,
            party_alias_key=load_or_create_secret(d / PARTY_ALIAS_KEY_FILE),
            client_secret=load_or_create_secret(d / CLIENT_SECRET_FILE).decode(),
        )

    @classmethod
    def ephemeral(cls) -> DemoKeys:
        """In-memory keys (nothing on disk). For tests."""
        vendor_key = SigningKey.generate()
        return cls(
            as_key=SigningKey.generate(),
            vendor_key=vendor_key,
            vendor_pin=vendor_key.public_jwk,
            party_alias_key=secrets.token_bytes(32),
            client_secret=secrets.token_hex(32),
        )
