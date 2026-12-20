//! Registry of connected clients, read by the per-client inspector and by cancel requests.

use std::collections::BTreeMap;
use std::sync::atomic::{AtomicU64, Ordering::Relaxed};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::Serialize;
use tokio::sync::Notify;
use utoipa::ToSchema;

pub fn unix_ms() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.as_millis() as u64)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, ToSchema)]
#[serde(rename_all = "snake_case")]
pub enum Phase {
    /// Connected, holding no server connection.
    Idle,
    /// Waiting for a server connection.
    Waiting,
    /// Holding a server connection (inside a transaction or an autocommit batch).
    Active,
}

pub struct Live {
    pub phase: Phase,
    pub backend: Option<String>,
    pub phase_since_ms: u64,
    pub last_statement: Option<String>,
    /// (backend address, server pid, server secret) while attached, for cancel forwarding.
    pub cancel_target: Option<(String, i32, i32)>,
}

pub struct ClientInfo {
    pub id: u64,
    pub secret: i32,
    pub user: String,
    pub application_name: String,
    pub peer: String,
    pub connected_at_ms: u64,
    pub max_lag_ms: AtomicU64,
    pub live: Mutex<Live>,
    pub statements: AtomicU64,
    pub transactions: AtomicU64,
    pub replica_routes: AtomicU64,
    pub primary_routes: AtomicU64,
    pub lag_fallbacks: AtomicU64,
    pub retries: AtomicU64,
    pub errors: AtomicU64,
    pub prepared: AtomicU64,
    pub terminate: Notify,
}

impl ClientInfo {
    pub fn set_phase(&self, phase: Phase, backend: Option<&str>) {
        let mut l = self.live.lock().unwrap();
        l.phase = phase;
        l.backend = backend.map(str::to_string);
        l.phase_since_ms = unix_ms();
        if phase != Phase::Active {
            l.cancel_target = None;
        }
    }
}

#[derive(Default)]
pub struct Registry {
    map: Mutex<BTreeMap<u64, Arc<ClientInfo>>>,
    next_id: AtomicU64,
}

impl Registry {
    pub fn register(&self, user: &str, application_name: &str, peer: &str, max_lag_ms: u64) -> Arc<ClientInfo> {
        // Ids stay below 2^31 so they fit the protocol's int32 process id.
        let id = self.next_id.fetch_add(1, Relaxed) % (i32::MAX as u64) + 1;
        let info = Arc::new(ClientInfo {
            id,
            secret: rand::random(),
            user: user.to_string(),
            application_name: application_name.to_string(),
            peer: peer.to_string(),
            connected_at_ms: unix_ms(),
            max_lag_ms: AtomicU64::new(max_lag_ms),
            live: Mutex::new(Live {
                phase: Phase::Idle,
                backend: None,
                phase_since_ms: unix_ms(),
                last_statement: None,
                cancel_target: None,
            }),
            statements: AtomicU64::new(0),
            transactions: AtomicU64::new(0),
            replica_routes: AtomicU64::new(0),
            primary_routes: AtomicU64::new(0),
            lag_fallbacks: AtomicU64::new(0),
            retries: AtomicU64::new(0),
            errors: AtomicU64::new(0),
            prepared: AtomicU64::new(0),
            terminate: Notify::new(),
        });
        self.map.lock().unwrap().insert(id, info.clone());
        info
    }

    pub fn remove(&self, id: u64) {
        self.map.lock().unwrap().remove(&id);
    }

    pub fn get(&self, id: u64) -> Option<Arc<ClientInfo>> {
        self.map.lock().unwrap().get(&id).cloned()
    }

    #[allow(clippy::len_without_is_empty)]
    pub fn len(&self) -> usize {
        self.map.lock().unwrap().len()
    }

    /// Clients with id > `after`, ascending (a stable cursor order), at most `limit`.
    pub fn page(&self, after: u64, limit: usize, phase: Option<Phase>) -> Vec<Arc<ClientInfo>> {
        let map = self.map.lock().unwrap();
        map.range(after + 1..)
            .map(|(_, c)| c)
            .filter(|c| phase.is_none_or(|p| c.live.lock().unwrap().phase == p))
            .take(limit)
            .cloned()
            .collect()
    }

    pub fn phase_counts(&self) -> [usize; 3] {
        let map = self.map.lock().unwrap();
        let mut counts = [0; 3];
        for c in map.values() {
            counts[c.live.lock().unwrap().phase as usize] += 1;
        }
        counts
    }
}
