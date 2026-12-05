# Phase 10US — Home-Centred Renewable Food Objective

## Status

Design approved by the operator on 2026-12-05. Implementation is a later,
separately authorized phase (10UU). This document changes no runtime behaviour.

## Problem

The two pairs have finished homes and banked water, but no renewable food plan.
Recent audits showed hundreds of drink, gather, and eat actions per day,
emergency food provisions, and no enclosed gardens. Surveying cannot become a
sustainable purpose while the agents must repeatedly interrupt it to avoid
starvation.

## Existing mechanics to reuse, not redesign

- `enclosed_garden` costs 4 wood + 4 fiber_plants.
- `plant_crop` consumes one valid seed: wild_berries, edible_roots, or
  wild_grain.
- A crop matures at age 61 heartbeats.
- `harvest_crop` yields 4 food and clears the garden's crop, allowing replant.
- A small `last_harvest` metadata record on the garden distinguishes food that
  has just been harvested and needs storing from an empty bed awaiting seed;
  it does not alter the crop, yield, or maturity mechanics.
- Existing build, gather, plant, harvest, eat, deposit, movement, home-site,
  nearest-food, and survey code already exists.

Net food creation is therefore 3 food per plot per 61-heartbeat cycle. No yield,
cost, timing, inventory, or physics changes are authorized by this design.

## Standing-goal position

The world-owned homestead sequence becomes:

1. Raise the home's structure rung.
2. Fill the home water store.
3. Establish a home garden and an 8-unit home food reserve.
4. Resume the existing route-aware survey objective.

A new standing goal id, `world-standing-homestead-garden`, is included in the
same normalization and model-update protection as the existing rung, supply,
and survey ids. The runtime supplies truthful state and goal text only. The
model continues to choose every action; there is no autonomous travel, build,
plant, harvest, gather, or deposit executor.

## Garden and reserve measurements

### Garden lookup

Find an `enclosed_garden` on the owned home tile or an adjacent tile. The
existing home-network object-id set is not used because unroofed objects such as
gardens are intentionally excluded from roofed-footprint calculations.

Read the garden's own `crop` record:

- absent/`None` -> empty, ready to plant;
- `kind` + `planted_heartbeat` -> crop kind and age;
- age < 61 -> immature;
- age >= 61 -> mature and ready to harvest.

### Food reserve

Count edible food in public containers on the home tile or an adjacent tile,
using `contents` and any legacy `materials` food holdings without double-counting
the same entry. Food carried by agents does not count as a home reserve.

The initial target is 8 units. It is deliberately small: enough to demonstrate
a real stored harvest without creating a second, larger resource wall.

## Objective state machine

The highest applicable rule determines the goal text.

| State | Goal text must identify |
|---|---|
| No garden | Return to the owned home tile and build `enclosed_garden` (wood 4, fiber_plants 4). |
| Garden empty, no valid seed held | Gather one valid seed first, using current holdings and the existing nearest-food facts. |
| Garden empty, valid seed held | Plant one valid crop in that garden. |
| Crop immature and reserve below 8 | The crop kind, current age, and maturity age 61; remain aware of it and harvest when mature. |
| Crop mature | Harvest it before doing later work. |
| Harvested food not yet stored and reserve below 8 | Deposit food into a container on the home tile or an adjacent tile until the reserve reaches 8. |
| Garden exists and reserve is at least 8, with no mature crop waiting | Resume the existing route-aware survey objective. |

A growing crop does not trap the agent at home when the reserve is already 8 or
higher: surveying is allowed while it grows. A mature crop takes priority over
surveying so it is not abandoned. After a recorded harvest, storing the food in
the agent's pack takes priority over planting the next crop while the reserve is
below 8; otherwise the agent would replant forever without ever banking food.
When the reserve later falls below 8, the garden objective reactivates for
harvest/replant/restock instead of becoming a one-time checkbox.

If no valid seed is known or held, the goal states that fact rather than
inventing a seed location. If the water store is not full, the garden objective
does not replace the existing water-supply objective.

## Safety and truth constraints

- No autonomous agent action or world-state mutation beyond the standing goal
  record itself.
- No fabricated garden, crop, seed, food, route, or home location.
- No crop cost/yield/maturity changes.
- No forced waiting, forced return, or action rejection.
- No guarantee that the model will execute every goal correctly on its first
  attempt; live verification must measure the resulting actions.
- Existing forest/material/survey route behavior and all survival physics remain
  unchanged.

## Tests

New tests use temporary stores only and drive the real standing-goal helper:

1. Water not full -> water objective, never garden.
2. No garden -> build-garden objective with exact cost and home tile.
3. Empty garden without seed -> gather-seed objective.
4. Empty garden with seed -> plant objective.
5. Immature crop -> age and maturity-at-61 objective.
6. Mature crop -> harvest objective, including when reserve is already full.
7. Recorded harvest with food still in the agent's pack and reserve below 8 ->
   deposit/restock objective before replanting; the garden records `last_harvest`.
8. Garden with reserve at least 8 and no mature crop -> existing survey goal.
9. Reserve later falling below 8 -> garden objective reactivates.
10. No known seed -> honest gather-seed text with no invented destination.

Existing standing-goal, survey, cultivation, and full-suite tests must remain
green.

## Live acceptance evidence

After implementation and normal heartbeats, inspect both lanes for:

- an actual enclosed garden and a planted crop;
- a successful harvest at or after age 61;
- a real home food reserve reaching 8 without an operator food provision;
- survey resuming once the reserve is stocked and no mature crop waits;
- no new starvation loop or duplicate-writer regression.

Do not claim success solely from unit tests or goal text.
