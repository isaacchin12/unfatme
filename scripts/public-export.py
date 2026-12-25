#!/usr/bin/env python3
"""Copy an allowlist from the committed tree into a fresh, verified directory."""

import argparse
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tarfile
import tempfile

from PIL import ExifTags, Image


ROOT = Path(__file__).resolve().parents[1]
PUBLIC_FILES = {
    ".dockerignore", ".env.example", ".gitignore", "Dockerfile", "LICENSE", "README.md",
    "analysis.py", "api.py", "bot.py", "calorie_pipeline.py", "consumption_tracker.py",
    "dev_server.py", "docker-entrypoint.sh", "food_reference.db", "model_usage.py",
    "privacy.html", "requirements.txt", "sg_loader.py", "sg_local.py", "usda_loader.py",
    "usda_local.py",
    "webapp_auth.py", "docs/CALCULATION_FLOW.md", "scripts/public-export.py",
    "scripts/seed_images.sh", "webapp/.gitignore", "webapp/.oxlintrc.json",
    "webapp/README.md", "webapp/index.html", "webapp/package-lock.json",
    "webapp/package.json", "webapp/public/favicon.svg", "webapp/public/icons.svg",
    "webapp/tsconfig.app.json", "webapp/tsconfig.json", "webapp/tsconfig.node.json",
    "webapp/vite.config.ts", "webapp/vitest.config.ts",
}


def public_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    if path in PUBLIC_FILES:
        return True
    if len(parts) == 2 and parts[0] == "tests":
        return parts[1].startswith("test_") and path.endswith(".py")
    return (
        parts[:2] == ("webapp", "src")
        and not any(part.startswith(".") or part in {"meal_images", "dev_food_photos"}
                    for part in parts[2:])
        and PurePosixPath(path).suffix in {".ts", ".tsx", ".css"}
    )


def verify_snapshot(directory: Path, expected: set[str]) -> None:
    paths = {p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file()}
    if paths != expected or not all(public_path(path) for path in paths):
        raise ValueError("Snapshot contains missing or unexpected paths")
    for path in sorted(paths):
        file = directory / path
        with file.open("rb") as stream:
            jpeg = stream.read(3) == b"\xff\xd8\xff"
        if jpeg or file.suffix.lower() in {".jpg", ".jpeg"}:
            with Image.open(file) as image:
                if ExifTags.Base.GPSInfo in image.getexif():
                    raise ValueError(f"JPEG contains GPS EXIF: {path}")


def export_snapshot(destination: Path) -> None:
    if destination.is_relative_to(ROOT):
        raise ValueError("Choose an output directory outside the source worktree")
    if destination.exists() or destination.is_symlink():
        raise ValueError("Choose a new output directory")

    git = ["git", "-C", str(ROOT), "--literal-pathspecs"]
    tracked = subprocess.check_output([*git, "ls-tree", "-rz", "--name-only", "HEAD"])
    paths = sorted(path for path in tracked.decode().split("\0") if path and public_path(path))
    if not paths:
        raise ValueError("No public files found in HEAD")

    with tempfile.TemporaryDirectory(prefix="unfatme-export-") as temp:
        stage = Path(temp) / "snapshot"
        stage.mkdir()
        archive = Path(temp) / "snapshot.tar"
        with archive.open("wb") as output:
            subprocess.run([*git, "archive", "--format=tar", "HEAD", "--", *paths],
                           stdout=output, check=True)
        with tarfile.open(archive) as snapshot:
            for member in snapshot.getmembers():
                if not (member.isfile() or member.isdir()):
                    raise ValueError(f"Unexpected archive member: {member.name}")
            snapshot.extractall(stage, filter="data")
        verify_snapshot(stage, set(paths))
        shutil.copytree(stage, destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New output directory outside this worktree")
    args = parser.parse_args()
    try:
        export_snapshot(args.output.resolve())
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Public export failed: {exc}\n")
    print(f"Verified public snapshot: {args.output}")


if __name__ == "__main__":
    main()
