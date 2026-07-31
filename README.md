![A barcode-like band of vertical stripes: evenly spaced and teal on the left,
progressively slipping out of alignment and shifting to amber then coral on the
right — a byte-stable catalog degrading into a drifting one.](banner.png)

# mcp-prefix-drift

**Every time your agent connects to an MCP server, that server's tool catalog is
sent to the model. If the catalog comes back byte-for-byte identical, the model
provider bills it at the cheap cache-read rate. If a single byte moved, the whole
catalog is billed again at full price — and the client can do nothing about it,
because the server chose those bytes.**

This tool measures whether a server's catalog is byte-stable, how heavy it is,
and what that combination costs. It only reads: `tools/list`, `prompts/list`,
`resources/list`. It never calls a tool.

One command, one output block, one number:

```console
$ prefixdrift audit https://mcp.example.com/mcp --samples 20 --connections 4
```

```
────────────────────────────── example-docs ──────────────────────────────
url                  https://mcp.example.com/mcp
MCP-Protocol-Version 2026-07-28

Prefix stability
┏━━━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━━━━━━┓
┃ method     ┃ items ┃ ok/samples ┃ variants ┃ drift_rate ┃ classification┃
┡━━━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━━━━━━┩
│ tools/list │    31 │      20/20 │        4 │      0.150 │ order_drift   │
└────────────┴───────┴────────────┴──────────┴────────────┴───────────────┘

tools/list: not byte-stable: same tools, different array order, so a caching
client cannot reuse its prefix.
drift_rate = (unique_digests - 1) / samples = (4 - 1) / 20 = 0.150

tools/list by observed instance
  x-served-by=web-1   5 samples  1 variant   internally stable: yes
  x-served-by=web-2   5 samples  1 variant   internally stable: yes
  x-served-by=web-3   5 samples  1 variant   internally stable: yes
  x-served-by=web-4   5 samples  1 variant   internally stable: yes
finding  each observed instance is internally stable but they disagree with
         each other.

Catalog weight (tool bloat): 18,400 tokens across 31 tools, schema_share 71.2%

Projected monthly re-billing
  claude-opus-5    $3,726.00
  0.1500 (drift_rate) x 1000 (sessions/day) x 30 (days) x 18400 (catalog
  tokens) x ($5.00 - $0.50)/MTok = $3,726.00/month
```

> **The output above is illustrative, not a measurement of a real server.** No
> third-party server is named with numbers in this README. Real measurements are
> published only through the process in [DISCLOSURE.md](DISCLOSURE.md) — which
> means the maintainers were contacted first and their reply is included. To
> reproduce a real figure yourself, point `prefixdrift audit` at a server you
> operate, or run it against the fixture server in `tests/fixture_server.py`,
> which reproduces every defect above on demand.

## Why this exists

Prompt caching turned a formatting detail into a bill. A tool catalog is just
text sitting at the front of the prompt, and providers charge roughly ten times
less for a prefix they have already seen. The condition for that discount is
brutally simple: the bytes must be identical. Not equivalent — identical.

```mermaid
flowchart LR
    A["Agent opens a session"] --> B["tools/list"]
    B --> C{"Same bytes<br/>as last time?"}
    C -->|"yes"| D["Prefix reused<br/>catalog billed at cache-read rate"]
    C -->|"no"| E["Prefix cache misses<br/>whole catalog re-billed at full rate"]
    E --> F["Paid again, every session,<br/>for a catalog that did not change<br/>in any way the model can use"]
```

The uncomfortable part is who controls that. Not the client, which can only hash
what it is given. The **server** decides whether its tool array comes out in the
same order twice, whether a canary rollout swaps a schema mid-afternoon, whether
two replicas agree. A client author can do everything right and still pay full
price forever.

So the question worth asking is not *"is my cache working?"* but *"does this
server make caching possible at all?"* — and until now nothing answered it. MCP
inspectors check conformance: does the server speak the protocol correctly? A
conformant server can be perfectly unstable. The 2026-07-28 revision made the gap
official by adding `ttlMs` and `cacheScope` to list results: caching became a
thing servers are expected to declare, which means it became a thing worth
measuring.

Running it against real servers has already turned up things nobody was
tracking: a catalog on a major host that changes for roughly one session in
twenty because a feature flag is being rolled out, a game server permuting its
resource array on every request, and — across every server measured so far — not
one emitting the new cache hints at all.

The whole design follows from one rule: **a measurement that overstates itself is
worth less than no measurement.** That is why failed samples print their reason,
why a run with one usable sample refuses to say `stable`, why every projection
prints its own formula, and why nothing here can call a tool.

## The honest framing

**The client decides whether to honour `ttlMs`.** This tool measures whether a
server *makes caching possible*, not whether caching is happening in any
particular client. It will never tell you that a server broke your cache,
because it cannot know that. It tells you that a server's catalog is not
byte-stable, so a caching client cannot reuse its prefix.

**Cost projections are a model, not a measurement.** Every projection prints its
formula with the substituted values next to it, along with the price it used,
where that price came from, and when it was retrieved. Disagree with the
assumptions, not with a bare dollar figure. The `sessions_per_day` input is
yours to supply; the default of 1000 is arbitrary and always printed.

The caveat is a credibility asset. It is stated here, in `--format md`, in
`--format table`, and in the JSON payload.

## Terminology

> *Prefix drift* — when a server's `tools/list` response is not byte-stable
> across calls or replicas, so a caching client cannot reuse its prompt prefix
> and re-pays for the whole catalog.

That is the term this project is named after, and it is the only word used for
the phenomenon — in output labels, in flag names (`--fail-over-drift`), in issue
templates, in commit messages. There are deliberately no synonyms.

The other half of the problem is *catalog weight*, and it already has a name:
**tool bloat**. That term is used as-is and credited as prior art. The
contribution here is naming the half that had no name.

## What it measures

Two avoidable mechanisms by which a remote MCP server costs its clients money:

1. **Prefix drift.** A `tools/list` response that is not byte-stable across
   calls or replicas invalidates a caching client's prompt cache on every
   reconnect, so the whole tool catalog is re-billed at the full input rate
   instead of the cache-read rate.
2. **Catalog weight.** Oversized descriptions and schemas that sit in every
   request's context window whether the model uses them or not.

### Five ways a catalog can move

"Byte-stable" is not one question. A catalog can be rock-solid along one axis and
fall apart along another, and each axis needs its own sampling to be seen at all.
Every one of these was added because a real server exposed the blind spot.

```mermaid
flowchart TD
    Q["Does the catalog change...?"]

    Q --> A["between two requests<br/>default sampling"]
    Q --> B["between two replicas<br/>--connections N"]
    Q --> C["between two reconnects<br/>--session-per-sample"]
    Q --> D["between two callers<br/>identities: in the manifest"]
    Q --> E["between today and tomorrow<br/>prefixdrift watch"]

    A --> A1["unordered map, per-request flag"]
    B --> B1["replicas disagree behind a load balancer"]
    C --> C1["catalog resolved once at initialize"]
    D --> D1["tools filtered by scope, plan or account"]
    E --> E1["deploy, rollout, feature flag"]
```

The first two are what a plain `audit` sees. The third needs each sample to be a
real reconnect. The fourth needs the same URL probed as several callers. The
fifth cannot be seen in one run at all, however long you sample — it needs a
journal across runs.

Drift events are classified, because the classes differ enormously in how hard
they are to fix:

| class | meaning |
| --- | --- |
| `stable` | one digest throughout |
| `order_drift` | same set of tools, different array order — usually an unordered map or inconsistent replicas. Cheapest to fix, most expensive to ignore. |
| `content_drift` | names, descriptions or schemas actually differ |
| `count_drift` | different number of tools — feature flags, per-request filtering |
| `insufficient_samples` | fewer than two samples came back with a catalog, so there was no pair to compare. Not a stability result: read the failed-sample reasons the run prints and re-run. |

A sample that fails is data, not noise. Every run prints `ok/samples`, and any
run with failures prints each failure reason with its count — `--format csv`
carries `failed_samples` and `top_failure_reason`. A server that answers one
call in twenty must never read like a server that answered all twenty
identically.

### What a sample is, and what the default mode cannot see

By default the tool opens `--connections` sessions once and reuses them for
every sample. A sample is therefore a request on a live session, **not** a
reconnect. A server that resolves its catalog at `initialize` — feature flags
read once, tools filtered by the token's scopes — returns identical bytes for
every sample on that session and is reported `stable`, while a client that
reconnects each session re-pays for the whole catalog.

`--session-per-sample` opens and closes a session per sample, which makes each
sample a real reconnect and that drift visible. It costs two extra requests per
sample (`initialize` plus the initialized notification), so with the default
96-request budget expect roughly 19 samples over three list methods; the run
warns before collecting if the budget cannot cover `--samples`. `--connections`
is ignored in this mode — every sample already opens its own connection.

The fixture server has a `session_drift` mode reproducing exactly this, and two
tests pin both halves: default mode reports `stable`, `--session-per-sample`
reports `order_drift`, same server.

Order drift usually appears **only** behind a load balancer — a single local
instance will look perfectly stable. `--connections 1` therefore cannot see
replica disagreement at all, and the default of 4 exists for that reason. So the
tool opens
`--connections` independent connections rather than reusing one, attributes each
sample to the instance that served it, and reports drift both overall and
grouped by instance. "Each replica is internally stable but they disagree with
each other" shows up as its own finding — it is the most common and most costly
pattern.

## How a measurement is produced

```mermaid
flowchart LR
    P["probe<br/>N samples over M sessions<br/>2 req/s, 96-request budget"]
    P --> C["canonical bytes<br/>no key sorting<br/>no array reordering"]
    C --> H["sha256 per sample"]
    H --> V["group into variants<br/>classify each difference"]
    V --> R["report<br/>+ labelled projection"]
    P --> S["snapshot<br/>every raw response"]
    S --> O["prefixdrift report<br/>offline, no network"]
    O --> R
```

The load-bearing box is the second one. Canonical serialization here preserves
JSON key order and array order exactly as received, because *that is the
measurement*: sorting the keys would quietly repair the very defect being looked
for and make every server on earth look stable. There is a regression test that
fails if anyone ever adds `sort_keys=True`.

The snapshot path matters just as much. Any figure this tool produces can be
re-derived later from stored bytes with no second visit to anyone's
infrastructure — which is what makes a published number arguable instead of
merely asserted.

## What it is not

**This is not a conformance or compliance checker.** That space is already
occupied by the official [MCP Inspector](https://github.com/modelcontextprotocol/inspector)
and by [`@yawlabs/mcp-compliance`](https://www.npmjs.com/package/@yawlabs/mcp-compliance),
among others. There are no protocol tests here, no lifecycle tests, no letter
grades and no pass/fail spec matrix. Also out of scope: any caching proxy or
gateway (this is diagnostic only), fixing servers or rewriting their
descriptions, and a web UI.

**It never calls a tool.** Read-only discovery methods only — `tools/list`,
`prompts/list`, `resources/list`. There is no code path in this repository that
can emit `tools/call`.

The single question it answers: *is this server cache-friendly, and what does
its catalog cost?*

## Install

```console
$ uvx mcp-prefix-drift audit https://mcp.example.com/mcp
```

Zero install. Or, for development:

```console
$ uv venv && uv pip install -e ".[dev]"
$ pytest
$ ruff check src tests
```

## Usage

```
prefixdrift audit <url> [options]        # single server
prefixdrift campaign <servers.yaml>      # batch
prefixdrift report <snapshot-dir>        # re-analyse offline, no network
prefixdrift watch <servers.yaml> --journal DIR   # one tick, then exit
prefixdrift watch-report DIR             # what changed between ticks
```

| option | default | |
| --- | --- | --- |
| `--samples N` | 20 | sequential `*/list` calls per method |
| `--connections N` | 4 | independent connections, for replica sampling |
| `--session-per-sample` | off | reconnect for every sample (see above); ignores `--connections` |
| `--name NAME` | the URL | label for this server in the output |
| `--interval MS` | 500 | delay between samples |
| `--header K=V` | — | repeatable, for auth |
| `--auth-env VAR` | — | read a bearer token from the environment |
| `--snapshot DIR` | — | write raw responses for reproducibility |
| `--format` | `table` | `table` \| `json` \| `md` \| `csv` |
| `--out FILE` | stdout | |
| `--pricing FILE` | `pricing.toml` | |
| `--sessions-per-day N` | 1000 | projection assumption, always printed |
| `--timeout MS` | 30000 | |
| `--tokens` | `auto` | `auto` \| `api` \| `estimate` \| `off` |
| `--token-model` | `claude-opus-5` | whose tokenizer `count_tokens` uses |
| `--request-budget N` | 96 | hard cap on requests to one server |
| `--rate N` | 2.0 | requests/second per host |
| `--instance-header NAME` | auto | response header to group replicas by |
| `--fail-over-drift RATE` | off | exit 3 above this drift rate |
| `--ca-bundle FILE` | system trust | extra CA PEM to trust (see below) |
| `--insecure` / `-k` | off | skip TLS verification (see below) |
| `--model NAME` | all in file | pricing model(s) to project, repeatable |
| `--verbose` | off | debug logging to stderr |

Structured logs go to stderr and results go to stdout, so `| jq` works.

### Behind a TLS-inspecting proxy

On a corporate network (Zscaler, Netskope, a MITM gateway) the audit fails at
`initialize` with:

```
unreachable: TlsVerificationError: TLS certificate verification failed for ...
CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate
```

The proxy re-signs the connection with a root CA that Python's bundle does not
trust. Two ways out, in order of preference:

```bash
prefixdrift audit https://host/mcp --ca-bundle /path/to/corp-root-ca.pem   # trust the proxy CA
prefixdrift audit https://host/mcp --insecure                              # skip verification
```

`--ca-bundle` also accepts a directory of hashed certs. Both flags work on
`campaign` too, and they are mutually exclusive.

If the proxy CA is already in the OS trust store, point at it — Linux/WSL
usually has `/etc/ssl/certs/ca-certificates.crt`, and macOS keychain exports
work too. `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` are honoured when set, so an
already-configured shell needs no flag at all (`httpx` verifies against
`certifi` and ignores those variables by default; this tool does not).

Either way the measured bytes come from whatever terminates TLS, which is the
proxy — it is the proxy's response body you are hashing, not the server's. That
is usually harmless for drift (proxies forward the body untouched) but it does
change headers, so replica attribution via `x-served-by` / `cf-ray` may be lost.
When TLS handling is non-default, the snapshot manifest records `tls_verify` and
`tls_ca_bundle` so a reader knows the chain of custody. Do not publish a finding
measured through `--insecure`; re-measure from an unproxied network first.

A certificate verification failure is never retried — the chain will not become
trusted on attempt two, so it costs one request out of the budget.

### Exit codes

`audit` exits **0** even on catastrophic drift. This is a measurement tool, not
a gate. `--fail-over-drift` exists for anyone who wants CI behaviour, and it is
off by default.

| code | meaning |
| --- | --- |
| 0 | measurement completed |
| 2 | server unreachable |
| 3 | `--fail-over-drift` threshold exceeded (opt-in only) |

`campaign` always exits 0: one dead target must not fail a batch run. So do
`watch` and `watch-report`: a tick that found a server down is a journal entry,
not a failed command.

### Token counting

Catalog tokens are counted with the Anthropic `count_tokens` endpoint, handing
the tools to the `tools` parameter exactly as a client would and subtracting a
no-tools baseline. That makes the headline figure the *billable marginal cost of
attaching this catalog*, not an estimate of a serialized blob. Results are
cached by content hash, so identical content is never re-counted.

With no credentials available the tool falls back to a crude offline estimate
and labels every figure `offline-estimate` in every output format. It never
presents an estimate as a measurement.

### Snapshots and offline replay

`--snapshot DIR` writes every raw response, plus a manifest recording the tool
version, the spec version, timestamps and all assumptions.
`prefixdrift report DIR` then reproduces the entire analysis with no network
access at all. This is a hard requirement, not a convenience: the dataset behind
any published figure must be re-analysable without touching third-party
infrastructure a second time. There is a test asserting that `report` over the
same snapshot is byte-identical twice.

### Campaign mode

```yaml
servers:
  - name: example-docs
    url: https://mcp.example.com/mcp
    auth_env: EXAMPLE_TOKEN   # optional
    notes: optional free text
defaults:
  samples: 20
  connections: 4
```

The `defaults:` block fills in what you did not pass on the command line. An
explicit flag always wins over the manifest, which always wins over the built-in
default — so `--samples 3` against a manifest saying `samples: 9` takes three.

At most two servers are probed concurrently, and samples are never parallelised
against a single server. Unreachable servers are recorded as
`status: unreachable` and the run continues. Output is `report.md`,
`results.csv`, `results.json` and a run `manifest.json`, plus a snapshot of every
raw response under `snapshots/<name>/<iso8601>/`.

### Identities: the same server, different callers

Byte-stability is a claim about one caller. A server can be perfectly stable for
everyone and still serve each identity a different catalog — tools filtered by
scope, by plan, by account. That costs a *shared* prefix cache everything and a
*per-identity* cache nothing, which is a different finding from drift and is
reported as one.

```yaml
servers:
  - name: huggingface
    url: https://huggingface.co/mcp
    identities:
      - name: anonymous            # no auth_env: a deliberate anonymous caller
      - name: member
        auth_env: HF_MCP_TOKEN
      - name: tenant-b
        headers: { X-Tenant: b }
```

Measured against `https://huggingface.co/mcp`: 4 tools anonymous, 6 as a signed-in
member, each byte-stable for its own caller.

The identities of one server are probed **in sequence**, never in parallel: they
all hit the same host, and the 2 req/s cap applies to hosts, not to manifests. An
identity without `auth_env` inherits no credentials from the server entry. Each
identity gets its own dataset under `snapshots/<name>-<identity>/`, because a
figure comparing identities is not re-analysable if only the first one was kept.
`--format csv` carries `identities_observed` and `identity_disagreement`.

## Watch mode: stability between runs

An audit samples over seconds, so it sees drift per request and per replica and
nothing else. A catalog rewritten by a deploy, a feature flag or a staged
rollout is byte-stable inside every single burst and still costs a caching
client its prefix. That window is hours to days long, which is the wrong shape
for a process that has to stay alive.

So nothing stays alive. `watch` takes one short burst, appends what it saw to an
append-only journal, and exits:

```
prefixdrift watch servers.yaml --journal watch-journal --samples 3
prefixdrift watch-report watch-journal
```

Scheduling belongs to cron or a systemd timer — a crash or a reboot costs the
ticks that were not taken, nothing more:

```
17 * * * * cd /srv/prefixdrift && prefixdrift watch servers.yaml --journal watch-journal
```

The journal is `journal.jsonl`, one line per server and method per tick, plus
`payloads/<digest>.json` written once per distinct catalog — so a change found
months later can still be diffed byte for byte without a second visit to anyone's
infrastructure.

`watch-report` counts runs in **ticks, not hours**. A journal is only as regular
as whatever schedules it; converting to wall-clock would invent a precision the
data does not carry. Drift observed *inside* a tick is recorded separately as
`intra_tick_drift_rate`, so a burst that was already unstable is never read as a
change between ticks.

## Politeness

Non-negotiable, and enforced by defaults that are awkward to raise:

- discovery methods only, never `tools/call`
- at most 2 requests/second per host
- a `User-Agent` identifying the tool and linking to this repo
- `Retry-After` is honoured
- a hard budget of 96 requests per server per audit

The rate limiter is keyed by **host**, shared across every connection, every
identity and every server entry pointing at it — raising `--connections` or
listing more identities never raises the request rate one host sees.

Two features multiply *total* traffic even so, and they say what they cost:
`identities` runs one audit per identity (sequentially, one budget each), and
`watch` is meant to run on a schedule, so its traffic is whatever you multiply
one tick by. A tick defaults to 3 samples for that reason.

A full audit should be indistinguishable from a handful of ordinary clients
connecting. If you are publishing measurements of servers you do not operate,
read [DISCLOSURE.md](DISCLOSURE.md) first and follow it.

## Credits

Built by [Antonin Brugnot](https://github.com/antoninBr), heavily caffeinated,
who supplied the idea, the direction and the stubbornness to keep asking whether
the numbers were actually true — which is how most of the bugs in this list got
found.

Paired with Claude (Opus 5) on the grunt work: transport plumbing, the drift
classifier, the test suite, and the unglamorous business of being told to prove
it again.

Every commit carries a `Co-Authored-By` trailer, so the split is in the history
rather than only in this paragraph.

## Spec target

MCP revision **2026-07-28**, which added `ttlMs` and `cacheScope` to
`tools/list`, `prompts/list`, `resources/list` and `resources/read`, plus a
deterministic ordering requirement on list results. That revision is what makes
prefix drift measurable at all.

Servers on older revisions are still worth measuring. Absence of `ttlMs` is
reported as a finding, not an error, alongside the `MCP-Protocol-Version` the
server actually responded with.

2026-07-28 is what every `initialize` asks for, not what the tool insists on. A
server that negotiates down gets a second `initialize` on its own version, and
the version actually used is printed on every result. That fallback exists
because some servers bind the session to the version the *client asked for* and
answer `400 invalid session` to every later request carrying the version they
negotiated back — spec-correct clients get locked out, and the audit would
otherwise report a healthy server as unreachable. It costs one extra request,
only against servers that negotiate down.

Transport is Streamable HTTP. The deprecated HTTP+SSE two-endpoint transport is
not implemented.
