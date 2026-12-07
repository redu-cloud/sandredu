//! Interactive sessions on a PTY (op `pty`, docs/terminal.md).
//!
//! The request arrives as a JSON frame like every other op and is answered with one JSON frame (`pty_opened`, or an
//! error). After that answer the connection carries binary stream frames both ways until the session ends: one byte
//! kind, four bytes length (big-endian), the payload (at most MAX_STREAM_FRAME bytes).
//!
//! - KIND_DATA, both ways: input for the PTY, or its output.
//! - KIND_RESIZE, host to guest: cols and rows, two bytes each (big-endian).
//! - KIND_EXIT, guest to host: JSON {"exit_code", "signal"}, the last frame; the guest closes the connection after it.
//!
//! When the host closes first, the session gets SIGHUP, as after a dropped SSH connection, and its process group
//! SIGKILL HANGUP_GRACE later if the command still runs. Jobs in process groups of their own are left running, as
//! after an SSH logout.

use std::collections::BTreeMap;
use std::ffi::CString;
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, RawFd};
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

pub const KIND_DATA: u8 = 1;
pub const KIND_RESIZE: u8 = 2;
pub const KIND_EXIT: u8 = 3;
pub const MAX_STREAM_FRAME: usize = 64 * 1024;
/// How long a command may run on after the host hung up before its process group is killed.
const HANGUP_GRACE: Duration = Duration::from_secs(3);
/// How long the output of a command that ended is still read before `exit` is sent (what it wrote last).
const DRAIN_AFTER_EXIT: Duration = Duration::from_millis(300);

/// One stream frame, or None at the end of the stream (the peer closed between frames).
pub fn read_stream_frame<R: Read>(r: &mut R) -> io::Result<Option<(u8, Vec<u8>)>> {
    let mut hdr = [0u8; 5];
    match r.read_exact(&mut hdr) {
        Ok(()) => {}
        Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(e),
    }
    let n = u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize;
    if n > MAX_STREAM_FRAME {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "stream frame too large"));
    }
    let mut buf = vec![0u8; n];
    r.read_exact(&mut buf)?;
    Ok(Some((hdr[0], buf)))
}

/// One stream frame in one write (the writer is shared, so frames never interleave).
pub fn write_stream_frame<W: Write>(w: &mut W, kind: u8, payload: &[u8]) -> io::Result<()> {
    if payload.len() > MAX_STREAM_FRAME {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "stream frame too large"));
    }
    let mut out = Vec::with_capacity(5 + payload.len());
    out.push(kind);
    out.extend_from_slice(&(payload.len() as u32).to_be_bytes());
    out.extend_from_slice(payload);
    w.write_all(&out)?;
    w.flush()
}

fn set_winsize(fd: RawFd, cols: u16, rows: u16) -> io::Result<()> {
    let ws = libc::winsize { ws_row: rows, ws_col: cols, ws_xpixel: 0, ws_ypixel: 0 };
    if unsafe { libc::ioctl(fd, libc::TIOCSWINSZ as _, &ws) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

/// A new PTY: its master (close-on-exec, never the agent's controlling terminal) and the path of its slave. devpts is
/// mounted with `newinstance,ptmxmode=0666` (init_main), so its own ptmx is used first.
fn open_pty(cols: u16, rows: u16) -> io::Result<(File, String)> {
    let open = |p: &str| {
        OpenOptions::new().read(true).write(true).custom_flags(libc::O_NOCTTY | libc::O_CLOEXEC).open(p)
    };
    let master = open("/dev/pts/ptmx").or_else(|_| open("/dev/ptmx"))?;
    let fd = master.as_raw_fd();
    let unlock: libc::c_int = 0;
    if unsafe { libc::ioctl(fd, libc::TIOCSPTLCK as _, &unlock) } != 0 {
        return Err(io::Error::last_os_error());
    }
    let mut n: libc::c_uint = 0;
    if unsafe { libc::ioctl(fd, libc::TIOCGPTN as _, &mut n) } != 0 {
        return Err(io::Error::last_os_error());
    }
    set_winsize(fd, cols, rows)?;
    Ok((master, format!("/dev/pts/{n}")))
}

/// What `pty` was asked to start.
pub struct Request {
    pub argv: Vec<String>,
    pub env: BTreeMap<String, String>,
    pub cwd: Option<String>,
    pub cols: u16,
    pub rows: u16,
    pub term: Option<String>,
}

/// The command a session runs: the one asked for, else root's login shell (bash if the template has it).
pub fn session_argv(argv: &[String]) -> Vec<String> {
    if !argv.is_empty() {
        return argv.to_vec();
    }
    let shell = if std::path::Path::new("/bin/bash").exists() { "/bin/bash" } else { "/bin/sh" };
    vec![shell.to_string(), "-l".to_string()]
}

/// Start the session's command on a new PTY. Returns the child and the master.
pub fn spawn(req: &Request, base_env: &[(String, String)]) -> io::Result<(std::process::Child, File)> {
    let argv = session_argv(&req.argv);
    let (master, slave_path) = open_pty(req.cols.max(1), req.rows.max(1))?;
    let slave = CString::new(slave_path).map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e))?;
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..]);
    cmd.env_clear();
    for (k, v) in base_env {
        cmd.env(k, v);
    }
    cmd.env("TERM", req.term.as_deref().filter(|t| !t.is_empty()).unwrap_or("xterm-256color"));
    cmd.env("USER", "root").env("LOGNAME", "root").env("SHELL", &argv[0]);
    for (k, v) in &req.env {
        cmd.env(k, v);
    }
    let dir = req.cwd.clone().unwrap_or_else(|| {
        if std::path::Path::new("/root").is_dir() { "/root".into() } else { "/".into() }
    });
    cmd.current_dir(dir);
    cmd.stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
    unsafe {
        // in the child, between fork and exec: only async-signal-safe calls. A new session, then the slave opened by
        // its leader becomes the controlling terminal (TIOCSCTTY says so explicitly), and it replaces the three
        // standard descriptors Command set to /dev/null.
        cmd.pre_exec(move || {
            if libc::setsid() < 0 {
                return Err(io::Error::last_os_error());
            }
            let fd = libc::open(slave.as_ptr(), libc::O_RDWR);
            if fd < 0 {
                return Err(io::Error::last_os_error());
            }
            if libc::ioctl(fd, libc::TIOCSCTTY as _, 0) < 0 {
                return Err(io::Error::last_os_error());
            }
            for target in 0..3 {
                if libc::dup2(fd, target) < 0 {
                    return Err(io::Error::last_os_error());
                }
            }
            if fd > 2 {
                libc::close(fd);
            }
            Ok(())
        });
    }
    let child = cmd.spawn()?;
    Ok((child, master))
}

/// Wait until `fd` is readable or `stop` is set, in steps of `step_ms`. Ok(true): readable (or hung up, which a read
/// then reports).
fn wait_readable(fd: RawFd, stop: &AtomicBool, step_ms: i32) -> io::Result<bool> {
    loop {
        if stop.load(Ordering::SeqCst) {
            return Ok(false);
        }
        let mut p = libc::pollfd { fd, events: libc::POLLIN, revents: 0 };
        let rc = unsafe { libc::poll(&mut p, 1, step_ms) };
        if rc < 0 {
            let e = io::Error::last_os_error();
            if e.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(e);
        }
        if rc > 0 {
            return Ok(true);
        }
    }
}

/// Serve one session on `conn` after the `pty` op was read: start the command, answer `pty_opened` (with `send_json`,
/// which writes the JSON answer frame through the shared writer), then carry frames until the session ends. Returns
/// when it has ended and its command was reaped (or, for a command that outlives its SIGKILL, once it was sent).
pub fn serve<R: Read>(
    req: Request,
    base_env: &[(String, String)],
    mut reader: R,
    writer: Arc<Mutex<File>>,
    send_json: &dyn Fn(Result<u32, String>) -> io::Result<()>,
) -> io::Result<()> {
    let (mut child, master) = match spawn(&req, base_env) {
        Ok(x) => x,
        Err(e) => {
            let argv = session_argv(&req.argv);
            return send_json(Err(format!("{}: {e}", argv[0])));
        }
    };
    let pid = child.id();
    send_json(Ok(pid))?;

    let stop = Arc::new(AtomicBool::new(false));
    // output: the master's bytes as data frames, until the PTY hangs up or the session is over
    let out_master = master.try_clone()?;
    let out_writer = writer.clone();
    let out_stop = stop.clone();
    let output = thread::spawn(move || {
        let mut m = out_master;
        let mut buf = vec![0u8; 16 * 1024];
        loop {
            match wait_readable(m.as_raw_fd(), &out_stop, 100) {
                Ok(true) => {}
                _ => break,
            }
            match m.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => {
                    let mut w = out_writer.lock().unwrap();
                    if write_stream_frame(&mut *w, KIND_DATA, &buf[..n]).is_err() {
                        break;
                    }
                }
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(_) => break, // EIO: every slave descriptor closed
            }
        }
    });

    // the command's end: reaped here, its status sent once its last output was read
    let (exit_tx, exit_rx) = mpsc::channel::<std::process::ExitStatus>();
    let waiter = thread::spawn(move || {
        if let Ok(status) = child.wait() {
            let _ = exit_tx.send(status);
        }
    });

    // input: frames from the host until it closes or the command ends (the end shuts the connection down)
    let in_master = master.try_clone()?;
    let ended = Arc::new(AtomicBool::new(false));
    let conn_fd = writer.lock().unwrap().as_raw_fd();
    let ender = {
        let writer = writer.clone();
        let stop = stop.clone();
        let ended = ended.clone();
        thread::spawn(move || -> Option<std::process::ExitStatus> {
            let status = exit_rx.recv().ok()?;
            // what the command wrote last: the output thread reads on until EIO, or a moment more when another
            // process still holds the PTY
            let t0 = std::time::Instant::now();
            while !output.is_finished() && t0.elapsed() < DRAIN_AFTER_EXIT {
                thread::sleep(Duration::from_millis(5));
            }
            stop.store(true, Ordering::SeqCst);
            let _ = output.join();
            let exit = serde_json::json!({
                "exit_code": status.code(),
                "signal": status.signal(),
            });
            {
                let mut w = writer.lock().unwrap();
                let _ = write_stream_frame(&mut *w, KIND_EXIT, exit.to_string().as_bytes());
            }
            ended.store(true, Ordering::SeqCst);
            // the input loop below waits in a read: ending the connection ends it
            unsafe {
                libc::shutdown(conn_fd, libc::SHUT_RDWR);
            }
            Some(status)
        })
    };

    let mut m = in_master;
    loop {
        match read_stream_frame(&mut reader) {
            Ok(Some((KIND_DATA, data))) => {
                if m.write_all(&data).is_err() {
                    break;
                }
            }
            Ok(Some((KIND_RESIZE, data))) if data.len() == 4 => {
                let cols = u16::from_be_bytes([data[0], data[1]]);
                let rows = u16::from_be_bytes([data[2], data[3]]);
                let _ = set_winsize(m.as_raw_fd(), cols.max(1), rows.max(1));
            }
            Ok(Some(_)) => {} // an unknown kind from a newer host: ignored
            Ok(None) | Err(_) => break,
        }
    }
    if !ended.load(Ordering::SeqCst) {
        // the host left first: hang up the session, then kill its process group if the command does not end
        unsafe {
            libc::kill(-(pid as libc::pid_t), libc::SIGHUP);
            libc::kill(-(pid as libc::pid_t), libc::SIGCONT);
        }
        let t0 = std::time::Instant::now();
        while !waiter.is_finished() && t0.elapsed() < HANGUP_GRACE {
            thread::sleep(Duration::from_millis(20));
        }
        if !waiter.is_finished() {
            unsafe {
                libc::kill(-(pid as libc::pid_t), libc::SIGKILL);
            }
        }
    }
    drop(m);
    drop(master);
    let _ = waiter.join();
    stop.store(true, Ordering::SeqCst);
    let _ = ender.join();
    Ok(())
}

/// Serve one `connect` stream on `conn` after the op was read: a TCP connection to 127.0.0.1:`port` in the guest
/// (SSH through the engine, docs/ssh.md), answered with `connected` (or an error) through `send_json`, then data frames
/// both ways. When the TCP side closes, `exit` (an empty object) is sent and the connection ends; when the host closes,
/// the TCP connection is shut down.
pub fn serve_connect<R: Read>(
    port: u16,
    mut reader: R,
    writer: Arc<Mutex<File>>,
    send_json: &dyn Fn(Result<(), String>) -> io::Result<()>,
) -> io::Result<()> {
    use std::net::{Shutdown, SocketAddr, TcpStream};

    let addr: SocketAddr = ([127, 0, 0, 1], port).into();
    let tcp = match TcpStream::connect_timeout(&addr, Duration::from_secs(5)) {
        Ok(t) => t,
        Err(e) => return send_json(Err(format!("127.0.0.1:{port}: {e}"))),
    };
    let _ = tcp.set_nodelay(true);
    send_json(Ok(()))?;
    let mut tcp_in = tcp.try_clone()?;
    let conn_fd = writer.lock().unwrap().as_raw_fd();
    let out_writer = writer.clone();
    let output = thread::spawn(move || {
        let mut buf = vec![0u8; 16 * 1024];
        loop {
            match tcp_in.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => {
                    let mut w = out_writer.lock().unwrap();
                    if write_stream_frame(&mut *w, KIND_DATA, &buf[..n]).is_err() {
                        return;
                    }
                }
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(_) => break,
            }
        }
        // the service closed its side: say so, then end the connection (the input loop below ends with it)
        let mut w = out_writer.lock().unwrap();
        let _ = write_stream_frame(&mut *w, KIND_EXIT, b"{}");
        drop(w);
        unsafe {
            libc::shutdown(conn_fd, libc::SHUT_RDWR);
        }
    });
    let mut tcp_out = tcp.try_clone()?;
    loop {
        match read_stream_frame(&mut reader) {
            Ok(Some((KIND_DATA, data))) => {
                if tcp_out.write_all(&data).is_err() {
                    break;
                }
            }
            Ok(Some(_)) => {}
            Ok(None) | Err(_) => break,
        }
    }
    let _ = tcp.shutdown(Shutdown::Both);
    let _ = output.join();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::fd::{FromRawFd, IntoRawFd};
    use std::os::unix::net::UnixStream;
    use std::time::Instant;

    fn base_env() -> Vec<(String, String)> {
        vec![("PATH".into(), "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin".into()),
             ("HOME".into(), std::env::temp_dir().to_string_lossy().into_owned()),
             ("LANG".into(), "C.UTF-8".into())]
    }

    /// A session served in a thread on one end of a socket pair; the test is the host on the other end.
    fn start(argv: &[&str]) -> (UnixStream, thread::JoinHandle<io::Result<()>>, mpsc::Receiver<Result<u32, String>>) {
        let (host, guest) = UnixStream::pair().unwrap();
        let reader = guest.try_clone().unwrap();
        let file = unsafe { File::from_raw_fd(guest.into_raw_fd()) };
        let writer = Arc::new(Mutex::new(file));
        let (tx, rx) = mpsc::channel();
        let req = Request {
            argv: argv.iter().map(|s| s.to_string()).collect(),
            env: BTreeMap::from([("SANDREDU_PTY_TEST".to_string(), "yes".to_string())]),
            cwd: Some(std::env::temp_dir().to_string_lossy().into_owned()),
            cols: 80,
            rows: 24,
            term: None,
        };
        let t = thread::spawn(move || {
            let tx2 = tx.clone();
            serve(req, &base_env(), reader, writer, &move |r| {
                let _ = tx2.send(r);
                Ok(())
            })
        });
        (host, t, rx)
    }

    fn send(host: &mut UnixStream, kind: u8, data: &[u8]) {
        write_stream_frame(host, kind, data).unwrap();
    }

    /// Output frames until `want` shows up in the output or `exit` arrives; (output, exit json).
    fn read_until(host: &mut UnixStream, want: &str, limit: Duration) -> (String, Option<serde_json::Value>) {
        host.set_read_timeout(Some(limit)).unwrap();
        let t0 = Instant::now();
        let mut out = String::new();
        while t0.elapsed() < limit {
            match read_stream_frame(host) {
                Ok(Some((KIND_DATA, d))) => {
                    out.push_str(&String::from_utf8_lossy(&d));
                    if !want.is_empty() && out.contains(want) {
                        return (out, None);
                    }
                }
                Ok(Some((KIND_EXIT, d))) => return (out, Some(serde_json::from_slice(&d).unwrap())),
                Ok(Some(_)) => {}
                Ok(None) | Err(_) => break,
            }
        }
        (out, None)
    }

    #[test]
    fn a_session_runs_a_shell_on_a_pty_takes_input_and_resizes_and_reports_its_exit() {
        let (mut host, t, rx) = start(&["/bin/sh"]);
        let pid = rx.recv_timeout(Duration::from_secs(5)).unwrap().unwrap();
        assert!(pid > 0);
        send(&mut host, KIND_DATA, b"tty; echo env=$SANDREDU_PTY_TEST term=$TERM\n");
        let (out, _) = read_until(&mut host, "env=yes term=xterm-256color", Duration::from_secs(5));
        assert!(out.contains("/dev/pts/"), "{out}");
        assert!(out.contains("env=yes term=xterm-256color"), "{out}");
        let mut size = Vec::new();
        size.extend_from_slice(&123u16.to_be_bytes());
        size.extend_from_slice(&45u16.to_be_bytes());
        send(&mut host, KIND_RESIZE, &size);
        send(&mut host, KIND_DATA, b"stty size\n");
        let (out, _) = read_until(&mut host, "45 123", Duration::from_secs(5));
        assert!(out.contains("45 123"), "{out}");
        send(&mut host, KIND_DATA, b"exit 7\n");
        let (_, exit) = read_until(&mut host, "", Duration::from_secs(5));
        let exit = exit.expect("an exit frame");
        assert_eq!(exit["exit_code"], 7, "{exit}");
        t.join().unwrap().unwrap();
        // the guest closed its end after `exit`
        host.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        assert!(matches!(read_stream_frame(&mut host), Ok(None) | Err(_)));
    }

    #[test]
    fn the_host_leaving_hangs_up_the_session_and_its_command_ends() {
        let (mut host, t, rx) = start(&["/bin/sh", "-c", "trap '' HUP; echo started; sleep 600"]);
        let pid = rx.recv_timeout(Duration::from_secs(5)).unwrap().unwrap();
        let (out, _) = read_until(&mut host, "started", Duration::from_secs(5));
        assert!(out.contains("started"), "{out}");
        let t0 = Instant::now();
        drop(host); // the host closes: SIGHUP is ignored by the command, so its group gets SIGKILL after the grace
        t.join().unwrap().unwrap();
        assert!(t0.elapsed() < HANGUP_GRACE + Duration::from_secs(3), "{:?}", t0.elapsed());
        // reaped: no such process any more
        assert_eq!(unsafe { libc::kill(pid as libc::pid_t, 0) }, -1);
    }

    #[test]
    fn a_command_that_cannot_start_is_answered_as_an_error() {
        let (_host, t, rx) = start(&["/no/such/command"]);
        let r = rx.recv_timeout(Duration::from_secs(5)).unwrap();
        assert!(r.unwrap_err().contains("/no/such/command"));
        t.join().unwrap().unwrap();
    }

    #[test]
    fn frames_larger_than_the_limit_are_refused() {
        let mut buf = vec![KIND_DATA];
        buf.extend_from_slice(&((MAX_STREAM_FRAME as u32) + 1).to_be_bytes());
        assert!(read_stream_frame(&mut &buf[..]).is_err());
        assert!(write_stream_frame(&mut Vec::new(), KIND_DATA, &vec![0u8; MAX_STREAM_FRAME + 1]).is_err());
    }

    #[test]
    fn a_connect_stream_carries_bytes_to_a_local_port_and_ends_when_it_closes() {
        use std::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            s.write_all(b"SSH-2.0-test\r\n").unwrap();
            let mut buf = [0u8; 5];
            s.read_exact(&mut buf).unwrap();
            s.write_all(&buf).unwrap(); // echo, then close
        });
        let (mut host, guest) = UnixStream::pair().unwrap();
        let reader = guest.try_clone().unwrap();
        let writer = Arc::new(Mutex::new(unsafe { File::from_raw_fd(guest.into_raw_fd()) }));
        let (tx, rx) = mpsc::channel();
        let t = thread::spawn(move || {
            serve_connect(port, reader, writer, &move |r| {
                let _ = tx.send(r);
                Ok(())
            })
        });
        assert!(rx.recv_timeout(Duration::from_secs(5)).unwrap().is_ok());
        let (out, _) = read_until(&mut host, "SSH-2.0-test", Duration::from_secs(5));
        assert!(out.contains("SSH-2.0-test"), "{out}");
        send(&mut host, KIND_DATA, b"hello");
        let (out, exit) = read_until(&mut host, "", Duration::from_secs(5));
        assert_eq!(out, "hello");
        assert!(exit.is_some(), "an exit frame when the service closed");
        t.join().unwrap().unwrap();
        server.join().unwrap();
    }

    #[test]
    fn a_connect_to_a_closed_port_is_answered_as_an_error() {
        let (_host, guest) = UnixStream::pair().unwrap();
        let reader = guest.try_clone().unwrap();
        let writer = Arc::new(Mutex::new(unsafe { File::from_raw_fd(guest.into_raw_fd()) }));
        let (tx, rx) = mpsc::channel();
        let t = thread::spawn(move || {
            serve_connect(1, reader, writer, &move |r| {
                let _ = tx.send(r);
                Ok(())
            })
        });
        assert!(rx.recv_timeout(Duration::from_secs(10)).unwrap().is_err());
        t.join().unwrap().unwrap();
    }
}
