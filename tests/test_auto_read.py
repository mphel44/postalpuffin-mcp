import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from test_local import Fake

from postalpuffin import accounts, routing


class AutoReadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile = dict(
            nom="demo",
            adresse="test@example.invalid",
            serveur="imap.example.invalid",
            port=993,
            coffre=True,
        )
        self.fake = Fake()
        self.fake.login = Mock()
        imap = MagicMock()
        imap.return_value.__enter__.return_value = self.fake
        self.vault = Mock()
        self.vault.get_password.return_value = "fixture"
        for ctx in (
            patch.dict(os.environ, POSTALPUFFIN_AUTO_READ="demo,second"),
            patch.object(accounts, "base", Path(tmp.name)),
            patch.object(accounts, "profiles", return_value={"demo": self.profile}),
            patch.object(accounts, "vault", return_value=self.vault),
            patch.object(accounts.imaplib, "IMAP4_SSL", imap),
            patch.object(accounts.tk, "Tk", side_effect=AssertionError("unexpected UI")),
        ):
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_silent_reads(self):
        self.assertIn("INBOX", accounts.execute("dossiers", "demo")["dossiers"])
        ticket = accounts.execute("rechercher", "demo")["liste"]
        self.assertEqual(accounts.execute("lire", "demo", liste=ticket, uid=1)["extrait"], "Texte")
        self.assertEqual(accounts.execute("historique", "demo"), [])

    def test_missing_secret(self):
        self.vault.get_password.return_value = None
        with self.assertRaisesRegex(RuntimeError, "Secret absent"):
            accounts.execute("dossiers", "demo")
        self.profile["coffre"] = False
        with self.assertRaisesRegex(RuntimeError, "sans secret"):
            accounts.execute("rechercher", "demo")
        self.fake.login.assert_not_called()

    def test_no_write_or_other_profiles(self):
        for action in ("corbeille", "deplacer", "annuler", "autre"):
            self.assertFalse(accounts.background_read(action, "demo"))
        self.assertFalse(accounts.background_read("lire", "third"))
        with patch.dict(os.environ, POSTALPUFFIN_AUTO_READ=""):
            self.assertFalse(accounts.background_read("lire", "demo"))

    def test_locked_vault(self):
        self.vault.get_password.side_effect = OSError()
        with self.assertRaisesRegex(RuntimeError, "inaccessible"):
            accounts.execute("dossiers", "demo")
        self.fake.login.assert_not_called()

    def allow(self, name="À supprimer", limit=20):
        self.fake.data[name] = {}
        routing.save_policy(accounts.base, accounts.fingerprint(self.profile), [name], limit, name)
        ctx = patch.dict(os.environ, POSTALPUFFIN_AUTO_MOVE="demo")
        ctx.start()
        self.addCleanup(ctx.stop)
        return accounts.execute("rechercher", "demo")["liste"]

    def move(self, ticket, name="À supprimer", ids=None):
        return accounts.execute(
            "classer", "demo", liste=ticket, uids=ids or [1], destination=name, motif="Newsletters"
        )

    def test_allowed_exact(self):
        ticket = self.allow()
        info = accounts.execute("dossiers", "demo")["classement"]
        self.assertEqual(info["revision"], "À supprimer")
        with self.assertRaises(RuntimeError):
            self.move(ticket, "à supprimer")
        self.assertEqual(self.move(ticket)["etat"], "vérifié")
        self.assertEqual(accounts.execute("historique", "demo")[0]["motif"], "Newsletters")
        self.assertEqual(set(self.fake.data["À supprimer"]), {11})
        self.assertFalse(self.fake.data["Bin"])

    def test_no_creation_or_fallback(self):
        ticket = self.allow("To delete")
        del self.fake.data["To delete"]
        with self.assertRaises(RuntimeError):
            self.move(ticket, "To delete")
        self.assertNotIn("To delete", self.fake.data)
        self.assertEqual(len(self.fake.data["INBOX"]), 2)

    def test_budget(self):
        ticket = self.allow("To delete", 1)
        with self.assertRaises(RuntimeError):
            self.move(ticket, "To delete", [1, 2])
        self.assertEqual(self.move(ticket, "To delete")["etat"], "vérifié")
        with self.assertRaises(RuntimeError):
            self.move(ticket, "To delete", [2])
        self.assertEqual(set(self.fake.data["INBOX"]), {2})

    def test_bound_and_disabled(self):
        ticket = self.allow()
        with patch.dict(os.environ, POSTALPUFFIN_AUTO_MOVE="another"):
            with self.assertRaises(RuntimeError):
                self.move(ticket)
        self.profile["adresse"] = "other@example.invalid"
        self.assertEqual(accounts.execute("dossiers", "demo")["classement"]["destinations"], [])
        with self.assertRaises(RuntimeError):
            self.move(ticket)

    def test_no_trash_even_if_renamed(self):
        ticket = self.allow("To delete")
        self.fake.list = lambda: ("OK", [b'() "/" "INBOX"', b'(\\Trash) "/" "To delete"'])
        self.assertEqual(accounts.execute("dossiers", "demo")["classement"]["destinations"], [])
        with self.assertRaises(RuntimeError):
            self.move(ticket, "To delete")
        self.assertFalse(self.fake.data["To delete"])

    def test_reject_special_and_non_inbox(self):
        ticket = self.allow("To delete")
        for name in ("Trash", "INBOX.Trash", "Junk", "Sent", "Bulk", "Spam", "Corbeille"):
            self.assertFalse(routing.eligible(name))
        self.fake.data["Archives"][7] = self.fake.data["INBOX"][1]
        ticket = accounts.execute("rechercher", "demo", dossier="Archives")["liste"]
        with self.assertRaises(RuntimeError):
            self.move(ticket, "To delete", [7])
        self.assertFalse(self.fake.data["To delete"])

    def test_revocation(self):
        ticket = self.allow()
        routing.save_policy(accounts.base, accounts.fingerprint(self.profile), [], 20)
        with self.assertRaises(RuntimeError):
            self.move(ticket)

    def test_no_method_changes_trash_prompt(self):
        self.allow()
        for name in ("corbeille", "annuler", "deplacer"):
            with self.assertRaisesRegex(AssertionError, "unexpected UI"):
                accounts.execute(name, "demo")
