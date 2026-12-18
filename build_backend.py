"""Build on each target OS with the backend virtual environment active."""
from pathlib import Path

if __name__ == "__main__":
    from PyInstaller.__main__ import run

    root = Path(__file__).resolve().parent
    run([
        "--onedir", "--name=issue-triage-api",
        "--collect-submodules=uvicorn", "--collect-submodules=keyring.backends",
        "--hidden-import=sqlalchemy.dialects.sqlite.pysqlite",
        "--specpath", str(root / "build"),
        "--workpath", str(root / "build"),
        "--distpath", str(root / "dist"),
        str(root / "desktop_backend.py"),
    ])
