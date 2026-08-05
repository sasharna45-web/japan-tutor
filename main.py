"""Telegram JLPT N5 tutor bot: Course, SRS cards, Ollama simulator, progress."""

from __future__ import annotations

import json
import logging
import os
import random
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from ollama import AsyncClient as OllamaClient
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
KB_PATH = BASE_DIR / "japan" / "jlpt_n5_kb.json"
DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "user_progress.db")))

PRIORITY_TAGS = {"#core", "#travel", "#shopping", "#food"}
VOCAB_PER_LESSON = 5
TOTAL_LESSONS = 100
SRS_BATCH = 15
DEFAULT_OLLAMA_MODEL = "qwen2.5:14b"
EXAM_TURNS = 5
TRIP_DATE = date.fromisoformat(os.getenv("TRIP_DATE", "2026-09-09"))

BTN_COURSE = "📚 Курс N5"
BTN_SRS = "🎴 Повторение (SRS)"
BTN_SIM = "💬 Симулятор"
BTN_EXAM = "🎯 Финальный тест"
BTN_STATS = "📊 Мой прогресс"
BTN_SIM_NEW = "▶ Новая сцена"
BTN_SIM_STOP = "⏹ Стоп"
BTN_EXAM_FINISH = "✅ Сдать сейчас"
BTN_BACK_MENU = "🏠 В меню"

MENU_BUTTONS = {BTN_COURSE, BTN_SRS, BTN_SIM, BTN_EXAM, BTN_STATS}
SIM_BUTTONS = {BTN_SIM_NEW, BTN_SIM_STOP, BTN_BACK_MENU}
EXAM_BUTTONS = {BTN_EXAM_FINISH, BTN_BACK_MENU}
CONTROL_BUTTONS = MENU_BUTTONS | SIM_BUTTONS | EXAM_BUTTONS

CALLBACK_SHOW = "srs:show"
CALLBACK_AGAIN = "srs:again"
CALLBACK_HARD = "srs:hard"
CALLBACK_GOOD = "srs:good"
CALLBACK_EASY = "srs:easy"
CALLBACK_SKIP = "srs:skip"
CALLBACK_NEXT = "srs:next"
CALLBACK_BATCH = "srs:batch"
CALLBACK_MENU = "srs:menu"
SRS_GRADE_CALLBACKS = {CALLBACK_AGAIN, CALLBACK_HARD, CALLBACK_GOOD, CALLBACK_EASY}
COURSE_QUIZ_GRADES = {
    "course:quiz_again",
    "course:quiz_hard",
    "course:quiz_good",
    "course:quiz_easy",
}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


@dataclass
class Card:
    item_type: str  # vocabulary | grammar | travel | emergency
    item_id: str
    front_ja: str
    tags: list[str]
    answer_text: str
    reverse: bool = False


PHRASE_TYPES = {"travel", "emergency"}
CARD_KIND = {
    "vocabulary": "Слово",
    "grammar": "Грамматика",
    "travel": "Фраза · поездка",
    "emergency": "Фраза · срочно",
}


def load_kb() -> dict[str, Any]:
    with KB_PATH.open(encoding="utf-8") as f:
        return json.load(f)


def connect_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with connect_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS progress (
                user_id INTEGER NOT NULL,
                item_type TEXT NOT NULL,
                item_id TEXT NOT NULL,
                easiness REAL NOT NULL DEFAULT 2.5,
                interval_days INTEGER NOT NULL DEFAULT 0,
                repetitions INTEGER NOT NULL DEFAULT 0,
                next_review TEXT NOT NULL,
                total_reviews INTEGER NOT NULL DEFAULT 0,
                correct INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, item_type, item_id)
            );
            -- Ghost rows: shown in SRS but never graded → inflate due.
            DELETE FROM progress WHERE total_reviews = 0;


            CREATE TABLE IF NOT EXISTS user_state (
                user_id INTEGER PRIMARY KEY,
                mode TEXT NOT NULL DEFAULT 'menu',
                current_type TEXT,
                current_id TEXT,
                sim_history TEXT
            );

            CREATE TABLE IF NOT EXISTS course_progress (
                user_id INTEGER PRIMARY KEY,
                lesson_index INTEGER NOT NULL DEFAULT 0,
                study_pos INTEGER NOT NULL DEFAULT 0,
                phase TEXT NOT NULL DEFAULT 'study',
                quiz_wrong TEXT NOT NULL DEFAULT '[]'
            );
            """
        )


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [BTN_COURSE],
            [BTN_SRS],
            [BTN_SIM, BTN_EXAM],
            [BTN_STATS],
        ],
        resize_keyboard=True,
    )


def simulator_keyboard() -> ReplyKeyboardMarkup:
    """Keyboard while inside a live scene."""
    return ReplyKeyboardMarkup(
        [
            [BTN_SIM_NEW, BTN_SIM_STOP],
            [BTN_BACK_MENU],
        ],
        resize_keyboard=True,
    )


def exam_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [BTN_EXAM_FINISH],
            [BTN_BACK_MENU],
        ],
        resize_keyboard=True,
    )


def set_mode(
    user_id: int,
    mode: str,
    current_type: str | None = None,
    current_id: str | None = None,
    sim_history: list[dict[str, str]] | None = None,
) -> None:
    history_json = json.dumps(sim_history or [], ensure_ascii=False)
    with connect_db() as conn:
        conn.execute(
            """
            INSERT INTO user_state (user_id, mode, current_type, current_id, sim_history)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                mode=excluded.mode,
                current_type=excluded.current_type,
                current_id=excluded.current_id,
                sim_history=excluded.sim_history
            """,
            (user_id, mode, current_type, current_id, history_json),
        )


def get_state(user_id: int) -> sqlite3.Row:
    with connect_db() as conn:
        row = conn.execute(
            "SELECT * FROM user_state WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row:
            return row
        conn.execute(
            "INSERT INTO user_state (user_id, mode, sim_history) VALUES (?, 'menu', '[]')",
            (user_id,),
        )
        return conn.execute(
            "SELECT * FROM user_state WHERE user_id = ?",
            (user_id,),
        ).fetchone()


def get_course(user_id: int) -> sqlite3.Row:
    with connect_db() as conn:
        row = conn.execute(
            "SELECT * FROM course_progress WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row:
            return row
        conn.execute(
            """
            INSERT INTO course_progress (user_id, lesson_index, study_pos, phase, quiz_wrong)
            VALUES (?, 0, 0, 'study', '[]')
            """,
            (user_id,),
        )
        return conn.execute(
            "SELECT * FROM course_progress WHERE user_id = ?",
            (user_id,),
        ).fetchone()


def save_course(
    user_id: int,
    *,
    lesson_index: int | None = None,
    study_pos: int | None = None,
    phase: str | None = None,
    quiz_wrong: list[str] | None = None,
) -> None:
    cur = get_course(user_id)
    li = cur["lesson_index"] if lesson_index is None else lesson_index
    sp = cur["study_pos"] if study_pos is None else study_pos
    ph = cur["phase"] if phase is None else phase
    qw = cur["quiz_wrong"] if quiz_wrong is None else json.dumps(quiz_wrong, ensure_ascii=False)
    with connect_db() as conn:
        conn.execute(
            """
            INSERT INTO course_progress (user_id, lesson_index, study_pos, phase, quiz_wrong)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                lesson_index=excluded.lesson_index,
                study_pos=excluded.study_pos,
                phase=excluded.phase,
                quiz_wrong=excluded.quiz_wrong
            """,
            (user_id, li, sp, ph, qw),
        )


def ensure_progress_row(user_id: int, item_type: str, item_id: str) -> None:
    today = date.today().isoformat()
    with connect_db() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO progress
                (user_id, item_type, item_id, next_review)
            VALUES (?, ?, ?, ?)
            """,
            (user_id, item_type, item_id, today),
        )


def get_due_keys(user_id: int) -> set[tuple[str, str]]:
    today = date.today().isoformat()
    with connect_db() as conn:
        rows = conn.execute(
            """
            SELECT item_type, item_id FROM progress
            WHERE user_id = ? AND next_review <= ?
            """,
            (user_id, today),
        ).fetchall()
    return {(r["item_type"], r["item_id"]) for r in rows}


def _freq_key(item: dict[str, Any]) -> int:
    raw = item.get("freq", 9999)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 9999


def vocab_priority_key(v: dict[str, Any]) -> tuple[int, int, int]:
    """Priority tags first, then higher frequency (lower freq#), then id."""
    tags = set(v.get("tags") or [])
    has_prio = 0 if PRIORITY_TAGS & tags else 1
    return (has_prio, _freq_key(v), int(v["id"][1:]))


def grammar_priority_key(g: dict[str, Any]) -> tuple[int, int]:
    tags = set(g.get("tags") or [])
    has_prio = 0 if PRIORITY_TAGS & tags else 1
    return (has_prio, int(g["id"][1:]))


def escape_md(text: Any) -> str:
    """Escape Telegram legacy Markdown in KB / free text."""
    s = str(text or "")
    return (
        s.replace("\\", "\\\\")
        .replace("_", "\\_")
        .replace("*", "\\*")
        .replace("`", "\\`")
        .replace("[", "\\[")
    )


async def edit_message(
    query: Any,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "Markdown",
) -> None:
    """edit_message_text with fallback if Markdown entities break."""
    try:
        await query.edit_message_text(
            text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )
    except BadRequest as exc:
        err = str(exc).lower()
        if "message is not modified" in err:
            return
        if parse_mode and ("can't parse" in err or "entities" in err):
            await query.edit_message_text(text, reply_markup=reply_markup)
            return
        raise


def vocab_to_card(v: dict[str, Any], *, reverse: bool = False) -> Card:
    tags = list(v.get("tags") or [])
    kanji = (v.get("kanji") or "").strip()
    kana = (v.get("kana") or "").strip()
    ja_front = kanji if kanji and kanji != "-" else kana
    if reverse:
        front = (
            f"{escape_md(v.get('translation_ru', ''))}\n"
            f"_{escape_md(v.get('example_ru', ''))}_"
        )
        answer = (
            f"📖 *{escape_md(v['id'])}* · RU→JA\n"
            f"Японский: {escape_md(kanji or '-')} / "
            f"{escape_md(kana)}\n"
            f"Ромадзи: `{escape_md(v.get('romaji', ''))}`\n"
            f"POS: {escape_md(v.get('pos', ''))}\n"
            f"Пример: {escape_md(v.get('example_ja', ''))}\n"
            f"→ {escape_md(v.get('example_ru', ''))}"
        )
    else:
        front = f"{escape_md(ja_front)}\n{escape_md(kana)}" if kanji and kanji != "-" else escape_md(kana)
        answer = (
            f"📖 *{escape_md(v['id'])}*\n"
            f"Перевод: {escape_md(v.get('translation_ru', ''))}\n"
            f"Ромадзи: `{escape_md(v.get('romaji', ''))}`\n"
            f"POS: {escape_md(v.get('pos', ''))}\n"
            f"Пример: {escape_md(v.get('example_ja', ''))}\n"
            f"→ {escape_md(v.get('example_ru', ''))}"
        )
    return Card("vocabulary", v["id"], front, tags, answer, reverse=reverse)


def grammar_to_card(g: dict[str, Any]) -> Card:
    tags = list(g.get("tags") or [])
    front = escape_md(g.get("construction", g["id"]))
    error = escape_md(g.get("common_error") or "—")
    answer = (
        f"📖 *{escape_md(g['id'])}*\n"
        f"Значение: {escape_md(g.get('meaning', ''))}\n"
        f"Правило: {escape_md(g.get('rule', ''))}\n"
        f"Пример: {escape_md(g.get('example_ja', ''))}\n"
        f"→ {escape_md(g.get('example_ru', ''))}\n"
        f"⚠️ Типичная ошибка: {error}"
    )
    return Card("grammar", g["id"], front, tags, answer, reverse=False)


def phrase_to_card(
    section: str,
    p: dict[str, Any],
    *,
    reverse: bool = False,
) -> Card:
    """Travel / emergency phrase card."""
    tags = [f"#{section}", "#travel"]
    situation = escape_md(p.get("situation", ""))
    ja = escape_md(p.get("phrase_ja") or p.get("kanji_kana") or "")
    reading = escape_md(p.get("kanji_kana") or "")
    ru = escape_md(p.get("translation_ru", ""))
    romaji = escape_md(p.get("romaji", ""))
    if reverse:
        front = f"{ru}\n_Ситуация: {situation}_"
        answer = (
            f"📖 *{escape_md(p['id'])}* · RU→JA\n"
            f"Японский: {ja}\n"
            f"Чтение: {reading}\n"
            f"Ромадзи: `{romaji}`\n"
            f"Ситуация: {situation}"
        )
    else:
        front = f"{ja}\n_{situation}_"
        answer = (
            f"📖 *{escape_md(p['id'])}*\n"
            f"Перевод: {ru}\n"
            f"Чтение: {reading}\n"
            f"Ромадзи: `{romaji}`\n"
            f"Ситуация: {situation}"
        )
    return Card(section, p["id"], front, tags, answer, reverse=reverse)


def list_phrases(kb: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for section in ("travel", "emergency"):
        for item in kb.get(section, []):
            out.append((section, item))
    return out


def build_lesson(kb: dict[str, Any], lesson_index: int) -> list[Card]:
    """Lesson = 5 vocab + grammar (0–59) or travel phrase (60+)."""
    if lesson_index < 0 or lesson_index >= TOTAL_LESSONS:
        return []
    vocab = sorted(kb.get("vocabulary", []), key=vocab_priority_key)
    grammar = sorted(kb.get("grammar", []), key=grammar_priority_key)
    start = lesson_index * VOCAB_PER_LESSON
    chunk = vocab[start : start + VOCAB_PER_LESSON]
    cards = [vocab_to_card(v) for v in chunk]
    if lesson_index < len(grammar):
        cards.append(grammar_to_card(grammar[lesson_index]))
    else:
        phrases = list_phrases(kb)
        pi = lesson_index - len(grammar)
        if 0 <= pi < len(phrases):
            section, item = phrases[pi]
            cards.append(phrase_to_card(section, item))
    return cards


def lesson_title(kb: dict[str, Any], lesson_index: int) -> str:
    cards = build_lesson(kb, lesson_index)
    if not cards:
        return "Курс завершён 🎉"
    g = next((c for c in cards if c.item_type == "grammar"), None)
    ph = next((c for c in cards if c.item_type in PHRASE_TYPES), None)
    if g:
        extra = f" + грамматика `{g.item_id}`"
    elif ph:
        extra = f" + фраза поездки `{ph.item_id}`"
    else:
        extra = " (только слова)"
    return (
        f"Урок *{lesson_index + 1}/{TOTAL_LESSONS}* · "
        f"{VOCAB_PER_LESSON} слов{extra}"
    )


def unlocked_cards(kb: dict[str, Any], user_id: int) -> list[Card]:
    """Cards from completed course lessons only (lesson_index = next lesson)."""
    course = get_course(user_id)
    lesson_i = int(course["lesson_index"])
    seen: dict[tuple[str, str], Card] = {}
    for i in range(max(0, lesson_i)):
        for card in build_lesson(kb, i):
            seen[(card.item_type, card.item_id)] = card
    return list(seen.values())


def pick_card(
    kb: dict[str, Any],
    user_id: int,
    *,
    buried: set[tuple[str, str]] | None = None,
) -> Card | None:
    """Due unlocked cards only. Prefer leeches, then priority tags. No random new."""
    buried = buried or set()
    unlocked = unlocked_cards(kb, user_id)
    if not unlocked:
        return None

    due = get_due_keys(user_id)
    due_cards = [
        c
        for c in unlocked
        if (c.item_type, c.item_id) in due and (c.item_type, c.item_id) not in buried
    ]
    if not due_cards:
        return None

    leech_keys = {
        (r["item_type"], r["item_id"]) for r in get_leeches(user_id, limit=50)
    }
    leech_due = [c for c in due_cards if (c.item_type, c.item_id) in leech_keys]
    pool = leech_due or due_cards
    prio = [c for c in pool if PRIORITY_TAGS & set(c.tags)]
    return random.choice(prio or pool)


def trip_days_left() -> int:
    return (TRIP_DATE - date.today()).days


def cap_interval_for_trip(interval: int) -> int:
    """Soft cap near the trip; early on — normal SM-2 intervals."""
    days_left = trip_days_left()
    if days_left <= 0:
        return interval
    if days_left > 21:
        return interval
    # Last 3 weeks: don't collapse everything to «tomorrow».
    return min(interval, max(2, days_left // 3))


def apply_srs(user_id: int, item_type: str, item_id: str, grade: str) -> int:
    """SM-2-like schedule capped by trip date. grade: again|hard|good|easy."""
    ensure_progress_row(user_id, item_type, item_id)
    with connect_db() as conn:
        row = conn.execute(
            """
            SELECT * FROM progress
            WHERE user_id = ? AND item_type = ? AND item_id = ?
            """,
            (user_id, item_type, item_id),
        ).fetchone()

        easiness = float(row["easiness"])
        interval = int(row["interval_days"])
        reps = int(row["repetitions"])
        total = int(row["total_reviews"]) + 1
        correct = int(row["correct"])

        if grade == "again":
            reps = 0
            interval = 0
            easiness = max(1.3, easiness - 0.2)
        elif grade == "hard":
            # Не считаем успехом: иначе «Трудно»×10 никогда не станет leech
            if reps == 0:
                interval = 1
            else:
                interval = max(1, round(interval * 1.2))
            reps += 1
            easiness = max(1.3, easiness - 0.05)
        elif grade == "easy":
            correct += 1
            if reps == 0:
                interval = 2
            elif reps == 1:
                interval = 4
            else:
                interval = max(1, round(interval * easiness * 1.3))
            reps += 1
            easiness = min(3.0, easiness + 0.15)
        else:  # good
            correct += 1
            if reps == 0:
                interval = 1
            elif reps == 1:
                interval = 3
            else:
                interval = max(1, round(interval * easiness))
            reps += 1
            easiness = min(3.0, easiness + 0.1)

        if grade != "again":
            interval = cap_interval_for_trip(interval)

        next_review = (date.today() + timedelta(days=interval)).isoformat()
        conn.execute(
            """
            UPDATE progress
            SET easiness = ?, interval_days = ?, repetitions = ?,
                next_review = ?, total_reviews = ?, correct = ?
            WHERE user_id = ? AND item_type = ? AND item_id = ?
            """,
            (
                easiness,
                interval,
                reps,
                next_review,
                total,
                correct,
                user_id,
                item_type,
                item_id,
            ),
        )
    return interval


def get_review_count(user_id: int, item_type: str, item_id: str) -> int:
    with connect_db() as conn:
        row = conn.execute(
            """
            SELECT total_reviews FROM progress
            WHERE user_id = ? AND item_type = ? AND item_id = ?
            """,
            (user_id, item_type, item_id),
        ).fetchone()
    return int(row["total_reviews"]) if row else 0


def should_reverse_card(user_id: int, item_type: str, item_id: str) -> bool:
    """After first SRS sighting, ~50% of vocab/phrase reviews are RU→JA."""
    if item_type not in ({"vocabulary"} | PHRASE_TYPES):
        return False
    if get_review_count(user_id, item_type, item_id) < 1:
        return False
    return random.random() < 0.5


def get_leeches(user_id: int, limit: int = 8) -> list[sqlite3.Row]:
    with connect_db() as conn:
        return conn.execute(
            """
            SELECT item_type, item_id, total_reviews, correct, easiness
            FROM progress
            WHERE user_id = ?
              AND total_reviews > 3
              AND (correct * 1.0 / total_reviews) < 0.4
            ORDER BY (correct * 1.0 / total_reviews) ASC, total_reviews DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()


def get_weak_vocab(kb: dict[str, Any], user_id: int, limit: int = 5) -> list[str]:
    """Weak / due vocabulary labels for simulator prompts."""
    today = date.today().isoformat()
    with connect_db() as conn:
        rows = conn.execute(
            """
            SELECT item_id, easiness, next_review
            FROM progress
            WHERE user_id = ? AND item_type = 'vocabulary'
            ORDER BY
              CASE WHEN next_review <= ? THEN 0 ELSE 1 END,
              easiness ASC,
              next_review ASC
            LIMIT ?
            """,
            (user_id, today, limit * 3),
        ).fetchall()

    by_id = {v["id"]: v for v in kb.get("vocabulary", [])}
    labels: list[str] = []
    for row in rows:
        v = by_id.get(row["item_id"])
        if not v:
            continue
        ja = v.get("kana") or v.get("kanji") or v["id"]
        labels.append(
            f"{ja} / {v.get('romaji', '')} ({v.get('translation_ru', '')})"
        )
        if len(labels) >= limit:
            break
    return labels


def progress_bar(pct: float, width: int = 10) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = round(width * pct / 100)
    return "▓" * filled + "░" * (width - filled)


def count_due(user_id: int) -> int:
    today = date.today().isoformat()
    with connect_db() as conn:
        return int(
            conn.execute(
                """
                SELECT COUNT(*) AS n FROM progress
                WHERE user_id = ? AND next_review <= ?
                """,
                (user_id, today),
            ).fetchone()["n"]
        )


def count_due_unlocked(kb: dict[str, Any], user_id: int) -> int:
    """Due among cards unlocked by completed lessons (honest study queue)."""
    due = get_due_keys(user_id)
    unlocked = {(c.item_type, c.item_id) for c in unlocked_cards(kb, user_id)}
    return len(due & unlocked)


def stats_action_keyboard(due: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if due:
        rows.append(
            [
                InlineKeyboardButton(
                    f"🎴 Повторить сейчас ({due})",
                    callback_data=CALLBACK_BATCH,
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton("📚 Продолжить курс", callback_data="course:continue")]
    )
    return InlineKeyboardMarkup(rows)


def progress_stats(user_id: int, kb: dict[str, Any] | None = None) -> tuple[str, int]:
    today = date.today().isoformat()
    course = get_course(user_id)
    lesson_i = int(course["lesson_index"])
    pct = min(100.0, lesson_i / TOTAL_LESSONS * 100)
    days_left = trip_days_left()
    remaining_lessons = max(0, TOTAL_LESSONS - lesson_i)
    projected_one_per_day = min(TOTAL_LESSONS, lesson_i + max(days_left, 0))
    need_per_day = (
        remaining_lessons / days_left if days_left > 0 else float(remaining_lessons)
    )

    with connect_db() as conn:
        total = conn.execute(
            "SELECT COUNT(*) AS n FROM progress WHERE user_id = ?",
            (user_id,),
        ).fetchone()["n"]
        due_raw = conn.execute(
            """
            SELECT COUNT(*) AS n FROM progress
            WHERE user_id = ? AND next_review <= ?
            """,
            (user_id, today),
        ).fetchone()["n"]
        reviews = conn.execute(
            """
            SELECT COALESCE(SUM(total_reviews), 0) AS n,
                   COALESCE(SUM(correct), 0) AS c
            FROM progress WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()
        by_type = conn.execute(
            """
            SELECT item_type, COUNT(*) AS n FROM progress
            WHERE user_id = ?
            GROUP BY item_type
            """,
            (user_id,),
        ).fetchall()

    total_reviews = int(reviews["n"])
    correct = int(reviews["c"])
    acc = (correct / total_reviews * 100) if total_reviews else 0.0
    leeches = get_leeches(user_id)
    due = count_due_unlocked(kb, user_id) if kb is not None else int(due_raw)
    batch = min(SRS_BATCH, due) if due else SRS_BATCH

    if days_left > 0:
        trip_line = f"До поездки: *{days_left}* дн. (`{TRIP_DATE.isoformat()}`)"
    elif days_left == 0:
        trip_line = f"Поездка *сегодня* (`{TRIP_DATE.isoformat()}`)"
    else:
        trip_line = f"Дата поездки прошла (`{TRIP_DATE.isoformat()}`)"

    lines = [
        "📊 *Твой прогресс*",
        "",
        "✈️ *Поездка*",
        trip_line,
        f"При 1 уроке/день к дате будет ≈ *{projected_one_per_day}/{TOTAL_LESSONS}*",
        (
            f"Чтобы успеть всё: ≈ *{need_per_day:.1f}* урока/день "
            f"(осталось {remaining_lessons})"
            if days_left > 0
            else f"Осталось уроков: *{remaining_lessons}*"
        ),
        "",
        "📚 *Курс N5*",
        f"`{progress_bar(pct)}` {pct:.0f}%",
        f"Урок: *{min(lesson_i + 1, TOTAL_LESSONS)}/{TOTAL_LESSONS}* "
        f"(пройдено {lesson_i})",
        f"Фаза текущего урока: `{course['phase']}`",
        "",
        "🎴 *SRS*",
        f"Карточек в SRS: *{total}*",
        f"К повторению (пройденные уроки): *{due}*",
        f"Сессия: пачками по *{SRS_BATCH}* "
        f"(сейчас удобно взять *{batch}*)",
        f"Всего ответов: *{total_reviews}* "
        f"(уверенно {correct}, {acc:.0f}%)",
    ]
    if leeches:
        lines.append("")
        lines.append("🔴 *Проблемные карточки:*")
        for row in leeches:
            acc_i = int(row["correct"]) / int(row["total_reviews"]) * 100
            lines.append(
                f"• `{row['item_id']}` — {acc_i:.0f}% "
                f"({row['correct']}/{row['total_reviews']})"
            )
    if by_type:
        lines.append("")
        lines.append("По разделам SRS:")
        type_labels = {
            "vocabulary": "слова",
            "grammar": "грамматика",
            "travel": "фразы поездки",
            "emergency": "срочные фразы",
        }
        for row in by_type:
            label = type_labels.get(row["item_type"], row["item_type"])
            lines.append(f"• {label}: {row['n']}")
    else:
        lines.append("\nSRS пока пуст — пройди урок курса 📚")
    return "\n".join(lines), due


def find_card(
    kb: dict[str, Any],
    item_type: str,
    item_id: str,
    *,
    reverse: bool = False,
) -> Card | None:
    if item_type == "vocabulary":
        for item in kb.get("vocabulary", []):
            if item["id"] == item_id:
                return vocab_to_card(item, reverse=reverse)
        return None
    if item_type == "grammar":
        for item in kb.get("grammar", []):
            if item["id"] == item_id:
                return grammar_to_card(item)
        return None
    if item_type in PHRASE_TYPES:
        for item in kb.get(item_type, []):
            if item["id"] == item_id:
                return phrase_to_card(item_type, item, reverse=reverse)
        return None
    return None


def card_kind(card: Card) -> str:
    return CARD_KIND.get(card.item_type, card.item_type)


def format_front(card: Card) -> str:
    tags = " ".join(card.tags) if card.tags else "—"
    kind = card_kind(card)
    if card.reverse:
        hint = "_Вспомни японское (и чтение)._"
        direction = " · RU→JA"
    else:
        hint = "_Вспомни перевод._"
        direction = ""
    return (
        f"🎴 *{kind}* `{card.item_id}`{direction}\n\n"
        f"{card.front_ja}\n\n"
        f"🏷 {tags}\n\n"
        f"{hint}"
    )


def format_study(
    card: Card,
    lesson_index: int,
    pos: int,
    total: int,
    *,
    revealed: bool = False,
) -> str:
    kind = card_kind(card)
    body = (
        f"{card.front_ja}\n\n{card.answer_text}"
        if revealed
        else f"{card.front_ja}\n\n_Сначала вспомни, потом открой ответ._"
    )
    return (
        f"📚 Урок {lesson_index + 1}/{TOTAL_LESSONS} · изучение "
        f"{pos + 1}/{total}\n"
        f"*{kind}* `{card.item_id}`\n\n"
        f"{body}"
    )


def quiz_card_for_pos(cards: list[Card], pos: int, kb: dict[str, Any]) -> Card:
    """Alternate RU→JA for vocab/phrases on odd quiz positions."""
    card = cards[pos]
    if card.item_type in ({"vocabulary"} | PHRASE_TYPES) and pos % 2 == 1:
        rev = find_card(kb, card.item_type, card.item_id, reverse=True)
        if rev:
            return rev
    return card


def remedial_cards(kb: dict[str, Any], wrong_keys: list[str]) -> list[Card]:
    out: list[Card] = []
    for key in wrong_keys:
        if ":" not in key:
            continue
        item_type, item_id = key.split(":", 1)
        card = find_card(kb, item_type, item_id)
        if card:
            out.append(card)
    return out


def show_answer_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("👀 Показать ответ", callback_data=CALLBACK_SHOW)]]
    )


def rate_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔁 Снова", callback_data=CALLBACK_AGAIN),
                InlineKeyboardButton("😓 Трудно", callback_data=CALLBACK_HARD),
            ],
            [
                InlineKeyboardButton("✅ Хорошо", callback_data=CALLBACK_GOOD),
                InlineKeyboardButton("⚡ Легко", callback_data=CALLBACK_EASY),
            ],
            [InlineKeyboardButton("⏭ Пропустить", callback_data=CALLBACK_SKIP)],
        ]
    )


def after_rate_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("➡️ Следующая", callback_data=CALLBACK_NEXT)],
            [InlineKeyboardButton("🏠 В меню", callback_data=CALLBACK_MENU)],
        ]
    )


def course_hub_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("▶ Продолжить", callback_data="course:continue")],
            [InlineKeyboardButton("🔄 С начала урока", callback_data="course:restart")],
            [InlineKeyboardButton("🏠 В меню", callback_data="course:menu")],
        ]
    )


def study_keyboard(*, revealed: bool = False) -> InlineKeyboardMarkup:
    if not revealed:
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("👀 Показать ответ", callback_data="course:study_show")],
                [InlineKeyboardButton("🏠 В меню", callback_data="course:menu")],
            ]
        )
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("👌 Понял → дальше", callback_data="course:study_next")],
            [InlineKeyboardButton("🏠 В меню", callback_data="course:menu")],
        ]
    )


def course_quiz_show_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("👀 Показать ответ", callback_data="course:quiz_show")]]
    )


def course_quiz_rate_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔁 Снова", callback_data="course:quiz_again"),
                InlineKeyboardButton("😓 Трудно", callback_data="course:quiz_hard"),
            ],
            [
                InlineKeyboardButton("✅ Хорошо", callback_data="course:quiz_good"),
                InlineKeyboardButton("⚡ Легко", callback_data="course:quiz_easy"),
            ],
        ]
    )


def course_done_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("➡ Следующий урок", callback_data="course:continue")],
            [InlineKeyboardButton("🎴 В повторение SRS", callback_data="course:to_srs")],
            [InlineKeyboardButton("🏠 В меню", callback_data="course:menu")],
        ]
    )


async def start_card_session(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    edit: bool = False,
    new_batch: bool = False,
) -> None:
    kb: dict[str, Any] = context.application.bot_data["kb"]
    user_id = update.effective_user.id

    if new_batch or context.user_data.get("srs_left") is None:
        context.user_data["srs_left"] = SRS_BATCH
        context.user_data["srs_done"] = 0
        context.user_data["srs_buried"] = set()

    left = int(context.user_data.get("srs_left", 0))
    done = int(context.user_data.get("srs_done", 0))
    if left <= 0:
        due_n = count_due_unlocked(kb, user_id)
        text = (
            f"✅ Сессия из {SRS_BATCH} карточек завершена.\n"
            f"Ещё к повторению сегодня: *{due_n}*.\n\n"
            f"Нажми «{BTN_SRS}» для следующей пачки."
        )
        context.user_data["srs_left"] = None
        if edit and update.callback_query:
            await edit_message(update.callback_query, 
                text, parse_mode="Markdown"
            )
        elif update.message:
            await update.message.reply_text(
                text, parse_mode="Markdown", reply_markup=main_keyboard()
            )
        return

    buried = context.user_data.get("srs_buried") or set()
    card = pick_card(kb, user_id, buried=buried)
    if not card:
        unlocked_n = len(unlocked_cards(kb, user_id))
        due_n = count_due_unlocked(kb, user_id)
        if unlocked_n == 0:
            text = (
                "SRS пока пуст — сначала пройди урок в «📚 Курс N5».\n"
                "Повторение берёт только уже изученное."
            )
        elif due_n == 0:
            text = (
                "На сегодня due нет ✅\n"
                "Можно идти в курс или симулятор."
            )
        else:
            text = (
                "В этой пачке больше нечего показать "
                "(остальное пропущено до конца сессии)."
            )
        context.user_data["srs_left"] = None
        if edit and update.callback_query:
            await edit_message(update.callback_query, text)
        elif update.message:
            await update.message.reply_text(text, reply_markup=main_keyboard())
        return

    reverse = should_reverse_card(user_id, card.item_type, card.item_id)
    if reverse:
        card = find_card(kb, card.item_type, card.item_id, reverse=True) or card

    set_mode(user_id, "srs", card.item_type, card.item_id)
    context.user_data["card_reverse"] = card.reverse

    progress = f"Сессия {done + 1}/{done + left}"
    flash = context.user_data.pop("srs_flash", None)
    prefix = f"{flash}\n\n" if flash else ""
    text = f"{prefix}{progress}\n\n{format_front(card)}"
    markup = show_answer_keyboard()

    if edit and update.callback_query:
        await edit_message(update.callback_query, 
            text,
            parse_mode="Markdown",
            reply_markup=markup,
        )
    elif update.callback_query:
        await update.callback_query.message.reply_text(
            text,
            parse_mode="Markdown",
            reply_markup=markup,
        )
    elif update.message:
        await update.message.reply_text(
            f"Повторение SRS — пачка до *{SRS_BATCH}*\n"
            "_Только карточки из пройденных уроков._\n\n"
            f"{text}",
            parse_mode="Markdown",
            reply_markup=markup,
        )


async def show_course_hub(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    edit: bool = False,
) -> None:
    kb: dict[str, Any] = context.application.bot_data["kb"]
    user_id = update.effective_user.id
    set_mode(user_id, "course")
    course = get_course(user_id)
    lesson_i = int(course["lesson_index"])

    if lesson_i >= TOTAL_LESSONS:
        text = (
            "🎉 *Курс N5 пройден!*\n\n"
            "Можно повторять материал в SRS или пройти симулятор поездки."
        )
        markup = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🎴 SRS", callback_data="course:to_srs")],
                [InlineKeyboardButton("🏠 В меню", callback_data="course:menu")],
            ]
        )
    else:
        phase = course["phase"]
        phase_ru = {
            "study": "изучение",
            "quiz": "проверка",
            "done": "урок завершён",
        }.get(phase, phase)
        text = (
            "📚 *Курс N5*\n\n"
            f"{lesson_title(kb, lesson_i)}\n"
            f"Сейчас: *{phase_ru}* "
            f"(шаг {int(course['study_pos']) + 1})\n\n"
            "Сначала спокойно изучаем, потом короткая проверка."
        )
        markup = course_hub_keyboard()

    if edit and update.callback_query:
        await edit_message(update.callback_query, 
            text, parse_mode="Markdown", reply_markup=markup
        )
    elif update.message:
        await update.message.reply_text(
            text,
            parse_mode="Markdown",
            reply_markup=markup,
        )


async def render_course_step(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    edit: bool = True,
) -> None:
    kb: dict[str, Any] = context.application.bot_data["kb"]
    user_id = update.effective_user.id
    course = get_course(user_id)
    lesson_i = int(course["lesson_index"])
    phase = course["phase"]
    pos = int(course["study_pos"])
    set_mode(user_id, "course")

    if phase == "remedial":
        wrong: list[str] = json.loads(course["quiz_wrong"] or "[]")
        cards = remedial_cards(kb, wrong)
        if not cards or pos >= len(cards):
            save_course(
                user_id,
                lesson_index=lesson_i + 1,
                study_pos=0,
                phase="done",
                quiz_wrong=[],
            )
            text = (
                f"✅ Урок {lesson_i + 1}/{TOTAL_LESSONS} завершён!\n\n"
                "Слабые добили повторной проверкой — всё в SRS.\n"
                f"Дальше: урок {min(lesson_i + 2, TOTAL_LESSONS)}."
            )
            markup = course_done_keyboard()
        else:
            card = quiz_card_for_pos(cards, pos, kb)
            set_mode(user_id, "course", card.item_type, card.item_id)
            context.user_data["card_reverse"] = card.reverse
            text = (
                f"🩹 Добивка слабых {pos + 1}/{len(cards)}\n\n"
                f"{format_front(card)}"
            )
            markup = course_quiz_show_keyboard()
    elif phase == "done":
        completed = lesson_i  # already advanced after quiz
        text = (
            f"✅ Урок {completed}/{TOTAL_LESSONS} завершён!\n\n"
            "Материал добавлен в SRS. Можно идти дальше или повторить."
        )
        markup = course_done_keyboard()
    else:
        cards = build_lesson(kb, lesson_i)
        if not cards:
            await show_course_hub(update, context, edit=edit)
            return

        if phase == "study":
            if pos >= len(cards):
                save_course(user_id, study_pos=0, phase="quiz", quiz_wrong=[])
                pos = 0
                phase = "quiz"
            if phase == "study":
                card = cards[pos]
                set_mode(user_id, "course", card.item_type, card.item_id)
                text = format_study(card, lesson_i, pos, len(cards), revealed=False)
                markup = study_keyboard(revealed=False)
            else:
                card = quiz_card_for_pos(cards, 0, kb)
                set_mode(user_id, "course", card.item_type, card.item_id)
                context.user_data["card_reverse"] = card.reverse
                text = (
                    f"📝 Урок {lesson_i + 1}/{TOTAL_LESSONS} · проверка "
                    f"1/{len(cards)}\n\n"
                    f"{format_front(card)}"
                )
                markup = course_quiz_show_keyboard()
        else:  # quiz
            if pos >= len(cards):
                wrong = json.loads(course["quiz_wrong"] or "[]")
                if wrong:
                    save_course(
                        user_id,
                        study_pos=0,
                        phase="remedial",
                        quiz_wrong=wrong,
                    )
                    await render_course_step(update, context, edit=edit)
                    return
                save_course(
                    user_id,
                    lesson_index=lesson_i + 1,
                    study_pos=0,
                    phase="done",
                    quiz_wrong=[],
                )
                text = (
                    f"✅ Урок {lesson_i + 1}/{TOTAL_LESSONS} завершён!\n\n"
                    "Элементы урока ушли в SRS.\n"
                    f"Дальше: урок {min(lesson_i + 2, TOTAL_LESSONS)}."
                )
                markup = course_done_keyboard()
            else:
                card = quiz_card_for_pos(cards, pos, kb)
                set_mode(user_id, "course", card.item_type, card.item_id)
                context.user_data["card_reverse"] = card.reverse
                text = (
                    f"📝 Урок {lesson_i + 1}/{TOTAL_LESSONS} · проверка "
                    f"{pos + 1}/{len(cards)}\n\n"
                    f"{format_front(card)}"
                )
                markup = course_quiz_show_keyboard()

    if edit and update.callback_query:
        await edit_message(update.callback_query, 
            text, parse_mode="Markdown", reply_markup=markup
        )
    elif update.callback_query:
        await update.callback_query.message.reply_text(
            text, parse_mode="Markdown", reply_markup=markup
        )
    elif update.message:
        await update.message.reply_text(
            text, parse_mode="Markdown", reply_markup=markup
        )


async def start_simulator(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    announce: bool = True,
) -> None:
    """Start or restart a fresh Ollama scene."""
    user_id = update.effective_user.id
    set_mode(user_id, "simulator", sim_history=[])
    model = os.getenv("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
    if announce:
        await update.message.reply_text(
            "💬 *Симулятор* — простое общение на японском\n\n"
            f"Модель: `{model}` (Ollama)\n"
            "Пиши по-японски или по-русски — отвечу как собеседник в Японии.\n\n"
            f"• {BTN_SIM_NEW} — начать заново\n"
            f"• {BTN_SIM_STOP} или `/stop` — в меню",
            parse_mode="Markdown",
            reply_markup=simulator_keyboard(),
        )
    else:
        await update.message.reply_text(
            "▶ Новая сцена…",
            reply_markup=simulator_keyboard(),
        )
    await handle_simulator_message(update, context, bootstrap=True)


async def leave_dialogue(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    user_id = update.effective_user.id
    state = get_state(user_id)
    mode = state["mode"]
    set_mode(user_id, "menu", sim_history=[])
    if mode == "simulator":
        await update.message.reply_text(
            "⏹ Симулятор остановлен. С возвращением в меню.",
            reply_markup=main_keyboard(),
        )
    elif mode == "exam":
        await update.message.reply_text(
            "⏹ Тест прерван. С возвращением в меню.",
            reply_markup=main_keyboard(),
        )
    else:
        await update.message.reply_text(
            "Ты уже в меню. Выбери режим ниже 👇",
            reply_markup=main_keyboard(),
        )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    set_mode(user_id, "menu")
    await update.message.reply_text(
        "🇯🇵 *JLPT N5 · гид перед поездкой*\n\n"
        "Рекомендую начать с курса — материал идёт по порядку.\n\n"
        f"• {BTN_COURSE} — уроки по порядку\n"
        f"• {BTN_SRS} — повторение карточек\n"
        f"• {BTN_SIM} — практика разговора\n"
        f"• {BTN_EXAM} — проверка готовности к поездке\n"
        f"• {BTN_STATS} — прогресс",
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await leave_dialogue(update, context)


async def cmd_course(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    set_mode(update.effective_user.id, "menu")
    await show_course_hub(update, context)


async def cmd_srs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    set_mode(update.effective_user.id, "menu")
    await start_card_session(update, context, new_batch=True)


async def cmd_sim(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_simulator(update, context, announce=True)


async def cmd_exam(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_exam(update, context)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    set_mode(user_id, "menu")
    kb = context.application.bot_data["kb"]
    text_stats, due = progress_stats(user_id, kb)
    await update.message.reply_text(
        text_stats,
        parse_mode="Markdown",
        reply_markup=stats_action_keyboard(due),
    )


async def on_menu_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()
    user_id = update.effective_user.id
    state = get_state(user_id)
    mode = state["mode"]

    if text in {BTN_SIM_STOP, BTN_BACK_MENU}:
        await leave_dialogue(update, context)
        return

    if text == BTN_SIM:
        await start_simulator(update, context, announce=True)
        return

    if text == BTN_SIM_NEW:
        await start_simulator(update, context, announce=False)
        return

    if text == BTN_EXAM:
        await start_exam(update, context)
        return

    if text == BTN_EXAM_FINISH and mode == "exam":
        await finish_exam(update, context, early=True)
        return

    if mode == "simulator" and text not in CONTROL_BUTTONS:
        await handle_simulator_message(update, context)
        return

    if mode == "exam" and text not in CONTROL_BUTTONS:
        await handle_exam_message(update, context)
        return

    if text == BTN_COURSE:
        set_mode(user_id, "menu")
        await show_course_hub(update, context)
        return

    if text == BTN_SRS:
        set_mode(user_id, "menu")
        await start_card_session(update, context, new_batch=True)
        return

    if text == BTN_STATS:
        set_mode(user_id, "menu")
        kb = context.application.bot_data["kb"]
        text_stats, due = progress_stats(user_id, kb)
        await update.message.reply_text(
            text_stats,
            parse_mode="Markdown",
            reply_markup=stats_action_keyboard(due),
        )
        return

    kb = main_keyboard()
    if mode == "simulator":
        kb = simulator_keyboard()
    elif mode == "exam":
        kb = exam_keyboard()
    await update.message.reply_text("Выбери кнопку меню ниже 👇", reply_markup=kb)


async def on_srs_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    data = query.data
    kb: dict[str, Any] = context.application.bot_data["kb"]
    state = get_state(user_id)

    if data == CALLBACK_MENU:
        set_mode(user_id, "menu")
        await edit_message(query, "🏠 Меню. Выбери режим кнопками ниже.")
        return

    if data == CALLBACK_BATCH:
        await start_card_session(update, context, edit=True, new_batch=True)
        return

    if data == CALLBACK_NEXT:
        await start_card_session(update, context, edit=True)
        return

    if data == CALLBACK_SKIP:
        item_type = state["current_type"]
        item_id = state["current_id"]
        buried = context.user_data.setdefault("srs_buried", set())
        if item_type and item_id:
            buried.add((item_type, item_id))
        left = int(context.user_data.get("srs_left", 1)) - 1
        done = int(context.user_data.get("srs_done", 0)) + 1
        context.user_data["srs_left"] = max(left, 0)
        context.user_data["srs_done"] = done
        await start_card_session(update, context, edit=True)
        return

    item_type = state["current_type"]
    item_id = state["current_id"]
    if not item_type or not item_id:
        await edit_message(query, "Сессия карточки сброшена. Нажми «Повторение (SRS)».")
        return

    reverse = bool(context.user_data.get("card_reverse"))
    card = find_card(kb, item_type, item_id, reverse=reverse)
    if not card:
        await edit_message(query, "Карточка не найдена в базе.")
        return

    if data == CALLBACK_SHOW:
        await edit_message(query, 
            f"{format_front(card)}\n\n———\n{card.answer_text}",
            parse_mode="Markdown",
            reply_markup=rate_keyboard(),
        )
        return

    if data in SRS_GRADE_CALLBACKS:
        grade = data.split(":", 1)[1]
        interval = apply_srs(user_id, item_type, item_id, grade)
        labels = {
            "again": "🔁 Снова сегодня",
            "hard": f"😓 Трудно — повтор через *{interval}* дн.",
            "good": f"✅ Хорошо — повтор через *{interval}* дн.",
            "easy": f"⚡ Легко — повтор через *{interval}* дн.",
        }
        left = int(context.user_data.get("srs_left", 1)) - 1
        done = int(context.user_data.get("srs_done", 0)) + 1
        context.user_data["srs_left"] = max(left, 0)
        context.user_data["srs_done"] = done
        # Короткий вердикт, сразу следующая — без лишнего «Следующая».
        context.user_data["srs_flash"] = labels.get(grade, grade)
        await start_card_session(update, context, edit=True)
        return


async def on_course_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    data = query.data
    kb: dict[str, Any] = context.application.bot_data["kb"]

    if data == "course:menu":
        set_mode(user_id, "menu")
        await edit_message(query, "🏠 Меню. Выбери режим кнопками ниже.")
        return

    if data == "course:to_srs":
        await start_card_session(update, context, edit=True, new_batch=True)
        return

    if data == "course:restart":
        course = get_course(user_id)
        save_course(
            user_id,
            lesson_index=int(course["lesson_index"]),
            study_pos=0,
            phase="study",
            quiz_wrong=[],
        )
        await render_course_step(update, context, edit=True)
        return

    if data == "course:continue":
        course = get_course(user_id)
        if course["phase"] == "done":
            # ready for next lesson already advanced
            save_course(user_id, study_pos=0, phase="study", quiz_wrong=[])
        await render_course_step(update, context, edit=True)
        return

    if data == "course:study_next":
        course = get_course(user_id)
        lesson_i = int(course["lesson_index"])
        cards = build_lesson(kb, lesson_i)
        pos = int(course["study_pos"]) + 1
        if pos >= len(cards):
            save_course(user_id, study_pos=0, phase="quiz", quiz_wrong=[])
        else:
            save_course(user_id, study_pos=pos, phase="study")
        await render_course_step(update, context, edit=True)
        return

    if data == "course:study_show":
        course = get_course(user_id)
        lesson_i = int(course["lesson_index"])
        cards = build_lesson(kb, lesson_i)
        pos = int(course["study_pos"])
        if not cards or pos >= len(cards):
            await render_course_step(update, context, edit=True)
            return
        card = cards[pos]
        await edit_message(
            query,
            format_study(card, lesson_i, pos, len(cards), revealed=True),
            parse_mode="Markdown",
            reply_markup=study_keyboard(revealed=True),
        )
        return

    course = get_course(user_id)
    lesson_i = int(course["lesson_index"])
    phase = course["phase"]
    pos = int(course["study_pos"])
    wrong: list[str] = json.loads(course["quiz_wrong"] or "[]")

    if phase == "remedial":
        cards = remedial_cards(kb, wrong)
    else:
        cards = build_lesson(kb, lesson_i)

    if not cards or pos >= len(cards):
        await render_course_step(update, context, edit=True)
        return

    card = quiz_card_for_pos(cards, pos, kb) if phase in {"quiz", "remedial"} else cards[pos]

    if data == "course:quiz_show":
        label = "🩹 Добивка" if phase == "remedial" else "📝 Проверка"
        await edit_message(query, 
            f"{label} {pos + 1}/{len(cards)}\n\n"
            f"{format_front(card)}\n\n———\n{card.answer_text}",
            parse_mode="Markdown",
            reply_markup=course_quiz_rate_keyboard(),
        )
        return

    if data in COURSE_QUIZ_GRADES:
        grade = data.split(":")[-1]
        apply_srs(user_id, card.item_type, card.item_id, grade)
        key = f"{card.item_type}:{card.item_id}"
        weak = grade in {"again", "hard"}
        if phase != "remedial":
            if weak and key not in wrong:
                wrong.append(key)
        next_pos = pos + 1

        if phase == "remedial":
            if next_pos >= len(cards):
                save_course(
                    user_id,
                    lesson_index=lesson_i + 1,
                    study_pos=0,
                    phase="done",
                    quiz_wrong=[],
                )
                text = (
                    f"✅ Урок {lesson_i + 1}/{TOTAL_LESSONS} завершён!\n\n"
                    f"Добивка слабых: *{len(wrong)}* — в SRS на сегодня.\n"
                    f"Дальше: урок {min(lesson_i + 2, TOTAL_LESSONS)}."
                )
                await edit_message(
                    query,
                    text,
                    parse_mode="Markdown",
                    reply_markup=course_done_keyboard(),
                )
            else:
                save_course(
                    user_id,
                    study_pos=next_pos,
                    phase="remedial",
                    quiz_wrong=wrong,
                )
                nxt = quiz_card_for_pos(cards, next_pos, kb)
                set_mode(user_id, "course", nxt.item_type, nxt.item_id)
                context.user_data["card_reverse"] = nxt.reverse
                verdict = {
                    "again": "🔁",
                    "hard": "😓",
                    "good": "✅",
                    "easy": "⚡",
                }.get(grade, "✅")
                await edit_message(
                    query,
                    f"{verdict}\n\n"
                    f"🩹 Добивка {next_pos + 1}/{len(cards)}\n\n"
                    f"{format_front(nxt)}",
                    parse_mode="Markdown",
                    reply_markup=course_quiz_show_keyboard(),
                )
            return

        if next_pos >= len(cards):
            if wrong:
                save_course(
                    user_id,
                    study_pos=0,
                    phase="remedial",
                    quiz_wrong=wrong,
                )
                await render_course_step(update, context, edit=True)
                return
            save_course(
                user_id,
                lesson_index=lesson_i + 1,
                study_pos=0,
                phase="done",
                quiz_wrong=[],
            )
            text = (
                f"✅ Урок {lesson_i + 1}/{TOTAL_LESSONS} завершён!\n\n"
                "Слабых на проверке: *0*\n"
                "Всё ушло в SRS.\n\n"
                f"Дальше: урок {min(lesson_i + 2, TOTAL_LESSONS)}."
            )
            await edit_message(query, 
                text,
                parse_mode="Markdown",
                reply_markup=course_done_keyboard(),
            )
        else:
            save_course(user_id, study_pos=next_pos, phase="quiz", quiz_wrong=wrong)
            nxt = quiz_card_for_pos(cards, next_pos, kb)
            set_mode(user_id, "course", nxt.item_type, nxt.item_id)
            context.user_data["card_reverse"] = nxt.reverse
            verdict = {
                "again": "🔁",
                "hard": "😓",
                "good": "✅",
                "easy": "⚡",
            }.get(grade, "✅")
            await edit_message(query, 
                f"{verdict}\n\n"
                f"📝 Проверка {next_pos + 1}/{len(cards)}\n\n"
                f"{format_front(nxt)}",
                parse_mode="Markdown",
                reply_markup=course_quiz_show_keyboard(),
            )


FORMAT_3LINES = """Формат КАЖДОГО ответа — ровно 3 строки, без пустых строк между ними:
строка1: японский (хирагана/катакана/простые кандзи N5), одно короткое предложение
строка2: только romaji латиницей
строка3: русский перевод в круглых скобках

Пример:
すみません、メニューをください。
sumimasen, menyuu o kudasai.
(Извините, дайте меню, пожалуйста.)
"""

SIM_SYSTEM = f"""Ты обычный собеседник в Японии (магазин, кафе, станция, отель).
Турист — русскоязычный, учит японский (N5). Отвечай по СМЫСЛУ его реплики.

{FORMAT_3LINES}

Правила:
- Строка 1: только японский (хирагана/катакана/японские кандзи).
- Строка 2: только латиница (romaji).
- Строка 3: только русский перевод в скобках — кириллица, без китайских иероглифов.
- ЗАПРЕЩЕНО: китайский язык, упрощённые китайские иероглифы, 中文, вопросы на китайском.
- Коротко, без лекций и списков.
- Не пиши метки JA:/KANA:/ROMAJI:.
"""

EXAM_SYSTEM = f"""Ты экзаменатор разговорного японского для туриста перед поездкой в Японию (N5).
Веди короткий бытовой диалог: кафе, магазин, вокзал, отель, дорога.
Одна реплика или один вопрос за раз. Пока идёт тест — НЕ ставь оценку.

{FORMAT_3LINES}

Правила:
- Строка 1: японский. Строка 2: romaji. Строка 3: русский в скобках.
- ЗАПРЕЩЕНО: китайский язык и китайские иероглифы в любой строке ответа.
- Простые фразы N5.
"""

EXAM_EVAL_SYSTEM = """Ты преподаватель японского. Оцени готовность туриста к поездке в Японию
по его репликам в диалоге (romaji тоже считается).

Ответ строго на русском, коротко:
1) Оценка: X/10
2) Что получается
3) Что подтянуть (1–2 пункта)
4) Вердикт: готов / почти готов / ещё рано + один конкретный совет
"""


def extract_ollama_text(response: Any) -> str:
    """Parse ollama python client 0.6.x ChatResponse (Pydantic) or dict."""
    message = getattr(response, "message", None)
    if message is None and hasattr(response, "get"):
        message = response.get("message")
    if message is None:
        return ""

    content = getattr(message, "content", None)
    if content is None and isinstance(message, dict):
        content = message.get("content")
    return str(content or "").strip()


def has_kana(text: str) -> bool:
    return any("\u3040" <= ch <= "\u30ff" for ch in text)


def has_cyrillic(text: str) -> bool:
    return any("\u0400" <= ch <= "\u04ff" for ch in text)


def has_han(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def is_valid_sim_reply(text: str) -> bool:
    """JA + romaji + Russian; reject Chinese leaks in the RU line."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if len(lines) < 3:
        return False
    ja, romaji, ru = lines[0], lines[1], lines[2]
    if not (has_kana(ja) or has_han(ja)):
        return False
    if not any(ch.isascii() and ch.isalpha() for ch in romaji):
        return False
    if has_han(ru):
        return False
    if not has_cyrillic(ru):
        return False
    return True


def format_reminder() -> str:
    return (
        "\n\n[Ровно 3 строки: японский / romaji / (русский кириллицей). "
        "Без китайского. N5.]"
    )


def system_with_weak(base: str, weak: list[str]) -> str:
    if not weak:
        return base
    joined = "; ".join(weak)
    return (
        f"{base}\n\nЕсли уместно, естественно вплети в разговор эти слова "
        f"(ученик их плохо помнит): {joined}"
    )


async def ollama_chat(
    client: OllamaClient,
    system: str,
    history: list[dict[str, str]],
    user_content: str,
    *,
    temperature: float = 0.5,
    num_predict: int = 220,
) -> str:
    messages: list[dict[str, str]] = [{"role": "system", "content": system}]
    for turn in history[-12:]:
        role = "user" if turn["role"] == "user" else "assistant"
        messages.append({"role": role, "content": turn["text"]})
    messages.append({"role": "user", "content": user_content})

    model = os.getenv("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
    response = await client.chat(
        model=model,
        messages=messages,
        options={"temperature": temperature, "num_predict": num_predict},
    )
    return extract_ollama_text(response)


async def ollama_reply(
    client: OllamaClient,
    history: list[dict[str, str]],
    user_text: str,
    *,
    bootstrap: bool = False,
    system: str = SIM_SYSTEM,
) -> str:
    if bootstrap:
        content = "こんにちは。観光しています。" + format_reminder()
    else:
        content = user_text + format_reminder()

    text = await ollama_chat(client, system, history, content)
    if text and is_valid_sim_reply(text):
        return text

    # Повтор, если нет японского/русского или пролез китайский
    retry = await ollama_chat(
        client,
        system,
        history,
        (user_text or "こんにちは")
        + "\n\n[ИСПРАВЬ: 3 строки. "
        "1=японский с хираганой, 2=romaji латиницей, "
        "3=(русский перевод только кириллицей). "
        "Никаких китайских иероглифов и 中文.]",
        temperature=0.2,
    )
    if retry and is_valid_sim_reply(retry):
        return retry
    return (
        "すみません、もう一度お願いします。\n"
        "sumimasen, mou ichido onegaishimasu.\n"
        "(Извините, повторите, пожалуйста.)"
    )


def ollama_error_message(exc: Exception) -> str:
    err = str(exc).lower()
    if "connect" in err or "refused" in err:
        return (
            "Ollama не запущена. Открой приложение Ollama на ПК "
            "или выполни `ollama serve`, потом попробуй снова."
        )
    if "not found" in err or "pull" in err:
        model = os.getenv("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
        return f"Модель не найдена. Скачай: `ollama pull {model}`"
    return f"Ошибка Ollama: {exc}"


async def handle_simulator_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    bootstrap: bool = False,
) -> None:
    user_id = update.effective_user.id
    state = get_state(user_id)
    history: list[dict[str, str]] = json.loads(state["sim_history"] or "[]")
    user_text = "" if bootstrap else (update.message.text or "").strip()
    kb: dict[str, Any] = context.application.bot_data["kb"]

    if bootstrap or "sim_weak" not in context.user_data:
        context.user_data["sim_weak"] = get_weak_vocab(kb, user_id, limit=5)
    system = system_with_weak(SIM_SYSTEM, context.user_data.get("sim_weak") or [])

    client: OllamaClient = context.application.bot_data["ollama"]
    try:
        await update.message.chat.send_action("typing")
        reply = await ollama_reply(
            client,
            history,
            user_text,
            bootstrap=bootstrap,
            system=system,
        )
    except Exception as exc:
        logger.exception("Ollama error")
        await update.message.reply_text(
            ollama_error_message(exc),
            reply_markup=simulator_keyboard(),
        )
        return

    if not bootstrap and user_text:
        history.append({"role": "user", "text": user_text})
    history.append({"role": "model", "text": reply})
    set_mode(user_id, "simulator", sim_history=history)
    await update.message.reply_text(reply, reply_markup=simulator_keyboard())


async def start_exam(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    set_mode(user_id, "exam", sim_history=[])
    await update.message.reply_text(
        "🎯 *Финальный тест*\n\n"
        f"Короткий разговор на {EXAM_TURNS} реплик.\n"
        "Пиши по-японски или romaji — как в поездке.\n"
        f"После {EXAM_TURNS} ответов получишь оценку готовности.\n"
        f"Или нажми «{BTN_EXAM_FINISH}» раньше.\n\n"
        "Начинаем…",
        parse_mode="Markdown",
        reply_markup=exam_keyboard(),
    )
    await handle_exam_message(update, context, bootstrap=True)


async def handle_exam_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    bootstrap: bool = False,
) -> None:
    user_id = update.effective_user.id
    state = get_state(user_id)
    history: list[dict[str, str]] = json.loads(state["sim_history"] or "[]")
    user_text = "" if bootstrap else (update.message.text or "").strip()
    kb: dict[str, Any] = context.application.bot_data["kb"]
    client: OllamaClient = context.application.bot_data["ollama"]

    if bootstrap or "exam_weak" not in context.user_data:
        context.user_data["exam_weak"] = get_weak_vocab(kb, user_id, limit=5)
    system = system_with_weak(EXAM_SYSTEM, context.user_data.get("exam_weak") or [])

    if not bootstrap and user_text:
        history.append({"role": "user", "text": user_text})
        user_turns = sum(1 for t in history if t["role"] == "user")
        if user_turns >= EXAM_TURNS:
            set_mode(user_id, "exam", sim_history=history)
            await finish_exam(update, context, early=False)
            return

    try:
        await update.message.chat.send_action("typing")
        reply = await ollama_reply(
            client,
            history,
            user_text,
            bootstrap=bootstrap,
            system=system,
        )
    except Exception as exc:
        logger.exception("Ollama exam error")
        await update.message.reply_text(
            ollama_error_message(exc),
            reply_markup=exam_keyboard(),
        )
        return

    history.append({"role": "model", "text": reply})
    set_mode(user_id, "exam", sim_history=history)
    user_turns = sum(1 for t in history if t["role"] == "user")
    await update.message.reply_text(
        f"{reply}\n\nРеплика {user_turns}/{EXAM_TURNS}",
        reply_markup=exam_keyboard(),
    )


async def finish_exam(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    early: bool = False,
) -> None:
    user_id = update.effective_user.id
    state = get_state(user_id)
    history: list[dict[str, str]] = json.loads(state["sim_history"] or "[]")
    user_turns = [t for t in history if t["role"] == "user"]

    if len(user_turns) < 2:
        await update.message.reply_text(
            "Нужно хотя бы 2 твои реплики, чтобы оценить. Продолжай диалог.",
            reply_markup=exam_keyboard(),
        )
        return

    transcript = []
    for turn in history:
        who = "Турист" if turn["role"] == "user" else "Собеседник"
        transcript.append(f"{who}: {turn['text']}")

    client: OllamaClient = context.application.bot_data["ollama"]
    try:
        await update.message.chat.send_action("typing")
        report = await ollama_chat(
            client,
            EXAM_EVAL_SYSTEM,
            [],
            "Диалог:\n" + "\n\n".join(transcript),
            temperature=0.3,
            num_predict=350,
        )
    except Exception as exc:
        logger.exception("Ollama exam eval error")
        await update.message.reply_text(
            ollama_error_message(exc),
            reply_markup=exam_keyboard(),
        )
        return

    set_mode(user_id, "menu", sim_history=[])
    prefix = "Досрочная проверка.\n\n" if early else ""
    await update.message.reply_text(
        f"📋 Результат теста\n\n{prefix}{report or 'Не удалось получить оценку.'}",
        reply_markup=main_keyboard(),
    )


async def post_init(application: Application) -> None:
    application.bot_data["kb"] = load_kb()
    host = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    application.bot_data["ollama"] = OllamaClient(host=host)
    init_db()
    logger.info(
        "KB loaded: vocab=%s grammar=%s lessons=%s ollama_model=%s host=%s",
        len(application.bot_data["kb"].get("vocabulary", [])),
        len(application.bot_data["kb"].get("grammar", [])),
        TOTAL_LESSONS,
        os.getenv("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL),
        host,
    )


def main() -> None:
    load_dotenv(BASE_DIR / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN")

    if not token or token == "твой_токен":
        raise SystemExit("Укажи TELEGRAM_BOT_TOKEN в japan-tutor/.env")
    if not KB_PATH.exists():
        raise SystemExit(f"Не найден файл базы: {KB_PATH}")

    request = HTTPXRequest(
        connect_timeout=45.0,
        read_timeout=45.0,
        write_timeout=45.0,
        pool_timeout=10.0,
    )
    app = (
        Application.builder()
        .token(token)
        .request(request)
        .get_updates_request(request)
        .post_init(post_init)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("course", cmd_course))
    app.add_handler(CommandHandler("srs", cmd_srs))
    app.add_handler(CommandHandler("sim", cmd_sim))
    app.add_handler(CommandHandler("exam", cmd_exam))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CallbackQueryHandler(on_course_callback, pattern=r"^course:"))
    app.add_handler(CallbackQueryHandler(on_srs_callback, pattern=r"^srs:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_menu_text))

    logger.info("Bot starting… DB=%s model=%s", DB_PATH, os.getenv("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL))
    # bootstrap_retries: Telegram иногда недоступен без VPN
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        bootstrap_retries=30,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
