"""A small tokenizer for Blood source. It knows comments, strings and brackets.

An interpolated string "a ${x} b" becomes the tokens "" ( x ), since the
expression in it is code like any other.
"""

import re
from bisect import bisect_right
from dataclasses import dataclass
from functools import cached_property

TOKEN = re.compile(
    r"""
      (?P<skip>\s+|//[^\n]*)
    | (?P<raw>r(?P<hash>\#*)"(?:.|\n)*?"(?P=hash))
    | (?P<bytes>b"(?:\\.|[^"\\])*")
    | (?P<text>"{3}(?=[ \t]*\r?\n)|")
    | (?P<char>b?'(?:\\[^\n]|[^'\\\n])[^'\n]*')
    | (?P<name>(?:r\#)?[A-Za-z_]\w*)
    | (?P<num>\d(?:\w|\.(?=\d))*)
    | (?P<op>\.\.=|\.\.|\?\?|=>|->|==|!=|<=|>=|&&|\|\||.)
    """,
    re.VERBOSE,
)
# What can end a piece of string text, by the quotes around the string. `$$` is a dollar.
TEXT = {quote: re.compile(rf"\\.|\$\$|(?P<hole>\$\{{)|(?P<end>{quote})", re.S) for quote in ('"', '"""')}
PAIRS = {"(": ")", "[": "]", "{": "}"}


@dataclass(frozen=True)
class Token:
    text: str
    kind: str
    line: int
    start: int


def _tokens(text):
    """(text, kind, offset) of every token."""
    holes = []  # for every ${ } around the current offset: the quotes of its string, and how many { are open in it
    quotes, at = None, 0  # the quotes of the string whose text we are in
    while at < len(text):
        if quotes:
            m = TEXT[quotes].search(text, at)
            if not m:
                return
            at = m.end()
            if m["hole"]:
                holes.append([quotes, 0])
                yield "(", "op", m.start()
            if m["hole"] or m["end"]:
                quotes = None
            continue
        m = TOKEN.match(text, at)
        at, kind = m.end(), m.lastgroup
        if kind == "skip":
            continue
        if holes and m[0] == "}" and not holes[-1][1]:
            quotes = holes.pop()[0]
            yield ")", "op", m.start()
            continue
        if holes and m[0] in ("{", "}"):
            holes[-1][1] += 1 if m[0] == "{" else -1
        if kind == "text":
            quotes = m[0]
        # String contents never look like code.
        yield ('""', "str", m.start()) if kind in ("raw", "bytes", "text", "char") else (m[0], kind, m.start())


class Source:
    def __init__(self, path, text):
        self.path = path
        starts = [m.end() for m in re.finditer(r"\n", text)]
        self.tokens = [Token(word, kind, bisect_right(starts, at) + 1, at) for word, kind, at in _tokens(text)]
        self.close = self._match_brackets()
        self.open = {end: start for start, end in self.close.items()}
        self._openers = sorted(self.close)

    def _match_brackets(self):
        close, stack = {}, []
        for i, token in enumerate(self.tokens):
            if token.text in PAIRS:
                stack.append(i)
            elif token.text in PAIRS.values() and stack:
                if PAIRS[self.tokens[stack[-1]].text] == token.text:
                    close[stack.pop()] = i
        return close

    def text(self, i):
        return self.tokens[i].text if 0 <= i < len(self.tokens) else ""

    def is_name(self, i):
        return 0 <= i < len(self.tokens) and self.tokens[i].kind == "name"

    def groups(self, opener):
        """(start, end) of every matched pair of brackets that starts with `opener`."""
        for start in self._openers:
            if self.tokens[start].text == opener:
                yield start, self.close[start]

    def split(self, start, end):
        """Splits what is between two brackets at its top-level commas: (from, to) pairs."""
        parts, i, first = [], start + 1, start + 1
        while i < end:
            if self.text(i) == ",":
                parts.append((first, i))
                first = i + 1
            i = self.close.get(i, i) + 1
        if first < end:
            parts.append((first, end))
        return parts

    @cached_property
    def functions(self):
        return list(self._functions())

    def _functions(self):
        """(name, params start, params end, body start, body end) of every fn with a body."""
        for i, token in enumerate(self.tokens):
            if token.text != "fn" or not self.is_name(i + 1):
                continue
            j = i + 1
            while self.text(j + 1) == "." and self.is_name(j + 2):
                j += 2
            name = self.text(j)
            j += 1
            if self.text(j) == "<":
                while j < len(self.tokens) and self.text(j) != "(":
                    j += 1
            if self.text(j) != "(" or j not in self.close:
                continue
            params = j
            j = self.close[j] + 1
            while j < len(self.tokens):
                word = self.text(j)
                if word == "{" and self.text(j - 1) not in ("fails", "needs", "from"):
                    if j in self.close:
                        yield name, params, self.close[params], j, self.close[j]
                    break
                if word in ("fn", "test", "impl", "struct", "enum", "}", ";"):
                    break
                j = self.close.get(j, j) + 1
