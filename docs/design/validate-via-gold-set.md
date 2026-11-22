# Validate via Gold Set

Status: draft for review. Branch `neurosymbolic-auto-verification`.

## Goal

Given a proposal and a **gold set** (questions with known answers, as YAML), produce a
**fixed ontology**: a revision of the proposal's ontology and R2RML mappings with which
the chatbot answers every gold question correctly.

The approach follows the theorem-prover chatbot in
`sample-provably-correct-chatbot-using-first-order-logic` (`kiro_formalizer.py`): a
sandboxed kiro-cli agent session edits an artifact and tests it like a program, and a
harness that does not trust the agent re-verifies every answer itself. Here the artifact
is the ontology instead of a first-order theory, and the "prover" is COA's own
Tier-2 answering path.

## Why the ontology is the thing to fix

Tier 2 answers a question by reading the namespace's T-Box (classes, properties,
labels, descriptions, synonyms, R2RML mappings) and writing SQL. When a schema is
opaque (`bpxosy1`, `riagendr`, district `A2`..`A16`), every wrong answer traces to
something the ontology does not say:

| Failure | Ontology fix |
|---|---|
| Wrong column chosen | `rdfs:label`, `rdfs:comment`, `skos:altLabel` on the datatype property |
| Coded value not decoded (`riagendr = 1`) | value codes as a SKOS concept scheme, or the codes in the property description |
| Sentinel codes counted as answers (7 = Refused) | description marks them as non-responses |
| Wrong join, or a join that must not happen | object property added, removed or annotated (`seqn` is not stable across releases) |
| Two releases double-counted | class descriptions stating what each table covers and how they overlap |
| Answer needs a survey weight | description naming the weight column and when it applies |

## Gold set format

```yaml
version: 1
name: nhanes-blood-pressure
description: Optional free text
questions:
  - id: q2
    question: How many people are in the 2017-March 2020 data?
    answer: 15560            # number, string, list of rows, or null
    match: exact             # exact | number | set | rows | judge | refusal
    tolerance: 0             # for match: number (absolute)
    reference_sql: SELECT count(*) FROM p_demo   # optional; never shown to the agent
    split: train             # train | holdout (default train)
    notes: Adding demo_j double-counts 2017-2018
  - id: r1
    question: What was the manual blood pressure in 2019-2020?
    match: refusal           # correct = the chatbot declines
```

`match` decides how an answer is scored against the rows the generated SQL returned:
`exact`, `number`, `set` and `rows` compare values (see
`coa-ai/gold-set-validator/README.md`); `refusal` passes when the chatbot declines,
including COA's own `NOT_ANSWERABLE_*` refusal row. Free-text answers (an LLM judge
over a synthesized answer) are not supported yet, since phase 1 scores Tier 2 only.

## The loop

1. **Workspace.** The harness exports the proposal's `ontology.ttl` and `r2rml.ttl`
   into a throw-away directory with `gold_set.json` (train questions only, answers
   included, `reference_sql` stripped) and `TASK.md`.
2. **Agent.** `kiro-cli chat --no-interactive` runs a workspace-local agent that may
   only read and write inside the workspace and run one command: the checker. It edits
   the two Turtle files and runs the checker until every train question passes.
3. **Checker** (the agent's only tool). Loads the candidate T-Box, asks each question
   through COA's Tier-2 path, and prints per question: pass/fail, the generated SQL and
   the result rows. It also runs the existing tier-1 validators (HermiT consistency,
   SHACL, cycles), so a fix cannot break the ontology.
4. **Harness re-verification.** After each session the harness re-runs the checker
   itself on all questions, train and holdout. Only that result counts. Short of 100%
   of train, the same session is resumed with the harness's report, within a budget of
   sessions and minutes.
5. **Output.** The fixed `ontology.ttl` and `r2rml.ttl`, a diff against the input, and
   a report (per question: before/after, SQL, which ontology change fixed it). Saved as
   a new revision of the proposal through `UpdateProposal`. Nothing is accepted
   automatically.

## Guarding against overfitting

An agent that can see the answers can cheat: write "the answer is 15560" into a class
description. 100% on the questions it tuned against says little on its own. So:

- **Holdout split.** Questions marked `holdout` are never shown to the agent; the report
  gives train and holdout accuracy separately. Holdout accuracy is the real result.
- **Leak check.** The harness rejects a candidate whose added text contains a gold
  answer value (three or more digits, or a string of three or more words) or six
  consecutive words of a question. It cannot catch an instruction that reproduces an
  answer without stating it (for example "compute the mean in integer arithmetic").
- **Change budget.** The report lists every changed triple, so a human can see that a fix
  is general ("riagendr: 1 = male, 2 = female") rather than question-specific.

A wrong gold answer is as dangerous as a leak: the agent will fit the ontology to it.
Compute every gold answer with reference SQL that has been reviewed, and check its
arithmetic (integer division of integer columns is the classic trap).

## Decisions

Chosen: D1 = A + B (B implemented in phase 1; A, the scratch-namespace confirmation,
is still to do), D2 = CLI first, D3 = ontology and R2RML only.

### D1. How the checker evaluates a candidate ontology

Accepted ontologies cannot be edited, and accepting is append-only, so the loop cannot
iterate on the live namespace.

| Option | How | Fidelity | Speed per iteration | Cost |
|---|---|---|---|---|
| A. Scratch namespace | Accept each candidate into a throw-away namespace (delete its ontology between iterations) and ask through the REST API | Exact production path | Minutes (accept, Neptune load, VKG reload) | Scratch namespace and source registration per run |
| B. In-process | Run the Context Manager's Tier-2 NL-to-SQL code locally with the candidate loaded into an in-memory graph (`TBoxContextBuilder` takes a `GraphClient`; class retrieval needs a local stand-in for the OpenSearch vector search) and execute the SQL against the source | Same prompts and SQL generation; retrieval differs | Seconds | Shim code to maintain |
| **A + B (proposed)** | B for the agent's inner loop, A once at the end to confirm the final ontology on the real path | Final result is exact | Fast loop, one slow confirmation | Both |

### D2. Where it runs

| Option | Notes |
|---|---|
| **Phase 1: CLI (proposed first)** | `coa-gold-set validate --namespace .. --proposal .. --gold-set nhanes.yaml` on a developer machine with kiro-cli logged in. Fastest to build and iterate on. |
| Phase 2: in-platform | A **Validate via Gold Set** action on the proposal page, run as an ontology-engine async job in a Fargate task with kiro-cli and a `KIRO_API_KEY` secret, as the reference project's builder task does. Adds API (Smithy), job, task, UI and CDK. |

### D3. What the agent may change

Proposed: the ontology Turtle and the R2RML mappings only. Not the source catalog
metadata, not metrics, not the source data.

## Phase 1 as built

`coa-ai/gold-set-validator` (`coa-gold-set evaluate | validate`). The in-process
checker runs the production accept-time ingest into in-memory stores (rdflib for
Neptune, a document list for OpenSearch) and the production `NLtoSQLStrategy` over
them, with the real Cedar engine on the seed policies for a platform admin, real
Bedrock calls and read-only execution on the target database. kiro-cli runs on its
V2 engine, because the V3 engine drops an allowlisted shell tool.

## Out of scope for phase 1

- Unstructured (document) proposals.
- Tier 1 metrics and Tier 3 answers (questions answered there count as failures).
- Automatic accept.
