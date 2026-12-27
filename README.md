# zrun

Build a Zandronum mod and launch it from the same terminal command in any editor. On WSL you can keep your compiler and sources in Linux and run the Windows engine. Existing packages work without a project. Every launch appends `+set fullscreen 0` to keep the game in a window without selecting a new display resolution.

## Install

Use Python 3.10 or newer. The launcher uses only the standard library.

```sh
git clone https://github.com/masuexe/zrun.git
cd zrun
python3 zrun.py --help
```

For a global command, run `uv tool install .` or `pipx install .` in the checkout. You can also put the executable `zrun.py` on your PATH as `zrun`. Install inside WSL if you build there.

## Play existing mods

Pass files in load order. Supply your own engine, IWAD and mods.

```sh
zrun play --engine /mnt/c/Games/Zandronum/zandronum.exe --iwad /mnt/c/wads/doom2.wad base.pk3 addon.wad --map MAP01
```

The default engine for `play` is `zandronum` on PATH. This command skips project discovery and builds.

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
| `zrun doctor` | Check dependencies of the default profile |
| `zrun doctor "Local test"` | Check both profiles of a host/client pair |
| `zrun doctor --all` | Check each profile once and verify that pairs share a build |

Use `-c NAME` to disambiguate names that match commands. The launcher searches upward from `--file` first, then `-C DIRECTORY` or the current directory. At each level it prefers `zandronum.json` over `.vscode/zandronum.json`. A standalone `cbins_config.json` marks a project boundary and needs launch settings. The older task flags `--directory`, `--configuration`, `--check`, `--build-only` and `--build-and-run` are accepted. No arguments now means build and launch. Use `run` for a launch-only task.

### Minimal zandronum.json

```json
{
  "program": "zandronum",
  "build": [["bash", "tools/build.sh"]],
  "buildOutput": "out/build.pk3",
  "preArgs": ["-iwad", "${projectRoot}/wads/doom2.wad"],
  "postArgs": ["+map", "MAP01"]
}
```

Replace the build command with your project's own. See the [host/client example](examples/zandronum.json) for a CBINS project. Adjust engine paths, compiler setup and output filename for your machine. Stock CBINS 2.0 expects Windows ACC. WSL projects can use an existing Linux build script.

- Use strict JSON. Each build step is an argument array, run directly at the project root. A failed step or missing or empty output blocks launch. Your build handles freshness. Close any game using the package before rebuilding.
- The engine receives `preArgs`, then `-file` and the absolute build output, then `postArgs`. An explicit `args` array replaces that sequence. The output is still required. Use absolute resource paths or `${projectRoot}`. Other variables are `${workspaceFolder}`, `${buildOutput}`, `${python}` and `${launcherRoot}`.
- Named configurations inherit project fields. The active platform object (`linux`, `windows` or `macos`) overrides fields last. WSL selects `linux`. For Windows engines under WSL, use Linux paths for build steps and output. zrun translates absolute engine arguments with `wslpath` and launches from the executable directory.
- A compound names two distinct configurations with identical build steps and output. The host starts first. The client starts after two seconds (adjust with `--delay 5`). The timer does not probe server readiness. Both processes must stay in the foreground. When one ends, zrun stops the other. Ctrl+C interrupts the session. For Windows executables launched from WSL, zrun adds a unique trailing switch and uses Windows PowerShell and CIM to stop the matching game on cancellation. Keep `powershell.exe` on the WSL PATH.
- `check` resolves the selected plan without checking file availability or printing argument values. Build tools and the game can still print sensitive output. Keep personal settings out of shared repositories.

## Diagnose a project

Use `check` to see which project and engine zrun selected. Use `doctor` to verify dependencies before a build. Neither command runs project commands or starts the engine.

`doctor` checks the executable, direct build commands, common interpreter script paths, Windows cleanup support under WSL, and paths following `-iwad`, `-file`, `-deh`, `-bex` and `-exec`. It resolves relative resources from the engine working directory. Use explicit paths for resources that the engine usually finds in its own search directories. For compilers or other programs called inside scripts, add an optional field such as `"requiredTools": ["acc", "zip"]` to your project or a profile. zrun does not interpret shell code.

On a clean checkout, a missing build output is pending if a build is configured. An empty file or a missing output without build steps fails diagnosis. A passing diagnosis cannot guarantee a successful compile, compatible mods, a loaded map or a working network connection.

## Automation

Append `--json` to any command. Each invocation writes one result object to stdout, including on failure. Build and engine logs go to stderr. Capture streams separately and treat logs as private. JSON includes resource paths and profile names and omits raw argument lists.

```sh
zrun list --json
zrun doctor "Local test" --json
zrun build --json
zrun run Solo --json
```

Read `schema_version` (currently 1), `command`, `ok`, `exit_code` and `errors`. Branch on `errors[].code` rather than matching human messages. A result may include `profile`, `path`, `step` or `child_exit_code` on an error. For example, a missing file produces an error like this one.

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
- Launch commands stay in the foreground. The result arrives after the game exits. Since 0.2, game and build failures have distinct zrun exit codes. The original child status is reported separately.

| Exit | Meaning | Example error codes |
| --- | --- | --- |
| 0 | Success | |
| 2 | Invalid command line | `INVALID_ARGUMENT` |
| 3 | Project or profile error | `PROJECT_NOT_FOUND`, `INVALID_CONFIG`, `UNKNOWN_PROFILE`, `COMPOUND_MISMATCH` |
| 4 | Unavailable dependency or existing output | `MISSING_ENGINE`, `MISSING_RESOURCE`, `MISSING_TOOL`, `MISSING_OUTPUT` |
| 5 | Build failed or produced no usable file | `BUILD_FAILED`, `BUILD_START_FAILED`, `MISSING_OUTPUT` |
| 6 | Engine or session failed | `LAUNCH_FAILED`, `ENGINE_EXITED`, `HOST_EXITED` |
| 128 + signal | Interrupted session | `INTERRUPTED` |

Run the tests with `python3 -m unittest -v`. They use temporary projects and stand-in engines.

## License

[MIT License](LICENSE) · Copyright (c) 2026 masuexe
