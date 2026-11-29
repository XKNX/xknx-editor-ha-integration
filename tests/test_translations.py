"""The translations: every language has every text of en.json, with its placeholders."""

import json
import re
from pathlib import Path
from typing import Any

import pytest

TRANSLATIONS = Path(__file__).parents[1] / "custom_components/xknx_editor/translations"
# The editor's UI languages (Chinese as Home Assistant names it).
_LANGUAGES = (
    "cs",
    "da",
    "de",
    "el",
    "en",
    "es",
    "fi",
    "fr",
    "hu",
    "is",
    "it",
    "ja",
    "nb",
    "nl",
    "pl",
    "pt",
    "ro",
    "ru",
    "sk",
    "sl",
    "sq",
    "sv",
    "tr",
    "uk",
    "zh-Hans",
)


def _texts(data: dict[str, Any], prefix: str = "") -> dict[str, str]:
    texts: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            texts.update(_texts(value, f"{prefix}{key}."))
        else:
            assert isinstance(value, str), prefix + key
            texts[prefix + key] = value
    return texts


def _load(path: Path) -> dict[str, str]:
    return _texts(json.loads(path.read_text(encoding="utf-8")))


def test_the_languages_of_the_editor() -> None:
    assert sorted(path.stem for path in TRANSLATIONS.glob("*.json")) == sorted(_LANGUAGES)


@pytest.mark.parametrize("path", sorted(TRANSLATIONS.glob("*.json")), ids=lambda path: path.stem)
def test_every_text_is_translated(path: Path) -> None:
    english = _load(TRANSLATIONS / "en.json")
    translated = _load(path)
    assert translated.keys() == english.keys()
    for key, text in english.items():
        assert translated[key].strip(), key
        placeholders = sorted(re.findall(r"\{\w+\}", text))
        assert sorted(re.findall(r"\{\w+\}", translated[key])) == placeholders, key
