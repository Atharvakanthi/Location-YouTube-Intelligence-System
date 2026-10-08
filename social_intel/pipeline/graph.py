"""
The pipeline: discover -> enumerate -> snapshot_stats -> fetch_comments
-> detect_language -> sentiment -> theme -> package_output

Platform-agnostic: every node calls build_collector(state["platform"])
to get the right collector via the registry (social_intel/collectors/
registry.py). Adding a new platform never touches this file.

All nodes are SYNC functions — kept synchronous by design (LangGraph async nodes are intentionally
not used). This is a plain StateGraph with linear edges plus
one conditional after enumerate: skip straight to package_output only
if there's truly nothing to do -- no new videos this run AND no
previously-known entity still missing a stats snapshot (see
_find_unsnapshotted_platform_ids()). Comments/language/sentiment/theme
still run whenever snapshot_stats does, even on a catch-up-only pass;
they just no-op on an empty entity_platform_ids since they're scoped
to this run's own new entities/comments.

Checkpointing note: this graph does not yet wire a persistent
LangGraph checkpointer (e.g. SqliteSaver). si_runs.stages_completed is
updated manually after each node as a lightweight resumability record
that survives a process crash — a full LangGraph checkpointer is a
reasonable Stage 2 upgrade if mid-run resume (not just "which stage
did we reach") becomes necessary.
"""

import time
from datetime import datetime, timezone

from langgraph.graph import StateGraph, END

from social_intel.db import get_db
from social_intel.pipeline.state import PipelineState
from social_intel.collectors.registry import build_collector
from social_intel.analysis.language_id import run_language_id_pass
from social_intel.analysis.sentiment import run_sentiment_pass
from social_intel.analysis.categorize import run_categorize_pass


def _now():
    return datetime.now(timezone.utc)


def _mark_stage_complete(run_id: str, stage: str) -> None:
    db = get_db()
    db["si_runs"].update_one(
        {"_id": run_id}, {"$addToSet": {"stages_completed": stage}},
    )


def _find_unsnapshotted_platform_ids(platform: str, location: str) -> list[str]:
    """Entities tracked under this location/platform that have never
    had a single si_stat_snapshots row written for them -- covers
    entities from a run that crashed/was interrupted before reaching
    snapshot_stats, not just this run's brand-new discoveries. Excludes
    only entities CONFIRMED off_topic (si_analysis.category ==
    "off_topic"); an entity with no category yet is included, matching
    how a brand-new entity is always snapshotted before categorization
    ever runs on it."""
    db = get_db()
    entities = db["si_entities"].find({"platform": platform, "location_tags": location})
    platform_ids = {e["platform_id"] for e in entities}
    if not platform_ids:
        return []
    snapshotted = {s["platform_id"] for s in db["si_stat_snapshots"].find({})}
    candidates = platform_ids - snapshotted
    if not candidates:
        return []
    off_topic = {
        a["target_id"] for a in db["si_analysis"].find({"analysis_target": "entity"})
        if a.get("category") == "off_topic"
    }
    return sorted(candidates - off_topic)


# ---------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------

def discover_node(state: PipelineState) -> PipelineState:
    collector = build_collector(state["platform"])
    run_id, location = state["run_id"], state["location"]
    queries = state.get("discovery_queries") or [location]
    relevance_terms = (state.get("discovery_queries") or []) + (state.get("relevance_terms") or [])
    staleness_days = state.get("staleness_days", 30)

    if collector.should_discover(location, staleness_days=staleness_days):
        collector.discover(location, run_id, queries=queries, relevance_terms=relevance_terms)
    else:
        print(f"[discover] Recent channels already tracked for '{location}', skipping search.")

    db = get_db()
    channels = list(db["si_channels"].find(
        {
            "platform": state["platform"],
            "location_tags": location,
            "tracking_status": "active",
            "budget_tier": {"$ne": "skip"},  # skip-tier channels are excluded from enumeration entirely
        }
    ))
    _mark_stage_complete(run_id, "discover")
    return {"channels": channels}


def enumerate_node(state: PipelineState) -> PipelineState:
    collector = build_collector(state["platform"])
    run_id = state["run_id"]
    # PART A: relevance filter checks discovery_queries (the search
    # terms) PLUS relevance_terms (landmarks, never used as search
    # queries -- see discover_node, which reads only discovery_queries).
    relevance_terms = (state.get("discovery_queries") or []) + (state.get("relevance_terms") or [])
    new_entities = []

    for channel in state.get("channels", []):
        entities = collector.enumerate_entities(channel, run_id, relevance_terms=relevance_terms)
        new_entities.extend(entities)

    entity_platform_ids = [e["platform_id"] for e in new_entities]
    _mark_stage_complete(run_id, "enumerate")
    return {"new_entities": new_entities, "entity_platform_ids": entity_platform_ids}


def snapshot_node(state: PipelineState) -> PipelineState:
    collector = build_collector(state["platform"])
    run_id = state["run_id"]
    new_ids = state.get("entity_platform_ids", [])

    # Catch up any previously-known, still-relevant entity that never
    # got a stats snapshot -- e.g. one enumerated by a run that crashed
    # before reaching this stage. Additive to (not a replacement of)
    # this run's own newly-discovered entities. See
    # _find_unsnapshotted_platform_ids() docstring.
    catchup_ids = _find_unsnapshotted_platform_ids(state["platform"], state["location"])
    if catchup_ids:
        print(f"[snapshot_stats] catch-up: {len(catchup_ids)} previously-known entities "
              f"have never been snapshotted, adding them to this run.")

    all_ids = list(dict.fromkeys(new_ids + catchup_ids))  # de-dup, preserve order
    if all_ids:
        collector.snapshot_stats(all_ids, run_id)
    _mark_stage_complete(run_id, "snapshot_stats")
    return {}


def comments_node(state: PipelineState) -> PipelineState:
    collector = build_collector(state["platform"])
    run_id = state["run_id"]
    video_ids = state.get("entity_platform_ids", [])
    stage_start = time.monotonic()
    for i, video_id in enumerate(video_ids):
        collector.fetch_comments(video_id, run_id)
        if (i + 1) % 50 == 0:
            elapsed = time.monotonic() - stage_start
            print(f"[fetch_comments] progress: {i + 1}/{len(video_ids)} videos "
                  f"processed, {elapsed:.0f}s elapsed", flush=True)
    _mark_stage_complete(run_id, "fetch_comments")
    return {}


def language_id_node(state: PipelineState) -> PipelineState:
    run_id = state["run_id"]
    composition = run_language_id_pass(run_id)
    _mark_stage_complete(run_id, "detect_language")
    return {"language_composition": composition}


def sentiment_node(state: PipelineState) -> PipelineState:
    run_id = state["run_id"]
    run_sentiment_pass(run_id)
    _mark_stage_complete(run_id, "sentiment")
    return {}


def theme_node(state: PipelineState) -> PipelineState:
    run_id = state["run_id"]
    categories = state.get("categories") or []
    run_categorize_pass(run_id, categories)
    _mark_stage_complete(run_id, "theme")
    return {}


def package_output_node(state: PipelineState) -> PipelineState:
    run_id = state["run_id"]
    db = get_db()
    db["si_runs"].update_one(
        {"_id": run_id},
        {"$set": {"status": "completed", "completed_at": _now()}},
    )
    _mark_stage_complete(run_id, "package_output")

    comp = state.get("language_composition", {}).get("composition", {})
    print(f"\n=== Run {run_id} complete ({state['platform']}) ===")
    print(f"New entities enumerated: {len(state.get('new_entities', []))}")
    if comp:
        print("Language composition of collected comments:")
        for lang, stats in comp.items():
            print(f"  {lang}: {stats['pct']}%")
    return {}


# ---------------------------------------------------------------------
# Conditional routing — skip comment/analysis stages if nothing new
# ---------------------------------------------------------------------

def route_after_enumerate(state: PipelineState) -> str:
    if state.get("entity_platform_ids"):
        return "snapshot_stats"
    # No NEW videos this run doesn't mean nothing to do: a prior run
    # could have crashed after enumerate but before snapshot_stats,
    # leaving previously-known entities with no stats snapshot ever --
    # those would be silently skipped forever if this short-circuited
    # to package_output just because nothing new was found today. See
    # _find_unsnapshotted_platform_ids().
    if _find_unsnapshotted_platform_ids(state["platform"], state["location"]):
        print("[route] No new videos enumerated, but a stats-snapshot backlog exists "
              "-- proceeding to snapshot_stats.")
        return "snapshot_stats"
    print("[route] No new videos enumerated this run, skipping to package_output.")
    return "package_output"


# ---------------------------------------------------------------------
# Graph assembly
# ---------------------------------------------------------------------

def build_graph():
    graph = StateGraph(PipelineState)

    graph.add_node("discover", discover_node)
    graph.add_node("enumerate", enumerate_node)
    graph.add_node("snapshot_stats", snapshot_node)
    graph.add_node("fetch_comments", comments_node)
    graph.add_node("detect_language", language_id_node)
    graph.add_node("sentiment", sentiment_node)
    graph.add_node("theme", theme_node)
    graph.add_node("package_output", package_output_node)

    graph.set_entry_point("discover")
    graph.add_edge("discover", "enumerate")
    graph.add_conditional_edges(
        "enumerate", route_after_enumerate,
        {"snapshot_stats": "snapshot_stats", "package_output": "package_output"},
    )
    graph.add_edge("snapshot_stats", "fetch_comments")
    graph.add_edge("fetch_comments", "detect_language")
    graph.add_edge("detect_language", "sentiment")
    graph.add_edge("sentiment", "theme")
    graph.add_edge("theme", "package_output")
    graph.add_edge("package_output", END)

    return graph.compile()
