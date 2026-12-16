import importlib.util
from pathlib import Path

import pytest
from test_app import api, pdf, project

P = Path(__file__).resolve().parents[1] / "packaging/windows"


def load(name):
    spec = importlib.util.spec_from_file_location(name, P / (name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_offline_build_names_missing_cache_before_network_or_partial_output(tmp_path):
    builder = load("build")
    with pytest.raises(ValueError, match="缓存"):
        builder.check_offline_cache(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_reopen_probe_verifies_the_original_bytes_and_project(tmp_path):
    smoke = load("smoke")
    original = pdf()
    with api(tmp_path) as c:
        pid = project(c)
        m = c.post(
            "/api/projects/" + pid + "/materials", files={"file": ("sample.pdf", original)}
        ).json()
    with api(tmp_path) as c:
        smoke.check_reopened(c, pid, m, original)
        with pytest.raises(AssertionError):
            smoke.check_reopened(c, pid, m, b"different")


def test_audit_distinguishes_backend_and_workbench_versions(tmp_path):
    from study_route.version import audit

    src = tmp_path / "src"
    web = tmp_path / "web"
    src.mkdir()
    web.mkdir()
    (src / "a.py").write_text("initial")
    (web / "index.html").write_text("workbench")
    first = audit(src, web)
    (src / "a.py").write_text("changed")
    assert audit(src, web)["source_sha256"] != first["source_sha256"]
    assert audit(src, web)["web_sha256"] == first["web_sha256"]
    (web / "index.html").write_text("new")
    assert audit(src, web)["web_sha256"] != first["web_sha256"]
