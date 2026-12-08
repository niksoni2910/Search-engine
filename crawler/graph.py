"""Keeping the entity graph tidy as it grows.

The model names the organisations in an article and the relations between
them in its own words. Left as they are, every run adds new spellings of the
same name ("KFin Technologies Limited", "KFin Technologies") and new wordings
of the same relation ("will stop SMS alerts for", "discontinues SMS alerts
for"), so links never add up. This module:

  - gives the model a fixed list of relation types (RELATION_TYPES) and maps
    any other wording onto that list (normalise_relation);
  - rejects things that are not names ("Rs 2,000", "fintech firms",
    "Aug 1, 2026") (name_problem);
  - tidies names and gives each one a matching key, so spelling variants
    become one node (tidy_name, name_key, acronym_of).
"""
from __future__ import annotations

import re
import unicodedata

# The relation types, in the words the wiki and the answers use.
RELATION_TYPES = {
    "partnered with": "partnership, tie-up, MoU, alliance, joint launch, linking two systems",
    "acquired": "bought, took over or merged with",
    "invested in": "invested, took a stake, led or joined a funding round, lent to",
    "launched": "launched, introduced, rolled out, built or developed a product, service or scheme",
    "listed on": "listed shares on an exchange, filed an IPO prospectus with",
    "regulates": "is the regulator or supervisor of",
    "issued rules for": "issued rules, directions, guidelines, circulars or a framework for",
    "approved": "approved, licensed, authorised or cleared",
    "directed": "ordered, asked, urged or advised (someone to do something)",
    "penalised": "fined or imposed a penalty on",
    "took action against": "investigated, arrested, sued, prosecuted, raided or filed a case against",
    "banned": "banned, barred, blocked or suspended",
    "warned about": "warned about, flagged or raised concerns about",
    "changed terms for": "changed prices, fees, rates, limits or services for (stopped, cut, raised, waived)",
    "uses": "uses, adopted, integrated, accepts, is a customer of",
    "supports": "supports, enables, provides a service to, acts as an agent or manager for",
    "competes with": "competes with",
    "part of": "is a subsidiary, unit, member or part of; owned or operated by",
    "leads": "a person who heads, founded, chairs or is CEO/governor of",
    "works at": "a person who works at or holds a role at",
    "appeared at": "spoke at, hosted, attended or took part in an event",
    "affected by": "suffered losses, an attack, an outage or harm from",
    "published": "published a report, data, research or an article about",
    "announced": "announced, plans or proposes something about",
    "related to": "any other link (say what in `detail`)",
}

# Relations that read the same both ways: stored in one order so they add up.
SYMMETRIC = {"partnered with", "competes with"}

_I = re.I
# Checked first: passive wording and special cases (pattern, relation, swap subject and object?)
_PASSIVE = [
    (r"\b(developed|built|launched|created|introduced|founded) by\b", "launched", True),
    (r"\b(operated|managed|owned|run|administered|controlled) by\b", "part of", False),
    (r"\b(backed|funded|financed) by\b", "invested in", True),
    (r"\b(regulated|supervised|licensed) by\b", "regulates", True),
    (r"\b(directed|ordered|asked|urged|advised) by\b", "directed", True),
    (r"\b(fined|penali[sz]ed) by\b", "penalised", True),
    (r"\b(acquired|bought) by\b", "acquired", True),
    (r"\bused by\b", "uses", True),
    (r"\b(arrested|probed|investigated|sued|charged|detained|prosecuted) by\b", "took action against", True),
    (r"\b(affected|hit|impacted|disrupted|targeted) by\b", "affected by", False),
    (r"\breceived (funds|funding|investment|money) from\b", "invested in", True),
    # Specific wordings that the general rules below would misread.
    (r"lead manager|book running|registrar|supply order|\bsuppl(ies|ier)\b|\bwins? (a |an )?(\w+ )?(order|contract)",
     "supports", False),
    (r"^(breached|hacked|attacked)\b", "affected by", True),
    (r"^(currently )?uses?\b", "uses", False),
    (r"partner at|president of .* at\b|^no longer works", "works at", False),
    (r"^spoke|^addressed\b|^hosted", "appeared at", False),
    (r"shareholder", "invested in", False),
]
_ACTIVE = [
    ("penalised", r"\bfine[sd]?\b|penalt|penali[sz]"),
    ("took action against", r"arrest|detain|prosecut|convict|\bsue[sd]?\b|lodged|\bfir\b|probe|investigat|"
                            r"\braid|charge[sd]? (with|against)|enforcement against|proceedings against|"
                            r"adjudication|petition against|front-?ran|crack(ed)? down|seiz"),
    ("banned", r"\bban(s|ned)?\b|prohibit|\bbarr?ed\b|blocked|suspend"),
    ("acquired", r"acqui|takeover|took over|merg|\bbought\b|\bbuys?\b"),
    ("invested in", r"invest|\bstake\b|funding round|backed|provided financing|financ(ed|ing) for|\blent\b"),
    ("partnered with", r"partner|tie[sd]?[- ]?up|tied up|collaborat|alliance|\bmou\b|agreement|teamed|"
                       r"joined hands|in talks|discussions with|linked with|\blinks?\b"),
    ("listed on", r"\blist(ed|ing)? on\b|\bipo\b|prospectus|drhp|offer document"),
    ("published", r"publish|\breport(s|ed)? (on|data)|releas\w* (a |an |its )?(report|paper|data|survey|study|"
                  r"figures|research|speech)|survey|research|data (for|on)|article|interview|cited|stated"),
    ("regulates", r"^(is the )?regulat(es|or)|supervis|oversee|administers"),
    ("issued rules for", r"\brules?\b|guideline|direction|circular|regulation|framework|mandat|\brequir|"
                         r"prescrib|\bnorms?\b|finalis|draft|notif|amend|\beased\b|relax|tighten|directive|"
                         r"enacted|guidance|advisory|order concerning"),
    ("approved", r"approv|cleared|\bgrant|licen[cs]|authori[sz]|\bnod\b|sanction|registered"),
    ("directed", r"direct|\border|instruct|\basked\b|\burged?\b|advis|called (for|on)|recommend|request"),
    ("warned about", r"warn|caution|flag|red flag|concern|alerted"),
    ("launched", r"launch|introduc|rolled out|roll out|unveil|debut|goes live|went live|\bstarted\b|"
                 r"\bbuilt\b|\bdevelop|\bcreated\b|inaugurated (a|the)? ?(service|scheme|app)"),
    ("changed terms for", r"\bstop|discontinu|waiv|revis|\bcut|hike|raised (the )?(repo|rate|price|fee)|"
                          r"lower|increas|reduc|\bfees?\b|charge|surcharge|\bprice|\brates?\b|limits?\b|"
                          r"\bcap(s|ped)?\b|threshold|shut down|withdr"),
    ("leads", r"\bceo\b|chair|\bheads?\b|founder|\bfounded\b|governor|managing director|\bmd\b|\bleads?\b|"
              r"\bled\b|president of|chief executive"),
    ("works at", r"works? (for|at)|employee|chief economist|\bjoined\b|appointed|economist at|"
                 r"partner at|official (at|of)|officer (at|of)"),
    ("part of", r"subsidiary|unit of|part of|member of|\bowned\b|parent|arm of|division of|under aegis"),
    ("competes with", r"compet|rival"),
    ("appeared at", r"spoke|speech|address|keynote|attended|participat|hosted|hosting|inaugurat|"
                    r"celebrat|featured"),
    ("affected by", r"affected|\bhit\b|suffer|loss|breach|attack|hack|outage|disrupt|victim"),
    ("uses", r"\buses?\b|using|adopt|deploy|integrat|accept|customer of|relies|relied|depend|onboard|"
             r"switch(ed)? to|migrat|holds account"),
    ("supports", r"support|promot|facilitat|enabl|\bhelps?\b|assist|provid|serv(es|ed) as|acts? as|"
                 r"registrar|lead manager|handles|process(es|ed)|manages|operates|administer|offers"),
    ("announced", r"announc|\bplans?\b|propos|consider|confirm|intend|expect|target|\baims?\b|\bwill\b|"
                  r"set (a )?target"),
]
_PASSIVE_RE = [(re.compile(p, _I), rel, swap) for p, rel, swap in _PASSIVE]
_ACTIVE_RE = [(rel, re.compile(p, _I)) for rel, p in _ACTIVE]


def normalise_relation(verb: str) -> tuple[str, bool]:
    """Model wording -> (relation type, swap subject and object?)."""
    v = " ".join(str(verb or "").lower().replace("_", " ").split())
    if v in RELATION_TYPES:
        return v, False
    for pat, rel, swap in _PASSIVE_RE:
        if pat.search(v):
            return rel, swap
    for rel, pat in _ACTIVE_RE:
        if pat.search(v):
            return rel, False
    return "related to", False


# ---------- names ----------
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_NOT_A_NAME = [
    re.compile(r"^[₹$€£¥%+\-.,]|^\d[\d,.]*(?:st|nd|rd|th|%)?(?:\s|$|-)"),  # "50 basis points", "2018" (not "1LINK")
    re.compile(r"(?:\b(?:rs\.?|inr|usd)\s*[\d,.]+|[₹$€£]\s?[\d,.]+|\b\d+(?:\.\d+)?\s?(?:%|percent|per cent|"
               r"crore|lakh|billion|million|bps|basis points)\b)", _I),   # amounts anywhere
    re.compile(rf"^{_MONTH}\s+\d{{1,2}}\b|\b\d{{1,2}}\s+{_MONTH}\s+\d{{4}}\b", _I),  # dates
]
# Single words that are categories, not names.
_GENERIC = {"police", "government", "users", "banks", "lenders", "customers", "investors", "fraudsters",
            "officials", "regulators", "merchants", "consumers", "court", "high court", "ministry",
            "the government", "india inc", "companies", "fintechs", "nbfcs", "experts", "analysts", "sources"}
# Lower-case words allowed inside a name ("Bank of India", "Ministry of Finance").
_JOINERS = {"of", "and", "for", "the", "in", "on", "de", "del", "da", "la", "&", "to", "at", "a", "an",
            "e", "y", "von", "van", "der"}
# Lower-case last words that still end a real place name ("Jehanabad toll plaza").
_PLACE_ENDINGS = {"plaza", "port", "airport", "police", "station", "district", "expressway", "highway"}
# Trailing words that describe the thing rather than name it ("Udyam portal").
_TRAILING_KIND = re.compile(r"\s+(?:portal|scheme|app|application|platform|system|pilot|website|initiative|"
                            r"programme|program|facility|ipo)$", _I)
_ROLE_PREFIX = re.compile(
    r"^(?:(?:RBI|SEBI|NPCI|IMF|US|U\.S\.|Indian|Union|Former|former)\s+)*(?:Deputy\s+|Chief\s+|Executive\s+)?"
    r"(?:Governor|Prime Minister|Finance Minister|Minister|Postmaster General|Chief Minister|Chairman|"
    r"Chairperson|Chair|CEO|MD|President|Director|Secretary|Commissioner|Dr\.?|Shri|Smt\.?|Mr\.?|Ms\.?|Mrs\.?)"
    r"\s+(?=[A-Z])")
_LEGAL_SUFFIX = re.compile(r"(?:[\s,]+(?:Pvt\.?|Private|Ltd\.?|Limited|Inc\.?|plc|PLC|Corp\.?|LLC|L\.L\.C\.|LLP|"
                           r"PLLC|Pte\.?|Sdn\.? Bhd\.?|B\.V\.|AG|SA|S\.A\.|GmbH|N\.V\.|Co\.))+\.?$", re.I)
_DOMAIN = re.compile(r"^([A-Za-z][\w-]+)\.(?:com|in|co\.in|org|net|io)$")


def tidy_name(name: str) -> str:
    """'RBI Deputy Governor Swaminathan J.' -> 'Swaminathan J.';
    'KFin Technologies Limited' -> 'KFin Technologies'; 'Amazon.in' -> 'Amazon';
    'Udyam portal' -> 'Udyam'."""
    n = " ".join(str(name or "").replace("’", "'").split()).strip(" ,;:")
    n = re.sub(r"\s*\((?:India|india)\)", "", n)           # "Goldman Sachs (India) Securities"
    n = re.sub(r"\s+in India$", "", n)
    n = _ROLE_PREFIX.sub("", n)
    for _ in range(2):
        n = _LEGAL_SUFFIX.sub("", n).strip(" ,.")
        n = _TRAILING_KIND.sub("", n).strip(" ,.")
    m = _DOMAIN.match(n)
    if m:
        n = m.group(1)
    if re.match(r"^the\s+\S", n, _I) and len(n.split()) > 2:
        n = n[4:]
    return n


def name_problem(name: str) -> str | None:
    """Why this is not a usable name (or None if it is)."""
    n = tidy_name(name)
    if len(n) < 2:
        return "empty"
    if len(n) > 120 or len(n.split()) > 14:
        return "too long"
    for pat in _NOT_A_NAME:
        if pat.search(n):
            return "amount or date"
    if n.lower() in _GENERIC:
        return "category, not a name"
    words = n.split()
    first, last = words[0], words[-1]
    # A name starts and ends with a capital or digit ("Bank of India", "EPFO 3.0");
    # "fintech firms", "AI agents", "Iran war" are descriptions.
    def lower_word(w):
        return w[0].islower() and not any(c.isupper() for c in w[1:])   # "eKYC", "e-RUPI" are names
    if lower_word(first) or (len(words) > 1 and lower_word(last) and last not in _JOINERS
                             and last not in _PLACE_ENDINGS):
        return "description, not a name"
    if last not in _PLACE_ENDINGS and \
            sum(1 for w in words if lower_word(w) and w.lower() not in _JOINERS) > len(words) // 2:
        return "description, not a name"
    return None


def name_key(name: str) -> str:
    """Matching key: same key = same node. Case, accents, punctuation, legal
    suffixes and word order of initials ('J Swaminathan' = 'Swaminathan J.')
    are ignored."""
    n = unicodedata.normalize("NFKD", tidy_name(name))
    n = "".join(c for c in n if not unicodedata.combining(c)).lower().replace("&", " and ")
    words = re.findall(r"[a-z0-9]+", n)
    if words and words[0] == "the" and len(words) > 1:
        words = words[1:]
    if any(len(w) == 1 and w.isalpha() for w in words) and len(words) <= 4:
        words = sorted(words)          # a person's name with initials, in any order
    return " ".join(words)


def acronym_of(short: str, long: str) -> bool:
    """'GVMC' is the acronym of 'Greater Visakhapatnam Municipal Corporation'."""
    if not (2 <= len(short) <= 8 and short.isupper() and short.isalpha()):
        return False
    words = [w for w in re.findall(r"[A-Za-z]+", long) if w.lower() not in _JOINERS]
    return len(words) >= 2 and "".join(w[0] for w in words).upper() == short
