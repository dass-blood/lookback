import time
import unittest

from lookback import db, detect
from lookback.source import Source


def hits(advisory_id, *texts):
    sources = [Source(f"f{n}.blood", t) for n, t in enumerate(texts)]
    return [h.line for h in detect.run(advisory_id, sources)]


class OnRepros(unittest.TestCase):
    # The lines in each repro that carry the bug.
    LINES = {
        "LB-00917": [21], "LB-01982": [15, 23], "LB-04410": [10], "LB-05180": [6],
        "LB-05452": [22], "LB-05652": [24], "LB-05942": [10], "LB-05944": [5],
        "LB-06730": [17], "LB-09078": [16], "LB-09449": [9],
    }

    def test_each_detector_finds_its_repro_and_no_other(self):
        self.assertEqual(set(self.LINES), set(detect.DETECTORS))
        for a in db.load():
            text = a.repro.read_text(encoding="utf-8")
            for detector in detect.DETECTORS:
                want = self.LINES[a.id] if a.id == detector else []
                self.assertEqual(hits(detector, text), want, f"{detector} on {a.id}")


class Snippets(unittest.TestCase):
    def test_comments_and_strings_are_not_code(self):
        for text in ("// f(v, g(mut v))", 'let s = "f(v, g(mut v))"', 'let s = r#"f(v, "x", g(mut v))"#'):
            self.assertEqual(hits("LB-00917", text), [], text)

    def test_changed_argument(self):
        self.assertEqual(hits("LB-00917", "f(v, g(mut v))"), [1])
        self.assertEqual(hits("LB-00917", "f(a.items, 1, g(2, mut a.items))"), [1])
        self.assertEqual(hits("LB-00917", "f(g(mut v), v)"), [])
        self.assertEqual(hits("LB-00917", "f(v, g(mut w))"), [])
        self.assertEqual(hits("LB-00917", "f(v, g(mut v.items))"), [])
        self.assertEqual(hits("LB-00917", "f(v, mut v)"), [])
        self.assertEqual(hits("LB-00917", "f(v.len(), g(mut v))"), [])
        self.assertEqual(hits("LB-00917", "f(v, mut v, g(mut v))"), [1])
        self.assertEqual(hits("LB-00917", "f(v, g(mut v), mut v)"), [1])
        self.assertEqual(hits("LB-00917", "f(v, [mut v, 1])"), [])

    def test_changed_argument_with_type_arguments(self):
        for call in ("f<T>(v, g(mut v))", "a.f<Vec<u64>>(v, g(mut v))", "f<(T) -> U, [u8; 3]>(v, g<T>(mut v))"):
            self.assertEqual(hits("LB-00917", call), [1], call)
        self.assertEqual(hits("LB-00917", "fn f<T>(v, g(mut v))"), [])
        self.assertEqual(hits("LB-00917", "a > (v, g(mut v))"), [])

    def test_interpolated_strings(self):
        for text in ('"n: ${f(v, g(mut v))}"', 'f(v, "${g(mut v)}")', '"${id("}")} ${f(v, g(mut v))}"',
                     '"$$${f(v, g(mut v))}"', '"${P { n: 1 }} ${f(v, g(mut v))}"'):
            self.assertEqual(hits("LB-00917", text), [1], text)
        self.assertEqual(hits("LB-00917", '"""\n  a "b"\n  ${f(v, g(mut v))}\n  """'), [3])
        # What is not code: an escaped $, byte strings, raw strings, and text next to an expression.
        for text in ('"$${f(v, g(mut v))}"', 'b"${f(v, g(mut v))}"', 'r"${f(v, g(mut v))}"',
                     '"${n} f(v, g(mut v))"', '"${id("a")} f(v, g(mut v))"', '"""\n "f(v, g(mut v))" ${n}\n"""'):
            self.assertEqual(hits("LB-00917", text), [], text)
        self.assertEqual(hits("LB-00917", '"${id("a")} (" f(v, g(mut v))'), [1])
        self.assertEqual(hits("LB-05944", '"${v[i].len}"'), [1])
        self.assertEqual(hits("LB-05652", 'let r = match "${x}" { o => .Ok(o?) }'), [])

    def test_time_grows_with_the_size_only(self):
        n = 20000
        for text in ("f(" + "v, " * n + "mut v, " * n + "1)", "f(" + "v, " * n + "g(mut w))", "f(v, " * n + "mut v" + ")" * n,
                     "a, > (b), " * n, "type A = u64 " * n, '"${' * n):
            started = time.process_time()
            for advisory_id in ("LB-00917", "LB-05180", "LB-05652"):
                hits(advisory_id, text)
            # About half a second. It was minutes when every argument read all later ones again.
            self.assertLess(time.process_time() - started, 15, text[:20])

    def test_mut_on_if(self):
        self.assertEqual(hits("LB-01982", "f(1, mut match x { _ => a })"), [1])
        self.assertEqual(hits("LB-01982", "f(mut a)"), [])

    def test_empty_is_body(self):
        self.assertEqual(hits("LB-04410", "if m is Mode.Idle {}\n{\n n += 1\n}"), [2])
        self.assertEqual(hits("LB-04410", "if m is .Idle {} else {}\n{\n}"), [])
        self.assertEqual(hits("LB-04410", "if idle {\n}\n{\n}"), [])

    def test_refined_type_impl_in_another_file(self):
        impl = "impl std.Ord for Age { }"
        self.assertEqual(hits("LB-05180", "type Age = u64 where self < 200", impl), [1])
        self.assertEqual(hits("LB-05180", "type Age = u64", impl), [])
        for text in ("type Age = u64\n    where self < 200", "type Age =\n    std.u64\n    where self < 200",
                     "type Age = Pair<\n  A,\n  B\n>\nwhere self.ok"):
            self.assertEqual(hits("LB-05180", text, impl), [1], text)
        for text in ("type Age = u64\nfn f<T>(n: T) where T: X { }", "type Age = u64\ntype Old = u64\n  where self > 9"):
            self.assertEqual(hits("LB-05180", text, impl), [], text)
        self.assertEqual(hits("LB-05180", "struct Age { n: u64 }", impl), [])

    def test_try_in_result_function(self):
        body = "{\n try { r? } catch { _ => 1 }\n}"
        self.assertEqual(hits("LB-05452", "fn f(r: R) -> Result<u64, E> fails { X } " + body), [2])
        self.assertEqual(hits("LB-05452", "fn f(r: R) -> std.Result<u64, E> " + body), [2])
        self.assertEqual(hits("LB-05452", "fn f(r: R) -> u64 " + body), [])
        self.assertEqual(hits("LB-05452", "fn f(r: R) -> Result<u64, E> { try { g()? } catch { _ => 1 } }"), [])
        self.assertEqual(hits("LB-05452", "fn f(r: R) -> Result<u64, E> { try { r ?? 1 } catch { _ => 1 } }"), [])

    def test_inferred_closure(self):
        self.assertEqual(hits("LB-05652", "let r = run(x) { o => .Ok(o? + 1) }"), [1])
        self.assertEqual(hits("LB-05652", "let r: Result<u64, E> = run(x) { o => .Ok(o? + 1) }"), [])
        self.assertEqual(hits("LB-05652", "let r = match x { o => .Ok(o? + 1) }"), [])
        self.assertEqual(hits("LB-05652", "let r = run(x) { o => .Ok(o + 1) }"), [])
        for text in ("let r = match x\n{ o => .Ok(o?) }", "let r = match\n  x\n{\n  o => .Ok(o?)\n}",
                     "let r = match f(\n  a,\n  b\n) {\n  o => .Ok(o?)\n}"):
            self.assertEqual(hits("LB-05652", text), [], text)
        self.assertEqual(hits("LB-05652", "let n = match y { _ => 1 }\nlet r = run(x) { o => .Ok(o?) }"), [2])
        self.assertEqual(hits("LB-05652", "let r = run(match y { _ => 1 }) { o => .Ok(o?) }"), [1])

    def test_inclusive_slice(self):
        self.assertEqual(hits("LB-05942", "v[lo..=hi]"), [1])
        for text in ("v[0..=255u8]", "v[0..=0xFFu8]", "v[0..=65_535u16]", "v[0..=127i8]", "v[0..=18446744073709551615]"):
            self.assertEqual(hits("LB-05942", text), [1], text)
        for text in ("v[0..=254u8]", "v[0..=255u16]", "v[0..=255]", "v[0..=255u8.to_u64()]", "v[0..=0x]", "v[0..=1.5]",
                     "v[0..=2]", "v[lo..=hi.to_u64()]", "v[lo..hi]", "for i in 0..=n { }", "let r = [0..=n]"):
            self.assertEqual(hits("LB-05942", text), [], text)

    def test_indexed_len(self):
        self.assertEqual(hits("LB-05944", "v[i].len == 3"), [1])
        self.assertEqual(hits("LB-05944", "v[i].len()"), [])
        self.assertEqual(hits("LB-05944", "v.len"), [])

    def test_uppercase_shorthand(self):
        const = "const MAX: u64 = 1"
        self.assertEqual(hits("LB-06730", const, "match p {\n P { MAX, y } => y\n}"), [2])
        self.assertEqual(hits("LB-06730", "", "match p {\n P { MAX, y } => y\n}"), [])
        self.assertEqual(hits("LB-06730", const, "let n = if a <= MAX { MAX }\nif b { }"), [])

    def test_failing_closure(self):
        inline = "@inline\nfn each(f: (u64) -> ()) { f(1) }\n"
        call = "fn g() { each() { n => fail .Bad } }"
        self.assertEqual(hits("LB-09078", inline, call), [1])
        self.assertEqual(hits("LB-09078", inline, "fn g() { each(|n| { h(n)? }) }"), [1])
        self.assertEqual(hits("LB-09078", inline, "fn g() { each<u64>() { n => fail .Bad } }"), [1])
        self.assertEqual(hits("LB-09078", inline, "fn g() { each() { n => h(n) } }"), [])
        self.assertEqual(hits("LB-09078", inline, "fn g() { match each(1) { .A => fail .Bad } }"), [])
        self.assertEqual(hits("LB-09078", inline.replace("@inline", "@inline(never)"), call), [])
        self.assertEqual(hits("LB-09078", inline.replace("-> ()", "-> () fails E"), call), [])
        self.assertEqual(hits("LB-09078", inline.replace("@inline\n", ""), call), [])

    def test_rust_assert(self):
        self.assertEqual(hits("LB-09449", "let n = 1\nassert!(n == 1)"), [2])
        for text in ("assert !(n == 1)", "assert !ok", "assert (n != 1)", "assert_eq!(n, 1)", "// assert!(n == 1)"):
            self.assertEqual(hits("LB-09449", text), [], text)

    def test_broken_source_does_not_crash(self):
        for text in ("", "fn", "fn f(", "}}}((", "let s = \"open", "f(v, g(mut", "@inline", "if x is", "assert!", ">(",
                     '"${', '"${"', '"${{', '"$', '"\\', '"""\n', '"}', "type A =", "v[0..=", "v[0..=]", "f<(", "match {"):
            for advisory_id in detect.DETECTORS:
                hits(advisory_id, text)


if __name__ == "__main__":
    unittest.main()
