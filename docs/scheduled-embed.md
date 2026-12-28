# Scheduled embedding

Nothing re-embeds a project on its own. If nobody runs `carta embed`, the index drifts from the
docs and search quietly answers from old text. Two things help:

- `carta embed --if-due`, a form of `carta embed` made for a scheduler.
- A flag in `carta status` and in the SessionStart brief when a project's last embed is older than
  `embed.index_stale_days` (default 14, `0` turns it off).

Carta never installs a job itself. The recipes below are for you to copy.

## What `--if-due` does

It exits 0 at once, printing nothing, when any of these is true:

- the last run on this machine is newer than `embed.if_due_interval_hours` (default 20);
- no doc is new, pending or changed (this counts as a run, so the index is not flagged as old);
- another `carta embed` is already running in the project;
- the config names a server this machine has not trusted (`carta trust`, see
  [split-host.md](split-host.md#trusted-servers)). `carta status` and `carta doctor` say so.

Otherwise it runs a normal `carta embed`. Its progress output is dropped; warnings and failures go
to stderr, and the exit status is 1 if any file failed. If nothing got through, for example because
Qdrant or Ollama was down, the run does not count and the next tick tries again.

So schedule it **every hour** and let the interval decide. A laptop that was asleep at 02:00 then
catches up within an hour of waking. The interval is 20 hours, not 24, so that a once-a-day job
does not skip a day when the previous run ended a few minutes later than usual.

`--if-due` covers the normal embed only. The slow visual pass (`carta embed --visual`) is not
included.

Before you schedule it:

- Use absolute paths. Schedulers start with a short `PATH`; `command -v carta` prints the path to
  use. The examples use `/home/me/.local/bin/carta` and `/home/me/projects/widgets`.
- Keys for a remote Qdrant or Ollama must be saved with `carta auth set` (see
  [split-host.md](split-host.md)). Variables from your shell profile are not visible to the job.
- The job embeds to whatever `qdrant_url` and Ollama URLs the project's `.carta/config.yaml` names
  when it runs, and `git pull` can change that file. It only uses servers you have trusted, so
  run `carta trust` in the project first if any is on another machine.

## macOS: launchd

Save as `~/Library/LaunchAgents/com.example.carta-embed.widgets.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>             <string>com.example.carta-embed.widgets</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/me/.local/bin/carta</string>
    <string>embed</string>
    <string>--if-due</string>
  </array>
  <key>WorkingDirectory</key>  <string>/Users/me/projects/widgets</string>
  <key>StartInterval</key>     <integer>3600</integer>
  <key>ProcessType</key>       <string>Background</string>
  <key>StandardErrorPath</key> <string>/Users/me/Library/Logs/carta-embed.widgets.log</string>
</dict>
</plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.carta-embed.widgets.plist  # load
launchctl kickstart gui/$(id -u)/com.example.carta-embed.widgets                               # run now
launchctl bootout gui/$(id -u)/com.example.carta-embed.widgets                                 # remove
```

macOS may block background jobs from reading `~/Documents`, `~/Desktop` or `~/Downloads`. Keep the
project elsewhere if the log shows "Operation not permitted".

## Linux: systemd user timer

`~/.config/systemd/user/carta-embed-widgets.service`:

```ini
[Unit]
Description=Carta embed (widgets)

[Service]
Type=oneshot
WorkingDirectory=/home/me/projects/widgets
ExecStart=/home/me/.local/bin/carta embed --if-due
Nice=10
```

`~/.config/systemd/user/carta-embed-widgets.timer`:

```ini
[Unit]
Description=Hourly Carta embed check (widgets)

[Timer]
OnCalendar=hourly
RandomizedDelaySec=300
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now carta-embed-widgets.timer
journalctl --user -u carta-embed-widgets.service      # warnings and failures
systemctl --user disable --now carta-embed-widgets.timer
```

A user timer runs only while you are logged in, unless you run `loginctl enable-linger`.

## cron

```cron
17 * * * * cd /home/me/projects/widgets && /home/me/.local/bin/carta embed --if-due
```

cron mails whatever a job prints, so with a working mail setup you hear only about problems.

## Check it

`carta status` shows the last run and flags an index past the threshold:

```
  age     last embed 93 days ago on this machine (threshold 14) — run carta embed, or schedule carta embed --if-due
```

The time of the last run is kept per checkout under `~/.carta/embed-runs/` (`$CARTA_HOME`), outside
the repository. Only a full `carta embed` counts: `--visual`, a single file or an import does not.
If another machine embeds the project into a shared Qdrant, this one does not know, so its flag can
be wrong; set `embed.index_stale_days: 0` there. A project with no recorded run yet shows the age of
its newest embedded document instead. Git worktrees also count their main checkout's runs. With
session memory on and approved, the SessionStart brief carries the same warning as one line, inside
its 15-line limit.
