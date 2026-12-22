"""Exercise user/account/reauth/options flows through Home Assistant's flow manager."""

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries, data_entry_flow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME

from custom_components.parro.api import (
    LoginResult,
    ParroAccountSelectionRequired,
    ParroAuthError,
    ParroConnectionError,
    ParroError,
    ParroLoginFlowError,
)

CREDENTIALS = {CONF_USERNAME: " parent@example.invalid ", CONF_PASSWORD: "synthetic-password"}
TOKENS = {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh"}


async def start(hass):
    return await hass.config_entries.flow.async_init("parro", context={"source": "user"})


async def test_single_account_stores_tokens_not_password(hass):
    result = await start(hass)
    assert result["type"] is data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "user"
    with (
        patch(
            "custom_components.parro.config_flow.async_login",
            return_value=LoginResult(tokens=TOKENS, account_id="acct-1", title="Parro test"),
        ) as login,
        patch("custom_components.parro.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
        await hass.async_block_till_done()
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"] == {"account_id": "acct-1", "tokens": TOKENS}
    assert result["result"].unique_id == "acct-1"
    login.assert_awaited_once_with(
        hass, "parent@example.invalid", "synthetic-password", account_id=None
    )


async def test_multiple_accounts_requires_choice_before_entry(hass):
    result = await start(hass)
    login = AsyncMock(
        side_effect=[
            ParroAccountSelectionRequired(
                accounts=[
                    {"id": "choice-a", "name": "Identity A"},
                    {"id": "choice-b", "name": "Identity B"},
                ]
            ),
            LoginResult(tokens=TOKENS, account_id="real-account-b", title="Parro"),
        ]
    )
    with (
        patch("custom_components.parro.config_flow.async_login", login),
        patch("custom_components.parro.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
        assert result["step_id"] == "account"
        assert not hass.config_entries.async_entries("parro")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"account_id": "choice-b"}
        )
        await hass.async_block_till_done()
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "real-account-b"
    assert login.call_args.kwargs["account_id"] == "choice-b"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ParroAuthError("private upstream body"), "invalid_auth"),
        (ParroConnectionError("private upstream URL"), "cannot_connect"),
        (ParroError("private unexpected payload"), "unsupported_response"),
        (ParroLoginFlowError("state_mismatch"), "login_flow_failed"),
    ],
)
async def test_auth_failure_safe_error_and_retry(hass, error, reason):
    result = await start(hass)
    with patch("custom_components.parro.config_flow.async_login", side_effect=error):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": reason}
    flow = hass.config_entries.flow._progress[result["flow_id"]]
    assert flow._credentials == {}
    assert flow._accounts == []
    assert "private" not in str(result)


async def test_login_flow_failure_logs_only_safe_reason(hass, caplog):
    result = await start(hass)
    with patch(
        "custom_components.parro.config_flow.async_login",
        side_effect=ParroLoginFlowError("login_not_completed"),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["errors"] == {"base": "login_flow_failed"}
    records = [
        record for record in caplog.records if record.name == "custom_components.parro.config_flow"
    ]
    assert len(records) == 1
    assert records[0].getMessage() == "Parro sign-in could not finish (login_not_completed)"
    assert records[0].exc_info is None
    assert "parent@example.invalid" not in caplog.text
    assert "synthetic-password" not in caplog.text


async def test_duplicate_uses_account_id_not_email(hass, config_entry):
    config_entry.add_to_hass(hass)
    result = await start(hass)
    with patch(
        "custom_components.parro.config_flow.async_login",
        return_value=LoginResult(
            tokens=TOKENS, account_id="acct-1", title="Different display name"
        ),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries("parro")) == 1


@pytest.mark.parametrize("account_id", ["acct-1", "other-account"])
async def test_reauth_validates_real_account(hass, config_entry, account_id):
    config_entry.add_to_hass(hass)
    old_data = dict(config_entry.data)
    result = await hass.config_entries.flow.async_init(
        "parro",
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": config_entry.entry_id},
        data=dict(config_entry.data),
    )
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "user"
    with (
        patch(
            "custom_components.parro.config_flow.async_login",
            return_value=LoginResult(tokens=TOKENS, account_id=account_id, title="Parro"),
        ),
        patch.object(hass.config_entries, "async_reload", return_value=True) as reload,
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
        await hass.async_block_till_done()
    if account_id == "acct-1":
        assert result["reason"] == "reauth_successful"
        assert config_entry.data["tokens"] == TOKENS
        reload.assert_awaited_once()
    else:
        assert result["reason"] == "unique_id_mismatch"
        assert config_entry.data == old_data
        reload.assert_not_called()


async def open_section(hass, config_entry, section):
    menu = await hass.config_entries.options.async_init(config_entry.entry_id)
    return await hass.config_entries.options.async_configure(
        menu["flow_id"], {"next_step_id": section}
    )


@pytest.mark.parametrize("interval", [15, 30, 240])
async def test_poll_options(hass, config_entry, interval):
    config_entry.add_to_hass(hass)
    result = await open_section(hass, config_entry, "general")
    assert result["step_id"] == "general"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"poll_interval": interval}
    )
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert config_entry.options["poll_interval"] == interval


@pytest.mark.parametrize("interval", [0, 14, 241, "invalid"])
async def test_poll_options_reject_outside_bounds(hass, config_entry, interval):
    import voluptuous as vol

    config_entry.add_to_hass(hass)
    result = await open_section(hass, config_entry, "general")
    with pytest.raises(vol.Invalid):
        result["data_schema"]({"poll_interval": interval})


async def test_options_select_and_remove_dashboard_viewers(hass, config_entry, hass_read_only_user):
    config_entry.add_to_hass(hass)
    result = await open_section(hass, config_entry, "access")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dashboard_viewers": [hass_read_only_user.id]}
    )
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert config_entry.options["dashboard_viewers"] == [hass_read_only_user.id]
    result = await open_section(hass, config_entry, "access")
    assert result["data_schema"]({})["dashboard_viewers"] == [hass_read_only_user.id]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dashboard_viewers": []}
    )
    assert config_entry.options["dashboard_viewers"] == []


async def test_options_rechecks_users_on_submit(hass, config_entry, hass_read_only_user):
    config_entry.add_to_hass(hass)
    result = await open_section(hass, config_entry, "access")
    await hass.auth.async_update_user(hass_read_only_user, is_active=False)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dashboard_viewers": [hass_read_only_user.id]}
    )
    assert result["type"] is data_entry_flow.FlowResultType.FORM
    assert result["errors"] == {"dashboard_viewers": "invalid_viewers"}
    assert not config_entry.options


async def test_options_only_lists_eligible_users(
    hass, config_entry, hass_admin_user, hass_read_only_user, hass_supervisor_user
):
    import voluptuous as vol
    from pytest_homeassistant_custom_component.common import MockUser

    disabled = MockUser(is_active=False).add_to_hass(hass)
    config_entry.add_to_hass(hass)
    result = await open_section(hass, config_entry, "access")
    schema = result["data_schema"]
    assert schema({"dashboard_viewers": [hass_read_only_user.id]})
    for user_id in [hass_admin_user.id, hass_supervisor_user.id, disabled.id, "unknown"]:
        with pytest.raises(vol.Invalid):
            schema({"dashboard_viewers": [user_id]})


async def test_chat_viewers_are_opt_in_and_can_be_revoked(hass, config_entry, hass_read_only_user):
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={"dashboard_viewers": [hass_read_only_user.id]}
    )
    result = await open_section(hass, config_entry, "access")
    assert result["data_schema"]({})["chat_viewers"] == []
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"dashboard_viewers": [], "chat_viewers": [hass_read_only_user.id]},
    )
    assert config_entry.options["chat_viewers"] == [hass_read_only_user.id]
    assert config_entry.options["dashboard_viewers"] == []
    result = await open_section(hass, config_entry, "access")
    await hass.config_entries.options.async_configure(result["flow_id"], {"chat_viewers": []})
    assert config_entry.options["chat_viewers"] == []


async def test_chat_viewers_revalidated_on_submit(hass, config_entry, hass_read_only_user):
    config_entry.add_to_hass(hass)
    result = await open_section(hass, config_entry, "access")
    await hass.auth.async_update_user(hass_read_only_user, is_active=False)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"chat_viewers": [hass_read_only_user.id]}
    )
    assert result["errors"] == {"chat_viewers": "invalid_viewers"}
    assert not config_entry.options


async def test_family_settings_preserve_access_and_polling(hass, config_entry):
    config_entry.add_to_hass(hass)
    previous = {"poll_interval": 75, "chat_viewers": ["existing"], "reply_rooms": ["42"]}
    hass.config_entries.async_update_entry(config_entry, options=previous)
    form = await open_section(hass, config_entry, "family")
    assert form["data_schema"]({}) == {"child_entities": False, "photo_entities": False}
    await hass.config_entries.options.async_configure(
        form["flow_id"], {"child_entities": True, "photo_entities": True}
    )
    assert config_entry.options == {**previous, "child_entities": True, "photo_entities": True}


async def test_reply_room_selection_is_explicit_and_atomic(hass, config_entry, mock_api):
    import voluptuous as vol

    config_entry.add_to_hass(hass)
    config_entry.runtime_data = AsyncMock(api=mock_api)
    mock_api.async_reply_choices.return_value = {"42": "Teacher", "43": "Family"}
    form = await open_section(hass, config_entry, "automations")
    assert form["data_schema"]({}) == {"activity_events": False, "allow_replies": False}
    mock_api.async_reply_choices.assert_not_called()
    rooms = await hass.config_entries.options.async_configure(
        form["flow_id"], {"activity_events": True, "allow_replies": True}
    )
    assert rooms["step_id"] == "rooms"
    assert not config_entry.options
    for invalid in [["../room"], ["0"], ["44"]]:
        with pytest.raises(vol.Invalid):
            rooms["data_schema"]({"reply_rooms": invalid})
    invalid = await hass.config_entries.options.async_configure(
        form["flow_id"], {"reply_rooms": []}
    )
    assert invalid["errors"] == {"reply_rooms": "invalid_rooms"}
    assert not config_entry.options
    await hass.config_entries.options.async_configure(form["flow_id"], {"reply_rooms": ["42"]})
    assert config_entry.options == {
        "allow_replies": True,
        "activity_events": True,
        "reply_rooms": ["42"],
    }
    form = await open_section(hass, config_entry, "automations")
    await hass.config_entries.options.async_configure(form["flow_id"], {"allow_replies": False})
    assert not config_entry.options["reply_rooms"]
    assert config_entry.options["activity_events"]
    mock_api.async_reply_choices.assert_awaited_once()
    mock_api.async_send_reply.assert_not_called()


@pytest.mark.parametrize("unavailable", [True, False])
async def test_no_reply_choices_preserves_options(hass, config_entry, mock_api, unavailable):
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = AsyncMock(api=mock_api)
    mock_api.async_reply_choices.return_value = {}
    if unavailable:
        mock_api.async_reply_choices.side_effect = ParroError("private")
    form = await open_section(hass, config_entry, "automations")
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"allow_replies": True}
    )
    assert result["errors"] == {"base": "rooms_unavailable" if unavailable else "no_rooms"}
    assert not config_entry.options
