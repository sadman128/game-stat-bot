import os
import re
import sqlite3
import threading
import datetime
import pytz
import logging
from contextlib import contextmanager

from config import config

logger = logging.getLogger(__name__)

# Hardcoded SQLite database file path (lives alongside this module: database/bot.db)
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.db")

_db_lock = threading.Lock()
_initialized = False


def _now_str() -> str:
    tz = pytz.timezone(config.TIMEZONE)
    return datetime.datetime.now(tz).strftime("%d/%m/%Y %I:%M %p")


def _init_db(conn: sqlite3.Connection):
    """Create tables and seed initial timestring if the database is fresh."""
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user (
            id INTEGER PRIMARY KEY,
            time INTEGER NOT NULL DEFAULT 0
        );
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS discord (
            gamename TEXT PRIMARY KEY,
            gametime INTEGER NOT NULL DEFAULT 0
        );
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS timestring (
            oldtime TEXT NOT NULL
        );
    """)
    cursor.execute("SELECT COUNT(*) FROM timestring;")
    if cursor.fetchone()[0] == 0:
        cursor.execute("INSERT INTO timestring (oldtime) VALUES (?);", (_now_str(),))
    conn.commit()
    cursor.close()


@contextmanager
def get_database():
    """Context manager for obtaining a thread-safe SQLite connection."""
    global _initialized
    with _db_lock:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30)
        try:
            if not _initialized:
                _init_db(conn)
                _initialized = True
            yield conn
        finally:
            conn.close()


def clean_game_name(gamename: str) -> str:
    """Normalize game name for statistics."""
    gamename = str(gamename)
    if gamename.startswith("PLAYERUNKNOWNS"):
        gamename = "Pubg Battlegrounds"

    gamename = re.sub(r"[\'\":]", "", gamename).strip()
    gamename = gamename.strip(" ")

    gamename = re.sub(r'game', '', gamename, flags=re.IGNORECASE).strip()
    gamename = re.sub(r'tracker', '', gamename, flags=re.IGNORECASE).strip()
    gamename = re.sub(r'app', '', gamename, flags=re.IGNORECASE).strip()
    gamename = re.sub(r'client', '', gamename, flags=re.IGNORECASE).strip()

    return gamename.lower().title()


def update_user_db(user_id: int):
    """Increment user voice time by 1 minute."""
    try:
        with get_database() as db:
            cursor = db.cursor()
            cursor.execute("""
                INSERT INTO user(id, time)
                VALUES (?, 1)
                ON CONFLICT(id) DO UPDATE SET time = time + 1;
            """, (user_id,))
            db.commit()
            cursor.close()
    except sqlite3.Error as err:
        logger.error(f"update_user_db error for {user_id}: {err}")


def update_game_db(gamename: str):
    """Clean game name and increment game time by 1 minute."""
    gamename = clean_game_name(gamename)
    if not gamename:
        return

    try:
        with get_database() as db:
            cursor = db.cursor()
            cursor.execute("""
                INSERT INTO discord (gamename, gametime)
                VALUES (?, 1)
                ON CONFLICT(gamename) DO UPDATE SET gametime = gametime + 1;
            """, (gamename,))
            db.commit()
            cursor.close()
    except sqlite3.Error as err:
        logger.error(f"update_game_db error for {gamename}: {err}")


def get_games():
    """Fetch sorted list of games and cumulative times."""
    try:
        with get_database() as db:
            cursor = db.cursor()
            cursor.execute("SELECT gamename, gametime FROM discord;")
            result = cursor.fetchall()
            cursor.close()
            return sorted(result, key=lambda l: l[1], reverse=True)
    except sqlite3.Error as err:
        logger.error(f"get_games error: {err}")
        return []


def get_users():
    """Fetch sorted list of users and cumulative voice times."""
    try:
        with get_database() as db:
            cursor = db.cursor()
            cursor.execute("SELECT id, time FROM user;")
            result = cursor.fetchall()
            cursor.close()
            return sorted(result, key=lambda l: l[1], reverse=True)
    except sqlite3.Error as err:
        logger.error(f"get_users error: {err}")
        return []


def get_timestring() -> str:
    """Fetch the start timestring from database."""
    try:
        with get_database() as db:
            cursor = db.cursor()
            cursor.execute("SELECT oldtime FROM timestring LIMIT 1;")
            result = cursor.fetchall()
            cursor.close()
            if result and len(result) > 0:
                return result[0][0]
            return "Unknown"
    except sqlite3.Error as err:
        logger.error(f"get_timestring error: {err}")
        return "Unknown"


def reset_game_stat(current_time: str):
    """Reset game statistics in discord table and update timestring."""
    with get_database() as db:
        cursor = db.cursor()
        cursor.execute("UPDATE discord SET gametime = 0;")
        cursor.execute("DELETE FROM timestring;")
        cursor.execute("INSERT INTO timestring (oldtime) VALUES (?);", (current_time,))
        db.commit()
        cursor.close()


def reset_user_stat():
    """Reset user voice statistics in user table."""
    with get_database() as db:
        cursor = db.cursor()
        cursor.execute("UPDATE user SET time = 0;")
        db.commit()
        cursor.close()
