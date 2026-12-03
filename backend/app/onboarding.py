"""The scripted account-setup conversation for guests.

A guest has only entered the setup code, so they never reach the language model (which would let anyone with the
code spend the owner's API budget). Instead this small state machine understands a handful of spoken or tapped
answers (yes / no / take the photo / use it / retake) and says fixed lines, which the normal TTS pipeline speaks.

Steps:  ask -> photo -> review -> details      (and "declined" if they say not now)
The photo itself and the email/phone form are handled by the browser; the server only tracks which step we are on.
"""

import re
from dataclasses import dataclass

GUEST_GREETING = (
    "Hello, and welcome to EphimerAI. I'm your EphimerAI Assistant. Before we begin, I need to set up your account. "
    "It takes about a minute. Shall we do it now?"
)

_YES_WORDS = {"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "absolutely", "definitely", "affirmative", "start",
              "begin", "continue", "ready", "correct", "alright", "yea"}
_YES_PHRASES = ("go ahead", "let's do it", "lets do it", "do it", "sounds good", "why not", "of course", "set it up", "set up")
_NO_WORDS = {"no", "nope", "nah", "later", "cancel", "stop", "never", "negative"}
_NO_PHRASES = ("not now", "maybe later", "not yet", "no thanks", "no thank you", "not today", "don't", "do not")
_CAPTURE_WORDS = {"take", "capture", "snap", "shoot", "photo", "picture", "cheese", "click", "now", "ready", "go"}
_SKIP_PHRASES = ("skip", "no photo", "without", "don't want", "do not want", "not now")
_RETAKE_WORDS = {"retake", "again", "redo", "another", "repeat"}
_USE_WORDS = {"use", "keep", "good", "great", "nice", "love", "perfect", "looks"}
SHORT_REPLY = 6  # words; a longer sentence only counts if it opens with the answer ("Yes, let's do it ...")


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z']+", text.lower().replace("\u2019", "'"))


def _has_phrase(tokens: list[str], phrases: tuple[str, ...]) -> bool:
    low = " ".join(tokens)
    return any(p in low for p in phrases)


def _says(tokens: list[str], words: set[str], phrases: tuple[str, ...] = ()) -> bool:
    """Did they give this answer? Only if it opens the reply, or the whole reply is short.

    A long sentence that merely contains a polite word ("please email my boss...") is not consent.
    """
    if not tokens:
        return False
    if tokens[0] in words or (phrases and any(" ".join(tokens).startswith(p) for p in phrases)):
        return True
    return len(tokens) <= SHORT_REPLY and (bool(set(tokens) & words) or _has_phrase(tokens, phrases))


def interpret(step: str, text: str) -> str | None:
    """Map what the person said to an intent for this step, or None if it isn't clear."""
    t = _tokens(text)
    if not t:
        return None
    no, yes = _says(t, _NO_WORDS, _NO_PHRASES), _says(t, _YES_WORDS, _YES_PHRASES)
    if step in ("ask", "declined"):
        return "no" if no and not yes else "yes" if yes else None
    if step == "photo":
        if _says(t, set(), _SKIP_PHRASES) or (no and not _says(t, _CAPTURE_WORDS)):
            return "skip_photo"
        return "capture" if (_says(t, _CAPTURE_WORDS) or yes) else None
    if step == "review":
        if _says(t, _RETAKE_WORDS) or (no and not yes):
            return "retake"
        return "use_photo" if (yes or _says(t, _USE_WORDS)) else None
    return None


def greeting_for(name: str | None, hour: int | None) -> str:
    part = "Hello" if hour is None else "Good morning" if hour < 12 else "Good afternoon" if hour < 18 else "Good evening"
    first = name.split()[0] if name and name.strip() and name != "Owner" else ""
    who = f", {first}" if first else ""
    return f"{part}{who}. Welcome back. What would you like to do? Pick something from the menu, or just ask me."


@dataclass
class Move:
    step: str
    say: str | None = None
    command: str | None = None  # a command for the browser, e.g. "capture" to trigger the shutter


_PHOTO = Move("photo", "Great. First, your photo. Look at the camera, then tap the shutter or say take photo when you're ready.")
_DETAILS = Move("details", "Now please type your email address below. Your phone number is optional. "
                           "I'll email you your personal access key, which you'll use to sign in next time.")
_REPROMPT = {
    "ask": "Sorry, I didn't catch that. Would you like to set up your account now? Say yes or no.",
    "declined": "Whenever you're ready to set up your account, just say yes.",
    "photo": "Say take photo when you're ready, or tap the shutter. You can also skip the photo.",
    "review": "Shall I use this photo? Say use it, or retake.",
    "details": "Please fill in your email in the form on the screen. Your phone number is optional.",
}


class Onboarding:
    def __init__(self) -> None:
        self.step = "ask"

    def handle(self, intent: str | None) -> Move:
        move = self._next(intent)
        self.step = move.step
        return move

    def _next(self, intent: str | None) -> Move:
        step = self.step
        if intent is None:
            return Move(step, _REPROMPT.get(step))
        if step in ("ask", "declined"):
            if intent == "yes":
                return _PHOTO
            return Move("declined", "No problem. I can't unlock the assistant until your account is set up, but I'm here "
                                    "whenever you're ready. Just say yes.")
        if step == "photo":
            if intent == "capture":
                return Move("photo", "Hold still.", command="capture")
            if intent == "skip_photo":
                return Move("details", "No photo, that's fine. " + _DETAILS.say)
            if intent == "photo_saved":
                return Move("review", "Here's your photo. Shall I use it, or would you like to retake it?")
        if step == "review":
            if intent == "use_photo":
                return Move("details", "Lovely. " + _DETAILS.say)
            if intent == "retake":
                return Move("photo", "No problem, let's try again. Tap the shutter or say take photo when you're ready.")
        if step == "details":
            return Move("details", _REPROMPT["details"])
        return Move(step, _REPROMPT.get(step))
