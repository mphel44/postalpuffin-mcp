"""Connexion OAuth Google pour application de bureau. Uniquement sur demande locale."""

import hmac
import json
import re
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from authlib.integrations.httpx_client import OAuth2Client

from postalpuffin.imap import ensure

FULL_SCOPE = "https://mail.google.com/"
SCOPE = "https://www.googleapis.com/auth/gmail.modify"
TOKEN = "https://oauth2.googleapis.com/token"
AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
BASE = "https://gmail.googleapis.com/gmail/v1/users/me/"
SERVICE = "PostalPuffin.Google"
HELP = "https://support.google.com/cloud/answer/15544987?hl=fr"
LIBRARY = "https://console.cloud.google.com/apis/library/gmail.googleapis.com"


def client_file(path):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig")).get("installed", {})
    cid = data.get("client_id", "")
    ensure(
        re.fullmatch(r"[\w.-]+\.apps\.googleusercontent\.com", cid) and data.get("client_secret"),
        "Choisissez le JSON d’un client OAuth Google de type Application de bureau.",
    )
    return cid, data["client_secret"]


def oauth(cid, secret, **kwargs):
    return OAuth2Client(
        cid,
        secret,
        token_endpoint_auth_method="client_secret_post",
        code_challenge_method="S256",
        timeout=25,
        trust_env=False,
        follow_redirects=False,
        **kwargs,
    )


def validate(token, scope=SCOPE):
    ensure(
        token.get("access_token") and token.get("refresh_token"),
        "Autorisation incomplète. Reconnectez le compte Gmail.",
    )
    if "scope" in token:
        ensure(scope in token["scope"].split(), "Droit Gmail manquant. Reconnectez le compte.")
    return token


def revoke_refresh(vault, key):
    saved = vault.get_password(SERVICE, key)
    ensure(saved, "Jeton local absent. Révoquez l’accès depuis le compte Google.")
    token = json.loads(saved)["refresh"]
    response = httpx.post(
        "https://oauth2.googleapis.com/revoke",
        data={"token": token},
        timeout=15,
        trust_env=False,
        follow_redirects=False,
    )
    ensure(response.status_code == 200, "Google n’a pas confirmé la révocation.")


def authorize(cid, secret, scope=SCOPE):
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    answer = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(4)

        def do_GET(self):
            u = urlsplit(self.path)
            q = parse_qs(u.query)
            if (
                self.headers.get("Host") != host
                or u.path != "/"
                or not hmac.compare_digest(q.get("state", [""])[0].encode(), state.encode())
            ):
                self.send_error(400)
                return
            answer["code"] = q.get("code", [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(
                "Retour reçu. Fermez cet onglet et revenez à PostalPuffin MCP pour vérifier le résultat.".encode()
            )

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        server.timeout = 1
        host = f"127.0.0.1:{server.server_port}"
        with oauth(cid, secret, scope=scope, redirect_uri="http://" + host + "/") as client:
            url, _ = client.create_authorization_url(
                AUTH,
                state=state,
                code_verifier=verifier,
                access_type="offline",
                prompt="select_account consent",
            )
            ensure(webbrowser.open(url), "Impossible d’ouvrir votre navigateur.")
            deadline = time.monotonic() + 240
            while not answer and time.monotonic() < deadline:
                server.handle_request()
            ensure(answer.get("code"), "Connexion annulée ou délai dépassé.")
            return validate(
                client.fetch_token(
                    TOKEN,
                    code=answer["code"],
                    code_verifier=verifier,
                    grant_type="authorization_code",
                ),
                scope,
            )


def api(access):
    return httpx.Client(
        base_url=BASE,
        headers={"Authorization": "Bearer " + access},
        follow_redirects=False,
        trust_env=False,
        timeout=25,
    )


def identity(client):
    r = client.get("profile")
    ensure(
        r.status_code != 403,
        "Accès Gmail refusé. Vérifiez l’activation de Gmail API et le consentement.",
    )
    r.raise_for_status()
    return r.json()["emailAddress"].lower()


def connect(p, key, vault):
    saved = vault.get_password(SERVICE, key)
    ensure(saved, "Autorisation Gmail absente. Relancez puffin-accounts gmail.")
    credentials = json.loads(saved)
    with oauth(p["client_id"], credentials["secret"]) as client:
        try:
            token = client.refresh_token(TOKEN, refresh_token=credentials["refresh"])
        except Exception:
            raise RuntimeError(
                "Renouvellement Google impossible. Vérifiez Internet ou reconnectez cet alias via puffin-accounts gmail."
            ) from None
    refresh = token.get("refresh_token") or credentials["refresh"]
    if refresh != credentials["refresh"]:
        credentials["refresh"] = refresh
        vault.set_password(SERVICE, key, json.dumps(credentials))
    return api(token["access_token"])


def setup(store, profiles, vault, fingerprint):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("PostalPuffin MCP  |  Gmail")
    box = ttk.Frame(root, padding=20)
    box.pack()
    db = profiles()
    ttk.Label(box, text="Connecter une boîte Gmail", font=("Segoe UI", 15, "bold")).pack(anchor="w")
    ttk.Label(
        box,
        text="Un alias par boîte. Utilisez un client de bureau créé avec le compte à connecter.\nLe mode Personal de Google est limité au créateur du projet.",
        padding=(0, 10),
    ).pack(anchor="w")
    ttk.Button(
        box, text="1. Ouvrir le guide Google · mode Personal", command=lambda: webbrowser.open(HELP)
    ).pack(fill="x")
    ttk.Button(
        box,
        text="2. Activer Gmail API dans le même projet",
        command=lambda: webbrowser.open(LIBRARY),
    ).pack(fill="x", pady=6)
    ttk.Label(box, text="Alias local à ajouter ou à reconnecter").pack(anchor="w")
    alias = ttk.Combobox(box, values=[k for k, p in db.items() if p.get("type") == "gmail"])
    alias.set("gmail")
    alias.pack(fill="x", pady=5)
    ttk.Label(
        box,
        text="Le droit gmail.modify permet aussi l’envoi. La suppression définitive exige le droit complet.\nLe secret client et le jeton de renouvellement seront placés dans le coffre Windows.\nAprès avoir choisi le JSON, terminez dans le navigateur sous quatre minutes.",
        padding=(0, 8),
    ).pack(anchor="w")

    complete = tk.BooleanVar()
    ttk.Checkbutton(
        box, text="Accès complet Gmail (suppression définitive incluse)", variable=complete
    ).pack()

    def start():
        try:
            name = alias.get().strip()
            ensure(
                re.fullmatch("[a-z0-9_-]{1,32}", name) and name != "yahoo",
                "Choisissez un alias distinct en minuscules.",
            )
            old = profiles().get(name)
            ensure(not old or old.get("type") == "gmail", "Cet alias désigne une autre boîte.")
            path = filedialog.askopenfilename(
                title="Client OAuth Google de bureau", filetypes=[("Client OAuth", "*.json")]
            )
            if not path:
                return
            cid, secret = client_file(path)
            from concurrent.futures import ThreadPoolExecutor

            scope = FULL_SCOPE if complete.get() else SCOPE

            def login():
                token = authorize(cid, secret, scope)
                with api(token["access_token"]) as client:
                    return token, identity(client)

            busy = tk.Toplevel(root)
            busy.title("Autorisation Google")
            ttk.Label(
                busy,
                text="Terminez la connexion dans votre navigateur.\nCette fenêtre se fermera après le retour de Google ou après quatre minutes.",
                padding=18,
            ).pack()
            busy.transient(root)
            busy.protocol("WM_DELETE_WINDOW", lambda: None)
            busy.grab_set()
            with ThreadPoolExecutor(max_workers=1) as pool:
                task = pool.submit(login)

                def poll():
                    if task.done():
                        busy.destroy()
                    else:
                        busy.after(150, poll)

                poll()
                if not task.done() or busy.winfo_exists():
                    root.wait_window(busy)
                token, address = task.result()
            ensure(
                not old or old["adresse"] == address,
                "Cet alias est déjà lié à une autre adresse. Utilisez un nouvel alias.",
            )
            if not messagebox.askyesno(
                "Vérifier le compte", f"Associer {address} à {name} sur ce PC ?", default="no"
            ):
                return
            profile = dict(nom=name, adresse=address, type="gmail", client_id=cid)
            key = fingerprint(profile)
            current = profiles()
            ensure(current.get(name) == old, "Profil modifié en parallèle. Recommencez.")
            vault().set_password(
                SERVICE, key, json.dumps(dict(secret=secret, refresh=token["refresh_token"]))
            )
            current[name] = profile
            store(current)
            messagebox.showinfo("Gmail", f"Connexion vérifiée pour {name}. Aucun message consulté.")
            root.destroy()
        except Exception as e:
            messagebox.showerror(
                "Gmail",
                str(e)
                if type(e) is RuntimeError
                else "Connexion non finalisée. Vérifiez le JSON, le projet, le compte Google, Gmail API et le coffre Windows.",
            )

    def forget(revoke=False):
        name = alias.get().strip()
        current = profiles()
        p = current.get(name, {})
        if p.get("type") != "gmail":
            return
        if messagebox.askyesno(
            "Déconnexion",
            (
                f"Révoquer chez Google pour {p['adresse']} et retirer le profil {name} du PC ? Cela peut retirer les autres autorisations de ce projet pour ce compte. Le journal reste sur le PC."
                if revoke
                else f"Retirer uniquement le profil local {name} et son jeton ? Le journal reste sur ce PC et l’accès Google reste autorisé."
            ),
            default="no",
        ):
            key = fingerprint(p)
            v = vault()
            if revoke:
                try:
                    revoke_refresh(v, key)
                except Exception:
                    messagebox.showerror(
                        "Révocation non confirmée",
                        "Le profil local est conservé. Vérifiez les autorisations dans votre compte Google avant de réessayer.",
                    )
                    return
            if v.get_password(SERVICE, key):
                v.delete_password(SERVICE, key)
            del current[name]
            store(current)
            root.destroy()

    ttk.Button(box, text="3. Choisir le JSON et se connecter avec Google", command=start).pack(
        fill="x", pady=6
    )
    ttk.Button(box, text="Retirer cet alias Gmail du PC", command=forget).pack(anchor="w")
    ttk.Button(
        box, text="Révoquer chez Google et retirer cet alias", command=lambda: forget(True)
    ).pack(anchor="w", pady=6)
    root.mainloop()
