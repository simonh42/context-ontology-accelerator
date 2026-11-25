# Validate via Gold Set

Updates a proposal's ontology so that COA answers a **gold set** of questions
correctly. A sandboxed [kiro-cli](https://kiro.dev/cli/) agent edits the
ontology and its R2RML mappings and tests each edit with a checker that asks the
questions through COA's own Tier-2 NL-to-SQL code. A harness that does not trust
the agent re-checks every candidate itself. The output is the updated ontology, a
triple-level diff and a report of train and holdout accuracy before and after.

Design: [`docs/design/validate-via-gold-set.md`](../../docs/design/validate-via-gold-set.md).

In a deployment, the proposal page's **Validate via Gold Set** button runs the same
harness as a Fargate task (`python -m coa_gold_set.worker`, built from this
directory's `Dockerfile`); see "In the console" in the design doc, including the
one-time step of putting a kiro-cli API key in `gold-set/{prefix}-{env}/kiro-api-key`.
This README covers the CLI.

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

# Update the ontology
uv run coa-gold-set validate --ontology o.ttl --r2rml m.ttl --gold-set g.yaml --target t.yaml \
  --out runs/my-run --max-sessions 4 --timeout-minutes 60
```

`validate` writes to `--out`:

| Path | Contents |
|---|---|
| `fixed/ontology.ttl`, `fixed/r2rml.ttl` | The best accepted candidate: the updated ontology |
| `fixed/*.diff` | Every added (`+`) and removed (`-`) triple |
| `report.md`, `report.json` | Per question: verdict before and after, SQL, rows |
| `transcript.log` | The agent's sessions |
| `workspace/`, `harness/` | The agent's working copy, and what it is judged against |

`validate` uploads and accepts nothing. To use the updated ontology, save it to the
proposal and accept the proposal as usual.

Give the agent reference documents with `--docs DIR` (text files: `.md`, `.txt`,
`.csv`, `.json`, `.yaml`, `.ttl`, `.html`). They are copied into the workspace's
`docs/`. Use this when the physical names say nothing and the meaning lives in a
codebook or data dictionary.

## Confirming on the real path

`confirm` checks an updated ontology against the deployment itself, in a throw-away
namespace, so nothing about your real namespaces changes:

1. creates a scratch namespace (`gold-set-<time>`);
2. adds it to the credential secret's `<prefix>:namespace` tag (registration needs it);
3. registers the same database, and waits for the scan and enrichment;
4. approves the source and induces a proposal;
5. replaces the proposal's ontology and R2RML with the updated ones (pointed at the scratch
   namespace and source), and accepts it;
6. asks every gold question through `POST /namespaces/{id}/query`: the full tier
   cascade, with guardrails;
7. restores the secret's tag and deletes the namespace (also when a step fails).

```bash
uv run coa-gold-set confirm --ontology runs/x/fixed/ontology.ttl --r2rml runs/x/fixed/r2rml.ttl \
  --gold-set g.yaml --config confirm.yaml --out runs/x/confirmation.json

# or at the end of a validate run
uv run coa-gold-set validate ... --confirm confirm.yaml
```

`confirm.yaml`:

```yaml
api_url: https://<api-id>.execute-api.<region>.amazonaws.com/prod   # the api stack's ApiEndpoint
token_file: ~/.coa/id-token        # an ID token from the web app client (UserPoolClientId)
owner_email: <namespace owner email>
jdbc_configuration:                # as in CreateSource; the same database the gold set uses
  engine: POSTGRESQL
  host: <host>
  port: 5432
  databaseName: <database>
  credentialSecretArn: <read-only secret ARN>
  schemaFilter: public
secret_tag_prefix: coa             # the deployment's resource_prefix
region: <region>
keep_namespace: false              # true keeps the scratch namespace for inspection
```

The token file is read on every request, so you can refresh it during a long run; keep
it readable only by you (`chmod 600`). The AWS credentials in effect need
`secretsmanager:DescribeSecret`, `TagResource` and `UntagResource` on the secret. A run
takes about 10 to 20 minutes, mostly scan, enrichment, induction and accept.

The query endpoint is REST, which API Gateway cuts off at 29 seconds; a question that
falls through to Tier 3 synthesis can time out and is scored as a failure.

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

**`confirm` fails at registration with a 400 about the namespace tag.** The scratch
namespace could not be added to the secret's tag: the tag already lists six namespaces
(the maximum), or `secret_tag_prefix` is not the deployment's resource prefix.

**`confirm` reports `could NOT restore the secret's namespace tag`.** Put the tag back by
hand. The step that added the scratch namespace records the original value
(`... tag (was: '<value>')`) in the output and in `confirmation.json`.

**`DatabaseResumingException` delays.** An Aurora Serverless v2 cluster with a minimum
of 0 ACU pauses when idle; the executor waits for it to resume (about 15 seconds).

## Measuring how much the ontology contributes

A score on a public dataset mixes what the ontology says with what the SQL-writing model already knows. Two commands separate them.

```bash
# Re-answer the gold set with degraded copies of one ontology.
uv run coa-gold-set ablate --ontology o.ttl --r2rml m.ttl --gold-set g.yaml --target t.yaml \
  --levels bare,labels,full --out ablation.json
```

| Level | What the SQL writer sees |
| --- | --- |
| `bare` | Physical table and column names as labels. No comments, alternative labels or value lists. The null baseline. |
| `labels` | The ontology's labels and alternative labels, no descriptions or value lists. |
| `full` | The ontology unchanged. |

Only annotations are removed; classes, properties, domains, ranges and the R2RML are untouched. The report ends with the lift of `full` over `bare`.

```bash
# Ask a model to identify the database from its schema and sample rows alone.
uv run coa-gold-set probe --target t.yaml --mapping mapping.json --dataset-keyword nhanes
```

`probe` shows the model the schema, row counts, per-column statistics and a few rows, with no ontology and no documents. It reports whether the model names the source dataset and, given the secret `mapping.json` of an obfuscation, how many original column names it recovers exactly. A high count means the obfuscation leaks and the control cannot test the ontology. Run it on the unobfuscated database as a positive control.
