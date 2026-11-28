# Close now: a lane's batch from the dashboard

## Why
Closing a lane's batch before its quiet run meant a shell on the host. The owner asked for a button
with proper checks: nothing running, no other batch of the lane in flight (2026-11-28).

## What changes
- Explorer tab, Lanes table: a **Batch** column (actions on) with **Close now** per lane. The button
  is replaced by a note while the lane is in focus ("batch in flight"), a run is in progress, or the
  lane has no open findings.
- `POST /action/explorer/close` with `lane` runs `explorer batch close --lane <lane> --if-idle`
  (explorer change `batch-close-now`); explorer re-checks the conditions and refuses with the reason.
- The answer action accepts letter D (explorer's `fix_attempts` question gained "Mark it fixed").

## Impact
- `dispatcher/web/actions.py` (`explorer_close`, `LETTERS`), `app.py` (route), `views.py`
  (`lanes` row `in_focus`), `templates/explorer.html`. Repos: pipeline, explorer.
