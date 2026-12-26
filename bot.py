import asyncio
import random
import time
from datetime import datetime
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

from config import BOT_TOKEN, COOLDOWN_SECONDS, ANTISPAM_SECONDS
from database import (
    init_db,
    close_pool,
    get_user,
    upsert_user,
    register_chat_member,
    update_streak_and_count,
    get_measurement,
    save_measurement,
    reset_measurement_cooldown,
    get_user_stats,
    get_user_achievements,
    unlock_achievement,
    get_top,
    is_antispam_blocked,
    get_mutation,
    set_mutation,
    consume_chat_event,
    tick_chat_event,
)
from measures_data import (
    MEASURES,
    ACHIEVEMENTS,
    CHAT_EVENTS,
    MUTATIONS,
    CRIT_GROW_TEXTS,
    CRIT_SHRINK_TEXTS,
    find_measure_key,
    get_measure_quote,
    get_time_modifier,
)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

ACHIEVEMENT_MAP = {k: (title, desc) for k, title, desc in ACHIEVEMENTS}


def gender_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👨 Мужчина", callback_data="set_gender:male"),
            InlineKeyboardButton(text="👩 Женщина", callback_data="set_gender:female"),
        ]
    ])


def pron(gender: str | None) -> dict:
    if gender == "female":
        return {"poss": "её", "obj": "неё", "done": "замерила", "emoji": "👩"}
    return {"poss": "его", "obj": "него", "done": "замерил", "emoji": "👨"}


def format_value(info: dict, val: float) -> str:
    if info.get("is_int"):
        return f"{int(round(val))} {info['unit']}"
    return f"{val:.1f} {info['unit']}"


def build_help_text(gender: str | None) -> str:
    categories: dict[str, list[str]] = {}
    for key, info in MEASURES.items():
        if gender and info["gender"] != "all" and info["gender"] != gender:
            continue
        cat = info["category"]
        categories.setdefault(cat, []).append(f"{info['emoji']} <code>{info['title'].lower()}</code>")

    lines = ["<b>📏 Бот-Замерщик v4</b>\n", "Просто напиши в чат название того, что хочешь замерить:"]
    for cat, items in categories.items():
        lines.append(f"\n<b>{cat}:</b>\n" + ", ".join(items))

    lines.append("\n\n<b>Команды:</b>")
    lines.append("/stats или <code>стата</code> — размеры, стрик и ачивки (можно реплаем)")
    lines.append("<code>кто ми</code> или /me — карточка и титул (можно реплаем)")
    lines.append("/week или <code>итоги</code> — чемпион недели по параметрам чата")
    lines.append("/ach — список всех достижений")
    lines.append("<code>топ [название]</code> — топ этого чата")
    lines.append("<code>глоб топ [название]</code> — общий топ всех чатов")
    lines.append("/gender — сменить пол")
    return "\n".join(lines)


def resolve_target_user(message: Message):
    """Если сообщение — реплай на другого участника, берём его (для статы / кто ми)."""
    if message.reply_to_message and message.reply_to_message.from_user and not message.reply_to_message.from_user.is_bot:
        return message.reply_to_message.from_user
    return message.from_user


async def compute_title(user_id: int, chat_id: int | None, stats_map: dict[str, float]) -> str:
    if not stats_map:
        return "🐣 Новичок замеров"
    if chat_id is not None:
        for key in ("елка", "мозг", "пятка", "писюн", "жопа", "сиськи"):
            top_rows = await get_top(key, chat_id=chat_id, limit=1)
            if top_rows and top_rows[0]["user_id"] == user_id:
                info = MEASURES[key]
                return f"👑 Абсолютный рекордсмен ({info['title']})"
    if stats_map.get("елка", 0) >= 10.0:
        return "🎄 Лесничий чата"
    if stats_map.get("мозг", 0) >= 1550.0:
        return "🧠 Мегамозг"
    if stats_map.get("хромосомы", 0) >= 50:
        return "🧬 Мутант науки"
    if stats_map.get("печень", 0) >= 1800:
        return "🥩 Титановая печень"
    if stats_map.get("сердце", 0) >= 400:
        return "❤️ Золотое сердце"
    return "📏 Уверенный замерщик"


async def check_and_unlock_achievements(user_id: int, streak: int, stats_map: dict[str, float]) -> list[str]:
    unlocked_titles = []
    candidates = []
    if len(stats_map) >= 1:
        candidates.append("first_measure")
    if streak >= 3:
        candidates.append("streak_3")
    if streak >= 7:
        candidates.append("streak_7")
    if stats_map.get("елка", 0) >= 10.0:
        candidates.append("tree_10")
    if stats_map.get("мозг", 0) >= 1600.0:
        candidates.append("brain_1600")
    if len(stats_map) >= 5:
        candidates.append("all_5")

    for key in candidates:
        if await unlock_achievement(user_id, key):
            title, _ = ACHIEVEMENT_MAP[key]
            unlocked_titles.append(title)
    return unlocked_titles


@dp.message(Command("start", "help"))
async def cmd_start(message: Message):
    u = message.from_user
    await upsert_user(u.id, u.username, u.first_name)
    if message.chat.type != "private":
        await register_chat_member(message.chat.id, u.id)
    user = await get_user(u.id)

    if not user or not user["gender"]:
        await message.answer(
            "Привет! Прежде чем начать замеры, выбери свой пол.\n"
            "От этого зависит список доступных органов и склонения в ответах:",
            reply_markup=gender_keyboard(),
        )
        return

    await message.answer(build_help_text(user["gender"]), parse_mode="HTML")


@dp.message(Command("gender"))
async def cmd_gender(message: Message):
    await upsert_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    await message.answer("Выбери свой пол:", reply_markup=gender_keyboard())


@dp.callback_query(F.data.startswith("set_gender:"))
async def cb_set_gender(callback: CallbackQuery):
    gender = callback.data.split(":", 1)[1]
    if gender not in ("male", "female"):
        await callback.answer("Ошибка", show_alert=True)
        return

    u = callback.from_user
    await upsert_user(u.id, u.username, u.first_name, gender=gender)
    label = "Мужчина 👨" if gender == "male" else "Женщина 👩"
    await callback.message.edit_text(
        f"Готово! Выбран пол: <b>{label}</b>.\n\n" + build_help_text(gender),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(Command("ach"))
async def cmd_ach(message: Message):
    if is_antispam_blocked(message.chat.id, message.from_user.id, ANTISPAM_SECONDS):
        return
    u = message.from_user
    unlocked = await get_user_achievements(u.id)
    lines = ["<b>🏆 Достижения:</b>\n"]
    for key, title, desc in ACHIEVEMENTS:
        mark = "✅" if key in unlocked else "🔒"
        lines.append(f"{mark} <b>{title}</b> — {desc}")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("me"))
@dp.message(F.text.lower() == "кто ми")
async def cmd_who_mi(message: Message):
    if is_antispam_blocked(message.chat.id, message.from_user.id, ANTISPAM_SECONDS):
        return
    target = resolve_target_user(message)
    await upsert_user(target.id, target.username, target.first_name)
    is_group = message.chat.type != "private"
    if is_group:
        await register_chat_member(message.chat.id, target.id)
    user = await get_user(target.id)
    if not user or not user["gender"]:
        if target.id == message.from_user.id:
            await message.answer("Сначала выбери пол!", reply_markup=gender_keyboard())
        else:
            await message.answer(f"{target.first_name} ещё не выбрал(а) пол в боте.")
        return

    rows = await get_user_stats(target.id)
    unlocked = await get_user_achievements(target.id)
    stats_map = {r["measure_key"]: r["value"] for r in rows}
    title = await compute_title(target.id, message.chat.id if is_group else None, stats_map)
    p = pron(user["gender"])
    streak = int(user.get("streak_days") or 0)
    total_m = int(user.get("total_measures") or 0)

    lines = [
        f"<b>{p['emoji']} Кто ми — {target.first_name}</b>",
        f"🏷 Титул: <b>{title}</b>",
        f"🔥 Стрик: <b>{streak} дн.</b> | 📊 Замеров: <b>{total_m}</b> | 🏆 Ачивок: <b>{len(unlocked)}/{len(ACHIEVEMENTS)}</b>",
    ]
    if stats_map:
        best_items = []
        for k, v in list(stats_map.items())[:4]:
            info = MEASURES.get(k)
            if info and (info["gender"] == "all" or info["gender"] == user["gender"]):
                best_items.append(f"{info['emoji']} {info['title']}: <b>{format_value(info, v)}</b>")
        if best_items:
            lines.append("\n" + "\n".join(best_items))

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("week"))
@dp.message(F.text.lower() == "итоги")
async def cmd_week_digest(message: Message):
    if is_antispam_blocked(message.chat.id, message.from_user.id, ANTISPAM_SECONDS):
        return
    chat_filter = None if message.chat.type == "private" else message.chat.id
    header = "<b>🏆 Чемпионы недели (чат)</b>" if chat_filter else "<b>🏆 Чемпионы недели (глобально)</b>"
    lines = [header + "\n"]
    found = False
    for key in ("елка", "мозг", "пятка", "сиськи", "писюн", "жопа", "легкие", "хромосомы"):
        rows = await get_top(key, chat_id=chat_filter, limit=1)
        if not rows:
            continue
        found = True
        info = MEASURES[key]
        r = rows[0]
        p = pron(r["gender"])
        lines.append(f"{info['emoji']} {info['title']}: {p['emoji']} <b>{r['first_name']}</b> — {format_value(info, r['value'])}")
    if not found:
        await message.answer("Пока нет данных для итогов — сделайте пару замеров!")
        return
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("stats"))
@dp.message(F.text.lower().in_({"стата", "статистика", "мои замеры"}))
async def cmd_stats(message: Message):
    if is_antispam_blocked(message.chat.id, message.from_user.id, ANTISPAM_SECONDS):
        return
    target = resolve_target_user(message)
    await upsert_user(target.id, target.username, target.first_name)
    if message.chat.type != "private":
        await register_chat_member(message.chat.id, target.id)
    user = await get_user(target.id)
    if not user or not user["gender"]:
        if target.id == message.from_user.id:
            await message.answer("Сначала выбери пол!", reply_markup=gender_keyboard())
        else:
            await message.answer(f"{target.first_name} ещё не выбрал(а) пол в боте.")
        return

    rows = await get_user_stats(target.id)
    unlocked = await get_user_achievements(target.id)
    if not rows:
        await message.answer(f"У {target.first_name} пока нет замеров! Напиши, например: <code>пятка</code>", parse_mode="HTML")
        return

    stats_map = {r["measure_key"]: r["value"] for r in rows}
    categories: dict[str, list[str]] = {}
    for key, val in stats_map.items():
        info = MEASURES.get(key)
        if not info:
            continue
        if info["gender"] != "all" and info["gender"] != user["gender"]:
            continue
        mut = get_mutation(target.id, key)
        mut_tag = f" <i>[{mut['label']}]</i>" if mut else ""
        categories.setdefault(info["category"], []).append(
            f"{info['emoji']} {info['title']}: <b>{format_value(info, val)}</b>{mut_tag}"
        )

    p = pron(user["gender"])
    streak = int(user.get("streak_days") or 0)
    total_m = int(user.get("total_measures") or 0)
    meta_line = f"\n🔥 Стрик: <b>{streak} дн.</b> | 📊 Замеров: <b>{total_m}</b> | 🏆 Ачивок: <b>{len(unlocked)}/{len(ACHIEVEMENTS)}</b>"

    lines = [f"<b>{p['emoji']} Статистика {target.first_name} ({p['poss']} параметры):</b>{meta_line}"]
    for cat, items in categories.items():
        lines.append(f"\n<b>{cat}</b>\n" + "\n".join(items))

    await message.answer("\n".join(lines), parse_mode="HTML")


async def send_top(message: Message, query_text: str, is_global: bool):
    if is_antispam_blocked(message.chat.id, message.from_user.id, ANTISPAM_SECONDS):
        return
    measure_key = find_measure_key(query_text)
    if not measure_key:
        await message.answer("Не знаю такого замера. Напиши /help, чтобы посмотреть список.")
        return

    info = MEASURES[measure_key]
    chat_filter = None if (is_global or message.chat.type == "private") else message.chat.id
    rows = await get_top(measure_key, chat_id=chat_filter, limit=10)
    if not rows:
        scope = "в общем рейтинге" if chat_filter is None else "в этом чате"
        await message.answer(f"В топе по параметру <b>{info['title']}</b> ({scope}) пока пусто.", parse_mode="HTML")
        return

    title_scope = "Глобальный топ-10" if chat_filter is None else "Топ-10 чата"
    lines = [f"<b>{info['emoji']} {title_scope}: {info['title']}</b>\n"]
    medals = ["🥇", "🥈", "🥉"]
    for idx, r in enumerate(rows, start=1):
        prefix = medals[idx - 1] if idx <= 3 else f"{idx}."
        p = pron(r["gender"])
        lines.append(f"{prefix} {p['emoji']} {r['first_name']} — <b>{format_value(info, r['value'])}</b>")

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("top"))
async def cmd_top_slash(message: Message):
    parts = message.text.strip().split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Пример: <code>/top пятка</code> или <code>глоб топ ёлка</code>", parse_mode="HTML")
        return
    await send_top(message, parts[1], is_global=False)


@dp.message(F.text.lower().startswith("глоб топ "))
async def cmd_global_top(message: Message):
    query = message.text.strip()[len("глоб топ "):]
    await send_top(message, query, is_global=True)


@dp.message(F.text.lower().startswith("топ "))
async def cmd_local_top(message: Message):
    query = message.text.strip()[len("топ "):]
    await send_top(message, query, is_global=False)


@dp.message(F.text)
async def handle_measure_text(message: Message):
    if message.text.startswith("/"):
        return

    measure_key = find_measure_key(message.text)
    if not measure_key:
        return

    if is_antispam_blocked(message.chat.id, message.from_user.id, ANTISPAM_SECONDS):
        return

    u = message.from_user
    await upsert_user(u.id, u.username, u.first_name)
    is_group = message.chat.type != "private"
    if is_group:
        await register_chat_member(message.chat.id, u.id)
    user = await get_user(u.id)

    if not user or not user["gender"]:
        await message.answer("Сначала выбери свой пол, чтобы замерить!", reply_markup=gender_keyboard())
        return

    info = MEASURES[measure_key]
    p = pron(user["gender"])

    if info["gender"] != "all" and info["gender"] != user["gender"]:
        await message.answer(
            f"❌ Замер <b>{info['title']}</b> недоступен для твоего пола ({p['emoji']}).\n"
            f"Используй /help, чтобы увидеть свой список.",
            parse_mode="HTML",
        )
        return

    existing = await get_measurement(u.id, measure_key)
    mut = get_mutation(u.id, measure_key)
    cd_seconds = int(COOLDOWN_SECONDS * (mut["cd_mult"] if mut else 1.0))

    now = time.time()
    if existing and (now - existing["last_measured_at"] < cd_seconds):
        left = int(cd_seconds - (now - existing["last_measured_at"]))
        mins, secs = divmod(left, 60)
        await message.answer(
            f"⏳ {u.first_name}, ты уже {p['done']} <b>{info['title']}</b>!\n"
            f"Текущий размер: <b>{format_value(info, existing['value'])}</b>.\n"
            f"Попробуй снова через {mins} мин. {secs} сек.",
            parse_mode="HTML",
        )
        return

    streak, total_measures = await update_streak_and_count(u.id)
    streak_bonus = 1.0 + min(streak * 0.05, 0.35)

    time_mod = get_time_modifier(datetime.now().hour)
    active_event = consume_chat_event(message.chat.id) if is_group else None
    event_mult_max = active_event["mult_max"] if active_event else 1.0
    event_mult_min = active_event["mult_min"] if active_event else 1.0
    mut_mult_max = mut["mult_max"] if mut else 1.0
    mut_mult_min = mut["mult_min"] if mut else 1.0

    crit_chance = 0.08 + time_mod["crit_bonus"]
    if active_event and active_event["key"] == "frost":
        crit_chance += 0.15

    current_val = existing["value"] if existing else info["base"]
    adjusted_max = info["delta_max"] * streak_bonus * event_mult_max * time_mod["mult_max"] * mut_mult_max
    adjusted_min = info["delta_min"] * event_mult_min * time_mod["mult_min"] * mut_mult_min
    raw_delta = random.uniform(adjusted_min, adjusted_max)

    crit_banner = ""
    if random.random() < crit_chance:
        raw_delta *= 2.0
        crit_banner = random.choice(CRIT_GROW_TEXTS if raw_delta > 0 else CRIT_SHRINK_TEXTS)

    if info.get("is_int"):
        delta = round(raw_delta)
        if delta == 0:
            delta = 1
    else:
        delta = round(raw_delta, 1)
        if delta == 0.0:
            delta = 0.5

    new_val = max(info["min_val"], round(current_val + delta, 1))
    actual_delta = round(new_val - current_val, 1)
    await save_measurement(u.id, measure_key, new_val)

    # Редкая мутация параметра (6% шанс)
    new_mutation = None
    if random.random() < 0.06:
        new_mutation = random.choice(MUTATIONS)
        set_mutation(u.id, measure_key, new_mutation)

    # Редкий бонус (5%): бесплатный реролл кулдауна
    reroll_granted = False
    if random.random() < 0.05:
        await reset_measurement_cooldown(u.id, measure_key)
        reroll_granted = True

    if actual_delta > 0:
        sign = f"+{int(actual_delta)}" if info.get("is_int") else f"+{actual_delta}"
        change_text = f"увеличился/вырос на <b>{sign} {info['unit']}</b> 📈"
    elif actual_delta < 0:
        sign = f"{int(actual_delta)}" if info.get("is_int") else f"{actual_delta}"
        change_text = f"уменьшился на <b>{sign} {info['unit']}</b> 📉"
    else:
        change_text = "не изменился (уже на минимуме) 😐"

    lines = [f"<i>{time_mod['label']}</i>"]
    if active_event:
        lines.append(f"🎲 Сработал ивент: <b>{active_event['title']}</b>")
    if crit_banner:
        lines.append(crit_banner)
    lines.append(
        f"{info['emoji']} {u.first_name}, {p['poss']} параметр <b>{info['title']}</b> {change_text}\n"
        f"Теперь он составляет: <b>{format_value(info, new_val)}</b>"
    )
    if streak >= 2:
        lines.append(f"🔥 Стрик: <b>{streak} дн.</b> (+{int((streak_bonus - 1) * 100)}% к макс. росту)")
    if new_mutation:
        lines.append(f"🧪 <b>Новая мутация!</b> {new_mutation['label']} ({new_mutation['desc']})")
    if reroll_granted:
        lines.append("🎟 <b>Удача!</b> Кулдаун на этот замер сброшен — можно замерить ещё раз!")

    quote = get_measure_quote(measure_key, new_val)
    if quote:
        lines.append(f"\n💬 <i>«{quote}»</i>")

    stats_rows = await get_user_stats(u.id)
    stats_map = {r["measure_key"]: r["value"] for r in stats_rows}
    new_achs = await check_and_unlock_achievements(u.id, streak, stats_map)
    if new_achs:
        lines.append("\n🏆 Новое достижение: " + ", ".join(f"<b>{t}</b>" for t in new_achs))

    spawned_event = tick_chat_event(message.chat.id, CHAT_EVENTS, every_n=15) if is_group else None
    if spawned_event:
        lines.append(f"\n📣 <b>Новый ивент в чате: {spawned_event['title']}</b>\n{spawned_event['text']}")

    await message.answer("\n".join(lines), parse_mode="HTML")


async def main():
    if not BOT_TOKEN:
        raise ValueError("Не задан BOT_TOKEN в .env!")
    await init_db()
    try:
        await dp.start_polling(bot)
    finally:
        await close_pool()


if __name__ == "__main__":
    asyncio.run(main())
