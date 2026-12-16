"""std.meta:TagIndex for any container type, published as a Lisse composite operation (spec/extension.md §10) over
the module `tagging`: the store's entries under the container (tagging.stored_under). Its provider has no code of its
own: it only says, per resource type, that the type's containers are tag indexes.

    from tagindex import publisher
    rt.register(publisher(["Note", "chats:Chat"]))      # in-process (lisse.Provider): composites need one today

The implementation also maps `includes_store` (the same composite): tagging.tagged reads it as "this index is the
store", so it doesn't read the store a second time (an interface carries operations only, no properties).
A process provider can't declare composites yet (the core work in progress, ROUND2.md): when it can, the metastore
process should declare these itself.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

import lisse                                                                  # noqa: E402

SOURCE = "a => tagging.stored_under(a.of)"


def publisher(types, id="org.lisse.tagindex", namespace="tagindex"):
    p = lisse.Provider(id, namespace=namespace)
    p.composites = {"tagged": SOURCE}
    for t in types:
        p.implements(t, "std.meta:TagIndex", {"tagged": "tagged", "includes_store": "tagged"})
    return p
