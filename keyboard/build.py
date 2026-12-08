"""Build the optional Doubao keyboard with a .NET 10 SDK and the pinned HIDMaestro source ZIP."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
COMMIT = "eb2f2ce0260e80a6515910fcd080f4c6887bfbfc"  # HIDMaestro v2.3.0
SOURCE_URL = f"https://codeload.github.com/hifihedgehog/HIDMaestro/zip/{COMMIT}"
SOURCE_SHA256 = "d675921a72dc55245f3f4e9d69c0bcbdfd7a10f274897ca09f5faa1353d234b8"


def replace_once(path, old, new):
    text = path.read_text(encoding="utf-8-sig")
    if text.count(old) != 1:
        raise ValueError(f"Unexpected HIDMaestro source in {path.name}")
    path.write_text(text.replace(old, new), encoding="utf-8")


def existing_driver_only(source):
    # The upstream create path provisions and may migrate the host driver.
    unavailable = 'throw new InvalidOperationException("The existing USB/IP controller is unavailable");'
    replace_once(source / "Internal/Usbip/UsbipBackend.cs", "UsbipDriverInstaller.EnsureInstalled(progress);",
                 f"if (!IsAvailable) {unavailable}")
    replace_once(source / "Internal/BackendSelection.cs",
                 'HMBuildInfo.ThrowIfMissing(HMPayload.UsbipTransport,\n'
                 '                $"Profile \'{profile.Id}\' runs on the USB/IP backend.");',
                 f"if (!Usbip.UsbipBackend.IsAvailable) {unavailable}")
    # The keyboard has no embedded driver, profile catalog, or GameInput mapping.
    context = source / "HMContext.cs"
    text = context.read_text(encoding="utf-8-sig")
    start = text.index("        var staging = System.Threading.Tasks.Task.Run")
    end = "Prewarmed = System.Threading.Tasks.Task.WhenAll(staging, catalog, service);"
    replace_once(context, text[start:text.index(end, start) + len(end)],
                 "        Prewarmed = System.Threading.Tasks.Task.CompletedTask;")
    replace_once(context, "Internal.DeviceOrchestrator.PrepareUsbipController(index, presented.Inner);",
                 "// A keyboard needs no game controller setup.")


def build(source_zip, dotnet):
    if hashlib.sha256(source_zip.read_bytes()).hexdigest() != SOURCE_SHA256:
        raise ValueError(f"Expected the pinned HIDMaestro source ZIP from {SOURCE_URL}")
    prefix = f"HIDMaestro-{COMMIT}/"
    managed = "sdk/HIDMaestro.Core/"
    source_dirs = tuple(prefix + directory for directory in (
        managed, "sdk/HIDMaestro.KernelGen/", "test/probes/program_equivalence_check/Corpus/",
    ))
    with TemporaryDirectory(prefix="_doubao_compile-", dir=ROOT) as temporary, ZipFile(source_zip) as archive:
        work = Path(temporary)
        source = work / managed
        for name in archive.namelist():
            if name.startswith(source_dirs) and name.endswith((".cs", ".csproj", ".targets")):
                file = work / name[len(prefix):]
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(archive.read(name))
        existing_driver_only(source)

        project = work / "project"
        project.mkdir()
        for name in ("VoiceKeyboard.csproj", "VoiceKeyboard.cs"):
            shutil.copyfile(HERE / name, project / name)
        package = work / "package"
        env = dict(os.environ, DOTNET_CLI_HOME=str(work / "dotnet-home"), DOTNET_CLI_TELEMETRY_OPTOUT="1",
                   DOTNET_NOLOGO="1", DOTNET_ADD_GLOBAL_TOOLS_TO_PATH="0",
                   DOTNET_GENERATE_ASPNET_CERTIFICATE="false", NUGET_PACKAGES=str(work / "nuget"))
        subprocess.run([dotnet, "publish", "-c", "Release", "--self-contained", "false", "--disable-build-servers",
                        "-p:NuGetAudit=false", f"-p:HidMaestroSource={source}", "-o", str(package)],
                       cwd=project, env=env, check=True)

        output = ROOT / "runtime" / "doubao-keyboard"
        output.mkdir(parents=True, exist_ok=True)
        for name in ("VoiceKeyboard.dll", "VoiceKeyboard.deps.json", "VoiceKeyboard.runtimeconfig.json"):
            shutil.copyfile(package / name, output / name)
        (output / "HIDMaestro-LICENSE.txt").write_bytes(archive.read(prefix + "LICENSE"))
        (output / "HIDMaestro-NOTICES.txt").write_bytes(archive.read(prefix + managed + "THIRD-PARTY-NOTICES.txt"))
    print(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, epilog=SOURCE_URL)
    parser.add_argument("source_zip", type=Path)
    parser.add_argument("--dotnet", default="dotnet")
    args = parser.parse_args()
    build(args.source_zip, args.dotnet)
