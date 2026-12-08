"""Offline test of wiki_update.py with a fake model. No Ollama needed."""
from __future__ import annotations

import datetime as dt
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import wiki_update  # noqa: E402
from crawler.save import save_article  # noqa: E402

GOOD = {"topic": "UPI fraud", "summary": "NPCI issued | new rules.", "npci_relevant": True,
        "why": "Changes UPI checks.", "impact_type": "risk", "size": "high", "horizon": "now",
        "business_lines": ["UPI"], "is_law": False, "law_status": "not applicable", "is_scam": True}


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        for name, status in (("one", "full"), ("two", "partial"), ("bad", "full")):
            save_article(base, {"title": name, "source": "Example", "url": f"https://ex.com/{name}",
                                "published": now, "status": status, "npci_entities": ["NPCI"]}, name)

        assert len(list(base.glob("raw/????/??/??/*.md"))) == 3, "expected year/month/day folders"

        def fake(url, model, num_ctx, system, user, think):
            if "# bad" in user:
                return {"topic": "x"}          # incomplete reply
            return dict(GOOD, topic="upi FRAUD" if "# two" in user else "UPI fraud")

        wiki_update.ask_model = fake
        args = ["--output-dir", tmp]
        assert wiki_update.main(args) == 1, "a failed article must fail the run"
        topics = list((base / "wiki" / "topics").glob("*.md"))
        assert [p.name for p in topics] == ["upi-fraud.md"], topics
        page = topics[0].read_text(encoding="utf-8")
        assert page.count("- **") == 2 and "(headline only)" in page
        assert (base / "wiki" / "companies" / "npci.md").exists()

        # Run again: only the failed article is retried, nothing is duplicated.
        seen = []
        wiki_update.ask_model = lambda *a: seen.append(a[4]) or GOOD
        assert wiki_update.main(args) == 0
        assert len(seen) == 1 and "# bad" in seen[0]
        assert topics[0].read_text(encoding="utf-8").count("- **") == 3

        # A hand-written page is never overwritten.
        (base / "wiki" / "index.md").write_text("mine", encoding="utf-8")
        try:
            wiki_update.main(args)
        except RuntimeError:
            pass
        else:
            raise AssertionError("hand-written page was overwritten")
        assert (base / "wiki" / "index.md").read_text(encoding="utf-8") == "mine"
    settings = wiki_update.config_mod.load(ROOT).settings
    for name in ("mac_16gb", "rtx_5080"):
        used, profile = wiki_update.load_profile(settings, name)
        assert used == name and {"model", "url", "num_ctx", "max_chars", "max_files"} <= set(profile)
    assert wiki_update.load_profile(settings, None)[0] in ("mac_16gb", "rtx_5080")
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
