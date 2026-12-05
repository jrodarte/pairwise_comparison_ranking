#!/usr/bin/env bash
# Build a standalone desktop bundle using the host's Linux system libraries.
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
output=$(realpath -m -- "${1:-$root/dist}")
cd "$root"

if [[ $(uname -s) != Linux ]]; then
    printf 'Build this bundle on Linux.\n' >&2
    exit 1
fi

scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
mkdir -p "$output"
version=$(uv run --locked --extra desktop python -c 'from thinktui import __version__; print(__version__)')

cat > "$scratch/launch.py" <<'PY'
from thinktui.desktop import main

if __name__ == "__main__":
    main()
PY

uv run --locked --extra desktop --with 'pyinstaller==6.22.3' python -m PyInstaller \
    --noconfirm --onedir --name thinktui-desktop \
    --distpath "$scratch/dist" --workpath "$scratch/build" --specpath "$scratch" \
    --paths "$root/src" --collect-submodules keyring.backends --copy-metadata keyring \
    "$scratch/launch.py"

bundle="$scratch/dist/thinktui-desktop"
install -m 644 LICENSE docs/desktop/thinktui.desktop "$bundle/"
uv run --locked --extra desktop --with 'pyinstaller==6.22.3' python scripts/desktop-notices.py "$bundle"
cat > "$bundle/INSTALL.txt" <<'TXT'
ThinkTUI Planning Studio

Extract the entire bundle and run ./thinktui-desktop from this directory.
Keep the executable and _internal directory together.
A graphical Linux session and the system Qt/X11 runtime libraries are required.
On Debian or Ubuntu, install libxcb-cursor0 if Qt cannot load the X11 plugin.
The app shares your existing ThinkTUI data directory; --database opens another.
TXT

archive="$output/thinktui-desktop-$version-linux-$(uname -m).tar.gz"
tar -czf "$archive" -C "$scratch/dist" thinktui-desktop
printf 'Built %s\n' "$archive"
