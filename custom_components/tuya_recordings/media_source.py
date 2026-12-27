from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlparse

from homeassistant.components.media_player import MediaClass, MediaType
from homeassistant.components.media_source import BrowseMediaSource, MediaSource, MediaSourceItem, PlayMedia
from homeassistant.components.media_source.error import Unresolvable
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN, NAME


async def async_get_media_source(hass: HomeAssistant) -> MediaSource:
    return TuyaRecordingsMediaSource(hass)


def build_identifier(params: dict[str, str] | None = None) -> str:
    if params is None:
        return DOMAIN
    return f"{DOMAIN}/?{urlencode(params)}"


def parse_identifier(identifier: str) -> dict[str, str]:
    return dict(parse_qsl(urlparse(identifier).query, keep_blank_values=True))


class TuyaRecordingsMediaSource(MediaSource):
    name = NAME

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        identifier = item.identifier or ""
        query = parse_identifier(identifier)
        entry_id = query.get("entry_id")
        entries = self._clients()
        if not identifier and len(entries) > 1:
            return self._root([self._directory(build_identifier({"entry_id": key}),
                getattr(value.get("entry"), "title", None) or f"Account {number}")
                for number, (key, value) in enumerate(entries.items(), 1)], {})
        client = self._client(entry_id) if entries else None
        index = await self._async_load_index(entry_id)
        cameras = index.get("cameras", [])

        if not query.get("dev_id"):
            children = []
            if client is not None:
                for camera in cameras:
                    if not camera.get("devId"):
                        continue
                    has_visible = await self.hass.async_add_executor_job(self._camera_has_visible_clips, client, camera)
                    if has_visible:
                        children.append(
                            self._directory(
                                build_identifier({"dev_id": camera["devId"], **({"entry_id": entry_id} if entry_id else {})}),
                                camera.get("name") or camera["devId"],
                            )
                        )
            return self._root(children, index)

        dev_id = query.get("dev_id", "")
        clip_date = query.get("date")
        start = query.get("start")
        end = query.get("end")

        if dev_id and not clip_date and not start and not end:
            camera = self._find_camera(cameras, dev_id)
            if camera is None:
                raise Unresolvable(f"Unknown camera: {dev_id}")
            if client is None:
                raise Unresolvable(f"{NAME} is not configured.")
            visible_clips = await self.hass.async_add_executor_job(self._visible_clips, client, camera)
            dates = sorted({clip.get("date") for clip in visible_clips if clip.get("date")}, reverse=True)
            status = camera.get("bridgeStatus") or {}
            children = [
                self._directory(build_identifier({"dev_id": dev_id, "date": date_value, **({"entry_id": entry_id} if entry_id else {})}), date_value)
                for date_value in dates
            ]
            if not children:
                message = status.get("error") or "No Tuya recordings found yet."
                children = [self._directory(build_identifier({"dev_id": dev_id, "empty": "1"}), message, can_expand=False)]
            return self._directory_node(
                identifier=identifier,
                title=camera.get("name") or dev_id,
                children=children,
            )

        if dev_id and clip_date and not start and not end:
            camera = self._find_camera(cameras, dev_id)
            if camera is None:
                raise Unresolvable(f"Unknown camera: {dev_id}")
            if client is None:
                raise Unresolvable(f"{NAME} is not configured.")
            candidates = {**camera, "clips": [clip for clip in camera.get("clips", [])
                                               if clip.get("date") == clip_date]}
            clips = await self.hass.async_add_executor_job(self._visible_clips, client, candidates)
            thumbnails = await self.hass.async_add_executor_job(self._cached_thumbnails, client, dev_id, clips)
            use_12h = await self._async_use_12h_time()
            clips.sort(
                key=lambda clip: int(clip.get("start") or 0),
                reverse=client.media_view_recordings_order != "Ascending",
            )
            children = [
                self._clip_node(
                    client=client,
                    clip=clip,
                    dev_id=dev_id,
                    clip_date=clip_date,
                    start=int(clip.get("start") or 0),
                    end=int(clip.get("end") or 0),
                    title=self._clip_title(
                        int(clip.get("start") or 0),
                        int(clip.get("end") or 0),
                        use_12h=use_12h,
                    ),
                    thumbnail_cached=(int(clip.get("start") or 0), int(clip.get("end") or 0)) in thumbnails,
                )
                for clip in clips
            ]
            return self._directory_node(identifier=identifier, title=clip_date, children=children)

        if dev_id and start and end:
            try:
                start_int, end_int = int(start), int(end)
            except ValueError as exc:
                raise Unresolvable("Invalid Tuya recording clip identifier") from exc
            camera = self._find_camera(cameras, dev_id)
            if client is None or camera is None:
                raise Unresolvable("Unknown Tuya recording camera")
            candidates = {**camera, "clips": [clip for clip in camera.get("clips", [])
                if int(clip.get("start") or 0) == start_int
                and int(clip.get("end") or 0) == end_int
                and (not clip_date or clip.get("date") == clip_date)]}
            visible = await self.hass.async_add_executor_job(self._visible_clips, client, candidates)
            clip = next((clip for clip in visible if int(clip["start"]) == start_int
                         and int(clip["end"]) == end_int), None)
            if clip is None:
                raise Unresolvable("Tuya recording is not cached")
            use_12h = await self._async_use_12h_time()
            thumbnails = await self.hass.async_add_executor_job(self._cached_thumbnails, client, dev_id, [clip])
            return self._clip_node(
                client=client, clip=clip, dev_id=dev_id, clip_date=str(clip.get("date") or ""),
                start=start_int, end=end_int,
                title=self._clip_title(start_int, end_int, use_12h=use_12h),
                thumbnail_cached=(start_int, end_int) in thumbnails,
            )

        if query.get("empty"):
            return self._directory_node(identifier=identifier, title="No clips", children=[])

        raise Unresolvable(f"Unknown Tuya Recordings media identifier: {identifier}")

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        query = parse_identifier(item.identifier or "")
        dev_id = query.get("dev_id", "")
        try:
            start = int(query.get("start") or "")
            end = int(query.get("end") or "")
        except ValueError as exc:
            raise Unresolvable("Invalid Tuya recording clip identifier") from exc
        if not dev_id or not start or not end:
            raise Unresolvable("Invalid Tuya recording clip identifier")

        client = self._client(query.get("entry_id"))
        try:
            url = await self.hass.async_add_executor_job(
                self._resolve_clip_playback_url,
                client,
                dev_id,
                start,
                end,
            )
        except RuntimeError as exc:
            raise Unresolvable(str(exc)) from exc
        return PlayMedia(url, "video/mp4")

    async def _async_load_index(self, entry_id=None) -> dict[str, Any]:
        entries = self.hass.data.get(DOMAIN, {})
        for key, entry_data in entries.items():
            if entry_id and key != entry_id:
                continue
            if isinstance(entry_data, dict) and (client := entry_data.get("client")):
                return await self.hass.async_add_executor_job(client.cached_camera_index)
        return {"warning": f"{NAME} is not configured.", "cameras": []}

    def _clients(self):
        return {key: value for key, value in getattr(self.hass, "data", {}).get(DOMAIN, {}).items()
                if isinstance(value, dict) and value.get("client") is not None}

    def _client(self, entry_id=None) -> Any:
        entries = self._clients()
        if entry_id in entries:
            return entries[entry_id]["client"]
        if not entry_id and len(entries) == 1:
            return next(iter(entries.values()))["client"]
        raise Unresolvable(f"{NAME} is not configured.")

    async def _async_use_12h_time(self) -> bool:
        return await self.hass.async_add_executor_job(self._use_12h_time)

    def _use_12h_time(self) -> bool:
        # Media Source does not supply a request user's frontend preferences.
        # Use the server locale, never another user's private storage record.
        return self._language_uses_12h_time(getattr(self.hass.config, "language", None))

    def _storage_path(self) -> Path | None:
        try:
            return Path(self.hass.config.path(".storage"))
        except (AttributeError, TypeError):
            return None

    @staticmethod
    def _language_uses_12h_time(language: str | None) -> bool:
        if not language:
            return False
        normalized = language.replace("_", "-").lower()
        if normalized in {"en-gb", "en-ie", "en-au", "en-nz", "en-za"}:
            return False
        if normalized == "en" or normalized.startswith(("en-us", "en-ca")):
            return True
        return False

    def _clip_title(self, start: int, end: int, *, use_12h: bool) -> str:
        time_zone = dt_util.get_default_time_zone()
        start_dt = datetime.fromtimestamp(start, tz=time_zone)
        end_dt = datetime.fromtimestamp(end, tz=time_zone)
        return f"{self._format_time(start_dt, use_12h)} - {self._format_time(end_dt, use_12h)}"

    @staticmethod
    def _format_time(value: datetime, use_12h: bool) -> str:
        if not use_12h:
            return value.strftime("%H:%M:%S")
        return value.strftime("%I:%M:%S %p").lstrip("0")

    @staticmethod
    def _find_camera(cameras: list[dict[str, Any]], dev_id: str) -> dict[str, Any] | None:
        return next((camera for camera in cameras if camera.get("devId") == dev_id), None)

    def _account_id(self, client: Any) -> str | None:
        return next((key for key, value in self._clients().items() if value["client"] is client), None)

    def _cached_clip_playback_url(self, client: Any, dev_id: str, start: int, end: int) -> str | None:
        path = client.clip_path(dev_id, start, end)
        if not self._clip_ready(client, dev_id, start, end, path):
            return None
        account = self._account_id(client)
        query = urlencode({"transport": "file", **({"entry_id": account} if account else {})})
        return f"/api/{DOMAIN}/play/{quote(dev_id, safe='')}/{start}/{end}?{query}"

    def _require_cached_clip_playback_url(self, client: Any, dev_id: str, start: int, end: int) -> str:
        cached = self._cached_clip_playback_url(client, dev_id, start, end)
        if cached:
            return cached
        path = client.clip_path(dev_id, start, end)
        if self._path_ready(path):
            raise RuntimeError("Cached Tuya recording is not browser-ready yet.")
        raise RuntimeError("Tuya recording is not cached yet.")

    def _resolve_clip_playback_url(self, client: Any, dev_id: str, start: int, end: int) -> str:
        return self._require_cached_clip_playback_url(client, dev_id, start, end)

    def _visible_clips(self, client: Any, camera: dict[str, Any]) -> list[dict[str, Any]]:
        return list(self._iter_visible_clips(client, camera))

    def _iter_visible_clips(self, client: Any, camera: dict[str, Any]):
        dev_id = str(camera.get("devId") or "")
        if not dev_id:
            return
        for clip in camera.get("clips", []):
            start = int(clip.get("start") or 0)
            end = int(clip.get("end") or 0)
            if not start or not end:
                continue
            clip_cached = self._clip_ready(client, dev_id, start, end, client.clip_path(dev_id, start, end))
            if not clip_cached:
                continue
            yield clip

    def _camera_has_visible_clips(self, client: Any, camera: dict[str, Any]) -> bool:
        return next(self._iter_visible_clips(client, camera), None) is not None

    @staticmethod
    def _path_ready(path: Path) -> bool:
        try:
            return path.exists() and path.stat().st_size > 0
        except OSError:
            return False

    @staticmethod
    def _clip_ready(client: Any, dev_id: str, start: int, end: int, path: Path) -> bool:
        ready = getattr(client, "clip_ready", None)
        if callable(ready):
            return bool(ready(dev_id, start, end))
        cached = getattr(client, "clip_cached", None)
        if callable(cached):
            return bool(cached(dev_id, start, end))
        return TuyaRecordingsMediaSource._path_ready(path)

    @staticmethod
    def _thumbnail_url_for_clip(dev_id: str, start: int, end: int) -> str:
        return f"/api/{DOMAIN}/thumb/{quote(dev_id)}/{start}/{end}"

    def _cached_thumbnails(self, client: Any, dev_id: str,
                           clips: list[dict[str, Any]]) -> set[tuple[int, int]]:
        """Batch filesystem checks in the browse executor job."""
        return {
            (start, end) for clip in clips
            if (start := int(clip.get("start") or 0)) > 0
            and (end := int(clip.get("end") or 0)) > start
            and self._path_ready(client.thumbnail_path(dev_id, start, end))
        }

    def _thumbnail_url(self, client: Any, clip: dict[str, Any], dev_id: str,
                       start: int, end: int, *, cached: bool = False) -> str | None:
        if cached:
            path = self._thumbnail_url_for_clip(dev_id, start, end)
            account = self._account_id(client)
            return f"{path}?{urlencode({'entry_id': account})}" if account else path
        if getattr(client, "cloud_activity_paused", False):
            return None

        live_thumbnail = str(clip.get("thumbnail") or "").strip()
        if not live_thumbnail and isinstance(raw := clip.get("raw"), dict):
            live_thumbnail = self._raw_thumbnail_url(raw)
        if live_thumbnail:
            return self._absolute_url(client, live_thumbnail)
        return None

    @staticmethod
    def _raw_thumbnail_url(raw: dict[str, Any]) -> str:
        preferred = (
            "thumbnail",
            "thumbnailUrl",
            "thumb",
            "thumbUrl",
            "snapshot",
            "snapshotUrl",
            "cover",
            "coverUrl",
            "poster",
            "posterUrl",
            "preview",
            "previewUrl",
            "image",
            "imageUrl",
            "pic",
            "picUrl",
        )
        for key in preferred:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for key, value in raw.items():
            text = str(key).lower()
            if any(fragment in text for fragment in ("thumb", "snapshot", "cover", "poster", "preview", "image", "pic")):
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    @staticmethod
    def _absolute_url(client: Any, url: str) -> str:
        if url.startswith(("http://", "https://", "/media/")):
            return url
        return url

    def _clip_node(self, client: Any, clip: dict[str, Any], dev_id: str, clip_date: str,
                   start: int, end: int, title: str, *, thumbnail_cached: bool = False) -> BrowseMediaSource:
        account = self._account_id(client)
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=build_identifier(
                {
                    "dev_id": dev_id,
                    "date": clip_date,
                    "start": str(start),
                    "end": str(end),
                    **({"entry_id": account} if account and len(self._clients()) > 1 else {}),
                }
            ),
            media_class=MediaClass.VIDEO,
            media_content_type="video/mp4",
            title=title,
            can_play=True,
            can_expand=False,
            children=[],
            thumbnail=self._thumbnail_url(client, clip, dev_id, start, end, cached=thumbnail_cached),
        )

    def _root(self, children: list[BrowseMediaSource], index: dict[str, Any]) -> BrowseMediaSource:
        if not children and index.get("warning"):
            children = [self._directory(build_identifier({"warning": "1"}), index["warning"], can_expand=False)]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=None,
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.VIDEO,
            title=self.name,
            can_play=False,
            can_expand=True,
            children=children,
        )

    def _directory(self, identifier: str, title: str, can_expand: bool = True) -> BrowseMediaSource:
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=identifier,
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.VIDEO,
            title=title,
            can_play=False,
            can_expand=can_expand,
            children=[],
        )

    def _directory_node(
        self,
        identifier: str,
        title: str,
        children: list[BrowseMediaSource],
    ) -> BrowseMediaSource:
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=identifier,
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.VIDEO,
            title=title,
            can_play=False,
            can_expand=True,
            children=children,
        )


def _safe_segment(value: str) -> str:
    return "".join(character if character.isalnum() or character in {"-", "_"} else "_" for character in value)
