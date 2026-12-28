"""Report the account associated with this machine's protected local cache."""

import re

from .keyvault import KeyVaultError, unseal_keys


def local_identity() -> dict:
    try:
        storage, _fingerprint, _keys = unseal_keys()
    except (KeyVaultError, OSError, ValueError):
        return {"accountId": None}
    # Match the account-directory suffix handling in upstream WeChatDB.wxid.
    return {"accountId": re.sub(r"_\w{4}$", "", storage) or None}
