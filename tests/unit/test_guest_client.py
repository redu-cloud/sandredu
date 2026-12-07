"""The host side of the guest agent's channel (sandredu/guest_client.py), against a socket pair."""

import json
import socket
import struct
import threading

from sandredu.guest_client import GuestClient


def _frame(obj):
    data = json.dumps(obj).encode()
    return struct.pack(">I", len(data)) + data


def _read_frame(s):
    n = struct.unpack(">I", s.recv(4))[0]
    return json.loads(s.recv(n))


def test_a_close_while_an_event_is_handled_ends_the_event_reader_quietly(monkeypatch):
    # a destroy closed the client while the reader handled an event; its next read hit an assert, and the traceback
    # went into the owner process's log, which was then kept after the destroy
    a, b = socket.socketpair()
    client = GuestClient("/nonexistent")
    client._sock = a
    errors = []
    monkeypatch.setattr(threading, "excepthook",
                        lambda args: errors.append(args.exc_type) if args.thread.name == "guest-events" else None)
    in_handler, closed = threading.Event(), threading.Event()

    def on_event(ev):
        in_handler.set()
        closed.wait(5)

    def guest():
        req = _read_frame(b)
        b.sendall(_frame({"id": req["id"], "ok": True}))
        b.sendall(_frame({"type": "event", "kind": "process.exec"}))

    g = threading.Thread(target=guest)
    g.start()
    reader = client.stream_events(on_event)
    assert in_handler.wait(5)
    client.close()
    closed.set()
    reader.join(5)
    g.join(5)
    b.close()
    assert not reader.is_alive() and errors == [], errors


def _subscribed(monkeypatch):
    """A client whose event stream is open, its guest end, and the exceptions its reader ended with."""
    a, b = socket.socketpair()
    client = GuestClient("/nonexistent")
    client._sock = a
    errors = []
    monkeypatch.setattr(threading, "excepthook",
                        lambda args: errors.append(args.exc_type) if args.thread.name == "guest-events" else None)

    def ack():
        req = _read_frame(b)
        b.sendall(_frame({"id": req["id"], "ok": True}))

    g = threading.Thread(target=ack)
    g.start()
    reader = client.stream_events(lambda ev: None)
    g.join(5)
    return client, b, reader, errors


def test_a_guest_that_sends_garbage_ends_its_event_stream_quietly(monkeypatch):
    # the guest's output is untrusted: a frame that is not JSON, or not an object, ended the reader with a traceback
    for garbage in (b"\xff\xfe not json", b"1", b"[]"):
        client, b, reader, errors = _subscribed(monkeypatch)
        b.sendall(struct.pack(">I", len(garbage)) + garbage)
        reader.join(5)
        assert not reader.is_alive() and errors == [], (garbage, errors)
        client.close()
        b.close()


def test_a_close_wakes_a_reader_waiting_for_the_next_event(monkeypatch):
    # with only a close() the reader waited until the VM was gone
    client, b, reader, errors = _subscribed(monkeypatch)
    client.close()
    reader.join(5)
    assert not reader.is_alive() and errors == [], errors
    b.close()
