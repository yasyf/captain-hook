# Steps 1-2: enumerate and re-verify

## 1. Enumerate eligible candidates

```bash
uvx --isolated capt-hook review threshold-check
uvx --isolated capt-hook review list
uvx --isolated capt-hook review show <ID>      # for each candidate threshold-check marks eligible=True
```

`threshold-check` prints one line per candidate with `eligible=`, the judge-accepted
session/day counts against their thresholds, the open-PR count against its cap, and the
watching flag. Work only the `eligible=True` candidates; everything else stays
untouched. `show <ID>` adds the full row — `rule`, `source_kind`, `sample_text` (the
earliest observation's verbatim correction), and the observation count.

## 2. Re-verify the quotes

For each eligible candidate, verify its recorded quotes through the shared transcript owner:

```bash
uvx --isolated capt-hook review evidence <ID>
```

Use only evidence entries with `verified=true`. The command returns observations from the
last 30 days with their bounded context, snapshot reference, session id, event id and
observation date; `older` counts the observations it left out. Cite that provenance
in the PR's Evidence section. A missing reference, incomplete preparation or quote
outside the rendered budget does not establish that the quote never existed; skip
that candidate with `review skip <ID> --reason "<why>"`. Leave it `watching`: capt-hook
holds a skipped candidate until its evidence changes, so it comes back on a later pass
only with new evidence or after `review reconsider`. Do not read or search raw transcript
files to supplement this result.

For **fix** candidates the quote is Claude's own complaint (an assistant turn), and
two extra checks gate the draft:

1. the target hook re-verification from Hard Rules — exists at `origin/<default>`
   HEAD and still registers the hook;
2. the attribution is still coherent — `target_source_file` and `target_hook_name`
   from `review show` name one concrete hook registration.

Failing either check → skip (stays `watching`), never PR.
