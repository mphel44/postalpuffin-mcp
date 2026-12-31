import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from postalpuffin import server
from postalpuffin.accounts import describe, read_details
from postalpuffin.content import UNREADABLE, clean, excerpt, safe_headers, sender


class ContentTests(unittest.TestCase):
    def test_sender_first(self):
        value = sender("Long name " * 24 + "<person@example.invalid>")
        self.assertTrue(value.startswith("person@example.invalid"))
        self.assertEqual(sender("nobody"), UNREADABLE)

    def test_filter_preview(self):
        preview = describe(
            "rechercher",
            dict(
                dossier="Achats",
                expediteur="shop",
                depuis="2026-01-01",
                avant="2026-02-01",
                nombre=25,
                decalage=30,
                non_lus=True,
            ),
        )
        for marker in ["Achats", "shop", "2026-01-01", "2026-02-01", "25", "30", "oui"]:
            self.assertIn(marker, preview)

    def test_read_preview(self):
        header = safe_headers(
            b"From: Example <demo@example.invalid>\r\nSubject: =?utf-8?Q?Re=C3=A7u?=\r\n\r\n"
        )
        preview = read_details(
            dict(nom="test", adresse="test@example.invalid"), "INBOX", 44, header
        )
        for marker in ["INBOX", "#44", "demo@example.invalid", "Reçu"]:
            self.assertIn(marker, preview)

    def test_invisible(self):
        self.assertEqual(clean("A\u200bB\u2060C\u202eD\ufeffE"), "ABCDE")
        raw = b'Content-Type: text/html; charset=utf-8\r\n\r\n<p>Hello</p><div hidden>internal</div><span style="display: none">internal</span><div aria-hidden="true">internal</div><script>internal</script><b>World</b>'
        self.assertEqual(excerpt(raw), "Hello World")

    def test_alternative_prefers_plain_without_headers(self):
        message = (
            b"Content-Type: multipart/alternative; boundary=part\r\n\r\n"
            b"--part\r\n\r\nPlain\r\n--part\r\nContent-Type: text/html\r\n\r\n"
            b"<b>Alternative</b>\r\n--part--\r\n"
        )
        self.assertEqual(excerpt(message), "Plain")

    def test_stylesheet(self):
        self.assertNotIn(
            "internal",
            excerpt(b"Content-Type: text/html\r\n\r\n<style>p{color:red}</style><p>internal</p>"),
        )

    def test_codec_policy(self):
        self.assertIn(
            "non pris en charge",
            excerpt(b"Content-Type: text/plain; charset=punycode\r\n\r\nsample"),
        )
        self.assertEqual(
            excerpt(b"Content-Type: text/plain; charset=windows-1252\r\n\r\ncaf\xe9"), "café"
        )

    def test_timeout(self):
        async def run():
            async def delay(*args):
                await asyncio.sleep(10)

            child = Mock(
                returncode=None, communicate=AsyncMock(side_effect=delay), wait=AsyncMock()
            )
            next_child = Mock(
                returncode=0, communicate=AsyncMock(return_value=(b'{"alias":[]}', None))
            )
            with (
                patch.object(server, "CALL_TIMEOUT", 0.05),
                patch.object(
                    server.asyncio,
                    "create_subprocess_exec",
                    new=AsyncMock(side_effect=[child, next_child]),
                ),
            ):
                result = await server.invoke("comptes", {})
                self.assertIn("Délai", result["erreur"])
                child.kill.assert_called_once()
                child.wait.assert_awaited_once()
                self.assertEqual(await server.invoke("comptes", {}), {"alias": []})

        asyncio.run(run())
