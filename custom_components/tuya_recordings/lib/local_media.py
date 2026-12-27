"""Durable local deletion intent and wall-clock retention; no camera access."""

import json
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import stat
import threading
from .media import CachedClipKey, parse_cached_media_name, safe_segment


def local_clip_key(dev_id: str, start: int, end: int) -> CachedClipKey:
    if (not isinstance(dev_id, str) or not dev_id or safe_segment(dev_id) != dev_id
            or type(start) is not int or type(end) is not int or start <= 0 or end <= start):
        raise ValueError("Invalid local recording identifier")
    return CachedClipKey(dev_id, start, end)


class LocalMediaState:
    def __init__(self, root: Path, state_path: Path):
        self.root = root
        self.legacy_path = state_path if state_path.suffix == ".json" else None
        self.state_path = state_path.with_suffix(".sqlite3")
        self.lock = threading.RLock()
        self.known: set[CachedClipKey] = set()
        self.deleted: set[CachedClipKey] = set()
        self.loaded = False
        self._persisted: dict[CachedClipKey, int] = {}
        self._scan_file_sizes: dict[bool, dict[Path, int]] = {}
        self.storage_stats: dict[str, int] | None = None

    def _connection(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        if self.state_path.is_symlink():
            raise RuntimeError("Cannot safely read local recording deletion history")
        try:
            descriptor = os.open(self.state_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        return sqlite3.connect(self.state_path, timeout=5)

    def _load(self):
        if self.loaded:
            return
        try:
            with closing(self._connection()) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS metadata (version INTEGER NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS clips (device TEXT NOT NULL, start INTEGER NOT NULL, "
                           "end INTEGER NOT NULL, deleted INTEGER NOT NULL CHECK(deleted IN (0,1)), "
                           "PRIMARY KEY(device,start,end))")
                version = db.execute("SELECT version FROM metadata").fetchone()
                if version is None:
                    known, deleted = set(), set()
                    if self.legacy_path is not None and self.legacy_path.exists():
                        data = json.loads(self.legacy_path.read_text(encoding="utf-8"))
                        if data.get("version") != 1:
                            raise ValueError("Unknown local media state version")
                        known = {local_clip_key(*row) for row in data["known"]}
                        deleted = {local_clip_key(*row) for row in data["deleted"]}
                    db.executemany("INSERT OR REPLACE INTO clips VALUES (?,?,?,?)", [
                        (key.dev_id, key.start, key.end, int(key in deleted)) for key in known | deleted])
                    db.execute("INSERT INTO metadata VALUES (1)")
                elif version != (1,):
                    raise ValueError("Unknown local media state version")
                persisted = {local_clip_key(dev, start, end): deleted
                             for dev, start, end, deleted in db.execute("SELECT * FROM clips")}
            self._persisted = persisted
            self.known = {key for key, deleted in persisted.items() if not deleted}
            self.deleted = {key for key, deleted in persisted.items() if deleted}
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            raise RuntimeError("Cannot safely read local recording deletion history") from error
        self.loaded = True

    def _save(self):
        current = {key: int(key in self.deleted) for key in self.known | self.deleted}
        try:
            with closing(self._connection()) as db, db:
                db.executemany("DELETE FROM clips WHERE device=? AND start=? AND end=?", [
                    (key.dev_id, key.start, key.end) for key in self._persisted.keys() - current.keys()])
                db.executemany("INSERT OR REPLACE INTO clips VALUES (?,?,?,?)", [
                    (key.dev_id, key.start, key.end, value) for key, value in current.items()
                    if self._persisted.get(key) != value])
        except (sqlite3.Error, OSError):
            self.loaded = False
            raise
        self._persisted = current

    def path(self, key: CachedClipKey, thumbnail=False):
        folder = self.root / ("thumbs" if thumbnail else "videos")
        path = folder / f"{key.dev_id}_{key.start}_{key.end}{'.jpg' if thumbnail else '.mp4'}"
        if folder.resolve().parent != self.root.resolve() or path.is_symlink():
            raise ValueError("Local recording path leaves the configured storage folder")
        return path

    def is_deleted(self, key):
        with self.lock:
            self._load()
            if key in self.known and not self.path(key).exists():
                if not (self.root / "videos").is_dir():
                    raise RuntimeError("Local media storage is unavailable; deletion history is unchanged")
                present = {item for _, item in self._scan_folder(False)}
                missing = self.known - present
                self.deleted.update(missing)
                self.known.difference_update(missing)
                self._save()
            return key in self.deleted

    def remember(self, key):
        with self.lock:
            self._load()
            if key not in self.known and key not in self.deleted and self.path(key).is_file():
                with closing(self._connection()) as db, db:
                    db.execute("INSERT OR REPLACE INTO clips VALUES (?,?,?,0)",
                               (key.dev_id, key.start, key.end))
                self.known.add(key)
                self._persisted[key] = 0

    def delete(self, key, *, remember=True, thumbnails=True):
        with self.lock:
            self._load()
            paths = [self.path(key)] + ([self.path(key, True)] if thumbnails else [])
            # Persist intent before deleting anything, including across a crash.
            if remember:
                self.deleted.add(key)
            self.known.discard(key)
            self._save()
            count = 0
            for path in paths:
                if path.exists():
                    path.unlink()
                    count += 1
            return count

    def mark_deleted(self, keys):
        """Commit bulk deletion intent once before unlinking any files."""
        with self.lock:
            self._load()
            keys = set(keys)
            for key in keys:
                self.path(key)
            if keys:
                self.deleted.update(keys)
                self.known.difference_update(keys)
                self._save()

    def restore(self, dev_id=None, start=None, end=None):
        with self.lock:
            self._load()
            exact = local_clip_key(dev_id, start, end) if start is not None or end is not None else None
            selected = {key for key in self.deleted if (dev_id is None or key.dev_id == dev_id)
                        and (exact is None or key == exact)}
            self.deleted.difference_update(selected)
            self._save()
            return len(selected)

    def _scan_folder(self, thumbnail):
        folder = self.root / ("thumbs" if thumbnail else "videos")
        if folder.resolve().parent != self.root.resolve():
            raise ValueError("Local media folder leaves the configured storage folder")
        suffix = ".jpg" if thumbnail else ".mp4"
        result = []
        sizes = {}
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not entry.name.endswith(suffix):
                        continue
                    key = parse_cached_media_name(entry.name, suffix)
                    if entry.is_symlink():
                        if key in self.known:
                            raise ValueError("Local recording path leaves the configured storage folder")
                        continue
                    # Use stat rather than is_file: I/O errors must not turn an
                    # incomplete snapshot into durable manual-deletion intent.
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    path = Path(entry.path)
                    if info.st_size > 0:
                        sizes[path] = info.st_size
                    if key is None:
                        continue
                    try:
                        local_clip_key(key.dev_id, key.start, key.end)
                    except ValueError:
                        continue
                    result.append((path, key))
        except FileNotFoundError:
            if folder.exists() or (not thumbnail and self.known):
                raise
            # Optional folders need not exist before the first cached clip.
            self._scan_file_sizes[thumbnail] = {}
            return []
        self._scan_file_sizes[thumbnail] = sizes
        return result

    def maintain(self, cutoff, owned_devices, protected, logger):
        with self.lock:
            self._load()
            if self.known and not (self.root / "videos").is_dir():
                return {"storage_unavailable": True, "deleted_videos": 0, "deleted_thumbnails": 0}
            snapshots = {thumbnail: self._scan_folder(thumbnail) for thumbnail in (False, True)}
            sizes = {thumbnail: dict(self._scan_file_sizes[thumbnail]) for thumbnail in (False, True)}
            missing = self.known - {key for _, key in snapshots[False]}
            self.deleted.update(missing)
            self.known.difference_update(missing)
            changed = bool(missing)
            result = {"deleted_videos": 0, "deleted_thumbnails": 0, "retention_deferred": 0}
            expired = []
            for thumbnail, suffix, field in ((False, ".mp4", "deleted_videos"), (True, ".jpg", "deleted_thumbnails")):
                for path, key in snapshots[thumbnail]:
                    if owned_devices is not None and key.dev_id not in owned_devices and key not in self.known:
                        continue
                    if cutoff is not None and key.end < cutoff:
                        if key in protected:
                            result["retention_deferred"] += 1
                            continue
                        # Retention is not manual deletion: raising retention
                        # later may legitimately make this clip eligible again.
                        self.known.discard(key)
                        expired.append((path, field))
                    elif not thumbnail and key not in self.known and key not in self.deleted:
                        self.known.add(key)
                        changed = True
            if changed or expired:
                self._save()
            for path, field in expired:
                try:
                    path.unlink()
                    result[field] += 1
                    sizes[field == "deleted_thumbnails"].pop(path, None)
                except OSError as error:
                    logger.warning("Could not expire local recording %s: %s", path.name, error)
            # Publish only a complete successful pass, reusing its existing
            # stats and subtracting only retention unlinks that succeeded.
            video_bytes, thumbnail_bytes = sum(sizes[False].values()), sum(sizes[True].values())
            self.storage_stats = {
                "video_files": len(sizes[False]), "thumbnail_files": len(sizes[True]),
                "video_bytes": video_bytes, "thumbnail_bytes": thumbnail_bytes,
                "total_bytes": video_bytes + thumbnail_bytes,
            }
            return result
