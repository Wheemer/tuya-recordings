"""Publishing is idempotent and never overwrites conflicting release assets."""

from unittest.mock import Mock
import json

import pytest

from tools import sign_release as signing


@pytest.mark.parametrize("conflict", [False, True])
def test_publish_skips_matching_assets_and_rejects_conflicts(monkeypatch, tmp_path, conflict):
    public = tmp_path / signing.PUBLIC_NAME
    public.write_bytes(b"public")
    signature = tmp_path / f"{signing.ARCHIVE_NAME}.minisig"
    signature.write_bytes(b"signature")
    context = {"repository": "Wheemer/tuya-recordings", "tag": "v0.4.20",
               "commit": "a" * 40, "digest": "b" * 64, "asset_id": 42}
    monkeypatch.setattr(signing, "read_context", lambda path: context)
    monkeypatch.setattr(signing, "release_metadata", lambda *args: context)
    monkeypatch.setattr(signing, "verify", lambda *args: None)
    assets = [{"name": path.name, "digest": "sha256:" + signing.digest_file(path)}
              for path in (public, signature)]
    if conflict:
        assets[0]["digest"] = "sha256:" + "0" * 64
    run = Mock(return_value=json.dumps({"assets": assets}).encode())
    monkeypatch.setattr(signing, "run", run)
    if conflict:
        with pytest.raises(ValueError, match="refusing to overwrite"):
            signing.publish(tmp_path / "context.json", public)
    else:
        signing.publish(tmp_path / "context.json", public)
    assert run.call_count == 1
    assert run.call_args.args[0][1] == "api"
