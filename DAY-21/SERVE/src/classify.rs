//! Query classification: decides where the first statement of a transaction may run, and
//! refuses statements that would leak session state across clients sharing a server connection.
//!
//! The classifier only picks the backend for a transaction's start. Whether a transaction is
//! still open is never inferred from SQL: the server's ReadyForQuery status byte decides when a
//! server connection may be released (see `session.rs`). So a misclassification can at worst send
//! a read to the primary, or a write to a replica, which rejects it with SQLSTATE 25006 and the
//! proxy retries on the primary before the client has seen anything.

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Class {
    /// Safe to run on a replica.
    Read,
    /// Must run on the primary.
    Write,
    Begin {
        read_only: bool,
    },
    End,
    /// Only meaningful inside a transaction (SAVEPOINT, SET LOCAL, FETCH...).
    TxLocal,
    /// Changes session state that would leak to the next client of the server connection.
    Forbidden(&'static str),
}

#[derive(Debug, Default, PartialEq)]
pub struct Analysis {
    pub stmts: Vec<Class>,
    /// `/* tensock:primary */`
    pub force_primary: bool,
    /// `/* tensock:max_lag_ms=250 */`
    pub max_lag_ms: Option<u64>,
}

impl Analysis {
    pub fn forbidden(&self) -> Option<&'static str> {
        self.stmts.iter().find_map(|c| match c {
            Class::Forbidden(why) => Some(*why),
            _ => None,
        })
    }

    /// True when the whole batch may run on a replica: only reads, optionally wrapped in a
    /// `BEGIN READ ONLY ... COMMIT`.
    pub fn replica_eligible(&self) -> bool {
        if self.force_primary || self.stmts.is_empty() {
            return false;
        }
        let mut it = self.stmts.iter().peekable();
        if let Some(Class::Begin { read_only: true }) = it.peek() {
            it.next();
            return it.all(|c| matches!(c, Class::Read | Class::End));
        }
        it.all(|c| *c == Class::Read)
    }

    pub fn starts_transaction(&self) -> bool {
        matches!(self.stmts.first(), Some(Class::Begin { .. }))
    }
}

#[derive(Debug, PartialEq)]
enum Tok<'a> {
    Word(String),
    Quoted,
    Literal,
    Param(&'a str),
    Punct(char),
}

struct Lexed<'a> {
    toks: Vec<Tok<'a>>,
    comments: Vec<&'a str>,
    /// Byte offsets of the top-level `;` tokens, so statements can be cut out of the text.
    semis: Vec<usize>,
}

fn lex(sql: &str) -> Lexed<'_> {
    let b = sql.as_bytes();
    let mut i = 0;
    let mut toks = Vec::new();
    let mut comments = Vec::new();
    let mut semis = Vec::new();
    while i < b.len() {
        let c = b[i];
        if c.is_ascii_whitespace() {
            i += 1;
        } else if c == b'-' && b.get(i + 1) == Some(&b'-') {
            let end = b[i..].iter().position(|&c| c == b'\n').map_or(b.len(), |p| i + p);
            comments.push(&sql[i..end]);
            i = end;
        } else if c == b'/' && b.get(i + 1) == Some(&b'*') {
            // Block comments nest in PostgreSQL.
            let start = i;
            let mut depth = 0;
            while i < b.len() {
                if b[i] == b'/' && b.get(i + 1) == Some(&b'*') {
                    depth += 1;
                    i += 2;
                } else if b[i] == b'*' && b.get(i + 1) == Some(&b'/') {
                    depth -= 1;
                    i += 2;
                    if depth == 0 {
                        break;
                    }
                } else {
                    i += 1;
                }
            }
            comments.push(&sql[start..i.min(b.len())]);
        } else if c == b'\'' || ((c == b'e' || c == b'E') && b.get(i + 1) == Some(&b'\'')) {
            let escapes = c != b'\'';
            i += if escapes { 2 } else { 1 };
            while i < b.len() {
                if escapes && b[i] == b'\\' {
                    i += 2;
                } else if b[i] == b'\'' {
                    if b.get(i + 1) == Some(&b'\'') {
                        i += 2;
                    } else {
                        i += 1;
                        break;
                    }
                } else {
                    i += 1;
                }
            }
            toks.push(Tok::Literal);
        } else if c == b'"' {
            i += 1;
            while i < b.len() {
                if b[i] == b'"' {
                    if b.get(i + 1) == Some(&b'"') {
                        i += 2;
                        continue;
                    }
                    i += 1;
                    break;
                }
                i += 1;
            }
            toks.push(Tok::Quoted);
        } else if c == b'$' {
            let start = i;
            let mut j = i + 1;
            if b.get(j).is_some_and(|d| d.is_ascii_digit()) {
                while b.get(j).is_some_and(|d| d.is_ascii_digit()) {
                    j += 1;
                }
                toks.push(Tok::Param(&sql[start..j]));
                i = j;
                continue;
            }
            while b.get(j).is_some_and(|d| d.is_ascii_alphanumeric() || *d == b'_' || *d >= 0x80) {
                j += 1;
            }
            if b.get(j) == Some(&b'$') {
                let tag = &sql[start..=j];
                let body = j + 1;
                i = sql[body..].find(tag).map_or(b.len(), |p| body + p + tag.len());
                toks.push(Tok::Literal);
            } else {
                toks.push(Tok::Punct('$'));
                i += 1;
            }
        } else if c.is_ascii_digit() || (c == b'.' && b.get(i + 1).is_some_and(|d| d.is_ascii_digit())) {
            while i < b.len() && (b[i].is_ascii_alphanumeric() || b[i] == b'.' || b[i] == b'_') {
                i += 1;
            }
            toks.push(Tok::Literal);
        } else if c.is_ascii_alphabetic() || c == b'_' || c >= 0x80 {
            let start = i;
            while i < b.len() && (b[i].is_ascii_alphanumeric() || b[i] == b'_' || b[i] == b'$' || b[i] >= 0x80) {
                i += 1;
            }
            toks.push(Tok::Word(sql[start..i].to_ascii_lowercase()));
        } else {
            // Advance by a whole UTF-8 character so slicing never lands mid-codepoint.
            let ch = sql[i..].chars().next().unwrap_or('?');
            if ch == ';' {
                semis.push(i);
            }
            toks.push(Tok::Punct(ch));
            i += ch.len_utf8();
        }
    }
    Lexed { toks, comments, semis }
}

const WRITE_WORDS: &[&str] = &["insert", "update", "delete", "merge", "into"];
const WRITE_FUNCS: &[&str] = &[
    "nextval",
    "setval",
    "pg_advisory_xact_lock",
    "pg_advisory_xact_lock_shared",
    "lo_import",
    "lo_unlink",
    "txid_current",
    "pg_current_xact_id",
];
const SESSION_LOCK_FUNCS: &[&str] = &[
    "pg_advisory_lock",
    "pg_advisory_lock_shared",
    "pg_try_advisory_lock",
    "pg_try_advisory_lock_shared",
    "pg_advisory_unlock",
    "pg_advisory_unlock_shared",
    "pg_advisory_unlock_all",
];

fn classify_stmt(toks: &[Tok]) -> Option<Class> {
    let words: Vec<&str> = toks
        .iter()
        .filter_map(|t| match t {
            Tok::Word(w) => Some(w.as_str()),
            _ => None,
        })
        .collect();
    let first = *words.first()?;
    let second = words.get(1).copied().unwrap_or("");
    let has = |w: &str| words.contains(&w);
    let calls = |names: &[&str]| {
        toks.windows(2).any(|p| matches!(p, [Tok::Word(w), Tok::Punct('(')] if names.contains(&w.as_str())))
    };
    if calls(SESSION_LOCK_FUNCS) {
        return Some(Class::Forbidden(
            "session-level advisory locks outlive the transaction; use pg_advisory_xact_lock",
        ));
    }
    let reads_only = || {
        let locking = words.windows(2).any(|p| p[0] == "for" && matches!(p[1], "update" | "share" | "no" | "key"));
        !locking && !WRITE_WORDS.iter().any(|w| has(w)) && !calls(WRITE_FUNCS)
    };
    Some(match first {
        "select" | "values" | "table" | "show" | "with" => {
            if reads_only() {
                Class::Read
            } else {
                Class::Write
            }
        }
        "explain" => {
            if has("analyze") || has("analyse") {
                if reads_only() { Class::Read } else { Class::Write }
            } else {
                Class::Read
            }
        }
        "begin" | "start" => Class::Begin { read_only: words.windows(2).any(|p| p == ["read", "only"]) },
        "commit" | "end" | "abort" if second != "prepared" => Class::End,
        "rollback" if second == "to" => Class::TxLocal,
        "rollback" if second != "prepared" => Class::End,
        "savepoint" | "release" | "fetch" | "move" | "close" => Class::TxLocal,
        "set" => match second {
            "local" | "transaction" | "constraints" => Class::TxLocal,
            "role" | "session" => {
                Class::Forbidden("SET ROLE / SET SESSION would apply to other clients of the pooled connection")
            }
            _ => Class::Forbidden(
                "session-level SET leaks to other clients under transaction pooling; use SET LOCAL inside a transaction",
            ),
        },
        "reset" | "discard" => Class::Forbidden("RESET/DISCARD act on pooled session state the proxy owns"),
        "listen" | "unlisten" => Class::Forbidden("LISTEN needs a dedicated session; connect to PostgreSQL directly"),
        "load" => Class::Forbidden("LOAD changes the server process for every later client"),
        "prepare" if second == "transaction" => Class::Write,
        "prepare" | "execute" | "deallocate" => Class::Forbidden(
            "SQL-level PREPARE/EXECUTE is session state; use protocol-level prepared statements, which the proxy tracks",
        ),
        "declare" if words.windows(2).any(|p| p == ["with", "hold"]) => {
            Class::Forbidden("WITH HOLD cursors outlive the transaction")
        }
        "declare" => Class::TxLocal,
        "create"
            if matches!(second, "temp" | "temporary")
                || (matches!(second, "local" | "global") && matches!(words.get(2), Some(&"temp" | &"temporary"))) =>
        {
            Class::Forbidden("temporary tables live in the pooled session")
        }
        _ => Class::Write,
    })
}

fn parse_hints(comments: &[&str], a: &mut Analysis) {
    for c in comments {
        for part in c.split(|ch: char| ch.is_whitespace() || ch == ',') {
            let Some(hint) = part.strip_prefix("tensock:") else { continue };
            if hint == "primary" {
                a.force_primary = true;
            } else if let Some(ms) = hint.strip_prefix("max_lag_ms=")
                && let Ok(ms) = ms.trim_end_matches("*/").parse()
            {
                a.max_lag_ms = Some(ms);
            }
        }
    }
}

pub fn analyze(sql: &str) -> Analysis {
    let lexed = lex(sql);
    let mut a = Analysis::default();
    for stmt in lexed.toks.split(|t| *t == Tok::Punct(';')) {
        if let Some(c) = classify_stmt(stmt) {
            a.stmts.push(c);
        }
    }
    parse_hints(&lexed.comments, &mut a);
    a
}

/// `sql` with each forbidden statement replaced by `replacement(reason)`, leaving the others
/// untouched (so `BEGIN; SET ROLE x` still begins, then fails, exactly as PostgreSQL would).
/// `None` when nothing is forbidden.
pub fn rewrite_forbidden(sql: &str, replacement: impl Fn(&str) -> String) -> Option<String> {
    let lexed = lex(sql);
    let mut ends = lexed.semis.clone();
    ends.push(sql.len());
    let (mut out, mut start, mut changed) = (String::with_capacity(sql.len()), 0, false);
    for (stmt, end) in lexed.toks.split(|t| *t == Tok::Punct(';')).zip(ends) {
        match classify_stmt(stmt) {
            Some(Class::Forbidden(why)) => {
                out.push_str(&replacement(why));
                changed = true;
            }
            _ => out.push_str(&sql[start..end]),
        }
        if end < sql.len() {
            out.push(';');
        }
        start = end + 1;
    }
    changed.then_some(out)
}

/// Normalised statement text for the inspector: literals become `?`, so values (which may be
/// personal data or secrets) never reach logs or the admin API.
pub fn fingerprint(sql: &str) -> String {
    let mut out = String::new();
    for t in lex(sql).toks {
        let piece = match &t {
            Tok::Word(w) => w.as_str(),
            Tok::Quoted => "\"…\"",
            Tok::Literal => "?",
            Tok::Param(p) => p,
            Tok::Punct(c) if "(),.:;[]".contains(*c) => {
                out.push(*c);
                continue;
            }
            Tok::Punct(c) => &c.to_string(),
        };
        if !out.is_empty() && !out.ends_with(['(', '.', ':', '[']) {
            out.push(' ');
        }
        out.push_str(piece);
        if out.len() > 200 {
            let cut = (0..=200).rev().find(|&i| out.is_char_boundary(i)).unwrap_or(0);
            out.truncate(cut);
            out.push('…');
            break;
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    fn c(sql: &str) -> Vec<Class> {
        analyze(sql).stmts
    }

    #[test]
    fn reads_and_writes() {
        assert_eq!(c("SELECT * FROM orders WHERE id = 1"), [Class::Read]);
        assert_eq!(c("with x as (select 1) select * from x"), [Class::Read]);
        assert_eq!(c("WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d"), [Class::Write]);
        assert_eq!(c("select * from t for update"), [Class::Write]);
        assert_eq!(c("select nextval('s')"), [Class::Write]);
        assert_eq!(c("select * into newtable from t"), [Class::Write]);
        assert_eq!(c("insert into t values (1)"), [Class::Write]);
        assert_eq!(c("explain select 1"), [Class::Read]);
        assert_eq!(c("explain analyze delete from t"), [Class::Write]);
        assert_eq!(c("show search_path"), [Class::Read]);
    }

    #[test]
    fn keywords_inside_literals_comments_and_identifiers_do_not_count() {
        assert_eq!(c("select 'insert into t' from t"), [Class::Read]);
        assert_eq!(c("select $$delete from t$$"), [Class::Read]);
        assert_eq!(c("select $fn$ update $fn$, $1"), [Class::Read]);
        assert_eq!(c("select \"update\" from t -- delete"), [Class::Read]);
        assert_eq!(c("select /* outer /* nested delete */ still */ 1"), [Class::Read]);
        assert_eq!(c("select E'it\\'s ; delete' "), [Class::Read]);
        assert_eq!(c("select 'a;b'; select 2"), [Class::Read, Class::Read]);
    }

    #[test]
    fn transactions() {
        assert_eq!(c("BEGIN"), [Class::Begin { read_only: false }]);
        assert_eq!(
            c("start transaction isolation level repeatable read, read only"),
            [Class::Begin { read_only: true }]
        );
        assert_eq!(c("rollback to savepoint a"), [Class::TxLocal]);
        assert_eq!(c("ROLLBACK"), [Class::End]);
        assert_eq!(c("commit prepared 'x'"), [Class::Write]);
        assert!(analyze("begin read only; select 1; commit").replica_eligible());
        assert!(!analyze("begin; select 1; commit").replica_eligible());
        assert!(!analyze("select 1; update t set a=1").replica_eligible());
        assert!(!analyze("").replica_eligible());
    }

    #[test]
    fn session_state_is_forbidden() {
        for sql in [
            "SET search_path = x",
            "set role admin",
            "set session authorization x",
            "reset all",
            "discard all",
            "listen chan",
            "prepare p as select 1",
            "execute p",
            "deallocate p",
            "declare c cursor with hold for select 1",
            "create temp table t (a int)",
            "create local temporary table t (a int)",
            "select pg_advisory_lock(1)",
        ] {
            assert!(analyze(sql).forbidden().is_some(), "{sql}");
        }
        for sql in [
            "set local statement_timeout = 5",
            "set transaction read only",
            "select pg_advisory_xact_lock(1)",
            "create table t (a int)",
        ] {
            assert!(analyze(sql).forbidden().is_none(), "{sql}");
        }
    }

    #[test]
    fn rewrite_replaces_only_forbidden_statements() {
        let r = |why: &str| format!("<{}>", &why[..3]);
        assert_eq!(rewrite_forbidden("select 1", r), None);
        assert_eq!(rewrite_forbidden("begin; set role x; select ';'", r).unwrap(), "begin;<SET>; select ';'");
        assert_eq!(rewrite_forbidden("listen a", r).unwrap(), "<LIS>");
    }

    #[test]
    fn hints() {
        let a = analyze("/* tensock:max_lag_ms=250 */ select 1");
        assert_eq!(a.max_lag_ms, Some(250));
        let a = analyze("-- tensock:primary\nselect 1");
        assert!(a.force_primary && !a.replica_eligible());
        assert!(!analyze("select '/* tensock:primary */'").force_primary);
    }

    #[test]
    fn fingerprint_strips_literals() {
        assert_eq!(
            fingerprint("SELECT * FROM t WHERE email = 'a@b.c' AND id = 42"),
            "select * from t where email = ? and id = ?"
        );
        assert_eq!(fingerprint("select $1::int"), "select $1::int");
    }

    proptest! {
        #[test]
        fn never_panics(s in "\\PC{0,200}") {
            let _ = analyze(&s);
            let _ = fingerprint(&s);
        }

        // Wrapping arbitrary text in a string literal never turns a read into a write.
        #[test]
        fn literal_contents_are_inert(s in "[a-zA-Z ;$*/-]{0,60}") {
            let sql = format!("select '{}'", s.replace('\'', "''"));
            prop_assert_eq!(analyze(&sql).stmts, vec![Class::Read]);
        }

        // Trailing comments and whitespace never change the classification.
        #[test]
        fn trailing_comments_are_inert(s in "[a-zA-Z ;']{0,40}") {
            for base in ["select 1", "update t set a = 1", "begin read only"] {
                let sql = format!("{base} /* {} */", s.replace("*/", ""));
                prop_assert_eq!(analyze(&sql).stmts, analyze(base).stmts);
            }
        }
    }
}
