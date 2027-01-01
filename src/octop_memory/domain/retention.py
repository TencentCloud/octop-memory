"""Source-based retention rules shared by capture, extraction and recall.

401/timeout keywords do not identify a source: users may discuss these normally.
Only an explicit host marker identifies synthetic output.
User/manual quotes of that envelope are not runtime errors. User withdrawal
directions have their own narrow policy, independent of runtime errors.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import NamedTuple, Protocol, runtime_checkable

from octop_memory.domain import withdrawals
from octop_memory.domain.datetime import as_utc
from octop_memory.domain.disclosure import OMITTED, permitted_prefix
from octop_memory.domain.identity import speaker_role
from octop_memory.types import AtomCard, Candidate, RawEvent

MANUAL_DOCUMENTS_META_KEY = "manual_documents/v1"
MANUAL_DOCUMENTS_RECALL_KEY = "manual_documents/recall/v1"


PROMPT_EXCLUSION_PREFIX = "prompt_excluded/v1/"
ORIGIN_PREFIX = "withdrawal/origin/v1/"
WITHDRAWN_REPLY = "withdrawn"


def prompt_exclusion_key(event_id: str) -> str:
    """Keep only an opaque ID while an archived source outlives its retired fact or parent."""
    return PROMPT_EXCLUSION_PREFIX + hashlib.sha256(event_id.encode()).hexdigest()


def manual_documents_revision(documents: dict[str, str]) -> str:
    """Revision of the two authoritative documents, including absent files."""
    canonical = {name: documents.get(name, "") for name in ("USER.md", "MEMORY.md")}
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def normalize_manual_fact(text: str) -> str:
    """Remove Markdown bullet/formatting whitespace while preserving factual values."""
    text = re.sub(r"^\s*[-+*]\s+", "", text)
    return " ".join(text.replace("**", "").replace("`", "").split())


def is_runtime_error(event: RawEvent) -> bool:
    """Identify synthetic assistant failures without filtering user error reports."""
    if event.event_type != "assistant_message" or event.payload.get("role") == "user":
        return False
    return event.payload.get("octop_runtime_error") is True


# A request to stop remembering is a control turn. Do not classify a reminder,
# a quoted example or a third person's report as a request from this user.
_WITHDRAWAL = re.compile(
    r"^(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)?"
    r"(?:(?:forget|stop\s+remembering|(?:do\s+not|don['\u2019]t)\s+(?:remember|store|retain))\s+"
    r"(?!to\s)(?:(?:about|that)\s+)?|(?:delete|remove|erase)\s+"
    r"(?=[^\n]*(?:from (?:your )?memory|my (?:personal )?data)))"
    r"|^(?:麻烦|请|能否|可以)?(?:你|帮我)?(?:忘记|忘掉|别再记住|不要(?:再)?(?:记住|记得|保存|记录)|"
    r"从记忆(?:里|中)(?:删除|移除|清除)|(?:删除|清除)(?=[^\n]*记忆))(?!了|要)",
    re.I,
)
_STOP = re.compile(
    r"^(?:请)?(?:(?:今后|以后|从现在起)(?:请)?(?:别|不要)(?:再)?|不再)(?:记住|记得|保存|记录|记)(?=我的|我对)"
    r"|^(?:please )?(?:(?:from now on,? )?(?:never|no longer)|from now on,? (?:do not|don't)) "
    r"(?:remember|store|retain) (?=my )",
    re.I,
)
_RESUME = re.compile(
    r"^(?:以后|今后|从现在起)?(?:请|可以)?(?:重新|恢复)(?:记住|记录|保存)(?=我的|我对)"
    r"|^(?:please )?resume (?:remembering|storing) (?=my )",
    re.I,
)
_POSTFIX = re.compile(
    r"^((?:那|这)(?:个|项|条)(?:周报的?)?(?:语言|语种|格式)(?:要求|偏好|设置)?)(?:请)?(?:忘掉|忘记)[。.]?$"
)
_REMOVE = re.compile(
    r"^(?:请|麻烦)?(?:你)?(?:把|将)((?:我的|我对)[^。.？！?\n]{1,100})从(?:你的)?记忆(?:里|中)(?:去掉|删掉|删除|清除|移除)[。.]?$"  # noqa: RUF001
)


def withdrawal_target(text: str) -> str | None:
    """Recognise an explicit request for suppression, never a deletion instruction."""
    body = text.strip()
    if postfix := _POSTFIX.fullmatch(body) or _REMOVE.fullmatch(body):
        return postfix[1]
    match = _WITHDRAWAL.match(body) or _STOP.match(body) or _RESUME.match(body)
    if match is None:
        return None
    target = body[match.end() :].strip(" \t。.?!？\uff01,，:：")
    if re.match(r"this\s*[:：]\s*my ", target, re.I):
        target = re.sub(r"^this\s*[:：]\s*", "", target, count=1, flags=re.I)
    # Bare 忘记 is also a common way to open a support question. It is
    # not a request to suppress a password, a PIN, or an appointment.
    if body.startswith(("忘记", "忘掉")) and re.search(r"怎么(?:办|找回|恢复|重置)|如何|咋办|了[，,？?]?$", body):
        return None
    return target or None


@dataclass(frozen=True)
class RecallOrigin:
    """Source policy only. Raw content never crosses into a prompt candidate."""

    session_id: str | None
    withdrawn: bool
    # A control and its complete reply are always hidden. Only a separately
    # quoted instruction can be evidence for a fact, never for raw search.
    instruction_hash: str | None = None
    topic_hash: str | None = None
    suppress_reply: bool = False
    detached_reply: bool = False


def _scope_key(
    event: RawEvent | OriginInput, statement: str, *, field: bool = False, legacy: bool = False
) -> str | None:
    """Address a short, exact user statement. Never infer consent by similarity."""
    host, user, session, thread = event.host, event.user, event.session_id, event.thread_id
    if not statement or len(statement) > 512 or not (user or session or thread):
        return None
    owner = [user] if user else [None, session, thread]
    supplied = event.payload.get("speaker") if isinstance(event, RawEvent) else event.speaker
    speaker = None if legacy else speaker_role(supplied)
    # Invalid or privacy-redacted identities cannot grant account authority
    # (withdrawal_receipts rejects them). They still inherit existing
    # restrictions. Otherwise removing a name would restore a hidden fact.
    if speaker and speaker["role"] == "participant":
        # A participant's name is meaningful in this conversation only.
        # It cannot grant control over the account or a namesake elsewhere.
        owner = [user, session, thread, "participant", speaker["name"].casefold()]
    normalized = statement.strip(" \t。.?!？\uff01").casefold()
    if not normalized:
        return None
    data = json.dumps([host, owner, normalized], ensure_ascii=False).encode()
    prefix = "withdrawal/field/v1/" if field else ("withdrawal/v1/" if legacy else "withdrawal/v2/")
    if field and statement.startswith("pending/"):
        prefix = "withdrawal/pending/v1/"
    return prefix + hashlib.sha256(data).hexdigest()


def preference_erratum(
    current: Candidate, previous: Candidate, atom: AtomCard, before: RawEvent, after: RawEvent
) -> list[tuple[str, str]] | None:
    """Recognize an explicit first-person typo, never infer one from a different value.

    The user states the entire corrected preference and says it has *always*
    applied. Require a unique prior declaration, the same speaker and field,
    and a literal value in both sources. Retain the original for inspection.
    """
    if (
        before.host != after.host
        or before.host in {"manual", "codex"}
        or not before.user
        or before.user != after.user
        or not before.session_id
        or before.session_id != after.session_id
        or before.thread_id != after.thread_id
        or as_utc(before.timestamp) >= as_utc(after.timestamp)
        or atom.raw_event_ids != [before.id]
        or previous.quote_event_id != atom.quote_event_id
        or previous.decided_by != "auto"
        or previous.status != "promoted"
        or previous.assertion != atom.assertion
        or previous.verbatim_quote != atom.verbatim_quote
        or previous.payload.get("scope") != current.payload.get("scope")
        or previous.payload.get("aspect") != current.payload.get("aspect")
        or previous.payload.get("value") == current.payload.get("value")
    ):
        return None
    for claim, event in ((previous, before), (current, after)):
        if (
            claim.candidate_type != "Preference"
            or claim.extractor_version != "v3.1"
            or not claim.subject_is_owner
            or claim.confidence != "high"
            or claim.recommended_action != "promote"
            or claim.raw_event_ids != [event.id]
            or claim.quote_event_id != event.id
            or event.event_type != "user_message"
            or event.payload.get("role", "user") != "user"
            or any(k in event.payload for k in ("speaker", "content_redacted", "manual_document_evidence", OMITTED))
        ):
            return None
    if not withdrawals.literal_erratum(before.content, after.content, previous, current):
        return None
    # Use the durable per-source exclusion checked for both live and
    # pruned citations. Matching text in another project remains valid.
    receipts = [(prompt_exclusion_key(before.id) + "/purged", WITHDRAWN_REPLY)]
    if label := turn_label(before):
        if label == turn_label(after):
            return None
        stamp = as_utc(after.timestamp).isoformat(timespec="microseconds")
        receipts.append((reply_guard_key(before, label), stamp + "|hold"))
    return receipts


def _exact_keys(event: OriginInput, text: str) -> tuple[str, ...]:
    # Prior to speaker isolation, an exact receipt covered every participant
    # of the same account. Keep honoring it without granting this authority
    # to new controls. Both versions use the same cutoff comparison.
    exact = _scope_key(event, text)
    if exact and event.speaker is None:
        return exact, exact.replace("withdrawal/v2/", "withdrawal/v1/", 1)
    return tuple(k for k in (exact, _scope_key(event, text, legacy=True)) if k)


def _fields(event: RawEvent | OriginInput, text: str, *, target: bool = False) -> tuple[str, ...]:
    if not text:
        return ()
    selectors = withdrawals.target_selectors(text) if target else withdrawals.statement_selectors(text)
    if target:
        # A value-only answer can inherit a specific sweetness field while
        # a later instruction can withdraw the entire drink preference.
        selectors += tuple(
            key.removesuffix("/preference") + "/sugar"
            for key in selectors
            if key in ("coffee/preference", "tea/preference")
        )
    keys = tuple(key for s in selectors if (key := _scope_key(event, s, field=True)))
    if target:
        return keys
    return keys + tuple(
        key + "/mode"
        for s in withdrawals.persistent_selectors(text)
        if s not in selectors and (key := _scope_key(event, s, field=True))
    )


def speaker_text(text: str, supplied: object) -> str:
    """Strip only the prefix independently authenticated by host metadata."""
    if supplied and (speaker := speaker_role(supplied)) and len(speaker["name"]) <= 96:
        return re.sub(r"^\s*" + re.escape(speaker["name"]) + r"\s*[:：]\s*", "", text, count=1)
    return text


def reply_field_key(event_id: str) -> str:
    return "withdrawal/link/v1/" + hashlib.sha256(event_id.encode()).hexdigest()


def turn_label(event: RawEvent) -> str:
    label = event.payload.get("turn_id")
    return label.strip() if isinstance(label, str) else ""


def reply_guard_key(event: RawEvent, label: str) -> str:
    """Conversation-scoped guard, including an authenticated caller if supplied."""
    scope = ["reply", event.host, event.user, event.session_id, event.thread_id, label]
    digest = hashlib.sha256(json.dumps(scope, ensure_ascii=True).encode()).hexdigest()
    return "withdrawal/pending/v1/" + digest


def answer_field(event: RawEvent, fields: tuple[str, ...]) -> str | None:
    """An answer may inherit one unambiguous field, never another speaker's identity."""
    if len(fields) != 1 or event.event_type != "user_message":
        return None
    return _scope_key(event, fields[0], field=True)


def _long_fields(event: RawEvent | OriginInput, text: str) -> tuple[str, ...]:
    """Supplement a bounded read hint with supported fields from longer messages.

    These keys only restrict future use. A fragment is never a control,
    a new authorization or proof that an excerpt is safe to publish.
    """
    if len(text) <= 512:
        return ()
    keys: dict[str, None] = {}
    for sentence in re.split(r"[。!?\uff01？\n;\uff1b]+|(?<=\.)\s+", text):
        piece = sentence.strip()
        if not piece:
            continue
        for key in _fields(event, piece):
            if key.startswith("withdrawal/field/"):
                keys[key] = None
                if len(keys) > 100:
                    return tuple(keys)
    return tuple(keys)


def _targets(text: str) -> tuple[tuple[str, str], ...]:
    """Bind stop/resume to its own clause. Never inherit another clause's mode."""
    first = withdrawal_target(text)
    if not first and not re.search(r"忘|记|保存|删除|清除|forget|remember|retain|stor|erase|delete|remove", text, re.I):
        return ()
    parts = withdrawals.clauses(text)
    if not first and not withdrawal_target(parts[0]) and (len(parts) < 2 or not withdrawals.standalone(parts[0])):
        return ()
    result = []
    if first and len(parts) > 1:
        result.append((first, ""))  # preserve exact multi-sentence controls
    for clause in parts:
        if target := withdrawal_target(clause):
            mode = "stop" if _STOP.match(clause) else "allow" if _RESUME.match(clause) else ""
            result.append((target, mode))
            # Keep the original cutoff too. A named value cannot authorize
            # the withdrawal of every other value of that field.
            if not mode and (direct := re.fullmatch(r"(my [\w -]{2,40})\s*[:：]\s*([^.\n:：]{1,100})", target, re.I)):
                result.append((direct[1].strip() + " is " + direct[2].strip(), ""))
    return tuple(dict.fromkeys(result))


def withdrawal_receipts(events: Sequence[RawEvent], *, include_long: bool = True) -> list[tuple[str, str]]:
    """Persist only an opaque lookup key and cutoff, atomically with capture."""
    latest: dict[str, str] = {}
    for event in events:
        if (
            event.event_type != "user_message"
            or event.payload.get("role", "user") != "user"
            or event.payload.get("content_redacted")
            or event.payload.get("manual_document_evidence")
        ):
            continue
        text = speaker_text(event.content.strip(), event.payload.get("speaker"))
        if "speaker" in event.payload and not speaker_role(event.payload["speaker"]):
            continue
        if include_long and ((long_keys := _long_fields(event, text)) or len(event.content) > 65_536):
            stamp = as_utc(event.timestamp).isoformat(timespec="microseconds")
            key = ORIGIN_PREFIX + hashlib.sha256(event.id.encode()).hexdigest()
            latest[key] = "|".join((stamp, *long_keys))
        for target, mode in _targets(text):
            stamp = as_utc(event.timestamp).isoformat(timespec="microseconds")
            exact = _scope_key(event, target)
            if not exact:
                continue
            for key in (exact, *_fields(event, target, target=True)):
                if key.startswith("withdrawal/pending/"):
                    latest[key] = max(latest.get(key, ""), stamp + "|hold")
                    continue
                latest[key] = max(latest.get(key, ""), stamp)
                if mode and key.startswith("withdrawal/field/"):
                    latest[key + "/mode"] = max(latest.get(key + "/mode", ""), stamp + "|" + mode)
            for field in withdrawals.target_selectors(target):
                if "项目/" in field and field.endswith(("/language", "/format")):
                    pending = _scope_key(event, "pending/" + field.rsplit("/", 1)[-1], field=True)
                    if pending:
                        latest[pending] = max(latest.get(pending, ""), stamp + "|clear")
    return sorted(latest.items())


def stopped_content(event: RawEvent, link: str | None, read_mode: Callable[[str], str | None]) -> str:
    """Enforce an ongoing stop on new content before it reaches a raw index.

    An ordinary retrospective withdrawal does not edit archives. A stop
    needs an explicit field and matching identity. Preserve an independent
    surviving instruction only when its scope is self-contained.
    """
    original = event.content
    text = speaker_text(original, event.payload.get("speaker"))
    if not text:
        return original

    def stopped(key: str) -> bool:
        if not key.startswith("withdrawal/field/"):
            return False
        value = read_mode(key.removesuffix("/mode") + "/mode")
        # A delayed delivery from a stopped interval remains restricted
        # even if it arrives after resumption.
        return bool(
            value and (value.endswith("|stop") or value >= as_utc(event.timestamp).isoformat(timespec="microseconds"))
        )

    if (link and stopped(link)) or any(stopped(k) for k in _long_fields(event, text)):
        return ""
    parts = withdrawals.clauses(text)
    remaining = [part for part in parts if withdrawal_target(part) or not any(stopped(k) for k in _fields(event, part))]
    if len(remaining) == len(parts):
        return original
    instructions = [part for part in remaining if withdrawal_target(part)]
    if instructions:
        return "\n".join(instructions)
    return remaining[0] if len(remaining) == 1 and withdrawals.standalone(remaining[0]) else ""


class OriginInput(NamedTuple):
    id: str
    host: str
    user: str | None
    session_id: str | None
    thread_id: str | None
    timestamp: datetime
    hint: str
    event_type: str
    speaker: object = None
    omitted: bool = False


def _parts(row: OriginInput, text: str, control: bool) -> tuple[tuple[str, ...], list[tuple[str, tuple[str, ...]]]]:
    parts = withdrawals.clauses(text)
    whole = _exact_keys(row, row.hint)
    if text != row.hint:
        whole += _exact_keys(row, text)
    if len(parts) <= 1:
        return whole + _fields(row, text), []
    items = [(s, _exact_keys(row, s) + _fields(row, s)) for s in parts]
    if not control and len(parts) == 2 and (topic := withdrawals.shared_topic(parts[0], parts[1])):
        items[1] = (parts[1], items[1][1] + _fields(row, "我的" + topic + parts[1]))
    if control and len(parts) == 2:
        for i in range(2):
            target = withdrawal_target(parts[1 - i])
            if target and (topic := withdrawals.shared_topic(target, parts[i])):
                items[i] = (parts[i], items[i][1] + _fields(row, topic + parts[i]))
    return whole, items


def withdrawal_addresses(row: OriginInput, link: str | None) -> tuple[str, ...]:
    """The minimum opaque selectors needed once a still-cited origin is pruned."""
    long_keys = _long_fields(row, speaker_text(row.hint, row.speaker))
    row = row._replace(hint=row.hint[:513])
    text = speaker_text(row.hint, row.speaker)
    whole, items = _parts(row, text, bool(_targets(text)))
    if link and re.fullmatch("withdrawal/field/v1/[a-f0-9]{64}", link):
        whole += (link,)
    return tuple(dict.fromkeys((*whole, *long_keys, *(k for _, keys in items for k in keys))))


def withdrawal_blocked(addresses: tuple[str, ...], stamp: str, receipts: dict[str, str]) -> bool:
    for key in addresses:
        cutoff = receipts.get(key, "")
        if key.startswith("withdrawal/pending/"):
            if cutoff.endswith("|hold") and cutoff >= stamp:
                return True
        elif key.endswith("/mode"):
            if cutoff.endswith("|stop") or cutoff >= stamp:
                return True
        elif cutoff >= stamp or receipts.get(key + "/mode", "").endswith("|stop"):
            return True
    return False


def origin_policy(
    rows: Iterable[OriginInput], read_receipts: Callable[[list[str]], dict[str, str]]
) -> dict[str, RecallOrigin]:
    """Only examine cited sources. A later re-statement is fresh evidence."""
    policy: dict[str, RecallOrigin] = {}
    prior: dict[str, tuple[OriginInput, tuple[str, ...], list[tuple[str, tuple[str, ...]]]]] = {}
    keys: dict[str, None] = {}
    links: dict[str, str] = {}
    replies: dict[str, str] = {}
    for row in rows:
        policy[row.id] = RecallOrigin(row.session_id, False)
        if row.event_type == "user_message":
            replies[prompt_exclusion_key(row.id) + "/purged"] = row.id
            # Legacy imports can still contain the unrestricted original.
            # Do not infer a safe fact from a shortened view of that source.
            text = speaker_text(row.hint, row.speaker)
            if permitted_prefix(text) != text or (row.omitted and not text):
                policy[row.id] = RecallOrigin(row.session_id, True)
                continue
            control = bool(_targets(text))
            policy[row.id] = RecallOrigin(row.session_id, control, suppress_reply=row.omitted)
            whole, items = _parts(row, text, control)
            if len(text) <= 512:
                links[reply_field_key(row.id)] = row.id
            if whole or items:
                prior[row.id] = row, whole, items
                keys.update(dict.fromkeys(whole))
                for _, item_keys in items:
                    keys.update(dict.fromkeys(item_keys))
        elif row.event_type == "assistant_message":
            if row.omitted:
                policy[row.id] = RecallOrigin(row.session_id, True)
            # A bounded raw GC pass may have removed a withdrawn parent but
            # left its reply. A rejected draft only restricts prompt quotes.
            key = prompt_exclusion_key(row.id)
            replies[key] = replies[key + "/purged"] = row.id
    if prior or replies:
        mode_keys = [key + "/mode" for key in keys if key.startswith("withdrawal/field/") and not key.endswith("/mode")]
        receipts = read_receipts([*keys, *mode_keys, *replies, *links])
        bound = {
            links[k]: v
            for k, v in receipts.items()
            if k in links and re.fullmatch("withdrawal/field/v1/[a-f0-9]{64}", v)
        }
        if bound:
            receipts.update(read_receipts([*bound.values(), *(key + "/mode" for key in bound.values())]))

        for event_id, (row, whole, items) in prior.items():
            if not policy[event_id].withdrawn and not receipts:
                continue
            stamp = as_utc(row.timestamp).isoformat(timespec="microseconds")
            addresses = (*whole, bound[event_id]) if event_id in bound else whole
            if withdrawal_blocked(addresses, stamp, receipts):
                policy[event_id] = RecallOrigin(row.session_id, True)
                continue
            if not items:
                continue
            remaining = [
                s
                for s, sk in items
                if not (policy[event_id].withdrawn and withdrawal_target(s))
                and not withdrawal_blocked(sk, stamp, receipts)
            ]
            if len(remaining) < len(items):
                instruction = None
                topic_hash = None
                if len(items) == 2 and len(remaining) == 1:
                    part = remaining[0]
                    target = next((t for s, _ in items if (t := withdrawal_target(s))), "")
                    left = target or (items[0][0] if part == items[1][0] else "")
                    if topic := withdrawals.shared_topic(left, part):
                        instruction = withdrawals.signature(part)
                        topic_hash = withdrawals.signature(topic)
                    elif withdrawals.standalone(part):
                        instruction = withdrawals.signature(part)
                policy[event_id] = RecallOrigin(row.session_id, True, instruction, topic_hash)
        for key, reply_id in replies.items():
            if receipts.get(key) == WITHDRAWN_REPLY:
                policy[reply_id] = RecallOrigin(policy[reply_id].session_id, True)
    return policy


def is_withdrawal_atom(atom: AtomCard) -> bool:
    """An older extractor could recast a request to forget as a positive assertion."""
    return bool(withdrawal_target(atom.verbatim_quote) or withdrawal_target(atom.assertion))


@runtime_checkable
class OriginReader(Protocol):
    def recall_origins(self, event_ids: Sequence[str]) -> dict[str, RecallOrigin]: ...


@runtime_checkable
class ReplyParentReader(Protocol):
    """Optional reply provenance for history lookup and incremental extraction."""

    def reply_parent_ids(self, reply_ids: Sequence[str]) -> dict[str, str]: ...


def _read_controls(
    source: object, event_ids: Sequence[str], possible_replies: Sequence[str]
) -> tuple[dict[str, RecallOrigin], dict[str, str]]:
    """Read only origin status and reply links, including a parent outside the selected results."""
    if not event_ids or not isinstance(source, OriginReader):
        return {}, {}
    # Both built-in backends resolve only assistant events, within a single
    # host, thread and session. No message body is returned by either read.
    parents = (
        source.reply_parent_ids(possible_replies) if possible_replies and isinstance(source, ReplyParentReader) else {}
    )
    cited = list(dict.fromkeys((*event_ids, *parents.values())))
    return source.recall_origins(cited), parents


def eligible_history(source: object, events: list[RawEvent]) -> list[RawEvent]:
    """Screen explicit search results, preserving the original event order and content."""
    if not events:
        return []
    replies = [e.id for e in events if e.event_type == "assistant_message"]
    origins, parents = _read_controls(source, [e.id for e in events], replies)
    hidden = {k for k, o in origins.items() if o.withdrawn}
    return extraction_evidence(
        events,
        hidden_ids=hidden,
        reply_parents=parents,
        restricted_parents={key for key, ref in origins.items() if ref.suppress_reply},
        detached_replies={key for key, ref in origins.items() if ref.detached_reply},
    )


def citation_controls(source: object, ids: Sequence[str]) -> tuple[dict[str, RecallOrigin], set[str]]:
    """Apply withdrawals to all cited events, including paraphrases of withdrawn turns."""
    provenance, parents = _read_controls(source, ids, ids)
    withdrawn = {k for k, origin in provenance.items() if origin.withdrawn}
    blocked_parents = withdrawn | {k for k, origin in provenance.items() if origin.suppress_reply}
    withdrawn.update(reply for reply, parent in parents.items() if parent in blocked_parents)
    return provenance, withdrawn


def permitted_citation(
    primary: str,
    quote: str,
    assertion: str,
    refs: Sequence[str],
    origins: Mapping[str, RecallOrigin],
    withdrawn: set[str],
) -> bool:
    """A mixed turn may authorize its own complete new instruction only."""
    if primary not in withdrawn:
        return withdrawn.isdisjoint(refs)
    origin = origins.get(primary)
    return bool(
        origin
        and origin.instruction_hash
        and set(refs) == {primary}
        and origin.instruction_hash == withdrawals.signature(quote)
        and withdrawals.grounded(quote, assertion, origin.topic_hash)
    )


def instruction_view(event: RawEvent, origin: RecallOrigin | None) -> RawEvent | None:
    """Only for fact extraction. Explicit history, acknowledgements and episodes stay hidden."""
    if (
        not origin
        or not origin.instruction_hash
        or event.event_type != "user_message"
        or event.payload.get("manual_document_evidence")
        or event.payload.get("content_redacted")
    ):
        return None
    content = speaker_text(event.content, event.payload.get("speaker"))
    for part in withdrawals.clauses(content):
        if withdrawals.signature(part) != origin.instruction_hash:
            continue
        if origin.topic_hash:
            for clause in withdrawals.clauses(content):
                topic = withdrawals.shared_topic(withdrawal_target(clause) or clause, part)
                if topic and withdrawals.signature(topic) == origin.topic_hash:
                    # The exact surviving quote remains contiguous. A field
                    # label is not a quote and cannot be proposed as one.
                    return replace(event, content=f"[{topic}] {part}")
        elif withdrawals.standalone(part):
            return replace(event, content=part)
    return None


def fact_history(source: object, events: list[RawEvent]) -> list[RawEvent]:
    """Authorize raw texts for a reviewer, with only isolated instructions from mixed messages."""
    visible = {e.id: e for e in eligible_history(source, events)}
    hidden = [e.id for e in events if e.id not in visible and e.event_type == "user_message"]
    if hidden and isinstance(source, OriginReader):
        origins = source.recall_origins(hidden)
        for event in events:
            if part := instruction_view(event, origins.get(event.id)):
                visible[event.id] = part
    return [visible[e.id] for e in events if e.id in visible]


def eligible_fact_history(source: object, events: list[RawEvent], candidate: Candidate) -> list[RawEvent]:
    """Never use a surviving instruction to authorize an unrelated draft."""
    visible = eligible_history(source, events)
    if not visible and len(events) == 1:
        event = events[0]
        origins, blocked = citation_controls(source, [event.id])
        if permitted_citation(
            candidate.quote_event_id,
            candidate.verbatim_quote,
            candidate.assertion,
            candidate.raw_event_ids,
            origins,
            blocked,
        ) and (part := instruction_view(event, origins.get(event.id))):
            return [part]
    return visible


def eligible_origins(
    source: object,
    atoms: Sequence[AtomCard],
    *,
    permit_partial: Callable[[AtomCard], bool] | None = None,
) -> dict[str, str | None]:
    """Apply the same provenance checks before prompt injection and vector export.

    A legacy Atom may cite a withdrawal alongside an otherwise normal quote.
    Custom stores without policy reads still enforce the text-level rule.
    """
    if not atoms:
        return {}
    ids = list(dict.fromkeys(ref for a in atoms for ref in (*a.raw_event_ids, a.quote_event_id) if ref))
    provenance, withdrawn = citation_controls(source, ids)
    allowed: dict[str, str | None] = {}
    for atom in atoms:
        if atom.deprecated_at or is_withdrawal_atom(atom):
            continue
        if not permitted_citation(
            atom.quote_event_id, atom.verbatim_quote, atom.assertion, atom.raw_event_ids, provenance, withdrawn
        ):
            continue
        origin = provenance.get(atom.quote_event_id)
        if origin and origin.withdrawn and permit_partial and not permit_partial(atom):
            continue
        allowed[atom.id] = origin.session_id if origin else None
    return allowed


def extraction_evidence(
    events: list[RawEvent],
    *,
    hidden_ids: Iterable[str] = (),
    reply_parents: Mapping[str, str] | None = None,
    restricted_parents: Iterable[str] = (),
    detached_replies: Iterable[str] = (),
) -> list[RawEvent]:
    """Exclude control turns and their replies before batching or model calls.

    Keep raw records and cursor accounting intact. Scope reply suppression to
    this conversation, and stop at the next user turn. An exact retraction in
    this batch also excludes the earlier statement from the same user.
    """
    # Stores list newest first. Callers may also supply chronological
    # batches. Evaluate conversational state in time order while keeping the
    # original ordering of the retained evidence (and hence prompt IDs).
    chronological = sorted(events, key=lambda e: (as_utc(e.timestamp), e.event_type == "assistant_message"))
    latest: dict[tuple[str, str | None, str | None], RawEvent] = {}
    turns: dict[str, str] = {}
    hidden = set(hidden_ids)
    restricted = set(restricted_parents)
    detached = set(detached_replies)
    # Direct extractor callers may have no backend. Use the same ownership
    # and cutoff rules, including typed participants, for an in-memory batch.
    users = [e for e in chronological if e.event_type == "user_message"]
    if commands := [event for event in users if _targets(speaker_text(event.content, event.payload.get("speaker")))]:
        hidden.update(e.id for e in commands)
        receipts = dict(withdrawal_receipts(commands, include_long=False))
        if receipts:
            policy = origin_policy(
                (
                    OriginInput(
                        e.id,
                        e.host,
                        e.user,
                        e.session_id,
                        e.thread_id,
                        e.timestamp,
                        e.content[:513],
                        e.event_type,
                        e.payload.get("speaker"),
                    )
                    for e in users
                ),
                lambda keys: {key: receipts[key] for key in keys if key in receipts},
            )
            hidden.update(eid for eid, status in policy.items() if status.withdrawn)
    for event in chronological:
        if is_runtime_error(event) or event.payload.get("manual_document_evidence"):
            hidden.add(event.id)
            continue
        session = (event.host, event.session_id, event.thread_id)
        if event.event_type == "user_message":
            if event.payload.get(OMITTED) is True:
                restricted.add(event.id)
            text = speaker_text(event.content, event.payload.get("speaker"))
            if permitted_prefix(text) != text or (event.id in restricted and not text):
                hidden.add(event.id)
            latest[session] = event
            if label := turn_label(event):
                turns[reply_guard_key(event, label)] = event.id
        if event.event_type == "assistant_message":
            if event.payload.get(OMITTED) is True:
                hidden.add(event.id)
            if event.id in detached:
                continue
            # Keyword results may skip the actual parent, or an intervening
            # ordinary request. Full extraction batches already carry turns.
            parent = reply_parents.get(event.id) if reply_parents else None
            label = turn_label(event)
            if not parent and label:
                parent = turns.get(reply_guard_key(event, label))
            if not parent and (prior := latest.get(session)):
                same_user = not (prior.user and event.user and prior.user != event.user)
                if same_user:
                    parent = prior.id
            if parent and (parent in hidden or parent in restricted):
                hidden.add(event.id)
    return [event for event in events if event.id not in hidden]


def is_runtime_error_candidate(candidate: Candidate, get_raw: Callable[[str], RawEvent | None]) -> bool:
    """True only for automatic candidates demonstrably based on runtime failures.

    User approvals and manual saves are protected by provenance, never phrases.
    Every cited source must be explicitly marked; mixed, missing or unmarked
    evidence is ineligible for automatic retirement.
    """
    if candidate.decided_by == "user" or candidate.extractor_version.startswith("manual/"):
        return False
    events = {key: get_raw(key) for key in set([*candidate.raw_event_ids, candidate.quote_event_id]) if key}
    return bool(events) and all(event is not None and is_runtime_error(event) for event in events.values())
