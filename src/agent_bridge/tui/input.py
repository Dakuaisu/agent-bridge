"""Decode bracketed paste and group unbracketed text bursts from curses."""

from __future__ import annotations

Key = str | int
Event = Key | tuple[str, str]

_START = "\x1b[200~"
_END = "\x1b[201~"


def _bursts(keys: list[Key]) -> list[Event]:
    """Group runs of three or more text characters read together as a paste."""
    out: list[Event] = []
    run: list[str] = []

    def flush() -> None:
        if len(run) >= 3:
            out.append(("paste", "".join(run)))
        else:
            out.extend(run)
        run.clear()

    for key in keys:
        if isinstance(key, str) and len(key) == 1 and (key.isprintable() or key in ("\t", "\n", "\r")):
            run.append(key)
        else:
            flush()
            out.append(key)
    flush()
    return out


class InputDecoder:
    """Keep paste delimiters and their payload together across terminal reads."""

    def __init__(self) -> None:
        self.prefix = ""
        self.idle = 0
        self.pasting = False
        self.text: list[str] = []

    def feed(self, keys: list[Key]) -> list[Event]:
        self.idle = 0
        out: list[Event] = []
        normal: list[Key] = []
        for key in keys:
            if self.pasting:
                if isinstance(key, str):
                    self.text.append(key)
                    if self.text[-len(_END) :] == list(_END):
                        out.append(("paste", "".join(self.text[: -len(_END)])))
                        self.text.clear()
                        self.pasting = False
                continue
            if self.prefix:
                candidate = self.prefix + key if isinstance(key, str) else ""
                if _START.startswith(candidate) and candidate:
                    self.prefix = candidate
                    if candidate == _START:
                        out.extend(_bursts(normal))
                        normal.clear()
                        self.prefix = ""
                        self.pasting = True
                    continue
                normal.extend(self.prefix)
                self.prefix = ""
            if key == "\x1b":
                self.prefix = key
            else:
                normal.append(key)
        out.extend(_bursts(normal))
        return out

    def flush(self) -> list[Event]:
        """Deliver an incomplete escape after a short run of input timeouts."""
        if not self.prefix:
            return []
        self.idle += 1
        if self.idle < 3:
            return []
        pending = self.prefix
        self.prefix = ""
        return _bursts(list(pending))
