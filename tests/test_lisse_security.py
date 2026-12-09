"""Purity and authority boundaries, ported from Twig 2's tests/test_security.py, plus decoding (stage 5)."""

import json
import unittest

import lisse
from lisse import Fault, MockHost, Runtime


def host():
    h = MockHost({"user": ["session.send(session=t1)", "content.*"]}, domain={"x:doc": ["content"]})
    h.command("session.send", "{session: Str, text: Str}", "Null", lambda c: None)
    h.command("content.get", "{of: Str}", "{content: Str}", lambda c: {"content": "hello"})
    return h


def code(fn):
    try:
        fn()
    except Fault as f:
        return f.code
    except lisse.ParseError:
        return "parse"
    return None


class Purity(unittest.TestCase):
    def test_no_way_out_to_the_host_language(self):
        rt = Runtime(host())
        for src in ["__import__", "eval", "open", "exec", "globals", "getattr"]:
            self.assertEqual(code(lambda: rt.run(src)), "unbound", src)
        for src in ['{}.__class__', '"s".__class__', '[].__len__()', '{a: 1}.items()', '"x".format()',
                    '(x => x).__code__', 'some(1).value', 'Option.__dict__', 'content.__init__',
                    'content.get.__globals__', 'map.impl', 'Int.args']:
            self.assertIn(code(lambda: rt.run(src)), ("no_field", "type", "parse"), src)

    def test_constructing_inspecting_and_encoding_perform_nothing(self):
        h = host()
        rt = Runtime(h)
        v = rt.run('let p = traverse(["a", "b"], x => content.get({of: x})); [effects(p), sig(content.get), '
                   'encode(p)]')
        rt.decode(rt.encode(v))
        self.assertEqual(h.trace, [])

    def test_a_decoded_plan_carries_no_identity(self):
        """The context is the executor's argument; nothing in a (decoded) plan can name another."""
        h = host()
        rt = Runtime(h)
        p = rt.run('(session.send @ {session: "t1"})({text: "x"})')
        enc = json.dumps(rt.encode(p))
        self.assertNotIn("user", enc)
        self.assertEqual(code(lambda: rt.execute(rt.decode(json.loads(enc)), context="agent")), "denied")
        rt.execute(rt.decode(json.loads(enc)), context="user")
        # an edited encoding is checked and authorized like any plan
        forged = json.loads(enc.replace('"t1"', '"t2"'))
        self.assertEqual(code(lambda: rt.execute(rt.decode(forged), context="user")), "denied")
        forged = json.loads(enc.replace('"text": "x"', '"text": 5'))
        self.assertEqual(code(lambda: rt.execute(rt.decode(forged), context="user")), "contract")

    def test_any_and_contracts_never_authorize(self):
        h = host()
        rt = Runtime(h)
        p = rt.run('let f = (c: Any) => c({text: "x"}); f(session.send @ {session: "t1"})')
        self.assertEqual(code(lambda: rt.execute(p, context="nobody")), "denied")

    def test_interface_conformance_is_the_hosts_domain(self):
        rt = Runtime(host())
        self.assertEqual(code(lambda: rt.run('let f = (r: Ref<content>) => r; f(ref("x:thing", "1"))')),
                         "contract")
        self.assertEqual(rt.run('let f = (r: Ref<content>) => r; f(ref("x:doc", "1")).ref'), "1")

    def test_a_decoded_closure_resolves_names_where_it_is_decoded(self):
        """Library names are the decoder's; a captured command must exist in the decoding host."""
        rt = Runtime(host())
        e = rt.encode(rt.run("x => content.get({of: x})"))
        other = Runtime(MockHost())
        self.assertEqual(code(lambda: other.decode(e)), "bad_value")
        # the body can't reach the decoder's host values except through its captures
        e2 = {"lisse": 1, "value": {"$fn": {"params": [], "body": ["get", "content", ["quote", "get"]],
                                            "captures": {}}}}
        f = rt.decode(e2)
        self.assertEqual(rt.call(f).name, "content.get")   # linked, not sealed: free names are the decoder's


if __name__ == "__main__":
    unittest.main()
