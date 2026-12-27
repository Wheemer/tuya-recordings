from types import SimpleNamespace

import pytest

try:
    from probatio import to_field_list as convert
except ImportError:
    from voluptuous_serialize import convert

from homeassistant.helpers import config_validation as cv

from custom_components.tuya_recordings.config_flow import (
    TuyaRecordingsConfigFlow,
    _native_authorize_schema,
    _options_schema,
    _user_schema,
    _validate_form_input,
)


from custom_components.tuya_recordings.const import (
    CONF_ALERT_RESET_SECONDS,
    CONF_APP_PROFILE,
    CONF_CATALOG_SYNC_MINUTES,
    CONF_LOOKBACK_DAYS,
    CONF_MEDIA_STORAGE_PATH,
    CONF_MEDIA_SYNC_HOURS,
    CONF_MEDIA_RETENTION_HOURS,
    CONF_MEDIA_VIEW_RECORDINGS_ORDER,
    CONF_MEDIA_SYNC_ENABLED,
    CONF_REGION,
    DEFAULT_CATALOG_SYNC_MINUTES,
)


@pytest.mark.asyncio
async def test_reauthorization_rejects_other_account_before_inventory_request():
    from unittest.mock import AsyncMock, Mock

    flow = TuyaRecordingsConfigFlow()
    flow._pending_entry_data = {}
    flow._reauth_entry = SimpleNamespace(data={"native_app_session": {"uid": "original"}})
    session = SimpleNamespace(sid="sid", ecode="ecode", uid="other",
        partner_identity="partner", mobile_mqtts_url="mqtt.example.test",
        device_fingerprint="fingerprint")
    flow._native_authorization = SimpleNamespace(finish=AsyncMock(return_value=session))
    flow._native_gateway = Mock()
    result = await flow.async_step_native_authorize({})
    assert result["reason"] == "wrong_account"
    flow._native_gateway.device_connection_inventory_data.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reauth", [False, True])
async def test_qr_authorization_enriches_camera_details_before_saving(monkeypatch, reauth):
    from unittest.mock import AsyncMock, Mock

    flow = TuyaRecordingsConfigFlow()
    flow._pending_entry_data = {}
    flow._reauth_entry = SimpleNamespace(data={"native_app_session": {"uid": "account"}}) if reauth else None
    session = SimpleNamespace(sid="sid", ecode="ecode", uid="account", partner_identity="partner",
                              mobile_mqtts_url="mqtt.example.test", device_fingerprint="fingerprint")
    flow._native_authorization = SimpleNamespace(finish=AsyncMock(return_value=session))
    gateway = Mock()
    gateway.device_connection_inventory_data.return_value = (
        {"camera": "key"}, {"camera": "2.2"},
        [{"devId": "camera", "name": "Garden Solar Camera", "category": "sp", "sdLowPowerWake": True}],
    )
    flow._native_gateway = gateway
    flow.hass = SimpleNamespace(async_add_executor_job=AsyncMock(side_effect=lambda fn, *args: fn(*args)))
    monkeypatch.setattr(flow, "async_set_unique_id", AsyncMock())
    monkeypatch.setattr(flow, "_abort_if_unique_id_configured", Mock())
    monkeypatch.setattr(flow, "async_create_entry", lambda **kwargs: kwargs)
    monkeypatch.setattr(flow, "async_update_reload_and_abort", lambda entry, **kwargs: {"data": kwargs["data_updates"]})
    result = await flow.async_step_native_authorize({})
    assert gateway.device_connection_inventory_data.call_args.kwargs == {"refresh_protocols": True}
    assert result["data"]["device_protocol_versions"] == {"camera": "2.2"}


def test_user_schema_is_frontend_serializable():
    converted = convert(_user_schema({}), custom_serializer=cv.custom_serializer)

    assert any(field["name"] == CONF_MEDIA_STORAGE_PATH for field in converted)


def test_user_schema_offers_smart_life_and_tuya_smart():
    converted = convert(_user_schema({}), custom_serializer=cv.custom_serializer)

    account_app = next(field for field in converted if field["name"] == CONF_APP_PROFILE)
    options = account_app["selector"]["select"]["options"]
    assert {option["value"] for option in options} == {"smart_life", "tuya_smart"}


def test_native_authorization_qr_is_frontend_serializable():
    converted = convert(
        _native_authorize_schema("tuyaSmart--qrLogin?token=test-token"),
        custom_serializer=cv.custom_serializer,
    )

    qr = next(field for field in converted if field["name"] == "qr_code")
    assert qr["selector"]["qr_code"]["data"] == "tuyaSmart--qrLogin?token=test-token"


def test_options_schema_is_frontend_serializable():
    config_entry = SimpleNamespace(data={}, options={})

    converted = convert(_options_schema(config_entry), custom_serializer=cv.custom_serializer)

    assert any(field["name"] == CONF_MEDIA_STORAGE_PATH for field in converted)


@pytest.mark.parametrize("key,value", [
    ("media_sync_enabled", True),
    ("media_sync_hours", 48),
    ("media_view_recordings_order", "Ascending"),
])
def test_options_preserve_setup_choices(key, value):
    entry = SimpleNamespace(data={key: value}, options={})
    assert _options_schema(entry)({})[key] == value


def test_saved_options_override_setup_choices():
    entry = SimpleNamespace(data={"media_sync_enabled": True}, options={"media_sync_enabled": False})
    assert _options_schema(entry)({})["media_sync_enabled"] is False


@pytest.mark.parametrize("paused", [False, True])
def test_options_preserve_camera_pause_and_allow_resuming(paused):
    entry = SimpleNamespace(data={"cloud_activity_paused": not paused},
                            options={"cloud_activity_paused": paused})
    assert _options_schema(entry)({})["cloud_activity_paused"] is paused
    assert _options_schema(entry, {"cloud_activity_paused": not paused})({})["cloud_activity_paused"] is not paused


@pytest.mark.parametrize("data,options,expected", [
    ({}, {}, False),
    ({"cloud_activity_paused": True}, {}, True),
    ({"cloud_activity_paused": False}, {}, False),
    ({"cloud_activity_paused": True}, {"cloud_activity_paused": False}, False),
    ({"cloud_activity_paused": False}, {"cloud_activity_paused": True}, True),
])
def test_cog_preserves_previous_pause_setting_when_saving_other_options(data, options, expected):
    entry = SimpleNamespace(data=data, options=options)
    result = _options_schema(entry, {"lookback_days": 7})({})
    assert result["cloud_activity_paused"] is expected
    assert entry.data == data
    assert entry.options == options


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("paused", [False, True])
def test_pause_option_keeps_saved_sync_and_cache_preferences(sync, paused):
    saved = {
        "media_sync_enabled": sync,
        "media_sync_hours": 48,
        "media_retention_hours": 168,
        "media_storage_path": "/media/camera_backup",
        "catalog_sync_minutes": 45,
        "cloud_activity_paused": not paused,
    }
    entry = SimpleNamespace(data={}, options=saved)
    result = _options_schema(entry, {"cloud_activity_paused": paused})({})
    assert result["cloud_activity_paused"] is paused
    for key, value in saved.items():
        if key != "cloud_activity_paused":
            assert result[key] == value
    assert entry.options == saved


def test_retention_option_is_independent_and_preserves_legacy_window():
    entry = SimpleNamespace(data={CONF_MEDIA_SYNC_HOURS: 48}, options={})
    assert _options_schema(entry)({})[CONF_MEDIA_RETENTION_HOURS] == 48
    entry.options = {CONF_MEDIA_RETENTION_HOURS: 0}
    assert _options_schema(entry)({})[CONF_MEDIA_RETENTION_HOURS] == 0
    assert _user_schema({})({})[CONF_MEDIA_RETENTION_HOURS] == 168


def test_camera_order_choices_use_saved_inventory_without_network():
    entry = SimpleNamespace(data={"device_inventory": {"doorbell": "Doorbell", "ptz": "PTZ"}},
                            options={"camera_order": ["doorbell", "ptz"]})
    fields = convert(_options_schema(entry), custom_serializer=cv.custom_serializer)
    camera = next(field for field in fields if field["name"] == "camera_order")
    assert camera["selector"]["select"]["options"] == [
        {"value": "doorbell", "label": "Doorbell"},
        {"value": "ptz", "label": "PTZ"}]
    assert camera["selector"]["select"]["multiple"] is True
    assert _options_schema(entry)({})["camera_order"] == ["doorbell", "ptz"]
    assert _options_schema(entry, {"camera_order": []})({})["camera_order"] == []


def test_removed_ordered_camera_can_be_kept_or_cleared():
    entry = SimpleNamespace(data={}, options={"camera_order": ["removed"]})
    fields = convert(_options_schema(entry), custom_serializer=cv.custom_serializer)
    camera = next(field for field in fields if field["name"] == "camera_order")
    assert camera["selector"]["select"]["options"][-1]["value"] == "removed"
    assert _options_schema(entry)({})["camera_order"] == ["removed"]


@pytest.mark.parametrize("value", [-1, 8761])
def test_retention_validation_rejects_out_of_range(value):
    assert _validate_form_input({CONF_MEDIA_RETENTION_HOURS: value})


def test_thumbnail_sync_is_not_a_user_option():
    entry = SimpleNamespace(data={"thumbnail_sync_enabled": False}, options={})
    for schema in (_user_schema({}), _options_schema(entry)):
        fields = convert(schema, custom_serializer=cv.custom_serializer)
        assert all(field["name"] != "thumbnail_sync_enabled" for field in fields)


def test_media_storage_path_validation_returns_field_error():
    errors = _validate_form_input({CONF_MEDIA_STORAGE_PATH: "/config/www/tuya_recordings"})

    assert errors == {CONF_MEDIA_STORAGE_PATH: "path_not_allowed"}


@pytest.mark.parametrize("path", ["/mnt/videos", "/media", "/media/../config/recordings", "/media/videos/../../etc"])
def test_storage_is_confined_to_private_media_subdirectory(path):
    assert _validate_form_input({CONF_MEDIA_STORAGE_PATH: path}) == {CONF_MEDIA_STORAGE_PATH: "path_not_allowed"}


@pytest.mark.parametrize("path", ["/media/tuya_recordings", " /media/tuya_recordings "])
def test_media_storage_path_validation_normalizes_valid_path(path):
    user_input = {CONF_MEDIA_STORAGE_PATH: path}

    assert _validate_form_input(user_input) == {}
    assert user_input[CONF_MEDIA_STORAGE_PATH] == "/media/tuya_recordings"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (CONF_LOOKBACK_DAYS, -1),
        (CONF_LOOKBACK_DAYS, 32),
        (CONF_CATALOG_SYNC_MINUTES, 14),
        (CONF_CATALOG_SYNC_MINUTES, 1441),
        (CONF_MEDIA_SYNC_HOURS, 745),
        (CONF_ALERT_RESET_SECONDS, 4),
        (CONF_ALERT_RESET_SECONDS, True),
        (CONF_MEDIA_VIEW_RECORDINGS_ORDER, "Random"),
        (CONF_REGION, "not-a-tuya-region"),
        (CONF_MEDIA_SYNC_ENABLED, "yes"),
    ],
)
def test_form_validation_rejects_out_of_range_or_unknown_option_values(field, value):
    user_input = {CONF_MEDIA_STORAGE_PATH: "/media/tuya_recordings", field: value}

    assert _validate_form_input(user_input) == {field: "invalid_value"}


def test_form_validation_normalizes_numeric_option_values():
    user_input = {
        CONF_MEDIA_STORAGE_PATH: "/media/tuya_recordings",
        CONF_CATALOG_SYNC_MINUTES: "30",
        CONF_ALERT_RESET_SECONDS: "75",
    }

    assert _validate_form_input(user_input) == {}
    assert user_input[CONF_CATALOG_SYNC_MINUTES] == 30
    assert user_input[CONF_ALERT_RESET_SECONDS] == 75


def test_options_default_to_safe_catalog_interval():
    entry = SimpleNamespace(data={}, options={})

    assert (
        _options_schema(entry)({})[CONF_CATALOG_SYNC_MINUTES]
        == DEFAULT_CATALOG_SYNC_MINUTES
    )


def test_options_preserve_catalog_interval():
    entry = SimpleNamespace(data={CONF_CATALOG_SYNC_MINUTES: 30}, options={})

    assert _options_schema(entry)({})[CONF_CATALOG_SYNC_MINUTES] == 30
