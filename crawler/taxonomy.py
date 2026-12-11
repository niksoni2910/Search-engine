"""Shared domain and entity hierarchy rules for saving raw articles and building the wiki."""
from __future__ import annotations

import re

DOMAINS = (
    ("Payments", "payments"),
    ("Fraud & Cybersecurity", "fraud-and-cybersecurity"),
    ("Policy & Regulation", "policy-and-regulation"),
    ("Companies & Markets", "companies-and-markets"),
    ("Global Finance", "global-finance"),
    ("Financial Services & Technology", "financial-services-and-technology"),
)
DOMAIN_SLUGS = dict(DOMAINS)
DOMAIN_ORDER = {name: i for i, (name, _) in enumerate(DOMAINS)}

DOMAIN_RULES = (   # (domain, text pattern); earlier matches take precedence
    ("Fraud & Cybersecurity", re.compile(
        r"\b(fraud|scam|cyber|phishing|breach|hack\w*|ransomware|mule|digital arrest)\b")),
    ("Policy & Regulation", re.compile(
        r"\b(regulat\w*|compliance|circular|guideline|policy|notification|directive|"
        r"legislation|law|bill|rules?|court|penalt\w*|ban)\b")),
    ("Companies & Markets", re.compile(
        r"\b(ipo|funding|acquisition|acquires?|merger|investment|valuation|drhp|"
        r"raises|stake|shares?|results|profit)\b")),
    ("Payments", re.compile(
        r"\b(upi|rupay|fastag|netc|imps|nach|aeps|bbps|payments?|remittance|wallets?|cards?)\b")),
)

FALLBACK_TOPIC = {
    "Fraud & Cybersecurity": "Fraud and security",
    "Policy & Regulation": "Financial rules and compliance",
    "Companies & Markets": "Corporate activity",
    "Global Finance": "International developments",
    "Payments": "Payments and transfers",
    "Financial Services & Technology": "Fintech and technology",
}

ENTITY_KIND_SLUGS = {
    "organisation": "organisations",
    "npci group": "organisations",
    "regulator": "regulators",
    "product": "products",
    "npci product": "products",
    "payment system": "products",
    "person": "people",
    "law": "laws",
    "circular": "circulars",
    "scam identifier": "scam-identifiers",
    "named": "other",
}


def domain_slug(domain: str) -> str:
    """Canonical folder slug for a domain name."""
    if domain in DOMAIN_SLUGS:
        return DOMAIN_SLUGS[domain]
    s = re.sub(r"[^a-z0-9]+", "-", str(domain or "").lower()).strip("-")
    return s or DOMAIN_SLUGS["Financial Services & Technology"]


def entity_kind_slug(kind: str) -> str:
    """Folder slug for an entity kind under wiki/entities/."""
    return ENTITY_KIND_SLUGS.get(str(kind or "").lower(), "other")


def classify_domains(
    title: str,
    topic: str = "",
    business_lines=(),
    impact_areas=(),
    is_scam: bool = False,
    is_law: bool = False,
    is_global: bool = False,
    source_type: str = "",
    has_scam_contact: bool = False,
) -> list[str]:
    """Return up to two ordered domains for an article (most specific first)."""
    text = f"{topic} {title}".lower()
    domains: list[str] = []
    if is_scam or has_scam_contact:
        domains.append("Fraud & Cybersecurity")
    if is_law or source_type in ("official", "official_global"):
        domains.append("Policy & Regulation")
    for name, pattern in DOMAIN_RULES:
        if name not in domains and pattern.search(text):
            domains.append(name)
    if "fraud_and_security" in (impact_areas or ()) and "Fraud & Cybersecurity" not in domains:
        domains.append("Fraud & Cybersecurity")
    if "regulation_and_policy" in (impact_areas or ()) and "Policy & Regulation" not in domains:
        domains.append("Policy & Regulation")
    if is_global and "Global Finance" not in domains:
        domains.insert(0 if not domains else 1, "Global Finance")
    if business_lines and "Payments" not in domains:
        domains.append("Payments")
    return domains[:2] or ["Financial Services & Technology"]


def primary_domain(
    title: str,
    topic: str = "",
    business_lines=(),
    impact_areas=(),
    is_scam: bool = False,
    is_law: bool = False,
    is_global: bool = False,
    source_type: str = "",
    has_scam_contact: bool = False,
) -> str:
    """Single primary folder domain for an article."""
    return classify_domains(
        title=title,
        topic=topic,
        business_lines=business_lines,
        impact_areas=impact_areas,
        is_scam=is_scam,
        is_law=is_law,
        is_global=is_global,
        source_type=source_type,
        has_scam_contact=has_scam_contact,
    )[0]
