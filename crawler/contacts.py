"""Find phone numbers, emails, UPI IDs and scam websites in article text.

Each item is labelled from the words around it:

  official       helplines, grievance/nodal officers, press and investor
                 contacts, regulator and company addresses -> kept in full
  scam_reported  identifiers the story says were used in a scam or fraud
                 -> kept in full
  private        anything else, such as a person named in the story
                 -> masked (98XXXXXX10, r***@gmail.com); the full value
                 is never stored

Websites are only kept when the text around them is about a scam or an
official channel; a website on its own is not a contact.
"""
from __future__ import annotations

import re

WINDOW = 120  # characters either side used to judge the context

# Strong scam words beat official words ("fraudsters posing as customer care").
STRONG_SCAM = re.compile(
    r"fraudster|scammer|con ?man|con ?men|cheater|impersonat|posing as|posed as|pretend|"
    r"\bfake\b|fraudulent|phishing|cheated|duped|lured|swindl|extort|sextortion|"
    r"digital arrest|\bmule|spoof|hacked|siphon|scam (?:call|number|site|website|link|message)|"
    r"used (?:the|a|his|her) (?:number|mobile|phone|email|upi id|account)|"
    r"(?:received|got) (?:a )?(?:call|message|whatsapp|sms) from|called (?:from|him|her|them|the victim)|"
    r"sent (?:a |him |her |them )?(?:link|message|qr)|transferred .{0,40} to (?:the )?(?:upi id|account)",
    re.I)
WEAK_SCAM = re.compile(r"\bscams?\b|fraud|cyber ?crime|cheating|blackmail|ponzi|duping", re.I)
OFFICIAL = re.compile(
    r"helpline|help line|toll[- ]?free|customer (?:care|service|support)|call cent(?:re|er)|"
    r"grievance|nodal|ombudsman|complaints? (?:can|may|should)|lodge|register (?:a )?complaint|"
    r"\breport(?:ed)? (?:it |them |such |the )?(?:at|on|to|via)\b|\bdial\b|reach (?:out|us)|write to|"
    r"e-?mail (?:us|at|to)|contact (?:us|at|on|number|details)|for (?:more )?(?:media |press )?(?:queries|enquiries|inquiries|details|information)|"
    r"\bpress\b|\bmedia\b|spokesperson|investor (?:relations|grievance|services)|"
    r"\bsupport\b|helpdesk|help desk|cyber (?:cell|crime portal|police)|police station|"
    r"sanchar saathi|chakshu|cybercrime\.gov\.in|contact details|contact information|"
    r"registrar|compliance officer|company secretary|registered office|corporate office|head office|"
    r"lead manager|book running|merchant banker",
    re.I)

ROLE_EMAIL = re.compile(
    r"^(?:info|support|help|helpdesk|care|customercare|customer\.?care|customerservice|cs|service|services|"
    r"grievances?|nodal(?:officer)?|press|media|pr|communications?|corpcomm|corp\.?comm|investors?|ir|"
    r"contact|contactus|enquir(?:y|ies)|quer(?:y|ies)|complaints?|feedback|ombudsman|cgm\w*|cms|"
    r"secretarial|compliances?|secretary|cosec|legal|ceo|office|admin|hello|team|editor|newsroom|"
    r"ipo|registrar|rta|einward\w*|grievance\w*|investor\w*|shareholder\w*|accounts?|finance|sales|marketing)"
    r"(?:[._-]\w+)?$",
    re.I)
# "username@oksbi", "yourname@gmail.com": example formats, not anyone's address.
PLACEHOLDER = re.compile(
    r"^(?:user|username|user\.name|your|yourname|your[._-]?name|your[._-]?(?:id|upi|upiid|vpa|email|mail|mobile|number)|"
    r"name|fullname|mobile|mobileno|mobilenumber|mobile[._-]?number|phone|phoneno|phonenumber|number|xyz|abc|abcd|"
    r"example|test|sample|demo|someone|somebody|john\.?doe|jane\.?doe|upiid|vpa|id|handle|xxxx+|x+)$",
    re.I)
PLACEHOLDER_DOMAIN = re.compile(r"^(?:example\.(?:com|org|net|in)|domain\.com|email\.com|yourdomain\.\w+|company\.com)$", re.I)
MAX_URL_PATH = 30  # longer paths are links to articles (citations), not scam sites

FREE_MAIL = {"gmail.com", "yahoo.com", "yahoo.co.in", "outlook.com", "hotmail.com", "live.com",
             "rediffmail.com", "rediff.com", "ymail.com", "icloud.com", "protonmail.com", "proton.me",
             "aol.com", "zoho.com", "mail.com", "gmx.com"}
OFFICIAL_DOMAIN = re.compile(r"(?:\.gov\.in|\.nic\.in|\.gov|npci\.org\.in|rbi\.org\.in|sebi\.gov\.in|"
                             r"bharat-connect\.com|bhimupi\.org\.in)$", re.I)

_NOT_DIGIT_BEFORE = r"(?<![\w.,/₹$+-])"
_NOT_DIGIT_AFTER = r"(?![\w/-]|[.,]\d)"
PHONE_PATTERNS = [
    # toll-free / shared-cost: 1800-120-1740, 1800 1234 5678, 1860 500 1234
    re.compile(_NOT_DIGIT_BEFORE + r"(18[06]0[\s-]?\d{2,4}[\s-]?\d{3,4})" + _NOT_DIGIT_AFTER),
    # Indian mobile: +91 98765 43210, 098765-43210, 9876543210
    re.compile(_NOT_DIGIT_BEFORE + r"((?:\+91[\s-]?|0091[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5})" + _NOT_DIGIT_AFTER),
    # Indian landline with a separator after the STD code: 022-2659 6000, +91 22 2659 6000
    re.compile(_NOT_DIGIT_BEFORE + r"((?:\+91[\s-]?|0)\d{2,4}[\s-]\d{3,4}[\s-]?\d{3,5})" + _NOT_DIGIT_AFTER),
    # international: +1 202 452 3000, +44 (0)20 7601 4444
    re.compile(r"(?<![\w+])(\+(?!91)[1-9]\d{0,2}[\s-]?(?:\(0\))?[\s-]?\(?\d{1,4}\)?[\s-]?\d{3,4}[\s-]?\d{3,5})" + _NOT_DIGIT_AFTER),
]
# Short helplines such as 1930 or 14448 only count right after a helpline word.
SHORT_CODE = re.compile(r"(?:helpline|help line|toll[- ]?free|dial(?:ling)?|call(?:ing)?)(?: number| no\.?)?"
                        r"(?: on| at)?[\s:-]{1,3}(\d{3,6})\b", re.I)

EMAIL = re.compile(r"(?<![\w.+-])([\w.+-]{1,64}@(?:[a-z0-9-]+\.)+[a-z]{2,24})\b", re.I)
UPI_ID = re.compile(r"(?<![\w.+-])([\w.-]{2,64}@[a-z][a-z0-9]{1,30})(?![\w-]|\.[a-z])", re.I)
WEBSITE = re.compile(r"(?<![\w@.-])((?:https?://)?(?:www\.)?[a-z0-9][a-z0-9-]{1,62}(?:\.[a-z0-9-]{2,62})*"
                     r"\.(?:com|in|co\.in|net|org|org\.in|info|xyz|online|site|top|app|live|shop|link|io|"
                     r"click|club|store|vip|cc|tk|me|pro|biz|buzz|icu)(?:/[^\s)\]\"'<>]*)?)(?![\w-])",
                     re.I)

# "name [at] rbi [dot] org [dot] in" -> "name@rbi.org.in"
_AT = re.compile(r"\s*(?:\[at\]|\(at\)|\{at\}|\s\[@\]\s)\s*", re.I)
_DOT = re.compile(r"\s*(?:\[dot\]|\(dot\)|\{dot\})\s*", re.I)


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def _phone_key(s: str) -> str:
    d = _digits(s)
    if s.strip().startswith("+") and not s.strip().startswith("+91"):
        return "+" + d
    if len(d) > 10 and (d.startswith("91") or d.startswith("0")):
        d = d[-10:] if d[-10] in "6789" else d.lstrip("0").removeprefix("91")
    return d.lstrip("0") if not d.startswith("18") else d


def mask(kind: str, value: str) -> str:
    if kind == "phone":
        d = _digits(value)
        return d[:2] + "X" * max(len(d) - 4, 1) + d[-2:]
    local, _, domain = value.partition("@")
    return f"{local[:1]}***@{domain}"


def _context(text: str, start: int, end: int, size: int = WINDOW) -> str:
    """Words around a match, trimmed to the sentence where possible."""
    a, b = max(0, start - size), min(len(text), end + size)
    left, right = text[a:start], text[end:b]
    cut = max(left.rfind(". "), left.rfind("\n"))
    if cut != -1:
        left = left[cut + 1:]
    stops = [i for i in (right.find(". "), right.find("\n")) if i != -1]
    if stops:
        right = right[:min(stops) + 1]
    return " ".join((left + text[start:end] + right).split())


_LABEL_LINE = re.compile(r"^\s*[-*•]?\s*(?:phone|tel|telephone|mobile|mob|cell|contact(?: no\.?| number)?|"
                         r"e-?mail|fax|whatsapp|website|web|toll[- ]?free)\b[^:\n]{0,20}[:\-]", re.I)


def _block_context(text: str, start: int) -> str:
    """Up to three lines above a 'Phone: ...' / 'Email: ...' line, where a
    heading such as 'Company Contact Details' says whose contact it is."""
    ls = text.rfind("\n", 0, start) + 1
    le = text.find("\n", start)
    line = text[ls:le if le != -1 else len(text)]
    if not (_LABEL_LINE.match(line) or len(line.strip()) < 60):
        return ""
    above = [x.strip() for x in text[max(0, ls - 400):ls].splitlines() if x.strip()][-3:]
    return " ".join(x for x in above if len(x) <= 120)


def _category(kind: str, value: str, ctx: str) -> str:
    if STRONG_SCAM.search(ctx):
        return "scam_reported"
    if kind == "email":
        local, _, domain = value.lower().partition("@")
        if ROLE_EMAIL.match(local) or OFFICIAL_DOMAIN.search(domain):
            return "official"
    if kind == "phone" and _digits(value).startswith(("1800", "1860")):
        return "official"
    if kind == "website" and OFFICIAL_DOMAIN.search(re.sub(r"^https?://|/.*$", "", value.lower())):
        return "official"
    if OFFICIAL.search(ctx):
        return "official"
    if WEAK_SCAM.search(ctx) and kind != "website":
        return "scam_reported"
    return "private"  # websites: dropped unless clearly official or clearly a scam


def _same_site(domain: str, source_domain: str) -> bool:
    """True for the publisher's own addresses (newsletter, feedback, ads)."""
    if not source_domain:
        return False
    base = ".".join(source_domain.lower().removeprefix("www.").split(".")[-2:])
    if base in ("co.in", "org.in", "gov.in", "com.au", "co.uk"):
        base = ".".join(source_domain.lower().split(".")[-3:])
    return domain.lower() == base or domain.lower().endswith("." + base)


def extract(text: str, source_domain: str = "") -> list[dict]:
    """Contacts found in the text, in order of first appearance.

    Each item: {type, value, category, context?}. `type` is phone, email,
    upi_id or website. Private items are masked and carry no context, so
    the person's details are not kept next to their name.
    """
    if not text:
        return []
    text = _DOT.sub(".", _AT.sub("@", text))
    found: list[tuple[int, str, str, int]] = []   # (pos, kind, value, end)
    taken: list[range] = []

    def add(kind: str, m: re.Match, group: int = 1) -> None:
        s, e = m.span(group)
        if any(s in r or (e - 1) in r for r in taken):
            return
        taken.append(range(s, e))
        found.append((s, kind, m.group(group).strip(), e))

    for m in EMAIL.finditer(text):
        add("email", m)
    for m in UPI_ID.finditer(text):
        add("upi_id", m)
    for pat in PHONE_PATTERNS:
        for m in pat.finditer(text):
            if 8 <= len(_digits(m.group(1))) <= 15:
                add("phone", m)
    for m in SHORT_CODE.finditer(text):
        add("phone", m)
    for m in WEBSITE.finditer(text):
        add("website", m)

    out: list[dict] = []
    seen: set[str] = set()
    for pos, kind, value, end in sorted(found):
        value = value.rstrip(".")
        if kind in ("email", "upi_id", "website"):
            value = value.lower()
        if kind == "email" and _same_site(value.partition("@")[2], source_domain):
            continue
        if kind in ("email", "upi_id"):
            local, _, domain = value.partition("@")
            if PLACEHOLDER.match(local) or PLACEHOLDER_DOMAIN.match(domain):
                continue  # example format in a how-to article
        if kind == "website":
            host = re.sub(r"^https?://|/.*$", "", value)
            path = re.sub(r"^(?:https?://)?[^/]+", "", value)
            if _same_site(host, source_domain) or host.startswith(("news.google.", "t.co")):
                continue
            if len(path) > MAX_URL_PATH:
                continue  # a link to another article (citation), not a scam site
        ctx = _context(text, pos, end)
        cat = _category(kind, value, f"{_block_context(text, pos)} {ctx}")
        if kind == "website" and cat == "private":
            continue  # a website mentioned in passing is not a contact
        key = f"{kind}:{_phone_key(value) if kind == 'phone' else value}"
        if key in seen:
            continue
        seen.add(key)
        if cat == "private":
            out.append({"type": kind, "value": mask(kind, value), "category": "private"})
        else:
            out.append({"type": kind, "value": value, "category": cat, "context": ctx[:300]})
    return out
