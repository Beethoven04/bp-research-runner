import unittest

from research import inbox_poll
from research.inbox_poll import parse

RAW = (b"From: Anna Shop <anna@shop.se>\r\nTo: emma@b2bperfume.com\r\nSubject: Re: Wholesale Arabian fragrances\r\n"
       b"Message-ID: <x1@shop.se>\r\nIn-Reply-To: <abc@b2bperfume.com>\r\nReferences: <abc@b2bperfume.com>\r\n"
       b"Auto-Submitted: no\r\nMIME-Version: 1.0\r\nContent-Type: multipart/alternative; boundary=b\r\n\r\n"
       b"--b\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nHej, skicka prislistan.\r\n"
       b"--b\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>Hej, skicka prislistan.</p>\r\n--b--\r\n")


class TestInboxParse(unittest.TestCase):
    def test_shape_matches_classify_inbound(self):
        m = parse(RAW)
        self.assertEqual(m["from"]["value"][0]["address"], "anna@shop.se")
        self.assertEqual(m["subject"], "Re: Wholesale Arabian fragrances")
        self.assertEqual(m["inReplyTo"], "<abc@b2bperfume.com>")
        self.assertIn("prislistan", m["text"])
        self.assertIn("<p>", m["html"])
        self.assertEqual(m["headers"]["auto-submitted"], "no")

    def test_html_only_gets_text(self):
        m = parse(b"From: a@b.se\r\nSubject: x\r\nContent-Type: text/html\r\n\r\n<b>stop</b>\r\n")
        self.assertIn("stop", m["text"])



class SentFolderTest(unittest.TestCase):
    """Manual replies from the Sent folder stop follow-ups (8 Dec 2026)."""

    class FakeImap:
        def __init__(self, rows):
            self.rows = rows

        def list(self):
            return "OK", self.rows

    def test_flagged_sent_folder(self):
        m = self.FakeImap([b'(\\HasNoChildren) "." "INBOX"', b'(\\HasNoChildren \\Sent) "." "INBOX.Verzonden items"'])
        self.assertEqual(inbox_poll.sent_folder(m), "INBOX.Verzonden items")

    def test_sent_folder_by_name(self):
        m = self.FakeImap([b'(\\HasNoChildren) "." INBOX', b'(\\HasNoChildren) "." Sent'])
        self.assertEqual(inbox_poll.sent_folder(m), "Sent")

    def test_no_sent_folder(self):
        self.assertIsNone(inbox_poll.sent_folder(self.FakeImap([b'(\\HasNoChildren) "." INBOX'])))

    def test_recipients_without_own_address(self):
        raw = b"To: TAHARA <kund@tahara.se>\r\nCc: Emma <EMMA@b2bperfume.com>, sohaib@ibalg.com\r\nSubject: Re: x\r\n\r\n"
        self.assertEqual(inbox_poll.recipients(raw, "emma@b2bperfume.com"), ["kund@tahara.se", "sohaib@ibalg.com"])


if __name__ == "__main__":
    unittest.main()
