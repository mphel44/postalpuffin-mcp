import base64
import datetime as dt
import hashlib
import json
import re
import secrets
import time

from postalpuffin import routing
from postalpuffin.content import WARNING, clean, excerpt, restricted_folder, safe_headers


def ok(reply):
    if reply[0] != "OK":
        raise RuntimeError("Le serveur a refusé cette opération.")
    return reply[1]


def ensure(cond, msg):
    if not cond:
        raise RuntimeError(msg)


def quote(s):
    ensure(not re.search(r"[\x00-\x1f\x7f]", s), "Caractère interdit.")
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def wire(s):
    def enc(m):
        return (
            "&"
            + base64.b64encode(m[0].encode("utf-16be")).decode().rstrip("=").replace("/", ",")
            + "-"
        )

    return re.sub(r"[^\x20-\x7e]+", enc, s.replace("&", "&-"))


def human(s):
    def dec(m):
        return base64.b64decode(m[1].replace(",", "/") + "===").decode("utf-16be") if m[1] else "&"

    return re.sub(r"&([A-Za-z0-9+,]*)-", dec, s)


def datearg(s):
    d = dt.date.fromisoformat(s)
    return f"{d.day:02}-{('Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec').split()[d.month - 1]}-{d.year}"


def folders(c):
    result = {}
    for row in ok(c.list()):
        if not row:
            continue
        if isinstance(row, tuple):
            row = row[0].rsplit(b" ", 1)[0] + b" " + row[1]
        m = re.fullmatch(rb'\((.*?)\) (?:NIL|"(?:\\.|[^"])*") (.+)', row)
        if not m or b"\\noselect" in m[1].lower().split():
            continue
        raw = m[2].decode("ascii")
        if raw.startswith('"'):
            raw = re.sub(r"\\(.)", r"\1", raw[1:-1])
        name = human(raw)
        if name.upper() == "INBOX":
            name = "INBOX"
        ensure(wire(name) == raw or name == "INBOX", "Encodage de dossier non pris en charge.")
        result[name] = m[1].decode("ascii").lower().split()
    return result


def headers(c, ids, extended=True):
    result = {}
    for start in range(0, len(ids), 30):
        seq = ",".join(map(str, ids[start : start + 30]))
        rows = ok(
            c.uid(
                "FETCH",
                seq,
                "(UID FLAGS BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID LIST-ID LIST-UNSUBSCRIBE TO CC REPLY-TO)])"
                if extended
                else "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID LIST-ID LIST-UNSUBSCRIBE)])",
            )
        )
        for index, row in enumerate(rows):
            if not isinstance(row, tuple):
                continue
            tail = (
                rows[index + 1]
                if index + 1 < len(rows) and isinstance(rows[index + 1], bytes)
                else b""
            )
            match = re.search(rb"\bUID +(\d+)", row[0] + b" " + tail)
            if not match:
                continue
            uid = int(match[1])
            ensure(uid not in result, "Réponse IMAP ambiguë.")
            result[uid] = safe_headers(row[1])
            flags = re.search(rb"\bFLAGS \(([^)]*)\)", row[0] + b" " + tail)
            if flags:
                values = flags[1].lower().split()
                result[uid].update(lu=rb"\seen" in values, favori=rb"\flagged" in values)
            result[uid]["empreinte"] = hashlib.sha256(row[1]).hexdigest()
    ensure(set(result) == set(ids), "Messages modifiés ou indisponibles. Relancez la recherche.")
    return result


def select(c, folder, write=False):
    ok(c.select(quote(wire(folder)), readonly=not write))
    return int(c.response("UIDVALIDITY")[1][0])


def search(c, *args):
    rows = ok(c.uid("SEARCH", None, *args))
    ensure(rows and all(isinstance(row, bytes) for row in rows), "Réponse SEARCH incomplète.")
    values = [int(i) for row in rows for i in row.split()]
    ensure(all(i > 0 for i in values), "UID invalide.")
    return sorted(set(values))


class Mail:
    autonomous = False
    gmail = False
    password = None

    def dispatch(self, action, p):
        from postalpuffin.operations import operate, survey

        if action in {"compter", "rechercher_multi"}:
            return survey(self, action, p)
        if action == "classer" and self.autonomous:
            action = "deplacer"
        if action in {
            "dossiers",
            "annuler",
            "lire",
            "corbeille",
            "classer",
            "deplacer",
            "rechercher",
        }:
            result = self.run(action, **p)
            if action == "dossiers":
                result["autonome"] = self.autonomous
            return result
        return operate(self, action, p)

    def cursor(self, p, source):
        filters = {k: v for k, v in p.items() if v and k not in {"curseur", "nombre", "decalage"}}
        state = dict(source=source, filters=filters)
        if p.get("curseur"):
            old = self.load(p["curseur"], "curseur")
            ensure(
                not p.get("decalage") and old["source"] == source and old["filters"] == filters,
                "Curseur incompatible avec cette recherche.",
            )
            return old
        return state

    def __init__(self, c, profile, account, db, confirm, approve_read=None):
        self.rule_loader = lambda: routing.validate([], 20, "")
        self.approve_read = approve_read
        self.c, self.profile, self.account, self.db, self.confirm = c, profile, account, db, confirm
        db.execute(
            "CREATE TABLE IF NOT EXISTS journal(id TEXT PRIMARY KEY, compte TEXT, genre TEXT, t INTEGER, data TEXT)"
        )
        db.execute(
            "DELETE FROM journal WHERE genre IN ('liste','curseur') AND t<?", (time.time() - 900,)
        )
        db.commit()

    def save(self, genre, data, ident=None):
        ident = ident or secrets.token_hex(10)
        self.db.execute(
            "INSERT OR REPLACE INTO journal VALUES(?,?,?,?,?)",
            (ident, self.account, genre, int(time.time()), json.dumps(data)),
        )
        self.db.commit()
        return ident

    def load(self, ident, genre):
        row = self.db.execute(
            "SELECT data,t FROM journal WHERE compte=? AND id=? AND genre=?",
            (self.account, ident, genre),
        ).fetchone()
        ensure(
            row and (genre not in ("liste", "curseur") or time.time() - row[1] < 900),
            "Référence inconnue, expirée ou autre compte.",
        )
        return json.loads(row[0])

    def history(self, nombre=20, decalage=0):
        ensure(1 <= nombre <= 100 and decalage >= 0, "Pagination invalide.")
        rows = self.db.execute(
            "SELECT id,t,data FROM journal WHERE compte=? AND genre='lot' ORDER BY rowid DESC LIMIT ? OFFSET ?",
            (self.account, nombre, decalage),
        )
        result = []
        for i, t, d in rows:
            data = json.loads(d)
            if "changements" in data:
                data["uids"] = list(data.pop("changements"))
            else:
                data["uids_destination"] = list(data.pop("nouveaux", {}))
            result.append(dict(lot=i, date=dt.datetime.fromtimestamp(t).isoformat(), **data))
        return result

    def run(self, action, **p):
        c = self.c
        if action == "historique":
            return self.history(**p)
        fs = folders(c)
        trash = [f for f in fs if "\\trash" in fs[f]]
        configured = self.profile.get("corbeille", "")
        if not trash and configured in fs and configured.upper() != "INBOX":
            trash = [configured]
        reserved = {
            name.casefold()
            for name, flags in fs.items()
            if "\\junk" in flags or "\\trash" in flags or "\\spam" in flags
        }
        reserved.update(name.casefold() for name in trash)

        def protected(name):
            return name.casefold() in reserved or restricted_folder(name)

        targets = routing.imap_targets(fs, configured)
        if action == "dossiers":
            return dict(
                dossiers=list(fs),
                eligibles=targets,
                classement=routing.permissions(self.rule_loader(), targets),
                corbeilles=trash,
                move=b"MOVE" in ok(c.capability())[0].upper().split(),
            )
        if action == "rechercher":
            src = p.get("dossier", "INBOX")
            ensure(src in fs, "Dossier inconnu.")
            v = select(c, src)
            n = p.get("nombre", 10)
            offset = p.get("decalage", 0)
            ensure(1 <= n <= 100 and offset >= 0, "Taille ou décalage invalide.")
            args = []
            for key, op in [("depuis", "SINCE"), ("avant", "BEFORE")]:
                if p.get(key):
                    args.extend([op, datearg(p[key])])
            if p.get("expediteur"):
                s = p["expediteur"]
                ensure(s.isascii() and len(s) <= 160, "Utiliser une adresse ASCII pour le filtre.")
                args.extend(["FROM", quote(s)])
            for key, op in [
                ("objet", "SUBJECT"),
                ("contenu", "BODY"),
                ("destinataire", "TO"),
                ("domaine", "FROM"),
            ]:
                if p.get(key):
                    value = p[key]
                    if key == "domaine":
                        ensure(re.fullmatch(r"[a-zA-Z0-9.-]+", value), "Domaine invalide.")
                        value = "@" + value
                    ensure(len(value) <= 200, "Filtre trop long.")
                    args.extend([op, quote(value)])
            if p.get("non_lus"):
                args.append("UNSEEN")
            state = self.cursor(p, [src, v])
            if "before" in state:
                args.extend(["UID", "1:" + str(state["before"] - 1)])
            if any(not a.isascii() for a in args):
                args = ["CHARSET", "UTF-8", *(a.encode() for a in args)]
            matches = search(c, *(args or ["ALL"]))
            if "before" in state:
                matches = [i for i in matches if i < state["before"]]
            ids = matches[::-1][offset : offset + n]
            more = offset + n < len(matches)
            cursor = self.save("curseur", dict(state, before=ids[-1])) if more else None
            data = headers(c, ids)
            key = self.save(
                "liste", dict(src=src, v=v, ids={i: h.pop("empreinte") for i, h in data.items()})
            )
            return dict(
                liste=key,
                dossier=src,
                total=len(matches),
                tronque=more,
                curseur_suivant=cursor,
                avertissement=WARNING,
                messages=[dict(uid=i, **data[i]) for i in ids],
            )
        if action == "annuler":
            lot = self.load(p["lot"], "lot")
            ensure(
                lot["etat"] == "vérifié"
                and not lot.get("operation")
                and not lot.get("annulation_de"),
                "Lot non annulable.",
            )
            src, dest = lot["destination"], lot["source"]
            ensure(
                dest in fs and select(c, dest) == lot["validite_source"],
                "Dossier d’origine changé.",
            )
            v = lot["validite_destination"]
            expected = lot["nouveaux"]
            ids = list(map(int, expected))
        else:
            listing = self.load(p["liste"], "liste")
            src, v, expected = listing["src"], listing["v"], listing["ids"]
            ids = [p["uid"]] if action == "lire" else p["uids"]
            ensure(
                1 <= len(ids) <= 20
                and len(set(ids)) == len(ids)
                and all(type(i) is int and str(i) in expected for i in ids),
                "Choix hors liste, doublon ou plus de 20 messages.",
            )
            dest = p.get("destination", "")
        ensure(src in fs and select(c, src) == v, "Dossier modifié. Recommencer.")
        data = headers(c, ids)
        if not all(data[i]["empreinte"] == expected[str(i)] for i in ids):
            # Tickets and undo records from the original release omit To, Cc and Reply-To.
            legacy = headers(c, ids, extended=False)
            ensure(
                all(legacy[i]["empreinte"] == expected[str(i)] for i in ids), "Le contenu a changé."
            )
        if action == "lire":
            uid = ids[0]
            info = {k: data[uid][k] for k in ("From", "Subject", "Date")}
            if not self.approve_read or not self.approve_read(src, uid, info):
                return {"etat": "lecture annulée"}
            self.load(p["liste"], "liste")
            rows = ok(c.uid("FETCH", str(ids[0]), "(BODY.PEEK[]<0.1048576>)"))
            literals = [(idx, x) for idx, x in enumerate(rows) if isinstance(x, tuple)]
            ensure(len(literals) == 1, "Réponse de lecture ambiguë.")
            idx, (prefix, raw) = literals[0]
            suffix = (
                rows[idx + 1] if idx + 1 < len(rows) and isinstance(rows[idx + 1], bytes) else b""
            )
            ensure(
                re.findall(rb"\bUID +(\d+)", prefix + b" " + suffix) == [str(uid).encode()],
                "Message inattendu.",
            )
            return dict(
                **info,
                extrait=excerpt(raw),
                avertissement=WARNING,
                limite="Extrait de 24 000 caractères, premier Mio du message uniquement.",
            )
        ensure(action in ("annuler", "deplacer", "corbeille", "classer"), "Action inconnue.")
        if action == "corbeille":
            ensure(
                len(trash) == 1 and trash[0].upper() != "INBOX",
                "Corbeille introuvable ou ambiguë. Vérifiez le profil.",
            )
            dest = trash[0]
        else:
            ensure(
                not protected(dest) or p.get("special") == "spam",
                "Dossier spécial protégé. Pour la corbeille, utilisez corbeille.",
            )
        ensure(
            src.casefold() != dest.casefold() and dest and clean(dest, 180) == dest,
            "Destination invalide.",
        )
        ensure(
            dest in fs or (action == "deplacer" and re.fullmatch(r"[\w -]{1,60}", dest)),
            "Nom de dossier non autorisé.",
        )
        ensure(
            b"MOVE" in ok(c.capability())[0].upper().split(), "MOVE indisponible. Aucun changement."
        )
        ensure(
            len(trash) <= 1
            and (action == "annuler" or p.get("special") == "restaurer" or not protected(src)),
            "Utiliser annuler pour restaurer ce lot.",
        )
        audit = {"motif": clean(p["motif"], 200)} if p.get("motif") else {}
        if action == "classer":
            self.load(p["liste"], "liste")
            audit = routing.authorize(
                self.db,
                self.account,
                self.rule_loader(),
                targets,
                src,
                dest,
                len(ids),
                p.get("motif"),
                p.get("simulation", False),
            )
        elif not p.get("simulation") and not self.confirm(
            src, dest, data, action == "corbeille", dest not in fs
        ):
            return {"etat": "annulé sans modification"}
        if action != "annuler":
            self.load(p["liste"], "liste")
        if p.get("simulation"):
            return dict(
                etat="simulation",
                source=src,
                destination=dest,
                uids=list(data),
                creation=dest not in fs,
            )
        entry = dict(
            **audit,
            autonome=self.autonomous,
            operation=p.get("special"),
            source=src,
            destination=dest,
            validite_source=v,
            uids=ids,
            etat="à vérifier",
            annulation_de=p.get("lot") if action == "annuler" else None,
        )
        ref = self.save("lot", entry)
        try:
            if action == "deplacer" and dest not in fs:
                ok(c.create(quote(wire(dest))))
            ensure(select(c, src, True) == v, "Source modifiée.")
            ensure(headers(c, ids) == data, "Messages modifiés.")
            # One UID per MOVE. A COPYUID mapping is required for restoration.
            new = {}
            dv = None
            for i in ids:
                ok(c.uid("MOVE", str(i), quote(wire(dest))))
                code = c.response("COPYUID")[1][0]
                ensure(code, "COPYUID absent.")
                version, old, newid = map(int, code.split())
                ensure(
                    old == i and dv in (None, version) and newid not in new,
                    "Identifiants incohérents.",
                )
                dv = version
                new[newid] = data[i]["empreinte"]
                entry["nouveaux"] = new
                entry["validite_destination"] = dv
                self.save("lot", entry, ref)
            ensure(not search(c, "UID", ",".join(map(str, ids))), "Source non vide.")
            ensure(select(c, dest) == dv, "Destination modifiée.")
            actual = headers(c, list(new))
            ensure(all(actual[i]["empreinte"] == new[i] for i in new), "Destination non vérifiée.")
            entry["etat"] = "vérifié"
            if action == "annuler":
                lot["etat"] = "restauré"
                self.save("lot", lot, p["lot"])
            self.save("lot", entry, ref)
        except Exception:
            return dict(
                lot=ref,
                code="INCERTAIN",
                etat="Opération possiblement partielle. Vérifier les deux dossiers avant toute nouvelle action.",
                correspondances_recues=len(entry.get("nouveaux", {})),
            )
        return dict(lot=ref, etat="vérifié", nombre=len(ids), destination=dest)
