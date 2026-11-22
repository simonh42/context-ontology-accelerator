# Validate via Gold Set

Fixes a proposal's ontology so that COA answers a **gold set** of questions
correctly. A sandboxed [kiro-cli](https://kiro.dev/cli/) agent edits the
ontology and its R2RML mappings and tests each edit with a checker that asks the
questions through COA's own Tier-2 NL-to-SQL code. A harness that does not trust
the agent re-checks every candidate itself. The output is the fixed ontology, a
triple-level diff and a report of train and holdout accuracy before and after.

Design: [`docs/design/validate-via-gold-set.md`](../../docs/design/validate-via-gold-set.md).

## What you need

- The proposal's `ontology.ttl` and `r2rml.ttl` (download them from the proposal page,
  or from the proposal's `latest/` prefix in the ontology artifacts bucket).
- A gold set YAML (format below; example in
  [`docs/design/gold-set.example.yaml`](../../docs/design/gold-set.example.yaml)).
- A `target.yaml` naming the database the questions are answered from, with a
  **read-only** login:

  ```yaml
  dialect: postgresql
  executor:
    type: rds-data            # Aurora through the RDS Data API
    cluster_arn: arn:aws:rds:<region>:<account>:cluster:<cluster>
    secret_arn: arn:aws:secretsmanager:<region>:<account>:secret:<read-only-secret>
    database: <database>
    region: <region>
  ```

- AWS credentials (for example `AWS_PROFILE`) that can call Bedrock (the SQL writer
  and embedding models your deployment uses) and the RDS Data API with that secret.
- kiro-cli, logged in (or `KIRO_API_KEY` set), for `validate`.

## Commands

Run from the repository root after `make setup`.

```bash
# Answer the gold set once with the given ontology; no agent
uv run coa-gold-set evaluate --ontology o.ttl --r2rml m.ttl --gold-set g.yaml --target t.yaml

# Fix the ontology
uv run coa-gold-set validate --ontology o.ttl --r2rml m.ttl --gold-set g.yaml --target t.yaml \
  --out runs/my-run --max-sessions 4 --timeout-minutes 60
```

`validate` writes to `--out`:

| Path | Contents |
|---|---|
| `fixed/ontology.ttl`, `fixed/r2rml.ttl` | The best accepted candidate: the fixed ontology |
| `fixed/*.diff` | Every added (`+`) and removed (`-`) triple |
| `report.md`, `report.json` | Per question: verdict before and after, SQL, rows |
| `transcript.log` | The agent's sessions |
| `workspace/`, `harness/` | The agent's working copy, and what it is judged against |

Nothing is uploaded or accepted. To use the fixed ontology, save it to the proposal
and accept the proposal as usual.

## Gold set format

```yaml
version: 1
name: my-gold-set
questions:
  - id: q1                       # letters, digits, _ and -
    question: How many people were told they have high blood pressure?
    answer: 2137
    match: number                # exact | number | set | rows | refusal
    tolerance: 0                 # number, set and rows matches
    split: train                 # train (shown to the agent) | holdout (never shown)
    reference_sql: SELECT ...    # optional, documentation only; never shown to the agent
    notes: ...                   # optional, never shown to the agent
```

| `match` | Passes when |
|---|---|
| `exact` | The result is one row and one of its cells equals `answer` (case-insensitive) |
| `number` | The result is one row and one numeric cell is within `tolerance` of `answer`; a fraction also matches as a percentage |
| `set` | One column of the result holds exactly the values in `answer`, in any order |
| `rows` | The result has as many rows as `answer`, and each expected row matches a distinct result row in any column order |
| `refusal` | The chatbot declines: COA's `NOT_ANSWERABLE_*` refusal, an error, or no rows |

## How a candidate is checked

The checker runs the production accept-time ingest
(`coa_ontology.catalog.ingest.ingest_ontology`) into in-memory stores: an rdflib
dataset stands in for Neptune and a list of documents for OpenSearch. So the
candidate is projected as an accept would project it: the same `coa:isMapped`
markers, the same class documents, real Bedrock embeddings (cached by text). The
production `NLtoSQLStrategy` then answers each question with the same retrieval,
foreign-key expansion, prompts, self-correction and SQL firewall, as a platform
admin, and the SQL runs read-only against the target database.

Differences from a live deployment: no Bedrock guardrail on the SQL-writer call; no
Tier 1 metrics, no Ontop/VKG strategy and no Tier 3 fallback.

A candidate is rejected when it does not parse, adds tier-1 validation errors
(HermiT consistency, SHACL, taxonomy cycles, connectivity) that the input did not
have, or adds literals that contain a gold answer value or six consecutive words of
a question.

## The agent's sandbox

The agent is a workspace-local kiro-cli agent run with `--no-interactive` on the V2
engine. File reads and writes are allowed only inside the workspace, and the only
command it can run is the checker (anchored regex, no pipes or chaining). The
checker reads the questions, the target database and the baseline from a harness
directory outside the workspace, so the agent cannot change what it is judged
against. The harness never trusts the agent's report: it re-checks every candidate
on all questions, train and holdout, and only that result counts.

The checker runs with the credentials of the harness process, because it calls
Bedrock and the database. The agent itself cannot run any other command.

## Troubleshooting

**`AccessDeniedError: Access denied` for every question.** The SQL firewall's Cedar
check found no roles. The checker asks as a platform admin with the shipped seed
policies; if `ROLES_TABLE_NAME` is set in your environment, unset it.

**`gold-set-fixer: shell: ... V3 removes the tool` in `transcript.log`.** kiro-cli ran
the V3 engine, which ignores the agent's command allowlist, so the agent could not
run the checker. The harness passes `--v2`; set `KIRO_CLI_PATH` to a kiro-cli that
supports it.

**`DatabaseResumingException` delays.** An Aurora Serverless v2 cluster with a minimum
of 0 ACU pauses when idle; the executor waits for it to resume (about 15 seconds).
