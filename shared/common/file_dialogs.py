from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any


class FileDialogState:
    """Persist safe, local defaults for the toolbox file dialogs."""

    def __init__(self, settings_path: Path) -> None:
        self.settings_path = Path(settings_path)

    @staticmethod
    def fallback_directory() -> Path:
        downloads = Path.home() / "Downloads"
        return downloads if downloads.is_dir() else Path.home()

    def initial_directory(self, key: str, current_path: str | Path | None = None) -> Path:
        settings = self._load()
        candidates = [
            self._saved_directory(self._entries(settings, "last_directories").get(key)),
            self._directory_for_path(current_path),
            self._saved_directory(settings.get("common_directory")),
            self.fallback_directory(),
        ]
        return next(directory for directory in candidates if directory is not None)

    def last_file(self, key: str, default: str | Path = "") -> str:
        files = self.last_files(key)
        return str(files[0]) if files else str(default)

    def last_files(self, key: str) -> list[Path]:
        value = self._entries(self._load(), "last_files").get(key)
        if not isinstance(value, list):
            return []
        return [Path(item) for item in value if isinstance(item, str) and item.strip()]

    def remember_file(self, key: str, path: str | Path) -> None:
        self.remember_files(key, [path])

    def remember_files(self, key: str, paths: Sequence[str | Path]) -> None:
        settings = self._load()
        files = [Path(path).expanduser() for path in paths]
        self._entries(settings, "last_files")[key] = [str(path) for path in files]
        if files:
            self._remember_directory(settings, key, files[0].parent)
        self._save(settings)

    def remember_directory(self, key: str, path: str | Path) -> None:
        settings = self._load()
        self._remember_directory(settings, key, Path(path).expanduser())
        self._save(settings)

    def _remember_directory(self, settings: dict[str, Any], key: str, directory: Path) -> None:
        directory = self._saved_directory(directory)
        if directory is None:
            return
        self._entries(settings, "last_directories")[key] = str(directory)
        settings["common_directory"] = str(directory)

    @staticmethod
    def _entries(settings: dict[str, Any], name: str) -> dict[str, Any]:
        value = settings.get(name)
        if not isinstance(value, dict):
            value = {}
            settings[name] = value
        return value

    @staticmethod
    def _saved_directory(value: object) -> Path | None:
        if not isinstance(value, (str, Path)) or not str(value).strip():
            return None
        path = Path(value).expanduser()
        return path if path.is_dir() else None

    @classmethod
    def _directory_for_path(cls, value: str | Path | None) -> Path | None:
        if value is None or not str(value).strip():
            return None
        path = Path(value).expanduser()
        return cls._saved_directory(path) or cls._saved_directory(path.parent)

    def _load(self) -> dict[str, Any]:
        try:
            value = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}

    def _save(self, settings: dict[str, Any]) -> None:
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.settings_path.with_suffix(self.settings_path.suffix + ".tmp")
            temporary.write_text(
                json.dumps(settings, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temporary.replace(self.settings_path)
        except OSError:
            # A preferences write failure must not prevent the current selection.
            return
