"""Build the Windows x64 offline ZIP using the prepared runtime and VB-CABLE files."""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

from app import APP_VERSION, CABLE_PACK_FILES
from app_http import WEB_CONTENT_TYPES

ROOT = Path(__file__).resolve().parent
APP_FILES = (
    "app.py", "app_config.py", "app_diagnostics.py", "app_events.py", "app_http.py",
    "app_install.py", "app_runtime.py", "app_windows.py",
    "doubao.py", "doubao_keyboard.py", "doubao_toggle.py", "voice_capture.py",
    "elevate_setup.py", "i18n.py", "keys.py", "launcher.py", "profiles.py", "tray.py",
    "uninstall.py", "uninstall_cable.py", "uninstall_helpers.py", "voice.py", "voice_audio.py",
    "tap.js", "vibemote.ico",
    "requirements.txt", "requirements-keys.txt", "启动遥控器.vbs", "说明.md", "说明.en.md",
    "README.md", "README.en.md", "LICENSE", "THIRD-PARTY-NOTICES.md",
)
RUNTIME_REQUIRED = (
    "python.exe", "pythonw.exe", "python313.dll", "python313.zip", "python313._pth",
    "LICENSE.txt", "Lib/site-packages/bleak/__init__.py", "Lib/site-packages/sounddevice.py",
    "Lib/site-packages/frida/_frida.pyd",
)


def build(output):
    files = APP_FILES + tuple(f"vbcable/{name}" for name in CABLE_PACK_FILES)
    required = files + tuple(f"web{path}" for path in WEB_CONTENT_TYPES)
    required += tuple(f"runtime/{name}" for name in RUNTIME_REQUIRED)
    missing = [name for name in required if not (ROOT / name).is_file()]
    if missing:
        raise FileNotFoundError("Offline bundle is incomplete: " + ", ".join(missing))

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vibemote-build-") as build_dir, \
            tempfile.TemporaryDirectory(prefix=".vibemote-", dir=output.parent) as staging:
        exe = Path(build_dir) / "VibeMote.exe"
        env = dict(os.environ, GOOS="windows", GOARCH="amd64", CGO_ENABLED="0",
                   GOTOOLCHAIN="local", GOPROXY="off", GOCACHE=str(Path(build_dir) / "cache"))
        subprocess.run(["go", "build", "-trimpath", "-buildvcs=false",
                        "-ldflags=-H windowsgui -s -w", "-o", str(exe), "launcher_windows.go"],
                       cwd=ROOT, env=env, check=True)

        temporary_zip = Path(staging) / output.name
        with ZipFile(temporary_zip, "w", ZIP_DEFLATED) as archive:
            archive.write(exe, exe.name)
            for name in files:
                source = ROOT / name
                if source.suffix == ".vbs":
                    # WScript expects the legacy launcher to remain ASCII with CRLF.
                    data = source.read_text(encoding="ascii").replace("\n", "\r\n")
                    archive.writestr(name, data.encode("ascii"))
                else:
                    archive.write(source, name)
            for source in sorted((ROOT / "web").rglob("*")):
                if source.is_file():
                    archive.write(source, source.relative_to(ROOT).as_posix())
            for source in sorted((ROOT / "runtime").rglob("*")):
                path = source.relative_to(ROOT)
                if source.is_file() and "__pycache__" not in path.parts and source.suffix != ".pyc":
                    archive.write(source, path.as_posix())
        with ZipFile(temporary_zip) as archive:
            corrupt = archive.testzip()
            if corrupt:
                raise ValueError(f"Invalid ZIP entry: {corrupt}")
        os.replace(temporary_zip, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path,
                        default=ROOT / "_dist" / f"vibe-mote-offline-v{APP_VERSION}-exe.zip")
    args = parser.parse_args()
    build(args.output.resolve())
    print(args.output.resolve())
