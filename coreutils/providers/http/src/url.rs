//! The `Url` resource type: one canonical text per URL, decided without the network (spec/extension.md §5: a
//! canonicalizer runs before any policy, so it must be pure and cheap). Anything that two parsers (WHATWG, curl,
//! getaddrinfo, the server) could read differently is refused, never guessed.

use std::net::{Ipv4Addr, Ipv6Addr};

pub const URL_MAX: usize = 8192;

#[derive(Clone, Debug, PartialEq)]
pub enum Host {
    Name(String),
    V4(Ipv4Addr),
    V6(Ipv6Addr),
}

#[derive(Clone, Debug, PartialEq)]
pub struct Url {
    pub scheme: &'static str,
    pub host: Host,
    pub port: u16,
    /// path and query, as sent on the request line ("/a/b?q")
    pub target: String,
}

impl Url {
    pub fn default_port(&self) -> u16 {
        if self.scheme == "https" { 443 } else { 80 }
    }
    /// The host as written in a URL (an IPv6 address in brackets).
    pub fn host_text(&self) -> String {
        match &self.host {
            Host::Name(n) => n.clone(),
            Host::V4(a) => a.to_string(),
            Host::V6(a) => format!("[{a}]"),
        }
    }
    /// host[:port], the port only when it isn't the scheme's default (also the Host header).
    pub fn authority(&self) -> String {
        if self.port == self.default_port() {
            self.host_text()
        } else {
            format!("{}:{}", self.host_text(), self.port)
        }
    }
    pub fn text(&self) -> String {
        format!("{}://{}{}", self.scheme, self.authority(), self.target)
    }
    pub fn path(&self) -> &str {
        self.target.split('?').next().unwrap_or("/")
    }
    /// The last path segment, decoded (what `ls` would show); the host for "/".
    /// The last path segment, decoded: unless decoding it would give a control character or something that isn't
    /// UTF-8 (a server's redirect chooses it), then as it is in the URL (encoded: printable).
    pub fn name(&self) -> String {
        let shown = |seg: &str| {
            let d = decode(seg);
            if d.chars().any(|c| c.is_control() || c == '\u{fffd}') { seg.to_string() } else { d }
        };
        let last = self.path().rsplit('/').next().unwrap_or("");
        if last.is_empty() {
            let trimmed = self.path().trim_end_matches('/');
            match trimmed.rsplit('/').next() {
                Some(s) if !s.is_empty() => shown(s),
                _ => self.host_text(),
            }
        } else {
            shown(last)
        }
    }
}

fn decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' && i + 3 <= b.len() && b[i + 1].is_ascii_hexdigit() && b[i + 2].is_ascii_hexdigit() {
            let hex = |c: u8| (c as char).to_digit(16).unwrap() as u8;
            out.push(hex(b[i + 1]) * 16 + hex(b[i + 2]));
            i += 3;
            continue;
        }
        out.push(b[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn unreserved(c: u8) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, b'-' | b'.' | b'_' | b'~')
}

/// Characters kept as they are in a path (RFC 3986 pchar minus `%`, plus `/`).
fn path_char(c: u8) -> bool {
    unreserved(c) || matches!(c, b'!' | b'$' | b'&' | b'\'' | b'(' | b')' | b'*' | b'+' | b',' | b';' | b'=' | b':'
                               | b'@' | b'/')
}

/// Percent-encoding the one way: %XX of an unreserved character decoded, every other %XX upper-cased, any other
/// byte outside `keep` encoded. A `%` that starts no %XX is refused (servers disagree on it).
fn normal(text: &str, keep: fn(u8) -> bool) -> Result<String, String> {
    let b = text.as_bytes();
    let mut out = String::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        let c = b[i];
        if c == b'%' {
            let hx = b.get(i + 1..i + 3).filter(|h| h.iter().all(|x| x.is_ascii_hexdigit()));
            let hx = hx.ok_or("a % that starts no %XX escape (write %25)")?;
            let v = u8::from_str_radix(std::str::from_utf8(hx).unwrap(), 16).unwrap();
            if unreserved(v) {
                out.push(v as char);
            } else {
                out.push_str(&format!("%{:02X}", v));
            }
            i += 3;
        } else if keep(c) {
            out.push(c as char);
            i += 1;
        } else {
            out.push_str(&format!("%{:02X}", c));
            i += 1;
        }
    }
    Ok(out)
}

/// RFC 3986 remove_dot_segments, after empty segments are collapsed (a server that reads `//` as `/` must not see
/// `/pub//../private` as `/private` while the policy saw `/pub/private`).
fn dot_free(path: &str) -> String {
    let segs: Vec<&str> = path.split('/').skip(1).filter(|s| !s.is_empty()).collect();
    let trailing = path.ends_with('/') || path.ends_with("/.") || path.ends_with("/..");
    let mut out: Vec<&str> = vec![];
    for s in &segs {
        match *s {
            "." => {}
            ".." => {
                out.pop();
            }
            s => out.push(s),
        }
    }
    let mut p = String::from("/");
    p.push_str(&out.join("/"));
    if trailing && !out.is_empty() {
        p.push('/');
    }
    p
}

/// A dotted-quad IPv4 address in its one decimal form: no leading zeros, no fewer than four parts.
fn strict_v4(h: &str) -> Option<Ipv4Addr> {
    let parts: Vec<&str> = h.split('.').collect();
    if parts.len() != 4 {
        return None;
    }
    let mut o = [0u8; 4];
    for (i, p) in parts.iter().enumerate() {
        if p.is_empty() || p.len() > 3 || !p.bytes().all(|c| c.is_ascii_digit()) || (p.len() > 1 && p.starts_with('0')) {
            return None;
        }
        o[i] = p.parse::<u16>().ok().filter(|v| *v < 256)? as u8;
    }
    Some(Ipv4Addr::from(o))
}

/// Whether a name could be read as an IPv4 address by some parser (WHATWG's "ends in a number", inet_aton's
/// 127.1, 0x7f.1, 017700000001, 2130706433): such a host is either a strict dotted quad or refused.
fn numeric_looking(h: &str) -> bool {
    let last = h.rsplit('.').next().unwrap_or("");
    !last.is_empty()
        && (last.bytes().all(|c| c.is_ascii_digit())
            || ((last.starts_with("0x") || last.starts_with("0X")) && last[2..].bytes().all(|c| c.is_ascii_hexdigit())))
}

fn label_ok(l: &str) -> bool {
    !l.is_empty() && l.len() <= 63 && !l.starts_with('-') && !l.ends_with('-')
        && l.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-' || c == b'_')
}

/// The canonical form of a URL, or why there is none.
pub fn canon(text: &str) -> Result<Url, String> {
    if text.len() > URL_MAX {
        return Err(format!("over {URL_MAX} bytes"));
    }
    if text.bytes().any(|c| c <= 0x20 || c == 0x7f) {
        return Err("a space or a control character (encode it)".into());
    }
    if text.contains('\\') {
        return Err("a backslash (some parsers read it as /)".into());
    }
    let (scheme, rest) = text.split_once("://").ok_or("it needs http:// or https:// first")?;
    let scheme: &'static str = match scheme.to_ascii_lowercase().as_str() {
        "http" => "http",
        "https" => "https",
        s => return Err(format!("{s}: only http and https")),
    };
    let end = rest.find(|c| c == '/' || c == '?' || c == '#').unwrap_or(rest.len());
    let (auth, rest) = rest.split_at(end);
    if auth.contains('@') {
        return Err("a user or password in the URL".into());
    }
    if !auth.is_ascii() {
        return Err("a non-ASCII host (IDNA mapping isn't done: give its xn-- form)".into());
    }
    // host and port
    let (host_s, port_s) = if let Some(r) = auth.strip_prefix('[') {
        let (h, after) = r.split_once(']').ok_or("an unclosed [")?;
        let port = match after {
            "" => None,
            p => Some(p.strip_prefix(':').ok_or("junk after ]")?),
        };
        if h.contains('%') {
            return Err("an IPv6 zone (%...)".into());
        }
        let a: Ipv6Addr = h.parse().map_err(|_| format!("[{h}] isn't an IPv6 address"))?;
        (Host::V6(a), port)
    } else {
        let (h, port) = match auth.split_once(':') {
            Some((h, p)) => (h, Some(p)),
            None => (auth, None),
        };
        let h = h.to_ascii_lowercase();
        if h.is_empty() {
            return Err("no host".into());
        }
        if h.ends_with('.') {
            return Err("a host ending in a dot (write it without)".into());
        }
        if let Some(a) = strict_v4(&h) {
            (Host::V4(a), port)
        } else if numeric_looking(&h) {
            return Err(format!("{h} could be read as an IPv4 address: write it as a dotted quad (1.2.3.4)"));
        } else if h.len() > 253 || !h.split('.').all(label_ok) {
            return Err(format!("{h:?} isn't a valid host name"));
        } else {
            (Host::Name(h), port)
        }
    };
    let default = if scheme == "https" { 443 } else { 80 };
    let port = match port_s {
        None => default,
        Some(p) => {
            if p.is_empty() || p.len() > 5 || !p.bytes().all(|c| c.is_ascii_digit()) {
                return Err("its port isn't a number from 1 to 65535".into());
            }
            match p.parse::<u32>() {
                Ok(n) if (1..=65535).contains(&n) => n as u16,
                _ => return Err("its port isn't a number from 1 to 65535".into()),
            }
        }
    };
    // path and query (the fragment is never sent: dropped)
    let rest = rest.split('#').next().unwrap_or("");
    let (path, query) = match rest.split_once('?') {
        Some((p, q)) => (p, q),
        None => (rest, ""),
    };
    let path = normal(if path.is_empty() { "/" } else { path }, path_char)?;
    for seg in path.split('/') {
        let up = seg.to_ascii_uppercase();
        if up.contains("%2F") || up.contains("%5C") || up.contains("%00") {
            return Err("an encoded /, \\ or NUL (%2F, %5C, %00) in the path: servers read it differently".into());
        }
        // `..;x` is `..` to Tomcat-style servers
        let read = seg.split(';').next().unwrap_or("");
        if seg != read && (read == "." || read == "..") {
            return Err(format!("a path segment {seg:?} is read as {read:?} by some servers"));
        }
    }
    let path = dot_free(&path);
    let query = normal(query, |c| path_char(c) || c == b'?')?;
    let target = if query.is_empty() { path } else { format!("{path}?{query}") };
    Ok(Url { scheme, host: host_s, port, target })
}

/// The URL a Location header names, relative to `base` (RFC 3986 §5.2, for the forms servers send).
pub fn join(base: &Url, loc: &str) -> Result<Url, String> {
    if loc.contains("://") && loc.find("://") < loc.find(|c| c == '/' || c == '?') {
        return canon(loc);
    }
    if let Some(r) = loc.strip_prefix("//") {
        return canon(&format!("{}://{}", base.scheme, r));
    }
    let origin = format!("{}://{}", base.scheme, base.authority());
    if loc.starts_with('/') {
        return canon(&format!("{origin}{loc}"));
    }
    if loc.starts_with('?') {
        return canon(&format!("{origin}{}{loc}", base.path()));
    }
    if loc.is_empty() {
        return Ok(base.clone());
    }
    let p = base.path();
    let dir = p.rfind('/').map(|i| &p[..i + 1]).unwrap_or("/"); // ('/' is one byte: a char boundary)
    canon(&format!("{origin}{dir}{loc}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn c(s: &str) -> String {
        canon(s).map(|u| u.text()).unwrap_or_else(|e| format!("ERR {e}"))
    }

    #[test]
    fn canonical_forms() {
        assert_eq!(c("HTTP://Example.COM:80/a/./b/../c?x=1#frag"), "http://example.com/a/c?x=1");
        assert_eq!(c("https://example.com:443"), "https://example.com/");
        assert_eq!(c("https://example.com:8443/"), "https://example.com:8443/");
        assert_eq!(c("http://h/%7euser/%2e%2e/x"), "http://h/x");
        assert_eq!(c("http://h/a%2fb"), "ERR an encoded /, \\ or NUL (%2F, %5C, %00) in the path: servers read it differently");
        assert_eq!(c("http://h/pub//../private"), "http://h/private");
        assert_eq!(c("http://h/a b"), "ERR a space or a control character (encode it)");
        assert_eq!(c("http://h/é"), "http://h/%C3%A9");
        assert_eq!(c("http://h/%c3%a9"), "http://h/%C3%A9");
        assert_eq!(c("http://[::FFFF:127.0.0.1]:8080/"), "http://[::ffff:127.0.0.1]:8080/");
        assert_eq!(c("http://h?"), "http://h/");
        assert!(c("http://127.1/").starts_with("ERR"));
        assert!(c("http://2130706433/").starts_with("ERR"));
        assert!(c("http://0x7f.0.0.1/").starts_with("ERR"));
        assert!(c("http://010.0.0.1/").starts_with("ERR"));
        assert!(c("http://u:p@h/").starts_with("ERR"));
        assert!(c("http://h:0/").starts_with("ERR"));
        assert!(c("http://h:/").starts_with("ERR"));
        assert!(c("http://h./").starts_with("ERR"));
        assert!(c("ftp://h/").starts_with("ERR"));
        assert!(c("http://h/%zz").starts_with("ERR"));
        assert!(c("http://h/..;/x").starts_with("ERR"));
        assert!(c("http://bücher.de/").starts_with("ERR"));
        assert!(c("http://h\\@evil/").starts_with("ERR"));
        assert_eq!(c("http://1.2.3.4.example/"), "http://1.2.3.4.example/");
    }

    #[test]
    fn joins() {
        let b = canon("http://h:81/a/b?q").unwrap();
        assert_eq!(join(&b, "/x").unwrap().text(), "http://h:81/x");
        assert_eq!(join(&b, "c").unwrap().text(), "http://h:81/a/c");
        assert_eq!(join(&b, "../c").unwrap().text(), "http://h:81/c");
        assert_eq!(join(&b, "?z").unwrap().text(), "http://h:81/a/b?z");
        assert_eq!(join(&b, "//other/y").unwrap().text(), "http://other/y");
        assert_eq!(join(&b, "https://o/").unwrap().text(), "https://o/");
    }
}
