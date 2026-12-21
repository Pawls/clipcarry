# Installing ClipCarry

Pick the machine that is on most often as the hub. If you use Deskflow, its host is a good choice. Turn off Deskflow's own clipboard sharing.

## Hub

1. Run `python clipcarry.py --init-hub`. It creates a secret token and a certificate in `~/.clipcarry/`, and prints the command for your other machines. This needs `openssl` once; on Windows, [Git for Windows](https://git-scm.com/download/win) includes it.
2. Open TCP port 8765 to your private network only. On Windows, in an elevated PowerShell:
   ```powershell
   New-NetFirewallRule -DisplayName "clipcarry LAN Hub" -Direction Inbound -Protocol TCP -LocalPort 8765 -Profile Private -Action Allow
   ```
3. Run `python clipcarry.py`.

The printed command contains the hub's current IP address. If your router may change it, reserve the address there, or use a name the other machines can resolve, such as `https://my-desktop.local:8765`.

## Other machines

1. On Linux, install the clipboard tool for your desktop:
   - X11, or GNOME on either X11 or Wayland: `xclip` and `libxfixes3`
   - KDE, Sway, Hyprland and other wlroots desktops on Wayland: `wl-clipboard`
2. Run the `--init-client` command the hub printed.
3. Run `python3 clipcarry.py`, then copy something on one machine and paste it on another.

## Start at login

**Windows:** put a shortcut in `shell:startup` with this target. `Get-Command pythonw` shows the path to `pythonw.exe`.

```
<path-to-pythonw.exe> "C:\path\to\clipcarry.py"
```

**Linux:** save this as `~/.config/autostart/clipcarry.desktop`:

```ini
[Desktop Entry]
Type=Application
Name=clipcarry
Exec=python3 /home/YOU/clipcarry/clipcarry.py
```

**macOS:** save this as `~/Library/LaunchAgents/com.local.clipcarry.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.local.clipcarry</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>/Users/YOU/clipcarry/clipcarry.py</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardErrorPath</key>
  <string>/Users/YOU/Library/Logs/clipcarry.log</string>
</dict>
</plist>
```

Then load it:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.clipcarry.plist
```

## If something doesn't sync

- Run `python clipcarry.py --verbose` in a terminal and copy something.
- **Text and images work but files copied on a Mac don't:** macOS may be blocking Python from reading Desktop, Documents or Downloads. The log then says `Operation not permitted`. Allow Python under System Settings > Privacy & Security > Files and Folders, or Full Disk Access.
- **`hub certificate does not match`:** the hub was set up again. Run its newly printed `--init-client` command on this machine.
