"""Sign and verify a tag-matching HACS archive without an external signer."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from zipfile import ZipFile

ARCHIVE_NAME = "tuya_recordings.zip"
PUBLIC_NAME = "tuya-recordings.minisign.pub"
PREFIX = "custom_components/tuya_recordings/"


def run(args, **kwargs):
    environment = dict(os.environ)
    environment.pop("MINISIGN_SECRET_KEY", None)
    environment.pop("MINISIGN_PASSWORD", None)
    kwargs.setdefault("env", environment)
    return subprocess.run(args, check=True, capture_output=True, **kwargs).stdout


def digest_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def release_commit(tag):
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9]+)?", tag):
        raise ValueError("Invalid release tag")
    commit = run(["git", "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"], text=True).strip()
    run(["git", "merge-base", "--is-ancestor", commit, "origin/main"])
    return commit


def release_metadata(repository, tag):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Invalid repository")
    commit = release_commit(tag)
    release = json.loads(run(["gh", "api", f"repos/{repository}/releases/tags/{tag}"]))
    if release["draft"] or release["tag_name"] != tag:
        raise ValueError("Release is not published under the requested tag")
    assets = [asset for asset in release["assets"] if asset["name"] == ARCHIVE_NAME]
    if len(assets) != 1 or assets[0]["state"] != "uploaded":
        raise ValueError("Release must have exactly one uploaded HACS archive")
    asset = assets[0]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", asset.get("digest") or ""):
        raise ValueError("Release archive has no GitHub SHA-256 digest")
    return {"repository": repository, "tag": tag, "commit": commit,
            "digest": asset["digest"].split(":")[1], "asset_id": asset["id"]}


def validate_archive(path, context):
    if digest_file(path) != context["digest"]:
        raise ValueError("Archive does not match the release SHA-256 digest")
    commit = context["commit"]
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or release_commit(context["tag"]) != commit:
        raise ValueError("Release commit does not match its trusted tag")
    tree = run(["git", "ls-tree", "-rz", "--full-tree", commit, "--", PREFIX.rstrip("/")])
    expected = {}
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, kind, blob = metadata.split()
        name = name.decode()
        if mode not in {b"100644", b"100755"} or kind != b"blob":
            raise ValueError("Unsupported entry in release source tree")
        relative = name.removeprefix(PREFIX)
        if "__pycache__" in Path(relative).parts or relative.endswith(".pyc"):
            continue
        expected[relative] = blob.decode()
    with ZipFile(path) as archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        if (not expected or len(names) != len(set(names)) or set(names) != set(expected)
                or len(entries) > 1000 or sum(entry.file_size for entry in entries) > 64 * 1024 * 1024):
            raise ValueError("Archive contents do not match the release source tree")
        for entry in entries:
            if stat.S_ISLNK(entry.external_attr >> 16):
                raise ValueError("Archive contains a symbolic link")
            if archive.read(entry) != run(["git", "cat-file", "blob", expected[entry.filename]]):
                raise ValueError(f"Archive file differs from tagged source: {entry.filename}")
        if json.loads(archive.read("manifest.json"))["version"] != context["tag"].removeprefix("v"):
            raise ValueError("Archive version does not match the release tag")


def prepare(repository, tag, directory, archive=None):
    context = release_metadata(repository, tag)
    directory.mkdir(parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("Signing output directory must not be a symbolic link")
    if archive is None:
        run(["gh", "release", "download", tag, "--repo", repository,
             "--pattern", ARCHIVE_NAME, "--dir", str(directory)])
        archive = directory / ARCHIVE_NAME
    context["archive"] = str(archive.resolve())
    validate_archive(archive, context)
    context_path = directory / "signing-context.json"
    context_path.write_text(json.dumps(context, indent=2) + "\n")
    print(f"Validated {tag} archive against GitHub digest and tagged source")
    return context_path


def read_context(path):
    context = json.loads(path.read_text())
    validate_archive(Path(context["archive"]), context)
    return context


def verify(context_path, public_key):
    context = read_context(context_path)
    signature = context_path.parent / f"{ARCHIVE_NAME}.minisig"
    run(["minisign", "-V", "-H", "-m", context["archive"],
         "-p", str(public_key), "-x", str(signature)])
    print(f"Verified {context['tag']} SHA-256 {context['digest']}")


def read_private(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_uid != os.geteuid()):
        raise ValueError("Signing credentials must be private regular files owned by the signer")
    return path.read_bytes()


def sign(context_path, public_key, secret_key=None, password_file=None):
    context = read_context(context_path)
    signature = context_path.parent / f"{ARCHIVE_NAME}.minisig"
    if signature.exists() or signature.is_symlink():
        verify(context_path, public_key)
        return
    if secret_key is not None:
        key = read_private(secret_key)
    else:
        key = os.environ.get("MINISIGN_SECRET_KEY", "").encode()
    password = read_private(password_file).strip() if password_file else os.environ.get("MINISIGN_PASSWORD", "").encode()
    if not key or not password:
        raise ValueError("Encrypted signing key and password are required")
    try:
        encrypted = base64.b64decode(key.splitlines()[1], validate=True)[2:4] == b"Sc"
    except (ValueError, IndexError):
        encrypted = False
    if not encrypted:
        raise ValueError("Signing key must be password-encrypted")
    with tempfile.TemporaryDirectory(prefix="minisign-private-", dir=context_path.parent) as temporary:
        private = Path(temporary) / "key"
        fd = os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(key.rstrip() + b"\n")
        staged = Path(temporary) / "signature"
        comment = f"Tuya Recordings {context['tag']} commit={context['commit']} sha256={context['digest']}"
        try:
            run(["minisign", "-S", "-s", str(private), "-m", context["archive"],
                 "-x", str(staged), "-t", comment], input=password + b"\n", timeout=60)
            run(["minisign", "-V", "-H", "-m", context["archive"],
                 "-p", str(public_key), "-x", str(staged)])
        except subprocess.CalledProcessError:
            raise RuntimeError("Minisign signing or verification failed; sensitive output suppressed") from None
        staged.chmod(0o644)
        staged.replace(signature)
    shutil.copyfile(public_key, context_path.parent / PUBLIC_NAME)
    verify(context_path, public_key)


def publish(context_path, public_key):
    context = read_context(context_path)
    current = release_metadata(context["repository"], context["tag"])
    if any(current[field] != context[field] for field in ("commit", "digest", "asset_id")):
        raise ValueError("Release archive changed since validation")
    verify(context_path, public_key)
    public_copy = context_path.parent / PUBLIC_NAME
    if public_copy.read_bytes() != public_key.read_bytes():
        raise ValueError("Output public key differs from the trusted key")
    release = json.loads(run(["gh", "api",
        f"repos/{context['repository']}/releases/tags/{context['tag']}"]))
    existing = {asset["name"]: asset for asset in release["assets"]}
    missing = []
    for path in (context_path.parent / f"{ARCHIVE_NAME}.minisig", public_copy):
        if path.name in existing:
            if existing[path.name].get("digest") != "sha256:" + digest_file(path):
                raise ValueError("Existing signature asset differs; refusing to overwrite")
        else:
            missing.append(str(path))
    if missing:
        run(["gh", "release", "upload", context["tag"], "--repo", context["repository"], *missing])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--repo", default="Wheemer/tuya-recordings")
    prepare_parser.add_argument("--tag", required=True)
    prepare_parser.add_argument("--directory", type=Path, required=True)
    prepare_parser.add_argument("--archive", type=Path)
    for name in ("sign", "verify", "publish"):
        command = commands.add_parser(name)
        command.add_argument("--context", type=Path, required=True)
        command.add_argument("--public-key", type=Path, required=True)
        if name == "sign":
            command.add_argument("--secret-key", type=Path)
            command.add_argument("--password-file", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.repo, args.tag, args.directory, args.archive)
    elif args.command == "sign":
        sign(args.context, args.public_key, args.secret_key, args.password_file)
    elif args.command == "verify":
        verify(args.context, args.public_key)
    else:
        publish(args.context, args.public_key)


if __name__ == "__main__":
    main()
