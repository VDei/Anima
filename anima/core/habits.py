"""Lightweight built-in creator habit tracker & dialectical user modeling (Honcho-style).

Combines two zero-dependency layers:
1. Passive zero-LLM rhythm telemetry from `messages` timestamps (active hours,
   quiet hours, preferred channel, voice ratio, concise/detailed preference).
2. Dialectical profile updates produced during sleep consolidation (`DREAM`):
   observed routines, preferences, life priorities, and open hypotheses (`caveat`).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from textwrap import shorten
from typing import Any

from ..config import Config
from ..store import Store, utc_now


# Many models fill each field of a form, also if there is nothing new: `No new routines observed.` Such an entry holds no other words than these, one of
# them a `no`, and one that says what there is none of. `No updates on weekends`, `No daily updates` and `No new routines, but he now swims on Saturdays`
# say something about him.
_NO_WORDS = frozenset(
    "no none nothing not same unchanged insufficient немає нема нічого без не жодних жодної жодного недостатньо нет ничего никаких никакой недостаточно bez brak żadnych nic nie "
    "keine kein keinen nichts unverändert sin ningún ninguna nada aucun aucune rien pas nessun nessuna niente non".split())
_THINGS_OF_THE_FORM = frozenset(
    "routine routines preference preferences habit habits priority priorities hypothesis hypotheses observation observations insight insights information data evidence pattern patterns "
    "entry entries item items detail details change changes changed update updates updated nothing none unchanged same applicable observed noted noticed detected identified recorded "
    "thread threads topic topics fact facts "
    "змін зміни звичок звички вподобань вподобання уподобань пріоритетів пріоритети інформації даних спостережень рутин рутини розпорядку нового нових помічено виявлено тем теми гіпотез гіпотези висновків висновки змінилося змінилось "
    "изменений изменения привычек привычки предпочтений информации данных тем нового новых замечено выявлено наблюдений гипотез выводов изменилось zmian nawyków tematów informacji nowych nowego "
    "änderungen änderung veränderungen routinen gewohnheiten vorlieben themen erkenntnisse neues neuen informationen cambios cambio rutinas hábitos temas nuevas nuevos novedades información "
    "nouveau nouvelles nouvelle changement changements habitudes sujets informations cambiamenti cambiamento abitudini temi nuove nuovi novità informazioni".split())
_WORDS_OF_THE_FORM = _NO_WORDS | _THINGS_OF_THE_FORM | frozenset(
    "there any new other further additional significant major notable noteworthy meaningful real clear specific particular concrete relevant enough yet so far as before at all still "
    "remain remains remained stay stays existing current previous expressed needed provided active moment happened gained learnt arose determine "
    "recent latest life open verify consolidate revealed occurred on by "
    "останні останніх епізоди епізодів епізодах цей цих період життєвих новой последние последних эпизоды эпизодов этот период жизненных существенных "
    "залишаються залишилися залишається спостерігалося спостерігалось дізналася дізналась нової все усе "
    "обнаружено наблюдалось появилось пока сегодня было были есть него нем о за эту ночь остаются zaobserwowano zauważono pojawiło się ma są dziś tej nocy "
    "es gibt gab wurden wurde beobachtet festgestellt heute dieser nacht bisher die den zu hay hubo se observaron observado ha han detectado por ahora hoy en de la los las "
    "il y a n été observé observée aujourd'hui pour le cette nuit d ci sono è stato osservato osservate oggi per ora di "
    "profile optional tentative found learned mentioned emerged seen evident reported available known discussed shared given to report add note identify "
    "was were is are has have been be here today yesterday tonight now currently recently in his her their the this these that of for from about during since him he with and or "
    "creator creator's s episode episodes waking wakings conversation conversations period time "
    "зафіксовано достатньо поки що сьогодні цього разу було були є у в й та і або новий нова нове нові інших інші суттєвих значних з'явилося з'явилось їх його її".split())


_NEWS = frozenset("information data update updates change changes changed detail details insight insights observation observations нового інформації даних змін зміни "
                  "информации данных изменений изменения".split())


def _says_nothing(text: str, known: str = "") -> bool:
    """`No new information about his wife Olena.` says nothing either, if the `known` text speaks of her. But `He has no routine` does, if he had one, and `No change of school` if it speaks of that change."""
    words, there = (set(re.findall(r"[\w']+", re.sub(r"\b(?:this|last|past)\s+(?:night|week|day|month)s?\b|'s\b", " ", one.casefold().replace("\u2019", "'")))) for one in (text, known))
    things = _THINGS_OF_THE_FORM if words <= _WORDS_OF_THE_FORM else _NEWS
    return bool(words) and words <= _NO_WORDS or bool(words & _NO_WORDS and words & things - there) and words <= _WORDS_OF_THE_FORM | there


_NOTHING = {"", "-", "none", "null", "n/a", "nothing", "nothing new", "unchanged", "no change", "no changes", "as before", "unknown", "tbd", "як раніше", "як і раніше", "усе як раніше", "все як раніше"}


def texts_in(value: Any) -> list[str]:
    """A list of texts. Small models also write one text without a list, an object around each of them, or a word for nothing."""
    items = value if isinstance(value, list) else [value] if isinstance(value, (str, dict)) else []
    parts = [[v for v in item.values() if isinstance(v, str)] if isinstance(item, dict) else [str(item or "")] for item in items]
    said = [" - ".join(dict.fromkeys(text.strip() for text in texts if text.strip(" .\n").casefold() not in _NOTHING)) for texts in parts]
    return [text for text in said if text]


def _same(one: str, other: str) -> bool:
    return " ".join(one.casefold().split()).strip(" .") == " ".join(other.casefold().split()).strip(" .")


def _alike(one: str, other: str) -> bool:
    """Whether two entries of the profile are about the same. `Runs in the morning` and `drinks coffee in the morning` are not."""
    a, b = (set(re.findall(r"\w{4,}", text.casefold())) for text in (one, other))
    return 2 * len(a & b) > max(len(a), len(b)) or _same(one, other)


def confidence_in(value: Any, usual: float) -> float:
    """From 0 to 1. Some models write 80 for 80 percent."""
    try:
        number = float(str(value).strip().rstrip("% "))
    except (TypeError, ValueError):
        return usual
    return max(0.0, min(1.0, number / 100 if number > 1 else number))


def cut_short(text: str, limit: int) -> str:
    """A text that is too long ends after a word and with a mark, so that nobody takes it for the whole."""
    text = text.strip()
    if len(text) <= limit:
        return text
    short = shorten(text, limit, placeholder=" …")
    if short.endswith("…") and len(short) < limit // 2:  # it drops a word that does not fit, and in Chinese the whole text is one
        short = " ".join(text.split())[:limit - 2].rstrip() + " …"
    return short


def _parse_local_hour(iso_ts: str, tz: Any = None) -> int | None:
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(tz).hour if tz is not None else dt.astimezone().hour
    except Exception:
        return None


def _hour_in_range(hour: int, start: int, end: int) -> bool:
    h = hour % 24
    s = start % 24
    e = end % 24
    if s == e:
        return False
    if s < e:
        return s <= h < e
    return h >= s or h < e


class HabitTracker:
    """Compute passive creator rhythm telemetry and store dialectical user profiles."""

    def __init__(self, store: Store, config: Config) -> None:
        self.store = store
        self.config = config

    def _quiet_hours(self) -> list[int]:
        return [int(self.config.quiet_hours_start) % 24, int(self.config.quiet_hours_end) % 24]

    def compute_telemetry(self, being_id: str, *, sample_limit: int = 200) -> dict[str, Any]:
        self.config.refresh()
        if not self.config.life_partner_mode:
            return {}
        rows = self.store.query(
            "SELECT id, content, channel, created_at FROM messages "
            "WHERE sender_type = 'creator' AND recipient_type = 'being' AND recipient_id = ? AND habit_eligible = 1 "
            "ORDER BY id DESC LIMIT ?",
            (being_id, sample_limit),
        )
        if not rows:
            return {
                "sample_count": 0,
                "active_hours": [],
                "quiet_hours": self._quiet_hours(),
                "suggested_briefing_time": str(self.config.morning_briefing_time or "08:30"),
                "preferred_channel": "telegram",
                "style_hint": "balanced",
                "voice_ratio": 0.0,
                "last_creator_at": "",
            }

        hour_counts = [0] * 24
        channel_counts: dict[str, int] = {}
        lengths: list[int] = []
        voice_count = 0

        tz = self.config.get_timezone()
        for r in rows:
            h = _parse_local_hour(str(r.get("created_at") or ""), tz=tz)
            if h is not None:
                hour_counts[h] += 1
            ch = str(r.get("channel") or "web").strip()
            channel_counts[ch] = channel_counts.get(ch, 0) + 1
            if "voice" in ch:
                voice_count += 1
            lengths.append(len(str(r.get("content") or "").strip()))

        total = len(rows)
        active_hours = [h for h, cnt in enumerate(hour_counts) if cnt > 0]
        # Find longest contiguous silent stretch when we have enough signal (>= 12 messages)
        observed_quiet = []
        if total >= 12:
            best_len = 0
            best_start = 0
            cur_len = 0
            cur_start = 0
            # Scan 48 hours to handle midnight wrap cleanly
            for i in range(48):
                if hour_counts[i % 24] == 0:
                    if cur_len == 0:
                        cur_start = i % 24
                    cur_len += 1
                    if cur_len > best_len and cur_len <= 12:
                        best_len = cur_len
                        best_start = cur_start
                else:
                    cur_len = 0
            if best_len >= 5:
                observed_quiet = [best_start, (best_start + best_len) % 24]

        # Pick earliest morning active hour between 06..11 if enough data, else config default
        suggested_briefing = str(self.config.morning_briefing_time or "08:30")
        if total >= 12:
            morning_hits = [h for h in range(6, 12) if hour_counts[h] > 0]
            if morning_hits:
                suggested_briefing = f"{morning_hits[0]:02d}:15"

        lengths.sort()
        median_len = lengths[len(lengths) // 2] if lengths else 0
        if median_len < 60:
            style_hint = "concise"
        elif median_len > 220:
            style_hint = "detailed"
        else:
            style_hint = "balanced"

        pref_channel = max(channel_counts.items(), key=lambda kv: kv[1])[0] if channel_counts else "telegram"
        telemetry = {
            "sample_count": total,
            "active_hours": active_hours,
            "quiet_hours": self._quiet_hours(),
            "observed_quiet_hours": observed_quiet,
            "suggested_briefing_time": suggested_briefing,
            "preferred_channel": pref_channel,
            "style_hint": style_hint,
            "voice_ratio": round(voice_count / max(1, total), 2),
            "last_creator_at": str(rows[0].get("created_at") or ""),
        }
        saved = self._save_part(being_id, telemetry=telemetry, through_id=rows[0]["id"])
        if not saved:
            # Another writer may already have published a newer sample.
            row = self.store.query_one("SELECT telemetry FROM creator_habits WHERE being_id=?", (being_id,))
            if self.config.life_partner_mode and row:
                return json.loads(row["telemetry"] or "{}")
            return {}
        return telemetry

    def _save_part(
        self,
        being_id: str,
        *,
        telemetry: dict[str, Any] | None = None,
        profile: dict[str, Any] | None = None,
        through_id: int | None = None,
    ) -> bool:
        if telemetry is None and profile is None:
            return False
        with self.store.tx() as c:
            self.config.refresh()
            if not self.config.life_partner_mode:
                return False
            # Compute outside the write lock. Once the sliding sample fills
            # up, neither its size nor a seconds-resolution time orders it.
            if through_id is not None and c.execute(
                "SELECT 1 FROM messages WHERE id>? AND recipient_id=? AND recipient_type='being' "
                "AND sender_type='creator' AND habit_eligible=1 LIMIT 1", (through_id, being_id),
            ).fetchone():
                return False
            now = utc_now()
            if telemetry is not None and profile is not None:
                c.execute(
                    "INSERT INTO creator_habits(being_id, telemetry, profile, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(being_id) DO UPDATE SET telemetry = excluded.telemetry, profile = excluded.profile, updated_at = excluded.updated_at",
                    (being_id, json.dumps(telemetry, ensure_ascii=False), json.dumps(profile, ensure_ascii=False), now),
                )
            elif telemetry is not None:
                c.execute(
                    "INSERT INTO creator_habits(being_id, telemetry, profile, updated_at) VALUES (?, ?, '{}', ?) "
                    "ON CONFLICT(being_id) DO UPDATE SET telemetry = excluded.telemetry, updated_at = excluded.updated_at",
                    (being_id, json.dumps(telemetry, ensure_ascii=False), now),
                )
            else:
                c.execute(
                    "INSERT INTO creator_habits(being_id, telemetry, profile, updated_at) VALUES (?, '{}', ?, ?) "
                    "ON CONFLICT(being_id) DO UPDATE SET profile = excluded.profile, updated_at = excluded.updated_at",
                    (being_id, json.dumps(profile, ensure_ascii=False), now),
                )

        return True

    def get_snapshot(self, being_id: str, *, refresh_telemetry: bool = False) -> dict[str, Any]:
        self.config.refresh()
        if not self.config.life_partner_mode:
            return {"telemetry": {}, "profile": {}, "updated_at": ""}
        if refresh_telemetry:
            self.compute_telemetry(being_id)
        row = self.store.query_one("SELECT telemetry, profile, updated_at FROM creator_habits WHERE being_id = ?", (being_id,))
        self.config.refresh()
        if not self.config.life_partner_mode:
            return {"telemetry": {}, "profile": {}, "updated_at": ""}
        if not row:
            tel = self.compute_telemetry(being_id)
            return {"telemetry": tel, "profile": {}, "updated_at": utc_now()}
        try:
            tel = json.loads(row["telemetry"] or "{}")
        except Exception:
            tel = {}
        try:
            prof = json.loads(row["profile"] or "{}")
        except Exception:
            prof = {}
        # Cached telemetry can predate an edit or contain older inferred hours.
        tel["quiet_hours"] = self._quiet_hours()
        return {"telemetry": tel, "profile": prof, "updated_at": row["updated_at"]}

    def update_dialectical_profile(self, being_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        """Merge DREAM's dialectical observations (routines, preferences, life_priorities, open_hypotheses)."""
        if not isinstance(updates, dict):
            return {}
        if not self.config.life_partner_mode:
            return {}
        prof: dict[str, Any] = {}
        over: dict[str, list[str]] = {}

        def _merge_list(key: str, cap: int = 8, *, allow_clear: bool = False) -> None:
            if key not in updates:
                return
            raw = updates.get(key)
            if raw is None:
                return
            cleaned, old = [cut_short(text, 200) for text in texts_in(raw) if not _says_nothing(text) and text not in over.get(key, ())], prof.get(key, [])
            # Many models name only what is new. A list takes the place of the old one if it repeats most of it, or if there is nothing new in it.
            missing = [text for text in old if not any(_alike(text, new) for new in cleaned)]
            if cleaned and (not isinstance(raw, list) or 2 * len(missing) >= len(old) and (len(cleaned) == 1 or not set(cleaned) <= set(old))):  # a single one ends nothing: `no_longer` is there for that
                cleaned += missing
            if cleaned or allow_clear and raw == []:
                # The newest stand first, wherever the night has written them, so that there is always room for them and the oldest go.
                news = lambda text: 0 if text in old else 1 if any(_alike(text, known) for known in old) else 2  # noqa: E731
                prof[key] = sorted(dict.fromkeys(cleaned), key=news, reverse=True)[:cap]

        # Read and write under one lock, or the slower of two writers undoes the other.
        with self.store.tx():
            prof.update(self.get_snapshot(being_id).get("profile") or {})
            known = {key: [text for text in entries if not _says_nothing(text)] for key, entries in prof.items() if isinstance(entries, list)}  # earlier builds have saved some of these
            for ended in texts_in(updates.get("no_longer")):  # only of what the home knew before: what has taken its place is said in much the same words
                same = any(_same(text, ended) for entries in known.values() for text in entries)
                for key, entries in known.items():
                    over.setdefault(key, []).extend(text for text in entries if (_same if same else _alike)(text, ended))
            prof.update({key: [text for text in entries if text not in over.get(key, ())] for key, entries in known.items()})
            _merge_list("routines", 6)
            _merge_list("preferences", 6)
            _merge_list("life_priorities", 6)
            _merge_list("open_hypotheses", 4, allow_clear=True)
            self._save_part(being_id, profile=prof)
        return prof

    def is_quiet_hours(self, being_id: str, *, now_local: datetime | None = None) -> bool:
        now = now_local if now_local is not None else datetime.now(self.config.get_timezone())
        # Explicit config quiet hours ALWAYS take precedence for safety
        if _hour_in_range(now.hour, int(self.config.quiet_hours_start), int(self.config.quiet_hours_end)):
            return True
        return False

    def quiet_until(self, being_id: str, *, now_local: datetime) -> datetime | None:
        """When the quiet hours end that have begun already, or None outside of them."""
        if not self.is_quiet_hours(being_id, now_local=now_local):
            return None
        end = now_local.replace(hour=self._quiet_hours()[1], minute=0, second=0, microsecond=0)
        return end if end > now_local else end + timedelta(days=1)

    def format_wake_hint(self, being_id: str) -> str:
        start, end = self._quiet_hours()
        quiet = f"{start:02d}:00–{end:02d}:00" if start != end else "off"
        lines = [f"- Configured quiet hours: {quiet}."]
        if not self.config.life_partner_mode:  # he has entered these himself, everything else is what the home has observed
            return lines[0]
        snap = self.get_snapshot(being_id)
        tel = snap.get("telemetry") or {}
        prof = snap.get("profile") or {}
        if int(tel.get("sample_count") or 0) >= 3:
            bits = [
                f"preferred channel: {tel.get('preferred_channel', 'telegram')}",
                f"typical message style: {tel.get('style_hint', 'balanced')}",
            ]
            if float(tel.get("voice_ratio") or 0.0) >= 0.35:
                bits.append("often uses voice notes")
            lines.append("- Observed rhythm: " + "; ".join(bits) + ".")
        if prof.get("routines"):
            lines.append("- Routines: " + "; ".join(prof["routines"]))
        if prof.get("life_priorities"):
            lines.append("- Active life priorities: " + "; ".join(prof["life_priorities"]))
        if prof.get("preferences"):
            lines.append("- Preferences: " + "; ".join(prof["preferences"]))
        if prof.get("open_hypotheses"):
            lines.append("- Open hypotheses to verify gently: " + "; ".join(prof["open_hypotheses"]))
        return "\n".join(lines)
