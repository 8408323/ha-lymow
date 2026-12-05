"""Tests for lymow __init__.py — async_setup_entry and async_unload_entry.

All external dependencies (HA runtime, auth, API, MQTT, coordinator) are
replaced with lightweight mocks so no real network or HA stack is needed.

This file follows the same pattern as test_coordinator.py: HA modules are
stubbed into sys.modules before the integration package is imported, so the
tests run under the uv Python 3.13 environment where HA is not installed.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Minimal HA stubs so __init__.py can import without the HA stack
# ---------------------------------------------------------------------------
import asyncio
import importlib.util
import json
import os
import socket
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import aiomqtt
import pytest

_BASE = os.path.join(os.path.dirname(__file__), "..", "custom_components", "lymow")


def _make_ha_stubs() -> None:
    """Create just enough HA module stubs to import lymow/__init__.py."""
    ha = sys.modules.get("homeassistant") or types.ModuleType("homeassistant")
    sys.modules.setdefault("homeassistant", ha)

    # homeassistant.components (namespace)
    ha_comp = types.ModuleType("homeassistant.components")
    sys.modules.setdefault("homeassistant.components", ha_comp)

    # homeassistant.components.frontend — only needs add_extra_js_url
    ha_frontend = types.ModuleType("homeassistant.components.frontend")
    ha_frontend.add_extra_js_url = MagicMock()
    sys.modules.setdefault("homeassistant.components.frontend", ha_frontend)

    # homeassistant.components.http
    ha_http = types.ModuleType("homeassistant.components.http")

    class _HomeAssistantView:
        pass

    class _StaticPathConfig:
        def __init__(self, url_path, path, cache_headers=True):
            self.url_path = url_path
            self.path = path
            self.cache_headers = cache_headers

    ha_http.StaticPathConfig = _StaticPathConfig
    ha_http.HomeAssistantView = _HomeAssistantView
    sys.modules.setdefault("homeassistant.components.http", ha_http)

    # homeassistant.config_entries
    ha_ce = types.ModuleType("homeassistant.config_entries")
    ha_ce.ConfigEntry = object
    sys.modules.setdefault("homeassistant.config_entries", ha_ce)

    # homeassistant.const — needs Platform enum-like
    ha_const = sys.modules.get("homeassistant.const") or types.ModuleType("homeassistant.const")
    if not hasattr(ha_const, "Platform"):

        class _Platform:
            BINARY_SENSOR = "binary_sensor"
            BUTTON = "button"
            CAMERA = "camera"
            DEVICE_TRACKER = "device_tracker"
            EVENT = "event"
            LAWN_MOWER = "lawn_mower"
            NUMBER = "number"
            SELECT = "select"
            SENSOR = "sensor"
            SWITCH = "switch"
            TEXT = "text"
            UPDATE = "update"

        ha_const.Platform = _Platform
    sys.modules.setdefault("homeassistant.const", ha_const)

    # homeassistant.core
    ha_core = sys.modules.get("homeassistant.core") or types.ModuleType("homeassistant.core")
    if not hasattr(ha_core, "HomeAssistant"):
        ha_core.HomeAssistant = object
    sys.modules.setdefault("homeassistant.core", ha_core)

    # homeassistant.helpers
    ha_helpers = sys.modules.get("homeassistant.helpers") or types.ModuleType("homeassistant.helpers")
    sys.modules.setdefault("homeassistant.helpers", ha_helpers)

    # homeassistant.helpers.aiohttp_client
    ha_ac = types.ModuleType("homeassistant.helpers.aiohttp_client")
    ha_ac.async_get_clientsession = MagicMock()
    sys.modules.setdefault("homeassistant.helpers.aiohttp_client", ha_ac)


def _stub_lymow_coordinator() -> None:
    """Register a stub for lymow.coordinator (it imports HA, conftest skips it)."""
    if "lymow.coordinator" in sys.modules:
        return
    mod = types.ModuleType("lymow.coordinator")
    mod.LymowCoordinator = MagicMock  # type: ignore[attr-defined]
    sys.modules["lymow.coordinator"] = mod


def _load_lymow_init():
    """Load custom_components/lymow/__init__.py as the 'lymow' package module."""
    if "lymow" in sys.modules:
        return sys.modules["lymow"]
    path = os.path.join(_BASE, "__init__.py")
    spec = importlib.util.spec_from_file_location(
        "lymow",
        path,
        submodule_search_locations=[_BASE],
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # Register before exec to handle any circular references
    sys.modules["lymow"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_make_ha_stubs()
_stub_lymow_coordinator()
_lymow = _load_lymow_init()

async_setup_entry = _lymow.async_setup_entry  # noqa: E402
async_unload_entry = _lymow.async_unload_entry  # noqa: E402
_WWW_REGISTERED_KEY = _lymow._WWW_REGISTERED_KEY  # noqa: E402

# Const values loaded by the conftest  # noqa: E402
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady  # noqa: E402
from lymow.auth import LymowAuthConnectionError, LymowAuthError  # noqa: E402
from lymow.const import (  # noqa: E402
    AUTH_METHOD_GOOGLE,
    AUTH_METHOD_PASSWORD,
    CONF_AUTH_METHOD,
    CONF_PASSWORD,
    CONF_REGION,
    CONF_USERNAME,
    DOMAIN,
)

# ── helpers ────────────────────────────────────────────────────────────────────


def _make_entry(
    username: str = "user@example.com",
    password: str = "secret",
    region: str | None = "eu-west-1",
    entry_id: str = "eid-1",
    auth_method: str | None = None,
    refresh_token: str | None = None,
) -> MagicMock:
    entry = MagicMock()
    entry.entry_id = entry_id
    data = {CONF_USERNAME: username, CONF_PASSWORD: password}
    if region is not None:
        data[CONF_REGION] = region
    if auth_method is not None:
        data[CONF_AUTH_METHOD] = auth_method
    if refresh_token is not None:
        data["refresh_token"] = refresh_token
    entry.data = data
    return entry


def _make_tokens(region: str = "eu-west-1") -> dict:
    return {
        "region": region,
        "IdToken": "id-tok",
        "AccessToken": "access-tok",
        "RefreshToken": "refresh-tok",
        "ExpiresIn": 3600,
    }


def _make_creds() -> dict:
    return {
        "identity_id": "eu-west-1:abc123",
        "credentials": {
            "AccessKeyId": "AKIAIOSFODNN7EXAMPLE",
            "SecretKey": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            "SessionToken": "session-tok",
        },
    }


def _make_hass(www_registered: bool = False) -> MagicMock:
    hass = MagicMock()
    hass.data = {}
    if www_registered:
        done = asyncio.get_event_loop().create_future()
        done.set_result(None)
        hass.data[_WWW_REGISTERED_KEY] = done
    hass.http.async_register_static_paths = AsyncMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    # Close the scheduled coroutine instead of leaking it (avoids
    # "coroutine was never awaited" warnings); we don't run it here.
    hass.async_create_task = MagicMock(side_effect=lambda coro, *a, **k: coro.close())
    return hass


def _make_coordinator() -> MagicMock:
    coord = MagicMock()
    coord.async_config_entry_first_refresh = AsyncMock()
    coord.async_load_names = AsyncMock()
    coord.async_query_all_maps = AsyncMock()
    coord.async_query_all_schedules = AsyncMock()
    coord.async_query_all_robot_configs = AsyncMock()
    coord.async_shutdown = AsyncMock()
    return coord


def _make_auth(tokens: dict, creds: dict) -> MagicMock:
    auth = MagicMock()
    auth.login_region = AsyncMock(return_value=tokens)
    auth.login = AsyncMock(return_value=tokens)
    auth.refresh_tokens = AsyncMock(return_value=tokens)
    auth.refresh_oauth_tokens = AsyncMock(return_value=tokens)
    auth.get_aws_credentials = AsyncMock(return_value=creds)
    return auth


def _make_client(devices: list | None = None) -> MagicMock:
    client = MagicMock()
    client.get_devices = AsyncMock(return_value=devices or [{"deviceThingName": "thing-1"}])
    return client


def _make_mqtt() -> MagicMock:
    mqtt = MagicMock()
    mqtt.connect = AsyncMock()
    return mqtt


# ── async_setup_entry ──────────────────────────────────────────────────────────


async def test_async_setup_entry_returns_true_with_stored_region() -> None:
    hass = _make_hass()
    entry = _make_entry(region="eu-west-1")
    tokens = _make_tokens()
    creds = _make_creds()
    auth = _make_auth(tokens, creds)
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        result = await async_setup_entry(hass, entry)

    assert result is True
    auth.login_region.assert_awaited_once()
    auth.login.assert_not_awaited()
    coord.async_config_entry_first_refresh.assert_awaited_once()
    coord.async_query_all_maps.assert_awaited_once()
    coord.async_query_all_schedules.assert_awaited_once()
    coord.async_query_all_robot_configs.assert_awaited_once()
    mqtt.connect.assert_awaited_once()


async def test_async_setup_entry_password_prefers_stored_refresh_token() -> None:
    hass = _make_hass()
    entry = _make_entry(
        region="eu-west-1",
        auth_method=AUTH_METHOD_PASSWORD,
        refresh_token="stored-refresh",
    )
    auth = _make_auth(_make_tokens(), _make_creds())
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        await async_setup_entry(hass, entry)

    auth.refresh_tokens.assert_awaited_once_with("stored-refresh", "eu-west-1")
    auth.login_region.assert_not_awaited()


async def test_async_setup_entry_password_refresh_falls_back_to_srp() -> None:
    hass = _make_hass()
    entry = _make_entry(region="eu-west-1", refresh_token="stored-refresh")
    auth = _make_auth(_make_tokens(), _make_creds())
    auth.refresh_tokens.side_effect = ValueError("expired")
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        await async_setup_entry(hass, entry)

    auth.login_region.assert_awaited_once_with("user@example.com", "secret", "eu-west-1")


async def test_async_setup_entry_google_uses_only_stored_refresh_token() -> None:
    hass = _make_hass()
    entry = _make_entry(
        region="eu-west-1",
        auth_method=AUTH_METHOD_GOOGLE,
        refresh_token="google-refresh",
    )
    entry.data.pop(CONF_USERNAME)
    entry.data.pop(CONF_PASSWORD)
    tokens = {**_make_tokens(), "RefreshToken": "rotated-refresh"}
    auth = _make_auth(tokens, _make_creds())
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        await async_setup_entry(hass, entry)

    auth.refresh_oauth_tokens.assert_awaited_once_with(refresh_token="google-refresh", region="eu-west-1")
    auth.refresh_tokens.assert_not_awaited()
    auth.login.assert_not_awaited()
    auth.login_region.assert_not_awaited()
    update = hass.config_entries.async_update_entry.call_args_list[0]
    assert update.kwargs["data"]["refresh_token"] == "rotated-refresh"
    context_args = coord.set_auth_context.call_args.args
    assert context_args[1] == AUTH_METHOD_GOOGLE
    assert context_args[2] is None and context_args[3] is None


@pytest.mark.parametrize(
    "entry",
    [
        _make_entry(region="eu-west-1", auth_method=AUTH_METHOD_GOOGLE),
        _make_entry(region=None, auth_method=AUTH_METHOD_GOOGLE, refresh_token="google-refresh"),
    ],
)
async def test_async_setup_entry_google_requires_refresh_token_and_region(entry: MagicMock) -> None:
    hass = _make_hass()
    auth = _make_auth(_make_tokens(), _make_creds())
    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await async_setup_entry(hass, entry)
    auth.login.assert_not_awaited()
    auth.login_region.assert_not_awaited()


async def test_async_setup_entry_revoked_google_token_raises_auth_failed() -> None:
    hass = _make_hass()
    entry = _make_entry(
        region="eu-west-1",
        auth_method=AUTH_METHOD_GOOGLE,
        refresh_token="revoked-refresh",
    )
    auth = _make_auth(_make_tokens(), _make_creds())
    auth.refresh_oauth_tokens.side_effect = LymowAuthError("revoked")
    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        pytest.raises(ConfigEntryAuthFailed, match="reauthentication"),
    ):
        await async_setup_entry(hass, entry)
    auth.login_region.assert_not_awaited()


async def test_async_setup_entry_google_transient_failure_raises_not_ready() -> None:
    hass = _make_hass()
    entry = _make_entry(region="eu-west-1", auth_method=AUTH_METHOD_GOOGLE, refresh_token="google-refresh")
    auth = _make_auth(_make_tokens(), _make_creds())
    auth.refresh_oauth_tokens.side_effect = LymowAuthConnectionError("timeout")
    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_entry(hass, entry)


async def test_async_setup_entry_missing_password_credentials_raise_auth_failed() -> None:
    hass = _make_hass()
    entry = _make_entry(region="eu-west-1")
    entry.data.pop(CONF_PASSWORD)
    auth = _make_auth(_make_tokens(), _make_creds())
    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        pytest.raises(ConfigEntryAuthFailed, match="password credentials"),
    ):
        await async_setup_entry(hass, entry)


@pytest.mark.parametrize(
    ("error", "expected"),
    [(LymowAuthConnectionError("down"), ConfigEntryNotReady), (LymowAuthError("HTTP 400"), ConfigEntryAuthFailed)],
)
async def test_async_setup_entry_password_login_errors_are_classified(error, expected) -> None:
    hass = _make_hass()
    entry = _make_entry(region="eu-west-1")
    entry.data.pop("refresh_token", None)
    auth = _make_auth(_make_tokens(), _make_creds())
    auth.login_region.side_effect = error
    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        pytest.raises(expected),
    ):
        await async_setup_entry(hass, entry)


async def test_async_setup_entry_uses_login_when_no_stored_region() -> None:
    """When CONF_REGION is not in entry.data, auth.login() (auto-detect) is called."""
    hass = _make_hass()
    entry = _make_entry(region=None)
    tokens = _make_tokens()
    creds = _make_creds()
    auth = _make_auth(tokens, creds)
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        result = await async_setup_entry(hass, entry)

    assert result is True
    auth.login.assert_awaited_once()
    auth.login_region.assert_not_awaited()


async def test_async_setup_entry_stores_coordinator_in_hass_data() -> None:
    hass = _make_hass()
    entry = _make_entry(entry_id="eid-1")
    auth = _make_auth(_make_tokens(), _make_creds())
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        await async_setup_entry(hass, entry)

    assert hass.data[DOMAIN]["eid-1"] is coord


async def test_async_setup_entry_registers_www_once() -> None:
    """Static paths are registered the first time and skipped on subsequent calls."""
    hass = _make_hass(www_registered=False)
    entry = _make_entry()
    auth = _make_auth(_make_tokens(), _make_creds())
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        await async_setup_entry(hass, entry)

    # www was not yet registered, so async_register_static_paths should have been called
    hass.http.async_register_static_paths.assert_awaited_once()
    assert hass.data[_WWW_REGISTERED_KEY].done()


async def test_async_setup_entry_skips_www_when_already_registered() -> None:
    """If the www key is already set, static paths are not registered again."""
    hass = _make_hass(www_registered=True)
    entry = _make_entry()
    auth = _make_auth(_make_tokens(), _make_creds())
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        await async_setup_entry(hass, entry)

    hass.http.async_register_static_paths.assert_not_awaited()


async def test_async_setup_entry_raises_on_missing_iot_host() -> None:
    """ValueError is raised when no IoT endpoint is configured for the region."""
    hass = _make_hass()
    entry = _make_entry(region="eu-west-1")
    tokens = _make_tokens(region="eu-west-1")
    creds = _make_creds()
    auth = _make_auth(tokens, creds)
    client = _make_client()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient"),
        patch("lymow.LymowCoordinator", return_value=coord),
        # Patch REGION_CONFIG to return a config without iot_host
        patch(
            "lymow.REGION_CONFIG",
            {"eu-west-1": {}},  # no iot_host key
        ),
        pytest.raises(ValueError, match="No IoT endpoint configured"),
    ):
        await async_setup_entry(hass, entry)

    # Setup failed before completing, so no orphan sidebar panel was registered.
    assert _PANEL_REGISTERED_KEY not in hass.data


async def test_async_setup_entry_passes_session_token_to_mqtt() -> None:
    """SessionToken from AWS creds is forwarded to mqtt_client.connect."""
    hass = _make_hass()
    entry = _make_entry()
    creds = _make_creds()
    auth = _make_auth(_make_tokens(), creds)
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        await async_setup_entry(hass, entry)

    connect_kwargs = mqtt.connect.call_args.kwargs
    assert connect_kwargs["session_token"] == "session-tok"


# ── async_unload_entry ─────────────────────────────────────────────────────────


async def test_async_unload_entry_shuts_down_coordinator() -> None:
    coord = _make_coordinator()
    hass = _make_hass()
    hass.data = {DOMAIN: {"eid-1": coord}}
    entry = _make_entry(entry_id="eid-1")

    result = await async_unload_entry(hass, entry)

    assert result is True
    coord.async_shutdown.assert_awaited_once()
    assert "eid-1" not in hass.data[DOMAIN]


async def test_async_unload_entry_does_not_shutdown_on_failure() -> None:
    coord = _make_coordinator()
    hass = _make_hass()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=False)
    hass.data = {DOMAIN: {"eid-1": coord}}
    entry = _make_entry(entry_id="eid-1")

    result = await async_unload_entry(hass, entry)

    assert result is False
    coord.async_shutdown.assert_not_awaited()
    assert "eid-1" in hass.data[DOMAIN]


async def test_reload_entry_reloads_config_entry() -> None:
    """The options-update listener reloads the entry so option edits take effect."""
    hass = MagicMock()
    hass.config_entries.async_reload = AsyncMock()
    entry = _make_entry(entry_id="eid-9")
    await _lymow._async_reload_entry(hass, entry)
    hass.config_entries.async_reload.assert_awaited_once_with("eid-9")


async def test_reload_entry_skips_data_only_update() -> None:
    """Persisting a rotated refresh token (data, not options) must not reload."""
    hass = MagicMock()
    hass.config_entries.async_reload = AsyncMock()
    entry = _make_entry(entry_id="eid-9")
    entry.options = {"rtsp_port": 10022}
    await _lymow._async_reload_entry(hass, entry, options={"rtsp_port": 10022})
    hass.config_entries.async_reload.assert_not_awaited()


async def test_async_unload_entry_keeps_panel_when_entries_remain() -> None:
    """Unloading one of several entries must not remove the shared sidebar panel."""
    hass = _make_hass()
    hass.data = {DOMAIN: {"eid-1": _make_coordinator(), "eid-2": _make_coordinator()}, _PANEL_REGISTERED_KEY: True}
    entry = _make_entry(entry_id="eid-1")

    result = await async_unload_entry(hass, entry)

    assert result is True
    assert "eid-2" in hass.data[DOMAIN]
    assert hass.data[_PANEL_REGISTERED_KEY] is True  # panel left in place


# ── sidebar panel registration ────────────────────────────────────────────────

_async_register_panel = _lymow._async_register_panel
_remove_panel = _lymow._remove_panel
_PANEL_REGISTERED_KEY = _lymow._PANEL_REGISTERED_KEY
_PANEL_URL_PATH = _lymow._PANEL_URL_PATH


def _stub_panel_custom(register=None):
    """Inject a stub homeassistant.components.panel_custom with async_register_panel."""
    import homeassistant.components as _hc

    mod = types.ModuleType("homeassistant.components.panel_custom")
    mod.async_register_panel = register or AsyncMock()
    _hc.panel_custom = mod
    sys.modules["homeassistant.components.panel_custom"] = mod
    return mod


def _stub_frontend(remove=None):
    """Inject a stub homeassistant.components.frontend with async_remove_panel."""
    import homeassistant.components as _hc

    mod = types.ModuleType("homeassistant.components.frontend")
    mod.async_remove_panel = remove or MagicMock()
    _hc.frontend = mod
    sys.modules["homeassistant.components.frontend"] = mod
    return mod


async def test_register_panel_registers_sidebar_entry() -> None:
    mod = _stub_panel_custom()
    hass = MagicMock()
    hass.data = {}
    await _async_register_panel(hass)
    mod.async_register_panel.assert_awaited_once()
    kwargs = mod.async_register_panel.await_args.kwargs
    assert kwargs["frontend_url_path"] == _PANEL_URL_PATH
    assert kwargs["webcomponent_name"] == "lymow-panel"
    assert kwargs["sidebar_title"] == "Lymow"
    assert kwargs["embed_iframe"] is False
    assert kwargs["module_url"].startswith(f"/custom_components/{DOMAIN}/lymow-panel.js?v=")
    assert hass.data[_PANEL_REGISTERED_KEY] is True


async def test_register_panel_skips_when_already_registered() -> None:
    mod = _stub_panel_custom()
    hass = MagicMock()
    hass.data = {_PANEL_REGISTERED_KEY: True}
    await _async_register_panel(hass)
    mod.async_register_panel.assert_not_awaited()


async def test_register_panel_ignores_foreign_url_conflict() -> None:
    """A url_path owned by someone else raises ValueError — don't claim it, so unload won't remove it."""
    _stub_panel_custom(register=AsyncMock(side_effect=ValueError("url_path in use")))
    hass = MagicMock()
    hass.data = {}
    await _async_register_panel(hass)
    assert _PANEL_REGISTERED_KEY not in hass.data


async def test_register_panel_swallows_unexpected_errors() -> None:
    _stub_panel_custom(register=AsyncMock(side_effect=RuntimeError("boom")))
    hass = MagicMock()
    hass.data = {}
    await _async_register_panel(hass)
    assert _PANEL_REGISTERED_KEY not in hass.data


async def test_remove_panel_removes_and_clears_key() -> None:
    mod = _stub_frontend()
    hass = MagicMock()
    hass.data = {_PANEL_REGISTERED_KEY: True}
    _remove_panel(hass)
    mod.async_remove_panel.assert_called_once_with(hass, _PANEL_URL_PATH)
    assert _PANEL_REGISTERED_KEY not in hass.data


async def test_remove_panel_skips_when_not_registered() -> None:
    mod = _stub_frontend()
    hass = MagicMock()
    hass.data = {}
    _remove_panel(hass)
    mod.async_remove_panel.assert_not_called()


async def test_remove_panel_swallows_errors_but_clears_key() -> None:
    _stub_frontend(remove=MagicMock(side_effect=RuntimeError("boom")))
    hass = MagicMock()
    hass.data = {_PANEL_REGISTERED_KEY: True}
    _remove_panel(hass)  # must not raise
    assert _PANEL_REGISTERED_KEY not in hass.data


def test_card_url_falls_back_when_manifest_unreadable() -> None:
    with patch.object(_lymow.json, "loads", side_effect=ValueError("bad")):
        assert _lymow._read_version() == "0"


async def test_async_setup_entry_skips_static_paths_when_www_dir_missing() -> None:
    """Missing www/ dir must still allow setup; card path simply not registered."""
    hass = _make_hass(www_registered=False)
    entry = _make_entry()
    auth = _make_auth(_make_tokens(), _make_creds())
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    fake_path = MagicMock()
    fake_path.is_dir.return_value = False
    # Path(__file__).parent / "www" → the second `/` op returns fake_path.
    parent = MagicMock()
    parent.__truediv__ = MagicMock(return_value=fake_path)
    file_path = MagicMock()
    file_path.parent = parent

    with (
        patch("lymow.Path", return_value=file_path),
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        result = await async_setup_entry(hass, entry)

    assert result is True
    hass.http.async_register_static_paths.assert_not_awaited()
    # The www-registered key is still set so we don't re-check the dir each setup.
    assert hass.data[_WWW_REGISTERED_KEY].done()
    # No JS served → no panel registered (would be a broken sidebar entry).
    assert _PANEL_REGISTERED_KEY not in hass.data


async def test_async_setup_entry_registers_panel() -> None:
    """Setup registers the full-page sidebar panel once the www assets are served."""
    _stub_panel_custom()
    hass = _make_hass(www_registered=False)
    entry = _make_entry()
    auth = _make_auth(_make_tokens(), _make_creds())
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        await async_setup_entry(hass, entry)

    assert hass.data[_PANEL_REGISTERED_KEY] is True


async def test_async_setup_entry_reregisters_panel_after_reload() -> None:
    """A reload (www block skipped, panel key cleared by unload) must re-register the panel."""
    _stub_panel_custom()
    hass = _make_hass(www_registered=True)
    hass.data[_lymow._WWW_SERVED_KEY] = True  # JS was served earlier this HA run
    entry = _make_entry()
    auth = _make_auth(_make_tokens(), _make_creds())
    client = _make_client()
    mqtt = _make_mqtt()
    coord = _make_coordinator()

    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        await async_setup_entry(hass, entry)

    assert hass.data[_PANEL_REGISTERED_KEY] is True


def test_card_url_uses_manifest_version_when_readable() -> None:
    """Readable manifest.json yields a ?v=<version> cache-buster from its version field."""
    url = _lymow._card_url("lymow-panel.js")
    assert url.startswith(f"/custom_components/{DOMAIN}/lymow-panel.js?v=")
    # The version comes straight from the real manifest, not the "0" fallback.
    assert not url.endswith("?v=0")


def _resources(items):
    resources = MagicMock()
    resources.async_load = AsyncMock()
    resources.async_delete_item = AsyncMock()
    resources.async_items = MagicMock(return_value=items)
    return resources


@pytest.mark.parametrize("as_dict", [True, False])
async def test_remove_legacy_lovelace_deletes_only_lymow_resources(as_dict) -> None:
    """Resources for the removed per-card JS files are deleted; unrelated ones stay."""
    resources = _resources(
        [
            {"id": "res-map", "url": f"/custom_components/{DOMAIN}/lymow-map-card.js?v=0.6.0"},
            {"id": "res-other", "url": "/local/unrelated.js?v=1"},
        ]
    )
    hass = MagicMock()
    lovelace = {"resources": resources, "dashboards": {}}
    hass.data = {"lovelace": lovelace if as_dict else SimpleNamespace(**lovelace)}
    with patch.object(_lymow.persistent_notification, "async_create") as notify:
        await _lymow._remove_legacy_lovelace(hass)
    resources.async_delete_item.assert_awaited_once_with("res-map")
    notify.assert_not_called()


async def test_remove_legacy_lovelace_notifies_about_old_dashboard() -> None:
    hass = MagicMock()
    hass.data = {"lovelace": SimpleNamespace(resources=None, dashboards={"lymow-mower": object()})}
    with patch.object(_lymow.persistent_notification, "async_create") as notify:
        await _lymow._remove_legacy_lovelace(hass)
    notify.assert_called_once()
    assert notify.call_args.kwargs["notification_id"] == "lymow_legacy_dashboard"


async def test_remove_legacy_lovelace_noop_without_lovelace() -> None:
    hass = MagicMock()
    hass.data = {}
    await _lymow._remove_legacy_lovelace(hass)  # must not raise


async def test_remove_legacy_lovelace_swallows_errors() -> None:
    resources = _resources([])
    resources.async_load = AsyncMock(side_effect=RuntimeError("boom"))
    hass = MagicMock()
    hass.data = {"lovelace": {"resources": resources}}
    await _lymow._remove_legacy_lovelace(hass)  # must not raise


async def test_www_registration_rolls_back_on_failure() -> None:
    """A failing static-path registration releases the once-per-run claim so a later setup retries."""
    hass = _make_hass(www_registered=False)
    hass.http.async_register_static_paths = AsyncMock(side_effect=RuntimeError("boom"))
    entry = _make_entry()
    with pytest.raises(RuntimeError):
        await async_setup_entry(hass, entry)
    assert _lymow._WWW_REGISTERED_KEY not in hass.data


async def test_concurrent_setup_waits_for_shared_www_init() -> None:
    """A second entry set up while the first is still initialising shares its result."""
    hass = _make_hass(www_registered=False)
    gate = asyncio.Event()

    async def _slow(_paths):
        await gate.wait()
        raise RuntimeError("boom")

    hass.http.async_register_static_paths = _slow
    first = asyncio.ensure_future(async_setup_entry(hass, _make_entry()))
    await asyncio.sleep(0)
    second = asyncio.ensure_future(async_setup_entry(hass, _make_entry()))
    await asyncio.sleep(0)
    assert not second.done()  # waiting on the first, not skipping ahead
    gate.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert all(isinstance(r, RuntimeError) for r in results)
    assert _lymow._WWW_REGISTERED_KEY not in hass.data


async def test_setup_drops_malformed_device_records() -> None:
    """Records without a usable string thing name never reach the coordinator."""
    hass = _make_hass(www_registered=True)
    entry = _make_entry(region="eu-west-1")
    client = _make_client(
        [
            {"deviceThingName": "thing-1"},
            {"deviceThingName": 5},
            {"deviceThingName": ""},
            {"deviceThingName": "a/#"},
            {"deviceThingName": "a b"},
            "junk",
            {"name": "x"},
        ]
    )
    coord = _make_coordinator()
    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=_make_auth(_make_tokens(), _make_creds())),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=_make_mqtt()) as mqtt_cls,
        patch("lymow.LymowCoordinator", return_value=coord) as coord_cls,
    ):
        await async_setup_entry(hass, entry)
    assert coord_cls.call_args.args[3] == [{"deviceThingName": "thing-1"}]
    assert mqtt_cls.call_args is not None


async def test_panel_init_retry_skips_steps_already_done() -> None:
    """A retry after a failure part-way through doesn't register the route twice."""
    hass = _make_hass(www_registered=False)
    hass.http.async_register_static_paths = AsyncMock()
    with (
        patch.object(_lymow.websocket_api, "async_register") as ws_reg,
        patch.object(_lymow, "_remove_legacy_lovelace", AsyncMock(side_effect=[RuntimeError("boom"), None])),
    ):
        with pytest.raises(RuntimeError):
            await _lymow._async_init_panel(hass)
        await _lymow._async_init_panel(hass)
    ws_reg.assert_called_once()
    hass.http.async_register_static_paths.assert_awaited_once()


# ── transient failures during setup must retry, not strand the entry ─────────────

_DNS_DOWN = aiohttp.ClientConnectorDNSError(MagicMock(), OSError(-3, "Timeout while contacting DNS servers"))
_TRANSIENT_NETWORK_ERRORS = [
    pytest.param(_DNS_DOWN, id="aiohttp-dns"),
    pytest.param(socket.gaierror(-3, "Temporary failure in name resolution"), id="gaierror"),
    pytest.param(ConnectionResetError(), id="connection-reset"),
    pytest.param(TimeoutError(), id="timeout"),
    pytest.param(asyncio.TimeoutError(), id="asyncio-timeout"),
    pytest.param(aiohttp.ClientSSLError(MagicMock(), OSError("tls")), id="tls"),
    pytest.param(
        aiohttp.ClientResponseError(MagicMock(), (), status=503, message="Service Unavailable"), id="http-5xx"
    ),
    pytest.param(aiohttp.ServerDisconnectedError(), id="disconnected"),
    pytest.param(LymowAuthConnectionError("garbled"), id="auth-connection"),
]


async def _setup(hass, entry, *, auth=None, client=None, mqtt=None, coord=None):
    auth = auth or _make_auth(_make_tokens(), _make_creds())
    client = client or _make_client()
    mqtt = mqtt or _make_mqtt()
    mqtt.disconnect = AsyncMock()
    coord = coord or _make_coordinator()
    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=auth),
        patch("lymow.LymowApiClient", return_value=client),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=coord),
    ):
        return await async_setup_entry(hass, entry)


@pytest.mark.parametrize("error", _TRANSIENT_NETWORK_ERRORS)
async def test_setup_aws_credential_exchange_network_error_is_not_ready(error) -> None:
    auth = _make_auth(_make_tokens(), _make_creds())
    auth.get_aws_credentials.side_effect = error
    with pytest.raises(ConfigEntryNotReady, match="credential exchange"):
        await _setup(_make_hass(), _make_entry(), auth=auth)


@pytest.mark.parametrize("error", _TRANSIENT_NETWORK_ERRORS)
async def test_setup_password_login_network_error_is_not_ready(error) -> None:
    auth = _make_auth(_make_tokens(), _make_creds())
    auth.login_region.side_effect = error
    with pytest.raises(ConfigEntryNotReady):
        await _setup(_make_hass(), _make_entry(), auth=auth)


async def test_setup_refresh_dns_failure_then_login_dns_failure_is_not_ready() -> None:
    """The refresh-token path falls back to SRP; both failing on DNS retries rather than reauths."""
    auth = _make_auth(_make_tokens(), _make_creds())
    auth.refresh_tokens.side_effect = _DNS_DOWN
    auth.login_region.side_effect = _DNS_DOWN
    with pytest.raises(ConfigEntryNotReady):
        await _setup(_make_hass(), _make_entry(refresh_token="stored-refresh"), auth=auth)
    auth.login_region.assert_awaited_once()


@pytest.mark.parametrize(
    "error",
    [*_TRANSIENT_NETWORK_ERRORS, pytest.param(json.JSONDecodeError("Expecting value", "<html>", 0), id="html-page")],
)
async def test_setup_device_list_error_is_not_ready(error) -> None:
    client = _make_client()
    client.get_devices.side_effect = error
    with pytest.raises(ConfigEntryNotReady, match="device list"):
        await _setup(_make_hass(), _make_entry(), client=client)


async def test_setup_device_list_error_message_has_no_url_or_identity() -> None:
    client = _make_client()
    client.get_devices.side_effect = aiohttp.ClientResponseError(
        MagicMock(), (), status=503, message="https://x/?identityId=eu-west-1:secret"
    )
    with pytest.raises(ConfigEntryNotReady) as exc_info:
        await _setup(_make_hass(), _make_entry(), client=client)
    assert "secret" not in str(exc_info.value)


@pytest.mark.parametrize("payload", [{"message": "Too Many Requests"}, None, "oops"])
async def test_setup_non_list_device_list_is_not_ready(payload) -> None:
    client = _make_client()
    client.get_devices.return_value = payload
    with pytest.raises(ConfigEntryNotReady, match="malformed"):
        await _setup(_make_hass(), _make_entry(), client=client)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(aiomqtt.MqttError("[Errno -3] Temporary failure in name resolution"), id="mqtt-error"),
        pytest.param(aiomqtt.MqttCodeError(5, "not authorized"), id="mqtt-code-error"),
        pytest.param(socket.gaierror(-3, "dns"), id="gaierror"),
        pytest.param(TimeoutError(), id="timeout"),
    ],
)
async def test_setup_mqtt_connect_failure_is_not_ready(error) -> None:
    hass = _make_hass()
    mqtt = _make_mqtt()
    mqtt.connect.side_effect = error
    with pytest.raises(ConfigEntryNotReady, match="MQTT"):
        await _setup(hass, _make_entry(), mqtt=mqtt)
    mqtt.disconnect.assert_awaited_once()
    assert DOMAIN not in hass.data or "eid-1" not in hass.data[DOMAIN]


async def test_setup_failed_startup_query_closes_mqtt_and_retries() -> None:
    """A publish that fails right after connecting must not leave the listener running."""
    hass = _make_hass()
    mqtt = _make_mqtt()
    coord = _make_coordinator()
    coord.async_query_all_schedules.side_effect = aiomqtt.MqttError("Operation timed out")
    with pytest.raises(ConfigEntryNotReady, match="Operation timed out"):
        await _setup(hass, _make_entry(), mqtt=mqtt, coord=coord)
    mqtt.disconnect.assert_awaited_once()
    hass.config_entries.async_forward_entry_setups.assert_not_awaited()


async def test_setup_cleanup_failure_does_not_mask_not_ready() -> None:
    mqtt = _make_mqtt()
    mqtt.connect.side_effect = aiomqtt.MqttError("down")
    mqtt.disconnect = AsyncMock(side_effect=aiomqtt.MqttError("already closed"))
    with (
        patch("lymow.async_get_clientsession", return_value=MagicMock()),
        patch("lymow.LymowAuth", return_value=_make_auth(_make_tokens(), _make_creds())),
        patch("lymow.LymowApiClient", return_value=_make_client()),
        patch("lymow.LymowMqttClient", return_value=mqtt),
        patch("lymow.LymowCoordinator", return_value=_make_coordinator()),
        pytest.raises(ConfigEntryNotReady, match="down"),
    ):
        await async_setup_entry(_make_hass(), _make_entry())


async def test_setup_unexpected_error_after_connect_cleans_up_and_propagates() -> None:
    """Programming bugs stay visible (not NotReady) but still stop MQTT and drop the coordinator."""
    hass = _make_hass()
    hass.config_entries.async_forward_entry_setups.side_effect = RuntimeError("bug")
    mqtt = _make_mqtt()
    with pytest.raises(RuntimeError, match="bug"):
        await _setup(hass, _make_entry(), mqtt=mqtt)
    mqtt.disconnect.assert_awaited_once()
    assert "eid-1" not in hass.data.get(DOMAIN, {})


async def test_setup_cancellation_cleans_up_mqtt() -> None:
    hass = _make_hass()
    mqtt = _make_mqtt()
    mqtt.connect.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _setup(hass, _make_entry(), mqtt=mqtt)
    mqtt.disconnect.assert_awaited_once()


async def test_setup_retry_after_transient_failure_succeeds() -> None:
    """A second attempt after a DNS blip sets up normally (no leftover shared-init state)."""
    hass = _make_hass()
    entry = _make_entry()
    auth = _make_auth(_make_tokens(), _make_creds())
    auth.get_aws_credentials.side_effect = [_DNS_DOWN, _make_creds()]
    with pytest.raises(ConfigEntryNotReady):
        await _setup(hass, entry, auth=auth)
    assert await _setup(hass, entry, auth=auth) is True
