"""Run the whole project with one command:   python run_all.py

Works the same on Windows and Mac. Steps, in order:
  0. First run only: create .venv and install requirements.txt
  1. Start SearXNG in Docker (skipped with a warning if Docker isn't running;
     the crawler then falls back to Google News)
  2. Start Ollama if it isn't answering
  3. Crawler:      python crawl.py
  4. Wiki update:  python wiki_update.py   (needs Ollama)

  python run_all.py --dry-run        crawler dry run only, saves nothing
  python run_all.py --no-searxng     don't touch Docker
  python run_all.py --no-wiki        crawl only
  python run_all.py --wiki-only      skip SearXNG and the crawler
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
PY = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
DEFAULT_SEARXNG_URL = "http://localhost:8888/"
OLLAMA_URL = "http://localhost:11434/api/version"


def searxng_url() -> str:
    """Read searxng.base_url from config/settings.yml without requiring PyYAML."""
    cfg_file = ROOT / "config" / "settings.yml"
    try:
        text = cfg_file.read_text(encoding="utf-8")
    except OSError:
        return DEFAULT_SEARXNG_URL
    m = re.search(r"^searxng:\s*(?:\n(?:[ \t]+.*|\s*#.*|\s*))*?\n[ \t]+base_url:\s*[\"']?([^\"'\s#]+)",
                  text, re.M)
    return (m.group(1).rstrip("/") + "/") if m else DEFAULT_SEARXNG_URL


def say(text: str) -> None:
    print(f"\n=== {text}", flush=True)


def run(cmd: list[str], cwd: Path = ROOT) -> int:
    print("$ " + " ".join(cmd), flush=True)
    return subprocess.run(cmd, cwd=cwd).returncode


def answers(url: str) -> bool:
    """True if something is listening at url (any HTTP reply counts)."""
    try:
        urllib.request.urlopen(url, timeout=3)
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False
    return True


def wait_for(url: str, seconds: int) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if answers(url):
            return True
        time.sleep(2)
    return False


def ensure_env() -> None:
    if not PY.exists():
        say("First run: creating .venv")
        venv.create(VENV, with_pip=True)
    ready = subprocess.run([str(PY), "-c", "import feedparser, trafilatura, yaml, requests"],
                           cwd=ROOT, capture_output=True).returncode == 0
    if not ready:
        say("Installing requirements")
        if run([str(PY), "-m", "pip", "install", "-r", "requirements.txt"]):
            sys.exit("Package install failed. Check your internet connection and run again.")


def start_searxng() -> None:
    say("SearXNG")
    if not shutil.which("docker"):
        print("Docker not found; skipping SearXNG (the crawler will use Google News).")
        return
    if run([str(PY), "searxng/make_settings.py"]) or run(["docker", "compose", "up", "-d"], ROOT / "searxng"):
        print("Could not start SearXNG (is Docker running?). Continuing without it.")
        return
    url = searxng_url()
    print("Waiting for SearXNG ..." if not answers(url) else "SearXNG is up.")
    if not wait_for(url, 40):
        print("SearXNG did not answer in 40 s. Continuing; the crawler will check again.")


def start_ollama() -> bool:
    say("Ollama")
    if answers(OLLAMA_URL):
        print("Ollama is running.")
        return True
    exe = shutil.which("ollama")
    if not exe:
        print("Ollama is not installed (https://ollama.com).")
        return False
    print("Starting Ollama ...")
    flags = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    subprocess.Popen([exe, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags)
    if wait_for(OLLAMA_URL, 40):
        return True
    print("Ollama did not start in 40 s.")
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="crawler dry run only; saves nothing")
    ap.add_argument("--no-searxng", action="store_true", help="don't start SearXNG")
    ap.add_argument("--no-wiki", action="store_true", help="crawl only, no wiki update")
    ap.add_argument("--wiki-only", action="store_true", help="skip SearXNG and the crawler")
    args = ap.parse_args(argv)

    ensure_env()
    if not args.wiki_only:
        if not args.no_searxng:
            start_searxng()
        say("Crawler")
        code = run([str(PY), "crawl.py", *(["--dry-run"] if args.dry_run else [])])
        if code == 3:   # crawl.py's code for "another crawler holds the lock"
            print("Another crawler is still running. Wiki update skipped, so it never reads a half-finished crawl.")
            return 1
        if code:
            print("Crawler failed. Wiki update skipped.")
            return 1
        print("Crawler finished.")
    if args.dry_run or args.no_wiki:
        return 0
    if not start_ollama():
        print("Wiki update skipped. New articles stay queued for the next run.")
        return 1
    say("Wiki update")
    return 1 if run([str(PY), "wiki_update.py"]) else 0


if __name__ == "__main__":
    sys.exit(main())
