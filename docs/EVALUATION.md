# loom product evaluation — document of record

## 1. Purpose

This document fixes the yardstick used to evaluate loom end to end: a small,
fixed set of programs that loom must plan, build, gate and ship without hand
help. Each program is deliberately tiny so that a round measures the
orchestrator, not the difficulty of the work. The set, the pass criteria and
the per-round allowance are recorded here so that every round is judged
against the same bar.

## 2. Program set

The program set is fixed. It changes only by editing this document and the
briefs it names, together, in the same change. The fenced block below is the
machine-read list of briefs; tooling reads that block and nothing else in
this document.

```eval-briefs
briefs/eval/eval-greeter-cli.json
briefs/eval/eval-todo-store.json
```

Each path is repo-relative and points at a brief that conforms to the
`ProgramBrief` contract exactly as it stands at HEAD.

## 3. Pass criteria

A program passes a round only when every criterion below is observably true.
Criteria are the same for every program; each is listed under its brief's
file stem.

### eval-greeter-cli

- The program reaches its completion proof.
- Every use-case scenario from the brief is green in the battery.
- The PR merges with CI green.
- Zero hand touches after planning.

### eval-todo-store

- The program reaches its completion proof.
- Every use-case scenario from the brief is green in the battery.
- The PR merges with CI green.
- Zero hand touches after planning.

## 4. Allowance per round

One round runs both programs in the set. The allowance for a round is:

- 2,000,000 CLI tokens per program on the subscription CLI;
- 4,000,000 CLI tokens per round on the subscription CLI;
- a wall-clock cap of 8h per round.

A round that exceeds any part of its allowance is recorded as failed. It is
never extended. This allowance is stated in this document only; there is no
enforcement knob, configuration setting or budget guard that applies it.

## 5. Out of scope

No runner, scheduler, scoring scheme or round results are recorded here.
This document records only the program set, the pass criteria and the
allowance. Any change to the program set edits this document and its briefs
together; neither is changed alone.

The sandbox target repository that a round builds into is supplied per
round. It is never a production repository.
