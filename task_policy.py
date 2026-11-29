"""Optional house rules, read from a JSON file. Without the file codex-task applies none of them.

File: $CODEX_TASK_POLICY, else ~/.config/codex-task/policy.json. Every key is optional:

  effort               only this --effort is accepted (e.g. "high")
  review_phrases       sentences every --role review brief must contain
  confirm_phrase       sentence a --confirm brief must also contain
  review_rounds        at most this many review rounds per task; one --confirm round may follow
  review_model         every --role review runs on Codex with exactly this model (e.g. "gpt-6.2-sol"); a review on
                       another engine or model is refused before it starts. An independent design run (its model
                       contains design_model) is not a review and is not bound by it
  design_model         model name substring (e.g. "astra") whose briefs must not contain draft_markers
  draft_markers        phrases that betray a draft in a design brief
  protected_repos      repo roots the worker may not commit to or push from
  blocked_ssh_hosts    ssh host patterns (shell globs) the worker may not reach
  block_claude         true: the worker may not run the claude CLI
  masked_paths         files the worker may not read (globs, ~ allowed)
  masked_ssh_identities_of   ssh hosts whose IdentityFile keys are masked too
  root_hosts           ssh host aliases that log in as root (the audit flags them as root login)
  task_template        path of the brief template printed by `codex-task template`
  sandbox              "danger-full-access" (default; isolate the worker some other way, e.g. systemd) or
                       "workspace-write" (Codex's own sandbox: writes only to the run's cwd and --add-dir)
  network_access       with workspace-write: allow network (default false)
  ops_root             directory whose per-task subdirectory `--add-dir` may grant: only <ops_root>/<task name>
  max_concurrent       at most this many runs at once on this machine (memory); more are refused
  deny_read            with workspace-write: paths the worker may not even read (e.g. ~/.ssh); uses a Codex
                       permission profile instead of the legacy sandbox settings
"""
import json
import os
from pathlib import Path

DEFAULTS = dict(effort=None, review_phrases=[], confirm_phrase=None, review_rounds=None, review_model=None, design_model=None,
                draft_markers=[], protected_repos=[], blocked_ssh_hosts=[], block_claude=False,
                masked_paths=[], masked_ssh_identities_of=[], root_hosts=[], task_template=None,
                sandbox='danger-full-access', network_access=False, ops_root=None, deny_read=[], max_concurrent=None)


def path():
    return Path(os.environ.get('CODEX_TASK_POLICY') or Path.home() / '.config/codex-task/policy.json')


def load():
    policy = dict(DEFAULTS)
    p = path()
    if p.exists():
        data = json.loads(p.read_text())
        unknown = set(data) - set(DEFAULTS)
        if unknown:
            raise SystemExit(f'codex-task: unknown policy keys in {p}: {", ".join(sorted(unknown))}')
        policy.update(data)
    return policy
