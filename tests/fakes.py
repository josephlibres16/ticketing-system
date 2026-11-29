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
        self.fail_exc: Exception | None = None  # raised by send() / fetch_new() when set (e.g. RefreshError)
        self.failed_ids: set[str] = set()  # gmail ids parked via mark_failed
        self.found_sent: dict[str, SendResult] = {}  # message_id -> result find_sent() should report
        self.messages: dict[str, RawInbound] = {}  # gmail_id -> message for fetch_one()
        self.find_calls: list[str] = []
        self.send_attempts = 0  # counts every send() call, including failing ones

    def fetch_new(self):
        if self.fail_exc is not None:
            raise self.fail_exc
        out, self.inbox = [m for m in self.inbox if m.gmail_id not in self.failed_ids], []
        return out

    def mark_processed(self, gmail_id):
        self.processed.append(gmail_id)

    def mark_failed(self, gmail_id):
        self.failed_ids.add(gmail_id)

    def unmark_failed(self, gmail_id):
        self.failed_ids.discard(gmail_id)

    def fetch_one(self, gmail_id):
        return self.messages[gmail_id]

    def find_sent(self, message_id):
        self.find_calls.append(message_id)
        return self.found_sent.get(message_id)

    def send(self, msg: OutboundEmail) -> SendResult:
        self.send_attempts += 1
        if self.fail_exc is not None:
            raise self.fail_exc
        if self.fail:
            raise RuntimeError("boom")
        self.sent.append(msg)
        return SendResult(message_id=f"<fake-{len(self.sent)}@test>", gmail_id=None, thread_id=msg.thread_id)
