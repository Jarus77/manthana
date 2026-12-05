"""Named credentials for tests that exercise authorized project writes."""

from manthana.server.auth import issue_user_session
from manthana.server.identity import provision_named_seat
from manthana.server.store import ServerStore


def named_founder_token(store: ServerStore, secret: str, org: str) -> str:
    return named_member_token(store, secret, org, f"owner-{org}", "founder")


def named_member_token(store: ServerStore, secret: str, org: str, uid: str, role: str) -> str:
    with store.transaction() as db:
        user = provision_named_seat(db, org, uid, role)
        return issue_user_session(secret, user_id=uid, org_id=org, role=role,
                                  expires_days=1, incarnation=user.incarnation)
