"""
Unit tests for compute_walk_plan() -- the pure walk-decision state
machine extracted from YouTubeCollector.enumerate_entities(). No API
calls, no DB access: video IDs are synthetic lists, channel_ref is a
plain dict. See social_intel/collectors/youtube.py for the function
under test and the bug history that led to this test file (a single
watermark couldn't distinguish "genuinely caught up" from "stopped
early due to the depth cap", then a follow-up fix still let the depth
cap fire while fast-forwarding through already-known videos instead of
only once genuinely new territory was reached).
"""

import math

from social_intel.collectors.youtube import compute_walk_plan

CAP = 300


def make_channel_ref(history_complete=False, last_enumerated_entity_id=None,
                      backfill_cursor_id=None):
    return {
        "history_complete": history_complete,
        "last_enumerated_entity_id": last_enumerated_entity_id,
        "backfill_cursor_id": backfill_cursor_id,
    }


def video_ids(n, prefix="v"):
    """n synthetic video IDs, newest-first: v0, v1, ..., v{n-1}."""
    return [f"{prefix}{i}" for i in range(n)]


# ---------------------------------------------------------------------
# 1. Fresh channel, backlog smaller than the depth cap
# ---------------------------------------------------------------------

def test_fresh_channel_small_backlog_completes_in_one_call():
    ids = video_ids(21)
    channel_ref = make_channel_ref()

    plan = compute_walk_plan(ids, channel_ref, CAP)

    assert plan.stop_reason == "exhausted"
    assert plan.new_history_complete is True
    assert plan.new_backfill_cursor_id is None
    assert plan.checked_count == 21
    assert plan.to_process == ids
    assert plan.new_last_enumerated_entity_id == ids[0]


# ---------------------------------------------------------------------
# 2. Fresh channel, backlog 3x the depth cap -- must make real forward
#    progress each call, never overlap, drain fully in ceil(N/cap) calls
# ---------------------------------------------------------------------

def test_large_backlog_drains_without_overlap_in_expected_call_count():
    total = CAP * 3
    ids = video_ids(total)
    channel_ref = make_channel_ref()

    all_processed = []
    calls = 0
    per_call_sets = []

    while not channel_ref["history_complete"]:
        calls += 1
        assert calls <= total, "runaway loop -- never completed"
        plan = compute_walk_plan(ids, channel_ref, CAP)

        assert plan.stop_reason in ("hit_depth_cap", "exhausted")
        per_call_sets.append(set(plan.to_process))
        all_processed.extend(plan.to_process)

        channel_ref = make_channel_ref(
            history_complete=plan.new_history_complete,
            last_enumerated_entity_id=plan.new_last_enumerated_entity_id,
            backfill_cursor_id=plan.new_backfill_cursor_id,
        )

    # This is the exact bug that was found: two consecutive calls with
    # no new uploads must process DIFFERENT videos, not the same set.
    for i in range(len(per_call_sets)):
        for j in range(i + 1, len(per_call_sets)):
            assert per_call_sets[i].isdisjoint(per_call_sets[j]), (
                f"call {i+1} and call {j+1} processed overlapping videos"
            )

    assert calls == math.ceil(total / CAP) == 3
    assert sorted(all_processed) == sorted(ids), "every video must be processed exactly once"
    assert len(all_processed) == len(set(all_processed)), "no video processed more than once"


# ---------------------------------------------------------------------
# 3. history_complete already True, new videos appear at the front
# ---------------------------------------------------------------------

def test_new_uploads_since_last_check_only_processes_the_new_ones():
    old_frontier = "old_newest"
    old_backlog = video_ids(10, prefix="old")
    new_videos = ["new2", "new1", "new0"]  # newest-first
    ids = new_videos + [old_frontier] + old_backlog

    channel_ref = make_channel_ref(
        history_complete=True,
        last_enumerated_entity_id=old_frontier,
        backfill_cursor_id=None,
    )

    plan = compute_walk_plan(ids, channel_ref, CAP)

    assert plan.stop_reason == "reached_frontier"
    assert plan.to_process == new_videos
    assert plan.new_history_complete is True
    assert plan.new_backfill_cursor_id is None
    assert plan.new_last_enumerated_entity_id == "new2"
    assert plan.checked_count == 3


# ---------------------------------------------------------------------
# 4. history_complete True, no new videos -- cheap-skip
# ---------------------------------------------------------------------

def test_caught_up_channel_with_no_new_videos_is_a_cheap_skip():
    frontier = "the_newest"
    ids = [frontier] + video_ids(50, prefix="old")
    channel_ref = make_channel_ref(
        history_complete=True,
        last_enumerated_entity_id=frontier,
        backfill_cursor_id=None,
    )

    plan = compute_walk_plan(ids, channel_ref, CAP)

    assert plan.stop_reason == "cheap_skip"
    assert plan.to_process == []
    assert plan.checked_count == 0
    assert plan.new_history_complete is True
    assert plan.new_backfill_cursor_id is None
    assert plan.new_last_enumerated_entity_id == frontier


# ---------------------------------------------------------------------
# 5. Edge case: backlog size exactly equal to the depth cap
# ---------------------------------------------------------------------

def test_backlog_exactly_equal_to_cap_completes_in_one_call_no_off_by_one():
    ids = video_ids(CAP)
    channel_ref = make_channel_ref()

    plan = compute_walk_plan(ids, channel_ref, CAP)

    assert plan.stop_reason == "exhausted"
    assert plan.new_history_complete is True
    assert plan.new_backfill_cursor_id is None
    assert plan.checked_count == CAP
    assert len(plan.to_process) == CAP
    assert plan.to_process == ids


# ---------------------------------------------------------------------
# Extra: fast-forward region must not be counted or included, and the
# depth cap must fire relative to genuinely-new territory only -- this
# is the precise mechanism behind test 2, isolated to a single call for
# clarity.
# ---------------------------------------------------------------------

def test_fast_forward_region_excluded_from_checked_count_and_to_process():
    # Walking newest-to-oldest: already-processed region first (fast-
    # forwarded, was handled by a prior run), then the cursor, then the
    # genuinely-new-to-backfill region beyond it.
    already_processed_region = video_ids(50, prefix="already")
    cursor = "cursor_vid"
    new_backlog_region = video_ids(200, prefix="newbacklog")
    ids = already_processed_region + [cursor] + new_backlog_region

    channel_ref = make_channel_ref(
        history_complete=False,
        last_enumerated_entity_id=already_processed_region[0],  # unused since history_complete=False
        backfill_cursor_id=cursor,
    )

    plan = compute_walk_plan(ids, channel_ref, CAP)

    # Only the genuinely-new backlog beyond the cursor should be
    # processed; the already-processed region and the cursor itself
    # must never be touched or counted.
    assert plan.to_process == new_backlog_region
    assert plan.checked_count == len(new_backlog_region)
    assert cursor not in plan.to_process
    assert all(v not in plan.to_process for v in already_processed_region)
    # Walk reached the true end of the playlist this call.
    assert plan.stop_reason == "exhausted"
    assert plan.new_history_complete is True
    assert plan.new_backfill_cursor_id is None


if __name__ == "__main__":
    import sys
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
