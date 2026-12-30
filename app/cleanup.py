"""Headless cleanup helpers used by the uninstaller (--cleanup-userdata)."""
from __future__ import annotations

CLEANUP_USERDATA_FLAG = "--cleanup-userdata"
# Must match KeyringTokenStore.SERVICE_NAME in app/vk_client/auth.py.
KEYRING_SERVICE = "vk-music-player"
KEYRING_ACCOUNTS = ("default",)


def cleanup_userdata() -> int:
    """Delete the saved VK token from Windows Credential Manager; never show GUI."""
    try:
        import keyring
    except Exception:
        return 0
    for account in KEYRING_ACCOUNTS:
        try:
            keyring.delete_password(KEYRING_SERVICE, account)
        except Exception:
            # Entry may already be missing or the backend may be unavailable.
            pass
    return 0
