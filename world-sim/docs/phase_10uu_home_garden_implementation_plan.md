# Home-Centred Renewable Food Objective Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a world-owned garden/reserve objective between a full home water store and the existing reachable-survey objective, using the cultivation mechanics that already exist.

**Architecture:** Add two read-only measurements—home garden/crop state and an 8-unit home food reserve—then derive one canonical goal from them. The runtime changes only the standing goal record; existing build/gather/plant/harvest/deposit actions remain model-chosen. No crop physics, autonomous action, or new resource is introduced.

**Tech Stack:** Python 3.13, pytest, existing `FirstPairRuntime` standing-goal helpers and temporary persistence stores.

---

### Task 1: Measure the home garden and food reserve

**Files:**
- Modify: `world-sim/backend/world/first_pair_runtime.py` near `_home_water_state_for`
- Test: `world-sim/tests/test_standing_homestead_goal.py`

- [ ] **Step 1: Write the failing measurement tests**

Add a garden fixture helper and these tests:

```python
def _garden(rt, tile=HERE, oid="garden-1", crop=None):
    rt._world_state.public_objects[oid] = {
        "object_id": oid, "object_type": "enclosed_garden", "tile_id": tile,
        "materials": {"wood": 4, "fiber_plants": 4}, "contents": {}, "crop": crop,
    }


def test_home_garden_state_reads_crop_age_and_home_food_reserve(tmp_path):
    rt = _runtime(tmp_path)
    _garden(rt, crop={"kind": "wild_berries", "planted_heartbeat": 40})
    rt._world_state.public_objects["store-1"] = {
        "object_id": "store-1", "object_type": "storage", "tile_id": HERE,
        "contents": {"wild_berries": 5, "fresh_water": 20},
    }
    state = rt._home_garden_state_for(HERE, 100)
    assert state["garden"]["object_id"] == "garden-1"
    assert state["crop_kind"] == "wild_berries"
    assert state["age"] == 60
    assert state["mature"] is False
    assert state["reserve"] == 5


def test_home_garden_state_uses_contents_before_legacy_materials(tmp_path):
    rt = _runtime(tmp_path)
    _garden(rt)
    rt._world_state.public_objects["store-1"] = {
        "object_id": "store-1", "object_type": "storage", "tile_id": HERE,
        "contents": {"edible_roots": 4}, "materials": {"edible_roots": 99},
    }
    assert rt._home_garden_state_for(HERE, 100)["reserve"] == 4
```

Run:

```bash
python -m pytest tests/test_standing_homestead_goal.py -k "home_garden_state" -q --basetemp="S:\KILO-CLEAN-SOURCE\profile\local\Temp\opencode\pytest-garden-state-red"
```

Expected: FAIL with `AttributeError` because `_home_garden_state_for` does not exist.

- [ ] **Step 2: Implement the minimal measurement**

Add this read-only helper to `FirstPairRuntime`:

```python
_HOME_FOOD_KINDS = frozenset(survival.EAT_SATISFACTION)
_GARDEN_SEED_KINDS = ("wild_berries", "edible_roots", "wild_grain")


def _home_garden_state_for(
    self, agent_ref: str, tile_id: str, heartbeat_number: int
) -> dict:
    """Garden/crop state and edible food stored on or beside the home tile."""
    home_xy = self._tile_xy(str(tile_id or ""))
    if home_xy is None:
        return {}
    continent = self._tile_continent(str(tile_id or ""))
    garden = None
    reserve = 0
    for oid, rec in (self._world_state.public_objects or {}).items():
        if not isinstance(rec, dict) or self._tile_continent(rec.get("tile_id", "")) != continent:
            continue
        xy = self._tile_xy(rec.get("tile_id", ""))
        if xy is None or max(abs(xy[0] - home_xy[0]), abs(xy[1] - home_xy[1])) > 1:
            continue
        if garden is None and "garden" in str(rec.get("object_type", "")).lower():
            garden = rec
        contents = rec.get("contents")
        stock = contents if isinstance(contents, dict) else rec.get("materials", {})
        if isinstance(stock, dict):
            reserve += sum(
                int(stock.get(kind, 0) or 0)
                for kind in self._HOME_FOOD_KINDS
                if isinstance(stock.get(kind, 0), int) and stock.get(kind, 0) > 0
            )
    crop = (garden or {}).get("crop") or {}
    planted = int(crop.get("planted_heartbeat", heartbeat_number) or 0)
    age = int(heartbeat_number - planted)
    inventory = self._get_agent_inventory(agent_ref)
    return {
        "home_tile": str(tile_id),
        "garden": garden,
        "crop_kind": str(crop.get("kind") or ""),
        "age": age,
        "mature": bool(crop) and age >= 61,
        "reserve": reserve,
        "seeds": [
            kind for kind in self._GARDEN_SEED_KINDS
            if int(inventory.get(kind, 0) or 0) > 0
        ],
        "food_held": sum(
            int(inventory.get(kind, 0) or 0) for kind in self._HOME_FOOD_KINDS
        ),
        "last_harvest": (garden or {}).get("last_harvest") or {},
    }
```

Add `last_harvest` to `_execute_harvest_crop` before clearing `crop`:

```python
obj["last_harvest"] = {"kind": crop_kind, "heartbeat": heartbeat_number}
obj["crop"] = None
```

This is metadata only; crop cost, yield, and maturity do not change. Assert it in the existing cultivation lifecycle test.

- [ ] **Step 3: Run the measurement tests**

Run the Step 1 command again. Expected: both tests PASS. Add one assertion that an adjacent garden is accepted and a garden two tiles away is ignored.

- [ ] **Step 4: Commit the measurement separately**

```bash
git add -- world-sim/backend/world/first_pair_runtime.py world-sim/tests/test_standing_homestead_goal.py
git commit -m "feat(world): measure home garden and food reserve"
```

### Task 2: Derive the standing garden objective

**Files:**
- Modify: `world-sim/backend/world/first_pair_runtime.py:2387-2405, 2603-2644`
- Test: `world-sim/tests/test_standing_homestead_goal.py`

- [ ] **Step 1: Write the failing goal tests**

Add these cases to the standing-goal suite. Use `_topped_and_full(rt)` for water security and `_garden` for garden state:

```python
def test_full_water_without_garden_asks_for_a_home_garden(tmp_path):
    rt = _runtime(tmp_path)
    rt._get_data_root = lambda: _fake_world(tmp_path)
    _topped_and_full(rt)
    made = rt._ensure_standing_homestead_goal("east_adam", 100)
    assert made.goal_id == "world-standing-homestead-garden"
    assert "enclosed_garden" in made.description
    assert "wood 4" in made.description and "fiber_plants 4" in made.description


def test_empty_garden_without_seed_asks_for_seed_first(tmp_path):
    rt = _runtime(tmp_path)
    rt._get_data_root = lambda: _fake_world(tmp_path)
    _topped_and_full(rt)
    _garden(rt)
    made = rt._ensure_standing_homestead_goal("east_adam", 100)
    assert "gather one valid seed" in made.description.lower()


def test_immature_crop_names_age_and_maturity(tmp_path):
    rt = _runtime(tmp_path)
    rt._get_data_root = lambda: _fake_world(tmp_path)
    _topped_and_full(rt)
    _garden(rt, crop={"kind": "wild_berries", "planted_heartbeat": 40})
    made = rt._ensure_standing_homestead_goal("east_adam", 100)
    assert "age 60" in made.description
    assert "matures at 61" in made.description


def test_mature_crop_takes_priority_over_survey(tmp_path):
    rt = _runtime(tmp_path)
    rt._get_data_root = lambda: _fake_world(tmp_path)
    _topped_and_full(rt)
    _garden(rt, crop={"kind": "wild_berries", "planted_heartbeat": 20})
    _known(rt, "east_adam", {HERE: {"observed_resources": []}})
    made = rt._ensure_standing_homestead_goal("east_adam", 100)
    assert "harvest" in made.description.lower()
    assert made.goal_id == "world-standing-homestead-garden"
```

Also add: valid seed held -> plant; recorded `last_harvest` with food still in the agent's pack and reserve below 8 -> deposit/restock BEFORE replanting; reserve at least 8 with no mature crop -> existing survey; reserve later below 8 -> garden reactivates; no known seed -> no invented tile.

Run the new tests. Expected: FAIL because the current code selects survey or supply, never `world-standing-homestead-garden`.

- [ ] **Step 2: Implement canonical goal selection**

Add `_STANDING_GARDEN_PREFIX = "world-standing-homestead-garden"` to `_is_standing_goal` and derive the first applicable branch after `filled` is true and before `_survey_target_for`:

```python
garden_state = self._home_garden_state_for(agent_ref, str(home_tile), heartbeat_number)
garden = garden_state.get("garden")
if garden is None:
    goal_id = self._STANDING_GARDEN_PREFIX
    canonical = (
        f"Establish a renewable food supply at {home_tile}: build enclosed_garden "
        "with wood 4 and fiber_plants 4, then plant and harvest crops."
    )
elif garden_state["mature"]:
    goal_id = self._STANDING_GARDEN_PREFIX
    canonical = f"Harvest the mature {garden_state['crop_kind']} in {garden['object_id']} at {garden['tile_id']}."
elif garden_state["reserve"] < 8 and garden_state["last_harvest"] and garden_state["food_held"] > 0:
    goal_id = self._STANDING_GARDEN_PREFIX
    canonical = "Deposit harvested food into a container on the home tile or an adjacent tile until the home reserve holds 8 units, then replant."
elif garden_state["reserve"] < 8 and not garden_state.get("crop_kind"):
    if not garden_state["seeds"]:
        goal_id = self._STANDING_GARDEN_PREFIX
        canonical = "Gather one valid seed first: wild_berries, edible_roots, or wild_grain; then plant it in the home garden."
    else:
        goal_id = self._STANDING_GARDEN_PREFIX
        canonical = f"Plant one {garden_state['seeds'][0]} seed in {garden['object_id']} at {garden['tile_id']}."
elif garden_state["reserve"] < 8 and garden_state.get("crop_kind"):
    goal_id = self._STANDING_GARDEN_PREFIX
    canonical = f"The home garden's {garden_state['crop_kind']} is age {garden_state['age']} and matures at 61 heartbeats; harvest it then and store food at home."
elif garden_state["reserve"] < 8:
    goal_id = self._STANDING_GARDEN_PREFIX
    canonical = "Deposit harvested food into a container on the home tile or an adjacent tile until the home reserve holds 8 units."
```

Only call `_survey_target_for` when the garden exists, reserve is at least 8, and no mature crop waits. Keep the existing supply fallback when there is no survey target. Do not autonomously build, gather, plant, harvest, or deposit anything.

- [ ] **Step 3: Run the complete standing-goal and cultivation suites**

```bash
python -m pytest tests/test_standing_homestead_goal.py tests/test_cultivation.py tests/test_rung_floor_refusal.py -q --basetemp="S:\KILO-CLEAN-SOURCE\profile\local\Temp\opencode\pytest-garden-goal"
```

Expected: all PASS, including reactivation and model-update protection for the new prefix.

- [ ] **Step 4: Commit the goal logic separately**

```bash
git add -- world-sim/backend/world/first_pair_runtime.py world-sim/tests/test_standing_homestead_goal.py
git commit -m "feat(world): establish home garden before frontier survey"
```

### Task 3: Full verification and phase metadata

**Files:**
- Modify: `world-sim/docs/phase_index.md`
- No production-code changes beyond Tasks 1–2

- [ ] **Step 1: Run the repository full suite**

```bash
python "S:\KILO-CLEAN-SOURCE\profile\local\Temp\opencode\run_suite_without_untracked_cinema.py"
```

Expected: zero failures. Record the actual pass count; do not claim the unfiltered suite is green while the unrelated untracked cinema fixture errors remain.

- [ ] **Step 2: Check line endings and diff hygiene**

```bash
git diff --check
```

Expected: no output. Count CR bytes in all changed files: CRLF=0. Preserve every unrelated untracked cinema/viewer artifact.

- [ ] **Step 3: Record phase 10UU and commit it**

Add a row describing the measured goal state machine, exact garden/reserve rules, tests, and real pass count. Mark it `Done` with the implementation commit hash, then add `10UV` metadata sync with `(this commit)` and a final hash-correction commit after pushing the sync commit. Stage named paths only; never `git add -A` or `git add .`.

### Task 4: Live acceptance, not just goal text

**Files:**
- Read-only: `world-sim/.runtime/first-pair*/world_state.json`, `heartbeat.json`, `inventory.json`, `goals.json`

- [ ] **Step 1: Measure real actions after normal heartbeats**

Check for an actual enclosed garden, planted crop, harvest at age 61 or later, and a home reserve reaching 8 without operator food provisioning. Confirm the survey objective returns after the reserve is stocked and no mature crop waits.

- [ ] **Step 2: Check for regressions**

Verify no new duplicate writer, no new starvation loop, no fabricated seed destination, and no increase in agent-heartbeat survival-only action share. If the model ignores the goal, report that as behaviour still unproven rather than claiming the feature works.

- [ ] **Step 3: Report the evidence**

Report actual garden/crop/harvest/reserve heartbeats and current agent vitality. If acceptance has not happened yet, leave the behavioural watch item open and say exactly which step is still missing.
