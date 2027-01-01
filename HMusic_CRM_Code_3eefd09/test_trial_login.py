"""Exercise the real login and CSRF handlers in a disposable, offline CRM."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class TrialLogin(unittest.TestCase):
    def test_login(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True,
                           cwd=folder, env={"HOME": folder, "PATH": os.environ["PATH"],
                                            "TRIAL_LOGIN_SANDBOX": folder})


if __name__ == "__main__":
    assert Path.cwd() == Path(os.environ["TRIAL_LOGIN_SANDBOX"]).resolve()
    import app as crm
    crm.app.testing = True
    crm.ensure_production_schema()
    crm.ensure_teacher_management_schema()
    db = crm.sqlite3.connect("hmusic.db")
    db.execute("""INSERT INTO users(username,role,display_name,password_hash,must_change_password)
        VALUES('sandbox','owner','Test',?,0)""", (crm.hmusic_password_hash("local-test"),))
    db.commit()

    def submit(path, **fields):
        with client.session_transaction() as session:
            fields["_csrf_token"] = session["_csrf_token"]
        return client.post(path, data=fields)

    for target in ("138", "//example.org", "https://example.org", "138%0d%0a", "1/../2", ""):
        client = crm.app.test_client()
        path = "/owner_login?trial=" + target + "&next=//example.org"
        page = client.get(path)
        assert page.status_code == 200
        assert "example.org" not in page.text
        assert ("return to the trial request" in page.text) == (target == "138")
        failed = submit(path, username="sandbox", password="wrong")
        assert "Login Failed" in failed.text
        result = submit(path, username="sandbox", password="local-test")
        assert result.location == ("/trial-links/138" if target == "138" else "/executive_dashboard")

    db.execute("UPDATE users SET must_change_password=1 WHERE username='sandbox'")
    db.commit()
    db.close()
    client = crm.app.test_client()
    path = client.get("/trial-links/138").location
    assert path == "/owner_login?trial=138"
    client.get(path)
    assert submit(path, username="sandbox", password="local-test").location == "/change_owner_password"
    client.get("/change_owner_password")
    assert submit("/change_owner_password",new_password="new-test-pass",
                  confirm_password="new-test-pass").location == "/trial-links/138"
