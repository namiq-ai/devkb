"""Benchmark tests never write run checkouts or templates into the real cache directories (#340)."""
import pytest


@pytest.fixture(autouse=True)
def _bench_dirs_in_tmp(request, tmp_path, monkeypatch):
    if request.module.__name__.startswith("test_bench_"):
        monkeypatch.setenv("POLICY_WORK_DIR", str(tmp_path / "policy-work"))
        monkeypatch.setenv("POLICY_TEMPLATES_DIR", str(tmp_path / "policy-templates"))


@pytest.fixture(autouse=True, scope="session")
def _user_cache_in_tmp(tmp_path_factory):
    """The parsed-graph cache lives in the user's cache folder: the tests, and the devkb processes they start, use a throwaway one."""
    mp = pytest.MonkeyPatch()
    mp.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("xdg-cache")))
    yield
    mp.undo()
