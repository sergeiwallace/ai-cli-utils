# 0003. Git hooks install through pre-commit, and a failed install is loud

Governs: `.githooks/install.sh`, `.githooks/chain-pre-push`, `.githooks/pre-push`, `setup.sh`,
`.pre-commit-config.yaml`.

## Decision

`.githooks/install.sh` installs the pre-commit, commit-msg and pre-push hooks through the
pre-commit framework, and exits non-zero when it cannot.

## Why, and the constraints the code relies on

- A bootstrap that cannot install hooks must not report success. `install.sh` fails when
  `pre-commit` is missing, matching the loud-failure contract in the platform's
  shared hook distribution design. `setup.sh` handles that failure itself: it warns and
  carries on with the rest of the scaffold, because
  `install.sh` has already printed the remedy. So `install.sh`'s exit code stays truthful
  and a fresh scaffold stays usable.
- `pre-commit install` refuses to run while `core.hooksPath` is set, so `install.sh` first
  unsets a `core.hooksPath=.githooks` left by older versions.
- `--overwrite` keeps a re-run from moving an installed chain wrapper to
  `pre-push.legacy`.
- The install banner names `SKIP=hook-id`, pre-commit's own single-hook skip, and
  deliberately does not name the test gate's `SKIP_TESTS=1`. Fleet rules forbid that bypass
  outside repository bootstrap, and the banner prints on every install. Rejected: naming
  it, which teaches the escape hatch to everyone.
- Hook pins are updated with `pre-commit autoupdate`.
- The installed `pre-push` is `.githooks/chain-pre-push`. It runs pre-commit's generated
  hook, kept as `pre-push.pre-commit`, then `.githooks/pre-push`, each with git's full
  pre-push input. `.githooks/pre-push` runs the task check (`scripts/pr_task_link_push.sh`)
  on every new `wt/*` branch in the push. It is not a pre-commit hook, because pre-commit
  hands its pre-push stage only the first ref with new commits and runs no hook at all when
  every pushed commit is already on the remote. The copier hook task lays the same chain on
  a first install. The fleet installer replaces the chain with its own wrapper, which also
  runs `.githooks/pre-push` with the full input.
