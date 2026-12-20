//! SCRAM-SHA-256 server side, used to authenticate clients at the proxy.
//!
//! The proxy only stores verifiers (`SCRAM-SHA-256$iter:salt$StoredKey:ServerKey`, the same format
//! PostgreSQL keeps in `pg_authid`), never passwords. Channel binding is not offered: the proxy
//! does not terminate TLS (see docs/decisions.md).

use anyhow::{Context, Result, bail};
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use hmac::{Hmac, KeyInit, Mac};
use rand::{Rng, RngExt};
use sha2::{Digest, Sha256};

pub struct Verifier {
    pub iterations: u32,
    pub salt: Vec<u8>,
    pub stored_key: Vec<u8>,
    pub server_key: Vec<u8>,
}

impl Verifier {
    pub fn parse(s: &str) -> Result<Verifier> {
        let rest = s.strip_prefix("SCRAM-SHA-256$").context("verifier must start with SCRAM-SHA-256$")?;
        let (iter_salt, keys) = rest.split_once('$').context("verifier missing keys")?;
        let (iter, salt) = iter_salt.split_once(':').context("verifier missing salt")?;
        let (stored, server) = keys.split_once(':').context("verifier missing server key")?;
        let v = Verifier {
            iterations: iter.parse().context("bad iteration count")?,
            salt: STANDARD.decode(salt).context("salt is not base64")?,
            stored_key: STANDARD.decode(stored).context("stored key is not base64")?,
            server_key: STANDARD.decode(server).context("server key is not base64")?,
        };
        if v.stored_key.len() != 32 || v.server_key.len() != 32 || v.iterations == 0 {
            bail!("verifier keys must be 32 bytes and iterations positive");
        }
        Ok(v)
    }

    /// A verifier that matches no password, so unknown users go through the same exchange as
    /// known ones and fail at the same step (no user enumeration by timing or message).
    pub fn decoy() -> Verifier {
        let mut rng = rand::rng();
        let mut v = Verifier { iterations: 4096, salt: vec![0; 16], stored_key: vec![0; 32], server_key: vec![0; 32] };
        rng.fill_bytes(&mut v.salt);
        rng.fill_bytes(&mut v.stored_key);
        v
    }
}

fn hmac(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut m = Hmac::<Sha256>::new_from_slice(key).expect("HMAC accepts any key size");
    m.update(msg);
    m.finalize().into_bytes().into()
}

/// One SCRAM exchange. `first` consumes the client-first-message and returns server-first;
/// `finish` checks the proof and returns server-final.
pub struct ScramServer {
    verifier: Verifier,
    client_first_bare: String,
    server_first: String,
    nonce: String,
}

impl ScramServer {
    pub fn first(verifier: Verifier, client_first: &str) -> Result<ScramServer> {
        // gs2 header: "n,," (no channel binding) or "y,," (client supports it, server does not).
        let bare = client_first
            .strip_prefix("n,,")
            .or_else(|| client_first.strip_prefix("y,,"))
            .context("unsupported SCRAM gs2 header (channel binding is not offered)")?;
        let client_nonce = bare
            .split(',')
            .find_map(|kv| kv.strip_prefix("r="))
            .filter(|n| !n.is_empty() && n.bytes().all(|b| (0x21..=0x7e).contains(&b) && b != b','))
            .context("client-first-message has no valid nonce")?;
        let mut rng = rand::rng();
        let server_nonce: String = (0..24).map(|_| rng.random_range(b'A'..=b'Z') as char).collect();
        let nonce = format!("{client_nonce}{server_nonce}");
        let server_first = format!("r={nonce},s={},i={}", STANDARD.encode(&verifier.salt), verifier.iterations);
        Ok(ScramServer { verifier, client_first_bare: bare.to_string(), server_first, nonce })
    }

    pub fn server_first(&self) -> &str {
        &self.server_first
    }

    pub fn finish(self, client_final: &str) -> Result<String> {
        let (without_proof, proof) = client_final.rsplit_once(",p=").context("client-final-message has no proof")?;
        let nonce = without_proof.split(',').find_map(|kv| kv.strip_prefix("r=")).context("missing nonce")?;
        if nonce != self.nonce {
            bail!("SCRAM nonce mismatch");
        }
        let proof = STANDARD.decode(proof).context("proof is not base64")?;
        if proof.len() != 32 {
            bail!("SCRAM proof has wrong length");
        }
        let auth_message = format!("{},{},{}", self.client_first_bare, self.server_first, without_proof);
        let signature = hmac(&self.verifier.stored_key, auth_message.as_bytes());
        let client_key: Vec<u8> = proof.iter().zip(signature).map(|(p, s)| p ^ s).collect();
        let computed: [u8; 32] = Sha256::digest(&client_key).into();
        // Constant-time comparison.
        let diff = computed.iter().zip(&self.verifier.stored_key).fold(0u8, |acc, (a, b)| acc | (a ^ b));
        if diff != 0 {
            bail!("password authentication failed");
        }
        let server_sig = hmac(&self.verifier.server_key, auth_message.as_bytes());
        Ok(format!("v={}", STANDARD.encode(server_sig)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use postgres_protocol::authentication::sasl::{ChannelBinding, ScramSha256};

    fn run(password: &[u8], verifier: &str) -> Result<()> {
        let mut client = ScramSha256::new(password, ChannelBinding::unsupported());
        let first = String::from_utf8(client.message().to_vec())?;
        let server = ScramServer::first(Verifier::parse(verifier)?, &first)?;
        client.update(server.server_first().as_bytes())?;
        let final_msg = String::from_utf8(client.message().to_vec())?;
        let server_final = server.finish(&final_msg)?;
        client.finish(server_final.as_bytes())?;
        Ok(())
    }

    #[test]
    fn real_client_authenticates_against_verifier() {
        let verifier = postgres_protocol::password::scram_sha_256(b"s3cret");
        run(b"s3cret", &verifier).unwrap();
        assert!(run(b"wrong", &verifier).is_err());
    }

    #[test]
    fn decoy_never_matches() {
        let v = Verifier::decoy();
        let verifier = format!(
            "SCRAM-SHA-256${}:{}${}:{}",
            v.iterations,
            STANDARD.encode(&v.salt),
            STANDARD.encode(&v.stored_key),
            STANDARD.encode(&v.server_key)
        );
        assert!(run(b"", &verifier).is_err());
    }

    #[test]
    fn malformed_messages_are_rejected() {
        let v = || Verifier::parse(&postgres_protocol::password::scram_sha_256(b"x")).unwrap();
        assert!(ScramServer::first(v(), "p=tls-server-end-point,,n=,r=abc").is_err());
        assert!(ScramServer::first(v(), "n,,n=,r=").is_err());
        let s = ScramServer::first(v(), "n,,n=,r=abc").unwrap();
        assert!(s.finish("c=biws,r=other,p=AAAA").is_err());
        assert!(Verifier::parse("md5abc").is_err());
    }
}
