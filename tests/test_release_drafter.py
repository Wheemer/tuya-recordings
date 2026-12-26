"""Keep draft entry templates compatible with Release Drafter v8."""

from pathlib import Path
import re

import yaml


def test_release_drafter_uses_namespaced_change_variables():
    root = Path(__file__).resolve().parents[1]
    config = yaml.safe_load((root / ".github/release-drafter.yml").read_text())
    template = config["change-template"]
    variables = set(re.findall(r"\$([A-Z_]+)", template))
    assert not variables & {"TITLE", "NUMBER", "AUTHOR", "BODY", "URL"}
    assert {"CHANGE_TITLE", "CHANGE_REFERENCE", "CHANGE_AUTHORS"} <= variables
