"""Reusable, free-to-play Discord game-night quiz for TrophyBot."""
import asyncio
import json
import logging
import random
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

LOG = logging.getLogger(__name__)
BANK_DIR = Path(__file__).resolve().parent.parent / "assets" / "quizzes"
FOUNDER_ID = 502268158749573132  # Same founder as cogs/tavern.py
LETTERS = "ABCD"
SYMBOLS = ("🔺", "🔷", "🟡", "🟩")
STYLES = (discord.ButtonStyle.danger, discord.ButtonStyle.primary,
          discord.ButtonStyle.secondary, discord.ButtonStyle.success)
NO_PINGS = discord.AllowedMentions.none()
REVEAL_SECONDS = 6


def load_bank(name):
    # Restrict to a known local JSON file; never accept arbitrary paths.
    banks = {p.stem: p for p in BANK_DIR.glob("*.json")}
    if name not in banks:
        raise ValueError("Unknown quiz. Available: " + ", ".join(sorted(banks)))
    data = json.loads(banks[name].read_text(encoding="utf-8"))
    if not isinstance(data.get("title"), str) or not data["title"].strip():
        raise ValueError("Quiz needs a title.")
    questions = data.get("questions")
    if not isinstance(questions, list) or not questions:
        raise ValueError("Quiz needs at least one question.")
    for i, q in enumerate(questions, 1):
        if not isinstance(q, dict):
            raise ValueError(f"Question {i}: invalid question.")
        opts = q.get("options")
        if (not isinstance(q.get("question"), str) or not q["question"].strip()
                or len(q["question"]) > 800 or not isinstance(opts, list)
                or len(opts) != 4 or not all(isinstance(o, str) and 0 < len(o) <= 150 for o in opts)
                or len({o.casefold() for o in opts}) != 4 or q.get("answer") not in opts
                or not isinstance(q.get("explanation", ""), str)):
            raise ValueError(f"Question {i}: needs four distinct options and one matching answer.")
    return data


def points(elapsed, duration):
    """500–1000 for correct answers; no points for incorrect/unanswered."""
    return 500 + round(500 * max(0.0, min(1.0, 1 - elapsed / duration)))


@dataclass
class Player:
    score: int = 0
    correct: int = 0


@dataclass
class Session:
    guild_id: int
    channel: object
    host_id: int
    title: str
    questions: list
    seconds: int
    players: dict = field(default_factory=dict)
    phase: str = "lobby"
    index: int = 0
    completed: int = 0
    paused: bool = False
    ending: bool = False
    skipped: bool = False
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    lobby_message: object = None
    lobby_view: object = None
    task: object = None
    round: object = None


@dataclass
class Round:
    question: dict
    options: list
    answers: dict = field(default_factory=dict)  # user -> (option, elapsed)
    started: float = 0.0
    deadline: float = 0.0
    message: object = None
    view: object = None
    closed: bool = False


def leaderboard(session, limit=10):
    ordered = sorted(session.players.items(), key=lambda x: (-x[1].score, -x[1].correct, x[0]))
    lines = []
    rank = 0
    previous = None
    for index, (uid, p) in enumerate(ordered[:limit], 1):
        key = (p.score, p.correct)
        if key != previous:
            rank = index
        previous = key
        marker = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, f"**{rank}.**")
        lines.append(f"{marker} <@{uid}> — **{p.score:,}** pts · {p.correct} correct")
    if len(ordered) > limit:
        lines.append(f"+ {len(ordered) - limit} more players")
    return "\n".join(lines) or "No players registered."


async def private(interaction, message):
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


async def disable_message(message, view):
    if view:
        for item in view.children:
            item.disabled = True
        view.stop()
    if message:
        try:
            await message.edit(view=view)
        except discord.HTTPException:
            LOG.warning("Could not disable old quiz buttons", exc_info=True)


class LobbyView(discord.ui.View):
    def __init__(self, cog, session):
        super().__init__(timeout=None)
        self.cog = cog
        self.session = session

    @discord.ui.button(label="Join game", emoji="🎮", style=discord.ButtonStyle.success)
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        s = self.session
        if self.cog.sessions.get(s.guild_id) is not s or s.phase != "lobby":
            return await private(interaction, "Registration is closed.")
        if interaction.user.id in s.players:
            return await private(interaction, "You're already registered!")
        s.players[interaction.user.id] = Player()
        await private(interaction, f"You're in! {len(s.players)} player(s) registered. No entry fee.")

    @discord.ui.button(label="Leave game", style=discord.ButtonStyle.secondary)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        s = self.session
        if self.cog.sessions.get(s.guild_id) is not s or s.phase != "lobby":
            return await private(interaction, "Registration is closed.")
        if s.players.pop(interaction.user.id, None) is None:
            return await private(interaction, "You weren't registered.")
        await private(interaction, "You've left the game.")


class AnswerButton(discord.ui.Button):
    def __init__(self, index):
        super().__init__(label=LETTERS[index], emoji=SYMBOLS[index], style=STYLES[index])
        self.index = index

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        s, r = view.session, view.round
        now = time.monotonic()
        if (view.cog.sessions.get(s.guild_id) is not s or s.round is not r
                or s.phase != "question" or s.ending or s.skipped or r.closed
                or not r.started or now >= r.deadline):
            return await private(interaction, "This question is closed.")
        uid = interaction.user.id
        if uid not in s.players:
            return await private(interaction, "You must join the game before it begins.")
        if uid in r.answers:
            return await private(interaction, "Your answer is already locked in.")
        # No await between checking and recording: concurrent clicks cannot double-score.
        choice = r.options[self.index]
        r.answers[uid] = (choice, now - r.started)
        await private(interaction, f"🔒 Answer locked: **{LETTERS[self.index]}. {choice}**")


class AnswerView(discord.ui.View):
    def __init__(self, cog, session, round_):
        super().__init__(timeout=None)
        self.cog, self.session, self.round = cog, session, round_
        for index in range(4):
            self.add_item(AnswerButton(index))


class Quiz(commands.Cog):
    quiz = app_commands.Group(name="quiz", description="Host or play a game-night quiz")

    def __init__(self, bot):
        self.bot = bot
        self.sessions = {}  # One independent game per Discord server.

    def cog_unload(self):
        for s in self.sessions.values():
            if s.task and not s.task.done():
                s.task.cancel()
            if s.lobby_view:
                s.lobby_view.stop()
            if s.round and s.round.view:
                s.round.view.stop()

    @staticmethod
    def can_host(interaction):
        return bool(interaction.guild and (interaction.user.id == FOUNDER_ID
                    or interaction.permissions.manage_guild or interaction.permissions.administrator))

    async def get_host_session(self, interaction):
        if not interaction.guild or not self.can_host(interaction):
            await private(interaction, "Only the bot founder or members with Manage Server can host quizzes.")
            return None
        s = self.sessions.get(interaction.guild_id)
        if not s or s.phase == "finished":
            await private(interaction, "No active quiz. Use `/quiz start` first.")
            return None
        if interaction.channel_id != s.channel.id:
            await private(interaction, f"The active game is in <#{s.channel.id}>.")
            return None
        return s

    @quiz.command(name="start", description="Open registration for a quiz (host only)")
    @app_commands.guild_only()
    @app_commands.describe(bank="Question bank", seconds="Seconds per question (10–120)",
                           count="Number of questions (omit for all)", shuffle="Shuffle question order")
    async def start(self, interaction: discord.Interaction, bank: str = "guess_the_gear",
                    seconds: app_commands.Range[int, 10, 120] = 20,
                    count: app_commands.Range[int, 1, 100] = None, shuffle: bool = False):
        if not self.can_host(interaction):
            return await private(interaction, "Only the bot founder or members with Manage Server can host quizzes.")
        old = self.sessions.get(interaction.guild_id)
        if old and (old.phase != "finished" or (old.task and not old.task.done())):
            return await private(interaction, "A quiz is already running in this server.")
        try:
            data = load_bank(bank)
        except (ValueError, OSError, TypeError, KeyError) as e:
            return await private(interaction, f"Could not load quiz: {str(e)[:300]}")
        questions = list(data["questions"])
        if count is not None and count > len(questions):
            return await private(interaction, f"This bank contains only {len(questions)} questions.")
        if shuffle:
            random.shuffle(questions)
        if count is not None:
            questions = questions[:count]
        s = Session(interaction.guild_id, interaction.channel, interaction.user.id,
                    data["title"], questions, seconds)
        self.sessions[s.guild_id] = s
        view = LobbyView(self, s)
        s.lobby_view = view
        embed = discord.Embed(title=f"🎮 {s.title} — Registration",
            description=(f"**{len(questions)} questions • {seconds} seconds each**\n"
                         "Join below before the host starts. Four choices, one answer.\n"
                         "Correct answers earn 500–1,000 points based on speed.\n"
                         "Free to play; no Tavern gold or XP involved.\n\n"
                         "Host: use `/quiz begin` when everyone is ready."), color=0xD5A64D)
        try:
            await interaction.response.send_message(embed=embed, view=view, allowed_mentions=NO_PINGS)
            s.lobby_message = await interaction.original_response()
        except Exception:
            self.sessions.pop(s.guild_id, None)
            view.stop()
            raise

    @start.autocomplete("bank")
    async def bank_autocomplete(self, interaction: discord.Interaction, current: str):
        return [app_commands.Choice(name=p.stem.replace("_", " ").title(), value=p.stem)
                for p in sorted(BANK_DIR.glob("*.json")) if current.lower() in p.stem.lower()][:25]

    @quiz.command(name="begin", description="Close registration and start the quiz")
    @app_commands.guild_only()
    async def begin(self, interaction: discord.Interaction):
        s = await self.get_host_session(interaction)
        if not s:
            return
        if s.phase != "lobby":
            return await private(interaction, "The quiz has already begun.")
        if not s.players:
            return await private(interaction, "At least one player must join first.")
        s.phase = "between"
        await private(interaction, f"Starting with {len(s.players)} player(s).")
        await disable_message(s.lobby_message, s.lobby_view)
        if not s.ending:
            s.task = asyncio.create_task(self.run_quiz(s), name=f"quiz-{s.guild_id}")
        else:
            await self.finish(s)

    @quiz.command(name="pause", description="Pause after the current question finishes")
    @app_commands.guild_only()
    async def pause(self, interaction: discord.Interaction):
        s = await self.get_host_session(interaction)
        if not s:
            return
        if s.phase == "lobby" or s.ending:
            return await private(interaction, "There is no running quiz to pause.")
        s.paused = True
        if s.phase != "question":
            s.wake.set()
        await private(interaction, "Paused after the current question. Use `/quiz resume` to continue.")

    @quiz.command(name="resume", description="Resume a paused quiz")
    @app_commands.guild_only()
    async def resume(self, interaction: discord.Interaction):
        s = await self.get_host_session(interaction)
        if not s:
            return
        if not s.paused:
            return await private(interaction, "The quiz isn't paused.")
        s.paused = False
        if s.phase != "question":
            s.wake.set()
        await private(interaction, "Quiz resumed.")

    @quiz.command(name="skip", description="Discard the current question without awarding points")
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction):
        s = await self.get_host_session(interaction)
        if not s:
            return
        if (s.phase != "question" or s.ending or not s.round or s.round.closed
                or not s.round.started or time.monotonic() >= s.round.deadline):
            return await private(interaction, "No open question to skip.")
        s.skipped = True
        s.wake.set()
        await private(interaction, "Question skipped. No points will be awarded for it.")

    @quiz.command(name="end", description="End the game and post the standings")
    @app_commands.guild_only()
    async def end(self, interaction: discord.Interaction):
        s = await self.get_host_session(interaction)
        if not s:
            return
        if s.ending:
            return await private(interaction, "The quiz is already ending.")
        s.ending = True
        s.wake.set()
        if s.phase == "lobby":
            s.phase = "ending"
            await private(interaction, "Registration cancelled.")
            await disable_message(s.lobby_message, s.lobby_view)
            s.phase = "finished"
            await s.channel.send("Quiz registration cancelled.", allowed_mentions=NO_PINGS)
        else:
            await private(interaction, "Ending quiz. Any unfinished question will not count.")

    @quiz.command(name="leaderboard", description="View quiz standings (not Tavern XP)")
    @app_commands.guild_only()
    async def standings(self, interaction: discord.Interaction):
        s = self.sessions.get(interaction.guild_id)
        if not s:
            return await private(interaction, "No quiz standings yet.")
        p = s.players.get(interaction.user.id)
        embed = discord.Embed(title=f"🏆 {s.title} — Standings", description=leaderboard(s, 20), color=0xD5A64D)
        if p:
            embed.set_footer(text=f"Your score: {p.score:,} pts · {p.correct} correct")
        await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=NO_PINGS)

    async def wait_interrupt(self, s, seconds):
        try:
            await asyncio.wait_for(s.wake.wait(), timeout=max(0, seconds))
        except asyncio.TimeoutError:
            pass

    async def run_quiz(self, s):
        try:
            for i, q in enumerate(s.questions, 1):
                # Pause only between questions, so every player gets a fair full timer.
                s.phase = "between"
                while s.paused and not s.ending:
                    s.wake.clear()
                    if s.paused and not s.ending:
                        await s.wake.wait()
                if s.ending:
                    break
                s.index = i
                s.skipped = False
                s.wake.clear()
                opts = list(q["options"])
                random.shuffle(opts)
                r = Round(q, opts)
                s.round = r
                s.phase = "question"
                view = AnswerView(self, s, r)
                r.view = view
                # Timer begins immediately before the message is sent; the same deadline
                # is used for Discord's relative timestamp and server-side answer checks.
                r.started = time.monotonic()
                r.deadline = r.started + s.seconds
                deadline_unix = int(time.time() + s.seconds)
                options_text = "\n".join(f"{SYMBOLS[j]} **{LETTERS[j]}.** {o}" for j, o in enumerate(opts))
                embed = discord.Embed(title=f"{s.title} • {i}/{len(s.questions)}",
                    description=f"**{q['question']}**\n\n{options_text}\n\n⏳ Closes <t:{deadline_unix}:R>",
                    color=0x5865F2)
                embed.set_footer(text=f"{len(s.players)} players • One answer per player")
                r.message = await s.channel.send(embed=embed, view=view, allowed_mentions=NO_PINGS)
                # A pause during a question does not interrupt the answer window.
                if not s.ending and not s.skipped:
                    await self.wait_interrupt(s, r.deadline - time.monotonic())
                r.closed = True
                s.phase = "reveal"
                for item in view.children:
                    item.disabled = True
                view.stop()
                if s.ending or s.skipped:
                    embed.color = 0x808080
                    embed.description = f"**{q['question']}**\n\nQuestion {'cancelled' if s.ending else 'skipped'} — no points awarded."
                else:
                    counts = Counter(choice for choice, _ in r.answers.values())
                    for uid, (choice, elapsed) in r.answers.items():
                        if choice == q["answer"]:
                            s.players[uid].score += points(elapsed, s.seconds)
                            s.players[uid].correct += 1
                    s.completed += 1
                    correct = q["answer"]
                    results = "\n".join(f"{'✅' if o == correct else '▫️'} **{LETTERS[j]}.** {o} — {counts[o]} vote(s)" for j, o in enumerate(opts))
                    embed.color = 0x3BA55D
                    explanation = q.get("explanation", "")[:700]
                    embed.description = (f"**{q['question']}**\n\n{results}\n\n"
                                         f"**Correct: {correct}**\n{explanation}")
                    embed.add_field(name="Current leaderboard", value=leaderboard(s, 5), inline=False)
                    embed.set_footer(text=f"{len(r.answers)}/{len(s.players)} answered • Next question in {REVEAL_SECONDS}s unless paused")
                try:
                    await r.message.edit(embed=embed, view=view, allowed_mentions=NO_PINGS)
                except discord.HTTPException:
                    await s.channel.send(embed=embed, allowed_mentions=NO_PINGS)
                if s.ending:
                    break
                if i < len(s.questions):
                    s.wake.clear()
                    if not s.ending:
                        await self.wait_interrupt(s, REVEAL_SECONDS)
            await self.finish(s)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("Quiz failed in guild %s", s.guild_id)
            if s.round:
                s.round.closed = True
                await disable_message(s.round.message, s.round.view)
            try:
                await s.channel.send("Quiz stopped due to an error. Scores from completed questions are retained until the next quiz.", allowed_mentions=NO_PINGS)
                await self.finish(s)
            except discord.HTTPException:
                s.phase = "finished"
        finally:
            s.phase = "finished"

    async def finish(self, s):
        s.phase = "ending"
        embed = discord.Embed(title=f"🏆 {s.title} — Final Results",
            description=leaderboard(s, 20), color=0xD5A64D)
        embed.set_footer(text=f"{len(s.players)} players • {s.completed}/{len(s.questions)} questions scored • Ties share rank")
        try:
            await s.channel.send(embed=embed, allowed_mentions=NO_PINGS)
        finally:
            s.phase = "finished"


async def setup(bot):
    await bot.add_cog(Quiz(bot))
