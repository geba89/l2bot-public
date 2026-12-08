"""Build the move-to-a-new-PC install zip: the bot + a portable Python + everything git does not hold.

    python tools/build_package.py                       # -> ..\\l2bot-dist\\l2bot-install-<date>.zip
    python tools/build_package.py --personal            # + your profiles / farm*.yaml / .env (YOUR new PC only)
    python tools/build_package.py --out D:\\somewhere

A fresh Windows has no Python, and `git clone` alone is not a working bot: the proxy DLL, the
geodata, the name tables and your own settings are all gitignored. This bundles:

  * every git-tracked file (working-tree version) except tests/
  * proxy/ddraw.dll, names/, game files/Geodata.zip              -- needed at runtime, not in git
  * profiles/, farm*.yaml, servers/*.yaml, instances.json, .env  -- your settings (only with --personal)
  * runtime/  -- the official python.org *embeddable* Python (same version as this one, so the
    binary wheels pip picks here match it) with requirements.txt pre-installed: nothing to install,
    no PATH, no admin. The launchers prefer runtime\\python.exe when it exists.

The zip stays PRIVATE: it holds client data (geodata, names) and the DLL -- and with --personal, your
secrets (.env). Settings are opt-in so a zip made for someone else can never carry your API keys.
"""
from __future__ import annotations

import argparse
import datetime
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYVER = "{}.{}.{}".format(*sys.version_info[:3])
EMBED_URL = f"https://www.python.org/ftp/python/{PYVER}/python-{PYVER}-embed-amd64.zip"

RUNTIME_FILES = ["proxy/ddraw.dll", "game files/Geodata.zip"]
RUNTIME_DIRS = ["names"]
PERSONAL_GLOBS = ["profiles/**/*", "farm.yaml", "farm-*.yaml", "servers/*.yaml", "instances.json", ".env",
                  "sessions/**/seen_mobs.json"]
SKIP_TRACKED = ("tests/",)                 # the gate suite is for development, not for playing


def log(msg: str) -> None:
    print(msg, flush=True)


def tracked_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    names = [n for n in out.decode("utf-8").split("\0") if n and not n.startswith(SKIP_TRACKED)]
    return [Path(n) for n in names if (ROOT / n).is_file()]      # a staged deletion is not shipped


def copy_into(stage: Path, rel: Path) -> None:
    dst = stage / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    if rel.suffix.lower() == ".bat":
        # cmd.exe mis-parses goto/labels in LF-only batch files; the working copy may be LF
        data = (ROOT / rel).read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        dst.write_bytes(data)
    else:
        shutil.copy2(ROOT / rel, dst)


def build_runtime(stage: Path, cache: Path) -> None:
    """Unpack the embeddable Python into stage/runtime and pip-install requirements.txt into it."""
    cache.mkdir(parents=True, exist_ok=True)
    zpath = cache / Path(EMBED_URL).name
    if not zpath.exists():
        log(f"  downloading {EMBED_URL}")
        urllib.request.urlretrieve(EMBED_URL, zpath)
    rt = stage / "runtime"
    with zipfile.ZipFile(zpath) as z:
        z.extractall(rt)
    # The ._pth file fixes sys.path for the embeddable build (PYTHONPATH and the script folder are
    # ignored). Add the bot folder (..) so `import l2bot` works, site-packages for the deps, and
    # enable `import site` (commented out by default).
    pth = next(rt.glob("python*._pth"))
    lines = [l for l in pth.read_text().splitlines() if l.strip() and l.strip() != "#import site"]
    pth.write_text("\n".join(lines + ["Lib\\site-packages", "..", "import site"]) + "\n")
    site = rt / "Lib" / "site-packages"
    log("  installing requirements.txt into the portable Python")
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                    "--no-compile", "--target", str(site), "-r", str(ROOT / "requirements.txt")], check=True)


def verify(stage: Path) -> None:
    """Run the bundled Python the way a launcher would: imports of the whole bot + its deps."""
    py = stage / "runtime" / "python.exe"
    code = ("import yaml, certifi, anthropic, ssl, ctypes, sqlite3; "
            "import l2bot.farmbrain, l2bot.webserver, l2bot.geodata, run_web, start_all, install_proxy; "
            "print('bundled python', __import__('sys').version.split()[0], 'imports OK')")
    # -B: the test must not leave __pycache__ folders behind in the package
    r = subprocess.run([str(py), "-B", "-c", code], cwd=stage, capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"bundled Python failed:\n{r.stdout}{r.stderr}")
    log("  " + r.stdout.strip())


def zip_stage(stage: Path, zout: Path) -> None:
    with zipfile.ZipFile(zout, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(stage.rglob("*")):
            if f.is_file():
                arc = Path("l2bot") / f.relative_to(stage)
                # already-compressed files: deflating them again only burns time
                kind = zipfile.ZIP_STORED if f.suffix.lower() in (".zip", ".whl") else zipfile.ZIP_DEFLATED
                z.write(f, arc, compress_type=kind)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT.parent / "l2bot-dist"), help="output folder")
    ap.add_argument("--personal", action="store_true",
                    help="also pack your profiles, farm*.yaml, servers/*.yaml and .env (API keys!) -- for your own new PC")
    ap.add_argument("--no-personal", action="store_true", help=argparse.SUPPRESS)   # old flag; now the default
    ap.add_argument("--claude-memory", default="", help="also pack this folder as _claude-memory/")
    args = ap.parse_args()

    out = Path(args.out)
    stage = out / "stage"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    log("1/5 bot files (git-tracked)")
    files = tracked_files()
    for rel in files:
        copy_into(stage, rel)
    log(f"  {len(files)} files")

    log("2/5 runtime data git does not hold")
    missing = [f for f in RUNTIME_FILES if not (ROOT / f).is_file()]
    missing += [d for d in RUNTIME_DIRS if not (ROOT / d).is_dir()]
    if missing:
        sys.exit(f"missing (the bot needs these): {missing}")
    for f in RUNTIME_FILES:
        copy_into(stage, Path(f))
    for d in RUNTIME_DIRS:
        for f in (ROOT / d).rglob("*"):
            if f.is_file():
                copy_into(stage, f.relative_to(ROOT))

    if args.personal and not args.no_personal:
        log("3/5 your settings (profiles, farm*.yaml, instances.json, .env, known mobs)")
        n = 0
        for g in PERSONAL_GLOBS:
            for f in ROOT.glob(g):
                if f.is_file():
                    copy_into(stage, f.relative_to(ROOT)); n += 1
        log(f"  {n} files")
    else:
        log("3/5 settings skipped (add --personal to move YOUR settings and .env to a new PC)")
    if args.claude_memory:
        mem = Path(args.claude_memory)
        shutil.copytree(mem, stage / "_claude-memory")
        log(f"  + Claude memory from {mem}")

    log(f"4/5 portable Python {PYVER}")
    build_runtime(stage, out / "cache")
    verify(stage)

    log("5/5 zipping")
    zout = out / f"l2bot-install-{datetime.date.today():%Y-%m-%d}.zip"
    zip_stage(stage, zout)
    log(f"\nDONE: {zout}  ({zout.stat().st_size / 1e6:.0f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
