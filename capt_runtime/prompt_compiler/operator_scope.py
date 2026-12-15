"""Deterministic operator-scope checks for the governed compiler (QUAD Dogfood R2).

Two narrow, closed-vocabulary rules. Both are lexical and polarity-aware; neither
is a general entailment check, and neither ever widens authority:

* **Scope capabilities.** A requirement or acceptance criterion that affirms a
  scope-widening capability (cloud sync, user accounts, telemetry, sharing)
  is supported only when the operator's own words (request, answers, edits)
  affirm that capability. An exact quote of an unrelated operator span does
  not make it supported. A capability the operator prohibited is a
  contradiction, not a gap.
* **Delegated reversible defaults.** When the operator expressly delegates
  choices ("use sensible defaults", "you pick the file format"), a critique
  question about a reversible choice inside that delegation is recorded as a
  delegated default instead of a blocking question. Consequential or
  irreversible subjects (reserved categories, data loss, money, credentials,
  operator conflicts) are always asked.

Model output never contributes to what the operator affirmed or delegated.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple


VERSION = "capt.operator_scope/1"

# Clause boundaries: a negation governs only its own clause.
_CLAUSE_SPLIT = re.compile(r"(?i)\s*(?:[;.!?:\n]+|,\s*(?:and|but|then|or)?\b|\b(?:and|but|then|plus|also|while)\b)\s*")
_NEGATION = re.compile(
    r"(?i)\b(?:no|not|never|without|nothing|none|neither|nor|don't|dont|doesn't|do\s+not|does\s+not|"
    r"must\s+not|shall\s+not|should\s+not|may\s+not|cannot|can't|avoid|instead\s+of|rather\s+than)\b"
)

SCOPE_CAPABILITIES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("cloud_sync", re.compile(
        r"(?i)\b(?:cloud|sync(?:s|ed|ing)?|synchroni[sz](?:e|es|ed|ing|ation)|upload(?:s|ed|ing)?|"
        r"remote\s+(?:server|storage|backup|database)|server[\s-]side\s+(?:storage|copy|copies)|"
        r"back(?:ed)?[\s-]?up\s+(?:\w+\s+){0,3}to\s+(?:a\s+|the\s+)?(?:server|remote|internet|web)|"
        r"(?:across|to|on)\s+(?:all\s+)?(?:my|your|their|the\s+user's|other)\s+(?:other\s+)?devices)\b")),
    ("user_accounts", re.compile(
        r"(?i)\b(?:user\s+accounts?|accounts?\s+for\s+users|sign[\s-]?(?:in|up|on)|log[\s-]?in|login|"
        r"authenticat(?:e|es|ed|ion)|passwords?)\b")),
    ("telemetry", re.compile(
        r"(?i)\b(?:telemetry|analytics|usage\s+(?:tracking|data|metrics)|track(?:s|ed|ing)?\s+(?:the\s+)?"
        r"(?:users?|usage)|send(?:s|ing)?\s+(?:crash|usage)\s+reports?)\b")),
    ("sharing", re.compile(
        r"(?i)\b(?:shar(?:e|es|ed|ing)\s+(?:\w+\s+){0,3}with|collaborat(?:e|es|ion|ive)|multi[\s-]?user|"
        r"other\s+people\s+can\s+(?:see|edit|view))\b")),
)


def _clauses(text: str) -> List[str]:
    return [c for c in _CLAUSE_SPLIT.split(text or "") if c and c.strip()]


def capability_polarity(text: str) -> Dict[str, Tuple[bool, bool]]:
    """capability -> (affirmed somewhere, prohibited somewhere), clause by clause."""
    out: Dict[str, List[bool]] = {}
    for clause in _clauses(text):
        for name, pattern in SCOPE_CAPABILITIES:
            match = pattern.search(clause)
            if not match:
                continue
            negated = bool(_NEGATION.search(clause[:match.start()]))
            slot = out.setdefault(name, [False, False])
            slot[1 if negated else 0] = True
    return {k: (v[0], v[1]) for k, v in out.items()}


# Words that do not narrow a prohibition to a particular object ("never sync it anywhere").
_UNSCOPED = frozenset("""never not no don't dont without avoid nothing none ever anything anywhere everything all
    allow allowed let them they its itself""".split())


def _clause_objects(clause: str, pattern: "re.Pattern[str]") -> FrozenSet[str]:
    """Content words of a clause with the capability words removed: what a prohibition is about."""
    return frozenset(w for w in _content_words(pattern.sub(" ", clause)) if w not in _UNSCOPED)


def _prohibitions(text: str) -> Dict[str, Tuple[FrozenSet[str], ...]]:
    """capability -> objects of each prohibiting clause; an empty object set is a blanket prohibition."""
    out: Dict[str, List[FrozenSet[str]]] = {}
    for clause in _clauses(text):
        for name, pattern in SCOPE_CAPABILITIES:
            match = pattern.search(clause)
            if match and _NEGATION.search(clause[:match.start()]):
                out.setdefault(name, []).append(_clause_objects(clause, pattern))
    return {k: tuple(v) for k, v in out.items()}


@dataclass(frozen=True)
class OperatorScope:
    affirmed: FrozenSet[str]
    prohibited: FrozenSet[str]
    prohibitions: Tuple[Tuple[str, Tuple[FrozenSet[str], ...]], ...] = ()

    @classmethod
    def from_corpus(cls, corpus: str) -> "OperatorScope":
        pol = capability_polarity(corpus)
        return cls(frozenset(k for k, (a, _) in pol.items() if a),
                   frozenset(k for k, (_, p) in pol.items() if p),
                   tuple(sorted(_prohibitions(corpus).items())))

    def check(self, text: str) -> List[Tuple[str, str]]:
        """(capability, 'contradicts'|'unsupported') for each capability ``text`` affirms without support.

        Prohibitions are checked before permissions (QUAD 0015): a proposed positive
        capability contradicts the operator when a prohibition of that capability is
        blanket, or every word it names appears in the proposing clause, even if the
        operator also allowed the capability elsewhere ("Allow cloud sync. Never
        upload private notes." vs "Upload private notes to the cloud.").
        """
        prohibitions = dict(self.prohibitions)
        found: Dict[str, str] = {}
        for clause in _clauses(text):
            words = _content_words(clause)
            for name, pattern in SCOPE_CAPABILITIES:
                match = pattern.search(clause)
                if not match or _NEGATION.search(clause[:match.start()]):
                    continue
                if any(not objects or objects <= words for objects in prohibitions.get(name, ())):
                    verdict = "contradicts"
                elif name in self.affirmed:
                    continue
                else:
                    verdict = "contradicts" if name in self.prohibited else "unsupported"
                if found.get(name) != "contradicts":
                    found[name] = verdict
        return sorted(found.items())


# -- delegated reversible defaults --------------------------------------------

_GENERIC_DELEGATION = re.compile(
    r"(?i)\b(?:(?:use|pick|choose|go\s+with)\s+(?:sensible|reasonable|good|standard|normal|your\s+own|the\s+usual)\s+"
    r"defaults?|whatever\s+you\s+(?:think|feel|decide)|(?:it'?s\s+)?up\s+to\s+you|your\s+call|"
    r"(?:you|claude|capt)\s+(?:can\s+|may\s+|should\s+)?(?:decide|choose|pick)\s+(?:the\s+)?"
    r"(?:rest|details|anything\s+else|everything\s+else|the\s+small\s+stuff|minor\s+details|defaults?)|"
    r"i\s+don'?t\s+(?:really\s+)?(?:care|mind)\s+(?:about\s+)?(?:the\s+)?(?:details|specifics|small\s+stuff)|"
    r"don'?t\s+ask\s+me\s+about\s+(?:the\s+)?(?:details|small\s+stuff|minor\s+(?:things|choices)))\b"
)
_TOPIC_DELEGATION = re.compile(
    r"(?i)(?:\b(?:you|claude|capt)\s+(?:can\s+|may\s+|should\s+)?(?:decide|choose|pick)(?:\s+on)?\s+|"
    r"\bi\s+don'?t\s+(?:really\s+)?(?:care|mind)\s+(?:about\s+)?|^\s*|\b)"
    r"(?:(?:the|a|which|what|any)\s+)(?P<topic>[a-z][a-z'-]{2,}(?:\s+[a-z][a-z'-]{2,}){0,3}?)"
    r"(?P<tail>\s+(?:is\s+fine|is\s+ok(?:ay)?|works|will\s+do|you\s+(?:like|want|prefer)))?\s*$"
)
# "Choose example rows yourself": the whole clause delegates one topic (QUAD 0015).
_SELF_DELEGATION = re.compile(
    r"(?i)^\s*(?:please\s+)?(?:choose|pick|select)\s+(?:the\s+|which\s+)?"
    r"(?P<topic>[a-z][a-z'-]{2,}(?:\s+[a-z][a-z'-]{2,}){0,3}?)\s+yourself\s*$"
)
_STOP = frozenset("the a an of for to my your our it is be any which what and or on in with that this".split())

# Subjects that stay with the operator even under delegation.
_CONSEQUENTIAL = re.compile(
    r"(?i)\b(?:delet(?:e|es|ed|ing|ion)|remov(?:e|es|ed|ing)\s+(?:existing|old|all|the\s+user's)|overwrit(?:e|es|ing|ten)|"
    r"wipe|erase|drop\s+(?:the\s+)?(?:table|data|database)|migrat(?:e|es|ed|ing|ion)\s+(?:existing\s+)?data|"
    r"irreversib|permanent(?:ly)?|cannot\s+be\s+undone|lose|losing|data\s+loss|"
    r"money|cost|pay|paid|price|budget|personal\s+(?:data|information)|private|secret|password|credential|"
    r"health|medical|legal|safety|who\s+can\s+(?:see|access)|public(?:ly)?|production|deploy|"
    r"cloud|sync|upload|account|telemetry|analytics|share|sharing)\b"
)


@dataclass(frozen=True)
class Delegation:
    span: str                       # exact operator words
    topic: Optional[FrozenSet[str]]  # None: generic delegation


def _content_words(text: str) -> FrozenSet[str]:
    words = re.findall(r"[a-z][a-z'-]{2,}", (text or "").lower())
    return frozenset(w.rstrip("s") for w in words if w not in _STOP)


def operator_delegations(corpus: str) -> List[Delegation]:
    out: List[Delegation] = []
    for clause in _clauses(corpus):
        generic = _GENERIC_DELEGATION.search(clause)
        if generic and not _NEGATION.search(clause[:generic.start()]):
            out.append(Delegation(span=generic.group(0).strip(), topic=None))
            continue
        own = _SELF_DELEGATION.search(clause)
        if own:
            topic = _content_words(own.group("topic"))
            if topic:
                out.append(Delegation(span=own.group(0).strip(), topic=topic))
            continue
        topical = _TOPIC_DELEGATION.search(clause)
        lead = clause[:topical.start()] if topical else ""
        delegating = bool(topical) and (
            bool(re.search(r"(?i)\b(?:you|claude|capt)\s+(?:can\s+|may\s+|should\s+)?(?:decide|choose|pick)|"
                           r"\bdon'?t\s+(?:really\s+)?(?:care|mind)", topical.group(0)))
            or (bool(topical.group("tail")) and topical.group(0).lower().lstrip().startswith("any ")))
        if delegating and not _NEGATION.search(lead):
            topic = _content_words(topical.group("topic"))
            if topic:
                out.append(Delegation(span=topical.group(0).strip(), topic=topic))
    return out


def delegated_by(finding: Mapping[str, object], delegations: Sequence[Delegation]) -> Optional[Delegation]:
    """The operator delegation that covers this needs-operator finding, if any.

    Never for conflicts (operator statements disagree) or consequential /
    irreversible subjects, or reserved decision categories.
    """
    if not delegations or str(finding.get("kind")) == "conflict":
        return None
    text = " ".join(str(finding.get(k) or "") for k in ("question", "target", "detail"))
    from .engineering import _category_literals  # lazy: engineering imports the stage models
    if _CONSEQUENTIAL.search(text) or _category_literals(text):
        return None
    words = _content_words(text)
    for delegation in delegations:
        if delegation.topic is None or delegation.topic & words:
            return delegation
    return None


# -- retention fence (QUAD 0016) ------------------------------------------------
#
# Affirmative deletion of existing/local user data is consequential and
# irreversible. A request such as "delete the local copies after sync" does not
# say which copies, nor that deletion is permanent, so it never binds by itself:
# only an explicit operator answer naming the deletion set and its trigger does.

_DELETE = re.compile(
    r"(?i)\b(?:permanently\s+)?(?:delet(?:e|es|ed|ing)|remov(?:e|es|ed|ing)|eras(?:e|es|ed|ing)|"
    r"wip(?:e|es|ed|ing)|purg(?:e|es|ed|ing)|destroy(?:s|ed|ing)?|shred(?:s|ded|ding)?)\b")
_USER_DATA = re.compile(
    r"(?i)\b(?:cop(?:y|ies)|files?|notes?|data|records?|photos?|pictures?|documents?|originals?|backups?|"
    r"history|messages?|entries|entry|expenses?|folders?|logs?|database|contents?|everything|anything)\b")
_TRIGGER = re.compile(r"(?i)\b(?:after|once|when|whenever|upon|as\s+soon\s+as|only\s+if|following|before|until)\s+\S")
_UNIVERSAL = re.compile(r"(?i)\b(?:all|every|everything|entire|any)\b")
_DECLINE = re.compile(
    r"(?i)\b(?:no\s+delet(?:e|ion|ing)|(?:do\s+not|don't|dont|never)\s+(?:\w+\s+){0,2}?"
    r"(?:delet|remov|eras|wip|purg|destroy|shred)\w*|keep\s+(?:everything|all|them|it|the\s+local))\b")


# Preserve a comma directly before a trigger: a comma is not a semantic
# boundary between the deletion set and its required condition.
_RETENTION_SPLIT = re.compile(r"[;.!?\n]+")
_AFTER_TRIGGER = re.compile(r"(?i)\b(?:after|once|when|whenever|upon|as\s+soon\s+as|only\s+if|following)\s+")


def _retention_segments(text: str) -> List[str]:
    # Use the general clause splitter except for a comma introducing the
    # condition. Do not split away an additional conjunct in a trigger.
    result = []
    for sentence in _RETENTION_SPLIT.split(text or ""):
        # Separate preceding independent instructions such as "also delete".
        for clause in re.split(r"(?i),\s*(?:and|but|then|or)\b|\b(?:also|but|then|plus)\b", sentence):
            if clause.strip():
                result.append(clause.strip())
    return result


def deletion_clauses(text: str) -> List[str]:
    """Affirmative deletion clauses, retaining the associated condition."""
    out: List[str] = []
    for clause in _retention_segments(text):
        match = _DELETE.search(clause)
        if match and not _NEGATION.search(clause[:match.start()]) and _USER_DATA.search(clause[match.end():]):
            out.append(clause[match.start():].strip())
    return out


def _retention_pair(text: str) -> Optional[Tuple[str, str]]:
    """Conservative equality witness, not natural-language entailment.

    Preserve quantifiers, object modifiers, trigger words and conjunctions.
    Only harmless orthographic differences and the binding's leading "only"
    are normalized. Unknown paraphrases are blocked for operator review.
    """
    text = text.strip().casefold()
    match = _DELETE.match(text)
    if match:
        text = text[match.end():].strip()
    text = re.sub(r"^only\s+", "", text)
    trigger = _AFTER_TRIGGER.search(text)
    first = _TRIGGER.search(text)
    if not trigger or not first or first.start() != trigger.start():
        return None
    obj = text[:trigger.start()].strip(" ,")
    condition = text[trigger.start():].strip(" ,")
    if not _USER_DATA.search(obj) or not text[trigger.end():].strip():
        return None
    normalize = lambda value: " ".join(value.split())
    return normalize(obj), normalize(condition)


def _retention_pairs(answer: str) -> Tuple[Tuple[str, str], ...]:
    pairs = []
    for clause in _retention_segments(answer):
        if _DECLINE.search(clause) and not deletion_clauses(clause):
            continue
        # An answer may omit the verb because CAPT asked which set and when.
        if _NEGATION.search(clause) and not deletion_clauses(clause):
            continue
        pair = _retention_pair(clause)
        if pair is not None:
            pairs.append(pair)
    return tuple(pairs)


def retention_binding(answer: str) -> str:
    """Bound only when a positive deletion set and postcondition are named."""
    text = answer or ""
    if not deletion_clauses(text) and _DECLINE.search(text):
        return "declined"
    return "bound" if _retention_pairs(text) else "insufficient"


def retention_wider(clause: str, binding: str) -> bool:
    """Fail closed unless the exact normalized set AND trigger are bound."""
    pair = _retention_pair(clause)
    return pair is None or pair not in _retention_pairs(binding)
