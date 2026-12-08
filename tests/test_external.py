import time

import pytest

from agentmgr import db
from agentmgr import workstream as ws_mod

EXTERNAL_ID = "acme:alarm:a@2026-12-07T14:31Z"


def make(name):
    return ws_mod.new(launch=False, name=name)


def test_external_id_is_unique_and_survives_archive(env):
    one, two = make("one"), make("two")
    conn = db.connect()
    db.set_external_id(conn, one.key, EXTERNAL_ID)
    assert db.get_external_id(conn, one.key) == EXTERNAL_ID
    assert db.external_ids(conn) == {one.key: EXTERNAL_ID}
    assert db.find_by_external_id(conn, EXTERNAL_ID).key == one.key
    with pytest.raises(db.ExternalIdTaken) as taken:
        db.set_external_id(conn, two.key, EXTERNAL_ID)
    assert taken.value.key == one.key
    db.update_workstream(conn, one.key, status=db.ARCHIVED)
    assert db.find_by_external_id(conn, EXTERNAL_ID).key == one.key
    db.set_external_id(conn, one.key, None)
    assert db.find_by_external_id(conn, EXTERNAL_ID) is None
    db.set_external_id(conn, two.key, EXTERNAL_ID)
    assert db.find_by_external_id(conn, EXTERNAL_ID).key == two.key


def test_launch_round_trip(env):
    one, two = make("one"), make("two")
    conn = db.connect()
    assert db.get_launch(conn, one.key) == db.Launch.empty()
    launch = db.Launch("auto", {"AWS_PROFILE": "readonly-bot"}, ["Bash(mail send *)"])
    db.set_launch(conn, one.key, launch)
    assert db.get_launch(conn, one.key) == launch
    db.set_external_id(conn, one.key, EXTERNAL_ID)
    assert db.get_launch(conn, one.key) == launch
    assert db.get_launch(conn, two.key) == db.Launch.empty()
    db.delete_extra(conn, one.key)
    assert db.get_launch(conn, one.key) == db.Launch.empty()
    assert db.get_external_id(conn, one.key) is None


def test_find_on_branch_ignores_archived(env):
    one = make("one")
    conn = db.connect()
    db.insert_repo(conn, db.RepoLink(one.key, "acme-web", "/code/acme-web", "/ws/acme-web", "fix-retry", "main",
                                     True, time.time()))
    assert db.find_on_branch(conn, "acme-web", "fix-retry").key == one.key
    assert db.find_on_branch(conn, "acme-web", "other") is None
    db.update_workstream(conn, one.key, status=db.ARCHIVED)
    assert db.find_on_branch(conn, "acme-web", "fix-retry") is None
