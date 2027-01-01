"""Entrée locale, appelée par le terminal ou par le serveur MCP."""

import argparse
import hashlib
import imaplib
import json
import os
import re
import sqlite3
import ssl
import sys
import tkinter as tk
from contextlib import closing
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

from postalpuffin import routing
from postalpuffin.content import clean
from postalpuffin.imap import Mail, ensure

base = Path(os.environ["LOCALAPPDATA"]) / "PostalPuffin"
profiles_path = base / "comptes.json"
service = "PostalPuffin.IMAP"


def profiles():
    if profiles_path.exists():
        return json.loads(profiles_path.read_text(encoding="utf-8"))
    return {}


def store(db):
    import tempfile

    base.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=base, delete=False, encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=2)
    Path(f.name).replace(profiles_path)


def fingerprint(p):
    if p.get("type") == "gmail":
        return hashlib.sha256(json.dumps(["gmail", p["adresse"], p["nom"]]).encode()).hexdigest()
    return hashlib.sha256(
        json.dumps([p["serveur"], p["port"], p["adresse"], p["nom"]]).encode()
    ).hexdigest()


def vault():
    from keyring.backends.Windows import WinVaultKeyring

    return WinVaultKeyring()


def setup():
    root = tk.Tk()
    root.title("PostalPuffin MCP  |  Comptes IMAP")
    root.resizable(False, False)
    box = ttk.Frame(root, padding=22)
    box.grid()
    ttk.Label(box, text="Ajouter ou modifier une boîte", font=("Segoe UI", 15, "bold")).grid(
        row=0, columnspan=2, sticky="w"
    )
    db = profiles()
    fields = {}
    for i, (k, label, default) in enumerate(
        [
            ("nom", "Alias local", "yahoo"),
            ("adresse", "Adresse ou identifiant", ""),
            ("serveur", "Serveur IMAP TLS", "imap.mail.yahoo.com"),
            ("port", "Port TLS", "993"),
            ("corbeille", "Corbeille si non détectée", ""),
            ("secret", "Mot de passe d’application", ""),
        ],
        1,
    ):
        ttk.Label(box, text=label).grid(row=i, column=0, pady=6, sticky="w")
        field = (
            ttk.Combobox(
                box, values=[k for k, p in db.items() if p.get("type") != "gmail"], width=36
            )
            if k == "nom"
            else ttk.Entry(box, width=39, show="*" if k == "secret" else "")
        )
        field.grid(row=i, column=1, padx=10)
        field.insert(0, default)
        fields[k] = field
    remember = tk.BooleanVar()

    def load(event=None):
        p = db.get(fields["nom"].get())
        if p and p.get("type") != "gmail":
            for k in ("adresse", "serveur", "port", "corbeille", "secret"):
                fields[k].delete(0, "end")
                fields[k].insert(0, p.get(k, ""))
            remember.set(p["coffre"])

    fields["nom"].bind("<<ComboboxSelected>>", load)
    load()
    ttk.Checkbutton(
        box,
        text="Mémoriser le secret dans le coffre Windows de cette session utilisateur",
        variable=remember,
    ).grid(row=7, columnspan=2, pady=8, sticky="w")
    ttk.Label(
        box,
        text="Sans cette option, laissez le mot de passe vide. Il sera demandé à chaque appel.\nPour une autre boîte, choisissez un nouvel alias et vérifiez le serveur auprès du fournisseur.",
    ).grid(row=8, columnspan=2, sticky="w")

    def save():
        try:
            p = {k: f.get().strip() for k, f in fields.items()}
            pwd = p.pop("secret")
            name = p["nom"]
            ensure(
                re.fullmatch(r"[a-z0-9_-]{1,32}", name)
                and p["adresse"]
                and re.fullmatch(r"[A-Za-z0-9.-]+", p["serveur"])
                and 1 <= int(p["port"]) <= 65535,
                "Alias, adresse, port ou serveur invalide.",
            )
            p["port"] = int(p["port"])
            p["coffre"] = remember.get()
            ensure(
                not pwd or p["coffre"], "Décochez et effacez le secret, ou cochez la mémorisation."
            )
            old = profiles().get(name)
            ensure(not old or old.get("type") != "gmail", "Alias déjà attribué à Gmail.")
            if old and not messagebox.askyesno(
                "Modifier", f"Remplacer le profil {name} ?", default="no"
            ):
                return
            if p["coffre"]:
                ensure(
                    pwd or (old and old["coffre"] and fingerprint(old) == fingerprint(p)),
                    "Saisir le mot de passe d’application.",
                )
                if pwd:
                    vault().set_password(service, fingerprint(p), pwd)
            if old and old["coffre"] and (not p["coffre"] or fingerprint(old) != fingerprint(p)):
                if vault().get_password(service, fingerprint(old)):
                    vault().delete_password(service, fingerprint(old))
            current = profiles()
            ensure(current.get(name) == old, "Profil modifié en parallèle.")
            current[name] = p
            store(current)
            messagebox.showinfo(
                "Profil enregistré",
                "Aucune connexion effectuée. Testez ensuite la liste des dossiers.",
            )
            root.destroy()
        except Exception as exc:
            messagebox.showerror(
                "Profil non enregistré",
                str(exc)
                if type(exc) is RuntimeError
                else "Vérifiez les champs et le coffre Windows.",
            )

    ttk.Button(box, text="Enregistrer le profil", command=save).grid(
        row=9, columnspan=2, pady=(18, 0)
    )

    def gmail_setup():
        root.destroy()
        from postalpuffin import google_local

        google_local.setup(store, profiles, vault, fingerprint)

    ttk.Button(box, text="Gérer les connexions Gmail avec Google", command=gmail_setup).grid(
        row=10, columnspan=2, pady=8
    )
    root.mainloop()


def confirm(profile, src, dest, data, trash, create):
    title = "Mise à la corbeille" if trash else "Déplacement"
    root = tk.Toplevel()
    root.title(title)
    root.attributes("-topmost", True)
    result = []
    label = f"{profile['nom']}  •  {profile['adresse']}\n{src}   →   {dest}   |   {len(data)} message(s)"
    if create:
        label += "  |  Créer le dossier"
    ttk.Label(root, text=label, font=("Segoe UI", 12, "bold"), padding=12).pack(anchor="w")
    from tkinter.scrolledtext import ScrolledText

    text = ScrolledText(root, width=85, height=min(18, 3 * len(data) + 1), wrap="word")
    text.pack(expand=True, fill="both", padx=12)
    for i, h in data.items():
        text.insert("end", f"#{i}  {h['Date']}   {h['From']}\n{h['Subject']}\n\n")
    text.config(state="disabled")
    entry = ttk.Entry(root)
    if trash:
        ttk.Label(
            root,
            text="La corbeille peut être vidée automatiquement. Chez Yahoo, le délai annoncé est de 7 jours.\nSaisissez CORBEILLE pour autoriser ce lot.",
            padding=10,
        ).pack()
        entry.pack()

    def accept():
        if not trash or entry.get() == "CORBEILLE":
            result.append(True)
            root.destroy()
        else:
            root.bell()

    ttk.Button(root, text="Annuler", command=root.destroy).pack(side="left", padx=15, pady=12)
    ttk.Button(root, text="Confirmer ce lot", command=accept).pack(side="right", padx=15, pady=12)
    root.bind("<Escape>", lambda event: root.destroy())
    root.after(120000, root.destroy)
    root.wait_window()
    return bool(result)


def describe(action, params):
    if action == "lire":
        return f"Identifier le message #{params['uid']} par ses en-têtes. Une deuxième autorisation sera demandée avant de lire le corps."
    if action != "rechercher":
        return (
            action
            + "\n"
            + clean(
                str({k: v for k, v in params.items() if k not in {"pieces", "texte", "liste"}}), 500
            )
        )
    return (
        f"Partager les en-têtes du dossier {clean(params.get('dossier', 'INBOX'), 512)}\n"
        f"Expéditeur : {clean(params.get('expediteur') or 'tous')}\n"
        f"Depuis : {clean(params.get('depuis') or 'début')} · Avant : {clean(params.get('avant') or 'fin')}\n"
        f"Autres filtres : {clean(str({k: params[k] for k in ('objet', 'domaine', 'destinataire', 'contenu', 'curseur') if params.get(k)}), 600)}\n"
        f"Non lus uniquement : {'oui' if params.get('non_lus') else 'non'}\n"
        f"Maximum : {params.get('nombre', 10)} · Décalage : {params.get('decalage', 0)}"
    )


def read_details(profile, folder, uid, info):
    return (
        f"{profile['nom']} · {profile['adresse']}\nDossier : {clean(folder, 512)} · #{uid}\n"
        f"Expéditeur déclaré : {info['From']}\nObjet : {info['Subject']}\nDate : {info['Date']}\n\n"
        "Autoriser la lecture et la transmission de cet extrait à votre assistant ? "
        "Il peut contenir des codes ou des informations confidentielles."
    )


def background_read(action, alias):
    """Only permit explicitly configured aliases and read-only tools in this client."""
    aliases = {a.strip() for a in os.getenv("POSTALPUFFIN_AUTO_READ", "").split(",") if a.strip()}
    return alias in aliases and action in {
        "dossiers",
        "rechercher",
        "lire",
        "historique",
        "compter",
        "rechercher_multi",
    }


def saved_password(key):
    try:
        secret = vault().get_password(service, key)
    except Exception:
        raise RuntimeError(
            "Coffre Windows inaccessible dans cette session. Utilisez le compte Windows du propriétaire."
        ) from None
    ensure(secret, "Secret absent du coffre Windows. Réenregistrez le profil manuellement.")
    return secret


def execute(action, compte="yahoo", **params):
    db = profiles()
    if action == "comptes":
        return {"alias": list(db)}
    ensure(
        compte in db, "Profil absent. Ouvrez puffin-accounts configurer et enregistrez la boîte."
    )
    p = db[compte]
    key = fingerprint(p)
    aliases = os.getenv("POSTALPUFFIN_AUTONOMOUS")
    full = aliases is None or compte in {
        alias.strip() for alias in aliases.split(",") if alias.strip()
    }
    permitted = full or routing.enabled(compte)
    if action == "classer" and not full:
        ensure(permitted, "Classement autonome non activé pour ce compte.")
        ensure(
            params.get("destination") in routing.load_policy(base, key)["folders"],
            "Destination non autorisée pour ce compte.",
        )
    automatic = full or action in {"classer", "historique"} or background_read(action, compte)
    root = None
    if not automatic:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
    try:
        with closing(sqlite3.connect(base / "journal.sqlite3")) as conn:

            def run_mail(engine, client):
                mail = engine(client, p, key, conn, ui, approve_read)
                if permitted:
                    mail.rule_loader = lambda: routing.load_policy(base, key)
                mail.autonomous = full
                mail.approve_operation = lambda summary: (
                    full
                    or messagebox.askyesno(
                        "PostalPuffin · " + compte, summary, default="no", parent=root
                    )
                )
                if engine is Mail:
                    mail.password = password
                return mail.dispatch(action, params)

            def ui(*args):
                return full or (not automatic and confirm(p, *args))

            def approve_read(folder, uid, info):
                if automatic:
                    return True
                return messagebox.askyesno(
                    "PostalPuffin · Partager un extrait ?",
                    read_details(p, folder, uid, info),
                    default="no",
                    parent=root,
                )

            details = describe(action, params)
            if action == "historique":
                return Mail(None, p, key, conn, ui).history(
                    params.get("nombre", 20), params.get("decalage", 0)
                )
            if p.get("type") == "gmail":
                from postalpuffin.gmail_api import Gmail
                from postalpuffin.google_local import connect, identity

                if not automatic and not messagebox.askyesno(
                    "Autoriser Gmail ?",
                    f"{details}\n{compte}\n{p['adresse']} via Gmail API",
                    default="no",
                    parent=root,
                ):
                    return {"etat": "annulé"}
                with connect(p, key, vault()) as client:
                    ensure(identity(client) == p["adresse"], "Compte inattendu. Reconnectez Gmail.")
                    return run_mail(Gmail, client)
            prompt = f"{details}\n{compte}\n{p['adresse']} sur {p['serveur']}:{p['port']}"
            if automatic:
                ensure(
                    p.get("coffre"),
                    "Accès autonome impossible sans secret enregistré dans le coffre Windows.",
                )
                password = saved_password(key)
            elif p["coffre"]:
                if not messagebox.askyesno(
                    "Autoriser l’accès IMAP ?", prompt, default="no", parent=root
                ):
                    return {"etat": "annulé"}
                password = saved_password(key)
            else:
                password = simpledialog.askstring(
                    "PostalPuffin MCP",
                    prompt + "\nMot de passe d’application :",
                    show="*",
                    parent=root,
                )
            ensure(password, "Accès annulé ou secret absent.")
            if p["serveur"] == "imap.mail.yahoo.com":
                password = password.replace(" ", "")
            with imaplib.IMAP4_SSL(
                p["serveur"], p["port"], ssl_context=ssl.create_default_context(), timeout=25
            ) as c:
                c.login(p["adresse"], password)
                return run_mail(Mail, c)
    finally:
        if root is not None:
            root.destroy()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=[
            "gmail",
            "configurer",
            "classement",
            "comptes",
            "dossiers",
            "liste",
            "rechercher",
            "lire",
            "deplacer",
            "corbeille",
            "historique",
            "annuler",
            "rpc",
        ],
    )
    parser.add_argument("valeurs", nargs="*")
    parser.add_argument("--compte", default="yahoo")
    parser.add_argument("--dossier", default="INBOX")
    parser.add_argument("--depuis", default="")
    parser.add_argument("--avant", default="")
    parser.add_argument("--expediteur", default="")
    parser.add_argument("--decalage", type=int, default=0)
    parser.add_argument("--non-lus", action="store_true")
    a = vars(parser.parse_args())
    action = a.pop("action")
    v = a.pop("valeurs")
    if action == "gmail":
        from postalpuffin import google_local

        google_local.setup(store, profiles, vault, fingerprint)
        return
    if action == "classement":
        from postalpuffin.sorting_ui import setup_sorting

        setup_sorting(base, profiles, fingerprint)
        return
    if action == "configurer":
        setup()
        return
    if action == "rpc":
        args = json.load(sys.stdin)
        action = args.pop("action")
        result = execute(action, **args)
    else:
        if action in ("liste", "rechercher"):
            action = "rechercher"
            a["nombre"] = int(v[0]) if v else 10
        elif action == "lire":
            a.update(liste=v[0], uid=int(v[1]))
        elif action in ("deplacer", "corbeille"):
            a["liste"] = v.pop(0)
            if action == "deplacer":
                a["destination"] = v.pop(0)
            a["uids"] = list(map(int, v))
        elif action == "annuler":
            a["lot"] = v[0]
        result = execute(action, **a)
    print(json.dumps(result, ensure_ascii=False))


def cli():
    try:
        main()
    except Exception as ex:
        msg = (
            str(ex)
            if type(ex) is RuntimeError
            else "Échec de la commande. Vérifiez le profil, le serveur, les paramètres et le journal avant de réessayer."
        )
        code = "ECHEC"
        if type(ex) is RuntimeError:
            code = "REFUS"
        elif isinstance(ex, (KeyError, ValueError, TypeError)):
            code = "PARAMETRES"
        print(json.dumps({"erreur": msg, "code": code}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    cli()
