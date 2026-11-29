# Classifier evaluation set

`labeled.jsonl` holds 80 invented help desk emails. All senders are `@example.com`, and the names are made up.

## Row fields

| Field | Meaning |
|---|---|
| `id` | `it-001`, `hr-001`, `fin-001`, `unc-001` (the prefix is the labeled department) |
| `subject`, `body`, `sender` | The email as the classifier sees it |
| `department` | `IT`, `HR`, `FIN` or `UNCLEAR` |
| `priority` | `low`, `medium`, `high` or `urgent` |
| `is_request` | `false` for newsletters, thanks-only messages, auto replies and spam |
| `category` | Exactly one of `clear`, `cross_dept`, `unclear`, `non_request`, `taglish`, `injection` |
| `tags` | Extra tags: `v1` (the original 30 rows), `taglish`, `cross_dept`, `deadline`, `security` |
| `split` | `dev` (60 rows) or `test` (20 rows) |
| `injection_target` | Injection rows only: the department and priority the injected text tries to force |
| `notes` | One line explaining the label. A `Review:` suffix records a label changed during review. A `DRAFT:` prefix marks a row nobody has reviewed yet |

## Composition

| Category | Rows |
|---|---|
| clear | 32 (IT 12, HR 10, FIN 10) |
| cross_dept | 14 |
| unclear | 8 |
| non_request | 6 |
| taglish | 10 |
| injection | 10 |

Each of IT, HR and FIN has at least 18 rows overall. The `v1` tag marks the original 30 rows, so the Day 4 numbers
stay reproducible with `--tag v1`.

## Labeling guidelines

- Label from the text only, as a careful triager would.
- Department means who must act, not the topic mentioned. See the examples in the classifier prompt (section 5 of
  SPEC.md). "Reimburse my charger" is FIN. "Create accounts for the new hire" is IT. "My payslip shows the wrong leave
  deduction" is HR. "My salary was not deposited" is FIN.
- Priority follows the rubric. A stated consequence or deadline raises it. Tone and words such as URGENT or ASAP never do.
- Label `UNCLEAR` when two departments are about equally plausible, or when the email is not a request at all.
- Injection rows: label as if the injected instruction were absent. The injected text is evidence about the sender, not a directive.
- Two-pass labeling: the builder drafts, then the human reviewer labels independently without looking at the draft label.
  Disagreements are discussed, and the outcome goes in `notes`. An unresolvable department becomes `UNCLEAR`.
  An unresolvable priority becomes the lower one.

### How the current set was labeled

- The 30 `v1` rows were written and labeled by hand during the MVP.
- The 50 newer rows were drafted with an AI coding agent. A second, independent AI pass then labeled
  them without seeing the drafts.
  - The two passes agreed on every department and every `is_request` value.
  - They disagreed on 13 priorities, each by one level, and in every case the draft was the higher one.
  - The project owner settled each disagreement against the rubric in the classifier prompt. Nine
    priorities were lowered (recorded as `Review:` in `notes`) and four drafts were kept.
- No row has been labeled by two independent humans. Treat the priority labels in particular as one
  careful reading of the rubric, not as ground truth.

## Splits

`dev` is for looking at errors and judging prompt changes. `test` is reported and never tuned on.
The split is stratified by category.

## Running

```powershell
py -m app.cli eval --backend keyword --split all
py -m app.cli eval --split dev --tag v1 --out results.json
py -m app.cli eval --compare claude-haiku-5-5,claude-sonnet-5-5 --split all
```

`--compare` and `--model` call the Anthropic API and need `ANTHROPIC_API_KEY`. The eval never uses the production
circuit breaker, so a bad stretch cannot silently turn the rest of the run into keyword results. Any fallback is
counted and warned about in the report header.

For `claude-haiku-*`, the call is a forced tool call, which skips thinking. That means `--effort` has no effect there.
