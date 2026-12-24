"""Provenance rules for `facts check`.

R-20: each tailored bullet pairs with one source bullet of its entry, by word
similarity; or, when `tailored.sources.json` lists the bullet, it uses the
bullets of its entry that the file cites. R-13: numbers and capitalized names
come from the source. R-21: technology terms come from the source. R-22: the
cover letter names only public facts (or words from the job post).
"""

import difflib
import itertools
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from darzi.facts.check_structure import Context, Pair
from darzi.facts.patterns import find_terms, term_regex
from darzi.facts.validate import Finding

WORD = re.compile(r"[a-z0-9]+(?:[.'#+-][a-z0-9]+)*")
NUMBER = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*")
TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9&+#'.-]*")
SENTENCE_START = re.compile(r"(?:^|[.!?:;]\s+|\n\s*|^[\"'\u201c(]+)$")
NON_TECH_SKILL_TAGS = {"design", "research", "process"}
SOURCES_FILE = "tailored.sources.json"
# The most bullet ids that one bullet can cite in tailored.sources.json.
MAX_SOURCES = 4
# The default of `provenance.min_source_share` in rules.yaml.
MIN_SOURCE_SHARE = 0.3
# The words that do not show that a bullet uses a source.
STOP_WORDS = frozenset(
    "a an the and or of to in on for with by at from that as into".split()
)


def similarity(a: str, b: str) -> float:
    """Return the word-sequence similarity of two texts (0 to 1)."""
    return difflib.SequenceMatcher(
        None, WORD.findall(a.lower()), WORD.findall(b.lower())
    ).ratio()


@dataclass(frozen=True)
class Claim:
    """A number, name or technology term in a text that a source must contain."""

    kind: str  # "number", "name" or "term"
    text: str


def claims(text: str, allowed: set[str], tech_terms: list[str]) -> list[Claim]:
    """Return the numbers, capitalized names and technology terms in `text`."""
    found = [Claim("number", m.group(0)) for m in NUMBER.finditer(text)]
    for m in TOKEN.finditer(text):
        word = re.sub(r"(?:'s|[.'-])+$", "", m.group(0))
        if not word or not any(c.isupper() for c in word) or word in allowed:
            continue
        initial_cap_only = word[0].isupper() and not any(c.isupper() for c in word[1:])
        if initial_cap_only and SENTENCE_START.search(text[: m.start()]):
            continue
        if len(word) == 1:
            continue
        found.append(Claim("name", word))
    terms = [Claim("term", m.text) for m in find_terms(text, tech_terms)]
    # A name inside a technology term is reported once, as the term.
    term_words = {w.lower() for c in terms for w in TOKEN.findall(c.text)}
    found = [c for c in found if c.kind != "name" or c.text.lower() not in term_words]
    return found + terms


def unsupported(found: list[Claim], source: str) -> list[Claim]:
    """Return the claims that `source` does not contain (word boundaries, any case)."""
    seen: set[tuple[str, str]] = set()
    missing: list[Claim] = []
    for claim in found:
        key = (claim.kind, claim.text.lower())
        if key in seen:
            continue
        seen.add(key)
        if not term_regex(claim.text).search(source):
            missing.append(claim)
    return missing


def tech_terms(rules: dict[str, Any], master: dict[str, Any]) -> list[str]:
    """Return rules.tech_terms plus the technical master skill names (R-21)."""
    terms = list(rules["tech_terms"]["terms"])
    for skill in master.get("skills") or []:
        tags = set(skill.get("tags") or [])
        if tags - NON_TECH_SKILL_TAGS:
            terms.append(str(skill["name"]))
    return terms


def public_corpus(master: dict[str, Any]) -> str:
    """Return all public fact text of master.yaml (no notes, sources or contacts)."""
    parts: list[str] = []
    profile: Any = master.get("profile") or {}
    parts += [
        str(profile.get(k) or "") for k in ("name", "location", "computing_background")
    ]
    parts += [str(h.get("text") or "") for h in profile.get("headlines") or []]
    parts += [
        f"{link.get('label')} {link.get('url')}" for link in profile.get("links") or []
    ]
    for entry in (master.get("roles") or []) + (master.get("projects") or []):
        if "all" in (entry.get("exclude_from") or []):
            continue
        parts.append(_entry_text(entry))
        parts += [
            str(b.get("text") or "")
            for b in entry.get("bullets") or []
            if "all" not in (b.get("exclude_from") or [])
        ]
    for edu in master.get("education") or []:
        parts += [
            str(edu.get(k) or "")
            for k in (
                "institution",
                "display_institution",
                "credential",
                "start",
                "end",
            )
        ]
    parts += [str(s.get("name") or "") for s in master.get("skills") or []]
    return "\n".join(parts)


def _entry_text(entry: dict[str, Any]) -> str:
    fields = [
        str(entry.get(k) or "")
        for k in ("org", "display_org", "title", "location", "start", "end")
    ]
    fields += [
        str(t) for t in (entry.get("alt_titles") or []) + (entry.get("alt_names") or [])
    ]
    fields += [
        f"{p.get('title')} {p.get('start')} {p.get('end')}"
        for p in entry.get("positions") or []
    ]
    return " | ".join(fields)


def _f(rule: dict[str, Any], where: str, message: str, text: str) -> Finding:
    return Finding(rule["id"], rule["severity"], where, message, text)


def _claim_findings(
    rule: dict[str, Any], where: str, text: str, missing: list[Claim], source: str
) -> Iterator[Finding]:
    for claim in missing:
        yield _f(
            rule,
            where,
            f"{claim.kind.capitalize()} {claim.text!r} is not in {source}. "
            "Use only what the fact says.",
            text,
        )


# --- Bullets: R-20, R-13, R-21 ------------------------------------------------------


def threshold_of(rules: dict[str, Any]) -> float:
    """Return the least similarity of a bullet and its source (R-20)."""
    return float(rules["provenance"].get("similarity_threshold", 0.5))


def source_share(source: str, bullet: str) -> float:
    """Return the share of the distinct words of `source` that `bullet` holds.

    The words of STOP_WORDS do not count. A source with no other word gives 1.
    """
    words = set(WORD.findall(source.lower())) - STOP_WORDS
    if not words:
        return 1.0
    return len(words & set(WORD.findall(bullet.lower()))) / len(words)


def joined_similarity(bullet: str, sources: list[str]) -> float:
    """Return the similarity of `bullet` and the joined `sources`, in the best order."""
    return max(
        similarity(bullet, " ".join(order)) for order in itertools.permutations(sources)
    )


@dataclass(frozen=True)
class Use:
    """How one tailored bullet uses the base bullets of its entry.

    `ids` are the base bullets that it uses: the valid ids that
    `tailored.sources.json` cites for it (`cited` is True), or the one bullet
    that the similarity pairing gives it. `source` is the text of these
    bullets, `score` the similarity of the bullet and that text. `problems`
    are the R-20 messages of a cited bullet.
    """

    index: int
    text: str
    ids: tuple[str, ...]
    source: str | None
    score: float
    cited: bool
    problems: tuple[str, ...] = ()


def _listed(sources: dict[str, Any] | None, p: Pair) -> dict[int, list[str]]:
    """Return {bullet index: cited ids} of the entry of `p` in the sources file.

    The first listing of an entry and of an index counts; `_file_findings()`
    reports each other one.
    """
    for entry in (sources or {}).get("entries") or []:
        if entry.get("section") == p.section and entry.get("rm_id") == p.rm_id:
            listed: dict[int, list[str]] = {}
            for item in entry.get("bullets") or []:
                listed.setdefault(item["index"], [str(i) for i in item["sources"]])
            return listed
    return {}


def _cited_use(
    index: int,
    text: str,
    ids: list[str],
    by_id: dict[str, str],
    taken: set[str],
    threshold: float,
    min_share: float,
) -> Use:
    """Return the use of a bullet that the sources file lists; add to `taken`."""
    problems: list[str] = []
    valid: list[str] = []
    if len(ids) > MAX_SOURCES:
        problems.append(
            f"Bullet cites {len(ids)} sources; the maximum is {MAX_SOURCES}. "
            f"Cite fewer facts in {SOURCES_FILE}."
        )
    for bullet_id in ids:
        if bullet_id not in by_id:
            problems.append(
                f"Bullet cites {bullet_id}, which is not a bullet of this entry "
                "in base.map.json. Cite only facts of the same entry."
            )
        elif bullet_id in taken:
            problems.append(
                f"Source {bullet_id} is cited two times. One source goes to one "
                "bullet only."
            )
        else:
            taken.add(bullet_id)
            valid.append(bullet_id)
    texts = [by_id[i] for i in valid]
    score = 0.0
    if texts:
        # More than MAX_SOURCES is an error already: do not try each order.
        score = (
            joined_similarity(text, texts)
            if len(texts) <= MAX_SOURCES
            else similarity(text, " ".join(texts))
        )
        if score < threshold:
            problems.append(
                f"Bullet drifts from its cited source facts "
                f"(similarity {score:.2f} < {threshold}). Sources: {', '.join(valid)}"
            )
        for bullet_id in valid:
            share = source_share(by_id[bullet_id], text)
            if share < min_share:
                problems.append(
                    f"Cited source {bullet_id} is not used: the bullet holds "
                    f"{share:.0%} of its words, and the minimum is "
                    f"{min_share:.0%}. Use the fact, or remove it from "
                    f"{SOURCES_FILE}."
                )
    return Use(
        index,
        text,
        tuple(valid),
        "\n".join(texts) if texts else None,
        score,
        True,
        tuple(problems),
    )


def bullet_uses(ctx: Context, p: Pair) -> list[Use]:
    """Return the use of each tailored bullet of `p`, in the order of the entry.

    A bullet that `tailored.sources.json` lists uses the ids that the file
    cites. Each other bullet pairs with one base bullet that no listed bullet
    cites, by word similarity: the best pair first, each base bullet one time.
    """
    assert p.tailored is not None and p.master is not None
    prov = ctx.rules["provenance"]
    min_share = float(prov.get("min_source_share", MIN_SOURCE_SHARE))
    texts = {b["id"]: str(b.get("text") or "") for b in p.master.get("bullets") or []}
    by_id = {i: texts[i] for i in p.bullet_ids if i in texts}
    shown = [str(t) for t in p.tailored.get("description") or []]
    uses: dict[int, Use] = {}
    taken: set[str] = set()
    for ti, ids in sorted(_listed(ctx.sources, p).items()):
        if ti < len(shown):
            uses[ti] = _cited_use(
                ti, shown[ti], ids, by_id, taken, threshold_of(ctx.rules), min_share
            )
    free = [i for i in by_id if i not in taken]
    scores = sorted(
        (
            (similarity(t, by_id[i]), ti, si)
            for ti, t in enumerate(shown)
            if ti not in uses
            for si, i in enumerate(free)
        ),
        reverse=True,
    )
    used: set[int] = set()
    for score, ti, si in scores:
        if ti not in uses and si not in used:
            uses[ti] = Use(ti, shown[ti], (free[si],), by_id[free[si]], score, False)
            used.add(si)
    return [
        uses.get(ti, Use(ti, text, (), None, 0.0, False))
        for ti, text in enumerate(shown)
    ]


def all_uses(ctx: Context) -> list[tuple[Pair, list[Use]]]:
    """Return the bullet uses of each tailored entry that has bullets and facts."""
    return [
        (p, bullet_uses(ctx, p))
        for p in ctx.pairs
        if p.tailored is not None and p.master is not None and p.section != "education"
    ]


def _file_findings(ctx: Context) -> list[Finding]:
    """R-20: `tailored.sources.json` names only entries and bullets that exist."""
    prov = ctx.rules["provenance"]
    pairs = {(p.section, p.rm_id): p for p in ctx.pairs if p.tailored is not None}
    findings: list[Finding] = []
    seen: set[tuple[Any, Any]] = set()
    for entry in (ctx.sources or {}).get("entries") or []:
        key = (entry.get("section"), entry.get("rm_id"))
        name = f"{key[0]} id {key[1]}"
        p = pairs.get(key)
        if p is None or p.tailored is None:
            findings.append(
                _f(
                    prov,
                    SOURCES_FILE,
                    f"The file names the entry {name}, which tailored.json "
                    "does not have. Remove the entry from the file.",
                    "",
                )
            )
            continue
        if key in seen:
            findings.append(
                _f(
                    prov,
                    SOURCES_FILE,
                    f"The file lists the entry {name} two times. List it one time.",
                    "",
                )
            )
            continue
        seen.add(key)
        count = (
            0 if p.section == "education" else len(p.tailored.get("description") or [])
        )
        indexes: set[int] = set()
        for item in entry.get("bullets") or []:
            index = item["index"]
            if index >= count:
                findings.append(
                    _f(
                        prov,
                        SOURCES_FILE,
                        f"The file names bullet {index} of the entry {name}, "
                        f"which has {count} bullets. Correct the index (the "
                        "first bullet is 0).",
                        "",
                    )
                )
            elif index in indexes:
                findings.append(
                    _f(
                        prov,
                        SOURCES_FILE,
                        f"The file lists bullet {index} of the entry {name} two "
                        "times. List it one time.",
                        "",
                    )
                )
            indexes.add(index)
    return findings


def bullet_rules(ctx: Context) -> list[Finding]:
    """R-20, R-13 and R-21 for every bullet of every paired entry."""
    prov, numbers, terms_rule = (
        ctx.rules[k] for k in ("provenance", "numbers_and_names", "tech_terms")
    )
    threshold = threshold_of(ctx.rules)
    allowed = set(numbers.get("allowed_words") or [])
    terms = tech_terms(ctx.rules, ctx.master)
    findings: list[Finding] = _file_findings(ctx)
    for p, uses in all_uses(ctx):
        assert p.master is not None
        for use in uses:
            text, source = use.text, use.source
            where = f"{p.location}.description[{use.index}]"
            if use.cited:
                findings += [_f(prov, where, problem, text) for problem in use.problems]
            elif source is None:
                findings.append(
                    _f(
                        prov,
                        where,
                        "Bullet has no source fact in base.map.json. Remove it.",
                        text,
                    )
                )
            elif use.score < threshold:
                findings.append(
                    _f(
                        prov,
                        where,
                        f"Bullet drifts from its source fact "
                        f"(similarity {use.score:.2f} < {threshold}). "
                        f"Source: {source!r}",
                        text,
                    )
                )
            context = f"{source or ''}\n{_entry_text(p.master)}"
            found = claims(text, allowed, terms)
            missing = unsupported(found, context)
            findings += _claim_findings(
                numbers,
                where,
                text,
                [c for c in missing if c.kind != "term"],
                "the source fact",
            )
            findings += _claim_findings(
                terms_rule,
                where,
                text,
                [c for c in missing if c.kind == "term"],
                "the source fact",
            )
    return findings


# --- Summary and headline: R-13, R-21 -----------------------------------------------


def summary_rules(ctx: Context) -> list[Finding]:
    """R-13 and R-21 for the summary and headline, against all public facts."""
    numbers, terms_rule = ctx.rules["numbers_and_names"], ctx.rules["tech_terms"]
    allowed = set(numbers.get("allowed_words") or [])
    corpus = public_corpus(ctx.master)
    terms = tech_terms(ctx.rules, ctx.master)
    findings: list[Finding] = []
    info: Any = ctx.resume.get("personalInfo") or {}
    for where, text in (
        ("personalInfo.title", info.get("title")),
        ("summary", ctx.resume.get("summary")),
    ):
        if not text:
            continue
        missing = unsupported(claims(str(text), allowed, terms), corpus)
        findings += _claim_findings(
            numbers,
            where,
            str(text),
            [c for c in missing if c.kind != "term"],
            "master.yaml",
        )
        findings += _claim_findings(
            terms_rule,
            where,
            str(text),
            [c for c in missing if c.kind == "term"],
            "master.yaml",
        )
    return findings


# --- Cover letter: R-22 -------------------------------------------------------------


def letter_rules(ctx: Context, letter: str | None, job: str | None) -> list[Finding]:
    """R-22: the cover letter names only public facts, or words from the job post."""
    if not letter:
        return []
    rule = ctx.rules["cover_letter_claims"]
    allowed = set(rule.get("allowed_words") or []) | set(
        ctx.rules["numbers_and_names"].get("allowed_words") or []
    )
    # The public contact pair may sign the letter; R-1 checks every other contact.
    contact = ctx.rules["public_contact"]
    corpus = "\n".join(
        [public_corpus(ctx.master), job or "", contact["email"], contact["phone"]]
    )
    terms = tech_terms(ctx.rules, ctx.master)
    findings: list[Finding] = []
    for n, line in enumerate(letter.splitlines(), start=1):
        if not line.strip():
            continue
        missing = unsupported(claims(line, allowed, terms), corpus)
        findings += _claim_findings(
            rule,
            f"cover_letter.md:{n}",
            line,
            missing,
            "the public facts or the job post",
        )
    return findings


def provenance_rules(
    ctx: Context, letter: str | None, job: str | None
) -> list[Finding]:
    """Return the findings of R-13, R-20, R-21 and R-22."""
    return bullet_rules(ctx) + summary_rules(ctx) + letter_rules(ctx, letter, job)
