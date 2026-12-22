# Hooks

Jumpstarter supports lifecycle {term}`hook`s that execute shell scripts automatically before or after a {term}`lease`.

A `beforeLease` hook runs after a lease is assigned but
before {term}`driver`s are available to the {term}`client`, and an `afterLease` hook runs after
the {term}`session` ends but before the lease is released. Hooks are optional and
configured in the [exporter config](exporters.md#exporter-config).

Hooks execute on the {term}`exporter` {term}`host` using a configurable interpreter (defaulting
to `/bin/sh`) and can use the {term}`j` CLI to interact with drivers locally on the
exporter. The `exec` field lets you choose a different interpreter such as
`/bin/bash` or `python3`. The `script` field accepts either an inline script
or a path to a script file on disk. Common use cases include powering on
{term}`device`s, validating hardware state, flashing firmware, and cleaning up after
tests.

## How Hooks Work

The following diagram shows the full lifecycle of a lease with both hooks
configured:

```{mermaid}
sequenceDiagram
    participant Controller
    participant Exporter
    participant Hook as Hook Script
    participant Client

    Client->>Controller: Request lease
    Controller->>Exporter: Assign lease
    Exporter->>Exporter: Status: BEFORE_LEASE_HOOK
    Exporter->>Hook: Execute beforeLease script
    Note over Hook: j power on
    Hook-->>Exporter: Exit code 0
    Exporter->>Exporter: Status: LEASE_READY
    Exporter->>Client: Drivers available
    Client->>Exporter: Use drivers...
    Client->>Exporter: End session
    Exporter->>Exporter: Status: AFTER_LEASE_HOOK
    Exporter->>Hook: Execute afterLease script
    Note over Hook: j power off
    Hook-->>Exporter: Exit code 0
    Exporter->>Exporter: Status: AVAILABLE
    Client->>Controller: Release lease
```

The exporter transitions through these states during a lease:

1. **Lease assigned** - The {term}`controller` assigns a lease to the exporter.
2. **`BEFORE_LEASE_HOOK`** - The `beforeLease` script runs. Driver access is
   blocked until the hook completes successfully.
3. **`LEASE_READY`** - The hook succeeded and the client can now access
   drivers.
4. **Client session** - The client uses drivers normally.
5. **Session ends** - The client ends its session (`jmp shell` does
   this when it exits, for a lease it acquired itself) or the lease ends.
6. **`AFTER_LEASE_HOOK`** - The `afterLease` script runs. The session remains
   open so `j` commands can still interact with drivers.
7. **`AVAILABLE`** - The hook completed and the lease is released. The
   exporter is ready for the next lease.

```{note}
If no hooks are configured, the exporter transitions directly from lease
assignment to `LEASE_READY` and from session end to `AVAILABLE`.
```

### Lease Steps

The exporter takes a lease through these steps. After each one, and whenever it is
told something new, it looks at how far the hooks got and picks the next:

<!-- A test in lease_steps_test.py fails when the arrows are not the ones the exporter can take. -->

```{mermaid}
stateDiagram-v2
    [*] --> SET_UP: new lease
    [*] --> SERVE: restart
    [*] --> CLEAN_UP: restart
    [*] --> RELEASE: restart
    [*] --> HOLD: restart
    SET_UP --> SERVE: set up
    SET_UP --> CLEAN_UP: setup failed or lease ended
    SET_UP --> CLOSE: exporter stops
    SERVE --> CLEAN_UP: session or lease ended
    SERVE --> CLOSE: exporter stops
    CLEAN_UP --> RELEASE: a hook failed with endLease
    CLEAN_UP --> HOLD: cleaned up
    CLEAN_UP --> CLOSE: lease ended or exporter stops
    RELEASE --> HOLD: release requested
    RELEASE --> CLOSE: lease ended or exporter stops
    HOLD --> CLOSE: lease ended or exporter stops
    CLOSE --> [*]
```

- **`SET_UP`** runs the `beforeLease` hook.
- **`SERVE`** lets the client use the drivers.
- **`CLEAN_UP`** runs the `afterLease` hook.
- **`RELEASE`** asks the controller to end the lease.
- **`HOLD`** keeps the session open, so that the client can still read the outcome and
  the logs of the hooks.
- **`CLOSE`** closes the session.

An exporter that restarts goes on with the step that its lease needs, see
[Exporter Restarts](#exporter-restarts).

The exporter logs what it is told, and each step with everything it was based on:

```text
Input assignment: demo (client alice) -> None
Lease demo: CLEAN_UP (before=SUCCEEDED after=None held=False end_session=False stop=NONE resumable=True)
```

## Configuration

Hooks are configured in the `hooks` section of the {term}`exporter config` file:

```yaml
apiVersion: jumpstarter.dev/v1alpha1
kind: ExporterConfig
metadata:
  namespace: default
  name: demo
endpoint: grpc.jumpstarter.example.com:443
token: xxxxx
export:
  power:
    type: jumpstarter_driver_yepkit.driver.Ykush
    config:
      serial: "YK25838"
      port: "1"
hooks:
  beforeLease:
    script: |
      j power on
      sleep 5
    timeout: 60
    onFailure: endLease
  afterLease:
    script: |
      j power off
    timeout: 30
    onFailure: warn
```

### Field Reference

| Field                    | Type    | Default      | Description                                                                                                                                                                                |
| ------------------------ | ------- | ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `hooks.beforeLease`      | object  | *(none)*     | Hook that runs after lease assignment, before drivers are available                                                                                                                        |
| `hooks.afterLease`       | object  | *(none)*     | Hook that runs after the session ends, before the lease is released                                                                                                                        |
| `hooks.<hook>.exec`      | string  | *(auto)*     | Interpreter used to execute the script. Auto-detected from file extension when not set (`.py` uses the exporter's Python, `.sh` uses `/bin/sh`). Defaults to `/bin/sh` for inline scripts. |
| `hooks.<hook>.script`    | string  | *(required)* | Inline script or path to a script file (auto-detected)                                                                                                                                     |
| `hooks.<hook>.timeout`   | integer | `120`        | Maximum execution time in seconds                                                                                                                                                          |
| `hooks.<hook>.onFailure` | string  | `"warn"`     | Action on failure: `"warn"`, `"endLease"`, or `"exit"`                                                                                                                                     |
| `hooks.<hook>.onInterrupt` | string | `"rerun"`   | What to do with a hook that an exporter restart cut off: `"rerun"` or `"fail"`. See [Exporter Restarts](#exporter-restarts)                                                               |

### Script Modes

The `script` field supports two modes, detected automatically:

- **Inline script** (default): When the value contains multiple lines or does
  not point to an existing file, it is passed to the interpreter with the `-c`
  flag (e.g. `/bin/sh -c "echo hello"`).
- **Script file**: When the value is a single line that matches an existing file
  on disk, the interpreter runs the file directly (e.g. `/bin/bash /opt/hooks/setup.sh`).

When `exec` is not set and the script is a file, the interpreter is
auto-detected from the file extension:

| Extension | Interpreter                          | Notes                                                                         |
| --------- | ------------------------------------ | ----------------------------------------------------------------------------- |
| `.py`     | Exporter's Python (`sys.executable`) | Has access to all installed packages including the Jumpstarter client library |
| `.sh`     | `/bin/sh`                            | POSIX shell                                                                   |
| *(other)* | `/bin/sh`                            | Fallback for unrecognized extensions                                          |

Set `exec` explicitly to override auto-detection (e.g. `exec: /bin/bash` for
a `.sh` file that needs bash features).

## Environment Variables

Hook scripts receive a pre-configured environment that enables the `j` CLI to
communicate with the exporter session:

| Variable            | Description                                                                         |
| ------------------- | ----------------------------------------------------------------------------------- |
| `JUMPSTARTER_HOST`  | Unix socket path for `j` CLI access to the exporter session                         |
| `LEASE_NAME`        | Name of the current lease assigned by the controller                                |
| `CLIENT_NAME`       | Name of the client holding the lease, or that held it if it has ended               |
| `JMP_DRIVERS_ALLOW` | Set to `UNSAFE` to enable access to all drivers (hooks run locally on the exporter) |
| `JMP_MOTD_FILE`     | `beforeLease` only: path to a file; content written here is appended to the motd shown to the client |

These variables are set automatically. The hook uses a dedicated Unix socket
separate from the client connection to avoid protocol interference.

The hook environment is also configured to signal noninteractive mode. Even
though hooks run in a PTY (for line-buffered output), they are not interactive
sessions. The following variables are set to prevent programs from displaying
prompts or interactive UI:

| Variable              | Value            | Purpose                                             |
| --------------------- | ---------------- | --------------------------------------------------- |
| `TERM`                | `dumb`           | Disables colors, cursor movement, and terminal UI   |
| `DEBIAN_FRONTEND`     | `noninteractive` | Prevents `apt`/`dpkg` prompts on Debian-based hosts |
| `GIT_TERMINAL_PROMPT` | `0`              | Prevents Git from prompting for credentials         |

Additionally, `PS1` is removed from the environment so the shell does not
emit a prompt.

## Logging

Hook output is forwarded to the client. Every line written to
stdout or stderr by the hook script is captured and forwarded to the client
through the exporter's log stream. The `beforeLease` hook output is tagged
with the `BEFORE_LEASE_HOOK` log source, and `afterLease` output is tagged
with `AFTER_LEASE_HOOK`. Every client connected while a line is written
receives it, including clients a lease is shared with.

In {term}`distributed mode`, the exporter routes client connections only after
the `beforeLease` hook has finished. Records logged while no client is
connected are kept, at most the 256 most recent, and handed to the next client
that connects. A client that joins while another client is already connected sees
only output written after it joins, and any client may miss the beginning of a
long hook's output.

Hooks run inside a pseudo-terminal (PTY) to force line buffering, so output
reaches a connected client as each line is written rather than being held in a
block buffer. This means `echo` statements, `j` CLI output, and any other
text written to the terminal are not held back by buffering.

```{note}
Because hooks use a PTY, programs that detect terminal mode (such as
`grep --color=auto`) will behave as though running interactively.
```

## Failure Handling

The `onFailure` field controls what happens when a hook script exits with a
non-zero exit code or exceeds its timeout. A hook is considered failed when the
shell process returns a non-zero exit code or when execution exceeds the
configured `timeout`.

### `warn`

The default mode. The failure is logged as a warning and the lease lifecycle
continues as if the hook succeeded:

- **`beforeLease`**: Drivers are unblocked and the client can connect normally.
  The exporter status transitions to `LEASE_READY`.
- **`afterLease`**: The exporter returns to `AVAILABLE` and the lease is
  released normally.

This is useful for hooks that perform best-effort actions where failure should
not disrupt the workflow.

### `endLease`

The lease is ended and the client is notified of the failure:

The exporter requests release only when a hook fails with `onFailure: endLease`.
Successful cleanup, `warn`, skipped hooks, cancellation, and unexpected
orchestration errors do not request release. Normal completion is handled by
the client or controller expiry.

- **`beforeLease`**: The exporter status transitions to
  `BEFORE_LEASE_HOOK_FAILED`. The client discovers the failure through status
  polling and the lease is released. The interactive shell is skipped.
- **`afterLease`**: The exporter status transitions to
  `AFTER_LEASE_HOOK_FAILED`. Since the session has already ended, this
  primarily serves as a signal to the client that cleanup did not complete
  successfully. The exporter remains available for new leases.

This is the recommended mode for `beforeLease` validation hooks where you want
the client to know immediately that the device is not ready.

### `exit`

The exporter shuts down entirely with exit code `1` (Failure):

- **`beforeLease`**: The exporter status transitions to
  `BEFORE_LEASE_HOOK_FAILED`. The exporter then reports itself offline and
  shuts down once the lease ends, so the client can observe the failure
  status first.
- **`afterLease`**: The exporter status transitions to
  `AFTER_LEASE_HOOK_FAILED` and the exporter shuts down as soon as the
  lease has ended.

The exit code `1` signals to service managers such as `systemd` that the shutdown
was intentional. If your `systemd` unit uses `Restart=always`, you should
configure `RestartPreventExitStatus=1` to prevent automatic restarts after an
`exit` failure.

```{warning}
The `exit` failure mode is a drastic action intended for critical failures
where the device may be in an unusable state. It takes the exporter offline
until manually restarted. Use `endLease` for most validation scenarios and
reserve `exit` for critical failures.
```

### Timeout Behavior

When a hook exceeds its `timeout`, the script and everything it started are
terminated with `SIGTERM`, followed by `SIGKILL` if they do not exit within a
second. The resulting failure is then handled according to the `onFailure` setting,
exactly as if the script had exited with a non-zero exit code.

### Hooks That Cannot Run

If the exporter fails to run an `afterLease` hook at all, for example because the
system is out of terminals, nobody knows what state the device is in. The exporter
then reports `AFTER_LEASE_HOOK_FAILED` and takes no other lease until it is
restarted.

## Stopping the Exporter

On `SIGTERM`, `SIGINT` or `SIGQUIT`, a hook that is running gets `stopGrace`
seconds to finish. They count from the signal, and a hook that follows shares them.
What is still running after that is cut off, in the same way as on a timeout. A
second signal cuts it off at once, unless it arrives within a second of the first,
as service managers can signal the exporter twice.

`stopGrace` is 25 seconds by default and is set in the
[exporter config](../getting-started/configuration/files.md). Keep it below the stop
timeout of the service manager: `TimeoutStopSec=` in a systemd unit (90 seconds by
default), `StopTimeout=` in a Quadlet unit (10 seconds by default) or
`terminationGracePeriodSeconds` in Kubernetes (30 seconds by default).

To let the current lease end first, send `SIGHUP` instead.

## Exporter Restarts

Hooks belong to the {term}`lease`, not to the exporter process. When the exporter
stops during a lease (on `SIGTERM`, `SIGINT` or `SIGQUIT`, when the controller
rejects it, or in a crash), the lease stays, and the exporter goes on with it when
it starts again. Client connections drop, and `afterLease` does not run yet.

What the restarted exporter does depends on how far the hooks got:

| Hooks                                | Lease still active                    | Lease ended in the meantime |
| ------------------------------------ | ------------------------------------- | --------------------------- |
| `beforeLease` finished               | serves clients again; no hook runs    | runs `afterLease`           |
| `beforeLease` cut off                | follows `onInterrupt`                 | runs `afterLease`           |
| `beforeLease` failed with `endLease` | releases the lease; skips `afterLease` | skips `afterLease`          |
| `beforeLease` failed with `exit`     | waits for the lease to end; skips `afterLease` | skips `afterLease`  |
| `afterLease` cut off                 | follows `onInterrupt`                 | follows `onInterrupt`       |

The controller gives the exporter no new lease until the `afterLease` hook it
still owes is done, so cleanup never runs on a device that someone else uses.

### Hooks Cut Off by a Restart

A hook that was running when the exporter stopped may have done any part of its
work. `onInterrupt` says what to do with it:

- `rerun` (default): run it again. After 3 attempts it fails instead, and
  `onFailure` applies. `LEASE_NAME` stays the same, so a script can tell that it
  has run for this lease before.
- `fail`: do not run it again. It fails, and `onFailure` applies. Use this for a
  hook that must not run twice.

### Requirements

The controller must keep a record of each lease's hooks; it is in
`status.leaseHooks` of the Exporter resource. The exporter starts a hook only once
the controller has stored that it is running, so a lease waits while the controller
cannot be reached.

With a controller that keeps no such record, or with `exitOnLeaseEnd`, an exporter
that stops during a lease runs the `afterLease` hook first, and one that starts
during a lease runs the `beforeLease` hook. The `afterLease` hook only gets what is
left of `stopGrace`, which is nothing after a `beforeLease` hook that took all of it.

```{note}
Going on with a lease does not reset the device, but some drivers do not keep it
running: when the exporter stops, the Tasmota power driver switches its outlet off
and the Android emulator driver stops its emulator, and the QEMU driver does not
find a VM that it started before the restart. The `beforeLease` hook does not run
again to start the device.
```

## Use Cases

### Device Initialization

Power on the device and wait until it is reachable over SSH before the client
connects:

```yaml
hooks:
  beforeLease:
    script: |
      echo "Powering on device..."
      j power on
      echo "Waiting for SSH to become available..."
      for i in $(seq 1 30); do
        if j ssh -o ConnectTimeout=2 echo "Device ready"; then
          exit 0
        fi
        sleep 1
      done
      echo "Device did not become reachable"
      exit 1
    timeout: 120
    onFailure: endLease
```

Note that the `j ssh` command does not have a built-in connection timeout, so
each attempt uses the system SSH default (typically ~30 seconds). Passing
`-o ConnectTimeout=2` keeps each retry attempt short so the loop can complete
within the hook's `timeout`.

### Device Cleanup

Power off the device after each lease to ensure a clean environment for the
next user:

```yaml
hooks:
  afterLease:
    script: |
      echo "Cleaning up..."
      j power off
    timeout: 30
    onFailure: warn
```

### Firmware Flashing

Flash known-good firmware before each test session to guarantee a consistent
starting state:

```yaml
hooks:
  beforeLease:
    script: |
      echo "Flashing firmware..."
      j storage flash /var/lib/jumpstarter/images/firmware.bin
      j power cycle
      sleep 10
    timeout: 180
    onFailure: endLease
```

### Using Bash

Set `exec: /bin/bash` to use bash-specific features such as `[[ ]]` tests,
arrays, and process substitution:

```yaml
hooks:
  beforeLease:
    exec: /bin/bash
    script: |
      echo "Checking device readiness..."
      [[ -c /dev/ttyUSB0 ]] || { echo "Serial device missing"; exit 1; }
      j power on
    timeout: 60
    onFailure: endLease
```

### Using Python

Point `script` to a `.py` file. The exporter auto-detects the `.py`
extension and runs it with its own Python interpreter, so the hook has
access to all installed packages including the Jumpstarter client library.
Python hooks can use the driver client APIs directly by importing
`jumpstarter.utils.env.env`, which connects to the local exporter session
via the `JUMPSTARTER_HOST` socket automatically.

Exporter config:

```yaml
hooks:
  beforeLease:
    script: /opt/jumpstarter/hooks/prepare_device.py
    timeout: 60
    onFailure: endLease
```

`/opt/jumpstarter/hooks/prepare_device.py`:

```python
import os
from jumpstarter.utils.env import env

lease = os.environ["LEASE_NAME"]
print(f"Preparing device for lease {lease}")

with env() as client:
    client.power.on()
    print("Power on complete")
```

The `env()` context manager returns a `DriverClient` whose attributes
correspond to the exported drivers (e.g. `client.power`, `client.storage`).
This is the same API used by the `j` CLI and by test scripts connecting to
an exporter.

### Using a Script File

Point `script` to an existing file on disk instead of writing the script
inline. The interpreter runs the file directly:

```yaml
hooks:
  beforeLease:
    exec: /bin/bash
    script: /opt/jumpstarter/hooks/prepare_device.sh
    timeout: 120
    onFailure: endLease
```

## Best Practices

- Keep hook scripts short and focused on a single concern (initialization or
  cleanup).
- Set an appropriate `timeout` for each hook. The default of 120 seconds may be
  too generous for simple scripts and too short for firmware flashing.
- Use `onFailure: endLease` for `beforeLease` validation so clients get
  immediate feedback when a device is not ready.
- Use `onFailure: warn` for `afterLease` cleanup unless leaving the device in a
  bad state poses a safety risk.
- Reserve `onFailure: exit` for critical failures that require manual
  intervention.
- Hook output is forwarded to the client. Include informative
  `echo` statements for observability.
- The interpreter is auto-detected from the file extension (`.py` uses the
  exporter's Python, `.sh` uses `/bin/sh`). Set `exec` explicitly to
  override (e.g. `exec: /bin/bash` for bash-specific syntax).
- The `j` CLI is available in hook scripts because `JUMPSTARTER_HOST` is set
  automatically. No additional configuration is needed.
