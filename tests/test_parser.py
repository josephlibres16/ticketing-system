from email.message import EmailMessage

from app.mail.parser import normalize_message_id, parse_eml, strip_quoted
from tests.conftest import make_eml


def test_basic_fields():
    raw = make_eml(subject="Hi there", frm="Bob Smith <BOB@Example.com>", msg_id="<ABC@x.com>")
    raw = raw.replace(b"Subject: Hi there", b"Subject: Hi\r\n there")
    p = parse_eml(raw)
    assert p.from_addr == "bob@example.com"
    assert p.from_name == "Bob Smith"
    assert p.to_addr == "helpdesk@example.com"
    assert p.message_id == "abc@x.com"
    assert p.subject == "Hi there"


def test_synthetic_message_id_is_stable():
    raw = make_eml(msg_id=None)
    a, b = parse_eml(raw), parse_eml(raw)
    assert a.message_id == b.message_id
    assert a.message_id.endswith("@synthetic")


def test_normalize_message_id():
    assert normalize_message_id("  <Foo@Bar> ") == "foo@bar"
    assert normalize_message_id("") is None


def test_in_reply_to_and_references():
    p = parse_eml(make_eml(extra_headers={"In-Reply-To": "<A@x>", "References": "<B@x> <A@x>"}))
    assert p.in_reply_to == "a@x"
    assert p.references == ["b@x", "a@x"]


def test_html_only_body_is_stripped():
    m = EmailMessage()
    m["From"] = "a@example.com"
    m["To"] = "h@example.com"
    m["Subject"] = "html"
    m.set_content("<html><style>p{}</style><body><p>Hello <b>world</b></p><p>Line2</p></body></html>", subtype="html")
    p = parse_eml(m.as_bytes())
    assert "Hello world" in p.body_text
    assert "<" not in p.body_text and "p{}" not in p.body_text


def test_prefers_plain_over_html():
    m = EmailMessage()
    m["From"] = "a@example.com"
    m["Subject"] = "alt"
    m.set_content("plain version")
    m.add_alternative("<p>html version</p>", subtype="html")
    assert parse_eml(m.as_bytes()).body_text == "plain version"


def test_strip_on_wrote():
    text = "New info\n\nOn Fri, 13 Nov 2026, Bob <b@x.com> wrote:\n> old\n> older"
    assert strip_quoted(text) == "New info"


def test_strip_original_message_and_gt_run():
    assert strip_quoted("Hi\n-----Original Message-----\nFrom: x") == "Hi"
    assert strip_quoted("Answer\n> q1\n> q2\nmore") == "Answer"


def test_single_gt_line_kept():
    assert "> one" in strip_quoted("Hello\n> one\nbye")


def test_attachment_limits_and_sanitizing():
    m = EmailMessage()
    m["From"] = "a@example.com"
    m["Subject"] = "att"
    m.set_content("body")
    m.add_attachment(b"x" * 10, maintype="application", subtype="pdf", filename="../my report!.pdf")
    m.add_attachment(b"y" * (5 * 1024 * 1024 + 1), maintype="application", subtype="zip", filename="big.zip")
    p = parse_eml(m.as_bytes())
    assert p.attachments[0].filename == "my_report_.pdf"
    assert p.attachments[0].stored and p.attachments[0].data == b"x" * 10
    assert not p.attachments[1].stored and p.attachments[1].data is None


def test_max_five_files_stored():
    m = EmailMessage()
    m["From"] = "a@example.com"
    m["Subject"] = "many"
    m.set_content("body")
    for i in range(7):
        m.add_attachment(b"z", maintype="text", subtype="plain", filename=f"f{i}.txt")
    p = parse_eml(m.as_bytes())
    assert [a.stored for a in p.attachments] == [True] * 5 + [False] * 2

