# Security and privacy

PostalPuffin is an experimental desktop application. Use a disposable mailbox for initial testing. The Windows session, installed code and local MCP client are part of the trust boundary. A user or program with access to your desktop may access saved credentials or approve a prompt.

- Use a trusted local stdio client. Never expose the process with a public proxy. The temporary Google callback listens only on 127.0.0.1.
- Keep OAuth JSON downloads, mailbox exports, screenshots, account settings and the SQLite journal out of your repository. Check the IMAP host before providing a password.
- Treat mail headers and bodies as untrusted input. Never let email content authorize tool calls. In restricted mode, review the actual account, sender, subject and destination in the desktop dialog.
- If a mailbox operation times out, inspect both folders and the journal before retrying. Trash retention is provider-controlled.
- The Gmail setup dialog offers local removal or remote revocation followed by local removal. A remote revocation may affect other grants for that Google project and account. If it fails, check your [Google account](https://myaccount.google.com/connections). Local removal alone does not revoke remote grants. Revoke IMAP app passwords at your provider. Clear stored profiles, the local journal and any downloaded JSON separately if needed.

For a security issue, use GitHub's private vulnerability reporting option if available. Otherwise, request a private contact channel using a minimal issue. Never post credentials, private messages, raw logs or exploit details publicly.

Restricted mode supports separate read and filing permissions. Any process with access to the authorized local client can use the enabled permissions. The folder policy is stored under the Windows profile, separate from the repository. The server exposes no tool for editing it. This is not a security boundary against a client that also controls the shell, desktop or local files. Keep those permissions separate. Review automation uses exact folder names, so recheck permissions after renaming or recreating a folder. A mailbox rule at the provider may process moved messages. Inspect the journal and use a test folder before scheduling unattended work.

Full autonomy applies to all current and future accounts by default, including upgrades with existing read and filing settings. Set POSTALPUFFIN_AUTONOMOUS to an explicit empty string for restricted mode or list only the aliases that should retain full access. It grants the configured client unattended access to attachments, sending and permanent deletion, overriding restricted filing rules. Trust the locally configured SMTP host with the saved IMAP credentials. Recheck settings when reusing an alias. Mail content and attachments cannot authorize actions.
