"""The check a node makes before it uses an image's bytes (a volume from an image, a rebuild, a rescue disk).

The signature (shared.image_signature) is checked against the digest of the bytes the node itself read; `digest_of` is
asked for it once, with the signature's hash method. A server's trusted certificates (`trusted_image_certificates`)
make a signature mandatory and must hold the chain of the signer. `require_signed_images` (setting of the node) refuses
images without a signature.
"""
from __future__ import annotations

import os
from typing import Callable

from . import image_signature, key_client


class ImageTrustError(RuntimeError):
    """The image may not be used. The message says why and starts with what failed."""


def require_signed_images() -> bool:
    return os.getenv("REQUIRE_SIGNED_IMAGES", "false").strip().lower() in ("1", "true", "yes", "on")


def _certificate(cert_id: str) -> str:
    try:
        return key_client.read_certificate(cert_id)["pem"]
    except key_client.CertificateError as exc:
        raise ImageTrustError(f"image signature verification failed: {exc}") from None


def check(image: dict, digest_of: Callable[[str], bytes], trusted_ids: list[str] | None,
          require_signed: bool | None = None) -> None:
    """Raise ImageTrustError unless `image` (an image-api record) may be used."""
    require = require_signed_images() if require_signed is None else require_signed
    name = image.get("name") or image.get("id")
    try:
        sig = image_signature.signature_of(image.get("properties"))
    except image_signature.SignatureError as exc:
        raise ImageTrustError(f"image signature verification failed: {exc}") from None
    if sig is None:
        if trusted_ids:
            raise ImageTrustError(f"image {name} is not signed, but trusted certificates were asked for")
        if require:
            raise ImageTrustError(f"image {name} is not signed and this node requires signed images")
        return
    try:
        cert = image_signature.verify(sig, digest_of(sig.hash_method), _certificate(sig.certificate_id))
        if trusted_ids:
            image_signature.check_trust(cert, [_certificate(i) for i in trusted_ids])
    except image_signature.SignatureError as exc:
        raise ImageTrustError(f"image signature verification failed: {exc}") from None
