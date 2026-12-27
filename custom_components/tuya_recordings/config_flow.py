from __future__ import annotations

from functools import partial
from typing import Any
from pathlib import PurePosixPath

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    APP_PROFILE_LABELS,
    CONF_ALERT_RESET_SECONDS,
    CONF_APP_PROFILE,
    CONF_CATALOG_SYNC_MINUTES,
    CONF_CLOUD_ACTIVITY_PAUSED,
    CONF_CAMERA_ORDER,
    CONF_DEVICE_INVENTORY,
    CONF_DEVICE_WAKE_CAPABILITIES,
    CONF_DEVICE_LOCAL_KEYS,
    CONF_DEVICE_PROTOCOL_VERSIONS,
    CONF_LOOKBACK_DAYS,
    CONF_MEDIA_STORAGE_PATH,
    CONF_MEDIA_SYNC_ENABLED,
    CONF_MEDIA_SYNC_HOURS,
    CONF_MEDIA_RETENTION_HOURS,
    DEFAULT_MEDIA_RETENTION_HOURS,
    CONF_MEDIA_VIEW_RECORDINGS_ORDER,
    CONF_NATIVE_APP_SESSION,
    CONF_REGION,
    DEFAULT_ALERT_RESET_SECONDS,
    DEFAULT_APP_PROFILE,
    DEFAULT_CATALOG_SYNC_MINUTES,
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_MEDIA_STORAGE_PATH,
    DEFAULT_MEDIA_SYNC_ENABLED,
    DEFAULT_MEDIA_SYNC_HOURS,
    DEFAULT_REGION,
    DOMAIN,
    MEDIA_VIEW_RECORDINGS_ORDER_OPTIONS,
    REGION_LABELS,
)
from .client import camera_inventory_from_native_devices, camera_wake_capabilities_from_native_devices
from .lib.native_auth import NativeAuthorizationError, NativeQrAuthorization
from .lib.native_gateway import (
    NativeAppGatewayClient,
    NativeGatewayError,
    generate_device_fingerprint,
)


class TuyaRecordingsConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 7

    def __init__(self) -> None:
        self._pending_entry_data: dict[str, Any] | None = None
        self._native_authorization: NativeQrAuthorization | None = None
        self._native_gateway: NativeAppGatewayClient | None = None
        self._native_qr_payload = ""
        self._reauth_entry = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            errors = _validate_form_input(user_input)
            if errors:
                return self.async_show_form(
                    step_id="user",
                    data_schema=_user_schema(user_input),
                    errors=errors,
                )
            self._pending_entry_data = {
                CONF_REGION: user_input[CONF_REGION],
                CONF_APP_PROFILE: user_input[CONF_APP_PROFILE],
                CONF_MEDIA_STORAGE_PATH: user_input[CONF_MEDIA_STORAGE_PATH],
                CONF_MEDIA_SYNC_ENABLED: user_input[CONF_MEDIA_SYNC_ENABLED],
                CONF_MEDIA_SYNC_HOURS: user_input[CONF_MEDIA_SYNC_HOURS],
                CONF_MEDIA_RETENTION_HOURS: user_input.get(CONF_MEDIA_RETENTION_HOURS, DEFAULT_MEDIA_RETENTION_HOURS),
                CONF_MEDIA_VIEW_RECORDINGS_ORDER: user_input[
                    CONF_MEDIA_VIEW_RECORDINGS_ORDER
                ],
                CONF_ALERT_RESET_SECONDS: user_input[CONF_ALERT_RESET_SECONDS],
                CONF_CATALOG_SYNC_MINUTES: DEFAULT_CATALOG_SYNC_MINUTES,
            }
            if not await self._async_begin_native_authorization(
                user_input[CONF_REGION], user_input[CONF_APP_PROFILE]
            ):
                return self.async_show_form(
                    step_id="user",
                    data_schema=_user_schema(user_input),
                    errors={"base": "native_authorization_start_failed"},
                )
            return await self.async_step_native_authorize()
        else:
            user_input = {}

        return self.async_show_form(
            step_id="user",
            data_schema=_user_schema(user_input),
            errors={},
        )

    async def async_step_native_authorize(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Complete one explicit Tuya mobile app-session QR authorization."""
        if self._native_authorization is None or self._pending_entry_data is None:
            return self.async_abort(reason="native_authorization_missing")
        if user_input is None:
            return self.async_show_form(
                step_id="native_authorize",
                data_schema=_native_authorize_schema(self._native_qr_payload),
            )
        try:
            session = await self._native_authorization.finish()
        except NativeAuthorizationError:
            self._native_authorization = None
            return self.async_abort(reason="native_authorization_failed")
        saved_session = {
            "sid": session.sid,
            "ecode": session.ecode,
            "uid": session.uid,
            "partner_identity": session.partner_identity,
            "mobile_mqtts_url": session.mobile_mqtts_url,
            "device_fingerprint": session.device_fingerprint,
        }
        if self._reauth_entry is not None:
            previous = self._reauth_entry.data.get(CONF_NATIVE_APP_SESSION, {})
            expected_uid = previous.get("uid")
            if expected_uid and expected_uid != session.uid:
                return self.async_abort(reason="wrong_account")
        try:
            if self._native_gateway is None:
                raise NativeGatewayError("Native gateway is unavailable")
            (
                device_local_keys,
                device_protocol_versions,
                native_devices,
            ) = await self.hass.async_add_executor_job(
                partial(self._native_gateway.device_connection_inventory_data, refresh_protocols=True),
                saved_session,
            )
        except NativeGatewayError:
            self._native_gateway = None
            return self.async_abort(reason="native_authorization_failed")
        if not device_local_keys:
            self._native_gateway = None
            return self.async_abort(reason="native_authorization_failed")
        entry_data = {
            **self._pending_entry_data,
            CONF_NATIVE_APP_SESSION: saved_session,
            CONF_DEVICE_LOCAL_KEYS: device_local_keys,
            CONF_DEVICE_PROTOCOL_VERSIONS: device_protocol_versions,
            CONF_DEVICE_INVENTORY: camera_inventory_from_native_devices(native_devices),
            CONF_DEVICE_WAKE_CAPABILITIES: camera_wake_capabilities_from_native_devices(native_devices),
        }
        self._native_gateway = None
        if self._reauth_entry is not None:
            return self.async_update_reload_and_abort(
                self._reauth_entry,
                data_updates={
                    CONF_NATIVE_APP_SESSION: entry_data[CONF_NATIVE_APP_SESSION],
                    CONF_DEVICE_LOCAL_KEYS: entry_data[CONF_DEVICE_LOCAL_KEYS],
                    CONF_DEVICE_PROTOCOL_VERSIONS: entry_data[
                        CONF_DEVICE_PROTOCOL_VERSIONS
                    ],
                    CONF_DEVICE_INVENTORY: entry_data[CONF_DEVICE_INVENTORY],
                    CONF_DEVICE_WAKE_CAPABILITIES: entry_data[CONF_DEVICE_WAKE_CAPABILITIES],
                },
            )
        await self.async_set_unique_id(f"{DOMAIN}_{saved_session['uid']}")
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="Tuya Recordings", data=entry_data)

    async def async_step_reauth(
        self,
        entry_data: dict[str, Any],
    ) -> ConfigFlowResult:
        """Renew only the explicit Tuya mobile app session."""
        self._reauth_entry = self._get_reauth_entry()
        self._pending_entry_data = dict(self._reauth_entry.data)
        region = str(self._pending_entry_data.get(CONF_REGION) or DEFAULT_REGION)
        saved_session = self._pending_entry_data.get(CONF_NATIVE_APP_SESSION) or {}
        device_fingerprint = (
            saved_session.get("device_fingerprint")
            if isinstance(saved_session, dict)
            else None
        )
        app_profile = str(self._pending_entry_data.get(CONF_APP_PROFILE) or DEFAULT_APP_PROFILE)
        if not await self._async_begin_native_authorization(
            region, app_profile, device_fingerprint=device_fingerprint
        ):
            return self.async_abort(reason="native_authorization_failed")
        return await self.async_step_native_authorize()

    async def _async_begin_native_authorization(
        self,
        region: str,
        app_profile: str,
        *,
        device_fingerprint: str | None = None,
    ) -> bool:
        device_fingerprint = device_fingerprint or generate_device_fingerprint()
        gateway = NativeAppGatewayClient(
            region=region,
            device_fingerprint=device_fingerprint,
            app_profile_id=app_profile,
        )
        self._native_gateway = gateway

        async def call(api: str, version: str, body: dict[str, Any]):
            return await self.hass.async_add_executor_job(
                gateway.call,
                api,
                version,
                body,
            )

        self._native_authorization = NativeQrAuthorization(
            call,
            device_fingerprint=device_fingerprint,
            qr_create_api=gateway.app_profile.qr_create_api,
            qr_finish_api=gateway.app_profile.qr_finish_api,
            qr_scheme=gateway.app_profile.qr_scheme,
        )
        try:
            self._native_qr_payload = await self._native_authorization.begin()
        except NativeAuthorizationError:
            self._native_authorization = None
            self._native_gateway = None
            return False
        return True

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> TuyaRecordingsOptionsFlow:
        return TuyaRecordingsOptionsFlow()


class TuyaRecordingsOptionsFlow(OptionsFlow):
    def __init__(self) -> None:
        self._pending_options: dict[str, Any] | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            errors = _validate_form_input(user_input)
            if errors:
                return self.async_show_form(
                    step_id="init",
                    data_schema=_options_schema(self.config_entry, user_input),
                    errors=errors,
                )
            old_path = _current_media_storage_path(self.config_entry)
            new_path = user_input[CONF_MEDIA_STORAGE_PATH]
            if new_path != old_path:
                self._pending_options = user_input
                return await self.async_step_storage_path_changed()
            return self.async_create_entry(title="", data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=_options_schema(self.config_entry),
        )

    async def async_step_storage_path_changed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._pending_options is None:
            return await self.async_step_init()
        if user_input is not None:
            return self.async_create_entry(title="", data=self._pending_options)

        return self.async_show_form(
            step_id="storage_path_changed",
            data_schema=vol.Schema({}),
            description_placeholders={
                "old_path": _current_media_storage_path(self.config_entry),
                "new_path": self._pending_options[CONF_MEDIA_STORAGE_PATH],
            },
        )


def _validate_media_storage_path(value: str) -> str:
    path = str(value or "").strip()
    if not path.startswith("/"):
        raise vol.Invalid("path_not_absolute")
    parts = PurePosixPath(path).parts
    if len(parts) < 3 or parts[1] != "media" or ".." in parts:
        raise vol.Invalid("path_not_allowed")
    return str(PurePosixPath(path))


def _validate_form_input(user_input: dict[str, Any]) -> dict[str, str]:
    if user_input.get(CONF_APP_PROFILE, DEFAULT_APP_PROFILE) not in APP_PROFILE_LABELS:
        return {CONF_APP_PROFILE: "invalid_app_profile"}
    if CONF_REGION in user_input and user_input[CONF_REGION] not in REGION_LABELS:
        return {CONF_REGION: "invalid_value"}
    if (
        CONF_MEDIA_VIEW_RECORDINGS_ORDER in user_input
        and user_input[CONF_MEDIA_VIEW_RECORDINGS_ORDER]
        not in MEDIA_VIEW_RECORDINGS_ORDER_OPTIONS
    ):
        return {CONF_MEDIA_VIEW_RECORDINGS_ORDER: "invalid_value"}
    if (
        CONF_MEDIA_SYNC_ENABLED in user_input
        and not isinstance(user_input[CONF_MEDIA_SYNC_ENABLED], bool)
    ):
        return {CONF_MEDIA_SYNC_ENABLED: "invalid_value"}
    for key, minimum, maximum in (
        (CONF_LOOKBACK_DAYS, 0, 31),
        (CONF_CATALOG_SYNC_MINUTES, 15, 1440),
        (CONF_MEDIA_SYNC_HOURS, 0, 744),
        (CONF_MEDIA_RETENTION_HOURS, 0, 8760),
        (CONF_ALERT_RESET_SECONDS, 5, 3600),
    ):
        if key not in user_input:
            continue
        value = user_input[key]
        if isinstance(value, bool):
            return {key: "invalid_value"}
        try:
            value = int(value)
        except (TypeError, ValueError):
            return {key: "invalid_value"}
        if not minimum <= value <= maximum:
            return {key: "invalid_value"}
        user_input[key] = value
    try:
        user_input[CONF_MEDIA_STORAGE_PATH] = _validate_media_storage_path(
            user_input.get(CONF_MEDIA_STORAGE_PATH, "")
        )
    except vol.Invalid as exc:
        return {CONF_MEDIA_STORAGE_PATH: str(exc)}
    return {}


def _current_media_storage_path(config_entry) -> str:
    return config_entry.options.get(
        CONF_MEDIA_STORAGE_PATH,
        config_entry.data.get(CONF_MEDIA_STORAGE_PATH, DEFAULT_MEDIA_STORAGE_PATH),
    )


def _options_schema(
    config_entry, user_input: dict[str, Any] | None = None
) -> vol.Schema:
    options = dict(config_entry.options)
    data = dict(config_entry.data)
    user_input = user_input or {}
    lookback_days = user_input.get(
        CONF_LOOKBACK_DAYS,
        options.get(
            CONF_LOOKBACK_DAYS, data.get(CONF_LOOKBACK_DAYS, DEFAULT_LOOKBACK_DAYS)
        ),
    )
    media_sync_enabled = user_input.get(
        CONF_MEDIA_SYNC_ENABLED,
        options.get(
            CONF_MEDIA_SYNC_ENABLED,
            data.get(CONF_MEDIA_SYNC_ENABLED, DEFAULT_MEDIA_SYNC_ENABLED),
        ),
    )
    media_sync_hours = user_input.get(
        CONF_MEDIA_SYNC_HOURS,
        options.get(
            CONF_MEDIA_SYNC_HOURS,
            data.get(CONF_MEDIA_SYNC_HOURS, DEFAULT_MEDIA_SYNC_HOURS),
        ),
    )
    media_storage_path = user_input.get(
        CONF_MEDIA_STORAGE_PATH,
        options.get(
            CONF_MEDIA_STORAGE_PATH,
            data.get(CONF_MEDIA_STORAGE_PATH, DEFAULT_MEDIA_STORAGE_PATH),
        ),
    )
    retention_hours = user_input.get(CONF_MEDIA_RETENTION_HOURS,
        options.get(CONF_MEDIA_RETENTION_HOURS, data.get(CONF_MEDIA_RETENTION_HOURS, media_sync_hours)))
    camera_order = user_input.get(CONF_CAMERA_ORDER,
        options.get(CONF_CAMERA_ORDER, data.get(CONF_CAMERA_ORDER, [])))
    camera_inventory = data.get(CONF_DEVICE_INVENTORY) or {}
    camera_choices = [{"value": dev_id, "label": str(name or dev_id)}
                      for dev_id, name in camera_inventory.items() if isinstance(dev_id, str) and dev_id]
    camera_choices.extend({"value": dev_id, "label": f"{dev_id} (not currently listed)"}
                          for dev_id in camera_order if dev_id not in camera_inventory)
    recordings_order = user_input.get(
        CONF_MEDIA_VIEW_RECORDINGS_ORDER,
        options.get(
            CONF_MEDIA_VIEW_RECORDINGS_ORDER,
            data.get(CONF_MEDIA_VIEW_RECORDINGS_ORDER, "Descending"),
        ),
    )
    alert_reset_seconds = user_input.get(
        CONF_ALERT_RESET_SECONDS,
        options.get(
            CONF_ALERT_RESET_SECONDS,
            data.get(CONF_ALERT_RESET_SECONDS, DEFAULT_ALERT_RESET_SECONDS),
        ),
    )
    catalog_sync_minutes = user_input.get(
        CONF_CATALOG_SYNC_MINUTES,
        options.get(
            CONF_CATALOG_SYNC_MINUTES,
            data.get(CONF_CATALOG_SYNC_MINUTES, DEFAULT_CATALOG_SYNC_MINUTES),
        ),
    )
    return vol.Schema(
        {
            vol.Required(
                CONF_CLOUD_ACTIVITY_PAUSED,
                default=user_input.get(CONF_CLOUD_ACTIVITY_PAUSED,
                    options.get(CONF_CLOUD_ACTIVITY_PAUSED, data.get(CONF_CLOUD_ACTIVITY_PAUSED, False))),
            ): selector.BooleanSelector(),
            vol.Required(
                CONF_LOOKBACK_DAYS, default=lookback_days
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=31,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_CATALOG_SYNC_MINUTES, default=catalog_sync_minutes
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=15,
                    max=1440,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MEDIA_VIEW_RECORDINGS_ORDER, default=recordings_order
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=MEDIA_VIEW_RECORDINGS_ORDER_OPTIONS
                )
            ),
            vol.Required(CONF_CAMERA_ORDER, default=camera_order): selector.SelectSelector(
                selector.SelectSelectorConfig(options=camera_choices, multiple=True, sort=False)
            ),
            vol.Required(
                CONF_MEDIA_SYNC_ENABLED, default=media_sync_enabled
            ): selector.BooleanSelector(),
            vol.Required(
                CONF_MEDIA_SYNC_HOURS, default=media_sync_hours
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=744,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MEDIA_STORAGE_PATH, default=media_storage_path
            ): selector.TextSelector(),
            vol.Required(CONF_MEDIA_RETENTION_HOURS, default=retention_hours): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=8760, step=1, mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(
                CONF_ALERT_RESET_SECONDS, default=alert_reset_seconds
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=5,
                    max=3600,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
        }
    )


def _user_schema(user_input: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_REGION, default=user_input.get(CONF_REGION, DEFAULT_REGION)
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(value=region, label=label)
                        for region, label in REGION_LABELS.items()
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_APP_PROFILE,
                default=user_input.get(CONF_APP_PROFILE, DEFAULT_APP_PROFILE),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(value=app, label=label)
                        for app, label in APP_PROFILE_LABELS.items()
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_MEDIA_STORAGE_PATH,
                default=user_input.get(CONF_MEDIA_STORAGE_PATH, DEFAULT_MEDIA_STORAGE_PATH),
            ): selector.TextSelector(),
            vol.Required(
                CONF_MEDIA_VIEW_RECORDINGS_ORDER,
                default=user_input.get(CONF_MEDIA_VIEW_RECORDINGS_ORDER, "Descending"),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(options=MEDIA_VIEW_RECORDINGS_ORDER_OPTIONS)
            ),
            vol.Required(
                CONF_MEDIA_SYNC_ENABLED,
                default=user_input.get(CONF_MEDIA_SYNC_ENABLED, DEFAULT_MEDIA_SYNC_ENABLED),
            ): selector.BooleanSelector(),
            vol.Required(
                CONF_MEDIA_SYNC_HOURS,
                default=user_input.get(CONF_MEDIA_SYNC_HOURS, DEFAULT_MEDIA_SYNC_HOURS),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=744, step=1, mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(
                CONF_ALERT_RESET_SECONDS,
                default=user_input.get(CONF_ALERT_RESET_SECONDS, DEFAULT_ALERT_RESET_SECONDS),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(min=5, max=3600, step=1, mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(CONF_MEDIA_RETENTION_HOURS, default=user_input.get(CONF_MEDIA_RETENTION_HOURS, DEFAULT_MEDIA_RETENTION_HOURS)): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=8760, step=1, mode=selector.NumberSelectorMode.BOX)
            ),
        }
    )

def _native_authorize_schema(payload: str) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional("qr_code"): selector.QrCodeSelector(
                selector.QrCodeSelectorConfig(
                    data=payload,
                    scale=5,
                    error_correction_level=selector.QrErrorCorrectionLevel.QUARTILE,
                )
            )
        }
    )
