"""Asks the booker after each booking whether they're playing, and lets them hand off or cancel the court.

Every component's custom id carries what it needs, so the buttons and menus work after a restart.
Each answer also goes to utils/prompt_store.py, so the HTTP API sees a prompt answered in Discord.
A cancel or hand-off holds the prompt's claim as the API's jobs do, and every answer waits while one runs.
"""

import asyncio
import logging

import discord

from utils import signup_app
from utils.alerts import send_alert
from utils.prompt_store import PromptError, busy_text, mark_answer, others, record_prompt, run_from_discord, when

log = logging.getLogger(__name__)

KEEP = "__keep__"
CANCEL = "__cancel__"
# Discord caps a select menu at 25 options. Keeping and cancelling the court take two.
MAX_PLAYERS = 23


async def _refused_as_busy(interaction: discord.Interaction, day: str, court: str) -> bool:
    """Reply with the busy sentence while a cancel or hand-off runs on the court, as the API refuses an action then."""
    busy = busy_text(day, court)
    if busy:
        await interaction.response.send_message(busy)
    return busy is not None


class PlayingButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"booker:(?P<play>in|out):(?P<day>\d{4}-\d{2}-\d{2}):(?P<court>[0-9A-Za-z]+)",
):
    def __init__(self, play: str, day: str, court: str):
        self.play, self.day, self.court = play, day, court
        super().__init__(
            discord.ui.Button(
                label="I'm playing" if play == "in" else "I can't play",
                style=discord.ButtonStyle.success if play == "in" else discord.ButtonStyle.secondary,
                custom_id=f"booker:{play}:{day}:{court}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["play"], match["day"], match["court"])

    async def callback(self, interaction: discord.Interaction):
        if self.play == "out":
            # A stray tap once removed the booker from a session, so removal waits for a second tap.
            await interaction.response.edit_message(
                content=f"Take yourself off the sign-up list for {when(self.day)}?", view=leave_view(self.day, self.court)
            )
            return
        if await _refused_as_busy(interaction, self.day, self.court):
            return
        try:
            await asyncio.to_thread(signup_app.set_booker_playing, self.day, True, self.court)
        except Exception as e:
            log.warning(f"Could not update the booker for {self.day}: {e}")
            await interaction.response.send_message(f"Couldn't update the sign-up app: {e}")
            return
        # Checked again after the sign-up app call, as apply_action does: an API job may have claimed the prompt during it.
        if await _refused_as_busy(interaction, self.day, self.court):
            return
        log.info(f"Booker playing for {self.day}")
        text = f"You're playing {when(self.day)}. You're on the sign-up list."
        mark_answer(self.day, self.court, "playing", message=text)
        await interaction.response.edit_message(content=text, view=prompt_view(self.day, self.court))


class LeaveButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"leave:(?P<answer>yes|no):(?P<day>\d{4}-\d{2}-\d{2}):(?P<court>[0-9A-Za-z]+)",
):
    def __init__(self, answer: str, day: str, court: str):
        self.answer, self.day, self.court = answer, day, court
        super().__init__(
            discord.ui.Button(
                label="Yes, I can't play" if answer == "yes" else "Back",
                style=discord.ButtonStyle.danger if answer == "yes" else discord.ButtonStyle.secondary,
                custom_id=f"leave:{answer}:{day}:{court}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["answer"], match["day"], match["court"])

    async def callback(self, interaction: discord.Interaction):
        if self.answer == "no":
            await interaction.response.edit_message(content=f"Nothing changed for {when(self.day)}.", view=prompt_view(self.day, self.court))
            return
        if await _refused_as_busy(interaction, self.day, self.court):
            return
        try:
            await asyncio.to_thread(signup_app.set_booker_playing, self.day, False, self.court)
            players = await asyncio.to_thread(others, self.day, self.court)
        except Exception as e:
            log.warning(f"Could not update the booker for {self.day}: {e}")
            await interaction.response.send_message(f"Couldn't update the sign-up app: {e}")
            return
        if await _refused_as_busy(interaction, self.day, self.court):
            return
        log.info(f"Booker out for {self.day}")
        text = _out_text(self.day, self.court, players)
        mark_answer(self.day, self.court, None, stage="cant_play_menu", message=text)
        await interaction.response.edit_message(content=text, view=prompt_view(self.day, self.court, players, menu=True))


def leave_view(day: str, court: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(LeaveButton("yes", day, court))
    view.add_item(LeaveButton("no", day, court))
    return view


def _out_text(day: str, court: str, others: list[dict]) -> str:
    choices = "hand court {c} to someone, cancel it, or keep it in your name" if others else "cancel court {c} or keep it in your name. Nobody else has signed up yet, so tap \"I can't play\" again later to hand it off"
    return f"You're out for {when(day)} and off the sign-up list. Pick below: {choices.format(c=court)}."


class HandoffSelect(
    discord.ui.DynamicItem[discord.ui.Select],
    template=r"handoff:(?P<day>\d{4}-\d{2}-\d{2}):(?P<court>[0-9A-Za-z]+)",
):
    def __init__(self, day: str, court: str, players: list[dict] | None = None):
        self.day, self.court = day, court
        options = [
            discord.SelectOption(label=f"Keep court {court} in my name", value=KEEP),
            discord.SelectOption(label=f"Cancel court {court} in CourtReserve", value=CANCEL),
        ]
        # The value is the CourtReserve name. The label is the name the group knows.
        seen = {KEEP, CANCEL}
        for p in players or []:
            # Discord rejects repeated values, so two names sharing a CourtReserve account show once.
            if p["crName"][:100] in seen or len(options) >= MAX_PLAYERS + 2:
                continue
            seen.add(p["crName"][:100])
            options.append(discord.SelectOption(label=p["name"][:100], value=p["crName"][:100]))
        super().__init__(
            discord.ui.Select(placeholder="Hand off, cancel, or keep the court…", options=options, custom_id=f"handoff:{day}:{court}")
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        return cls(match["day"], match["court"])

    async def callback(self, interaction: discord.Interaction):
        choice = interaction.data["values"][0]
        if choice == CANCEL:
            await interaction.response.edit_message(
                content=f"Cancel court {self.court} on {when(self.day)} in CourtReserve? Anyone can book it after that, and it comes off the sign-up app.",
                view=confirm_view(self.day, self.court),
            )
            return
        if choice == KEEP:
            if await _refused_as_busy(interaction, self.day, self.court):
                return
            text = f"You're out for {when(self.day)}. Court {self.court} stays in your name."
            mark_answer(self.day, self.court, "kept", message=text)
            await interaction.response.edit_message(content=text, view=prompt_view(self.day, self.court))
            return
        try:
            _, text = await run_from_discord(
                self.day,
                self.court,
                "handoff",
                choice,
                lambda: interaction.response.edit_message(
                    content=f"Handing court {self.court} on {when(self.day)} to {choice} in CourtReserve. This takes a minute.",
                    view=None,
                ),
            )
        except PromptError as e:
            await interaction.response.send_message(e.message)
            return
        await interaction.followup.send(text)


class CancelCourtButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"cancelcourt:(?P<answer>yes|no):(?P<day>\d{4}-\d{2}-\d{2}):(?P<court>[0-9A-Za-z]+)",
):
    def __init__(self, answer: str, day: str, court: str):
        self.answer, self.day, self.court = answer, day, court
        super().__init__(
            discord.ui.Button(
                label="Yes, cancel it" if answer == "yes" else "Back",
                style=discord.ButtonStyle.danger if answer == "yes" else discord.ButtonStyle.secondary,
                custom_id=f"cancelcourt:{answer}:{day}:{court}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["answer"], match["day"], match["court"])

    async def callback(self, interaction: discord.Interaction):
        if self.answer == "no":
            players = await asyncio.to_thread(others, self.day, self.court)
            await interaction.response.edit_message(content=_out_text(self.day, self.court, players), view=prompt_view(self.day, self.court, players, menu=True))
            return
        try:
            _, text = await run_from_discord(
                self.day,
                self.court,
                "cancel",
                None,
                lambda: interaction.response.edit_message(
                    content=f"Cancelling court {self.court} on {when(self.day)} in CourtReserve. This takes a minute.", view=None
                ),
            )
        except PromptError as e:
            await interaction.response.send_message(e.message)
            return
        await interaction.followup.send(text)


def confirm_view(day: str, court: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(CancelCourtButton("yes", day, court))
    view.add_item(CancelCourtButton("no", day, court))
    return view


def prompt_view(day: str, court: str, others: list[dict] | None = None, menu: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(PlayingButton("in", day, court))
    view.add_item(PlayingButton("out", day, court))
    if menu:
        view.add_item(HandoffSelect(day, court, others))
    return view


async def ask_booker(user: discord.abc.User | None, result: dict | None) -> None:
    """Records the prompt and alerts Clawd Office after a booking that listed the court in the app, then DMs the booker when there is one."""
    if not signup_app.is_configured() or not result or not result.get("success") or not result.get("date"):
        return
    # A private booking never reached the app, so there is no sign-up to keep or hand off.
    if result.get("private"):
        return
    # Bubble B courts carry a "#" ("#7A"), which the custom id templates and the app's court names leave out.
    day, court = result["date"], result.get("court_short", "").lstrip("#")
    if not court:
        return
    try:
        pid = record_prompt(day, court)["id"]
        send_alert(
            "prompt",
            f"Are you playing {when(day)}?",
            f"You booked court {court} and you're on the sign-up list. Tap \"I can't play\" to hand it to someone, cancel it, or keep it.",
            alert_id=f"prompt-{pid}",
            prompt_id=pid,
            actions=[{"id": "playing", "label": "I'm playing"}, {"id": "cant_play", "label": "I can't play"}],
        )
    except Exception as e:
        log.error(f"Could not record or alert the booker prompt for {day} court {court}: {e}")
    if user is None:
        return
    try:
        await user.send(
            f"Are you playing {when(day)} on court {court}? You're signed up in the sign-up app. "
            "Tap \"I can't play\" to come off the list, then hand the court to someone or cancel it.",
            view=prompt_view(day, court),
        )
    except discord.HTTPException as e:
        log.warning(f"Could not ask the booker about {day}: {e}")
