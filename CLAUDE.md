# Ticketing Automation System — Project Context

## What this is
An email-based ticketing automation system for inter-department requests (IT, HR, Finance).
Built as a flagship portfolio project for a graduating BSCS (AI specialization) student.

## Status
The MVP sprint (deadline Tue Nov 17, 2026, 3:59 PM Manila) is over; scope below is what it covered.
Current work: v2 upgrades, one phase at a time (Phase A: reliability + evaluation first).
Fable is no longer available; Opus is the highest model. Use it only for high-value work.

## MVP scope
1. Email intake: Gmail/IMAP inbox -> parse sender, subject, body, attachments
2. Classification: department (IT / HR / Finance) + priority, with a confidence threshold
   (low confidence -> "Needs triage" queue)
3. Ticket creation + routing rules + escalation for stale high-priority tickets
4. Auto-reply email with ticket number; status-update emails on changes
5. Dashboard per department: open / in progress / resolved, basic stats
6. Deployed, with README and a short demo video

## Model routing rules (IMPORTANT — protects the Opus budget)
- Main session runs on **Sonnet**.
- Delegate to the **architect** subagent (Opus) ONLY for:
  architecture/schema decisions, the classifier and routing/escalation logic,
  auth/security, bugs that Sonnet failed to fix once, and the final code review.
- Delegate to **builder** (Sonnet) for: endpoints/pages that follow SPEC.md, tests, wiring.
- Delegate to **ui-polish** (Haiku) for: styling, copy, README, comments, tiny fixes.
- Never send the architect whole-repo exploration. Give it SPEC.md plus only the files that matter.
- Batch related requests into one task instead of many small ones.

## Source of truth
`SPEC.md` (written by the architect agent in the first session) holds the architecture,
schema, endpoints and folder structure. Keep it updated when decisions change.
