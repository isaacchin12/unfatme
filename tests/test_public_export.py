from pathlib import Path
import shutil
import subprocess
import sys

from PIL import ExifTags, Image


def test_public_export_only_copies_allowlisted_head_files_and_rejects_gps(tmp_path):
    source = tmp_path / "private"
    script = source / "scripts" / "public-export.py"
    script.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts/public-export.py", script)
    git = ["git", "-C", str(source)]
    subprocess.run([*git, "init", "-q"], check=True)

    for name in (
        "README.md", "design_handoff_telegram_miniapp/notes.md", ".planning/notes.md",
        "estimate_audit_2000-01-01.md", "meal_images/a.jpg", ".env", "calories.db",
        "webapp/src/assets/hero.png", "privacy.html",
    ):
        file = source / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("committed fixture")

    def commit():
        subprocess.run([*git, "add", "--force", "."], check=True)
        subprocess.run([
            *git, "-c", "user.name=Export Test", "-c", "user.email=export@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
            "commit", "-qm", "Snapshot fixture",
        ], check=True)

    commit()
    (source / "README.md").write_text("uncommitted edit")
    exported = tmp_path / "public"
    subprocess.run([sys.executable, script, exported], check=True)
    assert (exported / "README.md").read_text() == "committed fixture"
    assert {p.relative_to(exported).as_posix() for p in exported.rglob("*") if p.is_file()} == {
        "README.md", "privacy.html", "scripts/public-export.py",
    }

    # Detect GPS metadata by file contents, even on an allowlisted source filename.
    image = Image.new("RGB", (1, 1))
    metadata = Image.Exif()
    metadata[ExifTags.Base.GPSInfo] = {1: "N", 3: "E"}
    image.save(source / "README.md", format="JPEG", exif=metadata)
    commit()
    rejected = tmp_path / "rejected"
    result = subprocess.run([sys.executable, script, rejected], capture_output=True, text=True)
    assert result.returncode == 1
    assert "JPEG contains GPS EXIF" in result.stderr
    assert not rejected.exists()
