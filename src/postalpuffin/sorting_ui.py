"""Desktop-only policy editor. No MCP method can modify the list."""

import json
import os
import subprocess
import sys
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import messagebox, ttk

from postalpuffin.routing import load_policy, save_policy


def discover(alias):
    env = dict(os.environ, POSTALPUFFIN_AUTO_READ=alias)
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            "-m",
            "postalpuffin.accounts",
            "dossiers",
            "--compte",
            alias,
        ],
        capture_output=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(result.stdout)


def setup_sorting(base, profiles, fingerprint):
    root = tk.Tk()
    root.title("PostalPuffin  |  Classement autonome")
    root.minsize(630, 550)
    box = ttk.Frame(root, padding=20)
    box.pack(fill="both", expand=True)
    ttk.Label(box, text="Classement depuis INBOX", font=("Segoe UI", 15, "bold")).pack(anchor="w")
    ttk.Label(
        box,
        text="Sélectionnez les destinations autorisées sans confirmation. La corbeille reste protégée.\nEnregistrez chaque compte séparément. Aucun message ne sera déplacé ici.",
        padding=(0, 8),
    ).pack(anchor="w")
    db = profiles()
    alias = tk.StringVar()
    chooser = ttk.Combobox(box, values=sorted(db), textvariable=alias, state="readonly")
    chooser.pack(fill="x")
    status = tk.StringVar()
    ttk.Label(box, textvariable=status, wraplength=570, padding=(0, 8)).pack(anchor="w")
    row = ttk.Frame(box)
    row.pack(fill="x")
    scroll = ttk.Scrollbar(row)
    scroll.pack(side="right", fill="y")
    names = tk.Listbox(
        row,
        selectmode="multiple",
        exportselection=False,
        height=9,
        yscrollcommand=scroll.set,
        activestyle="none",
        font=("Segoe UI", 11),
    )
    scroll.config(command=names.yview)
    names.pack(side="left", expand=True, fill="both")
    ttk.Label(
        box,
        text="Dossier de révision facultatif · à vider manuellement après contrôle",
        padding=(0, 8),
    ).pack(anchor="w")
    review = ttk.Combobox(box, state="readonly")
    review.pack(fill="x")
    ttk.Label(
        box, text="Plafond quotidien de messages pour ce compte (1 à 500)", padding=(0, 8)
    ).pack(anchor="w")
    limit = tk.StringVar(value="20")
    ttk.Spinbox(box, from_=1, to=500, textvariable=limit, width=8).pack(anchor="w")
    ttk.Label(
        box,
        text="Un dossier manque ? Créez-le dans votre webmail, puis actualisez la liste.\nPour désactiver le tri, désélectionnez tout et enregistrez.",
        padding=(0, 10),
    ).pack(anchor="w")
    bar = ttk.Frame(box)
    bar.pack(fill="x")
    pool = ThreadPoolExecutor(max_workers=1)
    available = []

    def selected():
        return [available[i] for i in names.curselection()]

    def redraw(event=None):
        previous = review.get()
        review.config(values=[""] + selected())
        review.set(previous if previous in selected() else "")

    names.bind("<<ListboxSelect>>", redraw)

    def refresh(event=None):
        account = alias.get()
        if not account:
            return
        profile = db[account]
        key = fingerprint(profile)
        policy = load_policy(base, key)
        names.delete(0, "end")
        available.clear()
        review.set("")
        limit.set(str(policy["limit"]))
        status.set("Consultation des noms de dossiers en cours…")
        chooser.configure(state="disabled")
        for btn in (apply, reload):
            btn.configure(state="disabled")
        future = pool.submit(discover, account)

        def done():
            if not future.done():
                root.after(100, done)
                return
            chooser.configure(state="readonly")
            reload.configure(state="normal")
            try:
                result = future.result()
                if "eligibles" not in result:
                    status.set(
                        result.get("erreur", "Dossiers indisponibles. Vérifiez le coffre Windows.")
                    )
                    return
                available.extend(result["eligibles"] if result["move"] else [])
                for i, name in enumerate(available):
                    names.insert("end", name)
                    if name in policy["folders"]:
                        names.selection_set(i)
                redraw()
                review.set(policy["review"] if policy["review"] in selected() else "")
                status.set(
                    f"{profile['adresse']} · {len(available)} destination(s) possible(s). Cliquez sur une ligne pour la sélectionner ou la retirer."
                    if result["move"]
                    else "Déplacement non disponible sur ce serveur."
                )
                apply.configure(state="normal")
            except Exception:
                status.set("Dossiers indisponibles. Vérifiez la connexion et les identifiants.")

        done()

    def commit():
        account = alias.get()
        try:
            budget = int(limit.get())
            if not 1 <= budget <= 500:
                raise ValueError
        except ValueError:
            messagebox.showerror("Plafond", "Saisissez un nombre entre 1 et 500.")
            return
        key = fingerprint(db[account])
        if db[account] != profiles().get(account):
            messagebox.showerror("Profil modifié", "Rouvrez cette fenêtre.")
            return
        allowed = selected()
        if review.get() and review.get() not in allowed:
            messagebox.showerror("Dossier", "Choisissez un dossier parmi les lignes sélectionnées.")
            return
        summary = "\n".join("• " + n for n in allowed) or "Aucune destination. Tri désactivé."
        if messagebox.askyesno(
            "Enregistrer les autorisations ?",
            f"{account} · {db[account]['adresse']}\nDepuis INBOX, sans confirmation · {budget} messages par jour maximum\n{summary}\nRévision : {review.get() or 'aucune'}",
            default="no",
        ):
            try:
                save_policy(base, key, allowed, budget, review.get())
                status.set(
                    f"{account} · {len(allowed)} destination(s) enregistrée(s). Vous pouvez changer de compte ou fermer."
                )
            except ValueError, OSError:
                messagebox.showerror(
                    "Échec",
                    "Aucune nouvelle règle enregistrée. Vérifiez vos choix et les droits locaux.",
                )

    chooser.bind("<<ComboboxSelected>>", refresh)
    reload = ttk.Button(bar, text="Actualiser", command=refresh)
    reload.pack(side="left")
    apply = ttk.Button(bar, text="Enregistrer ce compte", command=commit, state="disabled")
    apply.pack(side="right")
    ttk.Button(
        bar, text="Tout désélectionner", command=lambda: (names.selection_clear(0, "end"), redraw())
    ).pack(side="left", padx=6)
    if db:
        alias.set("yahoo" if "yahoo" in db else sorted(db)[0])
        refresh()
    else:
        status.set("Configurez d’abord une boîte de messagerie.")
    root.mainloop()
    pool.shutdown(wait=False, cancel_futures=True)
