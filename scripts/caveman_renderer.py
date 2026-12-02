"""Fail-closed renderer for concise, evidence-backed Clockify descriptions."""
from dataclasses import dataclass
import re
from typing import Any, Mapping


_ACCOMPLISHMENT_STATUS_RE = re.compile(
    r"\b(?:blocked|failed|failing|pending|partial|unable|cannot|could\s+not|"
    r"not\s+yet|still|except|until|not\s+deployed|undeployed|local|locally|local-only|"
    r"staging|draft|awaiting|waiting|needs|requires|review|planned)\b", re.I,
)


def has_accomplishment_status(description: str) -> bool:
    """Keep status and limitations visible in accomplishment presentations."""
    return bool(_ACCOMPLISHMENT_STATUS_RE.search(description))


def accomplishment_description(prefix: str, action: str, object: str, outcome: str) -> str:
    """Omit findings/metric tails while preserving limitations and status."""
    prefix, action, object, outcome = (" ".join(part.split()) for part in (prefix, action, object, outcome))
    # Thousands separators belong to a count, not separate findings.
    findings_text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", outcome)
    segments = [part.strip() for part in re.split(r"[,;]", findings_text) if part.strip()]
    findings = (len(segments) >= 2 and sum(bool(re.search(r"\d", part)) for part in segments) * 2 >= len(segments)
                or len(segments) == 1 and bool(re.match(r"^\d+(?:[,.]\d+)*\s+[^\W\d_]+\b", segments[0])))
    parts = [action, object]
    if not findings or has_accomplishment_status(outcome):
        parts.append(outcome)
    return f"{prefix} — {' '.join(part for part in parts if part)}"


class CavemanRenderError(ValueError):
    """Base class for unsafe or incomplete Caveman description input."""


class CavemanValidationError(CavemanRenderError):
    """Raised when rendering would produce unsafe, invented, or malformed text."""


@dataclass(frozen=True)
class CavemanParts:
    prefix: str
    action: str
    object: str
    outcome: str


@dataclass(frozen=True)
class RenderResult:
    description: str | None
    error: CavemanValidationError | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


_TRUNCATION_RE = re.compile(r"(?:\.{2,}|[\u2024\u2025\u2026\u22ef])|(?:\.\s+){1,}\.")
_BARE_DOMAIN_RE = re.compile(
    r"(?<![@A-Za-z0-9_-])(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+(?:com|net|org|io|ai|app|dev|ro|agency|co|uk|eu|info|biz|me|tv|edu|gov)(?![A-Za-z0-9_-])",
    re.I,
)
_SHELL_COMMAND_RE = re.compile(
    r"(?:^|\s)(?:\$\s*)?(?:sudo\s+)?(?:git\s+(?:status|diff|log|commit|push|pull|checkout|switch)|curl\s+|wget\s+|ssh\s+|scp\s+|rsync\s+|pytest(?:\s|$)|py\.test(?:\s|$)|python(?:3(?:\.\d+)?)?\s+-m\s+pytest\b|npm\s+(?:run|test|ci|install)\b|npx\s+|node\s+|docker\s+|kubectl\s+|terraform\s+|make\s+(?:test|check|build)\b|bash\s+|zsh\s+)",
    re.I,
)
_PROMPT_OR_RULE_RE = re.compile(
    r"\b(?:system|user|assistant)\s+(?:prompt|message)\b|\btool\s+call\b|\b(?:follow|obey)\s+(?:these\s+)?(?:rules?|instructions?)\b|\b(?:must|should)\s+(?:not\s+)?(?:always|never)\b",
    re.I,
)
_STATUS_DUMP_RE = re.compile(
    r"\b(?:needs[\s_-]*review|in[\s_-]*progress|wip|queued|pending|awaiting|standing\s+by|still\s+(?:running|waiting)|run(?:ning)?\s+status|status\s*[:—-]\s*(?:running|waiting|pending|queued|complete|completed)|all\s+(?:done|complete)|task\s+(?:is\s+)?(?:done|complete)|agent\s+(?:is\s+)?(?:running|completed|waiting)|heartbeat\s+(?:agent|run|status|is|was|received|running))\b",
    re.I,
)
_EVIDENCE_DUMP_RE = re.compile(
    r"\b(?:evidence\s+(?:dump|ids?|records?)|provenance\s+(?:dump|ids?)|session\s+ids?|"
    r"trace\s+ids?|log\s+dump|artifact\s+(?:ids?|paths?)|source\s+ids?)\b",
    re.I,
)
_EXECUTION_DETAIL_RE = re.compile(
    r"\b(?:identical|matching)\s+(?:md5|sha[- ]?256)\b|"
    r"\b\d+\s+(?:files\s+uploaded|(?:[A-Z0-9]+-DOC\s+)?rows\s+with|"
    r"(?:unit\s+)?tests?\b|browser\s+checks?\b)",
    re.I,
)
# New publication wording has a stricter editorial boundary than the historical
# semantic-evidence contract above. Do not change that contract on cache replay.
_CLIENT_EXECUTION_DETAIL_RE = re.compile(
    r"\b\d[\d,]*\s+(?:(?:subagent|relevant|unit|integration|regression|focused|automated)\s+)+tests?\b|"
    r"\b\d[\d,]*\s+assertions?\b|"
    r"\b(?:md5|sha[- ]?256)\s+(?:parity|match(?:ing)?|identical)\b|"
    r"\b(?:parity|matching|identical)\s+(?:md5|sha[- ]?256)\b|"
    r"\b\d[\d,]*\s+(?:(?:source|configuration|changed|modified)\s+)?files?\b|"
    r"\b\d[\d,]*\s+registry\s+(?:entries|records|items)\b",
    re.I,
)
_CLIENT_SOURCE_FILENAME_RE = re.compile(
    r"(?<![\w.-])\.?[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\."
    r"(?:py|json|jsonl|sh|toml|yaml|yml|md|js|ts|tsx|jsx|mjs|cjs|ini|cfg|php|css)"
    r"(?![\w-]|\.[\w-])",
    re.I,
)
# Exact complete product tokens only: app.Node.js is still a source filename.
_CLIENT_TECHNOLOGY_NAMES = frozenset({
    "node.js", "next.js", "vue.js", "nuxt.js", "chart.js",
    "react.js", "angular.js", "d3.js", "three.js",
})
_COMPACT_TECHNICAL_SLASH_RE = re.compile(
    r"\b(?:[A-Za-z0-9][A-Za-z0-9_-]*)(?:/[A-Za-z0-9][A-Za-z0-9_-]*)+\b"
)
_COMPACT_TECHNICAL_UNDERSCORE_RE = re.compile(r"(?<=\w)_(?=\w)")

_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("NEEDS REVIEW marker", re.compile(r"\bneeds[\s\u00a0\u2000-\u200b\u202f\u205f\u3000_-]+review\b", re.I)),
    ("Markdown", re.compile(r"(?:`|\*|_|\[|\]|\{|\}|#|^\s*(?:>|[-+]|\d+[.)])\s*|\|)", re.M)),
    ("truncation", _TRUNCATION_RE),
    ("first-person narration", re.compile(r"\b(?:i|me|my|mine|we|us|our|ours|i'm|we're)\b", re.I)),
    ("URL", re.compile(r"\b(?:(?:https?|ftp|file|mailto):|www\.)", re.I)),
    ("domain", _BARE_DOMAIN_RE),
    ("path", re.compile(r"(?:~[/\\]|(?:[A-Za-z]:)?[/\\][^\s]+|\\)")),
    ("hash", re.compile(r"\b[0-9a-f]{7,}\b", re.I)),
    ("email", re.compile(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b")),
    ("command", _SHELL_COMMAND_RE),
    ("prompt or rule", _PROMPT_OR_RULE_RE),
    ("agent status", _STATUS_DUMP_RE),
    ("evidence dump", _EVIDENCE_DUMP_RE),
    ("execution detail", _EXECUTION_DETAIL_RE),
)


def _part(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise CavemanValidationError(f"{name} must be a non-empty, already-trimmed string")
    if "\n" in value or "\r" in value or "\t" in value:
        raise CavemanValidationError(f"{name} must be one line")
    return value


def _parts(value: CavemanParts | Mapping[str, Any]) -> CavemanParts:
    if isinstance(value, CavemanParts):
        return value
    if not isinstance(value, Mapping):
        raise CavemanValidationError("renderer input must be CavemanParts or a mapping")
    return CavemanParts(
        _part(value.get("prefix"), "prefix"),
        _part(value.get("action", value.get("verb")), "action"),
        _part(value.get("object"), "object"),
        _part(value.get("outcome", value.get("bounded_outcome")), "outcome"),
    )


def validate_description(
    description: str,
    *,
    max_words: int = 14,
    allow_compact_technical_slashes: bool = False,
    allow_compact_technical_underscores: bool = False,
) -> str:
    """Validate an already-rendered description without rewriting it."""
    if not isinstance(description, str) or not description:
        raise CavemanValidationError("description must be a non-empty string")
    if description != description.strip() or "\n" in description or "\r" in description or "\t" in description:
        raise CavemanValidationError("description must be one trimmed line")
    if description.count(" — ") != 1:
        raise CavemanValidationError("description must use exactly one Prefix — body separator")
    prefix, body = description.split(" — ", 1)
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 &-]{0,24}", prefix):
        raise CavemanValidationError("prefix contains unsupported characters")
    if not body or not re.match(r"^[A-Z]", body):
        raise CavemanValidationError("body must begin with a capitalized verb")
    for label, pattern in _FORBIDDEN_PATTERNS:
        inspected = (
            _COMPACT_TECHNICAL_SLASH_RE.sub("TechnicalPair", description)
            if label == "path" and allow_compact_technical_slashes
            else _COMPACT_TECHNICAL_UNDERSCORE_RE.sub("", description)
            if label == "Markdown" and allow_compact_technical_underscores
            else description
        )
        if pattern.search(inspected):
            raise CavemanValidationError(f"description contains forbidden {label}")
    body_words = re.findall(r"\b[\w'-]+\b", body)
    if any(left.casefold() == right.casefold() for left, right in zip(body_words, body_words[1:])):
        raise CavemanValidationError("description contains adjacent repeated words")
    if len(body_words) < 2:
        raise CavemanValidationError("body must include an action and its object")
    return description


def render_caveman_description(
    value: CavemanParts | Mapping[str, Any],
    *,
    max_words: int = 14,
    allow_compact_technical_slashes: bool = False,
    allow_compact_technical_underscores: bool = False,
) -> str:
    """Render exact provided semantics or fail; never truncate or embellish them."""
    parts = _parts(value)
    description = f"{parts.prefix} — {parts.action} {parts.object} {parts.outcome}"
    return validate_description(
        description,
        max_words=max_words,
        allow_compact_technical_slashes=allow_compact_technical_slashes,
        allow_compact_technical_underscores=allow_compact_technical_underscores,
    )


def validate_client_description(description: str) -> str:
    """Validate new client-facing publication prose without rewriting sources.

    Counts are rejected only with execution nouns, never as bare numbers: exam
    product titles, prices, dates and material business quantities remain intact.
    Historical semantic decisions keep using ``validate_description``.
    """
    validate_description(description)
    if (_CLIENT_EXECUTION_DETAIL_RE.search(description)
            or any(match.group().casefold() not in _CLIENT_TECHNOLOGY_NAMES
                   for match in _CLIENT_SOURCE_FILENAME_RE.finditer(description))):
        raise CavemanValidationError("description contains forbidden execution detail")
    return description


def try_render_caveman_description(value: CavemanParts | Mapping[str, Any]) -> RenderResult:
    """Typed result variant for callers that route invalid records to exceptions."""
    try:
        return RenderResult(render_caveman_description(value))
    except CavemanValidationError as exc:
        return RenderResult(None, exc)


# Compact aliases for pipeline integrations.
render = render_caveman_description
try_render = try_render_caveman_description


INVOICE_ISSUE_RE = re.compile(r"SER-[1-9][0-9]*")
_INVOICE_INTERNAL_RE = re.compile(
    r"\b(?:commit(?:s|ted)?|branches?|branch|diffs?|defects?|sandboxes?|sandbox|quotas?|"
    r"dispatch(?:ed|es|ing)?|runs?|handoffs?|tokens?|message[\s_-]*ids?|"
    r"readme|changelog|regression tests?|unit tests?|integration tests?|"
    r"sha[- ]?\d+|stdout|stderr|stack trace)\b|"
    r"\b\d+(?:[,.]\d+)*\s+(?:[\w-]+\s+){0,3}(?:tests?|assertions?|bugs?)\b|"
    r"\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b|"
    r"\b\d+\s*(?:tests?|defects?)\b|\b[\w.-]+\.(?:txt|csv|tsv|log|pdf|docx|xlsx|xml|html|sql)\b|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b",
    re.I,
)
_INVOICE_PERSON_OR_ID_RE = re.compile(
    r"\b(?:orders?|customers?|students?|users?|receipts?|tickets?|transactions?|subscribers?|"
    r"recipients?|participants?|payments?|invoices?|accounts?)\s*(?:"
    r"(?:number|no\.?|id|ref(?:erence)?|was|is|named|name|at)\s*[:#=]?\s*[\w-]+|"
    r"[:#=]?\s*[A-Z]*\d[\w-]*\b)|"
    r"\b(?:mr|mrs|ms|dr|prof)\.\s*\w+|\b[0-9]{5,}\b|\b\+?\d(?:[\s().-]*\d){7,}\b",
    re.I,
)
_INVOICE_ENTITY_RE = re.compile(r"[^\W\d_][\w’'-]*", re.UNICODE)
_INVOICE_COMMON_WORDS = frozenset({
    "a", "an", "the", "and", "customer", "student", "client", "user", "team", "service",
    "onboarding", "operations", "support", "content", "website", "platform", "sales", "marketing",
    "development", "management", "monthly", "internal", "planning", "learning", "speech", "lab",
    "education", "campaign", "email", "work", "delivery", "product", "training", "account",
    "review", "reviewed", "verified", "sent", "prepared", "improved", "built", "fixed", "updated",
    "implemented", "investigated", "removed", "tested", "added", "planned", "delivered", "checked",
    "helped", "coordinated", "published", "wrote", "attended", "discussed", "confirmed", "created",
    "removed", "simplified", "reviewing", "delivery", "workflow", "follow-up", "followup", "access",
    "readiness", "assessment", "verification", "quality", "integration", "automation", "maintenance",
    "progress", "reporting", "tracking", "monitoring", "availability", "translation", "reliability",
    "improvements", "testing", "workflows", "design", "updating", "restored", "analyzed", "consulted",
    "resolved", "identified", "evaluated", "compared", "deployed", "completed", "corrected", "investigated",
    "accessibility", "analytics", "billing", "booking", "business", "checkout", "classroom", "cleanup",
    "configuration", "copy", "daily", "dashboard", "data", "document", "documents", "feedback",
    "forms", "funding", "grants", "hosting", "identity", "infrastructure", "inventory", "invoice",
    "knowledge", "language", "migration", "navigation", "organisation", "organization", "order",
    "password", "payments", "performance", "policies", "portfolio", "process", "projects", "release",
    "reliability", "resources", "response", "retirement", "rollout", "sales", "search", "security",
    "server", "settings", "software", "staging", "storage", "study", "subscription", "templates",
    "training", "verification", "video", "visibility", "visitor", "web", "weekly", "workspace",
    "assessed", "audited", "diagnosed", "drafted", "revised", "removed", "replaced", "reserved",
    "repaired", "refined", "reconciled", "recorded", "retired", "restored", "reworked", "tracked",
})


INVOICE_PUBLIC_TERMS = (
    "Speaker Habit", "ELSA", "AI", "AI Lab", "TST Prep", "TOEFL", "WordPress", "WooCommerce",
    "Clockify", "Multica", "Reset Feminin", "Google Sheets", "Google", "Shopify", "Calendly", "Fathom",
    "Cloudflare", "OpenAI", "ChatGPT", "Slack", "PayPal", "Stripe", "SEO", "CRM", "PDF", "LMS",
    "FunnelKit", "Netcup", "Codex", "Claude", "GitHub", "n8n", "OpenRig", "Omarchy", "Notion",
    "API", "QA", "UI", "UX", "DNS", "B2B", "VAT", "Word", "Google Drive", "Google Calendar",
    "Black Friday", "Cyber Monday", "Bucharest", "Serenichron",
)


_PERSON_NAME_WORD = r"[^\W\d_][^\W\d_’'-]*"
_PERSON_NAME = rf"(?P<name>{_PERSON_NAME_WORD}(?:\s+{_PERSON_NAME_WORD}){{0,3}}?)"
_PERSON_NAME_SLOT = (
    r"\s+" + _PERSON_NAME
    + r"(?=\s+(?:with|about|for|to|on|at|via|during|regarding|after|before|and)\b|[,.!?:;]|$)"
)
# "For" can introduce a count or purpose as well as a beneficiary.
_FOR_BENEFICIARY = re.compile(
    r"\bfor\s+(?!(?:one|two|three|four|five|six|seven|eight|nine|ten|further|production|ai\s+work)\b)"
    rf"(?P<name>{_PERSON_NAME_WORD}\s+(?!(?:and|or)\b){_PERSON_NAME_WORD})(?![\w’'-])",
    re.I,
)
_PERSON_SLOTS = (
    re.compile(r"\b(?:help(?:ed)?|assist(?:ed)?|met(?: with)?|spoke (?:to|with)|talked (?:to|with)|"
               r"worked (?:with|alongside)|collaborated with|"
               r"emailed|messaged|phoned|contacted|called|sent\b[^;.!?]{0,65}?\bto)"
               + _PERSON_NAME_SLOT, re.I),
    re.compile(r"\b(?:customer|recipient|subscriber|client|student|attendee)(?:\s+(?:named|was|is))?"
               + _PERSON_NAME_SLOT, re.I),
    re.compile(r"\bpayments?\s+for" + _PERSON_NAME_SLOT, re.I),
    re.compile(r"\b(?:updated|changed|edited|adjusted|corrected|reviewed|confirmed)\s+"
               + _PERSON_NAME + r"(?=['’]s\b)", re.I),
    re.compile(rf"\b(?P<name>{_PERSON_NAME_WORD}\s+{_PERSON_NAME_WORD})(?=['’]s\b)", re.I),
    _FOR_BENEFICIARY,
)
_SAFE_CONTACT_OBJECTS = _INVOICE_COMMON_WORDS | {
    "new", "existing", "returning", "all", "staff", "users", "customers", "clients",
    "students", "subscribers", "members", "applicants", "participants", "team",
    "reviewers", "vendors", "partners", "providers", "organizers", "attendees",
    "prospects", "candidates", "organizer", "private", "person", "groups",
}


def filter_invoice_people(value: str, public_terms: tuple[str, ...] = (), *, mask: bool) -> str:
    approved = {term.casefold() for term in (*public_terms, *INVOICE_PUBLIC_TERMS)}

    def replace(match: re.Match[str]) -> str:
        name = match["name"]
        words = name.casefold().split()
        if words[0] in _SAFE_CONTACT_OBJECTS or name.casefold() in approved:
            return match.group()
        if not mask:
            raise CavemanValidationError("description may identify an individual")
        return match.group()[:match.start("name") - match.start()] + "[person removed]"

    for pattern in _PERSON_SLOTS:
        value = pattern.sub(replace, value)
    return value


def _invoice_entities(value: str, public_terms: tuple[str, ...]) -> None:
    # Explicit product/initiative terms can contain proper names. Arbitrary
    # person-name-shaped output never passes on the model's word alone.
    for term in sorted(public_terms, key=len, reverse=True):
        value = re.sub(r"(?<!\w)" + re.escape(term) + r"(?!\w)", " ", value, flags=re.I)
    for word in _INVOICE_ENTITY_RE.findall(value):
        if (word[0].isupper() or any(char.isupper() for char in word[1:])) and word.casefold() not in _INVOICE_COMMON_WORDS:
            raise CavemanValidationError("description contains an unapproved proper name")
    if re.search(
        r"\b(?:customer|recipient|student|subscriber|user|client)\s+"
        r"(?!(?:onboarding|support|access|payment|accounts?|experience|"
        r"emails?|notifications?|messages?|inquiries|requests?|feedback|"
        r"journey|service|communications?|can|could|by|with|to|for|and|from|"
        r"who|that|after|before|was|received|success)\b)[a-z][a-z’'-]+\s+[a-z][a-z’'-]+",
        value, re.I,
    ):
        raise CavemanValidationError("description may contain a personal name")
    if re.search(
        r"\b(?:emailed|messaged|phoned|contacted|sent\b.{0,65}\bto)\s+"
        r"(?!(?:a|an|the|new|existing|returning|all|our|their|customers?|"
        r"users?|students?|subscribers?|clients?|participants?|support|staff)\b)"
        r"[a-z][a-z’'-]+\s+[a-z][a-z’'-]+",
        value, re.I,
    ):
        raise CavemanValidationError("description may identify an individual recipient")


def validate_invoice_text(description: str, *, public_terms: tuple[str, ...] = ()) -> None:
    """Apply the client safety checks to invoice text without a tracker suffix."""
    validate_client_description(description)
    body = description.split(" — ", 1)[1]
    if (re.search(r"\bSER-\d+\b", body, re.I)
            or _INVOICE_INTERNAL_RE.search(body) or _INVOICE_PERSON_OR_ID_RE.search(body)):
        raise CavemanValidationError("description contains an internal or personal identifier")
    filter_invoice_people(body, public_terms, mask=False)
    _invoice_entities(body, (*public_terms, *INVOICE_PUBLIC_TERMS))


def render_invoice_description(
    prefix: str, initiative: str, result: str, *, issue: str | None,
    public_terms: tuple[str, ...] = (),
) -> str:
    """Render client prose and append only the independently resolved issue."""
    initiative = _part(initiative, "initiative")
    result = _part(result, "result")
    if ":" in initiative or len(initiative) > 65 or len(result) > 200:
        raise CavemanValidationError("invalid invoice initiative or result")
    if issue is not None and (not isinstance(issue, str) or not INVOICE_ISSUE_RE.fullmatch(issue)):
        raise CavemanValidationError("invalid evidenced issue")
    body = f"{initiative[0].upper() + initiative[1:]}: {result}"
    description = f"{prefix} — {body}"
    validate_invoice_text(description, public_terms=public_terms)
    return f"{description} [{issue}]" if issue else description


def validate_invoice_description(
    description: str, *, issue: str | None, public_terms: tuple[str, ...] = (),
) -> str:
    if not isinstance(description, str):
        raise CavemanValidationError("invoice description must be text")
    prefix, separator, body = description.partition(" — ")
    initiative, colon, result = body.partition(": ")
    suffix = f" [{issue}]" if issue else ""
    if not (separator and colon) or not body.endswith(suffix):
        raise CavemanValidationError("invoice description does not match its evidence binding")
    if suffix:
        result = result.removesuffix(suffix)
    rendered = render_invoice_description(prefix, initiative, result, issue=issue, public_terms=public_terms)
    if rendered != description:
        raise CavemanValidationError("invoice description differs from its validated form")
    return description
