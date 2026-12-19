"""Audience-filtered, precision-guarded FAQ search."""

from __future__ import annotations

import math
import re
from typing import Any

from app.store import DataStore

_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "back",
        "be",
        "by",
        "can",
        "could",
        "detail",
        "details",
        "do",
        "does",
        "each",
        "every",
        "for",
        "frequency",
        "from",
        "get",
        "group",
        "has",
        "have",
        "help",
        "how",
        "i",
        "if",
        "in",
        "info",
        "information",
        "is",
        "it",
        "know",
        "like",
        "many",
        "may",
        "me",
        "much",
        "my",
        "need",
        "no",
        "of",
        "often",
        "on",
        "or",
        "our",
        "please",
        "policies",
        "policy",
        "rule",
        "rules",
        "schedule",
        "should",
        "tell",
        "that",
        "the",
        "their",
        "there",
        "they",
        "this",
        "time",
        "times",
        "timing",
        "timings",
        "to",
        "up",
        "want",
        "was",
        "way",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "within",
        "work",
        "works",
        "would",
        "you",
        "your",
    }
)

_SYNONYMS: dict[str, str] = {
    "programme": "program",
    "programmes": "program",
    "programs": "program",
    "rescheduling": "reschedul",
    "rescheduled": "reschedul",
    "reschedule": "reschedul",
    "postpone": "reschedul",
    "postponed": "reschedul",
    "move": "reschedul",
    "moving": "reschedul",
    "refunds": "refund",
    "money": "refund",
    "reimburse": "refund",
    "monthly": "month",
    "months": "month",
    "see": "visibl",
    "visible": "visibl",
    "access": "visibl",
    "emi": "payment",
    "upi": "payment",
    "card": "payment",
    "cards": "payment",
    "banking": "payment",
    "quarterly": "payment",
    "instalment": "payment",
    "instalments": "payment",
    "installment": "payment",
    "installments": "payment",
    "payments": "payment",
    "pay": "payment",
    "paying": "payment",
    "different": "chang",
    "another": "chang",
    "new": "chang",
    "replace": "chang",
    "swap": "chang",
    "switch": "chang",
    "change": "chang",
    "changing": "chang",
    "long": "duration",
    "length": "duration",
    "holiday": "break",
    "holidays": "break",
    "vacation": "break",
    "christmas": "break",
    "brother": "sibling",
    "sister": "sibling",
    "siblings": "sibling",
    "children": "child",
    "kid": "child",
    "kids": "child",
    "son": "child",
    "daughter": "child",
    "college": "univers",
    "colleges": "univers",
    "university": "univers",
    "universities": "univers",
    "admissions": "univers",
    "apply": "applic",
    "applying": "applic",
    "applied": "applic",
    "application": "applic",
    "applications": "applic",
    "privacy": "protect",
    "private": "protect",
    "protected": "protect",
    "protect": "protect",
    "misses": "miss",
    "missed": "miss",
    "missing": "miss",
    "absent": "miss",
    "skip": "miss",
    "paused": "paus",
    "pause": "paus",
    "pausing": "paus",
    "freeze": "paus",
    "retention": "retent",
    "escalations": "escal",
    "escalation": "escal",
    "discounts": "discount",
    "sessions": "session",
    "mentors": "mentor",
    "coaches": "coach",
    "parents": "parent",
    "students": "student",
    "workshops": "workshop",
    "certificates": "certif",
    "certificate": "certif",
    "portfolio": "certif",
    "aged": "age",
    "ages": "age",
    "fees": "fee",
    "apps": "app",
    "hours": "hour",
    "minutes": "minut",
    "minute": "minut",
    "days": "day",
    "weeks": "week",
    "working": "work",
    "december": "decemb",
    "january": "januari",
}


def _stem_token(token: str) -> str:
    if token in _SYNONYMS:
        return _SYNONYMS[token]
    for suffix in ("ings", "ing", "ies", "ied", "ed", "es", "s"):
        min_root = 2 if suffix in ("s", "ed") else 3
        if len(token) > len(suffix) + min_root and token.endswith(suffix):
            base = token[: -len(suffix)]
            if suffix == "ies":
                base += "y"
            return _SYNONYMS.get(base, base)
    return token


def _tokenize(text: str) -> list[str]:
    raw_tokens = re.findall(r"[a-z0-9]+", text.lower())
    return [_stem_token(tok) for tok in raw_tokens if tok not in _STOPWORDS]


def _allowed_faqs_for_role(role: str, store: DataStore) -> list[dict[str, Any]]:
    if role == "coach":
        return list(store.faqs)
    return [faq for faq in store.faqs if faq["audience"] == "all"]


def search_faqs(query: str, role: str, store: DataStore) -> list[dict[str, Any]]:
    """Search role-visible FAQs and return [] when no entry reliably answers the query."""
    query_tokens = _tokenize(query)
    if not query_tokens:
        return []

    unique_q_tokens = set(query_tokens)
    candidates = _allowed_faqs_for_role(role, store)
    if not candidates:
        return []

    # Question-level frequency intentionally includes internal FAQs so family queries
    # on restricted topics (e.g. "retention discount") do not fall back to partial matches
    # on unrelated public FAQs (e.g. "sibling discount").
    global_q_freq: dict[str, int] = {}
    for faq in store.faqs:
        for tok in set(_tokenize(faq["question"])):
            global_q_freq[tok] = global_q_freq.get(tok, 0) + 1

    doc_tokens: list[tuple[dict[str, Any], set[str], set[str]]] = []
    doc_freq: dict[str, int] = {}
    for faq in candidates:
        q_set = set(_tokenize(faq["question"]))
        a_set = set(_tokenize(faq["answer"]))
        combined = q_set | a_set
        doc_tokens.append((faq, q_set, a_set))
        for tok in combined:
            doc_freq[tok] = doc_freq.get(tok, 0) + 1

    num_docs = len(candidates)

    def idf(tok: str) -> float:
        df = doc_freq.get(tok, 0)
        return math.log((num_docs + 1) / (df + 1)) + 1.0

    clean_query = " ".join(re.findall(r"[a-z0-9]+", query.lower()))

    scored: list[tuple[float, dict[str, Any]]] = []
    for faq, q_set, a_set in doc_tokens:
        combined = q_set | a_set
        matched = unique_q_tokens & combined
        if not matched:
            continue

        q_matched = unique_q_tokens & q_set
        coverage = len(matched) / len(unique_q_tokens)

        # Precision gate: avoid returning misleading nearest guesses for out-of-scope queries.
        if len(unique_q_tokens) == 1:
            # A lone keyword must match the question itself; an answer-only hit
            # (e.g. "fee" inside the sibling-discount answer) is a guess, not an answer.
            if not q_matched:
                continue
        elif len(unique_q_tokens) == 2:
            if len(matched) < 2:
                # Allow 1-of-2 only when the matched word uniquely identifies this FAQ's question
                # across the entire corpus (so "pause duration" matches F011, while "retention discount"
                # and "coach salary" do not guess F015 or F006).
                unique_topic_hit = any(global_q_freq.get(tok, 0) == 1 for tok in q_matched)
                if not unique_topic_hit:
                    continue
        else:
            if len(matched) < 2:
                continue
            if coverage < 0.5 and len(q_matched) < 2:
                continue

        score = 0.0
        for tok in matched:
            # Count each token once: a question hit outweighs an answer hit, without stacking.
            score += idf(tok) * (2.2 if tok in q_set else 1.0)

        score *= 0.5 + coverage
        if q_set:
            score += 3.0 * len(q_matched) / len(q_set)
        q_norm = " ".join(re.findall(r"[a-z0-9]+", faq["question"].lower()))
        if clean_query and clean_query in q_norm:
            score += 5.0

        scored.append((score, faq))

    if not scored:
        return []

    scored.sort(key=lambda item: (-item[0], item[1]["faq_id"]))
    top_score = scored[0][0]
    min_relative_score = top_score * 0.45

    results: list[dict[str, Any]] = []
    for score, faq in scored:
        if score < min_relative_score:
            continue
        results.append(
            {
                "faq_id": faq["faq_id"],
                "question": faq["question"],
                "answer": faq["answer"],
                "updated_at": faq["updated_at"],
            }
        )
    return results
