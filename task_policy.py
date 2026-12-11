"""Optional house rules, read from a JSON file. Without the file codex-task applies none of them.

File: $CODEX_TASK_POLICY, else ~/.config/codex-task/policy.json. Every key is optional:

  effort               only this --effort is accepted (e.g. "high")
  default_model        default Codex model when --model is omitted (falls back to built-in default)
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
  notify_command       optional argv template for a run's terminal notification
  notify_origin_env    ordered environment variable names to check at launch for the notification recipient
  deny_read            with workspace-write: paths the worker may not even read (e.g. ~/.ssh); uses a Codex
                       permission profile instead of the legacy sandbox settings
  trusted_command_wrappers  declarative wrapper signatures for static command audit
"""
import json
import os
import re
from pathlib import Path

DEFAULTS = dict(effort=None, default_model=None, review_phrases=[], confirm_phrase=None, review_rounds=None, review_model=None, design_model=None,
                draft_markers=[], protected_repos=[], blocked_ssh_hosts=[], block_claude=False,
                masked_paths=[], masked_ssh_identities_of=[], root_hosts=[], task_template=None,
                sandbox='danger-full-access', network_access=False, ops_root=None, deny_read=[], max_concurrent=None,
                notify_command=[], notify_origin_env=[], trusted_command_wrappers=[])


WRAPPER_KEYS = {'id', 'interpreter', 'script', 'argv_prefix', 'payload_encoding', 'command_field', 'allowed_payload_keys'}


def validate_wrappers(wrappers, env=None):
    def string(value):
        return isinstance(value, str) and bool(value) and '\0' not in value

    if not isinstance(wrappers, list):
        raise ValueError('trusted_command_wrappers must be a list')
    validated = []
    ids = set()
    for wrapper in wrappers:
        if (not isinstance(wrapper, dict) or not WRAPPER_KEYS <= wrapper.keys()
                or wrapper.keys() - WRAPPER_KEYS - {'script_sha256'}):
            raise ValueError('invalid keys in trusted_command_wrappers entry')
        name = wrapper['id']
        if not string(name) or name in ids:
            raise ValueError('trusted_command_wrappers IDs must be nonempty and unique')
        ids.add(name)
        if wrapper['payload_encoding'] != 'base64url-json' or not string(wrapper['command_field']):
            raise ValueError(f'{name}: expected base64url-json and a nonempty command_field')
        prefix, keys = wrapper['argv_prefix'], wrapper['allowed_payload_keys']
        if (not isinstance(prefix, list) or not all(isinstance(a, str) and '\0' not in a for a in prefix)
                or not isinstance(keys, list) or not all(map(string, keys)) or len(set(keys)) != len(keys)
                or wrapper['command_field'] not in keys):
            raise ValueError(f'{name}: invalid argv_prefix or allowed_payload_keys')
        if 'script_sha256' in wrapper and (not string(wrapper['script_sha256'])
                                           or not re.fullmatch('[0-9a-fA-F]{64}', wrapper['script_sha256'])):
            raise ValueError(f'{name}: script_sha256 must be a 64-character hexadecimal string')
        entry = dict(wrapper)
        for key in ('interpreter', 'script'):
            value = entry[key]
            if not string(value):
                raise ValueError(f'{name}: {key} must be an absolute path')
            if env is not None and env.get('HOME') and (value == '~' or value.startswith('~/')):
                value = env['HOME'] + value[1:]
            else:
                value = os.path.expanduser(value)
            if not os.path.isabs(value):
                raise ValueError(f'{name}: {key} must be an absolute path')
            entry[key] = value
        validated.append(entry)
    return validated


def path(env=None):
    env = os.environ if env is None else env
    home = Path(env['HOME']) if env.get('HOME') else Path.home()
    return Path(env.get('CODEX_TASK_POLICY') or home / '.config/codex-task/policy.json')


def load(env=None):
    policy = dict(DEFAULTS)
    p = path(env)
    if p.exists():
        data = json.loads(p.read_text())
        unknown = set(data) - set(DEFAULTS)
        if unknown:
            raise SystemExit(f'codex-task: unknown policy keys in {p}: {", ".join(sorted(unknown))}')
        policy.update(data)
    if policy['default_model'] is not None:
        if not isinstance(policy['default_model'], str) or not policy['default_model'].strip():
            raise SystemExit(f'codex-task: default_model in {p} must be a non-empty string or null')
        policy['default_model'] = policy['default_model'].strip()
    for key in ('notify_command', 'notify_origin_env'):
        value = policy[key]
        if not isinstance(value, list) or not all(isinstance(arg, str) and '\0' not in arg for arg in value):
            raise SystemExit(f'codex-task: {key} in {p} must be a list of strings')
    if policy['notify_command'] and not policy['notify_command'][0]:
        raise SystemExit(f'codex-task: notify_command in {p} must name an executable')
    if any(not name or '=' in name for name in policy['notify_origin_env']):
        raise SystemExit(f'codex-task: notify_origin_env in {p} must contain valid environment variable names')
    try:
        policy['trusted_command_wrappers'] = validate_wrappers(policy['trusted_command_wrappers'], env)
    except ValueError as error:
        raise SystemExit(f'codex-task: {error} in {p}') from error
    return policy
