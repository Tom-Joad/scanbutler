# Mail accounts

How to give Documentbutler access to a mailbox. What it does with the mails,
and how rules and targets work, is in the README under [Mailboxes and cloud
folders](../README.md#mailboxes-and-cloud-folders).

- [IMAP and POP](#mailboxes-over-imap-and-pop), with [Gmail](#example-gmail)
  as the example
- [Exchange Online (Microsoft 365)](#exchange-online-microsoft-365)
- [Outlook.com (personal account)](#outlookcom-personal-account)
- [Exchange server (on-premises)](#exchange-server-on-premises)
- [What isn't read](#what-isnt-read)

**Tested so far:** IMAP and POP with a Dovecot mail server; Exchange Online
with a real mailbox (sign-in, folder list, fetching a PDF from a picked
folder). Outlook.com and an Exchange server of your own only against simulated
servers. If something doesn't work with yours, please open an issue without
names, addresses or mail contents.

## Mailboxes over IMAP and POP

For any mailbox that offers IMAP. POP works too, for providers without IMAP.

| Setting | IMAP | POP |
| --- | --- | --- |
| Server | for example `imap.example.com` | for example `pop.example.com` |
| Port | 993 with TLS, 143 with STARTTLS | 995 with TLS, 110 with STARTTLS |
| User name | mostly the whole mail address | the same |
| Password | an app password if the provider has them | the same |
| CA certificate | only for a server with a certificate from your own CA, in PEM format | the same |

The connection is always encrypted and the server's certificate is checked. If
a server doesn't offer STARTTLS, Documentbutler stops before it sends the user
name or password.

**IMAP** (recommended). Without a choice of folders, only the inbox is read.
Spam and trash are never read, including their subfolders. Folders are opened
read-only and fetched mails stay unread. Attachments you don't want are not
downloaded.

**POP** has no folders and always downloads a whole mail to get at an
attachment. Documentbutler never deletes a mail, but a provider may be set to
delete, archive or mark mails once they are fetched over POP. Check that
setting before you add the account. Most servers allow one POP connection at a
time, so another mail program may get an error while Documentbutler fetches.

### Example: Gmail

1. Turn on 2-Step Verification for the Google account. App passwords need it.
2. Create an app password at <https://myaccount.google.com/apppasswords>.
   Google doesn't offer them for accounts of a company or school, with
   Advanced Protection, or when only security keys are set up as the second
   step. A new Google password revokes them.
3. Add an IMAP account with server `imap.gmail.com`, port `993`, encryption
   TLS, your Gmail address and the app password.

Gmail's labels appear as folders. `[Gmail]/All Mail` is read only when you
pick it.

For POP use `pop.gmail.com` and port `995`. Turn on POP in Gmail's settings
under "Forwarding and POP/IMAP", and there choose to keep Gmail's copy in the
inbox when messages are accessed with POP.

Microsoft 365 and Outlook.com don't accept passwords over IMAP and POP. Use
[Exchange Online](#exchange-online-microsoft-365) and
[Outlook.com](#outlookcom-personal-account) instead.

## Exchange Online (Microsoft 365)

Documentbutler reads one mailbox as an app with its own secret. Nobody has to stay
signed in. The app may read mail and nothing else, and reading leaves mails
unread. To set it up you need the Exchange Administrator role in Microsoft
Entra, or membership in the Exchange role group Organization Management.

**1. Register the app** in the [Microsoft Entra admin
center](https://entra.microsoft.com)

1. Entra ID > App registrations > New registration. Name: `Documentbutler`.
   Supported account types: Single tenant only. No redirect URI. Register.
2. From the Overview page, note the **Application (client) ID** and the
   **Directory (tenant) ID**.
3. Certificates & secrets > Client secrets > New client secret. Copy the
   **Value** right away (not the Secret ID). Note when it expires: the account
   pauses then until you enter a new one.
4. Entra ID > Enterprise applications > Documentbutler: note the **Object ID**
   there. The App registrations page shows a different object ID, which
   doesn't work here.

**Don't add or consent to the application permission `Mail.Read` in Entra.**
It would open every mailbox of the organisation. Permissions from Entra and
from Exchange add up, so the restriction in step 2 would have no effect. If it
is there already, remove it. The delegated permission `User.Read`, which Entra
adds to every new app, isn't needed either and can be removed.

**2. Give the app access to this one mailbox** in PowerShell (Microsoft's page
on it: [Role Based Access Control for
Applications](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac))

```powershell
Install-Module ExchangeOnlineManagement   # once
Connect-ExchangeOnline

New-ServicePrincipal -AppId <application (client) ID> -ObjectId <object ID of the enterprise application> -DisplayName "Documentbutler"

New-ManagementScope -Name "Documentbutler mailbox" -RecipientRestrictionFilter "PrimarySmtpAddress -eq 'scans@example.com'"

New-ManagementRoleAssignment -App <object ID of the enterprise application> -Role "Application Mail.Read" -CustomResourceScope "Documentbutler mailbox"
```

- If Windows refuses to load the module because scripts are disabled, allow
  them for this window first:
  `Set-ExecutionPolicy RemoteSigned -Scope Process`.
- If `Install-Module` stops with `CommandAlreadyAvailable` (seen with Windows
  PowerShell 5.1), run
  `Install-Module ExchangeOnlineManagement -Scope CurrentUser -Force -AllowClobber`
  and open a new window.
- If an error asks for `Enable-OrganizationCustomization`, run that once and
  try again later. Organisations that never had roles or scopes of their own
  can need it.

Check it with this mailbox and with another one:

```powershell
Test-ServicePrincipalAuthorization -Identity "Documentbutler" -Resource "scans@example.com" | Format-Table
Test-ServicePrincipalAuthorization -Identity "Documentbutler" -Resource "someone.else@example.com" | Format-Table
```

`InScope` must be `True` for the first and `False` for the second. This test
looks at Exchange only: it doesn't show a `Mail.Read` granted in Entra.

The test sees changes at once. A new app can usually sign in within minutes,
but Microsoft Graph may take 30 minutes to 2 hours to notice a change. Until
then Documentbutler reports that the access is denied. Every try can keep the old
answer alive for longer, so if it is denied, wait 30 minutes before the next.

**3. In Documentbutler**, enter the tenant ID, the client ID, the secret's value
and the mailbox address.

## Outlook.com (personal account)

You sign in once with a code in your browser. Documentbutler never sees your
password. It asks for the permission to read your mail and to keep that
access.

You need an app registration of your own, and since June 2024 Microsoft only
creates new ones inside a directory (tenant). A personal account without one
has to get one first, for example with a [free Azure
account](https://azure.microsoft.com/pricing/purchase-options/azure-account).
A registration in any directory will do, it doesn't have to belong to the
mailbox's owner.

1. [Microsoft Entra admin center](https://entra.microsoft.com) > Entra ID >
   App registrations > New registration. Supported account types: **Personal
   accounts only**. No redirect URI. Register.
2. Note the **Application (client) ID** from the Overview page. A secret isn't
   needed.
3. Authentication > Advanced settings: set **Allow public client flows** to
   **Yes** and save.
4. In Documentbutler, enter the client ID and start the sign-in. Open the address
   shown, enter the code within 15 minutes and accept the permissions.

If Documentbutler asks you to sign in again, the access has expired or was
revoked, for example by a new password.

## Exchange server (on-premises)

Reads a mailbox on your own Exchange server over Exchange Web Services (EWS).
For Microsoft 365 use [Exchange Online](#exchange-online-microsoft-365)
instead.

| Setting | |
|---|---|
| Server | Host name such as `mail.example.com`, which becomes `https://mail.example.com/EWS/Exchange.asmx`, or the full address. Only HTTPS. There is no autodiscover, so the password goes to no other server. |
| Mailbox | Email address of the mailbox to read. |
| User name | `DOMAIN\user` or `user@example.com`. To read a mailbox that isn't the user's own, the user needs full access to it. Sharing only the inbox isn't enough. |
| Password | |
| Sign-in method | NTLM (default) or Basic. Kerberos and modern authentication (OAuth) aren't supported. |
| Own CA certificate | PEM text, for a server whose certificate comes from your company's own authority or is self-signed. Only this certificate is trusted then. Certificate and host name are always checked. |

- Folders are listed by their names in the mailbox, for example
  `Inbox/Invoices`. Without a choice the inbox is read, whatever it is called
  there. Junk, deleted items, drafts and the outbox are never read, nor are
  the folders inside them.
- A mail that is moved to another folder counts as the same mail, so what was
  delivered isn't delivered again.
- `HTTPS_PROXY` and `NO_PROXY` apply. For additional public authorities set
  `SSL_CERT_FILE`; `REQUESTS_CA_BUNDLE` has no effect.

This was tested only against a simulated Exchange server, with NTLM and Basic
sign-in. The library used, exchangelib 5.6.1, names Exchange 2007, 2010, 2013,
2016, 2019 and Subscription Edition (SE) as versions it knows.

## What isn't read

- Attachments inside a mail that is itself attached to a mail
- Attachments inside `winmail.dat` (Outlook's TNEF format)
- Links to cloud files in place of an attachment
- Encrypted mails. Over IMAP and POP, neither are S/MIME signed mails that
  arrive as a single `smime.p7m` file; ordinary signed mails work.
- Junk and deleted items, including their subfolders. With the Microsoft
  accounts and Exchange, neither are drafts and the outbox.
