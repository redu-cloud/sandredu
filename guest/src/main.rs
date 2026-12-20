//! sandredu-guest: the in-guest agent of a sandredu sandbox.
//!
//! Two modes in one static binary:
//! - `init` (when running as PID 1, or `sandredu-guest init`): mounts the basic filesystems, brings up loopback,
//!   starts the agent as a child, starts the template's boot hooks (`/etc/sandredu/boot.d`, see `boot_hooks`),
//!   reaps every orphan, and restarts the agent if it dies.
//! - `agent` (`sandredu-guest agent`): serves the host over AF_VSOCK (default port 1024), see `proto.rs`.
//!
//! The host side is the per-sandbox owner process (sandredu-shim). It talks to Firecracker's hybrid vsock socket.

mod events;
mod proto;
mod pty;

use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine;
use proto::{Op, Request, Response};
use std::collections::BTreeMap;
use std::ffi::CString;
use std::fs::{self, File};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

const AGENT_VERSION: &str = env!("CARGO_PKG_VERSION");
const DEFAULT_PORT: u32 = 1024;
const DEFAULT_PATH: &str = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin";

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let mode = args.get(1).map(|s| s.as_str()).unwrap_or("");
    let is_pid1 = std::process::id() == 1;
    if is_pid1 || mode == "init" {
        init_main();
    } else if mode == "agent" || mode.is_empty() {
        let port = std::env::var("SANDREDU_GUEST_PORT").ok().and_then(|p| p.parse().ok()).unwrap_or(DEFAULT_PORT);
        if let Err(e) = agent_main(port) {
            eprintln!("sandredu-guest: agent failed: {e}");
            std::process::exit(1);
        }
    } else if mode == "--version" {
        println!("sandredu-guest {AGENT_VERSION} protocol {}", proto::PROTOCOL_VERSION);
    } else {
        eprintln!("usage: sandredu-guest [init|agent|--version]");
        std::process::exit(2);
    }
}

// ---------------------------------------------------------------------------------------------------------------
// init (PID 1)
// ---------------------------------------------------------------------------------------------------------------

fn cstr(s: &str) -> CString {
    CString::new(s).expect("no NUL in static strings")
}

fn mount(src: &str, target: &str, fstype: &str, flags: libc::c_ulong, data: &str) {
    let _ = fs::create_dir_all(target);
    let (s, t, f, d) = (cstr(src), cstr(target), cstr(fstype), cstr(data));
    let rc = unsafe {
        libc::mount(s.as_ptr(), t.as_ptr(), f.as_ptr(), flags, d.as_ptr() as *const libc::c_void)
    };
    if rc != 0 {
        let err = io::Error::last_os_error();
        if err.raw_os_error() != Some(libc::EBUSY) {
            eprintln!("sandredu-guest init: mount {fstype} on {target}: {err}");
        }
    }
}

fn loopback_up() {
    unsafe {
        let fd = libc::socket(libc::AF_INET, libc::SOCK_DGRAM | libc::SOCK_CLOEXEC, 0);
        if fd < 0 {
            return;
        }
        let mut ifr: libc::ifreq = std::mem::zeroed();
        for (i, b) in b"lo\0".iter().enumerate() {
            ifr.ifr_name[i] = *b as libc::c_char;
        }
        if libc::ioctl(fd, libc::SIOCGIFFLAGS as _, &mut ifr) == 0 {
            ifr.ifr_ifru.ifru_flags |= (libc::IFF_UP | libc::IFF_RUNNING) as libc::c_short;
            libc::ioctl(fd, libc::SIOCSIFFLAGS as _, &ifr);
        }
        libc::close(fd);
    }
}

fn set_hostname(name: &str) {
    let c = cstr(name);
    unsafe {
        libc::sethostname(c.as_ptr(), name.len());
    }
}

fn spawn_agent() -> io::Result<u32> {
    let exe = std::env::current_exe().unwrap_or_else(|_| "/sbin/sandredu-guest".into());
    let child = Command::new(exe)
        .arg("agent")
        .env_clear()
        .env("PATH", DEFAULT_PATH)
        .env("HOME", "/root")
        .env("LANG", "C.UTF-8")
        .stdin(Stdio::null())
        .spawn()?;
    Ok(child.id())
}

fn try_mount(src: &str, target: &str, fstype: &str, flags: libc::c_ulong, data: &str) -> io::Result<()> {
    let (s, t, f, d) = (cstr(src), cstr(target), cstr(fstype), cstr(data));
    let rc = unsafe {
        libc::mount(s.as_ptr(), t.as_ptr(), f.as_ptr(), flags, d.as_ptr() as *const libc::c_void)
    };
    if rc != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

/// Read-only shared rootfs (/dev/vda) + per-sandbox writable scratch disk (/dev/vdb) = overlay root.
/// The rootfs image is shared by every clone (one page cache on the host); writes land on the clone's scratch.
fn setup_overlay_root() -> io::Result<bool> {
    if !std::path::Path::new("/dev/vdb").exists() {
        let _ = try_mount("devtmpfs", "/dev", "devtmpfs", libc::MS_NOSUID, "mode=0755");
        if !std::path::Path::new("/dev/vdb").exists() {
            return Ok(false);
        }
    }
    try_mount("/dev/vdb", "/overlay", "ext4", libc::MS_NOATIME, "")?;
    fs::create_dir_all("/overlay/upper")?;
    fs::create_dir_all("/overlay/work")?;
    try_mount("/", "/lower", "", libc::MS_BIND, "")?;
    try_mount("overlay", "/newroot", "overlay", 0, "lowerdir=/lower,upperdir=/overlay/upper,workdir=/overlay/work")?;
    fs::create_dir_all("/newroot/oldroot")?;
    let (new, old) = (cstr("/newroot"), cstr("/newroot/oldroot"));
    if unsafe { libc::syscall(libc::SYS_pivot_root, new.as_ptr(), old.as_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    std::env::set_current_dir("/")?;
    let oldroot = cstr("/oldroot");
    unsafe {
        libc::umount2(oldroot.as_ptr(), libc::MNT_DETACH);
    }
    Ok(true)
}

/// _IOW('f', 16, __u64): grow a mounted ext4 filesystem to the given number of blocks (linux/fs/ext4/ext4.h).
const EXT4_IOC_RESIZE_FS: libc::c_ulong = 0x4008_6610;
const SCRATCH_MOUNT: &str = "/run/sandredu-scratch";

/// The scratch filesystem stays mounted as the overlay's upper layer, but pivot_root left no path to it. Mounting
/// /dev/vdb again gives a second view of the same live filesystem, where the resize ioctl can be issued.
fn grow_scratch(min_bytes: u64) -> io::Result<(u64, u64)> {
    let device_bytes = || -> io::Result<u64> {
        let s = fs::read_to_string("/sys/block/vdb/size")?;
        s.trim().parse::<u64>().map(|sectors| sectors * 512).map_err(bad)
    };
    let deadline = Instant::now() + std::time::Duration::from_secs(3);
    let mut dev = device_bytes()?;
    while dev < min_bytes && Instant::now() < deadline {
        std::thread::sleep(std::time::Duration::from_millis(10));   // the capacity change arrives asynchronously
        dev = device_bytes()?;
    }
    let mounts = fs::read_to_string("/proc/mounts").unwrap_or_default();
    if !mounts.lines().any(|l| l.split_whitespace().nth(1) == Some(SCRATCH_MOUNT)) {
        fs::create_dir_all(SCRATCH_MOUNT)?;
        try_mount("/dev/vdb", SCRATCH_MOUNT, "ext4", libc::MS_NOATIME, "")?;
    }
    let dir = File::open(SCRATCH_MOUNT)?;
    let size = |f: &File| -> io::Result<(u64, u64)> {
        let mut st: libc::statvfs = unsafe { std::mem::zeroed() };
        if unsafe { libc::fstatvfs(f.as_raw_fd(), &mut st) } != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok((st.f_blocks as u64 * st.f_frsize as u64, st.f_frsize as u64))
    };
    let (old, block) = size(&dir)?;
    let blocks: u64 = dev / block;
    if unsafe { libc::ioctl(dir.as_raw_fd(), EXT4_IOC_RESIZE_FS as _, &blocks as *const u64) } != 0 {
        return Err(io::Error::last_os_error());
    }
    let (new, _) = size(&dir)?;
    Ok((old, new))
}

/// A template's boot hooks: the executable files in BOOT_HOOK_DIR, which init starts at every boot of the VM. A VM
/// restored from a snapshot does not boot: it carries on with what its boot started. So this is where a template puts
/// what must run in every one of its sandboxes, whichever way their VMs come up (Firecracker and Cloud Hypervisor boot
/// a template once per size and host and restore that snapshot for each sandbox; QEMU boots every sandbox), the way an
/// image for a full VM enables a service. A template without the directory boots as before.
///
/// Names as run-parts allows them (letters, digits, `_` and `-`), so leftovers such as `x~` or `x.dpkg-old` never
/// run; a symlink counts as the file it points to. They start in name order, all at once: init waits for none of them
/// (the guest agent is already starting) and reaps them like any orphan. Each runs as root in its own session, in `/`,
/// with a clean environment (PATH, HOME, LANG), stdin `/dev/null` and its output appended to BOOT_LOG_DIR/<name>.log.
/// A hook starts its service and exits, or stays in the foreground as the service; nothing restarts it either way.
const BOOT_HOOK_DIR: &str = "/etc/sandredu/boot.d";
const BOOT_LOG_DIR: &str = "/run/sandredu-boot";

fn boot_hook_name_ok(name: &str) -> bool {
    !name.is_empty() && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

/// The hooks in `dir` that start at boot, in the order they start.
fn boot_hooks(dir: &Path) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut hooks: Vec<PathBuf> = entries
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| p.file_name().and_then(|n| n.to_str()).is_some_and(boot_hook_name_ok))
        .filter(|p| fs::metadata(p).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0))
        .collect();
    hooks.sort();
    hooks
}

/// Start the hooks of `dir`, their output in `log_dir`. Returns the pids started; a hook that cannot start is named
/// on the console and the others still start.
fn start_boot_hooks(dir: &Path, log_dir: &Path) -> Vec<u32> {
    let hooks = boot_hooks(dir);
    if !hooks.is_empty() {
        if let Err(e) = fs::create_dir_all(log_dir) {
            eprintln!("sandredu-guest init: boot hooks: {}: {e}", log_dir.display());
        }
    }
    let mut pids = Vec::new();
    for hook in hooks {
        let name = hook.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
        let log = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .mode(0o640)
            .open(log_dir.join(format!("{name}.log")))
            .and_then(|f| Ok((f.try_clone()?, f)));
        let (out, err) = match log {
            Ok((o, e)) => (Stdio::from(o), Stdio::from(e)),
            Err(e) => {
                eprintln!("sandredu-guest init: boot hook {name}: its log: {e}");
                (Stdio::null(), Stdio::null())
            }
        };
        let mut cmd = Command::new(&hook);
        cmd.env_clear()
            .env("PATH", DEFAULT_PATH)
            .env("HOME", "/root")
            .env("LANG", "C.UTF-8")
            .current_dir("/")
            .stdin(Stdio::null())
            .stdout(out)
            .stderr(err);
        unsafe {
            cmd.pre_exec(|| {
                libc::setsid();
                Ok(())
            });
        }
        match cmd.spawn() {
            Ok(child) => pids.push(child.id()), // dropped without a wait: init reaps it
            Err(e) => eprintln!("sandredu-guest init: boot hook {name}: {e}"),
        }
    }
    pids
}

fn init_main() -> ! {
    match setup_overlay_root() {
        Ok(true) => {}
        Ok(false) => eprintln!("sandredu-guest init: no scratch disk, root stays as booted"),
        Err(e) => eprintln!("sandredu-guest init: overlay root failed: {e}"),
    }
    let nosuid_nodev = libc::MS_NOSUID | libc::MS_NODEV;
    mount("proc", "/proc", "proc", nosuid_nodev | libc::MS_NOEXEC, "");
    mount("sysfs", "/sys", "sysfs", nosuid_nodev | libc::MS_NOEXEC, "");
    mount("devtmpfs", "/dev", "devtmpfs", libc::MS_NOSUID, "mode=0755");
    mount("devpts", "/dev/pts", "devpts", libc::MS_NOSUID | libc::MS_NOEXEC, "newinstance,ptmxmode=0666,mode=0620,gid=5");
    mount("tmpfs", "/dev/shm", "tmpfs", nosuid_nodev, "mode=1777");
    mount("tmpfs", "/run", "tmpfs", nosuid_nodev, "mode=0755");
    mount("tmpfs", "/tmp", "tmpfs", nosuid_nodev, "mode=1777");
    mount("cgroup2", "/sys/fs/cgroup", "cgroup2", nosuid_nodev | libc::MS_NOEXEC, "");
    set_hostname("sandbox");
    loopback_up();
    std::env::set_var("PATH", DEFAULT_PATH);

    let mut agent_pid = spawn_agent().ok();
    let mut last_spawn = Instant::now();
    start_boot_hooks(Path::new(BOOT_HOOK_DIR), Path::new(BOOT_LOG_DIR));
    loop {
        let mut status: libc::c_int = 0;
        let pid = unsafe { libc::waitpid(-1, &mut status, 0) };
        if pid < 0 {
            // ECHILD: nothing to reap (agent failed to start); retry the agent after a short pause.
            thread::sleep(Duration::from_millis(200));
        }
        if agent_pid.is_none() || agent_pid == Some(pid as u32) {
            if last_spawn.elapsed() < Duration::from_millis(200) {
                thread::sleep(Duration::from_millis(200));
            }
            agent_pid = spawn_agent().ok();
            last_spawn = Instant::now();
        }
    }
}

// ---------------------------------------------------------------------------------------------------------------
// agent (vsock server)
// ---------------------------------------------------------------------------------------------------------------

fn vsock_listen(port: u32) -> io::Result<libc::c_int> {
    unsafe {
        let fd = libc::socket(libc::AF_VSOCK, libc::SOCK_STREAM | libc::SOCK_CLOEXEC, 0);
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        let mut addr: libc::sockaddr_vm = std::mem::zeroed();
        addr.svm_family = libc::AF_VSOCK as libc::sa_family_t;
        addr.svm_port = port;
        addr.svm_cid = libc::VMADDR_CID_ANY;
        let len = std::mem::size_of::<libc::sockaddr_vm>() as libc::socklen_t;
        if libc::bind(fd, &addr as *const libc::sockaddr_vm as *const libc::sockaddr, len) < 0 {
            let e = io::Error::last_os_error();
            libc::close(fd);
            return Err(e);
        }
        if libc::listen(fd, 128) < 0 {
            let e = io::Error::last_os_error();
            libc::close(fd);
            return Err(e);
        }
        Ok(fd)
    }
}

fn agent_main(port: u32) -> io::Result<()> {
    let lfd = vsock_listen(port)?;
    loop {
        let cfd = unsafe { libc::accept4(lfd, std::ptr::null_mut(), std::ptr::null_mut(), libc::SOCK_CLOEXEC) };
        if cfd < 0 {
            let e = io::Error::last_os_error();
            if e.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            thread::sleep(Duration::from_millis(10));
            continue;
        }
        let conn = unsafe { File::from_raw_fd(cfd) };
        thread::spawn(move || {
            let _ = serve_conn(conn);
        });
    }
}

pub(crate) fn realtime_ns() -> u64 {
    let mut ts = libc::timespec { tv_sec: 0, tv_nsec: 0 };
    unsafe { libc::clock_gettime(libc::CLOCK_REALTIME, &mut ts) };
    (ts.tv_sec as u64) * 1_000_000_000 + ts.tv_nsec as u64
}

fn monotonic_ns() -> u64 {
    let mut ts = libc::timespec { tv_sec: 0, tv_nsec: 0 };
    unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts) };
    (ts.tv_sec as u64) * 1_000_000_000 + ts.tv_nsec as u64
}

type Writer = Arc<Mutex<File>>;

fn send(w: &Writer, resp: &Response) -> io::Result<()> {
    let mut g = w.lock().unwrap();
    proto::write_response(&mut *g, resp)
}

fn serve_conn(conn: File) -> io::Result<()> {
    let mut reader = conn.try_clone()?;
    let writer: Writer = Arc::new(Mutex::new(conn));
    while let Some(frame) = proto::read_frame(&mut reader)? {
        let req: Request = match serde_json::from_slice(&frame) {
            Ok(r) => r,
            Err(e) => {
                send(&writer, &Response::err(0, format!("bad request: {e}")))?;
                continue;
            }
        };
        let id = req.id;
        if let Op::Pty { argv, env, cwd, cols, rows, term } = req.op {
            // the connection is the session's from here on: nothing else is served on it afterwards
            let preq = pty::Request { argv, env, cwd, cols: cols.unwrap_or(80), rows: rows.unwrap_or(24), term };
            let w2 = writer.clone();
            let answer = move |r: Result<u32, String>| -> io::Result<()> {
                match r {
                    Ok(pid) => send(&w2, &Response::ok(id, "pty_opened").with("pid", pid as u64)),
                    Err(msg) => send(&w2, &Response::err(id, msg)),
                }
            };
            return pty::serve(preq, &base_env(), reader, writer, &answer);
        }
        if let Op::Connect { port } = req.op {
            let w2 = writer.clone();
            let answer = move |r: Result<(), String>| -> io::Result<()> {
                match r {
                    Ok(()) => send(&w2, &Response::ok(id, "connected").with("port", port as u64)),
                    Err(msg) => send(&w2, &Response::err(id, msg)),
                }
            };
            return pty::serve_connect(port, reader, writer, &answer);
        }
        let result = handle(req, &writer);
        if let Err(e) = result {
            send(&writer, &Response::err(id, e.to_string()))?;
        }
    }
    Ok(())
}

fn handle(req: Request, w: &Writer) -> io::Result<()> {
    let id = req.id;
    match req.op {
        Op::Ping => {
            let boot_id = fs::read_to_string("/proc/sys/kernel/random/boot_id").unwrap_or_default();
            let uptime = fs::read_to_string("/proc/uptime").unwrap_or_default();
            send(w, &Response::ok(id, "pong")
                .with("agent_version", AGENT_VERSION)
                .with("protocol", proto::PROTOCOL_VERSION)
                .with("boot_id", boot_id.trim())
                .with("uptime", uptime.split_whitespace().next().unwrap_or("").to_string())
                .with("realtime_ns", realtime_ns())
                .with("monotonic_ns", monotonic_ns()))
        }
        Op::Claim { sandbox_id, unix_ns, entropy_b64, hostname, env } => {
            let t0 = Instant::now();
            set_realtime(unix_ns)?;
            if let Some(e) = entropy_b64 {
                add_entropy(&B64.decode(e).map_err(bad)?)?;
            }
            if let Some(h) = hostname {
                set_hostname(&h);
            }
            let mut f = File::create("/run/sandredu-env")?;
            for (k, v) in &env {
                writeln!(f, "{k}={v}")?;
            }
            fs::write("/run/sandredu-sandbox-id", sandbox_id.as_bytes())?;
            send(w, &Response::ok(id, "claimed").with("took_us", t0.elapsed().as_micros() as u64))
        }
        Op::Exec { argv, env, cwd, stdin_b64, timeout_ms, stream } => exec(id, w, argv, env, cwd, stdin_b64, timeout_ms, stream),
        Op::WriteFile { path, data_b64, mode, mkdirs } => {
            let data = B64.decode(data_b64).map_err(bad)?;
            if mkdirs {
                if let Some(parent) = std::path::Path::new(&path).parent() {
                    fs::create_dir_all(parent)?;
                }
            }
            fs::write(&path, &data)?;
            if let Some(m) = mode {
                fs::set_permissions(&path, fs::Permissions::from_mode(m))?;
            }
            send(w, &Response::ok(id, "written").with("bytes", data.len() as u64))
        }
        Op::WriteFilePart { path, data_b64, offset } => {
            let data = B64.decode(data_b64).map_err(bad)?;
            match write_part(&path, &data, offset)? {
                Ok(size) => send(w, &Response::ok(id, "written")
                    .with("bytes", data.len() as u64)
                    .with("offset", offset)
                    .with("size", size)),
                Err(size) => send(w, &Response::err(id, format!("offset {offset} is past the end of {path} ({size} bytes)"))
                    .with("past_end", true)
                    .with("size", size)),
            }
        }
        Op::ReadFile { path, max_bytes, offset } => {
            // At most `limit` bytes from `offset`. One byte more is read to tell whether the file goes on (`more`),
            // which also works for files whose size the kernel reports as 0 (/proc). `size` only for regular files.
            let limit = max_bytes.unwrap_or(proto::MAX_FRAME / 2).min(proto::MAX_FRAME / 2);
            let mut f = File::open(&path)?;
            let meta = f.metadata()?;
            let start = offset.unwrap_or(0);
            if start > 0 {
                f.seek(SeekFrom::Start(start))?;
            }
            let mut buf = Vec::new();
            Read::by_ref(&mut f).take(limit as u64 + 1).read_to_end(&mut buf)?;
            let more = buf.len() > limit;
            buf.truncate(limit);
            let mut resp = Response::ok(id, "file")
                .with("data_b64", B64.encode(&buf))
                .with("bytes", buf.len() as u64)
                .with("offset", start)
                .with("more", more);
            if meta.is_file() {
                resp = resp.with("size", meta.len());
            }
            send(w, &resp)
        }
        Op::SetTime { unix_ns } => {
            set_realtime(unix_ns)?;
            send(w, &Response::ok(id, "time_set"))
        }
        Op::Entropy { data_b64 } => {
            add_entropy(&B64.decode(data_b64).map_err(bad)?)?;
            send(w, &Response::ok(id, "entropy_added"))
        }
        Op::GrowScratch { min_bytes } => {
            let t0 = Instant::now();
            let (old, new) = grow_scratch(min_bytes.unwrap_or(0))?;
            send(w, &Response::ok(id, "grown")
                .with("old_bytes", old)
                .with("new_bytes", new)
                .with("took_us", t0.elapsed().as_micros() as u64))
        }
        Op::SubscribeEvents => {
            let w2 = w.clone();
            events::subscribe(Box::new(move |resp| send(&w2, resp).is_ok()))?;
            send(w, &Response::ok(id, "subscribed"))
        }
        // served by serve_conn on the connection it takes over; never reaches here
        Op::Pty { .. } => Err(bad("pty takes a connection of its own")),
        Op::Connect { .. } => Err(bad("connect takes a connection of its own")),
        Op::Shutdown => {
            send(w, &Response::ok(id, "shutting_down"))?;
            unsafe {
                libc::sync();
                libc::reboot(libc::RB_AUTOBOOT);
            }
            Ok(())
        }
    }
}

/// A template built from a container image keeps the image's env here (docs/oci-templates.md): KEY=VALUE lines.
const IMAGE_ENV: &str = "/etc/sandredu/image.env";

/// The environment every command starts with: PATH, HOME and LANG, then the template's image env (IMAGE_ENV), then
/// the sandbox's env from its claim (/run/sandredu-env); each may override what came before. A request's env goes on
/// top.
fn base_env() -> Vec<(String, String)> {
    base_env_from(&[IMAGE_ENV, "/run/sandredu-env"])
}

fn base_env_from(files: &[&str]) -> Vec<(String, String)> {
    let mut out = vec![
        ("PATH".to_string(), DEFAULT_PATH.to_string()),
        ("HOME".to_string(), "/root".to_string()),
        ("LANG".to_string(), "C.UTF-8".to_string()),
    ];
    for file in files {
        if let Ok(saved) = fs::read_to_string(file) {
            for line in saved.lines() {
                if let Some((k, v)) = line.split_once('=') {
                    if !k.is_empty() {
                        out.push((k.to_string(), v.to_string()));
                    }
                }
            }
        }
    }
    out
}

fn bad<E: std::fmt::Display>(e: E) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, e.to_string())
}

/// A part of a larger file (decision D27): `data` written at `offset` into an existing regular file, in place. Never
/// creates or truncates the file and never leaves a hole: an offset past its end writes nothing and gives
/// `Ok(Err(size))`. `Ok(Ok(size))` is its size after the write. Opened non-blocking, so a FIFO without a reader is
/// refused at once (ENXIO) instead of holding the connection; a directory is refused by the open (EISDIR).
fn write_part(path: &str, data: &[u8], offset: u64) -> io::Result<Result<u64, u64>> {
    use std::os::unix::fs::FileExt;
    let f = fs::OpenOptions::new().write(true).custom_flags(libc::O_NONBLOCK).open(path)?;
    let meta = f.metadata()?;
    if !meta.is_file() {
        return Err(io::Error::new(io::ErrorKind::InvalidInput, format!("{path} is not a regular file")));
    }
    let size = meta.len();
    if offset > size {
        return Ok(Err(size));
    }
    f.write_all_at(data, offset)?;
    Ok(Ok(size.max(offset + data.len() as u64)))
}

fn set_realtime(unix_ns: u64) -> io::Result<()> {
    let ts = libc::timespec { tv_sec: (unix_ns / 1_000_000_000) as _, tv_nsec: (unix_ns % 1_000_000_000) as libc::c_long };
    if unsafe { libc::clock_settime(libc::CLOCK_REALTIME, &ts) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

/// Mix host-provided bytes into the kernel pool and force a CRNG reseed (RNDRESEEDCRNG, Linux 4.17+).
/// VMGenID (Linux 5.18+) already reseeds on restore; this closes the window Firecracker's docs describe between
/// vCPU resume and the VMGenID notification.
fn add_entropy(bytes: &[u8]) -> io::Result<()> {
    let mut f = fs::OpenOptions::new().write(true).open("/dev/urandom")?;
    f.write_all(bytes)?;
    const RNDRESEEDCRNG: libc::c_ulong = 0x5207;
    unsafe {
        use std::os::fd::AsRawFd;
        libc::ioctl(f.as_raw_fd(), RNDRESEEDCRNG as _);
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn exec(
    id: u64,
    w: &Writer,
    argv: Vec<String>,
    env: BTreeMap<String, String>,
    cwd: Option<String>,
    stdin_b64: Option<String>,
    timeout_ms: Option<u64>,
    stream: bool,
) -> io::Result<()> {
    if argv.is_empty() {
        return Err(bad("argv is empty"));
    }
    let t_recv = monotonic_ns();
    let started_ns = realtime_ns();
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..]);
    cmd.env_clear();
    cmd.env("TERM", "xterm");
    for (k, v) in base_env() {
        cmd.env(k, v);
    }
    for (k, v) in &env {
        cmd.env(k, v);
    }
    let dir = cwd.unwrap_or_else(|| if std::path::Path::new("/root").is_dir() { "/root".into() } else { "/".into() });
    cmd.current_dir(dir);
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    let stdin_data = match stdin_b64 {
        Some(s) => Some(B64.decode(s).map_err(bad)?),
        None => None,
    };
    cmd.stdin(if stdin_data.is_some() { Stdio::piped() } else { Stdio::null() });
    unsafe {
        cmd.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            return send(w, &Response::ok(id, "exit")
                .with("spawned", false)
                .with("exit_code", 127)
                .with("stdout_b64", "")
                .with("stderr_b64", B64.encode(format!("sandredu-guest: {}: {}\n", argv[0], e)))
                .with("started_ns", started_ns)
                .with("duration_us", 0));
        }
    };
    let pid = child.id();
    if let Some(data) = stdin_data {
        let mut sin = child.stdin.take().unwrap();
        thread::spawn(move || {
            let _ = sin.write_all(&data);
        });
    }
    // Timeout watchdog: kill the whole session (process group) if it outlives the deadline.
    let (done_tx, done_rx) = mpsc::channel::<()>();
    if let Some(ms) = timeout_ms {
        thread::spawn(move || {
            if done_rx.recv_timeout(Duration::from_millis(ms)).is_err() {
                unsafe {
                    libc::kill(-(pid as libc::pid_t), libc::SIGKILL);
                }
            }
        });
    }
    let mut out = child.stdout.take().unwrap();
    let mut err = child.stderr.take().unwrap();
    let (stdout, stderr) = if stream {
        let w2 = w.clone();
        let t_err = thread::spawn(move || pump(id, &w2, &mut err, "stderr"));
        pump(id, w, &mut out, "stdout");
        let _ = t_err.join();
        (Vec::new(), Vec::new())
    } else {
        let t_err = thread::spawn(move || {
            let mut b = Vec::new();
            let _ = err.read_to_end(&mut b);
            b
        });
        let mut b = Vec::new();
        let _ = out.read_to_end(&mut b);
        (b, t_err.join().unwrap_or_default())
    };
    let status = child.wait()?;
    let _ = done_tx.send(());
    let duration_us = (monotonic_ns() - t_recv) / 1000;
    let mut resp = Response::ok(id, "exit")
        .with("spawned", true)
        .with("pid", pid as u64)
        .with("started_ns", started_ns)
        .with("duration_us", duration_us);
    resp = match status.code() {
        Some(c) => resp.with("exit_code", c),
        None => resp.with("exit_code", serde_json::Value::Null).with("signal", status.signal().unwrap_or(0)),
    };
    if !stream {
        resp = resp.with("stdout_b64", B64.encode(&stdout)).with("stderr_b64", B64.encode(&stderr));
    }
    send(w, &resp)
}

fn pump(id: u64, w: &Writer, src: &mut dyn Read, kind: &'static str) {
    let mut buf = vec![0u8; 64 * 1024];
    loop {
        match src.read(&mut buf) {
            Ok(0) | Err(_) => break,
            Ok(n) => {
                let r = Response::ok(id, kind).with("data_b64", B64.encode(&buf[..n]));
                if send(w, &r).is_err() {
                    break;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    fn scratch_dir(tag: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("sandredu-guest-{tag}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&d);
        fs::create_dir_all(&d).unwrap();
        d
    }

    fn script(path: &Path, body: &str, mode: u32) {
        fs::write(path, format!("#!/bin/sh\n{body}\n")).unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(mode)).unwrap();
    }

    fn names(hooks: &[PathBuf]) -> Vec<String> {
        hooks.iter().map(|p| p.file_name().unwrap().to_string_lossy().into_owned()).collect()
    }

    fn reap(pids: &[u32]) {
        for pid in pids {
            let mut status: libc::c_int = 0;
            assert_eq!(unsafe { libc::waitpid(*pid as libc::pid_t, &mut status, 0) }, *pid as libc::pid_t);
        }
    }

    #[test]
    fn the_image_env_comes_after_the_defaults_and_before_the_sandboxs_own() {
        let d = scratch_dir("image-env");
        let image = d.join("image.env");
        let own = d.join("own.env");
        fs::write(&image, "PATH=/opt/conda/bin:/usr/bin\nPYTHON_VERSION=3.12\n=bad\n").unwrap();
        fs::write(&own, "PYTHON_VERSION=3.13\n").unwrap();
        let env = base_env_from(&[image.to_str().unwrap(), own.to_str().unwrap(), "/no/such/file"]);
        // later entries win when a Command sets them in order
        let last = |k: &str| env.iter().rev().find(|(n, _)| n == k).map(|(_, v)| v.clone());
        assert_eq!(last("PATH").as_deref(), Some("/opt/conda/bin:/usr/bin"));
        assert_eq!(last("PYTHON_VERSION").as_deref(), Some("3.13"));
        assert_eq!(last("HOME").as_deref(), Some("/root"));
        assert!(env.iter().all(|(k, _)| !k.is_empty()));
        fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn boot_hooks_are_the_executable_files_with_run_parts_names_in_name_order() {
        let d = scratch_dir("hooks-list");
        script(&d.join("50-docker"), "true", 0o755);
        script(&d.join("10-first"), "true", 0o700);
        script(&d.join("20-not-executable"), "true", 0o644);
        script(&d.join(".hidden"), "true", 0o755);
        script(&d.join("60-old.dpkg-old"), "true", 0o755);
        script(&d.join("70-backup~"), "true", 0o755);
        fs::create_dir(d.join("30-a-directory")).unwrap();
        symlink(d.join("10-first"), d.join("40-link")).unwrap();
        symlink(d.join("missing"), d.join("45-dangling")).unwrap();
        assert_eq!(names(&boot_hooks(&d)), ["10-first", "40-link", "50-docker"]);
        assert!(boot_hooks(&d.join("no-such-directory")).is_empty());
        fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn boot_hooks_start_in_their_own_session_with_a_clean_environment_and_a_log_each() {
        let d = scratch_dir("hooks-run");
        let logs = d.join("logs");
        std::env::set_var("SANDREDU_GUEST_TEST_LEAK", "leaked");
        script(
            &d.join("10-env"),
            "env | sort\nif read -r line; then echo \"stdin had: $line\"; fi\n\
             echo \"session $(cut -d' ' -f6 /proc/$$/stat) pid $$ cwd $(pwd)\"\necho done",
            0o755,
        );
        script(&d.join("20-fails"), "echo failing >&2\nexit 3", 0o755);
        let pids = start_boot_hooks(&d, &logs);
        assert_eq!(pids.len(), 2);
        reap(&pids);
        let out = fs::read_to_string(logs.join("10-env.log")).unwrap();
        assert!(out.contains(&format!("PATH={DEFAULT_PATH}\n")), "{out}");
        assert!(out.contains("HOME=/root\n") && out.contains("LANG=C.UTF-8\n"), "{out}");
        assert!(!out.contains("SANDREDU_GUEST_TEST_LEAK"), "{out}");
        assert!(!out.contains("stdin had"), "{out}");
        assert!(out.contains(&format!("session {0} pid {0} cwd /\n", pids[0])), "{out}");
        assert!(out.ends_with("done\n"), "{out}");
        assert_eq!(fs::read_to_string(logs.join("20-fails.log")).unwrap(), "failing\n");
        // the next boot's output goes after this one's (a VM that boots again keeps nothing in /run, but a hook's log
        // is never cut short)
        reap(&start_boot_hooks(&d, &logs));
        assert_eq!(fs::read_to_string(logs.join("20-fails.log")).unwrap(), "failing\nfailing\n");
        // no hooks: nothing starts and no log directory is made
        assert!(start_boot_hooks(&d.join("no-such-directory"), &d.join("no-logs")).is_empty());
        assert!(!d.join("no-logs").exists());
        fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn a_part_is_written_in_place_at_its_offset_and_the_file_grows_only_at_its_end() {
        let d = scratch_dir("part-write");
        let f = d.join("f");
        let p = f.to_str().unwrap();
        fs::write(&f, b"abcdef").unwrap();
        assert_eq!(write_part(p, b"XY", 2).unwrap(), Ok(6));
        assert_eq!(fs::read(&f).unwrap(), b"abXYef");
        assert_eq!(write_part(p, b"123", 6).unwrap(), Ok(9));      // at the end: the file goes on
        assert_eq!(fs::read(&f).unwrap(), b"abXYef123");
        assert_eq!(write_part(p, b"", 9).unwrap(), Ok(9));          // an empty part at the end changes nothing
        assert_eq!(write_part(p, b"zz", 8).unwrap(), Ok(10));       // across the end
        assert_eq!(fs::read(&f).unwrap(), b"abXYef12zz");
        fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn a_part_past_the_end_writes_nothing_and_gives_the_size() {
        let d = scratch_dir("part-past");
        let f = d.join("f");
        fs::write(&f, b"abc").unwrap();
        assert_eq!(write_part(f.to_str().unwrap(), b"Z", 4).unwrap(), Err(3));
        assert_eq!(fs::read(&f).unwrap(), b"abc");
        fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn a_part_never_creates_a_file_and_refuses_what_is_not_a_regular_file() {
        let d = scratch_dir("part-refused");
        let missing = d.join("missing");
        let e = write_part(missing.to_str().unwrap(), b"x", 0).unwrap_err();
        assert_eq!(e.kind(), io::ErrorKind::NotFound);
        assert!(!missing.exists());
        assert!(write_part(d.to_str().unwrap(), b"x", 0).is_err());      // a directory
        // a FIFO with no reader: refused at once (ENXIO) instead of a blocked open holding the connection
        let fifo = d.join("fifo");
        let c = CString::new(fifo.to_str().unwrap()).unwrap();
        assert_eq!(unsafe { libc::mkfifo(c.as_ptr(), 0o600) }, 0);
        let t0 = Instant::now();
        assert!(write_part(fifo.to_str().unwrap(), b"x", 0).is_err());
        assert!(t0.elapsed() < Duration::from_secs(2));
        fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn write_file_part_needs_its_offset_and_comes_with_protocol_2() {
        assert_eq!(proto::PROTOCOL_VERSION, 2);
        let r: Request = serde_json::from_str(r#"{"id":7,"op":"write_file_part","path":"/f","data_b64":"QQ==","offset":5}"#)
            .unwrap();
        assert_eq!(r.id, 7);
        assert!(matches!(r.op, Op::WriteFilePart { ref path, offset: 5, .. } if path == "/f"));
        // without an offset it is no request (a host never means "from the start" by leaving it out)
        assert!(serde_json::from_str::<Request>(r#"{"id":7,"op":"write_file_part","path":"/f","data_b64":"QQ=="}"#)
            .is_err());
    }

    #[test]
    fn an_op_the_agent_does_not_know_is_refused_naming_it_as_an_unknown_variant() {
        // what a guest agent of protocol 1 answers to write_file_part (serve_conn: "bad request: ..."), and what the
        // host's owner process reads as `unsupported` (sandredu/shim/core.py): the message must keep both words
        let e = serde_json::from_str::<Request>(r#"{"id":7,"op":"no_such_op","path":"/f"}"#).unwrap_err().to_string();
        assert!(e.contains("unknown variant") && e.contains("no_such_op"), "{e}");
    }
}
