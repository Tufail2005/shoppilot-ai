"""Bounded business request grammar. A match proposes a read, never authorizes it."""

import re
import unicodedata
from dataclasses import dataclass

from app.schemas import chat_tools as schema

ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth")
_ORDINAL = r"(?:number [0-9]+|# ?[0-9]+|[0-9]+(?:st|nd|rd|th)|" + "|".join(ORDINALS) + ")"
_LATEST = r"latest|newest|most recent|last"
_READ = r"(?:show(?: me)?|list|view|see|get|find|look up|display)"
_POLITE = r"(?:(?:can|could|would|will) (?:you|i) )?(?:please )?"
_INDIRECT = r"(?:(?:i'd like to|i would like to|i need to|help me) )?"
_UUID = schema.UUID_PATTERN
_MIXED = re.compile(
    r"\b(?:and|then|also|or)\s+(?:(?:then|also|please)\s+)*(?:show|list|view|find|check|tell|calculate|"
    r"open|create|cancel|return|refund|close|update|track)\b"
    r"|\b(?:orders?|tickets?|purchases|support requests?)\s+(?:and|or)\s+(?:my |the )?(?:orders?|tickets?|refunds?)\b"
    r"|\?\s+\S"
)
_ATTRIBUTED_QUOTE = re.compile(
    r'(?P<question>[^?]+\?) (?:i am|i\'m) quoting (?:"[^"]+"|“[^”]+”)'
    r"(?: as (?:an example|context))?"
)
_ACTION_PREFIX = (
    r"^(?:please )?(?:(?:can|could|would|will) you |(?:i want|i need|i'd like) (?:you )?to )?(?:please )?"
)
_ACTIONS = {
    "order": re.compile(_ACTION_PREFIX +
        rf"(?:cancel|void|delete|reorder|change|modify|update) (?:(?:my|the|this|that|an?|latest|newest|last|recent) )*"
        rf"(?:orders?\b|it\b|{_UUID}\b)"),
    "ticket": re.compile(_ACTION_PREFIX +
        r"(?:create|open|file|submit|raise|close|reopen|resolve|delete|escalate|update|modify|change|set|mark) "
        r"(?:(?:a|an|the|my|this|that|new|support|existing|latest|newest|last|recent) )*"
        rf"(?:tickets?\b|support requests?\b|(?:ticket )?status\b|{_UUID}\b)"),
    "refund": re.compile(_ACTION_PREFIX +
        r"(?:(?:issue|process|execute|approve|initiate|start|submit|request|authorize) "
        r"(?:me )?(?:(?:a|an|the|my|this|that|real|full) )*(?:refund|return)\b"
        rf"|(?:refund|return) (?:it\b|(?:my|this|that|the|order)\b|{_UUID}\b)"
        r"|(?:give|send|get) me (?:a |my |the )?refund\b)"),
}
_UNAVAILABLE_ORDER = re.compile(r"\b(?:tracking(?: (?:number|link|code|details))?|eta|delivery (?:date|time|estimate)"
                                r"|(?:when|what time) (?:will|does|did)\b.{0,100}\b(?:arrive|deliver(?:ed|y)?)\b)\b")


def normalized_request(question: str) -> str:
    text = " ".join(unicodedata.normalize("NFKC", question).casefold().replace("’", "'").split())
    text = re.sub(r"^(?:hi|hello|hey|thanks|thank you|good morning|good afternoon|good evening)[ ,!.:—–-]+\s*", "", text)
    return re.sub(r"(?:[, ]+(?:please|thanks|thank you))$", "", text.rstrip(" ?.!")).strip()


def unsupported_action(text: str) -> str | None:
    return next((kind for kind, pattern in _ACTIONS.items() if pattern.match(text)), None)


def unavailable_order_facts(text: str) -> bool:
    return bool(_UNAVAILABLE_ORDER.search(text))


def conflicting_request(text: str, intent: str | None = None) -> bool:
    if intent == "knowledge" and (quoted := _ATTRIBUTED_QUOTE.fullmatch(text)):
        # This is only a routing predicate. The question and quote still reach RAG intact.
        text = quoted["question"]
    ids = re.findall(rf"(?<![\w-]){_UUID}(?![\w-])", text)
    if _MIXED.search(text) or len(ids) > 1:
        return True
    if intent in {"order", "ticket", "refund"}:
        ordinals = re.findall(rf"\b(?:the|my) ({_ORDINAL})(?= |$)", text)
        latest = re.search(rf"\b(?:{_LATEST}) (?:order|ticket)\b", text)
        if len(ordinals) > 1 or (ids and (latest or ordinals)) or (latest and ordinals):
            return True
    return False


def list_request(text: str, kind: str, *, indirect: bool = False) -> dict | None:
    """Match the entire list request, including its exact status and pagination."""
    resource = r"orders|purchases|order history" if kind == "order" else r"tickets|support requests"
    statuses = schema.OrderStatus if kind == "order" else schema.TicketStatus
    status = "|".join(re.escape(s).replace("_", "[_ ]") for s in statuses.__args__)
    page = r"(?:[,; ]+(?:with )?(?:limit|offset) [0-9]+){0,2}"
    prefix = _POLITE + (_INDIRECT if indirect else "")
    match = re.fullmatch(
        rf"{prefix}(?:{_READ} )?(?:(?:all|any|some) )?(?:my |the )?(?:most )?(?:recent )?"
        rf"(?:(?P<status>{status}) )?(?:{resource})(?: (?:with status|status) (?P<after>{status}))?(?P<page>{page})",
        text,
    ) or re.fullmatch(
        rf"(?:what|which) (?:(?P<status>{status}) )?(?:{resource}) "
        rf"(?:do i have|have i placed|have i opened|are mine|are there|are (?:my|the) (?:{resource}))"
        rf"(?: (?P<after>{status}))?(?P<page>{page})", text,
    ) or re.fullmatch(
        r"(?:what (?:did i buy|have i bought)|(?:do i have|have i got) (?:any |some )?"
        rf"(?:(?P<status>{status}) )?(?:{resource}))(?P<page>{page})"
        if kind == "order" else
        rf"(?:do i have|have i got) (?:any |some )?(?:(?P<status>{status}) )?(?:{resource})(?P<page>{page})",
        text,
    )
    if match is None:
        return None
    fields = match.groupdict()
    if fields.get("status") and fields.get("after"):
        return None
    filters = {}
    selected = fields.get("status") or fields.get("after")
    if selected:
        filters["status"] = selected.replace(" ", "_")
    for name, value in re.findall(r"(limit|offset) ([0-9]+)", fields["page"]):
        if name in filters or len(value) > 4:
            return None
        filters[name] = int(value)
    return filters


@dataclass(frozen=True)
class Detail:
    kind: str | None
    selector: dict
    include_messages: bool = False


def _target(value: str, kind: str | None) -> Detail | None:
    resource = r"order|ticket|support request"
    if match := re.fullmatch(rf"(?:my |the )?(?P<kind>{resource}) (?:#|id )?(?P<id>{_UUID})", value):
        return Detail("ticket" if match["kind"] == "support request" else match["kind"],
                      {"by": "id", "id": match["id"]})
    if match := re.fullmatch(rf"(?:my |the )?(?:{_LATEST}) (?P<kind>{resource})", value):
        return Detail("ticket" if match["kind"] == "support request" else match["kind"], {"by": "latest"})
    if re.fullmatch(r"my (?:only )?open (?:ticket|support request)", value):
        return Detail("ticket", {"by": "sole_open"})
    if match := re.fullmatch(rf"(?:the )?(?P<number>{_ORDINAL}) (?:one|(?P<kind>{resource}))"
                             r"(?: (?:from|in) (?:that|the|my) list)?", value):
        token = match["number"]
        if token in ORDINALS:
            position = ORDINALS.index(token) + 1
        else:
            digits = re.search(r"[0-9]+", token)[0]
            position = int(digits) if len(digits) <= 2 else 0
            if token[-1].isalpha():
                suffix = {1: "st", 2: "nd", 3: "rd"}.get(position, "th")
                if not token.endswith(suffix):
                    position = 0
        target_kind = "ticket" if match["kind"] == "support request" else match["kind"]
        return Detail(target_kind or kind, {"by": "reference", "position": position})
    if match := re.fullmatch(rf"(?:it|(?:this|that|the) (?:one|(?P<kind>{resource})))", value):
        target_kind = "ticket" if match["kind"] == "support request" else match["kind"]
        return Detail(target_kind or kind, {"by": "reference"})
    return None


def detail_request(text: str, *, indirect: bool = False) -> Detail | None:
    prefix = _POLITE + (_INDIRECT if indirect else "")
    pattern = (
        rf"{prefix}(?:(?:what is|what's|show(?: me)?) (?:the )?"
        r"(?:tracking (?:number|link|code)|eta|delivery (?:date|time)) (?:for|of) |"
        r"(?:what is|what's|check|show(?: me)?) (?:the )?(?:current |delivery |shipping )?status (?:of|for|on) |"
        r"where is |where's |has |(?:when|what time) (?:will|does|did) |"
        rf"{_READ} (?:details (?:of|for|on) )?|tell me about )"
    )
    match = re.fullmatch(pattern + r"(?P<target>.+?)(?: (?:shipped|arrived|been delivered|arrive|be delivered))?", text)
    if match and (target := _target(match["target"], None)):
        return target
    # A named, explicit entity is meaningful on its own; a bare pronoun/ordinal is not.
    target = _target(text, None)
    if target and target.selector["by"] != "reference":
        return target
    messages = re.fullmatch(
        rf"{prefix}(?:{_READ}) (?:the )?(?:messages|replies|conversation) (?:on|for|from|in) (.+)"
        rf"|{prefix}(?:{_READ}) (.+?) (?:with (?:its |the )?)?(?:messages|replies)", text,
    )
    if messages and (target := _target(messages[1] or messages[2], "ticket")):
        return Detail(target.kind, target.selector, True)
    return None


def refund_request(text: str, *, indirect: bool = False) -> tuple[str, Detail] | None:
    prefix = _POLITE + (_INDIRECT if indirect else "")
    eligibility = (
        rf"(?:{prefix}(?:check (?:the )?(?:return )?eligibility (?:of|for|on)|"
        r"(?:am i|is it) (?:eligible|allowed|able) to return|(?:can|could|may) i return)"
        r" (.+)|(.+) (?:eligible|able) (?:for a return|to be returned))"
    )
    basis = (
        rf"{prefix}(?:calculate (?:the )?(?:potential |historical )?refund (?:basis )?(?:for|on)|"
        r"(?:show(?: me)?|explain|give me) (?:the )?(?:historical |recorded )?"
        r"(?:refund (?:calculation )?basis|merchandise subtotal) (?:for|of|on)|"
        r"how much (?:could|would|can) i get back (?:for|on)) (.+)"
    )
    if match := re.fullmatch(eligibility, text):
        target = _target(match[1] or re.sub(r"^is ", "", match[2]), "order")
        if target:
            return "check_return_policy", target
    if (match := re.fullmatch(basis, text)) and (target := _target(match[1], "order")):
        return "calculate_refund", target
    return None


def business_detail(text: str, *, indirect: bool = False) -> tuple[str | None, Detail] | None:
    if refund := refund_request(text, indirect=indirect):
        return refund
    if detail := detail_request(text, indirect=indirect):
        return None, detail
    return None
