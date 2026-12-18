import os
import logging
import asyncio
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from flask import Flask
from telegram import Update, BotCommand
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("telegram_cricket_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN") or ""
PORT = int(os.getenv("PORT", "10000"))

ALLOWED_OVERS = [1, 2, 3, 4, 5, 6, 7, 8, 10, 15, 20]
VALID_MODES = {"1v1", "solo", "team", "tour_solo", "tour_team"}

# ---------------- Render Keep-Alive ----------------
health_app = Flask(__name__)


@health_app.route("/")
@health_app.route("/health")
def health_check():
    return "OK", 200


def start_health_server() -> None:
    def _run():
        health_app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)

    threading.Thread(target=_run, daemon=True).start()


# ---------------- Data Models ----------------
@dataclass
class TournamentState:
    mode: str  # tour_solo | tour_team
    entrants: List[List[int]] = field(default_factory=list)
    round_num: int = 1
    match_idx: int = 0
    winners: List[List[int]] = field(default_factory=list)
    active: bool = True


@dataclass
class MatchState:
    chat_id: int
    host_id: int
    mode: str = "team"  # 1v1 | solo | team | tour_solo | tour_team
    overs: int = 2
    max_wickets: int = 3
    no_ball_enabled: bool = True
    phase: str = "lobby"  # lobby | innings | finished
    innings: int = 1
    target: Optional[int] = None

    players: List[int] = field(default_factory=list)
    names: Dict[int, str] = field(default_factory=dict)

    team_a: List[int] = field(default_factory=list)
    team_b: List[int] = field(default_factory=list)
    batting_side: str = "A"

    # Strike rotation (2 batters per side where possible)
    striker_id: Optional[int] = None
    non_striker_id: Optional[int] = None
    next_batter_idx: int = 0

    bowler_id: Optional[int] = None
    runs: int = 0
    wickets: int = 0
    balls_bowled: int = 0  # legal balls in current innings
    free_hit: bool = False

    pending_bat: Optional[int] = None
    pending_bowl: Optional[int] = None

    animations: Dict[int, str] = field(default_factory=dict)  # 0..6 -> file_id or url
    pinned_msg_id: Optional[int] = None
    innings_scores: List[Tuple[str, int, int, int]] = field(default_factory=list)
    tournament: Optional[TournamentState] = None


MATCHES: Dict[int, MatchState] = {}
DM_ACTIVE_CHAT: Dict[int, int] = {}


def is_host(match: MatchState, user_id: int) -> bool:
    return match.host_id == user_id


def pname(match: MatchState, uid: Optional[int]) -> str:
    if uid is None:
        return "-"
    return match.names.get(uid, str(uid))


def batting_roster(match: MatchState) -> List[int]:
    if match.mode in {"solo", "tour_solo"}:
        return match.players[:1]
    if match.mode == "1v1":
        if len(match.players) < 2:
            return []
        return [match.players[0]] if match.innings == 1 else [match.players[1]]
    return match.team_a if match.batting_side == "A" else match.team_b


def bowling_roster(match: MatchState) -> List[int]:
    if match.mode in {"solo", "tour_solo"}:
        return match.players[:1]
    if match.mode == "1v1":
        if len(match.players) < 2:
            return []
        return [match.players[1]] if match.innings == 1 else [match.players[0]]
    return match.team_b if match.batting_side == "A" else match.team_a


def active_wicket_limit(match: MatchState) -> int:
    roster = batting_roster(match)
    if match.mode in {"solo", "tour_solo", "1v1"}:
        return 1
    return min(match.max_wickets, max(1, len(roster)))


def setup_batting_pair(match: MatchState) -> None:
    roster = batting_roster(match)
    if not roster:
        match.striker_id = None
        match.non_striker_id = None
        match.next_batter_idx = 0
        return
    match.striker_id = roster[0]
    match.non_striker_id = roster[1] if len(roster) > 1 else None
    match.next_batter_idx = 2 if len(roster) > 1 else 1


def rotate_strike(match: MatchState) -> None:
    if match.non_striker_id is not None:
        match.striker_id, match.non_striker_id = match.non_striker_id, match.striker_id


def pick_bowler(match: MatchState) -> Optional[int]:
    bowlers = bowling_roster(match)
    if not bowlers:
        return None
    return bowlers[match.balls_bowled % len(bowlers)]


def format_scoreboard(match: MatchState, last_ball_info: str = "Match ready") -> str:
    total_balls = match.overs * 6
    balls_left = max(0, total_balls - match.balls_bowled)
    side_label = "Team A" if match.batting_side == "A" else "Team B"
    if match.mode in {"1v1", "solo", "tour_solo"}:
        side_label = pname(match, match.striker_id)

    lines = [
        "LIVE SCOREBOARD",
        f"Mode: {match.mode} | Innings: {match.innings}",
        f"Batting: {side_label}",
        f"Score: {match.runs}/{match.wickets} (Balls: {match.balls_bowled}/{total_balls})",
        f"Striker: {pname(match, match.striker_id)} | Non-Striker: {pname(match, match.non_striker_id)}",
        f"Bowler: {pname(match, match.bowler_id)}",
        f"Free Hit: {'YES' if match.free_hit else 'NO'}",
        f"Last Ball: {last_ball_info}",
    ]

    if match.innings == 2 and match.target is not None:
        need = max(0, match.target - match.runs)
        lines.append(f"CHASE REMINDER: Need {need} runs in {balls_left} balls (Target: {match.target})")

    return "\n".join(lines)


async def update_pinned_scoreboard(
    context: ContextTypes.DEFAULT_TYPE, match: MatchState, last_ball_info: str
) -> None:
    text = format_scoreboard(match, last_ball_info)
    bot = context.bot
    try:
        if match.pinned_msg_id is None:
            sent = await bot.send_message(chat_id=match.chat_id, text=text)
            match.pinned_msg_id = sent.message_id
            try:
                await bot.pin_chat_message(
                    chat_id=match.chat_id,
                    message_id=sent.message_id,
                    disable_notification=True,
                )
            except TelegramError:
                pass
        else:
            await bot.edit_message_text(
                chat_id=match.chat_id,
                message_id=match.pinned_msg_id,
                text=text,
            )
    except TelegramError:
        try:
            sent = await bot.send_message(chat_id=match.chat_id, text=text)
            match.pinned_msg_id = sent.message_id
            try:
                await bot.pin_chat_message(
                    chat_id=match.chat_id,
                    message_id=sent.message_id,
                    disable_notification=True,
                )
            except TelegramError:
                pass
        except TelegramError as exc:
            logger.warning("Failed to update scoreboard: %s", exc)


async def send_ball_animation(
    context: ContextTypes.DEFAULT_TYPE, match: MatchState, num: int, caption: str
) -> None:
    anim = match.animations.get(num)
    if not anim:
        return
    try:
        await context.bot.send_animation(
            chat_id=match.chat_id,
            animation=anim,
            caption=caption,
        )
    except TelegramError:
        try:
            await context.bot.send_message(chat_id=match.chat_id, text=f"[ANIM {num}] {caption}")
        except TelegramError:
            pass


async def prompt_bowler_dm(context: ContextTypes.DEFAULT_TYPE, match: MatchState) -> None:
    bowler_id = match.bowler_id
    if bowler_id is None:
        return
    DM_ACTIVE_CHAT[bowler_id] = match.chat_id
    try:
        await context.bot.send_message(
            chat_id=bowler_id,
            text=(
                f"Your turn to bowl for match in chat {match.chat_id} "
                f"(Striker: {pname(match, match.striker_id)}).\n"
                "Reply with a number 0-6 (in team mode with No-Ball ON, you can also send e.g. '1-6 (no ball)' or '6-1 no ball')."
            ),
        )
    except TelegramError:
        await context.bot.send_message(
            chat_id=match.chat_id,
            text=f"Could not DM {pname(match, bowler_id)}. Please open DM with the bot and send /start.",
        )


def parse_bowl_input(raw: str, allow_noball: bool) -> Optional[Tuple[int, bool]]:
    txt = raw.strip().lower()
    is_nb = "no ball" in txt or "noball" in txt
    if is_nb and not allow_noball:
        return None

    digits = "".join(ch if ch.isdigit() else " " for ch in txt).split()
    if not digits:
        return None

    if len(digits) == 1:
        val = int(digits[0])
        if 0 <= val <= 6:
            return val, is_nb
        return None

    if len(digits) >= 2 and is_nb:
        a, b = int(digits[0]), int(digits[1])
        if {a, b} == {1, 6}:
            return 1, True
    return None


# ---------------- Commands ----------------
async def post_init(application: Application) -> None:
    cmds = [
        BotCommand("start", "Start bot and view rules"),
        BotCommand("newmatch", "Create lobby (Creator/Host)"),
        BotCommand("join", "Join current lobby"),
        BotCommand("setmode", "1v1 | solo | team | tour_solo | tour_team (Host)"),
        BotCommand("setovers", "Set match length: 1-20 (Host)"),
        BotCommand("setwickets", "Set wickets: 1-10 (Host)"),
        BotCommand("noball", "Toggle No-Ball in team mode (Host)"),
        BotCommand("setanim", "Set 0-6 GIF/animation (Host)"),
        BotCommand("startmatch", "Start match/tournament (Host only)"),
        BotCommand("status", "Show match status"),
        BotCommand("cancelmatch", "Cancel active match (Host)"),
    ]
    await application.bot.set_my_commands(cmds)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if update.effective_chat.type == "private":
        await update.message.reply_text("DM ready. Send 0-6 when prompted to bowl.")
        return
    await update.message.reply_text(
        "Cricket Bot Ready.\n"
        "Modes: 1v1, solo, team, tour_solo, tour_team.\n"
        "Only the creator/host can change settings or run /startmatch.\n"
        "Bat in group (0-6), bowl in DM (0-6)."
    )


async def cmd_newmatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not user or chat.type == "private":
        return

    match = MatchState(
        chat_id=chat.id,
        host_id=user.id,
        players=[user.id],
        names={user.id: user.full_name},
        team_a=[user.id],
    )
    MATCHES[chat.id] = match
    DM_ACTIVE_CHAT[user.id] = chat.id

    await msg.reply_text(
        f"Lobby created by {user.full_name} (Host).\n"
        "Mode: team | Wickets: 3 | No-Ball: ON\n"
        "Use /join to enter. Host: configure & run /startmatch."
    )


async def cmd_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not user or chat.type == "private":
        return

    match = MATCHES.get(chat.id)
    if not match or match.phase != "lobby":
        await msg.reply_text("No open lobby. Host can run /newmatch.")
        return

    uid = user.id
    match.names[uid] = user.full_name
    DM_ACTIVE_CHAT[uid] = chat.id

    if uid not in match.players:
        match.players.append(uid)
        if len(match.team_a) <= len(match.team_b):
            match.team_a.append(uid)
        else:
            match.team_b.append(uid)

    await msg.reply_text(
        f"{user.full_name} joined. Players: {len(match.players)} "
        f"(Team A: {len(match.team_a)} | Team B: {len(match.team_b)})"
    )


async def cmd_setmode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    match = MATCHES.get(update.effective_chat.id) if msg else None
    if not msg or not user or not match:
        return
    if not is_host(match, user.id):
        await msg.reply_text("Only the creator/host can change settings.")
        return
    if not context.args or context.args[0].lower() not in VALID_MODES:
        await msg.reply_text("Modes: 1v1, solo, team, tour_solo, tour_team")
        return
    match.mode = context.args[0].lower()
    if match.mode not in {"team", "tour_team"}:
        match.no_ball_enabled = False
    await msg.reply_text(f"Mode set to {match.mode}.")


async def cmd_setovers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    match = MATCHES.get(update.effective_chat.id) if msg else None
    if not msg or not user or not match:
        return
    if not is_host(match, user.id):
        await msg.reply_text("Only the creator/host can change settings.")
        return
    if not context.args or not context.args[0].isdigit():
        await msg.reply_text("Allowed: 1, 2, 3, 4, 5, 6, 7, 8, 10, 15, 20")
        return
    val = int(context.args[0])
    if val not in ALLOWED_OVERS:
        await msg.reply_text("Allowed: 1, 2, 3, 4, 5, 6, 7, 8, 10, 15, 20")
        return
    match.overs = val
    await msg.reply_text("Match length updated.")


async def cmd_setwickets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    match = MATCHES.get(update.effective_chat.id) if msg else None
    if not msg or not user or not match:
        return
    if not is_host(match, user.id):
        await msg.reply_text("Only the creator/host can change settings.")
        return
    if not context.args or not context.args[0].isdigit():
        await msg.reply_text("Usage: /setwickets 1-10")
        return
    val = int(context.args[0])
    if not (1 <= val <= 10):
        await msg.reply_text("Wickets must be 1-10.")
        return
    match.max_wickets = val
    await msg.reply_text(f"Wickets set to {val}.")


async def cmd_noball(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    match = MATCHES.get(update.effective_chat.id) if msg else None
    if not msg or not user or not match:
        return
    if not is_host(match, user.id):
        await msg.reply_text("Only the creator/host can change settings.")
        return
    if match.mode not in {"team", "tour_team"}:
        await msg.reply_text("No-Ball is only available in team / tour_team mode.")
        return
    if context.args and context.args[0].lower() in {"on", "off"}:
        match.no_ball_enabled = context.args[0].lower() == "on"
    else:
        match.no_ball_enabled = not match.no_ball_enabled
    await msg.reply_text(f"No-Ball: {'ON' if match.no_ball_enabled else 'OFF'}")


async def cmd_setanim(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    match = MATCHES.get(update.effective_chat.id) if msg else None
    if not msg or not user or not match:
        return
    if not is_host(match, user.id):
        await msg.reply_text("Only the creator/host can set animations.")
        return
    if len(context.args) < 2 or not context.args[0].isdigit():
        await msg.reply_text("Usage: /setanim <0-6> <file_id_or_url>")
        return
    num = int(context.args[0])
    if not (0 <= num <= 6):
        await msg.reply_text("Number must be 0-6.")
        return
    match.animations[num] = " ".join(context.args[1:]).strip()
    await msg.reply_text(f"Animation saved for {num}.")


def prepare_tournament_match(match: MatchState) -> bool:
    t = match.tournament
    if not t or not t.active:
        return False
    pair_idx = t.match_idx * 2
    if pair_idx >= len(t.entrants):
        if len(t.winners) == 1:
            t.active = False
            match.phase = "finished"
            return False
        t.entrants = t.winners
        t.winners = []
        t.round_num += 1
        t.match_idx = 0
        pair_idx = 0

    if pair_idx + 1 >= len(t.entrants):
        t.winners.append(t.entrants[pair_idx])
        t.match_idx += 1
        return prepare_tournament_match(match)

    side_a = t.entrants[pair_idx]
    side_b = t.entrants[pair_idx + 1]
    if t.mode == "tour_solo":
        match.players = [side_a[0], side_b[0]]
        match.mode = "1v1"
    else:
        match.team_a = list(side_a)
        match.team_b = list(side_b)
        match.players = list(side_a) + list(side_b)
        match.mode = "team"

    match.innings = 1
    match.target = None
    match.batting_side = "A"
    match.runs = 0
    match.wickets = 0
    match.balls_bowled = 0
    match.free_hit = False
    match.pending_bat = None
    match.pending_bowl = None
    match.innings_scores = []
    match.phase = "innings"
    setup_batting_pair(match)
    match.bowler_id = pick_bowler(match)
    return True


async def cmd_startmatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    match = MATCHES.get(update.effective_chat.id) if msg else None
    if not msg or not user or not match:
        return

    if not is_host(match, user.id):
        await msg.reply_text("Only the creator/host can start the match.")
        return

    if match.mode in {"tour_solo", "tour_team"}:
        if match.mode == "tour_solo":
            if len(match.players) < 2:
                await msg.reply_text("Need at least 2 players for solo tournament.")
                return
            entrants = [[u] for u in match.players]
        else:
            if len(match.team_a) < 1 or len(match.team_b) < 1:
                await msg.reply_text("Need players in both Team A and Team B for team tournament.")
                return
            entrants = [list(match.team_a), list(match.team_b)]
        match.tournament = TournamentState(mode=match.mode, entrants=entrants)
        if not prepare_tournament_match(match):
            await msg.reply_text("Tournament could not start.")
            return
    else:
        if match.mode == "1v1" and len(match.players) < 2:
            await msg.reply_text("Need at least 2 players for 1v1.")
            return
        match.phase = "innings"
        match.innings = 1
        match.target = None
        match.batting_side = "A"
        match.runs = 0
        match.wickets = 0
        match.balls_bowled = 0
        match.free_hit = False
        match.innings_scores = []
        setup_batting_pair(match)
        match.bowler_id = pick_bowler(match)

    await msg.reply_text(
        f"Match started! Striker: {pname(match, match.striker_id)} (bat in group). "
        f"Bowler: {pname(match, match.bowler_id)} (bowl in DM)."
    )
    await update_pinned_scoreboard(context, match, "Innings 1 started")
    await prompt_bowler_dm(context, match)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    match = MATCHES.get(update.effective_chat.id) if msg else None
    if not msg or not match:
        return
    await msg.reply_text(format_scoreboard(match, "Status check"))


async def cmd_cancelmatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    match = MATCHES.get(update.effective_chat.id) if msg else None
    if not msg or not user or not match:
        return
    if not is_host(match, user.id):
        await msg.reply_text("Only the creator/host can cancel the match.")
        return
    MATCHES.pop(match.chat_id, None)
    await msg.reply_text("Match cancelled.")


# ---------------- Ball Resolution ----------------
async def finish_innings_or_match(context: ContextTypes.DEFAULT_TYPE, match: MatchState) -> None:
    side_name = "Team A" if match.batting_side == "A" else "Team B"
    if match.mode in {"1v1", "solo"}:
        side_name = pname(match, match.striker_id)

    match.innings_scores.append((side_name, match.runs, match.wickets, match.balls_bowled))

    if match.mode in {"solo"}:
        match.phase = "finished"
        await context.bot.send_message(
            chat_id=match.chat_id,
            text=f"Solo innings complete! Final Score: {match.runs}/{match.wickets}",
        )
        return

    if match.innings == 1:
        match.target = match.runs + 1
        match.innings = 2
        match.batting_side = "B" if match.batting_side == "A" else "A"
        match.runs = 0
        match.wickets = 0
        match.balls_bowled = 0
        match.free_hit = False
        match.pending_bat = None
        match.pending_bowl = None
        setup_batting_pair(match)
        match.bowler_id = pick_bowler(match)
        await context.bot.send_message(
            chat_id=match.chat_id,
            text=f"Innings break! Target to chase: {match.target}",
        )
        await update_pinned_scoreboard(context, match, f"Target: {match.target}")
        await prompt_bowler_dm(context, match)
        return

    match.phase = "finished"
    s1 = match.innings_scores[0]
    s2 = match.innings_scores[1]
    if s2[1] >= (match.target or 0):
        winner_label = s2[0]
    elif s1[1] > s2[1]:
        winner_label = s1[0]
    else:
        winner_label = "Tie"

    summary = (
        f"Match Over!\n"
        f"{s1[0]}: {s1[1]}/{s1[2]}\n"
        f"{s2[0]}: {s2[1]}/{s2[2]}\n"
        f"Result: {winner_label}"
    )
    await context.bot.send_message(chat_id=match.chat_id, text=summary)

    if match.tournament and match.tournament.active:
        t = match.tournament
        pair_idx = t.match_idx * 2
        winner_entrant = t.entrants[pair_idx] if winner_label == s1[0] else t.entrants[pair_idx + 1]
        t.winners.append(winner_entrant)
        t.match_idx += 1
        match.mode = t.mode
        if prepare_tournament_match(match):
            await context.bot.send_message(
                chat_id=match.chat_id,
                text=f"Next tournament match ready! Striker: {pname(match, match.striker_id)}",
            )
            await update_pinned_scoreboard(context, match, "Next tournament match")
            await prompt_bowler_dm(context, match)
        else:
            champ_name = " & ".join(pname(match, u) for u in t.winners[0])
            await context.bot.send_message(
                chat_id=match.chat_id,
                text=f"TOURNAMENT CHAMPION: {champ_name}",
            )


async def resolve_delivery(context: ContextTypes.DEFAULT_TYPE, match: MatchState) -> None:
    bat_num = match.pending_bat
    bowl_num = match.pending_bowl
    match.pending_bat = None
    match.pending_bowl = None

    if bat_num is None or bowl_num is None:
        return

    allow_nb = match.no_ball_enabled and match.mode == "team"
    is_nb = False
    if allow_nb and ((bat_num == 1 and bowl_num == 6) or (bat_num == 6 and bowl_num == 1)):
        is_nb = True

    total_balls = match.overs * 6
    wicket_limit = active_wicket_limit(match)

    if is_nb:
        match.runs += 1
        match.free_hit = True
        info = "NO-BALL! +1 run, Free Hit next ball"
        await send_ball_animation(context, match, bat_num, info)
    else:
        match.balls_bowled += 1
        if bat_num == bowl_num and not match.free_hit:
            match.wickets += 1
            info = f"OUT! ({bat_num} vs {bowl_num})"
            await send_ball_animation(context, match, 0, info)
            roster = batting_roster(match)
            if match.next_batter_idx < len(roster):
                match.striker_id = roster[match.next_batter_idx]
                match.next_batter_idx += 1
        else:
            runs_scored = bat_num
            match.runs += runs_scored
            match.free_hit = False
            info = f"{runs_scored} run(s) ({bat_num} vs {bowl_num})"
            await send_ball_animation(context, match, runs_scored, info)
            if runs_scored % 2 == 1:
                rotate_strike(match)

        if match.balls_bowled % 6 == 0:
            rotate_strike(match)

    if match.innings == 2 and match.target is not None and match.runs >= match.target:
        await update_pinned_scoreboard(context, match, info)
        await finish_innings_or_match(context, match)
        return

    if match.wickets >= wicket_limit or match.balls_bowled >= total_balls:
        await update_pinned_scoreboard(context, match, info)
        await finish_innings_or_match(context, match)
        return

    match.bowler_id = pick_bowler(match)
    await update_pinned_scoreboard(context, match, info)
    await prompt_bowler_dm(context, match)


# ---------------- Message Handlers ----------------
async def handle_dm_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    if not msg or not user or not msg.text:
        return

    chat_id = DM_ACTIVE_CHAT.get(user.id)
    if not chat_id:
        return
    match = MATCHES.get(chat_id)
    if not match or match.phase != "innings":
        return
    if match.bowler_id != user.id:
        await msg.reply_text("It is not your turn to bowl.")
        return

    allow_nb = match.no_ball_enabled and match.mode == "team"
    parsed = parse_bowl_input(msg.text, allow_nb)
    if not parsed:
        await msg.reply_text("Send a number 0-6 (or '1-6 (no ball)' in team mode).")
        return

    bowl_num, _ = parsed
    match.pending_bowl = bowl_num
    await msg.reply_text(f"Delivery locked ({bowl_num}).")

    if match.pending_bat is not None:
        await resolve_delivery(context, match)


async def handle_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user or not msg.text or chat.type == "private":
        return

    match = MATCHES.get(chat.id)
    if not match or match.phase != "innings":
        return
    if match.striker_id != user.id:
        return

    txt = msg.text.strip()
    if not txt.isdigit():
        return
    bat_num = int(txt)
    if not (0 <= bat_num <= 6):
        return

    match.pending_bat = bat_num
    if match.pending_bowl is not None:
        await resolve_delivery(context, match)


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is missing.")

    start_health_server()

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("newmatch", cmd_newmatch))
    app.add_handler(CommandHandler("join", cmd_join))
    app.add_handler(CommandHandler("setmode", cmd_setmode))
    app.add_handler(CommandHandler("setovers", cmd_setovers))
    app.add_handler(CommandHandler("setwickets", cmd_setwickets))
    app.add_handler(CommandHandler("noball", cmd_noball))
    app.add_handler(CommandHandler("setanim", cmd_setanim))
    app.add_handler(CommandHandler("startmatch", cmd_startmatch))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("cancelmatch", cmd_cancelmatch))

    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handle_dm_message))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, handle_group_message))

    logger.info("Starting Telegram Cricket Bot polling...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
