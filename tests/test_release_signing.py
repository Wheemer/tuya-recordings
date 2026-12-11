"""Real Minisign verification with disposable keys, never production secrets."""

import json
from pathlib import Path
import subprocess
from zipfile import ZipFile

import pytest
import yaml

from tools import sign_release as signing


def command(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, **kwargs).stdout


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    root = tmp_path_factory.mktemp("signing-test-keys")
    result = []
    for number in range(2):
        private, public = root / f"{number}.key", root / f"{number}.pub"
        password = root / f"{number}.password"
        password.write_bytes(b"test-only-password\n")
        password.chmod(0o600)
        command("minisign", "-G", "-s", str(private), "-p", str(public),
                input=b"test-only-password\ntest-only-password\n", timeout=60)
        private.chmod(0o600)
        result.append((private, public, password))
    return result


@pytest.fixture
def release(tmp_path, monkeypatch):
    repository = tmp_path / "repository"
    repository.mkdir()
    monkeypatch.chdir(repository)
    command("git", "init", "--initial-branch=main")
    files = {"manifest.json": b'{"version":"0.4.20"}', "__init__.py": b"# fixture\n",
             "frontend/panel.js": b"export default {};\n"}
    for relative, content in files.items():
        path = repository / signing.PREFIX / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    command("git", "add", "custom_components")
    command("git", "-c", "user.name=Test", "-c", "user.email=test@example.test",
            "commit", "-m", "fixture")
    command("git", "tag", "v0.4.20")
    command("git", "update-ref", "refs/remotes/origin/main", "HEAD")
    archive = tmp_path / signing.ARCHIVE_NAME
    with ZipFile(archive, "w") as output:
        for name, value in files.items():
            output.writestr(name, value)
    commit = command("git", "rev-parse", "HEAD", text=True).strip()
    context = {"repository": "Wheemer/tuya-recordings", "tag": "v0.4.20", "commit": commit,
               "digest": signing.digest_file(archive), "asset_id": 123, "archive": str(archive)}
    path = tmp_path / "signing-context.json"
    path.write_text(json.dumps(context))
    return path, context, files


def test_sign_verify_and_reject_tampered_archive_and_wrong_key(release, keys, tmp_path):
    path, context, _ = release
    private, public, password = keys[0]
    original = Path(context["archive"]).read_bytes()
    signing.sign(path, public, private, password)
    signing.verify(path, public)
    signature = path.parent / f"{signing.ARCHIVE_NAME}.minisig"
    assert signature.is_file()
    assert Path(context["archive"]).read_bytes() == original
    assert not list(path.parent.glob("minisign-private-*"))
    changed = tmp_path / "modified.zip"
    changed.write_bytes(original + b"changed")
    for archive, key in ((changed, public), (Path(context["archive"]), keys[1][1])):
        result = subprocess.run(["minisign", "-V", "-H", "-m", str(archive),
                                 "-x", str(signature), "-p", str(key)], capture_output=True)
        assert result.returncode != 0


def test_actions_secret_input_is_supported_without_retained_key(release, keys, monkeypatch):
    path, _, _ = release
    private, public, _ = keys[0]
    monkeypatch.setenv("MINISIGN_SECRET_KEY", private.read_text())
    monkeypatch.setenv("MINISIGN_PASSWORD", "test-only-password")
    signing.sign(path, public)
    assert not list(path.parent.glob("minisign-private-*"))
    signing.verify(path, public)


@pytest.mark.parametrize("change", ["extra", "missing", "modified", "duplicate"])
def test_archive_must_match_tag_even_if_digest_is_replaced(release, change):
    path, context, files = release
    archive = Path(context["archive"])
    values = dict(files)
    if change == "extra":
        values["../outside"] = b"unexpected"
    elif change == "missing":
        values.pop("__init__.py")
    elif change == "modified":
        values["__init__.py"] = b"changed code"
    with ZipFile(archive, "w") as output:
        for name, value in values.items():
            output.writestr(name, value)
        if change == "duplicate":
            with pytest.warns(UserWarning, match="Duplicate"):
                output.writestr("__init__.py", b"duplicate")
    context["digest"] = signing.digest_file(archive)
    with pytest.raises(ValueError, match="contents|differs"):
        signing.validate_archive(archive, context)


def test_rejects_hash_or_tag_changes_and_unreviewed_commit(release):
    _, context, _ = release
    archive = Path(context["archive"])
    with pytest.raises(ValueError, match="SHA-256"):
        signing.validate_archive(archive, {**context, "digest": "0" * 64})
    with pytest.raises(ValueError, match="trusted tag"):
        signing.validate_archive(archive, {**context, "commit": "0" * 40})
    command("git", "tag", "v0.4.21")
    with pytest.raises(ValueError, match="version"):
        signing.validate_archive(archive, {**context, "tag": "v0.4.21"})
    command("git", "-c", "user.name=Test", "-c", "user.email=test@example.test",
            "commit", "--allow-empty", "-m", "unreviewed")
    command("git", "tag", "v0.4.22")
    with pytest.raises(subprocess.CalledProcessError):
        signing.release_commit("v0.4.22")
    with pytest.raises(ValueError, match="tag"):
        signing.release_commit("--help")


def test_credentials_are_private_and_wrong_password_leaves_no_signature(release, keys, tmp_path):
    path, _, _ = release
    private, public, password = keys[0]
    unsafe = tmp_path / "unsafe.key"
    unsafe.write_bytes(private.read_bytes())
    unsafe.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        signing.sign(path, public, unsafe, password)
    wrong = tmp_path / "wrong.password"
    wrong.write_bytes(b"wrong\n")
    wrong.chmod(0o600)
    with pytest.raises(RuntimeError, match="sensitive output suppressed"):
        signing.sign(path, public, private, wrong)
    assert not list(path.parent.glob("minisign-private-*"))
    assert not (path.parent / f"{signing.ARCHIVE_NAME}.minisig").exists()


def test_publish_revalidates_asset_identity_before_upload(release, monkeypatch):
    path, context, _ = release
    monkeypatch.setattr(signing, "release_metadata", lambda *args: {**context, "asset_id": 999})
    with pytest.raises(ValueError, match="changed"):
        signing.publish(path, Path("unused-public-key"))


def test_workflow_is_release_only_and_manual_runs_cannot_publish():
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load((root / ".github/workflows/sign-release.yml").read_text(), Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"release", "workflow_dispatch"}
    job = workflow["jobs"]["sign"]
    assert job["environment"] == "release-signing"
    assert job["permissions"] == {"contents": "write"}
    assert "env" not in job
    steps = job["steps"]
    assert steps[0]["with"]["persist-credentials"] == "false"
    signing_step = next(step for step in steps if step.get("name") == "Sign and verify")
    assert set(signing_step["env"]) == {"MINISIGN_SECRET_KEY", "MINISIGN_PASSWORD"}
    upload = next(step for step in steps if step.get("name") == "Attach signature and public key")
    assert upload["if"] == "inputs.publish_signature"
    assert workflow["on"]["workflow_dispatch"]["inputs"]["publish_signature"]["default"] == "false"
    assert "github.ref == 'refs/heads/main'" in job["if"]
    dispatcher = workflow["jobs"]["dispatch"]
    assert dispatcher["permissions"] == {"actions": "write"}
    assert "environment" not in dispatcher
    assert "--ref main" in dispatcher["steps"][0]["run"]
    assert not (root / ".github/workflows/attest-release.yml").exists()
