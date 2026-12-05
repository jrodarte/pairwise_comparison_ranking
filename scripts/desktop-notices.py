"""Include runtime source references and available third-party notices in the Linux bundle."""

from __future__ import annotations

import shutil
import subprocess
import sys
from importlib.metadata import distributions, version
from pathlib import Path
from urllib.request import urlopen

from PySide6.QtCore import qVersion


def save_license(path: Path, local: Path, url: str) -> None:
    if local.is_file():
        shutil.copyfile(local, path)
    else:
        with urlopen(url, timeout=25) as response, path.open("wb") as stream:
            shutil.copyfileobj(response, stream)


def copy_system_notices(bundle: Path, licenses: Path) -> list[str]:
    if not (shutil.which("dpkg-query") and shutil.which("ldconfig")):
        return []
    libs = {path.name for path in (bundle / "_internal").glob("*.so*")}
    cached = subprocess.run(["ldconfig", "-p"], capture_output=True, text=True, check=False).stdout
    paths = set()
    for line in cached.splitlines():
        if " => " in line:
            lib = Path(line.rsplit(" => ", 1)[1])
            if lib.name in libs:
                paths.update((str(lib), str(lib.resolve())))
    if not paths:
        return []
    info = subprocess.run(["dpkg-query", "-S", *sorted(paths)], capture_output=True, text=True, check=False)
    packages = set()
    for line in info.stdout.splitlines():
        owners, _, path = line.partition(": ")
        if path in paths:
            packages.update(owners.split(", "))
    for pkg in sorted(packages):
        name = pkg.split(":")[0]
        notice = Path("/usr/share/doc") / name / "copyright"
        if notice.is_file():
            shutil.copyfile(notice, licenses / f"system-{name}.txt")
    if not packages:
        return []
    metadata = subprocess.run(
        ["dpkg-query", "-W", "-f=${source:Package} ${source:Version}\\n", *sorted(packages)],
        capture_output=True,
        text=True,
        check=False,
    )
    return sorted(set(metadata.stdout.splitlines()))


def main(bundle: Path) -> None:
    licenses = bundle / "licenses"
    licenses.mkdir(exist_ok=True)
    python_version = ".".join(map(str, sys.version_info[:3]))
    qt_version = qVersion()
    pyside_version = version("PySide6-Essentials")
    pyinstaller_version = version("PyInstaller")
    for name, url in [
        ("GPL-3", "https://www.gnu.org/licenses/gpl-3.0.txt"),
        ("LGPL-3", "https://www.gnu.org/licenses/lgpl-3.0.txt"),
    ]:
        save_license(licenses / f"{name}.txt", Path("/usr/share/common-licenses") / name, url)
    save_license(
        licenses / "CPython.txt",
        Path(sys.base_prefix) / "LICENSE",
        f"https://raw.githubusercontent.com/python/cpython/v{python_version}/LICENSE",
    )
    for dist in distributions():
        name = dist.metadata["Name"]
        for item in dist.files or ():
            parts = item.parts
            if not (parts and parts[0].endswith(".dist-info")):
                continue
            if not (any(s.casefold().startswith(("license", "copying", "notice")) for s in parts[1:])):
                continue
            origin = dist.locate_file(item)
            if origin.is_file():
                destination = licenses.joinpath(name, *parts[1:])
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(origin, destination)
    sources = "\n".join(copy_system_notices(bundle, licenses))
    qt_series = qt_version.rsplit(".", 1)[0]
    (bundle / "THIRD-PARTY.txt").write_text(
        f"""ThinkTUI standalone Linux bundle — third-party components

ThinkTUI is licensed separately; see LICENSE. Available dependency notices are in licenses/.

Qt {qt_version}, PySide6 and Shiboken {pyside_version}: Copyright The Qt Company Ltd. and
contributors. The Qt libraries and bindings in _internal are distributed under LGPLv3
where available (see licenses/LGPL-3.txt and licenses/GPL-3.txt). They are dynamically
linked and can be replaced with compatible modified versions. Nothing in ThinkTUI's
license restricts modification or reverse engineering to debug modifications to them.

Upstream source:
Qt: https://download.qt.io/official_releases/qt/{qt_series}/{qt_version}/single/
PySide6 and Shiboken: https://code.qt.io/cgit/pyside/pyside-setup.git/tag/?h=v{pyside_version}
CPython: https://www.python.org/downloads/release/python-{python_version.replace(".", "")}/
Portable CPython builds: https://github.com/astral-sh/python-build-standalone
PyInstaller (bootloader exception): https://github.com/pyinstaller/pyinstaller/tree/v{pyinstaller_version}

Debian/Ubuntu build-system source packages for bundled native libraries, when found:
{sources}
""",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
