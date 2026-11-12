from app.classifier.base import EmailInput
from app.classifier.keyword import KeywordClassifier, has_clear_winner


def run(subject, body=""):
    return KeywordClassifier().classify(EmailInput(subject=subject, body=body, sender="a@example.com"))


def test_clear_it():
    c = run("VPN down", "My password reset fails with an error")
    assert c.department == "IT" and c.source == "keyword"
    assert c.department_confidence >= 0.7


def test_clear_hr():
    assert run("Vacation request", "Please approve my leave and attendance").department == "HR"


def test_clear_fin():
    assert run("Reimbursement", "receipt and invoice attached").department == "FIN"


def test_no_hits_is_unclear():
    c = run("Hello", "nothing relevant here")
    assert c.department == "UNCLEAR" and c.department_confidence == 0.0


def test_tie_is_unclear_040():
    c = run("", "laptop onboarding")
    assert c.department == "UNCLEAR" and c.department_confidence == 0.40


def test_subject_counts_double():
    # one IT keyword in subject (2) beats one HR keyword in body (1)
    c = run("vpn", "leave")
    assert c.department == "IT"
    assert c.raw["scores"]["IT"] == 2 and c.raw["scores"]["HR"] == 1


def test_confidence_formula():
    c = run("", "vpn network")  # top=2 second=0 -> 0.45+0.2+0.15
    assert abs(c.department_confidence - 0.80) < 1e-6
    assert run("", "vpn network access error").department_confidence == 0.85  # capped


def test_plural_and_word_boundary():
    assert run("", "two printers broken").raw["scores"]["IT"] == 1
    assert run("", "the compound").raw["scores"]["FIN"] == 0  # 'po' must not match inside words


def test_clear_winner_helper():
    assert has_clear_winner(run("", "vpn network"))
    assert not has_clear_winner(run("", "vpn"))
    assert not has_clear_winner(run("", "laptop onboarding"))


def test_priority_rules():
    assert run("", "system down for everyone").priority == "urgent"
    assert run("", "I am locked out").priority == "high"
    assert run("", "need it by eod").priority == "high"
    assert run("", "just a question").priority == "low"
    assert run("", "plain text").priority == "medium"
    assert run("", "x").priority_confidence == 0.6
