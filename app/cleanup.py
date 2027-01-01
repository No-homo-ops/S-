"""Headless cleanup helpers used by the uninstaller (--cleanup-userdata)."""
from __future__ import annotations

CLEANUP_USERDATA_FLAG = "--cleanup-userdata"
# Must match KeyringTokenStore.SERVICE_NAME in app/vk_client/auth.py.
KEYRING_SERVICE = "vk-music-player"
KEYRING_ACCOUNTS = ("default",)


def cleanup_userdata() -> int:
    """Close auth_profile browser, delete keyring token/cookies and remove auth_profile."""
    close_profile = None
    clear_profile = None
    try:
        from app.vk_client.web_session import clear_auth_profile, close_auth_profile_browsers

        close_profile = close_auth_profile_browsers
        clear_profile = clear_auth_profile
    except Exception:
        pass

    # Stop the persistent-profile browser first, without deleting the folder yet.
    if close_profile is not None:
        try:
            close_profile()
        except Exception:
            pass

    try:
        import keyring
    except Exception:
        keyring = None
    keyring_store = None
    try:
        from app.vk_client.auth import KeyringTokenStore

        keyring_store = KeyringTokenStore()
    except Exception:
        keyring_store = None
    if keyring is not None:
        for account in KEYRING_ACCOUNTS:
            if keyring_store is not None:
                try:
                    keyring_store.delete(account=account)
                    continue
                except Exception:
                    pass
            try:
                keyring.delete_password(KEYRING_SERVICE, account)
            except Exception:
                # Entry may already be missing or the backend may be unavailable.
                pass

    # Always remove auth_profile, even if keyring is unavailable.
    if clear_profile is not None:
        try:
            clear_profile()
        except Exception:
            pass
    return 0
