# Kronosync

**Keep your non-Steam playtime in sync across your Linux machines.**

Kronosync reads the shortcuts you add to Steam, compares their playtime over your local network, and updates each matching shortcut to the highest total. Pair your desktop, Steam Deck, Steam Machine, or other Linux PCs. After setup the service runs independently of the app window.

![Kronosync comparing three machines and previewing a combined playtime of 90 hours](docs/screenshot.png)

## Install

Kronosync uses Python 3.10+, OpenSSL 3, and a systemd user session for start-at-login. On SteamOS, run the installer in Desktop Mode. The install stays in your home directory and needs no sudo or changes to SteamOS’s system partition.

Clone this repository and run the installer:

    git clone https://github.com/luker313/Kronosync.git
    cd Kronosync
    ./install.sh

You can also extract a release archive and run its included **install.sh**. Open **Kronosync** from your applications menu afterwards. It opens in a standalone Chromium-based window where available, or in your default browser. All UI traffic stays on the local machine.

## Set up your devices

1. Install Kronosync on each machine. Under **Devices & settings**, select a Steam profile if more than one is available.
2. Open **Pair device** on one machine and generate an invite. Paste it on the other machine. Repeat with your remaining devices. Pair every machine with independent playtime before starting the first sync.
3. Open **Initial setup**. **Use highest** uses the largest recorded total for each shared game. **Add unsynced device totals** previews the sum where Kronosync has yet to merge the game's hours.
4. Review the preview and choose **Start syncing**. The service continues when the app window closes.

Pairing works over private IPv4. If discovery is blocked, the invite still contains the peer's address and the pairing dialog accepts an optional manual IPv4 address. Firewalls can allow **52156/TCP** and **52156/UDP** on the local network. Devices can relay updates through a paired machine. Directly pair devices that should sync with each other while the intermediary is offline.

## Playtime and calibration

| View or action | What it does |
| --- | --- |
| **Shared games** | Shows exact, case-sensitive shortcut names present on at least two devices, with playtime on at least one. |
| **All shortcuts** | Includes single-device and unplayed shortcuts. |
| **Click a shortcut** | Preview highest, add independent totals before the first merge, or set an exact number of hours and minutes. |
| **Sync now** | Rescan Steam on this machine and request a LAN exchange. |
| **JSON backup saved** | Browse snapshots, download JSON, or restore previous totals to matching shortcuts. |

**Steam has the latest playtime.** Kronosync regularly checks its on-disk files. It waits for Steam to exit before writing, rereads the file before committing, and recalculates a pending sync if Steam saved a newer value. If Steam records more time while an explicit calibration is waiting, that locally observed increase carries forward from the new baseline. Automatic sync uses the highest total across devices after setup.

An intentional lower edit is recorded as a new calibration revision. A returning device can contribute newly observed playtime without restoring a stale, higher total. Adding totals is available for independent histories, so a total that Kronosync has already copied between machines is ineligible. Duplicate exact names on one device are flagged, and Steam store games are excluded.

## Backups and local storage

Each machine keeps its own **playtimes.json**, including unplayed shortcuts and the latest known totals from paired machines. The service saves a snapshot before a calibration or Steam write and retains the latest 30 backups. Restoring from the app creates a new playtime revision and propagates the restored total to matching devices.

The default state directory is **~/.local/state/kronosync/**, or **$XDG_STATE_HOME/kronosync/** when configured. Pairing uses one-time invites and certificate-pinned LAN connections. Game data, backups, and pairing keys stay on your devices.

## Try it without touching Steam

    python3 -m kronosync demo

Open the one-time URL printed in the terminal. Demo uses a temporary directory, sample games, and simulated peers. It leaves your Steam files and live Kronosync state alone.

| Task | Command |
| --- | --- |
| Build a portable launcher | <code>python3 build.py</code> |
| Run the test suite | <code>python3 -m unittest discover -s tests -v</code> |
| View service logs | <code>journalctl --user -u kronosync.service -f</code> |
| Stop background sync and disable start at login | <code>systemctl --user disable --now kronosync.service</code> |

Kronosync reads Steam's native and Flatpak profile locations. Steam may update local shortcut hours when it exits. This first build was exercised against synthetic Steam configs and a three-device TLS loopback test. CachyOS and SteamOS are the target environments for on-device testing.

Steam stores non-Steam totals in its local profile config in minutes. See the [documented manual method and format notes](https://gaming.stackexchange.com/questions/419128/is-there-a-way-to-alter-the-played-time-for-non-steam-games/419135).
