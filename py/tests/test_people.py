"""Tests for singine people, on made-up people in a temporary state folder."""

import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from singine.message import Refused
from singine import message
from singine import people as pp

CSV = """Notes:
"When exporting your connection data, you may notice that some of the email addresses are missing."

First Name,Last Name,URL,Email Address,Company,Position,Connected On
Élodie,"Van Damme, PhD",https://www.linkedin.com/in/elodievd,,ING Belgium,Data Governance Lead,05 Dec 2023
Jan,Peeters,https://www.linkedin.com/in/janpeeters1,,Acme NV,Architect,01 Jan 2020
Jan,Peeters,https://www.linkedin.com/in/janpeeters2,,Globex,Nurse,02 Feb 2021
Omar,Haddad,https://www.linkedin.com/in/omarh,omar@example.org,Initech,CTO,03 Mar 2022
Sofia,Rossi,https://www.linkedin.com/in/sofiarossi,,Umbrella,"Head of AI, Data",04 Apr 2024
Katherine,Johnson,https://www.linkedin.com/in/kj,,NASA,Analyst,05 May 2024
"Pieter (Piet)",Jansen,https://www.linkedin.com/in/pietj,,Globex,CEO,07 Jul 2015
Liu,Wei,https://www.linkedin.com/in/%E5%88%98%E4%BC%9F,,Airbus,Engineer,06 Jun 2024
,,,,,,
"""


def card(name, *lines):
    return "\r\n".join(["BEGIN:VCARD", "VERSION:3.0", f"FN:{name}", *lines, "END:VCARD", ""])


CARDS = "".join([
    card("elodie van damme", "UID:e", "TEL;type=CELL;type=VOICE:+32 470 00 00 01", "item1.EMAIL;type=INTERNET:e@home.example",
         "item1.X-ABLabel:_$!<School>!$_", "NOTE:Met in Ghent\\, 2019\\nLikes",
         "  lineage", "ADR;type=HOME:;;Main Street 1;Ghent;;9000;Belgium"),
    card("Jan Peeters", "UID:j", "ORG:Acme;IT", "TEL:+32 470 00 00 02"),
    card("Jan Peeters", "UID:j2", "TEL:+32 470 00 00 03"),
    card("O. Haddad", "UID:o", "EMAIL:Omar@Example.org"),
    card("Reception", "UID:r", "EMAIL:omar@example.org"),
    card("Catherine Johnson", "UID:c", "TEL:+1 555 0100"),
    card("刘伟", "UID:w", "URL:https://linkedin.com/in/刘伟/"),
    card("Plumber Pete", "UID:p", "TEL:+32 470 00 00 09"),
    card("Piet Jansen", "UID:pj", "ORG:Globex", "TEL:0470 00 00 07", "EMAIL:pj@home.example", "BDAY:19800102"),
    card("Piet", "UID:pj2", "TEL:+32 (0)470 00 00 07", "NOTE:Photo: https://x.example/1.jpg\\nPlays chess"),
    card("Mum", "UID:m", "TEL:+32470000007"),
    "BEGIN:VCARD\r\nVERSION:3.0\r\nEMAIL:sofia.rossi@umbrella.example\r\nCATEGORIES:myContacts,Imported on 1/1,friends\r\nEND:VCARD\r\n",
    "BEGIN:VCARD\r\nVERSION:3.0\r\nCATEGORIES:myContacts\r\nEND:VCARD\r\n",
    card("Acme", "X-ABShowAs:COMPANY", "TEL:+32 2 000 00 00"),
])


ME, PIET, STRANGER = ("https://www.linkedin.com/in/" + p for p in ("me", "pietj", "nobody"))
MESSAGES = f"""CONVERSATION ID,FROM,SENDER PROFILE URL,TO,RECIPIENT PROFILE URLS,DATE,CONTENT
1,Me,{ME},Piet,{PIET},2024-01-02 10:00:00 UTC,"a secret
on two lines"
1,Piet,{PIET},Me,{ME},2024-03-04 10:00:00 UTC,hello
2,Me,{ME},Nobody,{STRANGER},2025-01-02 10:00:00 UTC,hello
"""
GIVEN = f"Endorsement Date,Skill Name,Endorsee Public Url\n2026/06/09 17:06:38 UTC,Chess,{PIET}\n"


class PeopleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        p = patch.dict(message.HOMES, {"singine": self.dir / "state"})
        p.start()
        self.addCleanup(p.stop)
        self.box = self.dir / "box"
        (self.box / "export").mkdir(parents=True)
        for name, text in (("export/Connections.csv", CSV), ("contacts.vcf", CARDS),
                           ("export/messages.csv", MESSAGES), ("export/Endorsement_Given_Info.csv", GIVEN)):
            (self.box / name).write_text(text, encoding="utf-8", newline="")

    def load(self):
        return pp.take_in([self.box]), pp.people()

    def one(self, q, show="all"):
        found = pp.people().find(q, show=show)
        self.assertEqual(len(found), 1, [g["name"] for g in found])
        return found[0]

    def test_a_picture_for_a_person(self):
        self.load()
        e = self.one("elodie")
        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 100
        with self.assertRaises(Refused):
            pp.asked_picture(f"{e['id']}/picture", b"<svg onload=alert(1)>")
        with self.assertRaises(Refused):
            pp.asked_picture(f"{e['id']}/picture", b"")               # nothing to take away yet
        given = pp.asked_picture(f"{e['id']}/picture", jpeg)
        self.assertEqual(given.get("id"), e["id"])
        self.assertEqual(pp.picture_answer(f"{e['id']}/picture"), (jpeg, "image/jpeg"))
        self.assertTrue(pp.person_xml(e["id"]).find("person").get("picture"))
        folder = pp.pictures_dir()
        self.assertEqual(oct(folder.stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct((folder / f"{e['id']}.jpg").stat().st_mode & 0o777), "0o600")
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 10
        pp.asked_picture(f"{e['id']}/picture", png)                    # a new one replaces the old
        self.assertEqual([f.name for f in folder.iterdir()], [f"{e['id']}.png"])
        pp.asked_picture(f"{e['id']}/picture", b"")
        with self.assertRaises(KeyError):
            pp.picture_answer(f"{e['id']}/picture")
        with self.assertRaises(KeyError):
            pp.asked_picture("0000000000000000/picture", jpeg)

    def test_import(self):
        report, data = self.load()
        self.assertEqual((report["linkedin"]["records"], report["linkedin"]["skipped"]), (8, 1))
        self.assertEqual((report["contacts"]["records"], report["contacts"]["skipped"]), (13, 1))
        e = self.one("elodie")
        self.assertEqual((e["connected"], e["company"], e["phones"][0]["value"]), ("2023-12-05", "ING Belgium", "+32470000001"))
        self.assertEqual(e["note"], "Met in Ghent, 2019\nLikes lineage")
        self.assertEqual((e["emails"][0]["label"], e["emails"][0]["sources"]), ("School", ["Contacts"]))
        self.assertEqual(e["addresses"][0]["value"], "Main Street 1, Ghent, 9000, Belgium")
        self.assertEqual(sum(len(g["records"]) for g in data.all.values()), 21)       # nobody is lost or twice there

    def test_a_nickname_and_a_second_card(self):
        self.load()
        p = self.one("piet", "linkedin")
        self.assertEqual((p["match"], len(p["records"]), p["birthday"], p["note"]), ("sure", 3, "1980-01-02", "Plays chess"))
        self.assertEqual([(x["value"], x["doubt"]) for x in p["phones"]], [("+32470000007", "")])  # 0470 = +32 (0)470
        self.assertEqual(p["position"], "CEO")
        self.assertEqual(p["activity"], {"sent": 1, "received": 1, "last": "2024-03-04", "endorsed": 1,
                                         "endorsements": 0, "invited": ""})
        self.assertIn("another name", self.one("mum")["possible"][0]["reason"])

    def test_matching(self):
        self.load()
        self.assertEqual(self.one("elodie")["match"], "likely")
        self.assertEqual(self.one("omar cto")["match"], "sure")                       # email, and Haddad
        self.assertEqual(self.one("liu")["match"], "sure")                            # the profile link
        sofia = self.one("sofia")                                                     # a card that is only an address
        self.assertEqual((sofia["match"], sofia["groups"], len(sofia["emails"])), ("sure", ["friends"], 1))
        architect, nurse = self.one("peeters architect"), self.one("peeters nurse")
        self.assertEqual(architect["match"], "sure")
        self.assertEqual((nurse["match"], nurse["phones"]), ("", []))
        k = self.one("katherine")
        self.assertEqual((k["phones"], k["possible"][0]["reason"]), ([], "Similar name"))
        self.assertIn("another name", self.one("reception")["possible"][0]["reason"])
        self.assertEqual(self.one("acme", "contacts")["kind"] if len(pp.people().find("acme", show="contacts")) == 1
                         else "organisation", "organisation")

    def test_two_members_are_never_joined(self):
        data = self.load()[1]
        for g in data.all.values():
            self.assertLessEqual(sum(r["source"] == "linkedin" for r in g["records"]), 1)
        a, b = self.one("peeters architect"), self.one("peeters nurse")
        with self.assertRaises(pp.Refused):
            pp.decide(a["id"], b["id"], "same")

    def test_decisions_survive_an_import(self):
        self.load()
        k, e = self.one("katherine"), self.one("elodie")
        x = k["possible"][0]
        pp.decide(x["left"], x["right"], "same")
        pp.decide(e["id"], e["records"][1]["key"], "different")
        self.load()
        self.assertEqual(self.one("katherine")["phones"][0]["value"], "+15550100")
        self.assertEqual(self.one("elodie governance")["phones"], [])
        self.assertEqual(pp.people().get(x["right"])["id"], k["id"])                  # every record's id leads there
        with self.assertRaises(KeyError):
            pp.decide(k["id"], "0" * 16, "same")
        with self.assertRaises(pp.Refused):
            pp.decide(x["left"], x["right"], "maybe")

    def test_a_decision_moves_a_card(self):
        self.load()
        nurse, architect = self.one("peeters nurse"), self.one("peeters architect")
        card = next(r["key"] for r in architect["records"] if r["company"] == "Acme")
        pp.decide(architect["id"], card, "same")
        pp.decide(nurse["id"], card, "same")
        self.assertIn(card, [r["key"] for r in self.one("peeters nurse")["records"]])

    def test_what_is_different_is_not_joined_by_a_third(self):
        keys = ["m", "a", "b"]
        suggested = [pp.Pair("m", "a", "sure", ""), pp.Pair("a", "b", "sure", "")]
        roots, _, open_ = pp.join(["m"], keys, suggested, {("m", "b"): "different"})
        self.assertNotEqual(roots["m"], roots["b"])
        self.assertEqual(open_, [])

    def test_families_and_chains_stay_apart(self):
        def rec(name, **k):
            return pp.vcard.blank(key=name, name=name, source="contacts", **k)
        home = [{"label": "", "value": "+3221234567"}]
        people = [rec(n, phones=home) for n in ("Anna Jansen", "Piet Jansen", "Piet", "P. Jansen")]
        found = {frozenset((p.left, p.right)): p.strength for p in pp.pairs([], people)}
        self.assertEqual(found[frozenset(("Anna Jansen", "Piet Jansen"))], "possible")
        self.assertEqual(found[frozenset(("Piet", "Piet Jansen"))], "sure")
        self.assertEqual(found[frozenset(("P. Jansen", "Piet Jansen"))], "sure")
        by = {r["key"]: r for r in (rec("Robin Bo"), rec("Robin"), rec("Robin Li"))}     # through a first name only
        chain = [pp.Pair("Robin", "Robin Bo", "sure", ""), pp.Pair("Robin", "Robin Li", "sure", "")]
        roots, _, open_ = pp.join([], by, chain, {}, lambda a, b: pp.clash(by[a], by[b]))
        self.assertNotEqual(roots["Robin Bo"], roots["Robin Li"])
        self.assertEqual(len(open_), 1)

    def test_phone(self):
        for written, number in (("0470/12.34.56", ("+32470123456", "country")), ("0032 470 12 34 56", ("+32470123456", "")),
                                ("+32 (0)2 123 45 67", ("+3221234567", "")), ("09121234567", ("+989121234567", "country")),
                                ("+32 2 123 45 67 ext 12", ("+3221234567", "")), ("1234", ("1234", "number"))):
            self.assertEqual(pp.phone(written), number, written)

    def test_find(self):
        self.load()
        names = lambda **k: [g["name"] for g in pp.people().find(**k)]
        self.assertEqual(names(q="ai"), ["Sofia Rossi"])                               # not Airbus
        self.assertEqual(names(company="ing"), ["Élodie Van Damme, PhD"])
        self.assertEqual(names(since="2024-05", sort="connected"), ["Liu Wei", "Katherine Johnson"])
        dates = [g["connected"] for g in pp.people().find(sort="oldest")]
        self.assertEqual((dates[0], dates[:8], set(dates[8:])), ("2015-07-07", sorted(dates[:8]), {""}))
        self.assertEqual(names(sort="messages")[0], "Pieter (Piet) Jansen")
        self.assertEqual(names(issue="match"), ["Élodie Van Damme, PhD"])
        for bad in ({"show": "x"}, {"sort": "x"}):
            with self.assertRaises(pp.Refused):
                names(**bad)

    def test_who_worked_where(self):
        cards = "".join([card("Katherine Johnson", "UID:1", "EMAIL:kj@mail.globex.com"), card("Globex Reception", "UID:2"),
                         card("Ann Other", "UID:3", "EMAIL:ann@globex.com"), card("Bob", "UID:4", "EMAIL:bob@notglobex.com"),
                         card("Globex", "UID:5", "ORG:Globex", "X-ABShowAs:COMPANY")])
        (self.box / "contacts.vcf").write_text(CARDS.replace(card("Catherine Johnson", "UID:c", "TEL:+1 555 0100"), "") + cards,
                                               encoding="utf-8", newline="")
        data = self.load()[1]
        status = lambda: {g["name"]: pp.worked(g, "Globex Inc")[0] for g in pp.people().all.values()
                          if pp.worked(g, "globex")[0]}
        self.assertEqual(status(), {"Jan Peeters": "now", "Pieter (Piet) Jansen": "now", "Katherine Johnson": "before",
                                    "Ann Other": "unknown", "Globex Reception": "mentioned"})
        there, never = data.find(worked_at="globex"), data.find(never="globex")
        self.assertEqual(len(there) + len(never), len(data.all))                       # everyone is on one of the two
        self.assertEqual(len(there), 4)
        doc = pp.people_xml({"worked": "globex", "all": "yes"})
        self.assertEqual([p.get("name") for p in doc.findall("mentioned/person")], ["Globex Reception"])
        self.assertEqual(len(doc.findall("person")), 4)
        omar, ann = self.one("omar cto"), self.one("ann")
        pp.asked_decision(json.dumps({"id": omar["id"], "company": "Globex", "verdict": "yes"}).encode())
        pp.say_worked(ann["id"], "globex", "no")
        self.load()                                                                    # decisions survive an import
        self.assertEqual(status()["Omar Haddad"], "before")
        self.assertNotIn("Ann Other", status())
        page = pp.answer(omar["id"], {"worked": "globex,nasa"})
        self.assertEqual([(w.text, w.get("status")) for w in page.findall("worked")], [("globex", "before"), ("nasa", None)])
        for bad in (lambda: pp.say_worked(ann["id"], "Inc", "yes"), lambda: pp.say_worked(ann["id"], "globex", "maybe")):
            with self.assertRaises(pp.Refused):
                bad()
        with self.assertRaises(KeyError):
            pp.say_worked("0" * 16, "globex", "yes")

    def test_directory(self):
        self.load()
        doc = pp.people_xml({"all": "yes"})
        self.assertEqual(len(doc.findall("person")), int(doc.get("found")))
        e = next(p for p in doc.iter("person") if "Damme" in p.get("name"))
        self.assertEqual((e.get("initial"), e.findtext("phone")), ("E", "+32470000001"))
        self.assertIsNone(e.find("note"))                                              # only how to reach them

    def test_a_bad_file_changes_nothing(self):
        self.load()
        (self.dir / "other.csv").write_text("a,b\n1,2\n")
        (self.dir / "none").mkdir()
        for bad in ("other.csv", "none"):
            with self.assertRaises(pp.Refused):
                pp.take_in([self.box / "contacts.vcf", self.dir / bad])
        self.assertEqual(pp.people().counts()["linkedin"], 8)

    def test_zip_and_old_vcards(self):
        with zipfile.ZipFile(self.dir / "export.zip", "w") as z:
            z.writestr("Basic/Connections.csv", CSV)
            z.writestr("Basic/messages.csv", MESSAGES)
        self.assertEqual(set(pp.files(self.dir / "export.zip")), {"connections.csv", "messages.csv"})
        old = b"BEGIN:VCARD\nVERSION:2.1\nN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:M=C3=BCller;J=\n=C3=BCrgen\nTEL;CELL:1\nEND:VCARD\n"
        found = pp.vcard.read_cards(old)[0][0]
        self.assertEqual((found["name"], found["phones"][0]["label"]), ("Jürgen Müller", "cell"))

    def test_xml_and_privacy(self):
        self.load()
        doc = pp.people_xml({"q": "elodie", "offset": "x"})
        self.assertEqual((doc.get("found"), doc.find("person").get("phone")), ("1", "1"))
        self.assertNotIn(b"470", pp.ET.tostring(doc))                                  # lists hold no numbers
        page = pp.answer(doc.find("person").get("id"), {})
        self.assertEqual((page.tag, page.findtext("person/phone")), ("people", "+32470000001"))
        self.assertEqual(pp.answer("dataset", {}).get("both"), "6")
        self.assertEqual(pp.database().stat().st_mode & 0o777, 0o600)
        self.assertEqual(pp.database().parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(b"secret", pp.database().read_bytes())                        # no message text
        ledger = (self.dir / "state" / "ledger.jsonl").read_text()
        self.assertNotIn("Peeters", ledger)
        self.assertEqual(json.loads(ledger.splitlines()[0])["event"], "people-import")

    def test_nothing_imported(self):
        self.assertEqual(pp.people_xml({}).get("found"), "0")
        self.assertEqual(pp.dataset_xml().get("people"), "0")
        self.assertFalse(pp.database().exists())

    def test_command(self):
        from singine.command import build_parser
        out, file = io.StringIO(), self.dir / "out.csv"
        with redirect_stdout(out):
            for line in (["import", str(self.box)], ["find", "data", "--sort", "touch"], ["export", str(file), "piet"]):
                args = build_parser().parse_args(["people", *line])
                self.assertEqual(args.func(args), 0)
        self.assertIn("2 found", out.getvalue())
        self.assertIn("+32470000007", file.read_text(encoding="utf-8-sig"))
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        g = dict(pp.people().find("sofia")[0], name="=HYPERLINK(1)")
        self.assertIn("'=HYPERLINK(1)", pp.as_csv([g]))


if __name__ == "__main__":
    unittest.main()
