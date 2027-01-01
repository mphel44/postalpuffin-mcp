import base64
import datetime as dt
import re

from postalpuffin import routing
from postalpuffin.content import WARNING, clean, excerpt, metadata, restricted_folder
from postalpuffin.imap import Mail, ensure


class Gmail(Mail):
    gmail = True

    def request(self, path, params=None, body=None):
        if body is None:
            r = self.c.get(path, params=params)
        else:
            r = self.c.post(path, json=body)
        ensure(
            r.status_code != 403, "Accès refusé par Gmail. Vérifiez le projet et les autorisations."
        )
        ensure(r.status_code != 404, "Ressource Gmail introuvable. Relancez la recherche.")
        ensure(
            r.status_code != 429,
            "Quota temporaire atteint. Attendez avant de relancer une consultation.",
        )
        r.raise_for_status()
        return r.json()

    def meta(self, mid):
        ensure(re.fullmatch("[a-zA-Z0-9_-]+", mid), "Référence Gmail invalide.")
        msg = self.request(
            "messages/" + mid,
            {
                "format": "metadata",
                "metadataHeaders": [
                    "From",
                    "Date",
                    "Subject",
                    "List-Id",
                    "List-Unsubscribe",
                    "Message-ID",
                    "To",
                    "Cc",
                    "Reply-To",
                ],
            },
        )
        ensure(msg["id"] == mid, "Message Gmail incohérent.")
        data = metadata((h["name"], h["value"]) for h in msg.get("payload", {}).get("headers", []))
        return data, sorted(msg.get("labelIds", [])), msg.get("sizeEstimate", 0)

    def find(self, labels, p):
        name = p.get("dossier", "INBOX")
        ensure(name in labels or name == "@archives", "Libellé absent. Consultez dossiers.")
        src = labels[name]["id"] if name in labels else ""
        n, skip = p.get("nombre", 10), p.get("decalage", 0)
        ensure(
            1 <= n <= 100 and 0 <= skip <= 5000,
            "Limite de 100 messages et décalage maximal de 5000.",
        )
        q = []
        for key, word in [("depuis", "after"), ("avant", "before")]:
            if p.get(key):
                day = dt.date.fromisoformat(p[key])
                epoch = int(dt.datetime.combine(day, dt.time()).timestamp())
                q.append(word + ":" + str(epoch - int(key == "depuis")))
        if p.get("expediteur"):
            sender = p["expediteur"]
            ensure(re.fullmatch(r"[\w.+@-]{1,160}", sender), "Utilisez une adresse ou un domaine.")
            q.append("from:" + sender)
        for key, prefix in [
            ("objet", "subject:"),
            ("contenu", ""),
            ("domaine", "from:@"),
            ("destinataire", "to:"),
        ]:
            if p.get(key):
                value = p[key]
                ensure(re.fullmatch(r'[^"\\\x00-\x1f]{1,200}', value), "Filtre invalide.")
                if key == "domaine":
                    ensure(re.fullmatch(r"[a-zA-Z0-9.-]+", value), "Domaine invalide.")
                    q.append(prefix + value)
                else:
                    q.append(prefix + '"' + value + '"')
        if p.get("non_lus"):
            q.append("is:unread")
        query = {
            "labelIds": src,
            "q": " ".join(q),
            "includeSpamTrash": "true" if src in ("TRASH", "SPAM") else "false",
        }
        if not src:
            del query["labelIds"]
            query["q"] += " -in:inbox -in:sent -in:drafts"
        state = self.cursor(p, src)
        if state.get("token"):
            query["pageToken"] = state["token"]
        found = list(state.get("rest", []))
        page = {"nextPageToken": state.get("token")}
        while len(found) < skip + n and (not state.get("rest") or page.get("nextPageToken")):
            query["maxResults"] = min(500, skip + n - len(found))
            page = self.request("messages", query)
            found.extend(m["id"] for m in page.get("messages", []))
            if len(found) >= skip + n or not page.get("nextPageToken"):
                break
            ensure(query.get("pageToken") != page["nextPageToken"], "Page Gmail répétée.")
            query["pageToken"] = page["nextPageToken"]
        ids = {}
        messages = []
        for i, mid in enumerate(found[skip : skip + n], 1):
            h, flags, _ = self.meta(mid)
            ensure(not src or src in flags, "Libellés modifiés. Recommencez.")
            ids[i] = dict(mid=mid, flags=flags)
            messages.append(dict(uid=i, lu="UNREAD" not in flags, favori="STARRED" in flags, **h))
        rest = found[skip + n :]
        token = page.get("nextPageToken")
        cursor = (
            self.save("curseur", dict(state, token=token, rest=rest)) if token or rest else None
        )
        ticket = self.save("liste", dict(src=src, name=name, ids=ids))
        return dict(
            liste=ticket,
            tronque=bool(cursor),
            curseur_suivant=cursor,
            dossier=name,
            avertissement=WARNING,
            total_estime=page.get("resultSizeEstimate"),
            messages=messages,
        )

    def run(self, action, **p):
        if action == "historique":
            return self.history(**p)
        labels = {item["name"]: item for item in self.request("labels")["labels"]}
        targets = routing.gmail_targets(labels)
        if action == "dossiers":
            return dict(
                dossiers=list(labels),
                archives="@archives" if "@archives" not in labels else None,
                eligibles=targets,
                classement=routing.permissions(self.rule_loader(), targets),
                corbeilles=[n for n, label in labels.items() if label["id"] == "TRASH"],
                move=True,
            )
        if action == "rechercher":
            return self.find(labels, p)
        undo = action == "annuler"
        if undo:
            previous = self.load(p["lot"], "lot")
            ensure(
                previous["etat"] == "vérifié"
                and not previous.get("operation")
                and not previous.get("annulation_de"),
                "Lot non annulable.",
            )
            source, dest = previous["destination"], previous["source"]
            items = {k: dict(v) for k, v in previous["changements"].items()}
            for row in items.values():
                row["before"], row["after"] = row["after"], row["before"]
            trash = False
            create = False
        else:
            listing = self.load(p["liste"], "liste")
            source, src = listing["name"], listing["src"]
            ensure(labels.get(source, {}).get("id", "") == src, "Libellé modifié.")
            ids = [p["uid"]] if action == "lire" else p["uids"]
            ensure(
                1 <= len(ids) <= 20
                and len(set(ids)) == len(ids)
                and all(type(i) is int and str(i) in listing["ids"] for i in ids),
                "Sélection invalide ou supérieure à 20 messages.",
            )
            items = {
                str(i): dict(
                    mid=listing["ids"][str(i)]["mid"], before=listing["ids"][str(i)]["flags"]
                )
                for i in ids
            }
            if action == "lire":
                row = items[str(ids[0])]
                mid = row["mid"]
                info, flags, size = self.meta(mid)
                ensure(
                    (not src or src in flags) and 0 < size <= 8 * 1024 * 1024,
                    "Message déplacé ou supérieur à 8 Mio. Utilisez Gmail.",
                )
                if not self.approve_read or not self.approve_read(source, ids[0], info):
                    return {"etat": "lecture annulée"}
                self.load(p["liste"], "liste")
                raw = self.request("messages/" + mid, {"format": "raw"})["raw"]
                return dict(
                    **info,
                    extrait=excerpt(base64.urlsafe_b64decode(raw + "===")),
                    avertissement=WARNING,
                    limite="Extrait de 24 000 caractères maximum.",
                )
            ensure(action in ("deplacer", "corbeille", "classer"), "Commande inconnue.")
            ensure(
                src in {"", "INBOX"} or labels[source]["type"] == "user",
                "Les modifications partent uniquement de INBOX ou d’un libellé personnel.",
            )
            trash = action == "corbeille"
            dest = "TRASH" if trash else p["destination"]
            create = dest not in labels
            if not trash:
                ensure(
                    not restricted_folder(dest) and dest.casefold() != source.casefold(),
                    "Destination non permise.",
                )
                if create:
                    ensure(
                        re.fullmatch(r"[\w -]{1,60}", dest)
                        and dest == dest.strip()
                        and dest.casefold() not in {n.casefold() for n in labels},
                        "Nom de libellé non valide.",
                    )
                else:
                    ensure(
                        dest == "INBOX" or labels[dest]["type"] == "user",
                        "Choisissez un libellé personnel ou INBOX.",
                    )
            else:
                ensure(not create and labels[dest]["id"] == "TRASH", "Corbeille inaccessible.")
        ensure(len({v["mid"] for v in items.values()}) == len(items), "Doublon.")
        data = {}
        for i, row in items.items():
            h, flags, _ = self.meta(row["mid"])
            ensure(
                flags == row["before"]
                and not set(flags) & {"DRAFT", "SENT", "SPAM"}
                and (undo or "TRASH" not in flags),
                "Message modifié ou protégé. Vérifiez dans Gmail.",
            )
            data[int(i)] = h
        audit = {"motif": clean(p["motif"], 200)} if p.get("motif") else {}
        if action == "classer":
            self.load(p["liste"], "liste")
            ensure(not create and not trash and src == "INBOX", "Destination indisponible.")
            audit = routing.authorize(
                self.db,
                self.account,
                self.rule_loader(),
                targets,
                source,
                dest,
                len(items),
                p.get("motif"),
                p.get("simulation", False),
            )
        elif not p.get("simulation") and not self.confirm(source, dest, data, trash, create):
            return {"etat": "annulé sans modification"}
        if not undo:
            self.load(p["liste"], "liste")
        if p.get("simulation"):
            return dict(
                etat="simulation", source=source, destination=dest, uids=list(data), creation=create
            )
        entry = dict(
            **audit,
            autonome=self.autonomous,
            source=source,
            destination=dest,
            etat="à vérifier",
            changements=items,
            annulation_de=p["lot"] if undo else None,
            verifies=[],
        )
        ref = self.save("lot", entry)
        try:
            if create:
                labels[dest] = self.request("labels", body={"name": dest})
            if not undo and not trash:
                target = labels[dest]["id"]
                ensure(
                    target == "INBOX" or labels[dest]["type"] == "user", "Destination non permise."
                )
            for i, row in items.items():
                mid = row["mid"]
                path = "messages/" + mid + "/"
                before = set(row["before"])
                ensure(set(self.meta(mid)[1]) == before, "Message modifié.")
                if trash:
                    self.request(path + "trash", body={})
                    actual = self.meta(mid)[1]
                    ensure("TRASH" in actual, "Corbeille non vérifiée.")
                    row["after"] = actual
                else:
                    expected = set(row["after"]) if undo else (before - {src}) | {target}
                    current = before
                    if undo and "TRASH" in before:
                        self.request(path + "untrash", body={})
                        current = set(self.meta(mid)[1])
                    add, remove = expected - current, current - expected
                    ensure(
                        not (add | remove) & {"DRAFT", "SENT", "TRASH", "SPAM"},
                        "Vérifiez les libellés dans Gmail.",
                    )
                    if add or remove:
                        self.request(
                            path + "modify",
                            body={"addLabelIds": sorted(add), "removeLabelIds": sorted(remove)},
                        )
                    row["after"] = sorted(expected)
                    ensure(self.meta(mid)[1] == row["after"], "Dossier non vérifié.")
                entry["verifies"].append(int(i))
                self.save("lot", entry, ref)
            if undo:
                previous["etat"] = "restauré"
                self.save("lot", previous, p["lot"])
            entry["etat"] = "vérifié"
            self.save("lot", entry, ref)
        except Exception:
            return dict(
                lot=ref,
                code="INCERTAIN",
                etat="Opération possiblement partielle. Vérifiez Gmail avant de continuer.",
                verifies=entry["verifies"],
            )
        return dict(lot=ref, etat="vérifié", nombre=len(items), destination=dest)
