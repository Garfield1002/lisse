//! A resource's bytes, as cu.lis's `open` gives them: its `cu.content:Openable` stream (read chunk by chunk through
//! the host), else its `std.content:Readable` text as one chunk. And cu.lis's `fold_lines` over them.

use crate::host::{self, cancelled, err, R};
use lisse_provider::{Ctx, HostStream, Item, Json, Ref};
use std::borrow::Cow;

pub enum Source {
    /// a host stream (an Openable's reader), read with nested `read` calls
    Host(HostStream),
    /// what is left of a value given at once (a Readable's text, an `open` that answered Bytes)
    Once(Option<Vec<u8>>),
}

/// An open resource. Dropping it before its end closes the host stream (as cu.lis's fold closes a reader it
/// stops reading).
pub struct Content<'a> {
    ctx: &'a Ctx,
    pub src: Source,
    done: bool,
}

/// What `open` of r gives: an Openable's stream, else a Readable's text (one chunk).
pub fn open<'a>(ctx: &'a Ctx, r: &Ref) -> R<Content<'a>> {
    let src = match host::resolve_opt(ctx, host::OPENABLE, r)? {
        Some(d) => {
            let v = host::invoke_bound(ctx, host::bound(&d, host::OPENABLE, "open")?, Json::Null)?;
            match host::as_stream(&v) {
                Some(h) => Source::Host(h),
                None => Source::Once(Some(item_bytes(Item::Value(v))?)),
            }
        }
        None => {
            let text = host::call(ctx, host::READABLE, "get", r, Json::Null)?;
            match text {
                Json::Str(s) => Source::Once(Some(s.into_bytes())),
                _ => return Err(err("type", "std.content:Readable's get gave something else than a Str")),
            }
        }
    };
    Ok(Content { ctx, src, done: false })
}

fn item_bytes(item: Item) -> R<Vec<u8>> {
    match item {
        Item::Bytes(b) => Ok(b),
        Item::Value(Json::Str(s)) => Ok(s.into_bytes()),
        Item::Value(v) => v.as_bytes().map_err(|_| err("type", "a byte stream gave an item that isn't Bytes")),
    }
}

impl<'a> Content<'a> {
    /// A stream (or a value) an operation gave, as content.
    pub fn of_value(ctx: &'a Ctx, v: Json) -> R<Content<'a>> {
        let src = match host::as_stream(&v) {
            Some(h) => Source::Host(h),
            None => Source::Once(Some(item_bytes(Item::Value(v))?)),
        };
        Ok(Content { ctx, src, done: false })
    }

    /// Give the source up as it is (a host stream is then the caller's to close, return or pipe).
    pub fn keep(mut self) -> Source {
        self.done = true;
        match &mut self.src {
            Source::Host(h) => Source::Host(*h),
            Source::Once(x) => Source::Once(x.take()),
        }
    }

    /// The next chunk, None at the end.
    pub fn next(&mut self) -> R<Option<Vec<u8>>> {
        if self.ctx.cancelled() {
            return Err(cancelled());
        }
        if self.done {
            return Ok(None);
        }
        let out = match &mut self.src {
            Source::Once(x) => x.take(),
            Source::Host(h) => match host::read(self.ctx, h) {
                Ok(Some(item)) => Some(item_bytes(item)?),
                Ok(None) => None,
                Err(e) => {
                    self.done = true; // a failed read: the host has dropped the stream
                    return Err(e);
                }
            },
        };
        if out.is_none() {
            self.done = true;
        }
        Ok(out)
    }

    /// Everything that is left.
    pub fn all(&mut self) -> R<Vec<u8>> {
        let mut out = vec![];
        while let Some(c) = self.next()? {
            out.extend_from_slice(&c);
        }
        Ok(out)
    }
}

impl Drop for Content<'_> {
    fn drop(&mut self) {
        if !self.done {
            if let Source::Host(h) = &self.src {
                if !self.ctx.cancelled() {
                    let _ = host::close(self.ctx, h);
                }
            }
        }
    }
}

/// Bytes as text, invalid UTF-8 shown as U+FFFD (Lisse's bytes.text_lossy).
pub fn lossy(b: &[u8]) -> Cow<'_, str> {
    String::from_utf8_lossy(b)
}

/// One line for `fold_lines`: n counts from 1; raw excludes the "\n"; eol is false only for a last line without
/// one; binary: a NUL byte has been read so far (in this line's chunk or before).
pub struct Line<'b> {
    pub n: i64,
    pub raw: &'b [u8],
    pub eol: bool,
    pub binary: bool,
}

/// cu.lis's fold_lines: f is called on each line, in order, until it returns false (stop: the rest is not read).
pub fn fold_lines(c: &mut Content, mut f: impl FnMut(&Line) -> R<bool>) -> R<()> {
    let mut buf: Vec<u8> = vec![];
    let mut n = 0i64;
    let mut binary = false;
    while let Some(chunk) = c.next()? {
        binary = binary || chunk.contains(&0);
        buf.extend_from_slice(&chunk);
        let mut pos = 0;
        while let Some(i) = buf[pos..].iter().position(|&b| b == b'\n') {
            n += 1;
            let more = f(&Line { n, raw: &buf[pos..pos + i], eol: true, binary })?;
            pos += i + 1;
            if !more {
                return Ok(());
            }
        }
        buf.drain(..pos);
    }
    if !buf.is_empty() {
        n += 1;
        f(&Line { n, raw: &buf, eol: false, binary })?;
    }
    Ok(())
}
