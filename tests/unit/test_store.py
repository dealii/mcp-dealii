"""M01 storage invariants and atomic rebuild regression coverage."""

import sqlite3

import pytest

from mcp_dealii.contracts import Capability, ContractError, Entity, Evidence, Relation, Snapshot
from mcp_dealii.store import open_store, rebuild_store


def snap(name="pilot-a"):
    return Snapshot(name, 1, {"deal.II": "revision-a"})


def evidence(name="pilot-a", revision="revision-a", line=10):
    return Evidence(
        producer="deal.II", revision=revision, source="step.cc",
        extraction_method="textual_occurrence", confidence="direct",
        path="examples/step.cc", start_line=line, end_line=line,
        evidence_id=f"evidence-{name}", snapshot_id=name,
    )


def entity(name="pilot-a", evidence_id="evidence-pilot-a", display="Thing(int)"):
    return Entity(
        name, "deal.II", "function", "Thing", f"Thing:{display}", display,
        f"entity-{name}", signature=display, evidence_ids=(evidence_id,),
    )


def test_round_trip_two_versions_and_parameterized_lookup(tmp_path):
    old_records = [entity(), evidence(), snap()]
    new_records = [entity("pilot-b", "evidence-pilot-b", "Thing(double)"),
                   snap("pilot-b"), evidence("pilot-b", "revision-b", 20)]
    old_db = tmp_path / "pilot-a.sqlite"
    new_db = tmp_path / "pilot-b.sqlite"
    rebuild_store(old_db, old_records)
    rebuild_store(new_db, new_records)
    with open_store(old_db, read_only=True) as old_store:
        assert old_store.get("entity-pilot-a") == old_records[0]
        assert old_store.get("evidence-pilot-a").revision == "revision-a"
    with open_store(new_db, read_only=True) as new_store:
        assert new_store.get("entity-pilot-b") == new_records[0]
        assert new_store.get("evidence-pilot-b").start_line == 20
        assert new_store.get("missing") is None
        assert new_store._connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert new_store._connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_add_is_idempotent_but_conflicting_duplicate_is_rejected(tmp_path):
    db = tmp_path / "db.sqlite"
    with open_store(db) as store:
        store.add(snap())
        store.add(evidence())
        original = entity()
        store.add(original)
        store.add(original)
        with pytest.raises(ContractError, match="different payload"):
            store.add(entity(display="Thing(long)"))
        assert store.get("entity-pilot-a") == original


def test_invalid_and_dangling_evidence_are_rejected(tmp_path):
    db = tmp_path / "db.sqlite"
    with open_store(db) as store:
        store.add(snap())
        with pytest.raises(sqlite3.IntegrityError):
            store.add(entity())
        with pytest.raises(ContractError, match="end_line"):
            store.add(Evidence(
                producer="deal.II", revision="revision-a", source="step.cc",
                extraction_method="textual_occurrence", confidence="direct",
                path="examples/step.cc", start_line=12, end_line=11,
                evidence_id="bad", snapshot_id="pilot-a",
            ))


def test_interrupted_rebuild_keeps_last_good_database(tmp_path):
    db = tmp_path / "active.sqlite"
    rebuild_store(db, [snap(), evidence(), entity()])
    before = db.read_bytes()
    with pytest.raises(ContractError, match="dangling references"):
        rebuild_store(db, [snap(), entity()])
    assert db.read_bytes() == before
    with open_store(db, read_only=True) as store:
        assert store.get("entity-pilot-a") == entity()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["active.sqlite"]


def test_rebuild_rejects_mixed_snapshot_database(tmp_path):
    db = tmp_path / "base.sqlite"
    with pytest.raises(ContractError, match="exactly one snapshot"):
        rebuild_store(db, [snap(), snap("pilot-b")])
    assert not db.exists()


def test_unknown_schema_is_rejected_on_read_only_open(tmp_path):
    db = tmp_path / "bad.sqlite"
    rebuild_store(db, [snap()])
    connection = sqlite3.connect(db)
    connection.execute("UPDATE metadata SET value='99' WHERE key='schema_version'")
    connection.commit()
    connection.close()
    with pytest.raises(ContractError, match="schema version"):
        open_store(db, read_only=True)


def test_capability_uniqueness_and_evidence_foreign_key(tmp_path):
    db = tmp_path / "db.sqlite"
    capability = Capability("pilot-a", "dealii.Op", 2, 3, "quadrilateral", "Tested", "evidence-pilot-a", "cap-1")
    rebuild_store(db, [snap(), evidence(), capability])
    with open_store(db, read_only=True) as store:
        assert store.get("cap-1") == capability
        assert store._connection.execute("SELECT COUNT(*) FROM evidence_links").fetchone()[0] == 1


def test_clean_builds_have_the_same_canonical_logical_dump(tmp_path):
    records = [snap(), evidence(), entity()]
    paths = [tmp_path / "first.sqlite", tmp_path / "second.sqlite"]
    dumps = []
    for path in paths:
        rebuild_store(path, records)
        with open_store(path, read_only=True) as store:
            dumps.append(store._connection.execute(
                "SELECT kind, record_id, payload FROM records ORDER BY kind, record_id"
            ).fetchall())
    assert dumps[0] == dumps[1]


def test_direct_writes_reject_second_snapshot_and_cross_snapshot_evidence(tmp_path):
    db = tmp_path / "direct.sqlite"
    store = open_store(db)
    store.add(snap())
    store.add(evidence())
    store.add(entity())
    with pytest.raises(ContractError, match="one snapshot"):
        store.add(snap("pilot-b"))
    with pytest.raises(ContractError, match="only one snapshot"):
        store.add(evidence("pilot-b", "revision-b", 20))
    store.validate()
    store.close()
    with open_store(db, read_only=True) as reopened:
        assert reopened.get("entity-pilot-a") == entity()
        assert reopened.get("pilot-b") is None


def test_rebuild_requires_a_snapshot_record_even_when_ids_self_reference(tmp_path):
    db = tmp_path / "self-reference.sqlite"
    rebuild_store(db, [snap(), evidence(), entity()])
    before = db.read_bytes()
    impostor = Entity("self", "deal.II", "function", "Self", "Self()", "Self()", "self")
    with pytest.raises(ContractError, match="Snapshot record"):
        rebuild_store(db, [impostor])
    assert db.read_bytes() == before
    with open_store(db, read_only=True) as store:
        assert store.get("entity-pilot-a") == entity()


@pytest.mark.parametrize("target_kind", ["snapshot", "evidence"])
def test_rebuild_rejects_non_entity_relation_endpoints_and_preserves_active_db(tmp_path, target_kind):
    db = tmp_path / f"active-{target_kind}.sqlite"
    rebuild_store(db, [snap(), evidence(), entity()])
    before = db.read_bytes()
    target_id = "pilot-a" if target_kind == "snapshot" else "evidence-pilot-a"
    bad_relation = Relation(
        "pilot-a", "entity-pilot-a", "mentions", target_id, (), "bad-relation"
    )
    with pytest.raises(ContractError, match="entity endpoints"):
        rebuild_store(db, [bad_relation, snap(), evidence(), entity()])
    assert db.read_bytes() == before
    with open_store(db, read_only=True) as store:
        assert store.get("entity-pilot-a") == entity()


def test_direct_relation_with_snapshot_endpoint_is_rejected_without_commit(tmp_path):
    db = tmp_path / "direct-relation.sqlite"
    snapshot = Snapshot("s", 1, {"deal.II": "revision-a"})
    source = Entity("s", "deal.II", "function", "Source", "Source()", "Source()", "e")
    rebuild_store(db, [snapshot, source])

    bad_relation = Relation("s", "e", "mentions", "s", (), "rel")
    with open_store(db) as store:
        with pytest.raises(ContractError, match="entity endpoints"):
            store.add(bad_relation)

    with open_store(db, read_only=True) as store:
        assert store.get("s") == snapshot
        assert store.get("e") == source
        assert store.get("rel") is None


def test_standalone_link_validation_and_identical_relation_repeat(tmp_path):
    db = tmp_path / "standalone.sqlite"
    snapshot = Snapshot("s", 1, {"deal.II": "revision-a"})
    source = Entity("s", "deal.II", "function", "Source", "Source()", "Source()", "e")
    target = Entity("s", "deal.II", "function", "Target", "Target()", "Target()", "target")
    rebuild_store(db, [snapshot, source, target])

    valid_relation = Relation("s", "e", "mentions", "target", (), "valid-rel")
    bad_evidence_link = Entity(
        "s", "deal.II", "function", "Bad", "Bad()", "Bad()", "bad-link",
        evidence_ids=("e",),
    )
    with open_store(db) as store:
        with pytest.raises(ContractError, match="evidence link"):
            store.add(bad_evidence_link)
        assert store.get("bad-link") is None
        store.add(valid_relation)
        store.add(valid_relation)

    with open_store(db, read_only=True) as store:
        assert store.get("valid-rel") == valid_relation
        assert store.get("bad-link") is None
        assert store._connection.execute(
            "SELECT COUNT(*) FROM records WHERE record_id='valid-rel'"
        ).fetchone()[0] == 1


def test_bulk_rebuild_keeps_deferred_relation_endpoint_resolution(tmp_path):
    db = tmp_path / "bulk-forward-relations.sqlite"
    snapshot = Snapshot("s", 1, {"deal.II": "revision-a"})
    source = Entity("s", "deal.II", "function", "Source", "Source()", "Source()", "e")
    target = Entity("s", "deal.II", "function", "Target", "Target()", "Target()", "target")
    relation = Relation("s", "e", "mentions", "target", (), "rel")
    rebuild_store(db, [relation, target, source, snapshot])
    with open_store(db, read_only=True) as store:
        assert store.get("rel") == relation
