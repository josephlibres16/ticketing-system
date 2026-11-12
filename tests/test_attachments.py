from email.message import EmailMessage

import pytest
from sqlalchemy import select

from app.models import Attachment, TicketStatusHistory
from app.services import intake
from tests.conftest import login
from tests.fakes import FakeClassifier, make_classification


def eml_with(*files, msg_id="<att1@x>", subject="Please see attached"):
    m = EmailMessage()
    m["From"] = "Alice <alice@example.com>"
    m["To"] = "helpdesk@example.com"
    m["Subject"] = subject
    m["Message-ID"] = msg_id
    m.set_content("Attached is the screenshot of the error.")
    for name, data, ctype in files:
        maintype, subtype = ctype.split("/")
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return m.as_bytes()


def ingest(db, raw, dept="IT"):
    return intake.process_inbound(db, raw, FakeClassifier(make_classification(dept, 0.95)))


def test_attachment_persisted_with_data(db):
    t = ingest(db, eml_with(("err screen.png", b"\x89PNGdata", "image/png"))).ticket
    a = db.scalar(select(Attachment).where(Attachment.ticket_id == t.id))
    assert a.stored and a.size_bytes == 8 and a.content_type == "image/png"
    assert a.filename == "err_screen.png"  # sanitized
    assert a.data == b"\x89PNGdata"


def test_oversized_attachment_is_metadata_only_with_timeline_note(db):
    big = b"x" * (5 * 1024 * 1024 + 1)
    t = ingest(db, eml_with(("big.bin", big, "application/octet-stream"), ("ok.txt", b"hi", "text/plain"))).ticket
    atts = db.scalars(select(Attachment).where(Attachment.ticket_id == t.id).order_by(Attachment.id)).all()
    assert [a.stored for a in atts] == [False, True]
    assert atts[0].data is None and atts[0].size_bytes == len(big)
    notes = [h.note for h in db.scalars(select(TicketStatusHistory).where(TicketStatusHistory.ticket_id == t.id))]
    assert any(n and "too large, not stored" in n and "big.bin" in n for n in notes)


def test_more_than_five_files_not_stored(db):
    files = [(f"f{i}.txt", b"a", "text/plain") for i in range(6)]
    t = ingest(db, eml_with(*files)).ticket
    atts = db.scalars(select(Attachment).where(Attachment.ticket_id == t.id).order_by(Attachment.id)).all()
    assert [a.stored for a in atts] == [True] * 5 + [False]


def test_threaded_reply_attachment_attaches_to_ticket(db):
    t = ingest(db, eml_with()).ticket
    reply = eml_with(("log.txt", b"log", "text/plain"), msg_id="<att2@x>", subject=f"Re: [{t.number}] Please see attached")
    res = ingest(db, reply)
    assert res.action == "threaded"
    a = db.scalar(select(Attachment).where(Attachment.ticket_id == t.id))
    assert a is not None and a.filename == "log.txt"


@pytest.fixture
def stored_attachment(db):
    t = ingest(db, eml_with(("report.html", b"<script>alert(1)</script>", "text/html"))).ticket
    return t, db.scalar(select(Attachment).where(Attachment.ticket_id == t.id))


def test_download_headers_and_scope(make_client, stored_attachment):
    t, a = stored_attachment
    it = make_client()
    login(it, "it.agent1@example.com")
    r = it.get(f"/attachments/{a.id}")
    assert r.status_code == 200 and r.content == b"<script>alert(1)</script>"
    assert r.headers["content-disposition"] == 'attachment; filename="report.html"'
    assert r.headers["x-content-type-options"] == "nosniff"

    hr = make_client()
    login(hr, "hr.agent1@example.com")
    assert hr.get(f"/attachments/{a.id}").status_code == 404  # other department: not found

    admin = make_client()
    login(admin, "admin@example.com")
    assert admin.get(f"/attachments/{a.id}").status_code == 200
    assert admin.get("/attachments/999999").status_code == 404


def test_download_requires_login(make_client, stored_attachment):
    _, a = stored_attachment
    r = make_client().get(f"/attachments/{a.id}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_unstored_attachment_not_downloadable_and_listed_on_detail(make_client, db):
    big = b"x" * (5 * 1024 * 1024 + 1)
    t = ingest(db, eml_with(("big.bin", big, "application/octet-stream"), ("ok.txt", b"hi", "text/plain"))).ticket
    atts = db.scalars(select(Attachment).where(Attachment.ticket_id == t.id).order_by(Attachment.id)).all()
    c = make_client()
    login(c, "it.agent1@example.com")
    assert c.get(f"/attachments/{atts[0].id}").status_code == 404
    page = c.get(f"/tickets/{t.number}").text
    assert f'href="/attachments/{atts[1].id}"' in page and "ok.txt" in page
    assert "big.bin" in page and "too large, not stored" in page
    assert f'href="/attachments/{atts[0].id}"' not in page
