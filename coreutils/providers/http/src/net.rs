//! The `Address` resource type: where a connection actually goes, `CLASS/IP:PORT` (CLASS: public, loopback,
//! private, linklocal). A URL's host is a name; what it reaches is known only after a lookup, which a canonicalizer
//! may not do (spec/extension.md §5). So the provider authorizes the address it is about to connect to, after the
//! lookup and before the connection, with a callback (`ctx.allows`), and connects to exactly that address (pinned).
//! When connecting, any address of this machine itself (whatever its class alone: public, private, CGNAT, ULA,
//! link-local, IPv4-mapped) is also checked as loopback: it reaches the same local services 127.0.0.1 does. Both
//! checks must allow it (`classes_connect`).

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, TcpListener, ToSocketAddrs};

pub const ADDRS_TRIED: usize = 8;

fn v4_class(a: Ipv4Addr) -> &'static str {
    let o = a.octets();
    if a.is_loopback() || o[0] == 0 {
        "loopback" // 0.0.0.0/8 connects to this machine
    } else if a.is_link_local() {
        "linklocal" // 169.254/16: cloud metadata services
    } else if a.is_private()
        || (o[0] == 100 && (64..128).contains(&o[1]))   // CGNAT
        || (o[0] == 192 && o[1] == 0 && o[2] == 0)       // IETF protocol assignments
        || (o[0] == 198 && (18..20).contains(&o[1]))     // benchmarking
        || a.is_documentation() || a.is_multicast() || a.is_broadcast() || o[0] >= 240
    {
        "private"
    } else {
        "public"
    }
}

/// The IPv4 address an IPv6 address stands for (mapped, compatible, NAT64, 6to4, Teredo), if any.
fn embedded_v4(a: Ipv6Addr) -> Option<Ipv4Addr> {
    let s = a.segments();
    let low = Ipv4Addr::from((u32::from(s[6]) << 16) | u32::from(s[7]));
    if let Some(v4) = a.to_ipv4_mapped() {
        return Some(v4);
    }
    if s[..6] == [0, 0, 0, 0, 0, 0] && !(a.is_loopback() || a.is_unspecified()) {
        return Some(low); // ::a.b.c.d (deprecated IPv4-compatible)
    }
    if s[..6] == [0x64, 0xff9b, 0, 0, 0, 0] || (s[0] == 0x64 && s[1] == 0xff9b && s[2] == 1) {
        return Some(low); // NAT64 (RFC 6052, RFC 8215)
    }
    if s[..4] == [0, 0, 0, 0] && s[4] == 0xffff && s[5] == 0 {
        return Some(low); // ::ffff:0:a.b.c.d (SIIT)
    }
    if s[0] == 0x2002 {
        return Some(Ipv4Addr::from((u32::from(s[1]) << 16) | u32::from(s[2]))); // 6to4
    }
    if s[0] == 0x2001 && s[1] == 0 {
        return Some(Ipv4Addr::from(!((u32::from(s[6]) << 16) | u32::from(s[7])))); // Teredo client
    }
    None
}

/// What an address reaches, from the address alone (pure: also what the Address canonicalizer computes).
pub fn class_of(ip: IpAddr) -> &'static str {
    match ip {
        IpAddr::V4(a) => v4_class(a),
        IpAddr::V6(a) => {
            if a.is_loopback() || a.is_unspecified() {
                "loopback"
            } else if let Some(v4) = embedded_v4(a) {
                v4_class(v4)
            } else if a.is_unicast_link_local() {
                "linklocal"
            } else if (a.segments()[0] & 0xe000) == 0x2000 && !(a.segments()[0] == 0x2001 && a.segments()[1] == 0xdb8) {
                "public" // 2000::/3 global unicast, but documentation
            } else {
                "private" // unique local, site local, multicast, everything not global
            }
        }
    }
}

/// Whether `ip` is one of this machine's own addresses (a socket can be bound to it): connecting to it reaches
/// this machine's services as loopback does. An IPv4-mapped address (::ffff:a.b.c.d) reaches its IPv4 address.
pub fn is_own(ip: IpAddr) -> bool {
    let ip = match ip {
        IpAddr::V6(a) => a.to_ipv4_mapped().map(IpAddr::V4).unwrap_or(ip),
        a => a,
    };
    TcpListener::bind(SocketAddr::new(ip, 0)).is_ok()
}

/// The classes an address is checked as when connecting: its own class, and also loopback for any address of this
/// machine itself (a public address, but also a private 10.x/192.168.x, a CGNAT 100.64.x, a unique-local fd00::/8, a
/// link-local, or the IPv4-mapped form of one): connecting to it reaches services listening on this machine only,
/// which is what a policy refusing "loopback" means to refuse. Both must be allowed, so the own-address test only
/// ever adds a check: where it is wrong (with `net.ipv4.ip_nonlocal_bind=1` or `ip_freebind` every address can be
/// bound, so every address looks like this machine's) a policy that allows loopback alone still refuses
/// 169.254.169.254 as linklocal; a policy that refuses loopback then refuses everything, which fails closed.
pub fn classes_connect(ip: IpAddr) -> Vec<&'static str> {
    match class_of(ip) {
        "loopback" => vec!["loopback"],
        c if is_own(ip) => vec![c, "loopback"],
        c => vec![c],
    }
}

pub fn addr_text(class: &str, sa: SocketAddr) -> String {
    format!("{class}/{sa}") // SocketAddr's Display: 1.2.3.4:80 or [::1]:80
}

/// The Address canonicalizer: `IP:PORT` or `CLASS/IP:PORT`, the class always recomputed from the address (pure:
/// the own-address upgrade isn't done here; it only matters to the provider's own callbacks).
pub fn canon_address(id: &str) -> Option<String> {
    let rest = match id.split_once('/') {
        Some((c, r)) if matches!(c, "public" | "loopback" | "private" | "linklocal") => r,
        Some(_) => return None,
        None => id,
    };
    let sa: SocketAddr = rest.parse().ok()?;
    if sa.port() == 0 {
        return None;
    }
    if let SocketAddr::V6(v6) = sa {
        if v6.scope_id() != 0 || v6.flowinfo() != 0 {
            return None;
        }
    }
    Some(addr_text(class_of(sa.ip()), sa))
}

/// The addresses a host resolves to (an IP host: itself, no lookup). The lookup is the system's (getaddrinfo:
/// /etc/hosts, DNS), without a timeout of its own: std can't bound it.
pub fn resolve(host: &crate::url::Host, port: u16) -> Result<Vec<SocketAddr>, String> {
    use crate::url::Host;
    let addrs: Vec<SocketAddr> = match host {
        Host::V4(a) => vec![SocketAddr::new(IpAddr::V4(*a), port)],
        Host::V6(a) => vec![SocketAddr::new(IpAddr::V6(*a), port)],
        Host::Name(n) => (n.as_str(), port).to_socket_addrs().map_err(|e| format!("{n}: {e}"))?.collect(),
    };
    let mut seen = vec![];
    for a in addrs {
        if !seen.contains(&a) {
            seen.push(a);
        }
    }
    seen.truncate(ADDRS_TRIED);
    if seen.is_empty() {
        return Err("the name has no address".into());
    }
    Ok(seen)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classes() {
        let c = |s: &str| class_of(s.parse().unwrap());
        assert_eq!(c("127.0.0.1"), "loopback");
        assert_eq!(c("0.0.0.0"), "loopback");
        assert_eq!(c("10.1.2.3"), "private");
        assert_eq!(c("169.254.169.254"), "linklocal");
        assert_eq!(c("8.8.8.8"), "public");
        assert_eq!(c("::1"), "loopback");
        assert_eq!(c("::ffff:127.0.0.1"), "loopback");
        assert_eq!(c("64:ff9b::a00:1"), "private");
        assert_eq!(c("2002:7f00:1::"), "loopback");
        assert_eq!(c("fe80::1"), "linklocal");
        assert_eq!(c("fd00::1"), "private");
        assert_eq!(c("2606:4700::1111"), "public");
        assert_eq!(canon_address("1.2.3.4:80").as_deref(), Some("public/1.2.3.4:80"));
        assert_eq!(canon_address("public/127.0.0.1:80").as_deref(), Some("loopback/127.0.0.1:80"));
        assert_eq!(canon_address("[::1]:8080").as_deref(), Some("loopback/[::1]:8080"));
        assert_eq!(canon_address("x/1.2.3.4:80"), None);
        assert_eq!(canon_address("1.2.3.4"), None);
    }
}
