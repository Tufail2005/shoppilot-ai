"""Narrow checks for timed policy facts in authorized, packed RAG evidence."""

import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass

from app.services.rag_prompt import (
    RagPrompt,
    SourceReference,
    _meaningful_terms,
    _same_term,
    _topic_tokens,
)

_DAY_COUNT = r"(?P<days>[0-9]{1,4})(?:[ -](?P<unit>calendar|business|working))?[ -]days?\b"
_START = r"(?:of|after|from) (?P<start>delivery|dispatch|shipment|purchase)"
_RETURN_PERIOD = r"(?:time limit|deadline|window|period)"
_RETURN_KEY = rf"\breturn (?:request |policy )?{_RETURN_PERIOD}\b"
_SUBJECT = r"(?:(?:an?|the|eligible|purchased) )?(?:item|items|product|products|purchase|purchases|order|orders|merchandise|electronics)"
_RETURN_REQUEST = (
    r"\b(?:request|ask for) (?:a |the )?return\b|\breturns? (?:are|is) (?:allowed|accepted|permitted)\b"
    r"|\b(?:can|may|must) be returned\b|\ba return (?:may|can|must) be requested\b"
    rf"|\b(?:customers|you) (?:can|may|must) return {_SUBJECT}\b"
)
# shortcut: these are explicit English deadline clauses, not general entailment.
_RETURN_CLAIM = re.compile(rf"{_RETURN_KEY}|{_RETURN_REQUEST}", re.ASCII)
_WINDOW = re.compile(
    rf"(?:(?:the )?return (?:request |policy )?{_RETURN_PERIOD} (?:is|lasts) (?:within )?"
    r"|(?:the return policy requires customers to |(?:customers|you) (?:can|may|must) )?"
    r"(?:request|ask for) (?:a |the )?return within "
    r"|returns? (?:are|is) (?:allowed|accepted|permitted) (?:within|for) "
    rf"|(?:customers|you) (?:can|may) return {_SUBJECT} within "
    rf"|{_SUBJECT} (?:can|may|must) be (?:unopened and )?returned within "
    rf"|a return (?:may|can|must) be requested within ){_DAY_COUNT}(?: {_START})?"
    r"(?:, including day (?P<inclusive>[0-9]{1,4}))?(?: for a (?:full )?refund)?[.!]?"
)
_NONCURRENT = re.compile(r"\b(?:superseded|no longer current|formerly|(?:historical|draft) (?:notice|policy))\b")


def normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().replace("’", "'").split())


def sentences(text: str) -> Iterator[str]:
    for line in re.split(r"(?<=[.!?])\s+|[;\n]+", text):
        if line := line.strip():
            yield line


@dataclass(frozen=True)
class Window:
    days: int
    unit: str | None
    start: str | None


def window(sentence: str) -> tuple[Window, str] | None:
    text = normalized(sentence)
    match = _WINDOW.fullmatch(text)
    if match is None and (prefix := re.search(r"\breturn window\s+", text)):
        match = _WINDOW.fullmatch(text[prefix.end():])
    if match is not None:
        if match["inclusive"] is not None and int(match["inclusive"]) != int(match["days"]):
            return None
        return Window(int(match["days"]), match["unit"], match["start"]), match["days"]
    return None


def return_time_claim(text: str) -> tuple[Window, ...]:
    text = normalized(text)
    if not _RETURN_CLAIM.search(text):
        return ()
    return tuple(
        Window(int(match["days"]), match["unit"], match["start"])
        for match in re.finditer(rf"{_DAY_COUNT}(?: {_START})?", text)
    )


def supports_return_time(claim: Window, quote: str, content: str) -> bool:
    # A shorter quote inherits only its own sentence's predicate. Repeated
    # text is ambiguous unless every matching sentence supports the same fact,
    # and a chunk with conflicting return windows cannot prove one alone.
    if _NONCURRENT.search(normalized(content)):
        return False
    windows = {parsed[0] for sentence in sentences(content) if (parsed := window(sentence)) is not None}
    if len(windows) > 1:
        return False
    for part in sentences(quote):
        matches = [window(sentence) for sentence in sentences(content) if part in sentence]
        if matches and all(
            parsed is not None and re.search(rf"(?<!\w){parsed[1]}(?!\w)", normalized(part))
            and claim.days == parsed[0].days and claim.unit in {None, parsed[0].unit}
            and claim.start in {None, parsed[0].start} for parsed in matches
        ):
            return True
    return False


_COMP_MORE = r"more\s+th[ae]n|over|above|past|beyond|greater\s+th[ae]n"
_COMP_LESS = r"less\s+th[ae]n|under|below|within"
_ELAPSED_COMP = rf"(?P<comp>{_COMP_MORE}|{_COMP_LESS})"
_ELAPSED_UNITS = r"(?:calendar\s+|business\s+|working\s+)?days?"
_ELAPSED_TAIL = (
    r"(?:\s+(?:have\s+passed|has\s+passed|passed|ago|later|"
    r"since\s+delivery|after\s+delivery|from\s+delivery|ok|okay|allowed|fine|too\s+late|work))?"
)
_ELAPSED = re.compile(
    rf"(?:(?:and\s+)?(?:what|wat|how)\s+(?:if|about)\s+"
    rf"|is\s+(?:that|it)\s+(?:still\s+)?(?:possible|ok|okay|allowed|fine|too\s+late)\s+"
    rf"|if\s+|after\s+)?"
    rf"(?:(?:it(?:'s|s|\s+has|\s+is)?\s+(?:been\s+)?)|(?:there\s+(?:has|have)\s+been\s+))?"
    rf"(?:{_ELAPSED_COMP}\s+|after\s+)?(?P<elapsed>[0-9]{{1,4}})\s*{_ELAPSED_UNITS}{_ELAPSED_TAIL}[?.]?"
)
_RETURN_TARGET = r"(?:it|that|(?:(?:an?|the|my|this) )?(?:item|product|purchase|order|merchandise))"
_STANDALONE_ELAPSED = re.compile(
    rf"(?:(?:can|could|may) (?:i|a customer|customers|you) return(?: {_RETURN_TARGET})?"
    rf"|(?:am i|are customers) able to return(?: {_RETURN_TARGET})?"
    rf"|is (?:it possible to return(?: {_RETURN_TARGET})?|a return (?:allowed|accepted|permitted))"
    rf"|what if (?:i|a customer|customers|you) return(?: {_RETURN_TARGET})?)"
    rf" (?:(?:after|{_ELAPSED_COMP}) (?P<elapsed_after>[0-9]{{1,4}})\s*(?:calendar )?days?(?: (?:since|after|from) delivery)?|(?P<elapsed_before>[0-9]{{1,4}})\s*(?:calendar )?days? (?:since|after|from) delivery)[?.]?"
)
_RETURN_TOPIC = re.compile(rf"returns?(?: (?:policy|{_RETURN_PERIOD}))?")
_GENERAL_RETURN_QUESTION = re.compile(
    rf"(?:(?:what is|what's) (?:the|your) )?returns? (?:policy|{_RETURN_PERIOD})[?.]?"
)
# shortcut: quote only this standalone clause until other policies have reviewed extractors.
_EXTRACTIVE_RETURN_WINDOW = re.compile(
    r"eligible (?:products|items) can be returned within [1-9][0-9]{0,3} calendar days? after delivery[.]",
    re.ASCII | re.IGNORECASE,
)


def is_general_return_question(question: str) -> bool:
    return _GENERAL_RETURN_QUESTION.fullmatch(normalized(question)) is not None


def extract_return_window(prompt: RagPrompt) -> tuple[str, SourceReference] | None:
    """Select a complete return-window sentence, never an arbitrary chunk excerpt."""
    if not is_general_return_question(prompt.question):
        return None
    facts = set()
    excerpt = None
    for source in prompt.sources:
        for sentence in sentences(source.content):
            if parsed := window(sentence):
                if _NONCURRENT.search(normalized(source.content)):
                    return None
                facts.add(parsed[0])
                if excerpt is None and _EXTRACTIVE_RETURN_WINDOW.fullmatch(sentence):
                    excerpt = sentence, source
    return excerpt if len(facts) == 1 else None


_ELAPSED_PROPOSAL = re.compile(
    r"at (?P<elapsed>[0-9]{1,4}) (?:calendar )?days(?: after delivery)?,? "
    r"(?:the )?return (?:deadline|window) (?:has passed|has not passed|is still open)[.]?"
)
_WINDOW_VERDICT = re.compile(
    rf"(?:the )?(?:return )?request is (?P<timing>within|outside) "
    rf"(?:the )?{_DAY_COUNT} return {_RETURN_PERIOD}[.]?"
)

_WORD_TOKEN = re.compile(r"[a-z0-9]+")
_POLICY_CONCEPT_FAMILIES: tuple[frozenset[str], ...] = (
    frozenset({"cancel", "cancels", "canceled", "cancelled", "canceling", "cancelling", "cancellation", "void"}),
    frozenset({"exchange", "exchanges", "exchanging"}),
    frozenset({"track", "tracking"}),
    frozenset({"warranty", "warranties"}),
    frozenset({"hours", "open", "opens", "opening", "close", "closes", "closing"}),
    frozenset({"stock", "leftover", "inventory", "quantity", "units", "price", "cost", "available", "availability"}),
)
_QUESTION_FILLER_TERMS = frozenset({
    "available", "give", "help", "know", "left", "many", "much", "need", "please",
    "tell", "there", "want", "what",
})


def has_topic_mismatch(
    question: str,
    claim_texts: tuple[str, ...] | list[str],
    cited_sources: tuple[SourceReference, ...] | list[SourceReference],
    *,
    chat_scope: bool = False,
    has_topic_hint: bool = False,
) -> bool:
    """Return True when the question asks about a subject unsupported by all cited evidence and claims."""
    q_tokens = set(_WORD_TOKEN.findall(normalized(question)))
    matched_families = [family for family in _POLICY_CONCEPT_FAMILIES if q_tokens & family]
    evidence_tokens: set[str] = set()
    for text in claim_texts:
        evidence_tokens.update(_WORD_TOKEN.findall(normalized(text)))
    for source in cited_sources:
        evidence_tokens.update(_WORD_TOKEN.findall(normalized(source.document_title)))
        evidence_tokens.update(_WORD_TOKEN.findall(normalized(source.content)))
    if matched_families and not any(evidence_tokens & family for family in matched_families):
        return True

    # General lexical relevance guard for standalone ASCII questions in chat_scope:
    # if the question names specific meaningful content terms and none of them
    # appear in any cited source or claim, the answer is off-topic.
    if chat_scope and not has_topic_hint and question.isascii():
        meaningful = [
            term for term in _meaningful_terms(_topic_tokens(question))
            if term not in _QUESTION_FILLER_TERMS
        ]
        if meaningful:
            ev_terms = set()
            for text in claim_texts:
                ev_terms.update(_topic_tokens(text))
            for source in cited_sources:
                ev_terms.update(_topic_tokens(source.document_title))
                ev_terms.update(_topic_tokens(source.content))
            if not any(_same_term(q_term, e_term) for q_term in meaningful for e_term in ev_terms):
                return True
    return False


def is_elapsed_followup(question: str) -> bool:
    return _ELAPSED.fullmatch(normalized(question)) is not None


def elapsed_comparator(question: str) -> str | None:
    q = normalized(question)
    match = _ELAPSED.fullmatch(q) or _STANDALONE_ELAPSED.fullmatch(q)
    if match is None or not match.groupdict().get("comp"):
        return None
    comp = match["comp"]
    return "more" if re.fullmatch(_COMP_MORE, comp) else "less"


def elapsed_return_policy(prompt: RagPrompt, topic: str | None) -> tuple[int, Window, SourceReference, bool] | None:
    q = normalized(prompt.question)
    standalone = False
    elapsed_value: int | None = None
    comp = elapsed_comparator(prompt.question)
    if (
        prompt.topic_hint is not None
        and topic is not None
        and _RETURN_TOPIC.fullmatch(normalized(topic))
        and (elapsed := _ELAPSED.fullmatch(q)) is not None
    ):
        elapsed_value = int(elapsed["elapsed"])
    elif (standalone_match := _STANDALONE_ELAPSED.fullmatch(q)) is not None:
        standalone = True
        elapsed_value = int(standalone_match["elapsed_after"] or standalone_match["elapsed_before"])
    if elapsed_value is None:
        return None
    rules = {}
    for source in prompt.sources:
        if _NONCURRENT.search(normalized(source.content)):
            continue
        for sentence in sentences(source.content):
            if parsed := window(sentence):
                rules.setdefault(parsed[0], source)
    if len(rules) != 1:
        return None
    (fact, source), = rules.items()
    if fact.unit not in {None, "calendar"} or fact.start not in {None, "delivery"}:
        return None
    if comp == "more" and elapsed_value < fact.days:
        return None
    if comp == "less" and elapsed_value > fact.days:
        return None
    return elapsed_value, fact, source, standalone


def needs_elapsed_comparison(text: str, elapsed: int, fact: Window) -> bool:
    text = normalized(text)
    if match := _ELAPSED_PROPOSAL.fullmatch(text):
        return int(match["elapsed"]) == elapsed
    if match := _WINDOW_VERDICT.fullmatch(text):
        return int(match["days"]) == fact.days and (match["timing"] == "within") != (elapsed <= fact.days)
    return False


def needs_elapsed_answer(text: str, elapsed: int, fact: Window) -> bool:
    if needs_elapsed_comparison(text, elapsed, fact):
        return True
    claims = return_time_claim(text)
    if claims and any(c.days == fact.days for c in claims):
        norm = normalized(text)
        if not re.search(rf"(?<!\w){elapsed}(?!\w)", norm) and not re.search(
            r"^(?:yes|no)\b|\b(?:is|are|that's|that is)\s+(?:within|outside)\b", norm,
        ):
            return True
    return False


def format_elapsed_return_answer(
    elapsed: int,
    fact: Window,
    source: SourceReference,
    *,
    standalone: bool,
    comp: str | None = None,
) -> str:
    if comp == "more":
        timing = "outside"
        phrase = f"more than {elapsed} days"
    elif comp == "less":
        timing = "within"
        phrase = f"less than {elapsed} days"
    else:
        timing = "within" if elapsed <= fact.days else "outside"
        phrase = f"{elapsed} days"
    if not standalone and fact.unit == "calendar" and fact.start == "delivery":
        return (
            f"If it's been {phrase} since delivery, that's {timing} the "
            f"{fact.days}-calendar-day return window. [{source.number}]"
        )
    unit_label = f"{fact.unit}-" if fact.unit else ""
    verdict = "Yes" if timing == "within" else "No"
    return f"{verdict}, {phrase} is {timing} the {fact.days}-{unit_label}day return window. [{source.number}]"
