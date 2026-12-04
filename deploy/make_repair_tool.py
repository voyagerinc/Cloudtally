"""Builds the Tally Cloud repair utility for the licence portal's Downloads.

    python deploy/make_repair_tool.py                 # version = the program's current version
    python deploy/make_repair_tool.py --version 1.0.40

The package (dist/TallyCloud-Repair-X.Y.Z.zip):
    VERSION                  checked by the portal against the version given on upload
    Repair-TallyCloud.bat    the utility: one batch file, double-click on the Tally Cloud server
    README.txt
Upload it on the portal's Releases tab with Kind "Repair utility", then Publish. Customers find it under
Downloads; installations are never offered it as a program update."""
import argparse
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BAT = ROOT / "deploy" / "windows" / "Repair-TallyCloud.bat"

README = r"""Tally Cloud repair utility {version}

Use it when Tally Cloud shows an error such as "ProgrammingError", or does not open or start.
It keeps all data.

  1. Unpack this zip on the Tally Cloud server, best into the Tally Cloud folder (usually C:\TallyCloud).
  2. Double-click Repair-TallyCloud.bat.
  3. Type the "Error ref" shown on screen (e.g. C12248DB) or just press Enter, then choose "Yes" when
     Windows asks to allow it.
  4. Wait for "Tally Cloud is working", then log in again in the browser.

It checks the program and its settings, starts PostgreSQL if needed, shows the latest server errors,
brings the database up to date with the program, checks every table and column, and restarts Tally Cloud.
If something is not solved it says so: send the file it names (C:\TallyCloud\logs\repair-<date>.log)
to Voyager.

Without internet:  Repair-TallyCloud.bat /offline
"""


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", help="default: the version in backend/app/__init__.py")
    p.add_argument("--out", default=str(ROOT / "dist"))
    args = p.parse_args()
    version = args.version or re.search(r'__version__ = "([^"]+)"',
                                        (ROOT / "backend" / "app" / "__init__.py").read_text(encoding="utf-8")).group(1)
    bat = BAT.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")     # cmd.exe needs CRLF
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"TallyCloud-Repair-{version}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("VERSION", version + "\n")
        z.writestr("Repair-TallyCloud.bat", bat)
        z.writestr("README.txt", README.format(version=version).replace("\n", "\r\n"))
    print(f"Built {target}")
    print(f'Upload it on the portal\'s Releases tab: Kind "Repair utility", version {version}, then Publish.')


if __name__ == "__main__":
    main()
