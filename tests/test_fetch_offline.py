"""Offline test of page fetching: PDFs in pages and as links, page dates and feed dates. No network."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crawler import discover, fetch  # noqa: E402

VIEWER = """<html><head><title>Board | New rule</title></head><body><h1>New rule</h1><div class='date'><h5>Dec 23, 2026</h5></div>
<iframe src='../../../web/?file=https://www.example.gov/docs/rule.pdf' title="New rule"></iframe></body></html>"""
PAGE = "https://www.example.gov/legal/circulars/dec-2026/new-rule_1.html"


class _Res:
    def __init__(self, text="", data=b"", status=200, ctype="text/html", url=PAGE):
        self.text, self.data, self.status_code, self.url = text, data, status, url
        self.headers = {"Content-Type": ctype}

    def iter_content(self, size):
        yield from (self.data[i:i + size] for i in range(0, len(self.data), size))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def main() -> int:
    ok = True

    def check(name, got, want):
        nonlocal ok
        good = got == want
        ok &= good
        print(("ok   " if good else "FAIL ") + name + ("" if good else f": got {got!r}, want {want!r}"))

    pdf = lambda tag: fetch.embedded_pdf(tag, PAGE)  # noqa: E731
    check("pdf behind a viewer", pdf(VIEWER), "https://www.example.gov/docs/rule.pdf")
    check("pdf framed directly", pdf('<embed type="application/pdf" src="/a/b.PDF?x=1&amp;y=2">'),
          "https://www.example.gov/a/b.PDF?x=1&y=2")
    check("pdf in an object", pdf("<object data='b.pdf'></object>"), "https://www.example.gov/legal/circulars/dec-2026/b.pdf")
    check("a video frame is not a pdf", pdf('<iframe src="https://video.example/embed/1"></iframe>'), None)
    check("a plain link is not an embedded pdf", pdf('<a href="/a.pdf">annex</a>'), None)
    check("other schemes are refused", pdf('<iframe src="file:///c:/a.pdf"></iframe>'), None)

    f = fetch.Fetcher({"user_agent": "test", "per_domain_delay_sec": 0})
    asked, allowed = [], [True]
    f.allowed = lambda url: allowed[0]
    replies = {PAGE: _Res(VIEWER), "https://www.example.gov/docs/rule.pdf": _Res(data=b"%PDF-1.7 ...", ctype="application/pdf")}

    def get(url, **k):
        asked.append(url)
        return replies[url]
    f.session.get = get
    real, fetch.pdf_text = fetch.pdf_text, lambda data: "The rule applies to all brokers. " * 40
    page = f.fetch(PAGE)
    check("the pdf's text is the article", (page["ok"], "The rule applies to all brokers." in page["text"]), (True, True))
    check("the page's own date is kept", page["date"], "2026-12-23")
    allowed[0] = False
    check("robots.txt also covers the pdf", ("rule applies" in f.fetch(PAGE)["text"], asked[-1]), (False, PAGE))
    allowed[0] = True
    replies["https://www.example.gov/docs/rule.pdf"] = _Res(data=b"<html>login</html>")
    check("not really a pdf", "login" in f.fetch(PAGE)["text"], False)
    replies["https://www.example.gov/docs/rule.pdf"] = _Res(data=b"%PDF" + b"0" * (fetch.PDF_MAX_BYTES + 1))
    check("too large", "rule applies" in f.fetch(PAGE)["text"], False)
    article = "<html><body><article>" + "".join(
        f"<p>Branch {n} of the bank reported a profit of {n * 7} crore for the quarter on Monday.</p>" for n in range(1, 31))
    replies[PAGE] = _Res(article + "</article><iframe src='/annex.pdf'></iframe></body></html>")
    asked.clear()
    f.fetch(PAGE)
    check("a full article does not open its annex", asked, [PAGE])

    # A link that is itself a PDF.
    direct = "https://www.example.gov/circular-123"
    def link(**res):
        replies[direct] = _Res(url=direct, **res)
        return f.fetch(direct)
    got = link(data=b"%PDF-1.7 ...", ctype="application/pdf")
    check("a direct pdf is read, and has no date of its own here", (got["ok"], "all brokers" in got["text"], got["final_url"], got["date"]),
          (True, True, direct, ""))
    check("a pdf sent as a plain download", link(data=b"%PDF-1.7 ...", ctype="application/octet-stream")["ok"], True)
    check("another kind of file", link(data=b"PK" * 2000, ctype="application/zip"),
          {"ok": False, "error": "not a web page or PDF (application/zip)"})
    check("a direct pdf over the size limit", link(data=b"%PDF" + b"0" * (fetch.PDF_MAX_BYTES + 1), ctype="application/pdf"),
          {"ok": False, "error": "PDF too large"})
    fetch.pdf_text = real

    # Real PDF files, made here.
    import datetime as dt
    import io
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    def make(*pages, made=None):
        w = PdfWriter()
        for words in pages or ("",):
            sheet = w.add_blank_page(600, 800)
            s = DecodedStreamObject()       # each line of `words` is a line on the page
            s.set_data(("BT /F1 12 Tf 50 700 Td " + " 0 -20 Td ".join(f"({x}) Tj" for x in words.split("\n")) + " ET").encode())
            sheet[NameObject("/Contents")] = w._add_object(s)
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            sheet[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        w.add_metadata({"/CreationDate": made} if made else {})
        out = io.BytesIO()
        w.write(out)
        return out.getvalue()
    got = link(data=make("All UPI apps must comply.", made="D:20261223200000Z"), ctype="application/pdf")
    check("a real pdf: text, and its day in India", (got["text"], got["date"], got["date_from"]),
          ("All UPI apps must comply.", "2026-12-24", "pdf_file"))
    got = link(data=make(made="D:20261223100000+05'30'"), ctype="application/pdf")
    check("a scan gives a clear reason", (got["ok"], got["error"], got["date"]),
          (False, "PDF has no readable text (a scan?)", "2026-12-23"))
    later = (dt.datetime.now() + dt.timedelta(days=3)).strftime("D:%Y%m%d%H%M%S")
    check("page numbers go, and a sentence over two pages is whole again",
          fetch.pdf_text(make("1\nHousing loan up to", "2\nRs 20,000 per beneficiary.\nNext point", "goes on.\n- 3 -", "The end.\nPage 4 of 4")),
          "Housing loan up to Rs 20,000 per beneficiary.\n\nNext point goes on.\n\nThe end.")
    check("other numbers stay", fetch.pdf_text(make("The limit is\n5", "15000\nrupees, clause\n2.1")), "The limit is 5 15000 rupees, clause 2.1")

    # A site that asks for a human check.
    asks = ("<html><body><p>This question is for testing whether you are a human visitor and to prevent automated spam "
            "submission.</p><p>What code is in the image?</p></body></html>")
    replies[PAGE] = _Res(asks)
    check("a human check is named", f.fetch(PAGE), {"ok": False, "error": fetch.HUMAN_CHECK})
    replies[PAGE] = _Res(article + "<p>Sites use puzzles to verify you are human.</p></article></body></html>")
    check("an article about human checks is an article", f.fetch(PAGE)["ok"], True)
    check("no date, a future date, a broken file", [fetch.pdf_date(x) for x in (make("a"), make("a", made=later), b"%PDF broken")], [""] * 3)
    check("a broken pdf gives no text", fetch.pdf_text(b"%PDF-1.7 broken"), "")

    day = lambda s: (d := discover._day_only(s)) and d.isoformat()  # noqa: E731
    check("day with zone", day("24 Dec, 2026 +0530"), "2026-12-24T23:59:00+05:30")
    check("day without zone", day("4 December 2026"), "2026-12-04T23:59:00+05:30")
    check("weekday first, other zone", day("Thu, 24 Dec 2026 -0500"), "2026-12-24T23:59:00-05:00")
    check("not a date", [day(s) for s in (None, "", "soon", "31 Feb 2026", "24 Foo 2026")], [None] * 5)
    print("ALL TESTS PASSED" if ok else "SOME TESTS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
