# mem-ledger

[中文](README.md) | English

An append-only ledger of claims. It normalizes the memory scattered across
documents, notes, and various AI frameworks into JSONL that can be searched,
traced, and adjudicated.

Zero third-party dependencies. Python 3.11+. The standard library is enough.

```
$ mem search "which port does the gateway use"
0.875  [cl_7a4d163e968d | fact | verified | measured | 2026-11-14 | src=... | agent=me | vis=shared]
       gateway port: 18091
```

## Why this exists

Most AI memory schemes end up as a pile of one-liners. The problems show up
only when you use them, and all three at once:

1. You cannot tell when a claim was true. A port from three years ago looks
   exactly like the port from yesterday.
2. You cannot tell whether it is trustworthy. A sentence the model made up and
   a sentence from an operator's measurement sit side by side.
3. You cannot tell where it came from. A wrong answer cannot be traced back,
   so the only recovery is to start over.

This project does one thing: every memory must carry its source, its date, and
an evidence grade. Contradictions are never overwritten; a claim can only be
explicitly marked as no longer valid.

## Design: one ledger, four layers

```
L0  Evidence     raw session text, original files. Read-only, never modified.
      | importers (each reads its own source, never writes the ledger)
L1  Claims       claims.jsonl / rules.jsonl. The only writable source of truth.
      | derivation
Projections      search index, conflict report, gap lists, HTTP API, MCP.
      | consumption
L2  Working mem  short-lived state with a TTL, recomputed when it expires.
```

To decide which layer something belongs to, ask one question: if it is deleted,
can it be rebuilt?

- If the ledger is deleted it can be rebuilt from L0, so the ledger is the
  source of its projections, but it is not "the source of all memory".
- `overrides.jsonl` (human adjudications) cannot be rebuilt if deleted, so it
  must be backed up on its own.

## Three hard rules

One: facts and instructions are kept apart.
`claims.jsonl` describes "what is true now"; `rules.jsonl` describes "how things
must be done from now on". Mix them in one store and a conflict adjudication
will treat "the daily report must use a local model" and "the daily report
currently uses a cloud model" as a pair of contradictory facts.

Two: append only, never delete.
Contradictions are expressed with `supersede` / `reject` / `stale`, each with a
reason and with history preserved. Human adjudications go into
`overrides.jsonl`, append-only; to undo one, append a reverse adjudication
instead of deleting a line.

Three: process records are not facts.
Documents that describe "what happened in this round" do not enter the ledger.
They would be retrieved as current state, and the reader has no way to tell a
failed attempt from a final conclusion. Such files are excluded by a
self-marking header, not by renaming them.

## Quick start

```bash
git clone https://github.com/jiongbot-hip/mem-ledger.git
cd mem-ledger
cp config.example.toml config.toml
# edit the paths under [paths], and point [importers.docs] dirs at your own markdown

python3 cli.py config --check
python3 cli.py build
python3 cli.py search "what you want to ask"
python3 cli.py stats
```

Install as a command (optional):

```bash
pip install -e .
mem build && mem search "what you want to ask"
```

## Commands

```
mem build   [--report] [--strict]      rebuild the ledger (sole writer of the write path)
mem search  <query> [-k 8] [--as-of D] search; --as-of answers "what did we believe on that day"
mem recall  <query> [-k 8] [--budget N] multi-arm recall: BM25 + same-subject graph + time window, weighted RRF
mem observe [subject] [--top N]        observation profile: current value / proof count / conflicts / history
mem page    <subject> [--out FILE]     render an observation as a standing Markdown page
mem stats                              counts, statuses, evidence, source distribution
mem query   <query>                    substring lookup, not search; just paging through the ledger
mem gaps                               three gap lists: no source / out of bounds / unrecorded
mem report  [--out FILE]               conflict report
mem verify  <id> --basis ...           record an adjudication: I verified this one
mem supersede <old> --by <new> --reason ...  this claim is replaced by a newer one
mem reject  <id> --why ...             this claim itself is wrong
mem stale   <id> --why ...             was true; can no longer be confirmed
mem chain   [id]                       check supersede chains, or inspect one chain
mem show    <id>                       one claim with its evidence span (path:line + excerpt)
mem propose --claim ...                write a claim awaiting adjudication
mem ttl                                report which claims are due for review, by predicate type
mem dream                              propose integrations from conflicts (never applied automatically)
mem eval    --out FILE                 emit predictions for an evaluation set
mem api     [--port 18092]             read-only HTTP interface
mem config  [--check]                  show the current configuration
mem self-test                          the full self-check
```

## Data contract

A claim looks like this:

```json
{
  "id": "cl_7a4d163e968d",
  "scope": "global",
  "subject": "gateway",
  "predicate": "port",
  "value": "18091",
  "claim": "the gateway listens on 127.0.0.1:18091",
  "status": "verified",
  "evidence": "measured",
  "visibility": "shared",
  "agent_id": "me",
  "valid_from": "2026-11-14",
  "captured_at": "2026-11-17",
  "source_refs": [{"kind": "fact", "id": "f_123", "quote": "..."}],
  "revalidate_after": null
}
```

A few fields deserve their own note.

`status` only ever grows: `proposed` (extracted, nobody has verified it),
`verified`, `rejected` (adjudicated wrong), `superseded` (replaced by a newer
claim), `stale` (was true, cannot be confirmed now).

`evidence` is an evidence grade and participates in scoring:
`user` > `measured` > `registry` > `extracted` > `inferred`. What the user said
out loud weighs most; what the model inferred weighs least, and this order is
written straight into the rerank weights.

`valid_from` and `captured_at` are two different things. The first is the date
the fact itself claims to be in effect; the second is the day it was built into
the ledger. Show them together and 1871 undated entries will all display as
"today", leaving readers to believe that date means something.

`visibility` has four levels: `private` / `shared` / `team:<name>` / `global`.
A missing field means unknown, and unknown means deny. This is not
formalism: the rules projection originally did not carry this field, and the
moment the scope gate was added, 41 rules would have been filtered out whole.

## How search works

```
query -> synonym normalization -> Chinese bigram split -> BM25-lite scoring
      -> entity gate (a subject named in the query must also appear in the document)
      -> rerank: 0.65 relevance + 0.25 evidence + 0.10 freshness
      -> answer-type correction: port questions x1.25; phrase fragments x0.85
      -> merge several sources of the same fact
      -> top-k
```

On 2026-11-27 two corrections were added that apply only to specific question
shapes; the parameters live under `[search]`:

- When the query contains port / listen, claims whose body contains a 4- or
  5-digit non-year number are multiplied by `port_boost`. This keeps short
  entries that mention only a service name, and no port, out of first place.
- When a Chinese phrase of three or more characters in the query is recognized
  by the synonym table (say "swap space"), claims that match only a fragment
  (say "space") but not the canonical token (`swap`) are multiplied by
  `fragment_penalty`. This keeps a short entry from beating the entry that
  actually discusses the topic.

Both were found first as a "1 down to 2" regression by the daily gate, then
located by recomputing day by day against historical ledger backups, which
showed the cause was corpus growth rather than a code change. After the fix,
`gate.py check` passes: tuning set MRR 0.774, both held-out sets unchanged
question by question, top1 distinct count unchanged.

Three deliberate designs:

The injected string carries `id / layer / status / evidence / date / source /
agent / visibility`. The reader, human or model, can tell instruction from fact,
and verified from extracted.

Several sources of the same fact are merged at the search layer, never inside
the ledger. Multiple sources saying the same thing is not redundancy; it is
cross-source corroboration, and deleting it from the ledger erases evidence.
Merging happens before top-k is taken, so the freed slots go to the next
entries.

`--as-of 2026-11-01` answers "what the ledger said that day". Storing history
is not the same as being able to query it.

### Optional: multi-arm recall (`mem recall`)

The Hindsight recall path does not replace the default `mem search`;
`mem recall` is a separate path: BM25, a same-subject graph, and a time window
each rank once, then weighted RRF (k=60) fuses them, with small boosts for
freshness / proof count / closeness in time, and finally the list is truncated
to a token budget. Each line carries `arms` (which arms, at which rank), so its
position can be explained. The default search path received its own separate
gate fix on 2026-11-27, described above.

`memlib/timeparse.py` turns "last month / last December / the last three days /
June 2025 / Q2" into date windows; when it cannot recognize the phrase it
returns None instead of guessing. The time arm uses `valid_from` only, never
`captured_at` (the day a claim entered the ledger) posing as the date the event
happened.

`mem observe` / `mem page` are deterministic versions of Hindsight
observations / mental models: per subject they collect the current value, the
number of independent sources, conflicts, and history, without calling an LLM
and without rewriting the source text. Parameters are under `[recall]` (an
optional section; defaults are in `memlib/recall.py`). This is an exploration
of ranking, not a replacement of the default search; changing the default path
still has to pass the evaluation gate.

## Configuration

Everything machine-specific lives in `config.toml`; nothing is hard-coded in the
code. A missing key is an error, never a default. Defaults drift and nobody
notices, and what drifts here affects every search.

Every key in `config.example.toml` carries a note on why it has that value.
Those values were measured on the original corpus, not chosen as a general
optimum. With your own corpus, build your own evaluation set instead of copying
the numbers.

## Interop

`mem api` starts a read-only HTTP service (default `127.0.0.1:18092`) with
tokens bound to agent identities, no write endpoints, and refusal to bind
`0.0.0.0`. GET `/search`, `/rules`, `/claim/<id>`, `/stats`.

For other frameworks to read this ledger, wrap it in MCP. One JSON-RPC message
per line on stdio, exposing four or five read-only tools. That way no native
memory store has to change a single byte; interop means reading the same ledger.

One detail that must hold: a missing identity, a wrong token, or an unreachable
service is always an error, never an empty result. An empty result will be read
by the model as "the ledger really does not have it", which manufactures false
negatives.

## Adding a data source

An importer is just a protocol:

```python
NAME = "my_source"
def run(cfg):
    return [claim_dict, ...], {"total": 100, "imported": 42}
```

Put it in one of two places:

- In the package: `memlib/importers/my_source.py`, discovered automatically, no
  registration needed.
- Outside the package: drop the `.py` into the directory that
  `importers.dir` in `config.toml` points at.

Then set `[importers.my_source] enabled = true`, run `mem build --report` to
see how many claims it imported, and run `mem gaps` to see whether it created
claims without sources.

Importers only read their sources; they never write the ledger. Persisting is
always done by `build` alone, the sole writer of the write path.

One pitfall to avoid: an importer's criterion must never be its own previous
output. If an importer decides what to include by "X is mentioned in the
ledger", then after the first import X is in the ledger, and in the next round
it proves itself deserving of import; the list can only grow.

## What it does not do

Honesty matters more than a feature list. The following are deliberately
missing, not pending:

No bidirectional sync. Two heterogeneous memory stores lose fields every time
you sync them. Interop means reading the same ledger.

No automatic adjudication. Conflicts are reported and proposed only;
`override` requires a human to approve.

No embeddings. At the scale of the whole ledger, a couple of thousand claims,
BM25 plus an entity gate is enough, while vector search would turn "why is this
one first" into an unqueryable black box. Revisit after the scale reaches tens
of thousands.

No multi-user support. There is no account system; identity is mapped from
tokens. For several users, add a layer yourself.

No front end. Output is plain text and JSON.

## Tests

```bash
python3 -m unittest discover -s tests -v   # end to end: build, search, self-check, concurrent writes
python3 cli.py self-test                   # built-in self-check, including negative assertions
```

The self-check prints how many items were skipped. Skipped is not passed. On a
machine without the systemd importer configured, the related assertions are
explicitly marked skipped rather than silently "passing empty".

## License

MIT. See `LICENSE`.

Development details, the module map, and the gate that must be passed before
changing search parameters are in `docs/开发手册.md` (in Chinese).
