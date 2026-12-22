"""Phase 10VC: Direct partner hand-off (`give` action).

Standing partners previously had no direct way to hand each other tools,
timber, water, or food: live audits (Dec 22) showed `east_eve` carrying 1,708
stone_axes and 5,961 fresh_water while `east_adam` held 0 axes, and `west_eve`
holding 3,004 fresh_water while `west_adam` failed `drink` five times with 0
water.

`give` lets an agent hand items from their own belongings directly to their
partner on the same or an adjacent tile, preserving food spoilage age and tool
durability so hand-offs cannot be exploited to refresh either.
"""
from __future__ import annotations

import sys
from pathlib import Path

WORLD_SIM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORLD_SIM))

from backend.world import survival  # noqa: E402
from backend.world.first_pair_cognition_interface import AgentContext  # noqa: E402
from backend.world.first_pair_cognition_model import (  # noqa: E402
    _VALID_ACTIONS,
    build_system_prompt,
    validate_action_exact,
)
from backend.world.first_pair_persistence import (  # noqa: E402
    FirstPairPersistenceStore,
    add_to_inventory,
    load_inventory,
)
from backend.world.first_pair_runtime import FirstPairRuntime  # noqa: E402

ADAM_ID = "genesis_10ct_first_pair_east_adam"
TILE_A = "cont_a_gen_10_10"
TILE_ADJ = "cont_a_gen_11_10"
TILE_FAR = "cont_a_gen_15_10"


def _runtime(tmp_path: Path, adam_tile: str = TILE_A, eve_tile: str = TILE_A) -> FirstPairRuntime:
    rt = FirstPairRuntime(
        heartbeat_limit=1,
        store=FirstPairPersistenceStore(tmp_path / "store"),
    )
    rt._load_or_initialize()
    rt._world_state.tile_occupancy["east_adam"] = adam_tile
    rt._world_state.tile_occupancy["east_eve"] = eve_tile
    rt._world_state.tick = 200
    rt._vitals_for("east_adam")
    rt._vitals_for("east_eve")
    return rt


def test_give_schema_validation_accepts_materials_and_shorthand():
    assert "give" in _VALID_ACTIONS
    assert validate_action_exact(
        {"action_type": "give", "materials": {"stone_axe": 1, "fresh_water": 5}, "reason": "share gear"},
        ADAM_ID,
    ) == []
    assert validate_action_exact(
        {"action_type": "give", "resource_kind": "timber", "amount": 3, "reason": "for cabin"},
        ADAM_ID,
    ) == []
    # Reject empty or non-positive quantities
    assert validate_action_exact({"action_type": "give", "reason": "nothing"}, ADAM_ID)
    assert validate_action_exact(
        {"action_type": "give", "materials": {"timber": 0}, "reason": "zero"},
        ADAM_ID,
    )
    assert validate_action_exact(
        {"action_type": "give", "resource_kind": "timber", "amount": -2, "reason": "neg"},
        ADAM_ID,
    )


def test_give_transfers_items_on_same_and_adjacent_tile(tmp_path):
    rt = _runtime(tmp_path, adam_tile=TILE_A, eve_tile=TILE_ADJ)
    add_to_inventory(rt._store, "east_eve", "fresh_water", 10)
    add_to_inventory(rt._store, "east_eve", "timber", 4)

    res = rt._execute_action(
        "east_eve",
        {
            "action_type": "give",
            "materials": {"fresh_water": 6, "timber": 2},
            "reason": "equip adam for journey",
        },
        201,
    )
    assert res["status"] == "success", res
    assert res["recipient"] == "east_adam"
    assert res["transferred"] == {"fresh_water": 6, "timber": 2}
    inv = load_inventory(rt._store)
    assert inv["east_eve"]["fresh_water"] == 4
    assert inv["east_eve"]["timber"] == 2
    assert inv["east_adam"]["fresh_water"] == 6
    assert inv["east_adam"]["timber"] == 2


def test_give_rejects_when_partner_is_out_of_reach_and_names_location(tmp_path):
    rt = _runtime(tmp_path, adam_tile=TILE_A, eve_tile=TILE_FAR)
    add_to_inventory(rt._store, "east_adam", "timber", 5)

    res = rt._execute_action(
        "east_adam",
        {"action_type": "give", "resource_kind": "timber", "amount": 2, "reason": "deliver"},
        201,
    )
    assert res["status"] == "rejected", res
    assert TILE_FAR in res["reason"]
    assert "5" in res["reason"]
    assert load_inventory(rt._store)["east_adam"]["timber"] == 5


def test_give_rejects_atomically_when_sender_lacks_any_item(tmp_path):
    rt = _runtime(tmp_path, adam_tile=TILE_A, eve_tile=TILE_A)
    add_to_inventory(rt._store, "east_adam", "timber", 3)
    add_to_inventory(rt._store, "east_adam", "stone", 1)

    res = rt._execute_action(
        "east_adam",
        {"action_type": "give", "materials": {"timber": 2, "stone": 5}, "reason": "too much stone"},
        201,
    )
    assert res["status"] == "rejected", res
    inv = load_inventory(rt._store)
    assert inv["east_adam"]["timber"] == 3
    assert inv["east_adam"]["stone"] == 1
    assert inv.get("east_eve", {}).get("timber", 0) == 0


def test_give_preserves_food_spoilage_age_without_resetting_freshness(tmp_path):
    rt = _runtime(tmp_path, adam_tile=TILE_A, eve_tile=TILE_A)
    add_to_inventory(rt._store, "east_adam", "edible_roots", 4)
    rt._world_state.food_freshness["east_adam"] = {
        "edible_roots": [{"born_hb": 150, "quantity": 4}]
    }

    res = rt._execute_action(
        "east_adam",
        {"action_type": "give", "resource_kind": "edible_roots", "amount": 2, "reason": "share roots"},
        201,
    )
    assert res["status"] == "success", res
    eve_lots = rt._world_state.food_freshness["east_eve"]["edible_roots"]
    assert eve_lots == [{"born_hb": 150, "quantity": 2}], eve_lots
    # Must still spoil based on original born_hb=150, not transfer tick=201
    spoil_tick = 150 + survival.SPOILAGE_LIFETIME_HB["edible_roots"]
    rt._age_and_spoil_world_food(spoil_tick)
    assert load_inventory(rt._store)["east_eve"]["edible_roots"] == 0


def test_give_preserves_tool_condition_without_repairing_worn_tools(tmp_path):
    rt = _runtime(tmp_path, adam_tile=TILE_A, eve_tile=TILE_A)
    add_to_inventory(rt._store, "east_eve", "stone_axe", 2)
    rt._world_state.tool_condition["east_eve"] = {"stone_axe": [5, 19]}

    res = rt._execute_action(
        "east_eve",
        {"action_type": "give", "resource_kind": "stone_axe", "amount": 1, "reason": "share axe"},
        201,
    )
    assert res["status"] == "success", res
    # Best tool (19 uses) transfers with exact remaining uses; 5-use tool stays
    assert rt._world_state.tool_condition["east_adam"]["stone_axe"] == [19]
    assert rt._world_state.tool_condition["east_eve"]["stone_axe"] == [5]


def test_prompt_discloses_within_reach_for_give_when_partner_is_adjacent():
    ctx = AgentContext(
        agent_id=ADAM_ID,
        canonical_name="Adam",
        canonical_ref="east_adam",
        heartbeat_number=201,
        position=TILE_A,
        observation={},
        memory=[],
        goals=[],
        unanswered_questions=[],
        world_public_objects={},
        habitat_allowed_tiles=[TILE_A, TILE_ADJ],
        habitat_movement_allowed=True,
        previous_action=None,
        timestamp_utc="2026-12-22T12:00:00+00:00",
        partner_state={
            "tile_id": TILE_ADJ,
            "distance": 1,
            "downed": False,
            "vitality": 100.0,
            "thirst": 10.0,
            "hunger": 20.0,
            "state": "well",
        },
    )
    prompt = build_system_prompt(ctx)
    assert "- give:" in prompt
    assert "within reach for give" in prompt
