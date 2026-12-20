"""Fail when a new source package or required asset would be left out of a wheel."""

import tomllib
from pathlib import Path

from app import resources
from app.storage.migrations import alembic_config


def test_wheel_declares_all_python_packages_and_component_resources():
    root = Path(__file__).resolve().parents[1]
    plan = tomllib.loads((root / "pyproject.toml").read_text("utf8"))["tool"]["setuptools"]
    for folder in [root / "app", root / "components/context-novel/src/ielts_novel"]:
        for path in folder.rglob("__init__.py"):
            module = ".".join(path.parent.relative_to(folder.parent).parts)
            assert module in plan["packages"], module
    for package, directory in plan["package-dir"].items():
        if not package.startswith("app._bundle."):
            continue
        folder = root / directory
        files = {path for pattern in plan["package-data"][package] for path in folder.glob(pattern)}
        for ext in (".html", ".js", ".css", ".mako"):
            assert set(folder.rglob(f"*{ext}")) <= files
        if package.endswith(".migrations"):
            assert set((folder / "versions").glob("*.py")) <= files
        if package.endswith(".data"):
            assert set(plan["package-data"][package]) == {"vocabulary.json", "vocabulary_seed.json"}
    assert (resources.COMPONENT_ROOT / "data/vocabulary.json").is_file()


def test_alembic_url_with_percent_round_trips():
    url = "sqlite+pysqlite:///folder%20name/studio.db"
    config = alembic_config(url)
    assert config.get_main_option("sqlalchemy.url") == url
    assert (Path(config.get_main_option("script_location")) / "env.py").is_file()
