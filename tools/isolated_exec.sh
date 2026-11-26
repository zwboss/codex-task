#!/bin/bash
# Forced command for the key a remote Codex worker uses to run commands on this host (authorized_keys
# `command="…/isolated_exec.sh"`). The requested command runs in a transient user unit where the home
# directory is read-only except the mirror and the per-task operations directory, and ~/.ssh and private
# configuration are invisible, so the worker cannot reach other hosts with this host's identities.
#   SSH_ORIGINAL_COMMAND: "cd <dir> && <command>"   (as sent by the `wsl` runner)
# Settings: ~/.config/codex-task/isolated-exec.env (MIRROR_ROOT, OPS_ROOT, HIDE colon-separated).
set -uo pipefail
conf=${CODEX_ISOLATED_EXEC_CONF:-$HOME/.config/codex-task/isolated-exec.env}
# shellcheck disable=SC1090
[ -f "$conf" ] && . "$conf"
MIRROR_ROOT=${MIRROR_ROOT:?MIRROR_ROOT not set in $conf}
OPS_ROOT=${OPS_ROOT:-}
HIDE=${HIDE:-$HOME/.ssh}
req=${SSH_ORIGINAL_COMMAND:-}
case "$req" in "cd "*" && "*) ;; *) echo "isolated-exec: 只接受 \"cd <目录> && <命令>\"" >&2; exit 2 ;; esac
dir=${req%% && *}; dir=${dir#cd }
cmd=${req#* && }
# The directory is never evaluated by a shell here (that would run before the isolation): plain paths only.
if ! [[ $dir =~ ^[A-Za-z0-9_./-]+$ ]]; then
  echo "isolated-exec: 目录名只能含字母、数字和 _./-：${dir}" >&2; exit 2
fi
# Only directories inside the mirror or the operations root; no other entry point.
real=$(cd -- "$dir" 2>/dev/null && pwd -P) || { echo "isolated-exec: 目录不存在：${dir}" >&2; exit 2; }
case "$real/" in
  "$MIRROR_ROOT"/*) ;;
  "${OPS_ROOT:-/nonexistent}"/*) ;;
  *) echo "isolated-exec: 只允许在 ${MIRROR_ROOT} 或 ${OPS_ROOT} 下运行，拒绝 ${real}" >&2; exit 2 ;;
esac
props=(-p PrivateUsers=yes -p ProtectHome=read-only -p "ReadWritePaths=$MIRROR_ROOT" -p PrivateTmp=yes)
# The user runtime directory holds live ssh control sockets, agent sockets and the session bus: an
# authenticated connection could be reused without any key. The unit gets an empty one.
props+=(-p "TemporaryFileSystem=/run/user/$(id -u):ro")
# Inside the operations root only the task's own top-level directory is writable: others hold live bindings.
if [ -n "$OPS_ROOT" ] && [[ "$real/" == "$OPS_ROOT"/* ]]; then
  rest=${real#"$OPS_ROOT"/}
  props+=(-p "ReadWritePaths=$OPS_ROOT/${rest%%/*}")
fi
IFS=: read -r -a hidden <<< "$HIDE"
for h in "${hidden[@]}"; do [ -e "$h" ] && props+=(-p "InaccessiblePaths=$h"); done
exec systemd-run --user --quiet --wait --pipe --collect -p Nice=10 "${props[@]}" \
  --working-directory="$real" -E SSH_AUTH_SOCK= -E CODEX_TASK_WORKER=1 \
  /bin/bash -c 'bash -ic "$1" 2> >(grep -v -e "^bash: cannot set terminal process group" -e "^bash: no job control in this shell" >&2)' _ "$cmd"
