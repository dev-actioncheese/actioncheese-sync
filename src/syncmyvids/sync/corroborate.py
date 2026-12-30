# SPDX-License-Identifier: GPL-3.0-or-later
"""Second-chance pass for matches that fall just below the confidence floor.

Correlation confidence alone cannot separate a correct match from a spurious
one.  Measured on a real project against a hand-verified timeline, two *correct*
matches scored 0.364 and 0.383 while two *wrong* ones scored 0.403 and 0.446 --
the true matches ranked below the false ones, so no threshold can divide them.

What does divide them is physics: a camera cannot be in two places at once.  A
clip whose tentative position would overlap another clip from the same device is
impossible regardless of how well its audio correlates.  That test rejects the
false matches outright and admits the true ones, taking recall from 10/13 to
12/13 on the project it was calibrated against, with no false positives.

The pass is deliberately allowed **one attempt per clip**.  If a clip's strongest
candidate turns out to be impossible, its weaker candidates are not tried: the
best evidence having failed a physical check is reason to distrust the rest, and
a clip left unmatched merely lands on an unsynced track, where it is easy to fix
by hand.  (On the calibration project this is exactly what saved a clip whose
0.446 match was rejected and whose 0.353 fallback would have been wrong.)
"""

from __future__ import annotations

import logging
from statistics import median
from typing import Optional

from .graph import Edge, UnitFeature
from .solve import Solution

log = logging.getLogger(__name__)

#: Candidates below the main floor but above this are eligible for a retry.
DEFAULT_FLOOR = 0.30


#: What two weak matches need before their agreement places a clip.
#:
#: Two synced cameras that separately put a clip at the same instant look like
#: two independent witnesses. They are not: both heard the same event, so
#: whatever fools one tends to fool the other. Measured on 54 real trios of
#: recordings, the best lags of a clip against two synced cameras that never
#: captured its moment still agreed within 0.05 s one time in ten, and floors
#: of 0.10 and 1.15 let 188 of 19,839 such trials through. Asking also that
#: one of the two clearly beat its own alternatives leaves 9, and 8 of 19,684
#: on a second sample, for most of the gain: about 4 more clips in every
#: hundred at 17 to 31 s.
AGREEMENT_CONFIDENCE = 0.10
AGREEMENT_PEAK_RATIO = 1.3
AGREEMENT_BEST_PEAK_RATIO = 1.5

#: How closely the two must agree. Matches that agree at all do so within a few
#: hundredths, so this is not what keeps wrong ones out: from 0.03 to 0.2 s the
#: measurements above barely move. It has to leave room for the synced cameras'
#: own positions, which refinement can shift by up to 0.05 s. Too tight is the
#: dangerous side: on a real shoot 0.05 missed the right take by 2 ms, and a
#: wrong one was then the only candidate left.
AGREEMENT_SECONDS = 0.1

#: How far from where the devices' own clocks put it a clip may be placed.
#: Timestamps are whole seconds and clocks wander; a wrong take is minutes out.
AGREEMENT_CLOCK_SECONDS = 5.0


def _overlaps(start_a: float, duration_a: float, start_b: float, duration_b: float) -> bool:
    return start_a < start_b + duration_b and start_b < start_a + duration_a


def corroborate(
    features: list[UnitFeature],
    solution: Solution,
    edges: list[Edge],
    *,
    min_confidence: float,
    floor: float = DEFAULT_FLOOR,
) -> tuple[list[Edge], list[dict]]:
    """Admit weak edges that survive a same-device collision check.

    ``edges`` must include the weak candidates (matched down to ``floor``).
    Returns the newly accepted edges and a record of every decision.
    """
    placed: dict[int, tuple[int, float]] = {}
    for index, component in enumerate(solution.components):
        for node in component.nodes:
            placed[node] = (index, component.positions[node])
    if not placed:
        return [], []

    # Strongest eligible candidate per unplaced unit -- one attempt each.
    best: dict[int, tuple[float, int, float, Edge]] = {}
    for edge in edges:
        if edge.confidence >= min_confidence or edge.confidence < floor:
            continue
        for new, anchor, delta in (
            (edge.a, edge.b, -edge.delta_seconds),
            (edge.b, edge.a, edge.delta_seconds),
        ):
            if new in placed or anchor not in placed:
                continue
            current = best.get(new)
            if current is None or edge.confidence > current[0]:
                best[new] = (edge.confidence, anchor, delta, edge)

    accepted: list[Edge] = []
    decisions: list[dict] = []

    for new, (confidence, anchor, delta, edge) in sorted(
        best.items(), key=lambda item: -item[1][0]
    ):
        component_index, anchor_position = placed[anchor]
        position = anchor_position + delta
        duration = features[new].duration or 0.0
        tracks = features[new].unit.source_tracks

        clash: Optional[str] = None
        for node, (node_component, node_position) in placed.items():
            if node_component != component_index:
                continue
            if not (features[node].unit.source_tracks & tracks):
                continue
            if _overlaps(position, duration, node_position, features[node].duration or 0.0):
                clash = features[node].unit.label
                break

        decisions.append({
            "clip": features[new].unit.label,
            "via": features[anchor].unit.label,
            "confidence": round(confidence, 4),
            "accepted": clash is None,
            "rejected_because": None if clash is None else f"would overlap {clash} on the same device",
        })

        if clash is not None:
            log.debug("corroboration rejected %s: overlaps %s", features[new].unit.label, clash)
            continue

        accepted.append(edge)
        placed[new] = (component_index, position)

    return accepted, decisions


def _clock_gaps(
    features: list[UnitFeature],
    solution: Solution,
    stamps: dict[int, float],
) -> dict[tuple, float]:
    """How far each device's clock runs ahead of each other's, where known.

    Learned from groups that hold clips of both. A pair of devices whose groups
    disagree gets no entry: a clock that cannot be trusted has no say.
    """
    samples: dict[tuple, list[float]] = {}
    for component in solution.components:
        timed = [(_device(features[n]), component.positions[n] - stamps[n])
                 for n in component.nodes if n in stamps]
        for device, offset in timed:
            for other, other_offset in timed:
                if device != other:
                    samples.setdefault((device, other), []).append(offset - other_offset)
    return {pair: median(gaps) for pair, gaps in samples.items()
            if max(gaps) - min(gaps) <= AGREEMENT_CLOCK_SECONDS}


def _device(feature: UnitFeature) -> tuple[str, int]:
    clip = feature.unit.primary_clip
    return clip.media_type, clip.track_index


def agree(
    features: list[UnitFeature],
    solution: Solution,
    candidates: list[Edge],
    *,
    stamps: Optional[dict[int, float]] = None,
) -> tuple[list[Edge], list[dict]]:
    """Place clips that two synced cameras independently put at the same instant.

    ``candidates`` are matches too weak to believe one at a time. A clip nothing
    else placed is admitted when two of them, against clips of *different*
    devices already solved together, name the same position. Clips placed here
    are never used to place others, so one mistake cannot spread.

    A clip with two rival agreements, or whose position is one its own camera
    was busy at, stays unmatched. ``stamps`` are recording times: where other
    groups show how two devices' clocks relate, a match that contradicts them
    is not heard at all.
    """
    stamps = stamps or {}
    clock_gaps = _clock_gaps(features, solution, stamps)

    def contradicts_clocks(new: int, position: float, anchor: int) -> bool:
        gap = clock_gaps.get((_device(features[new]), _device(features[anchor])))
        if gap is None or new not in stamps or anchor not in stamps:
            return False
        measured = (position - stamps[new]) - (placed[anchor][1] - stamps[anchor])
        return abs(measured - gap) > AGREEMENT_CLOCK_SECONDS

    placed = {node: (index, component.positions[node])
              for index, component in enumerate(solution.components)
              for node in component.nodes}

    # For each unplaced clip: (component, position, anchor, edge).
    votes: dict[int, list[tuple[int, float, int, Edge]]] = {}
    for edge in candidates:
        if (edge.confidence < AGREEMENT_CONFIDENCE
                or edge.peak_ratio < AGREEMENT_PEAK_RATIO):
            continue
        for new, anchor, delta in (
            (edge.a, edge.b, -edge.delta_seconds),
            (edge.b, edge.a, edge.delta_seconds),
        ):
            if new in placed or anchor not in placed:
                continue
            component, position = placed[anchor]
            if contradicts_clocks(new, position + delta, anchor):
                continue
            votes.setdefault(new, []).append(
                (component, position + delta, anchor, edge))

    found: list[tuple[float, int, int, float, list[tuple[int, float, int, Edge]]]] = []
    for new, cast in votes.items():
        groups = []
        for lead in cast:
            if lead[3].peak_ratio < AGREEMENT_BEST_PEAK_RATIO:
                continue
            group = [v for v in cast if v[0] == lead[0]
                     and abs(v[1] - lead[1]) <= AGREEMENT_SECONDS]
            tracks = features[lead[2]].unit.source_tracks
            if any(not features[v[2]].unit.source_tracks & tracks for v in group):
                groups.append((lead, group))
        if not groups:
            continue
        lead, group = max(groups, key=lambda g: (len(g[1]), g[0][3].peak_ratio))
        if any(other[0] != lead[0] or abs(other[1] - lead[1]) > 2 * AGREEMENT_SECONDS
               for other, _ in groups):
            log.debug("%s: cameras agree on more than one position",
                      features[new].unit.label)
            continue
        found.append((lead[3].peak_ratio, new, lead[0], lead[1], group))

    accepted: list[Edge] = []
    decisions: list[dict] = []
    for _, new, component, position, group in sorted(found, key=lambda f: (-f[0], f[1])):
        duration = features[new].duration or 0.0
        tracks = features[new].unit.source_tracks
        clash = next((
            features[node].unit.label for node, (where, start) in placed.items()
            if where == component and features[node].unit.source_tracks & tracks
            and _overlaps(position, duration, start, features[node].duration or 0.0)
        ), None)
        decisions.append({
            "clip": features[new].unit.label,
            "via": " and ".join(features[v[2]].unit.label for v in group),
            "confidence": round(max(v[3].confidence for v in group), 4),
            "accepted": clash is None,
            "rejected_because": None if clash is None else f"would overlap {clash} on the same device",
        })
        if clash is None:
            accepted.extend(v[3] for v in group)
            # Only so that two clips of one device cannot both land here.
            placed[new] = (component, position)
    return accepted, decisions
