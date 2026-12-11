# coreutils findings

## The matrix

<!-- matrix:start -->
| consumer | archive:Member | env:Env | env:Var | fs:File | git:Commit | git:Entry | http:Address | http:Url | proc:Exec | proc:Output | proc:Process | proc:Processes |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| cat | free | n/a | free | free | n/a | free | n/a | free | free | free | n/a | n/a |
| head | free | n/a | free | free | n/a | free | n/a | free | free | free | n/a | n/a |
| tail | free | n/a | free | free | n/a | free | n/a | free | free | free | n/a | n/a |
| wc | free | n/a | free | free | n/a | free | n/a | free | free | free | n/a | n/a |
| grep | free | n/a | free | free | n/a | free | n/a | free | free | free | n/a | n/a |
| hash | free | n/a | free | free | n/a | free | n/a | free | free | free | n/a | n/a |
| cp from | free | n/a | free | free | n/a | free | n/a | free | free | free | n/a | n/a |
| cp to | free | n/a | free | free | n/a | n/a | n/a | free | free | n/a | n/a | n/a |
| diff | free | n/a | free | free | n/a | free | n/a | free | free | free | n/a | n/a |
| stat | free | free | free | free | free | free | n/a | free | free | free | free | free |
| ls | free | free | n/a | free | free | free | n/a | n/a | free | n/a | free | free |
| tree | free | free | n/a | free | free | free | n/a | n/a | free | n/a | free | free |
| find | free | free | n/a | free | free | free | n/a | n/a | free | n/a | free | free |
| du | free | free | free | free | free | free | n/a | free | free | free | free | free |
| rm | n/a | n/a | free | free | n/a | n/a | n/a | n/a | free | n/a | n/a | n/a |
| stop | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | free | n/a | free | n/a |
| search | n/a | n/a | free | free | free | n/a | n/a | n/a | n/a | n/a | free | n/a |

Totals: free 116, n/a 88.

Across providers (one call, resources of several providers):

| scenario | result | note |
|---|---|---|
| cp git file -> fs file, then diff them | free |  |
| cp http -> fs file | free |  |
| cp fs file -> http (PUT) | free |  |
| diff tar member vs fs file | free |  |
| diff zip member (deflate) vs http | free |  |
| diff exec stdout vs env var | free | printenv's trailing newline vs the bare value: same text, one line each |
| cp env var -> git entry (git is read-only: refused cleanly) | free | a clean no_implementation |
| tree of a fs dir, into its archives | glue | via: a mount table (names Member and its id syntax): fs's File is Listable as a directory, and one type has one Listable, so an archive file can't also list as a folder by itself |
| find across a commit's tree | free |  |
| grep_tree over a commit | free |  |
| search everything | free | types: Commit, Entry, Var |
| an archive served over http: stage it, then any consumer | glue | archive's staging convention (a Writable `@NAME!` member): cp + cat are generic, the staging name is not |
| an archive served over http: in Lisse, through archive.decode_open | glue | names archive's own operation; the archive crosses as one Bytes |
| tail of a growing exec output (Seekable + Stat) | free |  |
<!-- matrix:end -->
