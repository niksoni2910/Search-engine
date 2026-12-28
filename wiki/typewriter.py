"""Letter-by-letter output on a terminal that can still be corrected.

The model's words are shown as they arrive (`echo`). Each sentence is checked when it is complete, and
`fix` then either keeps what is on screen or erases it and writes the checked version in its place (a
sentence the check changed or dropped). Only the text of the sentence that is still unchecked is ever
erased, so this works with the cursor moves every modern terminal understands (ANSI, also Windows
Terminal and the VS Code terminal). Not for output that goes to a file or pipe: there nothing can be erased.
"""
from __future__ import annotations

import os
import shutil


def advance(col: int, text: str, width: int) -> tuple[int, int]:
    """(rows moved down, column) after writing `text` from `col` on a terminal `width` columns wide.
    A character written in a full row wraps to the next one."""
    rows = 0
    for ch in text:
        if ch == "\n":
            rows, col = rows + 1, 0
        elif ch == "\r":
            col = 0
        else:
            if col >= width:
                rows, col = rows + 1, 0
            col += 1
    return rows, col


class Typewriter:
    def __init__(self, out, width: int | None = None):
        self.out = out
        self.width = width or shutil.get_terminal_size((100, 24)).columns
        self.col = 0              # where the cursor is
        self.pending = ""         # text on screen that has not been checked yet
        self.pending_col = 0      # the column where that text begins
        if os.name == "nt":
            os.system("")         # switches on ANSI escape codes in the Windows console

    def _write(self, text: str) -> None:
        self.out.write(text)
        self.out.flush()
        self.col = advance(self.col, text, self.width)[1]

    def echo(self, text: str) -> None:
        """Show text that has arrived but is not yet checked."""
        if text:
            self._write(text)
            self.pending += text

    def fix(self, raw: str, final: str) -> None:
        """The first `len(raw)` characters of the unchecked text are now checked: keep them if `final` is
        what is on screen, otherwise erase them and write `final`. Text after them stays unchecked."""
        shown, rest = self.pending[:len(raw)], self.pending[len(raw):]
        if final == shown:
            self.pending_col = advance(self.pending_col, shown, self.width)[1]
            self.pending = rest
            return
        rows = advance(self.pending_col, self.pending, self.width)[0]
        self._write((f"\x1b[{rows}A" if rows else "") + f"\x1b[{self.pending_col + 1}G\x1b[J")
        self.col = self.pending_col
        self._write(final)
        self.pending_col = self.col
        self.pending = ""
        self.echo(rest)

    def drop_unchecked(self) -> None:
        """Take back whatever is still unchecked (the answer ended early): no unchecked text stays on screen."""
        if self.pending:
            self.fix(self.pending, "")
