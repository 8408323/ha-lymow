"""AWS Cognito SRP authentication for Lymow."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import aiohttp

from .const import COGNITO_DOMAINS, REGION_CONFIG

_LOGGER = logging.getLogger(__name__)

# SRP constants
N_HEX = (
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD1"
    "29024E088A67CC74020BBEA63B139B22514A08798E3404DD"
    "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245"
    "E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3D"
    "C2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
    "83655D23DCA3AD961C62F356208552BB9ED529077096966D"
    "670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9"
    "DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
    "15728E5A8AAAC42DAD33170D04507A33A85521ABDF1CBA64"
    "ECFB850458DBEF0A8AEA71575D060C7DB3970F85A6E1E4C7"
    "ABF5AE8CDB0933D71E8C94E04A25619DCEE3D2261AD2EE6B"
    "F12FFA06D98A0864D87602733EC86A64521F2B18177B200C"
    "BBE117577A615D6C770988C0BAD946E208E24FA074E5AB31"
    "43DB5BFCE0FD108E4B82D120A93AD2CAFFFFFFFFFFFFFFFF"
)
G_HEX = "2"
INFO_BITS = b"Caldera Derived Key"
OAUTH_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)


class LymowAuthError(ValueError):
    """Raised when Cognito authentication fails."""


class LymowAuthConnectionError(LymowAuthError):
    """Raised when Cognito could not be reached or failed server-side (retryable)."""


def _http_error(status: int, message: str) -> LymowAuthError:
    """5xx/408/429 are outages, timeouts or throttling; other 4xx mean the credentials were rejected.

    Cognito reports throttling as HTTP 400 with a TooManyRequests/LimitExceeded
    ``__type``, so the body (included in ``message``) is checked too."""
    throttled = "TooManyRequestsException" in message or "LimitExceededException" in message
    transient = status >= 500 or status in (408, 429) or throttled
    return (LymowAuthConnectionError if transient else LymowAuthError)(message)


async def _read_json(resp: aiohttp.ClientResponse, what: str) -> Any:
    """An HTML error page or truncated body is an outage, not rejected credentials."""
    try:
        return await resp.json(content_type=None)
    except ValueError as exc:
        raise LymowAuthConnectionError(f"{what} response was not valid JSON") from exc


def _has_str_fields(data: Any, keys: tuple[str, ...]) -> bool:
    return isinstance(data, dict) and all(isinstance(data.get(k), str) and data[k] for k in keys)


def _pad_hex(n: int) -> str:
    h = hex(n)[2:]
    if len(h) % 2:
        h = "0" + h
    if h[0] in "89abcdef":
        h = "00" + h
    return h


def _hex_hash(h: str) -> str:
    return hashlib.sha256(bytes.fromhex(h)).hexdigest()


def _hash_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hex_to_long(h: str) -> int:
    return int(h, 16)


def _get_random(n_bytes: int) -> int:
    return int.from_bytes(os.urandom(n_bytes), "big")


def _long_to_hex(n: int) -> str:
    return f"{n:x}"


class SRPClient:
    def __init__(self, username: str, password: str, pool_id: str) -> None:
        self.username = username
        self.password = password
        self.pool_name = pool_id.split("_")[1]
        self.N = _hex_to_long(N_HEX)
        self.g = _hex_to_long(G_HEX)
        self.k = _hex_to_long(_hex_hash("00" + N_HEX + "0" + G_HEX))
        self.a = _get_random(128) % self.N
        self.A = pow(self.g, self.a, self.N)
        if self.A % self.N == 0:
            raise ValueError("SRP A is invalid")

    @property
    def srp_a(self) -> str:
        return _long_to_hex(self.A)

    def process_challenge(
        self, username: str, salt_hex: str, srp_b_hex: str, secret_block_b64: str, timestamp: str
    ) -> str:
        B = _hex_to_long(srp_b_hex)
        if B % self.N == 0:
            raise ValueError("SRP B is invalid")

        u = _hex_to_long(_hex_hash(_pad_hex(self.A) + _pad_hex(B)))
        if u == 0:
            raise ValueError("U cannot be zero")

        username_password_hash = _hash_sha256((self.pool_name + username + ":" + self.password).encode("utf-8"))
        x = _hex_to_long(_hex_hash(_pad_hex(_hex_to_long(salt_hex)) + username_password_hash))

        g_mod_pow_xn = pow(self.g, x, self.N)
        s = pow(B - self.k * g_mod_pow_xn, self.a + u * x, self.N)

        hkdf = _compute_hkdf(
            bytearray.fromhex(_pad_hex(s)),
            bytearray.fromhex(_pad_hex(u)),
        )

        msg = (
            bytearray(self.pool_name, "utf-8")
            + bytearray(username, "utf-8")
            + bytearray(base64.b64decode(secret_block_b64))
            + bytearray(timestamp, "utf-8")
        )
        return base64.b64encode(hmac.new(hkdf, msg, hashlib.sha256).digest()).decode()


def _compute_hkdf(ikm: bytearray, salt: bytearray) -> bytes:
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    info_bits_update = INFO_BITS + b"\x01"
    return hmac.new(prk, info_bits_update, hashlib.sha256).digest()[:16]


class LymowAuth:
    """Handles Cognito SRP login and returns tokens + detected region."""

    _COGNITO_IDP = "https://cognito-idp.{region}.amazonaws.com/"

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    def get_oauth_authorize_url(
        self,
        *,
        region: str,
        redirect_uri: str,
        provider: str = "Google",
        state: str | None = None,
        code_challenge: str | None = None,
    ) -> str:
        """Build a Cognito Hosted UI authorization URL."""
        domain, client_id = self._oauth_config(region)
        params = {
            "client_id": client_id,
            "response_type": "code",
            "scope": "openid aws.cognito.signin.user.admin",
            "redirect_uri": redirect_uri,
            "identity_provider": provider,
        }
        if state:
            params["state"] = state
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        return f"https://{domain}/oauth2/authorize?{urlencode(params)}"

    async def exchange_oauth_code(
        self,
        *,
        region: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> dict[str, Any]:
        """Exchange an OAuth authorization code for Cognito tokens."""
        return await self._request_oauth_tokens(
            region,
            {
                "grant_type": "authorization_code",
                "client_id": self._oauth_config(region)[1],
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            },
        )

    async def refresh_oauth_tokens(self, *, refresh_token: str, region: str) -> dict[str, Any]:
        """Refresh Cognito tokens through the Hosted UI token endpoint."""
        result = await self._request_oauth_tokens(
            region,
            {
                "grant_type": "refresh_token",
                "client_id": self._oauth_config(region)[1],
                "refresh_token": refresh_token,
            },
        )
        result["RefreshToken"] = result.get("RefreshToken") or refresh_token
        return result

    async def _request_oauth_tokens(self, region: str, payload: dict[str, str]) -> dict[str, Any]:
        domain, _ = self._oauth_config(region)
        try:
            async with self._session.post(
                f"https://{domain}/oauth2/token",
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=OAUTH_REQUEST_TIMEOUT,
            ) as resp:
                if not resp.ok:
                    await resp.read()
                    raise _http_error(resp.status, f"OAuth token request failed with HTTP {resp.status}")
                try:
                    data = await resp.json(content_type=None)
                except (aiohttp.ContentTypeError, UnicodeDecodeError, ValueError) as exc:
                    raise LymowAuthConnectionError("OAuth token response was not valid JSON") from exc
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise LymowAuthConnectionError("OAuth token request could not be completed") from exc

        access_token = data.get("access_token") if isinstance(data, dict) else None
        id_token = data.get("id_token") if isinstance(data, dict) else None
        if not isinstance(access_token, str) or not access_token or not isinstance(id_token, str) or not id_token:
            # A garbled 200 doesn't prove the token was rejected — retry, don't reauth.
            raise LymowAuthConnectionError("OAuth token response was missing required fields")
        refresh_token = data.get("refresh_token")
        return {
            "AccessToken": access_token,
            "IdToken": id_token,
            # Only a non-empty string is usable; anything else falls back to the stored token.
            "RefreshToken": refresh_token if isinstance(refresh_token, str) and refresh_token else None,
            "ExpiresIn": data.get("expires_in", 3600),
            "TokenType": data.get("token_type", "Bearer"),
        }

    @staticmethod
    def _oauth_config(region: str) -> tuple[str, str]:
        domain = COGNITO_DOMAINS.get(region)
        config = REGION_CONFIG.get(region)
        client_id = config.get("client_id") if config else None
        if not domain or not client_id:
            raise LymowAuthError("OAuth is not configured for the selected region")
        return domain, client_id

    async def login(self, username: str, password: str) -> dict[str, Any]:
        """Attempt login against all known regions, return tokens + region."""
        any_transient = False
        for region in ["eu-west-1", "us-east-2", "ap-southeast-2", "ap-east-1"]:
            try:
                return await self.login_region(username, password, region)
            except Exception as exc:
                _LOGGER.debug("[%s] login failed: %s", region, exc)
                any_transient |= isinstance(exc, (LymowAuthConnectionError, aiohttp.ClientError, OSError))
                continue
        # A region that didn't answer may be the account's real one, so any
        # transient failure keeps the overall result retryable.
        raise (LymowAuthConnectionError if any_transient else LymowAuthError)("Login failed for all regions")

    async def login_region(self, username: str, password: str, region: str) -> dict[str, Any]:
        """Attempt login against a specific region (user-selected override)."""
        # Each region's Cognito pool has its own app client (APK bundle).
        cfg = REGION_CONFIG[region]
        pool_id: str = cfg["user_pool_id"]  # type: ignore[assignment]
        client_id: str = cfg["client_id"]  # type: ignore[assignment]
        result = await self._srp_login(username, password, region, pool_id, client_id)
        result["region"] = region
        return result

    async def _srp_login(
        self,
        username: str,
        password: str,
        region: str,
        pool_id: str,
        client_id: str,
    ) -> dict[str, Any]:
        url = self._COGNITO_IDP.format(region=region)
        headers = {
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth",
        }

        srp = SRPClient(username, password, pool_id)
        payload = {
            "AuthFlow": "USER_SRP_AUTH",
            "AuthParameters": {
                "USERNAME": username,
                "SRP_A": srp.srp_a,
            },
            "ClientId": client_id,
        }

        async with self._session.post(url, json=payload, headers=headers) as resp:
            if not resp.ok:
                body = await resp.text()
                raise _http_error(resp.status, f"HTTP {resp.status}: {body}")
            data = await _read_json(resp, "Cognito challenge")

        params = data.get("ChallengeParameters") if isinstance(data, dict) else None
        if not _has_str_fields(params, ("USER_ID_FOR_SRP", "SALT", "SRP_B", "SECRET_BLOCK")):
            raise LymowAuthConnectionError("Cognito challenge response was missing required fields")
        now = datetime.now(UTC)
        # Cognito requires day without leading zero: "Mon Jan 1 00:00:00 UTC 2024"
        timestamp = f"{now.strftime('%a %b')} {now.day} {now.strftime('%H:%M:%S UTC %Y')}"

        signature = srp.process_challenge(
            params["USER_ID_FOR_SRP"],
            params["SALT"],
            params["SRP_B"],
            params["SECRET_BLOCK"],
            timestamp,
        )

        headers["X-Amz-Target"] = "AWSCognitoIdentityProviderService.RespondToAuthChallenge"
        payload = {
            "ChallengeName": "PASSWORD_VERIFIER",
            "ChallengeResponses": {
                "USERNAME": params["USER_ID_FOR_SRP"],
                "PASSWORD_CLAIM_SECRET_BLOCK": params["SECRET_BLOCK"],
                "TIMESTAMP": timestamp,
                "PASSWORD_CLAIM_SIGNATURE": signature,
            },
            "ClientId": client_id,
        }

        async with self._session.post(url, json=payload, headers=headers) as resp:
            if not resp.ok:
                body = await resp.text()
                raise _http_error(resp.status, f"HTTP {resp.status}: {body}")
            data = await _read_json(resp, "Cognito login")

        result = data.get("AuthenticationResult") if isinstance(data, dict) else None
        if not _has_str_fields(result, ("AccessToken", "IdToken")):
            if isinstance(data, dict) and data.get("ChallengeName"):
                raise LymowAuthError("Cognito requires an additional sign-in step")
            raise LymowAuthConnectionError("Cognito login response was missing required fields")
        return result

    async def refresh_tokens(self, refresh_token: str, region: str) -> dict[str, Any]:
        """Use a RefreshToken to obtain a fresh AccessToken + IdToken."""
        cfg = REGION_CONFIG[region]
        client_id = cfg.get("client_id") or ""
        url = self._COGNITO_IDP.format(region=region)
        headers = {
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth",
        }
        payload = {
            "AuthFlow": "REFRESH_TOKEN_AUTH",
            "AuthParameters": {"REFRESH_TOKEN": refresh_token},
            "ClientId": client_id,
        }
        async with self._session.post(url, json=payload, headers=headers) as resp:
            if not resp.ok:
                body = await resp.text()
                raise ValueError(f"Token refresh failed HTTP {resp.status}: {body}")
            data = await _read_json(resp, "Token refresh")
        result = data.get("AuthenticationResult") if isinstance(data, dict) else None
        if not isinstance(result, dict) or not all(isinstance(result.get(k), str) for k in ("AccessToken", "IdToken")):
            raise LymowAuthConnectionError("Token refresh response was missing required fields")
        return result

    async def get_aws_credentials(self, id_token: str, region: str) -> dict[str, Any]:
        """Exchange Cognito IdToken for temporary AWS credentials."""
        cfg = REGION_CONFIG[region]
        pool_id = cfg["user_pool_id"]
        identity_pool_id = cfg["identity_pool_id"]

        url = f"https://cognito-identity.{region}.amazonaws.com/"
        headers = {
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": "AWSCognitoIdentityService.GetId",
        }
        login_key = f"cognito-idp.{region}.amazonaws.com/{pool_id}"

        async with self._session.post(
            url,
            json={
                "IdentityPoolId": identity_pool_id,
                "Logins": {login_key: id_token},
            },
            headers=headers,
        ) as resp:
            resp.raise_for_status()
            get_id = await _read_json(resp, "Cognito identity")

        if not _has_str_fields(get_id, ("IdentityId",)):
            raise LymowAuthConnectionError("Cognito identity response was missing required fields")
        identity_id = get_id["IdentityId"]

        headers["X-Amz-Target"] = "AWSCognitoIdentityService.GetCredentialsForIdentity"
        async with self._session.post(
            url,
            json={
                "IdentityId": identity_id,
                "Logins": {login_key: id_token},
            },
            headers=headers,
        ) as resp:
            resp.raise_for_status()
            creds = await _read_json(resp, "Cognito credentials")

        credentials = creds.get("Credentials") if isinstance(creds, dict) else None
        if not _has_str_fields(credentials, ("AccessKeyId", "SecretKey")):
            raise LymowAuthConnectionError("Cognito credentials response was missing required fields")
        return {
            "identity_id": identity_id,
            "credentials": credentials,
        }
