"""Tests hors ligne. Aucune connexion IMAP, aucune saisie de secret."""

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from postalpuffin.imap import Mail, human, wire


class Fake:
    def __init__(self):
        self.data = {
            "INBOX": {
                i: f"From: Exemple <test@example.invalid>\r\nSubject: Lettre {i}\r\nList-ID: lettres\r\n\r\nTexte".encode()
                for i in [1, 2]
            },
            "Bin": {},
            "Archives": {},
        }
        self.valid = 17
        self.support = True
        self.fail = 0
        self.calls = []

    def list(self):
        return "OK", [
            (b"(\\Trash)" if k == "Bin" else b"()") + b' "/" "' + wire(k).encode() + b'"'
            for k in self.data
        ]

    def capability(self):
        return "OK", [b"IMAP4rev1 MOVE UIDPLUS" if self.support else b"IMAP4rev1"]

    def select(self, name, readonly=True):
        self.folder = human(name.strip('"'))
        self.ro = readonly
        return "OK", [b"2"]

    def create(self, name):
        self.data[human(name.strip('"'))] = {}
        return "OK", []

    def response(self, kind):
        if kind == "UIDVALIDITY":
            return kind, [str(self.valid).encode()]
        assert kind == "COPYUID"
        return kind, [self.copy]

    def uid(self, op, *args):
        self.calls.append((op, *args))
        d = self.data[self.folder]
        if op == "SEARCH":
            ids = sorted(d)
            if args[1] == "UID" and args[2].startswith("1:"):
                ids = [i for i in ids if i <= int(args[2][2:])]
            elif args[1] == "UID":
                ids = [i for i in ids if str(i) in args[2].split(",")]
            return "OK", [" ".join(map(str, ids)).encode()]
        if op == "FETCH":
            assert "BODY.PEEK" in args[1]
            return "OK", [
                (f"1 (UID {i} BODY[]".encode(), d[i])
                for i in map(int, args[0].split(","))
                if i in d
            ]
        assert op == "MOVE" and not self.ro
        i = int(args[0])
        if i == self.fail:
            return "NO", []
        self.data[human(args[1].strip('"'))][i + 10] = d.pop(i)
        self.copy = f"{self.valid} {i} {i + 10}".encode()
        return "OK", [None]


class Tests(unittest.TestCase):
    def setUp(self):
        self.f = Fake()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.m = Mail(self.f, {}, "premier", self.db, lambda *a: True, lambda *a: True)
        self.key = self.m.run("rechercher")["liste"]

    def test_header_failure_is_local(self):
        from postalpuffin.content import UNREADABLE, BytesHeaderParser

        parse = BytesHeaderParser.parsebytes

        def fail_one(parser, raw):
            if b"Lettre 1" in raw:
                raise RecursionError
            return parse(parser, raw)

        with patch.object(BytesHeaderParser, "parsebytes", fail_one):
            result = self.m.run("rechercher")
            self.assertEqual([h["Subject"] for h in result["messages"]], ["Lettre 2", UNREADABLE])
            self.assertEqual(
                self.m.run("corbeille", liste=result["liste"], uids=[1])["etat"], "vérifié"
            )

    def test_deny_body(self):
        self.m.approve_read = Mock(return_value=False)
        self.f.calls.clear()
        result = self.m.run("lire", liste=self.key, uid=1)
        self.assertNotIn("extrait", result)
        self.assertEqual(self.m.approve_read.call_args.args[2]["Subject"], "Lettre 1")
        self.assertFalse(any("BODY.PEEK[]" in str(c) for c in self.f.calls))

    def test_special_folders(self):
        self.f.data["INBOX.Trash"] = {}
        self.f.data["Junk"] = {}
        self.f.data["Autre"] = {}
        self.f.list = lambda: (
            "OK",
            [b'() "/" "INBOX"', b'() "." "INBOX.Trash"', b'() "/" "Junk"', b'(\\Junk) "/" "Autre"'],
        )
        for name in ("INBOX.Trash", "Junk", "Autre"):
            with self.assertRaises(RuntimeError):
                self.m.run("deplacer", liste=self.key, uids=[1], destination=name)
        self.assertFalse(self.m.history())

    def test_restore(self):
        r = self.m.run("corbeille", liste=self.key, uids=[1, 2])
        self.assertEqual(r["etat"], "vérifié")
        self.assertEqual(set(self.f.data["Bin"]), {11, 12})
        self.assertEqual(self.m.run("annuler", lot=r["lot"])["etat"], "vérifié")
        self.assertEqual(set(self.f.data["INBOX"]), {21, 22})
        with self.assertRaises(RuntimeError):
            self.m.run("annuler", lot=r["lot"])

    def test_custom(self):
        self.m.run("deplacer", liste=self.key, uids=[2], destination="Réservations")
        self.assertEqual(self.m.run("rechercher", dossier="Réservations")["total"], 1)
        self.assertEqual(human(wire("A & B été")), "A & B été")

    def test_denial(self):
        self.m.confirm = lambda *a: False
        self.m.run("corbeille", liste=self.key, uids=[1])
        self.assertFalse(self.f.data["Bin"])
        self.assertFalse(self.m.history())

    def test_partial(self):
        self.f.fail = 2
        r = self.m.run("corbeille", liste=self.key, uids=[1, 2])
        self.assertEqual(r["correspondances_recues"], 1)
        with self.assertRaises(RuntimeError):
            self.m.run("annuler", lot=r["lot"])

    def test_filters(self):
        self.m.run(
            "rechercher",
            depuis="2026-03-01",
            avant="2026-04-01",
            expediteur="test@example.invalid",
            non_lus=True,
        )
        self.assertIn(
            (
                "SEARCH",
                None,
                "SINCE",
                "01-Mar-2026",
                "BEFORE",
                "01-Apr-2026",
                "FROM",
                '"test@example.invalid"',
                "UNSEEN",
            ),
            self.f.calls,
        )
        self.assertEqual(self.m.run("lire", liste=self.key, uid=1)["extrait"], "Texte")

    def test_invalid(self):
        for ids in [[], [1, 1], [9], list(range(1, 22))]:
            with self.assertRaises(RuntimeError):
                self.m.run("corbeille", liste=self.key, uids=ids)
        with self.assertRaises(RuntimeError):
            self.m.run("deplacer", liste=self.key, uids=[1], destination="Bin")
        self.f.support = False
        with self.assertRaises(RuntimeError):
            self.m.run("corbeille", liste=self.key, uids=[1])
        self.assertFalse(self.f.data["Bin"])

    def test_account(self):
        other = Mail(self.f, {}, "second", self.db, lambda *a: True)
        with self.assertRaises(RuntimeError):
            other.run("corbeille", liste=self.key, uids=[1])
        self.f.valid += 1
        with self.assertRaises(RuntimeError):
            self.m.run("corbeille", liste=self.key, uids=[1])

    def test_expired(self):
        self.db.execute("UPDATE journal SET t=0")
        with self.assertRaises(RuntimeError):
            self.m.run("corbeille", liste=self.key, uids=[1])

    def test_missing_mapping(self):
        response = self.f.response
        self.f.response = lambda key: (key, [None]) if key == "COPYUID" else response(key)
        r = self.m.run("corbeille", liste=self.key, uids=[1, 2])
        self.assertIn("partielle", r["etat"])
        self.assertEqual(list(self.f.data["INBOX"]), [2])
        self.assertEqual(self.m.history()[0]["etat"], "à vérifier")

    def test_lost_message(self):
        r = self.m.run("corbeille", liste=self.key, uids=[1, 2])
        del self.f.data["Bin"][11]
        with self.assertRaises(RuntimeError):
            self.m.run("annuler", lot=r["lot"])
        self.assertFalse(self.f.data["INBOX"])

    def test_no_trash(self):
        self.f.list = lambda: ("OK", [b'() "/" "INBOX"'])
        with self.assertRaises(RuntimeError):
            self.m.run("corbeille", liste=self.key, uids=[1])

    def test_stdio(self):
        async def run(tmp):
            config = {
                "command": sys.executable,
                "args": ["-I", "-B", "-X", "utf8", "-m", "postalpuffin.server"],
            }
            params = StdioServerParameters(**config, env={"LOCALAPPDATA": tmp})
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    tools = await s.list_tools()
                    self.assertEqual(len(tools.tools), 15)
                    self.assertIn("classer", {t.name for t in tools.tools})
                    result = await s.call_tool("comptes", {})
                    self.assertFalse(result.is_error)
                    self.assertEqual(json.loads(result.content[0].text), {"alias": []})

        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(run(tmp))


if __name__ == "__main__":
    unittest.main()
