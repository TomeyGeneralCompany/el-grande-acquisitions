"""Scrap scanner tests: IMAP fixture only, no site calls and no real messages."""
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from acquisitions import pickups
from webui.app import app

CL = "https://nwmi.craigslist.org/zip/d/manistee-old-dryer/1234567890.html"
FB = "https://www.facebook.com/marketplace/item/123456789012345/"


def alert():
    msg = EmailMessage()
    msg["Subject"] = "Alert fixture"
    msg.set_content(f"Free dryer: {CL}?tracking=secret\n{FB}?tracking=secret")
    msg.add_alternative(f'<a href="{FB}?tracking=secret">Scrap tools</a>', subtype="html")
    return msg.as_bytes()


class Mailbox:
    def __init__(self, missing=False):
        self.calls = []
        self.missing = missing
    def login(self, *args):
        self.calls.append("login")
    def select(self, folder, readonly=False):
        self.calls.append(("select",folder,readonly))
        return ("NO" if self.missing else "OK"), [b"2"]
    def response(self, _):
        return "UIDVALIDITY", [b"55"]
    def uid(self, command, *args):
        self.calls.append((command,*args))
        return ("OK", [b"1 2"]) if command=="SEARCH" else ("OK",[(b"header",alert())])
    def logout(self):
        self.calls.append("logout")


class PickupsTest(unittest.TestCase):
    def setUp(self):
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        mock = patch.object(pickups,"OUTLEAD_HOME",Path(td.name))
        mock.start()
        self.addCleanup(mock.stop)

    def test_readonly_folder_and_dedupe(self):
        creds={"email":"owner@example.test","password":"fixture","imap_host":"imap.example.test","imap_port":993}
        server=Mailbox()
        with patch.object(pickups,"SMTP",creds), patch.object(pickups.imaplib,"IMAP4_SSL",return_value=server) as connect:
            pickups.scan_once()
            connect.assert_not_called()
            with pickups.connect() as db:
                pickups.set_meta(db,"enabled","1")
            pickups.scan_once()
            self.assertIn(("select","ElGrande-Scrap",True),server.calls)
            self.assertIn(("FETCH","1","(BODY.PEEK[]<0.262144>)"),server.calls)
            with pickups.connect() as db:
                self.assertEqual([tuple(x) for x in db.execute("select url,kind from leads order by key")],
                                 [(CL,"Free pickup"),(FB,"Scrap / salvage")])
                self.assertEqual(pickups.get_meta(db,"uid"), "2")
            server.calls.clear()
            pickups.scan_once()
            self.assertIn(("SEARCH",None,"UID","3:*"),server.calls)
            self.assertFalse(any(isinstance(x,tuple) and x[0]=="FETCH" for x in server.calls))

    def test_missing_folder_never_reads_inbox(self):
        creds={"email":"owner@example.test","password":"fixture","imap_host":"imap.example.test","imap_port":993}
        server=Mailbox(missing=True)
        with pickups.connect() as db:
            pickups.set_meta(db,"enabled","1")
        with patch.object(pickups,"SMTP",creds), patch.object(pickups.imaplib,"IMAP4_SSL",return_value=server):
            pickups.scan_once()
        self.assertEqual(server.calls,["login",("select","ElGrande-Scrap",True),"logout"])

    def test_link_guard_manual_and_accounting(self):
        self.assertIsNone(pickups.canonical(CL.replace("craigslist.org","craigslist.org.evil.test")))
        self.assertIsNone(pickups.canonical("https://nwmi.craigslist.org:443@evil.test/zip/1234567890.html"))
        self.assertIsNotNone(pickups.canonical("https://nwmi.craigslist.org/lbg/d/manistee-cleanout/1234567890.html"))
        path="/acquisitions/pickups"
        with app.test_client() as c:
            self.assertIn(b"scanner: Off",c.get(path).data)
            self.assertEqual(c.post(path,headers={"Origin":"https://unrelated.test"},data={"action":"enable"}).status_code,403)
            self.assertEqual(c.post(path,data={"action":"scan"}).status_code,400)
            self.assertEqual(c.post(path,data={"action":"add","url":CL,"kind":"Free pickup"}).status_code,303)
            self.assertEqual(c.post(path,data={"action":"update","key":"cl:1234567890","stage":"done",
                "notes":"test <script>", "proceeds":"95","costs":"30"}).status_code,303)
            out=c.get(path+"?stage=done").data
            self.assertIn(b"$65.00 net",out)
            self.assertIn(b"test &lt;script&gt;",out)

if __name__=="__main__":
    unittest.main()
