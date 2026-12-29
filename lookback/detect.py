"""Source-pattern checks for some advisories.

These look at tokens, not types. A hit means "this resembles the repro, look at
it". No hit means nothing was recognised, not that the code is safe.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    note: str


def _path_at(src, first, last):
    """The dotted name that makes up exactly tokens[first:last], or None."""
    words = [src.text(i) for i in range(first, last)]
    ok = len(words) % 2 == 1 and all(
        src.is_name(first + k) if k % 2 == 0 else word == "." for k, word in enumerate(words)
    )
    return words if ok else None


def _is_call(src, start):
    """Whether the ( at `start` opens the arguments of a call."""
    i = start - 1
    if not src.is_name(i) or src.text(i) in ("if", "while", "match", "in", "return", "fn"):
        return False
    while src.text(i - 1) == "." and src.is_name(i - 2):
        i -= 2
    return src.text(i - 1) != "fn"


def _bare_question_mark(src, start, end):
    """The first `name?` between two tokens, where name is not a call."""
    for i in range(start, end):
        if src.is_name(i) and src.text(i + 1) == "?":
            return i
    return None


def _closure_arrow(src, start):
    """The => of a closure `{ a, mut b => .. }`, or None if the block isn't one."""
    end = src.close[start]
    i = start + 1
    while i < end and (src.is_name(i) or src.text(i) in (",", "(", ")")):
        i += 1
    if i >= end or src.text(i) != "=>" or src.text(start - 1) == "catch":
        return None
    # `match x { o => .. }` starts the same way.
    line, j = src.tokens[start].line, start - 1
    while j >= 0 and src.tokens[j].line == line and src.text(j) not in ("{", ";"):
        if src.text(j) == "match":
            return None
        j -= 1
    return i


def argument_changed_by_later_argument(sources):
    for src in sources:
        for start, end in src.groups("("):
            if not _is_call(src, start):
                continue
            args = src.split(start, end)
            for n, (first, last) in enumerate(args):
                name = _path_at(src, first, last)
                if name and _nested_mut(src, args[n + 1:], name):
                    yield Hit(src.path, src.tokens[start].line,
                              f"`{''.join(name)}` is passed, then changed by a later argument "
                              "(harmless if its type is Copy)")
                    break


def _nested_mut(src, args, name):
    for first, last in args:
        depth = 0
        for i in range(first, last):
            depth += {"(": 1, ")": -1}.get(src.text(i), 0)
            if depth > 0 and src.text(i) == "mut" and _path_at(src, i + 1, i + 1 + len(name)) == name:
                if src.text(i + 1 + len(name)) in (",", ")"):
                    return True
    return False


def mut_on_if_or_match(sources):
    for src in sources:
        for i, token in enumerate(src.tokens):
            if token.text == "mut" and src.text(i + 1) in ("if", "match") and src.text(i - 1) in ("(", ","):
                yield Hit(src.path, token.line, f"`mut {src.text(i + 1)} ..` as an argument")


def block_after_empty_is_body(sources):
    for src in sources:
        for start, end in src.groups("{"):
            i = start - 1
            while src.is_name(i) and src.text(i) != "is" or src.text(i) == ".":
                i -= 1
            follows = end + 1
            if (src.text(i) == "is" and i < start - 1 and end == start + 1
                    and src.text(follows) == "{"
                    and src.tokens[follows].line > src.tokens[end].line):
                yield Hit(src.path, src.tokens[follows].line,
                          "this block follows an empty `is` body and may be skipped")


def custom_compare_on_refined_type(sources):
    refined = set()
    for src in sources:
        for i, token in enumerate(src.tokens):
            if token.text == "type" and src.is_name(i + 1) and src.text(i + 2) == "=":
                line, j = token.line, i + 3
                while j < len(src.tokens) and src.tokens[j].line == line:
                    if src.text(j) == "where":
                        refined.add(src.text(i + 1))
                    j += 1
    for src in sources:
        for i, token in enumerate(src.tokens):
            if (token.text in ("Eq", "Ord") and src.text(i + 1) == "for"
                    and src.text(i + 2) in refined):
                yield Hit(src.path, token.line,
                          f"`{src.text(i + 2)}` is a refined type; operators skip this impl")


def try_in_result_function(sources):
    for src in sources:
        for _, _, params_end, body, body_end in src.functions:
            ret = [src.text(i) for i in range(params_end + 1, params_end + 5)]
            if ret[:2] != ["->", "Result"] and ret != ["->", "std", ".", "Result"]:
                continue
            for i in range(body, body_end):
                start = i + 1
                if src.text(i) == "try" and src.text(start) == "{" and start in src.close:
                    end = src.close[start]
                    found = _bare_question_mark(src, start, end)
                    if src.text(end + 1) == "catch" and found is not None:
                        yield Hit(src.path, src.tokens[found].line,
                                  f"`{src.text(found)}?` may skip the catch in a function that returns Result")


def question_mark_in_inferred_closure(sources):
    for src in sources:
        for start, end in src.groups("{"):
            arrow = _closure_arrow(src, start)
            if arrow is None:
                continue
            found = _bare_question_mark(src, arrow, end)
            words = {src.text(i) for i in range(arrow, end)}
            if found is None or not words & {"Result", "Ok"}:
                continue
            i = start
            while i > 0 and src.tokens[i - 1].line == src.tokens[start].line:
                i -= 1
            if src.text(i) == "let" and src.text(i + 2) == ":":
                continue
            yield Hit(src.path, src.tokens[found].line,
                      f"`{src.text(found)}?` in a closure whose return type is inferred")


def inclusive_slice(sources):
    for src in sources:
        for start, end in src.groups("["):
            if not (src.is_name(start - 1) or src.text(start - 1) in (")", "]")):
                continue
            for i in range(start, end):
                if src.text(i) != "..=":
                    continue
                upper = [src.text(j) for j in range(i + 1, end)]
                literal = len(upper) == 1 and src.tokens[i + 1].kind == "num"
                if not literal and upper[-3:] != ["to_u64", "(", ")"]:
                    yield Hit(src.path, src.tokens[i].line,
                              "inclusive slice; wrong only if the bound can be its type's maximum")


def indexed_len_field(sources):
    for src in sources:
        for start, end in src.groups("["):
            indexed = src.is_name(start - 1) or src.text(start - 1) in (")", "]")
            if (indexed and src.text(end + 1) == "." and src.text(end + 2) == "len"
                    and src.text(end + 3) != "("):
                yield Hit(src.path, src.tokens[end].line, "`[..].len` does not check the index")


def uppercase_shorthand_pattern(sources):
    constants = {
        src.text(i + 1)
        for src in sources for i, t in enumerate(src.tokens)
        if t.text == "const" and src.text(i + 1)[:1].isupper() and src.text(i + 2) == ":"
    }
    for src in sources:
        for start, end in src.groups("{"):
            guard = src.text(end + 1) == "if" and src.tokens[end + 1].line == src.tokens[end].line
            if not src.text(start - 1)[:1].isupper() or not (guard or src.text(end + 1) in ("=>", "|")):
                continue
            for first, last in src.split(start, end):
                if last == first + 1 and src.text(first) in constants:
                    yield Hit(src.path, src.tokens[first].line,
                              f"`{src.text(first)}` compares with the constant instead of binding")


def _is_inline(src, params):
    """Whether the function whose parameters open at `params` is marked @inline."""
    i = params
    while i > 0 and src.text(i) != "fn":
        i -= 1
    i -= 1
    while i > 0 and src.text(i) not in ("}", "{", ";", "inline"):
        i -= 1
    return src.text(i) == "inline" and src.text(i - 1) == "@" and src.text(i + 2) != "never"


def failing_closure_to_inline(sources):
    inline, other = set(), set()
    for src in sources:
        for name, first, last, _, _ in src.functions:
            words = {src.text(i) for i in range(first, last)}
            strict = "->" in words and "fails" not in words
            (inline if strict and _is_inline(src, first) else other).add(name)
    # Calls are matched by the last part of the name, so shared names say nothing.
    inline -= other
    for src in sources:
        for start, end in src.groups("("):
            if src.text(start - 1) not in inline or not _is_call(src, start):
                continue
            for block in [*range(start, end), end + 1]:
                if src.text(block) != "{" or block not in src.close:
                    continue
                if _closure_arrow(src, block) is None and src.text(block - 1) != "|":
                    continue
                words = {src.text(i) for i in range(block, src.close[block])}
                if words & {"fail", "?"} and "try" not in words:
                    yield Hit(src.path, src.tokens[block].line,
                              f"closure can fail through @inline `{src.text(start - 1)}`")
                    break


def rust_assert(sources):
    for src in sources:
        for i, token in enumerate(src.tokens):
            # With a space, `assert !(x)` is how Blood writes a negated check.
            if (token.text == "assert" and src.text(i + 1) == "!" and src.text(i + 2) == "("
                    and src.tokens[i + 1].start == token.start + len("assert")):
                yield Hit(src.path, token.line, "`assert!(x)` means `assert !(x)`")


DETECTORS = {
    "LB-00917": argument_changed_by_later_argument,
    "LB-01982": mut_on_if_or_match,
    "LB-04410": block_after_empty_is_body,
    "LB-05180": custom_compare_on_refined_type,
    "LB-05452": try_in_result_function,
    "LB-05652": question_mark_in_inferred_closure,
    "LB-05942": inclusive_slice,
    "LB-05944": indexed_len_field,
    "LB-06730": uppercase_shorthand_pattern,
    "LB-09078": failing_closure_to_inline,
    "LB-09449": rust_assert,
}


def run(advisory_id, sources):
    detector = DETECTORS.get(advisory_id)
    return sorted(set(detector(sources)), key=lambda h: (h.path, h.line)) if detector else []
