"""
LangGraph state schema. Plain TypedDict, sync nodes only — matches
the design constraint that async LangGraph nodes are not used.
"""

from typing import TypedDict


class PipelineState(TypedDict, total=False):
    run_id: str
    location: str
    platform: str
    discovery_queries: list[str]
    relevance_terms: list[str]
    staleness_days: int
    categories: list[str]
    channels: list[dict]
    new_entities: list[dict]
    entity_platform_ids: list[str]     # bare video IDs, for snapshot/comments stages
    language_composition: dict
    errors: list[str]
