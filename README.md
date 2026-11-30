# Proton Launcher

Proton Launcher runs Windows games, tools, trainers, patchers, and Wine
commands inside Steam Proton prefixes. It finds Steam games, non-Steam
shortcuts, libraries, Proton builds, and existing prefix metadata, so most
launches only need a game and an executable.

Use it when Steam's Play button is too limited: choose a Proton build, set
environment variables, run as a Wine administrator, start WeMod, inject the
Steam overlay, or launch a second program after the game starts.

## Features

- Finds Steam games in every detected library and filters runtimes,
  redistributables, and Proton packages from the list.
- Reads Steam's named Windows and Linux launch options and lets you choose the
  game, launcher, or configuration tool before a direct launch.
- Reads non-Steam shortcuts from each Steam user's `shortcuts.vdf`.
- Imports installed Windows games from Heroic (Epic, GOG, Amazon), Lutris, and
  Bottles, and lets you add any Windows `.exe` to the library.
- Shows ProtonDB ratings for Steam games and non-Steam shortcuts with a local
  Steam App ID.
- Finds Steam-managed, community, and system Proton installations, including
  tools under `steamapps/common`.
- Uses the Proton recorded in an existing non-Steam prefix when possible.
- Provides an autosaved Default profile plus named profiles for each game.
- Accepts executables, Wine commands, Linux paths, and `Z:\...` working
  directories.
- Supports Wine administrator launches, Steam launches, direct Steam overlay
  injection, online-fix overrides, WeMod, and delayed follow-ups.
- Adds per-profile GameMode, MangoHud, Gamescope, native Wayland, GPU, input,
  HDR, and compatibility switches to direct launches.
- Runs your own commands before a launch and after the game exits, and puts a
  wrapper such as `obs-gamecapture` or `taskset` in front of the game.
- Starts new games with your own default options (Settings > New game
  defaults).
- Keeps game and follow-up sessions available after the window closes, with
  separate Stop controls and an optional system tray.
- Lets you open, replace, or delete a prefix from the toolbar.
- Gives a profile its own prefix, such as a quick copy of the game's prefix
  for testing mods or Proton builds without touching the original.
- Switches between accounts already saved by Steam and can disable Steam's
  shader pre-caching during the switch.
- Upgrades DLSS, FSR 4, XeSS, and Streamline, enables OptiScaler through
  Proton builds that support it, and controls lsfg-vk frame generation per
  profile.
- Keeps per-profile DLL overrides, finds drop-in mods such as ReShade, ASI
  loaders, and BepInEx in the game folder, and sets DXVK and VKD3D-Proton
  options (FPS cap, ray tracing flags, feature level, a managed `dxvk.conf`).
- Launches games from the command line or from per-game desktop shortcuts.
- Lists games as JSON, diagnoses a game, backs up saves, stops sessions, and
  updates community Proton builds from the command line, without a window.
- Installs as a `proton-launcher` command with pip, or as an Arch package.
- Runs winetricks, protontricks, and `wineserver -k` against a game's prefix.
- Installs, updates, and removes GE-Proton, Proton-CachyOS, DW-Proton, and
  Proton-EM builds.
- Backs up save folders inside a prefix before each launch and restores them.
- Tracks playtime and supports favourites, hidden games, Steam artwork, and
  sorting by recent or total play.
- Shows artwork Heroic and Lutris have cached, and lets you set each game's
  images from files or SteamGridDB.
- Adds any library game to Steam as a non-Steam shortcut that launches it
  through Proton Launcher, with its artwork.
- Exports profiles to JSON files and imports them for another game or machine.
- Diagnoses a game's setup: visible GPUs, NVIDIA driver faults, missing
  runtimes or tools, lsfg-vk profiles, and known errors in the last launch log.
- Checks filesystems, `vm.max_map_count`, the open-file limit, Wine
  synchronization, and 32-bit graphics drivers, with one-click fixes for the
  profile and copyable commands for system settings.
- Shows prefix and shader cache sizes and cleans up prefixes of uninstalled
  games.
- Records MangoHud frame-time logs and summarizes FPS, 1% and 0.1% lows, and
  stutter after each session.
- Keeps a launch history with the exact settings of each run, compares a run
  with the last one that worked, and turns a past run into a new profile.
- Shows ProtonDB player reports and turns a report's Proton version and launch
  options into a new profile.
- Stores save backups in any folder, such as a Syncthing or Nextcloud folder,
  and lists backups made on other computers.
- Notices new releases of installed community Proton builds.
- Installs Mod Organizer 2 or Vortex into a game's prefix.
- Installs ReShade or BepInEx into a game's folder, and removes exactly the
  files it added.
- Offers a full-screen couch mode driven by a gamepad or the keyboard.
- Filters the library by source, status, and your own tags, keeps notes per
  game, links to PCGamingWiki, and can show a searchable library sidebar.

## Requirements

- Linux with a native Steam installation
- Python 3.14 or newer
- [PySide6](https://pypi.org/project/PySide6/) 6.10 or newer
- [vdf](https://pypi.org/project/vdf/) 3.4 or newer
- At least one Proton installation

GameMode, MangoHud, and Gamescope are optional. Their toggles are disabled when
the matching host command is not installed.

A running systemd user manager is recommended. Proton Launcher uses transient
user services to track the full process tree when they are available. It falls
back to process groups and `/proc` tracking otherwise.

## Install and run

If `python3 --version` is older than 3.14, create the environment with
`python3.14 -m venv .venv` instead.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
./run.sh
```

Install the desktop entry with:

```bash
./install-desktop-entry.sh
```

Run that command again if you move the repository. `run.sh` builds the bundled
administrator helper when its source changes; rebuilding it requires
`winegcc`.

### Install as a command

`pip install .` installs the package and a `proton-launcher` command that
takes the same options as `run.sh`. The bundled Wine helpers and the icon are
installed inside the package, so the checkout is not needed afterwards. Use a
virtual environment or `pipx`:

```bash
python3 -m venv ~/.local/share/proton-launcher-venv
~/.local/share/proton-launcher-venv/bin/pip install .
~/.local/share/proton-launcher-venv/bin/proton-launcher --list
```

An installed copy uses its prebuilt helpers and does not rebuild them.

### Arch Linux package

`packaging/arch/PKGBUILD` builds `proton-launcher-git` from the newest commit
of the GitHub repository. It installs the `proton-launcher` command, a menu
entry, and the icon. Optional dependencies (GameMode, MangoHud, Gamescope,
winetricks, protontricks, 7-Zip, zstd, vulkan-tools) are listed by `pacman`.

```bash
cd packaging/arch
makepkg -si
```

To package the commits of a local checkout instead (uncommitted changes are
not included):

```bash
cd packaging/arch
PROTON_LAUNCHER_GIT="git+file://$(git rev-parse --show-toplevel)" makepkg -si
```

The build needs `python-build`, `python-installer`, `python-setuptools`, and
`python-wheel`; `makepkg -s` installs them. `check()` runs the test suite;
`makepkg --nocheck` skips it. After editing the PKGBUILD, regenerate the
metadata with `makepkg --printsrcinfo > .SRCINFO`.

## First launch

1. Select a game.
2. Keep **Launcher default** or choose a Proton build.
3. Check the detected executable and working directory.
4. Add arguments or environment variables if the game needs them.
5. Click **Launch**.

Every game has a Default profile. Changes to it save automatically after a
short delay. Named profiles save only when you click **Save**, which makes them
useful for alternate launch setups.

The launcher default follows Steam's selected compatibility tool unless you
choose a fixed Proton build in **Settings > General**. A profile can override
that choice. Select **No Proton (native Linux)** to run a Linux executable or
command directly. Wine-only options are disabled in this mode; GameMode,
MangoHud, Gamescope, environment variables, and host-side working directories
remain available.

## Launch options

### Executables and commands

Steam games with multiple launch entries show a **Steam launch option**
selector above the executable path. Choosing an entry fills its executable,
arguments, and working directory. Entries whose executable is missing remain in
the list but are disabled. Editing the fields switches the selector to **Custom
executable**. **Launch through Steam** uses this selection when Steam exposes a
distinct launch type. If several entries share a type, Steam applies its saved
choice or displays its own chooser. Custom executables require a direct launch.

Executable mode runs:

```text
<proton>/proton run <executable> <arguments...>
```

Command mode uses Proton's prefix command support. The Explorer, Winecfg,
Regedit, and CMD buttons fill in common commands. `wine explorer` and
`explorer` are treated the same because Proton already supplies Wine.

Arguments are parsed without a shell. Shell operators such as `|`, `&&`, `>`,
wildcards, and `$()` are passed as ordinary text rather than executed.

### Working directory

Linux and Wine paths are both accepted:

```text
/home/alice/Games/Example
Z:\home\alice\Games\Example
```

Wine paths are resolved through the selected prefix's drive mappings. Explorer
receives `.` when no target is given, so it opens in the chosen directory.

### Environment variables

Enter one assignment per line:

```text
DXVK_HUD=fps
WINEDLLOVERRIDES="d3d8=n,b;msvcrt=n,b"
TOKEN=a=b=c
```

Only the first `=` separates the name and value. Matching outer quotes are
removed before launch. Quotes are optional for spaces, commas, and semicolons
because the values do not pass through a shell.

### Run as administrator

**Run as administrator** uses Wine's Windows `runas` behavior. It does not run
the game or Proton Launcher as Linux root. The bundled x86-64 helper can also
start 32-bit Windows games in a normal Proton WoW64 prefix.

### GameMode, MangoHud, Gamescope, and Wayland

The **Launch options** row applies to direct launches and is saved with the
profile:

- **GameMode** runs the game through `gamemoderun`.
- **MangoHud** wraps the Proton command. With Gamescope enabled, the launcher
  uses Gamescope's `--mangoapp` integration instead.
- **Gamescope** provides window mode, game and output resolutions, refresh and
  FPS limits, scaling, FSR/NIS filters, sharpness, adaptive sync, HDR, and an
  extra-arguments field under **Configure**.
- **Native Wayland** enables Proton's Wine-Wayland driver. Support depends on
  the selected Proton build. The Steam overlay and Steam Input may not work on
  this display path.

**Configure** also contains GPU selection, HDR, forced NVAPI, raw
Wayland mouse input, SDL controller input, and DXVK HUD presets. The
troubleshooting tab can disable Esync or Fsync, replace DXVK with WineD3D,
write a Proton log, force large-address-aware mode, or set Wine debug channels.
These settings are left off by default because they fix specific compatibility
problems rather than improve every game.

HDR enables native Wayland as well as Proton and Gamescope HDR flags.

The **GPU** selector lists the display controllers found in sysfs. Choosing one
sets the environment that steers OpenGL and Vulkan to that card: PRIME render
offload variables for the NVIDIA driver, or `DRI_PRIME` and Mesa's device-select
variables for Mesa drivers, plus `VK_LOADER_DRIVERS_SELECT` so DXVK and VKD3D
cannot pick another card. With Gamescope enabled, Gamescope also receives
`--prefer-vk-device`. If the saved GPU is missing at launch, the launch stops
with an error instead of using another card. On a system with more than one
NVIDIA GPU, Vulkan uses Mesa's device-select layer to pick the card, so that
layer must be installed; OpenGL still uses the NVIDIA driver's default card.
**Discrete GPU
(switcheroo-control)** runs the command through `switcherooctl`, which selects
the system's first discrete GPU. With WeMod, the GPU choice applies to the game
only. Custom environment entries still apply; an enabled toggle or GPU choice
takes precedence when both set the same variable.

### Performance recording

**Record performance**, under **Configure**, makes MangoHud write a frame-time
log for each session. It needs the MangoHud toggle. Your `MangoHud.conf` still
applies; the launcher only adds the logging options. When the game exits, the
launcher shows a **Last session** line with average FPS and 1% low, and
**Tools > Performance history** lists past sessions with 0.1% lows, stutter
spikes, and a frame-time chart. MangoHud writes the log only when the game
quits normally, so a session ended with **Stop** usually has no summary.

Logs are kept under `~/.local/state/proton-launcher/performance` for 14 days
or until they pass 1 GiB in total. The last 20 summaries per game are kept.

To compare two sessions, select both in **Performance history** (Ctrl+click)
and click **Compare selected**. The comparison lists average FPS, 1% and 0.1%
lows, the slowest frame, spikes per minute, and length side by side with the
change, overlays both frame-time charts while the raw logs exist, and shows
which settings differed (see [Launch history](#launch-history)).

### Upscaling and frame generation

The **Upscaling** tab in **Configure** has two groups.

**Proton upscaler upgrades** set variables that GE-Proton, Proton-CachyOS,
DW-Proton, and Proton-EM read:

| Option | Variable |
| --- | --- |
| Upgrade DLSS | `PROTON_DLSS_UPGRADE` |
| DLSS indicator | `PROTON_DLSS_INDICATOR` |
| Upgrade NVIDIA Streamline | `PROTON_STREAMLINE_UPGRADE` |
| Upgrade FSR 3.1 to FSR 4 | `PROTON_FSR4_UPGRADE` |
| FSR 4 indicator | `PROTON_FSR4_INDICATOR` |
| Upgrade XeSS | `PROTON_XESS_UPGRADE` |
| Use OptiScaler | `PROTON_USE_OPTISCALER` |
| NVIDIA Reflex for Vulkan games | `DXVK_NVAPI_VKREFLEX` |

The launcher checks the selected Proton build's `proton` script for each
variable and disables options the build does not read. Proton downloads the
DLLs into the prefix on the next launch. To pin a version, set it in the
profile environment, for example `PROTON_DLSS_UPGRADE=310.2.1.0`; the toggle
keeps that value.

**Lossless Scaling frame generation** controls the
[lsfg-vk](https://lsfg-vk.dev) 2.x Vulkan layer for Proton and native games:

- **Use lsfg-vk configuration** changes nothing; profiles in
  `~/.config/lsfg-vk/conf.toml` apply by executable name.
- **Disabled for this game** sets `DISABLE_LSFGVK=1`.
- **Use a configured profile** sets `LSFGVK_PROFILE` to a profile name from
  that file.
- **Custom settings** sets `LSFGVK_ENV=1` with `LSFGVK_MULTIPLIER`,
  `LSFGVK_FLOW_SCALE`, and `LSFGVK_PERFORMANCE_MODE`.

lsfg-vk needs Lossless Scaling's DLL from Steam; follow its own setup guide.
With WeMod, these variables apply to the game only.

### DLL overrides

The **DLL overrides** tab in **Configure** keeps a list of DLLs with a load
order: native then builtin (`n,b`), builtin then native (`b,n`), native only,
builtin only, or disabled. Names are stored in lower case without `.dll`.

The game receives one `WINEDLLOVERRIDES` value. For each DLL, an entry in
this list wins over `WINEDLLOVERRIDES` in the profile environment, which wins
over the online-fix defaults. The tab shows the final value. A profile with
an empty list behaves as before: online-fix replaces the whole variable,
otherwise the environment value is passed on unchanged. WeMod's own
`version=n,b` applies to the WeMod process only. Follow-up launches use the
same list.

When the tab opens, the launcher looks through the executable's folder and
the game's install folder, two folder levels deep, for mods that replace a
system DLL: ReShade (`ReShade.ini`, `reshade-shaders/`), Special K
(`SpecialK*.ini`), ASI loaders (`.asi` files, also in `scripts/` or
`plugins/`), BepInEx (`BepInEx/`, `doorstop_config.ini`), and loose copies of
`dxgi`, `d3d8`, `d3d9`, `d3d10core`, `d3d11`, `d3d12`, `dinput8`, `version`,
`winmm`, `winhttp`, `dbghelp`, `xinput1_3`, `xinput1_4`, or `opengl32` next to
an executable. Each finding has an **Add override n,b** button. Proton keeps
DXVK in the prefix, not the game folder, so such a DLL is probably a mod, but
check before adding it: `dbghelp` and `xinput` DLLs sometimes ship with the
game. Script extender loaders (`skse64_loader.exe` and similar) are listed as
a note; start the loader instead of the game executable.

Proton adds its own overrides for DXVK and VKD3D-Proton after yours, and it
switches back to WineD3D's `dxgi` when `WINEDLLOVERRIDES` contains `dxgi=b`.

### DXVK and VKD3D-Proton

The **DXVK/VKD3D** tab applies to Direct3D games run through Proton. It is
disabled for native games, and with **Use WineD3D instead of DXVK** only
**Hide NVIDIA GPU** still applies, because Proton then installs neither DXVK
nor VKD3D-Proton.

| Option | What it sets |
| --- | --- |
| FPS cap | `DXVK_FRAME_RATE`, `VKD3D_FRAME_RATE`, and `dxgi.maxFrameRate` / `d3d9.maxFrameRate` in `DXVK_CONFIG` |
| Hide NVIDIA GPU | `PROTON_HIDE_NVIDIA_GPU=1` |
| VKD3D-Proton flags | `VKD3D_CONFIG`, added to any flags in the profile environment |
| Feature level | `VKD3D_FEATURE_LEVEL` (12.0, 12.1, or 12.2) |
| dxvk.conf | a file passed through `DXVK_CONFIG_FILE` |

The FPS cap works without Gamescope but only limits Direct3D 8 to 12 games;
OpenGL and Vulkan games are not limited. DXVK itself does not read
`DXVK_FRAME_RATE` (GE-Proton, Proton-CachyOS, and DW-Proton translate it), so
the launcher also sets the limit through `DXVK_CONFIG`, which overrides
`maxFrameRate` from `dxvk.conf`. If Gamescope's FPS limit is also set, the
lower limit wins. Proton ignores **Hide NVIDIA GPU** while **Force NVAPI** is
on.

The VKD3D-Proton flags offered are the ones found in the VKD3D-Proton DLLs of
GE-Proton 11, Proton Experimental 11, DW-Proton 11, and Proton-CachyOS 11.
`dxr11` no longer exists; use `dxr` or `dxr12`. Other flags can be typed in.

The `dxvk.conf` editor has fields for frame latency, vsync, frame rate limits,
the reported vendor ID, anisotropic filtering, and `dxgi.hideNvidiaGpu`, plus
a box for any other lines. At launch the launcher writes the text to
`~/.local/state/proton-launcher/dxvk/<id>.conf` and sets `DXVK_CONFIG_FILE`.
If the profile environment already sets `DXVK_CONFIG_FILE`, that file is used
and the tab shows a warning. Some protonfixes game fixes in GE-Proton write
their own `DXVK_CONFIG_FILE` and replace it.

With WeMod, these variables apply to the game only. The settings appear in
the launch history, are exported with the profile, and are not part of
**Copy Steam Launch Options** except for the DLL overrides.

### Commands before and after a launch

**Configure > Commands** has three per-profile commands. They run on this
computer with your permissions, outside the Wine prefix and any container.

- **Before launch** runs before anything else of the launch, through
  `/bin/sh -c`, so shell syntax works. The launcher waits for it (the window
  stays usable) and shows its output in the game's console. With **Abort the
  launch if it fails**, a non-zero exit code or the timeout stops the launch
  with a message; without it the failure is logged and the game starts.
- **After the game exits** runs the same way when the game's session ends,
  after the save backup after exit. The session worker runs it, so it also
  runs when the launcher window is closed, and its output goes to the session
  log. A session stopped with **Stop Game** is finished by the launcher
  instead, because systemd ends the worker a few seconds after a stop. Each
  session runs it once. The launcher does not run it for a session that ended
  more than 15 minutes before it noticed (for example after a crash).
- **Wrapper** is a program and its arguments placed in front of the game
  command, such as `obs-gamecapture`, `taskset -c 0-7`, `nice -n 5`, or
  `prime-run`. It is split like a shell would split it but never runs through
  a shell, so `;`, `&&`, and pipes are refused. The order is
  `[gamescope … --] [gamemoderun] WRAPPER [mangohud] proton run …`, so the
  wrapper applies to the game inside Gamescope rather than to Gamescope. For
  native games it goes in front of the Steam Linux Runtime entry point. With
  WeMod it applies to the game, not to WeMod; follow-up programs do not use
  it.

The commands get the launch in environment variables instead of text pasted
into the command: `PL_GAME_NAME`, `PL_GAME_KEY`, `PL_GAME_SOURCE`,
`PL_STEAM_APP_ID`, `PL_PROFILE`, `PL_PROFILE_ID`, `PL_LAUNCH_METHOD`
(`proton`, `native`, or `steam`), `PL_PREFIX` (empty for native games),
`PL_INSTALL_DIR`, `PL_EXE`, and `PL_HOOK`. The post-exit command also gets
`PL_SESSION_ID` and `PL_EXIT_CODE` (empty when unknown). Quote them, as in
`notify-send "$PL_GAME_NAME"`. Both commands start in the game's install
folder and stop after their timeout (60 seconds by default), together with
anything they started in the background. A program the command leaves running
in the background (`obs &`) keeps running when the command finishes normally,
but the post-exit command's background programs end with the session.

With **Launch through Steam**, Steam starts the game, so the wrapper does not
apply; put it in the game's Steam launch options instead. The before and
after commands still run: before the launcher asks Steam to start the game,
and after the game's processes end.

Commands never come in from outside without you seeing them. **Import
profile** lists a file's commands and imports them only when you choose
**Import with commands**. Profiles made from ProtonDB reports never get
commands; unknown wrappers in a report are listed as not applied. **Create
profile from this run** restores the commands of your own run and lists them.
Desktop shortcuts, the command line, and couch mode run them like the Launch
button.

## Steam and overlay options

**Switch account** lists the accounts already saved by Steam. Proton Launcher
closes Steam, changes its saved-account selector, and restarts it. It does not
store passwords or session tokens. Steam asks for a sign-in when the selected
account has no remembered login.

Steam can queue the same shader depots again after an account change. Enable
**Disable Steam shader pre-caching** in the switch dialog to stop those
downloads. Games will compile missing shaders during play instead, which can
cause stutter. The setting belongs to Steam and remains in effect until you
turn it back off in the same dialog or in Steam's settings.

Small game updates after a switch are normal Steam depot updates when the
installed build is behind the current manifest. Account switching does not
change appmanifest state or suppress game updates.

**Launch through Steam** asks Steam to start the selected game or shortcut. For
games with several start choices, Proton Launcher passes the selected Steam
launch type when possible. Ambiguous choices use Steam's launch dialog, which
honors the selection saved in Steam. Steam then owns the Proton choice and game
process.

**Skip update** sets the selected Steam game's appmanifest `StateFlags` value
to `4`. Exit Steam before using it; a running Steam client can overwrite the
manifest. **Tools > Skip all updates** applies the same edit to every installed
Steam game found by the launcher.

An already-running Steam client cannot inherit new environment variables from
Proton Launcher. Use **Tools > Copy Steam Launch Options** and paste the result
into the game's Steam launch options when those variables must apply to a
Steam-managed launch.

**Inject Steam overlay into direct launch** loads Steam's 32-bit and 64-bit
overlay renderers and sets the selected App ID. Steam must be running. Direct
injection is experimental and can fail with some graphics paths, launchers, or
anti-cheat systems.

**Apply online-fix overrides** sets:

```text
WINEDLLOVERRIDES=OnlineFix64=n;SteamOverlay64=n;winmm=n,b;dnet=n;steam_api64=n;winhttp=n,b
```

Enabling it also enables direct overlay injection. You can turn the overlay
back off without changing the overrides. When the profile also has entries
under **Configure > DLL overrides**, the values are merged per DLL (see
[DLL overrides](#dll-overrides)).

## WeMod

Set the wemod-launcher executable under **Settings > Integrations**, then
enable **Launch with WeMod** in a profile. Proton Launcher prepares an empty
prefix with the selected Proton build when needed, starts WeMod, waits for its
Electron renderer, and starts the game in the same prefix.

**Launch WeMod** opens WeMod by itself in the selected game's prefix. The same
button also prepares an uninitialized prefix before opening WeMod.

For Steam games, Proton Launcher registers the selected library's real Wine
path so WeMod sees the same executable path as the running game. A managed
`Steam.exe` retry helper in that library lets WeMod relaunch the game after a
crash. It uses the profile's executable, arguments, working directory, and game
DLL overrides without asking the native Steam client to start an App ID that it
still considers active. Proton Launcher refuses to replace an unmanaged
`Steam.exe`; managed files are identified by `.proton-launcher-steam-retry`.

For a non-Steam game, find the title in WeMod and select the game's executable
once. Proton Launcher reads that saved association after the game closes. On
later launches, WeMod opens the matching title and edition automatically.
Proton Launcher keeps the learned IDs in
`~/.config/proton-launcher/wemod-games.json`; it does not write to WeMod's
Chromium database.

During setup, wemod-launcher can offer to copy a compatible setup from another
initialized prefix in the same `compatdata` directory. **Delete WeMod** removes
the selected prefix's WeMod marker and local data link so setup runs again. It
also removes Proton Launcher's managed retry helper from the selected Steam
library. The game prefix, saves, shared login data, and WeMod installation are
kept. .NET files and registry changes remain because they cannot be separated
safely from the Wine prefix.

The game and WeMod use separate environments. Steam overlay preload variables
are kept out of WeMod's Electron process so they cannot block its window.

If an embedded WeMod map freezes or turns the window black, use **Settings >
Integrations > Open maps in browser**. The reversible patch sends the same map
to the system browser and keeps a backup for **Restore in-app maps**.

The configured wemod-launcher installation must contain `WeMod.exe`. Its setup
prompts may appear the first time a prefix is prepared. WeMod can be used only
with a direct executable launch, not with **Launch through Steam** or **Run as
administrator**.

## Follow-up launch

Enable **Follow-up launch** to start another executable or command after a
process appears in the selected prefix.

- **Wait for** matches an exact executable name, case-insensitively.
- **Use first executable** fills that name from the main launch target.
- **Then wait** adds a delay after the process appears.
- **Launch follow-up now** skips detection and the delay.

The game and follow-up have separate Stop buttons. **Stop Game** also cancels a
follow-up that is still waiting, but it does not stop one that has already
started.

## Prefixes and sessions

The toolbar can set a custom prefix, open the current prefix, or delete it.
Deleting a prefix can remove prefix-local saves and settings, so the launcher
shows the exact path and asks for confirmation first.

With systemd supervision, detached Proton and Wine descendants remain in the
session's control group and respond to Stop. The fallback backend cannot always
contain a program that deliberately starts a completely separate session.

Session records and logs are stored under `$XDG_STATE_HOME/proton-launcher`.
The default is:

```text
~/.local/state/proton-launcher/
```

Active sessions are restored when the GUI starts again. A follow-up that is
still waiting for its program stops on its own when its game exits, even when
the window is closed. When closing the
window, you can hide to the tray, keep sessions running, stop everything, or
cancel.

Each game has its own console and session controls. Switching games changes the
visible output and the target of **Stop Game**, **Stop Follow-up**, **Stop All
for Game**, **Clear**, and **Copy**. Sessions for other games keep running, and
they do not disable **Launch** for the selected game. Use **Tools > Stop all
running sessions** when you need to stop every game at once.

## Launch history

Each launch from Proton Launcher is recorded with the settings it actually
used: the profile and all its options, the Proton build and the version in its
`version` file, the prefix, the GPU, the command line, and the environment
variables the launcher set. Values of variables whose names contain `TOKEN`,
`KEY`, `SECRET`, `PASSWORD`, or `AUTH` are not stored. **Launch through Steam**
runs are recorded too and marked as such; Steam picks their Proton build, and
the launcher's GPU and environment settings do not apply to them. When the game
exits, the record gets the session length and, for direct launches, the exit
code.

When a game exits within a minute, which often means it failed to start, a bar
in the main window asks whether it worked: **Worked**, **Didn't work**, or
**Show history**. Ignoring it is fine.

**Tools > Launch history**, or the **Launch history…** link next to the
playtime, lists the selected game's runs with the profile, Proton build, GPU,
length, your mark, and the performance summary when **Record performance** was
on. You can filter by mark or profile, and:

- mark one or more runs **Worked** or **Didn't work**, or clear the mark
- **Open log** opens the session log while it exists (30 days)
- **Compare to last working run** shows what changed since the newest run
  marked Worked, grouped by Proton, prefix, GPU, launch options, environment,
  and runtime options. Only differences are listed until you tick **Show all
  settings**. **Compare selected** compares any two runs, and adds the
  performance comparison when both have a frame-time log.
- **Create profile from this run** adds a new profile named, for example,
  "Default (from 25 Nov 14:02)". It uses the same Proton build when it is still
  installed, found by path, then by name or version; otherwise it uses the
  default Proton and says so. Secret environment values must be entered again.

The last 50 runs per game are kept in
`~/.local/state/proton-launcher/launch-history`, one file per game, separate
from the configuration. Editing or deleting a profile does not change its
history.

## Profile prefixes

A profile can run in its own prefix instead of the game's. Use it to try mods,
a different Proton build, or winetricks components without risking the
original. The **Profile prefix** toolbar menu changes the selected profile:

- **Use a copy of the prefix** copies the game's prefix (its custom prefix if
  it has one) to
  `~/.local/share/proton-launcher/prefixes/profiles/<game>-<profile>-<id>` and
  switches the profile to the copy.
- **Use a new empty prefix** gives the profile a fresh folder. Proton creates
  the prefix on the next launch.
- **Choose existing prefix folder** uses a Proton compatibility folder (one
  with `pfx/` inside) or an empty folder. If another installed Proton build
  created that prefix, the launcher offers to select it for the profile.
- **Use the game's prefix again** switches back and offers to delete a copy
  or new prefix that no other profile uses.

The prefix badge shows which prefix the profile uses, for example
`Prefix: copy for Testing (GE-Proton10-1)`. Saves, settings, and components
made while playing in a copy stay in the copy. Steam Cloud only knows Steam's
own prefix, so cloud saves of Steam games are not separated by a copy.

The copy keeps symbolic links as links, including `dosdevices` links to `/`,
and keeps hard links, permissions, and modification times. Shader caches are
not copied. On btrfs, XFS, and other filesystems with reflink support, the
copy shares file data with the original: it is almost instant and uses almost
no space until files change. On other filesystems the whole prefix is copied,
and the launcher refuses when the destination does not have enough free
space. The copy is written to a hidden folder first, so a cancelled or failed
copy leaves nothing behind. The game's prefix cannot be copied while a game or
tool runs in it.

Everything that works on a prefix follows the profile: direct launches,
follow-ups, WeMod, winetricks, `wineserver -k`, mod manager setup,
diagnostics, and save backups. Backups belong to the game, so a backup made
from the copy can be restored into the game's prefix by switching profiles.

- **Launch through Steam** always uses Steam's own prefix, so a profile with
  its own prefix cannot launch through Steam.
- Protontricks only works on Steam's prefix for the game. Use winetricks
  instead.
- **Tools > Prefix storage** lists profile prefixes with their game and
  profile. It also lists launcher-made prefixes whose profile was deleted.
- Exported profiles do not include the profile prefix. An imported profile
  uses the game's prefix.

## Diagnostics

**Tools > Diagnose game** checks the selected game and profile and lists each
result as OK, Warning, or Problem with a suggested fix:

- the GPUs on the PCI bus against the ones Vulkan can see, and whether the
  profile's GPU comes first, including inside the Steam Linux Runtime
- NVIDIA Xid errors and GSP failures in the kernel log since boot
- a missing Steam Linux Runtime, Proton build, GameMode, MangoHud, or Gamescope
- the prefix state, and whether a different Proton build last used it
- lsfg-vk, and whether a profile in `~/.config/lsfg-vk/conf.toml` matches the
  game
- known errors in the game's last session log
- the filesystem under the prefix, the game files, the Steam library, and the
  Proton build. A prefix on NTFS, exFAT, or FAT32 is a problem, because Wine
  needs symlinks and Unix permissions there; game files on them only get a
  warning. `noexec` mounts are reported too. Bind mounts and btrfs subvolumes
  are resolved through `/proc/self/mountinfo`.
- `vm.max_map_count` below 1048576, and an open-file hard limit below 524288
  when Wine would use esync (Wine raises its soft limit to the hard limit
  itself)
- which synchronization the Proton build uses (ntsync, fsync, esync, or plain
  wineserver), read from its `wineserver`. Proton 11 builds have no esync.
- 32-bit Vulkan and OpenGL drivers for the GPU in use. The check reads the
  Vulkan ICD manifests in `/usr/share/vulkan/icd.d` and `/etc/vulkan/icd.d`
  and the ELF headers of their libraries. It is not needed when the Proton
  build is a new WoW64 build (no `files/lib/wine/i386-unix`) or the profile
  sets `PROTON_USE_WOW64=1`. Missing drivers are a problem only when the
  game's executable is 32-bit.
- whether the NVIDIA kernel module and its 64-bit and 32-bit libraries have the
  same version

When a result has a fix, buttons appear below the details. A fix can change
the profile in the editor (switch to a GPU Vulkan sees, turn off Esync, Fsync,
or a missing tool, change the frame generation mode). It can also open launch
options, Settings, or Proton builds, install Winetricks verbs for DLLs the
last launch log reports missing (for example `d3dcompiler_47.dll` to
`d3dcompiler_47`), or copy a command such as the `sysctl` change. Profile
changes mark the profile as edited, as in the editor, and the checks run
again. Proton Launcher never runs `sudo` itself.

**Copy report** copies the results as text.

## Prefix storage

**Tools > Prefix storage** lists every prefix and shader cache with its size,
owner, Proton version, and last change. Sizes count hard-linked files once and
do not follow links out of the prefix.

- **Clear shader cache** works for any game.
- **Delete prefix** is for uninstalled games. Deleting an installed game's
  prefix needs an extra confirmation, and offers a save backup first when the
  game has one set up. Deletion is permanent.
- Prefixes in use by a running game, prefixes reached through a symlink, and
  folders that belong to Proton or the Steam runtimes are never deleted.
- A profile's own prefix is listed as `Game · Profile (profile prefix)` and
  counts as in use while any session of that game runs.

### Missing games

At startup, after the library has loaded, the launcher checks the games it has
launched or set up before. When a profile's executable is gone, or a game is
no longer installed, a notice says how many games can't be found. **Review**
lists each game with the missing path, when it was last played, and its prefix
and size. **Find new executable** points every profile that used the old file
at the new one; a game that Steam or another launcher no longer lists can be
added as a custom game with its profiles and playtime. **Delete leftovers**
shows the prefix folders, including profile prefixes, that it would remove,
offers a save backup first, and can also forget the game's profiles and
playtime. It is offered only for games that are gone, never for an installed
game whose executable moved. **Ignore** hides a game until its problem changes.
Games on a drive that is not connected or not mounted are not reported at
startup and are never deleted. **Tools > Check for missing games** runs the
check on demand and also lists ignored games. Turn the startup check off in
**Settings > General**.

## Prefix tools

**Tools > Prefix tools** works on the selected game's prefix, or on the
profile's own prefix when it has one:

- **Winetricks** opens the winetricks GUI.
- **Install components** installs common verbs such as `vcrun2022`,
  `d3dcompiler_47`, and `dotnet48`, or any verbs you type, without prompts.
- **Protontricks** opens protontricks for a Steam game. Protontricks uses the
  Proton version Steam assigned to the game.
- **Stop all Wine processes in the prefix** runs `wineserver -k`.

Winetricks runs with the profile's Proton Wine, `wineserver`, and
`WINEPREFIX=<prefix>/pfx`. If `winetricks` is not installed, the copy bundled
with GE-Proton is used. Launch the game once first so the prefix exists. Tool
output appears in the game's console with a `[tool]` prefix.

**Tools > Set up mod manager** installs the latest Mod Organizer 2 or Vortex
release into the game's prefix and adds a profile that launches it with the
game's Proton build. Mod Organizer 2 is unpacked as a portable instance in
`C:\Modding\MO2`, which needs `7z` or `bsdtar`. Vortex runs its own installer
silently into `C:\Modding\Vortex`; it also installs .NET and the Visual C++
runtimes, so it can take several minutes. Updating keeps mods and settings.

### ReShade and BepInEx

**Tools > Install ReShade / BepInEx** installs into the game's install folder,
next to the profile's executable (choose another one if the game starts
through a launcher). Unlike the mod managers, nothing goes into the prefix.

- **ReShade** comes from the official setup on reshade.me; the "full add-on
  support" build is optional and meant for single-player games. The launcher
  reads the executable's PE header for its bitness and imported graphics API
  (Unity games default to Direct3D 11), and copies `ReShade32.dll` or
  `ReShade64.dll` as `dxgi.dll` (Direct3D 10/11/12), `d3d9.dll`, `d3d8.dll`,
  or `opengl32.dll`, with a `ReShade.ini`. The standard shaders
  (`crosire/reshade-shaders`, `slim` branch) are downloaded once into
  `~/.cache/proton-launcher/game-mods/reshade-shaders` and shared by every
  game. For Direct3D, Winetricks installs `d3dcompiler_47` into the prefix,
  because ReShade cannot build many shaders with Wine's own compiler. Vulkan
  games are not supported: ReShade loads into them as a Vulkan layer, not as
  a DLL. Press Home in the game to open ReShade.
- **BepInEx** is for Unity games only. Mono games get the latest BepInEx 5
  from GitHub (checked against GitHub's SHA-256 digest); IL2CPP games get the
  newest BepInEx 6 bleeding-edge build from builds.bepinex.dev, which
  publishes no checksums.

Each install adds a DLL override to the current profile's
[DLL overrides](#dll-overrides) (`dxgi=n,b`, `winhttp=n,b`, and so on). The
game must not be running. Every file written is recorded with its SHA-256 in
`~/.local/share/proton-launcher/game-mods`, and a file that was already there
(for example a game's own `dxgi.dll`) is backed up first. **Uninstall**
removes only those files, puts the backups back, and removes the overrides it
added. Files that changed since the install, such as the `ReShade.ini` that
ReShade rewrites, are listed and kept unless you choose to delete them. Logs,
presets, configs, and plugins the mods create themselves are left alone.
Steam's "Verify integrity of game files" does not remove these files, but a
game update can replace or break them; install again after an update.

## Proton builds

**Tools > Proton builds** manages community builds in a Steam install's
`compatibilitytools.d` folder:

| Build | GitHub repository |
| --- | --- |
| GE-Proton | `GloriousEggroll/proton-ge-custom` |
| Proton-CachyOS | `CachyOS/proton-cachyos` |
| DW-Proton | `dawn-winery/dwproton-mirror` |
| Proton-EM | `BananaWorks07/Proton` |

- **Available** lists recent releases. **Install** downloads the selected
  release; **Update** installs the newest release of every build you already
  have.
- Proton-CachyOS offers an x86-64-v3 variant. The dialog selects it when the
  CPU supports it, and you can change it.
- **Installed** shows each build, how many Steam games use it, and whether it
  is Steam's default. Removing a build that Steam uses asks first.
- Downloads are checked against GitHub's published digest and the release's
  checksum file when either exists. Archives that would write outside the build
  folder are rejected.
- Folders created by ProtonPlus, such as `Proton-GE Latest`, are recognized by
  their `version` file.
- Builds installed by your distribution's package manager in
  `/usr/share/steam/compatibilitytools.d`, such as CachyOS's
  `proton-cachyos-slr`, are listed as **system package**. They count as
  installed, so their release isn't downloaded again, but Proton Launcher never
  removes or updates them; use your package manager for that.

Release lists are cached for 15 minutes under
`~/.cache/proton-launcher/proton-builds`. Set `GITHUB_TOKEN` to raise GitHub's
rate limit. Proton-CachyOS `.tar.zst` archives are unpacked with Python's
`compression.zstd` module, or with the `zstd` command if Python was built
without it. Restart Steam after installing or removing builds so it sees them;
Proton Launcher rescans its own list immediately.

Flatpak (`~/.var/app/com.valvesoftware.Steam/data/Steam`) and Snap Steam
installs are detected as well, both here and for game discovery.

Once a day at startup, the launcher checks for newer releases of the build
families you have installed and shows a notice with **Show** and **Dismiss**.
Turn this off in **Settings > General**.

## Save backups

**Tools > Save backups** keeps zip snapshots of a game's save folders.

1. Add the save folders. **Add suggested** lists likely folders in the prefix,
   ranked by name match and recent changes. Paths inside the prefix are stored
   as `%USERPROFILE%`, `%APPDATA%`, `%LOCALAPPDATA%`, `%LOCALAPPDATA%Low`, or
   `C:\` so they survive a prefix move.
2. Enable **Back up before every launch**, **Back up when the game exits**, or
   use **Back up now**.
3. Set how many backups to keep. Automatic backups are pruned first.

**Back up when the game exits** makes an `after-exit` backup of the prefix the
session ran in. It waits for the session's remaining Wine processes and then
two more seconds, so late save writes are included. The session itself does
the backup, so it also runs when the launcher window is closed, and a synced
backup folder gets the saves right away. If the session was stopped, the
launcher does the backup when it next notices the session ended. While another
session of the same game or prefix is still running, the backup waits for the
last one. The result appears in the game's console; a failure also shows a
tray message.

A backup is skipped when nothing changed since the previous one. **Restore**
first saves the current state as a `before-restore` backup, then replaces the
folders. Stop the game before restoring. Backups larger than 2 GiB and folders
such as the whole prefix, `drive_c`, or the user profile are refused.

Backups are stored under `~/.local/share/proton-launcher/save-backups`. If a
before-launch backup fails, the launcher asks whether to launch anyway.

**Settings > General > Save backup folder**, or **Backup folder** in a game's
backup dialog, stores backups somewhere else, such as a Syncthing, Nextcloud,
or Dropbox folder. Changing the folder offers to move existing backups.

- Backup names include the computer's name, and the list shows backups from
  every computer with a **Computer** column. Any of them can be restored.
- Each computer prunes only its own backups.
- Sync tools' temporary and conflict files are ignored.
- If the folder is missing at launch, for example on an unmounted drive, the
  backup is skipped with a console message and the game still starts.

## Library and playtime

**File > Add game** adds a Windows `.exe` with a name and, optionally, an
existing Proton prefix. Games installed with Heroic, Lutris, or Bottles (native
or Flatpak) appear automatically; their files are only read. Heroic games that
Heroic runs with Proton keep Heroic's prefix. Other imported games get their
own prefix under `~/.local/share/proton-launcher/prefixes`, because Proton
cannot use a plain Wine prefix; anything installed in the original prefix is
not there. Steam features such as the overlay and **Launch through Steam** are
off for these games. Epic games that need an Epic login at launch only start
from Heroic.

**Tools > ProtonDB tips** shows ProtonDB's rating details and the newest player
reports for the game. **Create profile from this report** adds a profile with
the report's Proton build, or the closest installed one, and the launch options
the launcher understands, then lists anything it could not apply. Reports come
from the same data the ProtonDB website loads, which is undocumented and may
stop working; the rating and **Open on ProtonDB** still work when it does.

- **☆** next to the game list marks a favourite. Favourites stay at the top.
- **View > Hide this game** removes the selected game from the list.
  **View > Show hidden games** lists hidden games again.
- **View** sorts by name, recently played, or most played.
- The game list and the header image use artwork Steam has already cached
  under `appcache/librarycache` and custom images under
  `userdata/*/config/grid`. Heroic and Lutris games use the images those
  launchers cached (`images-cache` in Heroic's config folder, Lutris's
  `banners`, `coverart`, and icons); their files are only read.

### Artwork

**Tools > Set artwork** shows the selected game's header, capsule (portrait),
hero, logo, and icon. **Choose file…** copies a PNG, JPEG, WebP, ICO, GIF, or
BMP image into `~/.local/share/proton-launcher/artwork`, so the original can
be moved or deleted afterwards. **Remove** goes back to the image Steam, Heroic,
or Lutris provides. A chosen image always wins over theirs, in the main window,
couch mode, desktop shortcuts, and Steam shortcuts.

**SteamGridDB…** searches [SteamGridDB](https://www.steamgriddb.com) and
downloads the image you pick. It needs an API key from your SteamGridDB
profile preferences, entered under **Settings > Integrations**. Steam games
are looked up by app ID, other games by name. Only the name or app ID and the
key are sent to SteamGridDB; thumbnails and images are fetched from the
addresses it returns, without the key. The key is stored in plain text in the
config file, which the launcher writes readable only by you (mode 0600).
Nothing is downloaded unless you use this button.

### Filters, tags, and notes

**Filter** next to the game list shows only some games. Within a group a game
needs to match one checked item; with several groups checked it must match
each group:

- **Source**: Steam, Non-Steam shortcut, Heroic, Lutris, Bottles, or Custom
  (only sources in your library are listed)
- **Status**: Running, Favourites, Recently played (the last 14 days), Never
  played, or Has notes
- **Tags**: your own tags

**Clear filters** lists every game again. The filter is saved with the other
settings. If the selected game does not match a new filter, it stays selected
and is marked "(outside filter)" until you choose another game, so unsaved
profile changes are never dropped.

**Tags & notes…** next to the favourite star edits the selected game's tags
and notes. Tags are comma-separated, complete from tags used on other games,
and are compared without case. A game has at most 20 tags of 32 characters.
Notes are plain text up to 10,000 characters. A game with notes shows ✎ in the
game list and a **Has notes** link under the playtime.

**PCGamingWiki** next to **ProtonDB** opens the game's PCGamingWiki article in
the browser: by Steam app ID for Steam games and for shortcuts whose app ID is
known, otherwise as a search for the game's name.

**View > Show library sidebar** adds a list to the left of the window with
artwork, playtime, the cached ProtonDB tier, and a green dot for running
games. Selecting a game there selects it in the game list and the other way
round. The search box matches names and tags and filters only the sidebar. The
sidebar shows ratings already in the cache; it does not fetch one per game.

Playtime counts launches made through Proton Launcher, including **Launch
through Steam**. It is recorded when the game exits, even if the window was
closed in the meantime; the total updates the next time the launcher starts.

**File > Export profile** writes the current profile to a JSON file. Paths
inside the game's install folder are stored relative to it. **File > Import
profile** adds the file as a new named profile for the selected game. The
import maps the Proton build by name and falls back to the default Proton when
that build is missing. The GPU choice is not carried over between machines.

## Command line and desktop shortcuts

```bash
./run.sh --list                                   # games, references, profiles
./run.sh --launch "ELDEN RING"                    # by name
./run.sh --launch steam:1245620 --profile Modded  # by reference and profile
./run.sh --hidden                                 # start in the tray
./run.sh --couch                                  # full-screen couch mode
./run.sh --list --json                            # machine-readable game list
./run.sh --diagnose "ELDEN RING" --profile Modded # check a game's setup
./run.sh --backup "ELDEN RING"                    # back up saves now
./run.sh --stop "ELDEN RING"                      # stop a game's sessions
./run.sh --stop-all                               # stop every session
./run.sh --proton-update                          # newer Proton builds
./run.sh --proton-update --yes                    # ...and install them
```

An installed copy takes the same options as `proton-launcher`.

`--launch` accepts a game name, a unique part of a name, a Steam app ID,
`steam:APPID`, `shortcut:APPID`, or a full key from `--list`, such as
`heroic-gog:<product ID>` for imported games. `--profile`
accepts a profile name or ID and defaults to the last-used profile.

Only one launcher runs at a time. A second invocation passes its request to the
running window and exits; a rejected request exits with status 1 and prints
the reason. When `--launch` starts a new launcher, it stays in the system tray
until that game exits, then quits. Without a system tray it quits right after
the launch; the game keeps running.

`--list`, `--diagnose`, `--backup`, `--stop`, `--stop-all`, and
`--proton-update` print their result and exit without opening a window, so
they also work over SSH or without a display. They only read `config.json`, so
they are safe to run while the launcher is open. Options that do not fit
together, such as `--json` without `--list` or `--diagnose`, exit with status
2 and a message.

- `--diagnose GAME` runs the **Diagnose game** checks for the game and its
  last-used profile, or `--profile`, and prints the report. The exit status is
  0 when everything is OK, 1 for warnings, 2 for problems or a usage error,
  and 3 when the configuration cannot be read.
- `--backup GAME` backs up the save folders configured in **Save backups**
  into the game's backup folder or the global sync folder, exactly like **Back
  up now**. It uses the prefix of the last-used profile, or `--profile`. Saves
  that have not changed since the last backup are not copied again. It exits
  with status 1 when the game has no save locations or no save files.
- `--stop GAME` and `--stop-all` ask the running launcher to stop the
  sessions, so its window updates. Without a running launcher they stop the
  sessions directly; the playtime is recorded the next time the launcher
  starts. A game that is not running is not an error.
- `--proton-update` checks GitHub for newer releases of the GE-Proton,
  Proton-CachyOS, DW-Proton, and Proton-EM builds in Steam's
  `compatibilitytools.d` and prints one line for each. With `--yes` it
  installs them next to the builds they update and prints progress on stderr.
  Releases dismissed in the update notice are listed too.

`--list --json` prints one object. Fields are only added within a `version`;
a removed or changed field increments it.

```json
{
  "version": 1,
  "games": [
    {
      "key": "steam:/home/user/.local/share/Steam:1245620",
      "reference": "steam:1245620",
      "name": "ELDEN RING",
      "source": "steam",
      "app_id": 1245620,
      "installed": true,
      "running": false,
      "playtime_seconds": 7200,
      "launch_count": 4,
      "last_played": "2026-11-20T18:02:11Z",
      "favorite": true,
      "hidden": false,
      "last_profile_id": "default",
      "profiles": [{"id": "default", "name": "Default"}],
      "protondb": {"app_id": 1245620, "tier": "Platinum", "cached": true}
    }
  ]
}
```

- `source` is `steam`, `shortcut`, `heroic-epic`, `heroic-gog`,
  `heroic-amazon`, `lutris`, `bottles`, or `custom`. `app_id` is `null` for
  games outside Steam.
- `installed` is false when the install folder or executable is missing, for
  example on an unmounted drive. `running` means a game session is running.
- `last_played` is a UTC time in ISO 8601 format, or `null`.
- `profiles` lists the profiles `--profile` accepts. A game that was never
  opened has only the Default profile.
- `protondb` is `null` without a Steam App ID. `tier` comes from the local
  ProtonDB cache and is `null` when the rating was never fetched; nothing is
  downloaded.

`--diagnose --json` prints `version`, `game` (`key`, `reference`, `name`),
`profile` (`id`, `name`), `launch`, `generated_at`, `overall` (`ok`,
`warning`, or `problem`), and `checks`, a list of objects with `category`,
`title`, `status`, `explanation`, `fix`, and `details`.

**Tools > Create desktop shortcut** writes an entry for the selected game and
saved profile to `~/.local/share/applications`, and optionally to the desktop.
The entry runs `run.sh` when the launcher runs from a source checkout, and the
installed `proton-launcher` command otherwise.
It uses the game's Steam icon when one is cached. **Tools > Remove desktop
shortcuts** deletes only entries the launcher created.

### Add to Steam

**Tools > Add to Steam** adds the selected game and saved profile to Steam as
a non-Steam shortcut, which is useful for Heroic, Lutris, Bottles, and custom
games in Big Picture or on a Steam Deck. With several Steam accounts it asks
which one. The shortcut runs the launcher with
`--launch <reference> --profile <profile ID>`, is tagged "Proton Launcher",
and gets the game's artwork in Steam's `userdata/<account>/config/grid`
folder. The launcher command is the `proton-launcher` script next to the
Python that runs the launcher when there is one (a virtual environment with
the package installed; the absolute path works without activating it),
otherwise `run.sh` in a source checkout or the installed `proton-launcher`.

- Steam keeps its shortcuts in memory and writes them back while it runs, so
  the launcher offers to close Steam first and starts it again afterwards.
  Nothing is changed while Steam runs.
- Adding the same game and profile again updates the existing shortcut
  instead of adding a second one.
- The old `shortcuts.vdf` is copied next to it before each change
  (`shortcuts.vdf.proton-launcher-<time>.bak`, the last five are kept). The
  new file is written atomically and read back to check it.
- The shortcut runs a Linux program, so no Proton compatibility tool is set
  for it; a leftover forced tool for the same ID is removed from Steam's
  `config.vdf`.
- These shortcuts do not show up as separate games in the launcher.
- If the launcher is already open, the shortcut hands the launch to that
  window and exits, so Steam shows the game as stopped right away.

**Tools > Remove from Steam** lists only shortcuts the launcher added, with the
selected game's ones checked, and removes the checked ones and their artwork.
Other shortcuts are never changed.

## Couch mode

**View > Couch mode**, or `--couch`, turns the window into a full-screen grid
of large game tiles. It uses the same order as the game list: favourites come
first, and hidden games stay hidden. Tabs across the top show All, Favourites,
Recent (newest first), one tab per tag, and one per source when the library
has games from more than one. Tiles show the cached ProtonDB tier and the
playtime.

| Action | Gamepad | Keyboard |
| --- | --- | --- |
| Move | D-pad or left stick | Arrow keys |
| Launch | A | Enter or Space |
| Choose profile | X or Y (Square or Triangle) | Y or Tab |
| Previous or next tab | LB or RB (L1 or R1) | Page Up or Page Down |
| Menu (stop a game, exit, quit) | Start or B | F10 |
| Leave couch mode | Menu > Exit couch mode | Esc or Backspace |

Gamepads are read from `/dev/input/event*`, which logged-in users can usually
open without extra groups. Pads plugged in later are picked up. Input is
ignored while a game has focus, and the game's tile shows when it is running.
Message boxes can be answered with the pad, but text fields and the WeMod file
picker need a keyboard.

To run the launcher as its own Gamescope session:

```bash
gamescope -f -- ./run.sh --couch
```

Quit any launcher already running on the desktop first, or `--couch` switches
that window instead.

## Discovery and settings

Default Steam and Proton locations include:

```text
~/.local/share/Steam
~/.steam/steam
~/.local/share/Steam/compatibilitytools.d
/usr/share/steam/compatibilitytools.d
<steam-library>/steamapps/common
```

Use **Settings > Locations** to add, edit, remove, or open custom Steam roots,
libraries, and Proton locations. Detected entries are shown separately and are
read-only.

The config file is stored at:

```text
~/.config/proton-launcher/config.json
```

**Settings > New game defaults** sets the options a newly found game's first
profile starts with, and a profile made with **New profile**: GameMode,
MangoHud, Gamescope with its resolution and refresh rate, native Wayland, the
environment, and everything under **Launch options…** (GPU, HDR, DXVK HUD,
DXVK/VKD3D tuning, performance recording, upscaling, the wrapper). Games you
already have keep their profiles. The executable, arguments, working directory, Proton build,
profile prefix, overlay app ID, follow-ups, DLL overrides, and the before and
after commands are always set per game. A game whose prefix was created by
another Proton build still starts with that build. Mod manager, ProtonDB,
imported, and launch-history profiles do not use these defaults.

It is validated before use and saved atomically with rotating backups. Safe
problems are repaired automatically. If a value needs a decision, the launcher
shows the failing field and offers repair, backup restore, manual editing,
temporary defaults, or exit. Environment values are plain text, so do not put
secrets in profiles.

## Development

```bash
python3 -m pip install -r requirements-dev.txt
black proton_launcher tests
ruff check proton_launcher tests
python3 -m unittest discover -v
bash -n run.sh build-helper.sh build-steam-helper.sh install-desktop-entry.sh
```

GitHub Actions checks formatting, lint, shell syntax, and tests on Python 3.14.

After changing `helpers/steam-retry-helper.c`, rebuild the bundled PE with
`./build-steam-helper.sh`. It requires Clang, LLD, and Wine development files.

## License

Proton Launcher is licensed under the [GNU General Public License v3.0](LICENSE)
(`GPL-3.0-only`).
