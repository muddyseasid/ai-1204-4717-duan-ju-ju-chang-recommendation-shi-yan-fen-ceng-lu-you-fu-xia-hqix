"""Deterministic binge-chain segmentation using drama identity and episode numbers.

A binge chain is a maximal run of watch records from one viewer on one drama whose
episode numbers advance consecutively (``ep -> ep+1``). Records sharing an episode
number (replays / duplicate logs) stay in the same chain. An optional wall-clock gap
splits a chain even when episode numbers are contiguous.

Every ordering key is fully deterministic and independent of the caller's list order,
so shuffled / reversed reruns reconstruct byte-identical chain inventories.
"""

from __future__ import annotations

from typing import Iterable, Sequence

from ..sequential_eval.contracts import WatchRecord
from .contracts import BingeChain


def event_sort_key(rec: WatchRecord) -> tuple[str, str, int, int, str]:
    """Stable total order: viewer -> drama -> episode -> timestamp -> event id."""
    return (
        rec.viewer_id,
        rec.drama_id,
        int(rec.episode_no),
        int(rec.event_ts),
        rec.event_id,
    )


def sort_records_deterministic(records: Iterable[WatchRecord]) -> list[WatchRecord]:
    """Return records sorted by the canonical chain ordering (order-independent)."""
    return sorted(records, key=event_sort_key)


def _chain_identity_variant(events: Sequence[WatchRecord]) -> str:
    """Variant is a routing-unit attribute; take the earliest log's variant deterministically."""
    earliest = min(events, key=lambda r: (int(r.event_ts), r.event_id))
    return earliest.variant


def build_binge_chains(
    records: Iterable[WatchRecord],
    *,
    chain_gap_seconds: int | None = None,
) -> list[BingeChain]:
    """Segment watch records into deterministic per-viewer/per-drama consecutive chains.

    Args:
        records: watch records (typically the half-open experiment window).
        chain_gap_seconds: if set, split when two adjacent-in-episode records are
            separated by more than this many seconds. ``None`` disables time splitting.

    Returns:
        Chains sorted by ``(viewer_id, drama_id, start_episode, chain_id)``.
    """
    ordered = sort_records_deterministic(records)

    # Preserve first-appearance group order from the globally sorted stream, which is
    # already (viewer_id, drama_id) order.
    groups: dict[tuple[str, str], list[WatchRecord]] = {}
    group_order: list[tuple[str, str]] = []
    for rec in ordered:
        key = (rec.viewer_id, rec.drama_id)
        if key not in groups:
            groups[key] = []
            group_order.append(key)
        groups[key].append(rec)

    chains: list[BingeChain] = []
    for viewer_id, drama_id in group_order:
        group = groups[(viewer_id, drama_id)]
        segments: list[list[WatchRecord]] = []
        current: list[WatchRecord] = []
        last_episode: int | None = None
        last_ts: int | None = None

        for rec in group:
            split = False
            if current and last_episode is not None:
                # Episode numbers are non-decreasing due to the sort key. A forward
                # jump larger than one closes the chain (missing episodes / new run).
                if int(rec.episode_no) > last_episode + 1:
                    split = True
                elif (
                    chain_gap_seconds is not None
                    and last_ts is not None
                    and int(rec.event_ts) - last_ts > int(chain_gap_seconds)
                ):
                    split = True
            if split:
                segments.append(current)
                current = []
            current.append(rec)
            last_episode = max(last_episode if last_episode is not None else int(rec.episode_no),
                               int(rec.episode_no))
            last_ts = int(rec.event_ts)

        if current:
            segments.append(current)

        for seg_index, events in enumerate(segments):
            episodes = [int(r.episode_no) for r in events]
            start_ep = min(episodes)
            end_ep = max(episodes)
            event_ids = tuple(r.event_id for r in events)
            base_id = f"bchain:{viewer_id}:{drama_id}:ep{start_ep}-{end_ep}"
            chain_id = base_id if len(segments) == 1 else f"{base_id}#seg{seg_index + 1}"
            chains.append(
                BingeChain(
                    chain_id=chain_id,
                    viewer_id=viewer_id,
                    variant=_chain_identity_variant(events),
                    drama_id=drama_id,
                    start_episode=start_ep,
                    end_episode=end_ep,
                    episode_span=end_ep - start_ep + 1,
                    distinct_episodes=len(set(episodes)),
                    event_count=len(events),
                    start_ts=min(int(r.event_ts) for r in events),
                    end_ts=max(int(r.event_ts) for r in events),
                    event_ids=event_ids,
                )
            )

    chains.sort(key=lambda c: (c.viewer_id, c.drama_id, c.start_episode, c.chain_id))
    return chains


def chains_by_viewer(chains: Sequence[BingeChain]) -> dict[str, list[BingeChain]]:
    """Index chains by viewer id with deterministic ordering."""
    index: dict[str, list[BingeChain]] = {}
    for chain in chains:
        index.setdefault(chain.viewer_id, []).append(chain)
    for viewer_id in index:
        index[viewer_id].sort(key=lambda c: (c.drama_id, c.start_episode, c.chain_id))
    return index
