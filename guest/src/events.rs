//! In-guest process events from the kernel's process connector (CONFIG_PROC_EVENTS): every exec and exit of a
//! thread-group leader, with argv and parent pid, streamed to subscribed host connections. These rows are advisory
//! in the host's event log (a guest with root can stop or forge them); API and network rows are host-stamped.

use std::fs;
use std::io;
use std::sync::{Mutex, Once};
use std::thread;

use crate::proto::Response;

const NETLINK_CONNECTOR: libc::c_int = 11;
const CN_IDX_PROC: u32 = 1;
const CN_VAL_PROC: u32 = 1;
const PROC_CN_MCAST_LISTEN: u32 = 1;
const NLMSG_DONE: u16 = 3;
const PROC_EVENT_EXEC: u32 = 0x0000_0002;
const PROC_EVENT_EXIT: u32 = 0x8000_0000;

pub type Sink = Box<dyn Fn(&Response) -> bool + Send>;

static START: Once = Once::new();
static SUBSCRIBERS: Mutex<Vec<Sink>> = Mutex::new(Vec::new());

/// Register a subscriber; the listener thread starts on first use. The sink returns false when its connection is
/// gone, and is then dropped.
pub fn subscribe(sink: Sink) -> io::Result<()> {
    let mut started: io::Result<()> = Ok(());
    START.call_once(|| {
        started = start_listener();
    });
    started?;
    SUBSCRIBERS.lock().unwrap().push(sink);
    Ok(())
}

fn start_listener() -> io::Result<()> {
    let fd = unsafe { libc::socket(libc::AF_NETLINK, libc::SOCK_DGRAM | libc::SOCK_CLOEXEC, NETLINK_CONNECTOR) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    let pid = std::process::id();
    unsafe {
        let mut sa: libc::sockaddr_nl = std::mem::zeroed();
        sa.nl_family = libc::AF_NETLINK as u16;
        sa.nl_pid = pid;
        sa.nl_groups = CN_IDX_PROC;
        if libc::bind(fd, &sa as *const _ as *const libc::sockaddr,
                      std::mem::size_of::<libc::sockaddr_nl>() as libc::socklen_t) < 0 {
            let e = io::Error::last_os_error();
            libc::close(fd);
            return Err(e);
        }
    }
    // nlmsghdr (16) + cn_msg header (20) + op (4)
    let mut msg = Vec::with_capacity(40);
    msg.extend_from_slice(&40u32.to_ne_bytes());          // nlmsg_len
    msg.extend_from_slice(&NLMSG_DONE.to_ne_bytes());     // nlmsg_type
    msg.extend_from_slice(&0u16.to_ne_bytes());           // nlmsg_flags
    msg.extend_from_slice(&0u32.to_ne_bytes());           // nlmsg_seq
    msg.extend_from_slice(&pid.to_ne_bytes());            // nlmsg_pid
    msg.extend_from_slice(&CN_IDX_PROC.to_ne_bytes());    // cn_msg.id.idx
    msg.extend_from_slice(&CN_VAL_PROC.to_ne_bytes());    // cn_msg.id.val
    msg.extend_from_slice(&0u32.to_ne_bytes());           // seq
    msg.extend_from_slice(&0u32.to_ne_bytes());           // ack
    msg.extend_from_slice(&4u16.to_ne_bytes());           // len
    msg.extend_from_slice(&0u16.to_ne_bytes());           // flags
    msg.extend_from_slice(&PROC_CN_MCAST_LISTEN.to_ne_bytes());
    if unsafe { libc::send(fd, msg.as_ptr() as *const libc::c_void, msg.len(), 0) } < 0 {
        let e = io::Error::last_os_error();
        unsafe { libc::close(fd) };
        return Err(e);
    }
    let me = pid as i32;
    thread::spawn(move || listen(fd, me));
    Ok(())
}

fn u32_at(b: &[u8], o: usize) -> Option<u32> {
    b.get(o..o + 4).map(|s| u32::from_ne_bytes([s[0], s[1], s[2], s[3]]))
}

fn cmdline(pid: i32) -> Vec<String> {
    fs::read(format!("/proc/{pid}/cmdline"))
        .map(|raw| raw.split(|c| *c == 0).filter(|s| !s.is_empty())
             .map(|s| String::from_utf8_lossy(s).into_owned()).collect())
        .unwrap_or_default()
}

fn ppid(pid: i32) -> i64 {
    fs::read_to_string(format!("/proc/{pid}/stat")).ok()
        .and_then(|s| s.rsplit_once(')').map(|(_, rest)| rest.to_string()))
        .and_then(|rest| rest.split_whitespace().nth(1).and_then(|p| p.parse().ok()))
        .unwrap_or(-1)
}

fn broadcast(resp: Response) {
    let mut subs = SUBSCRIBERS.lock().unwrap();
    subs.retain(|sink| sink(&resp));
}

fn listen(fd: libc::c_int, me: i32) {
    let mut buf = vec![0u8; 8192];
    loop {
        let n = unsafe { libc::recv(fd, buf.as_mut_ptr() as *mut libc::c_void, buf.len(), 0) };
        if n <= 0 {
            continue;
        }
        let b = &buf[..n as usize];
        // proc_event starts after nlmsghdr (16) + cn_msg header (20)
        let base = 36;
        let (what, pid, tgid) = match (u32_at(b, base), u32_at(b, base + 16), u32_at(b, base + 20)) {
            (Some(w), Some(p), Some(t)) => (w, p as i32, t as i32),
            _ => continue,
        };
        if pid != tgid || pid == me {
            continue; // threads and the agent itself
        }
        let ts = crate::realtime_ns();
        match what {
            PROC_EVENT_EXEC => {
                let argv = cmdline(pid);
                broadcast(Response::ok(0, "event").with("kind", "proc.exec").with("pid", pid)
                          .with("ppid", ppid(pid)).with("argv", argv).with("t_ns", ts));
            }
            PROC_EVENT_EXIT => {
                let code = u32_at(b, base + 24).unwrap_or(0);
                let sig = u32_at(b, base + 28).unwrap_or(0);
                broadcast(Response::ok(0, "event").with("kind", "proc.exit").with("pid", pid)
                          .with("exit_code", code >> 8).with("exit_signal", sig).with("t_ns", ts));
            }
            _ => {}
        }
    }
}

