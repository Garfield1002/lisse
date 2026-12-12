// The demo behind the site's tour, in JavaScript: the same two apps and clients as examples/tour/demo.py. The
// playground (site/repl.html) runs programs against it; the site's tests check both give the same answers.
//
//   const { runtime } = require("./examples/tour/demo.js");
//   const [rt, clients] = runtime(require("./js/lisse.bundle.js"));
"use strict";
(function (root) {
  function notesApp(L, notes) {
    const app = new L.Provider("org.example.notes", { namespace: "notes" });
    app.resource_type("Note");
    const ref = id => new L.RefValue("Note", id);
    const visible = ctx => Object.keys(notes).filter(i => ctx.allows("read", ref(i)));
    app.effect("search", { input: "{query: Str}", output: "List<Ref<Note>>", authorization: { action: "read" }, domain: true },
      (ctx, a) => {
        const q = a.get("query").toLowerCase();
        return visible(ctx).filter(i => (notes[i].title + " " + notes[i].text).toLowerCase().includes(q)).map(ref);
      });
    app.effect("title", { input: "{of: Ref<Note>}", output: "Str", authorization: { action: "read", target: "of" } },
      (ctx, a) => item(L, notes, a.get("of")).title);
    app.effect("tag", { input: "{of: Ref<Note>, tag: Str}", output: "Null", authorization: { action: "tag", target: "of" } },
      (ctx, a) => { item(L, notes, a.get("of")).tags.add(a.get("tag")); return null; });
    app.effect("find", { input: "{tag: Str}", output: "List<Ref<Note>>", authorization: { action: "read" }, domain: true },
      (ctx, a) => visible(ctx).filter(i => notes[i].tags.has(a.get("tag"))).map(ref));
    app.effect("delete", { input: "{of: Ref<Note>}", output: "Null", authorization: { action: "delete", target: "of" } },
      (ctx, a) => { item(L, notes, a.get("of")); delete notes[a.get("of").ref]; return null; });
    app.implements("Note", "tags:Taggable", { find: "find", add: "tag" });
    return app;
  }

  function bookmarksApp(L, links) {
    const app = new L.Provider("org.example.bookmarks", { namespace: "bookmarks" });
    app.resource_type("Link");
    const ref = id => new L.RefValue("Link", id);
    app.effect("tagged", { input: "{tag: Str}", output: "List<Ref<Link>>", authorization: { action: "read" }, domain: true },
      (ctx, a) => Object.keys(links).filter(i => links[i].tags.has(a.get("tag")) && ctx.allows("read", ref(i))).map(ref));
    app.effect("label", { input: "{of: Ref<Link>, tag: Str}", output: "Null", authorization: { action: "tag", target: "of" } },
      (ctx, a) => { item(L, links, a.get("of")).tags.add(a.get("tag")); return null; });
    app.implements("Link", "tags:Taggable", { find: "tagged", add: "label" });
    return app;
  }

  function item(L, table, of) {
    if (!Object.prototype.hasOwnProperty.call(table, of.ref)) throw new L.Fault("not_found", `no ${of.type} ${of.ref}`);
    return table[of.ref];
  }

  const POLICIES = {
    alice: "auth.allow_all",
    reader: 'r => if r.action == "read" then auth.allow else auth.deny',
    private: 'r => if r.resources == [ref("Note", "offsite")] then auth.deny else auth.allow',
    notes_only: 'r => if r.provider == "org.example.notes" then auth.allow else auth.deny',
    careful: 'r => if r.action == "read" then auth.allow else auth.ask',
  };

  // options: as for new L.Runtime(null, options): {poll, modules, audit}
  function runtime(L, approve = () => true, options = {}) {
    const notes = {
      q3: { title: "Q3 budget", text: "Budget: 40k, travel included.", tags: new Set(["finance"]) },
      offsite: { title: "Team offsite", text: "Venue in May; budget to confirm.", tags: new Set() },
      pizza: { title: "Pizza dough", text: "Flour, water, salt, yeast.", tags: new Set(["recipes"]) },
    };
    const links = {
      sheet: { title: "Budget spreadsheet", tags: new Set(["finance"]) },
      pasta: { title: "Fresh pasta", tags: new Set(["recipes"]) },
    };
    const rt = new L.Runtime(null, options);
    rt.register(notesApp(L, notes));
    rt.register(bookmarksApp(L, links));
    const clients = {};
    for (const [name, policy] of Object.entries(POLICIES)) clients[name] = rt.create_context(name, policy, approve);
    return [rt, clients];
  }

  const api = { runtime, POLICIES };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.LisseDemo = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
