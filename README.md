# DragonSword Accessibility

DragonSword Accessibility is an early-development Windows accessibility helper for reducing repeated basic-attack input in the single-player game DragonSword: Awakening.

This is an unofficial community project. It is not affiliated with, endorsed by, or sponsored by the game's developer, publisher, Steam, or any other platform provider.

## Current status

The implemented capability is a foreground-only, bounded `BASIC_ATTACK` assist for Windows. It uses read-only game-memory observations and target-lock gating. It does not write to game memory and does not inject DLLs.

Input starts disabled. F8 enables or disables the assist, F9 is an unconditional emergency stop, and F10 performs an orderly quit. The only allowed gameplay input is the left mouse button, which is `BASIC_ATTACK` for both supported keyboard layouts. The launcher uses a default completion-based cadence of 500 ms, a 35 ms button hold, and a 240-action/two-minute backstop.

The helper fails closed when the compatible build profile, read path, foreground state, target-lock state, or controlled-input target cannot be confirmed.

## Current limitations

- No skill support.
- No character switching.
- No movement assistance.
- No combo automation logic.
- No background input.
- No general-purpose arbitrary keyboard or mouse automation.
- No packaged executable yet.
- Exact-build local profiles are required and are not distributed.
- A game update invalidates prior live-profile authority until exact-build onboarding is repeated.

## Requirements

- Windows.
- Python 3.11 or newer, as declared in `pyproject.toml`.
- PySide6 6.8 or newer and lower than 7; installation resolves this project dependency.
- DragonSword and Steam running normally, without elevation, when using the live assist.
- Three compatible, private exact-build profile files already present locally.

## Installation

From PowerShell in the repository directory:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

Installation may require access to your configured Python package index. This repository does not download or install anything from its launcher.

## Local profiles

Live use requires compatible private profile files at these local paths:

```text
profiles\user\build.local.json
profiles\user\active-slot.local.json
profiles\user\target-lock.local.json
```

Profiles are specific to one exact executable build. They contain local build-validation and read-only observation metadata, must not be committed, and are excluded by `.gitignore`. This public repository does not provide profiles, executable identities, offsets, hashes, dumps, SDK exports, or onboarding evidence.

Never make a profile appear compatible by changing only its declared build identity. After any game update, repeat the complete onboarding and validation process before live use.

## Launching

For AZERTY, double-click `Start-DragonSword-Assist.cmd` or run it with no argument:

```powershell
.\Start-DragonSword-Assist.cmd
```

For QWERTY:

```powershell
.\Start-DragonSword-Assist.cmd qwerty
```

`BASIC_ATTACK` is the left mouse button for both layouts. The private compatible profile files listed above must already exist locally. The launcher accepts only no argument, `azerty`, or `qwerty`; it does not forward arbitrary arguments.

## Usage and safety

1. Start Steam and DragonSword normally, without elevation.
2. Lock a target in DragonSword.
3. Start the helper with the launcher.
4. Press F8 to enable the bounded assist.
5. Press F8 again to disable it, F9 for an emergency stop, or F10 for a clean quit.

Target loss or foreground loss stops attacks. The assistant does not support background input, and input remains disabled until F8 is pressed.

## Development and offline tests

Use an installed development environment and keep bytecode disabled:

```powershell
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONPATH = "$PWD\src"
py -m unittest discover -s tests -v
```

The test suite uses injected or synthetic dependencies. Do not substitute real profiles, executable identities, game data, or native live activity into public tests.

## Privacy and publication policy

Do not commit local profiles, logs, captures, screenshots, settings, caches, saves, executables, dumps, SDK exports, reverse-engineering projects, or generated evidence. Do not publish process identifiers, handles, addresses, pointers, raw memory, account information, party information, or target identities.

Only synthetic fixtures belong in public tests. Exact-build evidence remains local and must be revalidated for each supported game build.

## TODO roadmap

The items below are planned ideas only. They are not implemented, authorized for live use, validated, guaranteed, or promised for a particular release.

- Packaged Windows executable and installer.
- Settings UI for keyboard layout, cadence, and safety limits.
- Accessibility and screen-reader polish.
- Hero-specific cadence profiles.
- A and E skill support.
- Safe hero switching.
- Three-slot Team Setup UI.
- Source-backed and versioned team/combo database.
- Basic fallback rotation for unknown or incompatible teams.
- Cooldown and combat-state signals.
- Movement and positioning assistance research.
- Background monitoring.
- Separately designed and validated background input.
- Repeatable exact-build onboarding for future game updates.
- Windows CI and release packaging.

## License

DragonSword Accessibility is available under the [MIT License](LICENSE).
