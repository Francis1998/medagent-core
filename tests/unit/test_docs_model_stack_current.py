"""Guard user-facing prose against retired model-stack boilerplate.

Guides, SVG demos, docstrings, and runtime finding messages used to recommend
"GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2" long after the configured
defaults moved to GPT-6.1 Sol, Claude Opus 5.5, Gemini 4 Argon, and Kimi K3.1 Pro.
Claude Fable 5.1 is superseded by Claude Fable 5.2 (verified 2026-11-12). Gemini 4 Argon,
deprecated on 2026-12-01 and served by Gemini 4 Carbon from 2026-12-15, may be named only where
the text says it is deprecated (verified 2026-12-06).
CONFIGURATION.md keeps a deliberate legacy-model behaviour table, and historical
records (CHANGELOG, daily logs, release notes, ADRs) are exempt; tests are not
scanned. The default models in README.md, CONFIGURATION.md and .env.example must
match config.py, and their "verified" dates must agree, so a partial refresh fails.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

import pytest

from medagent.config import Settings

ROOT = Path(__file__).resolve().parents[2]
CONFIGURATION = ROOT / "CONFIGURATION.md"
README = ROOT / "README.md"
ENV_EXAMPLE = ROOT / ".env.example"

# Provider label in the README / CONFIGURATION.md tables -> (env variable, Settings field).
DEFAULT_MODEL_SETTINGS = {
    "OpenAI": ("OPENAI_MODEL", "openai_model"),
    "Anthropic": ("ANTHROPIC_MODEL", "anthropic_model"),
    "Google": ("GOOGLE_MODEL", "google_model"),
    "Kimi": ("KIMI_MODEL", "kimi_model"),
}
VERIFIED_STAMP = re.compile(r"\b[Vv]erified\b[^.\n]*?(\d{4}-\d{2}-\d{2})")

RETIRED_PROSE = re.compile(
    r"\bGPT-5\.5\b|\bGPT-4o\b|\bClaude\s+(?:Sonnet|Opus)\s+4\.\d\b"
    r"|\bSonnet\s+4\.6\b|\bKimi\s+K2\b(?!\.\d)|\bGemini\s+2\.5\b"
    r"|\bFable\s+5\.1\b|\bclaude-fable-5-1\b"
)

# Deprecated models: named across quotes or line breaks (split string literals included), they
# must be marked deprecated on the lines they span.
DEPRECATED_PROSE = re.compile(r"Gemini[\s\"']*4[\s\"']*Argon\b")
DEPRECATION_NOTE = re.compile(r"deprecat", re.IGNORECASE)

# A relative markdown link with a fragment: ``[text](path/to/file.md#anchor)``.
MARKDOWN_ANCHOR_LINK = re.compile(r"\]\(([^)\s#]+\.md)#([^)\s]+)\)")

EXEMPT = {
    Path("CHANGELOG.md"),
    Path("CONFIGURATION.md"),
    Path("DAILY_IMPROVEMENTS.md"),
}
EXEMPT_DIRS = {Path("docs/releases"), Path("docs/adr")}


def _prose_files() -> list[Path]:
    """Return the user-facing docs, SVG demos, and non-test sources to scan."""
    files = [*ROOT.glob("*.md"), *ROOT.glob("docs/**/*.md"), *ROOT.glob("assets/*.svg")]
    files += [*ROOT.glob("src/**/*.py"), *ROOT.glob("scripts/**/*.py")]
    return sorted(
        p
        for p in files
        if p.relative_to(ROOT) not in EXEMPT
        and not any(parent in EXEMPT_DIRS for parent in p.relative_to(ROOT).parents)
    )


def test_scan_covers_guides_sources_and_demos() -> None:
    """The guard must actually see the guides, safety modules, and SVG demos."""
    rels = {p.relative_to(ROOT).as_posix() for p in _prose_files()}

    assert "README.md" in rels
    assert "assets/demo_llm_routing.svg" in rels
    assert "src/medagent/reasoning/soap_structurer.py" in rels
    assert sum(r.startswith("docs/guides/") for r in rels) > 100


def test_no_retired_model_stack_in_prose() -> None:
    """Docs, demos, and finding messages name the current model stack."""
    offenders = [
        f"{path.relative_to(ROOT)}:{lineno}: {line.strip()[:120]}"
        for path in _prose_files()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if RETIRED_PROSE.search(line)
    ]

    assert offenders == [], "retired model names in prose:\n" + "\n".join(offenders[:40])


def test_deprecated_models_are_named_only_as_deprecated() -> None:
    """Gemini 4 Argon is never presented as a current model, even across split literals."""
    offenders = []
    for path in _prose_files():
        text = path.read_text(encoding="utf-8")
        for match in DEPRECATED_PROSE.finditer(text):
            first = text.rfind("\n", 0, match.start()) + 1
            last = text.find("\n", match.end())
            lines = text[first : last if last != -1 else len(text)]
            if not DEPRECATION_NOTE.search(lines):
                lineno = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{path.relative_to(ROOT)}:{lineno}: {lines.strip()[:120]}")

    assert offenders == [], "deprecated models presented as current:\n" + "\n".join(offenders[:40])


def _github_anchor(heading: str) -> str:
    """Return the fragment GitHub generates for a markdown heading."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).replace("`", "")
    return re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")


def test_links_into_configuration_sections_resolve() -> None:
    """Refreshing the dated "Why these defaults (verified ...)" heading must not orphan links."""
    anchors = {
        _github_anchor(line.lstrip("#"))
        for line in CONFIGURATION.read_text(encoding="utf-8").splitlines()
        if line.startswith("#")
    }
    links = [
        (path.relative_to(ROOT).as_posix(), anchor)
        for path in _prose_files()
        if path.suffix == ".md"
        for target, anchor in MARKDOWN_ANCHOR_LINK.findall(path.read_text(encoding="utf-8"))
        if (path.parent / target).resolve() == CONFIGURATION
    ]

    assert any(path == "README.md" for path, _ in links)
    assert [link for link in links if link[1] not in anchors] == []


def test_documented_default_models_match_settings() -> None:
    """README, CONFIGURATION.md and .env.example name the defaults config.py ships."""
    readme = README.read_text(encoding="utf-8")
    configuration = CONFIGURATION.read_text(encoding="utf-8")
    env_example = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()

    for provider, (variable, field) in DEFAULT_MODEL_SETTINGS.items():
        default = Settings.model_fields[field].default
        assert f"| {provider} | `{default}` |" in readme, (provider, default)
        assert f"| {provider} | `{default}` |" in configuration, (provider, default)
        assert f"| `{variable}` | `{default}` |" in configuration, (variable, default)
        assert f"{variable}={default}" in env_example, (variable, default)


def test_model_stack_verification_dates_agree() -> None:
    """A refresh must restamp README, CONFIGURATION.md and .env.example together."""
    stamps = {
        path.name: VERIFIED_STAMP.findall(path.read_text(encoding="utf-8"))
        for path in (README, CONFIGURATION, ENV_EXAMPLE)
    }

    assert all(stamps.values()), stamps
    assert len({date for dates in stamps.values() for date in dates}) == 1, stamps


def test_copying_env_example_does_not_enable_live_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow the quickstart copy step without opting into any hosted provider."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_bytes(ENV_EXAMPLE.read_bytes())
    providers = ("openai", "anthropic", "google", "kimi")
    with patch.dict("os.environ", clear=True):
        settings = Settings()
    assert [p for p in providers if getattr(settings, f"{p}_api_key").strip()] == []
