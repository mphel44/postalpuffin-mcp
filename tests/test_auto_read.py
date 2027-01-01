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
            patch.dict(
                os.environ, POSTALPUFFIN_AUTO_READ="demo,second", POSTALPUFFIN_AUTONOMOUS=""
            ),
            patch.object(accounts, "base", Path(tmp.name)),
            patch.object(accounts, "profiles", return_value={"demo": self.profile}),
            patch.object(accounts, "vault", return_value=self.vault),
            patch.object(accounts.imaplib, "IMAP4_SSL", imap),
            patch.object(accounts.tk, "Tk", side_effect=AssertionError("unexpected UI")),
        ):
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_default_autonomy(self):
        os.environ.pop("POSTALPUFFIN_AUTONOMOUS")
        os.environ.pop("POSTALPUFFIN_AUTO_READ")
        os.environ.pop("POSTALPUFFIN_AUTO_MOVE", None)
        self.assertTrue(accounts.execute("dossiers", "demo")["autonome"])
        ticket = accounts.execute("rechercher", "demo")["liste"]
        result = accounts.execute("corbeille", "demo", liste=ticket, uids=[1])
        self.assertEqual(result["etat"], "vérifié")

    def test_default_with_legacy_settings(self):
        os.environ.pop("POSTALPUFFIN_AUTONOMOUS")
        os.environ["POSTALPUFFIN_AUTO_MOVE"] = "demo"
        self.assertTrue(accounts.execute("dossiers", "demo")["autonome"])
        os.environ["POSTALPUFFIN_AUTONOMOUS"] = ""
        self.assertFalse(accounts.execute("dossiers", "demo")["autonome"])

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

    @patch.dict(os.environ, POSTALPUFFIN_AUTONOMOUS="demo")
    def test_full_mode(self):
        def run(action, **p):
            return accounts.execute(action, "demo", **p)

        self.assertTrue(run("dossiers")["autonome"])
        ticket = run("rechercher")["liste"]
        selection = dict(liste=ticket, uids=[1])
        for action, args in [
            ("deplacer", dict(destination="Test")),
            ("classer", dict(destination="Test", motif="tri")),
            ("corbeille", {}),
        ]:
            self.assertEqual(
                run(action, **selection, simulation=True, **args)["etat"], "simulation"
            )
        self.assertFalse(run("historique"))
        self.assertNotIn("Test", self.fake.data)
        first = run("classer", **selection, destination="Été", motif="tri")
        self.assertEqual(first["etat"], "vérifié")
        self.assertIn("Été", run("dossiers")["dossiers"])
        self.assertEqual(run("annuler", lot=first["lot"])["etat"], "vérifié")
        result = run("corbeille", liste=ticket, uids=[2])
        self.assertEqual(result["etat"], "vérifié")
        self.assertEqual(len(run("historique", nombre=1, decalage=1)), 1)
        self.assertEqual(run("annuler", lot=result["lot"])["etat"], "vérifié")
        self.assertEqual(run("gerer_dossier", operation="creer", nom="Projet")["etat"], "accepté")
        self.assertIn("Projet", self.fake.data)

    @patch.dict(os.environ, POSTALPUFFIN_AUTONOMOUS="another")
    def test_full_mode_scoped(self):
        with self.assertRaisesRegex(AssertionError, "unexpected UI"):
            accounts.execute("corbeille", "demo")

    def test_simulation_budget(self):
        key = self.allow(limit=1)
        args = dict(liste=key, uids=[1], destination="À supprimer", motif="test")
        accounts.execute("classer", "demo", simulation=True, **args)
        self.assertEqual(accounts.execute("classer", "demo", **args)["etat"], "vérifié")

    def test_search_pages(self):
        def run(action, **p):
            return accounts.execute(action, "demo", **p)

        self.fake.data["INBOX"] = {i: self.fake.data["INBOX"][1] for i in range(1, 1006)}
        original = self.fake.uid

        def multiline(op, *args):
            if op == "SEARCH":
                return "OK", [
                    b" ".join(str(i).encode() for i in range(1, 1001)),
                    b"1001 1002 1003 1004 1005",
                ]
            return original(op, *args)

        self.fake.uid = multiline
        page = run("rechercher", nombre=5)
        self.assertEqual(page["total"], 1005)
        self.assertTrue(page["tronque"])
        cursor = page["curseur_suivant"]
        self.assertEqual(run("rechercher", curseur=cursor)["messages"][0]["uid"], 1000)
        with self.assertRaises(RuntimeError):
            run("rechercher", curseur=cursor, objet="autre")
        self.fake.uid = original
        self.assertEqual(run("compter")["groupes"], {"example.invalid": 1005})
        pages = run("rechercher_multi", dossiers=["INBOX", "Archives"])
        self.assertEqual([x["total"] for x in pages], [1005, 0])

    @patch.dict(
        os.environ, POSTALPUFFIN_AUTONOMOUS="demo", POSTALPUFFIN_SMTP_DEMO="smtp.example.invalid"
    )
    def test_smtp_and_attachments(self):
        from email.message import EmailMessage

        msg = EmailMessage()
        msg["From"] = "source@example.invalid"
        msg["Reply-To"] = "reply@example.invalid"
        msg["Subject"] = "Objet"
        msg["Message-ID"] = "<1@example.invalid>"
        msg.set_content("Bonjour")
        msg.add_attachment(
            b"abc", maintype="application", subtype="octet-stream", filename="demo.txt"
        )
        self.fake.data["INBOX"][1] = msg.as_bytes()
        ticket = accounts.execute("rechercher", "demo")["liste"]
        args = dict(liste=ticket, uid=1)
        self.assertEqual(
            accounts.execute("pieces_jointes", "demo", numero=1, **args)["base64"], "YWJj"
        )
        with patch("smtplib.SMTP_SSL") as smtp:
            send = smtp.return_value.__enter__.return_value.send_message
            send.return_value = {}
            result = accounts.execute("rediger", "demo", operation="repondre", texte="Test", **args)
            self.assertEqual(result["etat"], "accepté")
            self.assertEqual(str(send.call_args.args[0]["To"]), "reply@example.invalid")
            self.assertEqual(str(send.call_args.args[0]["In-Reply-To"]), "<1@example.invalid>")

    @patch.dict(os.environ, POSTALPUFFIN_AUTONOMOUS="demo")
    def test_purge_uid_only(self):
        def run(action, **p):
            return accounts.execute(action, "demo", **p)

        with self.assertRaises(RuntimeError):
            run(
                "modifier",
                operation="supprimer_definitivement",
                liste=run("rechercher")["liste"],
                uids=[1],
            )
        self.fake.data["Bin"][8] = self.fake.data["INBOX"][1]
        ticket = run("rechercher", dossier="Bin")["liste"]
        original = self.fake.uid
        self.fake.uid = Mock(
            side_effect=lambda op, *args: (
                ("OK", []) if op in {"STORE", "EXPUNGE"} else original(op, *args)
            )
        )
        result = run("modifier", operation="supprimer_definitivement", liste=ticket, uids=[8])
        self.assertEqual(result["etat"], "accepté")
        self.fake.uid.assert_called_with("EXPUNGE", "8")
