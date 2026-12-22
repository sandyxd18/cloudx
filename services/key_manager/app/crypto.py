"""The cipher that protects every payload at rest: Fernet with a key derived from `key_manager_master_key`.

`key_manager_old_master_keys` (comma separated) lists keys that are only read with: a payload written under one of them is
decrypted, and `cloudx-manage key-manager rotate-master` writes it again under the primary key (docs/key-manager.md).
"""
import base64
import hashlib
import os

from cryptography.fernet import Fernet, MultiFernet


def _fernet(master_key: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(master_key.encode()).digest()))


def old_keys() -> list[str]:
    return [key.strip() for key in os.environ.get("KEY_MANAGER_OLD_MASTER_KEYS", "").split(",") if key.strip()]


primary = _fernet(os.environ["KEY_MANAGER_MASTER_KEY"])   # the only key that encrypts
cipher = MultiFernet([primary, *(_fernet(key) for key in old_keys())])   # decrypts with any of them
