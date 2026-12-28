"""Deterministic, local selection policy for opaque review evidence.

Provider evidence can suggest a bounded local interval. It never decides which
interval may appear in a film: exclusions, deduplication, chronology, and exact
frame construction all happen here before the native assembly boundary.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import re
from typing import Iterable, Iterator

from .model import FPS, SCHEMA_VERSION, CutList, Scene, Source, validate_cut_list
from .review import ReviewAsset, ReviewEvidence, ReviewFailure


@dataclass(frozen=True)
class CandidateInterval:
    """A local, frame-exact selection candidate; semantic fields stay local."""

    source: Source
    source_in_frame: int
    source_out_frame: int
    asset_id: str
    event_id: str = ""
    angle_id: str = "default"
    visible_continuation_of: str | None = None
    reliable_day: int | None = None
    tags: frozenset[str] = frozenset()
    participants: frozenset[str] = frozenset()
    action: str = ""
    complete: bool = False
    stability: float = 0.0
    reaction: bool = False
    participant_actions: frozenset[tuple[str, str]] = frozenset()

    def __post_init__(self) -> None:
        if not 0 <= self.source_in_frame < self.source_out_frame <= self.source.duration_frames:
            raise ValueError("Candidate frame range is outside its local source.")
        if not self.asset_id:
            raise ValueError("Candidate asset_id is required.")
        if self.visible_continuation_of == "":
            raise ValueError("Continuation IDs must be non-empty when supplied.")

    @property
    def duration_frames(self) -> int:
        return self.source_out_frame - self.source_in_frame

    @property
    def normalized_event_id(self) -> str:
        return self.event_id or self.asset_id

    @property
    def source_identity(self) -> str:
        return self.source.sha256 or self.source.resolved_path


@dataclass(frozen=True)
class BriefConstraints:
    excluded_terms: frozenset[str] = frozenset()
    only_participants: frozenset[str] = frozenset()
    preferred_terms: frozenset[str] = frozenset()
    together: tuple[frozenset[str], ...] = ()
    action_preferences: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True)
class SelectionPolicy:
    """Visible policy knobs; preferences never weaken hard exclusions."""

    opening_min_frames: int = 120
    opening_max_frames: int = 150
    complete_action_min_frames: int = 360
    complete_action_max_frames: int = 600


@dataclass(frozen=True)
class SelectionShortfall:
    available_frames: int
    missing_frames: int
    requested_frames: int

    @property
    def message(self) -> str:
        return (
            f"Only {self.available_frames} allowed frames are available; "
            f"{self.missing_frames} of {self.requested_frames} requested frames are missing."
        )


@dataclass(frozen=True)
class SelectionTrace:
    intervals: tuple[CandidateInterval, ...]
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectionResult:
    status: str
    message: str
    cut_list: CutList | None
    trace: SelectionTrace
    shortfall: SelectionShortfall | None = None

    def __iter__(self) -> Iterator[object]:
        """Keep the phase-01 ``cut_list, trace = ...`` handoff compatible."""
        if self.cut_list is None:
            raise ReviewFailure(self.message)
        yield self.cut_list
        yield self.trace


def parse_brief(brief: str | None) -> BriefConstraints:
    """Extract narrow ordinary-language local constraints without prompt logic."""
    text = (brief or "").casefold()
    excluded = {
        part.strip(" .,!;:")
        for part in re.findall(r"(?:убрать|исключить|exclude|remove)\s+([^,;.!]+)", text)
        if part.strip(" .,!;:")
    }
    for phrase in tuple(excluded):
        excluded.update(re.split(r"\s+(?:и|and)\s+", phrase))
    # Tags are local canonical values. The Russian ordinary-language road form
    # maps to that value before hard filtering rather than becoming a score hint.
    if any(term.startswith("дорог") for term in excluded):
        excluded.add("road")
    only = {
        part.strip(" .,!;:") for part in re.findall(r"(?:только|only)\s+([\w-]+)", text, flags=re.UNICODE)
    }
    preferred = {
        part.strip(" .,!;:")
        for part in re.findall(r"(?:больше|more)\s+([^,;.!]+)", text)
        if part.strip(" .,!;:")
    }
    for phrase in tuple(preferred):
        preferred.update(re.split(r"\s+(?:и|and)\s+", phrase))
    for terms in (preferred, excluded):
        for prefix, tag in (
            ("семь", "family"),
            ("семе", "family"),
            ("катан", "skiing"),
            ("лыж", "skiing"),
            ("вид", "scenic"),
            ("гор", "mountain"),
            ("дорог", "road"),
        ):
            if any(term.startswith(prefix) for term in terms):
                terms.add(tag)
    together = tuple(
        frozenset((left.strip(), right.strip()))
        for left, right in re.findall(
            r"([\w-]+)\s+(?:и|and)\s+([\w-]+)\s+(?:вместе|together)", text, flags=re.UNICODE
        )
    )
    verbs = {
        "действует": "*",
        "поворачивает": "turn",
        "turns": "turn",
        "прыгает": "jump",
        "jumps": "jump",
        "двигается": "visible_movement",
        "moves": "visible_movement",
    }
    actions = {(label, verbs[word]) for label, word in re.findall(r"([\w-]+)\s+(\w+)", text) if word in verbs}
    return BriefConstraints(
        frozenset(excluded), frozenset(only), frozenset(preferred), together, frozenset(actions)
    )


def _tokens(candidate: CandidateInterval) -> frozenset[str]:
    values = {value.casefold() for value in (*candidate.tags, candidate.action) if value}
    tokens = values.union(word for value in values for word in re.split(r"[ _-]+", value) if word)
    if any(re.fullmatch(r"дорог(?:а|у|ой|е|и|ам|ах|ами|ою)?", word) for word in tokens):
        tokens.add("road")
    tokens.update(value.casefold() for value in candidate.participants)
    return frozenset(tokens)


def _is_forbidden(candidate: CandidateInterval, constraints: BriefConstraints) -> bool:
    tokens = _tokens(candidate)
    if constraints.excluded_terms and any(term in tokens for term in constraints.excluded_terms):
        return True
    if constraints.only_participants and not constraints.only_participants.issubset(
        frozenset(part.casefold() for part in candidate.participants)
    ):
        return True
    participants = {part.casefold() for part in candidate.participants}
    if any(len(pair) != 2 or not pair.issubset(participants) for pair in constraints.together):
        return True
    for label, action in constraints.action_preferences:
        if not any(
            name == label and (action == "*" or value == action)
            for name, value in candidate.participant_actions
        ):
            return True
    return False


def _score(
    candidate: CandidateInterval, constraints: BriefConstraints, policy: SelectionPolicy
) -> tuple[int, int, int, float, int, int, str]:
    tokens = _tokens(candidate)
    preference_hits = sum(term in tokens for term in constraints.preferred_terms)
    together_hits = sum(
        group.issubset(frozenset(part.casefold() for part in candidate.participants))
        for group in constraints.together
    )
    action_hits = len(constraints.action_preferences)
    completed = int(candidate.complete)
    readable = int(bool(candidate.participants) and bool(candidate.action)) + int(candidate.stability > 0)
    dynamic = int(bool(tokens & {"jump", "turn", "spin", "fall", "movement", "moving"}))
    preferred_length = int(
        policy.complete_action_min_frames <= candidate.duration_frames <= policy.complete_action_max_frames
    )
    return (
        preference_hits + together_hits + action_hits,
        completed,
        readable + dynamic,
        candidate.stability,
        preferred_length,
        candidate.duration_frames,
        candidate.asset_id,
    )


def _non_overlapping_unique(
    candidates: Iterable[CandidateInterval], constraints: BriefConstraints, policy: SelectionPolicy
) -> list[CandidateInterval]:
    """Pick a single angle first, then attach at most one visible reaction."""
    allowed = [item for item in candidates if not _is_forbidden(item, constraints)]
    ranked = sorted(allowed, key=lambda item: _score(item, constraints, policy), reverse=True)
    chosen: list[CandidateInterval] = []
    events: dict[str, CandidateInterval] = {}
    reactions: set[str] = set()
    intervals: dict[str, list[tuple[int, int]]] = {}
    for item in sorted(ranked, key=lambda row: row.visible_continuation_of is not None):
        event = item.normalized_event_id
        parent = item.visible_continuation_of
        if parent is not None:
            if not item.reaction or parent not in events or parent in reactions:
                continue
            if event in events and event != parent:
                continue
        elif event in events:
            continue
        used = intervals.setdefault(item.source_identity, [])
        if any(item.source_in_frame < end and start < item.source_out_frame for start, end in used):
            continue
        chosen.append(item)
        used.append((item.source_in_frame, item.source_out_frame))
        if parent is None:
            events[event] = item
        else:
            reactions.add(parent)
    return chosen


def _story_order(
    candidates: list[CandidateInterval], constraints: BriefConstraints, policy: SelectionPolicy
) -> list[CandidateInterval]:
    reactions = {row.visible_continuation_of: row for row in candidates if row.visible_continuation_of}
    main = [row for row in candidates if not row.visible_continuation_of]
    if not main:
        return []

    def chronology(row: CandidateInterval):
        return (
            row.reliable_day is None,
            row.reliable_day or 0,
            row.source.resolved_path,
            row.source_in_frame,
            row.asset_id,
        )

    main.sort(key=chronology)
    pool = main
    if not (constraints.preferred_terms or constraints.together or constraints.action_preferences) and all(
        row.reliable_day is None for row in main
    ):
        # With no dates, keep each source in order even if a later turn scored higher.
        first = {}
        for row in main:
            first.setdefault(row.source_identity, row)
        pool = list(first.values())
    opener = max(pool, key=lambda row: _score(row, constraints, policy)[:-1])
    main.remove(opener)
    ordered = [opener]
    while main:
        day = main[0].reliable_day
        heads = {}
        for row in main:
            if row.reliable_day != day:
                break
            heads.setdefault(row.source_identity, row)
        last = ordered[-1]

        def variety(row: CandidateInterval):
            tokens = _tokens(row)
            previous = _tokens(last)
            change = day is not None and last.reliable_day != day
            new_subject = int(bool(tokens - previous))
            return (_score(row, constraints, policy)[0], int(change and "scenic" in tokens), new_subject)

        choice = max(heads.values(), key=variety)
        main.remove(choice)
        ordered.append(choice)
    result = []
    for row in ordered:
        result.append(row)
        if row.normalized_event_id in reactions:
            result.append(reactions[row.normalized_event_id])
    return result


def _pace(
    ordered: list[CandidateInterval], target_frames: int, policy: SelectionPolicy
) -> list[CandidateInterval]:
    """Spend surplus on variety and retain the finish of each completed action."""
    limits = []
    for index, row in enumerate(ordered):
        if index < 2:
            preferred = min(policy.opening_max_frames, max(policy.opening_min_frames, target_frames // 10))
        else:
            preferred = policy.complete_action_max_frames
        limits.append(min(row.duration_frames, preferred))
    # Preferences cannot create a false shortage. Restore action time before intro time.
    extra = max(0, target_frames - sum(limits))
    for i in reversed(range(len(ordered))):
        add = min(extra, ordered[i].duration_frames - limits[i])
        limits[i] += add
        extra -= add
    remaining = target_frames
    selected = []
    for row, limit in zip(ordered, limits):
        if not remaining:
            break
        take = min(limit, remaining)
        if row.complete:
            selected.append(replace(row, source_in_frame=row.source_out_frame - take))
        else:
            selected.append(replace(row, source_out_frame=row.source_in_frame + take))
        remaining -= take
    return selected


def _reason(candidate: CandidateInterval, position: int, opener: bool) -> str:
    parts = ["strong opener" if opener else "chronological story scene"]
    if candidate.complete:
        parts.append("complete action")
    if candidate.action:
        parts.append(f"action={candidate.action}")
    if candidate.participants:
        parts.append("participants=" + ",".join(sorted(candidate.participants)))
    if candidate.tags:
        parts.append("tags=" + ",".join(sorted(candidate.tags)))
    return "; ".join(parts) + f"; selection={position}"


def select_candidates(
    candidates: Iterable[CandidateInterval],
    *,
    target_frames: int,
    brief: str | None = None,
    policy: SelectionPolicy | None = None,
    review_failed: bool = False,
) -> SelectionResult:
    """Select an exact CutList or a structured, non-repairable local outcome."""
    if target_frames <= 0:
        raise ValueError("target_frames must be positive")
    if review_failed:
        return SelectionResult(
            "review_failed",
            "Review failed before allowed scenes could be selected.",
            None,
            SelectionTrace(()),
        )
    policy = policy or SelectionPolicy()
    constraints = parse_brief(brief)
    allowed = _non_overlapping_unique(candidates, constraints, policy)
    if not allowed:
        return SelectionResult(
            "no_matches", "No allowed scenes match the local selection rules.", None, SelectionTrace(())
        )
    ordered = _story_order(allowed, constraints, policy)
    selected = _pace(ordered, target_frames, policy)
    reasons = tuple(_reason(item, number, number == 1) for number, item in enumerate(selected, 1))
    return selection_from_intervals(selected, target_frames, reasons)


def selection_from_intervals(selected, target_frames, reasons):
    """Assemble already paced, frame-exact intervals without trimming them again."""
    remaining = target_frames - sum(row.duration_frames for row in selected)
    trace = SelectionTrace(tuple(selected), tuple(reasons))
    if remaining:
        shortfall = SelectionShortfall(
            sum(item.duration_frames for item in selected), remaining, target_frames
        )
        return SelectionResult("insufficient_allowed_material", shortfall.message, None, trace, shortfall)
    timeline = 0
    scenes: list[Scene] = []
    sources: dict[str, Source] = {}
    for item in selected:
        end = timeline + item.duration_frames
        scenes.append(
            Scene(
                item.source.resolved_path,
                item.source_in_frame,
                item.source_out_frame,
                timeline,
                end,
                item.source.has_audio,
            )
        )
        sources[item.source.resolved_path] = item.source
        timeline = end
    cut_list = CutList(SCHEMA_VERSION, FPS, target_frames, tuple(scenes), tuple(sources.values()))
    validate_cut_list(cut_list)
    return SelectionResult("selected", "Allowed scenes selected locally.", cut_list, trace)


def select_cut_list(
    assets: Iterable[ReviewAsset],
    evidence: Iterable[ReviewEvidence],
    *,
    target_frames: int,
    brief: str | None = None,
    local_intervals: Iterable[CandidateInterval] = (),
) -> SelectionResult:
    """Resolve opaque review evidence locally and then apply ``select_candidates``."""
    by_id = {asset.asset_id: asset for asset in assets}
    candidates: list[CandidateInterval] = []
    for item in evidence:
        asset = by_id.get(item.asset_id)
        if asset is None:
            raise ReviewFailure("unknown evidence asset_id")
        start = asset.source_frame + round(item.in_ms * FPS / 1000)
        end = asset.source_frame + round(item.out_ms * FPS / 1000)
        if not 0 <= start < end <= asset.source.duration_frames:
            raise ReviewFailure("mapped evidence interval is outside source bounds")
        candidates.append(
            CandidateInterval(
                asset.source,
                start,
                end,
                item.asset_id,
                event_id=item.event_id,
                angle_id=asset.source.resolved_path,
                reliable_day=asset.source.capture_day,
                tags=frozenset(item.tags),
                action=item.action,
                complete=item.complete,
                stability=item.stability,
                reaction=item.reaction,
                visible_continuation_of=item.visible_continuation_of,
            )
        )
    spans = tuple(local_intervals)
    if spans:
        enriched = []
        for item in candidates:
            for span in spans:
                if item.source.path != span.source.path:
                    continue
                start = max(item.source_in_frame, span.source_in_frame)
                stop = min(item.source_out_frame, span.source_out_frame)
                if start < stop:
                    enriched.append(
                        replace(
                            item,
                            source_in_frame=start,
                            source_out_frame=stop,
                            participants=span.participants,
                            participant_actions=span.participant_actions,
                        )
                    )
        candidates = enriched
    return select_candidates(candidates, target_frames=target_frames, brief=brief)
