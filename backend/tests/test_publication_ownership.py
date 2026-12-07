"""One publication, and what it costs to keep the log table inside it.

The DDL log used to have a publication of its own so that reading someone
else's publication never meant writing to it. It rides the data publication
now, which is simpler and puts the log table inside the very object the
selection screen drops and recreates. Losing it there is silent — rows keep
arriving, DDL just stops — so the tests below hold that door shut.

The capture trigger's own refusal to add tables to a publication this install
does not own is unchanged, and is still tested here.
"""
from __future__ import annotations

import pytest

from app.services.replication import (
    CAPTURE_LOG_PUBLICATION,
    CAPTURE_LOG_TABLE,
    ensure_ddl_publication,
    install_capture_triggers,
)

from conftest import PG_DB, PUBLICATION, connstr_for, psql


@pytest.fixture()
def conn(pg_container):
    return connstr_for(PG_DB)


def members(pubname: str) -> set[str]:
    out = psql(
        "SELECT schemaname || '.' || tablename FROM pg_publication_tables "
        f"WHERE pubname = '{pubname}';"
    )
    return {l.strip() for l in out.splitlines() if l.strip()}


def publications() -> set[str]:
    out = psql("SELECT pubname FROM pg_publication;")
    return {l.strip() for l in out.splitlines() if l.strip()}


@pytest.fixture(autouse=True)
def restore_publication(conn, capture_installed, tmp_path, monkeypatch):
    """Back to the session fixture's shape: an empty table-list publication.

    Some of these narrow it for real, so putting the log table back is not
    enough — the publication itself is recreated. The choice files go to
    tmp_path for the same reason: apply_selection records what it did, and
    that record would otherwise outlive the test.
    """
    from app.services import policy as policy_svc
    from app.services import publication as publication_svc

    monkeypatch.setattr(publication_svc, "_path",
                        lambda: tmp_path / "publication_choice.json")
    monkeypatch.setattr(policy_svc, "_path",
                        lambda: tmp_path / "selection_policy.json")
    yield
    psql(f'DROP PUBLICATION IF EXISTS "{CAPTURE_LOG_PUBLICATION}";')
    psql(f"DROP PUBLICATION IF EXISTS {PUBLICATION}; CREATE PUBLICATION {PUBLICATION};")
    install_capture_triggers(conn, PUBLICATION)


def test_the_log_table_joins_the_data_publication(conn):
    before = members(PUBLICATION)
    ensure_ddl_publication(conn, PUBLICATION)

    assert members(PUBLICATION) == before | {f"public.{CAPTURE_LOG_TABLE}"}
    assert CAPTURE_LOG_PUBLICATION not in publications(), "no second publication"


def test_ensure_ddl_publication_is_idempotent(conn):
    ensure_ddl_publication(conn, PUBLICATION)
    first = members(PUBLICATION)
    ensure_ddl_publication(conn, PUBLICATION)
    assert members(PUBLICATION) == first


def test_a_broader_publication_is_left_alone(conn):
    """FOR ALL TABLES already carries it, and ADD TABLE on one is an error.

    Membership is asked of pg_publication_tables, which answers for every
    form of publication, so the broad case is a no-op rather than a failure.
    """
    psql('CREATE PUBLICATION "wide" FOR ALL TABLES;')
    try:
        result = ensure_ddl_publication(conn, "wide")
        assert result["added"] is False
        assert f"public.{CAPTURE_LOG_TABLE}" in members("wide")
    finally:
        psql('DROP PUBLICATION IF EXISTS "wide";')


def test_narrowing_the_selection_keeps_the_log_table(conn):
    """The rewrite that would silently switch DDL replication off.

    apply_selection cannot ALTER its way from FOR ALL TABLES to anything
    narrower, so it DROPs and CREATEs — and whatever is not named in the new
    statement stops being replicated. Rows would keep arriving and only DDL
    would stop, which is why this is asserted rather than trusted.
    """
    from app.services import publication as publication_svc
    from app.services.selection import all_tables, apply_selection

    ensure_ddl_publication(conn, PUBLICATION)
    publication_svc.save(PUBLICATION, ours=True)

    psql("CREATE TABLE IF NOT EXISTS narrow_me (id int PRIMARY KEY);")
    try:
        assert "public.narrow_me" in all_tables(conn)
        apply_selection(conn, PUBLICATION, ["public.narrow_me"], auto_schemas=[])

        assert members(PUBLICATION) == {
            "public.narrow_me", f"public.{CAPTURE_LOG_TABLE}",
        }
    finally:
        psql("DROP TABLE IF EXISTS narrow_me;")


def test_selecting_nothing_still_keeps_the_log_table(conn):
    from app.services import publication as publication_svc
    from app.services.selection import apply_selection

    ensure_ddl_publication(conn, PUBLICATION)
    publication_svc.save(PUBLICATION, ours=True)

    result = apply_selection(conn, PUBLICATION, [], auto_schemas=[])
    assert result["count"] == 0, "nothing was chosen"
    assert members(PUBLICATION) == {f"public.{CAPTURE_LOG_TABLE}"}


def test_log_table_is_not_offered_as_a_choice(conn):
    """It is always in the publication and never a choice.

    Listing it would let someone untick it, which stops DDL replicating while
    every screen still says it is on.
    """
    from app.services.selection import all_tables

    ensure_ddl_publication(conn, PUBLICATION)
    assert f"public.{CAPTURE_LOG_TABLE}" not in all_tables(conn)


def test_the_selection_screen_does_not_show_it_either(conn):
    """Membership reads as "someone chose this" everywhere downstream."""
    from app.services.selection import current_selection

    ensure_ddl_publication(conn, PUBLICATION)
    assert f"public.{CAPTURE_LOG_TABLE}" not in current_selection(conn, PUBLICATION)["tables"]


def test_capture_scope_refuses_to_follow_a_publication_we_do_not_own(monkeypatch):
    from app.services import policy as policy_svc
    from app.services import publication as publication_svc

    monkeypatch.setattr(
        policy_svc, "load",
        lambda: {"chosen": True, "auto_schemas": ["public"],
                 "off_schemas": ["etl"], "excluded": []},
    )

    monkeypatch.setattr(publication_svc, "may_rewrite", lambda name: True)
    assert policy_svc.capture_scope("mine") == (None, [], ["etl"])

    monkeypatch.setattr(publication_svc, "may_rewrite", lambda name: False)
    follow, excluded, unfollow = policy_svc.capture_scope("theirs")
    assert follow == [], "a publication we may not rewrite follows nothing"
    assert excluded == [], "exclusions still apply"
    assert unfollow == ["etl"], "and so do the schemas switched off"


def test_capture_scope_without_a_policy_still_refuses(monkeypatch):
    """No policy means 'derive the scope' — except on someone else's."""
    from app.services import policy as policy_svc
    from app.services import publication as publication_svc

    monkeypatch.setattr(
        policy_svc, "load",
        lambda: {"chosen": False, "auto_schemas": [], "off_schemas": [], "excluded": []},
    )
    monkeypatch.setattr(publication_svc, "may_rewrite", lambda name: True)
    assert policy_svc.capture_scope("mine") == (None, None, None)

    monkeypatch.setattr(publication_svc, "may_rewrite", lambda name: False)
    assert policy_svc.capture_scope("theirs") == ([], None, None)


def test_a_chosen_policy_still_derives_the_scope(monkeypatch):
    """The point of the exceptions model.

    A saved selection used to pin the scope to the schemas ticked at the time,
    so a schema created afterwards followed nothing — though nobody had said
    so. The scope stays derived from membership; only the departures are
    stored, and a schema nobody has spoken about is not one of them.
    """
    from app.services import policy as policy_svc
    from app.services import publication as publication_svc

    monkeypatch.setattr(publication_svc, "may_rewrite", lambda name: True)
    monkeypatch.setattr(
        policy_svc, "load",
        lambda: {"chosen": True, "auto_schemas": ["public"],
                 "off_schemas": [], "excluded": ["public.junk"]},
    )
    follow, excluded, unfollow = policy_svc.capture_scope("mine")
    assert follow is None, "derived, so a schema added later is covered too"
    assert excluded == ["public.junk"]
    assert unfollow == []


def test_a_policy_file_from_before_the_default_keeps_its_old_meaning(tmp_path, monkeypatch):
    """Upgrading must not start replicating something nobody asked for.

    The old file's list *was* the scope. Read under the new meaning its
    absent `off_schemas` says "nothing is switched off", which would put every
    covered schema back to following — including the ones deliberately left
    out of that list.
    """
    from app.services import policy as policy_svc
    from app.services import publication as publication_svc

    monkeypatch.setattr(publication_svc, "may_rewrite", lambda name: True)
    monkeypatch.setattr(policy_svc, "_path", lambda: tmp_path / "selection_policy.json")

    (tmp_path / "selection_policy.json").write_text(
        '{"auto_schemas": ["public"], "excluded": []}'  # no off_schemas key
    )
    assert policy_svc.load()["legacy"] is True
    follow, _excluded, unfollow = policy_svc.capture_scope("mine")
    assert follow == ["public"], "the stored list is still the scope"
    assert unfollow is None

    # The next save writes the key, and the new meaning takes over from there.
    policy_svc.save(["public"], [], off_schemas=["etl"])
    assert policy_svc.load()["legacy"] is False
    follow, _excluded, unfollow = policy_svc.capture_scope("mine")
    assert follow is None
    assert unfollow == ["etl"]


def test_the_chooser_is_not_offered_a_leftover_ddl_publication(conn):
    """The screen asks which publication belongs to someone else.

    Nothing creates this one any more, but a primary an older install touched
    still carries it, covering exactly one table — the log. Listing it invites
    the reader to arbitrate between us and us, and picking it would point the
    replica at the outbox instead of at any data.
    """
    from app.services import publication as publication_svc

    psql(f'CREATE PUBLICATION "{CAPTURE_LOG_PUBLICATION}" '
         f"FOR TABLE public.{CAPTURE_LOG_TABLE};")
    assert CAPTURE_LOG_PUBLICATION in publications(), "it is on the primary"

    offered = {p["name"] for p in publication_svc.list_existing(conn)}
    assert CAPTURE_LOG_PUBLICATION not in offered
    assert PUBLICATION in offered, "and the real ones are still offered"

    # Still reachable for anything that has to reason about every publication
    # on the server rather than about what to put in front of a person.
    everything = {p["name"] for p in publication_svc.list_existing(conn, include_internal=True)}
    assert CAPTURE_LOG_PUBLICATION in everything


class TestSuggestedName:
    """What "create a new one" starts out saying.

    Versioned rather than dated or random: the reason to make a second one is
    almost always that the first covers the wrong tables, and someone reading
    pg_publication on the primary later should be able to tell the order.
    """

    def test_the_proposed_name_when_nothing_holds_it(self, conn):
        from app.services import publication as publication_svc

        assert publication_svc.suggest_name(conn, "unused_publication") == "unused_publication"

    def test_v2_when_the_base_is_taken(self, conn):
        from app.services import publication as publication_svc

        assert publication_svc.suggest_name(conn, PUBLICATION) == f"{PUBLICATION}_v2"

    def test_it_keeps_counting(self, conn):
        from app.services import publication as publication_svc

        psql(f"CREATE PUBLICATION {PUBLICATION}_v2;")
        psql(f"CREATE PUBLICATION {PUBLICATION}_v3;")
        try:
            assert publication_svc.suggest_name(conn, PUBLICATION) == f"{PUBLICATION}_v4"
        finally:
            psql(f"DROP PUBLICATION IF EXISTS {PUBLICATION}_v2;")
            psql(f"DROP PUBLICATION IF EXISTS {PUBLICATION}_v3;")

    def test_a_gap_is_filled_rather_than_skipped(self, conn):
        """_v2 free with _v3 taken means _v2 — the count is of what is free."""
        from app.services import publication as publication_svc

        psql(f"CREATE PUBLICATION {PUBLICATION}_v3;")
        try:
            assert publication_svc.suggest_name(conn, PUBLICATION) == f"{PUBLICATION}_v2"
        finally:
            psql(f"DROP PUBLICATION IF EXISTS {PUBLICATION}_v3;")

    def test_the_suggestion_is_one_create_accepts(self, conn):
        """It has to survive the name rules, not just be unused."""
        from app.services import publication as publication_svc

        name = publication_svc.suggest_name(conn, PUBLICATION)
        publication_svc.create(conn, name)
        try:
            assert name in publications()
        finally:
            psql(f"DROP PUBLICATION IF EXISTS {name};")


class TestAutoAdopt:
    """Deciding ownership without a person, only where it is provable.

    A publication from before ownership was recorded used to be refused until
    someone pressed "take it over" — though our own subscription was the only
    thing reading it. The proof is two facts the servers already hold: our
    subscription reads it, and no other pgoutput slot on the primary could be.

    The subscription here is a real one on the test server, created without
    connecting so it never streams. pg_subscription is cluster-wide, so the
    same container stands in for the subscriber.
    """

    SUB = "test_auto_adopt_sub"
    OUR_SLOT = "test_our_slot"

    @pytest.fixture()
    def subscriber(self, pg_container):
        from conftest import PG_PASSWORD, PG_USER

        return {"container": pg_container, "user": PG_USER, "password": PG_PASSWORD,
                "db": PG_DB, "subscription": self.SUB}

    @pytest.fixture()
    def subscribed_to(self, pg_container):
        """Create our subscription reading `pubs`, with our slot on the primary."""
        made = []

        def make(*pubs: str):
            psql(f"CREATE SUBSCRIPTION {self.SUB} CONNECTION 'dbname=nowhere' "
                 f"PUBLICATION {', '.join(pubs)} WITH (connect = false, enabled = false, "
                 f"create_slot = false, slot_name = '{self.OUR_SLOT}');")
            made.append(self.SUB)
            slot(self.OUR_SLOT)

        yield make
        if made:
            psql(f"ALTER SUBSCRIPTION {self.SUB} SET (slot_name = NONE);")
            psql(f"DROP SUBSCRIPTION {self.SUB};")
        psql("SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots "
             "WHERE slot_name LIKE 'test\\_%';")

    def test_only_our_slot_adopts(self, conn, subscriber, subscribed_to):
        from app.services import publication as publication_svc
        from app.services.selection import apply_selection

        subscribed_to(PUBLICATION)
        assert publication_svc.may_rewrite(PUBLICATION) is False, "nothing recorded yet"

        owned = publication_svc.settle(conn, PUBLICATION, subscriber)
        assert owned == {"ours": True, "adopted": True, "others": []}
        assert publication_svc.load() == {"name": PUBLICATION, "ours": True, "chosen": True}
        assert publication_svc.may_rewrite(PUBLICATION) is True

        # And the apply that used to 409 now goes through.
        apply_selection(conn, PUBLICATION, [], auto_schemas=[], subscriber=subscriber)

    def test_another_pgoutput_slot_refuses_and_is_named(self, conn, subscriber, subscribed_to):
        """A CDC stream alongside us, on a publication not under our naming.
        Slots do not record which publication their reader names, so it
        cannot be ruled out."""
        from app.services import publication as publication_svc
        from app.services.selection import apply_selection

        psql("CREATE PUBLICATION named_by_hand;")
        try:
            subscribed_to("named_by_hand")
            slot("test_datastream")

            owned = publication_svc.settle(conn, "named_by_hand", subscriber)
            assert owned == {"ours": False, "adopted": False, "others": ["test_datastream"]}
            assert publication_svc.load()["chosen"] is False, "no decision recorded"

            with pytest.raises(PermissionError, match="test_datastream"):
                apply_selection(conn, "named_by_hand", [], auto_schemas=[],
                                subscriber=subscriber)
        finally:
            psql("DROP PUBLICATION IF EXISTS named_by_hand;")

    @pytest.mark.parametrize("name", [PUBLICATION, f"{PUBLICATION}_v2", f"{PUBLICATION}_2"])
    def test_our_naming_tolerates_a_foreign_reader(self, conn, subscriber, subscribed_to, name):
        """Prod's shape: Datastream reads the primary too, but nothing foreign
        names a publication called snaplicator_*."""
        from app.services import publication as publication_svc

        if name != PUBLICATION:
            psql(f"CREATE PUBLICATION {name};")
        try:
            subscribed_to(name)
            slot("test_datastream")

            owned = publication_svc.settle(conn, name, subscriber)
            assert owned == {"ours": True, "adopted": True, "others": []}
            assert publication_svc.load() == {"name": name, "ours": True, "chosen": True}
        finally:
            if name != PUBLICATION:
                psql(f"DROP PUBLICATION IF EXISTS {name};")

    def test_our_naming_is_not_enough_without_our_subscription(
        self, conn, subscriber, subscribed_to,
    ):
        """Prod also carries another install's snaplicator_publication_v2.
        The name matches; what makes it not ours is that we do not read it."""
        from app.services import publication as publication_svc

        psql(f"CREATE PUBLICATION {PUBLICATION}_v2;")
        try:
            subscribed_to(PUBLICATION)
            slot("test_datastream")

            assert publication_svc.settle(conn, f"{PUBLICATION}_v2", subscriber)["ours"] is False
            assert publication_svc.load()["chosen"] is False
        finally:
            psql(f"DROP PUBLICATION IF EXISTS {PUBLICATION}_v2;")

    def test_our_naming_refuses_when_another_install_reads_the_primary(
        self, conn, subscriber, subscribed_to,
    ):
        """Another Snaplicator install uses the same naming, so its slot is
        a reader that could be on this very publication."""
        from app.services import publication as publication_svc
        from app.services.selection import apply_selection

        subscribed_to(PUBLICATION)
        slot("snaplicator_test_other_install")
        slot("test_datastream")
        try:
            owned = publication_svc.settle(conn, PUBLICATION, subscriber)
            assert owned["ours"] is False
            assert "snaplicator_test_other_install" in owned["others"]
            assert publication_svc.load()["chosen"] is False

            with pytest.raises(PermissionError, match="snaplicator_test_other_install"):
                apply_selection(conn, PUBLICATION, [], auto_schemas=[], subscriber=subscriber)
        finally:
            psql("SELECT pg_drop_replication_slot('snaplicator_test_other_install');")

    def test_a_name_that_only_starts_like_ours_does_not_count(
        self, conn, subscriber, subscribed_to,
    ):
        from app.services import publication as publication_svc

        name = f"{PUBLICATION}_legacy"
        psql(f"CREATE PUBLICATION {name};")
        try:
            subscribed_to(name)
            slot("test_datastream")
            assert publication_svc.settle(conn, name, subscriber)["ours"] is False
        finally:
            psql(f"DROP PUBLICATION IF EXISTS {name};")

    def test_slots_that_cannot_read_a_publication_do_not_count(self, conn, subscriber, subscribed_to):
        """A non-pgoutput decoder does not read publications at all."""
        from app.services import publication as publication_svc

        subscribed_to(PUBLICATION)
        slot("test_decoder", plugin="test_decoding")

        assert publication_svc.settle(conn, PUBLICATION, subscriber)["ours"] is True

    def test_an_explicit_reuse_is_not_overridden(self, conn, subscriber, subscribed_to):
        """"As it stands" is a person having said no."""
        from app.services import publication as publication_svc

        subscribed_to(PUBLICATION)
        publication_svc.save(PUBLICATION, ours=False)

        assert publication_svc.settle(conn, PUBLICATION, subscriber)["ours"] is False
        assert publication_svc.load()["ours"] is False

    def test_a_query_that_fails_refuses(self, conn, subscriber, subscribed_to, monkeypatch):
        from app.services import publication as publication_svc

        subscribed_to(PUBLICATION)

        def denied(*_a, **_k):
            raise RuntimeError("permission denied for view pg_replication_slots")

        monkeypatch.setattr(publication_svc, "_run_publisher_sql", denied)
        assert publication_svc.settle(conn, PUBLICATION, subscriber)["ours"] is False
        monkeypatch.undo()
        assert publication_svc.load()["chosen"] is False

    def test_an_unreadable_subscriber_refuses(self, conn, subscriber, subscribed_to):
        from app.services import publication as publication_svc

        subscribed_to(PUBLICATION)
        gone = dict(subscriber, container="no_such_container")
        assert publication_svc.settle(conn, PUBLICATION, gone)["ours"] is False

    def test_a_subscription_reading_another_publication_does_not_adopt(
        self, conn, subscriber, subscribed_to,
    ):
        from app.services import publication as publication_svc

        psql("CREATE PUBLICATION someone_elses;")
        try:
            subscribed_to("someone_elses")
            assert publication_svc.settle(conn, PUBLICATION, subscriber)["ours"] is False
            assert publication_svc.load()["chosen"] is False
        finally:
            psql("DROP PUBLICATION IF EXISTS someone_elses;")

    def test_with_nothing_chosen_the_subscription_names_the_active_one(
        self, conn, subscriber, subscribed_to,
    ):
        """Not the environment's guess: what the replica is actually fed from."""
        from app.services import publication as publication_svc

        psql("CREATE PUBLICATION what_we_read;")
        try:
            subscribed_to("what_we_read")
            assert publication_svc.active(PUBLICATION, subscriber) == "what_we_read"
            assert publication_svc.active(PUBLICATION, None) == PUBLICATION
        finally:
            psql("DROP PUBLICATION IF EXISTS what_we_read;")


def slot(name: str, plugin: str = "pgoutput") -> None:
    psql(f"SELECT pg_create_logical_replication_slot('{name}', '{plugin}');")
