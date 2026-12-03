"""Decides each command's result (FR-08). The checks live where the run needs them:

- `answers.LinkAnswers.verify`: the platform's report for WIFI and BT, else `check` with purpose verify on the
  photo before the command and one taken now; no answer or no photo is unsure.
- `orchestrator.Orchestrator`: one more look after unsure, without operating the device again (C-09), for a
  wireless command and for a press.

This module holds nothing of its own; it is kept so the wiki's module list (Modules) maps one to one."""
