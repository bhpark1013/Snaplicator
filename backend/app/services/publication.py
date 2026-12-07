"""Which publication this replica is allowed to speak for.

A publication is not ours to assume. A primary may already carry several —
production here carries five — and one of them is likely feeding a replica
somebody else depends on. Narrowing a publication means dropping and
recreating it (see selection.py: PostgreSQL has no syntax for taking a table
out of FOR ALL TABLES), so mistaking someone else's publication for our own
does not misconfigure this replica. It breaks theirs.

The name in the environment is therefore a proposal, not a fact. What makes it
usable is a decision recorded here — reuse the one that exists, or create a new
one under a name of our own — and until that decision exists, nothing is
narrowed. `ours` is the whole point of the record: it is the difference between
a publication this install may rewrite and one it may only read.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Optional

from .replication import _quote_literal, _run_publisher_sql, _run_subscriber_sql

# PostgreSQL would accept far more once quoted, but a publication this install
# creates is one it also has to name in generated SQL and show in a URL. The
# narrow set is a deliberate refusal to carry quoting bugs for a name nobody
# needs.
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

# What this install calls the publications it makes: the default name, and
# suggest_name's _v2, _v3 after it (a bare _2 too, for ones named by hand).
# The name alone proves nothing — another install on the same primary uses
# the same convention — so it only counts alongside our subscription reading
# it (see settle).
_OUR_NAMING_RE = re.compile(r"^snaplicator_publication(_v?\d+)?$")


def _path() -> Path:
    d = Path.home() / ".snaplicator"
    d.mkdir(parents=True, exist_ok=True)
    return d / "publication_choice.json"


def load() -> Dict:
    """{'name': str|None, 'ours': bool, 'chosen': bool}. Absent means unasked."""
    try:
        data = json.loads(_path().read_text())
        if isinstance(data, dict) and data.get("name"):
            return {
                "name": str(data["name"]),
                "ours": bool(data.get("ours")),
                "chosen": True,
            }
    except Exception:
        pass
    return {"name": None, "ours": False, "chosen": False}


def save(name: str, ours: bool) -> Dict:
    if not _NAME_RE.match(name or ""):
        raise ValueError(
            "publication name must start with a letter or underscore and contain "
            "only letters, digits and underscores"
        )
    _path().write_text(json.dumps({"name": name, "ours": bool(ours)}))
    return load()


def _subscriber_from_settings() -> Optional[Dict]:
    from ..core.config import settings

    if not (settings.container_name and settings.postgres_user
            and settings.postgres_db and settings.subscription_name):
        return None
    return {
        "container": settings.container_name,
        "user": settings.postgres_user,
        "password": settings.postgres_password,
        "db": settings.postgres_db,
        "subscription": settings.subscription_name,
    }


_FROM_SETTINGS = object()


def subscription(subscriber=_FROM_SETTINGS) -> Optional[Dict]:
    """What our own subscription reads: {'publications': [...], 'slot': str|None}.

    The one fact about publications this install does not have to guess at.
    PUBLICATION_NAME is what an installer proposed; the subscription is what
    the replica is actually being fed from. None when there is no subscription
    yet, or it cannot be asked — callers treat that as knowing nothing.
    """
    if subscriber is _FROM_SETTINGS:
        subscriber = _subscriber_from_settings()
    if not subscriber or not subscriber.get("subscription"):
        return None
    try:
        out = _run_subscriber_sql(
            subscriber["container"], subscriber["user"], subscriber.get("password"),
            subscriber["db"],
            "SELECT array_to_string(subpublications, ' '), coalesce(subslotname, '') "
            "FROM pg_subscription "
            f"WHERE subname = {_quote_literal(subscriber['subscription'])};",
        )
    except Exception:
        return None
    line = out.strip().splitlines()[0] if out.strip() else ""
    if not line:
        return None
    pubs, _, slot = line.rpartition(",")
    return {"publications": pubs.split(), "slot": slot or None}


def active(default: Optional[str], subscriber=_FROM_SETTINGS) -> Optional[str]:
    """The publication in force: what was chosen, else what our subscription reads.

    The proposal from the environment is only the last resort — before the
    first copy there is no subscription to ask. Once there is one, it is the
    better answer: a subscription reading a different publication than the
    one this screen edits would make every edit a change to nothing.
    """
    chosen = load()
    if chosen["chosen"]:
        return chosen["name"]
    sub = subscription(subscriber)
    if sub and sub["publications"]:
        if default in sub["publications"]:
            return default
        return sub["publications"][0]
    return default or None


def may_rewrite(name: str) -> bool:
    """Whether this install may drop and recreate `name`.

    True only for a publication it was told it owns. A name that merely came
    from the environment does not qualify: the installer writes that file
    without ever looking at the primary, so it is a guess about someone else's
    server until a person says otherwise.
    """
    chosen = load()
    if not chosen["chosen"] or chosen["name"] != name:
        return False
    return bool(chosen["ours"])


def _pgoutput_slots(publisher_connstr: str) -> List[str]:
    """Logical slots on the primary that could be reading a publication here.

    Only pgoutput reads publications, so physical slots (standbys) and other
    decoding plugins (wal2json, test_decoding) cannot be hurt by a rewrite.
    Publications are per database, so a slot on another database cannot be
    reading this one either. What a slot cannot say is *which* publication
    its reader names — that lives in the reader's own START_REPLICATION — so
    any other slot left standing is a reader we cannot rule out.
    """
    out = _run_publisher_sql(
        publisher_connstr,
        "SELECT slot_name FROM pg_replication_slots "
        "WHERE slot_type = 'logical' AND plugin = 'pgoutput' "
        "AND database = current_database() ORDER BY slot_name;",
    )
    return [l.strip() for l in out.splitlines() if l.strip()]


def settle(publisher_connstr: str, name: str, subscriber=_FROM_SETTINGS) -> Dict:
    """Whether `name` is ours, deciding it without a person when that is provable.

    Ownership used to be recorded only when this install created the
    publication or someone pressed "take it over", so a publication from
    before that record existed was refused forever, though nothing else on
    the primary could be reading it. Provable here means: our subscription
    reads `name`, and the only pgoutput slot on the primary is our
    subscription's. Then the people a rewrite could cut off are us, and the
    decision is written down as if someone had made it.

    Or, for a publication under this install's own naming, other readers are
    tolerated as long as none of them is another Snaplicator install — a
    foreign CDC stream does not read a publication called snaplicator_*.

    A recorded "use it as it stands" is never overturned — that is a person
    having said no. Anything that cannot be asked counts as not ours: the
    cost of a wrong yes is someone else's replica.

    Returns {'ours': bool, 'adopted': bool, 'others': [slot names]} — `others`
    is what to show when the answer is no, so the refusal names who else may
    be reading instead of only asserting that someone might be.
    """
    chosen = load()
    if chosen["chosen"] and chosen["name"] == name and chosen["ours"]:
        return {"ours": True, "adopted": False, "others": []}

    sub = subscription(subscriber)
    slots: Optional[List[str]] = None
    try:
        slots = _pgoutput_slots(publisher_connstr)
    except Exception:
        pass
    our_slot = sub["slot"] if sub else None
    others = [s for s in (slots or []) if s != our_slot]
    refused = {"ours": False, "adopted": False, "others": others}

    if chosen["chosen"]:
        return refused
    if not sub or name not in sub["publications"] or not our_slot:
        return refused
    # Our slot has to be there too, not merely nothing else: a subscription
    # can name a publication of the same name on a different server, and its
    # slot is the evidence that it is this primary it reads.
    if slots is None or our_slot not in slots:
        return refused
    if slots != [our_slot]:
        # Other readers, but perhaps none that could be reading this one. A
        # publication under our own naming is one a foreign CDC tool has no
        # reason to name, so on that path only another Snaplicator install
        # is a reader to fear — and it is one: a second install on the same
        # primary makes its publications under the same prefix.
        if not _OUR_NAMING_RE.match(name):
            return refused
        if any(s.startswith("snaplicator") for s in others):
            return refused
    save(name, ours=True)
    return {"ours": True, "adopted": True, "others": []}


def list_existing(publisher_connstr: str, include_internal: bool = False) -> List[Dict]:
    """Publications on the primary, with how much each covers.

    A DDL-log publication left over from an older install is filtered out.
    Nothing creates one any more — the log rides the data publication — but
    installs that ran before that still have it on their primary, and this
    list exists to ask which publication belongs to someone else. Offering
    one that holds a single log table asks the reader to arbitrate between
    us and us.
    """
    from .replication import CAPTURE_LOG_PUBLICATION

    out = _run_publisher_sql(
        publisher_connstr,
        "SELECT p.pubname, p.puballtables, "
        "  (SELECT count(*) FROM pg_publication_tables t WHERE t.pubname = p.pubname) "
        "FROM pg_publication p ORDER BY p.pubname;",
    )
    chosen = load()
    rows: List[Dict] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(",")
        if len(parts) < 3:
            continue
        name = parts[0]
        if name == CAPTURE_LOG_PUBLICATION and not include_internal:
            continue
        rows.append({
            "name": name,
            "all_tables": parts[1] == "t",
            "table_count": int(parts[2]) if parts[2].isdigit() else 0,
            "ours": chosen["chosen"] and chosen["name"] == name and chosen["ours"],
            "active": chosen["name"] == name if chosen["chosen"] else False,
        })
    return rows


def suggest_name(publisher_connstr: str, base: str) -> str:
    """A name for a new publication that nothing on the primary is using.

    `base`, then `base_v2`, `base_v3`. Versioned rather than dated or random
    because the reason to make a second one is almost always that the first
    covers the wrong tables — and a person reading `pg_publication` on the
    primary six months from now should be able to tell which came after which.

    Only a suggestion: it is what the field is filled in with, and the create
    still refuses a name that is taken. Two installs asking at the same moment
    would be offered the same answer, and the second one to press the button
    is the one that finds out.
    """
    taken = {
        line.strip()
        for line in _run_publisher_sql(
            publisher_connstr, "SELECT pubname FROM pg_publication;"
        ).splitlines()
        if line.strip()
    }
    if base not in taken:
        return base
    n = 2
    while f"{base}_v{n}" in taken and n < 1000:
        n += 1
    return f"{base}_v{n}"


def create(publisher_connstr: str, name: str) -> Dict:
    """Make a new, empty publication and record it as ours.

    Empty rather than FOR ALL TABLES: the table screen is where coverage is
    decided, and starting from everything would mean the first thing a new
    publication does is offer to replicate 333 GB.
    """
    if not _NAME_RE.match(name or ""):
        raise ValueError(
            "publication name must start with a letter or underscore and contain "
            "only letters, digits and underscores"
        )
    exists = _run_publisher_sql(
        publisher_connstr,
        f"SELECT 1 FROM pg_publication WHERE pubname = '{name}';",
    ).strip()
    if exists:
        raise ValueError(f"a publication named {name} already exists on the primary")
    _run_publisher_sql(publisher_connstr, f'CREATE PUBLICATION "{name}";')
    return save(name, ours=True)
