from __future__ import annotations

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "Start-DragonSword-Assist.cmd"


class WindowsLauncherContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = LAUNCHER.read_text(encoding="utf-8")
        cls.lines = cls.source.splitlines()
        cls.lower_source = cls.source.lower()

    def test_launcher_has_exact_root_filename(self) -> None:
        self.assertTrue(LAUNCHER.is_file())
        self.assertEqual(LAUNCHER.parent, ROOT)
        self.assertEqual(LAUNCHER.name, "Start-DragonSword-Assist.cmd")
        self.assertEqual(
            sorted(path.name for path in ROOT.glob("*.cmd")),
            ["Start-DragonSword-Assist.cmd"],
        )

    def test_layout_defaults_to_azerty_and_accepts_only_named_layouts(self) -> None:
        self.assertIn('set "DSA_LAYOUT=azerty"', self.lines)
        self.assertIn('if not "%~2"=="" (', self.lines)
        self.assertIn('if "%~1"=="" goto layout_ready', self.lines)
        self.assertIn('if /I "%~1"=="azerty" (', self.lines)
        self.assertIn('if /I "%~1"=="qwerty" (', self.lines)
        self.assertNotIn("%*", self.source)
        invocation = self._invocation()
        self.assertIn('--keyboard-layout "%DSA_LAYOUT%"', invocation)
        self.assertNotIn("%~1", invocation)

    def test_invocation_is_the_exact_bounded_assist_contract(self) -> None:
        self.assertEqual(
            self._invocation(),
            "py -m dragonsword_accessibility --basic-attack-assist "
            "--basic-attack-interval-ms 500 --basic-attack-max-actions 240 "
            '--keyboard-layout "%DSA_LAYOUT%" '
            '--build-profile "profiles\\supported\\1.0.9\\build.json" '
            "--verify-read-path "
            '--observation-profile "profiles\\supported\\1.0.9\\active-slot.base0.json" '
            '--target-observation-profile "profiles\\supported\\1.0.9\\target-lock.json"',
        )
        self.assertEqual(
            sum(line.startswith("py -m dragonsword_accessibility ") for line in self.lines),
            1,
        )

    def test_prerequisites_root_and_environment_are_process_local(self) -> None:
        self.assertIn('pushd "%~dp0" >nul 2>nul', self.lines)
        self.assertIn("popd", self.lines)
        self.assertIn("setlocal EnableExtensions DisableDelayedExpansion", self.lines)
        self.assertIn("endlocal & exit /b 0", self.lines)
        self.assertIn('set "PYTHONPATH=%~dp0src"', self.lines)
        self.assertIn('set "PYTHONDONTWRITEBYTECODE=1"', self.lines)
        self.assertIn("where.exe py >nul 2>nul", self.lines)
        for path in (
            r"src\dragonsword_accessibility\__main__.py",
            r"profiles\supported\1.0.9\build.json",
            r"profiles\supported\1.0.9\active-slot.base0.json",
            r"profiles\supported\1.0.9\target-lock.json",
        ):
            self.assertIn(f'if not exist "{path}" (', self.lines)

    def test_missing_and_incompatible_profiles_have_clear_refusals(self) -> None:
        for path in (
            r"profiles\supported\1.0.9\build.json",
            r"profiles\supported\1.0.9\active-slot.base0.json",
            r"profiles\supported\1.0.9\target-lock.json",
        ):
            self.assertIn(
                f"    echo ERROR: Missing supported profile: {path}", self.lines
            )
        self.assertIn(
            "    echo Startup was refused. This profile pack accepts only the exact "
            "validated DragonSword 1.0.9 executable.",
            self.lines,
        )
        self.assertIn(
            "    echo Verify the game version and do not edit profile digests or "
            "offsets to bypass validation.",
            self.lines,
        )

    def test_startup_text_states_controls_and_foreground_requirements(self) -> None:
        for message in (
            "echo DragonSword Accessibility",
            "echo Starting foreground BASIC_ATTACK assist...",
            "echo Layout: %DSA_LAYOUT_LABEL%",
            "echo Controls: F8 enable/disable, F9 emergency stop, F10 quit",
            "echo DragonSword must already be running.",
            "echo Steam and DragonSword should not be elevated.",
            "echo The assist works only while DragonSword is foreground.",
        ):
            self.assertIn(message, self.lines)

    def test_errors_pause_but_success_propagates_without_pause(self) -> None:
        self.assertEqual(self.lower_source.count("pause >nul"), 1)
        self.assertIn('if not "%DSA_EXIT_CODE%"=="0" (', self.lines)
        self.assertIn("goto refuse", self.lines)
        self.assertIn("endlocal & exit /b 0", self.lines)
        self.assertIn("endlocal & exit /b %DSA_EXIT_CODE%", self.lines)
        success_index = self.lines.index("endlocal & exit /b 0")
        refusal_index = self.lines.index(":refuse")
        pause_index = self.lines.index("pause >nul")
        self.assertLess(success_index, refusal_index)
        self.assertGreater(pause_index, refusal_index)

    def test_cmd_has_no_continuation_or_dangerous_side_effects(self) -> None:
        self.assertFalse(any(line.rstrip().endswith("^") for line in self.lines))
        self.assertNotIn("`", self.source)
        forbidden_tokens = (
            "powershell",
            "pwsh",
            "runas",
            "start-process",
            "setx",
            "reg.exe",
            "reg add",
            "invoke-webrequest",
            "curl",
            "wget",
            "certutil",
            "bitsadmin",
            "ftp ",
            "http://",
            "https://",
            "writeprocessmemory",
            "sendinput",
            "mouse_event",
            "keybd_event",
            "autohotkey",
            "nircmd",
            "click ",
            "steam.exe",
            "dragonsword.exe",
            "del /",
            "erase ",
            "remove-item",
            "copy ",
            "move ",
        )
        for token in forbidden_tokens:
            with self.subTest(token=token):
                self.assertNotIn(token, self.lower_source)
        self.assertIsNone(
            re.search(r"(?im)^\s*(?:call\s+)?start(?:\s|$)", self.source)
        )
        self.assertIsNone(re.search(r"(?im)^\s*(?:del|erase|copy|move)\s", self.source))
        self.assertIsNone(re.search(r'(?im)[<>]+\s*"?profiles\\', self.source))

    @classmethod
    def _invocation(cls) -> str:
        return next(
            line for line in cls.lines if line.startswith("py -m dragonsword_accessibility ")
        )


if __name__ == "__main__":
    unittest.main()
