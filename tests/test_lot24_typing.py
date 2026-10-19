"""Lot 24 : retours bool explicites et détails optionnels du garde-fou."""
from pathlib import Path

import pytest

from opencode_pipeline import autocorrect_guard, procgroup
from opencode_pipeline.git_ops import CmdResult


@pytest.mark.parametrize("cached", [True, False])
def test_subreaper_cached_result_is_a_bool(monkeypatch, cached):
    monkeypatch.setattr(procgroup, "_subreaper", cached)
    assert procgroup.enable_subreaper() is cached


def test_subreaper_disabled_groups_returns_false_and_caches_it(monkeypatch):
    monkeypatch.setattr(procgroup, "_subreaper", None)
    monkeypatch.setattr(procgroup, "_USE_GROUPS", False)
    assert procgroup.enable_subreaper() is False
    assert procgroup._subreaper is False
    assert procgroup.enable_subreaper() is False


@pytest.mark.parametrize("flag", ["false", "true"])
def test_build_config_detail_after_a_test_file_keeps_optional_behavior(monkeypatch, flag):
    # Une boucle visite d'abord un test (detail str), puis un pom.xml
    # dont le détail peut être None. Aucune commande git réelle.
    monkeypatch.setattr(autocorrect_guard, "snapshot_tree", lambda repo: "after")
    monkeypatch.setattr(
        autocorrect_guard, "run",
        lambda *args, **kwargs: CmdResult(
            0, "M\0tests/test_x.py\0M\0pom.xml\0", "",
        ),
    )
    def show(repo, tree, path):
        if path == "pom.xml":
            return ("<project><properties></properties></project>" if tree == "before"
                    else f"<project><properties><skipTests>{flag}</skipTests></properties></project>")
        return "def test_x(): assert True"
    monkeypatch.setattr(autocorrect_guard, "_show", show)
    changes = autocorrect_guard.changed_test_files(Path("repo"), "before")
    assert changes[0].path == "tests/test_x.py" and changes[0].detail == ""
    if flag == "true":
        assert len(changes) == 2 and changes[1].path == "pom.xml"
        assert "skipTests" in changes[1].detail
    else:
        assert len(changes) == 1
