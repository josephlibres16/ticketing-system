"""In-memory stand-in for the googleapiclient Gmail service (no network)."""
from __future__ import annotations

import base64
import itertools
from email import policy
from email.parser import BytesParser


class _Req:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class FakeGmailService:
    def __init__(self):
        self.store: dict[str, dict] = {}  # id -> {raw: bytes, threadId, labels: set}
        self.label_store: dict[str, str] = {}  # name -> id
        self.list_calls: list[dict] = []
        self.created_labels: list[str] = []
        self.modified: list[tuple[str, dict]] = []
        self.sent_bodies: list[dict] = []
        self.fail_get: set[str] = set()
        self.fail_readback = False
        self._ids = itertools.count(1)

    # service.users().messages()/labels()
    def users(self):
        return self

    def messages(self):
        return _Messages(self)

    def labels(self):
        return _Labels(self)

    # test helpers
    def add_inbound(self, raw: bytes, thread_id: str = "thr-1") -> str:
        gid = f"in{next(self._ids)}"
        self.store[gid] = {"raw": raw, "threadId": thread_id, "labels": {"INBOX", "UNREAD"}}
        return gid

    def sent_messages(self):
        """Parsed RFC 822 messages that were sent, in order."""
        out = []
        for body in self.sent_bodies:
            raw = body["raw"]
            out.append(BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw)))
        return out


class _Messages:
    def __init__(self, svc: FakeGmailService):
        self.svc = svc

    def list(self, userId, q=None, maxResults=None):
        self.svc.list_calls.append({"userId": userId, "q": q, "maxResults": maxResults})
        processed = self.svc.label_store.get("ticketing-processed")
        failed = self.svc.label_store.get("ticketing-failed")

        def run():
            if q and q.startswith("rfc822msgid:"):
                want = q.split(":", 1)[1].strip("<>").lower()
                hits = []
                for i, m in self.svc.store.items():
                    hdr = BytesParser(policy=policy.default).parsebytes(m["raw"]).get("Message-ID")
                    if hdr and str(hdr).strip().strip("<>").lower() == want:
                        hits.append({"id": i, "threadId": m["threadId"]})
                return {"messages": hits[:maxResults]} if hits else {}
            ids = [
                {"id": i, "threadId": m["threadId"]}
                for i, m in self.svc.store.items()
                if "INBOX" in m["labels"]
                and not (processed and processed in m["labels"])
                and not (failed and failed in m["labels"] and "-label:ticketing-failed" in (q or ""))
            ]
            return {"messages": list(reversed(ids))}  # newest first, like Gmail

        return _Req(run)

    def get(self, userId, id, format="full", metadataHeaders=None):
        def run():
            if id in self.svc.fail_get:
                raise RuntimeError("get failed")
            if format == "metadata" and self.svc.fail_readback:
                raise RuntimeError("metadata failed")
            m = self.svc.store[id]
            if format == "raw":
                return {"id": id, "threadId": m["threadId"], "raw": base64.urlsafe_b64encode(m["raw"]).decode().rstrip("=")}
            msg = BytesParser(policy=policy.default).parsebytes(m["raw"])
            return {
                "id": id,
                "threadId": m["threadId"],
                "payload": {"headers": [{"name": "Message-Id", "value": f"<gmail-{id}@mail.gmail.com>"}]},
            }

        return _Req(run)

    def modify(self, userId, id, body):
        def run():
            self.svc.modified.append((id, body))
            labels = self.svc.store[id]["labels"]
            labels.update(body.get("addLabelIds", []))
            labels.difference_update(body.get("removeLabelIds", []))
            return {"id": id}

        return _Req(run)

    def send(self, userId, body):
        def run():
            self.svc.sent_bodies.append(body)
            gid = f"out{next(self.svc._ids)}"
            thread = body.get("threadId") or f"newthr-{gid}"
            self.svc.store[gid] = {
                "raw": base64.urlsafe_b64decode(body["raw"]),
                "threadId": thread,
                "labels": {"SENT"},
            }
            return {"id": gid, "threadId": thread}

        return _Req(run)


class _Labels:
    def __init__(self, svc: FakeGmailService):
        self.svc = svc

    def list(self, userId):
        return _Req(lambda: {"labels": [{"id": i, "name": n} for n, i in self.svc.label_store.items()]})

    def create(self, userId, body):
        def run():
            lid = f"Label_{len(self.svc.label_store) + 1}"
            self.svc.label_store[body["name"]] = lid
            self.svc.created_labels.append(body["name"])
            return {"id": lid, "name": body["name"]}

        return _Req(run)
