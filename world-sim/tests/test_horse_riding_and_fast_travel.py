"""Phase 10VE: Tamed horse riding & real 2-step fast travel (roads + mounts).

Fixes two coupled gaps in world travel:
1. `_execute_move` only checked 1-step adjacency even though `available_moves`
   offered 2-step tiles from road objects, blocking every 2-step road move.
2. Taming a horse (`offer_food` to trust 70) previously granted no physical
   benefit: the horse stayed anchored at its taming spot and never traveled
   with the agent or sped up movement.

Now standing on a road OR within 1 tile of a tamed horse unlocks 2-step
movement across valid travel edges (never while collapsed), and a tamed horse
rides alongside the agent to the new tile.
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

WORLD_SIM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORLD_SIM))

from backend.world import fauna  # noqa: E402
from backend.world.first_pair_cognition_interface import AgentContext  # noqa: E402
from backend.world.first_pair_cognition_model import build_system_prompt  # noqa: E402
from backend.world.first_pair_persistence import FirstPairPersistenceStore  # noqa: E402
from backend.world.first_pair_runtime import FirstPairRuntime  # noqa: E402

ADAM_ID = "genesis_10ct_first_pair_east_adam"
T0 = "cont_a_gen_0_0"
T1 = "cont_a_gen_1_0"
T2 = "cont_a_gen_2_0"


def _chain_runtime(tmp_path: Path) -> FirstPairRuntime:
    rt = FirstPairRuntime(
        heartbeat_limit=1,
        store=FirstPairPersistenceStore(tmp_path / "store"),
    )
    rt._load_or_initialize()
    rt._world_state.tile_occupancy["east_adam"] = T0
    rt._world_state.tile_occupancy["east_eve"] = T0
    rt._world_state.tick = 300
    rt._vitals_for("east_adam")
    # Wire a clean 3-tile linear graph T0 <-> T1 <-> T2
    adj = {T0: [T1], T1: [T0, T2], T2: [T1]}
    rt._get_effective_allowed_tiles = lambda: [T0, T1, T2]
    rt._get_effective_adjacency = lambda pos: list(adj.get(pos, []))
    rt._movement_grant_active = lambda: True
    return rt


def test_road_two_step_move_succeeds_in_execute_move(tmp_path):
    rt = _chain_runtime(tmp_path)
    rt._world_state.public_objects["road-1"] = {
        "object_id": "road-1",
        "object_type": "stone_road",
        "tile_id": T0,
    }
    res = rt._execute_action(
        "east_adam",
        {"action_type": "move", "target_tile": T2, "reason": "stride along road"},
        301,
    )
    assert res["status"] == "success", res
    assert res["to"] == T2
    assert res.get("two_step") is True
    assert rt._world_state.tile_occupancy["east_adam"] == T2


def test_tamed_horse_unlocks_two_step_travel_and_travels_with_rider(tmp_path):
    rt = _chain_runtime(tmp_path)
    rt._world_state.fauna = [
        {"id": "horse-1", "kind": "horse", "tile": [0, 0], "anchor_tile": [0, 0], "hp": 5, "trust": 70, "tamed": True}
    ]
    assert rt._tamed_horse_near(T0) is not None
    res = rt._execute_action(
        "east_adam",
        {"action_type": "move", "target_tile": T2, "reason": "ride east"},
        301,
    )
    assert res["status"] == "success", res
    assert res["to"] == T2
    assert res.get("mounted") == "horse-1"
    assert res.get("two_step") is True
    assert rt._world_state.tile_occupancy["east_adam"] == T2
    horse = rt._world_state.fauna[0]
    assert horse["tile"] == [2, 0]
    assert horse["anchor_tile"] == [2, 0]


def test_untamed_horse_does_not_grant_two_step_move(tmp_path):
    rt = _chain_runtime(tmp_path)
    rt._world_state.fauna = [
        {"id": "horse-wild", "kind": "horse", "tile": [0, 0], "anchor_tile": None, "hp": 5, "trust": 30, "tamed": False}
    ]
    assert rt._tamed_horse_near(T0) is None
    res = rt._execute_action(
        "east_adam",
        {"action_type": "move", "target_tile": T2, "reason": "try riding wild horse"},
        301,
    )
    assert res["status"] == "blocked", res
    assert rt._world_state.tile_occupancy["east_adam"] == T0


def test_collapsed_agent_cannot_ride_two_steps(tmp_path):
    rt = _chain_runtime(tmp_path)
    rt._vitals_for("east_adam")["downed"] = True
    rt._world_state.fauna = [
        {"id": "horse-1", "kind": "horse", "tile": [0, 0], "anchor_tile": [0, 0], "hp": 5, "trust": 70, "tamed": True}
    ]
    res = rt._execute_action(
        "east_adam",
        {"action_type": "move", "target_tile": T2, "reason": "crawl far"},
        301,
    )
    assert res["status"] == "blocked", res
    # 1-step crawl still works
    res1 = rt._execute_action(
        "east_adam",
        {"action_type": "move", "target_tile": T1, "reason": "crawl adjacent"},
        301,
    )
    assert res1["status"] == "success", res1


def test_tamed_horse_stays_beside_adjacent_rider_on_fauna_step():
    horse = {"id": "horse-1", "kind": "horse", "tile": [5, 5], "anchor_tile": [5, 5], "hp": 5, "trust": 70, "tamed": True}
    moved = fauna.move_fauna(
        [horse],
        agent_xys=[(5, 5)],
        fire_xys=[],
        sheltered_tiles=set(),
        weather="clear",
        temperature=65.0,
        is_night=False,
        rng=random.Random(42),
    )
    assert moved[0]["tile"] == [5, 5]


def test_prompt_discloses_tamed_horse_riding_capability():
    ctx = AgentContext(
        agent_id=ADAM_ID,
        canonical_name="Adam",
        canonical_ref="east_adam",
        heartbeat_number=301,
        position=T0,
        observation={
            "tile_id": T0,
            "visible_tiles": [T0, T1],
            "objects_here": [],
            "fauna": {
                "nearby": [
                    {"id": "horse-1", "kind": "horse", "distance": 1, "tamed": True, "trust": 70, "tile": [1, 0]}
                ],
                "horizon": [],
            },
        },
        memory=[],
        goals=[],
        unanswered_questions=[],
        world_public_objects={},
        habitat_allowed_tiles=[T0, T1, T2],
        habitat_movement_allowed=True,
        previous_action=None,
        timestamp_utc="2026-12-22T15:00:00+00:00",
    )
    prompt = build_system_prompt(ctx)
    assert "tamed horse" in prompt.lower()
    assert "travels with you and lets you move up to two edges per heartbeat" in prompt
