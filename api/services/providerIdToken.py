"""
providerIdToken.py

Checks the ID token that a Google or Microsoft sign-in sends, so that the account comes from the provider and not from the request.
"""

__all__ = ["confirmProviderSignIn"]


import os
import time

import httpx
from jose import JWTError, jwt
from jose.exceptions import JOSEError

from api.models import LoginWithProvider
from utils.exceptionHandler import CustomException
from utils.logger import logger

_KEY_URLS = {
    "google": "https://www.googleapis.com/oauth2/v3/certs",
    "azure-ad": "https://login.microsoftonline.com/common/discovery/v2.0/keys",
}
_CLIENT_ID_SETTINGS = {"google": "GOOGLE_CLIENT_IDS", "azure-ad": "MICROSOFT_CLIENT_IDS"}
_GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
_SHARED_TENANTS = ("common", "organizations", "consumers")
_KEYS_LIFETIME_SECONDS = 3600
# An unknown key ID may mean the provider rotated its keys, or that someone made it up: look again, but not every time.
_KEYS_REFRESH_GAP_SECONDS = 60
_UNAVAILABLE_MESSAGE = "Sign-in is temporarily unavailable. Please try again in a moment."

_keyCache: dict[str, tuple[float, dict]] = {}


def _signingKey(provider: str, keyId) -> dict:
    fetchedAt, keys = _keyCache.get(provider, (float("-inf"), {}))
    age = time.monotonic() - fetchedAt
    if age > _KEYS_LIFETIME_SECONDS or (keyId not in keys and age > _KEYS_REFRESH_GAP_SECONDS):
        try:
            response = httpx.get(_KEY_URLS[provider], timeout=5).raise_for_status()
            keys = {key["kid"]: key for key in response.json()["keys"]}
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            raise CustomException(e, statusCode=503, uiMessage=_UNAVAILABLE_MESSAGE) from e
        _keyCache[provider] = (time.monotonic(), keys)
    if keyId not in keys:
        raise JWTError("Unknown signing key")
    return keys[keyId]


def _checkMicrosoftTenant(claims: dict, key: dict, tenant: str) -> None:
    tokenTenant = claims.get("tid")
    issuer = f"https://login.microsoftonline.com/{tokenTenant}/v2.0"
    # Each published key names the tenant it may sign for, or {tenantid} for any.
    if claims["iss"] != issuer or key.get("issuer", "").replace("{tenantid}", str(tokenTenant)) != issuer:
        raise JWTError("Invalid issuer")
    if tenant in _SHARED_TENANTS:
        # Any tenant's administrator can write any address into `email`. xms_edov is Microsoft's word that the address
        # belongs to that tenant. It is documented as a boolean, but also arrives as "1".
        if str(claims.get("xms_edov")).lower() not in ("true", "1"):
            raise JWTError("Email domain not verified by Microsoft (xms_edov)")
    elif tokenTenant != tenant:
        raise JWTError("Token from another tenant")


def confirmProviderSignIn(loginDetails: LoginWithProvider) -> LoginWithProvider:
    """
    Verify the sign-in's ID token and return the sign-in with the token's own email and subject.

    Raises:
        CustomException:
            401 - The token is not a valid one for this app
            403 - The request names a different email than the token
            503 - The token cannot be checked now: the provider's keys or our settings are missing
    """
    provider = loginDetails.provider.value
    clientIds = [value.strip() for value in os.environ.get(_CLIENT_ID_SETTINGS[provider], "").split(",") if value.strip()]
    tenant = os.environ.get("MICROSOFT_TENANT_ID", "").strip().lower()
    if not clientIds or (provider == "azure-ad" and not tenant):
        logger.error("Provider ID token refused, settings missing: provider={}", provider)
        raise CustomException(ValueError("Sign-in settings missing"), statusCode=503, uiMessage=_UNAVAILABLE_MESSAGE)
    try:
        keyId = jwt.get_unverified_header(loginDetails.idToken).get("kid")
        if not isinstance(keyId, str):
            raise JWTError("No signing key named")
        key = _signingKey(provider, keyId)
        # require_aud would make jose compare with one audience only; the check is below. at_hash needs the access token.
        claims = jwt.decode(loginDetails.idToken, key, algorithms=["RS256"], options={
            "require_exp": True, "require_iss": True, "require_sub": True,
            "verify_aud": False, "verify_at_hash": False, "leeway": 60,
        })
        if claims.get("aud") not in clientIds:
            raise JWTError("Invalid audience")
        if provider == "azure-ad":
            _checkMicrosoftTenant(claims, key, tenant)
        elif claims["iss"] not in _GOOGLE_ISSUERS:
            raise JWTError("Invalid issuer")
        elif claims.get("email_verified") is not True:
            raise JWTError("Email not verified")
        if not claims.get("email"):
            raise JWTError("No email in the token")
    except JOSEError as e:
        raise CustomException(e, statusCode=401, uiMessage="Your sign-in could not be confirmed. Please sign in again.") from e
    if claims["email"] != loginDetails.email:
        raise CustomException(ValueError("Token and request name different emails"), statusCode=403,
                              uiMessage="This sign-in belongs to a different email address.")
    return loginDetails.model_copy(update={"email": claims["email"], "sub": claims["sub"]})
