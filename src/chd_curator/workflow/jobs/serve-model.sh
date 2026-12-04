#!/bin/bash
# Run the group's model server: one register entry's llama-server, in the curator-llama image,
# listening only on a Unix socket. The systemd user unit model-service.service runs it as the
# service account; docs/model-service.md (the operator half) sets up the account, the files and
# the unit.
#
#   serve-model.sh ENV_FILE
#
# It needs bash 4.4 or newer (`mapfile -d`, and an empty array under `set -u`).
#
# ENV_FILE (an absolute path) is read with bash's `source` (NAME=value lines; quote a value that
# holds a space). Only it counts: every setting below is cleared from the environment first.
#   MODEL_ROLE      the register role, e.g. triage-screen
#   MODEL_ENTRY     the entry's name in that role, e.g. deepseek-v4-flash-cpu-think
#   WEIGHTS_DIR     the folder holding the entry's pinned weight files (bound into the image)
#   IMAGE           the curator-llama image file
#   IMAGE_SHA256    the image file's sha256, as sha256sum prints it
#   SOCKET          the socket the server listens on, <folder>/<name>.sock; the folder must be
#                   the running user's and mode 700
#   CPUS            optional: a `taskset -c` CPU list the server is pinned to
#   NUMACTL         optional: options for `numactl` (split on spaces)
#   MODEL_REGISTER  optional: a register file read in place of the image's own (the tests set it;
#                   leave it out in service)
#
# Every check runs before anything starts, and a check that fails starts nothing:
#   exit 2  no ENV_FILE, a relative one, or one that cannot be read; a setting missing or empty;
#           a variable SINGULARITYENV_* or APPTAINERENV_* exported (--cleanenv would pass it on);
#           a llama.cpp config.ini at $HOME/.config/llama.cpp/ (or $XDG_CONFIG_HOME/llama.cpp/
#           when set); HOME not set; a tool missing (curl, singularity, sha256sum, stat; taskset with CPUS, numactl with
#           NUMACTL); the socket's folder missing, not the running user's or not mode 700;
#           something at SOCKET that is not a socket; a curl that cannot run the check (exit 2,
#           4, 126 or 127: too old for --unix-socket, say); the entry's flags refused (`python
#           -m chd_curator.service flags`, run in the image: an unknown entry, a weight file
#           that differs from its pins, ...), or a flags step that failed with any status but 3
#           whatever it printed, or printed nothing. The unit does not restart after exit 2.
#   exit 1  the image cannot be read, or its sha256 is not IMAGE_SHA256; WEIGHTS_DIR is not a
#           folder this user can read and enter (a share not mounted yet, say); the flags step
#           exits 3 (it could not read the weights folder or a weight file); a server answers on
#           SOCKET (any HTTP reply to /health, 503 while loading included); something there
#           accepts a connection and gives no HTTP answer. The unit retries after exit 1.
# A socket file nobody listens on (connection refused: a crashed server's) is removed. Then the
# script replaces itself (exec) with the server's singularity process, so that process is the
# unit's main process, and llama-server is started with the entry's flags exactly: threads,
# slots and context from the entry, never from the machine. Both singularity calls use
# --cleanenv, because llama.cpp reads LLAMA_ARG_* variables and none may reach it.

set -euo pipefail

die() {
  local code="$1"
  shift
  echo "serve-model.sh: $*" >&2
  exit "$code"
}

(( $# == 1 )) || die 2 "usage: serve-model.sh ENV_FILE"
env_file="$1"
# `source` looks a name without a slash up on PATH before the working directory.
[[ "$env_file" == /* ]] || die 2 "ENV_FILE must be an absolute path, not $env_file"

unset MODEL_ROLE MODEL_ENTRY WEIGHTS_DIR IMAGE IMAGE_SHA256 SOCKET CPUS NUMACTL MODEL_REGISTER
# shellcheck source=/dev/null
source "$env_file" || die 2 "cannot read the settings file $env_file"
for name in MODEL_ROLE MODEL_ENTRY WEIGHTS_DIR IMAGE IMAGE_SHA256 SOCKET; do
  [[ -n "${!name:-}" ]] || die 2 "$env_file does not set $name"
done
# --cleanenv still hands the container each exported SINGULARITYENV_X (and, under apptainer,
# APPTAINERENV_X) as X, so such a variable could reach the server: none may be exported. Bash's own
# expansion lists the names; `compgen` is missing from a bash built without programmable
# completion. The expansion also lists shell variables that are not exported, which singularity
# never sees (one set in the settings file without `export`, unless the launcher's own
# environment already exported that name): only the export attribute (`${!name@a}`, which the
# settings file's IFS cannot disturb) counts.
for name in "${!SINGULARITYENV_@}" "${!APPTAINERENV_@}"; do
  [[ "${!name@a}" == *x* ]] || continue
  case "$name" in
    APPTAINERENV_*) die 2 "$name is exported; apptainer's --cleanenv would pass it to the server" ;;
    *) die 2 "$name is exported; --cleanenv would pass it to the server" ;;
  esac
done
# llama.cpp applies a config.ini before the environment and the command line, and singularity binds
# the account's home even under --cleanenv: such a file would set what the flags leave unset while
# the answers keep the entry's model key. Under --cleanenv singularity-ce 3.11.5 sets HOME inside
# the container to the account's home (its passwd entry; read in the source, not measured on the
# node), which this script's $HOME equals under the systemd unit and under the doc's `sudo -iu`.
# XDG_CONFIG_HOME is not among the variables --cleanenv always passes, so llama.cpp inside the
# container never sees it: checking it is a conservative over-refusal. A HOME that is not set
# cannot be checked: refused.
[[ -n "${HOME:-}" ]] || die 2 "HOME is not set, so llama.cpp's config file cannot be looked for"
for config in "$HOME/.config/llama.cpp/config.ini" \
  ${XDG_CONFIG_HOME:+"$XDG_CONFIG_HOME/llama.cpp/config.ini"}; do
  if [[ -e "$config" || -L "$config" ]]; then
    die 2 "llama.cpp would read $config before the command line; remove it"
  fi
done
# Every tool it may need, before anything runs: curl runs only once a socket file is left behind
# (after a crash), and taskset and numactl only when CPUS or NUMACTL asks for them.
tools=(curl singularity sha256sum stat)
[[ -z "${CPUS:-}" ]] || tools+=(taskset)
[[ -z "${NUMACTL:-}" ]] || tools+=(numactl)
for tool in "${tools[@]}"; do
  command -v "$tool" > /dev/null || die 2 "$tool is not on PATH"
done

sum="$(sha256sum -- "$IMAGE")" || die 1 "cannot read the image $IMAGE"
sum="${sum%% *}"
[[ "$sum" == "$IMAGE_SHA256" ]] \
  || die 1 "the image $IMAGE has sha256 $sum; IMAGE_SHA256 is $IMAGE_SHA256"
# Exit 1, retried: at boot, or after a power cut, the share may not be mounted yet.
[[ -d "$WEIGHTS_DIR" && -r "$WEIGHTS_DIR" && -x "$WEIGHTS_DIR" ]] \
  || die 1 "cannot read the weights folder $WEIGHTS_DIR (share not mounted?)"

folder="$(dirname -- "$SOCKET")"
owner_mode="$(stat -c '%u %a' -- "$folder" 2>/dev/null)" \
  || die 2 "cannot read the socket's folder $folder"
uid="$(id -u)"
[[ "$owner_mode" == "$uid 700" ]] \
  || die 2 "the socket's folder $folder must be uid $uid's with mode 700;" \
    "it is uid ${owner_mode% *}'s with mode ${owner_mode#* }"

if [[ -e "$SOCKET" || -L "$SOCKET" ]]; then
  [[ -S "$SOCKET" && ! -L "$SOCKET" ]] || die 2 "$SOCKET exists and is not a socket"
  rc=0
  curl -q -s -o /dev/null --max-time 10 --noproxy '*' --unix-socket "$SOCKET" \
    http://localhost/health || rc=$?
  case "$rc" in
    0) die 1 "a server already answers on $SOCKET" ;;
    7)
      rm -f -- "$SOCKET" || die 2 "cannot remove $SOCKET, which nobody listens on"
      echo "serve-model.sh: removed $SOCKET, which nobody listens on" >&2
      ;;
    2 | 4 | 126 | 127)
      die 2 "curl could not check $SOCKET (curl exit $rc): it needs --unix-socket" \
        "(curl 7.40 or newer, built with it)"
      ;;
    *)
      die 1 "something accepted a connection on $SOCKET and gave no HTTP answer" \
        "(curl exit $rc); it is not replaced"
      ;;
  esac
fi

flags_file="$(mktemp)" || die 2 "cannot make a temporary file"
trap 'rm -f -- "$flags_file"' EXIT
call=(python -m chd_curator.service flags "$MODEL_ROLE" "$MODEL_ENTRY" "$WEIGHTS_DIR" "$SOCKET")
if [[ -n "${MODEL_REGISTER:-}" ]]; then
  call+=("$MODEL_REGISTER")
fi
rc=0
singularity exec --cleanenv --bind "$WEIGHTS_DIR" "$IMAGE" "${call[@]}" > "$flags_file" || rc=$?
case "$rc" in
  0) ;;
  3) die 1 "could not read the weights (flags step exit 3); nothing was started" ;;
  *) die 2 "the entry's flags were refused (exit $rc); nothing was started" ;;
esac
mapfile -d '' -t flags < "$flags_file"
(( ${#flags[@]} > 0 )) || die 2 "the entry's flags came back empty; nothing was started"
rm -f -- "$flags_file"
trap - EXIT

launch=()
if [[ -n "${NUMACTL:-}" ]]; then
  read -ra numa <<< "$NUMACTL"
  launch+=(numactl "${numa[@]}")
fi
if [[ -n "${CPUS:-}" ]]; then
  launch+=(taskset -c "$CPUS")
fi
echo "serve-model.sh: starting $MODEL_ROLE/$MODEL_ENTRY on $SOCKET" >&2
exec "${launch[@]}" singularity exec --cleanenv --bind "$WEIGHTS_DIR" "$IMAGE" \
  llama-server "${flags[@]}"
