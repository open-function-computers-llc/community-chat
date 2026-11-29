"""Tests for the manage.py admin CLI.

Each scenario runs in an isolated subprocess against its own throwaway SQLite
file, so it never touches the shared in-memory DB used by the other suites
(whose module-level env setup runs at import time). The subprocess seeds a
small set of rows, runs manage.py with the given argv, and the test then
inspects the file DB directly (sqlite3) to assert the effect.
"""
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import bcrypt

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _seed_code(tmp: Path) -> str:
    """Return the seed statements for a fresh DB: an admin + a regular user
    with a family and a couple of group messages."""
    return textwrap.dedent(
        """
        from app.db import Base, SessionLocal, engine
        from app.models import User, Family, GroupMessage
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        s = SessionLocal()
        admin = User(handle='admin', password_hash='oldhash', is_admin=True)
        alice = User(handle='alice', password_hash='oldhash', is_admin=False)
        fam = Family(name='Alfords')
        s.add_all([admin, alice, fam]); s.flush()
        alice.family_id = fam.id
        m1 = GroupMessage(author_id=alice.id, text='hello')
        m2 = GroupMessage(author_id=alice.id, text='again', reply_to_id=m1.id)
        s.add_all([m1, m2])
        s.commit(); s.close()
        """
    )


def _run(tmp: Path, argv, seed: str = None, stdin: str = "", extra_env: dict | None = None):
    """Run manage.py in a subprocess against a fresh SQLite file in tmp.

    stdin defaults to a closed pipe (capture_output), which means stdin is NOT
    a TTY — the same condition as `docker exec` without -it. Pass `stdin` to
    feed the interactive prompts (password/confirm) through the pipe.

    `extra_env` merges extra environment variables (e.g. SMTP_*) on top of the
    base env, used to control the email feature's configuration.
    """
    db_path = tmp / "chat.db"
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "DATA_DIR": str(tmp),
        "UPLOAD_DIR": str(tmp / "uploads"),
        "PYTHONPATH": str(BACKEND_DIR),
    }
    if extra_env:
        env.update(extra_env)
    url = f"sqlite:///{db_path}"
    prelude = (
        f"import os\n"
        f"os.environ['DATABASE_URL']={url!r}\n"
        f"os.environ['DATA_DIR']={str(tmp)!r}\n"
        f"os.environ['UPLOAD_DIR']={str(tmp / 'uploads')!r}\n"
    )
    seed = seed if seed is not None else _seed_code(tmp)
    code = (
        prelude
        + seed
        + f"\nimport manage\nimport sys\nsys.exit(manage.main({list(argv)!r}))\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        cwd=BACKEND_DIR,
    )


def _query(tmp: Path, sql):
    return sqlite3.connect(tmp / "chat.db").execute(sql)


# --- reset-admin-password --------------------------------------------------
def test_reset_admin_password_by_flag(tmp_path):
    proc = _run(
        tmp_path,
        ["reset-admin-password", "--handle", "root", "--password", "newpass"],
        seed=textwrap.dedent(
            """
            from app.db import Base, SessionLocal, engine
            from app.models import User
            Base.metadata.drop_all(engine)
            Base.metadata.create_all(engine)
            s = SessionLocal(); s.add(User(handle='root', password_hash='oldhash', is_admin=True)); s.commit(); s.close()
            """
        ),
    )
    assert proc.returncode == 0, proc.stderr
    stored = _query(tmp_path, "SELECT password_hash FROM users WHERE handle='root'").fetchone()[0]
    assert stored != "oldhash"
    assert bcrypt.checkpw(b"newpass", stored.encode("utf-8"))
    assert not bcrypt.checkpw(b"oldhash", stored.encode("utf-8"))


def test_reset_admin_password_missing_user(tmp_path):
    proc = _run(
        tmp_path,
        ["reset-admin-password", "--handle", "ghost", "--password", "x"],
    )
    assert proc.returncode == 1
    assert "not found" in proc.stderr


def test_reset_admin_password_fallback_to_single_admin(tmp_path):
    # No --handle -> falls back to the single is_admin user.
    proc = _run(tmp_path, ["reset-admin-password", "--password", "fresh"])
    assert proc.returncode == 0, proc.stderr
    assert "admin" in proc.stdout
    stored = _query(tmp_path, "SELECT password_hash FROM users WHERE handle='admin'").fetchone()[0]
    assert bcrypt.checkpw(b"fresh", stored.encode("utf-8"))


def test_reset_admin_password_generates(tmp_path):
    proc = _run(tmp_path, ["reset-admin-password", "--generate"])
    assert proc.returncode == 0, proc.stderr
    assert "New password:" in proc.stdout


# --- reset-password --------------------------------------------------------
def test_reset_password_no_target_shows_usage_and_list(tmp_path):
    proc = _run(tmp_path, ["reset-password"])
    assert proc.returncode == 1, proc.stderr
    # Prints the member roster (default seed has admin + alice).
    assert "alice" in proc.stdout
    assert "admin" in proc.stdout
    # And a usage hint.
    assert "reset-password <id|handle>" in proc.stdout


# --- email-password-reset --------------------------------------------------
def test_email_password_reset_no_target_lists(tmp_path):
    proc = _run(tmp_path, ["email-password-reset"])
    assert proc.returncode == 1
    assert "email-password-reset <id|handle>" in proc.stdout
    assert "alice" in proc.stdout


def test_email_password_reset_requires_smtp(tmp_path):
    proc = _run(tmp_path, ["email-password-reset", "alice", "--yes"])
    assert proc.returncode == 1
    assert "SMTP_HOST" in proc.stderr


def test_email_password_reset_no_email_on_file(tmp_path):
    proc = _run(
        tmp_path,
        ["email-password-reset", "alice", "--yes"],
        extra_env={"SMTP_HOST": "mailpit", "SMTP_FROM_ADDRESS": "noreply@example.com"},
    )
    assert proc.returncode == 1
    assert "no email address on file" in proc.stderr


def test_email_password_reset_unreachable_smtp_still_rotates_password(tmp_path):
    seeded = textwrap.dedent(
        """
        from app.db import Base, SessionLocal, engine
        from app.models import User
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        s = SessionLocal()
        s.add(User(handle='alice', password_hash='oldhash', email='alice@example.com'))
        s.commit(); s.close()
        """
    )
    proc = _run(
        tmp_path,
        ["email-password-reset", "alice", "--yes"],
        seed=seeded,
        extra_env={
            "SMTP_HOST": "127.0.0.1",
            "SMTP_PORT": "1",
            "SMTP_FROM_ADDRESS": "noreply@example.com",
            "SMTP_TIMEOUT": "2",
        },
    )
    assert proc.returncode == 1
    assert "failed to send" in proc.stderr
    stored = _query(tmp_path, "SELECT password_hash FROM users WHERE handle='alice'").fetchone()[0]
    assert stored != "oldhash"  # the password was replaced regardless


def test_reset_password_generate(tmp_path):
    proc = _run(tmp_path, ["reset-password", "alice", "--generate", "--yes"])
    assert proc.returncode == 0, proc.stderr
    assert "New password:" in proc.stdout
    stored = _query(tmp_path, "SELECT password_hash FROM users WHERE handle='alice'").fetchone()[0]
    assert stored != "oldhash"


def test_reset_password_explicit(tmp_path):
    proc = _run(tmp_path, ["reset-password", "alice", "--password", "brandnew", "--yes"])
    assert proc.returncode == 0, proc.stderr
    stored = _query(tmp_path, "SELECT password_hash FROM users WHERE handle='alice'").fetchone()[0]
    assert bcrypt.checkpw(b"brandnew", stored.encode("utf-8"))
    assert not bcrypt.checkpw(b"oldhash", stored.encode("utf-8"))


def test_reset_password_missing_user(tmp_path):
    proc = _run(tmp_path, ["reset-password", "ghost", "--password", "x", "--yes"])
    assert proc.returncode == 1
    assert "no user" in proc.stderr


def test_reset_password_json(tmp_path):
    proc = _run(tmp_path, ["reset-password", "alice", "--generate", "--yes", "--json"])
    assert proc.returncode == 0, proc.stderr
    import json

    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["handle"] == "alice"
    assert "email_sent" in data


def test_reset_password_interactive_non_tty(tmp_path):
    # No --password/--yes: the prompts must work when stdin is a pipe (the
    # docker-exec-without-tty case). Feed confirm+password through stdin.
    proc = _run(
        tmp_path,
        ["reset-password", "alice"],
        stdin="newpass1\nnewpass1\ny\n",
    )
    assert proc.returncode == 0, proc.stderr
    stored = _query(tmp_path, "SELECT password_hash FROM users WHERE handle='alice'").fetchone()[0]
    assert bcrypt.checkpw(b"newpass1", stored.encode("utf-8"))


# --- list-members ----------------------------------------------------------
def test_list_members(tmp_path):
    proc = _run(tmp_path, ["list-members"])
    assert proc.returncode == 0, proc.stderr
    assert "alice" in proc.stdout
    assert "ADMIN" in proc.stdout
    # alice posted 2 group messages.
    assert "g=2" in proc.stdout


def test_list_members_json(tmp_path):
    proc = _run(tmp_path, ["list-members", "--json"])
    assert proc.returncode == 0, proc.stderr
    import json

    data = json.loads(proc.stdout)
    by = {u["handle"]: u for u in data}
    assert by["alice"]["group_message_count"] == 2
    assert by["admin"]["is_admin"] is True
    assert by["alice"]["family_name"] == "Alfords"


# --- delete-member ---------------------------------------------------------
def test_delete_member(tmp_path):
    proc = _run(tmp_path, ["delete-member", "alice", "--yes"])
    assert proc.returncode == 0, proc.stderr
    assert _query(tmp_path, "SELECT count(*) FROM users WHERE handle='alice'").fetchone()[0] == 0
    # Their group messages are gone too.
    assert _query(tmp_path, "SELECT count(*) FROM group_messages").fetchone()[0] == 0
    assert _query(tmp_path, "SELECT count(*) FROM users WHERE handle='admin'").fetchone()[0] == 1


def test_delete_member_unknown(tmp_path):
    proc = _run(tmp_path, ["delete-member", "ghost", "--yes"])
    assert proc.returncode == 1
    assert "no user" in proc.stderr


# --- set-admin -------------------------------------------------------------
def test_set_admin_grant(tmp_path):
    proc = _run(tmp_path, ["set-admin", "alice", "--yes"])
    assert proc.returncode == 0, proc.stderr
    assert _query(tmp_path, "SELECT is_admin FROM users WHERE handle='alice'").fetchone()[0] == 1


def test_set_admin_revoke(tmp_path):
    proc = _run(tmp_path, ["set-admin", "alice", "--role", "member", "--yes"])
    assert proc.returncode == 0, proc.stderr
    assert _query(tmp_path, "SELECT is_admin FROM users WHERE handle='alice'").fetchone()[0] == 0


# --- invites ---------------------------------------------------------------
def _seed_with_invite(tmp: Path) -> str:
    return textwrap.dedent(
        """
        from app.db import Base, SessionLocal, engine
        from app.models import User, Family, Invite
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        s = SessionLocal()
        s.add(User(handle='admin', password_hash='oldhash', is_admin=True))
        s.add(Family(name='Alfords'))
        s.add(Invite(code='ABCDE123', max_uses=3, times_used=0, created_by=1, note='hi'))
        s.commit(); s.close()
        """
    )


def test_create_invite(tmp_path):
    proc = _run(tmp_path, ["create-invite", "--max-uses", "3", "--note", "hi"])
    assert proc.returncode == 0, proc.stderr
    import re

    assert re.search(r"Invite code: \w+", proc.stdout)
    assert _query(tmp_path, "SELECT count(*) FROM invites").fetchone()[0] == 1


def test_list_invites_json(tmp_path):
    proc = _run(tmp_path, ["list-invites", "--json"], seed=_seed_with_invite(tmp_path))
    assert proc.returncode == 0, proc.stderr
    import json

    rows = json.loads(proc.stdout)
    assert rows[0]["code"] == "ABCDE123"
    assert rows[0]["is_active"] is True
    assert rows[0]["family_name"] is None  # invite had no family
    assert _query(tmp_path, "SELECT max_uses FROM invites").fetchone()[0] == 3


def test_revoke_invite(tmp_path):
    proc = _run(tmp_path, ["revoke-invite", "1", "--yes"], seed=_seed_with_invite(tmp_path))
    assert proc.returncode == 0, proc.stderr
    # Revoking an unused invite zeroes max_uses (marks it inactive).
    assert _query(tmp_path, "SELECT max_uses FROM invites").fetchone()[0] == 0


def test_revoke_invite_bad_id(tmp_path):
    proc = _run(tmp_path, ["revoke-invite", "999", "--yes"], seed=_seed_with_invite(tmp_path))
    assert proc.returncode == 1
    assert "no invite" in proc.stderr


def test_create_invite_family_scoped(tmp_path):
    proc = _run(tmp_path, ["create-invite", "--family", "Alfords", "--max-uses", "1"])
    assert proc.returncode == 0, proc.stderr
    assert _query(
        tmp_path, "SELECT family_id FROM invites"
    ).fetchone()[0] is not None


# --- families --------------------------------------------------------------
def test_list_families(tmp_path):
    proc = _run(tmp_path, ["list-families"])
    assert proc.returncode == 0, proc.stderr
    assert "Alfords" in proc.stdout
    assert "members=1" in proc.stdout


def test_create_family(tmp_path):
    proc = _run(tmp_path, ["create-family", "Bobs", "--description", "bob's folks"])
    assert proc.returncode == 0, proc.stderr
    assert _query(tmp_path, "SELECT count(*) FROM families WHERE name='Bobs'").fetchone()[0] == 1


def test_create_family_duplicate(tmp_path):
    proc = _run(tmp_path, ["create-family", "Alfords"])
    assert proc.returncode == 1
    assert "already exists" in proc.stderr


def test_assign_member(tmp_path):
    # alice is already in Alfords; move her out with 0.
    proc = _run(tmp_path, ["assign-member", "alice", "0"])
    assert proc.returncode == 0, proc.stderr
    assert _query(tmp_path, "SELECT family_id FROM users WHERE handle='alice'").fetchone()[0] is None


def _seed_with_bobs(tmp: Path) -> str:
    return textwrap.dedent(
        """
        from app.db import Base, SessionLocal, engine
        from app.models import User, Family
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        s = SessionLocal()
        s.add(User(handle='admin', password_hash='oldhash', is_admin=True))
        s.add(User(handle='alice', password_hash='oldhash'))
        s.add(Family(name='Bobs'))
        s.commit(); s.close()
        """
    )


def test_assign_member_to_family(tmp_path):
    proc = _run(tmp_path, ["assign-member", "alice", "Bobs"], seed=_seed_with_bobs(tmp_path))
    assert proc.returncode == 0, proc.stderr
    fid = _query(tmp_path, "SELECT id FROM families WHERE name='Bobs'").fetchone()[0]
    assert _query(tmp_path, "SELECT family_id FROM users WHERE handle='alice'").fetchone()[0] == fid


def test_assign_member_bad_family(tmp_path):
    proc = _run(tmp_path, ["assign-member", "alice", "Nowhere"])
    assert proc.returncode == 1
    assert "no family" in proc.stderr


# --- backup-db -------------------------------------------------------------
def _backups(tmp: Path) -> list[Path]:
    return sorted(p for p in tmp.glob("chat-*.db") if p.name != "chat.db")


def test_backup_db_creates_file(tmp_path):
    proc = _run(tmp_path, ["backup-db"])
    assert proc.returncode == 0, proc.stderr
    backups = _backups(tmp_path)
    assert len(backups) == 1
    assert backups[0].name.startswith("chat-")
    assert backups[0].name.endswith(".db")
    # The backup is a valid SQLite file with the seeded rows.
    assert _query(tmp_path, "SELECT COUNT(*) FROM users").fetchone()[0] == 2
    import sqlite3

    con = sqlite3.connect(backups[0])
    try:
        n = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        con.close()
    assert n == 2


def test_backup_db_prunes_old(tmp_path):
    # Make a backup, then backdate its mtime past 30 days; the next backup run
    # should prune it.
    proc = _run(tmp_path, ["backup-db"])
    assert proc.returncode == 0, proc.stderr
    old = _backups(tmp_path)[0]
    import os, time

    os.utime(old, (time.time() - 40 * 86400, time.time() - 40 * 86400))
    proc = _run(tmp_path, ["backup-db"])
    assert proc.returncode == 0, proc.stderr
    assert old.name not in {p.name for p in _backups(tmp_path)}
    assert "Pruned" in proc.stdout


def test_backup_db_no_prune_keeps_old(tmp_path):
    proc = _run(tmp_path, ["backup-db"])
    assert proc.returncode == 0, proc.stderr
    old = _backups(tmp_path)[0]
    import os, time

    os.utime(old, (time.time() - 40 * 86400, time.time() - 40 * 86400))
    proc = _run(tmp_path, ["backup-db", "--no-prune"])
    assert proc.returncode == 0, proc.stderr
    # Old backup is kept (no prune), plus the new one.
    assert old.name in {p.name for p in _backups(tmp_path)}


# --- test-email ------------------------------------------------------------
def test_test_email_missing_smtp_exits_1_and_lists_vars(tmp_path):
    # No SMTP_* env vars at all -> email_enabled() is False -> exit 1 with the
    # required variable names on stderr.
    proc = _run(tmp_path, ["test-email", "someone@example.com"])
    assert proc.returncode == 1
    assert "not configured" in proc.stderr
    assert "SMTP_HOST" in proc.stderr
    assert "SMTP_FROM_ADDRESS" in proc.stderr


def test_test_email_invalid_address(tmp_path):
    # SMTP configured but the address is malformed -> exit 1 before sending.
    proc = _run(
        tmp_path,
        ["test-email", "not-an-address"],
        extra_env={"SMTP_HOST": "localhost", "SMTP_FROM_ADDRESS": "noreply@example.com", "SMTP_PORT": "1025"},
    )
    assert proc.returncode == 1
    assert "invalid email address" in proc.stderr


def test_test_email_reaches_send_path_when_configured(tmp_path):
    # SMTP configured but the host is unreachable (nothing listening on
    # 127.0.0.1:1) -> the command gets past the "not configured" gate and into
    # the actual send, which fails -> exit 1 with a "failed to send" message
    # (NOT the "not configured" one).
    proc = _run(
        tmp_path,
        ["test-email", "someone@example.com"],
        extra_env={"SMTP_HOST": "127.0.0.1", "SMTP_PORT": "1", "SMTP_FROM_ADDRESS": "noreply@example.com", "SMTP_TIMEOUT": "2"},
    )
    assert proc.returncode == 1
    assert "failed to send" in proc.stderr.lower()
    assert "not configured" not in proc.stderr


# --- test-push -------------------------------------------------------------
def _push_keys():
    """Generate a valid VAPID/subscription key triple (base64url strings):
    a P-256 private key scalar (VAPID signing) + the matching uncompressed
    public point (p256dh) + a 16-byte auth secret, so pywebpush can actually
    encrypt and sign."""
    import base64
    import os as _os

    from cryptography.hazmat.primitives.asymmetric import ec

    def b64u(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    priv = ec.generate_private_key(ec.SECP256R1())
    priv_scalar = priv.private_numbers().private_value.to_bytes(32, "big")
    nums = priv.public_key().public_numbers()
    # Uncompressed SEC1 point: 0x04 || X || Y (65 bytes) — the exact format
    # push services / pywebpush expect for p256dh.
    pub_point = b"\x04" + nums.x.to_bytes(32, "big") + nums.y.to_bytes(32, "big")
    vapid_env = {
        "VAPID_PRIVATE_KEY": b64u(priv_scalar),
        "VAPID_PUBLIC_KEY": b64u(pub_point[1:]),  # raw (no 0x04 prefix) — CLI never sends it
        "VAPID_EMAIL": "mailto:push@example.com",
    }
    return vapid_env, b64u(pub_point), b64u(_os.urandom(16))


class _FakePushService:
    """A minimal stand-in for a push service: accepts POSTs and replies with
    a canned status code."""

    def __init__(self, status=201):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.status = status
        self.received = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                outer.received += 1
                self.send_response(outer.status)
                self.end_headers()

            def log_message(self, *args):  # silence test noise
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def endpoint(self) -> str:
        # Unique path per subscription (endpoint is the unique key in the DB).
        port = self.server.server_address[1]
        import os as _os

        return f"http://127.0.0.1:{port}/push/{_os.urandom(6).hex()}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def _push_seed(alice_endpoint: str, p256dh: str, auth: str) -> str:
    return textwrap.dedent(
        f"""
        from app.db import Base, SessionLocal, engine
        from app.models import User, PushSubscription
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        s = SessionLocal()
        admin = User(handle='admin', password_hash='oldhash', is_admin=True)
        alice = User(handle='alice', password_hash='oldhash', is_admin=False)
        s.add_all([admin, alice]); s.flush()
        s.add(PushSubscription(user_id=alice.id, endpoint={alice_endpoint!r},
                               p256dh={p256dh!r}, auth={auth!r}))
        s.commit(); s.close()
        """
    )


def test_test_push_missing_vapid_exits_1_and_lists_vars(tmp_path):
    proc = _run(tmp_path, ["test-push", "alice"])
    assert proc.returncode == 1
    assert "not configured" in proc.stderr
    for var in ("VAPID_PRIVATE_KEY", "VAPID_PUBLIC_KEY", "VAPID_EMAIL"):
        assert var in proc.stderr


def test_test_push_unknown_user(tmp_path):
    vapid_env, _, _ = _push_keys()
    proc = _run(tmp_path, ["test-push", "ghost"], extra_env=vapid_env)
    assert proc.returncode == 1
    assert "no user" in proc.stderr


def test_test_push_no_subscriptions(tmp_path):
    vapid_env, _, _ = _push_keys()
    # Default seed (admin + alice) has no push subscriptions.
    proc = _run(tmp_path, ["test-push", "alice"], extra_env=vapid_env)
    assert proc.returncode == 1
    assert "No push subscriptions on record" in proc.stderr


def test_test_push_unreachable_endpoint_reports_fail(tmp_path):
    vapid_env, p256dh, auth = _push_keys()
    # Nothing listens on port 9 -> connection errors -> retried, then failed.
    seed = _push_seed("http://127.0.0.1:9/push/deadbeef", p256dh, auth)
    proc = _run(tmp_path, ["test-push", "alice"], seed=seed, extra_env=vapid_env)
    assert proc.returncode == 1
    assert "0/1 device(s)" in proc.stdout
    assert "[FAIL]" in proc.stdout


def test_test_push_success_all_delivered(tmp_path):
    vapid_env, p256dh, auth = _push_keys()
    service = _FakePushService(status=201)
    try:
        seed = _push_seed(service.endpoint(), p256dh, auth)
        proc = _run(tmp_path, ["test-push", "alice"], seed=seed, extra_env=vapid_env)
    finally:
        service.stop()
    assert proc.returncode == 0, proc.stderr
    assert "1/1 device(s)" in proc.stdout
    assert "[OK  ]" in proc.stdout
    assert service.received == 1


def test_test_push_dead_endpoint_is_pruned(tmp_path):
    vapid_env, p256dh, auth = _push_keys()
    # 410 Gone from the push service -> _send prunes the subscription row.
    service = _FakePushService(status=410)
    try:
        seed = _push_seed(service.endpoint(), p256dh, auth)
        proc = _run(tmp_path, ["test-push", "alice"], seed=seed, extra_env=vapid_env)
    finally:
        service.stop()
    assert proc.returncode == 1
    assert "pruned" in proc.stdout
    assert _query(tmp_path, "SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] == 0
