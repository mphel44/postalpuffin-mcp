"""Tests avec API Google simulée et retour OAuth local, sans compte utilisateur."""

import base64
import json
import sqlite3
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2

from postalpuffin import google_local as google
from postalpuffin.accounts import fingerprint
from postalpuffin.gmail_api import Gmail


class Tests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.flags = {"abc": ["INBOX", "UNREAD"], "def": ["INBOX", "L1"]}
        self.labels = [
            dict(name="INBOX", id="INBOX", type="system"),
            dict(name="TRASH", id="TRASH", type="system"),
            dict(name="Achats", id="L1", type="user"),
        ]
        self.posts = []
        self.client = httpx.Client(
            base_url=google.BASE, transport=httpx.MockTransport(self.handler)
        )
        self.addCleanup(self.client.close)
        self.m = Gmail(self.client, {}, "premier", self.db, lambda *a: True, lambda *a: True)

    def handler(self, r):
        path = r.url.path.split("/me/")[1]

        def ok(data):
            return httpx.Response(200, json=data)

        if r.method == "POST":
            self.posts.append(path)
            body = json.loads(r.content)
            if path == "labels":
                label = dict(name=body["name"], id="L2", type="user")
                self.labels.append(label)
                return ok(label)
            _, mid, op = path.split("/")
            flags = set(self.flags[mid])
            if op == "trash":
                flags.discard("INBOX")
                flags.add("TRASH")
            elif op == "untrash":
                flags.remove("TRASH")
            else:
                self.assertEqual(op, "modify")
                flags.update(body["addLabelIds"])
                flags.difference_update(body["removeLabelIds"])
            self.flags[mid] = sorted(flags)
            return ok({})
        if path == "labels":
            return ok({"labels": self.labels})
        if path == "messages":
            self.query = r.url.params
            return ok(
                {
                    "messages": [
                        {"id": i} for i, f in self.flags.items() if self.query["labelIds"] in f
                    ]
                }
            )
        if path == "profile":
            return ok({"emailAddress": "test@example.invalid"})
        mid = path.split("/")[1]
        if r.url.params["format"] == "raw":
            return ok({"raw": base64.urlsafe_b64encode(b"Subject: Test\r\n\r\nBonjour").decode()})
        return ok(
            dict(
                id=mid,
                sizeEstimate=100,
                labelIds=self.flags[mid],
                payload={"headers": [{"name": "From", "value": "test@example.invalid"}]},
            )
        )

    def listing(self):
        return self.m.run("rechercher", depuis="2026-03-01", expediteur="test@example.invalid")[
            "liste"
        ]

    def test_read_denied_before_raw(self):
        key = self.listing()
        self.m.approve_read = Mock(return_value=False)
        with patch.object(self.m, "request", wraps=self.m.request) as req:
            result = self.m.run("lire", liste=key, uid=1)
            self.assertNotIn("extrait", result)
            self.assertFalse(any("raw" in str(c) for c in req.call_args_list))
        self.assertEqual(self.m.approve_read.call_args.args[2]["From"], "test@example.invalid")

    def test_revoke(self):
        v = Mock()
        v.get_password.return_value = json.dumps({"refresh": "demo"})
        with patch.object(google.httpx, "post", return_value=Mock(status_code=200)) as send:
            google.revoke_refresh(v, "profile")
            self.assertEqual(send.call_args.kwargs["data"], {"token": "demo"})
            self.assertEqual(send.call_args.args[0], "https://oauth2.googleapis.com/revoke")
            send.return_value.status_code = 400
            with self.assertRaises(RuntimeError):
                google.revoke_refresh(v, "profile")
            v.delete_password.assert_not_called()

    def test_autonomous_gmail(self):
        from postalpuffin.routing import validate

        self.m.rule_loader = lambda: validate(["Achats", "To delete"], 20, "Achats")
        self.m.confirm = Mock(return_value=False)
        key = self.listing()
        for dest in ("TRASH", "To delete", "Spam"):
            with self.assertRaises(RuntimeError):
                self.m.run("classer", liste=key, uids=[1], destination=dest, motif="Test")
        self.assertFalse(self.posts)
        result = self.m.run("classer", liste=key, uids=[1], destination="Achats", motif="Test")
        self.assertEqual(result["etat"], "vérifié")
        self.m.confirm.assert_not_called()
        self.assertEqual(
            self.m.run("annuler", lot=result["lot"])["etat"], "annulé sans modification"
        )
        self.m.confirm.assert_called_once()

    def test_read(self):
        key = self.listing()
        self.assertIn("from:test@example.invalid", self.query["q"])
        self.assertEqual(self.m.run("lire", liste=key, uid=1)["extrait"], "Bonjour")
        self.assertFalse(self.posts)

    def test_restore(self):
        before = dict(self.flags)
        lot = self.m.run("corbeille", liste=self.listing(), uids=[1, 2])
        self.assertEqual(lot["etat"], "vérifié")
        self.assertEqual(self.m.run("annuler", lot=lot["lot"])["etat"], "vérifié")
        self.assertEqual(before, self.flags)
        self.assertNotIn("changements", self.m.history()[0])

    def test_labels(self):
        before = dict(self.flags)
        for dest in ["Achats", "Factures"]:
            r = self.m.run("deplacer", liste=self.listing(), uids=[1, 2], destination=dest)
            self.assertEqual(r["etat"], "vérifié")
            self.assertEqual(self.m.run("annuler", lot=r["lot"])["etat"], "vérifié")
            self.assertEqual(before, self.flags)

    def test_deny(self):
        key = self.listing()
        self.m.confirm = lambda *a: False
        self.m.run("deplacer", liste=key, uids=[1], destination="Nouveau")
        with self.assertRaises(RuntimeError):
            self.m.run("deplacer", liste=key, uids=[1], destination="TRASH")
        self.flags["abc"].append("STARRED")
        with self.assertRaises(RuntimeError):
            self.m.run("corbeille", liste=key, uids=[1])
        self.assertFalse(self.posts)

    def test_account(self):
        key = self.listing()
        a = dict(type="gmail", adresse="test@example.invalid", nom="gmail")
        b = dict(a, nom="gmail2")
        self.assertNotEqual(fingerprint(a), fingerprint(b))
        with self.assertRaises(RuntimeError):
            Gmail(self.client, b, fingerprint(b), self.db, None).run("lire", liste=key, uid=1)

    def test_refresh(self):
        vault = Mock()
        vault.get_password.return_value = json.dumps(dict(secret="demo", refresh="ref"))

        def handle(r):
            self.assertEqual(str(r.url), google.TOKEN)
            params = parse_qs(r.content.decode())
            self.assertEqual(params["refresh_token"], ["ref"])
            self.assertEqual(params["client_secret"], ["demo"])
            return httpx2.Response(
                200,
                json=dict(
                    access_token="access", refresh_token="new", token_type="Bearer", expires_in=3600
                ),
            )

        original = google.oauth
        with patch.object(
            google,
            "oauth",
            side_effect=lambda *a, **k: original(*a, transport=httpx2.MockTransport(handle), **k),
        ):
            with google.connect({"client_id": "demo"}, "example", vault) as result:
                self.assertEqual(result.headers["Authorization"], "Bearer access")
        self.assertEqual(json.loads(vault.set_password.call_args.args[2])["refresh"], "new")

    def test_login(self):
        seen = []

        def browser(url):
            q = parse_qs(urlsplit(url).query)
            self.assertEqual(q["scope"], [google.SCOPE])
            self.assertEqual(q["code_challenge_method"], ["S256"])

            def callback():
                with httpx.Client(trust_env=False) as c:
                    for state in ["invalid", q["state"][0]]:
                        seen.append(
                            c.get(
                                q["redirect_uri"][0], params={"state": state, "code": "test"}
                            ).status_code
                        )

            self.thread = threading.Thread(target=callback)
            self.thread.start()
            return True

        def handle(r):
            q = parse_qs(r.content.decode())
            self.assertIn("code_verifier", q)
            self.assertIn("redirect_uri", q)
            self.assertEqual(q["code"], ["test"])
            return httpx2.Response(
                200,
                json=dict(
                    access_token="access",
                    refresh_token="refresh",
                    token_type="Bearer",
                    expires_in=3600,
                ),
            )

        original = google.oauth
        with (
            patch.object(google.webbrowser, "open", browser),
            patch.object(
                google,
                "oauth",
                side_effect=lambda *a, **k: original(
                    *a, transport=httpx2.MockTransport(handle), **k
                ),
            ),
        ):
            self.assertEqual(google.authorize("demo", "secret")["refresh_token"], "refresh")
        self.thread.join()
        self.assertEqual(seen, [400, 200])

    def test_gmail_actions(self):
        self.m.approve_operation = lambda summary: True

        def change(op, folder="INBOX", **kwargs):
            key = self.m.run("rechercher", dossier=folder)["liste"]
            result = self.m.dispatch("modifier", dict(liste=key, uids=[1], operation=op, **kwargs))
            self.assertEqual(result["etat"], "accepté")

        change("lu")
        change("favori")
        change("ajouter_libelle", destination="Achats")
        self.assertEqual(self.flags["abc"], ["INBOX", "L1", "STARRED"])
        change("archiver")
        self.assertEqual(self.flags["abc"], ["L1", "STARRED"])
        self.flags["abc"] = ["TRASH"]
        change("restaurer", "TRASH")
        self.assertEqual(self.flags["abc"], ["INBOX"])

    def test_archive_and_restore(self):
        self.flags["abc"] = ["UNREAD"]
        original = self.m.request

        def request(path, params=None, body=None):
            if path == "messages":
                self.assertNotIn("labelIds", params)
                self.assertIn("-in:inbox", params["q"])
                return {"messages": [{"id": "abc"}]}
            return original(path, params, body)

        self.m.approve_operation = lambda summary: True
        with patch.object(self.m, "request", side_effect=request):
            page = self.m.run("rechercher", dossier="@archives")
            self.assertEqual(self.m.run("lire", liste=page["liste"], uid=1)["extrait"], "Bonjour")
            self.m.dispatch("modifier", dict(liste=page["liste"], uids=[1], operation="restaurer"))
        self.assertIn("INBOX", self.flags["abc"])

    def test_gmail_cursor(self):
        request = self.m.request

        def pages(path, params=None):
            if path == "messages":
                if params.get("pageToken") == "next":
                    return {"messages": [{"id": "def"}]}
                return {"messages": [{"id": "abc"}], "nextPageToken": "next"}
            return request(path, params)

        with patch.object(self.m, "request", side_effect=pages):
            first = self.m.run("rechercher", nombre=1)
            second = self.m.run("rechercher", nombre=1, curseur=first["curseur_suivant"])
            self.assertFalse(second["tronque"])
            self.assertEqual(self.m.load(second["liste"], "liste")["ids"]["1"]["mid"], "def")

    def test_gmail_compose(self):
        self.m.profile = {"adresse": "test@example.invalid"}
        self.m.approve_operation = Mock(return_value=True)
        with patch.object(self.m, "request", return_value={"id": "created"}) as request:
            for op, path in [("envoyer", "messages/send"), ("brouillon", "drafts")]:
                result = self.m.dispatch(
                    "rediger",
                    dict(operation=op, texte="Essai", destinataires=["abc@example.invalid"]),
                )
                self.assertEqual(result["id"], "created")
                self.assertEqual(request.call_args.args[0], path)
            self.m.approve_operation.return_value = False
            self.assertEqual(
                self.m.dispatch("rediger", dict(operation="brouillon", texte="Test"))["etat"],
                "annulé",
            )
            self.assertEqual(request.call_count, 2)

    def test_incomplete(self):
        with self.assertRaises(RuntimeError):
            google.validate({"access_token": "x", "refresh_token": "r", "scope": "openid"})


if __name__ == "__main__":
    unittest.main()
