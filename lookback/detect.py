"""Source-pattern checks for some advisories.

These look at tokens, not types. A hit means "this resembles the repro, look at
it". No hit means nothing was recognised, not that the code is safe.
"""

import re
from bisect import bisect_left
from dataclasses import dataclass

NUMBER = re.compile(r"(0x[0-9a-fA-F_]+|0o[0-7_]+|0b[01_]+|[0-9_]+)(?:([iu])(8|16|32|64|128))?")
# A type goes on over a line break next to one of these.
OPERATORS = {".", ",", "<", ">", "->", "|", "&"}
# What a list of type arguments can have in it besides names and numbers.
GENERIC = {"<", ">", ".", ",", "(", ")", "[", "]", ";", "->", "?"}


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    note: str


def _path_from(src, i):
    """The dotted name that starts at token i, as (words, index behind it)."""
    if not src.is_name(i):
        return None, i
    end = i + 1
    while src.text(end) == "." and src.is_name(end + 1):
        end += 2
    return tuple(src.text(k) for k in range(i, end)), end


def _before_generics(src, i):
    """The index before the `<..>` that ends at token i, or i if there is none."""
    depth = 0
    # Type arguments are short. Without a limit, a file full of > would be read over and over.
    for k in range(i, max(i - 200, -1), -1):
        word = src.text(k)
        depth += {">": 1, "<": -1}.get(word, 0)
        if depth == 0:
            return k - 1
        if not (src.is_name(k) or src.tokens[k].kind == "num" or word in GENERIC):
            break
    return i


def _callee(src, start):
    """The index of the last word of the function that the ( at `start` calls, or None if it is no call."""
    called = i = _before_generics(src, start - 1) if src.text(start - 1) == ">" else start - 1
    if not src.is_name(i) or src.text(i) in ("if", "while", "match", "in", "return", "fn"):
        return None
    while src.text(i - 1) == "." and src.is_name(i - 2):
        i -= 2
    return called if src.text(i - 1) != "fn" else None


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
    # `match x { o => .. }` starts the same way, and x can go over several lines.
    j = start - 1
    while j >= 0 and src.text(j) not in ("{", "}", "(", "[", ";"):
        if src.text(j) == "match":
            return None
        j = src.open.get(j, j) - 1
    return i


def argument_changed_by_later_argument(sources):
    for src in sources:
        # {name: [(index of the mut, the ( around it)]} for every `mut name` that is a whole argument
        changes, parens = {}, []
        for i, token in enumerate(src.tokens):
            if token.text == "(" and i in src.close:
                parens.append(i)
            elif parens and i == src.close[parens[-1]]:
                parens.pop()
            elif token.text == "mut" and parens:
                name, end = _path_from(src, i + 1)
                if name and src.text(end) in (",", ")"):
                    changes.setdefault(name, []).append((i, parens[-1]))
        if not changes:
            continue
        for start, end in src.groups("("):
            if _callee(src, start) is None:
                continue
            last_change = {}
            for first, last in src.split(start, end):
                name, behind = _path_from(src, first)
                if behind != last or name not in changes:
                    continue
                if name not in last_change:
                    last_change[name] = _last_nested(changes[name], start, end)
                if last_change[name] > last:
                    yield Hit(src.path, src.tokens[start].line,
                              f"`{''.join(name)}` is passed, then changed by a later argument "
                              "(harmless if its type is Copy)")
                    break


def _last_nested(changes, start, end):
    """The last change inside a call between two parentheses that isn't an argument of the outer call, or -1."""
    k = bisect_left(changes, (end,)) - 1
    while k >= 0 and changes[k][0] > start:
        if changes[k][1] != start:
            return changes[k][0]
        k -= 1
    return -1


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


def _is_refined(src, i):
    """Whether the type that starts at token i has a `where`, which can stand on a line of its own."""
    first = i
    while i < len(src.tokens):
        word = src.text(i)
        if word == "where":
            return True
        new_line = i > first and src.tokens[i].line > src.tokens[i - 1].line
        if word in ("{", "}", ";", "=", "type") or new_line and word not in OPERATORS and src.text(i - 1) not in OPERATORS:
            return False
        i = src.close.get(i, i) + 1
    return False


def custom_compare_on_refined_type(sources):
    refined = set()
    for src in sources:
        for i, token in enumerate(src.tokens):
            if token.text == "type" and src.is_name(i + 1) and src.text(i + 2) == "=":
                if _is_refined(src, i + 3):
                    refined.add(src.text(i + 1))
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


def _is_maximum(literal):
    """Whether a number is the largest of its type. Without a suffix that is u64."""
    m = NUMBER.fullmatch(literal)
    if not m:
        return False
    try:
        value = int(m[1].replace("_", ""), 0 if m[1][:2] in ("0x", "0o", "0b") else 10)
    except ValueError:
        return False
    bits = int(m[3] or 64) - (m[2] == "i")
    return value == 2 ** bits - 1


def inclusive_slice(sources):
    for src in sources:
        for start, end in src.groups("["):
            if not (src.is_name(start - 1) or src.text(start - 1) in (")", "]")):
                continue
            for i in range(start, end):
                if src.text(i) != "..=":
                    continue
                upper = [src.text(j) for j in range(max(i + 1, end - 3), end)]
                literal = end == i + 2 and src.tokens[i + 1].kind == "num"
                if _is_maximum(upper[0]) if literal else upper != ["to_u64", "(", ")"]:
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
            callee = _callee(src, start)
            if callee is None or src.text(callee) not in inline:
                continue
            for block in [*range(start, end), end + 1]:
                if src.text(block) != "{" or block not in src.close:
                    continue
                if _closure_arrow(src, block) is None and src.text(block - 1) != "|":
                    continue
                words = {src.text(i) for i in range(block, src.close[block])}
                if words & {"fail", "?"} and "try" not in words:
                    yield Hit(src.path, src.tokens[block].line,
                              f"closure can fail through @inline `{src.text(callee)}`")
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
