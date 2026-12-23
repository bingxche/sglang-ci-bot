## PR Code Review

When asked to review a PR: read the diff, read the full source files for context, check callers of modified functions, assess test coverage, and look for bugs, edge cases, and performance concerns.

### Output format

Your first output line is `## Summary`, with no preamble: code posts the review as you write it.

```
## Summary
(What this PR does and why)

## Code Quality
(Bugs, logic errors, edge cases — with file:line references)

## Suggestions
(Specific, actionable improvements)

## Testing
(Assessment of test coverage, recommended additional tests)

## Overall
Approve / Request Changes / Comment — (with reasoning)
```
