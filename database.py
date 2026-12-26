import time
from datetime import date, timedelta
import asyncpg
from config import DATABASE_URL, TOP_CACHE_TTL

_pool: asyncpg.Pool | None = None

_user_cache: dict[int, dict] = {}
_chat_member_cache: set[tuple[int, int]] = set()
_top_cache: dict[tuple[str, int | None], tuple[float, list]] = {}
_chat_event_counter: dict[int, int] = {}
_chat_active_event: dict[int, dict] = {}
_antispam_ts: dict[tuple[int, int], float] = {}
_mutations_ram: dict[tuple[int, str], dict] = {}

async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        if not DATABASE_URL:
            raise ValueError("Не задан DATABASE_URL (строка подключения к Neon PostgreSQL)!")
        _pool = await asyncpg.create_pool(
            dsn=DATABASE_URL,
            min_size=1,
            max_size=5,
            command_timeout=30,
        )
    return _pool

async def close_pool():
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None

async def init_db():
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                first_name TEXT NOT NULL,
                gender TEXT,
                streak_days INTEGER NOT NULL DEFAULT 0,
                last_streak_date TEXT,
                total_measures INTEGER NOT NULL DEFAULT 0
            )
        """)
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS streak_days INTEGER NOT NULL DEFAULT 0")
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_streak_date TEXT")
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS total_measures INTEGER NOT NULL DEFAULT 0")

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS measurements (
                user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                measure_key TEXT NOT NULL,
                value DOUBLE PRECISION NOT NULL,
                last_measured_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (user_id, measure_key)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_members (
                chat_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                PRIMARY KEY (chat_id, user_id)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS user_achievements (
                user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                achievement_key TEXT NOT NULL,
                unlocked_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (user_id, achievement_key)
            )
        """)

async def get_user(user_id: int) -> dict | None:
    if user_id in _user_cache:
        return _user_cache[user_id]
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE user_id = $1", user_id)
        if row:
            data = dict(row)
            _user_cache[user_id] = data
            return data
        return None

async def upsert_user(user_id: int, username: str | None, first_name: str, gender: str | None = None):
    cached = _user_cache.get(user_id)
    if cached and gender is None and cached.get("username") == username and cached.get("first_name") == first_name:
        return

    pool = await get_pool()
    async with pool.acquire() as conn:
        if gender is not None:
            row = await conn.fetchrow(
                """
                INSERT INTO users (user_id, username, first_name, gender)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (user_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    first_name = EXCLUDED.first_name,
                    gender = EXCLUDED.gender
                RETURNING *
                """,
                user_id, username, first_name, gender,
            )
        else:
            row = await conn.fetchrow(
                """
                INSERT INTO users (user_id, username, first_name, gender)
                VALUES ($1, $2, $3, NULL)
                ON CONFLICT (user_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    first_name = EXCLUDED.first_name
                RETURNING *
                """,
                user_id, username, first_name,
            )
        _user_cache[user_id] = dict(row)

async def register_chat_member(chat_id: int, user_id: int):
    key = (chat_id, user_id)
    if key in _chat_member_cache:
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO chat_members (chat_id, user_id)
            VALUES ($1, $2)
            ON CONFLICT (chat_id, user_id) DO NOTHING
            """,
            chat_id, user_id,
        )
    _chat_member_cache.add(key)

async def update_streak_and_count(user_id: int) -> tuple[int, int]:
    today_str = date.today().isoformat()
    yesterday_str = (date.today() - timedelta(days=1)).isoformat()

    user = await get_user(user_id)
    last_date = user.get("last_streak_date") if user else None
    current_streak = int(user.get("streak_days") or 0) if user else 0
    total_measures = int(user.get("total_measures") or 0) if user else 0

    if last_date == today_str:
        new_streak = current_streak or 1
    elif last_date == yesterday_str:
        new_streak = current_streak + 1
    else:
        new_streak = 1

    new_total = total_measures + 1

    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE users
            SET streak_days = $1, last_streak_date = $2, total_measures = $3
            WHERE user_id = $4
            """,
            new_streak, today_str, new_total, user_id,
        )
    if user_id in _user_cache:
        _user_cache[user_id]["streak_days"] = new_streak
        _user_cache[user_id]["last_streak_date"] = today_str
        _user_cache[user_id]["total_measures"] = new_total
    return new_streak, new_total

async def get_measurement(user_id: int, measure_key: str):
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT * FROM measurements WHERE user_id = $1 AND measure_key = $2",
            user_id, measure_key,
        )

async def save_measurement(user_id: int, measure_key: str, value: float):
    now = time.time()
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO measurements (user_id, measure_key, value, last_measured_at)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (user_id, measure_key)
            DO UPDATE SET value = EXCLUDED.value, last_measured_at = EXCLUDED.last_measured_at
            """,
            user_id, measure_key, value, now,
        )
    for k in list(_top_cache.keys()):
        if k[0] == measure_key:
            del _top_cache[k]

async def reset_measurement_cooldown(user_id: int, measure_key: str):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE measurements SET last_measured_at = 0 WHERE user_id = $1 AND measure_key = $2",
            user_id, measure_key,
        )

async def get_user_stats(user_id: int):
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT measure_key, value FROM measurements WHERE user_id = $1",
            user_id,
        )

async def get_user_achievements(user_id: int) -> set[str]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT achievement_key FROM user_achievements WHERE user_id = $1",
            user_id,
        )
    return {r["achievement_key"] for r in rows}

async def unlock_achievement(user_id: int, achievement_key: str) -> bool:
    now = time.time()
    pool = await get_pool()
    async with pool.acquire() as conn:
        res = await conn.execute(
            """
            INSERT INTO user_achievements (user_id, achievement_key, unlocked_at)
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id, achievement_key) DO NOTHING
            """,
            user_id, achievement_key, now,
        )
    return res.endswith("1")

async def get_top(measure_key: str, chat_id: int | None = None, limit: int = 10):
    cache_key = (measure_key, chat_id)
    now = time.time()
    cached = _top_cache.get(cache_key)
    if cached and (now - cached[0] < TOP_CACHE_TTL):
        return cached[1]

    pool = await get_pool()
    async with pool.acquire() as conn:
        if chat_id is not None:
            rows = await conn.fetch(
                """
                SELECT u.user_id, u.first_name, u.username, u.gender, m.value
                FROM measurements m
                JOIN users u ON u.user_id = m.user_id
                JOIN chat_members cm ON cm.user_id = m.user_id
                WHERE m.measure_key = $1 AND cm.chat_id = $2
                ORDER BY m.value DESC
                LIMIT $3
                """,
                measure_key, chat_id, limit,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT u.user_id, u.first_name, u.username, u.gender, m.value
                FROM measurements m
                JOIN users u ON u.user_id = m.user_id
                WHERE m.measure_key = $1
                ORDER BY m.value DESC
                LIMIT $2
                """,
                measure_key, limit,
            )
    result = [dict(r) for r in rows]
    _top_cache[cache_key] = (now, result)
    return result

def is_antispam_blocked(chat_id: int, user_id: int, min_interval: float) -> bool:
    key = (chat_id, user_id)
    now = time.time()
    last = _antispam_ts.get(key, 0.0)
    if now - last < min_interval:
        return True
    _antispam_ts[key] = now
    return False

def get_mutation(user_id: int, measure_key: str) -> dict | None:
    return _mutations_ram.get((user_id, measure_key))

def set_mutation(user_id: int, measure_key: str, mutation: dict):
    _mutations_ram[(user_id, measure_key)] = mutation

def get_active_chat_event(chat_id: int) -> dict | None:
    return _chat_active_event.get(chat_id)

def consume_chat_event(chat_id: int) -> dict | None:
    return _chat_active_event.pop(chat_id, None)

def tick_chat_event(chat_id: int, events_pool: list[dict], every_n: int = 15) -> dict | None:
    cnt = _chat_event_counter.get(chat_id, 0) + 1
    _chat_event_counter[chat_id] = cnt
    if cnt % every_n == 0:
        import random
        ev = random.choice(events_pool)
        _chat_active_event[chat_id] = ev
        return ev
    return None
