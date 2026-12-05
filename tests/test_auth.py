"""Tests for Lymow auth module."""

from __future__ import annotations

import base64
import hashlib
import re
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import aiohttp
import pytest
from aioresponses import aioresponses
from lymow.auth import (
    N_HEX,
    LymowAuth,
    LymowAuthConnectionError,
    LymowAuthError,
    SRPClient,
    _hash_sha256,
    _hex_hash,
    _hex_to_long,
    _pad_hex,
)

_COGNITO_IDP_EU = "https://cognito-idp.eu-west-1.amazonaws.com/"
_COGNITO_IDENTITY_EU = "https://cognito-identity.eu-west-1.amazonaws.com/"
_COGNITO_OAUTH_EU = "https://eu-auth.lymow.com/oauth2/token"
_SRP_B_HEX = _pad_hex(2)  # B=2 is non-zero mod N (large prime)
_FAKE_CHALLENGE = {
    "ChallengeParameters": {
        "USER_ID_FOR_SRP": "user@example.com",
        "SALT": "aa" * 16,
        "SRP_B": _SRP_B_HEX,
        "SECRET_BLOCK": base64.b64encode(b"test-secret-block-data-123456789").decode(),
    }
}
_FAKE_AUTH_RESULT = {
    "AuthenticationResult": {
        "AccessToken": "access",
        "IdToken": "id-token",
        "RefreshToken": "refresh",
    }
}

POOL_ID = "eu-west-1_6qNPbnrrd"


class TestPadHex:
    def test_even_length(self):
        # 0xFF starts with 'f' so _pad_hex adds the 00 prefix to keep it positive
        assert _pad_hex(0xFF) == "00ff"

    def test_odd_length_gets_leading_zero(self):
        assert _pad_hex(0xF) == "0f"

    def test_high_byte_gets_00_prefix(self):
        # Values starting with 8-f need 00 prefix to stay positive in two's complement
        result = _pad_hex(0x80)
        assert result.startswith("00")

    def test_value_starting_with_7_no_prefix(self):
        result = _pad_hex(0x7F)
        assert not result.startswith("00")


class TestHashes:
    def test_hex_hash_returns_hex_string(self):
        result = _hex_hash("00")
        assert len(result) == 64
        assert all(c in "0123456789abcdef" for c in result)

    def test_hash_sha256_returns_hex_string(self):
        result = _hash_sha256(b"hello")
        expected = hashlib.sha256(b"hello").hexdigest()
        assert result == expected


class TestSRPClient:
    def setup_method(self):
        self.client = SRPClient("user@example.com", "password123", POOL_ID)

    def test_pool_name_extracted(self):
        assert self.client.pool_name == "6qNPbnrrd"

    def test_srp_a_is_hex_string(self):
        a = self.client.srp_a
        assert isinstance(a, str)
        assert all(c in "0123456789abcdef" for c in a)

    def test_srp_a_nonzero(self):
        assert _hex_to_long(self.client.srp_a) > 0

    def test_process_challenge_returns_base64(self):
        B = pow(2, 256, self.client.N)  # definitely nonzero mod N
        srp_b_hex = _pad_hex(B)
        salt_hex = "aabbcc" + "00" * 13  # 16 bytes of salt
        secret_block = base64.b64encode(b"fake_secret_block_data").decode()
        timestamp = "Mon Jan 1 00:00:00 UTC 2024"

        sig = self.client.process_challenge("user@example.com", salt_hex, srp_b_hex, secret_block, timestamp)

        # Must be valid base64
        decoded = base64.b64decode(sig)
        assert len(decoded) == 32  # SHA-256 HMAC output

    def test_process_challenge_raises_on_zero_B(self):
        zero_b = _pad_hex(self.client.N)  # B == N → B % N == 0
        with pytest.raises(ValueError, match="SRP B is invalid"):
            self.client.process_challenge("user@example.com", "00" * 16, zero_b, base64.b64encode(b"x").decode(), "ts")

    def test_deterministic_for_same_inputs(self):
        B = pow(2, 256, self.client.N)
        srp_b_hex = _pad_hex(B)
        salt_hex = "aabbcc" + "00" * 13
        secret_block = base64.b64encode(b"fake_secret_block_data").decode()
        timestamp = "Mon Jan 1 00:00:00 UTC 2024"

        sig1 = self.client.process_challenge("user@example.com", salt_hex, srp_b_hex, secret_block, timestamp)
        sig2 = self.client.process_challenge("user@example.com", salt_hex, srp_b_hex, secret_block, timestamp)
        assert sig1 == sig2


class TestSRPClientEdgeCases:
    def test_init_raises_on_invalid_a(self):
        """Force A % N == 0 by patching pow to return N (the SRP prime)."""
        N = _hex_to_long(N_HEX)
        with patch("builtins.pow", return_value=N):
            with pytest.raises(ValueError, match="SRP A is invalid"):
                SRPClient("user", "pass", "eu-west-1_XXXXXXXX")

    def test_process_challenge_raises_on_zero_u(self):
        """Force u == 0 by patching _hex_hash to return all-zeros."""
        import sys

        srp = SRPClient("user", "pass", "eu-west-1_6qNPbnrrd")
        auth_mod = sys.modules["lymow.auth"]
        with patch.object(auth_mod, "_hex_hash", return_value="0" * 64):
            with pytest.raises(ValueError, match="U cannot be zero"):
                srp.process_challenge(
                    "user@example.com",
                    "aa" * 16,
                    _SRP_B_HEX,
                    base64.b64encode(b"secret").decode(),
                    "Mon Jan 1 00:00:00 UTC 2024",
                )


@pytest.fixture
async def auth_client():
    async with aiohttp.ClientSession() as session:
        yield LymowAuth(session=session)


class TestLymowAuthLogin:
    async def test_login_success_first_region(self, auth_client):
        auth_client._srp_login = AsyncMock(return_value={"AccessToken": "tok", "IdToken": "id", "RefreshToken": "ref"})
        result = await auth_client.login("user", "pass")
        assert result["region"] == "eu-west-1"
        assert result["AccessToken"] == "tok"

    async def test_login_uses_each_regions_own_pool_and_client(self, auth_client):
        # #280: us-east-2 was skipped (no pool) and the others borrowed the EU client.
        tried: dict[str, tuple[str, str]] = {}

        async def _fake_srp(username, password, region, pool_id, client_id):
            tried[region] = (pool_id, client_id)
            raise ValueError("auth failed")

        auth_client._srp_login = _fake_srp
        with pytest.raises(ValueError):
            await auth_client.login("user", "pass")
        assert tried["us-east-2"] == ("us-east-2_GAyiLkZQf", "3ftv5jumkv375hic8dpdqodj8n")
        assert len({client for _, client in tried.values()}) == 4

    async def test_login_falls_back_on_first_region_failure(self, auth_client):
        calls: list[str] = []

        async def _fake_srp(username, password, region, pool_id, client_id):
            calls.append(region)
            if region == "eu-west-1":
                raise ValueError("auth failed")
            return {"AccessToken": "tok", "IdToken": "id", "RefreshToken": "ref"}

        auth_client._srp_login = _fake_srp
        result = await auth_client.login("user", "pass")
        assert result["region"] == "us-east-2"
        assert "eu-west-1" in calls

    async def test_login_all_transient_failures_stay_retryable(self, auth_client):
        auth_client._srp_login = AsyncMock(side_effect=aiohttp.ClientConnectionError())
        with pytest.raises(LymowAuthConnectionError, match="Login failed for all regions"):
            await auth_client.login("user", "pass")

    async def test_login_one_unreachable_region_keeps_failure_retryable(self, auth_client):
        auth_client._srp_login = AsyncMock(
            side_effect=[
                LymowAuthError("UserNotFound"),
                aiohttp.ClientConnectionError(),
                LymowAuthError("x"),
                LymowAuthError("y"),
            ]
        )
        with pytest.raises(LymowAuthConnectionError):
            await auth_client.login("user", "pass")

    async def test_login_raises_when_all_regions_fail(self, auth_client):
        auth_client._srp_login = AsyncMock(side_effect=ValueError("auth error"))
        with pytest.raises(ValueError, match="Login failed for all regions"):
            await auth_client.login("user", "pass")


class TestLymowAuthLoginRegion:
    async def test_login_region_success(self, auth_client):
        auth_client._srp_login = AsyncMock(return_value={"AccessToken": "tok", "IdToken": "id", "RefreshToken": "ref"})
        result = await auth_client.login_region("user", "pass", "eu-west-1")
        assert result["region"] == "eu-west-1"
        assert result["AccessToken"] == "tok"


class TestLymowAuthSrpLogin:
    async def test_srp_login_success(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, payload=_FAKE_CHALLENGE)
            m.post(_COGNITO_IDP_EU, payload=_FAKE_AUTH_RESULT)
            result = await auth_client._srp_login(
                "user@example.com",
                "password",
                "eu-west-1",
                "eu-west-1_6qNPbnrrd",
                "test-client-id",
            )
        assert result["AccessToken"] == "access"

    async def test_srp_login_raises_on_first_http_error(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, status=400, body="Bad Request")
            with pytest.raises(ValueError, match="HTTP 400"):
                await auth_client._srp_login(
                    "user@example.com",
                    "password",
                    "eu-west-1",
                    "eu-west-1_6qNPbnrrd",
                    "test-client-id",
                )

    async def test_srp_login_raises_on_second_http_error(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, payload=_FAKE_CHALLENGE)
            m.post(_COGNITO_IDP_EU, status=400, body="Bad Request")
            with pytest.raises(ValueError, match="HTTP 400"):
                await auth_client._srp_login(
                    "user@example.com",
                    "password",
                    "eu-west-1",
                    "eu-west-1_6qNPbnrrd",
                    "test-client-id",
                )


class TestLymowAuthRefreshTokens:
    async def test_refresh_tokens_success(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, payload=_FAKE_AUTH_RESULT)
            result = await auth_client.refresh_tokens("refresh-token", "eu-west-1")
        assert result["AccessToken"] == "access"

    async def test_refresh_tokens_raises_on_http_error(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, status=401, body="Unauthorized")
            with pytest.raises(ValueError, match="Token refresh failed HTTP 401"):
                await auth_client.refresh_tokens("refresh-token", "eu-west-1")

    async def test_refresh_tokens_partial_result_is_transient(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, payload={"AuthenticationResult": {"AccessToken": "a"}})
            with pytest.raises(LymowAuthConnectionError, match="missing required fields"):
                await auth_client.refresh_tokens("refresh-token", "eu-west-1")

    async def test_cognito_throttling_400_is_transient(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, status=400, body='{"__type":"TooManyRequestsException"}')
            with pytest.raises(LymowAuthConnectionError):
                await auth_client._srp_login("u", "p", "eu-west-1", "eu-west-1_6qNPbnrrd", "test-client-id")


_SRP_ARGS = ("user@example.com", "password", "eu-west-1", "eu-west-1_6qNPbnrrd", "test-client-id")
_IDENTITY_OK = {"IdentityId": "eu-west-1:abc"}
_CREDS_OK = {"Credentials": {"AccessKeyId": "AK", "SecretKey": "SK", "SessionToken": "ST"}}


class TestLymowAuthMalformedResponses:
    """HTML error pages and truncated bodies are outages (retry), never a rejected login."""

    async def test_srp_challenge_html_page_is_transient(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, status=200, body="<html>Bad gateway</html>")
            with pytest.raises(LymowAuthConnectionError, match="not valid JSON"):
                await auth_client._srp_login(*_SRP_ARGS)

    @pytest.mark.parametrize("payload", [{}, [], {"ChallengeParameters": {"SALT": "aa"}}])
    async def test_srp_challenge_missing_fields_is_transient(self, auth_client, payload):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, payload=payload)
            with pytest.raises(LymowAuthConnectionError, match="missing required fields"):
                await auth_client._srp_login(*_SRP_ARGS)

    async def test_srp_result_html_page_is_transient(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, payload=_FAKE_CHALLENGE)
            m.post(_COGNITO_IDP_EU, status=200, body="<html>")
            with pytest.raises(LymowAuthConnectionError, match="not valid JSON"):
                await auth_client._srp_login(*_SRP_ARGS)

    @pytest.mark.parametrize("payload", [{}, {"AuthenticationResult": {"AccessToken": "a"}}])
    async def test_srp_result_missing_tokens_is_transient(self, auth_client, payload):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, payload=_FAKE_CHALLENGE)
            m.post(_COGNITO_IDP_EU, payload=payload)
            with pytest.raises(LymowAuthConnectionError, match="missing required fields"):
                await auth_client._srp_login(*_SRP_ARGS)

    async def test_srp_extra_challenge_needs_the_user(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, payload=_FAKE_CHALLENGE)
            m.post(_COGNITO_IDP_EU, payload={"ChallengeName": "SMS_MFA"})
            with pytest.raises(LymowAuthError, match="additional sign-in step") as exc_info:
                await auth_client._srp_login(*_SRP_ARGS)
        assert not isinstance(exc_info.value, LymowAuthConnectionError)

    async def test_refresh_tokens_html_page_is_transient(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDP_EU, status=200, body="<html>")
            with pytest.raises(LymowAuthConnectionError, match="not valid JSON"):
                await auth_client.refresh_tokens("refresh-token", "eu-west-1")

    async def test_login_counts_malformed_replies_as_retryable(self, auth_client):
        with aioresponses() as m:
            m.post(re.compile(r"https://cognito-idp\..+"), status=200, body="<html>", repeat=True)
            with pytest.raises(LymowAuthConnectionError, match="Login failed for all regions"):
                await auth_client.login("user", "pass")


class TestGetAwsCredentials:
    async def test_success(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDENTITY_EU, payload=_IDENTITY_OK)
            m.post(_COGNITO_IDENTITY_EU, payload=_CREDS_OK)
            result = await auth_client.get_aws_credentials("id-token", "eu-west-1")
        assert result == {"identity_id": "eu-west-1:abc", "credentials": _CREDS_OK["Credentials"]}

    async def test_http_error_is_a_client_error(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDENTITY_EU, status=503)
            with pytest.raises(aiohttp.ClientResponseError):
                await auth_client.get_aws_credentials("id-token", "eu-west-1")

    @pytest.mark.parametrize("body", ["<html>", "[]", "{}", '{"IdentityId": ""}'])
    async def test_get_id_garbage_is_transient(self, auth_client, body):
        with aioresponses() as m:
            m.post(_COGNITO_IDENTITY_EU, status=200, body=body)
            with pytest.raises(LymowAuthConnectionError):
                await auth_client.get_aws_credentials("id-token", "eu-west-1")

    @pytest.mark.parametrize(
        "body",
        ["<html>", "[]", "{}", '{"Credentials": {"AccessKeyId": "AK"}}'],
    )
    async def test_credentials_garbage_is_transient(self, auth_client, body):
        with aioresponses() as m:
            m.post(_COGNITO_IDENTITY_EU, payload=_IDENTITY_OK)
            m.post(_COGNITO_IDENTITY_EU, status=200, body=body)
            with pytest.raises(LymowAuthConnectionError):
                await auth_client.get_aws_credentials("id-token", "eu-west-1")


class TestLymowAuthOAuth:
    async def test_authorize_url_contains_pkce_and_provider_parameters(self, auth_client):
        url = auth_client.get_oauth_authorize_url(
            region="eu-west-1",
            redirect_uri="myapp://callback/",
            state="state-value",
            code_challenge="challenge-value",
        )
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        assert parsed.netloc == "eu-auth.lymow.com"
        assert parsed.path == "/oauth2/authorize"
        assert query == {
            "client_id": ["3h1sqv3hishjiofbv8giskjgb0"],
            "response_type": ["code"],
            "scope": ["openid aws.cognito.signin.user.admin"],
            "redirect_uri": ["myapp://callback/"],
            "identity_provider": ["Google"],
            "state": ["state-value"],
            "code_challenge": ["challenge-value"],
            "code_challenge_method": ["S256"],
        }

    async def test_authorize_url_omits_optional_parameters(self, auth_client):
        url = auth_client.get_oauth_authorize_url(region="eu-west-1", redirect_uri="myapp://callback/")
        query = parse_qs(urlparse(url).query)
        assert "state" not in query
        assert "code_challenge" not in query
        assert "code_challenge_method" not in query

    async def test_authorize_url_rejects_unknown_region(self, auth_client):
        with pytest.raises(LymowAuthError, match="not configured"):
            auth_client.get_oauth_authorize_url(region="invalid", redirect_uri="myapp://callback/")

    async def test_exchange_code_sends_verifier_and_normalizes_response(self, auth_client):
        captured: dict = {}

        def callback(_url, **kwargs):
            from aioresponses import CallbackResult

            captured.update(kwargs)
            return CallbackResult(
                payload={
                    "access_token": "access",
                    "id_token": "id-token",
                    "refresh_token": "refresh",
                    "expires_in": 1800,
                    "token_type": "Bearer",
                }
            )

        with aioresponses() as mocked:
            mocked.post(_COGNITO_OAUTH_EU, callback=callback)
            result = await auth_client.exchange_oauth_code(
                region="eu-west-1",
                code="authorization-code",
                redirect_uri="myapp://callback/",
                code_verifier="verifier-value",
            )

        assert captured["data"] == {
            "grant_type": "authorization_code",
            "client_id": "3h1sqv3hishjiofbv8giskjgb0",
            "code": "authorization-code",
            "redirect_uri": "myapp://callback/",
            "code_verifier": "verifier-value",
        }
        assert result == {
            "AccessToken": "access",
            "IdToken": "id-token",
            "RefreshToken": "refresh",
            "ExpiresIn": 1800,
            "TokenType": "Bearer",
        }

    async def test_refresh_uses_oauth_endpoint_and_keeps_refresh_token(self, auth_client):
        captured: dict = {}

        def callback(_url, **kwargs):
            from aioresponses import CallbackResult

            captured.update(kwargs)
            return CallbackResult(payload={"access_token": "new-access", "id_token": "new-id"})

        with aioresponses() as mocked:
            mocked.post(_COGNITO_OAUTH_EU, callback=callback)
            result = await auth_client.refresh_oauth_tokens(refresh_token="original-refresh", region="eu-west-1")

        assert captured["data"]["grant_type"] == "refresh_token"
        assert captured["data"]["refresh_token"] == "original-refresh"
        assert result["RefreshToken"] == "original-refresh"
        assert result["ExpiresIn"] == 3600
        assert result["TokenType"] == "Bearer"

    async def test_http_error_is_secret_safe(self, auth_client, caplog):
        secret = "secret-response-token"
        with aioresponses() as mocked:
            mocked.post(_COGNITO_OAUTH_EU, status=401, body=secret)
            with pytest.raises(LymowAuthError, match="HTTP 401") as exc_info:
                await auth_client.refresh_oauth_tokens(refresh_token="refresh-secret", region="eu-west-1")
        assert secret not in str(exc_info.value)
        assert "refresh-secret" not in caplog.text
        assert secret not in caplog.text

    async def test_invalid_json_raises_auth_error(self, auth_client):
        with aioresponses() as mocked:
            mocked.post(_COGNITO_OAUTH_EU, status=200, body="not-json")
            with pytest.raises(LymowAuthConnectionError, match="not valid JSON"):
                await auth_client.refresh_oauth_tokens(refresh_token="refresh", region="eu-west-1")

    @pytest.mark.parametrize(
        "payload",
        [
            [],
            {},
            {"access_token": "access"},
            {"id_token": "id"},
            {"access_token": "", "id_token": "id"},
            {"access_token": "access", "id_token": ""},
        ],
    )
    async def test_malformed_response_raises_auth_error(self, auth_client, payload):
        with aioresponses() as mocked:
            mocked.post(_COGNITO_OAUTH_EU, payload=payload)
            with pytest.raises(LymowAuthConnectionError, match="missing required fields"):
                await auth_client.refresh_oauth_tokens(refresh_token="refresh", region="eu-west-1")

    async def test_connection_error_raises_auth_error(self, auth_client):
        with aioresponses() as mocked:
            mocked.post(_COGNITO_OAUTH_EU, exception=aiohttp.ClientConnectionError())
            with pytest.raises(LymowAuthConnectionError, match="could not be completed"):
                await auth_client.refresh_oauth_tokens(refresh_token="refresh", region="eu-west-1")

    async def test_server_error_is_transient_but_4xx_is_not(self, auth_client):
        with aioresponses() as mocked:
            mocked.post(_COGNITO_OAUTH_EU, status=503)
            mocked.post(_COGNITO_OAUTH_EU, status=429)
            mocked.post(_COGNITO_OAUTH_EU, status=408)
            mocked.post(_COGNITO_OAUTH_EU, status=400)
            with pytest.raises(LymowAuthConnectionError, match="HTTP 503"):
                await auth_client.refresh_oauth_tokens(refresh_token="refresh", region="eu-west-1")
            with pytest.raises(LymowAuthConnectionError, match="HTTP 429"):
                await auth_client.refresh_oauth_tokens(refresh_token="refresh", region="eu-west-1")
            with pytest.raises(LymowAuthConnectionError, match="HTTP 408"):
                await auth_client.refresh_oauth_tokens(refresh_token="refresh", region="eu-west-1")
            with pytest.raises(LymowAuthError, match="HTTP 400") as exc_info:
                await auth_client.refresh_oauth_tokens(refresh_token="refresh", region="eu-west-1")
            assert not isinstance(exc_info.value, LymowAuthConnectionError)

    async def test_invalid_utf8_raises_auth_error(self, auth_client):
        with aioresponses() as mocked:
            mocked.post(_COGNITO_OAUTH_EU, status=200, body=b"\xff")
            with pytest.raises(LymowAuthConnectionError, match="not valid JSON"):
                await auth_client.refresh_oauth_tokens(refresh_token="refresh", region="eu-west-1")


class TestLymowAuthGetAwsCredentials:
    async def test_get_aws_credentials_success(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDENTITY_EU, payload={"IdentityId": "eu-west-1:abc123"})
            m.post(
                _COGNITO_IDENTITY_EU,
                payload={"Credentials": {"AccessKeyId": "key", "SecretKey": "secret", "SessionToken": "token"}},
            )
            result = await auth_client.get_aws_credentials("id-token", "eu-west-1")
        assert result["identity_id"] == "eu-west-1:abc123"
        assert result["credentials"]["AccessKeyId"] == "key"

    async def test_get_aws_credentials_raises_on_first_http_error(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDENTITY_EU, status=403)
            with pytest.raises(aiohttp.ClientResponseError):
                await auth_client.get_aws_credentials("id-token", "eu-west-1")

    async def test_get_aws_credentials_raises_on_second_http_error(self, auth_client):
        with aioresponses() as m:
            m.post(_COGNITO_IDENTITY_EU, payload={"IdentityId": "eu-west-1:abc123"})
            m.post(_COGNITO_IDENTITY_EU, status=403)
            with pytest.raises(aiohttp.ClientResponseError):
                await auth_client.get_aws_credentials("id-token", "eu-west-1")


async def test_refresh_oauth_ignores_non_string_refresh_token(auth_client):
    with aioresponses() as mocked:
        mocked.post(_COGNITO_OAUTH_EU, payload={"access_token": "a", "id_token": "i", "refresh_token": ["bad"]})
        result = await auth_client.refresh_oauth_tokens(refresh_token="keep-me", region="eu-west-1")
    assert result["RefreshToken"] == "keep-me"
