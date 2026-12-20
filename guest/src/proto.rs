//! Wire protocol between the host (sandredu-shim) and the guest agent.
//!
//! Transport: one AF_VSOCK stream per connection (Firecracker hybrid vsock on the host side).
//! Framing: 4-byte big-endian length, then that many bytes of UTF-8 JSON. Maximum frame 16 MiB.
//! Every request carries an `id` (echoed in each response frame) and an `op`.
//!
//! Protocol versions (`ping` answers `protocol`): 2 (19 Dec 2026, decision D27) adds `write_file_part`. A guest of
//! protocol 1 answers that op as a bad request ("unknown variant") and writes nothing; the host's owner process reads
//! that answer as `unsupported`, as it does for `pty` and `connect` from older guests.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::io::{self, Read, Write};

pub const MAX_FRAME: usize = 16 * 1024 * 1024;
pub const PROTOCOL_VERSION: u32 = 2;

#[derive(Debug, Deserialize)]
pub struct Request {
    pub id: u64,
    #[serde(flatten)]
    pub op: Op,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum Op {
    /// Liveness and identity.
    Ping,
    /// First call after a warm VM is claimed: set the clock, mix in fresh entropy, set identity.
    Claim {
        sandbox_id: String,
        unix_ns: u64,
        #[serde(default)]
        entropy_b64: Option<String>,
        #[serde(default)]
        hostname: Option<String>,
        #[serde(default)]
        env: BTreeMap<String, String>,
    },
    /// Run a process. Without `stream`, one response frame with all output; with `stream`,
    /// `stdout`/`stderr` frames as data arrives, then one `exit` frame.
    Exec {
        argv: Vec<String>,
        #[serde(default)]
        env: BTreeMap<String, String>,
        #[serde(default)]
        cwd: Option<String>,
        #[serde(default)]
        stdin_b64: Option<String>,
        #[serde(default)]
        timeout_ms: Option<u64>,
        #[serde(default)]
        stream: bool,
    },
    WriteFile {
        path: String,
        data_b64: String,
        #[serde(default)]
        mode: Option<u32>,
        #[serde(default)]
        mkdirs: bool,
    },
    /// Write a part of a larger file at `offset`, in place, into an existing regular file: never creates or
    /// truncates it, and refuses an offset past its end (the answer then gives its `size`). Protocol 2.
    WriteFilePart {
        path: String,
        data_b64: String,
        offset: u64,
    },
    ReadFile {
        path: String,
        #[serde(default)]
        max_bytes: Option<usize>,
        /// where to start reading (a part of a larger file); older hosts never send it
        #[serde(default)]
        offset: Option<u64>,
    },
    SetTime {
        unix_ns: u64,
    },
    Entropy {
        data_b64: String,
    },
    /// Turn this connection into a stream of in-guest events (process exec and exit).
    SubscribeEvents,
    /// Start a command on a new PTY and turn this connection into its session (pty.rs, docs/terminal.md): one
    /// `pty_opened` answer, then binary stream frames both ways until the session ends.
    Pty {
        #[serde(default)]
        argv: Vec<String>,
        #[serde(default)]
        env: BTreeMap<String, String>,
        #[serde(default)]
        cwd: Option<String>,
        #[serde(default)]
        cols: Option<u16>,
        #[serde(default)]
        rows: Option<u16>,
        #[serde(default)]
        term: Option<String>,
    },
    /// Grow the scratch disk's ext4 filesystem (the overlay's upper layer) to the size of /dev/vdb, online, after
    /// the host grew the device. Waits up to 3 s for the kernel to see at least `min_bytes`.
    GrowScratch {
        #[serde(default)]
        min_bytes: Option<u64>,
    },
    /// A TCP connection to 127.0.0.1:`port` in the guest as a stream (pty.rs serve_connect, docs/ssh.md): one
    /// `connected` answer, then data frames both ways until either side closes.
    Connect {
        port: u16,
    },
    /// Power the VM off (Firecracker exits when the guest reboots or powers off).
    Shutdown,
}

#[derive(Debug, Serialize, Default)]
pub struct Response {
    pub id: u64,
    #[serde(rename = "type")]
    pub kind: &'static str,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(flatten)]
    pub fields: BTreeMap<String, serde_json::Value>,
}

impl Response {
    pub fn ok(id: u64, kind: &'static str) -> Self {
        Response { id, kind, ok: true, ..Default::default() }
    }
    pub fn err(id: u64, msg: impl Into<String>) -> Self {
        Response { id, kind: "error", ok: false, error: Some(msg.into()), ..Default::default() }
    }
    pub fn with(mut self, key: &str, value: impl Into<serde_json::Value>) -> Self {
        self.fields.insert(key.to_string(), value.into());
        self
    }
}

pub fn read_frame<R: Read>(r: &mut R) -> io::Result<Option<Vec<u8>>> {
    let mut len = [0u8; 4];
    match r.read_exact(&mut len) {
        Ok(()) => {}
        Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(e),
    }
    let n = u32::from_be_bytes(len) as usize;
    if n > MAX_FRAME {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "frame too large"));
    }
    let mut buf = vec![0u8; n];
    r.read_exact(&mut buf)?;
    Ok(Some(buf))
}

pub fn write_frame<W: Write>(w: &mut W, payload: &[u8]) -> io::Result<()> {
    if payload.len() > MAX_FRAME {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "frame too large"));
    }
    let mut out = Vec::with_capacity(4 + payload.len());
    out.extend_from_slice(&(payload.len() as u32).to_be_bytes());
    out.extend_from_slice(payload);
    w.write_all(&out)?;
    w.flush()
}

pub fn write_response<W: Write>(w: &mut W, resp: &Response) -> io::Result<()> {
    let bytes = serde_json::to_vec(resp).map_err(|e| io::Error::new(io::ErrorKind::Other, e))?;
    write_frame(w, &bytes)
}
