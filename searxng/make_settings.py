"""Create searxng/core-config/settings.yml from the template with a fresh
random secret key, if it doesn't exist yet. Never overwrites."""
import secrets
from pathlib import Path

here = Path(__file__).resolve().parent / "core-config"
target, template = here / "settings.yml", here / "settings.example.yml"
if target.exists():
    print("SearXNG settings.yml already exists - keeping it.")
else:
    text = template.read_text(encoding="utf-8").replace("CHANGE_ME_RANDOM_SECRET", secrets.token_hex(32))
    target.write_text(text, encoding="utf-8")
    print("Created searxng/core-config/settings.yml with a new secret key.")
