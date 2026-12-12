"""Build/check pinned frontend bundles; --sync updates reviewed assets."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "custom_components/tuya_recordings/frontend/vendor"
ASSETS = {
    "@videojs/html/LICENSE": "videojs/LICENSE",
    "@videojs/core/LICENSE": "videojs/licenses/core.txt",
    "@videojs/element/LICENSE": "videojs/licenses/element.txt",
    "@videojs/media/LICENSE": "videojs/licenses/media.txt",
    "@videojs/store/LICENSE": "videojs/licenses/store.txt",
    "@videojs/utils/LICENSE": "videojs/licenses/utils.txt",
    "@lit/context/LICENSE": "videojs/licenses/lit-context.txt",
    "@lit/reactive-element/LICENSE": "videojs/licenses/lit-reactive-element.txt",
    "vis-timeline/standalone/esm/vis-timeline-graph2d.min.mjs": "vis-timeline/vis-timeline.min.mjs",
    "vis-timeline/styles/vis-timeline-graph2d.min.css": "vis-timeline/vis-timeline.min.css",
    "vis-timeline/LICENSE.Apache-2.0.txt": "vis-timeline/LICENSE.Apache-2.0.txt",
    "vis-timeline/LICENSE.MIT.txt": "vis-timeline/LICENSE.MIT.txt",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sync", action="store_true", help="Copy reviewed npm assets after npm ci --ignore-scripts")
    args = parser.parse_args()
    stale = []
    with tempfile.TemporaryDirectory() as directory:
        bundled = Path(directory) / "videojs.js"
        metadata = Path(directory) / "bundle.json"
        subprocess.run([
            str(ROOT / "node_modules/.bin/esbuild"), str(ROOT / "tools/videojs-entry.js"),
            "--bundle", "--format=esm", "--minify", "--legal-comments=inline",
            "--target=es2022", f"--outfile={bundled}", f"--metafile={metadata}",
        ], cwd=ROOT, check=True, capture_output=True)
        graph = json.loads(metadata.read_text())
        if any(item.get("external") for output in graph["outputs"].values()
               for item in output["imports"]):
            raise SystemExit("Video.js bundle must not require external runtime imports")
        target = TARGET / "videojs/videojs.js"
        if args.sync:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(bundled, target)
        if not target.is_file() or target.read_bytes() != bundled.read_bytes():
            stale.append("videojs/videojs.js")
    for upstream, local in ASSETS.items():
        source, target = ROOT / "node_modules" / upstream, TARGET / local
        if not source.is_file():
            raise SystemExit("Run npm ci --ignore-scripts before checking frontend dependencies")
        if args.sync:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        if not target.is_file() or target.read_bytes() != source.read_bytes():
            stale.append(local)
    if stale:
        raise SystemExit("Bundled assets differ from pinned npm packages: " + ", ".join(stale))
    print(f"Verified {len(ASSETS)} frontend assets against the pinned npm packages")


if __name__ == "__main__":
    main()
