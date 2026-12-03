# The group's model service

One node runs the screen's model (`deepseek-v4-flash-cpu-think`, the register's entry for run 3)
for the whole group. Its server listens only on a Unix socket in a folder only the service account
can enter: there is no network port, and no other user of the node can reach it. A group member
reaches it through ssh, with a key that can do one thing: relay bytes to that socket.

The first half of this page is for a group member.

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
restrict,command="python3 <home>/model-service/model-relay.py <socket>" ssh-ed25519 AAAA… <your name> model service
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
