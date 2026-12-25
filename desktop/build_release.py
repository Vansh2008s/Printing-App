"""Create the update manifest for the Windows executable built from this source."""
import ast
import hashlib
import json
from pathlib import Path


def source_version():
    tree = ast.parse(Path(__file__).with_name("master_app.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "APP_VERSION" for t in node.targets):
            return ast.literal_eval(node.value)
    raise ValueError("APP_VERSION is missing from master_app.py")


if __name__ == "__main__":
    folder = Path(__file__).with_name("dist")
    binary = folder / "master_app.exe"
    manifest = {"version": source_version(), "asset": binary.name, "size": binary.stat().st_size,
                "sha256": hashlib.file_digest(binary.open("rb"), "sha256").hexdigest()}
    (folder / "update-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print("Desktop release", manifest["version"], "is ready.")
