//! PostgreSQL v3 wire protocol: framing, the few messages the proxy builds itself, and parsers
//! for the messages it has to look inside. Everything else is relayed as opaque frames.

use std::collections::HashMap;
use std::io;

use bytes::{Buf, BufMut, Bytes, BytesMut};
use tokio::io::{AsyncRead, AsyncReadExt};

pub const PROTOCOL_V3: i32 = 196_608;
pub const SSL_REQUEST: i32 = 80_877_103;
pub const GSSENC_REQUEST: i32 = 80_877_104;
pub const CANCEL_REQUEST: i32 = 80_877_102;

/// One complete message: the whole frame (tag + length + body), so relaying never re-encodes.
#[derive(Clone, Debug)]
pub struct Msg {
    pub frame: Bytes,
}

impl Msg {
    pub fn tag(&self) -> u8 {
        self.frame[0]
    }
    pub fn body(&self) -> &[u8] {
        &self.frame[5..]
    }
    pub fn build(tag: u8, body: &[u8]) -> Msg {
        let mut b = BytesMut::with_capacity(body.len() + 5);
        b.put_u8(tag);
        b.put_i32(body.len() as i32 + 4);
        b.put_slice(body);
        Msg { frame: b.freeze() }
    }
}

pub fn invalid(msg: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, msg.into())
}

/// Cancel-safe message reader: bytes stay in `buf` if a `select!` drops the future mid-read.
pub struct FrameReader<R> {
    pub inner: R,
    buf: BytesMut,
    max: usize,
}

impl<R: AsyncRead + Unpin> FrameReader<R> {
    pub fn new(inner: R, max: usize) -> Self {
        FrameReader { inner, buf: BytesMut::with_capacity(8192), max }
    }

    /// Parse a frame out of the buffer if one is complete. Rejects lengths outside [4, max].
    pub fn try_frame(&mut self) -> io::Result<Option<Msg>> {
        parse_frame(&mut self.buf, self.max)
    }

    /// True when a complete frame is already buffered (the caller can skip flushing output).
    pub fn has_frame(&self) -> bool {
        self.buf.len() >= 5 && {
            let len = i32::from_be_bytes([self.buf[1], self.buf[2], self.buf[3], self.buf[4]]);
            len >= 4 && self.buf.len() > len as usize
        }
    }

    pub fn set_max(&mut self, max: usize) {
        self.max = max;
    }

    pub fn has_buffered(&self) -> bool {
        !self.buf.is_empty()
    }

    /// `Ok(None)` on clean EOF between messages.
    pub async fn next(&mut self) -> io::Result<Option<Msg>> {
        loop {
            if let Some(m) = self.try_frame()? {
                return Ok(Some(m));
            }
            if self.buf.capacity() - self.buf.len() < 4096 {
                self.buf.reserve(8192);
            }
            if self.inner.read_buf(&mut self.buf).await? == 0 {
                return if self.buf.is_empty() {
                    Ok(None)
                } else {
                    Err(io::Error::new(io::ErrorKind::UnexpectedEof, "connection closed mid-message"))
                };
            }
        }
    }
}

pub fn parse_frame(buf: &mut BytesMut, max: usize) -> io::Result<Option<Msg>> {
    if buf.len() < 5 {
        return Ok(None);
    }
    let len = i32::from_be_bytes([buf[1], buf[2], buf[3], buf[4]]);
    if len < 4 || len as usize - 4 > max {
        return Err(invalid(format!("message length {len} outside [4, {max}]")));
    }
    let total = len as usize + 1;
    if buf.len() < total {
        buf.reserve(total - buf.len());
        return Ok(None);
    }
    Ok(Some(Msg { frame: buf.split_to(total).freeze() }))
}

/// The untagged first message a client sends.
#[derive(Debug, PartialEq)]
pub enum Startup {
    Ssl,
    Gss,
    Cancel { pid: i32, secret: i32 },
    Params(HashMap<String, String>),
}

pub async fn read_startup<R: AsyncRead + Unpin>(r: &mut R) -> io::Result<Startup> {
    let len = r.read_i32().await?;
    if !(8..=10_000).contains(&len) {
        return Err(invalid(format!("startup packet length {len} is out of range")));
    }
    let mut body = vec![0; len as usize - 4];
    r.read_exact(&mut body).await?;
    parse_startup(&body)
}

pub fn parse_startup(body: &[u8]) -> io::Result<Startup> {
    let mut b = body;
    if b.len() < 4 {
        return Err(invalid("startup packet too short"));
    }
    let code = b.get_i32();
    match code {
        SSL_REQUEST => Ok(Startup::Ssl),
        GSSENC_REQUEST => Ok(Startup::Gss),
        CANCEL_REQUEST if b.len() == 8 => Ok(Startup::Cancel { pid: b.get_i32(), secret: b.get_i32() }),
        PROTOCOL_V3 => {
            // key\0value\0 ... \0 — the list must end with an empty key.
            let list = match b {
                [0] => &[][..],
                [.., 0, 0] => &b[..b.len() - 1],
                _ => return Err(invalid("startup parameters not terminated")),
            };
            let mut params = HashMap::new();
            let mut fields = list.split(|&c| c == 0);
            while let Some(key) = fields.next() {
                if key.is_empty() {
                    break;
                }
                let val = fields.next().ok_or_else(|| invalid("startup parameter without value"))?;
                let key = std::str::from_utf8(key).map_err(|_| invalid("startup key is not UTF-8"))?;
                let val = std::str::from_utf8(val).map_err(|_| invalid("startup value is not UTF-8"))?;
                params.insert(key.to_string(), val.to_string());
            }
            if !params.contains_key("user") {
                return Err(invalid("startup packet has no user"));
            }
            Ok(Startup::Params(params))
        }
        other => Err(invalid(format!("unsupported protocol version {other}"))),
    }
}

pub fn startup_message(params: &[(&str, &str)]) -> Bytes {
    let mut body = BytesMut::new();
    body.put_i32(PROTOCOL_V3);
    for (k, v) in params {
        body.put_slice(k.as_bytes());
        body.put_u8(0);
        body.put_slice(v.as_bytes());
        body.put_u8(0);
    }
    body.put_u8(0);
    let mut out = BytesMut::new();
    out.put_i32(body.len() as i32 + 4);
    out.put_slice(&body);
    out.freeze()
}

pub fn cancel_message(pid: i32, secret: i32) -> [u8; 16] {
    let mut out = [0u8; 16];
    out[..4].copy_from_slice(&16i32.to_be_bytes());
    out[4..8].copy_from_slice(&CANCEL_REQUEST.to_be_bytes());
    out[8..12].copy_from_slice(&pid.to_be_bytes());
    out[12..].copy_from_slice(&secret.to_be_bytes());
    out
}

// ---- messages the proxy builds ----

pub fn auth(code: i32, data: &[u8]) -> Msg {
    let mut body = Vec::with_capacity(4 + data.len());
    body.extend_from_slice(&code.to_be_bytes());
    body.extend_from_slice(data);
    Msg::build(b'R', &body)
}

pub fn parameter_status(k: &str, v: &str) -> Msg {
    let mut body = Vec::new();
    for s in [k, v] {
        body.extend_from_slice(s.as_bytes());
        body.push(0);
    }
    Msg::build(b'S', &body)
}

pub fn backend_key_data(pid: i32, secret: i32) -> Msg {
    let mut body = [0u8; 8];
    body[..4].copy_from_slice(&pid.to_be_bytes());
    body[4..].copy_from_slice(&secret.to_be_bytes());
    Msg::build(b'K', &body)
}

pub fn ready_for_query(status: u8) -> Msg {
    Msg::build(b'Z', &[status])
}

pub fn parse_complete() -> Msg {
    Msg::build(b'1', &[])
}

pub fn close_complete() -> Msg {
    Msg::build(b'3', &[])
}

/// ErrorResponse with severity, SQLSTATE, message and optional hint.
pub fn error_response(code: &str, message: &str, hint: Option<&str>) -> Msg {
    let mut body = Vec::new();
    let mut field = |t: u8, v: &str| {
        body.push(t);
        body.extend_from_slice(v.as_bytes());
        body.push(0);
    };
    field(b'S', "ERROR");
    field(b'V', "ERROR");
    field(b'C', code);
    field(b'M', message);
    if let Some(h) = hint {
        field(b'H', h);
    }
    body.push(0);
    Msg::build(b'E', &body)
}

pub fn fatal_response(code: &str, message: &str) -> Msg {
    let mut body = Vec::new();
    for (t, v) in [(b'S', "FATAL"), (b'V', "FATAL"), (b'C', code), (b'M', message)] {
        body.push(t);
        body.extend_from_slice(v.as_bytes());
        body.push(0);
    }
    body.push(0);
    Msg::build(b'E', &body)
}

/// SQLSTATE (`C` field) of an ErrorResponse body.
pub fn error_code(body: &[u8]) -> Option<&str> {
    error_field(body, b'C')
}

pub fn error_field(body: &[u8], want: u8) -> Option<&str> {
    let mut rest = body;
    while let Some((&t, tail)) = rest.split_first() {
        if t == 0 {
            return None;
        }
        let end = tail.iter().position(|&c| c == 0)?;
        if t == want {
            return std::str::from_utf8(&tail[..end]).ok();
        }
        rest = &tail[end + 1..];
    }
    None
}

// ---- parsers for client messages the proxy rewrites ----

/// Read a NUL-terminated string from the front of `b`, returning it and the remainder.
pub fn cstr(b: &[u8]) -> io::Result<(&str, &[u8])> {
    let end = b.iter().position(|&c| c == 0).ok_or_else(|| invalid("string not NUL-terminated"))?;
    let s = std::str::from_utf8(&b[..end]).map_err(|_| invalid("string is not UTF-8"))?;
    Ok((s, &b[end + 1..]))
}

pub struct Parse<'a> {
    pub name: &'a str,
    pub query: &'a str,
    /// Raw parameter-type section (int16 count + int32 OIDs), kept verbatim for re-encoding.
    pub param_types: &'a [u8],
}

pub fn parse_parse(body: &[u8]) -> io::Result<Parse<'_>> {
    let (name, rest) = cstr(body)?;
    let (query, rest) = cstr(rest)?;
    if rest.len() < 2 {
        return Err(invalid("Parse missing parameter count"));
    }
    let n = i16::from_be_bytes([rest[0], rest[1]]);
    if n < 0 || rest.len() != 2 + 4 * n as usize {
        return Err(invalid("Parse parameter types do not match count"));
    }
    Ok(Parse { name, query, param_types: rest })
}

pub fn build_parse(name: &str, query: &str, param_types: &[u8]) -> Msg {
    let mut body = Vec::with_capacity(name.len() + query.len() + param_types.len() + 2);
    body.extend_from_slice(name.as_bytes());
    body.push(0);
    body.extend_from_slice(query.as_bytes());
    body.push(0);
    body.extend_from_slice(param_types);
    Msg::build(b'P', &body)
}

/// Bind: portal, statement, then the rest verbatim. Returns (portal, statement, rest).
pub fn parse_bind(body: &[u8]) -> io::Result<(&str, &str, &[u8])> {
    let (portal, rest) = cstr(body)?;
    let (stmt, rest) = cstr(rest)?;
    Ok((portal, stmt, rest))
}

pub fn build_bind(portal: &str, stmt: &str, rest: &[u8]) -> Msg {
    let mut body = Vec::with_capacity(portal.len() + stmt.len() + rest.len() + 2);
    body.extend_from_slice(portal.as_bytes());
    body.push(0);
    body.extend_from_slice(stmt.as_bytes());
    body.push(0);
    body.extend_from_slice(rest);
    Msg::build(b'B', &body)
}

/// Describe / Close: kind byte ('S' statement or 'P' portal) and a name.
pub fn parse_target(body: &[u8]) -> io::Result<(u8, &str)> {
    let (&kind, rest) = body.split_first().ok_or_else(|| invalid("empty Describe/Close"))?;
    if kind != b'S' && kind != b'P' {
        return Err(invalid("Describe/Close kind must be S or P"));
    }
    let (name, rest) = cstr(rest)?;
    if !rest.is_empty() {
        return Err(invalid("trailing bytes after Describe/Close"));
    }
    Ok((kind, name))
}

pub fn build_target(tag: u8, kind: u8, name: &str) -> Msg {
    let mut body = Vec::with_capacity(name.len() + 2);
    body.push(kind);
    body.extend_from_slice(name.as_bytes());
    body.push(0);
    Msg::build(tag, &body)
}

pub fn parse_query(body: &[u8]) -> io::Result<&str> {
    let (q, rest) = cstr(body)?;
    if !rest.is_empty() {
        return Err(invalid("trailing bytes after Query"));
    }
    Ok(q)
}

pub fn build_query(q: &str) -> Msg {
    let mut body = Vec::with_capacity(q.len() + 1);
    body.extend_from_slice(q.as_bytes());
    body.push(0);
    Msg::build(b'Q', &body)
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    #[test]
    fn frames_split_across_reads() {
        let m = build_query("select 1");
        let mut buf = BytesMut::from(&m.frame[..3]);
        assert!(parse_frame(&mut buf, 1024).unwrap().is_none());
        buf.extend_from_slice(&m.frame[3..]);
        let got = parse_frame(&mut buf, 1024).unwrap().unwrap();
        assert_eq!(got.tag(), b'Q');
        assert_eq!(parse_query(got.body()).unwrap(), "select 1");
        assert!(buf.is_empty());
    }

    #[test]
    fn oversize_and_negative_lengths_rejected() {
        let mut buf = BytesMut::from(&[b'Q', 0x7f, 0xff, 0xff, 0xff][..]);
        assert!(parse_frame(&mut buf, 1024).is_err());
        let mut buf = BytesMut::from(&[b'Q', 0, 0, 0, 2][..]);
        assert!(parse_frame(&mut buf, 1024).is_err());
    }

    #[test]
    fn startup_parses_params_and_rejects_garbage() {
        let s = startup_message(&[("user", "app"), ("database", "shop")]);
        match parse_startup(&s[4..]).unwrap() {
            Startup::Params(p) => assert_eq!(p["database"], "shop"),
            other => panic!("{other:?}"),
        }
        assert!(parse_startup(&s[4..s.len() - 1]).is_err());
        assert!(parse_startup(&[0, 1, 0, 0, 0]).is_err());
        assert_eq!(parse_startup(&SSL_REQUEST.to_be_bytes()).unwrap(), Startup::Ssl);
        let c = cancel_message(7, 9);
        assert_eq!(parse_startup(&c[4..]).unwrap(), Startup::Cancel { pid: 7, secret: 9 });
    }

    #[test]
    fn error_fields_roundtrip() {
        let e = error_response("25006", "read only", Some("retry"));
        assert_eq!(error_code(e.body()), Some("25006"));
        assert_eq!(error_field(e.body(), b'H'), Some("retry"));
        assert_eq!(error_field(e.body(), b'D'), None);
    }

    #[test]
    fn parse_and_bind_roundtrip() {
        let types = [0u8, 1, 0, 0, 0, 23];
        let p = build_parse("s1", "select $1", &types);
        let got = parse_parse(p.body()).unwrap();
        assert_eq!((got.name, got.query, got.param_types), ("s1", "select $1", &types[..]));
        assert!(parse_parse(&p.body()[..p.body().len() - 1]).is_err());
        let b = build_bind("", "s1", &[0, 0, 0, 0, 0, 0]);
        assert_eq!(parse_bind(b.body()).unwrap(), ("", "s1", &[0u8, 0, 0, 0, 0, 0][..]));
    }

    proptest! {
        // Arbitrary bytes never panic the framer or the parsers; they either parse or error.
        #[test]
        fn arbitrary_bytes_never_panic(data in proptest::collection::vec(any::<u8>(), 0..256)) {
            let mut buf = BytesMut::from(&data[..]);
            while let Ok(Some(m)) = parse_frame(&mut buf, 128) {
                let _ = parse_parse(m.body());
                let _ = parse_bind(m.body());
                let _ = parse_target(m.body());
                let _ = parse_query(m.body());
                let _ = error_code(m.body());
            }
            let _ = parse_startup(&data);
        }

        // Any sequence of frames survives being chopped into arbitrary read sizes.
        #[test]
        fn chopped_stream_reassembles(queries in proptest::collection::vec("[a-z ]{0,40}", 1..8), cut in 1usize..17) {
            let mut wire = Vec::new();
            for q in &queries { wire.extend_from_slice(&build_query(q).frame); }
            let mut buf = BytesMut::new();
            let mut out = Vec::new();
            for chunk in wire.chunks(cut) {
                buf.extend_from_slice(chunk);
                while let Some(m) = parse_frame(&mut buf, 1024).unwrap() {
                    out.push(parse_query(m.body()).unwrap().to_string());
                }
            }
            prop_assert_eq!(out, queries);
        }
    }
}
