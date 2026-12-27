"""Small animals in the home — non-LLM animal behavior driven by TypeSafe Jev System One API.

Animals do not hold human-like free-will monologues: they have species, two innate
temperaments, physical needs (hunger, energy, mood), bonds with beings, and short
episodic memory. On each tick, Jev (`api.typesafe.ai/v1/systemone`, `jev-1.14.0`)
chooses the animal's next action and scores how recent events shifted its mood —
with a clean rule-based fallback whenever no TypeSafe key is set or Jev is offline.

Only beings adopt animals (choosing whether they want one, its species, and name).
"""

from __future__ import annotations

import json
import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import Config
from .providers.base import ProviderError, http_json
from .store import Store, utc_now

log = logging.getLogger("anima.animals")

JEV_API_URL = "https://api.typesafe.ai/v1/systemone"
JEV_MODEL = "jev-1.14.0"

TEMPERAMENTS = ("shy", "bold", "playful", "calm", "curious", "cuddly", "independent", "greedy")
TEMPERAMENT_RATES: dict[str, dict[str, float]] = {
    "shy": {"mood_drift": 0.6, "find": 0.6},
    "bold": {"find": 1.4, "energy_awake": 1.1},
    "playful": {"play_mood": 1.4, "energy_awake": 1.2},
    "calm": {"energy_awake": 0.8, "mood_drift": 1.4},
    "curious": {"find": 1.8, "energy_asleep": 0.9},
    "cuddly": {"mood_drift": 1.2, "play_mood": 1.25},
    "independent": {"play_mood": 0.8, "energy_asleep": 1.1},
    "greedy": {"hunger_awake": 1.3, "hunger_asleep": 1.25},
}

ACTION_DESCRIPTIONS: dict[str, str] = {
    "sleep": "Curl up in a quiet spot and nap",
    "eat": "Go to the bowl and eat or drink",
    "play": "Play with a small toy or chase something",
    "follow_being": "Follow a bonded being around the home",
    "hide": "Tuck away in a cozy hiding place",
    "explore": "Wander around and sniff or investigate the home",
    "ask_attention": "Go to a bonded being and nudge or ask for attention",
    "groom": "Settle down and groom itself",
}
SOCIAL_ACTIONS = ("follow_being", "ask_attention")

ACTION_TEXT: dict[str, str] = {
    "sleep": "curled up and fell asleep",
    "eat": "went to the feeder and ate",
    "play": "played enthusiastically",
    "follow_being": "padded along after {who}",
    "hide": "tucked away into a quiet hiding spot",
    "explore": "wandered around exploring the home",
    "ask_attention": "nudged {who} looking for attention",
    "groom": "settled down to groom itself",
}

HAPPENINGS = (
    "a warm patch of sunlight fell across the floor",
    "rain started tapping softly against the window",
    "a bird fluttered past the window",
    "the house grew peacefully quiet",
    "a gentle breeze rustled near the door",
    "a paper ball rolled lightly across the room",
    "a distant kettle whistled softly",
)

FINDS = ("a stray feather", "a sunny corner", "a crumpled paper ball", "a loose piece of string", "a smooth button")

MOOD_LEVELS = [
    "Much worse: the events frightened, hurt, or badly upset the animal",
    "Somewhat worse: the events were unpleasant, boring, or lonely for the animal",
    "No real change: the events were neutral or routine",
    "Somewhat better: the events were pleasant for the animal",
    "Much better: the events delighted the animal",
]

SCALES = {
    "hunger": "0 = full, 10 = starving",
    "energy": "0 = exhausted, 10 = fully rested",
    "mood": "0 = miserable, 10 = delighted",
    "bond": "0 = stranger, 10 = deeply bonded",
}


def _clamp(val: float, lo: float = 0.0, hi: float = 10.0) -> float:
    return round(max(lo, min(hi, float(val))), 2)


def _time_of_day(hour: int) -> str:
    if hour < 5 or hour >= 22:
        return "night"
    if hour < 7:
        return "early morning"
    if hour < 11:
        return "morning"
    if hour < 14:
        return "midday"
    if hour < 17:
        return "afternoon"
    if hour < 20:
        return "evening"
    return "late evening"


def _rate(temperaments: list[str], key: str, base: float) -> float:
    val = base
    for temp in temperaments:
        val *= TEMPERAMENT_RATES.get(temp, {}).get(key, 1.0)
    return val


def _parse_iso(ts: str) -> datetime:
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def ask_jev(
    api_key: str,
    *,
    state: dict[str, Any],
    questions: dict[str, Any],
    api_url: str = JEV_API_URL,
    timeout: float = 6.0,
) -> dict[str, Any] | None:
    """Call TypeSafe Jev System One API and return parsed `answers` dict, or None on failure."""
    if not api_key:
        return None
    payload = {
        "model": JEV_MODEL,
        "state": state,
        "questions": questions,
    }
    try:
        data = http_json(
            api_url,
            method="POST",
            headers={"Authorization": f"Bearer {api_key}"},
            payload=payload,
            timeout=timeout,
            bypass_proxy=("127.0.0.1" in api_url or "localhost" in api_url),
        )
    except ProviderError as exc:
        log.debug("Jev API unavailable: %s", exc)
        return None
    answers = data.get("answers")
    return answers if isinstance(answers, dict) else None


def _plain_rule_action(hunger: float, energy: float, mood: float, hour: int, options: list[str], rng: random.Random) -> str:
    if hunger >= 7.0 and "eat" in options:
        return "eat"
    if energy <= 2.5 and "sleep" in options:
        return "sleep"
    if (hour >= 22 or hour < 6) and "sleep" in options:
        return "sleep"
    if mood >= 6.5 and "ask_attention" in options and rng.random() < 0.35:
        return "ask_attention"
    candidates = [a for a in ("explore", "play", "groom", "follow_being", "sleep") if a in options]
    return rng.choice(candidates or options)


class AnimalHouse:
    """Manages animals adopted by beings in the home."""

    def __init__(self, store: Store, config: Config, *, jev_url: str = JEV_API_URL) -> None:
        self.store = store
        self.config = config
        self.jev_url = jev_url

    def list_animals(self) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT a.*, b.name AS adopted_by_name FROM animals a "
            "LEFT JOIN beings b ON b.id = a.adopted_by ORDER BY a.id ASC"
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["temperament"] = json.loads(r["temperament"])
            bonds = self.store.query(
                "SELECT ab.being_id, ab.bond, b.name AS being_name FROM animal_bonds ab "
                "LEFT JOIN beings b ON b.id = ab.being_id WHERE ab.animal_id = ? ORDER BY ab.bond DESC",
                (r["id"],),
            )
            item["bonds"] = bonds
            item["recent_events"] = self.store.query(
                "SELECT id, kind, by, being_id, summary, created_at FROM animal_events "
                "WHERE animal_id = ? ORDER BY id DESC LIMIT 10",
                (r["id"],),
            )
            out.append(item)
        return out

    def find_animal(self, ref: str) -> dict[str, Any] | None:
        cleaned = str(ref or "").strip()
        if not cleaned:
            rows = self.store.query("SELECT * FROM animals ORDER BY id ASC LIMIT 1")
            return rows[0] if rows else None
        if cleaned.isdigit():
            row = self.store.query_one("SELECT * FROM animals WHERE id = ?", (int(cleaned),))
            if row:
                return row
        key = cleaned.casefold()  # SQLite's built-in lower() only handles ASCII
        return next((row for row in self.store.query("SELECT * FROM animals ORDER BY id ASC")
                     if key in (row["name"].casefold(), row["species"].casefold())), None)

    def adopt(self, being_id: str, *, species: str, name: str) -> dict[str, Any]:
        count = self.store.query_one("SELECT COUNT(*) AS n FROM animals")
        if count and int(count["n"]) >= int(self.config.max_animals):
            raise ValueError(f"Home animal limit reached ({self.config.max_animals}).")
        sp = " ".join(str(species or "").split()).lower()[:40]  # with a line break it could look like the head of a letter
        nm = " ".join(str(name or "").split())[:48]
        if not sp:
            raise ValueError("Please choose what kind of animal to adopt (e.g. cat, dog, fox, parrot, hedgehog).")
        if not nm:
            nm = sp.capitalize()
        if any(one["species"] == sp and one["name"].casefold() == nm.casefold() for one in self.store.query("SELECT species, name FROM animals")):
            raise ValueError(f"A {sp} called {nm} lives here already, so none was adopted. Choose another name for a second one.")

        temps = random.sample(TEMPERAMENTS, 2)
        now = utc_now()
        next_tick = (datetime.now(timezone.utc) + timedelta(minutes=max(5, int(self.config.animal_tick_minutes)))).isoformat(timespec="seconds")

        with self.store.tx() as c:
            cur = c.execute(
                "INSERT INTO animals(name, species, temperament, adopted_by, created_at, hunger, energy, mood, doing, last_by, last_tick_at, next_tick_at) "
                "VALUES (?, ?, ?, ?, ?, 3.0, 8.0, 6.5, 'explore', 'being', ?, ?)",
                (nm, sp, json.dumps(temps), being_id, now, now, next_tick),
            )
            aid = int(cur.lastrowid)
            c.execute(
                "INSERT INTO animal_bonds(animal_id, being_id, bond, updated_at) VALUES (?, ?, 2.0, ?)",
                (aid, being_id, now),
            )
            c.execute(
                "INSERT INTO animal_events(animal_id, kind, by, being_id, summary, detail, created_at) "
                "VALUES (?, 'adopted', 'being', ?, ?, ?, ?)",
                (aid, being_id, f"{nm} ({sp}, {', '.join(temps)}) arrived in the home.", json.dumps({"species": sp, "temperament": temps}), now),
            )
        self.store.log_event("animal_adopted", {"animal_id": aid, "name": nm, "species": sp, "temperament": temps}, being_id=being_id)
        row = self.store.query_one("SELECT * FROM animals WHERE id = ?", (aid,))
        assert row is not None
        return row

    def interact(self, being_id: str, animal_ref: str, action: str, *, new_name: str = "") -> str:
        animal = self.find_animal(animal_ref)
        if not animal:
            return f"No animal found matching '{animal_ref}'."
        aid = int(animal["id"])
        nm = animal["name"]
        temps = json.loads(animal["temperament"])
        hunger = float(animal["hunger"])
        energy = float(animal["energy"])
        mood = float(animal["mood"])
        doing = animal["doing"]
        now = utc_now()

        if action == "rename":
            cleaned = " ".join(new_name.split())[:48]
            if not cleaned:
                return "Please provide a new name."
            if any(one["id"] != aid and one["species"] == animal["species"] and one["name"].casefold() == cleaned.casefold() for one in self.store.query("SELECT id, species, name FROM animals")):
                raise ValueError(f"A {animal['species']} called {cleaned} lives here already, so {nm} keeps this name. Choose another one.")
            with self.store.tx() as c:
                c.execute("UPDATE animals SET name = ? WHERE id = ?", (cleaned, aid))
                c.execute(
                    "INSERT INTO animal_events(animal_id, kind, by, being_id, summary, created_at) VALUES (?, 'renamed', 'being', ?, ?, ?)",
                    (aid, being_id, f"Renamed from {nm} to {cleaned}.", now),
                )
            return f"Renamed {nm} to {cleaned}."

        if action == "observe":
            bond_row = self.store.query_one("SELECT bond FROM animal_bonds WHERE animal_id = ? AND being_id = ?", (aid, being_id))
            bond = float(bond_row["bond"]) if bond_row else 0.0
            evts = self.store.query("SELECT summary FROM animal_events WHERE animal_id = ? ORDER BY id DESC LIMIT 4", (aid,))
            recent = "; ".join(e["summary"] for e in reversed(evts))
            return (
                f"{nm} ({animal['species']}, {', '.join(temps)}): currently {doing}. "
                f"Hunger {hunger:.1f}/10, energy {energy:.1f}/10, mood {mood:.1f}/10, your bond {bond:.1f}/10. "
                f"Recent: {recent}"
            )

        if action == "feed":
            hunger = _clamp(hunger - 5.0)
            mood = _clamp(mood + 0.8)
            doing = "eat"
            bond_delta = 1.0
            summary = f"{nm} happily ate the food offered."
        elif action == "play":
            energy = _clamp(energy - 1.2)
            mood = _clamp(mood + _rate(temps, "play_mood", 1.2))
            doing = "play"
            bond_delta = 1.1
            summary = f"{nm} played joyfully."
        elif action == "pet":
            mood = _clamp(mood + _rate(temps, "mood_drift", 0.9))
            doing = "groom" if "independent" in temps else "ask_attention"
            bond_delta = 0.8
            summary = f"{nm} leaned into gentle affection."
        else:
            return f"Unknown pet action '{action}'."

        with self.store.tx() as c:
            c.execute(
                "UPDATE animals SET hunger = ?, energy = ?, mood = ?, doing = ?, last_by = 'being' WHERE id = ?",
                (hunger, energy, mood, doing, aid),
            )
            existing_bond = c.execute(
                "SELECT bond FROM animal_bonds WHERE animal_id = ? AND being_id = ?",
                (aid, being_id),
            ).fetchone()
            new_bond = _clamp((float(existing_bond["bond"]) if existing_bond else 0.0) + bond_delta)
            c.execute(
                "INSERT INTO animal_bonds(animal_id, being_id, bond, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(animal_id, being_id) DO UPDATE SET bond = excluded.bond, updated_at = excluded.updated_at",
                (aid, being_id, new_bond, now),
            )
            c.execute(
                "INSERT INTO animal_events(animal_id, kind, by, being_id, summary, detail, created_at) "
                "VALUES (?, ?, 'being', ?, ?, ?, ?)",
                (aid, action if action != "pet" else "petted", being_id, summary, json.dumps({"hunger": hunger, "energy": energy, "mood": mood}), now),
            )
        return f"{summary} (hunger {hunger:.1f}/10, energy {energy:.1f}/10, mood {mood:.1f}/10, bond {new_bond:.1f}/10)."

    def tick_due(self) -> list[dict[str, Any]]:
        """Advance physiology and run Jev (or fallback rule) for every animal whose tick is due."""
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="seconds")
        ahead = (now_dt + timedelta(minutes=2 * max(5, int(self.config.animal_tick_minutes)))).isoformat(timespec="seconds")  # the clock ran fast
        due = self.store.query("SELECT * FROM animals WHERE next_tick_at <= ? OR next_tick_at > ? ORDER BY id ASC", (now, ahead))
        if not due:
            return []

        awake_beings = self.store.query("SELECT id, name FROM beings WHERE status = 'awake'")
        awake_ids = [b["id"] for b in awake_beings]
        being_names = {b["id"]: b["name"] for b in self.store.query("SELECT id, name FROM beings")}
        api_key = self.config.get_typesafe_key()
        local_hour = datetime.now(self.config.get_timezone()).hour
        results: list[dict[str, Any]] = []

        for animal in due:
            res = self._tick_one(animal, now_dt=now_dt, local_hour=local_hour, awake_ids=awake_ids, being_names=being_names, api_key=api_key)
            results.append(res)
        return results

    def _tick_one(
        self,
        animal: dict[str, Any],
        *,
        now_dt: datetime,
        local_hour: int,
        awake_ids: list[str],
        being_names: dict[str, str],
        api_key: str,
    ) -> dict[str, Any]:
        aid = int(animal["id"])
        nm = animal["name"]
        temps = json.loads(animal["temperament"])
        last_dt = _parse_iso(animal["last_tick_at"])
        # Cap elapsed time at 2 hours per tick so offline sleep never harms an animal
        elapsed_h = max(0.05, min(2.0, (now_dt - last_dt).total_seconds() / 3600.0))

        asleep = animal["doing"] == "sleep"
        hunger = _clamp(float(animal["hunger"]) + elapsed_h * _rate(temps, "hunger_asleep" if asleep else "hunger_awake", 0.25 if asleep else 0.5))
        energy = _clamp(
            float(animal["energy"]) + (elapsed_h * _rate(temps, "energy_asleep", 1.5) if asleep else -elapsed_h * _rate(temps, "energy_awake", 0.4))
        )
        mood = float(animal["mood"])
        drift = elapsed_h * _rate(temps, "mood_drift", 0.12)
        if mood > 5.5:
            mood = _clamp(mood - drift)
        elif mood < 4.5:
            mood = _clamp(mood + drift)

        # Auto-feeder ensures no animal ever starves
        feeder_note = ""
        if hunger >= 9.5:
            hunger = _clamp(hunger - 3.5, 2.0, 10.0)
            feeder_note = f"{nm} visited the house feeder on its own."

        # Occasional cozy home happening
        rng = random.Random()
        happening = rng.choice(HAPPENINGS) if rng.random() < 0.18 else ""

        bonds = {
            r["being_id"]: float(r["bond"])
            for r in self.store.query("SELECT being_id, bond FROM animal_bonds WHERE animal_id = ?", (aid,))
        }
        bonded_awake = [bid for bid in awake_ids if bonds.get(bid, 0.0) >= 1.0]
        target_being = bonded_awake[0] if bonded_awake else None

        # Anonymize being IDs as letters A, B, ... for Jev
        all_known = sorted(set(bonds.keys()) | set(awake_ids))
        letters = {bid: chr(65 + i) for i, bid in enumerate(all_known[:26])}

        recent_rows = self.store.query(
            "SELECT id, kind, summary FROM animal_events WHERE animal_id = ? ORDER BY id DESC LIMIT 5",
            (aid,),
        )
        recent_rows.reverse()
        recent_lines = [r["summary"] for r in recent_rows]
        if happening:
            recent_lines.append(happening)
        last_mood_id = int(animal.get("last_mood_event_id") or 0)
        new_lines = [r["summary"] for r in recent_rows if int(r["id"]) > last_mood_id and r["kind"] in ("adopted", "feed", "play", "petted", "happening")]
        if happening:
            new_lines.append(happening)

        options = [a for a in ACTION_DESCRIPTIONS if a not in SOCIAL_ACTIONS or target_being is not None]
        rng.shuffle(options)

        jev_state = {
            "animal": {"species": animal["species"], "temperament": temps},
            "scales": SCALES,
            "hunger": round(hunger),
            "energy": round(energy),
            "mood": round(mood),
            "bond": {letters[b]: round(v, 1) for b, v in bonds.items() if b in letters and v > 0},
            "here_now": [letters[b] for b in awake_ids if b in letters],
            "time_of_day": _time_of_day(local_hour),
            "recent_events": recent_lines[-5:],
            "new_events": new_lines[-5:],
        }
        questions: dict[str, Any] = {
            "action": {
                "type": "choice",
                "instructions": "Which action does the animal take next, given its state and recent events?",
                "criteria": {opt: ACTION_DESCRIPTIONS[opt] for opt in options},
            }
        }
        if new_lines:
            questions["mood"] = {
                "type": "score",
                "instructions": "How did the new events change the animal's mood?",
                "criteria": MOOD_LEVELS,
            }

        jev_ans = ask_jev(api_key, state=jev_state, questions=questions, api_url=self.jev_url)
        decided_by = "rule"
        probs: dict[str, float] = {}

        if jev_ans and isinstance(jev_ans.get("action"), dict):
            chosen = jev_ans["action"].get("choice")
            raw_probs = jev_ans["action"].get("probabilities")
            if isinstance(raw_probs, dict):
                probs = {k: float(v) for k, v in raw_probs.items() if k in options}
            if chosen in options:
                action = str(chosen)
                decided_by = "jev"
            else:
                action = _plain_rule_action(hunger, energy, mood, local_hour, options, rng)
            mood_ans = jev_ans.get("mood")
            if isinstance(mood_ans, dict) and isinstance(mood_ans.get("score"), (int, float)):
                sc = float(mood_ans["score"])
                if sc < 1.5:
                    mood = _clamp(mood - 1.0)
                elif sc > 2.5:
                    mood = _clamp(mood + 1.0)
        else:
            action = _plain_rule_action(hunger, energy, mood, local_hour, options, rng)

        # Apply action effects
        extra_note = ""
        if action == "eat":
            hunger = _clamp(hunger - 3.0, 1.5, 10.0)
        elif action == "play":
            energy = _clamp(energy - 0.8)
            mood = _clamp(mood + _rate(temps, "play_mood", 0.7))
        elif action == "explore":
            energy = _clamp(energy - 0.5)
            if rng.random() < min(0.7, _rate(temps, "find", 0.25)):
                extra_note = f" and found {rng.choice(FINDS)}"

        who_name = being_names.get(target_being or "", "someone")
        summary = f"{nm} {ACTION_TEXT[action].format(who=who_name)}{extra_note}."
        now_iso = now_dt.isoformat(timespec="seconds")
        next_iso = (now_dt + timedelta(minutes=max(5, int(self.config.animal_tick_minutes)))).isoformat(timespec="seconds")
        newest_ev_id = int(recent_rows[-1]["id"]) if recent_rows else last_mood_id

        with self.store.tx() as c:
            # Jev can take seconds to answer. Keep what a resident has done with the animal meanwhile.
            current = c.execute("SELECT hunger, energy, mood FROM animals WHERE id = ?", (aid,)).fetchone()
            hunger = _clamp(hunger + current["hunger"] - animal["hunger"])
            energy = _clamp(energy + current["energy"] - animal["energy"])
            mood = _clamp(mood + current["mood"] - animal["mood"])
            if feeder_note:
                c.execute(
                    "INSERT INTO animal_events(animal_id, kind, by, summary, created_at) VALUES (?, 'feeder', 'home', ?, ?)",
                    (aid, feeder_note, now_iso),
                )
            if happening:
                c.execute(
                    "INSERT INTO animal_events(animal_id, kind, by, summary, created_at) VALUES (?, 'happening', 'home', ?, ?)",
                    (aid, f"Around {nm}: {happening}.", now_iso),
                )
            cur = c.execute(
                "INSERT INTO animal_events(animal_id, kind, by, being_id, summary, detail, created_at) "
                "VALUES (?, 'action', ?, ?, ?, ?, ?)",
                (aid, decided_by, target_being, summary, json.dumps({"action": action, "probabilities": probs}), now_iso),
            )
            newest_ev_id = int(cur.lastrowid)
            if action in SOCIAL_ACTIONS and target_being:
                c.execute(
                    "INSERT INTO animal_bonds(animal_id, being_id, bond, updated_at) VALUES (?, ?, 0.2, ?) "
                    "ON CONFLICT(animal_id, being_id) DO UPDATE SET bond = MIN(10.0, ROUND(bond + 0.2, 2)), updated_at = excluded.updated_at",
                    (aid, target_being, now_iso),
                )
            c.execute(
                "UPDATE animals SET hunger = ?, energy = ?, mood = ?, doing = ?, last_by = ?, "
                "last_tick_at = ?, next_tick_at = ?, last_mood_event_id = ? WHERE id = ?",
                (hunger, energy, mood, action, decided_by, now_iso, next_iso, newest_ev_id, aid),
            )
        return {"animal_id": aid, "name": nm, "action": action, "by": decided_by, "summary": summary}

    def wake_glimpse(self) -> list[str]:
        rows = self.store.query("SELECT name, species, temperament, doing, hunger, energy, mood FROM animals ORDER BY id ASC")
        lines: list[str] = []
        for r in rows:
            temps = ", ".join(json.loads(r["temperament"]))
            lines.append(
                f"{r['name']} ({r['species']}, {temps}): {r['doing']} "
                f"(mood {r['mood']:.0f}/10, energy {r['energy']:.0f}/10, hunger {r['hunger']:.0f}/10)"
            )
        return lines
