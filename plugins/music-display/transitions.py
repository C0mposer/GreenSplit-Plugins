"""Track-change animation state. Independent of Spotify polling and host APIs."""
from hashlib import sha256
import math


def ease(value):
    value = max(0.0, min(1.0, value))
    return value * value * (3 - 2 * value)


class Change:
    def __init__(self):
        self.old = self.new = None
        self.started = 0.0

    def update(self, value, now, duration):
        if value == self.new:
            return
        # Use the currently visible half if another change interrupts animation.
        self.old = self.sample(now, duration)[0]
        self.new = value
        self.started = now if self.old is not None and value is not None else now - duration

    def progress(self, now, duration):
        if self.old is None or self.new is None or self.old == self.new:
            return 1.0
        return max(0.0, min(1.0, (now - self.started) / max(.001, duration)))

    def sample(self, now, duration):
        progress = self.progress(now, duration)
        return (self.old if progress < .5 else self.new), progress

    def finish(self):
        self.old = self.new


def text_sample(change, mode, now, duration):
    selected, progress = change.sample(now, duration)
    if mode == "none" or progress >= 1:
        return change.new, 1.0
    if mode == "fade":
        opacity = 1 - ease(progress * 2) if progress < .5 else ease(progress * 2 - 1)
        return selected, opacity
    return change.new, 1.0


def pop_scale(progress, amount=.18):
    """A gentle enlargement with zero velocity at both ends."""
    return 1 + amount * math.sin(math.pi * max(0, min(1, progress))) ** 2


def crossfade_progress(progress):
    return ease((progress - .2) / .6)


def swipe_offsets(progress, direction):
    travel = ease(progress)
    sign = -1 if direction == "left" else 1
    return sign * travel, sign * (travel - 1)


def scramble(text, progress, tick):
    if progress >= 1:
        return text
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    seed = sha256(text.encode("utf-8")).digest()
    settled = int(len(text) * ease(progress))
    return "".join(character if index < settled or character.isspace() else
                   alphabet[(seed[index % len(seed)] + index * 7 + tick * 11) % len(alphabet)]
                   for index, character in enumerate(text))


def artwork_sample(change, mode, now, duration):
    selected, progress = change.sample(now, duration)
    if mode == "none" or progress >= 1:
        return change.new, 1.0, 0.0
    travel = ease(progress * 2) if progress < .5 else 1 - ease(progress * 2 - 1)
    return selected, (1 - travel if mode == "fade" else 1.0), (travel if mode.startswith("slide_") else 0.0)
