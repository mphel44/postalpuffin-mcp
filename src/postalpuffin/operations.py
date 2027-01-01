"""Common mailbox actions. Credentials and endpoints come from the local client."""

import base64
import os
import re
import smtplib
import ssl
from collections import Counter
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, make_msgid, parseaddr

from postalpuffin.content import WARNING, clean
from postalpuffin.imap import ensure, folders, headers, ok, quote, select, wire
from postalpuffin.routing import imap_targets

MIB = 1024**2


def survey(mail, action, p):
    params = p.copy()
    if action == "rechercher_multi":
        names = params.pop("dossiers")
        ensure(
            1 <= len(names) <= 10
            and len(set(names)) == len(names)
            and len(names) * params.get("nombre", 10) <= 100,
            "Maximum 10 dossiers distincts et 100 résultats.",
        )
        return [mail.run("rechercher", dossier=name, **params) for name in names]
    by = params.pop("par", "domaine")
    counts = Counter()
    for _ in range(1 if mail.gmail else 20):
        page = mail.run("rechercher", nombre=100, **params)
        for msg in page["messages"]:
            address = msg["From"].split(" — ", 1)[0].lower()
            key = address.split("@")[-1] if by == "domaine" else address
            counts[key if "@" in address else "inconnu"] += 1
        params["curseur"] = page["curseur_suivant"]
        if not params["curseur"]:
            break
    return dict(
        total=sum(counts.values()),
        groupes=dict(counts.most_common()),
        tronque=page["tronque"],
        curseur_suivant=params["curseur"],
        avertissement=WARNING,
    )


def recorded(mail, op, fn, **details):
    entry = dict(operation=op, autonome=mail.autonomous, etat="à vérifier", **details)
    ref = mail.save("lot", entry)
    try:
        result = fn()
    except Exception as exc:
        return dict(
            lot=ref,
            etat="à vérifier",
            code="INCERTAIN",
            erreur=str(exc)
            if type(exc) is RuntimeError
            else "Vérifier chez le fournisseur avant toute répétition.",
        )
    entry["etat"] = "accepté"
    mail.save("lot", entry, ref)
    return dict(lot=ref, etat="accepté", **(result or {}))


def catalog(mail):
    if mail.gmail:
        return {x["name"]: x for x in mail.request("labels")["labels"]}
    return folders(mail.c)


def manage(mail, p):
    fs = catalog(mail)
    name = p["nom"]
    op = p["operation"]
    new = p.get("nouveau_nom", "") if op == "renommer" else name
    ensure(op in {"creer", "supprimer", "renommer"}, "Action inconnue.")
    if op != "creer":
        allowed = (
            [n for n in fs if fs[n]["type"] == "user"]
            if mail.gmail
            else imap_targets(fs, mail.profile.get("corbeille", ""))
        )
        ensure(name in allowed, "Dossier absent ou protégé.")
    if op != "supprimer":
        ensure(
            re.fullmatch(r"[\w -]{1,60}", new)
            and new.strip() == new
            and new.casefold() not in {n.casefold() for n in fs},
            "Nom invalide ou utilisé.",
        )
    if not mail.approve_operation(f"{op} · {name} → {new}"):
        return {"etat": "annulé"}
    if op == "supprimer":
        if mail.gmail:
            ensure(
                not mail.request(
                    "messages",
                    {"labelIds": fs[name]["id"], "includeSpamTrash": "true", "maxResults": 1},
                ).get("messages"),
                "Libellé non vide.",
            )
        else:
            ensure(
                ok(mail.c.select(quote(wire(name)), readonly=True))[0] == b"0", "Dossier non vide."
            )
            ok(mail.c.unselect())

    def change():
        if mail.gmail:
            if op == "creer":
                mail.request("labels", body={"name": name})
            else:
                path = "labels/" + fs[name]["id"]
                response = (
                    mail.c.delete(path)
                    if op == "supprimer"
                    else mail.c.patch(path, json={"name": new})
                )
                response.raise_for_status()
        elif op == "creer":
            ok(mail.c.create(quote(wire(name))))
        elif op == "renommer":
            ok(mail.c.rename(quote(wire(name)), quote(wire(new))))
        else:
            ok(mail.c.delete(quote(wire(name))))

    return recorded(mail, op, change, source=name, destination=new)


def selection(mail, p, ids, write=False):
    listing = mail.load(p["liste"], "liste")
    ensure(
        1 <= len(ids) <= 20
        and len(set(ids)) == len(ids)
        and all(str(i) in listing["ids"] for i in ids),
        "Sélection invalide.",
    )
    src = listing["src"]
    if mail.gmail:
        data = {}
        for i in ids:
            row = listing["ids"][str(i)]
            info, flags, size = mail.meta(row["mid"])
            ensure(flags == row["flags"] and (not src or src in flags), "Message modifié.")
            data[i] = dict(info, mid=row["mid"], flags=flags, size=size)
    else:
        ensure(select(mail.c, src, write) == listing["v"], "Dossier modifié.")
        data = headers(mail.c, ids)
        ensure(all(data[i]["empreinte"] == listing["ids"][str(i)] for i in ids), "Message modifié.")
    return src, data


def original(mail, p):
    uid = p["uid"]
    src, data = selection(mail, p, [uid])
    info = data[uid]
    ensure(mail.approve_read(src, uid, info), "Lecture annulée.")
    mail.load(p["liste"], "liste")
    if mail.gmail:
        ensure(0 < info["size"] <= 8 * MIB, "Message supérieur à 8 Mio.")
        raw = base64.urlsafe_b64decode(
            mail.request("messages/" + info["mid"], {"format": "raw"})["raw"] + "==="
        )
    else:
        rows = ok(mail.c.uid("FETCH", str(uid), "(UID BODY.PEEK[]<0.8388609>)"))
        literals = [r for r in rows if isinstance(r, tuple)]
        ensure(
            len(literals) == 1
            and re.findall(
                rb"\bUID +(\d+)", b" ".join(r[0] if isinstance(r, tuple) else r for r in rows if r)
            )
            == [str(uid).encode()],
            "Message inattendu.",
        )
        raw = literals[0][1]
    ensure(len(raw) <= 8 * MIB, "Message supérieur à 8 Mio.")
    return BytesParser(policy=policy.default).parsebytes(raw), raw


def attachments(mail, p):
    msg, _ = original(mail, p)
    number = p.get("numero", 0)
    files = []
    for part in msg.walk():
        if not part.get_filename() and part.get_content_disposition() != "attachment":
            continue
        blob = part.get_payload(decode=True)
        if blob is None:
            blob = part.as_bytes()
        files.append(
            dict(
                numero=len(files) + 1,
                nom=clean(part.get_filename() or "piece"),
                type=part.get_content_type(),
                octets=len(blob),
            )
        )
        if number == len(files):
            ensure(len(blob) <= 2 * MIB, "Pièce supérieure à 2 Mio.")
            return dict(**files[-1], base64=base64.b64encode(blob).decode(), avertissement=WARNING)
    ensure(number == 0, "Pièce absente.")
    return dict(pieces=files, avertissement=WARNING)


def special(fs, flag, explicit=""):
    if explicit:
        ensure(explicit in fs, "Dossier absent.")
        return explicit
    choices = [n for n in fs if flag in fs[n]]
    ensure(len(choices) == 1, "Précisez le dossier de destination.")
    return choices[0]


def compose(mail, p):
    op = p["operation"]
    ensure(op in {"envoyer", "brouillon", "transferer", "repondre"}, "Action inconnue.")
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = mail.profile["adresse"]
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    subject = p.get("objet", "")
    to = p.get("destinataires") or []
    msg.set_content(p["texte"])
    if op in {"repondre", "transferer"}:
        old, raw = original(mail, p)
        if op == "repondre":
            to = to or [parseaddr(str(old.get("Reply-To") or old["From"]))[1]]
            if old["Message-ID"]:
                msg["In-Reply-To"] = old["Message-ID"]
                msg["References"] = (
                    str(old.get("References", "")) + " " + str(old["Message-ID"])
                ).strip()
            subject = subject or "Re: " + str(old.get("Subject", ""))
        else:
            msg.add_attachment(
                raw, maintype="application", subtype="octet-stream", filename="original.eml"
            )
            subject = subject or "Fwd: " + str(old.get("Subject", ""))
    msg["Subject"] = subject
    recipients = []
    for field, addresses in [("To", to), ("Cc", p.get("cc")), ("Bcc", p.get("cci"))]:
        if addresses:
            parsed = [Address(addr_spec=a) for a in addresses]
            ensure(all(a.domain and a.username for a in parsed), "Adresse invalide.")
            msg[field] = parsed
            recipients.extend(addresses)
    ensure(recipients or op == "brouillon", "Destinataire requis.")
    total = 0
    names = []
    for item in p.get("pieces") or []:
        blob = base64.b64decode(item["base64"], validate=True)
        total += len(blob)
        ensure(total <= 2 * MIB, "Pièces supérieures à 2 Mio.")
        names.append(item["nom"])
        msg.add_attachment(
            blob, maintype="application", subtype="octet-stream", filename=item["nom"]
        )
    summary = f"{op} · {', '.join(recipients)}\n{subject}\n{', '.join(names)}\n{p['texte'][:500]}"
    if op == "transferer":
        summary += "\nOriginal complet en pièce jointe : " + clean(str(old.get("Subject", "")))
    if not mail.approve_operation(summary):
        return {"etat": "annulé"}
    draft = op == "brouillon"
    if not mail.gmail:
        if draft:
            folder = special(catalog(mail), r"\drafts", p.get("dossier_brouillons"))
        else:
            host = os.getenv("POSTALPUFFIN_SMTP_" + mail.profile["nom"].upper())
            ensure(host, "Configurez POSTALPUFFIN_SMTP_<ALIAS> localement.")

    def submit():
        if mail.gmail:
            body = {"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}
            result = (
                mail.request("drafts", body={"message": body})
                if draft
                else mail.request("messages/send", body=body)
            )
            return {"id": result["id"]}
        if draft:
            ok(mail.c.append(quote(wire(folder)), r"(\Draft \Seen)", None, msg.as_bytes()))
        else:
            with smtplib.SMTP_SSL(
                host, 465, context=ssl.create_default_context(), timeout=25
            ) as smtp:
                smtp.login(mail.profile["adresse"], mail.password)
                refused = smtp.send_message(msg)
                ensure(not refused, "Envoi partiel. Vérifiez les destinataires.")

    return recorded(mail, op, submit, message_id=str(msg["Message-ID"]))


def modify(mail, p):
    op = p["operation"]
    ids = p["uids"]
    src, data = selection(mail, p, ids)
    fs = catalog(mail)
    dest = p.get("destination", "")
    flags = {
        "lu": ("UNREAD", False),
        "non_lu": ("UNREAD", True),
        "favori": ("STARRED", True),
        "retirer_favori": ("STARRED", False),
    }
    purge = op == "supprimer_definitivement"
    if mail.gmail:
        ensure(all("DRAFT" not in h["flags"] for h in data.values()), "Brouillon protégé.")
        if op in {"ajouter_libelle", "retirer_libelle"}:
            ensure(fs.get(dest, {}).get("type") == "user", "Libellé personnel requis.")
            flags[op] = (fs[dest]["id"], op == "ajouter_libelle")
        if op == "archiver":
            flags[op] = ("INBOX", False)
        if op == "spam":
            flags[op] = ("SPAM", True)
        if op == "restaurer":
            ensure(src in {"TRASH", "SPAM", ""}, "Source invalide.")
        if purge:
            ensure(src == "TRASH", "Sélectionnez la corbeille.")
        ensure(op in flags or purge or op == "restaurer", "Action inconnue.")
    else:
        trash = [n for n in fs if r"\trash" in fs[n]] or [mail.profile.get("corbeille")]
        if purge:
            ensure(trash == [src] and src != "INBOX", "Sélectionnez la corbeille.")
            caps = ok(mail.c.capability())[0].upper().split()
            ensure(b"UIDPLUS" in caps or b"IMAP4REV2" in caps, "UID EXPUNGE indisponible.")
        elif op not in flags:
            if op == "restaurer":
                ensure(
                    src in trash or r"\junk" in fs[src] or r"\spam" in fs[src], "Source invalide."
                )
                dest = "INBOX"
            else:
                ensure(op in {"archiver", "spam"}, "Action non prise en charge.")
                dest = special(fs, r"\archive" if op == "archiver" else r"\junk", dest)
                ensure(dest not in trash and src not in trash, "Corbeille réservée.")
            return mail.run("deplacer", liste=p["liste"], uids=ids, destination=dest, special=op)
    summary = f"{op} · {src} · {dest}\n" + "\n".join(
        f"#{i} {h['From']} {h['Subject']}" for i, h in data.items()
    )
    if not mail.approve_operation(summary):
        return {"etat": "annulé"}
    selection(mail, p, ids, write=True)

    def change():
        if mail.gmail:
            for h in data.values():
                path = "messages/" + h["mid"]
                if purge:
                    response = mail.c.delete(path)
                    ensure(
                        response.status_code != 403,
                        "Suppression refusée. Vérifiez le droit Gmail complet.",
                    )
                    response.raise_for_status()
                    continue
                add, remove = [], []
                if op == "restaurer":
                    if src == "TRASH":
                        mail.request(path + "/untrash", body={})
                    add = ["INBOX"]
                    if src in {"SPAM", "TRASH"}:
                        remove = ["SPAM"]
                else:
                    flag, on = flags[op]
                    (add if on else remove).append(flag)
                    if op == "spam":
                        remove.append("INBOX")
                mail.request(path + "/modify", body={"addLabelIds": add, "removeLabelIds": remove})
                actual = set(mail.meta(h["mid"])[1])
                ensure(
                    set(add) <= actual and not actual.intersection(remove), "Libellés à vérifier."
                )
        else:
            seq = ",".join(map(str, ids))
            if purge:
                ok(mail.c.uid("STORE", seq, "+FLAGS.SILENT", r"(\Deleted)"))
                ok(mail.c.uid("EXPUNGE", seq))
            else:
                flag = r"\Seen" if op in {"lu", "non_lu"} else r"\Flagged"
                mode = "+" if op in {"lu", "favori"} else "-"
                ok(mail.c.uid("STORE", seq, mode + "FLAGS.SILENT", "(" + flag + ")"))
        return {"nombre": len(ids)}

    return recorded(mail, op, change, source=src, destination=dest, uids=ids)


def operate(mail, action, p):
    handlers = {
        "modifier": modify,
        "gerer_dossier": manage,
        "rediger": compose,
        "pieces_jointes": attachments,
    }
    ensure(action in handlers, "Commande inconnue.")
    return handlers[action](mail, p)
