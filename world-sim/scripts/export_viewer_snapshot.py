"""Export read-only viewer snapshots of ALL living pairs (east + west).

Reads each pair's canonical store (.runtime/first-pair*) and the true map
(data/world/true_map.json) and writes a single self-contained JS data file
that the static viewer (world-sim/viewer/index.html) loads via <script src>.

READ-ONLY: never writes to canonical state. Output is regenerable:
world-sim/viewer/viewer_data.js
world-sim/viewer/world_base.png  (full 200x200 true map, 1px/tile — the
viewer draws it dim as the unexplored world's ghost)

Usage:
    python world-sim/scripts/export_viewer_snapshot.py
    python world-sim/scripts/export_viewer_snapshot.py --slim --out PATH
        --slim: only tiles any agent has touched/known (web payload; the
        full 80k-tile map is never served to a browser — except as the
        pre-rendered backdrop PNG, which is ~40KB)
"""

from __future__ import annotations

import argparse
import gc
import json
import struct
import sys
import zlib
from pathlib import Path

WORLD_SIM = Path(__file__).resolve().parent.parent
if str(WORLD_SIM) not in sys.path:
    sys.path.insert(0, str(WORLD_SIM))

from backend.world.first_pair_persistence import read_heartbeat_records  # noqa: E402

RUNTIME_ROOT = WORLD_SIM / ".runtime"
VIEWER_DIR = WORLD_SIM / "viewer"
OUT_FILE = VIEWER_DIR / "viewer_data.js"
BASE_PNG = VIEWER_DIR / "world_base.png"

PAIRS = [
    ("east", RUNTIME_ROOT / "first-pair"),
    ("west", RUNTIME_ROOT / "first-pair-west"),
]


# --------------------------------------------------------------------------
# full-world backdrop PNG
#
# The explored snapshot only carries tiles civilization has touched, which
# renders as sparse dots on void. The full 200x200 true map exists, so we
# render it once, server-side, at 1px/tile into a tiny PNG. The viewer draws
# it dim — the unexplored world has presence, and the lit explored regions
# sit on top of their own ghost.
# --------------------------------------------------------------------------

# same palette the viewer uses (keep in sync with index.html BIOME table)
_PY_BIOME = {
    "deep_ravine": (22, 17, 32),
    "deep_lake": (16, 52, 88),
    "warm_coast": (196, 164, 106),
    "temperate_valley": (64, 118, 66),
    "temperate_hills": (104, 120, 66),
    "highland": (124, 116, 102),
    "temperate_forest": (42, 94, 52),
    "dense_woodland": (26, 72, 40),
    "dark_thicket": (20, 52, 42),
    "coastal_forest": (40, 90, 60),
    "coastal_cliffs": (118, 118, 128),
    "open_sea": (10, 34, 62),
}
_PY_TERRAIN_FALLBACK = {
    "forest": (42, 94, 52), "grassland": (64, 118, 66), "hill": (104, 120, 66),
    "mountain": (124, 116, 102), "desert": (200, 170, 100), "snow": (205, 214, 222),
    "coast": (196, 164, 106), "river": (34, 96, 148), "swamp": (58, 92, 56),
    "tundra": (150, 158, 166), "ocean": (10, 34, 62),
}


def _backdrop_color(tile: dict) -> tuple[int, int, int]:
    e = tile.get("elevation")
    if e is None:
        e = 0.5
    if tile.get("water"):
        b = (46, 128, 182) if tile["water"].get("drinkable") else (40, 82, 122)
        k = 0.75 + e * 0.5
        return (int(b[0] * k), int(b[1] * k), int(b[2] * k))
    b = _PY_BIOME.get(tile.get("biome") or "") or _PY_TERRAIN_FALLBACK.get(
        tile.get("terrain") or "", (40, 48, 62))
    k = 0.72 + e * 0.56
    r, g, bl = b[0] * k, b[1] * k, b[2] * k
    snow_line = 0.78 if tile.get("biome") == "highland" or tile.get("terrain") == "mountain" else 0.93
    if e > snow_line:
        m = min(1.0, (e - snow_line) / (1 - snow_line))
        r += (210 - r) * m
        g += (218 - g) * m
        bl += (226 - bl) * m
    return (int(r), int(g), int(bl))


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def write_world_backdrop(true_map: dict, out_path: Path) -> dict | None:
    """Render the FULL true map to a 1px/tile PNG. Returns world_size info."""
    tiles = true_map.get("tiles") or []
    if not tiles:
        return None
    xs = [t["coordinates"]["x"] for t in tiles if t.get("coordinates")]
    ys = [t["coordinates"]["y"] for t in tiles if t.get("coordinates")]
    if not xs:
        return None
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    w, h = max_x - min_x + 1, max_y - min_y + 1

    rows: list[bytes] = []
    empty = bytes((6, 9, 15, 255))
    grid: dict[tuple[int, int], bytes] = {}
    for t in tiles:
        c = t.get("coordinates")
        if not c:
            continue
        r, g, b = _backdrop_color(t)
        grid[(c["x"], c["y"])] = bytes((r, g, b, 255))
    for gy in range(min_y, max_y + 1):
        row = bytearray()
        for gx in range(min_x, max_x + 1):
            row += grid.get((gx, gy), empty)
        rows.append(bytes(row))

    raw = b"".join(b"\x00" + row for row in rows)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n"
           + _png_chunk(b"IHDR", ihdr)
           + _png_chunk(b"IDAT", zlib.compress(raw, 9))
           + _png_chunk(b"IEND", b""))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(png)
    return {
        "min_x": min_x, "min_y": min_y, "max_x": max_x, "max_y": max_y,
        "width": w, "height": h,
        "png_bytes": len(png),
    }


def read_json(path: Path):
    import time as _time
    for attempt in range(4):
        try:
            with open(path, "rb") as f:
                return json.load(f)
        except (PermissionError, json.JSONDecodeError):
            if attempt == 3:
                raise
            _time.sleep(0.05 * (2 ** attempt))


def _project_slim_heartbeat(rec: dict) -> dict:
    """Keep only the fields the viewer snapshot uses, dropping heavy observation blobs."""
    return {
        "heartbeat_number": rec.get("heartbeat_number"),
        "timestamp_utc": rec.get("timestamp_utc", ""),
        "action_taken": rec.get("action_taken"),
        "action_outcomes": rec.get("action_outcomes"),
        "world_mutations": rec.get("world_mutations"),
    }


def _read_slim_heartbeat_records(store: Path) -> list[dict]:
    """Stream heartbeat_ledger.jsonl + heartbeat.json without holding full observations in RAM."""
    by_number: dict = {}
    order: list = []
    ledger = store / "heartbeat_ledger.jsonl"
    if ledger.is_file():
        with open(ledger, "r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                key = rec.get("heartbeat_number")
                if key not in by_number:
                    order.append(key)
                by_number[key] = _project_slim_heartbeat(rec)
    hb_path = store / "heartbeat.json"
    if hb_path.is_file():
        try:
            data = read_json(hb_path)
            if isinstance(data, dict) and isinstance(data.get("data"), list):
                for rec in data["data"]:
                    if not isinstance(rec, dict):
                        continue
                    key = rec.get("heartbeat_number")
                    if key in by_number:
                        continue
                    by_number[key] = _project_slim_heartbeat(rec)
                    order.append(key)
        except Exception:
            pass
    out = [by_number[k] for k in order if k in by_number]
    out.sort(key=lambda r: r.get("heartbeat_number") or 0)
    return out


def reconstruct_positions(heartbeats: list[dict], start_tiles: dict,
                          id_map: dict | None = None) -> dict:
    positions = dict(start_tiles)
    timeline: dict[int, dict[str, str]] = {}
    for hb in heartbeats:
        actions = hb.get("action_taken") or {}
        outcomes = hb.get("action_outcomes") or {}
        mutations = hb.get("world_mutations") or []
        if isinstance(actions, dict):
            for agent_id, action in actions.items():
                if agent_id not in positions or not isinstance(action, dict):
                    continue
                if action.get("action_type") == "move" and action.get("target_tile"):
                    target = action["target_tile"]
                    # 1. Authoritative check: action_outcomes
                    outcome = outcomes.get(agent_id) if isinstance(outcomes, dict) else None
                    if isinstance(outcome, dict) and outcome:
                        status = outcome.get("status")
                        if status == "rejected" or outcome.get("success") is False:
                            continue  # move explicitly rejected, do not advance
                        elif status == "success" or outcome.get("success") is True:
                            positions[agent_id] = outcome.get("to") or target
                            continue

                    # 2. Authoritative check: world_mutations
                    moved_in_mutations = False
                    for m in mutations:
                        if not isinstance(m, dict):
                            continue
                        if m.get("action_type") == "move":
                            acting_id = m.get("acting_agent_id")
                            matched = (
                                acting_id == agent_id
                                or (id_map and id_map.get(acting_id) == agent_id)
                                or (id_map and id_map.get(agent_id) == acting_id)
                                or (m.get("input", {}).get("target_tile") == target and (
                                    acting_id is None or acting_id == agent_id or
                                    any(part in str(acting_id) for part in agent_id.split("_"))
                                ))
                            )
                            if matched:
                                m_outcome = m.get("outcome") or {}
                                m_status = m_outcome.get("status")
                                if m_status == "success" or m_outcome.get("to"):
                                    positions[agent_id] = m_outcome.get("to") or target
                                    moved_in_mutations = True
                                    break
                                elif m_status == "rejected":
                                    moved_in_mutations = True
                                    break
                    if moved_in_mutations:
                        continue

                    # 3. Missing outcome evidence: Never silently assume an unverified
                    # move attempt succeeded. Position remains unchanged.

        timeline[int(hb.get("heartbeat_number", 0))] = dict(positions)
    return {str(k): v for k, v in timeline.items()}


def build_chronicle(heartbeats: list[dict], name_by_hash: dict,
                    limit: int = 24) -> list[dict]:
    """Notable events, newest last: builds, meals, questions, collapses.

    The show's script. Moves and gathers are noise; what an agent MADE,
    what it ATE, what it ASKED, and when a body failed are the beats a
    watcher actually follows.
    """
    events: list[dict] = []
    for rec in heartbeats[-120:]:
        hb = rec.get("heartbeat_number")
        acts = rec.get("action_taken") or {}
        outcomes = rec.get("action_outcomes") or {}
        if not isinstance(acts, dict):
            continue
        for who, action in acts.items():
            if not isinstance(action, dict):
                continue
            name = name_by_hash.get(who, who)
            at = action.get("action_type")
            outcome = outcomes.get(who) if isinstance(outcomes, dict) else {}
            outcome = outcome if isinstance(outcome, dict) else {}

            # Priority 1: Check for rejected collapse events BEFORE action-type filtering
            if outcome.get("status") == "rejected" and "collapse" in str(
                    outcome.get("reason", "")).lower():
                events.append({"hb": hb, "kind": "collapse",
                               "who": name,
                               "text": "collapsed"})
                continue

            # Priority 2: Notable actions
            if at in ("build", "create_public_object"):
                if outcome.get("status") != "rejected":
                    events.append({"hb": hb, "kind": "build",
                                   "who": name,
                                   "text": f"built a {action.get('object_type', 'thing')}"})
            elif at == "hew_timber":
                if outcome.get("status") == "success":
                    yield_amt = outcome.get("timber_yield", 1)
                    events.append({"hb": hb, "kind": "hew_timber",
                                   "who": name,
                                   "text": f"hewed {yield_amt} structural timber"})
            elif at == "use_object":
                if outcome.get("status") == "success":
                    op = outcome.get("operation") or action.get("operation")
                    if outcome.get("crafted") or op == "craft":
                        crafted_item = outcome.get("crafted") or "a tool"
                        events.append({"hb": hb, "kind": "craft",
                                       "who": name,
                                       "text": f"crafted {crafted_item}"})
                    elif op == "cook":
                        events.append({"hb": hb, "kind": "cook",
                                       "who": name,
                                       "text": "cooked a hot meal"})
                    elif op == "smelt":
                        events.append({"hb": hb, "kind": "smelt",
                                       "who": name,
                                       "text": "smelted metal"})
            elif at == "plant_crop":
                if outcome.get("status") == "success":
                    crop = outcome.get("crop_planted") or action.get("resource_kind", "crop")
                    events.append({"hb": hb, "kind": "plant_crop",
                                   "who": name,
                                   "text": f"planted {crop}"})
            elif at == "harvest_crop":
                if outcome.get("status") == "success":
                    crop = outcome.get("crop_harvested") or "crop"
                    events.append({"hb": hb, "kind": "harvest_crop",
                                   "who": name,
                                   "text": f"harvested {crop}"})
            elif at == "eat":
                outcome_status = outcome.get("status")
                if outcome_status == "success":
                    events.append({"hb": hb, "kind": "eat",
                                   "who": name,
                                   "text": f"ate {action.get('resource_kind', 'something')}"})
            elif at == "attack":
                if outcome.get("status") != "rejected":
                    events.append({"hb": hb, "kind": "hunt",
                                   "who": name,
                                   "text": f"hunted {action.get('target_id', 'wildlife')}"})
            elif at == "ask_human":
                q = str(action.get("question", ""))[:90]
                if q:
                    events.append({"hb": hb, "kind": "ask",
                                   "who": name,
                                   "text": f"asked: {q}"})
            elif at in ("move", "gather", "no_action", "leave_public_message"):
                continue
            elif outcome.get("status") == "rejected":
                reason = str(outcome.get("reason", ""))
                if "vitality" in reason.lower() or "hunger" in reason.lower():
                    events.append({"hb": hb, "kind": "collapse",
                                   "who": name,
                                   "text": "action failed: exhausted"})
    return events[-limit:]


def weather_snapshot_for(pair_name: str, heartbeat_number: int) -> dict | None:
    """The sky at a heartbeat, with the REAL season and temperature.

    Phase 10RB. `survival.weather_forecast` returns only current, next and the
    window end -- no season and no temperature. The viewer's HUD therefore fell
    back to its own defaults and displayed "Spring (17C)" beside foliage that
    the same frame had already tinted for WINTER. The label contradicted the
    picture, and both halves were wrong about the world.

    Everything here comes from the survival module, the same authority the
    physics uses, so the exported facts cannot drift from the simulated ones.
    Temperature is `effective_temperature` (ambient plus the sky's modifier),
    which is the number an agent's warmth actually moves toward.
    """
    from backend.world import survival

    hb = int(heartbeat_number)
    snapshot = survival.weather_forecast(pair_name, hb)
    snapshot["season"] = survival.season(hb).title()
    snapshot["temperature"] = round(
        survival.effective_temperature(hb, snapshot["current"]), 1)
    return snapshot


def is_agent_sheltered(agent_ref: str, world_state: dict) -> bool:
    """Check if an agent is currently sheltered on their occupied tile."""
    occupancy = world_state.get("tile_occupancy", {})
    tile_id = occupancy.get(agent_ref)
    if not tile_id:
        for k, v in occupancy.items():
            if agent_ref in k or k in agent_ref:
                tile_id = v
                break
    if not tile_id:
        return False

    shelter_kinds = (
        "shelter", "hut", "wall", "roof", "cabin", "tent",
        "lean", "cave", "cavern", "overhang", "grotto", "burrow",
        "stable", "cellar", "compound"
    )
    public_objs = world_state.get("public_objects", {})
    objs = public_objs.values() if isinstance(public_objs, dict) else public_objs
    for record in objs:
        if not isinstance(record, dict) or record.get("status") in ("destroyed", "dismantled"):
            continue
        rec_tid = record.get("tile_id", "")
        if rec_tid == tile_id:
            otype = str(record.get("object_type", "")).lower()
            if any(k in otype for k in shelter_kinds):
                return True
    compounds = world_state.get("compounds", {}) or {}
    for comp in compounds.values():
        if isinstance(comp, dict):
            for r_data in comp.get("rooms", {}).values():
                if isinstance(r_data, dict) and r_data.get("roofed"):
                    if r_data.get("tile_id") == tile_id or r_data.get("tile") == tile_id:
                        return True
    return False


def build_pair_snapshot(pair_name: str, store: Path, true_map: dict, slim: bool = False) -> dict | None:
    """One pair's snapshot, or None if the store doesn't exist yet."""
    if not (store / "heartbeat.json").exists() or not (store / "world_state.json").exists():
        return None

    # Phase 10TW+: stream the append-only ledger + window while dropping heavy
    # observation blobs so 1GB+ ledgers export in seconds without OOM.
    heartbeats = _read_slim_heartbeat_records(store)
    world_state = read_json(store / "world_state.json")["data"]
    goals = read_json(store / "goals.json")["data"] if (store / "goals.json").exists() else []
    questions = (
        read_json(store / "questions.json")["data"] if (store / "questions.json").exists() else []
    )

    identity = read_json(store / "identity.json") if (store / "identity.json").exists() else {}
    idata = identity.get("data", identity)
    name_by_hash = {}
    agent_id_map = {}
    for idk, short in (("adam_agent_id", "adam"), ("eve_agent_id", "eve")):
        if idata.get(idk):
            name_by_hash[idata[idk]] = short
            full_id = idata[idk]
            agent_id_map[full_id] = f"{pair_name}_{short}"
            agent_id_map[f"{pair_name}_{short}"] = full_id

    habitat = world_state.get("habitat", {})
    start_tiles = habitat.get("starting_tile_ids") or {}
    agents = sorted(start_tiles.keys()) or sorted(
        (world_state.get("tile_occupancy") or {}).keys()
    )

    known_maps = {}
    for agent in agents:
        p = store / f"known_map_{agent}.json"
        if p.exists():
            known_maps[agent] = read_json(p)

    # Charter (self-authored identity): latest version per agent, public like
    # messages — the show gets to read who they say they are.
    # Belongings (build layer): persisted holdings per agent, public like
    # messages — the show gets to see what they own.
    inventories = {}
    inventory_path = store / "inventory.json"
    if inventory_path.exists():
        try:
            inventories = read_json(inventory_path).get("data", {}) or {}
        except Exception:
            inventories = {}
    charters = {}
    charter_path = store / "charter.json"
    if charter_path.exists():
        try:
            cdata = read_json(charter_path).get("data", [])
            for rec in cdata:
                ref = rec.get("agent_ref", "")
                # latest = last appended for this owner (append-only store)
                charters[ref] = {
                    "text": rec.get("charter_text", ""),
                    "heartbeat": rec.get("heartbeat"),
                    "versions": sum(1 for x in cdata if x.get("agent_ref") == ref),
                }
        except Exception:
            charters = {}

    # name the "other" continent relative to where this pair lives
    home_continent = None
    for tid in (world_state.get("tile_occupancy") or {}).values():
        t = next((x for x in true_map["tiles"] if x["tile_id"] == tid), None)
        if t:
            home_continent = t["continent_id"]
            break

    def msg_sender(m):
        sid = m.get("sender_agent_id", "")
        return name_by_hash.get(sid, sid)

    # (The per-pair `pressure` block - food/goods ledgers and the famished
    # flag - is retired with the pressure model. Holdings still ship under
    # "inventories" below, which is the record of what agents own.)

    # Noncanonical agent asks: the show hears what the operator hears.
    # An agent in a catch-22 (e.g. refused construction) speaks here.
    agent_asks = []
    asks_path = store / "agent_questions.json"
    if asks_path.exists():
        try:
            for rec in read_json(asks_path).get("data", []):
                agent_asks.append({
                    "question_id": rec.get("question_id"),
                    "heartbeat": rec.get("heartbeat"),
                    "agent": rec.get("agent_ref", "?"),
                    "urgency": rec.get("urgency", "normal"),
                    "status": rec.get("status", "unheard"),
                    "question": rec.get("question", ""),
                    "reason_for_asking": rec.get("reason_for_asking", ""),
                    "answer": rec.get("answer") or rec.get("operator_answer"),
                })
        except Exception:
            agent_asks = []

    # Operator-authored messages: the human is a character who can speak.
    operator_messages = []
    ops_path = store / "operator_messages.json"
    if ops_path.exists():
        try:
            operator_messages = [
                {
                    "message_id": m.get("message_id"),
                    "author": m.get("author"),
                    "addressed_to": m.get("addressed_to"),
                    "text": m.get("text", ""),
                    "created_at_utc": m.get("created_at_utc"),
                }
                for m in read_json(ops_path).get("data", [])[-10:]
            ]
        except Exception:
            operator_messages = []

    try:
        weather_snapshot = weather_snapshot_for(
            pair_name, world_state.get("tick") or 0)
    except Exception:
        weather_snapshot = None

    return {
        "agents": agents,
        "exported_tick": world_state.get("tick"),
        "exported_at_utc": world_state.get("updated_at_utc"),
        "home_continent": home_continent,
        "current_positions": world_state.get("tile_occupancy", {}),
        "vitals": world_state.get("vitals", {}),
        "weather": weather_snapshot,
        "wildlife": list(world_state.get("wildlife") or []),
        "fauna": list(world_state.get("fauna") or []),
        "compounds": world_state.get("compounds", {}),
        "shelter_occupancy": {
            agent: is_agent_sheltered(agent, world_state)
            for agent in agents
        },
        "chronicle": build_chronicle(heartbeats, name_by_hash),
        "public_objects": world_state.get("public_objects", {}),
        "public_messages": [
            {**m, "sender": msg_sender(m)} for m in world_state.get("public_messages", [])
        ],
        "goals": goals,
        "questions": [
            {
                "question_id": q.get("question_id"),
                "heartbeat": q.get("heartbeat"),
                "question": q.get("question"),
                "status": q.get("status"),
                "answer": (q.get("provenance") or {}).get("answer"),
                "urgency": q.get("urgency"),
            }
            for q in questions
        ],
        "known_maps": known_maps,
        "charters": charters,
        "inventories": inventories,
        "agent_asks": agent_asks[-30:],
        "operator_messages": operator_messages,
        "heartbeats": extract_per_heartbeat(heartbeats, slim=slim),
        "position_timeline": reconstruct_positions(heartbeats, start_tiles, id_map=agent_id_map),
    }


def extract_per_heartbeat(heartbeats: list[dict], slim: bool = False) -> list[dict]:
    out = []
    for hb in heartbeats:
        actions = hb.get("action_taken") or {}
        outcomes = hb.get("action_outcomes") or {}
        slim_actions = {}
        if isinstance(actions, dict):
            for agent_id, action in actions.items():
                if not isinstance(action, dict):
                    continue
                outcome = outcomes.get(agent_id, {}) if isinstance(outcomes, dict) else {}
                if not isinstance(outcome, dict):
                    outcome = {}
                entry = {
                    "type": action.get("action_type"),
                    "reason": action.get("reason", ""),
                    "target_tile": action.get("target_tile"),
                    "message": action.get("message"),
                    "recipient": action.get("recipient"),
                    "resource": action.get("resource_kind"),
                    "charter_text": action.get("charter_text"),
                    "object_id": action.get("object_id"),
                    "object_type": action.get("object_type"),
                    "target_id": action.get("target_id"),
                    "description": action.get("description"),
                    "materials": action.get("materials"),
                    # execution outcome (world pressure era; absent in older
                    # records -> None): the frozen rejection strings are the
                    # census contract.
                    "outcome_status": outcome.get("status"),
                    "outcome_reason": outcome.get("reason"),
                }
                if slim:
                    entry = {k: v for k, v in entry.items() if v is not None and v != ""}
                slim_actions[agent_id] = entry
        out.append(
            {
                "heartbeat": int(hb.get("heartbeat_number", 0)),
                "timestamp": hb.get("timestamp_utc", ""),
                "actions": slim_actions,
            }
        )
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=str(OUT_FILE))
    ap.add_argument("--slim", action="store_true",
                    help="web payload: only tiles any agent has touched/known")
    ap.add_argument("--sync-vps", action="store_true",
                    help="sync viewer_data.js to Hostinger VPS after export")
    args = ap.parse_args()
    out_path = Path(args.out)

    true_map = read_json(WORLD_SIM / "data" / "world" / "true_map.json")
    world_size = write_world_backdrop(true_map, BASE_PNG)
    if world_size:
        print(f"WORLD-BACKDROP=OK {world_size['width']}x{world_size['height']} "
              f"({world_size['png_bytes']} bytes) -> {BASE_PNG.name}")
    gc.collect()
    map_snapshot = {
        "continents": true_map.get("continents", []),
        "regions": true_map.get("regions", []),
        "tiles": true_map.get("tiles", []),
        "landmarks": true_map.get("landmarks", []),
        "travel_edges": true_map.get("travel_edges", []),
        "mysteries_hidden": bool(true_map.get("mysteries")),
    }

    pairs = {}
    for pair_name, store in PAIRS:
        gc.collect()
        snap = build_pair_snapshot(pair_name, store, true_map, slim=args.slim)
        if snap:
            pairs[pair_name] = snap
        gc.collect()

    if not pairs:
        print("NO PAIR STORES FOUND", file=sys.stderr)
        return 1

    # shared geography layer: home tiles per pair + known tiles anywhere
    tiles_by_id = {t["tile_id"]: t for t in map_snapshot["tiles"]}
    shared_tiles: dict[str, dict] = {}
    for snap in pairs.values():
        for km in snap["known_maps"].values():
            for tid in km.get("known_tiles", {}):
                t = tiles_by_id.get(tid)
                if t:
                    shared_tiles[tid] = t
        for tid in list(snap["current_positions"].values()) + [
            t for t in (snap.get("position_timeline", {}).values())
            for t in t.values()
        ]:
            t2 = tiles_by_id.get(tid)
            if t2:
                shared_tiles[tid] = t2

    if args.slim:
        # web payload: extra trim of pair data (drop unneeded heavy fields)
        pass
    # always trim the embedded true_map to the tiles civilization has
    # touched - the viewer renders nothing else, and shipping 80k tiles to
    # a browser is dead weight either way
    rel_set = set(shared_tiles.keys())
    map_snapshot = {
        "continents": map_snapshot["continents"],
        "regions": map_snapshot["regions"],
        "tiles": [t for t in map_snapshot["tiles"] if t["tile_id"] in rel_set],
        "landmarks": [l for l in map_snapshot["landmarks"] if l["tile_id"] in rel_set],
        "travel_edges": [
            e for e in map_snapshot["travel_edges"]
            if e["from_tile_id"] in rel_set and e["to_tile_id"] in rel_set
        ],
        "mysteries_hidden": map_snapshot.get("mysteries_hidden", False),
    }

    snapshot = {
        "true_map": map_snapshot,
        "pairs": pairs,
        "shared_tiles": shared_tiles,
        "world_size": world_size,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if args.slim:
        payload = json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False)
    else:
        payload = json.dumps(snapshot, indent=1, ensure_ascii=False)
    out_path.write_text(
        "// Auto-generated by scripts/export_viewer_snapshot.py - read-only "
        "snapshot of all living civilizations.\nwindow.VIEWER_DATA = " + payload + ";\n",
        encoding="utf-8",
        newline="\n",
    )
    summary = {k: (v["exported_tick"], len(v["heartbeats"]),
                   len(v["public_messages"])) for k, v in pairs.items()}
    print(f"VIEWER-SNAPSHOT=OK slim={args.slim} pairs={list(pairs)} "
          f"details={summary} -> {out_path} ({len(payload)/1e6:.1f} MB)")
    if args.sync_vps:
        try:
            from scripts.sync_viewer_to_vps import sync_file
            sync_file(out_path)
        except Exception as e:
            print(f"VPS-SYNC-ERROR: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
