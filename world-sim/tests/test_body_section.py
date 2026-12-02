"""The body speaks at the moment of need — facts in the prompt.

Measured Oct 18: both pairs starved with full pockets because a
once-told changelog fact does not survive 300 heartbeats of habit,
and the collapsed west pair spent its heartbeats asking the operator
what to do. The prompt now states the body's mechanics as facts every
heartbeat they bear. These tests pin: facts appear when the body
bears them, stay silent when it does not, and never give advice.
"""
from __future__ import annotations

import sys
from pathlib import Path

WORLD_SIM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORLD_SIM))

from backend.world.first_pair_cognition_model import (  # noqa: E402
    build_system_prompt,
)


def _ctx(observation, inventory=None):
    """A minimal context carrying just the observation the prompt reads."""
    from backend.world.first_pair_cognition_model import AgentContext
    return AgentContext(
        agent_id="a" * 64,
        canonical_name="Adam",
        canonical_ref="east_adam",
        heartbeat_number=4000,
        position="cont_a_gen_0_0",
        observation=observation,
        memory=[],
        goals=[],
        unanswered_questions=[],
        world_public_objects={},
        habitat_allowed_tiles=[],
        habitat_movement_allowed=True,
        previous_action=None,
        timestamp_utc="now",
        other_agent_id="b" * 64,
        other_agent_name="Eve",
        other_agent_ref="east_eve",
        inventory=inventory or {},
    )


def _prompt_for(vitals, env=None, inventory=None):
    obs = {"self_body": vitals, "environment": env or {}}
    return build_system_prompt(_ctx(obs, inventory=inventory))


def _well():
    return {"hunger": 20.0, "warmth": 80.0, "vitality": 100.0,
            "wetness": 0.0, "downed": False}


class TestDownedFacts:
    def test_downed_states_the_mechanics(self):
        v = dict(_well(), downed=True, vitality=0.0)
        prompt = _prompt_for(v)
        assert "Your body has collapsed" in prompt
        assert "eat action" in prompt
        assert "works while you are collapsed" in prompt
        assert "deposited into any object on your tile" in prompt

    def test_downed_facts_are_facts_not_orders(self):
        v = dict(_well(), downed=True, vitality=0.0)
        full = _prompt_for(v)
        section = full.split("YOUR BODY")[1].split("\n---")[0]
        for directive in ("you should", "you must", "try to", "we recommend"):
            assert directive not in section.lower(), directive


class TestStarvingFacts:
    def test_starving_states_hunger_and_eat(self):
        v = dict(_well(), hunger=95.0)
        prompt = _prompt_for(v)
        assert "Your hunger is 95/100" in prompt
        assert "vitality drains" in prompt
        assert "eat action" in prompt

    def test_hunger_lists_held_edible_foods(self):
        v = dict(_well(), hunger=87.0)
        inv = {"wild_berries": 50, "edible_roots": 32, "stone": 200}
        prompt = _prompt_for(v, inventory=inv)
        assert "Your hunger is 87/100" in prompt
        assert "vitality drains" in prompt
        assert "edible food in your belongings" in prompt
        assert "wild_berries (x50)" in prompt
        assert "edible_roots (x32)" in prompt
        assert "stone" not in prompt.split("carrying edible food")[1].split(".")[0]

    def test_mild_hunger_has_no_eat_mechanics_briefing(self):
        """Below 60 the long hunger briefing stays out of the prompt."""
        prompt = _prompt_for(dict(_well(), hunger=30.0))
        assert "Your hunger is" not in prompt
        assert "eat action" not in prompt

    def test_freezing_states_warmth_and_fire_facts(self):
        prompt = _prompt_for(dict(_well(), warmth=12.0))
        assert "Your warmth is 12/100" in prompt
        assert "roof" in prompt
        assert "soaked" in prompt

    def test_well_body_has_no_drink_or_eat_mechanics_briefing(self):
        prompt = _prompt_for(_well())
        assert "Your thirst is" not in prompt
        assert "Your hunger is" not in prompt
        assert "drink action reduces" not in prompt
        assert "eat action" not in prompt


class TestElementsAndPrimitiveSurvival:
    def test_night_environment_triggers_element_awareness(self):
        env = {
            "time_of_day": "night",
            "season": "autumn",
            "temperature": 38.5,
            "weather": "clear",
            "by_fire": False,
            "sheltered": False,
        }
        prompt = _prompt_for(_well(), env=env)
        assert "Night has fallen" in prompt
        assert "ambient temperature 38.5" in prompt
        assert "exposed to the open sky without fire or shelter" in prompt
        assert "Facts of the elements" in prompt
        assert "A lit campfire or hearth within three tiles restores warmth" in prompt
        # natural shelters are disclosed as facts; the numbered-item phrasing
        # capitalises the label, so match case-insensitively
        assert "cave shelter" in prompt.lower()
        assert "Storing gathered provisions into containers" in prompt

    def test_sheltered_by_fire_states_protection(self):
        env = {
            "time_of_day": "night",
            "season": "winter",
            "temperature": 18.0,
            "weather": "clear",
            "by_fire": True,
            "sheltered": True,
        }
        prompt = _prompt_for(_well(), env=env)
        assert "resting near shelter" in prompt
        assert "Winter nights drop warmth toward cold levels" in prompt

    def test_rain_triggers_campfire_warning(self):
        env = {
            "time_of_day": "day",
            "season": "spring",
            "temperature": 55.0,
            "weather": "rain",
            "by_fire": False,
            "sheltered": False,
        }
        prompt = _prompt_for(_well(), env=env)
        assert "Weather is rain" in prompt
        assert "Open campfires are snuffed by rain unless protected under shelter" in prompt
