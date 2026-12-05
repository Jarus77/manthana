"""Named founder credentials for tests that exercise authorized project writes."""

from manthana.server.auth import issue_user_session
from manthana.server.identity import provision_named_seat
from manthana.server.store import ServerStore


def named_founder_token(store: ServerStore, secret: str, org: str) -> str:
    uid = f"owner-{org}"
    with store.transaction() as db:
        user = provision_named_seat(db, org, uid, "founder")
        return issue_user_session(secret, user_id=uid, org_id=org, role="founder",
                                  expires_days=1, incarnation=user.incarnation)
