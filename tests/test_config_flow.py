"""Tests for the gaggle config flow (PKCE OAuth2 path)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gaggle.agl.client import AGLAuthError, AGLError
from custom_components.gaggle.agl.models import Contract
from custom_components.gaggle.config_flow import CALLBACK_URL_FIELD, GaggleConfigFlow
from custom_components.gaggle.const import (
    CONF_CONTRACT_NUMBER,
    CONF_PINNED_SPKI_AUTH,
    CONF_PINNED_SPKI_BFF,
    CONF_REFRESH_TOKEN,
    DOMAIN,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.config_entries import ConfigFlowResult
    from homeassistant.core import HomeAssistant

_CONTRACT = Contract(
    contract_number="9999999999",
    account_number="1234567890",
    address="1 Sample Street SUBURB QLD 4000",
    fuel_type="gasContract",
    status="active",
)
_ELECTRICITY_CONTRACT = Contract(
    contract_number="8888888888",
    account_number="1234567890",
    address="1 Sample Street SUBURB QLD 4000",
    fuel_type="electricityContract",
    status="active",
)


def _placeholders(result: ConfigFlowResult) -> Mapping[str, str]:
    placeholders = result.get("description_placeholders")
    assert placeholders is not None
    return placeholders


def _errors(result: ConfigFlowResult) -> dict[str, str]:
    errors = result.get("errors")
    assert errors is not None
    return errors


def _make_callback_url(authorize_url: str, code: str = "auth_code_123") -> str:
    """Build a fake callback URL with the same state as the authorize URL."""
    qs = parse_qs(urlparse(authorize_url).query)
    state = (qs.get("state") or ["state"])[0]
    redirect_uri = (qs.get("redirect_uri") or ["https://example.com/callback"])[0]
    return f"{redirect_uri}?code={code}&state={state}"


async def test_user_step_shows_pkce_form(hass: HomeAssistant) -> None:
    """User step renders the PKCE form with an authorize_url placeholder."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert "authorize_url" in _placeholders(result)


async def test_user_flow_single_contract_creates_entry(hass: HomeAssistant) -> None:
    """Full PKCE flow with one contract creates an entry directly."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    authorize_url: str = _placeholders(result)["authorize_url"]
    callback_url = _make_callback_url(authorize_url)

    with (
        patch(
            "custom_components.gaggle.config_flow._exchange_code",
            new_callable=AsyncMock,
            return_value=("access_tok", "refresh_tok", "deadbeef" * 8),
        ),
        patch(
            "custom_components.gaggle.config_flow._fetch_contracts",
            new_callable=AsyncMock,
            return_value=([_CONTRACT], "cafef00d" * 8),
        ),
        # Short-circuit `async_setup_entry` — pytest-HA 0.13.325+ trips on
        # any socket use during teardown, and CREATE_ENTRY triggers the
        # coordinator's first refresh against the real AGL API.
        patch(
            "custom_components.gaggle.async_setup_entry",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CALLBACK_URL_FIELD: callback_url},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_REFRESH_TOKEN] == "refresh_tok"
    assert result["data"][CONF_CONTRACT_NUMBER] == "9999999999"
    # #26: only the refresh token should land on disk. The short-lived
    # access_token has no business in entry.data.
    assert "access_token" not in result["data"]
    assert "access_token_expiry" not in result["data"]


async def test_pkce_verifier_cleared_after_successful_exchange(
    hass: HomeAssistant,
) -> None:
    """#27: PKCE verifier+challenge are zeroed once the exchange consumes them."""
    flows = hass.config_entries.flow
    result = await flows.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    flow_id = result["flow_id"]
    flow = next(f for f in flows._progress.values() if f.flow_id == flow_id)
    assert isinstance(flow, GaggleConfigFlow)

    authorize_url: str = _placeholders(result)["authorize_url"]
    assert flow._pkce_verifier  # populated on entry to async_step_user
    assert flow._pkce_challenge

    with (
        patch(
            "custom_components.gaggle.config_flow._exchange_code",
            new_callable=AsyncMock,
            return_value=("access_tok", "refresh_tok", "deadbeef" * 8),
        ),
        patch(
            "custom_components.gaggle.config_flow._fetch_contracts",
            new_callable=AsyncMock,
            return_value=([_CONTRACT], "cafef00d" * 8),
        ),
        patch(
            "custom_components.gaggle.async_setup_entry",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        await flows.async_configure(
            flow_id,
            user_input={CALLBACK_URL_FIELD: _make_callback_url(authorize_url)},
        )

    # Both PKCE secrets must be cleared once consumed.
    assert flow._pkce_verifier == ""
    assert flow._pkce_challenge == ""


async def test_user_flow_bad_state_shows_error(hass: HomeAssistant) -> None:
    """Callback URL with wrong state shows invalid_auth error."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    bad_callback = (
        "https://secure.agl.com.au/ios/au.com.agl.mobile/callback?code=abc&state=WRONG"
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={CALLBACK_URL_FIELD: bad_callback},
    )

    assert result["type"] is FlowResultType.FORM
    assert _errors(result)["base"] == "invalid_auth"


async def test_user_flow_exchange_failure_shows_error(hass: HomeAssistant) -> None:
    """Token exchange failure shows invalid_auth error."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    authorize_url: str = _placeholders(result)["authorize_url"]
    callback_url = _make_callback_url(authorize_url)

    with patch(
        "custom_components.gaggle.config_flow._exchange_code",
        new_callable=AsyncMock,
        side_effect=AGLAuthError("rejected"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CALLBACK_URL_FIELD: callback_url},
        )

    assert result["type"] is FlowResultType.FORM
    assert _errors(result)["base"] == "invalid_auth"


async def test_fetch_contracts_failure_shows_cannot_connect(
    hass: HomeAssistant,
) -> None:
    """When _fetch_contracts raises, select_contract shows cannot_connect error."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    authorize_url: str = _placeholders(result)["authorize_url"]
    callback_url = _make_callback_url(authorize_url)

    with (
        patch(
            "custom_components.gaggle.config_flow._exchange_code",
            new_callable=AsyncMock,
            return_value=("access_tok", "refresh_tok", "deadbeef" * 8),
        ),
        patch(
            "custom_components.gaggle.config_flow._fetch_contracts",
            new_callable=AsyncMock,
            side_effect=AGLError("network error"),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CALLBACK_URL_FIELD: callback_url},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "select_contract"
    assert _errors(result)["base"] == "cannot_connect"


async def test_unique_id_fallback_hashes_refresh_token(hass: HomeAssistant) -> None:
    """When a discovered contract has no account/contract number, unique_id
    must be a hash, not a token prefix.

    SAST-001 / SEC-001: HA's entity registry is plaintext JSON on disk; a leaked
    refresh-token prefix from there could be correlated against captured token
    material. Hashing makes the on-disk identifier one-way. This fallback is
    defensive against a malformed AGL response (empty id fields on an
    otherwise-valid contract) -- a wholly empty contract list now aborts the
    flow instead (see test_only_electricity_contracts_aborts_the_flow), so it
    no longer reaches this path.
    """
    import hashlib

    refresh_token = "v1.MdLHBM9JNbgB4ABUpW5K_FAKE_token_for_test_only"
    malformed_contract = Contract(
        contract_number="",
        account_number="",
        address="1 Sample Street SUBURB QLD 4000",
        fuel_type="gasContract",
        status="active",
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    authorize_url: str = _placeholders(result)["authorize_url"]
    callback_url = _make_callback_url(authorize_url)

    with (
        patch(
            "custom_components.gaggle.config_flow._exchange_code",
            new_callable=AsyncMock,
            return_value=("access_tok", refresh_token, "deadbeef" * 8),
        ),
        patch(
            "custom_components.gaggle.config_flow._fetch_contracts",
            new_callable=AsyncMock,
            return_value=([malformed_contract], "cafef00d" * 8),
        ),
        patch(
            "custom_components.gaggle.async_setup_entry",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CALLBACK_URL_FIELD: callback_url},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    expected_hash = hashlib.sha256(refresh_token.encode()).hexdigest()[:16]

    assert entry.unique_id == expected_hash
    assert entry.unique_id != refresh_token[:16]
    assert refresh_token[:8] not in (entry.unique_id or "")


async def test_user_flow_multiple_gas_contracts_shows_selector(
    hass: HomeAssistant,
) -> None:
    """Two discovered GAS contracts show the select_contract form."""
    second = Contract(
        contract_number="1111111111",
        account_number="1234567890",
        address="1 Sample Street SUBURB QLD 4000",
        fuel_type="gasContract",
        status="active",
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    authorize_url: str = _placeholders(result)["authorize_url"]
    callback_url = _make_callback_url(authorize_url)

    with (
        patch(
            "custom_components.gaggle.config_flow._exchange_code",
            new_callable=AsyncMock,
            return_value=("access_tok", "refresh_tok", "deadbeef" * 8),
        ),
        patch(
            "custom_components.gaggle.config_flow._fetch_contracts",
            new_callable=AsyncMock,
            return_value=([_CONTRACT, second], "cafef00d" * 8),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CALLBACK_URL_FIELD: callback_url},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "select_contract"


async def test_electricity_contracts_are_filtered_out(hass: HomeAssistant) -> None:
    """gaggle is gas-only: /v3/overview returns every fuel contract on the
    account, but only gasContract entries reach the selection logic. An
    account with one electricity + one gas contract behaves exactly like an
    account with only the gas contract — single match, no selector shown."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    authorize_url: str = _placeholders(result)["authorize_url"]
    callback_url = _make_callback_url(authorize_url)

    with (
        patch(
            "custom_components.gaggle.config_flow._exchange_code",
            new_callable=AsyncMock,
            return_value=("access_tok", "refresh_tok", "deadbeef" * 8),
        ),
        patch(
            "custom_components.gaggle.config_flow._fetch_contracts",
            new_callable=AsyncMock,
            return_value=([_ELECTRICITY_CONTRACT, _CONTRACT], "cafef00d" * 8),
        ),
        patch(
            "custom_components.gaggle.async_setup_entry",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CALLBACK_URL_FIELD: callback_url},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONTRACT_NUMBER] == _CONTRACT.contract_number


async def test_only_electricity_contracts_aborts_the_flow(
    hass: HomeAssistant,
) -> None:
    """An account with electricity but no gas contract ends up with an empty
    filtered list -- same path as an account with no contracts at all. The
    flow must abort rather than create an entry with no contract to poll:
    that entry would "succeed" at setup and then fail every subsequent poll
    against .../usage/basic/Gas/?isRestricted=False&unit=MJ."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    authorize_url: str = _placeholders(result)["authorize_url"]
    callback_url = _make_callback_url(authorize_url)

    with (
        patch(
            "custom_components.gaggle.config_flow._exchange_code",
            new_callable=AsyncMock,
            return_value=("access_tok", "refresh_tok", "deadbeef" * 8),
        ),
        patch(
            "custom_components.gaggle.config_flow._fetch_contracts",
            new_callable=AsyncMock,
            return_value=([_ELECTRICITY_CONTRACT], "cafef00d" * 8),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CALLBACK_URL_FIELD: callback_url},
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_gas_contract"


def test_no_options_flow_module_export() -> None:
    """gaggle has no options flow — the solar statistics-writes toggle it
    gated (CO-10.3) doesn't apply to a gas-only integration with no solar
    subsystem. GaggleOptionsFlow must not exist as a re-introduction of it
    would be a regression."""
    import custom_components.gaggle.config_flow as config_flow_module

    assert not hasattr(config_flow_module, "GaggleOptionsFlow")


def _pinned_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="1234567890_9999999999",
        data={
            CONF_REFRESH_TOKEN: "refresh_tok",
            CONF_CONTRACT_NUMBER: "9999999999",
            CONF_PINNED_SPKI_AUTH: "0ld0ld0l" * 8,
            CONF_PINNED_SPKI_BFF: "0ld0ld0l" * 8,
        },
    )
    entry.add_to_hass(hass)
    return entry


async def test_reconfigure_repins_both_hosts(hass: HomeAssistant) -> None:
    """Reconfigure shows stored vs observed pins and persists the observed ones."""
    entry = _pinned_entry(hass)

    with (
        patch(
            "custom_components.gaggle.config_flow._capture_pins",
            new_callable=AsyncMock,
            return_value=("deadbeef" * 8, "cafef00d" * 8),
        ),
        patch(
            "custom_components.gaggle.async_setup_entry",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        result = await entry.start_reconfigure_flow(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reconfigure"
        assert _placeholders(result)["auth_stored"] == "0ld0ld0l0ld0"
        assert _placeholders(result)["auth_observed"] == "deadbeefdead"
        # Nothing is written until the user confirms.
        assert entry.data[CONF_PINNED_SPKI_AUTH] == "0ld0ld0l" * 8

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={}
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PINNED_SPKI_AUTH] == "deadbeef" * 8
    assert entry.data[CONF_PINNED_SPKI_BFF] == "cafef00d" * 8
    assert entry.data[CONF_REFRESH_TOKEN] == "refresh_tok"


async def test_reconfigure_capture_failure_keeps_pins(hass: HomeAssistant) -> None:
    """A host whose SPKI could not be captured must not blank the stored pin."""
    entry = _pinned_entry(hass)

    with patch(
        "custom_components.gaggle.config_flow._capture_pins",
        new_callable=AsyncMock,
        return_value=("deadbeef" * 8, ""),
    ):
        result = await entry.start_reconfigure_flow(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"
    assert entry.data[CONF_PINNED_SPKI_BFF] == "0ld0ld0l" * 8


async def _run_reauth(
    hass: HomeAssistant, entry: MockConfigEntry, contracts: list[Contract]
) -> ConfigFlowResult:
    """Drive a reauth flow to completion with a fresh token and fresh pins."""
    with (
        patch(
            "custom_components.gaggle.config_flow._exchange_code",
            new_callable=AsyncMock,
            return_value=("access_tok", "new_refresh_tok", "deadbeef" * 8),
        ),
        patch(
            "custom_components.gaggle.config_flow._fetch_contracts",
            new_callable=AsyncMock,
            return_value=(contracts, "cafef00d" * 8),
        ),
        patch(
            "custom_components.gaggle.async_setup_entry",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        result = await entry.start_reauth_flow(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"
        callback_url = _make_callback_url(_placeholders(result)["authorize_url"])
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CALLBACK_URL_FIELD: callback_url}
        )
        await hass.async_block_till_done()
    return result


async def test_reauth_updates_token_and_pins(hass: HomeAssistant) -> None:
    """Reauth must persist the new refresh token and re-pin, not abort."""
    entry = _pinned_entry(hass)

    result = await _run_reauth(hass, entry, [_ELECTRICITY_CONTRACT, _CONTRACT])

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "new_refresh_tok"
    assert entry.data[CONF_PINNED_SPKI_AUTH] == "deadbeef" * 8
    assert entry.data[CONF_PINNED_SPKI_BFF] == "cafef00d" * 8
    assert entry.data[CONF_CONTRACT_NUMBER] == "9999999999"


async def test_reauth_with_other_account_keeps_entry(hass: HomeAssistant) -> None:
    """Logging in to an account without the entry's contract must not overwrite it."""
    entry = _pinned_entry(hass)
    other = Contract(
        contract_number="7777777777",
        account_number="5555555555",
        address="2 Other Street SUBURB QLD 4000",
        fuel_type="gasContract",
        status="active",
    )

    result = await _run_reauth(hass, entry, [other])

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_REFRESH_TOKEN] == "refresh_tok"
