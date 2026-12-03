"""
SUS STATION - A social deduction game for Telegram groups, now with animated GIF scenes
and live countdown timers.

Setup:
  1. Create a bot with @BotFather and copy the token.
  2. pip install "python-telegram-bot>=20.0"
  3. Set your token:  export BOT_TOKEN="123456:ABC..."   (Windows: set BOT_TOKEN=...)
  4. python sus_station_bot.py      (the GIFs live in ./assets, regenerate with: python make_gifs.py)
  5. Add the bot to a group. Every player must open the bot in private chat and press /start once
     (so the bot can DM them their secret role).

Group commands:
  /newgame   - create a lobby
  /join      - join the lobby
  /leave     - leave the lobby
  /players   - list players
  /startgame - start (host only, min 4 players)
  /endgame   - stop the game (host only)
  /rules     - how to play

Want different GIFs? Put any GIF/MP4 URL (or a Telegram file_id) in CUSTOM_GIFS below
and it will be used instead of the bundled animation for that scene.
"""

import asyncio
import html
import logging
import os
import random
from collections import Counter

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("sus_station")

TOKEN = os.environ.get("BOT_TOKEN", "PUT_YOUR_BOT_TOKEN_HERE")

# ---------------- Settings ----------------
MIN_PLAYERS = 4
MAX_PLAYERS = 15
TASK_TIME = 45        # seconds for the task / kill phase
DISCUSS_TIME = 60     # seconds of discussion after a round
VOTE_TIME = 45        # seconds to vote
TASKS_PER_CREW = 3    # tasks each crewmate must finish for a task win
LOBBY_TIME = 90       # registration time; then auto-starts if >= MIN_PLAYERS joined, else cancels
TICK = 10             # how often (seconds) the live countdown message updates

# ---------------- GIFs ----------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GIF_DIR = os.path.join(BASE_DIR, "assets")
# scenes: launch lobby role_imp role_crew night body safe meeting vote eject win_crew win_imp
# Override any scene with your own link, e.g.  "body": "https://media.giphy.com/media/xxxx/giphy.gif"
CUSTOM_GIFS: dict[str, str] = {}
_file_ids: dict[str, str] = {}   # cache of Telegram file_ids so each GIF is uploaded only once

COLORS = ["🔴 Red", "🔵 Blue", "🟢 Green", "🟡 Yellow", "🟠 Orange", "🟣 Purple", "⚫ Black",
          "⚪ White", "🟤 Brown", "🩷 Pink", "🩵 Cyan", "💚 Lime", "❤️ Maroon", "💛 Banana", "🩶 Gray"]
ROOMS = ["Electrical", "MedBay", "Cafeteria", "Navigation", "Reactor", "Storage",
         "Admin", "O2", "Weapons", "Security", "Engine Room", "Communications"]
TASKS = ["Fix Wiring", "Swipe Card", "Empty Garbage", "Fuel Engines", "Download Data",
         "Align Engine Output", "Clear Asteroids", "Calibrate Distributor", "Submit Scan",
         "Reboot Wi-Fi", "Prime Shields", "Chart Course"]
KILL_LINES = [
    "{v} was found motionless in <b>{r}</b>. The lights flickered once... then nothing.",
    "A scream echoed from <b>{r}</b>. {v} didn't make it.",
    "{v} went to check <b>{r}</b> and never came back.",
    "Someone stumbled onto {v} in <b>{r}</b>. Cold. Silent. Gone.",
]
SAFE_LINES = [
    "The night passed quietly. Too quietly...",
    "Everyone made it through. Somebody is hiding a very good poker face.",
    "No bodies this round. The Impostor is waiting.",
]


class Game:
    def __init__(self, chat_id: int, host_id: int):
        self.chat_id = chat_id
        self.host_id = host_id
        self.players: dict[int, str] = {}
        self.colors: dict[int, str] = {}
        self.alive: set[int] = set()
        self.impostors: set[int] = set()
        self.phase = "lobby"          # lobby | tasks | discuss | vote | over
        self.kill_choices: dict[int, int] = {}
        self.did_task: set[int] = set()
        self.votes: dict[int, str] = {}
        self.vote_event = asyncio.Event()
        self.vote_msg = None
        self.vote_left = VOTE_TIME
        self.tasks_done = 0
        self.tasks_total = 0
        self.loop_task: asyncio.Task | None = None
        self.lobby_task: asyncio.Task | None = None
        self.lobby_msg = None
        self.lobby_render = None
        self.lobby_left = LOBBY_TIME
        self.join_kb = None
        self.title = "the group"

    def name(self, uid: int) -> str:
        color = self.colors.get(uid, "")
        return f"{color} <b>{html.escape(self.players[uid])}</b>".strip()

    def crew_alive(self) -> set[int]:
        return self.alive - self.impostors

    def imp_alive(self) -> set[int]:
        return self.alive & self.impostors


games: dict[int, Game] = {}


# ---------------- Helpers ----------------
async def send(bot, chat_id, text, kb=None):
    try:
        return await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except (Forbidden, BadRequest) as e:
        log.warning("Send to %s failed: %s", chat_id, e)
        return None


async def send_gif(bot, chat_id, key: str, caption: str = "", kb=None):
    """Send a GIF scene with a caption. Falls back to plain text if anything goes wrong."""
    cap = caption if len(caption) <= 1000 else ""
    sources = []
    if key in CUSTOM_GIFS:
        sources.append(("custom", CUSTOM_GIFS[key]))
    if key in _file_ids:
        sources.append(("cached", _file_ids[key]))
    # GIFs may sit in ./assets or directly next to this file (easier to upload to GitHub)
    for folder in (GIF_DIR, BASE_DIR):
        path = os.path.join(folder, f"{key}.gif")
        if os.path.exists(path):
            sources.append(("file", path))
            break

    for kind, src in sources:
        try:
            if kind == "file":
                with open(src, "rb") as f:
                    msg = await bot.send_animation(chat_id, f, caption=cap or None, parse_mode=ParseMode.HTML,
                                                   reply_markup=kb if cap or not caption else None)
                if msg.animation:
                    _file_ids[key] = msg.animation.file_id
            else:
                msg = await bot.send_animation(chat_id, src, caption=cap or None, parse_mode=ParseMode.HTML,
                                               reply_markup=kb if cap or not caption else None)
            if caption and not cap:                      # caption was too long for a GIF, send it separately
                return await send(bot, chat_id, caption, kb)
            return msg
        except Forbidden as e:
            log.warning("GIF to %s blocked: %s", chat_id, e)
            return None
        except TelegramError as e:
            log.warning("GIF '%s' via %s failed: %s", key, kind, e)
            if kind == "cached":
                _file_ids.pop(key, None)
    return await send(bot, chat_id, caption, kb) if caption else None


async def edit_live(msg, text: str, kb=None):
    """Edit a message's text or GIF caption, ignoring harmless errors (rate limits, not modified)."""
    if not msg:
        return
    try:
        if msg.animation or msg.video or msg.photo:
            await msg.edit_caption(caption=text[:1024], parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except TelegramError:
        pass


def is_group(update: Update) -> bool:
    return update.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)


def progress_bar(g: Game) -> str:
    total = max(g.tasks_total, 1)
    filled = min(10, int(10 * g.tasks_done / total))
    return f"[{'🟩' * filled}{'⬜' * (10 - filled)}] {g.tasks_done}/{g.tasks_total}"


def timer_bar(left: int, total: int) -> str:
    filled = max(0, min(10, round(10 * left / total)))
    return f"⏳ {'▰' * filled}{'▱' * (10 - filled)} <b>{max(left, 0)}s</b>"


def impostor_count(n: int) -> int:
    if n <= 6:
        return 1
    if n <= 10:
        return 2
    return 3


async def countdown(msg, render, seconds: int, kb=None):
    """Sleep for `seconds`, refreshing the message every TICK seconds with render(seconds_left)."""
    left = seconds
    while left > 0:
        step = min(TICK, left)
        await asyncio.sleep(step)
        left -= step
        if left > 0:
            await edit_live(msg, render(left), kb)
    await edit_live(msg, render(0), kb)


# ---------------- Commands ----------------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == ChatType.PRIVATE:
        args = context.args or []
        if args and args[0].startswith("join_"):
            await join_from_dm(update, context, args[0][5:])
            return
        await send_gif(context.bot, update.effective_chat.id, "lobby",
                       "🚀 Welcome to <b>Sus Station</b>!\n\nYou're all set. I'll send your secret role and "
                       "actions here during games. Go back to your group and type /join.")
    else:
        await cmd_rules(update, context)


async def cmd_rules(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🛸 <b>SUS STATION — How to play</b>\n\n"
        "Some players are secretly <b>Impostors</b> 🔪. Everyone else is a <b>Crewmate</b> 🧑‍🚀.\n\n"
        "<b>Each round:</b>\n"
        f"1️⃣ <b>Task phase</b> ({TASK_TIME}s) — check your DM. Crewmates do tasks, Impostors pick someone to kill.\n"
        f"2️⃣ <b>Discussion</b> ({DISCUSS_TIME}s) — talk in the group, find who's sus.\n"
        f"3️⃣ <b>Voting</b> ({VOTE_TIME}s) — vote someone out, or skip.\n\n"
        "<b>Crewmates win</b> by ejecting all Impostors or finishing all tasks.\n"
        "<b>Impostors win</b> when they equal or outnumber the Crewmates.\n\n"
        "👻 Dead crewmates can still do tasks as ghosts, but must stay quiet in chat!\n\n"
        "Start with /newgame", parse_mode=ParseMode.HTML)


async def cmd_newgame(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_group(update):
        await update.message.reply_text("Add me to a group to play!")
        return
    chat_id = update.effective_chat.id
    if chat_id in games:
        await update.message.reply_text("A game is already running here. Use /join or /endgame.")
        return
    g = Game(chat_id, update.effective_user.id)
    games[chat_id] = g
    g.title = update.effective_chat.title or "the group"
    g.join_kb = InlineKeyboardMarkup([[InlineKeyboardButton(
        "🚀 Join the game", url=f"https://t.me/{context.bot.username}?start=join_{chat_id}")]])

    def render(left):
        g.lobby_left = left
        crew = roster(g) if g.players else "  — nobody yet —"
        return (f"🛸 <b>Registration open</b> · 👥 {len(g.players)}/{MAX_PLAYERS} · {max(left, 0)}s left\n\n"
                f"<b>Players on board:</b>\n{crew}\n\n{timer_bar(left, LOBBY_TIME)}\n\n"
                "Press <b>Join the game</b>, then hit <b>Start</b> in the bot chat.\n"
                f"Host can start early with /startgame; otherwise it auto-starts when time is up (min {MIN_PLAYERS}).")

    g.lobby_render = render
    g.lobby_msg = await send_gif(context.bot, chat_id, "lobby", render(LOBBY_TIME), g.join_kb)
    try:
        await context.bot.pin_chat_message(chat_id, g.lobby_msg.message_id)
    except (TelegramError, AttributeError):
        await context.bot.send_message(chat_id, "ℹ️ Make me an admin with 'Pin messages' so I can pin the lobby.") \
            if g.lobby_msg else None
    g.lobby_task = asyncio.create_task(lobby_timer(context.application, g))
    await add_player(update, context, g)


def roster(g: Game) -> str:
    return "\n".join(f"{i}&gt; {html.escape(n)}" for i, n in enumerate(g.players.values(), 1)) or "—"


async def refresh_lobby(g: Game):
    if g.lobby_msg and g.lobby_render and g.phase == "lobby":
        await edit_live(g.lobby_msg, g.lobby_render(g.lobby_left), g.join_kb)


async def close_lobby(bot, g: Game, text: str):
    """Replace the lobby message with a final text (removes the Join button) and unpin it."""
    await edit_live(g.lobby_msg, text, None)
    if g.lobby_msg:
        try:
            await bot.unpin_chat_message(g.chat_id, g.lobby_msg.message_id)
        except TelegramError:
            pass


async def lobby_timer(app: Application, g: Game):
    """Cancel the lobby if the host doesn't start the game in time."""
    try:
        await countdown(g.lobby_msg, g.lobby_render, LOBBY_TIME, g.join_kb)
    except asyncio.CancelledError:
        return
    if g.phase != "lobby" or games.get(g.chat_id) is not g:
        return
    if len(g.players) >= MIN_PLAYERS:
        await begin_game(app, g)          # enough players: auto-start
    else:
        games.pop(g.chat_id, None)
        await close_lobby(app.bot, g, f"⌛ <b>Lobby expired</b> — only {len(g.players)} joined (need {MIN_PLAYERS}):\n"
                                      f"{roster(g)}\n\nMake a new one with /newgame")


async def join_from_dm(update: Update, context: ContextTypes.DEFAULT_TYPE, payload: str):
    """Player pressed the Join button on the pinned lobby and then Start in the bot chat."""
    try:
        g = games.get(int(payload))
    except ValueError:
        g = None
    user = update.effective_user
    if not g or g.phase != "lobby":
        await update.message.reply_text("That lobby is closed or the game already started.")
    elif user.id in g.players:
        await update.message.reply_text("You're already on the ship. Go back to the group! 🚀")
    elif len(g.players) >= MAX_PLAYERS:
        await update.message.reply_text("The ship is full!")
    else:
        g.players[user.id] = user.first_name
        await update.message.reply_text(
            f"✅ You joined the game in <b>{html.escape(g.title)}</b>! Go back to the group and wait for the host.",
            parse_mode=ParseMode.HTML)
        await refresh_lobby(g)


async def add_player(update: Update, context: ContextTypes.DEFAULT_TYPE, g: Game):
    user = update.effective_user
    if user.id in g.players:
        await update.message.reply_text("You're already in the lobby.")
        return
    if len(g.players) >= MAX_PLAYERS:
        await update.message.reply_text("The ship is full!")
        return
    try:
        await context.bot.send_message(
            user.id, f"✅ You joined the game in <b>{html.escape(update.effective_chat.title or 'the group')}</b>.",
            parse_mode=ParseMode.HTML)
    except (Forbidden, BadRequest):
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(
            "▶️ Start the bot", url=f"https://t.me/{context.bot.username}?start=join")]])
        await update.message.reply_text(
            f"{html.escape(user.first_name)}, I can't DM you yet. Press the button, hit Start, then /join again.",
            reply_markup=kb)
        return
    g.players[user.id] = user.first_name
    await refresh_lobby(g)
    await update.message.reply_text(
        f"🧑‍🚀 {html.escape(user.first_name)} joined! ({len(g.players)} players)", parse_mode=ParseMode.HTML)


async def cmd_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_group(update):
        return
    g = games.get(update.effective_chat.id)
    if not g:
        await update.message.reply_text("No lobby yet. Create one with /newgame")
        return
    if g.phase != "lobby":
        await update.message.reply_text("The game has already started. Wait for the next one!")
        return
    await add_player(update, context, g)


async def cmd_leave(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = games.get(update.effective_chat.id)
    uid = update.effective_user.id
    if not g or g.phase != "lobby" or uid not in g.players:
        return
    del g.players[uid]
    await refresh_lobby(g)
    await update.message.reply_text(f"👋 {html.escape(update.effective_user.first_name)} left the lobby.")
    if not g.players:
        if g.lobby_task:
            g.lobby_task.cancel()
        games.pop(g.chat_id, None)
        await close_lobby(context.bot, g, "🚫 Lobby closed — everyone left.")
        await update.message.reply_text("Lobby is empty, game cancelled.")
    elif uid == g.host_id:
        g.host_id = next(iter(g.players))
        await update.message.reply_text(f"New host: {html.escape(g.players[g.host_id])}")


async def cmd_players(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = games.get(update.effective_chat.id)
    if not g:
        await update.message.reply_text("No game here. /newgame to create one.")
        return
    lines = []
    for uid in g.players:
        status = "" if g.phase == "lobby" else (" — alive" if uid in g.alive else " — 💀")
        lines.append(f"• {g.name(uid)}{status}")
    await update.message.reply_text("👥 <b>Players</b>\n" + "\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_startgame(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = games.get(update.effective_chat.id)
    if not g or g.phase != "lobby":
        return
    if update.effective_user.id != g.host_id:
        await update.message.reply_text("Only the host can start the game.")
        return
    if len(g.players) < MIN_PLAYERS:
        await update.message.reply_text(f"Need at least {MIN_PLAYERS} players (have {len(g.players)}).")
        return
    if g.lobby_task:
        g.lobby_task.cancel()
    await begin_game(context.application, g)


async def begin_game(app: Application, g: Game):
    """Assign roles and launch. Used by /startgame and by the lobby auto-start."""
    bot = app.bot
    g.phase = "starting"
    await close_lobby(bot, g, f"🚀 <b>Registration closed</b> — {len(g.players)} players boarded:\n{roster(g)}\n\nGood luck!")

    uids = list(g.players)
    random.shuffle(uids)
    for uid, color in zip(uids, random.sample(COLORS, len(uids))):
        g.colors[uid] = color
    g.alive = set(uids)
    g.impostors = set(random.sample(uids, impostor_count(len(uids))))
    g.tasks_total = len(g.crew_alive()) * TASKS_PER_CREW

    await send_gif(bot, g.chat_id, "launch",
                   f"🚀 <b>The ship has launched!</b>\n\n{len(uids)} players aboard. "
                   f"There {'is' if len(g.impostors) == 1 else 'are'} <b>{len(g.impostors)} Impostor"
                   f"{'' if len(g.impostors) == 1 else 's'}</b> among us... 👀\n\nCheck your DM for your role!")

    for uid in uids:
        if uid in g.impostors:
            mates = [g.name(i) for i in g.impostors if i != uid]
            extra = f"\nYour fellow impostor(s): {', '.join(mates)}" if mates else ""
            await send_gif(bot, uid, "role_imp",
                           f"🔪 You are an <b>IMPOSTOR</b>, {g.colors[uid]}.\n"
                           f"Kill the crew without getting caught. Blend in during discussions!{extra}")
        else:
            await send_gif(bot, uid, "role_crew",
                           f"🧑‍🚀 You are a <b>CREWMATE</b>, {g.colors[uid]}.\n"
                           "Do your tasks and find the Impostor(s)!")

    g.loop_task = asyncio.create_task(game_loop(app, g))


async def cmd_endgame(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = games.get(update.effective_chat.id)
    if not g:
        return
    if update.effective_user.id != g.host_id:
        await update.message.reply_text("Only the host can end the game.")
        return
    for t in (g.loop_task, g.lobby_task):
        if t:
            t.cancel()
    games.pop(g.chat_id, None)
    if g.phase == "lobby":
        await close_lobby(context.bot, g, "🛑 Lobby closed by the host.")
    await update.message.reply_text("🛑 Game ended by the host.")


# ---------------- Game flow ----------------
async def game_loop(app: Application, g: Game):
    bot = app.bot
    try:
        await asyncio.sleep(4)        # let everyone read their role
        rnd = 1
        while True:
            await task_phase(bot, g, rnd)
            if await check_win(bot, g):
                break
            await discussion_phase(bot, g)
            await vote_phase(bot, g)
            if await check_win(bot, g):
                break
            rnd += 1
    except asyncio.CancelledError:
        pass
    except Exception:
        log.exception("Game loop crashed")
        await send(bot, g.chat_id, "⚠️ Something went wrong, the game was stopped.")
    finally:
        g.phase = "over"
        if games.get(g.chat_id) is g:
            games.pop(g.chat_id, None)


async def task_phase(bot, g: Game, rnd: int):
    g.phase = "tasks"
    g.kill_choices = {}
    g.did_task = set()

    def render(left):
        return (f"🌙 <b>Round {rnd} — Task phase</b>\n"
                f"Everyone check your DM! Crewmates, do your tasks. Impostors... do your thing. 🔪\n\n"
                f"Task progress: {progress_bar(g)}\n{timer_bar(left, TASK_TIME)}")

    banner = await send_gif(bot, g.chat_id, "night", render(TASK_TIME))

    for uid in g.players:
        task_name = random.choice(TASKS)
        task_btn = InlineKeyboardButton(f"🔧 {task_name}", callback_data=f"task|{g.chat_id}")
        if uid in g.impostors:
            if uid not in g.alive:
                continue
            rows = [[InlineKeyboardButton(f"🔪 {g.colors[t]} {g.players[t]}",
                                          callback_data=f"kill|{g.chat_id}|{t}")]
                    for t in g.crew_alive()]
            rows.append([InlineKeyboardButton(f"🔧 Fake task: {task_name}", callback_data=f"task|{g.chat_id}")])
            await send(bot, uid, f"🔪 <b>Round {rnd}</b> — Choose your victim:", InlineKeyboardMarkup(rows))
        elif uid in g.alive:
            await send(bot, uid, f"🧑‍🚀 <b>Round {rnd}</b> — Complete your task:", InlineKeyboardMarkup([[task_btn]]))
        else:
            await send(bot, uid, f"👻 <b>Round {rnd}</b> — Ghosts can still help! Do a task:",
                       InlineKeyboardMarkup([[task_btn]]))

    await countdown(banner, render, TASK_TIME)

    g.phase = "resolving"
    valid = [t for imp, t in g.kill_choices.items() if imp in g.alive and t in g.crew_alive()]
    if valid:
        counts = Counter(valid)
        top = max(counts.values())
        victim = random.choice([t for t, c in counts.items() if c == top])
        g.alive.discard(victim)
        line = random.choice(KILL_LINES).format(v=g.name(victim), r=random.choice(ROOMS))
        await send_gif(bot, g.chat_id, "body",
                       f"🚨 <b>DEAD BODY REPORTED!</b>\n\n{line} 💀\n\nTask progress: {progress_bar(g)}")
        await send(bot, victim, "💀 You were killed! You're a ghost now — you can still do tasks, but stay quiet in the group.")
    else:
        await send_gif(bot, g.chat_id, "safe",
                       f"☀️ {random.choice(SAFE_LINES)}\n\nTask progress: {progress_bar(g)}")
    await asyncio.sleep(3)


async def discussion_phase(bot, g: Game):
    g.phase = "discuss"
    alive = "\n".join(f"• {g.name(u)}" for u in g.alive)

    def render(left):
        return (f"🗣️ <b>Emergency Meeting!</b>\n\nWho's sus? Discuss now!\n"
                f"👻 Ghosts, please stay quiet.\n\n<b>Alive:</b>\n{alive}\n\n{timer_bar(left, DISCUSS_TIME)}")

    banner = await send_gif(bot, g.chat_id, "meeting", render(DISCUSS_TIME))
    await countdown(banner, render, DISCUSS_TIME)


def vote_keyboard(g: Game) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"{g.colors[u]} {g.players[u]}", callback_data=f"vote|{g.chat_id}|{u}")]
            for u in g.alive]
    rows.append([InlineKeyboardButton("⏭️ Skip vote", callback_data=f"vote|{g.chat_id}|skip")])
    return InlineKeyboardMarkup(rows)


def vote_text(g: Game) -> str:
    voted = ", ".join(html.escape(g.players[u]) for u in g.votes) or "nobody yet"
    return (f"🗳️ <b>VOTING TIME!</b>\nOnly alive players can vote. You can change your vote.\n\n"
            f"Voted ({len(g.votes)}/{len(g.alive)}): {voted}\n{timer_bar(g.vote_left, VOTE_TIME)}")


async def vote_phase(bot, g: Game):
    g.phase = "vote"
    g.votes = {}
    g.vote_left = VOTE_TIME
    g.vote_event.clear()
    await send_gif(bot, g.chat_id, "vote")
    g.vote_msg = await send(bot, g.chat_id, vote_text(g), vote_keyboard(g))

    while g.vote_left > 0 and not g.vote_event.is_set():
        step = min(TICK, g.vote_left)
        try:
            await asyncio.wait_for(g.vote_event.wait(), timeout=step)
        except asyncio.TimeoutError:
            pass
        g.vote_left -= step
        if g.vote_left > 0 and not g.vote_event.is_set() and g.vote_msg:
            try:
                await g.vote_msg.edit_text(vote_text(g), parse_mode=ParseMode.HTML, reply_markup=vote_keyboard(g))
            except TelegramError:
                pass
    g.phase = "resolving"

    if g.vote_msg:
        try:
            await g.vote_msg.edit_reply_markup(None)
        except TelegramError:
            pass

    tally = Counter(v for u, v in g.votes.items() if u in g.alive)
    lines = []
    for target, c in tally.most_common():
        label = "⏭️ Skip" if target == "skip" else g.name(int(target))
        lines.append(f"{label}: {c}")
    summary = "\n".join(lines) or "No one voted."

    ejected = None
    if tally:
        top = max(tally.values())
        leaders = [t for t, c in tally.items() if c == top]
        if len(leaders) == 1 and leaders[0] != "skip":
            ejected = int(leaders[0])

    if ejected is None:
        await send(bot, g.chat_id, f"📊 <b>Results</b>\n{summary}\n\n🤷 No one was ejected. (Tie or skipped)")
        return

    g.alive.discard(ejected)
    was_imp = ejected in g.impostors
    left = len(g.imp_alive())
    await send_gif(bot, g.chat_id, "eject",
                   f"📊 <b>Results</b>\n{summary}\n\n{g.name(ejected)} is drifting into the void... 🌌")
    await asyncio.sleep(4)
    await send(bot, g.chat_id,
               f"{'😈 ' + g.name(ejected) + ' <b>WAS</b> an Impostor!' if was_imp else '😇 ' + g.name(ejected) + ' was <b>NOT</b> an Impostor.'}\n"
               f"{left} Impostor{'' if left == 1 else 's'} remain{'s' if left == 1 else ''}.")
    await send(bot, ejected, "🚀 You were ejected! You're a ghost now — stay quiet in the group.")


async def check_win(bot, g: Game) -> bool:
    winner, reason = None, ""
    if not g.imp_alive():
        winner, reason = "crew", "All Impostors were ejected!"
    elif len(g.imp_alive()) >= len(g.crew_alive()):
        winner, reason = "imp", "The Impostors took over the ship!"
    elif g.tasks_done >= g.tasks_total:
        winner, reason = "crew", "All tasks completed!"
    if not winner:
        return False

    g.phase = "over"
    roles = "\n".join(f"{'🔪' if u in g.impostors else '🧑‍🚀'} {g.name(u)}"
                      f"{'' if u in g.alive else ' 💀'}" for u in g.players)
    title = "🎉 <b>VICTORY FOR THE CREWMATES!</b>" if winner == "crew" else "😈 <b>IMPOSTORS WIN!</b>"
    await send_gif(bot, g.chat_id, "win_crew" if winner == "crew" else "win_imp",
                   f"{title}\n{reason}\n\n<b>Roles:</b>\n{roles}\n\nPlay again with /newgame")
    return True


# ---------------- Button handler ----------------
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    parts = q.data.split("|")
    action, chat_id = parts[0], int(parts[1])
    g = games.get(chat_id)
    if not g or uid not in g.players:
        await q.answer("This game is over or you're not in it.", show_alert=True)
        return

    if action == "task":
        if g.phase != "tasks":
            await q.answer("Too late! The task phase is over.", show_alert=True)
            return
        if uid in g.did_task:
            await q.answer("You already did your task this round.")
            return
        g.did_task.add(uid)
        if uid in g.impostors:
            await q.answer("You pretended to do a task 😈")
            if uid in g.alive:
                return  # keep kill buttons visible
            await q.edit_message_text("😈 Faked a task.")
            return
        g.tasks_done += 1
        await q.answer("Task complete! ✅")
        await q.edit_message_text(f"✅ Task complete! Ship progress: {progress_bar(g)}")
        return

    if action == "kill":
        target = int(parts[2])
        if g.phase != "tasks" or uid not in g.imp_alive():
            await q.answer("You can't do that now.", show_alert=True)
            return
        if target not in g.crew_alive():
            await q.answer("That target is not available.", show_alert=True)
            return
        g.kill_choices[uid] = target
        await q.answer("Target locked 🔪")
        await q.edit_message_text(f"🔪 You chose to kill {g.name(target)}. Results after the round.",
                                  parse_mode=ParseMode.HTML)
        return

    if action == "vote":
        if g.phase != "vote":
            await q.answer("Voting is closed.", show_alert=True)
            return
        if uid not in g.alive:
            await q.answer("Ghosts can't vote 👻", show_alert=True)
            return
        target = parts[2]
        if target != "skip" and int(target) not in g.alive:
            await q.answer("That player is not alive.", show_alert=True)
            return
        g.votes[uid] = target
        await q.answer("Skipped ⏭️" if target == "skip" else f"You voted {g.players[int(target)]}")
        try:
            await q.edit_message_text(vote_text(g), parse_mode=ParseMode.HTML, reply_markup=vote_keyboard(g))
        except BadRequest:
            pass
        if len(g.votes) >= len(g.alive):
            g.vote_event.set()


def main():
    if TOKEN == "PUT_YOUR_BOT_TOKEN_HERE":
        raise SystemExit("Set your BOT_TOKEN environment variable first!")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("rules", cmd_rules))
    app.add_handler(CommandHandler("help", cmd_rules))
    app.add_handler(CommandHandler("newgame", cmd_newgame))
    app.add_handler(CommandHandler("join", cmd_join))
    app.add_handler(CommandHandler("leave", cmd_leave))
    app.add_handler(CommandHandler("players", cmd_players))
    app.add_handler(CommandHandler("startgame", cmd_startgame))
    app.add_handler(CommandHandler("endgame", cmd_endgame))
    app.add_handler(CallbackQueryHandler(on_button))
    log.info("Sus Station bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
