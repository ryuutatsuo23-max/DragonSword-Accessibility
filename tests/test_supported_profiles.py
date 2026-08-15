from __future__ import annotations

import json
from pathlib import Path, PureWindowsPath
import re
import stat
import subprocess
import unittest

from dragonsword_accessibility.memory.active_slot import (
    ActiveSlotObservationProfile,
)
from dragonsword_accessibility.memory.build_validation import BuildProfile
from dragonsword_accessibility.memory.target_lock import TargetObservationProfile


ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_ROOT = ROOT / "profiles" / "supported"
PROFILE_DIR = SUPPORTED_ROOT / "1.0.9"
LAUNCHER = ROOT / "Start-DragonSword-Assist.cmd"

EXPECTED_PROFILES = {
    "build.json",
    "active-slot.base0.json",
    "target-lock.json",
}
BUILD_FIELDS = {
    "format_version",
    "process_name",
    "module_name",
    "executable_size",
    "executable_sha256",
}
ACTIVE_FIELDS = {
    "format_version",
    "build_executable_sha256",
    "gworld_rva",
    "current_pc_index_base",
    "offsets",
}
ACTIVE_OFFSET_FIELDS = {
    "world_owning_game_instance",
    "game_instance_local_players",
    "local_player_player_controller",
    "controller_pawn",
    "controller_acknowledged_pawn",
    "controller_current_pc_index",
    "controller_first_pc",
    "controller_second_pc",
    "controller_third_pc",
}
TARGET_FIELDS = {"format_version", "build_executable_sha256", "offsets"}
TARGET_OFFSET_FIELDS = {
    "field_character_targeting_component_v2",
    "targeting_component_lock_on_target",
}
PROHIBITED_FIELDS = {
    "absolute_path",
    "account",
    "artifact_filename",
    "artifact_hash",
    "handle",
    "hero",
    "installation_path",
    "memory_write",
    "module_base",
    "party",
    "pid",
    "process_id",
    "raw_bytes",
    "runtime_address",
    "runtime_module_base",
    "save",
    "sid",
    "target_identity",
    "timestamp",
    "write",
}


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def _strict_loads(source: str) -> object:
    return json.loads(
        source,
        object_pairs_hook=_strict_object,
        parse_constant=_reject_non_finite,
    )


def _walk(value: object):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)
    else:
        yield value


class SupportedProfilePackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.paths = {
            name: PROFILE_DIR / name for name in EXPECTED_PROFILES
        }
        cls.raw = {
            name: path.read_bytes() for name, path in cls.paths.items()
        }
        cls.documents = {
            name: _strict_loads(data.decode("utf-8"))
            for (name, data) in cls.raw.items()
        }
        cls.build = BuildProfile.load(cls.paths["build.json"])
        cls.active = ActiveSlotObservationProfile.load(
            cls.paths["active-slot.base0.json"]
        )
        cls.target = TargetObservationProfile.load(cls.paths["target-lock.json"])

    def test_exact_expected_json_profiles_exist(self) -> None:
        self.assertTrue(PROFILE_DIR.is_dir())
        actual = {
            path.name for path in PROFILE_DIR.iterdir() if path.suffix == ".json"
        }
        self.assertEqual(actual, EXPECTED_PROFILES)

    def test_profiles_are_direct_regular_contained_non_reparse_files(self) -> None:
        resolved_root = PROFILE_DIR.resolve(strict=True)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        for name, path in self.paths.items():
            with self.subTest(profile=name):
                absolute = path.absolute()
                resolved = path.resolve(strict=True)
                self.assertEqual(resolved, absolute)
                self.assertEqual(resolved.parent, resolved_root)
                self.assertFalse(path.is_symlink())
                details = path.stat(follow_symlinks=False)
                self.assertTrue(stat.S_ISREG(details.st_mode))
                attributes = getattr(details, "st_file_attributes", 0)
                self.assertEqual(attributes & reparse_flag, 0)

    def test_profiles_are_utf8_without_bom_and_have_one_final_lf(self) -> None:
        for name, data in self.raw.items():
            with self.subTest(profile=name):
                self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
                data.decode("utf-8", errors="strict")
                self.assertTrue(data.endswith(b"\n"))
                self.assertFalse(data.endswith(b"\r\n"))
                self.assertFalse(data.endswith(b"\n\n"))

    def test_strict_json_rejects_duplicate_keys_and_non_finite_numbers(self) -> None:
        for name, data in self.raw.items():
            with self.subTest(profile=name):
                self.assertIsInstance(_strict_loads(data.decode("utf-8")), dict)
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            _strict_loads('{"format_version": 1, "format_version": 1}')
        for token in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(token=token):
                with self.assertRaisesRegex(ValueError, "non-finite JSON number"):
                    _strict_loads('{"value": ' + token + "}")

    def test_profiles_have_exact_production_parser_field_sets(self) -> None:
        build = self.documents["build.json"]
        active = self.documents["active-slot.base0.json"]
        target = self.documents["target-lock.json"]
        self.assertEqual(set(build), BUILD_FIELDS)
        self.assertEqual(set(active), ACTIVE_FIELDS)
        self.assertEqual(set(active["offsets"]), ACTIVE_OFFSET_FIELDS)
        self.assertEqual(set(target), TARGET_FIELDS)
        self.assertEqual(set(target["offsets"]), TARGET_OFFSET_FIELDS)

    def test_production_loaders_accept_all_profiles(self) -> None:
        self.assertIs(type(self.build), BuildProfile)
        self.assertIs(type(self.active), ActiveSlotObservationProfile)
        self.assertIs(type(self.target), TargetObservationProfile)

    def test_build_declarations_and_validated_base_zero_traversal_agree(self) -> None:
        self.assertEqual(
            self.build.executable_sha256,
            self.active.build_executable_sha256,
        )
        self.assertEqual(
            self.build.executable_sha256,
            self.target.build_executable_sha256,
        )
        self.assertIs(type(self.active.current_pc_index_base), int)
        self.assertEqual(self.active.current_pc_index_base, 0)

    def test_profiles_contain_no_private_runtime_or_write_metadata(self) -> None:
        absolute_pattern = re.compile(r"^(?:[a-zA-Z]:[\\/]|[/]|\\\\)")
        for name, document in self.documents.items():
            with self.subTest(profile=name):
                values = list(_walk(document))
                keys = {value for value in values if isinstance(value, str)}
                self.assertTrue(PROHIBITED_FIELDS.isdisjoint(keys))
                for value in values:
                    if not isinstance(value, str):
                        continue
                    self.assertIsNone(absolute_pattern.match(value))
                    self.assertNotIn("writeprocessmemory", value.casefold())
                    self.assertNotIn("dll injection", value.casefold())

    def test_launcher_resolves_exact_supported_profile_paths(self) -> None:
        source = LAUNCHER.read_text(encoding="utf-8")
        expected = {
            "--build-profile": r"profiles\supported\1.0.9\build.json",
            "--observation-profile": (
                r"profiles\supported\1.0.9\active-slot.base0.json"
            ),
            "--target-observation-profile": (
                r"profiles\supported\1.0.9\target-lock.json"
            ),
        }
        invocation = next(
            line
            for line in source.splitlines()
            if line.startswith("py -m dragonsword_accessibility ")
        )
        for flag, relative in expected.items():
            with self.subTest(flag=flag):
                self.assertIn(f'{flag} "{relative}"', invocation)
                windows_path = PureWindowsPath(relative)
                resolved = ROOT.joinpath(*windows_path.parts).resolve()
                self.assertEqual(resolved, self.paths[windows_path.name].resolve())
        self.assertNotIn("profiles\\user\\", invocation.casefold())

    def test_private_profiles_remain_ignored_and_supported_profiles_do_not(self) -> None:
        cases = (
            ("profiles/user/private.json", True),
            ("profiles/user/private.local.json", True),
            ("probe.local.json", True),
            ("profiles/supported/1.0.9/build.json", False),
            ("profiles/supported/1.0.9/active-slot.base0.json", False),
            ("profiles/supported/1.0.9/target-lock.json", False),
        )
        for relative, ignored in cases:
            with self.subTest(path=relative):
                result = subprocess.run(
                    ["git", "check-ignore", "--no-index", "--quiet", "--", relative],
                    cwd=ROOT,
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.assertEqual(result.returncode == 0, ignored)

    def test_existing_build_validation_suite_keeps_mismatch_refusals(self) -> None:
        source = (ROOT / "tests" / "test_build_validation.py").read_text(
            encoding="utf-8"
        )
        for contract in (
            "def test_wrong_size_refuses_after_binding_and_closes_process",
            "def test_wrong_hash_refuses_after_binding_and_closes_process",
            "ValidationReason.WRONG_SIZE",
            "ValidationReason.WRONG_HASH",
        ):
            self.assertIn(contract, source)


if __name__ == "__main__":
    unittest.main()
