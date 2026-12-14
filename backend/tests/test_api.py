"""End-to-end API tests using a throwaway in-memory SQLite database.

Each test run drops and recreates all tables, so no state leaks between runs
and nothing touches a real data file.
"""
import io
import os
import sys
import tempfile
from pathlib import Path

# Use a throwaway in-memory DB (shared across sessions via StaticPool in db.py).
# Keep a temp dir for file uploads only.
_tmp = tempfile.mkdtemp(prefix="chat-test-")
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["DATA_DIR"] = _tmp
os.environ["UPLOAD_DIR"] = os.path.join(_tmp, "uploads")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

from app.main import app  # noqa: E402
from app.db import Base, engine  # noqa: E402


def _png(width: int, height: int, color=(10, 90, 180)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def client():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    return TestClient(app)


def make_user(c: TestClient, handle: str, password: str = "secret123", invite: str | None = None, as_admin: bool = False):
    """Create a user, generating an invite if none given. Returns (token, user).

    If as_admin is set, the freshly-registered user is promoted to admin in
    the DB (the seeded admin is created by lifespan, but these users are
    created via the public register endpoint).
    """
    if invite is None:
        # first user: create an invite directly via db
        from app.db import SessionLocal
        from app.models import Invite
        import secrets

        db = SessionLocal()
        inv = Invite(code="FIRSTCODE" + handle, max_uses=5, times_used=0)
        db.add(inv)
        db.commit()
        db.close()
        invite = "FIRSTCODE" + handle

    r = c.post(
        "/api/auth/register",
        json={
            "invite_code": invite,
            "handle": handle,
            "password": password,
            "display_name": handle.title(),
        },
    )
    assert r.status_code == 200, r.text
    data = r.json()
    if as_admin:
        from app.db import SessionLocal
        from app.models import User

        db = SessionLocal()
        u = db.query(User).filter(User.handle == handle).first()
        u.is_admin = True
        db.commit()
        db.close()
    return data["token"], data["user"]


def auth(token: str):
    return {"Authorization": f"Bearer {token}"}


def test_invite_required():
    c = client()
    r = c.post("/api/auth/register", json={"invite_code": "NOPE", "handle": "alice", "password": "secret123"})
    assert r.status_code == 403


def test_register_and_login():
    c = client()
    token, user = make_user(c, "alice")
    assert user["handle"] == "alice"

    r = c.get("/api/auth/me", headers=auth(token))
    assert r.status_code == 200
    assert r.json()["handle"] == "alice"

    r = c.post("/api/auth/login", json={"handle": "alice", "password": "secret123"})
    assert r.status_code == 200
    assert "token" in r.json()

    r = c.post("/api/auth/login", json={"handle": "alice", "password": "wrong"})
    assert r.status_code == 401


def test_profile_update_and_settings():
    c = client()
    token, _ = make_user(c, "bob")
    r = c.patch(
        "/api/auth/me/profile",
        headers=auth(token),
        json={"display_name": "Bobby", "email": "bob@example.com", "bio": "hi"},
    )
    assert r.status_code == 200
    assert r.json()["display_name"] == "Bobby"
    assert r.json()["bio"] == "hi"


def test_admin_email_password_reset(monkeypatch):
    sent = []
    monkeypatch.setattr("app.core.config.email_enabled", lambda: True)
    monkeypatch.setattr(
        "app.routers.email.send_password_reset_email",
        lambda to, name, password, handle: sent.append(
            {"to": to, "name": name, "password": password, "handle": handle}
        ) or True,
    )
    from app.core.security import verify_password
    from app.db import SessionLocal
    from app.models import User

    c = client()
    admin, _ = make_user(c, "rootpw", as_admin=True)
    token, bob = make_user(c, "bobby")
    r = c.patch("/api/auth/me/profile", headers=auth(token), json={"email": "bobby@example.com"})
    assert r.status_code == 200

    db = SessionLocal()
    old_hash = db.query(User).filter(User.id == bob["id"]).first().password_hash
    db.close()

    r = c.post(f"/api/auth/admin/users/{bob['id']}/email-password-reset", headers=auth(admin))
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "id": bob["id"], "handle": "bobby", "email_sent": True}
    assert len(sent) == 1
    assert sent[0]["to"] == "bobby@example.com"
    assert sent[0]["name"] == "Bobby"

    db = SessionLocal()
    new_hash = db.query(User).filter(User.id == bob["id"]).first().password_hash
    db.close()
    assert new_hash != old_hash
    assert verify_password(sent[0]["password"], new_hash)  # the emailed password works


def test_admin_email_password_reset_guards(monkeypatch):
    monkeypatch.setattr("app.core.config.email_enabled", lambda: True)
    c = client()
    admin, _ = make_user(c, "rootpw2", as_admin=True)
    member, usr = make_user(c, "noemail")

    r = c.post(f"/api/auth/admin/users/{usr['id']}/email-password-reset", headers=auth(admin))
    assert r.status_code == 400 and "no email address" in r.json()["detail"]

    r = c.post("/api/auth/admin/users/999999/email-password-reset", headers=auth(admin))
    assert r.status_code == 404

    r = c.post(f"/api/auth/admin/users/{usr['id']}/email-password-reset", headers=auth(member))
    assert r.status_code == 403


def test_admin_email_password_reset_requires_smtp(monkeypatch):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_FROM_ADDRESS", raising=False)
    c = client()
    admin, _ = make_user(c, "rootpw3", as_admin=True)
    _, usr = make_user(c, "target3")
    r = c.post(f"/api/auth/admin/users/{usr['id']}/email-password-reset", headers=auth(admin))
    assert r.status_code == 400 and "not configured" in r.json()["detail"]


def test_user_avatar_processed_to_webp():
    c = client()
    token, user = make_user(c, "carl")
    uid = user["id"]

    # Upload a large non-square image via the dedicated avatar endpoint.
    r = c.post(
        "/api/auth/me/avatar",
        headers=auth(token),
        files={"file": ("me.png", _png(1000, 700), "image/png")},
    )
    assert r.status_code == 200, r.text
    avatar_url = r.json()["avatar_url"]
    assert avatar_url and avatar_url.startswith("/uploads/")

    # Stored file is a 500x500 WebP.
    r = c.get(avatar_url)
    assert r.status_code == 200
    assert r.content[:4] == b"RIFF"
    img = Image.open(io.BytesIO(r.content))
    assert img.format == "WEBP"
    assert img.size == (500, 500), img.size

    # Replacing it deletes the old file (no full-res revision retained).
    old_url = avatar_url
    r = c.post(
        "/api/auth/me/avatar",
        headers=auth(token),
        files={"file": ("me2.png", _png(400, 400, color=(200, 20, 20)), "image/png")},
    )
    assert r.status_code == 200
    new_url = r.json()["avatar_url"]
    assert new_url != old_url
    # Old avatar deleted — the proxy serves a 200 placeholder, not a 404.
    old_r = c.get(old_url)
    assert old_r.status_code == 200
    assert old_r.headers.get("X-File-Missing") == "true"
    assert c.get(new_url).status_code == 200

    # Non-image rejected.
    r = c.post(
        "/api/auth/me/avatar",
        headers=auth(token),
        files={"file": ("evil.exe", b"MZ", "application/octet-stream")},
    )
    assert r.status_code == 415


def test_oversized_avatar_rejected():
    # A >25MB image must be rejected with 413 (avatars are shrunk on upload,
    # so the source cap is looser than general files, but still bounded).
    import app.routers.upload_utils as uu

    c = client()
    token, _ = make_user(c, "frank")
    big = b"0" * (26 * 1024 * 1024)  # 26 MB
    r = c.post(
        "/api/auth/me/avatar",
        headers=auth(token),
        files={"file": ("big.jpg", big, "image/jpeg")},
    )
    # 413 (too large) — not a crash/500.
    assert r.status_code == 413
    assert "25 MB" in r.json().get("detail", "") or "too large" in r.json().get("detail", "").lower()
    # Sanity: the constant is what we expect.
    assert uu.MAX_AVATAR_SIZE == 25 * 1024 * 1024


def test_invite_lifecycle():
    c = client()
    t1, _ = make_user(c, "carol", as_admin=True)
    r = c.get("/api/invites", headers=auth(t1))
    assert r.status_code == 200
    assert isinstance(r.json(), list)

    r = c.post("/api/invites", headers=auth(t1), json={"max_uses": 2, "note": "for dave"})
    assert r.status_code == 201
    code = r.json()["code"]

    t2, u2 = make_user(c, "dave", invite=code)
    r = c.get("/api/invites", headers=auth(t1))
    used = [i for i in r.json() if i["code"] == code][0]
    assert used["times_used"] == 1

    t3, _ = make_user(c, "erin", invite=code)
    r = c.get("/api/invites", headers=auth(t1))
    used = [i for i in r.json() if i["code"] == code][0]
    assert used["times_used"] == 2
    assert used["is_active"] is False


def test_group_messages_crud():
    c = client()
    t1, _ = make_user(c, "frank", as_admin=True)
    t2, _ = make_user(c, "grace", invite=_next_invite(c, t1))

    r = c.post("/api/messages", headers=auth(t1), json={"text": "hello world"})
    assert r.status_code == 201
    msg = r.json()
    assert msg["text"] == "hello world"
    assert msg["author"]["handle"] == "frank"

    r = c.get("/api/messages", headers=auth(t2))
    assert r.status_code == 200
    assert r.json()[0]["text"] == "hello world"

    r = c.post(
        "/api/messages",
        headers=auth(t2),
        json={"text": "hi frank", "reply_to_id": msg["id"]},
    )
    assert r.status_code == 201
    assert r.json()["reply_to"]["author"]["handle"] == "frank"

    r = c.patch("/api/messages/%d" % msg["id"], headers=auth(t1), json={"text": "edited"})
    assert r.status_code == 200
    assert r.json()["text"] == "edited"
    assert r.json()["edited_at"] is not None

    r = c.patch("/api/messages/%d" % msg["id"], headers=auth(t2), json={"text": "nope"})
    assert r.status_code == 403

    r = c.post("/api/messages/%d/reactions/👍" % msg["id"], headers=auth(t2))
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 1
    assert body["user_ids"] == [2]

    r = c.delete("/api/messages/%d/reactions/👍" % msg["id"], headers=auth(t2))
    assert r.status_code == 200
    assert r.json()["removed"] is True

    r = c.delete("/api/messages/%d" % msg["id"], headers=auth(t1))
    assert r.status_code == 200
    r = c.get("/api/messages", headers=auth(t1))
    assert all(m["id"] != msg["id"] for m in r.json())


def _assign_family(c, handle, family_id):
    """Test helper: assign a user to a family directly in the DB."""
    from app.db import SessionLocal
    from app.models import User

    db = SessionLocal()
    u = db.query(User).filter(User.handle == handle).first()
    u.family_id = family_id
    db.commit()
    db.close()


def _three_family_users(c):
    """Three families with members, plus the family admin who owns them.
    Returns a dict of tokens/ids: the non-admin creator and members live in
    family 0/1/2 as marcus+kate2b / igor / jonah."""
    admin, _ = make_user(c, "greta", as_admin=True)
    creator, creator_info = make_user(c, "marcus")
    make_user(c, "igor")
    make_user(c, "jonah")
    make_user(c, "kate2b")
    fams = []
    for name in ("Gretas", "Igors", "Jonahs"):
        r = c.post("/api/families", headers=auth(admin), json={"name": name})
        assert r.status_code == 201, r.text
        fams.append(r.json()["id"])
    _assign_family(c, "marcus", fams[0])
    _assign_family(c, "kate2b", fams[0])
    _assign_family(c, "igor", fams[1])
    _assign_family(c, "jonah", fams[2])
    return {"admin": admin, "creator": creator, "creator_id": creator_info["id"], "fams": fams}


def test_create_group_room():
    from app.db import SessionLocal
    from app.models import ChannelNotification, User

    c = client()
    env = _three_family_users(c)
    fams = env["fams"]

    r = c.post(
        "/api/dms/group-rooms",
        headers=auth(env["creator"]),
        json={"name": "Picnic Crew", "family_ids": fams},
    )
    assert r.status_code == 201, r.text
    room = r.json()
    assert room["name"] == "Picnic Crew"
    assert len(room["families_all"]) == 3

    # Shows in the creator's room list with its name.
    r = c.get("/api/dms/rooms", headers=auth(env["creator"]))
    listed = [x for x in r.json() if x["id"] == room["id"]]
    assert len(listed) == 1 and listed[0]["name"] == "Picnic Crew"

    # Messaging works in the new room.
    r = c.post(f"/api/dms/rooms/{room['id']}", headers=auth(env["creator"]), json={"text": "hi all"})
    assert r.status_code == 201

    # Every active member of every invited family got immediate email+push.
    db = SessionLocal()
    rows = db.query(ChannelNotification).filter(
        ChannelNotification.room_id == room["id"]
    ).all()
    member_ids = {u.id for u in db.query(User).filter(User.family_id.in_(fams)).all()}
    db.close()
    assert {r.user_id for r in rows} == member_ids
    assert all(r.immediate_email and r.immediate_push for r in rows)


def test_admin_is_granted_to_every_room():
    """The admin is the outlier: not part of the family structure, but
    automatically read/write everywhere, and excluded from creating rooms."""
    c = client()
    env = _three_family_users(c)
    fams = env["fams"]

    r = c.post(
        "/api/dms/group-rooms",
        headers=auth(env["creator"]),
        json={"name": "Picnic Crew", "family_ids": fams},
    )
    room_id = r.json()["id"]

    # Admin sees every room (they have no family of their own).
    r = c.get("/api/dms/rooms", headers=auth(env["admin"]))
    assert any(x["id"] == room_id for x in r.json())
    # ...and can read history + post into it.
    r = c.get(f"/api/dms/rooms/{room_id}", headers=auth(env["admin"]))
    assert r.status_code == 200
    r = c.post(f"/api/dms/rooms/{room_id}", headers=auth(env["admin"]), json={"text": "hello from the admin"})
    assert r.status_code == 201
    # ...but cannot create rooms.
    r = c.post(
        "/api/dms/group-rooms",
        headers=auth(env["admin"]),
        json={"name": "Admin Crew", "family_ids": fams},
    )
    assert r.status_code == 403
    # The admin is not enrolled in notifications for rooms they didn't join.
    from app.db import SessionLocal
    from app.models import ChannelNotification

    db = SessionLocal()
    n = db.query(ChannelNotification).filter(
        ChannelNotification.room_id == room_id,
        ChannelNotification.user_id == _user_id(c, "greta"),
    ).count()
    db.close()
    assert n == 0


def _user_id(c, handle):
    from app.db import SessionLocal
    from app.models import User

    db = SessionLocal()
    u = db.query(User).filter(User.handle == handle).first()
    uid = u.id
    db.close()
    return uid


def test_create_group_room_validation():
    c = client()
    env = _three_family_users(c)
    fams = env["fams"]
    creator = auth(env["creator"])
    base = {"name": "Picnic Crew", "family_ids": fams}

    for bad_name in ("ab", "Picnic@", "  ", "-abc", "a" * 41, "?what"):
        r = c.post("/api/dms/group-rooms", headers=creator, json={**base, "name": bad_name})
        assert r.status_code == 400, (bad_name, r.text)

    # Two families is not enough.
    r = c.post("/api/dms/group-rooms", headers=creator, json={**base, "family_ids": fams[:2]})
    assert r.status_code == 400
    # Creator's family must be included.
    r = c.post("/api/dms/group-rooms", headers=creator, json={**base, "family_ids": fams[1:]})
    assert r.status_code == 400
    # Unknown family id.
    r = c.post("/api/dms/group-rooms", headers=creator, json={**base, "family_ids": fams + [99999]})
    assert r.status_code == 404

    # A user without a family cannot create one.
    loner_tok, _ = make_user(c, "loner2")
    r = c.post("/api/dms/group-rooms", headers=auth(loner_tok), json=base)
    assert r.status_code == 400

    # ? and ! are welcome — anywhere but the first character.
    for good_name in ("What's Up?", "Baby Shower!", "Smith-Jones & Co.?", "Wow!!"):
        r = c.post("/api/dms/group-rooms", headers=creator, json={**base, "name": good_name})
        assert r.status_code == 201, (good_name, r.text)


def test_dm_rooms_name_migration():
    """Legacy DBs predate dm_rooms.name; the boot migration adds it back."""
    from sqlalchemy import text
    from app.db import engine
    from app.seed import _migrate_sqlite

    client()  # fresh schema
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE dm_rooms DROP COLUMN name"))
    _migrate_sqlite()
    with engine.connect() as conn:
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(dm_rooms)")).all()}
    assert "name" in cols


def test_family_room_dm():
    c = client()
    admin, _ = make_user(c, "heidi", as_admin=True)
    t2, u2 = make_user(c, "ivan", invite=_next_invite(c, admin))

    # Two families, one per user.
    r = c.post("/api/families", headers=auth(admin), json={"name": "Heidis"})
    assert r.status_code == 201
    fam_heidi = r.json()["id"]
    r = c.post("/api/families", headers=auth(admin), json={"name": "Ivans"})
    assert r.status_code == 201
    fam_ivan = r.json()["id"]
    _assign_family(c, "heidi", fam_heidi)
    _assign_family(c, "ivan", fam_ivan)

    # Admin opens the room between the two families.
    r = c.post("/api/dms/rooms", headers=auth(admin), json={"family_id": fam_ivan})
    assert r.status_code == 201, r.text
    room_id = r.json()["id"]

    # Sending a room message works and has no read receipt field.
    r = c.post("/api/dms/rooms/%d" % room_id, headers=auth(admin), json={"text": "hey"})
    assert r.status_code == 201
    msg = r.json()
    assert msg["sender"]["handle"] == "heidi"
    assert "read_at" not in msg

    # Ivan reads the room history.
    r = c.get("/api/dms/rooms/%d" % room_id, headers=auth(t2))
    assert r.status_code == 200
    history = r.json()
    assert len(history["messages"]) == 1
    assert history["messages"][0]["text"] == "hey"

    # Reaction on a room message.
    r = c.post(
        "/api/dms/rooms/%d/messages/%d/reactions/\U0001F44D" % (room_id, msg["id"]),
        headers=auth(t2),
    )
    assert r.status_code == 200
    assert r.json()["count"] == 1

    # A user with no family cannot access the room.
    t3, _ = make_user(c, "zoe", invite=_next_invite(c, admin))
    assert c.get("/api/dms/rooms/%d" % room_id, headers=auth(t3)).status_code == 403
    assert c.post(
        "/api/dms/rooms/%d" % room_id, headers=auth(t3), json={"text": "nope"}
    ).status_code == 403

    # Admin's room list shows the room.
    r = c.get("/api/dms/rooms", headers=auth(admin))
    assert r.status_code == 200
    assert any(rm["id"] == room_id for rm in r.json())


def test_family_room_message_edit_delete():
    c = client()
    admin, _ = make_user(c, "heidi", as_admin=True)
    t2, _ = make_user(c, "ivan", invite=_next_invite(c, admin))

    r = c.post("/api/families", headers=auth(admin), json={"name": "Heidis"})
    fam_heidi = r.json()["id"]
    r = c.post("/api/families", headers=auth(admin), json={"name": "Ivans"})
    fam_ivan = r.json()["id"]
    _assign_family(c, "heidi", fam_heidi)
    _assign_family(c, "ivan", fam_ivan)

    r = c.post("/api/dms/rooms", headers=auth(admin), json={"family_id": fam_ivan})
    room_id = r.json()["id"]

    # Send, edit, delete a room message (parity with the group chat).
    r = c.post("/api/dms/rooms/%d" % room_id, headers=auth(admin), json={"text": "hello"})
    msg = r.json()
    assert msg["edited_at"] is None

    # Author can edit; edited_at is set and the text changes.
    r = c.patch(
        "/api/dms/rooms/%d/messages/%d" % (room_id, msg["id"]),
        headers=auth(admin),
        json={"text": "edited!"},
    )
    assert r.status_code == 200, r.text
    edited = r.json()
    assert edited["text"] == "edited!"
    assert edited["edited_at"] is not None

    # The other family cannot edit the author's message.
    r = c.patch(
        "/api/dms/rooms/%d/messages/%d" % (room_id, msg["id"]),
        headers=auth(t2),
        json={"text": "hax"},
    )
    assert r.status_code == 403

    # Empty text is rejected.
    r = c.post("/api/dms/rooms/%d" % room_id, headers=auth(admin), json={"text": "x"})
    xid = r.json()["id"]
    r = c.patch(
        "/api/dms/rooms/%d/messages/%d" % (room_id, xid),
        headers=auth(admin),
        json={"text": "   "},
    )
    assert r.status_code == 400

    # The other family cannot delete the author's message.
    r = c.delete(
        "/api/dms/rooms/%d/messages/%d" % (room_id, msg["id"]),
        headers=auth(t2),
    )
    assert r.status_code == 403

    # Author deletes; the message is gone from history.
    r = c.delete(
        "/api/dms/rooms/%d/messages/%d" % (room_id, msg["id"]),
        headers=auth(admin),
    )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    history = c.get("/api/dms/rooms/%d" % room_id, headers=auth(admin)).json()
    assert all(m["id"] != msg["id"] for m in history["messages"])


def test_admin_user_stats_and_delete():
    c = client()
    admin, _ = make_user(c, "root", as_admin=True)
    # Two regular members, each with some content.
    bob, ubob = make_user(c, "bob", invite=_next_invite(c, admin))
    carl, ucarl = make_user(c, "carl", invite=_next_invite(c, admin))

    # Give bob and carl families and open a room between them.
    r = c.post("/api/families", headers=auth(admin), json={"name": "Bobs"})
    assert r.status_code == 201
    fam_bob = r.json()["id"]
    r = c.post("/api/families", headers=auth(admin), json={"name": "Carls"})
    assert r.status_code == 201
    fam_carl = r.json()["id"]
    _assign_family(c, "bob", fam_bob)
    _assign_family(c, "carl", fam_carl)

    r = c.post("/api/dms/rooms", headers=auth(bob), json={"family_id": fam_carl})
    assert r.status_code == 201
    room_id = r.json()["id"]

    # Bob sends 2 group messages and 1 room message; Carl sends 1 room message.
    assert c.post("/api/messages", headers=auth(bob), json={"text": "b1"}).status_code == 201
    assert c.post("/api/messages", headers=auth(bob), json={"text": "b2"}).status_code == 201
    assert c.post("/api/dms/rooms/%d" % room_id, headers=auth(bob), json={"text": "room from bob"}).status_code == 201
    assert c.post("/api/dms/rooms/%d" % room_id, headers=auth(carl), json={"text": "room from carl"}).status_code == 201

    # Non-admins cannot see the stats endpoint or delete users.
    assert c.get("/api/auth/admin/users", headers=auth(bob)).status_code == 403
    assert c.delete("/api/auth/users/%d" % ucarl["id"], headers=auth(bob)).status_code == 403

    # Admin sees stats reflecting activity.
    r = c.get("/api/auth/admin/users", headers=auth(admin))
    assert r.status_code == 200
    by_handle = {u["handle"]: u for u in r.json()}
    assert by_handle["bob"]["group_message_count"] == 2
    assert by_handle["bob"]["room_message_count"] == 1
    assert by_handle["bob"]["last_active_at"] is not None
    assert by_handle["carl"]["group_message_count"] == 0
    assert by_handle["carl"]["room_message_count"] == 1

    # Admin cannot delete themselves.
    root_id = None
    r = c.get("/api/auth/me", headers=auth(admin))
    root_id = r.json()["id"]
    assert c.delete("/api/auth/users/%d" % root_id, headers=auth(admin)).status_code == 400

    # Admin hard-deletes Carl: his DMs (both directions), group msgs, etc. go away.
    assert c.delete("/api/auth/users/%d" % ucarl["id"], headers=auth(admin)).status_code == 200

    # Carl is gone from the member list.
    r = c.get("/api/auth/admin/users", headers=auth(admin))
    handles = {u["handle"] for u in r.json()}
    assert "carl" not in handles
    assert "bob" in handles

    # Carl's room messages are gone, but bob's remain (room is intact).
    r = c.get("/api/dms/rooms/%d" % room_id, headers=auth(bob))
    assert r.status_code == 200
    room_texts = [m["text"] for m in r.json()["messages"]]
    assert "room from bob" in room_texts
    assert "room from carl" not in room_texts

    # Group messages Bob sent are intact (Bob was not deleted).
    r = c.get("/api/messages", headers=auth(bob))
    texts = [m["text"] for m in r.json()]
    assert "b1" in texts and "b2" in texts

    # Carl's account no longer logs in.
    r = c.post("/api/auth/login", json={"handle": "carl", "password": "secret123"})
    assert r.status_code == 401


def test_admin_update_member_fields():
    c = client()
    admin, _ = make_user(c, "root", as_admin=True)
    t_bob, ubob = make_user(c, "bob", invite=_next_invite(c, admin))

    fam = c.post("/api/families", headers=auth(admin), json={"name": "Bobs"}).json()

    # Admin sets the basics (the Edit modal sends all fields on save).
    r = c.patch(
        "/api/auth/admin/users/%d" % ubob["id"],
        headers=auth(admin),
        json={
            "display_name": "Bob Bobson",
            "email": "bob@example.com",
            "phone": "555-1234",
            "family_id": fam["id"],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["display_name"] == "Bob Bobson"
    assert body["email"] == "bob@example.com"
    assert body["phone"] == "555-1234"
    assert body["family_name"] == "Bobs"

    # Malformed email is rejected by validation.
    r = c.patch(
        "/api/auth/admin/users/%d" % ubob["id"],
        headers=auth(admin),
        json={"email": "not-an-email"},
    )
    assert r.status_code == 422

    # Unknown family is rejected.
    r = c.patch(
        "/api/auth/admin/users/%d" % ubob["id"],
        headers=auth(admin),
        json={"family_id": 99999},
    )
    assert r.status_code == 400

    # Sending nulls clears the fields (display_name falls back to handle).
    r = c.patch(
        "/api/auth/admin/users/%d" % ubob["id"],
        headers=auth(admin),
        json={"display_name": None, "email": None, "phone": None, "family_id": None},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["email"] is None and body["phone"] is None and body["family_id"] is None
    assert body["display_name"] == "bob"

    # Non-admins cannot use the endpoint.
    r = c.patch(
        "/api/auth/admin/users/%d" % ubob["id"],
        headers=auth(t_bob),
        json={"display_name": "hax"},
    )
    assert r.status_code == 403

    # Unknown user is 404.
    r = c.patch(
        "/api/auth/admin/users/99999",
        headers=auth(admin),
        json={"phone": "555"},
    )
    assert r.status_code == 404


def test_file_upload_image_resized_to_webp():
    c = client()
    t1, _ = make_user(c, "judy")
    # A source PNG larger than the 2048px cap must be resized down + stored as WebP.
    r = c.post(
        "/api/files/upload",
        headers=auth(t1),
        files={"file": ("photo.png", _png(3000, 2000), "image/png")},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["filename"] == "photo.png"
    assert body["content_type"] == "image/webp"
    assert body["url"].startswith("/uploads/")

    # The served file is a real WebP (RIFF container) and decodes to <= 2048px.
    r = c.get(body["url"])
    assert r.status_code == 200
    assert r.headers.get("content-type") == "image/webp"
    assert r.content[:4] == b"RIFF"
    img = Image.open(io.BytesIO(r.content))
    assert img.format == "WEBP"
    assert max(img.size) <= 2048

    r = c.get("/api/files/me", headers=auth(t1))
    assert r.status_code == 200
    assert len(r.json()) == 1

    r = c.delete("/api/files/%d" % body["id"], headers=auth(t1))
    assert r.status_code == 200
    r = c.get("/api/files/me", headers=auth(t1))
    assert r.json() == []

    # The image proxy: a now-deleted upload must NOT 404 (the WAF counts 404s).
    # It returns 200 with a placeholder and an X-File-Missing header.
    r = c.get(body["url"])
    assert r.status_code == 200
    assert r.headers.get("X-File-Missing") == "true"
    assert r.headers.get("content-type").startswith("image/")
    assert b"Image unavailable" in r.content

    # A path-traversal attempt must never read a file outside UPLOAD_DIR.
    # (It is not routed to the proxy; it must not leak the target's contents.)
    r = c.get("/uploads/..%2f..%2fetc%2fpasswd")
    assert b"root:" not in r.content


def test_file_upload_restricted_types():
    c = client()
    t1, _ = make_user(c, "restrict")

    # Only images and PDFs are allowed.
    r = c.post(
        "/api/files/upload",
        headers=auth(t1),
        files={"file": ("note.txt", b"hello", "text/plain")},
    )
    assert r.status_code == 415
    r = c.post(
        "/api/files/upload",
        headers=auth(t1),
        files={"file": ("clip.mp4", b"000", "video/mp4")},
    )
    assert r.status_code == 415

    # A PDF is accepted and stored verbatim (not re-encoded).
    pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"
    r = c.post(
        "/api/files/upload",
        headers=auth(t1),
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["content_type"] == "application/pdf"
    got = c.get(body["url"])
    assert got.status_code == 200
    assert got.content == pdf
    assert got.headers.get("content-type") == "application/pdf"


def test_ws_hello():
    c = client()
    t1, _ = make_user(c, "kim")
    with c.websocket_connect(f"/ws?token={t1}") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "hello"


def _next_invite(c: TestClient, token: str) -> str:
    r = c.post("/api/invites", headers=auth(token), json={"max_uses": 1})
    assert r.status_code == 201
    return r.json()["code"]
