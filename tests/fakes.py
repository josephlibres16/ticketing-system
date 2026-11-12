from app.classifier.base import Classification, EmailInput
from app.mail.base import OutboundEmail, RawInbound, SendResult


def make_classification(department="IT", conf=0.95, priority="medium", pconf=0.8,
                        source="llm", is_request=True, **kw) -> Classification:
    return Classification(
        department=department, department_confidence=conf, priority=priority,
        priority_confidence=pconf, summary=kw.get("summary", "summary"),
        reasoning=kw.get("reasoning", "because"), signals=(), is_request=is_request,
        source=source, model=kw.get("model"), raw=kw.get("raw"),
    )


class FakeClassifier:
    def __init__(self, result: Classification | None = None):
        self.result = result or make_classification()
        self.calls: list[EmailInput] = []

    def classify(self, email: EmailInput) -> Classification:
        self.calls.append(email)
        return self.result


class FakeGateway:
    logs_only = False

    def __init__(self):
        self.inbox: list[RawInbound] = []
        self.sent: list[OutboundEmail] = []
        self.processed: list[str] = []
        self.fail = False

    def fetch_new(self):
        out, self.inbox = self.inbox, []
        return out

    def mark_processed(self, gmail_id):
        self.processed.append(gmail_id)

    def send(self, msg: OutboundEmail) -> SendResult:
        if self.fail:
            raise RuntimeError("boom")
        self.sent.append(msg)
        return SendResult(message_id=f"<fake-{len(self.sent)}@test>", gmail_id=None, thread_id=msg.thread_id)
