"""
SUS STATION - An Among Us style social deduction game for Telegram groups.

Setup:
  1. Create a bot with @BotFather and copy the token.
  2. pip install "python-telegram-bot>=20.0"
  3. Set your token:  export BOT_TOKEN="123456:ABC..."   (Windows: set BOT_TOKEN=...)
  4. python sus_station_bot.py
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
"""

import asyncio
import html
import logging
import os
import random
from collections import Counter

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden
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

COLORS = ["🔴 Red", "🔵 Blue", "🟢 Green", "🟡 Yellow", "🟠 Orange", "🟣 Purple", "⚫ Black",
          "⚪ White", "🟤 Brown", "🩷 Pink", "🩵 Cyan", "💚 Lime", "❤️ Maroon", "💛 Banana", "🩶 Gray"]
ROOMS = ["Electrical", "MedBay", "Cafeteria", "Navigation", "Reactor", "Storage",
         "Admin", "O2", "Weapons", "Security", "Engine Room", "Communications"]
TASKS = ["Fix Wiring", "Swipe Card", "Empty Garbage", "Fuel Engines", "Download Data",
         "Align Engine Output", "Clear Asteroids", "Calibrate Distributor", "Submit Scan",
         "Reboot Wi-Fi", "Prime Shields", "Chart Course"]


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
        self.tasks_done = 0
        self.tasks_total = 0
        self.loop_task: asyncio.Task | None = None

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


def is_group(update: Update) -> bool:
    return update.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)


def progress_bar(g: Game) -> str:
    total = max(g.tasks_total, 1)
    filled = min(10, int(10 * g.tasks_done / total))
    return f"[{'🟩' * filled}{'⬜' * (10 - filled)}] {g.tasks_done}/{g.tasks_total}"


def impostor_count(n: int) -> int:
    if n <= 6:
        return 1
    if n <= 10:
        return 2
    return 3


# ---------------- Commands ----------------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == ChatType.PRIVATE:
        await update.message.reply_text(
            "🚀 Welcome to <b>Sus Station</b>!\n\nYou're all set. I'll send your secret role and "
            "actions here during games. Go back to your group and type /join.",
            parse_mode=ParseMode.HTML)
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
    await update.message.reply_text(
        "🛸 <b>New Sus Station lobby created!</b>\n\nType /join to board the ship.\n"
        f"Need {MIN_PLAYERS}-{MAX_PLAYERS} players. The host starts with /startgame.",
        parse_mode=ParseMode.HTML)
    await add_player(update, context, g)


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
    await update.message.reply_text(f"👋 {html.escape(update.effective_user.first_name)} left the lobby.")
    if not g.players:
        games.pop(g.chat_id, None)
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

    uids = list(g.players)
    random.shuffle(uids)
    for uid, color in zip(uids, random.sample(COLORS, len(uids))):
        g.colors[uid] = color
    g.alive = set(uids)
    g.impostors = set(random.sample(uids, impostor_count(len(uids))))
    g.tasks_total = len(g.crew_alive()) * TASKS_PER_CREW

    for uid in uids:
        if uid in g.impostors:
            mates = [g.name(i) for i in g.impostors if i != uid]
            extra = f"\nYour fellow impostor(s): {', '.join(mates)}" if mates else ""
            await send(context.bot, uid,
                       f"🔪 You are an <b>IMPOSTOR</b>, {g.colors[uid]}.\n"
                       f"Kill the crew without getting caught. Blend in during discussions!{extra}")
        else:
            await send(context.bot, uid,
                       f"🧑‍🚀 You are a <b>CREWMATE</b>, {g.colors[uid]}.\n"
                       "Do your tasks and find the Impostor(s)!")

    await update.message.reply_text(
        f"🚀 <b>The ship has launched!</b>\n\n{len(uids)} players aboard. "
        f"There {'is' if len(g.impostors) == 1 else 'are'} <b>{len(g.impostors)} Impostor"
        f"{'' if len(g.impostors) == 1 else 's'}</b> among us... 👀\n\nCheck your DM for your role!",
        parse_mode=ParseMode.HTML)
    g.loop_task = asyncio.create_task(game_loop(context.application, g))


async def cmd_endgame(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = games.get(update.effective_chat.id)
    if not g:
        return
    if update.effective_user.id != g.host_id:
        await update.message.reply_text("Only the host can end the game.")
        return
    if g.loop_task:
        g.loop_task.cancel()
    games.pop(g.chat_id, None)
    await update.message.reply_text("🛑 Game ended by the host.")


# ---------------- Game flow ----------------
async def game_loop(app: Application, g: Game):
    bot = app.bot
    try:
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
    await send(bot, g.chat_id,
               f"🌙 <b>Round {rnd} — Task phase</b> ({TASK_TIME}s)\n"
               f"Everyone check your DM! Crewmates, do your tasks. Impostors... do your thing. 🔪\n\n"
               f"Task progress: {progress_bar(g)}")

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

    await asyncio.sleep(TASK_TIME)

    g.phase = "resolving"
    valid = [t for imp, t in g.kill_choices.items() if imp in g.alive and t in g.crew_alive()]
    if valid:
        counts = Counter(valid)
        top = max(counts.values())
        victim = random.choice([t for t, c in counts.items() if c == top])
        g.alive.discard(victim)
        await send(bot, g.chat_id,
                   f"🚨 <b>DEAD BODY REPORTED!</b>\n\n{g.name(victim)} was found dead in "
                   f"<b>{random.choice(ROOMS)}</b>. 💀\n\nTask progress: {progress_bar(g)}")
        await send(bot, victim, "💀 You were killed! You're a ghost now — you can still do tasks, but stay quiet in the group.")
    else:
        await send(bot, g.chat_id,
                   f"☀️ Everyone made it through this round... for now.\n\nTask progress: {progress_bar(g)}")


async def discussion_phase(bot, g: Game):
    g.phase = "discuss"
    alive = "\n".join(f"• {g.name(u)}" for u in g.alive)
    await send(bot, g.chat_id,
               f"🗣️ <b>Emergency Meeting!</b> ({DISCUSS_TIME}s)\n\nWho's sus? Discuss now!\n"
               f"👻 Ghosts, please stay quiet.\n\n<b>Alive:</b>\n{alive}")
    await asyncio.sleep(DISCUSS_TIME)


def vote_keyboard(g: Game) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"{g.colors[u]} {g.players[u]}", callback_data=f"vote|{g.chat_id}|{u}")]
            for u in g.alive]
    rows.append([InlineKeyboardButton("⏭️ Skip vote", callback_data=f"vote|{g.chat_id}|skip")])
    return InlineKeyboardMarkup(rows)


def vote_text(g: Game) -> str:
    voted = ", ".join(html.escape(g.players[u]) for u in g.votes) or "nobody yet"
    return (f"🗳️ <b>VOTING TIME!</b> ({VOTE_TIME}s)\nOnly alive players can vote. You can change your vote.\n\n"
            f"Voted ({len(g.votes)}/{len(g.alive)}): {voted}")


async def vote_phase(bot, g: Game):
    g.phase = "vote"
    g.votes = {}
    g.vote_event.clear()
    g.vote_msg = await send(bot, g.chat_id, vote_text(g), vote_keyboard(g))
    try:
        await asyncio.wait_for(g.vote_event.wait(), timeout=VOTE_TIME)
    except asyncio.TimeoutError:
        pass
    g.phase = "resolving"

    if g.vote_msg:
        try:
            await g.vote_msg.edit_reply_markup(None)
        except BadRequest:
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
    await send(bot, g.chat_id,
               f"📊 <b>Results</b>\n{summary}\n\n"
               f"🚀 . 　　　。　　　　•　 　ﾟ　　。\n"
               f"{g.name(ejected)} was ejected...\n\n"
               f"{'😈 They <b>were</b> An Impostor!' if was_imp else '😇 They were <b>not</b> An Impostor.'}\n"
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
    await send(bot, g.chat_id, f"{title}\n{reason}\n\n<b>Roles:</b>\n{roles}\n\nPlay again with /newgame")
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
