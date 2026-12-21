# ClipCarry

Copy on one computer and paste on another. ClipCarry syncs **text, images, files and folders** between Windows, macOS and Linux machines on the same network.

It is one Python file with no packages to install, so you can read all of it before running it on a work machine. There is no account and no cloud service, and it keeps no clipboard history. You choose what each machine may send and receive.

It works well beside [Deskflow](https://github.com/deskflow/deskflow) and similar keyboard-and-mouse sharing tools. Turn off their clipboard sharing, or both will sync the same copies.

If you want an app with a window, clipboard history and automatic discovery, use [CrossPaste](https://github.com/CrossPaste/crosspaste-desktop). To send files by hand, including to phones, use [LocalSend](https://github.com/localsend/localsend).

## Setup

One machine is the hub and the others connect to it. All of them need Python 3.9 or newer and a copy of `clipcarry.py`. On the hub:

```
python clipcarry.py --init-hub
python clipcarry.py
```

The first command prints the exact `--init-client` command to run on every other machine. After that, start each of them with `python clipcarry.py`. [INSTALL.md](INSTALL.md) covers the firewall, Linux clipboard tools and starting at login.

## Choosing what a machine shares

By default every machine sends and receives everything. Add `--send` or `--receive` to its `--init-hub` or `--init-client` command to limit it. For example, a work laptop that can receive files but never sends any:

```
python clipcarry.py --init-client ... --send text,image
```

A kind that is not in the list stays on that machine; copied files are not even opened. You can also edit `send` and `receive` in `~/.clipcarry/config.json` and restart ClipCarry.

## Locked and sleeping machines

A locked machine asks the hub for nothing. After it unlocks, wakes or starts ClipCarry, it receives only copies made from then on; anything copied while it was away is never delivered to it.

- Closing a laptop lid counts only if it locks the screen or puts the machine to sleep.
- On Linux the lock is read from `loginctl` (`LockedHint`). GNOME and KDE set it; some standalone lockers, such as `swaylock` and `i3lock`, do not. A copy made within 2 seconds of locking may still reach the clipboard if it was already on its way.
- The hub still accepts copies over the network while locked, because it passes them between your other machines. It does not put them on its own clipboard. Make a machine that must receive nothing a client, not the hub.
- Update `clipcarry.py` on the hub and on every client. With an older hub, a client still receives the latest copy onto its clipboard when it starts or unlocks, even one made while it was away.

## Limits

- Text is synced without its formatting.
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
- Copies that an app marks as private are never synced. Most password managers and private browser windows do this, but not every app does.
- Received files are unpacked into the inbox but never opened or run.

Report a vulnerability through the repository's **Security** tab, not a public issue.

## Tests

```
python -m unittest
```

Set `CLIPCARRY_TEST_REAL_CLIPBOARD=1` to include the tests that use, and overwrite, your real clipboard.

## License

[MIT](LICENSE)
