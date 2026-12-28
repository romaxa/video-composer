"""Annotation-blind D-15 sampling schedules and conservative policy decisions.

Schedules deliberately accept only the indexed media catalog and generic local
event cues.  Ground truth is a separate, frozen scoring input so it cannot
change attachments or outbound review requests.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
import hashlib
import json
from typing import Iterable, Mapping, Sequence

from .model import FPS, Source
from .outfits import Appearance, UNKNOWN_PARTICIPANT
from .select import CandidateInterval


@dataclass(frozen=True)
class SamplingPolicy:
    name: str
    window_seconds: int = 12
    dense_frames_per_window: int = 12
    regular_seconds: int = 8

    @classmethod
    def dense(cls) -> "SamplingPolicy":
        return cls("dense_12_per_12s")

    @classmethod
    def sparse(cls) -> "SamplingPolicy":
        return cls("sparse_regular_plus_events")


@dataclass(frozen=True)
class LocalEventCue:
    """A generic local cue; it intentionally has no semantic annotation fields."""

    source_path: str
    frame: int


@dataclass(frozen=True)
class Sample:
    asset_id: str
    source: Source
    source_frame: int
    window_index: int
    kind: str

    def to_dict(self) -> dict[str, object]:
        return {
            "asset_id": self.asset_id,
            "source_frame": self.source_frame,
            "relative_time_ms": self.source_frame * 1000 // FPS,
            "window_index": self.window_index,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class SampleSchedule:
    policy: SamplingPolicy
    samples: tuple[Sample, ...]

    def excluding(self, excluded) -> "SampleSchedule":
        rows = (s for s in self.samples if (s.source.path.resolve(), s.source_frame) not in excluded)
        return replace(
            self, samples=tuple(replace(s, asset_id=_opaque_asset_id(i)) for i, s in enumerate(rows, 1))
        )

    def batches(self):
        """Each request covers only one source so relative times are unambiguous."""
        from itertools import groupby

        for _, group in groupby(self.samples, key=lambda s: s.source):
            rows = tuple(group)
            for start in range(0, len(rows), 12):
                yield rows[start : start + 12]

    def manifest(self) -> dict[str, object]:
        identities = {}
        return {
            "schema_version": 1,
            "policy": asdict(self.policy),
            "assets": [
                {
                    **sample.to_dict(),
                    "source_index": identities.setdefault(sample.source.resolved_path, len(identities)),
                }
                for sample in self.samples
            ],
        }

    @property
    def digest(self) -> str:
        text = json.dumps(self.manifest(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AnnotatedEvent:
    """Frozen local truth used only after candidate schedules are complete."""

    event_id: str
    source_path: str
    in_frame: int
    out_frame: int
    tags: frozenset[str] = frozenset()
    excluded: bool = False
    repeated: bool = False
    boundary_frame: int | None = None
    participant: str | None = None
    day: str | None = None


@dataclass(frozen=True)
class SamplingMetrics:
    evidence_kind: str
    scheduled_batches: int
    completed_batches: int
    real_provider_calls: int
    simulated_provider_calls: int
    missed_short_events: int = 0
    theme_hits: int = 0
    exclusion_violations: int = 0
    repeated_events: int = 0
    boundary_error_frames: int = 0
    outfit_tp: int = 0
    outfit_fn: int = 0
    outfit_fp: int = 0
    outfit_unknown: int = 0

    @property
    def all_batches_completed(self) -> bool:
        return self.scheduled_batches > 0 and self.scheduled_batches == self.completed_batches

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "all_batches_completed": self.all_batches_completed}


@dataclass(frozen=True)
class SamplingDecision:
    policy_decision: str
    quality_conclusion: str
    decision_checks: Mapping[str, bool] = field(default_factory=dict)
    failed_checks: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "policy_decision": self.policy_decision,
            "quality_conclusion": self.quality_conclusion,
            "decision_checks": dict(self.decision_checks),
            "failed_checks": list(self.failed_checks),
        }


def _catalog(catalog: Iterable[Source]) -> tuple[Source, ...]:
    items = tuple(catalog)
    if not items:
        raise ValueError("sampling requires an indexed source catalog")
    if any(source.duration_frames <= 0 for source in items):
        raise ValueError("sampling source duration must be positive")
    return items


def _opaque_asset_id(number: int) -> str:
    # Numeric, global and independent of a filename/path/annotation by design.
    return f"a{number:04d}"


def _dense_frames(source: Source, policy: SamplingPolicy) -> list[tuple[int, int, str]]:
    window_frames = policy.window_seconds * FPS
    result: list[tuple[int, int, str]] = []
    for window, start in enumerate(range(0, source.duration_frames, window_frames)):
        length = min(window_frames, source.duration_frames - start)
        # Short tails still have twelve slots, with repeats only if unavoidable.
        for slot in range(policy.dense_frames_per_window):
            frame = start + (slot * (length - 1) // (policy.dense_frames_per_window - 1))
            result.append((frame, window, "dense"))
    return result


def _sparse_frames(
    source: Source, cues: Sequence[LocalEventCue], policy: SamplingPolicy
) -> list[tuple[int, int, str]]:
    regular = [
        (frame, frame // (policy.window_seconds * FPS), "regular")
        for frame in range(0, source.duration_frames, policy.regular_seconds * FPS)
    ]
    event = []
    source_path = str(source.resolved_path)
    for cue in cues:
        if str(cue.source_path) != source_path:
            continue
        if not isinstance(cue.frame, int):
            raise ValueError("local event cue frame must be an integer")
        for offset in (-FPS, 0, FPS):
            frame = min(max(cue.frame + offset, 0), source.duration_frames - 1)
            event.append((frame, frame // (policy.window_seconds * FPS), "event"))
    # Avoid duplicate preview generation while retaining a regular panorama cadence.
    seen: set[int] = set()
    return sorted(row for row in [*regular, *event] if not (row[0] in seen or seen.add(row[0])))


def generate_sample_schedule(
    catalog: Iterable[Source], policy: SamplingPolicy, local_event_cues: Iterable[LocalEventCue] = ()
) -> SampleSchedule:
    """Schedule every indexed source without accepting annotations or review evidence."""
    sources = _catalog(catalog)
    cues = tuple(local_event_cues)
    if policy.name not in {SamplingPolicy.dense().name, SamplingPolicy.sparse().name}:
        raise ValueError("unknown sampling policy")
    scheduled: list[Sample] = []
    for source in sources:
        rows = (
            _dense_frames(source, policy)
            if policy.name == SamplingPolicy.dense().name
            else _sparse_frames(source, cues, policy)
        )
        for frame, window, kind in rows:
            scheduled.append(Sample(_opaque_asset_id(len(scheduled) + 1), source, frame, window, kind))
    return SampleSchedule(policy, tuple(scheduled))


def _annotation_digest(events: Iterable[AnnotatedEvent]) -> str:
    rows = [asdict(item) for item in events]
    text = json.dumps(rows, default=sorted, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def score_sampling(
    metrics: SamplingMetrics,
    annotations: tuple[AnnotatedEvent, ...],
    selected: Sequence[CandidateInterval],
    appearances: Sequence[Appearance],
    excluded_frames: set,
) -> SamplingMetrics:
    """Score selected, half-open ranges and local sightings against held-out truth.

    Multiple camera angles with one event id represent one opportunity. An
    outfit annotation names the expected label, or UNKNOWN for ambiguity.
    """
    from collections import defaultdict
    from pathlib import Path

    events = defaultdict(list)
    for row in selected:
        events[row.source.resolved_path].append(row)
    seen, shorts, hits, invalid = defaultdict(set), set(), set(), set()
    tp = fp = fn = unknown = error = 0
    for event in annotations:
        path = event.source_path
        if event.participant is not None:
            # Do not credit a reference frame or its local near-duplicates.
            forbidden = {i for p, i in excluded_frames if p == Path(path)}

            def held_out(start, end):
                return end - start > sum(start <= i < end for i in forbidden)

            if not held_out(event.in_frame, event.out_frame):
                continue
            matches = {
                r.participant
                for r in appearances
                if r.source_path == path
                and held_out(max(r.source_in_frame, event.in_frame), min(r.source_out_frame, event.out_frame))
            }
            known = matches - {UNKNOWN_PARTICIPANT}
            unknown += int(UNKNOWN_PARTICIPANT in matches)
            if event.participant != UNKNOWN_PARTICIPANT:
                tp += int(event.participant in known)
                fn += int(event.participant not in known)
            fp += len(known - {event.participant})
            continue
        if not event.excluded and event.out_frame - event.in_frame <= 2 * FPS:
            shorts.add(event.event_id)
        matched = []
        for row in events[path]:
            if row.source_in_frame >= event.out_frame or row.source_out_frame <= event.in_frame:
                continue
            if event.excluded:
                invalid.add(event.event_id)
                continue
            if event.tags and not event.tags.intersection(row.tags):
                continue
            matched.append(row)
            seen[event.event_id].add(row.asset_id)
            if event.tags:
                hits.add(event.event_id)
        if event.boundary_frame is not None and not event.excluded:
            error += min(
                (abs(row.source_out_frame - event.boundary_frame) for row in matched),
                default=event.out_frame - event.in_frame,
            )
    return replace(
        metrics,
        missed_short_events=len(shorts - set(seen)),
        theme_hits=len(hits),
        exclusion_violations=len(invalid),
        repeated_events=sum(len(ids) - 1 for ids in seen.values()),
        boundary_error_frames=error,
        outfit_tp=tp,
        outfit_fp=fp,
        outfit_fn=fn,
        outfit_unknown=unknown,
    )


def compare_sampling(
    dense: SampleSchedule,
    sparse: SampleSchedule,
    annotations: Iterable[AnnotatedEvent],
    *,
    dense_metrics: SamplingMetrics,
    sparse_metrics: SamplingMetrics,
) -> dict[str, object]:
    """Bind paired metrics to independently frozen schedules and truth digest."""
    frozen = tuple(annotations)
    return {
        "schema_version": 1,
        "annotation_digest": _annotation_digest(frozen),
        "schedule_digests": {"dense": dense.digest, "sparse": sparse.digest},
        "dense": dense_metrics.to_dict(),
        "sparse": sparse_metrics.to_dict(),
    }


def decide_sampling_policy(dense: SamplingMetrics, sparse: SamplingMetrics) -> SamplingDecision:
    """Promote sparse only with complete paired, actual-provider non-regression."""
    checks = {
        "dense_actual_provider": dense.evidence_kind == "actual_provider",
        "sparse_actual_provider": sparse.evidence_kind == "actual_provider",
        "dense_batches_complete": dense.all_batches_completed,
        "sparse_batches_complete": sparse.all_batches_completed,
        "dense_real_calls": dense.real_provider_calls > 0,
        "sparse_real_calls": sparse.real_provider_calls > 0,
        "sparse_fewer_real_calls": sparse.real_provider_calls < dense.real_provider_calls,
        "missed_short_events": sparse.missed_short_events <= dense.missed_short_events,
        "theme_hits": sparse.theme_hits >= dense.theme_hits,
        "exclusion_violations": sparse.exclusion_violations <= dense.exclusion_violations,
        "repeated_events": sparse.repeated_events <= dense.repeated_events,
        "boundary_error_frames": sparse.boundary_error_frames <= dense.boundary_error_frames,
        "outfit_tp": sparse.outfit_tp >= dense.outfit_tp,
        "outfit_fn": sparse.outfit_fn <= dense.outfit_fn,
        "outfit_fp": sparse.outfit_fp <= dense.outfit_fp,
        "outfit_unknown": sparse.outfit_unknown <= dense.outfit_unknown,
    }
    failed = tuple(name for name, passed in checks.items() if not passed)
    actual = checks["dense_actual_provider"] and checks["sparse_actual_provider"]
    complete = checks["dense_batches_complete"] and checks["sparse_batches_complete"]
    if all(checks.values()):
        return SamplingDecision("sparse_promoted", "actual_paired_non_regression", checks, failed)
    if not actual or not checks["dense_real_calls"] or not checks["sparse_real_calls"]:
        return SamplingDecision(
            "dense_default_no_actual_evidence", "synthetic_only_not_model_quality", checks, failed
        )
    if not complete:
        return SamplingDecision(
            "dense_default_incomplete_actual_evidence", "actual_evidence_incomplete", checks, failed
        )
    return SamplingDecision("dense_default_quality_regression", "actual_evidence_regression", checks, failed)


@dataclass(frozen=True)
class WindowPlan:
    base: tuple[int, ...]
    allowed: tuple[int, ...]
    policy: str


def vision_schedule(source, policy="adaptive"):
    """Preserve historical schedules and include the endpoint of each source."""
    if policy == "action":
        last = source.duration_frames - 1
        # The grant must cover every possible burst before any model reply exists.
        return WindowPlan((*range(0, last, FPS//2), last), (*range(0, last, FPS//6), last), policy)
    if policy not in ("adaptive", "dense"):
        raise ValueError("Unknown vision schedule")
    baseline = SamplingPolicy.dense() if policy == "dense" else SamplingPolicy.sparse()
    last = source.duration_frames - 1
    base = {s.source_frame for s in generate_sample_schedule([source], baseline).samples} | {last}
    allowed = base if policy == "dense" else base.union(range(0, last, FPS // 2))
    return WindowPlan(tuple(sorted(base)), tuple(sorted(allowed)), policy)


def action_bursts(source, events, cues, blocked):
    """Sample around visible action and motion peaks without crossing exclusions."""
    from .moments import gaps

    stride = FPS//6
    peaks, edges = [], []
    for row in events:
        if row["sha256"] != source.sha256:
            continue
        if row["action"] in {"jump", "fall", "turn", "spin"}:
            peaks.append(row["peak_frame"])
        if row["left_open"]:
            edges.append(row["start"]-FPS//2)
        if row["right_open"]:
            edges.append(row["end"]-1+FPS//2)
    motion = [c.frame for c in cues if str(c.source_path) == source.resolved_path
              and type(c.frame) is int]
    result = []
    for lo, end in gaps(0, source.duration_frames, blocked):
        # Snap to the same grid as LAN preparation. Gap endpoints are staged too.
        def snap(f):
            return min(end-1, max(lo, ((f+stride//2)//stride)*stride))
        chosen = set()
        for center in peaks + edges + motion:
            if not lo <= center < end:
                continue
            peak = snap(center)
            if any(n in chosen for n in range(peak-FPS//2, peak+FPS//2+1)):
                continue
            frames = tuple(sorted({snap(peak+k*stride) for k in (-6,-3,0,2,5,8)}))
            if len(frames) >= 2:
                chosen.add(peak)
                result.append(frames)
    return result


def refine_windows(source, events, cues):
    """One bounded refinement pass. Labels and protected moments are never inputs."""
    ranges = [(c.frame - FPS, c.frame + FPS) for c in cues
              if str(c.source_path) == source.resolved_path and type(c.frame) is int]
    for row in events:
        if row["sha256"] != source.sha256:
            continue
        if row["action"] in {"jump", "fall", "spin", "turn", "unknown"}:
            at = row["peak_frame"]
            ranges.append((at-2*FPS, at+2*FPS))
        if row["left_open"]:
            ranges.append((row["start"]-12*FPS, row["start"]+FPS))
        if row["right_open"]:
            ranges.append((row["end"]-FPS, row["end"]+12*FPS))
    plan = vision_schedule(source)
    return tuple(f for f in plan.allowed if any(a <= f <= b for a, b in ranges))
