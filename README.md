# ClipCarry

Copy an image or some files on one computer and paste them on another. clipcarry syncs clipboard **images, files and folders** between Windows, macOS and Linux machines on the same network.

It is one Python file with no packages to install, short enough to read before you run it on a work machine. There is no account and no cloud service, and it keeps no clipboard history.

**It does not sync text.** It is built to run beside [Deskflow](https://github.com/deskflow/deskflow) or a similar keyboard-and-mouse sharing tool that already does. If you want one app that syncs everything, use [CrossPaste](https://github.com/CrossPaste/crosspaste-desktop). To send files by hand, including to phones, use [LocalSend](https://github.com/localsend/localsend).

## Setup

One machine is the hub and the others connect to it. All of them need Python 3.9 or newer and a copy of `clipcarry.py`. On the hub:

```
python clipcarry.py --init-hub
python clipcarry.py
```

The first command prints the exact `--init-client` command to run on every other machine. After that, start each of them with `python clipcarry.py`. [INSTALL.md](INSTALL.md) covers the firewall, Linux clipboard tools and starting at login.

## Limits

- Copies over 50 MB are skipped. Change `max_bytes` in `~/.clipcarry/config.json` on every machine to raise this.
- Received files are kept in `~/.clipcarry/inbox/`, which holds the latest 5 batches.
- On Linux, files are offered in the format your desktop's file manager reads. Pasting them into other apps may not work.
- On GNOME with Wayland, clipcarry sees the clipboard through XWayland and may miss copies made in some Wayland apps.

## Security

- Traffic is encrypted with TLS. The hub makes its own certificate, and each client accepts only that one, checked by fingerprint before it sends anything.
- Every machine holds the same secret token. **Anyone with the token can read what you copy and replace what you paste**, so treat the printed client command like a password.
- To revoke a machine, run `--init-hub` again and set up the remaining machines with the new command.
- The hub listens on every network interface. Limit the port to your private network in your firewall, and never forward it to the internet.
- `--init-hub --no-tls` and configs made before TLS was added send the token and your data unencrypted.
- Received files are unpacked into the inbox but never opened or run.

Report a vulnerability through the repository's **Security** tab, not a public issue.

## Tests

```
python -m unittest
```

Set `CLIPCARRY_TEST_REAL_CLIPBOARD=1` to include the tests that use, and overwrite, your real clipboard.

## License

[MIT](LICENSE)
