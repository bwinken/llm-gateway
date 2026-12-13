"""Ranking text by words, for scripts/search.py and scripts/ontology.py search: BM25F.

A document is a few named fields of text (a title, where it lives, a summary, a body), each with
its weight. A query's terms are scored per document as

    idf(term) * tf / (K1 + tf),   tf = sum over fields of weight * count / (1 - B + B * len / avg_len)

so a word few documents have counts more than a common one, a word in a short title counts more
than the same word deep in a long body, and a word said ten times is not ten times the match.
The sum is then multiplied by the share of the query's terms the document holds (Lucene's
coordination factor): without it a short passage that says one of the words outranks a long
one that says all of them, because the length penalty grows faster than the matches.

Terms: English is cut at spaces, snake_case, camelCase, dots and slashes and brought to a rough
stem (replaced, replaces, replace are one term); stop words are left out. Chinese is compared two
characters at a time; a document also holds its single characters, which a query falls back to,
at a third of the weight, for a pair no document has (替換 still finds 汰換). An English word of
four letters or more that no document has counts as the start of a word, at half the weight.

No model and no network: the same query gives the same order on every machine, ties by key.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict

K1, B = 1.2, 0.75

STOP_EN = frozenset(
    "a an and are as at be by can could did do does for from has have how i if in into is it its "
    "me my no not of on or our should so than that the their then there this to was we were what "
    "when where which who why will with would you your".split())
STOP_ZH = frozenset("的 是 了 在 和 與 或 不 有 會 要 為 什 麼 怎 樣 嗎 呢 一 個 這 那 也 就 都 被 把 它 "
                    "什麼 為什 怎麼 如何 為何 哪些 是否 可以".split())
CJK = re.compile(r"[㐀-鿿豈-﫿]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def stem(word: str) -> str:
    """A rough English stem, the same for a word and its inflections: enough to rank, not a lemma."""
    if len(word) <= 3 or not word.isalpha():
        return word
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and not word.endswith("ss") and len(word) - len(suffix) >= (3 if suffix == "ing" else 2):
            word = word[: -len(suffix)]
            break
    return word[:-1] if word.endswith("e") and len(word) > 3 else word


def terms(text: str, query: bool = False) -> list[str]:
    """The terms of a text: English stems, and Chinese as pairs of characters (in a document
    also single characters, which a query falls back to). Stop words are left out."""
    text = unicodedata.normalize("NFKC", text)
    out: list[str] = []
    for run in CJK.findall(text):
        pairs = [run[i:i + 2] for i in range(len(run) - 1)] or [run]
        out += [t for t in pairs if t not in STOP_ZH]
        if not query and len(run) > 1:
            out += [c for c in run if c not in STOP_ZH]
    latin = _CAMEL.sub(" ", CJK.sub(" ", text))
    out += [stem(w) for w in re.findall(r"[a-z0-9]+", latin.lower()) if w not in STOP_EN]
    return out


class Index:
    """Documents of weighted fields, searched by BM25F. Add every document, then search."""

    def __init__(self, weights: dict[str, float]):
        self.weights = weights
        self.postings: dict[str, dict] = defaultdict(lambda: defaultdict(dict))  # term -> key -> field -> count
        self.lengths: dict = {}  # key -> field -> number of terms
        self._avg: dict[str, float] = {}

    def add(self, key, fields: dict[str, str]) -> None:
        """A document: `key` (any hashable, unique) and its fields' text. A field not in the
        weights is refused, so a typo cannot silently weigh nothing."""
        unknown = set(fields) - set(self.weights)
        if unknown:
            raise ValueError(f"no weight for field(s) {sorted(unknown)}")
        lengths = self.lengths.setdefault(key, {})
        for field, text in fields.items():
            found = terms(text) if text else []
            lengths[field] = lengths.get(field, 0) + len(found)
            for term in found:
                counts = self.postings[term][key]
                counts[field] = counts.get(field, 0) + 1
        self._avg = {}

    @property
    def n(self) -> int:
        return len(self.lengths)

    def df(self, term: str) -> int:
        return len(self.postings.get(term, ()))

    def avg(self, field: str) -> float:
        if not self._avg:
            totals: dict[str, list[int]] = defaultdict(list)
            for lengths in self.lengths.values():
                for f, n in lengths.items():
                    totals[f].append(n)
            self._avg = {f: (sum(v) / len(v)) or 1.0 for f, v in totals.items()}
        return self._avg.get(field, 1.0)

    def query_terms(self, query: str) -> list[tuple[tuple[str, ...], float]]:
        """The query's terms, each as (the index terms it stands for, its weight). A term the
        index has stands for itself; a Chinese pair it lacks, for its characters at a third; an
        English word of four letters or more it lacks, for the words that start with it, at half."""
        out: list[tuple[tuple[str, ...], float]] = []
        for term in dict.fromkeys(terms(query, query=True)):
            if term in self.postings:
                out.append(((term,), 1.0))
            elif CJK.fullmatch(term):
                out += [((c,), 1 / 3) for c in term if c not in STOP_ZH and c in self.postings]
            elif len(term) >= 4:
                started = tuple(sorted(t for t in self.postings if t.startswith(term)))
                if started:
                    out.append((started, 0.5))
        return out

    def search(self, query: str, keep=None) -> list[tuple[float, object, list[str]]]:
        """The documents that match, best first, as (score, key, the fields matched), only those
        `keep(key)` accepts when given. Ties go by key, so the order is the same every run."""
        scores: dict = defaultdict(float)
        matched: dict = defaultdict(set)
        covered: dict = defaultdict(float)
        n = self.n
        wanted = self.query_terms(query)
        total = sum(weight for _, weight in wanted) or 1.0
        for stands_for, weight in wanted:
            per_doc: dict = defaultdict(lambda: defaultdict(int))
            for term in stands_for:
                for key, counts in self.postings[term].items():
                    for field, count in counts.items():
                        per_doc[key][field] += count
            df = len(per_doc)
            if not df:
                continue
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            for key, counts in per_doc.items():
                if keep is not None and not keep(key):
                    continue
                tf = 0.0
                for field, count in counts.items():
                    norm = 1 - B + B * self.lengths[key].get(field, 0) / self.avg(field)
                    tf += self.weights[field] * count / norm
                    matched[key].add(field)
                scores[key] += weight * idf * tf / (K1 + tf)
                covered[key] += weight
        order = list(self.weights)
        out = [(s * covered[k] / total, k, [f for f in order if f in matched[k]]) for k, s in scores.items() if s > 0]
        out.sort(key=lambda r: (-r[0], str(r[1])))
        return out

    def hits(self, query: str, text: str) -> int:
        """How many of the query's terms a piece of text holds: what picks a snippet."""
        have = set(terms(text))
        return sum(1 for stands_for, _ in self.query_terms(query) if have.intersection(stands_for))
