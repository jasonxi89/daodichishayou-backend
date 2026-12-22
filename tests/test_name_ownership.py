"""A dish name is muted only by the row that published it; duplicates and dropped aliases are not."""

import json

from app.kitchen import library
from tests.test_publication_regressions import DOC, old_row

STARTER = "番茄炒蛋"


def lookup(client, name):
    return client.get("/api/library/resolve", params={"name": name}).json()


def muted_names(client):
    return client.get("/api/library/menu").json()["muted"]


def test_disabling_an_unreviewed_duplicate_keeps_the_builtin_dish(db, client):
    library.install_starters(db)
    duplicate = old_row(STARTER)
    duplicate.steps_json = json.dumps(["旧做法"])
    db.add(duplicate)
    db.commit()
    library.record(db, duplicate, 0, "disable")
    assert STARTER not in muted_names(client)
    found = lookup(client, STARTER)
    assert found["match"] == "exact" and found["recipe"]["source"] == "builtin"
    assert client.get("/api/library/item/" + str(duplicate.id)).status_code == 404


def test_publishing_a_renamed_legacy_row_keeps_the_builtin_under_the_old_name(db, client):
    library.install_starters(db)
    legacy = old_row(STARTER)
    db.add(legacy)
    db.commit()
    renamed = library.record(db, legacy, 0, "draft", DOC)
    library.record(db, renamed, 1, "feature")
    assert lookup(client, DOC.name)["match"] == "verified"
    assert STARTER not in muted_names(client)
    assert lookup(client, STARTER)["recipe"]["source"] == "builtin"


def test_removing_an_alias_releases_the_name(db, client):
    library.install_starters(db)
    row = library.new_draft(db, DOC.model_copy(update={"aliases": [STARTER]}))
    row = library.record(db, row, 1, "feature")
    assert lookup(client, STARTER)["recipe"]["name"] == DOC.name
    row = library.record(db, row, row.revision, "draft", DOC.model_copy(update={"aliases": []}))
    library.record(db, row, row.revision, "approve")
    found = lookup(client, STARTER)
    assert not found.get("disabled") and found["recipe"]["source"] == "builtin"


def test_withdrawing_a_reviewed_owner_still_mutes_its_name_and_alias(db, client):
    library.install_starters(db)
    row = library.new_draft(db, DOC.model_copy(update={"aliases": [STARTER]}))
    row = library.record(db, row, 1, "feature")
    library.record(db, row, row.revision, "disable")
    assert DOC.name in muted_names(client) and STARTER in muted_names(client)
    assert lookup(client, STARTER)["disabled"]


def test_disabling_the_builtin_entry_itself_mutes_its_name(db, client):
    library.install_starters(db)
    builtin = lookup(client, STARTER)["recipe"]
    row = db.get(library.Recipe, builtin["id"])
    library.record(db, row, row.revision, "disable")
    assert STARTER in muted_names(client)
    assert lookup(client, STARTER)["disabled"]
