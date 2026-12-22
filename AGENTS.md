# Agent Instructions

Follow these rules for all future work in this repository.

- Do not use em dashes in prose, documentation, comments, or code comments.
- Write all code, code comments, identifiers, commit messages, and technical
  documentation in English.
- Keep documentation updated whenever behavior, configuration, architecture, or
  user-facing workflows change.
- Prefer small, focused changes that match the existing project structure.
- Verify backend changes with lint and compile checks when practical.
- Verify frontend changes with typecheck when practical.
- Paper trading must mirror live trading. A change to copy, scoring or
  simulation behavior bumps `COPY_ENGINE_VERSION`, and any rule paper and live do not
  share goes into `PARITY_GAPS` in `backend/app/services/copy_parity.py`, as
  `docs/development.md` describes under Changing Copy Behavior.

## Git flow

- `development` is the integration branch. Start every task branch from it and
  merge back through a pull request.
- `main` is production. The VPS deploys what lands there, so merge
  `development` into `main` only to publish, through a pull request, and only
  when the user asks for it or says yes.
- Use merge commits for both, never squash or rebase, so `main` always
  contains the history of `development`. See Git Workflow in
  `docs/development.md`.

## Agent execution

- Complete repository tasks in the main agent.
- Do not spawn or delegate work to subagents.
