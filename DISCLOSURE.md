# Disclosure policy

This tool points at other people's production infrastructure. If you publish
measurements of servers you do not operate — a talk, a blog post, a paper, a
leaderboard — you follow this document. It is not advisory.

## Operating rules

These are the defaults in the tool, and they are deliberately awkward to raise.

- **Discovery methods only.** `tools/list`, `prompts/list`, `resources/list`.
  Never `tools/call`. There is no code path in this repository that can invoke a
  tool, and there must never be one.
- **At most 2 requests/second per host.** `--rate` can raise it. Doing so on a
  server you do not operate is on you.
- **A hard budget of 96 requests per server per audit.** A full audit should be
  indistinguishable from a handful of ordinary clients connecting. If the budget
  is hit, the tool records `truncated: true` rather than quietly taking fewer
  samples and reporting as if it took all of them.
- **`Retry-After` is honoured.** 429 and 5xx back off exponentially.
- **A `User-Agent` that identifies the tool and links to the repo**, so an
  operator seeing the traffic can find out what it is in one search.

## Publication rules

1. **Report measurements. Never letter grades, never rankings framed as
   judgement.** "drift_rate 0.15, order_drift, 4 variants across 4 observed
   instances" is a measurement. "This server gets a D" is a judgement, and it is
   not what the data supports. The tool deliberately emits no grades.
2. **Contact the maintainers with their own server's results before publishing.**
   Send them the numbers, the snapshot, and the command that produced it. Allow a
   reasonable response window — 14 days is a floor, not a target — and **include
   any reply or correction in the publication**, in full, not summarized.
3. **Publish the snapshot dataset and the analysis code alongside any figure.**
   `--snapshot DIR` exists for exactly this. A figure without a re-analysable
   snapshot is not publishable under this policy.
4. **If a maintainer disputes a number, re-run and publish the re-run** — even
   when the re-run agrees with you, and especially when it does not. Servers
   change. A number from three months ago is a historical claim, and should be
   labelled as one.
5. **State the framing every time.** The client decides whether to honour
   `ttlMs`. What is measured is whether the server makes caching possible. Never
   phrase a result as "this server broke your cache."
6. **Label projections as projections.** Print the formula, the price, the price's
   source, the date it was retrieved, and the `sessions_per_day` assumption.
   Fake precision will not survive Q&A, and should not.

## Why the second rule matters most

A talk that names servers with numbers is compelling. A talk that names servers
with numbers *and* shows the maintainers were contacted first is unassailable.
The second one is the deliverable. Skipping step 2 to make a deadline converts
good measurement into a cheap shot, and it burns the credibility that makes the
measurement worth anything.

## Reporting a defect in this tool

If you operate a server that this tool measured and you believe the measurement
is wrong, that is a bug report and it takes priority over feature work. Open an
issue with the snapshot directory attached, or email the maintainers if the
snapshot contains anything you would rather not post publicly. A confirmed
measurement bug gets a correction published alongside the original figure.
