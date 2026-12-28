# zrun

Build a Zandronum mod and launch it from the same terminal command in any editor. On WSL you can keep your compiler and sources in Linux and run the Windows engine. Existing packages work without a project. Every launch appends `+set fullscreen 0` to keep the game in a window without selecting a new display resolution.

## Install

Use Python 3.10 or newer on Windows, macOS, Linux or WSL. On Windows, use `py` in place of `python3`. The launcher uses only the standard library.

```sh
git clone https://github.com/masuexe/zrun.git
cd zrun
python3 zrun.py --help
```

For a global command, run `uv tool install .` or `pipx install .` in the checkout. You can also put the executable `zrun.py` on your PATH as `zrun`. Install inside WSL if you build there.

## Find the engine

Run `zrun which` from any directory to see the default executable. Use `zrun which --json` for the path and detected platform. This command ignores project settings. To inspect a particular project, run `zrun check` for a preview or `zrun doctor` to check dependencies.

For normal launches, an explicit project `program` or `play --engine` wins. If you omit it, zrun uses `ZRUN_ENGINE` when set. Otherwise it looks for `zandronum` on PATH and then in common install locations. The literal program name `zandronum` requests that lookup directly.

| Platform | Examples of locations checked after PATH |
| --- | --- |
| Windows | Program Files, per-user Programs and `C:/Games/Zandronum` |
| macOS | `~/Applications/Zandronum.app`, `/Applications/Zandronum.app` and Homebrew bin directories |
| Linux | `~/.local/bin`, `/usr/games` and `/opt/zandronum` |
| WSL | Linux locations followed by Windows installs under `/mnt/c`. PATH also accepts `zandronum.exe`. |

For a custom installation, set `ZRUN_ENGINE` to an absolute executable path on that machine. macOS also accepts a path ending in `.app`. zrun reads `CFBundleExecutable` and runs the program inside the bundle so it can track the game process.

## Play existing mods

Pass files in load order. Supply your own engine, IWAD and mods.

```sh
zrun play --iwad wads/doom2.wad mods/example.pk3 --map MAP01
zrun play --engine /mnt/c/Games/Zandronum/zandronum.exe --iwad /mnt/c/wads/doom2.wad base.pk3 addon.wad --map MAP01
```

The `play` command skips project discovery and builds. To save the first example, copy the [portable zandronum.json](examples/portable/zandronum.json) into the directory containing `wads/` and `mods/`, adjust the filenames and run `zrun run`.

## Use a project

From the mod directory, set an editor task to run `zrun` after saving. Only build or launch trusted projects. Project files can select executables and run commands with your permissions.

| Command | Behavior |
| --- | --- |
| `zrun` | Build and launch the default profile |
| `zrun "Local test"` | Build once and launch a named host/client pair |
| `zrun run Solo` | Launch an existing build |
| `zrun build` | Build and check for a nonempty output |
| `zrun list` | Show profiles, pairs and the default (*) |
| `zrun check "Local test"` | Preview paths and build step count without running the project |
| `zrun start --build` | Build and start one background game |
| `zrun diagnose --wait 180` | Check game errors and wait up to three minutes for map entry |
| `zrun doctor` | Check dependencies of the default profile |
| `zrun doctor "Local test"` | Check both profiles of a host/client pair |
| `zrun doctor --all` | Check each profile once and verify that pairs share a build |

Use `-c NAME` to disambiguate names that match commands. The launcher searches upward from `--file` first, then `-C DIRECTORY` or the current directory. At each level it prefers `zandronum.json` over `.vscode/zandronum.json`. A standalone `cbins_config.json` marks a project boundary and needs launch settings. The older task flags `--directory`, `--configuration`, `--check`, `--build-only` and `--build-and-run` are accepted. No arguments now means build and launch. Use `run` for a launch-only task.

### Minimal zandronum.json

```json
{
  "build": [["bash", "tools/build.sh"]],
  "buildOutput": "out/build.pk3",
  "preArgs": ["-iwad", "${projectRoot}/wads/doom2.wad"],
  "postArgs": ["+map", "MAP01"]
}
```

Replace the build command with your project's own. See the [host/client example](examples/zandronum.json) for a CBINS project. Use a build command and output filename that work on the target machine. Stock CBINS 2.0 expects Windows ACC. WSL projects can use an existing Linux build script.

- Use strict JSON. Each build step is an argument array, run directly at the project root. A failed step or missing or empty output blocks launch. Your build handles freshness. Close any game using the package before rebuilding.
- The engine receives `preArgs`, then `-file` and the absolute build output, then `postArgs`. An explicit `args` array replaces that sequence. The output is still required. Use absolute resource paths or `${projectRoot}`. Other variables are `${workspaceFolder}`, `${buildOutput}`, `${python}` and `${launcherRoot}`.
- Named configurations inherit project fields. The active platform object (`windows`, `macos`, `linux` or `wsl`) overrides fields last. WSL applies `linux` first for compatibility, then `wsl`. Native Linux ignores `wsl`. For Windows engines under WSL, use Linux paths for build steps and output. zrun translates absolute engine arguments with `wslpath` and launches from the executable directory.
- A compound names two distinct configurations with identical build steps and output. The host starts first. The client starts after two seconds (adjust with `--delay 5`). The timer does not probe server readiness. Both processes must stay in the foreground. When one ends, zrun stops the other. Ctrl+C interrupts the session. For Windows executables launched from WSL, zrun adds a unique trailing switch and uses Windows PowerShell and CIM to stop the matching game on cancellation. Keep `powershell.exe` on the WSL PATH.
- `check` resolves the selected plan without checking file availability or printing argument values. Build tools and the game can still print sensitive output. Keep personal settings out of shared repositories.

For projects that need different engines, add the relevant overrides to the JSON object. Omit these fields to share a configuration across machines using automatic discovery.

```json
{
  "windows": { "program": "D:/Games/Zandronum/zandronum.exe" },
  "macos": { "program": "/Applications/Zandronum.app" },
  "linux": { "program": "/opt/zandronum/zandronum" },
  "wsl": { "program": "/mnt/d/Games/Zandronum/zandronum.exe" }
}
```

## Manage a background game

Run these commands in a project directory. Each project can have one managed game. Use the normal foreground command for host/client pairs.

```sh
zrun start "Solo" --build --json
zrun status --json
zrun logs --tail 40 --json
zrun restart --build --json
zrun stop --json
```

- `start [PROFILE]` uses the existing package by default. Add `--build` to build first. A second start fails with `ALREADY_RUNNING`.
- `status [ID]`, `logs [ID]`, `stop [ID]` and `restart [ID]` default to the most recent instance in this project. For automation, pass the exact `instance_id` from the start result. A stale ID cannot stop a newer game.
- `restart` rereads the latest instance's profile, stops that game, optionally builds, then returns a new ID and `previous_instance_id`. If the build fails, the game stays stopped. You can retry after fixing the problem. Earlier IDs remain available for status and logs.
- `stop` terminates the game and waits for it to exit. Save any progress first. Closing the window yourself also ends the session. On WSL the supervisor targets the Windows process by a unique launch marker. The reported `pid` belongs to the local child, which can be the WSL proxy.
- `logs` returns the last 100 lines of combined engine stdout and stderr. Choose 1 to 10,000 lines with `--tail`. The JSON fields are `lines` and `truncated`. Each read covers at most the final MiB. Windows games receive `-stdout`. Build output stays on the initiating terminal.

A successful `start` confirms process creation. Loading the map can take longer. Check `state` and the engine logs before interacting with the game. A successful `status` means the query succeeded, even when the game failed.

| State | Meaning |
| --- | --- |
| `none` | No instance recorded |
| `starting`, `running`, `stopping` | Supervisor is managing the game |
| `stopped` | A stop request completed |
| `exited`, `failed` | Game finished or failed to launch. Check `child_exit_code` or `launch_error` |
| `lost` | Supervisor disappeared. Check and close any surviving window manually before starting again |

State and logs stay outside the project in `$XDG_STATE_HOME/zrun` (default `~/.local/state/zrun`) or `%LOCALAPPDATA%/zrun` on Windows. Set `ZRUN_STATE_DIR` to an absolute private directory to override this location. Keep the same directory across commands. Logs remain on disk after exit and can contain personal data or engine messages. Delete old instance directories by ID only after the game has stopped. Keep the latest instance directory alongside its project's `current.json`.

## Inspect and control a running game

### Capture a screenshot

Run `zrun screenshot [ID] --json` for a managed instance. The result includes the PNG `path`, `width` and `height`. The image stays in the instance's private directory. Treat it as private game output.

- A Windows game launched from WSL or native Windows uses Windows Graphics Capture through Windows PowerShell. This captures the game window including its frame. Keep the window restored on an active desktop. The command skips the first frame because Windows can cache a startup image. A minimized game, an unavailable desktop, a blocked capture API or a window that stops presenting frames can produce `CAPTURE_FAILED`.
- A game started with `--bridge` uses the engine's own screenshot command. Use PNG for `screenshot_type`. This also works for an offscreen renderer that supplies a screenshot buffer.

### Send console commands

Console interaction requires a native [Zandronum MCP hooks engine](https://github.com/rc4l/ZandronumMCP). The standard Windows game still supports normal launches, diagnostics and window capture. In WSL, use a Linux hooks executable for console interaction. Run zrun in native Windows Python to use a Windows hooks executable.

Set `ZANDRONUM_EXE` to the hooks executable or use a profile whose program is already a hooks build. Only `--bridge` launches prefer this environment variable over the project engine. The game files and launch arguments still come from the profile.

```sh
zrun start --bridge --build --json
zrun console "gameversion" --wait 120 --json
zrun console "get fullscreen" --json
zrun console "map MM2DW1" --json
zrun screenshot --json
zrun stop
```

For automation use `zrun console "get fullscreen" --id "$id" --json` to pin the target. A restart preserves bridge mode and returns a new ID. Keep the same engine setting across restarts. A plain `start` after stopping goes back to the profile's default engine.

- Pass one trusted console command as a single argument. No line breaks, semicolons or comments. A console command can change the game or its settings. Do not send credentials. Responses and command markers can appear in the console, HUD and logs.
- The hooks engine listens on a local loopback port. Use bridge mode on a trusted machine. zrun checks the engine PID before sending and permits one runtime interaction at a time per instance. Keep other MCP clients on separate instances.
- `lines` contains the response between unique echo markers. Success confirms console dispatch. A map change or other deferred effect may still be in progress. Check `diagnose` and `logs` for the result.
- Console and screenshot requests default to a 10-second timeout. Use `--wait SECONDS` to allow for engine startup. If the reply is incomplete, `COMMAND_UNCONFIRMED` means the command may have run. Check the game before repeating it. zrun never automatically resends it.

## Diagnose a running game

Use `doctor` to check a project before launch. Use `diagnose [ID]` to inspect a managed game. The default is the latest instance in this project.

```sh
zrun start --build --json
zrun diagnose --wait 180 --json
zrun diagnose --json
zrun logs --tail 40
```

For unattended runs, pass the ID returned by `start` or `restart` to each command. For example, `zrun diagnose "$id" --wait 180 --json` checks that specific instance even if a different one starts later.

- A snapshot returns immediately after inspection. Exit 0 means no recognized errors. Check `ready` separately. Add `--wait SECONDS` (up to 3600) to require readiness. Waiting ends on a detected error, map entry, termination or timeout. It leaves the game running and allows concurrent stop and restart commands.
- `map` identifies the last recognized level banner. Zandronum prints this before level initialization. `map_loaded` records a subsequent player or bot entry message on that map. `ready` also requires a running process and no recognized errors in the session. A new banner resets the entry evidence. Quiet solo games, translated messages or mods that suppress entry messages can leave readiness unconfirmed. This is a log-based estimate.
- Errors include DECORATE and other script diagnostics, ACS linking and runtime errors, missing resources and fatal engine messages. Warnings alone allow success. Check `errors` and `warnings` for `code`, `message`, `origin`, and where available `source`, `line` or `log_line`. Compiler output belongs to the build command.
- The scan starts at the beginning of the instance log. It retains the first 50 findings of each severity and reports totals in `error_count` and `warning_count`. `diagnostics_truncated` signals omitted findings. Live scans wait for a newline before parsing a partial line. Each line is inspected up to 64 KiB.
- `origin: launch` records missing absolute file operands when the game starts. Relative paths and wildcards are excluded from this check. `origin: log` comes from the engine output. Keep diagnostic results private if they contain local paths or game messages.
- Some Windows startup failures appear only in the error window. For new Windows instances, `diagnose` uses PowerShell to check the matching game's fatal error pane. Run it **before closing the window**. These details have `origin: windows_pane` and are available only while the pane is open. If the probe fails, `windows_pane` reports `unavailable` and log checks still run.

## Diagnose a project

Use `check` to see which project and engine zrun selected. Use `doctor` to verify dependencies before a build. Neither command runs project commands or starts the engine.

`doctor` checks the executable, direct build commands, common interpreter script paths, Windows cleanup support under WSL, and paths following `-iwad`, `-file`, `-deh`, `-bex` and `-exec`. It resolves relative resources from the engine working directory. Use explicit paths for resources that the engine usually finds in its own search directories. For compilers or other programs called inside scripts, add an optional field such as `"requiredTools": ["acc", "zip"]` to your project or a profile. zrun does not interpret shell code.

On a clean checkout, a missing build output is pending if a build is configured. An empty file or a missing output without build steps fails diagnosis. A passing diagnosis cannot guarantee a successful compile, compatible mods, a loaded map or a working network connection.

## Automation

Append `--json` to any command. Each invocation writes one result object to stdout, including on failure. Build and foreground engine logs go to stderr. Background game output goes to the per-instance log. Capture streams separately and treat logs as private. JSON includes resource paths and profile names and omits raw argument lists.

```sh
zrun list --json
zrun doctor "Local test" --json
zrun build --json
zrun run Solo --json
```

Read `schema_version` (currently 1), `platform`, `command`, `ok`, `exit_code` and `errors`. Branch on `errors[].code` rather than matching human messages. A result may include `profile`, `path`, `step` or `child_exit_code` on an error. For example, a missing file produces an error like this one.

```json
{
  "code": "MISSING_RESOURCE",
  "message": "Missing -file resource, check its path: /mods/base.pk3",
  "profile": "Solo",
  "kind": "-file",
  "path": "/mods/base.pk3"
}
```

- `list` returns `profiles`, a `compounds` object mapping names to host/client pairs, and `default` (null if selection is required).
- `check` returns `engines` and `dependencies_checked: false`. In `doctor`, each entry in `checks` has an `ok` value of true, false or null (pending build).
- The default command, named profiles, `run` and `play` stay in the foreground. The result arrives after the game exits. Since 0.2, game and build failures have distinct zrun exit codes. The original child status is reported separately.

| Exit | Meaning | Example error codes |
| --- | --- | --- |
| 0 | Success | |
| 2 | Invalid command line | `INVALID_ARGUMENT` |
| 3 | Project or profile error | `PROJECT_NOT_FOUND`, `INVALID_CONFIG`, `UNKNOWN_PROFILE`, `COMPOUND_MISMATCH` |
| 4 | Unavailable dependency or existing output | `MISSING_ENGINE`, `MISSING_RESOURCE`, `MISSING_TOOL`, `MISSING_OUTPUT` |
| 5 | Build failed or produced no usable file | `BUILD_FAILED`, `BUILD_START_FAILED`, `MISSING_OUTPUT` |
| 6 | Engine or session failed | `LAUNCH_FAILED`, `ENGINE_EXITED`, `HOST_EXITED`, `ALREADY_RUNNING`, `UNKNOWN_INSTANCE`, `INSTANCE_BUSY`, `STOP_FAILED` |
| 6 | Runtime interaction failed | `BRIDGE_DISABLED`, `BRIDGE_UNAVAILABLE`, `BRIDGE_MISMATCH`, `COMMAND_UNCONFIRMED`, `CAPTURE_FAILED` |
| 7 | Engine diagnostics found errors | `DECORATE_ERROR`, `ACS_ERROR`, `SCRIPT_ERROR`, `RESOURCE_ERROR`, `FATAL_ERROR` |
| 8 | Readiness wait expired or the game ended | `READY_TIMEOUT`, `GAME_ENDED` |
| 128 + signal | Interrupted session | `INTERRUPTED` |

Run the tests with `python3 -m unittest -v`. The [test workflow](.github/workflows/test.yml) runs the suite on Windows, macOS and Ubuntu with Python 3.12, installs the CLI and checks the portable example. Tests use temporary projects and stand-in engines. They do not verify graphics, audio or actual gameplay.

## License

[MIT License](LICENSE) · Copyright (c) 2026 masuexe
