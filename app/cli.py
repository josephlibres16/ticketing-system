"""CLI: seed | ingest <eml...> | poll | escalate  (eval arrives on Day 4)."""
from __future__ import annotations

import argparse
import glob
import logging
import sys
from collections import Counter
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.classifier.factory import get_classifier
from app.config import get_settings
from app.db import SessionLocal
from app.mail.factory import get_gateway
from app.models import Department, EmailLog, User
from app.security import hash_password
from app.services import intake, outbox

DEPARTMENTS = (("IT", "Information Technology"), ("HR", "Human Resources"), ("FIN", "Finance"))
MIN_PROD_SEED_PASSWORD = 12


class SeedConfigError(RuntimeError):
    pass


def seed(db: Session) -> dict:
    settings = get_settings()
    password = settings.SEED_DEFAULT_PASSWORD.get_secret_value()
    # Seeding runs on every Render deploy; never create public accounts with a default/weak password.
    if settings.APP_ENV != "dev" and (password == "change-me" or len(password) < MIN_PROD_SEED_PASSWORD):
        raise SeedConfigError(
            f"refusing to seed in {settings.APP_ENV}: SEED_DEFAULT_PASSWORD must be set "
            f"and at least {MIN_PROD_SEED_PASSWORD} characters"
        )
    created = {"departments": 0, "users": 0, "passwords_reset": 0}
    reset = settings.SEED_RESET_PASSWORDS

    depts: dict[str, Department] = {}
    for code, name in DEPARTMENTS:
        d = db.scalar(select(Department).where(Department.code == code))
        if d is None:
            d = Department(code=code, name=name)
            db.add(d)
            created["departments"] += 1
        depts[code] = d
    db.flush()

    def ensure_user(email: str, name: str, role: str, dept: Department | None) -> User:
        email = email.lower()
        u = db.scalar(select(User).where(User.email == email))
        if u is None:
            u = User(
                email=email, name=name, password_hash=hash_password(password),
                role=role, department_id=dept.id if dept else None, is_active=True,
            )
            db.add(u)
            db.flush()
            created["users"] += 1
        elif reset:
            # Only the seeded demo accounts pass through here; admin-created users are never touched.
            u.password_hash = hash_password(password)
            created["passwords_reset"] += 1
        return u

    ensure_user(settings.SEED_ADMIN_EMAIL, "Admin", "admin", None)
    for code, d in depts.items():
        low = code.lower()
        lead = ensure_user(f"{low}.lead@example.com", f"{code} Lead", "lead", d)
        ensure_user(f"{low}.agent1@example.com", f"{code} Agent 1", "agent", d)
        ensure_user(f"{low}.agent2@example.com", f"{code} Agent 2", "agent", d)
        if d.lead_user_id is None:
            d.lead_user_id = lead.id
    db.commit()
    return created


def expand_paths(patterns: list[str]) -> list[Path]:
    """Expand globs ourselves (PowerShell does not) and return unique files in sorted order."""
    found: set[str] = set()
    for pat in patterns:
        matches = glob.glob(pat, recursive=True)
        if not matches and Path(pat).exists():
            matches = [pat]
        for m in matches:
            if Path(m).is_file():
                found.add(str(Path(m)))
    return [Path(f) for f in sorted(found)]


def ingest(db: Session, patterns: list[str]) -> Counter:
    settings = get_settings()
    classifier = get_classifier(settings)
    gateway = get_gateway(settings)
    counts: Counter = Counter()
    files = expand_paths(patterns)
    if not files:
        print("no files matched", file=sys.stderr)
    for f in files:
        try:
            res = intake.process_inbound(db, f.read_bytes(), classifier, gateway)
            outbox.send_pending(db, gateway)
        except Exception as exc:  # keep going on a bad file
            db.rollback()
            counts["error"] += 1
            print(f"{f.name}: ERROR {type(exc).__name__}: {exc}")
            continue
        counts[res.action] += 1
        t = res.ticket
        if t is None:
            print(f"{f.name}: {res.action}" + (f" ({res.reason})" if res.reason else ""))
        else:
            dept = db.get(Department, t.department_id).code if t.department_id else "TRIAGE"
            conf = f"{t.classifier_confidence:.2f}" if t.classifier_confidence is not None else "-"
            print(f"{f.name}: {res.action} {t.number} {dept} {t.priority} conf={conf}")
    logged = db.scalar(
        select(func.count(EmailLog.id)).where(
            EmailLog.direction == "outbound", EmailLog.kind == "auto_reply", EmailLog.status == "logged"
        )
    )
    print(
        "summary: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        + f" | auto-replies logged (total in DB)={logged}"
    )
    return counts


def run_eval(
    backend: str,
    file: str | None,
    threshold: float | None,
    *,
    model: str | None = None,
    compare: str | None = None,
    effort: str | None = None,
    split: str = "all",
    tag: str | None = None,
    out: str | None = None,
) -> int:
    import json
    import time

    from app import evaluation
    from app.classifier.keyword import KeywordClassifier
    from app.classifier.llm import ClaudeClassifier, FallbackClassifier
    from app.classifier.prompt import PROMPT_HASH, PROMPT_VERSION

    settings = get_settings()
    path = Path(file) if file else evaluation.DEFAULT_FILE
    try:
        items = evaluation.load_labeled(path, split=split, tag=tag)
    except (OSError, ValueError) as exc:
        print(f"eval: {exc}", file=sys.stderr)
        return 1
    if not items:
        print("eval: no rows match --split/--tag", file=sys.stderr)
        return 1
    models = [m.strip() for m in compare.split(",") if m.strip()] if compare else []
    if models:
        backend = "llm"
    th = settings.CLASSIFIER_CONFIDENCE_THRESHOLD if threshold is None else threshold
    effort = (effort or settings.CLASSIFIER_EFFORT).lower()
    meta = {
        "effort": effort, "split": split, "tag": tag, "date": time.strftime("%Y-%m-%d"),
        "prompt_version": PROMPT_VERSION, "prompt_hash": PROMPT_HASH,
    }

    if backend == "llm":
        api_key = settings.ANTHROPIC_API_KEY.get_secret_value().strip()
        if not api_key:
            print("eval: --backend llm needs ANTHROPIC_API_KEY (use --backend keyword to run offline)", file=sys.stderr)
            return 2
        run_models = models or [model or settings.CLASSIFIER_MODEL]
        results: dict[str, dict] = {}
        for m in run_models:
            # breaker=False: one bad stretch must not silently turn the rest of the run into keywords
            clf = FallbackClassifier(
                ClaudeClassifier(api_key=api_key, model=m, effort=effort), KeywordClassifier(), breaker=False
            )
            results[m] = evaluation.evaluate(items, clf, th)
    else:
        results = {"keyword": evaluation.evaluate(items, KeywordClassifier(), th)}
        run_models = ["keyword"]

    if models:
        print(evaluation.format_compare(results, meta))
    for m, res in results.items():
        if models:
            print()
        print(evaluation.format_report(res, backend, str(path), {**meta, "model": None if m == "keyword" else m}))
    if out:
        payload = {
            m: {"meta": {**meta, "model": None if m == "keyword" else m, "threshold": th, "backend": backend},
                "headline": evaluation.headline(r), "predictions": r["predictions"]}
            for m, r in results.items()
        }
        Path(out).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed", help="create departments and users (idempotent)")
    p_ing = sub.add_parser("ingest", help="ingest .eml files (globs accepted)")
    p_ing.add_argument("paths", nargs="+")
    p_ing.add_argument("-v", "--verbose", action="store_true", help="log outbound mail")
    sub.add_parser("poll", help="fetch new mail, run intake, send pending outbox (one pass)")
    sub.add_parser("escalate", help="run escalation rules E1-E5, send pending outbox (one pass)")
    p_eval = sub.add_parser("eval", help="evaluate the classifier on a labeled JSONL file")
    p_eval.add_argument("--backend", choices=("keyword", "llm"), default="keyword")
    p_eval.add_argument("--file", default=None, help="labeled JSONL (default samples/eval/labeled.jsonl)")
    p_eval.add_argument("--threshold", type=float, default=None, help="override CLASSIFIER_CONFIDENCE_THRESHOLD")
    p_eval.add_argument("--model", default=None, help="override CLASSIFIER_MODEL for this run (implies llm backend use)")
    p_eval.add_argument("--compare", default=None, help="comma-separated model ids, e.g. claude-haiku-5-5,claude-sonnet-5-5")
    p_eval.add_argument("--effort", choices=("low", "medium", "high"), default=None, help="output_config effort (default CLASSIFIER_EFFORT)")
    p_eval.add_argument("--split", choices=("dev", "test", "all"), default="all", help="dataset split (prompt changes may only be judged on dev)")
    p_eval.add_argument("--tag", default=None, help="only rows carrying this tag, e.g. v1")
    p_eval.add_argument("--out", default=None, help="write per-row predictions and headline numbers to this JSON file")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO if getattr(args, "verbose", False) else logging.WARNING)
    if args.cmd == "eval":
        backend = "llm" if (args.model and args.backend == "keyword") else args.backend
        return run_eval(
            backend, args.file, args.threshold, model=args.model, compare=args.compare,
            effort=args.effort, split=args.split, tag=args.tag, out=args.out,
        )
    if args.cmd in ("poll", "escalate"):
        from app.scheduler import run_tick

        result = run_tick(args.cmd)
        print(f"{args.cmd}: " + ", ".join(f"{k}={v}" for k, v in sorted(result.items())))
        return 1 if "error" in result else 0
    with SessionLocal() as db:
        if args.cmd == "seed":
            try:
                c = seed(db)
            except SeedConfigError as exc:
                print(f"seed: {exc}", file=sys.stderr)
                return 1
            print(
                f"seeded: {c['departments']} departments, {c['users']} users created, "
                f"{c['passwords_reset']} passwords reset"
            )
            if c["passwords_reset"]:
                print("seed: SEED_RESET_PASSWORDS is on; remove it in Render once you can log in")
        elif args.cmd == "ingest":
            ingest(db, args.paths)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
