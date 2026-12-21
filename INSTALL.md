# clipimg Setup Guide

`clipimg.py` is a single-file, zero-dependency Python 3 daemon that syncs clipboard **images** (lossless PNG) and **copied files/folders** (ZIP bundle extracted into `~/.clipimg/inbox/` and placed on the OS file-drop clipboard) across Windows and macOS over your LAN while leaving Deskflow in charge of mouse, keyboard, and text.

- **Images:** Copy a screenshot or image (`Ctrl+C` / `Win+Shift+S` on Windows; `Cmd+C` / `Cmd+Ctrl+Shift+4` on Mac) and paste normally (`Cmd+V` / `Ctrl+V`).
- **Files & folders:** Select one or more files or folders in File Explorer or Finder, press `Ctrl+C` / `Cmd+C`, then press `Cmd+V` / `Ctrl+V` on the other machine in Finder, File Explorer, Desktop, or any app that accepts file drops. Default size cap is 50 MB (`max_bytes` in `~/.clipimg/config.json`); `~/.clipimg/inbox/` automatically keeps only the latest 5 batches.
- **Deskflow compatibility:** `clipimg.py` ignores plain text so Deskflow keeps handling mouse, keyboard, and text.

---

## Step 1: Set up the Deskflow Host (Windows Desktop)

1. Copy `clipimg.py` to `C:\Users\<YourUser>\clipimg\clipimg.py`.
2. Initialize the hub config (creates `~/.clipimg/config.json` with a random secret token):
   ```powershell
   python C:\Users\<YourUser>\clipimg\clipimg.py --init-hub
   ```
   Save the printed `--init-client` command (it has your desktop's LAN IP and token).
3. Allow TCP port `8765` on your **Private** LAN in Windows Firewall (run once in an elevated PowerShell):
   ```powershell
   New-NetFirewallRule -DisplayName "clipimg LAN Hub" -Direction Inbound -Protocol TCP -LocalPort 8765 -Profile Private -Action Allow
   ```
4. Test interactively first:
   ```powershell
   python C:\Users\<YourUser>\clipimg\clipimg.py
   ```
5. To auto-start silently at login (no console window), create a shortcut in `shell:startup` (`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`) pointing to:
   - **Target:** `<path-to-pythonw.exe> "C:\Users\<YourUser>\clipimg\clipimg.py"`
   - (Find `pythonw.exe` with `Get-Command pythonw`.)

---

## Step 2: Set up the Second Windows Machine (temporary during migration)

1. Copy `clipimg.py` to `C:\Users\<YourUser>\clipimg\clipimg.py`.
2. Run the `--init-client` command printed in Step 1:
   ```powershell
   python C:\Users\<YourUser>\clipimg\clipimg.py --init-client --hub-url http://<DESKTOP-IP>:8765 --token <TOKEN>
   ```
3. Run it with `pythonw.exe` (or add a shortcut to `shell:startup`).
4. When your migration is done, just stop it and delete the Startup shortcut. The desktop hub and Mac keep working without any changes.

---

## Step 3: Set up the MacBook (macOS)

1. Copy `clipimg.py` to `~/clipimg/clipimg.py`.
2. Run the `--init-client` command printed in Step 1:
   ```bash
   python3 ~/clipimg/clipimg.py --init-client --hub-url http://<DESKTOP-IP>:8765 --token <TOKEN>
   ```
3. Test interactively first:
   ```bash
   python3 ~/clipimg/clipimg.py
   ```
   Copy an image or file on Windows (`Ctrl+C` or `Win+Shift+S`) and press `Cmd+V` on Mac, then copy an image or file on Mac (`Cmd+C` or `Cmd+Ctrl+Shift+4`) and press `Ctrl+V` on Windows.
4. Auto-start at login via LaunchAgent (`~/Library/LaunchAgents/com.local.clipimg.plist`):
   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
   <plist version="1.0">
   <dict>
     <key>Label</key>
     <string>com.local.clipimg</string>
     <key>ProgramArguments</key>
     <array>
       <string>/usr/bin/python3</string>
       <string>/Users/YOUR_MAC_USER/clipimg/clipimg.py</string>
     </array>
     <key>RunAtLoad</key>
     <true/>
     <key>KeepAlive</key>
     <true/>
     <key>StandardOutPath</key>
     <string>/tmp/clipimg.log</string>
     <key>StandardErrorPath</key>
     <string>/tmp/clipimg.log</string>
   </dict>
   </plist>
   ```
   Replace `YOUR_MAC_USER` (and `/usr/bin/python3` if you prefer `which python3`), then load it:
   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.clipimg.plist
   ```

---

## Copy-Paste Agent Prompts

### Prompt for the Windows Desktop (Host) Agent
> Install and start `clipimg.py` (located at `C:\Users\<YourUser>\clipimg\clipimg.py`) as the LAN hub:
> 1. Run `python clipimg.py --init-hub` and give me the printed `--init-client` command.
> 2. Add a Windows Firewall inbound allow rule for TCP port 8765 on the Private profile (or give me the exact elevated command if elevation is needed).
> 3. Create a Windows Startup shortcut using `pythonw.exe` so it runs silently at login, and start it now in the background.
> 4. Verify `http://127.0.0.1:8765/health` returns `{"ok": true}`.

### Prompt for the MacBook (Client) Agent
> Install and start `clipimg.py` (located at `~/clipimg/clipimg.py`) as a LAN client:
> 1. Run `python3 ~/clipimg/clipimg.py --init-client --hub-url http://<DESKTOP-IP>:8765 --token <TOKEN>`.
> 2. Verify `curl -s http://<DESKTOP-IP>:8765/health` returns `{"ok": true}`.
> 3. Create `~/Library/LaunchAgents/com.local.clipimg.plist` pointing at `which python3` and `~/clipimg/clipimg.py` with `RunAtLoad` and `KeepAlive`, and load it with `launchctl bootstrap gui/$(id -u) ...`.
> 4. Check `/tmp/clipimg.log` to confirm it connected cleanly.
