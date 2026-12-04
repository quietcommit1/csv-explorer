"""Build the standalone Windows executable with the active Python environment."""

import subprocess
import sys
from pathlib import Path


def main():
    if sys.platform != "win32":
        raise SystemExit("Run this build on Windows.")
    root = Path(__file__).resolve().parent
    source = root / "src"
    icon = source / "csv_explorer" / "assets" / "csv_explorer.ico"
    output = root / "dist" / "windows"
    command = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed",
        "--name", "CSV Explorer", "--paths", str(source), "--distpath", str(output),
        "--specpath", str(root / "build"), "--icon", str(icon),
        "--add-data", f"{icon}:csv_explorer/assets",
    ]
    for package in ("pyarrow", "pandas", "numpy", "IPython", "matplotlib", "PyQt5", "PyQt6"):
        command.extend(("--exclude-module", package))
    command.append(str(source / "csv_explorer" / "app.py"))
    subprocess.run(command, cwd=root, check=True)
    print(output / "CSV Explorer.exe")


if __name__ == "__main__":
    main()
