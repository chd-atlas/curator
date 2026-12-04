# The group's model service

One node runs the screen's model (`deepseek-v4-flash-cpu-think`, the register's entry for run 3)
for the whole group. Its server listens only on a Unix socket in a folder only the service account
can enter: there is no network port, and no other user of the node can reach it. A group member
reaches it through ssh, with a key that can do one thing: relay bytes to that socket.

The first half of this page is for a group member; the second is for the owner, who runs the
service.

## Using the service

### What you need

1. The university VPN, or a connection on campus: the node is reached over the university network.
2. Your own ssh key, listed in the service account's `authorized_keys` by the owner (below).
3. Python 3.9 or newer and OpenSSH on your machine. The tunnel is tested on Linux.
4. A machine only you use. The tunnel's local port is open to every user of the machine it runs on.

### Your key

Make a key for the service alone, and send the owner its public half (the `.pub` file, never the
other one):

```bash
ssh-keygen -t ed25519 -f ~/.ssh/<key file> -C "<your name> model service"
cat ~/.ssh/<key file>.pub
```

The owner adds it to the service account's `authorized_keys` as

```text
restrict,command="/usr/bin/python3 <home>/model-service/model-relay.py <home>/model-service/run/model.sock" ssh-ed25519 AAAA… <your name> model service
```

`restrict` without `port-forwarding` leaves the key no forward of any kind (local, reverse or to a
socket), no terminal and no agent or X11; `command=` makes the relay the only thing it runs
whatever you ask for, so no shell and no file transfer. The relay joins your ssh session to the
server's socket. Removing the line refuses the key from the next ssh connection on (one already
open, see `ControlPersist` below, lasts until it closes); the server does not restart. This is
sshd's documented behaviour (sshd(8), its `authorized_keys` options); it has not been measured
against the node.

### The ssh alias

Add a block to `~/.ssh/config`, with the node's name and the service account's name from the owner:

```text
Host <tunnel host alias>
    HostName <node>
    User <svc>
    IdentityFile ~/.ssh/<key file>
    IdentitiesOnly yes
    ControlMaster auto
    ControlPath ~/.ssh/cm-%C
    ControlPersist 10m
    ServerAliveInterval 15
    ServerAliveCountMax 4
```

`IdentitiesOnly yes` offers the node this key and no other. With `ControlMaster auto`, the first
connection becomes a master that later ones share, so a request does not open a new ssh connection
of its own; `ControlPersist` keeps the master for 10 minutes after its last session ends. With the
two `ServerAlive` lines, ssh gives up on a link that has stopped answering after about a minute (4
unanswered checks 15 s apart) instead of waiting for the network to time out. This is ssh's
documented behaviour; none of it has been measured against the node. If the key has a passphrase,
add it to your agent (`ssh-add ~/.ssh/<key file>`) before you start the tunnel.

`ssh -T <tunnel host alias>` with nothing on its input should print nothing and wait: type
`Ctrl-D` to end it. If the server is down it says so at once:
`model-relay: the model server is not running (…)`.

### The tunnel

`model-tunnel.py` is one file of standard-library Python. Where curator is installed,
`chd-curator job-script model-tunnel.py` prints its path; otherwise copy
`src/chd_curator/workflow/jobs/model-tunnel.py` from this repository. Start it for a run and stop it
after:

```bash
python3 model-tunnel.py --port <port> -- ssh -T <tunnel host alias>
```

It prints `model-tunnel: listening on 127.0.0.1:<port>` and stays in the foreground; `Ctrl-C` stops
it and every ssh session it started. It listens on `127.0.0.1` only. Each connection to the port
runs its own `ssh -T <tunnel host alias>` and passes bytes both ways, so a program on your machine
sees an ordinary server at `http://127.0.0.1:<port>/v1`. When a session ends (the server answered,
or ssh gave up on a dropped link) the program's connection is closed at once, so a request fails
rather than waits.

To check it, ask the server who it is:

```bash
curl -s http://127.0.0.1:<port>/props
```

Its `model_alias` is the register entry's model key.

### The site role

In your site file, the screen role uses the register's entry and changes only where it is sent:

```yaml
roles:
  triage-screen:
    use: deepseek-v4-flash-cpu-think
    key_env: MODEL_SERVICE_TOKEN
    settings: {base_url: "http://127.0.0.1:<port>/v1"}
```

The entry fixes the kind (`openai_compat`), the model and every setting that identifies it, so the
role's model key is the entry's. `base_url` is a transport setting and does not enter the key.
The server checks no token: your ssh key is what admits you. OpenAI-style clients still send one,
so `key_env` names a variable that must hold some non-empty value, for example
`export MODEL_SERVICE_TOKEN=unused`. The entry's verdict is `fail`, so the screen runs shadowed
(see the README's `use:` section).

## Running the service

This half is for the owner, who has root on the node. One service account `<svc>` (home `<home>`,
which must be on the node's local disk) runs the server as a systemd user unit; members reach it
only through the relay in their key's line. `<share>` is a folder on the group's NFS share in
which the account may create a folder of its own, `<share>/<svc>`; that folder holds the weights
(about 155 GB, kept off the node's system disk) and nothing else. Every statement below about
sshd, ssh, systemd, journald, loginctl, sudo, singularity or NFS is their documented behaviour;
none of it has been measured on the node.

### The account (as root, once)

```bash
useradd --uid <UID> --create-home --shell /bin/bash <svc>
loginctl enable-linger <svc>
sudo -u <svc> mkdir -m 700 <share>/<svc>
```

- `<UID>` must be a user number nobody else has on the node or on the share: an NFS share knows a
  file's owner by that number alone, so an account sharing it with a person would own that
  person's files there. `getent passwd <UID>` prints nothing for a number free on the node; ask
  the share's administrators about the share.
- The account needs a real shell: sshd runs a key's forced command through it. It gets no
  password, so it is entered only with a listed key, or by root through `sudo`. If the node's
  sshd has `UsePAM no`, sshd refuses even a key for an account whose password is locked, and
  `usermod -p '*' <svc>` (no password, not locked) is needed.
- `loginctl enable-linger` starts the account's systemd user manager at boot and keeps it running
  while nobody is logged in, so the unit runs always.
- The folder on the share is created by the account itself, not by root: an NFS share usually
  maps the client's root to an unprivileged user (root squashing), so root can neither create a
  folder there for the account nor hand one over. The account must be allowed to write in
  `<share>` for this, for example as a member of the group that owns it.

### The files (as the account)

The rest is done as the account. `systemctl --user` needs `XDG_RUNTIME_DIR`, which `sudo` does not
set:

```bash
sudo -iu <svc>
export XDG_RUNTIME_DIR=/run/user/$(id -u)
```

```text
<home>/model-service/          mode 700
    serve-model.sh             the launcher, executable
    service.env                its settings, mode 600
    model-relay.py             the forced command of every member's key
    model-service.service      the unit, copied to <home>/.config/systemd/user/
    curator-llama.sif          the image
    run/                       mode 700: the server's socket, model.sock
<share>/<svc>/                 mode 700
    weights/                   the register entry's weight files
```

```bash
mkdir -m 700 <home>/model-service <home>/model-service/run
mkdir <share>/<svc>/weights
singularity pull <home>/model-service/curator-llama.sif docker://ghcr.io/chd-atlas/curator-llama@sha256:<digest>
sha256sum <home>/model-service/curator-llama.sif
cd <home>/model-service
for name in serve-model.sh model-relay.py model-service.service; do
  singularity exec <home>/model-service/curator-llama.sif \
    sh -c 'cat "$(chd-curator job-script "$1")"' sh "$name" > "$name"
done
chmod 700 serve-model.sh
```

The image is a program the service runs, so it stays in the account's home on the node's local
disk, never on the share: root on any machine that mounts the share could replace a file there
between the launcher's sha256 check and singularity's start. `<digest>` is
the hex after `@sha256:` in the reference of the image release to run, which the tag build of this
repository's image workflow prints (its step "Push and print the digests"); a pull by digest
fetches that image even after a tag moves. The `.sif` file's own sha256, which `sha256sum` prints, is a different
number: it is the one `IMAGE_SHA256` holds.

The three files are copied out of the image the service runs, so they are the same curator
version (or copy them from `src/chd_curator/workflow/jobs/` in this repository at the image's
curator commit, its label `org.opencontainers.image.revision`). Put the entry's weight files in
`<share>/<svc>/weights/`: its `settings.weights` in the register names the repository, the
revision and each file's name, size and sha256. Leave nothing else there whose name ends like a
pinned file; the launcher refuses a pin that two files match.

### service.env

```sh
MODEL_ROLE=triage-screen
MODEL_ENTRY=deepseek-v4-flash-cpu-think
WEIGHTS_DIR=<share>/<svc>/weights
IMAGE=<home>/model-service/curator-llama.sif
IMAGE_SHA256=<the image's sha256>
SOCKET=<home>/model-service/run/model.sock
# optional
CPUS=<cpu list>
NUMACTL="<numactl options>"
```

| Variable | Meaning |
|---|---|
| `MODEL_ROLE`, `MODEL_ENTRY` | The register entry the server runs: its role and its name. |
| `WEIGHTS_DIR` | The folder holding the entry's weight files; the one folder the launcher binds into the image (beside singularity's defaults). |
| `IMAGE` | The curator-llama image file, in the account's home (never on the share). |
| `IMAGE_SHA256` | The image file's sha256, as `sha256sum` prints it. Take it again after every pull. |
| `SOCKET` | The server's socket. Its folder must be the account's and mode 700. It must be in the account's home, which singularity binds into the image by default. Every member's key line names this path. |
| `CPUS` | Optional. A `taskset -c` CPU list the server is pinned to. List at least the entry's `cores` CPUs (64 for run 3's entry): the server runs that many threads whatever it holds. |
| `NUMACTL` | Optional. Options for `numactl`, put before `taskset`. |
| `MODEL_REGISTER` | Leave it out: the register inside the image is used. Only the tests set it. |

The launcher reads this file with bash's `source` (one `NAME=value` per line; quote a value holding
a space) and nothing else: these names are cleared from its environment first. Make it `chmod 600`.
The server's flags are `-m` the entry's first weight file in `WEIGHTS_DIR`, `-np` the entry's
`slots`, `-c` slots × `context_per_slot`, `-t` its `cores`, its `server_args`, then `--host`
`SOCKET`, `--alias` its model key, `--no-webui` and `--no-slots`. No thread, slot or context value
is taken from the node.

Before anything starts, the launcher refuses with exit 2, a configuration error: a settings file
not given as an absolute path (the unit gives one), a missing setting, a tool it needs missing from
`PATH` (`curl`, `singularity`, `sha256sum`, `stat`; `taskset` with `CPUS`, `numactl` with
`NUMACTL`), a socket folder that is not the account's or not mode 700, a file at the socket's path
that is not a socket, a llama.cpp `config.ini` at `$HOME/.config/llama.cpp/` (or at
`$XDG_CONFIG_HOME/llama.cpp/` when that is set), `HOME` not set, a curl that cannot run the socket
check (too old for `--unix-socket`, say), and an entry that `python -m chd_curator.service`
refuses. That step checks the entry's flags
first, so a configuration error is reported at once, and then its weight files, read in full at
every start (about 155 GB for run 3's entry): a file whose size or sha256 differs from its pin is
refused. A flags step that fails is refused whatever it printed: with exit 2, or with exit 1
when it exits 3 (below).
It refuses with exit 1, which the unit retries a minute later: a weights folder it cannot read
and enter (the share not mounted yet, at boot or after a power cut, say), a weight file the flags
step cannot read (its exit 3: an I/O error, say, or a file the account may not read), an image
that cannot be read or whose sha256 differs, a socket on which something answers (a server still
loading included), and a socket on which something accepts a connection and gives no HTTP answer:
a second server would load the model a second time beside the first. Only a socket file nobody
listens on (the connection is refused: a crashed server's) is removed. Then it replaces itself
with `singularity exec --cleanenv`, which runs `llama-server`. `--cleanenv` passes the server no
`LLAMA_ARG_*` variable (llama.cpp reads them as flags) and none of the account's other variables,
beyond the short list singularity always passes (`TERM` and the proxy variables such as
`http_proxy`) and any variable named `SINGULARITYENV_…` (or `APPTAINERENV_…`), which it hands on
under the name after the prefix. The launcher refuses (exit 2) to start while a `SINGULARITYENV_…`
or `APPTAINERENV_…` variable is exported (one set in the settings file without `export`, and not
already in the launcher's environment, never reaches singularity and is not refused). It also
refuses while `$HOME/.config/llama.cpp/config.ini` exists (a dangling symlink included):
llama.cpp reads such a file before the environment and the command line, and singularity binds the
account's home, so it would set whatever the flags leave unset (thread, cache and logging options,
an API key) while the answers keep the entry's model key. Under `--cleanenv` singularity-ce 3.11.5
sets `HOME` inside to the account's home (its passwd entry; read in the source, not measured on
the node), which the launcher's `$HOME` equals under the unit and under `sudo -iu`. The check of
`$XDG_CONFIG_HOME/llama.cpp/config.ini`, when the launcher's own environment sets
`XDG_CONFIG_HOME`, is a conservative over-refusal: `--cleanenv` does not pass that variable, so
llama.cpp inside never sees it. Remove the file.

### The unit

```bash
mkdir -p <home>/.config/systemd/user
cp <home>/model-service/model-service.service <home>/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user start model-service
systemctl --user enable model-service
systemctl --user status model-service
journalctl --user -u model-service
```

`start` runs it now and `enable` at every boot (`WantedBy=default.target`, the target the user
manager starts). `status` says whether it runs and shows the last lines of its log;
`journalctl --user -u model-service` shows the whole log (`-f` follows it): the launcher's refusals
and the server's own output. Both may show no log lines: journald gives a user a journal file of
their own only when the journal is kept on disk and the user's number is outside the system range
(journald.conf(5), `SplitMode=`), and otherwise writes the account's lines to the system journal,
which an unprivileged account cannot read. Root then reads them with `journalctl _UID=<UID>`.
`systemctl --user stop model-service` stops it;
`systemctl --user restart model-service` runs it again after `service.env`, the image or the
weights changed. The unit has `Restart=on-failure`, `RestartSec=60` and
`RestartPreventExitStatus=2` (systemd.service(5)), and `StartLimitIntervalSec=1h` and
`StartLimitBurst=5` in `[Unit]` (systemd.unit(5)):

- an exit-2 refusal (a configuration error, a weights mismatch among them) stops the service until
  the operator fixes the cause and runs `systemctl --user restart model-service`;
- an exit-1 refusal (a weights folder or weight file that cannot be read while the share is not
  mounted, a server already on the socket) is retried a minute later, so it repeats in the log
  every minute, at most five times in an hour (the cap, below);
- a server that exits with any status but 0 or 2, or is killed by SIGKILL (the OOM killer, say),
  is started again a minute later, under the same cap;
- a server stopped by SIGTERM, SIGINT, SIGHUP or SIGPIPE (a plain `kill <pid>` sends SIGTERM) is
  not: systemd counts those signals, like status 0, as a clean exit. How llama-server itself ends
  on SIGTERM has not been measured. A `stop` is never restarted.

The cap exists because each start re-checks ~155 GB of weights, so a server that fails the same
way after every start would re-read them forever. A unit started more than five times within an
hour is refused further starts and stays failed, with result `start-limit-hit`; manual starts
count too (systemd.unit(5); documented behaviour, not measured on the node). `systemctl --user
status model-service` shows it. The operator fixes the cause, then runs
`systemctl --user reset-failed model-service` and `systemctl --user start model-service`. The
trade-off: a crash loop costs at most five re-checks of the weights an hour, and a share that is
not mounted within about five minutes of a start needs a manual start.

### Adding a member

A member sends the public half of a key made for the service alone (the member half, above). As
the account, make the key file once:

```bash
mkdir -p -m 700 <home>/.ssh
touch <home>/.ssh/authorized_keys
chmod 600 <home>/.ssh/authorized_keys
```

and add one line per member, on one line, with the account's home written out:

```text
restrict,command="/usr/bin/python3 <home>/model-service/model-relay.py <home>/model-service/run/model.sock" ssh-ed25519 AAAA… <member> model service
```

The line names the node's own `/usr/bin/python3` (3.9) by its absolute path, so neither `PATH` nor
a module system chooses the interpreter. The key's comment (here `<member> model service`) is what
finds the line again. sshd ignores a key file or `.ssh` folder that other users can write
(`StrictModes`, its default). The line holds from the member's next connection on; the server is
not restarted.

### Revoking a member

Delete the member's line. sshd reads the file at each new connection, so the key is refused from
the next one on. That alone is not prompt: it does not end a connection already open, and a
member's ssh keeps one open (with `ControlMaster auto` and `ControlPersist 10m`, every request
shares one master connection, which closes 10 minutes after its last request, so never while
requests keep coming). To end it now, either

- as root, find that connection's sshd process in the system log by the key's fingerprint and kill
  it. `ssh-keygen -lf <the member's .pub>` prints the fingerprint (`SHA256:…`); sshd logs each
  accepted key as `Accepted publickey for <svc> from <address> port <port> ssh2: ED25519 SHA256:…`,
  on a line that names the connection's sshd process (`sshd[<pid>]`, or `sshd-session[<pid>]` in
  newer OpenSSH). `journalctl | grep 'SHA256:<fingerprint>'` finds the line,
  `ps -p <pid> -o pid,user,args` shows whether that process still runs, and `kill <pid>` ends the
  connection; or
- as the account, end every member's open connection at once with `pkill -u <svc> sshd`: each
  connection runs as an sshd process of the account's own (newer OpenSSH names it `sshd-session`,
  which the pattern also matches). Run it from `sudo -iu <svc>`, not from an ssh login as the
  account, which it would end too. A request in flight fails; members whose keys remain reconnect
  at their next request.
