from app.classifier.base import EmailInput
from app.classifier.keyword import KeywordClassifier
from app.classifier.policy import apply_policy
from tests.fakes import make_classification

LONG = "This is a sufficiently long body of text for the request."


def email(subject="Subject here", body=LONG):
    return EmailInput(subject=subject, body=body, sender="a@example.com")


def decide(c, e=None, kw=None, threshold=0.70):
    e = e or email()
    return apply_policy(c, kw if kw is not None else KeywordClassifier().classify(e), e, threshold)


def test_confident_routed():
    d = decide(make_classification("IT", 0.95))
    assert d.department_code == "IT" and not d.needs_triage and d.confidence == 0.95


def test_unclear_goes_to_triage():
    d = decide(make_classification("UNCLEAR", 0.9))
    assert d.needs_triage and d.department_code is None and d.confidence == 0.0
    assert d.triage_reason


def test_not_a_request_goes_to_triage():
    assert decide(make_classification("IT", 0.9, is_request=False)).needs_triage


def test_thin_evidence_caps_at_050():
    d = decide(make_classification("IT", 0.95), email("hi", "help"))
    assert d.confidence == 0.50 and d.needs_triage


def test_keyword_disagreement_penalty():
    e = email("vpn", "network access error on my machine")  # keyword clear winner IT
    d = decide(make_classification("HR", 0.90), e)
    assert d.confidence == 0.72 and not d.needs_triage
    d = decide(make_classification("HR", 0.85), e)
    assert d.confidence == 0.68 and d.needs_triage


def test_keyword_agreement_no_change():
    e = email("vpn", "network access error on my machine")
    assert decide(make_classification("IT", 0.90), e).confidence == 0.90


def test_keyword_weak_signal_no_penalty():
    e = email("vpn", "some long enough plain text body")  # IT only 3 pts? subject vpn=2 -> clear
    kw = KeywordClassifier().classify(email("", "vpn and some long enough text here"))  # 1 hit, not clear
    assert decide(make_classification("HR", 0.90), e, kw=kw).confidence == 0.90


def test_threshold_boundary():
    assert decide(make_classification("IT", 0.70)).needs_triage is False
    assert decide(make_classification("IT", 0.69)).needs_triage is True


def test_keyword_primary_skips_cross_check():
    e = email("vpn", "network access error on my machine")
    kw = KeywordClassifier().classify(e)
    d = apply_policy(kw, kw, e, 0.70)
    assert d.department_code == "IT" and d.confidence == kw.department_confidence


def test_priority_low_confidence_goes_medium():
    assert decide(make_classification("IT", 0.9, priority="low", pconf=0.5)).priority == "medium"


def test_priority_floor_hard_impact():
    e = email("Locked out", "I am locked out of my machine and cannot work today.")
    assert decide(make_classification("IT", 0.9, priority="low", pconf=0.9), e).priority == "high"


def test_urgent_downgrade_when_unsure():
    assert decide(make_classification("IT", 0.9, priority="urgent", pconf=0.74)).priority == "high"
    assert decide(make_classification("IT", 0.9, priority="urgent", pconf=0.75)).priority == "urgent"


def test_priority_never_causes_triage():
    d = decide(make_classification("IT", 0.9, priority="urgent", pconf=0.1))
    assert not d.needs_triage

