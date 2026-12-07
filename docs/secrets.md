# Secrets bound to hosts (design)

Status: design, 2026-11-22. Built in the commits that follow this note;
what was measured is in RUNLOG.

## What is asked

A sandbox uses an API key (an LLM provider's, a Git host's) without the key ever entering the sandbox: the guest
holds a placeholder, and the per-sandbox egress proxy (`sandredu/shim/egress.py`), which already sees every guest TCP
connection with its SNI or Host, swaps the placeholder for the secret on the way to the one host the secret is bound
to. For such a host the proxy terminates TLS with a per-sandbox CA the guest trusts, replaces the placeholder (for
example in an `Authorization` header) and re-encrypts upstream with full certificate verification. Every other host
stays spliced and untouched. The secret never enters the guest and never reaches a log or the event log.

## The API

- At create: `"secrets": [{"name": "ANTHROPIC_API_KEY", "value": "sk-...", "hosts": ["api.anthropic.com"]}]`, at
  most 16 secrets, each bound to 1 to 16 host names (exact names, no wildcards, no addresses).
- While it runs: `POST /v1/sandboxes/{id}/action` `{"action": "secrets", "secrets": [...]}` replaces them (an empty
  list removes them). Policy `sandredu:sandbox:secrets` (default admin or member).
- The sandbox's view lists `secrets: [{"name", "hosts"}]`, never a value. The database keeps names and hosts only;
  the values travel API, agent (data path), owner process, and live in the owner process's memory only, but for a
  host's maintenance (below, "Kept through a host's maintenance").

`name` is the env variable the guest gets the placeholder in (`[A-Z_][A-Z0-9_]*`, not one the create's `env` sets);
`value` is printable ASCII without CR, LF or NUL (it goes into a header), at most 8 KiB.

## In the guest

The guest gets, in the env every command starts with (`/run/sandredu-env`, rewritten by the owner process):

- `<name>=sandredu-ph-<32 hex>`: a placeholder, random per sandbox and secret, kept when the secrets are replaced so
  running programs keep working after a rotation;
- `NODE_EXTRA_CA_CERTS=/etc/sandredu/secrets-ca.pem`, and, where the guest has a system CA bundle, `SSL_CERT_FILE`
  and `REQUESTS_CA_BUNDLE` pointing at it.

The sandbox's CA certificate (never its key) is written to `/etc/sandredu/secrets-ca.pem` and appended, between
marker lines, to the system bundles the guest has (`/etc/ssl/certs/ca-certificates.crt`, `/etc/pki/tls/certs/
ca-bundle.crt`, `/etc/ssl/cert.pem`). Clients with a store of their own (Java's keystore, rustls with webpki roots)
do not trust it: their TLS to a bound host fails, and the secret is not sent (fail closed).

## In the owner process

- The CA: an EC P-256 key made in the owner process when secrets are set, never written anywhere (but for a host's
  maintenance, below), with a certificate whose Name Constraints permit only the bound host names (critical), so even
  its key would not sign for any other name. A new CA at each change of secrets. Leaf certificates per bound host,
  signed by it, valid a day.
- The CA's certificate is valid 400 days and made again with the same key, name and constraints once 370 or fewer of
  its days are left, so every 30 days (decision D20, a sandbox with no end): written into the guest as at a change of
  secrets (`secrets-ca.pem` and the system bundles), then named in the leaves' chains, and logged as
  `secrets.ca_renewed`. A program that loaded the certificate before (Node reads `NODE_EXTRA_CA_CERTS` once, at its
  start) keeps trusting every leaf made after (same issuer, same key) until that certificate's own end: at least 370
  days from its start. Checked every hour and after every resume or wake; only while the VM runs (the guest takes the
  files). Code: `Authority.renew_due`, `renewed`, `use`, `Shim._renew_secrets_ca`; unit tests with real TLS handshakes
  in `tests/unit/test_secrets_ca.py`.
- A guest connection is intercepted only when all hold: TLS (the peeked ClientHello), port 443, its SNI the name the
  proxy verified for the destination (`EgressProxy._check_name`: the name resolves in the sandbox's resolver and the
  connection goes to one of its addresses), that name bound to a secret, and the connection allowed by the platform's
  deny list and the sandbox's rules (logged as every connection). Anything else is spliced as before.
- Guest side: TLS 1.2 or later with the leaf certificate, ALPN `http/1.1` only (an HTTP/2-only client fails: gRPC is
  not covered). Upstream: a new connection to the verified address, TLS with the host's system CA store, the bound name
  checked against the certificate (`CERT_REQUIRED`, `check_hostname`), ALPN `http/1.1`.
- Requests are read as HTTP/1.1 and only their header values are rewritten: each placeholder of a secret bound to this
  host is replaced by the value. The request line (path and query) is never rewritten; placeholders of secrets bound
  to other hosts are left as they are. A request is refused, and the connection closed, when its `Host` is not the
  bound name (no domain fronting through a CDN that routes by `Host`), its target is not origin-form, it is not
  HTTP/1.1, its headers are over 64 KiB, it folds header lines, a CR or LF stands anywhere but in a CRLF line end (in
  the request line, a header, a chunk size line or a trailer), or its framing is ambiguous (`Transfer-Encoding` with
  `Content-Length`, two different lengths, a `Transfer-Encoding` other than chunked), and `CONNECT` is refused: a
  parser upstream that took a bare LF as a line end would frame the requests differently, and could read a rewritten
  header as the body of a request the host echoes back (security review, finding 1). After an `Upgrade` request the
  rest of the connection is copied as it is, unrewritten.
- An intercepted connection closes after 300 s without a byte either way (a spliced one after an hour).
- Responses are copied as they are.
- The event log: `secrets.set` (names and hosts), and for an intercepted connection its `egress.connect` says
  `intercepted: true` and the secret names bound to the host; its `egress.close` the number of requests and how many
  placeholders were replaced. Never a value, never a header. Errors are logged in fixed words (`egress.error`).

## Kept through a host's maintenance

Before a host's sandredu_vmm is recreated or the host rebooted on purpose, its sandboxes are saved to its disk and
restored after (decision D20, "Save and restore"; operator guide, section 3). The values and the CA's key cannot stay
in a process across that, so the save writes them, with the placeholders and the CA's certificate, into the sandbox's
`saved.json` on the host (mode 0600, root's state directory, beside the memory file that holds the guest's own memory),
and the restore reads them back and removes the file; a delete during the maintenance removes it with the sandbox's
directory. The restored owner process has the same CA (same key, same certificate), so programs in the guest that
trusted it go on trusting it. Before D20 the values and the key were never written anywhere; this was allowed on
2026-12-01 (decision D21).

## What this does not protect

- A bound host that echoes a request header back (an error page that quotes `Authorization`) shows the secret to the
  guest. Bind secrets only to the API hosts they are for.
- A guest can use the secret through the bound host as much as the host allows: that is the point. It cannot read
  it, take it elsewhere, or send it in clear.
- A secret given in the create's `env` is not one of these: it is in the guest.

## Not covered

- HTTP/2 and gRPC to bound hosts; HTTP/1.0 keep-alive quirks are passed as HTTP/1.1 parsing reads them.
- Secrets in query strings or bodies.
- A fork or a sandbox made from a snapshot starts without secrets (they are in no snapshot); its create gives them
  again.

## Security review (2026-11-22, of 118efbb)

An adversarial review found the value going only to verified addresses of the bound name, the CA's key never
leaving the owner process, the name constraints enforced by OpenSSL, and no value in the database, a log, the event
log or the guest's files. One high finding, fixed with regression tests (`tests/unit/test_secrets.py`), which fail
on 118efbb and pass after:

1. High: the rewriter framed requests on CRLF only; a bare LF in a header (or the request line, a chunk size line, a
   trailer) made an upstream that accepts bare LF end the headers earlier and read the rewritten `Authorization` line
   as the body of the request, which a host that echoes request bodies returned to the guest (reproduced through the
   proxy with h11 and Python's http.server as the upstream). Every bare CR or LF is now refused, and HTTP/1.0.

Hardening from it: intercepted connections close after 300 s idle (above). From the SSH review (`docs/ssh.md`,
finding 5, the same code): the action `secrets` on a suspended sandbox waited 120 s for a wake that needed this
request's own take of the row, then answered 409; the wake now runs before the take
(`test_a_suspended_sandbox_wakes_for_its_secrets`). Left as it is (reported): the values go
from the API to the agent as the arguments of a data path call (HMAC-signed; over TLS where the data path is), or
over RPC when the API's data path is not direct, where an operator who turns oslo.messaging's debug logging on would
see them.
