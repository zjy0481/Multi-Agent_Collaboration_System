import hashlib
import sqlite3

import pytest

from collaboration_runtime.artifacts import ArtifactError, ArtifactNotFound, ArtifactStore


@pytest.fixture
def store(tmp_path):
    db = sqlite3.connect(":memory:")
    return ArtifactStore(db, tmp_path / "artifacts")


def publish(store, content=b"first", **kwargs):
    values = dict(team_id="team", author_session_id="dev", source_path="file.txt",
                  content=content, reader_session_ids=["qa"])
    values.update(kwargs)
    return store.publish(**values)


def test_versions_immutable_and_acl_per_version(store):
    one = publish(store)
    two = publish(store, b"second", artifact_id=one["artifact_id"], reader_session_ids=["release"])
    assert one["version"] == 1 and two["version"] == 2
    assert one["version_id"] != two["version_id"]
    assert one["sha256"] == hashlib.sha256(b"first").hexdigest()
    assert store.resolve("team", "qa", one["version_id"])[1].read_bytes() == b"first"
    assert store.resolve_number("team", "release", one["artifact_id"], 2)[1].read_bytes() == b"second"
    assert len(store.list_for("team", "dev")) == 2
    assert store.list_for("team", "qa") == [one]
    for args in [("team", "qa", two["version_id"]), ("other", "dev", one["version_id"]),
                 ("team", "dev", "a" * 32)]:
        with pytest.raises(ArtifactNotFound):
            store.resolve(*args)


def test_revision_rejects_other_author_or_team(store):
    item = publish(store)
    for kwargs in ({"team_id": "other"}, {"author_session_id": "other"}):
        with pytest.raises(ArtifactError):
            publish(store, artifact_id=item["artifact_id"], **kwargs)
    with pytest.raises(ArtifactError):
        publish(store, artifact_id="a" * 32)
    assert len(store.list_for("team", "dev")) == 1


def test_tampering_and_unregistered_file(store):
    item = publish(store)
    path = store.resolve("team", "dev", item["version_id"])[1]
    path.write_bytes(b"tampered")
    with pytest.raises(ArtifactError, match="integrity"):
        store.resolve("team", "dev", item["version_id"])
    with pytest.raises(ArtifactNotFound):
        store.resolve("team", "qa", "b" * 32)


def test_insert_failure_removes_only_new_files(store):
    existing = publish(store)
    store.db.execute("CREATE TRIGGER reject_artifact BEFORE INSERT ON artifact_versions BEGIN SELECT RAISE(FAIL, 'denied'); END")
    before = set(store.root.iterdir())
    with pytest.raises(ArtifactError):
        publish(store)
    assert set(store.root.iterdir()) == before
    assert store.resolve("team", "dev", existing["version_id"])[1].read_bytes() == b"first"


def test_invalid_inputs(store):
    with pytest.raises(ArtifactError):
        publish(store, content="not bytes")
    with pytest.raises(ArtifactNotFound):
        store.resolve_number("team", "dev", "../x", 1)


def test_opt_in_replay_reuses_only_matching_latest_version(store):
    first = publish(store, reader_session_ids=["qa", "release"], scope_id="goal")
    replay = publish(store, artifact_id=first["artifact_id"], reuse_unchanged=True,
                     reader_session_ids=["release", "qa"], scope_id="goal")
    assert replay == first
    assert len(list(store.root.iterdir())) == 1

    # Every change in publication authority or snapshot identity creates a revision.
    for changes in (
        {"scope_id": "other"}, {"source_path": "other.txt"},
        {"reader_session_ids": ["release"]}, {"content": b"changed"},
    ):
        separate = publish(store, scope_id="goal")
        args = {"scope_id": "goal", "artifact_id": separate["artifact_id"],
                "reuse_unchanged": True}
        args.update(changes)
        assert publish(store, **args)["version"] == 2
    second = publish(store, b"second", artifact_id=first["artifact_id"], scope_id="goal")
    assert publish(store, artifact_id=first["artifact_id"], scope_id="goal",
                   reader_session_ids=["qa", "release"], reuse_unchanged=True)["version"] == 3
    assert second["version"] == 2
    assert publish(store, artifact_id=first["artifact_id"], scope_id="goal",
                   reader_session_ids=["qa", "release"])["version"] == 4
    for changes in ({"team_id": "other"}, {"author_session_id": "other"}):
        with pytest.raises(ArtifactNotFound):
            publish(store, artifact_id=first["artifact_id"], reuse_unchanged=True, **changes)


def test_replay_checks_integrity_and_runs_callback_transactionally(store):
    first = publish(store)
    store.db.execute("CREATE TABLE callbacks (version_id TEXT)")
    def callback(version_id):
        store.db.execute("INSERT INTO callbacks VALUES (?)", (version_id,))
    replay = publish(store, artifact_id=first["artifact_id"], reuse_unchanged=True,
                     on_published=callback)
    assert replay == first
    assert store.db.execute("SELECT * FROM callbacks").fetchall() == [(first["version_id"],)]

    def fail(version_id):
        callback(version_id)
        raise ArtifactError("callback failed")
    with pytest.raises(ArtifactError, match="callback failed"):
        publish(store, artifact_id=first["artifact_id"], reuse_unchanged=True, on_published=fail)
    assert store.db.execute("SELECT * FROM callbacks").fetchall() == [(first["version_id"],)]
    store.resolve("team", "dev", first["version_id"])[1].write_bytes(b"tampered")
    with pytest.raises(ArtifactError, match="integrity"):
        publish(store, artifact_id=first["artifact_id"], reuse_unchanged=True)
