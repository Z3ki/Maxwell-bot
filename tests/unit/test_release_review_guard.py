"""Fail closed when the operator review or policy documents are incomplete."""

import json

import pytest

from scripts.check_release_readiness import REQUIRED, release_blockers


@pytest.fixture
def candidate(tmp_path):
    (tmp_path / "VERSION").write_text("1.2.3\n")
    for page in ("terms", "privacy", "contact"):
        directory = tmp_path / "web" / page
        directory.mkdir(parents=True)
        (directory / "index.html").write_text("<h1>Reviewed policy document</h1>")
    data = {
        "candidate": "1.2.3",
        "reviewed": True,
        "status": "approved",
        "evidence": dict.fromkeys(REQUIRED, "Reviewed evidence reference 123"),
        "blockers": [],
    }
    return tmp_path, data


def _write_review(root, data):
    (root / "release-readiness.json").write_text(json.dumps(data))


def test_complete_review_can_pass(candidate):
    root, data = candidate
    _write_review(root, data)
    assert release_blockers(root) == []


@pytest.mark.parametrize("invalid", [None, [], "approved", 42, True])
def test_non_object_review_rejected(candidate, invalid):
    root, _ = candidate
    _write_review(root, invalid)
    assert "Release review must be a JSON object" in release_blockers(root)


@pytest.mark.parametrize("invalid", [None, False, "", {}, [""], [42]])
def test_invalid_declared_blockers_rejected(candidate, invalid):
    root, data = candidate
    data["blockers"] = invalid
    _write_review(root, data)
    assert any("list" in item for item in release_blockers(root))


def test_missing_declared_blockers_rejected(candidate):
    root, data = candidate
    del data["blockers"]
    _write_review(root, data)
    assert release_blockers(root)


def test_unreadable_version_and_missing_policy_are_actionable(candidate):
    root, data = candidate
    _write_review(root, data)
    (root / "VERSION").unlink()
    (root / "web" / "terms" / "index.html").unlink()
    blockers = release_blockers(root)
    assert "Missing or unreadable VERSION" in blockers
    assert "Missing or unreadable terms page" in blockers


@pytest.mark.parametrize("content", ["", "[governing law: example]", "REVIEW PENDING"])
def test_unfinished_policy_blocks_release(candidate, content):
    root, data = candidate
    _write_review(root, data)
    (root / "web" / "contact" / "index.html").write_text(content)
    assert "contact page still marked for operator review" in release_blockers(root)


def test_declared_blocker_is_preserved(candidate):
    root, data = candidate
    data["blockers"] = ["Live retention verification missing"]
    _write_review(root, data)
    assert release_blockers(root) == data["blockers"]


def test_doctor_redacts_endpoint_url_credentials():
    from doctor import endpoint_origin

    assert endpoint_origin("https://user:secret@example.com:8443/key?token=secret") == (
        "https://example.com:8443"
    )
    assert endpoint_origin("http://[::1]:8080/v1") == "http://[::1]:8080"
    assert (
        endpoint_origin("https://example.com:invalid/secret")
        == "[invalid endpoint URL]"
    )


def test_doctor_checks_all_runtime_imports(monkeypatch):
    import doctor

    monkeypatch.setattr(doctor, "problems", [])
    monkeypatch.setattr(
        doctor,
        "find_spec",
        lambda name: name not in {"cryptography", "jsonschema", "ddgs", "lavalink"},
    )
    doctor.check_core_packages()
    assert set(doctor.problems) == {
        "pip install cryptography",
        "pip install jsonschema",
        "pip install ddgs",
        "pip install lavalink",
    }
