"""Local-only rules for moving mail out of INBOX. Never accept rules from a tool."""

import datetime as dt
import json
import os
import re
import tempfile
from pathlib import Path

from postalpuffin.content import clean, restricted_folder


def enabled(alias):
    return bool(alias) and alias in {
        a.strip() for a in os.getenv("POSTALPUFFIN_AUTO_MOVE", "").split(",")
    }


def eligible(name):
    if not name or clean(name, 180) != name or restricted_folder(name):
        return False
    return not any(
        part.strip().casefold()
        in {
            "inbox",
            "bulk",
            "draft",
            "drafts",
            "sent",
            "sent items",
            "sent mail",
            "outbox",
            "all mail",
            "brouillons",
            "envoyés",
            "éléments envoyés",
            "pourriel",
            "spam",
            "junk",
        }
        for part in re.split(r"[./\\:|>]+", name)
    )


def imap_targets(fs, configured):
    unsafe = {
        r"\trash",
        r"\junk",
        r"\spam",
        r"\sent",
        r"\drafts",
        r"\all",
        r"\flagged",
        r"\noselect",
        r"\nonexistent",
        r"\important",
    }
    return sorted(
        name
        for name, flags in fs.items()
        if eligible(name)
        and name.casefold() != configured.casefold()
        and not unsafe.intersection(flags)
    )


def gmail_targets(labels):
    return sorted(n for n, v in labels.items() if v["type"] == "user" and eligible(n))


def policy_file(base, key):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("Invalid account identifier")
    return base / "sorting" / (key + ".json")


def validate(names, limit, review):
    if not isinstance(names, list) or not all(isinstance(n, str) and eligible(n) for n in names):
        raise ValueError("Invalid destination")
    if type(limit) is not int or not 1 <= limit <= 500 or (review and review not in names):
        raise ValueError("Invalid policy")
    return {"folders": sorted(set(names)), "limit": limit, "review": review}


def save_policy(base, key, names, limit, review=""):
    rule = validate(names, limit, review)
    path = policy_file(base, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, delete=False, encoding="utf-8"
    ) as f:
        json.dump(rule, f, ensure_ascii=False)
    Path(f.name).replace(path)


def load_policy(base, key):
    try:
        p = json.loads(policy_file(base, key).read_text(encoding="utf-8"))
        return validate(p["folders"], p["limit"], p["review"])
    except OSError, ValueError, TypeError, KeyError:
        return validate([], 20, "")


def permissions(rule, targets):
    names = sorted(set(rule["folders"]).intersection(targets))
    return dict(
        destinations=names,
        revision=rule["review"] if rule["review"] in names else None,
        plafond_jour=rule["limit"],
    )


def reserve(db, key, limit, count):
    # Charge before the first write. Uncertain operations still count against the budget.
    today = dt.date.today().isoformat()
    with db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS move_budget(account TEXT, day TEXT, used INTEGER, PRIMARY KEY(account,day))"
        )
        db.execute("INSERT OR IGNORE INTO move_budget VALUES(?,?,0)", (key, today))
        change = db.execute(
            "UPDATE move_budget SET used=used+? WHERE account=? AND day=? AND used+?<=?",
            (count, key, today, count, limit),
        )
        if change.rowcount != 1:
            raise RuntimeError(
                "Plafond quotidien de classement dépassé. Aucun déplacement pour ce lot."
            )


def authorize(db, key, policy, targets, source, destination, count, motif, simulation=False):
    if (
        not policy
        or source != "INBOX"
        or destination not in permissions(policy, targets)["destinations"]
    ):
        raise RuntimeError(
            "Classement refusé. Seuls les dossiers existants autorisés depuis INBOX sont admis."
        )
    if not isinstance(motif, str) or not clean(motif, 200) or not 1 <= count <= 20:
        raise RuntimeError("Indiquez un motif et sélectionnez 1 à 20 messages.")
    if simulation:
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='move_budget'"
        ).fetchone():
            row = db.execute(
                "SELECT used FROM move_budget WHERE account=? AND day=?",
                (key, dt.date.today().isoformat()),
            ).fetchone()
            count += row[0] if row else 0
        if count > policy["limit"]:
            raise RuntimeError("Plafond quotidien de classement dépassé.")
    else:
        reserve(db, key, policy["limit"], count)
    return dict(automatique=True, motif=clean(motif, 200))
