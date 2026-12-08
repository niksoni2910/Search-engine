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
        # An older article without a `contacts:` field: found in the text instead.
        save_article(base, {"title": "legacy", "source": "Example", "url": "https://ex.com/legacy",
                            "published": now, "status": "full"},
                     "Fraudsters called from 9876543210. Helpline 1800-120-1740. Ravi (9123456789) spoke.")
        # A newer one with the crawler's field.
        save_article(base, {"title": "fresh", "source": "Example", "url": "https://ex.com/fresh", "published": now,
                            "status": "partial", "contacts": [
                                {"type": "phone", "value": "9876543210", "category": "scam_reported", "context": "x"},
                                {"type": "phone", "value": "9876543233", "category": "private"}]}, "two")

        assert len(list(base.glob("raw/????/??/??/*.md"))) == 5, "expected year/month/day folders"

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
        assert page.count("- **") == 4 and "(headline only)" in page

        # Scam numbers are grouped; private contacts are listed separately in full.
        scam = (base / "wiki" / "contacts" / "scam-identifiers.md").read_text(encoding="utf-8")
        assert scam.count("`9876543210`") == 1 and "| 2 |" in scam, scam
        private = (base / "wiki" / "contacts" / "private-contacts.md").read_text(encoding="utf-8")
        assert "`9123456789`" in private and "`9876543233`" in private, private
        assert "98XXXXXX33" not in private
        private_rows = (base / "wiki" / "contacts" / "private-contacts.csv").read_text(encoding="utf-8")
        assert "9123456789,phone,1," in private_rows and "9876543233,phone,1," in private_rows
        official = (base / "wiki" / "contacts" / "official-contacts.md").read_text(encoding="utf-8")
        assert "`1800-120-1740`" in official
        rows = (base / "wiki" / "contacts" / "scam-identifiers.csv").read_text(encoding="utf-8").splitlines()
        assert rows[0].startswith("identifier,") and rows[1].startswith("9876543210,phone,2,")
        assert "contacts/official-contacts.md" in (base / "wiki" / "index.md").read_text(encoding="utf-8")
        assert "contacts/private-contacts.md" in (base / "wiki" / "index.md").read_text(encoding="utf-8")
        assert (base / "wiki" / "companies" / "npci.md").exists()

        # Run again: only the failed article is retried, nothing is duplicated.
        seen = []
        wiki_update.ask_model = lambda *a: seen.append(a[4]) or GOOD
        assert wiki_update.main(args) == 0
        assert len(seen) == 1 and "# bad" in seen[0]
        assert topics[0].read_text(encoding="utf-8").count("- **") == 5

        # A re-fetched article replaces its old file: the old entry disappears.
        old = next(base.glob("raw/????/??/??/fresh-*.md"))
        old.unlink()
        assert wiki_update.main(args) == 0
        assert topics[0].read_text(encoding="utf-8").count("- **") == 4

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
