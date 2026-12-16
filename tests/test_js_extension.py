"""The extension library in JavaScript (js/lisse/extension.js, hosting.js) against Python's: the main scenarios of
tests/test_extension.py, run in both languages on the same programs (canonical ASTs from Python's parser) with the
same providers (written in both: here and in tests/js_extension.js). Each scenario gives a list of observations
(values, fault codes, the providers' access logs) that must be identical. Skipped when node is missing."""

import asyncio
import gc
import inspect
import json
import os
import posixpath
import shutil
import subprocess
import sys
import time
import unittest
import warnings

import lisse
from lisse import Fault
from lisse.extension import Provider, Cell, Reader, Writer, END, Bytes
from lisse.host import Host, RefValue, allow_all, read_type, REF
from lisse.encoding import encode
from lisse.values import Tagged, Extension, FUNCTIONS
from lisse.extension import Handle
from tests.test_extension import files_provider, mail_provider, ListReader, POLICY, SEARCH, stream_world, FROM


LFMT = ('x => extension.flat_map(extension.as_provider(vault.get({of: resource.ref("Secret", "git")})), '
        't => x.format(t))')

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
NODE = shutil.which("node")
SCRIPT = os.path.join(HERE, "js_extension.js")

R = 'ref("File", "/public/a.md")'
SOURCES = {
    "policy": POLICY,
    "deny_all": "auth.deny_all",
    "allow_all": "auth.allow_all",
    "ask_all": "_ => auth.ask",
    "revoke_reads": 'r => if r.action == "content.read" then auth.deny else auth.allow',
    "secret_ask": 'r => if r.action == "secret.read" then auth.ask else auth.allow',
    "bad1": "r => 1 / 0", "bad2": 'r => "allow"', "bad3": 'r => tag("allow", 1)', "bad4": "r => r.nope",
    "bad5": "r => null",
    "read_public": f'files.read({{of: {R}}})',
    "read_private": 'files.read({of: ref("File", "/private/c.md")})',
    "read_alias": 'files.read({of: ref("File", "/public/../private/c.md")})',
    "write_x": 'files.write({of: ref("File", "/public/x"), text: "1"})',
    "map_upper": f'extension.map(files.read({{of: {R}}}), upper)',
    "sudo_three": 'extension.sudo(do Extension { _ <- files.write({of: ref("File", "/public/x"), text: "1"}); '
                  '_ <- files.write({of: ref("File", "/public/y"), text: "2"}); '
                  '<- files.write({of: ref("File", "/public/z"), text: "3"}) })',
    "sudo_dynamic": f'extension.sudo(Extension.flat_map(files.read({{of: {R}}}), '
                    't => files.write({of: ref("File", "/public/out"), text: t})))',
    "sudo_private": 'extension.sudo(files.read({of: ref("File", "/private/c.md")}))',
    "sudo_pure": "extension.sudo(Extension.pure(1))",
    "scope1": 'do Extension { _ <- extension.sudo(Extension.pure(1)); '
              '<- files.write({of: ref("File", "/public/x"), text: "1"}) }',
    "scope2": 'do Extension { k <- extension.sudo(Extension.pure(() => files.write({of: ref("File", '
              '"/public/x"), text: "1"}))); <- k() }',
    "scope3": 'do Extension { _ <- attempt(extension.sudo(files.read({of: ref("File", "/nope")}))); '
              '<- files.write({of: ref("File", "/public/x"), text: "1"}) }',
    "restrict1": 'extension.restrict(auth.allow_all, files.read({of: ref("File", "/private/c.md")}))',
    "restrict2": f'extension.restrict(r => auth.deny, files.read({{of: {R}}}))',
    "restrict3": 'extension.sudo(extension.restrict(auth.deny_all, files.write({of: ref("File", "/public/x"), '
                 'text: "1"})))',
    "restrict4": 'extension.sudo(extension.restrict(_ => auth.ask, files.write({of: ref("File", "/public/x"), '
                 'text: "1"})))',
    "restrict5": f'do Extension {{ _ <- extension.restrict(auth.deny_all, Extension.pure(1)); '
                 f'<- files.read({{of: {R}}}) }}',
    "sudo_write_x": 'extension.sudo(files.write({of: ref("File", "/public/x"), text: "1"}))',
    "forged_record": 'files.read({of: {type: "File", ref: "/private/c.md"}})',
    "secret_ref": 'files.read({of: ref("Secret", "/private/c.md")})',
    "pure1": "Extension.pure(1)",
    "search": SEARCH + '("research")',
    "sudo_search": "extension.sudo(" + SEARCH + '("research"))',
    "mail_personal": 'mail_personal.search({query: "x"})',
    "sudo_mail_personal": 'extension.sudo(mail_personal.search({query: "x"}))',
    "resolve_public": f'do Extension {{ d <- interfaces.resolve("std.content:Readable", {R}); <- d.get() }}',
    "resolve_private": 'do Extension { d <- interfaces.resolve("std.content:Readable", ref("File", '
                       '"/private/c.md")); <- d.get() }',
    "resolve_none": f'interfaces.resolve("std.nope:X", {R})',
    "iface_id": 'interfaces.interface("std.content:Readable", T => {get: Fn<[], Extension<Str>>}).id',
    "uri1": 'resource.uri("fs://workstation/home/user/report%20x.pdf")',
    "uri2": 'resource.uri("no scheme")',
    "uri3": 'resource.uri("HTTPS://h:8/a%C3%A9/b?q=1&r#frag")',
    "uri4": 'resource.uri("http://[::1/x")',
    "uri5": 'resource.uri("mailto:someone@example.org")',
    "uri6": 'resource.uri("  x:y%ZZ%e9")',
    "open_collect": 'do Extension { r <- files.open({of: ref("File", "/public/b.md")}); '
                    'xs <- stream.collect(r); <- Extension.pure(bytes.text(bytes.concat(xs))) }',
    "incremental": 'do Extension { r <- nums.count({}); t <- stream.take(stream.filter(stream.map(r, x => x * 3),'
                   ' x => x % 2 == 0), 4); <- stream.collect(t) }',
    "concat": 'do Extension { a <- stream.of_list([1, 2]); b <- stream.of_list([3]); c <- stream.concat(a, b);'
              ' <- stream.collect(c) }',
    "copy": 'do Extension { a <- pipe.source({}); b <- pipe.target({}); <- stream.copy(a, b) }',
    "pipe_source": "pipe.source({})",
    "revoke_stream": f'do Extension {{ r <- files.open({{of: {R}}}); _ <- r.read(); '
                     '_ <- admin.revoke({}); <- r.read() }',
    "elevated_handle1": "do Extension { r <- extension.sudo(secret.open({})); <- r.read() }",
    "elevated_handle2": "extension.sudo(do Extension { r <- secret.open({}); <- r.read() })",
    "tail2": "do Extension { r <- logs.tail({offset: 2, follow: false}); <- stream.collect(r) }",
    "tail0": "do Extension { r <- logs.tail({offset: 0, follow: false}); <- stream.collect(r) }",
    "tail_follow": "do Extension { r <- logs.tail({offset: 0, follow: true}); t <- stream.take(r, 2); "
                   "<- stream.collect(t) }",
    "spawn_await": f'do Extension {{ t <- async.spawn(files.read({{of: {R}}})); <- async.await(t.promise) }}',
    "all12": "async.all([Extension.pure(1), Extension.pure(2)])",
    "race": "async.race([Extension.flat_map(async.sleep(5), _ => Extension.pure(1)), Extension.pure(2)])",
    "timeout": "async.timeout(Extension.flat_map(async.sleep(5), _ => Extension.pure(1)), 0.01)",
    "spawn_fail": 'do Extension { t <- async.spawn(files.read({of: ref("File", "/nope")})); '
                  'r <- attempt(async.await(t.promise)); <- Extension.pure(r) }',
    "spawn_cancel": "do Extension { t <- async.spawn(Extension.flat_map(async.sleep(5), _ => Extension.pure(1)));"
                    " _ <- t.cancel(); r <- attempt(async.await(t.promise)); p <- async.poll(t.promise); "
                    "<- Extension.pure([r, p]) }",
    "expired_task": '''do Extension {
          t <- extension.sudo(async.spawn(Extension.flat_map(async.sleep(0.05),
                 _ => files.write({of: ref("File", "/public/late"), text: "x"}))));
          r <- attempt(async.await(t.promise));
          <- Extension.pure(r)
        }''',
    "orphan_task": 'do Extension { _ <- async.spawn(Extension.flat_map(async.sleep(5), _ => logp.write({text: '
                   '"late"}))); _ <- async.sleep(0.01); <- Extension.pure(1) }',
    "spawn_sync": "async.spawn(Extension.pure(1))",
    "snap_map": 'do Extension { w <- sessions.state({of: ref("Session", "s")}); '
                '<- watch.snapshot(watch.map(w, s => s == "running")) }',
    "snap_zip": 'do Extension { w <- sessions.state({of: ref("Session", "s")}); '
                '<- watch.snapshot(watch.zip(w, watch.map(w, upper))) }',
    "next0": 'do Extension { w <- sessions.state({of: ref("Session", "s")}); <- watch.next(w, 0) }',
    "next_after": 'do Extension { w <- sessions.state({of: ref("Session", "s")}); '
                  's <- watch.snapshot(w); <- watch.next(w, s.revision) }',
    "next_zip": 'do Extension { w <- sessions.state({of: ref("Session", "s")}); z <- Extension.pure(watch.zip(w, '
                'w)); s <- watch.snapshot(z); <- watch.next(z, s.revision) }',
    "tail_read": "do Extension { r <- tail.open({}); <- r.read() }",
    "copy2": "do Extension { a <- pipe2.source({}); b <- pipe2.sink({}); <- stream.copy(a, b) }",
    "w_get": "w.get({})",
    "snapshot_fn": "watch.snapshot",
    "slow_restrict": 'extension.restrict(r => reduce(range(300000), 0, (a, x) => a + x) > 0 && true, '
                     f'files.read({{of: {R}}}))',
    "restrict_handle": 'do Extension { r <- files.open({of: ref("File", "/public/b.md")}); '
                       '<- extension.restrict(auth.deny_all, r.read()) }',
    "writer_confusion": 'do Extension { r <- files.open({of: ref("File", "/public/b.md")}); '
                        '<- attempt(stream.writer_of(r.handle).write(1)) }',
    "broken_read": "do Extension { r <- broken2.open({}); <- attempt(r.read()) }",
    "all_fails_fast": 'async.all([Extension.flat_map(async.sleep(3), _ => Extension.pure(1)), '
                      'files.read({of: ref("File", "/public/nope")})])',
    "deep_write": "do Extension { w <- sw.sink({}); <- attempt(w.write(reduce(range(5000), {}, (a, i) => {x: a}))) }",
    "bytes_writes": 'do Extension { w <- sw.sink({}); _ <- w.write([bytes.from_text("a")]); '
                    '<- w.write(some(bytes.from_text("b"))) }',
    "linear_effects": "let xs = map(range(6000), str); extension.sudo(Extension.sequence(map(range(6000), "
                      "_ => mailer.send({to: xs}))))",
    "cancelled_all": 'do Extension { r <- attempt(async.timeout(async.all([Extension.flat_map(async.sleep(0.2), '
                     f'_ => files.read({{of: {R}}}))]), 0.05)); _ <- async.sleep(0.4); <- Extension.pure(r) }}',
    "copy_fail_close": "do Extension { a <- sw.source({}); b <- sw.sink({}); <- attempt(stream.copy(a, b)) }",
    "async_handler": "slow.get({})",
    "pure_count": 'util.count("abcd")',
    "pure_bad": "util.count(1)",
    "bytes_ops": '[bytes.len(bytes.from_text("é😀")), bytes.text(bytes.concat([bytes.from_text("a"), '
                 'bytes.from_text("b")])), bytes.from_text("x") == bytes.from_text("x")]',
    # coreutils: byte-level access for consumers that split lines and count bytes across chunks
    "bytes_more": 'let b = bytes.from_text("ab\\ncd\\n"); let nl = bytes.from_text("\\n"); '
                  '[bytes.find(b, nl, 0), bytes.find(b, nl, 3), bytes.find(b, nl, 6), bytes.find(b, bytes.from_text(""), 6), '
                  'bytes.find(b, bytes.from_text(""), 7), bytes.text(bytes.slice(b, 1, 99)), bytes.len(bytes.slice(b, 9, 3)), '
                  'bytes.len(bytes.slice(b, 4, 2)), bytes.to_list(bytes.slice(b, 0, 3)), bytes.text(bytes.from_list([104, 105])), '
                  'bytes.text_lossy(bytes.from_list([104, 255, 105, 226, 130, 65])), '
                  'bytes.text_lossy(bytes.from_list([240, 159, 152, 128, 237, 160, 128, 192, 175]))]',
    "stream_fold": 'do Extension { r <- stream.of_list([1, 2, 3, 4, 5]); a <- stream.fold(r, 0, (a, x) => '
                   'if x > 3 then #stop(a) else #more(a + x)); r2 <- stream.of_list(["x", "y"]); '
                   'b <- stream.fold(r2, "", (a, x) => #more(a + x)); c <- r.read(); <- Extension.pure([a, b, c]) }',
    # coreutils: resolving with an interface value checks the implementation against the shape
    "shape_ok": 'do Extension { d <- interfaces.resolve(interfaces.interface("std.content:Readable", '
                'T => {get: Fn([], Extension<Str>)}), ref("File", "/public/a.md")); <- d.get() }',
    "shape_bad": 'do Extension { d <- interfaces.resolve(interfaces.interface("std.content:Readable", '
                 'T => {get: Fn([], Extension<Int>)}), ref("File", "/public/a.md")); <- d.get() }',
    "shape_missing": 'interfaces.resolve(interfaces.interface("std.content:Readable", '
                     'T => {get: Fn([], Extension<Str>), put: Fn([], Extension<Null>)}), ref("File", "/public/a.md"))',
    # the interface world is open: an implementation with more operations than the shape is accepted
    "shape_extra": 'do Extension { d <- interfaces.resolve(interfaces.interface("std.content:Readable", T => {}), '
                   'ref("File", "/public/a.md")); <- d.get() }',
    "command_arity": f'len([check(files.read @ {{of: {R}}}, Fn([], Any)), '
                     f'check(files.read, Fn<{{of: Ref<File>}}, Any>), '
                     f'check(files.write, Fn<{{of: Ref<File>, text: Str}}, Any>)])',
    "command_arity_bad": f'check(files.read @ {{of: {R}}}, Fn([Int, Int], Any))',
    "cut_copy": "do Extension { a <- cut.source({}); b <- cut.sink({}); r <- attempt(stream.copy(a, b)); "
                "<- Extension.pure(match r { ok(_) => 0, err(e) => e.code }) }",
    "cut_open": 'do Extension { b <- cut.sink({}); _ <- b.write(bytes.from_text("x")); <- Extension.pure(1) }',
    "cut_closed": 'do Extension { b <- cut.sink({}); _ <- b.write(bytes.from_text("x")); <- b.close() }',
    "bytes_bad_slice": 'bytes.slice(bytes.from_text("a"), -1, 2)',
    "bytes_bad_list": 'bytes.from_list([1, 256])',
    "bytes_bad_find": 'bytes.find(bytes.from_text("a"), "a", 0)',
    "state_ops": "do Extension { r <- stream.of_list([1]); a <- r.read(); b <- r.read(); <- Extension.pure([a, b]) }",
}
WRITE_LATER = ('async.spawn(Extension.flat_map(async.sleep(0.05), _ => files.write({of: ref("File", "/public/x"), '
               'text: "1"})))')
SOURCES.update({
    "ask_private": 'r => if r.action == "content.read" && any(r.resources, x => starts_with(x.ref, "/private/")) '
                   'then auth.ask else auth.allow',
    "search_direct": 'files.search({query: "research"})',
    "sudo_search_direct": 'extension.sudo(files.search({query: "research"}))',
    "restrict_task": 'do Extension { t <- extension.restrict(auth.deny_all, async.spawn(files.read({of: ref("File", '
                     '"/public/a.md")}))); <- attempt(async.await(t.promise)) }',
    "fault_scope": 'do Extension { r <- attempt(extension.sudo(do Extension { t <- ' + WRITE_LATER + '; '
                   '_ <- files.read({of: ref("File", "/private/c.md")}); <- Extension.pure(t) })); '
                   '_ <- async.sleep(0.15); <- Extension.pure(match r { ok(_) => "ok", err(e) => e.code }) }',
    "cancel_scope": 'do Extension { r <- async.race([extension.sudo(do Extension { t <- ' + WRITE_LATER + '; '
                    '<- async.sleep(5) }), Extension.pure(2)]); _ <- async.sleep(0.15); <- Extension.pure(r) }',
    "copy_mid": "do Extension { a <- mid.source({}); b <- mid.sink({}); <- stream.copy(a, b) }",
    "close_both": "do Extension { a <- bad.source({}); b <- bad.sink({}); <- attempt(stream.copy(a, b)) }",
    "read_a": 'files.read({of: ref("File", "/a")})',
    "count_ab": 'util.count("ab")',
    "window_sudo": 'do Extension { c <- async.spawn(Extension.flat_map(async.sleep(0.05), _ => Extension.pure(1))); '
                   'a <- async.spawn(extension.sudo(Extension.flat_map(async.sleep(0.01), _ => Extension.flat_map('
                   'async.await(c.promise), _ => files.write({of: ref("File", "/public/x"), text: "1"}))))); '
                   'm <- async.spawn(Extension.flat_map(async.await(c.promise), _ => a.cancel())); '
                   '_ <- async.sleep(0.2); <- async.poll(a.promise) }',
    "window_sudo_order2": 'do Extension { c <- async.spawn(Extension.flat_map(async.sleep(0.05), _ => '
                          'Extension.pure(1))); m0 <- async.spawn(Extension.pure(0)); a <- async.spawn(extension.sudo('
                          'Extension.flat_map(async.await(c.promise), _ => files.write({of: ref("File", "/public/x"), '
                          'text: "1"})))); m <- async.spawn(Extension.flat_map(async.sleep(0.01), _ => '
                          'Extension.flat_map(async.await(c.promise), _ => a.cancel()))); _ <- async.sleep(0.2); '
                          '<- async.poll(a.promise) }',
    "pipe_timeout": "do Extension { a <- slow.source({}); b <- slow.sink({}); r <- attempt(async.timeout("
                    "stream.copy(a, b), 0.05)); n0 <- slow.count({}); _ <- async.sleep(0.3); n1 <- slow.count({}); "
                    "<- Extension.pure([match r { ok(_) => \"ok\", err(e) => e.code }, n0 == n1]) }",
    "all_large": "Extension.map(async.all(map(range(4000), i => async.sleep(i * 0.0001))), xs => len(xs))",
    "late_open": "attempt(async.timeout(slowopen.open({}), 0.01))",
    "offset_big": "do Extension { r <- logs.tail({offset: 1e300}); <- stream.collect(r) }",
    "offset_unsafe": "do Extension { r <- logs.tail({offset: 9007199254740994}); <- stream.collect(r) }",
    "offset_neg": "do Extension { r <- logs.tail({offset: 0 - 1}); <- stream.collect(r) }",
    "offset_ok": "do Extension { r <- logs.tail({offset: 1}); <- stream.collect(r) }",
    "abortable": 'do Extension { _ <- async.spawn(Extension.flat_map(async.sleep(0.1), _ => logp.write({text: '
                 '"task"}))); _ <- async.sleep(0.2); <- logp.write({text: "main"}) }',
})
SOURCES.update({
    "si_ids": "[stream.Replayable.id, stream.Seekable.id, stream.Retained.id]",
    "si_replay": 'do Extension { d <- interfaces.resolve(stream.Replayable, ref("Blob", "a")); r1 <- d.open(); '
                 'a <- stream.collect(r1); r2 <- d.open(); b <- stream.collect(r2); <- Extension.pure([a, b]) }',
    "si_retained": 'do Extension { d <- interfaces.resolve(stream.Retained, ref("Log", "build")); b <- d.bounds(); '
                   'r <- d.tail({offset: 0, follow: false}); xs <- stream.collect(r); '
                   '<- Extension.pure({bounds: b, items: xs}) }',
    "si_from_blob": f'({FROM})(ref("Blob", "a"), 2)',
    "si_from_end": f'({FROM})(ref("Blob", "a"), 10)',
    "si_from_log": f'({FROM})(ref("Log", "build"), 2)',
    "si_hidden": 'do Extension { d <- interfaces.resolve(stream.Replayable, ref("Blob", "hidden")); r <- d.open(); '
                 '<- stream.collect(r) }',
    "si_from_hidden": f'({FROM})(ref("Blob", "hidden"), 0)',
    "si_none": 'interfaces.resolve(stream.Retained, ref("Blob", "a"))',
    "deny_hidden": 'r => if any(r.resources, x => x.ref == "hidden") then auth.deny else auth.allow',
    "dis_find": 'do Extension { ds <- interfaces.discover("tags:Taggable", {tag: "x"}); '
                'rs <- traverse(ds, d => d.find({tag: "x"}), Extension); <- Extension.pure(rs) }',
    "dis_both": 'interfaces.discover("tags:Taggable", {of: ref("Label", "a"), tag: "x"})',
    "dis_none": 'interfaces.discover("tags:Taggable", {nothing: 1})',
    "dis_add": 'do Extension { ds <- interfaces.discover("tags:Taggable", {tag: "x"}); '
               '<- ds[0].add({of: ref("Label", "a"), tag: "x"}) }',
    "no_label_writes": 'r => if r.action == "labels.write" then auth.deny else auth.allow',
    "public_reads": 'r => if r.action == "docs.read" then (if all(r.resources, x => x.ref == "/public/a") then '
                    'auth.allow else auth.deny) else auth.allow',
    "or_get_x": 'attempt(docs.get({of: ref("Doc", "/secret/plan-x")}))',
    "or_get_y": 'attempt(docs.get({of: ref("Doc", "/secret/plan-y")}))',
    "or_dis_x": 'interfaces.discover("std:Similar", {of: ref("Doc", "/secret/plan-x")})',
    "or_dis_y": 'interfaces.discover("std:Similar", {of: ref("Doc", "/secret/plan-y")})',
})
# composition (spec/composition.md): structured ids, locations, conversions, authority, handles, laws
CF = 'resource.ref("File", "%s")'
MEMBER = ('resource.ref("Member", {archive: resource.ref("Archive", {of: resource.ref("File", "%s")}), '
          'path: "x/y"})')
SOURCES.update({
    "c_refs": 'let a = resource.ref("M", {f: resource.ref("F", "/x"), p: [1, 2]}); '
              'let b = resource.ref("M", {p: [1, 2], f: resource.ref("F", "/x")}); '
              '[a == b, a == resource.ref("M", {f: resource.ref("F", "/y"), p: [1, 2]}), a, a.ref.f.ref, '
              'resource.ref("N", [1, true, null, 2.5, "s"]) == resource.ref("N", [1, true, null, 2.5, "s"])]',
    "c_ref_fn": 'resource.ref("M", {f: x => x})',
    "c_ref_ext": 'resource.ref("M", [Extension.pure(1)])',
    "c_ref_bytes": 'resource.ref("V", bytes.from_list([255, 65]))',
    "c_ref_bytes_eq": 'resource.ref("V", bytes.from_list([255])) == resource.ref("V", bytes.from_list([255]))',
    "c_ref_encode": 'encode(resource.ref("M", {f: resource.ref("F", "/x"), p: [1, {"$k": 2}]}))',
    "c_ref_encode_bytes": 'encode(resource.ref("V", bytes.from_list([1])))',
    "c_ref_type": 'resource.ref("", "x")',
    "c_ref_k": 'resource.ref("M", {f: resource.ref("F", "/x"), p: [1, {"$k": 2}]})',
    "c_eq": "(a, b) => a == b",
    "c_anc_file": 'resource.ancestors(%s)' % (CF % "/a/./b.txt"),
    "c_anc_member": 'resource.ancestors(%s)' % (MEMBER % "/a//x.tar"),
    "c_parent_root": 'resource.parent(%s)' % (CF % "/"),
    "c_parent_member": 'resource.parent(%s)' % (MEMBER % "/a/x.tar"),
    "c_within1": 'resource.within(%s, %s)' % (CF % "/a/b.txt", CF % "/a/."),
    "c_within2": 'resource.within(%s, %s)' % (CF % "/ab", CF % "/a"),
    "c_within3": 'resource.within(%s, %s)' % (MEMBER % "/a/x.tar", CF % "/a"),
    "c_anc_loop": 'resource.ancestors(resource.ref("Loop", "x"))',
    "c_anc_deep": 'resource.ancestors(resource.ref("Deep", 0))',
    "c_anc_bad": 'resource.ancestors(resource.ref("Archive", {of: resource.ref("Nope", "x")}))',
    "c_anc_unknown": 'resource.ancestors(resource.ref("Nope", "x"))',
    "c_anc_notref": 'resource.ancestors("x")',
    "c_info": '[resource.info("Member"), resource.info("File"), resource.info("Zip"), resource.info("Job"), '
              'resource.info("std:Handle"), resource.info("Nope")]',
    "c_info_bad": 'resource.info(1)',
    "c_read_secret": 'attempt(fs.read({of: %s}))' % (CF % "/secret/../secret/s.tar"),
    "c_read_ab": 'attempt(fs.read({of: %s}))' % (CF % "/a/b.txt"),
    "c_mread_secret": 'attempt(archive.mread({of: %s}))' % (MEMBER % "/secret/s.tar"),
    "c_mread_a": 'attempt(archive.mread({of: %s}))' % (MEMBER % "/a/x.tar"),
    "c_mread_bad": 'attempt(archive.mread({of: resource.ref("Member", {archive: resource.ref("Archive", '
                   '{of: resource.ref("Nope", "x")}), path: ""})}))',
    "c_conversions": 'resource.conversions(%s)' % (CF % "/a/x.tar"),
    "c_conversions_key": 'resource.conversions(resource.ref("Key", "k"))',
    "c_convert": 'resource.convert(%s, "Archive")' % (CF % "/a//x.tar"),
    "c_convert_zip": 'resource.convert(%s, "Zip")' % (CF % "/a/x.tar"),
    "c_convert_none": 'resource.convert(%s, "Nope")' % (CF % "/a/x.tar"),
    "c_convert_key": 'resource.convert(resource.ref("Key", "k"), "Archive")',
    "c_ls": 'do Extension { a <- resource.convert(%s, "Archive"); <- archive.ls({of: a}) }' % (CF % "/a/x.tar"),
    "c_ls_secret": 'attempt(do Extension { a <- resource.convert(%s, "Archive"); <- archive.ls({of: a}) })'
                   % (CF % "/secret/s.tar"),
    "c_ls_file": 'archive.ls({of: %s})' % (CF % "/a/x.tar"),
    "c_agent_convert": 'agent.convert({of: %s, to: "Archive"})' % (CF % "/a/x.tar"),
    "c_link": 'attempt(fs.read({of: %s}))' % (CF % "/a/link"),
    "c_allows_via": 'agent.allows({action: "content.read", of: %s, via: [%s], authority: "caller"})'
                    % (CF % "/a/b.txt", CF % "/a"),
    "c_allows": 'agent.allows({action: "content.read", of: %s, via: [], authority: "caller"})' % (CF % "/a/b.txt"),
    "c_allows_bad": 'agent.allows({action: "content.read", of: resource.ref("Nope", "x"), via: [], '
                    'authority: "caller"})',
    "c_allows_prov": 'agent.allows({action: "content.read", of: %s, via: [], authority: "provider"})'
                     % (CF % "/a/b.txt"),
    "c_allows_restrict": 'agent.allows({action: "content.read", of: %s, via: [], authority: {restrict: '
                         '{under: [%s]}}})' % (CF % "/a/b.txt", CF % "/secret"),
    "c_secondary_policy": 'r => if r.secondary && len(r.via) == 1 then auth.deny else auth.allow',
    "c_secret_denied": 'auth.rules([[auth.any_under(resource.ref("File", "/secret")), auth.deny], '
                       '[_ => true, auth.allow]])',
    "c_beneath": 'auth.beneath(resource.ref("File", "/a"), auth.allow)',
    "c_locations": 'r => if len(r.resources) == 0 || len(r.locations[0]) == 3 then auth.allow else auth.deny',
    "c_alice": 'r => if r.action == "secret.read" then auth.deny else auth.allow',
    "c_vault_only": 'r => if r.action == "secret.read" then auth.allow else auth.deny',
    "c_clone": 'git.clone({url: "u", into: %s})' % (CF % "/w"),
    "c_steal": 'attempt(git.steal({into: %s}))' % (CF % "/w"),
    "c_narrow": 'attempt(git.narrow({into: %s}))' % (CF % "/w"),
    "c_mix": 'attempt(git.mix({into: %s}))' % (CF % "/w"),
    "c_lclone": 'git.lclone({into: %s})' % (CF % "/l"),
    "c_as_provider": 'attempt(extension.as_provider(vault.get({of: resource.ref("Secret", "git")})))',
    "c_fmt": 'git.lfmt({format: t => extension.pure("<" + t + ">")})',
    "c_fmt_hijack": 'attempt(git.lfmt({format: _ => extension.as_provider(vault.get({of: '
                    'resource.ref("Secret", "git")}))}))',
    "c_fmt_effects": 'extension.pure(effects(git.lfmt({format: t => extension.pure(t)})))',
    "c_call_restrict_ok": 'attempt(agent.call({operation: "fs.write", args: {of: %s, text: "r"}, '
                          'authority: {restrict: {actions: ["content.*"]}}}))' % (CF % "/w/r"),
    "c_call_restrict_no": 'attempt(agent.call({operation: "fs.write", args: {of: %s, text: "r"}, '
                          'authority: {restrict: {actions: ["tree.*"]}}}))' % (CF % "/w/r"),
    "c_call_under_ok": 'attempt(agent.call({operation: "fs.write", args: {of: %s, text: "u"}, '
                       'authority: {restrict: {under: [%s]}}}))' % (CF % "/w/u", CF % "/w"),
    "c_call_under_no": 'attempt(agent.call({operation: "fs.write", args: {of: %s, text: "u"}, '
                       'authority: {restrict: {under: [%s]}}}))' % (CF % "/v/u", CF % "/w"),
    "c_call_resources": 'attempt(agent.call({operation: "fs.read", args: {of: %s}, '
                        'authority: {restrict: {resources: [%s]}}}))' % (CF % "/a/b.txt", CF % "/a//b.txt"),
    "c_call_bad_auth": 'attempt(agent.call({operation: "fs.read", args: {of: %s}, authority: "root"}))'
                       % (CF % "/a/b.txt"),
    "c_call_bad_restrict": 'attempt(agent.call({operation: "fs.read", args: {of: %s}, '
                           'authority: {restrict: {who: 1}}}))' % (CF % "/a/b.txt"),
    "c_call_provider": 'attempt(agent.call({operation: "vault.get", args: {of: resource.ref("Secret", "s")}, '
                       'authority: "provider"}))',
    "c_call_caller": 'attempt(agent.call({operation: "vault.get", args: {of: resource.ref("Secret", "s")}, '
                     'authority: "caller"}))',
    "c_call_composite": 'attempt(agent.call({operation: "git.lclone", args: {into: %s}, authority: "caller"}))'
                        % (CF % "/c"),
    "c_call_nope": 'attempt(agent.call({operation: "nope.x", args: {}, authority: "caller"}))',
    "c_call_std": 'attempt(agent.call({operation: "stream.read", args: {}, authority: "caller"}))',
    "c_composite_direct": 'attempt(git.lclone({into: %s}))' % (CF % "/d"),
    "c_resolve": 'agent.resolve({iface: "std.content:Readable", of: %s})' % (CF % "/a/b.txt"),
    "c_resolve_none": 'attempt(agent.resolve({iface: "std.nope:X", of: %s}))' % (CF % "/a/b.txt"),
    "c_discover": 'agent.discover({iface: "std.content:Readable", args: {of: %s}})' % (CF % "/a/b.txt"),
    "c_count": 'do Extension { s <- fs.open({of: %s}); <- agent.count({src: s}) }' % (CF % "/a/b.txt"),
    "c_pipe": 'do Extension { s <- fs.open({of: %s}); w <- fs.sink({}); <- agent.pipe({src: s, dst: w}) }'
              % (CF % "/a/b.txt"),
    "c_relay": 'do Extension { s <- fs.open({of: %s}); t <- agent.relay({src: s}); '
               '<- Extension.map(stream.collect(t), xs => bytes.text(bytes.concat(xs))) }' % (CF % "/a/b.txt"),
    "c_job_start": 'jobs.start({})',
    "c_job1": 'attempt(jobs.status({of: resource.ref("Job", 1)}))',
    "c_job99": 'attempt(jobs.status({of: resource.ref("Job", 99)}))',
    "c_job_wrap": 'do Extension { j <- jobs.start({}); <- jobs.wstatus({of: resource.ref("Wrap", {job: j})}) }',
    "c_job_wrap1": 'attempt(jobs.wstatus({of: resource.ref("Wrap", {job: resource.ref("Job", 1)})}))',
    "c_job_same": 'do Extension { j <- jobs.start({}); <- jobs.status({of: j}) }',
    "c_job_promote": 'do Extension { j <- jobs.start({}); <- handle.promote(j) }',
    "c_job_promote_bad": 'do Extension { j <- jobs.start({}); <- attempt(handle.promote(j, "forever")) }',
    "c_share_bob": 'attempt(handle.share(resource.ref("Job", 1), "bob"))',
    "c_unshare_bob": 'attempt(handle.unshare(resource.ref("Job", 1), "bob"))',
    "c_info1": 'attempt(handle.info(resource.ref("Job", 1)))',
    "c_release1": 'attempt(handle.release(resource.ref("Job", 1)))',
    "c_transfer_bob": 'attempt(handle.transfer(resource.ref("Job", 1), "bob"))',
    "c_job_read_locked": 'r => if r.action == "job.read" then auth.deny else auth.allow',
    "c_export": 'do Extension { r <- fs.open({of: %s}); h <- handle.export(r); _ <- handle.promote(h); '
                '<- Extension.pure(h) }' % (CF % "/a/b.txt"),
    "c_import": 'attempt(do Extension { r <- handle.import(resource.ref("std:Handle", 1)); '
                '<- Extension.map(stream.collect(r), xs => bytes.text(bytes.concat(xs))) })',
    "c_hinfo": 'attempt(handle.info(resource.ref("std:Handle", 1)))',
    "c_export_unpromoted": 'do Extension { r <- fs.open({of: %s}); <- handle.export(r) }' % (CF % "/a/b.txt"),
    "c_import2": 'attempt(handle.import(resource.ref("std:Handle", 2)))',
    "c_export_bad": 'attempt(handle.export(1))',
    "c_export_promise": 'do Extension { t <- async.spawn(Extension.pure(1)); <- attempt(handle.export(t.promise)) }',
    "c_export_state": 'do Extension { r <- stream.of_list([1, 2]); h <- handle.export(r); i <- handle.info(h); '
                      '<- Extension.pure([h, i]) }',
    "c_laws_key": 'interfaces.laws(interfaces.Editable, resource.ref("Key", "a"), {text: "hi"})',
    "c_laws_pipe": 'interfaces.laws(interfaces.Editable, resource.ref("Pipe", "a"))',
    "c_laws_readable": 'interfaces.laws(interfaces.Readable, %s)' % (CF % "/a/b.txt"),
    "c_laws_writable": 'interfaces.laws(interfaces.Writable, resource.ref("Key", "w"), {text: "w"})',
    "c_laws_none": 'attempt(interfaces.laws(interfaces.Editable, %s))' % (CF % "/a/b.txt"),
    "c_laws_plain": 'interfaces.laws(interfaces.interface("std.content:Readable", T => {}), %s)' % (CF % "/a/b.txt"),
    "c_laws_ids": 'Extension.pure([interfaces.Readable.id, interfaces.Writable.id, interfaces.Editable.id, '
                  'keys(interfaces.Editable.laws), keys(interfaces.interface("x:Y", T => {}).laws)])',
    "c_laws_fail": 'interfaces.laws(interfaces.interface("std.content:Editable", T => {}, {boom: (d, s) => fail({code: "nope"}), '
                   'yes: (d, s) => Extension.pure(true)}), resource.ref("Key", "a"))',
    "c_fail_reserved": 'attempt(fail({code: "denied"}))',
})
for a in ("allow", "ask", "deny"):
    for b in ("allow", "ask", "deny"):
        SOURCES[f"x_{a}_{b}"] = f"auth.intersect(auth.{a}, auth.{b})"

TYPE_SOURCES = ["{of: Ref<File>}", "Str", "{of: Ref<File>, text: Str}", "Null", "{query: Str}",
                "List<{ref: Any, title: Str}>", "Any", "List<Any>", "{offset: Int, follow: Bool}", "{of: Ref<Session>}",
                "{to: Any}", "{}", "{text: Str}", "Int", "{offset: Num}",
                "{of: Ref<Blob>}", "{of: Ref<Blob>, offset: Int}", "{of: Ref<Log>}", "{start: Int, end: Int}",
                "{of: Ref<Log>, offset: Int, follow: Bool}", "{of: Ref<Log>, offset: Int}",
                "{tag: Str}", "{of: Ref<Label>, tag: Str}", "{of: Ref<Doc>}"]

# Lisse UX (spec/ux.md): an experience over the files world, read and acted on in both languages
UX = '''ux.group({id: "files", title: "Files", children: [
  ux.information({title: "A", value: files.read({of: ref("File", "/public/a.md")})}),
  ux.information({id: "secret", title: "Secret file", value: files.read({of: ref("File", "/private/c.md")})}),
  ux.information({title: "Static", value: [1, 2]}),
  ux.collection({title: "Found", items: files.search({query: "research"}), key: x => x.title,
    item: x => ux.group({title: x.title, children: [
      ux.action({title: "Overwrite", effect: files.write @ {of: ref("File", x.title)}, inputs: {text: {default: "z"}}}),
      ux.action({title: "Read", effect: files.read @ {of: ref("File", x.title)}})]})}),
  ux.collection({title: "Numbers", items: Extension.pure([3, 4])}),
  ux.action({title: "Write", effect: files.write, confirm: true, inputs: {text: {title: "Text", options: ["a", "b"]}}}),
  ux.action({title: "Upper", effect: (path: Str, n: Int = 1) => extension.map(files.read({of: ref("File", path)}), upper)}),
  ux.action({title: "Hidden", effect: files.read @ {of: ref("File", "/public/../private/c.md")}})
]})'''
SOURCES.update({
    "ux_view": f"ux.view({UX}, 3)",
    "ux_view0": f"ux.view({UX}, 0)",
    "ux_overwrite": f'Extension.flat_map(ux.locate({UX}, ["found", "/public/a.md", "overwrite"]), '
                    'a => extension.sudo(ux.perform(a)))',
    "ux_overwrite_ask": f'Extension.flat_map(ux.locate({UX}, ["found", "/public/a.md", "overwrite"]), ux.perform)',
    "ux_upper": f'Extension.flat_map(ux.locate({UX}, ["upper"]), a => ux.perform(a, {{path: "/public/b.md"}}))',
    "ux_missing": f'Extension.flat_map(ux.locate({UX}, ["write"]), a => ux.perform(a, {{text: "x"}}))',
    "ux_unknown_input": f'Extension.flat_map(ux.locate({UX}, ["upper"]), a => ux.perform(a, {{path: "/public/b.md", m: 1}}))',
    "ux_bad_path": f'ux.locate({UX}, ["found", "/nope"])',
    "ux_bad_path2": f'ux.locate({UX}, ["a", "b"])',
    "ux_custom": f'ux.view(ux.insert(ux.override(ux.remove({UX}, ["secret"]), ["a"], {{title: "AA", icon: "file"}}), [], '
                 'ux.information({title: "New", value: 0}), 0), 1)',
    "ux_kinds": f'map(ux.inputs(ux.action({{title: "T", effect: (a: Str, b: Int = 2) => Extension.pure(a)}})), '
                'i => [i.name, i.type_name, i.required, i.title])',
    "ux_dup": 'ux.group({title: "G", children: [ux.information({title: "X", value: 1}), ux.information({title: "X", value: 2})]})',
    "ux_typo": 'ux.action({title: "T", efect: files.read})',
    "ux_not_ext": 'ux.perform(ux.action({title: "T", effect: x => 1}), {x: 1})',
    "ux_dup_keys": 'ux.items(ux.collection({title: "C", items: [1, 1], key: str}))',
    "ux_bad_override": f'ux.override({UX}, ["found", "x"], {{title: "no"}})',
    # review regressions: reads are read-only, availability judged with inputs, keys under actions, checks
    "ux_read_write": 'ux.view(ux.information({title: "W", value: files.write({of: ref("File", "/public/a.md"), text: "w"})}))',
    "ux_avail_inputs": f'Extension.flat_map(ux.locate({UX}, ["write"]), a => Extension.product(ux.availability(a), '
                       'ux.availability(a, {of: ref("File", "/public/a.md"), text: "a"})))',
    "ux_avail_fn": f'Extension.flat_map(ux.locate({UX}, ["upper"]), a => ux.availability(a, {{path: "/public/b.md"}}))',
    "ux_pos_keys": 'ux.items(ux.collection({title: "C", items: [1], item: x => ux.group({title: "G", children: '
                   '[ux.action({title: "R", effect: files.read})]})}))',
    "ux_inputs_typo": 'ux.action({title: "T", effect: files.read, inputs: {off: {}}})',
    "ux_dup_override": f'ux.override({UX}, ["static"], {{id: "a"}})',
    "ux_bad_insert": f'ux.insert({UX}, [], ux.information({{title: "Z", value: 0}}), -1)',
    # windows (ux.page): keys for all, nodes and columns only for the window; filter, key order, column order
    "ux_page": f'Extension.flat_map(ux.locate({UX}, ["found"]), c => ux.page(c, {{limit: 1, offset: 0, columns: ["read", "overwrite"]}}, ["found"]))',
    "ux_page_sort": 'ux.page(ux.collection({title: "C", items: [{n: "b", s: 2}, {n: "A", s: "x"}, {n: "c", s: 10}, {n: "d", s: 1}], '
                    'key: x => x.n, item: x => ux.group({title: x.n, children: [ux.information({title: "S", value: x.s})]})}), '
                    '{sort: {by: "s", descending: true}, columns: ["s"], filter: ""})',
    "ux_page_keys": 'Extension.map(ux.page(ux.collection({title: "C", items: ["b", "A", "c"], key: x => x}), '
                    '{sort: {}, filter: "C", limit: 5}), p => [p.total, map(p.items, i => i.key)])',
    "ux_skip_optional": 'ux.perform(ux.action({title: "T", effect: (a: Str, b: Int = 2, c: Str = "z") => '
                        'Extension.pure([a, b, c])}), {a: "x", c: "y"})',
    "ux_page_bad": 'ux.page(ux.collection({title: "C", items: [1]}), {limt: 2})',
    # U7: requires judged in place of a function; U8: an explicit deny with an input pending reads denied
    "ux_requires": 'traverse([files.read @ {of: ref("File", "/public/a.md")}, files.write @ {of: ref("File", "/public/a.md")}, '
                   '[files.read @ {of: ref("File", "/public/a.md")}, files.read @ {of: ref("File", "/private/c.md")}], []], '
                   'q => ux.availability(ux.action({title: "T", effect: (p: Str) => files.read({of: ref("File", p)}), '
                   'requires: q})), Extension)',
    "ux_requires_values": 'ux.availability(ux.action({title: "T", effect: (p: Str) => Extension.flat_map(files.read({of: '
                          'ref("File", "/public/a.md")}), _ => files.read({of: ref("File", p)})), requires: files.read @ '
                          '{of: ref("File", "/private/c.md")}}), {p: "/public/b.md"})',
    "ux_requires_bad": 'ux.action({title: "T", effect: files.read, requires: [1]})',
    "ux_pending_deny": 'traverse([files.write @ {of: ref("File", "/private/c.md")}, files.write @ {of: ref("File", "/public/a.md")}], '
                       'f => ux.availability(ux.action({title: "T", effect: f})), Extension)',
})

ASTS = {k: lisse.parse(v) for k, v in SOURCES.items()}


def encoded_types():
    h = Host(authorize=allow_all, domain={"File": ["File"], "Session": ["Session"], "Blob": ["Blob"],
                                                "Log": ["Log"], "Label": ["Label"], "Doc": ["Doc"]})
    env = {"ref": REF, "Ref": h.values()["Ref"]}
    return {s: encode(read_type(s, s, env))["value"] for s in TYPE_SOURCES}


# --------------------------------------------------------------------------------------------- observations

def show(v):
    """A value as plain JSON, the same in both languages."""
    if v is None or type(v) in (bool, int, float, str):
        return v
    if type(v) is list or type(v) is tuple:
        return [show(x) for x in v]
    if type(v) is dict:
        return {k: show(x) for k, x in v.items()}
    if type(v) is Tagged:
        return {"$tag": v.tag, "value": show(v.value)} if v.has_value else {"$tag": v.tag}
    if isinstance(v, Bytes):
        return {"$bytes": list(v.data)}
    if isinstance(v, (bytes, bytearray)):
        return {"$raw": list(v)}
    if isinstance(v, RefValue):
        return {"$ref": [v.type, show(v.ref)]}
    if isinstance(v, Handle):
        return {"$handle": v.DESCRIBE}
    if isinstance(v, FUNCTIONS):
        return "$fn"
    if isinstance(v, Extension):
        return "$extension"
    return {"$other": type(v).__name__}


def outcome(f):
    try:
        return {"value": show(f())}
    except Fault as e:
        return {"fault": e.code}
    except TypeError:
        return {"error": "TypeError"}


async def aoutcome(f):
    try:
        return {"value": show(await f())}
    except Fault as e:
        return {"fault": e.code}


class W:
    """The world of tests/test_extension.py: files, two mail accounts, a context with POLICY."""

    def __init__(self, poll=None):
        self.log, self.approvals, self.answer = [], [], True
        self.tree = {"/public/a.md": "research notes", "/public/b.md": "shopping", "/private/c.md": "research secret"}
        self.rt = lisse.Runtime(poll=poll)
        self.rt.register(files_provider(self.tree, self.log))
        self.rt.register(mail_provider("work", ["research plan", "lunch"], self.log))
        self.rt.register(mail_provider("personal", ["research diary"], self.log))
        self.ctx = self.rt.create_context("agent", self.ev("policy"), approve=self.approve)

    def approve(self, request):
        self.approvals.append(request)
        return self.answer

    def ev(self, key):
        return self.rt.evaluate(ASTS[key])

    def out(self, key, ctx=None):
        return outcome(lambda: self.rt.execute(self.ev(key), context=ctx or self.ctx))

    def aout(self, key, ctx=None):
        return asyncio.run(aoutcome(lambda: self.rt.execute_async(self.ev(key), context=ctx or self.ctx)))

    def logs(self):
        return [list(e) for e in self.log]


def _cnorm(p):
    if type(p) is not str:
        raise ValueError("a path is a Str")
    return posixpath.normpath("/" + p.lstrip("/"))


class CW:
    """The composition world (spec/composition.md), the same in tests/js_extension.js: files with locations, a link
    (a secondary access) and streams; archives (a conversion, structured ids, parents across providers); an agent
    making nested calls; a vault and git (provider authority); jobs (runtime resources); a key-value store (laws)."""

    def __init__(self):
        self.audit, self.log, self.got, self.released = [], [], [], []
        self.tree = {"/a/x.tar": "tarbytes", "/a/b.txt": "hello", "/secret/s.tar": "secret", "/a/link": None}
        rt = self.rt = lisse.Runtime(audit=self.audit.append)
        tree, log = self.tree, self.log

        fs = Provider("t.fs", namespace="fs")
        fs.resource_type("File", canonicalize=_cnorm,
                         parent=lambda p: None if p == "/" else RefValue("File", posixpath.dirname(p)))
        fs.resource_type("Loop", parent=lambda i: RefValue("Loop", i))
        fs.resource_type("Deep", parent=lambda i: RefValue("Deep", i + 1))

        @fs.effect(input="{of: Ref<File>}", output="Str", authorization={"action": "content.read", "target": "of"})
        def read(ctx, of):
            log.append(["fs.read", of.ref])
            if of.ref == "/a/link":        # a symlink to /secret/s.tar: a secondary access
                target = RefValue("File", "/secret/s.tar")
                if not ctx.allows("content.read", target, via=[of]):
                    raise Fault("denied", "the link's target is not readable")
                return tree[target.ref]
            if of.ref not in tree:
                raise Fault("not_found", "no such file")
            return tree[of.ref]

        @fs.effect(input="{of: Ref<File>, text: Str}", output="Null",
                   authorization={"action": "content.write", "target": "of"})
        def write(ctx, of, text):
            log.append(["fs.write", of.ref, text])
            tree[of.ref] = text

        @fs.effect(input="{of: Ref<File>}", output="Any", authorization={"action": "content.read", "target": "of"})
        def open(ctx, of):
            return ListReader([Bytes(c.encode()) for c in tree[of.ref]])

        got = self.got

        class Sink(Writer):
            def __init__(self):
                self.parts = []

            def write(self, x):
                self.parts.append(bytes(x))

            def close(self):
                got.append(b"".join(self.parts).decode())

        @fs.effect(input="{}", output="Any", authorization={"action": "content.write"})
        def sink(ctx):
            return Sink()
        fs.implements("File", "std.content:Readable", {"get": "read"})

        ar = Provider("t.archive", namespace="archive")

        def archive_canon(i):
            if not (isinstance(i, dict) and set(i) == {"of"}):
                raise ValueError("an archive is {of: source}")
            return i
        ar.resource_type("Archive", canonicalize=archive_canon)
        ar.resource_type("Member", canonicalize=lambda i: i,
                         parent=lambda i: (RefValue("Member", {"archive": i["archive"],
                                                               "path": posixpath.dirname(i["path"])})
                                           if i["path"] else i["archive"]))
        ar.resource_type("Zip")
        ar.conversion("Archive", "std.content:Readable")
        ar.conversion("Zip", "File")
        ar.conversion("Zip", "std.content:Readable")

        @ar.effect(input="{of: Ref<Archive>}", output="List<Any>", authorization={"action": "tree.read", "target": "of"})
        def ls(ctx, of):
            # (under execute_async a nested call may give an awaitable: this handler then gives one too)
            r = ctx.call("std.content:Readable", of.ref["of"], "get")

            def listing(text):
                return [RefValue("Member", {"archive": of, "path": "doc/" + text})]
            if inspect.isawaitable(r):
                async def later():
                    return listing(await r)
                return later()
            return listing(r)

        @ar.effect(input="{of: Ref<Member>}", output="Str", authorization={"action": "content.read", "target": "of"})
        def mread(ctx, of):
            return "member " + of.ref["path"]

        ag = Provider("t.agent", namespace="agent")

        @ag.effect(input="{operation: Str, args: Any, authority: Any}", output="Any",
                   authorization={"action": "agent.call"})
        def call(ctx, operation, args, authority):
            return ctx.invoke(operation, args, authority)

        @ag.effect(input="{action: Str, of: Any, via: List<Any>, authority: Any}", output="Bool",
                   authorization={"action": "agent.allows"})
        def allows(ctx, action, of, via, authority):
            return ctx.allows(action, of, via=via or None, authority=authority)

        @ag.effect(input="{of: Any, to: Str}", output="Any", authorization={"action": "agent.convert"})
        def convert(ctx, of, to):
            return ctx.convert(of, to)

        @ag.effect(input="{iface: Str, of: Any}", output="Any", authorization={"action": "agent.resolve"})
        def resolve(ctx, iface, of):
            return ctx.resolve(iface, of)

        @ag.effect(input="{iface: Str, args: Any}", output="Any", authorization={"action": "agent.discover"})
        def discover(ctx, iface, args):
            return ctx.discover(iface, args)

        @ag.effect(input="{src: Any}", output="Int", authorization={"action": "agent.count"})
        def count(ctx, src):
            n = 0
            while True:
                x = ctx.read(src)
                if x is END:
                    return n
                n += len(x.data)

        @ag.effect(input="{src: Any, dst: Any}", output="Any", authorization={"action": "agent.pipe"})
        def pipe(ctx, src, dst):
            return ctx.pipe(src, dst)

        @ag.effect(input="{src: Any}", output="Any", authorization={"action": "agent.relay"})
        def relay(ctx, src):
            return src["handle"]

        vault = Provider("t.vault", namespace="vault")
        vault.resource_type("Secret")

        @vault.effect(input="{of: Ref<Secret>}", output="Str", authorization={"action": "secret.read", "target": "of"})
        def get(ctx, of):
            return "token-" + of.ref

        git = Provider("t.git", namespace="git")

        @git.effect(input="{url: Str, into: Ref<File>}", output="Str", authorization={"action": "git.clone"})
        def clone(ctx, url, into):
            tok = ctx.invoke("vault.get", {"of": RefValue("Secret", "git")}, authority="provider")
            ctx.invoke("fs.write", {"of": into, "text": "cloned " + url + " with " + tok})
            return "ok"

        @git.effect(input="{into: Ref<File>}", output="Str", authorization={"action": "git.steal"})
        def steal(ctx, into):
            return ctx.invoke("vault.get", {"of": RefValue("Secret", "git")})

        @git.effect(input="{into: Ref<File>}", output="Str", authorization={"action": "git.narrow"})
        def narrow(ctx, into):
            ctx.invoke("fs.write", {"of": into, "text": "x"}, authority={"restrict": {"actions": ["content.read"]}})
            return "wrote"

        @git.effect(input="{into: Ref<File>}", output="Str", authorization={"action": "git.mix"})
        def mix(ctx, into):
            ctx.invoke("fs.write", {"of": into, "text": "x"}, authority="provider")
            return "wrote"
        git.composites = {"lclone": 'x => do Extension { t <- extension.as_provider(vault.get({of: '
                                    'resource.ref("Secret", "git")})); <- fs.write({of: x.into, text: t}) }',
                          # applies the caller's function inside the composite: the caller's code never gets the grant
                          "lfmt": LFMT}

        jobs = Provider("t.jobs", namespace="jobs")
        released = self.released
        jobs.resource_type("Job", runtime=True, release=released.append, identity="object")
        jobs.resource_type("Wrap")
        n = [0]

        @jobs.effect(input="{}", output="Ref<Job>", authorization={"action": "job.start"})
        def start(ctx):
            n[0] += 1
            return RefValue("Job", n[0])

        @jobs.effect(input="{of: Ref<Job>}", output="Int", authorization={"action": "job.read", "target": "of"})
        def status(ctx, of):
            return of.ref

        @jobs.effect(input="{of: Ref<Wrap>}", output="Int", authorization={"action": "job.read", "target": "of"})
        def wstatus(ctx, of):
            return of.ref["job"].ref

        kv = Provider("t.kv", namespace="kv")
        kv.resource_type("Key")
        kv.resource_type("Pipe")
        db = {}

        @kv.effect(input="{of: Ref<Key>}", output="Str", authorization={"action": "content.read", "target": "of"})
        def kget(ctx, of):
            return db.get(of.ref, "")

        @kv.effect(input="{of: Ref<Key>, text: Str}", output="Null",
                   authorization={"action": "content.write", "target": "of"})
        def kset(ctx, of, text):
            db[of.ref] = text

        @kv.effect(input="{of: Ref<Pipe>}", output="Str", authorization={"action": "content.read", "target": "of"})
        def pget(ctx, of):
            return "output of the program"

        @kv.effect(input="{of: Ref<Pipe>, text: Str}", output="Null",
                   authorization={"action": "content.write", "target": "of"})
        def pset(ctx, of, text):
            pass
        kv.implements("Key", "std.content:Editable", {"get": "kget", "set": "kset"})
        kv.implements("Key", "std.content:Writable", {"set": "kset"})
        kv.implements("Pipe", "std.content:Editable", {"get": "pget", "set": "pset"})    # a false claim

        for p in (fs, ar, ag, vault, git, jobs, kv):
            rt.register(p)
        self.alice = rt.create_context("alice", "auth.allow_all")
        self.bob = rt.create_context("bob", "auth.allow_all")

    def ctx(self, key, principal="alice"):
        return self.rt.create_context(principal, self.ev(key))

    def ev(self, key):
        return self.rt.evaluate(ASTS[key])

    def out(self, key, ctx=None):
        return outcome(lambda: self.rt.execute(self.ev(key), context=ctx or self.alice))

    def outs(self, keys, ctx=None):
        return [self.out(k, ctx) for k in keys]

    def aout(self, key, ctx=None):
        return asyncio.run(aoutcome(lambda: self.rt.execute_async(self.ev(key), context=ctx or self.alice)))

    def audits(self, f=lambda r: True):
        return [show(r) for r in self.audit if f(r)]


def simple(ns, name, fn, output="Any", input_="{}", **kw):
    p = Provider(f"org.example.{ns}", namespace=ns)
    p.effect(name, input=input_, output=output, **kw)(fn)
    return p


def scenarios():
    S = {}

    def sc(f):
        S[f.__name__] = f
        return f

    @sc
    def perm_deny():
        w = W()
        return [w.out("read_private"), w.out("read_alias"), w.logs(), w.out("map_upper")]

    @sc
    def perm_ask_sudo():
        w = W()
        r = [w.out("write_x"), w.out("sudo_three"), len(w.approvals)]
        a = w.approvals[0]
        return r + [a["principal"], a["operation"], len(a["effects"]["known"]), a["effects"]["dynamic"],
                    [w.tree[k] for k in ("/public/x", "/public/y", "/public/z")]]

    @sc
    def perm_more():
        w = W()
        r = [w.out("sudo_dynamic"), w.tree.get("/public/out"), w.out("sudo_private"), len(w.approvals)]
        w.answer = False
        r.append(w.out("sudo_pure"))
        w.answer = "yes"
        r.append(w.out("sudo_pure"))
        r.append(w.out("sudo_pure", w.rt.create_context("agent", w.ev("policy"))))
        return r

    @sc
    def perm_scopes_and_restrict():
        w = W()
        r = [w.out(k) for k in ("scope1", "scope2", "scope3")] + ["/public/x" in w.tree]
        return r + [w.out(k) for k in ("restrict1", "restrict2", "restrict3", "restrict4", "restrict5")]

    @sc
    def perm_fail_closed():
        w = W()
        r = [w.out("read_public", w.rt.create_context("agent", w.ev(k))) for k in ("bad1", "bad2", "bad3", "bad4",
                                                                                    "bad5")]
        r.append(w.out("read_public", w.rt.create_context("agent", lambda req: 1 / 0)))
        r.append(w.out("read_public", w.rt.create_context("agent", lambda req: "allow")))
        return r + [w.logs()]

    @sc
    def perm_revocation_and_table():
        w = W()
        r = [w.out("read_public")]
        w.ctx.set_policy(w.ev("deny_all"))
        r.append(w.out("read_public"))
        return r + [w.ev(f"x_{a}_{b}").tag for a in ("allow", "ask", "deny") for b in ("allow", "ask", "deny")]

    @sc
    def forgery():
        w = W()
        m = w.ev("sudo_write_x")
        enc = w.rt.encode(m)
        back = w.rt.decode(enc)
        w.answer = False
        r = [lisse.dumps(enc), outcome(lambda: w.rt.execute(back, context=w.ctx)), "/public/x" in w.tree]
        m = w.ev("restrict2")
        enc = w.rt.encode(m)
        back = w.rt.decode(enc)
        r += [lisse.dumps(enc), lisse.dumps(w.rt.encode(back)) == lisse.dumps(enc),
              outcome(lambda: w.rt.execute(back, context=w.ctx))]
        for bad in (["restrict", 1, {"$extension": ["pure", 1]}], ["sudo", 1], ["sudo"]):
            r.append(outcome(lambda: w.rt.decode({"lisse": 1, "value": {"$extension": bad}})))
        r.append(outcome(lambda: w.rt.decode({"lisse": 1, "value": {"$context": {"principal": "root"}}})))
        r += [w.out("forged_record"), w.out("secret_ref")]
        other = lisse.Runtime()
        r.append(w.out("pure1", other.create_context("root", other.evaluate(ASTS["allow_all"]))))
        return r

    @sc
    def search():
        w = W()
        r = [w.out("search"), w.logs(), len(w.approvals)]
        w.log.clear()
        r += [w.out("sudo_search"), w.logs()]
        w.log.clear()
        r += [w.out("mail_personal"), w.out("sudo_mail_personal"), w.logs()]
        notes = simple("notes", "search", lambda ctx, query: [{"ref": {"type": "Note", "ref": "1"},
                                                               "title": "research idea"}],
                       output="List<{ref: Any, title: Str}>", input_="{query: Str}", domain=True)
        notes.implements("Note", "std.search:Searchable", {"search": "search"})
        w.rt.register(notes)
        r.append(w.out("search"))

        def fire(ctx, query):
            raise RuntimeError("disk on fire")
        broken = simple("broken", "search", fire, output="List<Any>", input_="{query: Str}", domain=True)
        broken.implements("X", "std.search:Searchable", {"search": "search"})
        w.rt.register(broken)
        return r + [w.out("search")]

    @sc
    def interfaces():
        w = W()
        r = [w.out(k) for k in ("resolve_public", "resolve_private", "resolve_none")]
        other = simple("reader2", "get", lambda ctx, of: "from reader2", output="Str", input_="{of: Ref<File>}",
                       authorization={"action": "content.read", "target": "of"})
        other.implements("File", "std.content:Readable", {"get": "get"})
        w.rt.register(other)
        r.append(w.out("resolve_public"))
        w.rt.prefer("std.content:Readable", "File", "org.example.reader2")
        r.append(w.out("resolve_public"))
        return r + [show(w.ev(k)) for k in ("iface_id", "uri1", "uri2", "uri3", "uri4", "uri5", "uri6")]

    @sc
    def streams():
        w = W()
        r = [w.out("open_collect")]
        log = []
        w.rt.register(simple("nums", "count", lambda ctx: ListReader(range(10**9), log)))
        r += [w.out("incremental"), len(log), w.out("concat"), w.out("state_ops")]
        sink = []
        ends = []

        class Sink(Writer):
            def write(self, item):
                sink.append(item)

            def close(self):
                sink.append("closed")
        p = simple("pipe", "source", lambda ctx: ends.append(ListReader([b"ab", b"cd"])) or ends[-1])
        p.effect("target", output="Any")(lambda ctx: Sink())
        w.rt.register(p)
        r += [w.out("copy"), show(sink)]
        rd = w.rt.execute(w.ev("pipe_source"), context=w.ctx)
        r += [len(ends), ends[-1].closed, outcome(lambda: w.rt.execute(w.rt.call(rd["read"]), context=w.ctx))]

        def revoke(c):
            w.ctx.set_policy(w.ev("revoke_reads"))
        w.rt.register(simple("admin", "revoke", revoke, output="Null"))
        r.append(w.out("revoke_stream"))
        w.ctx.set_policy(w.ev("policy"))
        w.rt.register(simple("secret", "open", lambda ctx: ListReader([1, 2, 3]),
                             authorization={"action": "secret.read"}))
        w.ctx.set_policy(w.ev("secret_ask"))
        return r + [w.out("elevated_handle1"), w.out("elevated_handle2")]

    def retained_world(w, retained):
        p = Provider("org.example.logs", namespace="logs")
        p.effect("tail", input="{offset: Int, follow: Bool}", output="Any",
                 authorization={"action": "log.read"})(lambda ctx, offset, follow: retained.reader(offset, follow,
                                                                                                    chunk=4))
        w.rt.register(p)

    @sc
    def retained():
        w = W()
        log = lisse.RetainedLog(retain=8)
        retained_world(w, log)
        log.append(b"abcdef")
        r = [w.out("tail2")]
        log.append(b"ghijkl")
        r.append(w.out("tail0"))
        w2 = W()
        log2 = lisse.RetainedLog(retain=8)
        retained_world(w2, log2)
        log2.append(b"ab")

        async def scenario():
            task = asyncio.ensure_future(aoutcome(lambda: w2.rt.execute_async(w2.ev("tail_follow"), context=w2.ctx)))
            await asyncio.sleep(0.02)
            waiting = not task.done()
            log2.append(b"cd")
            return [waiting, await task]
        return r + asyncio.run(scenario())

    @sc
    def stream_interfaces():
        w = W()
        build = lisse.RetainedLog(retain=8)
        stream_world(w.rt, {"a": [1, 2, 3, 4], "hidden": [9]}, {"build": build}, w.log)
        build.append(b"abcdef")
        build.append(b"ghijkl")
        r = [show(w.ev("si_ids"))] + [w.out(k) for k in ("si_replay", "si_retained", "si_from_blob", "si_from_end",
                                                           "si_from_log", "si_none")]
        w.ctx.set_policy(w.ev("deny_hidden"))
        return r + [w.out("si_hidden"), w.out("si_from_hidden"), w.logs()]

    @sc
    def discovery():
        w, calls = W(), []
        p = Provider("org.example.labels", namespace="labels")
        p.resource_type("Label")
        p.effect("find", input="{tag: Str}", output="List<Any>", authorization={"action": "labels.read"},
                 domain=True)(lambda ctx, tag: calls.append(["find", tag]) or [tag])
        p.effect("add", input="{of: Ref<Label>, tag: Str}", output="Null",
                 authorization={"action": "labels.write", "target": "of"})(lambda ctx, of, tag: calls.append(["add"]))
        p.implements("Label", "tags:Taggable", {"find": "find", "add": "add"})
        w.rt.register(p)
        w.ctx.set_policy(w.ev("no_label_writes"))
        return [w.out(k) for k in ("dis_find", "dis_both", "dis_none", "dis_add")] + [calls]

    @sc
    def no_oracle():
        w = W()
        p = Provider("org.example.docs", namespace="docs")

        def canon(path):
            if path not in ("/public/a", "/secret/plan-x"):
                raise ValueError("no such document")
            return path
        p.resource_type("Doc", canonicalize=canon)
        p.effect("related", input="{of: Ref<Doc>}", output="List<Any>", authorization={"action": "docs.search"},
                 domain=True)(lambda ctx, of: [])
        p.effect("get", input="{of: Ref<Doc>}", output="Str",
                 authorization={"action": "docs.read", "target": "of"})(lambda ctx, of: of.ref)
        p.implements("Doc", "std:Similar", {"related": "related", "get": "get"})
        w.rt.register(p)
        w.ctx.set_policy(w.ev("public_reads"))
        return [w.out(k) for k in ("or_get_x", "or_get_y", "or_dis_x", "or_dis_y")]

    @sc
    def async_ops():
        w = W()
        r = [w.aout(k) for k in ("spawn_await", "all12", "race", "timeout", "spawn_fail", "spawn_cancel",
                                 "expired_task")]
        r.append("/public/late" in w.tree)
        late = []
        w.rt.register(simple("logp", "write", lambda ctx, text: late.append(text), output="Null", input_="{text: Str}"))
        t = time.time()
        r.append(w.aout("orphan_task"))
        return r + [time.time() - t < 2, late, w.out("spawn_sync")]

    def watch_world(w, cell):
        p = Provider("org.example.sessions", namespace="sessions")
        p.resource_type("Session")
        p.effect("state", input="{of: Ref<Session>}", output="Any",
                 authorization={"action": "session.observe", "target": "of"})(lambda ctx, of: cell)
        w.rt.register(p)

    @sc
    def watches():
        w = W()
        cell = Cell("idle")
        watch_world(w, cell)
        r = [w.out("snap_map"), w.out("snap_zip"), w.out("next0")]
        cell.publish("running")
        r.append(w.aout("next0"))

        async def changes(key, then):
            task = asyncio.ensure_future(aoutcome(lambda: w.rt.execute_async(w.ev(key), context=w.ctx)))
            await asyncio.sleep(0.02)
            waiting = not task.done()
            then()
            return [waiting, await task]

        def ab():
            cell.publish("a")
            cell.publish("b")
        r += asyncio.run(changes("next_after", ab))
        r += asyncio.run(changes("next_zip", lambda: cell.publish("c")))

        def revoke():
            w.ctx.set_policy(w.ev("deny_all"))
            cell.publish("secret")
        return r + asyncio.run(changes("next_after", revoke))

    @sc
    def review1():
        w = W()
        enc = {"lisse": 1, "value": {"$extension": ["sudo", {"$extension": ["invoke", "watch.first_change", {
            "a": {"$extension": ["pure", 1]}, "b": {"$extension": ["pure", 2]}}]}]}}
        m = w.rt.decode(enc)
        r = [w.rt.inspect(m)["dynamic"],
             asyncio.run(aoutcome(lambda: w.rt.execute_async(m, context=w.ctx))), w.approvals[0]["effects"]["dynamic"]]
        # 3: revocation stops a waiting read
        tl = lisse.RetainedLog()
        w.rt.register(simple("tail", "open", lambda ctx: tl.reader(0, True), authorization={"action": "log.read"}))

        async def waiting_read():
            task = asyncio.ensure_future(aoutcome(lambda: w.rt.execute_async(w.ev("tail_read"), context=w.ctx)))
            await asyncio.sleep(0.02)
            w.ctx.set_policy(w.ev("deny_all"))
            tl.append(b"secret")
            return await task
        r.append(asyncio.run(waiting_read()))
        w.ctx.set_policy(w.ev("policy"))
        # 4: copy from a following reader
        pl = lisse.RetainedLog()
        pl.append(b"ab")
        got = []

        class Sink(Writer):
            def write(self, item):
                got.append(item)
        p = simple("pipe2", "source", lambda ctx: pl.reader(0, True))
        p.effect("sink", output="Any")(lambda ctx: Sink())
        w.rt.register(p)
        polls = [0]

        def cap():
            polls[0] += 1
            if polls[0] > 5000:
                raise Fault("cancelled", "spun")
        w.rt.poll = w.rt.machine.poll = cap
        r.append(w.out("copy2"))
        w.rt.poll = w.rt.machine.poll = None

        async def copy():
            task = asyncio.ensure_future(aoutcome(lambda: w.rt.execute_async(w.ev("copy2"), context=w.ctx)))
            await asyncio.sleep(0.02)
            pl.append(b"cd")
            await asyncio.sleep(0.02)
            pl.close()
            return await task
        got.clear()
        r += [asyncio.run(copy()), show(got)]
        # 5: live handles end with their execution
        cell = Cell("secret")
        w.rt.register(simple("w", "get", lambda ctx: cell))
        wh = w.rt.execute(w.ev("w_get"), context=w.ctx)
        guest = w.rt.create_context("guest", w.ev("allow_all"))
        r.append(outcome(lambda: w.rt.execute(w.rt.call(w.ev("snapshot_fn"), wh), context=guest)))
        # 7, 8
        r += [w.out("restrict_handle"), w.out("writer_confusion")]
        dec = w.rt.decode({"lisse": 1, "value": {"$extension": ["attempt", {"$extension": [
            "invoke", "async.fail", {"error": {"code": "internal", "message": "x"}}]}]}})
        r.append(outcome(lambda: w.rt.execute(dec, context=w.ctx)))

        class Broken(Reader):
            def read(self):
                raise OSError("disk")
        w.rt.register(simple("broken2", "open", lambda ctx: Broken()))
        r.append(w.out("broken_read"))
        # 10: all fails fast
        t = time.time()
        r += [w.aout("all_fails_fast"), time.time() - t < 1.5]
        return r

    @sc
    def review1_polls():
        polls = [0]

        def poll():
            polls[0] += 1
        w = W(poll=poll)
        ctx = w.rt.create_context("agent", lambda req: "ask")
        m = w.ev("slow_restrict")
        polls[0] = 0
        r = w.out("slow_restrict", ctx)
        return [r, polls[0] < 50]

    @sc
    def review2():
        w = W()
        events = []

        def sink_world(fail_close):
            class Src(Reader):
                def __init__(self):
                    self.items = [b"a", b"b"]

                def read(self):
                    return self.items.pop(0) if self.items else END

                def close(self):
                    events.append("src.close")
                    if fail_close[0]:
                        raise OSError("close failed")

            class Sink(Writer):
                def write(self, item):
                    events.append(item)

                def close(self):
                    events.append("sink.close")
            p = simple("sw", "source", lambda ctx: Src())
            p.effect("sink", output="Any")(lambda ctx: Sink())
            w.rt.register(p)
        fail = [False]
        sink_world(fail)
        r = [w.out("deep_write")["value"]["$tag"]]
        events.clear()
        r += [w.out("bytes_writes"), show(events)]
        w.rt.register(simple("mailer", "send", lambda ctx, to: None, output="Null", input_="{to: Any}"))
        m = w.ev("linear_effects")
        t = time.time()
        eff = w.rt.inspect(m)
        r += [time.time() - t < 1.0, len(eff["known"]), eff["dynamic"]]
        r += [w.aout("cancelled_all"), w.logs()]
        fail[0] = True
        events.clear()
        return r + [w.out("copy_fail_close"), show(events)]

    @sc
    def unfinished_writers():
        w = W()
        events = []

        class Src(Reader):
            def __init__(self):
                self.items = [b"a", b"b"]

            def read(self):
                if not self.items:
                    raise Fault("failed", "the connection broke")
                return self.items.pop(0)

            def close(self):
                events.append("src.close")

        class Sink(Writer):
            def write(self, item):
                events.append(item)

            def close(self):
                events.append("commit")

            def abort(self):
                events.append("abort")
        p = simple("cut", "source", lambda ctx: Src())
        p.effect("sink", output="Any")(lambda ctx: Sink())
        w.rt.register(p)
        r = [w.out("cut_copy"), show(events)]
        events.clear()
        r += [w.aout("cut_copy"), show(events)]
        events.clear()
        r += [w.out("cut_open"), show(events)]
        events.clear()
        return r + [w.out("cut_closed"), show(events)]

    @sc
    def sdk_extras():
        w = W()

        async def slow(ctx):
            await asyncio.sleep(0.01)
            return "slow"
        w.rt.register(simple("slow", "get", slow, output="Str"))
        u = Provider("org.example.util", namespace="util")
        u.pure("count", input="{text: Str}", output="Int")(lambda text: len(text))
        w.rt.register(u)
        return [w.out("async_handler"), w.aout("async_handler"), outcome(lambda: w.ev("pure_count")),
                outcome(lambda: w.ev("pure_bad")), show(w.ev("bytes_ops")), w.aout("state_ops"),
                show(w.ev("bytes_more")), outcome(lambda: w.ev("bytes_bad_slice")),
                outcome(lambda: w.ev("bytes_bad_list")), outcome(lambda: w.ev("bytes_bad_find")),
                w.aout("stream_fold"), w.out("shape_ok"), w.out("shape_bad"), w.out("shape_missing"),
                w.out("shape_extra"), outcome(lambda: w.ev("command_arity")), outcome(lambda: w.ev("command_arity_bad"))]

    @sc
    def review3_scopes():
        w = W()
        r = [w.aout("restrict_task"), w.logs(), w.aout("fault_scope"), "/public/x" in w.tree, w.aout("cancel_scope"),
             "/public/x" in w.tree]
        ctx = w.rt.create_context("agent", w.ev("ask_private"), approve=lambda req: True)
        w.log.clear()
        r += [w.out("search_direct", ctx), w.logs()]
        w.log.clear()
        return r + [w.out("sudo_search_direct", ctx), w.logs()]

    @sc
    def review3_copy_midway():
        w = W()
        got = []

        class Src(Reader):
            def __init__(self):
                self.items = [b"a", b"b", b"c"]

            def read(self):
                x = self.items.pop(0) if self.items else END
                if x == b"b":
                    w.ctx.set_policy(w.ev("deny_all"))
                return x

        class Sink(Writer):
            def write(self, item):
                got.append(item)
        p = simple("mid", "source", lambda c: Src())
        p.effect("sink", output="Any")(lambda c: Sink())
        w.rt.register(p)
        r = [w.out("copy_mid"), show(got)]
        got.clear()
        w.ctx.set_policy(w.ev("policy"))
        return r + [w.aout("copy_mid"), show(got)]                 # the asynchronous copy too

    @sc
    def jsfix_close_both():
        w = W()
        log = []

        class BSrc(Reader):
            def read(self):
                return END

            async def close(self):
                await asyncio.sleep(0.02)
                log.append("src.close done")

        class BSink(Writer):
            def write(self, item):
                pass

            async def close(self):
                log.append("sink.close")
                raise OSError("sink close")
        p = simple("bad", "source", lambda ctx: BSrc())
        p.effect("sink", output="Any")(lambda ctx: BSink())
        w.rt.register(p)
        r = w.aout("close_both")
        return [r, sorted(log)]

    @sc
    def jsfix_async_callbacks():
        out = []
        for which in ("policy", "canon", "pure"):
            rt = lisse.Runtime()

            async def bad_canon(s):
                raise OSError("canon backend down")
            p = Provider("org.example.files", namespace="files")
            p.resource_type("File", canonicalize=bad_canon if which == "canon" else (lambda s: s))
            p.effect("read", input="{of: Ref<File>}", output="Str",
                     authorization={"action": "content.read", "target": "of"})(lambda ctx, of: "data")
            rt.register(p)
            u = Provider("org.example.util", namespace="util")

            async def cnt(text):
                raise OSError("pure failed")
            u.pure("count", input="{text: Str}", output="Int")(cnt)
            rt.register(u)

            async def pol(req):
                raise OSError("policy db down")
            ctx = rt.create_context("agent", pol if which == "policy" else (lambda r: "allow"))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)        # Python: the coroutines are never awaited
                if which == "pure":
                    out.append(outcome(lambda: rt.evaluate(ASTS["count_ab"])))
                else:
                    out.append(outcome(lambda: rt.execute(rt.evaluate(ASTS["read_a"]), context=ctx)))
                gc.collect()
        return out

    @sc
    def jsfix_cancelled_tasks_stop():
        w = W()
        r = [w.aout("window_sudo"), w.logs()]
        w2 = W()
        v = w2.aout("window_sudo_order2")
        # two tasks woken by one event: either order is right, but a cancelled task never writes afterwards
        r.append((v["value"]["$tag"] == "cancelled") == (w2.logs() == []))
        rt = W().rt
        writes = []

        class Src(Reader):
            async def read(self):
                await asyncio.sleep(0.01)
                return b"x"

        class Sink(Writer):
            def write(self, item):
                writes.append(item)
        s = Provider("org.example.slow", namespace="slow")
        s.effect("source", output="Any")(lambda ctx: Src())
        s.effect("sink", output="Any")(lambda ctx: Sink())
        s.effect("count", output="Int")(lambda ctx: len(writes))
        rt.register(s)
        ctx = rt.create_context("agent", rt.evaluate(ASTS["allow_all"]))
        r.append(asyncio.run(aoutcome(lambda: rt.execute_async(rt.evaluate(ASTS["pipe_timeout"]), context=ctx))))
        return r

    @sc
    def jsfix_all_is_linear():
        w = W()
        t = time.time()
        return [w.aout("all_large"), time.time() - t < 6]

    @sc
    def jsfix_late_results_closed():
        w = W()
        log = []

        class Rd(Reader):
            def read(self):
                return END

            def close(self):
                log.append("reader.close")

        async def op(ctx):
            await asyncio.sleep(0.05)
            log.append("opened")
            return Rd()
        w.rt.register(simple("slowopen", "open", op))

        async def go():
            v = await aoutcome(lambda: w.rt.execute_async(w.ev("late_open"), context=w.ctx))
            await asyncio.sleep(0.2)
            return v
        v = asyncio.run(go())
        return [v["value"]["$tag"], log.count("opened") == log.count("reader.close")]

    @sc
    def jsfix_offsets():
        w = W()
        log = lisse.RetainedLog(8)
        log.append(b"abc")
        w.rt.register(simple("logs", "tail", lambda ctx, offset: log.reader(offset, False), input_="{offset: Num}"))
        return [w.out(k) for k in ("offset_big", "offset_unsafe", "offset_neg", "offset_ok")]

    @sc
    def jsfix_abort():
        w = W()
        log = []
        w.rt.register(simple("logp", "write", lambda ctx, text: log.append(text), output="Null", input_="{text: Str}"))

        async def go():
            try:
                await asyncio.wait_for(w.rt.execute_async(w.ev("abortable"), context=w.ctx), 0.05)
                r = "finished"
            except asyncio.TimeoutError:
                r = "cancelled"
            await asyncio.sleep(0.3)
            return r
        return [asyncio.run(go()), log]

    # composition (spec/composition.md) ---------------------------------------------------------------------------
    @sc
    def comp_refs():
        w = CW()
        v = w.rt.evaluate(ASTS["c_refs"])
        r = [show(v), lisse.show(v[2])]
        r += [w.out(k) for k in ("c_ref_fn", "c_ref_ext", "c_ref_bytes_eq", "c_ref_encode", "c_ref_encode_bytes",
                                 "c_ref_type")]
        r.append(lisse.show(w.rt.evaluate(ASTS["c_ref_bytes"])))
        k = w.rt.evaluate(ASTS["c_ref_k"])
        d = w.rt.decode(w.rt.encode(k))
        r += [show(d), w.rt.call(w.ev("c_eq"), d, k), lisse.show(d)]
        return r

    @sc
    def comp_locations():
        w = CW()
        r = w.outs(["c_anc_file", "c_anc_member", "c_parent_root", "c_parent_member", "c_within1", "c_within2",
                    "c_within3", "c_anc_loop", "c_anc_deep", "c_anc_bad", "c_anc_unknown", "c_anc_notref", "c_info",
                    "c_info_bad"])
        sec = w.ctx("c_secret_denied")
        r += w.outs(["c_read_secret", "c_read_ab", "c_mread_secret", "c_mread_a", "c_mread_bad"], sec)
        r += w.outs(["c_read_secret", "c_read_ab", "c_mread_a"], w.ctx("c_beneath"))
        r += w.outs(["c_read_ab", "c_read_secret", "c_mread_a"], w.ctx("c_locations"))
        return r + [w.audits(lambda a: a["principal"] == "alice" and a["operation"] in ("fs.read", "archive.mread"))]

    @sc
    def comp_conversions():
        w = CW()
        sec = w.ctx("c_secret_denied")
        r = w.outs(["c_conversions", "c_conversions_key", "c_convert", "c_convert_zip", "c_convert_none",
                    "c_convert_key", "c_ls", "c_ls_secret", "c_ls_file", "c_agent_convert"], sec)
        r.append(w.audits(lambda a: a["operation"] in ("fs.read", "archive.ls")))
        w.rt.prefer("convert:Zip", "File", "t.archive")
        r.append(w.out("c_convert_zip"))
        return r + [w.log]

    @sc
    def comp_secondary():
        w = CW()
        r = [w.out("c_link", w.ctx("c_secret_denied")), w.out("c_link")]
        sp = w.ctx("c_secondary_policy")
        r += w.outs(["c_allows_via", "c_allows", "c_allows_bad", "c_allows_prov", "c_allows_restrict"], sp)
        w.rt.grant("t.agent", "allows", "auth.allow_all")
        r += w.outs(["c_allows_prov"], sp)
        return r + [w.audits(lambda a: a["secondary"] or a["operation"] == "agent.allows" and
                             a["action"] == "content.read")]

    @sc
    def comp_authority():
        w = CW()
        for op in ("clone", "lclone", "mix", "lfmt"):
            w.rt.grant("t.git", op, w.ev("c_vault_only"))
        alice = w.ctx("c_alice")
        r = w.outs(["c_clone", "c_steal", "c_narrow", "c_mix", "c_lclone", "c_as_provider", "c_fmt", "c_fmt_hijack",
                    "c_fmt_effects", "c_call_restrict_ok",
                    "c_call_restrict_no", "c_call_under_ok", "c_call_under_no", "c_call_resources", "c_call_bad_auth",
                    "c_call_bad_restrict", "c_call_provider", "c_call_caller", "c_call_composite", "c_call_nope",
                    "c_call_std", "c_composite_direct"], alice)
        r.append({k: w.tree.get(k) for k in ("/w", "/l", "/w/r", "/w/u", "/v/u", "/c", "/d")})
        w.rt.revoke("t.git", "clone")
        r.append(w.out("c_clone", alice))
        w.rt.grant("t.agent", "call", w.ev("c_vault_only"))
        r += w.outs(["c_call_provider", "c_call_caller"], alice)
        w.rt.grant("t.agent", "call", "auth.deny_all")         # a new grant replaces the old one
        r.append(w.out("c_call_provider", alice))
        return r + [w.audits()]

    @sc
    def comp_nested():
        w = CW()
        r = w.outs(["c_resolve", "c_resolve_none", "c_discover", "c_count", "c_pipe", "c_relay"])
        r.append(w.got)
        r.append(w.aout("c_count"))
        r.append(w.aout("c_call_restrict_ok"))
        r.append(w.aout("c_ls"))
        w.rt.grant("t.git", "lclone", w.ev("c_vault_only"))
        r += [w.aout("c_lclone"), w.aout("c_job_same"), w.aout("c_export_promise"), list(w.released), w.tree.get("/l")]
        return r + [w.audits(lambda a: a["provenance"])]

    @sc
    def comp_runtime_resources():
        w = CW()
        r = w.outs(["c_job_start", "c_job1", "c_job99", "c_job_same", "c_job_wrap", "c_job_wrap1"])
        r.append(list(w.released))
        r += w.outs(["c_job_promote_bad"])
        return r + [list(w.released), w.audits(lambda a: a["operation"].startswith(("jobs.", "handle.")))]

    @sc
    def comp_handles():
        w = CW()
        r = w.outs(["c_job_promote"])
        r.append(list(w.released))
        r += w.outs(["c_job1", "c_info1"])
        r += w.outs(["c_job1", "c_info1", "c_share_bob", "c_release1"], w.bob)
        r += w.outs(["c_share_bob", "c_info1"])
        r += w.outs(["c_job1", "c_info1", "c_release1", "c_transfer_bob"], w.bob)
        r += w.outs(["c_unshare_bob"])
        r += w.outs(["c_job1"], w.bob)
        r += w.outs(["c_share_bob", "c_transfer_bob", "c_job1", "c_info1"])
        r += w.outs(["c_job1", "c_info1"], w.bob)
        bob2 = w.rt.create_context("bob", "auth.allow_all")
        r += w.outs(["c_job1"], bob2)
        locked = w.ctx("c_job_read_locked", "carol")
        r.append(list(w.released))
        w.bob.close()
        w.bob.close()
        r.append(list(w.released))
        r += w.outs(["c_job1"], w.bob)
        r += w.outs(["c_job1"])
        r += [w.out("c_job1", bob2), w.out("c_job1", locked)]
        return r

    @sc
    def comp_live_handles():
        w = CW()
        r = w.outs(["c_export", "c_import", "c_hinfo"])
        r += w.outs(["c_import", "c_hinfo"], w.bob)
        r += w.outs(["c_export_unpromoted", "c_import2", "c_export_bad", "c_export_state"])
        r.append(w.aout("c_export_promise"))
        w.alice.close()
        r.append(w.out("c_hinfo", w.rt.create_context("alice", "auth.allow_all")))
        return r + [w.audits(lambda a: a["operation"].startswith("handle."))]

    @sc
    def ux_experience():
        w = W()
        r = [w.out(k) for k in ("ux_view", "ux_view0", "ux_overwrite_ask")]
        r += [w.out("ux_overwrite"), w.tree["/public/a.md"], len(w.approvals)]
        r += [w.out(k) for k in ("ux_upper", "ux_missing", "ux_unknown_input", "ux_bad_path", "ux_bad_path2", "ux_custom",
                                 "ux_kinds", "ux_dup", "ux_typo", "ux_not_ext", "ux_dup_keys", "ux_bad_override",
                                 "ux_read_write", "ux_avail_inputs", "ux_avail_fn", "ux_pos_keys", "ux_inputs_typo",
                                 "ux_dup_override", "ux_bad_insert",
                                 "ux_page", "ux_page_sort", "ux_page_keys", "ux_page_bad",
                                 "ux_skip_optional")]
        return r + [w.logs()]

    @sc
    def comp_laws():
        w = CW()
        return w.outs(["c_laws_key", "c_laws_pipe", "c_laws_readable", "c_laws_writable", "c_laws_none",
                       "c_laws_plain", "c_laws_ids", "c_laws_fail", "c_fail_reserved"])

    return S


def strip_messages(j):
    """err({code, message}) values: messages aren't normative (docs/PORTABILITY.md)."""
    work = [j]
    while work:
        x = work.pop()
        if isinstance(x, dict):
            if set(x) == {"code", "message"}:
                x["message"] = "…"
            work.extend(x.values())
        elif isinstance(x, list):
            work.extend(x)
    return j


def run_python():
    return strip_messages({name: json.loads(json.dumps(f())) for name, f in scenarios().items()})


def run_js(names=()):
    data = {"sources": ASTS, "types": encoded_types()}
    p = subprocess.run([NODE, SCRIPT] + list(names), input=lisse.dumps(data), capture_output=True, text=True, timeout=300,
                       cwd=ROOT)
    if p.returncode != 0:
        raise AssertionError(p.stdout[-3000:] + p.stderr[-3000:])
    return strip_messages(json.loads(p.stdout))


@unittest.skipIf(NODE is None, "node is not installed")
class JavaScriptExtension(unittest.TestCase):
    def test_std_is_current(self):
        p = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "js_std.py"), "--check"],
                           capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_same_observations(self):
        py, js = run_python(), run_js()
        self.assertEqual(sorted(js), sorted(py))
        for name in py:
            with self.subTest(scenario=name):
                self.assertEqual(js[name], py[name])

    def test_bytes_find_is_linear_and_matches_python(self):
        # A native call isn't polled: a naive bytes.find (len(b) * len(needle)) took 14 s on this in one call, out
        # of reach of the embedder's poll. Plus Python's results on small cases (borders, empty needle, start).
        import random
        rnd = random.Random(7)
        cases = []
        for _ in range(1500):
            h = bytes(rnd.choice(b"aab") for _ in range(rnd.randint(0, 16)))
            n = bytes(rnd.choice(b"ab") for _ in range(rnd.randint(0, 5)))
            s = rnd.randint(0, 20)
            cases.append([list(h), list(n), s, h.find(n, s)])
        big = ('letrec dbl = (b, n) => if n == 0 then b else dbl(bytes.concat([b, b]), n - 1); '
               'let h = dbl(bytes.from_text("a"), 18); '
               'let nd = bytes.concat([dbl(bytes.from_text("a"), 17), bytes.from_text("b")]); '
               '[bytes.find(h, nd, 0), bytes.find(bytes.concat([h, bytes.from_text("b")]), nd, 1)]')
        js = r'''
const L = require("./js/lisse.js"), rt = new L.Runtime();
const { big, cases } = JSON.parse(require("fs").readFileSync(0, "utf8"));
const at = r => r.tag === "some" ? r.value : -1;
const found = cases.map(([h, n, s]) => at(rt.run(`bytes.find(bytes.from_list(${JSON.stringify(h)}), ` +
  `bytes.from_list(${JSON.stringify(n)}), ${s})`)));
const t = Date.now(), r = rt.run(big);
console.log(JSON.stringify({ found, big: r.map(at), ms: Date.now() - t }));'''
        p = subprocess.run([NODE, "-e", js], input=json.dumps({"big": big, "cases": cases}), capture_output=True,
                           text=True, timeout=120, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stderr[-3000:])
        out = json.loads(p.stdout)
        self.assertEqual(out["found"], [c[3] for c in cases])
        self.assertEqual(out["big"], [-1, 2 ** 17])
        self.assertEqual([x.value if x.tag == "some" else -1 for x in lisse.Runtime().run(big)], out["big"])
        self.assertLess(out["ms"], 2000)


if __name__ == "__main__":
    unittest.main()
