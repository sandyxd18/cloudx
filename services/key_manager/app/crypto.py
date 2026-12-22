"""The cipher that protects every payload at rest: Fernet with a key derived from `key_manager_master_key`."""
import base64
import hashlib
import os

from cryptography.fernet import Fernet


def _fernet(master_key: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(master_key.encode()).digest()))


cipher = _fernet(os.environ["KEY_MANAGER_MASTER_KEY"])
