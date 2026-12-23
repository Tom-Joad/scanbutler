# Cloud folders

How to give Documentbutler access to a cloud folder. What it does with the
files, and how rules and targets work, is in the README under [Mailboxes and
cloud folders](../README.md#mailboxes-and-cloud-folders).

- [Google Drive](#google-drive)
- [Nextcloud](#nextcloud)
- [OneDrive](#onedrive)

**Tested so far:** only against simulated servers, not against Google,
Microsoft or a real Nextcloud. If something doesn't work with yours, please
open an issue without names or addresses.

## Google Drive

Documentbutler reads one Drive folder with a service account, a Google login for
programs. It can only read, and only what you share with it.

1. In the [Google Cloud console](https://console.cloud.google.com/), create a
   project or pick one, and enable the **Google Drive API** for it (APIs &
   Services, Library).
2. Under IAM & Admin, Service Accounts, create a service account. It needs no
   roles.
3. Open it, then Keys, Add key, Create new key, **JSON**. Google lets you
   download this file only once. Treat it like a password.
4. In Google Drive, share the folder with the service account's email address
   (it ends in `.iam.gserviceaccount.com`) as **Viewer**.
5. In Documentbutler, paste the whole content of the JSON file and the folder's
   address from the browser (`https://drive.google.com/drive/folders/...`).

If Google refuses to create the key, your organisation forbids it with the
policy `iam.disableServiceAccountKeyCreation`, enforced by default for
organisations created since May 2024. An administrator can allow it for the
project.

Google Docs, Sheets and Slides, shortcuts and files in the trash are left out.
A `/` in a folder's name is shown as `∕`.

## Nextcloud

1. In Nextcloud, open Personal settings, Security, and create an **app
   password** in the list of devices. Your normal password doesn't work with
   two-factor login, and you can revoke an app password on its own.
2. In Documentbutler, enter the server's address (`https://` only, with the path
   if Nextcloud runs below one, such as `https://example.com/nextcloud`), your
   user name and the app password.
3. If the server's certificate comes from your own authority, paste that
   authority's certificate (PEM).

Documentbutler doesn't follow redirects: enter the address the server ends up at.
End-to-end encrypted folders can't be read. After several failed logins
Nextcloud slows down or blocks the address they came from for a while.

## Google Drive and Nextcloud

- Without a picked folder, Documentbutler reads the PDFs directly in the Drive
  folder or in your Nextcloud's top folder, not those in its subfolders. Pick
  subfolders one by one; the list goes five levels deep and stops at about 500
  folders.
- Nothing is changed, moved or deleted there.
- An edited file is fetched again, a renamed one isn't.
- A file counts from the day it was uploaded or last changed, whichever is
  later. Moving an old file into the folder doesn't make it newer. If
  Nextcloud doesn't know the upload time, only the file's own date counts.
- Empty files, unfinished uploads and files above 200 MB are skipped.

## OneDrive

Register an app as for
[Outlook.com](mail-accounts.md#outlookcom-personal-account) and sign in the
same way. Documentbutler asks for the permission to read your files
(`Files.Read`).

- **Personal OneDrive:** supported account types **Personal accounts only**;
  leave the tenant empty in Documentbutler.
- **Work or school:** register the app in your organisation with **Single
  tenant only** and enter the directory (tenant) ID. An organisation can block
  the sign-in with a code (Conditional Access; Microsoft offers a ready-made
  policy "Block device code flow"). An administrator then has to allow it for
  this app or account.

Documentbutler fetches the PDF files that lie directly in the picked folders.
Files in their subfolders aren't fetched, pick those folders too. With no
folder picked, it is the files at the top of your OneDrive. The list shows
folders down to three levels, 300 at most. Folders other people share with you
aren't read. A file that is changed later is fetched again; one that is only
renamed isn't.
