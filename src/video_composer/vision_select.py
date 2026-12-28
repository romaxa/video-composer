"""Deterministic constraints, intact action cores and frame-exact packing."""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
import re

from .model import FPS
from .moments import gaps, merged, parse_moments
from .select import CandidateInterval, parse_brief, selection_from_intervals
from .vision_provider import ACTIONS, SIGNS, VisionError

ACTION = {"jump", "spin", "fall", "turn"}
VOCAB = {
    "jump": ("jump", "прыж", "прыга"), "fall": ("fall", "crash", "паден", "упал"),
    "panorama": ("panoram", "scen", "view", "пейзаж", "панорам", "виды"),
    "spin": ("spin", "вращ", "крут"), "turn": ("turn", "манев", "манёв", "поворот"),
    "ski": ("ski", "лыж", "катан"), "people": ("people", "сем", "люд"),
    "travel": ("travel", "путешеств"), "overview": ("overview", "обзор", "trip", "поезд", "highlight"),
    "fun": ("fun", "смеш", "весел", "весёл"),
}


def topics(text):
    words = re.findall(r"\w+", text.casefold())
    result = {tag for tag, prefixes in VOCAB.items() if any(w.startswith(prefixes) for w in words)}
    if "fun" in result:
        result.update(ACTION)
    return result


def validate_rules(rules):
    if not isinstance(rules, dict) or set(rules)-{"exclude", "forbid", "offsets", "weights"}:
        raise VisionError("unsupported_constraint")
    if "exclude" in rules:
        parse_moments({"moments": rules["exclude"]})
    deny = rules.get("forbid", [])
    if not isinstance(deny, list) or any(x not in ACTIONS+SIGNS for x in deny):
        raise VisionError("unsupported_constraint")
    for field in ("weights", "offsets"):
        values = rules.get(field, {})
        if not isinstance(values, dict):
            raise VisionError("invalid_rules")
        for key, value in values.items():
            if (type(value) not in (float, int) or abs(value) > 86400 or not math.isfinite(value)
                    or (field == "offsets" and not re.fullmatch("[a-f0-9]{64}", key))
                    or (field == "weights" and (key not in ACTIONS or not 0 <= value <= 5))):
                raise VisionError("invalid_rules")
    return rules


def exclusions(source, rules):
    if not rules.get("exclude"):
        return []
    return merged((m.start, m.end) for m in parse_moments({"moments": rules["exclude"]})
                  if m.sha256 == source.sha256)


def intersects(a, b, ranges):
    return any(a < y and x < b for x, y in ranges)


@dataclass(frozen=True)
class EventChoice:
    candidate: CandidateInterval
    minimum: int
    score: float
    evidence_ids: tuple
    pinned: bool = False


def topic_constraints(theme, rules):
    banned = set(rules.get("forbid", []))
    constraints = parse_brief(theme)
    # In "fun jumps" or "only turns" the plural noun is also a verb
    # understood by the outfit parser. Keep rejecting actual person filters.
    modifiers = {"fun", "only", "more", "exclude", "remove"}
    if constraints.together or any(
        word not in modifiers or action not in {"jump", "turn"}
        for word, action in constraints.action_preferences
    ):
        raise VisionError("unsupported_constraint")
    for term in constraints.excluded_terms:
        tags = topics(term)
        if not tags or not tags.issubset(ACTIONS):
            raise VisionError("unsupported_constraint")
        banned.update(tags)
    allowed = set()
    for term in constraints.only_participants:
        tags = topics(term)
        if not tags or not tags.issubset(ACTIONS):
            raise VisionError("unsupported_constraint")
        allowed.update(tags)
    wanted = topics(theme)-banned
    if not wanted:
        raise VisionError("unsupported_constraint")
    return banned, allowed, wanted


def rank_events(catalog, rows, theme, rules, moments):
    validate_rules(rules)
    sources = {s.sha256: s for s in catalog}
    banned, allowed, wanted = topic_constraints(theme, rules)
    required, candidates, audit = [], [], {}
    for source in catalog:
        blocked = exclusions(source, rules)
        for a, b in merged((m.start, m.end) for m in moments if m.sha256 == source.sha256):
            if intersects(a, b, blocked):
                raise VisionError("keep_conflict")
            label = "keep-" + str(len(required))
            candidate = CandidateInterval(source, a, b, label, action="keep", complete=True)
            required.append(EventChoice(candidate, b-a, 0, (), True))
            audit[label] = dict(reason="keep", start=a, end=b, sha256=source.sha256)
    for r in rows:
        src = sources[r["sha256"]]
        a, b, kind = r["start"], r["end"], r["action"]
        signs = set(r["signs"])
        record = audit[r["id"]] = dict(sha256=src.sha256, start=a, end=b, action=kind,
                                       evidence_ids=r.get("ids", [r["id"]]), reason="ranked_out")
        if b-a < FPS:
            record["reason"] = "insufficient_context"
            continue
        pins = [(p.candidate.source_in_frame, p.candidate.source_out_frame)
                for p in required if p.candidate.source == src]
        forbidden = (bool(({kind}|signs) & banned) or (allowed and kind not in allowed)
                     or ((allowed or banned) and kind == "unknown"))
        if forbidden and intersects(a, b, pins):
            raise VisionError("keep_conflict")
        if forbidden or intersects(a, b, exclusions(src, rules)) or signs & {"dark", "obscured"}:
            record["reason"] = "excluded"
            continue
        if kind in ACTION and ("people" not in signs or (kind == "jump" and "airborne" not in signs)
                               or (kind == "fall" and "down" not in signs)):
            record["reason"] = "unconfirmed_action"
            continue
        complete = not (r["left_open"] or r["right_open"])
        if kind in ACTION and (not complete or (kind == "fall" and "shake" in signs and "down" not in signs)):
            record["reason"] = "incomplete"
            continue
        scores = dict(theme=10 * int(kind in wanted), complete=int(complete),
                      reaction=int(r["reaction"]), confidence=r["confidence"],
                      quality=-2*int("shake" in signs)-r.get("penalty", 0)/100,
                      preference=rules.get("weights", {}).get(kind, 0))
        record.update(scores=scores, score=sum(scores.values()))
        if kind in ACTION and intersects(a, b, pins):
            record["reason"] = "pinned_overlap"
            continue
        covered = [(x, y) for x, y in r.get("dark_spans", []) if a < y and x < b]
        if covered:
            record["dark_spans"] = covered
            if kind in ACTION:
                record["reason"] = "obscured_action"
                continue
            if not list(gaps(a, b, merged(pins+covered))):
                record["reason"] = "excluded"
                continue
        for j, (lo, hi) in enumerate(gaps(a, b, merged(pins+covered))):
            if hi-lo < FPS:
                continue
            key = r["id"] if not j else r["id"]+"-"+str(j)
            if j:
                audit[key] = dict(record, start=lo, end=hi)
            item = CandidateInterval(src, lo, hi, key, action=kind, complete=complete,
                                     tags=frozenset(signs), reaction=r["reaction"])
            candidates.append(EventChoice(item, hi-lo if kind in ACTION else min(FPS, hi-lo),
                                          record["score"], tuple(record["evidence_ids"])))
    return required, sorted(candidates, key=lambda c: (-c.score, c.candidate.asset_id)), audit


def _expand(bits, width):
    """Reach every duration between the minimum and available handles."""
    step = 1
    while width:
        add = min(step, width)
        bits |= bits << add
        width -= add
        step *= 2
    return bits


def _add_context(selected, missing, rows, rules, theme, audit):
    """Use at most one second on either side of a supported non-action shot."""
    banned, allowed, _ = topic_constraints(theme, rules)
    if banned or allowed:
        return
    blocked = {c.source.sha256: exclusions(c.source, rules) for c in selected}
    for row in rows:
        slots = blocked.get(row["sha256"])
        if slots is not None:
            slots.append((row["start"], row["end"]))
            slots.extend(row.get("dark_spans", ()))
    for c in selected:
        blocked[c.source.sha256].append((c.source_in_frame, c.source_out_frame))
    for key, slots in blocked.items():
        blocked[key] = merged(slots)
    flexible = [i for i, c in enumerate(selected)
                if c.action not in ACTION | {"keep", "unknown"} and c.complete]
    # Distribute the shortfall. A blocked edge can leave extra work for earlier shots.
    while flexible and missing:
        more = []
        share = math.ceil(missing / len(flexible))
        for i in flexible:
            if not missing:
                break
            c = selected[i]
            a, b = c.source_in_frame, c.source_out_frame
            record = audit[c.asset_id]
            used_l, used_r = record.get("context_frames", (0, 0))
            slots = blocked[c.source.sha256]
            lo, hi = max(0, a-FPS+used_l), min(c.source.duration_frames, b+FPS-used_r)
            for x, y in slots:
                if x < a:
                    lo = max(lo, min(a, y))
                if y > b:
                    hi = min(hi, max(b, x))
            size = min(share, missing, a-lo+hi-b)
            if not size:
                continue
            left = max(size-(hi-b), min(a-lo, size//2))
            right = size-left
            selected[i] = replace(c, source_in_frame=a-left, source_out_frame=b+right)
            slots.append((a-left, b+right))
            record["context_frames"] = [used_l+left, used_r+right]
            missing -= size
            if size < a-lo+hi-b:
                more.append(i)
        flexible = more


def _action_context(selected, rows, rules, theme, audit):
    """Trade spare view time for the approach and recovery of confirmed actions."""
    banned, allowed, wanted = topic_constraints(theme, rules)
    if banned or allowed or not wanted.intersection(ACTION):
        return
    cues = {"jump": "airborne", "fall": "down", "spin": "rotation", "turn": "movement"}
    actions = [i for i, c in enumerate(selected)
               if c.action in ACTION & wanted and cues[c.action] in c.tags]
    if not actions:
        return
    # Preserve every selected scene and at least 1.5 s of each longer ordinary view.
    donors = {i: c.duration_frames - 3*FPS//2 for i, c in enumerate(selected)
              if c.action not in ACTION | {"keep", "unknown"} and not c.reaction
              and c.action not in wanted and c.duration_frames > 3*FPS//2}
    budget = sum(donors.values())
    shared = 0
    spent = 0

    def shorten(index, front, back):
        view = selected[index]
        record = audit[view.asset_id]
        left, right = record.get("context_frames", (0, 0))
        record["context_frames"] = [max(0, left-front), max(0, right-back)]
        record["reason"] = "trimmed"
        selected[index] = replace(view, source_in_frame=view.source_in_frame+front,
                                  source_out_frame=view.source_out_frame-back)
        donors[index] -= front+back

    for pos, i in enumerate(actions):
        c = selected[i]
        a, b = c.source_in_frame, c.source_out_frame
        limit = (4 if c.action in {"spin", "fall"} else 2)*FPS
        lo, hi = max(0, a-limit), min(c.source.duration_frames, b+limit)
        blocked = exclusions(c.source, rules)
        before = after = None
        for j, s in enumerate(selected):
            if i == j or s.source != c.source:
                continue
            x, y = s.source_in_frame, s.source_out_frame
            # A shared cut can move into a lower-priority view without repeating frames.
            if j in donors:
                head, tail = audit[s.asset_id].get("context_frames", (0, 0))
                if y == a:
                    before = j
                    y -= min(donors[j], s.duration_frames-head-FPS)
                elif x == b:
                    after = j
                    x += min(donors[j], s.duration_frames-tail-FPS)
            blocked.append((x, y))
        for r in rows:
            if r["sha256"] != c.source.sha256:
                continue
            blocked.extend(r.get("dark_spans", ()))
            if r["action"] in ACTION or {"dark", "obscured"}.intersection(r["signs"]):
                blocked.append((r["start"], r["end"]))
        for x, y in blocked:
            if x < a:
                lo = max(lo, min(a, y))
            if y > b:
                hi = min(hi, max(b, x))
        # Split scarce time between actions, preferring the tail on odd frames.
        size = min(a-lo+hi-b, math.ceil((budget-spent)/(len(actions)-pos)))
        left = max(size-(hi-b), min(a-lo, size//2))
        right = size-left
        selected[i] = replace(c, source_in_frame=a-left, source_out_frame=b+right)
        audit[c.asset_id]["context_frames"] = [left, right]
        if before is not None and left:
            shorten(before, 0, left)
            shared += left
        if after is not None and right:
            shorten(after, right, 0)
            shared += right
        spent += size

    # Shorten the least preferred views first, removing optional handles before evidence.
    outstanding = spent-shared
    for i in reversed(donors):
        if not outstanding:
            break
        take = min(outstanding, donors[i])
        if take:
            left, right = audit[selected[i].asset_id].get("context_frames", (0, 0))
            front = min(take-min(take, right), left)
            shorten(i, front, take-front)
            outstanding -= take


def select_events(catalog, rows, theme, target, rules, moments):
    result, audit = _pack_events(catalog, rows, theme, target, rules, moments, recover=False)
    # A marginal view touching an action can take away its entire recovery.
    # Only split overlapping ordinary views if the first cut cannot fill the target.
    if result.cut_list is None and any(r["reason"] == "duplicate" and r.get("action") not in ACTION
                                       for r in audit.values()):
        retry, updated = _pack_events(catalog, rows, theme, target, rules, moments, recover=True)
        if retry.cut_list or retry.shortfall.available_frames > result.shortfall.available_frames:
            return retry, updated
    return result, audit


def _pack_events(catalog, rows, theme, target, rules, moments, *, recover):
    pins, ranked, audit = rank_events(catalog, rows, theme, rules, moments)
    remaining = target-sum(p.minimum for p in pins)
    if remaining < 0:
        raise VisionError("keep_conflict")
    choices, used, action_ranges = [], {}, {}
    offsets = rules.get("offsets", {})
    aligned = []
    overview = "overview" in topics(theme)
    if overview:
        # Round-robin different shot types while keeping each type ranked.
        counts = {}
        def priority(entry):
            tag = entry.candidate.action
            counts[tag] = counts.get(tag, 0)+1
            return (counts[tag], -entry.score)
        ranked.sort(key=priority)
    for choice in ranked:
        c = choice.candidate
        sha = c.source.sha256
        if sha in offsets and c.action in ACTION:
            lo = c.source_in_frame+round(offsets[sha]*FPS)
            hi = lo+c.duration_frames
            if any(tag == c.action and other != sha and signs.intersection(c.tags)
                   and min(b, hi)-max(a, lo) >= .6*min(b-a, hi-lo)
                   for tag, other, signs, a, b in aligned):
                audit[c.asset_id]["reason"] = "duplicate"
                continue
            aligned.append((c.action, sha, c.tags, lo, hi))
        elif c.action in ACTION:
            audit[c.asset_id]["clock"] = "unverified"
        intervals = used.setdefault(sha, [])
        lo, hi = c.source_in_frame, c.source_out_frame
        if recover and c.action not in ACTION and intersects(lo, hi, action_ranges.get(sha, ())):
            # Neighboring batches share a sample. Retain usable views on either
            # side of a whole action, even when a coarse view spans both sides.
            record = audit[c.asset_id]
            record["reason"] = "duplicate"
            for j, (a, b) in enumerate(gaps(lo, hi, merged(intervals))):
                if b-a < FPS:
                    continue
                key = f"{c.asset_id}-part{j}"
                audit[key] = dict(record, start=a, end=b, reason="ranked_out")
                part = replace(c, source_in_frame=a, source_out_frame=b, asset_id=key)
                choices.append(replace(choice, candidate=part))
                intervals.append((a,b))
            continue
        if intersects(lo, hi, intervals):
            audit[c.asset_id]["reason"] = "duplicate"
            continue
        intervals.append((lo, hi))
        if c.action in ACTION:
            action_ranges.setdefault(sha, []).append((lo, hi))
        choices.append(choice)
    # Suffix bitsets let us prefer the highest ranked feasible whole event.
    mask = (1 << (remaining+1))-1
    suffix = [1]*(len(choices)+1)
    for i in reversed(range(len(choices))):
        c = choices[i]
        if c.minimum > remaining:
            suffix[i] = suffix[i+1]
            continue
        width = min(remaining, c.candidate.duration_frames)-c.minimum
        suffix[i] = (suffix[i+1] | (_expand(suffix[i+1], width) << c.minimum)) & mask
    # If exact packing fails, first find the longest achievable partial edit.
    # Otherwise every candidate fails feasibility and the reported duration is zero.
    reachable = suffix[0].bit_length()-1
    missing = remaining-reachable
    remaining = reachable
    selected = [p.candidate for p in pins]
    for i, entry in enumerate(choices):
        c = entry.candidate
        limit = min(remaining, c.duration_frames)
        if limit < entry.minimum:
            continue
        feasible = (suffix[i+1] >> (remaining-limit)) & ((1 << (limit-entry.minimum+1))-1)
        if not feasible:
            continue
        if overview and c.action not in ACTION:
            # Prefer 3–8s views, distributing residual time over fewer sources.
            slots = max(1, min(len(choices)-i, remaining//(3*FPS)))
            share = max(entry.minimum, math.ceil(remaining/slots))
            preferred = feasible & ~((1 << max(0, limit-share))-1)
            if preferred:
                feasible = preferred
        size = limit-((feasible & -feasible).bit_length()-1)
        selected.append(replace(c, source_out_frame=c.source_in_frame+size))
        remaining -= size
        audit[c.asset_id]["reason"] = "selected" if size == c.duration_frames else "trimmed"
    if missing:
        _add_context(selected, missing, rows, rules, theme, audit)
    if sum(c.duration_frames for c in selected) == target:
        _action_context(selected, rows, rules, theme, audit)
    reasons = tuple("protected" if c.action == "keep" else f"vision {c.action}" for c in selected)
    return selection_from_intervals(selected, target, reasons), audit


def trace_events(result, audit, events, profile):
    evidence = {e["id"]: e for e in events}
    details = {}
    if not result.cut_list:
        return details
    for scene, item in zip(result.cut_list.scenes, result.trace.intervals):
        record = audit[item.asset_id]
        ids = record.get("evidence_ids", [])
        if (not ids and item.action != "keep") or any(
                key not in evidence or evidence[key]["sha256"] != item.source.sha256 for key in ids):
            raise VisionError("invalid_trace")
        left, right = record.get("context_frames", (0, 0))
        if item.action in ACTION and (min(left, right) < 0 or
                (scene.source_in_frame+left, scene.source_out_frame-right) !=
                (record["start"], record["end"])):
            raise VisionError("truncated_action")
        record.update(timeline_in_frame=scene.timeline_in_frame, timeline_out_frame=scene.timeline_out_frame,
                      selected_start=scene.source_in_frame, selected_end=scene.source_out_frame)
        details[item.asset_id] = dict(context_frames=record.get("context_frames", [0, 0]),
                                      candidate_id=item.asset_id, evidence_ids=ids, action=item.action,
                                      model=profile.model, revision=profile.revision, reason=record["reason"],
                                      sha256=item.source.sha256, scores=record.get("scores", {}))
    return details
